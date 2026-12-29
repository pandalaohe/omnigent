"""Host-load startup gates and durable release through existing consumer seams."""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from starlette.datastructures import Headers

from omnigent.errors import OmnigentError
from omnigent.host.frames import HostHelloFrame
from omnigent.server.child_cap import ChildCapLocks
from omnigent.server.host_load_queue import LABEL, HostLoadQueue, held_host, start_allowed
from omnigent.server.host_registry import HostRegistry
from omnigent.server.routes import sessions
from omnigent.server.routes._sessions import helpers, orchestration
from omnigent.server.runner_session_init import RunnerSessionInitializer
from omnigent.server.schemas import SessionEventInput
from omnigent.server.startup_inputs import ManagedStartupInputs
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.host_store import HostStore
from tests.server.helpers import build_agent_bundle, create_test_agent
from tests.server.test_host_registry import FakeWebSocket

HOST = "11111111111111111111111111111111"
OTHER = "22222222222222222222222222222222"
RUNNER = "33333333333333333333333333333333"
MESSAGE = {
    "type": "message",
    "data": {"role": "user", "content": [{"type": "input_text", "text": "first"}]},
}


@pytest.fixture
def queue_env(db_uri):
    store = SqlAlchemyConversationStore(db_uri)
    hosts = HostRegistry()
    connection = hosts.register(
        HOST,
        FakeWebSocket(),
        HostHelloFrame(version="test", frame_protocol_version=1, name="sample-host"),
        owner=None,
        registered_with_managed_token=True,
    )
    inputs = ManagedStartupInputs(store, hosts)
    existing = ManagedStartupInputs(store, hosts)
    queue = HostLoadQueue(store)
    app = SimpleNamespace(
        state=SimpleNamespace(
            host_load_inputs=inputs,
            startup_inputs=existing,
            host_registry=hosts,
            child_cap_locks=ChildCapLocks(),
        )
    )
    parent = store.create_conversation(
        host_id=HOST, workspace="/opt/work/project", runner_id=RUNNER
    )
    return SimpleNamespace(
        store=store,
        hosts=hosts,
        connection=connection,
        inputs=inputs,
        existing=existing,
        queue=queue,
        app=app,
        parent=parent,
    )


def child(env, *, marker=None, host=HOST):
    return env.store.create_conversation(
        parent_conversation_id=env.parent.id,
        kind="sub_agent",
        host_id=host,
        workspace="/opt/work/project" if host else None,
        runner_id=RUNNER,
        labels={LABEL: marker or f"queued@{HOST}"},
    )


@pytest.mark.asyncio
async def test_abort_does_not_report_a_rolled_back_cancellation(queue_env, monkeypatch):
    env = queue_env
    session = child(env)
    expected = {LABEL: f"queued@{HOST}"}
    env.queue._launch_attempts[session.id] = 1

    def retry_after_release(_sid, _prefix, mutate):
        assert mutate(expected).cancel_pending_inputs
        assert not mutate({}).cancel_pending_inputs
        return {}

    monkeypatch.setattr(env.store, "mutate_label_group", retry_after_release)
    assert not await env.queue._abort_hold(
        env.app,
        0,
        session.id,
        expected_labels=expected,
        cancel_reason="cancelled",
        parent_id=env.parent.id,
        notice_line="cancelled",
    )
    assert env.queue._launch_attempts[session.id] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["queued", "releasing"])
async def test_shared_worker_annotation_and_admission_saved_delivery_are_blocked(queue_env, state):
    """G10–G15: shared _deliver fences all its callers, including admission and annotations."""
    e = queue_env
    row = child(e, marker=f"{state}@{HOST}@1" if state == "releasing" else f"queued@{HOST}")
    item = await e.inputs.enqueue(
        row.id, SessionEventInput.model_validate(MESSAGE), user_id=None, headers=Headers()
    )
    e.existing.dispatch = AsyncMock()
    assert not await e.existing._recover_session(e.app, row.id, e.connection)
    for annotation in (False, True):
        assert (
            await e.existing._deliver(e.app, row.id, item, annotation=annotation)
            == "not_dispatched"
        )
    e.existing.dispatch.assert_not_awaited()
    assert e.store.get_item(row.id, item.id).status == "in_progress"
    assert not e.inputs._workers


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "entry", ["initializer", "lazy_init", "host_launch", "resource_wake", "event_dispatch"]
)
async def test_shared_runtime_start_entries_refuse_held_rows(queue_env, entry):
    """G08,G09,G16–G18,G21,G22,G27: shared boundaries reject before contacting a runtime."""
    e = queue_env
    row = child(e)
    client = AsyncMock()
    with pytest.raises(OmnigentError, match="queued"):
        if entry == "initializer":
            await RunnerSessionInitializer.initialize(Mock(), row, client, timeout=1)
        elif entry == "lazy_init":
            await orchestration._ensure_runner_session_initialized(row.id, row, client, e.store)
        elif entry == "host_launch":
            await helpers._launch_runner_on_host_impl(row, e.store, e.hosts, e.connection)
        elif entry == "resource_wake":
            await orchestration.ensure_runner_connected(
                session_id=row.id,
                conv=row,
                app_state=e.app.state,
                conversation_store=e.store,
                runner_router=None,
            )
        else:
            await orchestration._dispatch_session_event_to_runner_impl(
                row.id,
                row,
                SessionEventInput.model_validate(MESSAGE),
                e.store,
                None,
                agent_name=None,
                file_store=None,
                artifact_store=None,
            )
    assert not client.mock_calls


@pytest.mark.asyncio
async def test_live_runner_accepts_continuation_during_release_backoff(queue_env, monkeypatch):
    """A healthy runner may receive one deliberate continuation while release backs off."""
    e = queue_env
    row = child(e, marker=f"releasing@{HOST}@pool-0@1")
    observed: list[str] = []

    async def forward(_session_id, _conv, body, *_args, **_kwargs):
        observed.append(body.data["content"][0]["text"])
        return "runner-item"

    monkeypatch.setattr(orchestration, "_forward_event_to_runner", forward)
    result = await orchestration._dispatch_session_event_to_runner_impl(
        row.id,
        row,
        SessionEventInput(
            type="message",
            data={
                "role": "user",
                "content": [{"type": "input_text", "text": "Please continue."}],
            },
        ),
        e.store,
        object(),
        agent_name=None,
        file_store=None,
        artifact_store=None,
        allow_held_runner=True,
    )

    assert result.forwarded is True
    assert observed == ["Please continue."]


@pytest.mark.asyncio
async def test_held_runner_client_alone_does_not_bypass_queued_or_system_guards(
    queue_env, monkeypatch
):
    """A connected runner never bypasses queued@, dual holds, held init, or system wakes."""
    from omnigent.server.session_choice import SLOT_LABEL

    e = queue_env
    cases = [
        ("queued", {LABEL: f"queued@{HOST}@100"}, True),
        ("dual", {LABEL: f"releasing@{HOST}@100", SLOT_LABEL: f"queued@{HOST}@p0@100"}, True),
        (
            "init_queued",
            {
                LABEL: f"releasing@{HOST}@100",
                "omnigent.initial_message": json.dumps({"status": "queued"}),
            },
            True,
        ),
        ("flag_false", {LABEL: f"releasing@{HOST}@100"}, False),
    ]
    for _name, labels, allow_flag in cases:
        row = child(e)
        e.store.set_labels(row.id, labels)
        row = e.store.get_conversation(row.id)
        with pytest.raises(OmnigentError, match="queued"):
            await orchestration._dispatch_session_event_to_runner_impl(
                row.id,
                row,
                SessionEventInput.model_validate(MESSAGE),
                e.store,
                object(),
                agent_name=None,
                file_store=None,
                artifact_store=None,
                allow_held_runner=allow_flag,
            )
        with pytest.raises(OmnigentError, match="queued"):
            await orchestration._ensure_runner_session_initialized(
                row.id,
                row,
                object(),
                e.store,
                allow_held_runner=allow_flag,
            )

    held = child(e)
    monkeypatch.setattr(orchestration, "_get_runner_client", AsyncMock(return_value=object()))
    relay = Mock()
    monkeypatch.setattr(orchestration, "_ensure_runner_relay", relay)
    assert (
        await orchestration._post_system_message(
            held.id,
            "[System: wake]",
            conversation_store=e.store,
            runner_router=None,
        )
        is False
    )
    relay.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("race", ["cancel", "fence", "retry", "archive", "delay", "expires"])
async def test_release_only_cools_the_committed_choice(queue_env, db_uri, monkeypatch, race):
    from omnigent.server import session_choice_runtime as runtime
    from omnigent.server.auth import RESERVED_USER_LOCAL
    from omnigent.server.session_choice import SLOT_LABEL, state_for
    from omnigent.server.user_preferences_store import SqlAlchemyUserPreferencesStore
    from omnigent.stores.conversation_store import ARCHIVED_AT_LABEL_KEY

    e = queue_env
    owner = RESERVED_USER_LOCAL
    prefs = SqlAlchemyUserPreferencesStore(db_uri)
    e.app.state.conversation_store = e.store
    e.app.state.permission_store = None
    e.app.state.user_preferences_store = prefs
    link = {"agent": "agent-a", "model": "model-a", "meter": "pool-a"}
    prefs.replace_session_choice(
        owner,
        {
            "enabled": True,
            "workTypes": [{"id": "work", "label": "Work"}],
            "hosts": {HOST: {"work": [[{"links": [link]}]]}},
        },
        prefs.session_choice(owner)["revision"],
    )
    row = child(e)
    marker = f"queued@{HOST}@pool-a"
    labels = runtime._payload_labels(
        {
            **link,
            "choice_source": "session_choice",
            "pool": "pool-a",
            "poolRoute": "route",
            "work_type": "work",
            "exclude": ["pool-b"],
            "outcome": "hold",
        }
    )
    e.store.set_labels(row.id, {**labels, SLOT_LABEL: marker})
    plan = runtime.ChoiceReleasePlan(
        action="admit",
        marker=marker,
        next_slot_value=f"releasing@{HOST}@pool-a@1000.0",
        pool="pool-a",
    )
    monkeypatch.setattr(runtime, "plan_release_choice", AsyncMock(return_value=plan))
    monkeypatch.setattr(e.queue, "_start", AsyncMock())
    delivery = AsyncMock(return_value=1)
    monkeypatch.setattr(e.inputs, "deliver_session", delivery)
    mutate = e.store.mutate_label_group
    loop = asyncio.get_running_loop()
    clock = [1000.0]
    monkeypatch.setattr(runtime.time, "time", lambda: clock[0])
    if race == "expires":
        state_for(e.app).cooldowns[owner, "pool-b"] = 1050

    def race_at_admission(sid, prefix, change):
        current = e.store.get_conversation(sid)
        if current.labels[SLOT_LABEL].startswith("releasing@"):
            if race == "cancel":
                loop.call_soon_threadsafe(task.cancel)
            elif race == "fence":
                e.store.install_subtree_cancel(e.parent.id)
            elif race == "archive":
                e.store.set_labels(sid, {ARCHIVED_AT_LABEL_KEY: "1"})
            elif race in {"delay", "expires"}:
                saved = mutate(sid, prefix, change)
                clock[0] += 90
                return saved
            else:
                assert change(current.labels).upserts
                assert not change({}).upserts
                return {}
        return mutate(sid, prefix, change)

    monkeypatch.setattr(e.store, "mutate_label_group", race_at_admission)
    task = asyncio.create_task(e.queue.release(e.app, row.id, HOST))
    if race in {"delay", "expires"}:
        assert await task
        assert state_for(e.app).cooldowns[owner, "pool-b"] == (1050 if race == "expires" else 1600)
        return
    if race == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await task
        assert (owner, "pool-b") in state_for(e.app).cooldowns
        assert e.store.get_conversation(row.id).labels[SLOT_LABEL].startswith("admitted@")
        assert not await e.queue.release(e.app, row.id, HOST)
    else:
        assert not await task
        assert not state_for(e.app).cooldowns
        assert e.store.get_conversation(row.id).labels[SLOT_LABEL].startswith("releasing@")
    delivery.assert_awaited_once()


@pytest.mark.asyncio
async def test_release_drains_in_order_and_again_after_label_removal(queue_env, monkeypatch):
    """T17/G29: hostless children work, including a message saved at label removal."""
    e = queue_env
    row = child(e, host=None)
    e.store.set_labels(
        row.id,
        {"omnigent.initial_message": json.dumps({"status": "queued", "reason": "host_load"})},
    )
    texts = []
    starts = []

    async def start(app, conv, host, was_queued):
        assert start_allowed(conv)
        assert not start_allowed(child(e))
        starts.append(conv.id)

    async def dispatch(context, session_id, event):
        assert await context.claim(e.store, session_id)
        texts.append(event.data["content"][0]["text"])
        # Return no item id: the saved-input owner writes its normal receipt.
        return {}

    e.inputs.dispatch = dispatch
    monkeypatch.setattr(e.queue, "_start", start)
    await e.inputs.enqueue(
        row.id, SessionEventInput.model_validate(MESSAGE), user_id=None, headers=Headers()
    )
    added = False

    async def drain(app, session_id):
        nonlocal added
        if not added and held_host(e.store.get_conversation(session_id)) is None:
            added = True
            second = SessionEventInput.model_validate(
                {
                    **MESSAGE,
                    "data": {
                        "role": "user",
                        "content": [{"type": "input_text", "text": "second"}],
                    },
                }
            )
            await e.inputs.enqueue(
                session_id, second, user_id=None, headers=Headers(), first=False
            )
        return await ManagedStartupInputs.deliver_session(e.inputs, app, session_id)

    monkeypatch.setattr(e.inputs, "deliver_session", drain)
    assert await e.queue.release(e.app, row.id, HOST)
    assert not await e.queue.release(e.app, row.id, HOST)
    assert texts == ["first", "second"]
    assert starts == [row.id]
    assert held_host(e.store.get_conversation(row.id)) is None
    assert json.loads(e.store.get_conversation(row.id).labels["omnigent.initial_message"]) == {
        "status": "sent"
    }
    assert e.store.list_pending_inputs(row.id) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("uncertain", [False, True])
async def test_release_failure_keeps_durable_state(queue_env, monkeypatch, uncertain):
    """T19: definite failure retries; timeout preserves releasing without a second start."""
    e = queue_env
    row = child(e)
    start = AsyncMock(
        side_effect=TimeoutError("lost response") if uncertain else RuntimeError("rejected")
    )
    monkeypatch.setattr(e.queue, "_start", start)
    assert await e.queue.release(e.app, row.id, HOST)
    marker = e.store.get_conversation(row.id).labels[LABEL]
    assert marker.startswith("releasing@" if uncertain else "queued@")
    if uncertain:
        assert not await e.queue.release(e.app, row.id, HOST)
    else:
        start.side_effect = None
        assert await e.queue.release(e.app, row.id, HOST)
        assert held_host(e.store.get_conversation(row.id)) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("cancelled", ["archived", "closed"])
async def test_archived_queued_child_cancels_inputs_without_start(
    queue_env, monkeypatch, cancelled
):
    """T18."""
    e = queue_env
    row = child(e)
    await e.inputs.enqueue(
        row.id, SessionEventInput.model_validate(MESSAGE), user_id=None, headers=Headers()
    )
    if cancelled == "archived":
        e.store.update_conversation(row.id, archived=True)
    else:
        from omnigent.util.session_lifecycle import CLOSED_LABEL_KEY, CLOSED_LABEL_VALUE

        e.store.set_labels(row.id, {CLOSED_LABEL_KEY: CLOSED_LABEL_VALUE})
    start = AsyncMock()
    monkeypatch.setattr(e.queue, "_start", start)
    assert not await e.queue.release(e.app, row.id, HOST)
    start.assert_not_awaited()
    assert held_host(e.store.get_conversation(row.id)) is None
    assert e.store.list_pending_inputs(row.id) == []


@pytest.mark.asyncio
async def test_tick_two_per_host_rollback_and_restart_scan(queue_env, monkeypatch):
    """T17/rollback: disabling new holds still drains rows found after a restart (paced at 4)."""
    e = queue_env
    rows = [child(e) for _ in range(5)]
    hub = SimpleNamespace(
        host_load_keys=lambda: [(0, HOST)],
        set_queued_children=Mock(),
        queue_enabled=lambda workspace: False,
        host_load=lambda *a: {"level": "new_session_hold"},
    )
    start = AsyncMock()
    monkeypatch.setattr(e.queue, "_start", start)
    await e.queue.tick(hub, e.app)
    await asyncio.gather(*list(e.queue._tasks.values()))
    assert start.await_count == 4
    await e.queue.tick(hub, e.app)
    await asyncio.gather(*list(e.queue._tasks.values()))
    assert start.await_count == 5
    assert all(held_host(e.store.get_conversation(row.id)) is None for row in rows)
    await e.queue.shutdown()


@pytest.mark.asyncio
async def test_tick_finds_held_children_by_label_for_each_host(queue_env, monkeypatch):
    """The label lookup finds what the full sub-agent scan found, in id batches, per host."""
    from omnigent.server.session_choice import SLOT_LABEL

    e = queue_env

    def sub_agent(host, labels):
        return e.store.create_conversation(
            parent_conversation_id=e.parent.id,
            kind="sub_agent",
            host_id=host,
            workspace="/opt/work/project",
            runner_id=RUNNER,
            labels=labels,
        )

    queued = child(e)
    releasing = child(e, marker=f"releasing@{HOST}@1")
    archived = child(e)
    e.store.update_conversation(archived.id, archived=True)
    other_host = child(e, marker=f"queued@{OTHER}", host=OTHER)
    slot_queued = sub_agent(OTHER, {SLOT_LABEL: f"queued@{OTHER}@pool"})
    slot_releasing = sub_agent(HOST, {SLOT_LABEL: f"releasing@{HOST}@pool@1"})
    both = sub_agent(HOST, {LABEL: f"queued@{HOST}", SLOT_LABEL: f"queued@{OTHER}@pool"})
    sub_agent(HOST, {SLOT_LABEL: f"admitted@{HOST}@pool@1"})
    sub_agent(HOST, {LABEL: "released"})
    sub_agent(HOST, {})
    e.store.create_conversation(
        host_id=HOST, workspace="/opt/work/project", labels={LABEL: f"queued@{HOST}"}
    )

    full_scan = []
    after = None
    while True:
        page = e.store.list_conversations(
            kind="sub_agent", include_archived=True, limit=2, after=after
        )
        full_scan.extend(conv for conv in page.data if held_host(conv))
        if not page.has_more or page.last_id is None:
            break
        after = page.last_id
    full_scan.sort(key=lambda conv: (conv.created_at, conv.id))

    monkeypatch.setattr("omnigent.server.host_load_queue._ROW_BATCH", 2)
    loads = Mock(wraps=e.store.get_conversations)
    monkeypatch.setattr(e.store, "get_conversations", loads)
    found = e.queue._rows()
    assert [conv.id for conv in found] == [conv.id for conv in full_scan]
    assert {conv.id for conv in found} == {
        queued.id,
        releasing.id,
        archived.id,
        other_host.id,
        slot_queued.id,
        slot_releasing.id,
        both.id,
    }
    assert held_host(next(conv for conv in found if conv.id == both.id)) == HOST
    batches = [call.args[0] for call in loads.call_args_list]
    assert all(len(batch) <= 2 for batch in batches)
    loaded = [conversation_id for batch in batches for conversation_id in batch]
    assert len(loaded) == len(set(loaded))

    monkeypatch.setattr(e.store, "list_conversations", Mock(side_effect=AssertionError))
    rows = Mock(wraps=e.queue._rows)
    monkeypatch.setattr(e.queue, "_rows", rows)
    hub = SimpleNamespace(
        host_load_keys=lambda: [(0, HOST), (0, OTHER)],
        set_queued_children=Mock(),
        queue_enabled=lambda workspace: True,
        host_load=lambda *a: {"level": "new_session_hold"},
    )
    await e.queue.tick(hub, e.app)
    assert rows.call_count == 2
    assert hub.set_queued_children.call_args_list == [((0, HOST, 5),), ((0, OTHER, 2),)]
    assert e.queue._tasks == {}


@pytest.mark.asyncio
async def test_tick_reads_each_host_fresh_and_skips_rows_that_lost_their_hold(
    queue_env, monkeypatch
):
    """A hold committed after one host's pass reaches the next host in the same tick."""
    e = queue_env
    e.hosts.register(
        OTHER,
        FakeWebSocket(),
        HostHelloFrame(version="test", frame_protocol_version=1, name="other-host"),
        owner=None,
        registered_with_managed_token=True,
    )
    stale = child(e)
    kept = child(e)
    late = []

    def counted(workspace, host, count):
        if host == HOST:
            assert e.store.compare_and_set_label(stale.id, LABEL, f"queued@{HOST}", None)
            late.append(child(e, marker=f"queued@{OTHER}", host=OTHER))

    hub = SimpleNamespace(
        host_load_keys=lambda: [(0, HOST), (0, OTHER)],
        set_queued_children=Mock(side_effect=counted),
        queue_enabled=lambda workspace: False,
        host_load=lambda *a: {"level": "normal"},
    )
    start = AsyncMock()
    monkeypatch.setattr(e.queue, "_start", start)
    await e.queue.tick(hub, e.app)
    await asyncio.gather(*list(e.queue._tasks.values()))
    assert hub.set_queued_children.call_args_list == [((0, HOST, 2),), ((0, OTHER, 1),)]
    assert {call.args[1].id for call in start.await_args_list} == {kept.id, late[0].id}
    assert held_host(e.store.get_conversation(late[0].id)) is None


@pytest.mark.asyncio
async def test_tick_reads_and_counts_each_workspace_separately(queue_env, monkeypatch):
    """The same host id in two workspaces gets its own read and its own count."""
    from omnigent.db.db_models import current_workspace_id, workspace_scope

    e = queue_env
    child(e)
    with workspace_scope(42):
        parent = e.store.create_conversation(
            host_id=HOST, workspace="/opt/work/project", runner_id=RUNNER
        )
        for _ in range(2):
            e.store.create_conversation(
                parent_conversation_id=parent.id,
                kind="sub_agent",
                host_id=HOST,
                workspace="/opt/work/project",
                runner_id=RUNNER,
                labels={LABEL: f"queued@{HOST}"},
            )
    read_in = []
    rows = e.queue._rows

    def scoped_rows():
        read_in.append(current_workspace_id())
        return rows()

    monkeypatch.setattr(e.queue, "_rows", scoped_rows)
    hub = SimpleNamespace(
        host_load_keys=lambda: [(0, HOST), (42, HOST)],
        set_queued_children=Mock(),
        queue_enabled=lambda workspace: True,
        host_load=lambda *a: {"level": "new_session_hold"},
    )
    await e.queue.tick(hub, e.app)
    assert read_in == [0, 42]
    assert hub.set_queued_children.call_args_list == [((0, HOST, 1),), ((42, HOST, 2),)]
    assert e.queue._tasks == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "placement", ["inherited", "explicit", "cross", "bundle", "cancel-before-save"]
)
async def test_agent_create_held_without_notify_or_launch_and_first_inputs_pending(
    client, app, db_uri, monkeypatch, placement
):
    """T14,T15/G01–G05,G23–G26: real create, event, snapshot and registration consumers."""
    store = SqlAlchemyConversationStore(db_uri)
    agent = await create_test_agent(client, name="load-parent")
    parent = store.create_conversation(
        agent_id=agent["id"], host_id=HOST, workspace="/opt/work/project", runner_id=RUNNER
    )
    hub = SimpleNamespace(
        queue_enabled=lambda workspace: True,
        host_load=lambda *args: {
            "level": "new_session_hold",
            "load_per_core": 6,
            "lines": {"heavy": 4, "new_session": 5},
        },
    )
    app.state.system_status = hub
    app.state.host_store = HostStore(db_uri)
    app.state.host_store.upsert_on_connect(HOST, "parent-host", "local")
    app.state.host_store.upsert_on_connect(OTHER, "other-host", "local")
    monkeypatch.setattr(
        orchestration, "_validate_session_workspace", AsyncMock(return_value="/opt/work/project")
    )
    notify = AsyncMock(return_value=None)
    monkeypatch.setattr(sessions, "_get_runner_client", notify)
    monkeypatch.setattr(
        "omnigent.server.routes._host_launch.resolve_host_launch",
        Mock(side_effect=AssertionError("held create launched a host")),
    )
    app.state.runner_session_initializer.initialize = AsyncMock()
    headers = {"X-Omnigent-Create-Origin": "agent"}
    body = {"reasoning_effort": "high", "agent_id": agent["id"], "parent_session_id": parent.id}
    if placement == "cancel-before-save":
        original_enqueue = app.state.host_load_inputs.enqueue

        async def cancel_before_save(session_id, item, **kwargs):
            cancelled = await app.state.host_load_queue.cancel_hold(session_id)
            assert cancelled == {"cancelled": True, "state": "cancelled"}
            return await original_enqueue(session_id, item, **kwargs)

        monkeypatch.setattr(app.state.host_load_inputs, "enqueue", cancel_before_save)
    if placement in {"explicit", "cross"}:
        body.update(host_id=OTHER if placement == "cross" else HOST, workspace="/opt/work/project")
    if placement == "bundle":
        body.pop("agent_id")
        response = await client.post(
            "/v1/sessions",
            data={"metadata": json.dumps(body)},
            files={
                "bundle": ("agent.tar.gz", build_agent_bundle("load-child"), "application/gzip")
            },
            headers=headers,
        )
    else:
        body["initial_items"] = [MESSAGE]
        response = await client.post("/v1/sessions", json=body, headers=headers)
    assert response.status_code == 201, response.text
    data = response.json()
    session_id = data.get("id") or data["session_id"]
    if placement == "cancel-before-save":
        row = store.get_conversation(session_id)
        assert row is not None and held_host(row) is None
        assert not store.list_pending_inputs(session_id)
        assert json.loads(row.labels["omnigent.initial_message"]) == {"status": "cancelled"}
        app.state.runner_session_initializer.initialize.assert_not_awaited()
        return
    target = OTHER if placement == "cross" else HOST
    assert data["labels"][LABEL] == f"queued@{target}"
    assert data["startup"]["status"] == "queued"
    app.state.runner_session_initializer.initialize.assert_not_awaited()
    assert len(store.list_pending_inputs(session_id)) == (0 if placement == "bundle" else 1)
    posted = await client.post(
        f"/v1/sessions/{session_id}/events",
        json={
            **MESSAGE,
            "data": {"role": "user", "content": [{"type": "input_text", "text": "later"}]},
        },
    )
    assert posted.status_code == 202, posted.text
    assert posted.json()["queued"]
    snapshot = await client.get(f"/v1/sessions/{session_id}")
    assert snapshot.status_code == 200, snapshot.text
    assert snapshot.json()["startup_hold"]["host_id"] == target
    from omnigent.runner import subagent_work, tool_dispatch

    tool_data = {**data, "id": session_id}
    try:
        result = json.loads(
            await tool_dispatch._complete_created_session(
                tool_data,
                server_client=client,
                conversation_id=parent.id,
                agent_id=data["agent_id"],
                title="held",
                publish_event=None,
                message="tool first message",
            )
        )
        assert result["initial_message"] == {"status": "queued", "reason": "host_load"}
        assert result["startup"]["status"] == "queued"
        info = await tool_dispatch._session_info_item(
            session_id, client, include_host_readiness=False
        )
        assert info["startup_hold"]["host_id"] == target
    finally:
        subagent_work.unregister_child_session(session_id)
        subagent_work.unregister_subagent_work(session_id)
    forged = await client.patch(
        f"/v1/sessions/{session_id}", json={"labels": {LABEL: "queued@forged"}}
    )
    assert forged.status_code == 400, forged.text
    assert not app.state.host_load_inputs._workers
    saved = store.list_pending_inputs(session_id)
    assert saved
    assert store.transition_pending_input(
        session_id, saved[0].id, expected="in_progress", status="failed"
    )
    snapshot = await client.get(f"/v1/sessions/{session_id}")
    assert snapshot.status_code == 200, snapshot.text
    assert [entry["content"] for entry in snapshot.json()["failed_inputs"]] == [
        saved[0].data.content
    ]
    assert len(snapshot.json()["pending_inputs"]) == len(saved) - 1


@pytest.mark.asyncio
@pytest.mark.parametrize("cross_host", [False, True])
async def test_release_sends_skipped_start_only_once(queue_env, monkeypatch, cross_host):
    e = queue_env
    target = OTHER if cross_host else HOST
    e.hosts.register(
        target,
        FakeWebSocket(),
        HostHelloFrame(version="test", frame_protocol_version=1, name="target-host"),
        owner=None,
    )
    row = e.store.create_conversation(
        parent_conversation_id=e.parent.id,
        kind="sub_agent",
        host_id=target,
        workspace="/opt/work/project",
        runner_id=None if cross_host else RUNNER,
        labels={LABEL: f"queued@{target}"},
    )
    client = object()
    monkeypatch.setattr(sessions, "_get_runner_client", AsyncMock(return_value=None))
    monkeypatch.setattr(sessions, "_wait_for_runner_client", AsyncMock(return_value=client))

    async def launch(conv, *args):
        e.store.set_runner_id(conv.id, RUNNER)
        return SimpleNamespace(error=None, error_code=None)

    launch_mock = AsyncMock(side_effect=launch)
    monkeypatch.setattr(sessions, "_launch_runner_on_host", launch_mock)
    initialize = AsyncMock(
        return_value=httpx.Response(
            201, request=httpx.Request("POST", "http://runner/v1/sessions")
        )
    )
    e.app.state.runner_router = None
    e.app.state.tunnel_registry = None
    e.app.state.runner_session_initializer = SimpleNamespace(initialize=initialize)
    await e.queue.release(e.app, row.id, target)
    await e.queue.release(e.app, row.id, target)
    assert launch_mock.await_count == int(cross_host)
    assert initialize.await_count == 1


@pytest.mark.asyncio
async def test_human_unknown_and_queue_disabled_creates_are_not_held(
    client, app, db_uri, monkeypatch
):
    store = SqlAlchemyConversationStore(db_uri)
    agent = await create_test_agent(client, name="normal-parent")
    parent = store.create_conversation(
        agent_id=agent["id"], host_id=HOST, workspace="/opt/work/project"
    )
    for origin, enabled, level in [
        ("human", True, "new_session_hold"),
        ("agent", True, "unknown"),
        ("agent", False, "new_session_hold"),
    ]:
        app.state.system_status = SimpleNamespace(
            queue_enabled=lambda workspace, enabled=enabled: enabled,
            host_load=lambda *a, level=level: {
                "level": level,
                "load_per_core": None,
                "lines": {"heavy": 4, "new_session": 5},
            },
        )
        result = await client.post(
            "/v1/sessions",
            json={
                "reasoning_effort": "high",
                "agent_id": agent["id"],
                "parent_session_id": parent.id,
            },
            headers={"X-Omnigent-Create-Origin": origin},
        )
        assert result.status_code == 201, result.text
        assert LABEL not in result.json()["labels"]


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
async def test_input_saved_before_unhold_is_caught_by_final_drain(queue_env, monkeypatch, cancel):
    from omnigent.entities import NewConversationItem
    from omnigent.entities.conversation import MessageData
    from omnigent.stores.conversation_store import PENDING_INPUT_RESPONSE_ID

    e = queue_env
    row = child(e, host=None)
    delivered = []
    monkeypatch.setattr(e.queue, "_start", AsyncMock())
    original = e.store.mutate_label_group
    loop = asyncio.get_running_loop()

    def save_then_delete(session_id, prefix, change):
        labels = {
            k: v
            for k, v in e.store.get_conversation(session_id).labels.items()
            if k.startswith(prefix)
        }
        if LABEL in change(labels).deletes:
            if cancel:
                loop.call_soon_threadsafe(task.cancel)
            e.store.append(
                session_id,
                [
                    NewConversationItem(
                        type="message",
                        response_id=PENDING_INPUT_RESPONSE_ID,
                        status="in_progress",
                        data=MessageData(
                            role="user", content=[{"type": "input_text", "text": "before delete"}]
                        ),
                    )
                ],
                while_label=LABEL,
            )
        return original(session_id, prefix, change)

    async def dispatch(context, session_id, event):
        assert held_host(e.store.get_conversation(session_id)) is None
        assert await context.claim(e.store, session_id)
        delivered.append(event.data["content"][0]["text"])
        return {}

    e.inputs.dispatch = dispatch
    monkeypatch.setattr(e.store, "mutate_label_group", save_then_delete)
    task = asyncio.create_task(e.queue.release(e.app, row.id, HOST))
    if cancel:
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        assert await task
    assert not await e.queue.release(e.app, row.id, HOST)
    assert delivered == ["before delete"]
    assert not e.store.list_pending_inputs(row.id)


@pytest.mark.asyncio
@pytest.mark.parametrize("read_held", [False, True])
async def test_event_after_unhold_waits_for_older_final_drain(
    client, app, db_uri, monkeypatch, read_held
):
    from omnigent.entities import NewConversationItem
    from omnigent.entities.conversation import MessageData
    from omnigent.stores.conversation_store import PENDING_INPUT_RESPONSE_ID
    from tests.server.integration.test_sessions_web_send_stable_id import _stub_runner

    store = SqlAlchemyConversationStore(db_uri)
    agent = await create_test_agent(client, name="late-save")
    parent = store.create_conversation(agent_id=agent["id"])
    row = store.create_conversation(
        agent_id=agent["id"],
        parent_conversation_id=parent.id,
        kind="sub_agent",
        labels={LABEL: f"queued@{HOST}"},
    )
    app.state.startup_inputs = None
    inputs = app.state.host_load_inputs
    enqueue_entered, enqueue_proceed = asyncio.Event(), asyncio.Event()
    final_entered, final_proceed, gate_entered = asyncio.Event(), asyncio.Event(), asyncio.Event()
    enqueue, drain, barrier = inputs.enqueue, inputs.deliver_session, inputs.session_barrier
    original_mutation = store.mutate_label_group
    forwarded = []

    async def delayed_enqueue(*args, **kwargs):
        enqueue_entered.set()
        await enqueue_proceed.wait()
        return await enqueue(*args, **kwargs)

    drain_calls = 0

    async def delayed_drain(*args):
        nonlocal drain_calls
        drain_calls += 1
        if drain_calls == 2:
            final_entered.set()
            await final_proceed.wait()
        return await drain(*args)

    @asynccontextmanager
    async def observed_barrier(session_id):
        if held_host(store.get_conversation(session_id)) is None:
            gate_entered.set()
        async with barrier(session_id):
            yield

    def save_then_delete(session_id, prefix, change):
        labels = {
            k: v
            for k, v in store.get_conversation(session_id).labels.items()
            if k.startswith(prefix)
        }
        if LABEL in change(labels).deletes:
            store.append(
                session_id,
                [
                    NewConversationItem(
                        type="message",
                        response_id=PENDING_INPUT_RESPONSE_ID,
                        status="in_progress",
                        data=MessageData(
                            role="user", content=[{"type": "input_text", "text": "older"}]
                        ),
                    )
                ],
                while_label=LABEL,
            )
        return original_mutation(session_id, prefix, change)

    async def dispatch(context, session_id, event):
        assert await context.claim(store, session_id)
        forwarded.append({"type": event.type, **event.data})
        return {}

    monkeypatch.setattr(inputs, "enqueue", delayed_enqueue)
    monkeypatch.setattr(inputs, "deliver_session", delayed_drain)
    monkeypatch.setattr(inputs, "session_barrier", observed_barrier)
    monkeypatch.setattr(store, "mutate_label_group", save_then_delete)
    # The queue and event route share the store instance through the app.
    monkeypatch.setattr(app.state.host_load_queue, "conversations", store)
    monkeypatch.setattr(app.state.host_load_queue, "_start", AsyncMock())
    inputs.dispatch = dispatch
    runner = _stub_runner(monkeypatch, forwarded)
    request_task = release_task = None
    try:
        if read_held:
            request_task = asyncio.create_task(
                client.post(f"/v1/sessions/{row.id}/events", json=MESSAGE)
            )
            await asyncio.wait_for(enqueue_entered.wait(), 5)
        release_task = asyncio.create_task(app.state.host_load_queue.release(app, row.id, HOST))
        await asyncio.wait_for(final_entered.wait(), 5)
        assert not held_host(store.get_conversation(row.id))
        if request_task is None:
            request_task = asyncio.create_task(
                client.post(f"/v1/sessions/{row.id}/events", json=MESSAGE)
            )
        enqueue_proceed.set()
        await asyncio.wait_for(gate_entered.wait(), 5)
        assert not request_task.done()
        assert forwarded == []
        final_proceed.set()
        await asyncio.wait_for(release_task, 5)
        result = await asyncio.wait_for(request_task, 5)
        assert result.status_code == 202, result.text
        assert [
            event["content"][0]["text"] for event in forwarded if event.get("type") == "message"
        ] == ["older", "first"]
        assert not store.list_pending_inputs(row.id)
    finally:
        enqueue_proceed.set()
        final_proceed.set()
        await asyncio.gather(
            *(task for task in (request_task, release_task) if task), return_exceptions=True
        )
        await runner.aclose()


@pytest.mark.asyncio
async def test_model_wake_keeps_the_entry_guard(queue_env):
    from omnigent.server.routes.sessions.routes_core import _wake_runner_for_model_change

    e = queue_env
    row = child(e)
    with pytest.raises(OmnigentError, match="queued"):
        await _wake_runner_for_model_change(Mock(), row, e.store, None)


def test_direct_host_launch_resolver_requires_unheld_row(queue_env, db_uri):
    from omnigent.server.routes._host_launch import resolve_host_launch

    e = queue_env
    row = child(e)
    hosts = HostStore(db_uri)
    hosts.upsert_on_connect(HOST, "resolve-host", "local")
    args = {
        "user_id": None,
        "host_id": HOST,
        "session_id": row.id,
        "host_store": hosts,
        "host_registry": e.hosts,
        "conversation_store": e.store,
        "permission_store": None,
    }
    with pytest.raises(OmnigentError, match="queued"):
        resolve_host_launch(**args)
    e.store.delete_label(row.id, LABEL)
    assert resolve_host_launch(**args).conv.id == row.id


@pytest.mark.asyncio
async def test_human_child_notifies_existing_runner_at_high_load(client, app, db_uri, monkeypatch):
    store = SqlAlchemyConversationStore(db_uri)
    agent = await create_test_agent(client, name="human-start")
    parent = store.create_conversation(
        agent_id=agent["id"], runner_id=RUNNER, host_id=HOST, workspace="/opt/work/project"
    )
    app.state.system_status = SimpleNamespace(
        queue_enabled=lambda workspace: True, host_load=lambda *args: {"level": "new_session_hold"}
    )
    monkeypatch.setattr(sessions, "_get_runner_client", AsyncMock(return_value=object()))
    initialize = AsyncMock()
    app.state.runner_session_initializer.initialize = initialize
    result = await client.post(
        "/v1/sessions", json={"agent_id": agent["id"], "parent_session_id": parent.id}
    )
    assert result.status_code == 201, result.text
    assert LABEL not in result.json()["labels"]
    initialize.assert_awaited_once()


@pytest.mark.asyncio
async def test_stale_releasing_is_retried_and_connection_replacement_is_fenced(
    queue_env, monkeypatch
):
    e = queue_env
    stale = child(e, marker=f"releasing@{HOST}@1")
    start = AsyncMock()
    monkeypatch.setattr(e.queue, "_start", start)
    await e.queue.release(e.app, stale.id, HOST)
    assert held_host(e.store.get_conversation(stale.id)) is None
    start.assert_awaited_once()
    queued = child(e)
    e.hosts.register(
        HOST,
        FakeWebSocket(),
        HostHelloFrame(version="test", frame_protocol_version=1, name="replacement"),
        owner=None,
    )
    await e.queue._release_host(e.app, 0, HOST, [queued], e.connection)
    assert held_host(e.store.get_conversation(queued.id)) == HOST
    start.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["pool_full", "host_load"])
async def test_held_create_first_message_queued_and_delivered_once_on_release(
    client, app, db_uri, monkeypatch, reason
):
    """Both pool_full and host_load holds queue the first child message and deliver once."""
    from omnigent.runner import subagent_work, tool_dispatch
    from omnigent.server import session_choice_runtime
    from omnigent.server.session_choice import SLOT_LABEL
    from tests.server.integration.test_sessions_web_send_stable_id import _stub_runner

    store = SqlAlchemyConversationStore(db_uri)
    agent = await create_test_agent(client, name=f"held-{reason}")
    parent = store.create_conversation(
        agent_id=agent["id"], host_id=HOST, workspace="/opt/work/project", runner_id=RUNNER
    )
    labels = (
        {
            SLOT_LABEL: f"queued@{HOST}@p0",
            "omnigent.initial_message": json.dumps({"status": "queued", "reason": "pool_full"}),
        }
        if reason == "pool_full"
        else {
            LABEL: f"queued@{HOST}",
            "omnigent.initial_message": json.dumps({"status": "queued", "reason": "host_load"}),
        }
    )
    child_row = store.create_conversation(
        agent_id=agent["id"],
        parent_conversation_id=parent.id,
        kind="sub_agent",
        host_id=HOST,
        workspace="/opt/work/project",
        runner_id=RUNNER,
        labels=labels,
    )
    app.state.startup_inputs = None
    monkeypatch.setattr(app.state.host_load_queue, "conversations", store)
    monkeypatch.setattr(app.state.host_load_queue, "_start", AsyncMock())
    monkeypatch.setattr(
        session_choice_runtime,
        "plan_release_choice",
        AsyncMock(
            return_value=session_choice_runtime.ChoiceReleasePlan(
                action="admit",
                marker=f"queued@{HOST}@p0",
                next_slot_value=f"releasing@{HOST}@p0@1",
                pool="p0",
            )
        ),
    )
    forwarded: list[dict] = []
    runner = _stub_runner(monkeypatch, forwarded)
    monkeypatch.setattr(sessions, "_get_runner_client", AsyncMock(return_value=runner))
    monkeypatch.setattr(
        "omnigent.server.routes.sessions.routes_events._ensure_runner_session_initialized",
        AsyncMock(return_value=True),
    )
    monkeypatch.setattr(
        "omnigent.server.routes.sessions.routes_events._ensure_runner_relay_ready",
        AsyncMock(),
    )

    tool_data = {
        "id": child_row.id,
        "agent_id": agent["id"],
        "agent_name": agent["name"],
        "status": "idle",
        "host_id": HOST,
        "workspace": "/opt/work/project",
        "startup": {"status": "queued", "reason": reason},
        "startup_hold": {"reason": reason, "host_id": HOST, "since": 1},
    }
    try:
        completed = json.loads(
            await tool_dispatch._complete_created_session(
                tool_data,
                server_client=client,
                conversation_id=parent.id,
                agent_id=agent["id"],
                title="held-child",
                publish_event=None,
                message="held first message",
            )
        )
        assert completed["initial_message"] == {"status": "queued", "reason": reason}
        work_entry = subagent_work.get_subagent_work(child_row.id)
        assert work_entry is not None
        assert work_entry.status not in {"failed", "completed", "cancelled", "stopped", "killed"}
        assert len(store.list_pending_inputs(child_row.id)) == 1
        assert forwarded == []

        await app.state.host_load_queue.release(app, child_row.id, HOST)
        await app.state.host_load_queue.release(app, child_row.id, HOST)
        delivered_texts = [
            event["content"][0]["text"] for event in forwarded if event.get("type") == "message"
        ]
        assert delivered_texts == ["held first message"]
        assert not store.list_pending_inputs(child_row.id)
        updated = store.get_conversation(child_row.id)
        assert updated is not None
        assert json.loads(updated.labels["omnigent.initial_message"]) == {"status": "sent"}
    finally:
        subagent_work.unregister_child_session(child_row.id)
        subagent_work.unregister_subagent_work(child_row.id)
        await runner.aclose()


@pytest.mark.asyncio
async def test_pool_full_event_matching_value_retries_after_admitted_release_race(
    client, app, db_uri, monkeypatch
):
    """If pool_full SLOT_LABEL moves to admitted@ mid-POST, append must retry and dispatch."""
    from omnigent.server import session_choice_runtime
    from omnigent.server.session_choice import SLOT_LABEL
    from tests.server.integration.test_sessions_web_send_stable_id import _stub_runner

    store = SqlAlchemyConversationStore(db_uri)
    agent = await create_test_agent(client, name="pool-race")
    parent = store.create_conversation(
        agent_id=agent["id"], host_id=HOST, workspace="/opt/work/project", runner_id=RUNNER
    )
    child_row = store.create_conversation(
        agent_id=agent["id"],
        parent_conversation_id=parent.id,
        kind="sub_agent",
        host_id=HOST,
        workspace="/opt/work/project",
        runner_id=RUNNER,
        labels={SLOT_LABEL: f"queued@{HOST}@p0"},
    )
    app.state.startup_inputs = None
    monkeypatch.setattr(app.state.host_load_queue, "conversations", store)
    monkeypatch.setattr(app.state.host_load_queue, "_start", AsyncMock())
    monkeypatch.setattr(
        session_choice_runtime,
        "plan_release_choice",
        AsyncMock(
            return_value=session_choice_runtime.ChoiceReleasePlan(
                action="admit",
                marker=f"queued@{HOST}@p0",
                next_slot_value=f"releasing@{HOST}@p0@1",
                pool="p0",
            )
        ),
    )
    forwarded: list[dict] = []
    runner = _stub_runner(monkeypatch, forwarded)
    monkeypatch.setattr(
        "omnigent.server.routes.sessions.routes_events._ensure_runner_session_initialized",
        AsyncMock(return_value=True),
    )
    monkeypatch.setattr(
        "omnigent.server.routes.sessions.routes_events._ensure_runner_relay_ready",
        AsyncMock(),
    )

    inputs = app.state.host_load_inputs
    real_enqueue = inputs.enqueue
    enqueue_entered, enqueue_proceed = asyncio.Event(), asyncio.Event()

    async def paused_enqueue(*args, **kwargs):
        enqueue_entered.set()
        await enqueue_proceed.wait()
        return await real_enqueue(*args, **kwargs)

    monkeypatch.setattr(inputs, "enqueue", paused_enqueue)
    post_task = None
    try:
        post_task = asyncio.create_task(
            client.post(f"/v1/sessions/{child_row.id}/events", json=MESSAGE)
        )
        await asyncio.wait_for(enqueue_entered.wait(), 5)
        await app.state.host_load_queue.release(app, child_row.id, HOST)
        enqueue_proceed.set()
        resp = await asyncio.wait_for(post_task, 5)
        assert resp.status_code == 202, resp.text
        assert [
            event["content"][0]["text"] for event in forwarded if event.get("type") == "message"
        ] == ["first"]
        assert not store.list_pending_inputs(child_row.id)
    finally:
        enqueue_proceed.set()
        if post_task is not None and not post_task.done():
            await asyncio.gather(post_task, return_exceptions=True)
        await runner.aclose()


@pytest.mark.asyncio
async def test_release_skips_failed_first_input_without_marking_initial_message_sent(
    queue_env, monkeypatch
):
    """A rejected first pending input stays unsent across hold release."""
    from omnigent.entities import NewConversationItem
    from omnigent.entities.conversation import MessageData
    from omnigent.server.session_choice import SLOT_LABEL
    from omnigent.stores.conversation_store import PENDING_INPUT_RESPONSE_ID

    e = queue_env
    row = e.store.create_conversation(
        parent_conversation_id=e.parent.id,
        kind="sub_agent",
        host_id=HOST,
        workspace="/opt/work/project",
        labels={
            SLOT_LABEL: f"queued@{HOST}@p0",
            "omnigent.initial_message": json.dumps({"status": "queued", "reason": "pool_full"}),
        },
    )
    saved = e.store.append(
        row.id,
        [
            NewConversationItem(
                type="message",
                response_id=PENDING_INPUT_RESPONSE_ID,
                status="failed",
                data=MessageData(role="user", content=[{"type": "input_text", "text": "bad"}]),
            ),
            NewConversationItem(
                type="message",
                response_id=PENDING_INPUT_RESPONSE_ID,
                status="in_progress",
                data=MessageData(role="user", content=[{"type": "input_text", "text": "other"}]),
            ),
        ],
    )
    e.store.set_labels(row.id, {"omnigent.initial_input_id": saved[0].id})
    monkeypatch.setattr(e.queue, "_start", AsyncMock())
    from omnigent.server.session_choice_runtime import ChoiceReleasePlan

    monkeypatch.setattr(
        "omnigent.server.session_choice_runtime.plan_release_choice",
        AsyncMock(
            return_value=ChoiceReleasePlan(
                action="admit",
                marker=f"queued@{HOST}@p0",
                next_slot_value=f"releasing@{HOST}@p0@1",
                pool="p0",
            )
        ),
    )
    e.app.state.host_load_inputs.dispatch = AsyncMock(
        side_effect=lambda ctx, _sid, _ev: setattr(ctx, "submitted", True) or {}
    )
    await e.queue.release(e.app, row.id, HOST)
    updated = e.store.get_conversation(row.id)
    assert updated is not None
    assert json.loads(updated.labels["omnigent.initial_message"]) == {
        "status": "queued",
        "reason": "pool_full",
    }


@pytest.mark.asyncio
async def test_release_promotes_initial_message_even_with_unrelated_failed_input(
    queue_env, monkeypatch
):
    """Unrelated failed inputs must not block promotion when create's tracked input succeeds."""
    from omnigent.entities import NewConversationItem
    from omnigent.entities.conversation import MessageData
    from omnigent.server.session_choice import SLOT_LABEL
    from omnigent.stores.conversation_store import PENDING_INPUT_RESPONSE_ID

    e = queue_env
    row = e.store.create_conversation(
        parent_conversation_id=e.parent.id,
        kind="sub_agent",
        host_id=HOST,
        workspace="/opt/work/project",
        labels={
            SLOT_LABEL: f"queued@{HOST}@p0",
            "omnigent.initial_message": json.dumps({"status": "queued", "reason": "pool_full"}),
        },
    )
    saved = e.store.append(
        row.id,
        [
            NewConversationItem(
                type="message",
                response_id=PENDING_INPUT_RESPONSE_ID,
                status="in_progress",
                data=MessageData(role="user", content=[{"type": "input_text", "text": "first"}]),
            ),
            NewConversationItem(
                type="message",
                response_id=PENDING_INPUT_RESPONSE_ID,
                status="failed",
                data=MessageData(role="user", content=[{"type": "input_text", "text": "other"}]),
            ),
        ],
    )
    e.store.set_labels(row.id, {"omnigent.initial_input_id": saved[0].id})
    monkeypatch.setattr(e.queue, "_start", AsyncMock())
    from omnigent.server.session_choice_runtime import ChoiceReleasePlan

    monkeypatch.setattr(
        "omnigent.server.session_choice_runtime.plan_release_choice",
        AsyncMock(
            return_value=ChoiceReleasePlan(
                action="admit",
                marker=f"queued@{HOST}@p0",
                next_slot_value=f"releasing@{HOST}@p0@1",
                pool="p0",
            )
        ),
    )
    e.app.state.host_load_inputs.dispatch = AsyncMock(
        side_effect=lambda ctx, _sid, _ev: setattr(ctx, "submitted", True) or {}
    )
    await e.queue.release(e.app, row.id, HOST)
    updated = e.store.get_conversation(row.id)
    assert updated is not None
    assert json.loads(updated.labels["omnigent.initial_message"]) == {"status": "sent"}


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome_before_patch", ["released", "cancelled"])
async def test_finalize_queued_patch_preserves_confirmed_delivery_and_never_marks_cancelled_sent(
    client, app, db_uri, monkeypatch, outcome_before_patch
):
    """Real create finalizer: release->sent survives late queued PATCH; cancel->never sent."""
    from omnigent.runner import subagent_work, tool_dispatch
    from omnigent.server import session_choice_runtime
    from omnigent.server.session_choice import SLOT_LABEL
    from tests.server.integration.test_sessions_web_send_stable_id import _stub_runner

    store = SqlAlchemyConversationStore(db_uri)
    agent = await create_test_agent(client, name=f"finalizer-{outcome_before_patch}")
    parent = store.create_conversation(
        agent_id=agent["id"], host_id=HOST, workspace="/opt/work/project", runner_id=RUNNER
    )
    child_row = store.create_conversation(
        agent_id=agent["id"],
        parent_conversation_id=parent.id,
        kind="sub_agent",
        host_id=HOST,
        workspace="/opt/work/project",
        runner_id=RUNNER,
        labels={SLOT_LABEL: f"queued@{HOST}@p0"},
    )
    app.state.startup_inputs = None
    monkeypatch.setattr(app.state.host_load_queue, "conversations", store)
    monkeypatch.setattr(app.state.host_load_queue, "_start", AsyncMock())
    monkeypatch.setattr(
        session_choice_runtime,
        "plan_release_choice",
        AsyncMock(
            return_value=session_choice_runtime.ChoiceReleasePlan(
                action="admit",
                marker=f"queued@{HOST}@p0",
                next_slot_value=f"releasing@{HOST}@p0@1",
                pool="p0",
            )
        ),
    )
    forwarded: list[dict] = []
    runner = _stub_runner(monkeypatch, forwarded)
    monkeypatch.setattr(sessions, "_get_runner_client", AsyncMock(return_value=runner))
    monkeypatch.setattr(
        "omnigent.server.routes.sessions.routes_events._ensure_runner_session_initialized",
        AsyncMock(return_value=True),
    )
    monkeypatch.setattr(
        "omnigent.server.routes.sessions.routes_events._ensure_runner_relay_ready",
        AsyncMock(),
    )

    patch_queued_entered, patch_queued_proceed = asyncio.Event(), asyncio.Event()
    real_record = tool_dispatch._record_initial_message_outcome
    captured_outcomes: list[dict] = []

    async def paused_record(server_client, cid, outcome):
        captured_outcomes.append(outcome)
        if outcome.get("status") == "queued":
            patch_queued_entered.set()
            await patch_queued_proceed.wait()
        return await real_record(server_client, cid, outcome)

    monkeypatch.setattr(tool_dispatch, "_record_initial_message_outcome", paused_record)

    tool_data = {
        "id": child_row.id,
        "agent_id": agent["id"],
        "agent_name": agent["name"],
        "status": "idle",
        "host_id": HOST,
        "workspace": "/opt/work/project",
        "startup": {"status": "queued", "reason": "pool_full"},
        "startup_hold": {"reason": "pool_full", "host_id": HOST, "since": 1},
    }
    finalize_task = asyncio.create_task(
        tool_dispatch._finalize_created_session(
            tool_data,
            server_client=client,
            conversation_id=parent.id,
            agent_id=agent["id"],
            title="finalizer-race",
            publish_event=None,
            message="held finalizer msg",
        )
    )
    try:
        await asyncio.wait_for(patch_queued_entered.wait(), 5)
        assert len(store.list_pending_inputs(child_row.id)) == 1
        if outcome_before_patch == "released":
            await app.state.host_load_queue.release(app, child_row.id, HOST)
        else:
            store.update_conversation(child_row.id, archived=True)
            await app.state.host_load_queue.release(app, child_row.id, HOST)
        assert not store.list_pending_inputs(child_row.id)
        assert held_host(store.get_conversation(child_row.id)) is None
        patch_queued_proceed.set()
        finalized = json.loads(await asyncio.wait_for(finalize_task, 5))
        assert finalized["initial_message"] == {"status": "queued", "reason": "pool_full"}
        assert captured_outcomes == [{"status": "queued", "reason": "pool_full"}]
        updated = store.get_conversation(child_row.id)
        assert updated is not None
        persisted = json.loads(updated.labels["omnigent.initial_message"])
        if outcome_before_patch == "released":
            assert persisted == {"status": "sent"}
            assert [
                event["content"][0]["text"]
                for event in forwarded
                if event.get("type") == "message"
            ] == ["held finalizer msg"]
        else:
            assert persisted.get("status") != "sent"
            assert forwarded == []
    finally:
        patch_queued_proceed.set()
        if not finalize_task.done():
            await asyncio.gather(finalize_task, return_exceptions=True)
        subagent_work.unregister_child_session(child_row.id)
        subagent_work.unregister_subagent_work(child_row.id)
        await runner.aclose()


async def _setup_pool_full_clears_at_env(client, app, db_uri, monkeypatch, *, name, clears_at):
    from omnigent.server.auth import RESERVED_USER_LOCAL
    from omnigent.server.session_choice import state_for
    from omnigent.server.user_preferences_store import SqlAlchemyUserPreferencesStore
    from tests.server.integration.test_sessions_web_send_stable_id import _stub_runner

    store = app.state.conversation_store
    agent = await create_test_agent(client, name=name)
    parent = store.create_conversation(
        agent_id=agent["id"], host_id=HOST, workspace="/opt/work/project"
    )
    prefs = SqlAlchemyUserPreferencesStore(db_uri)
    app.state.user_preferences_store = prefs
    app.state.host_store = HostStore(db_uri)
    app.state.host_store.upsert_on_connect(HOST, "sample-host", RESERVED_USER_LOCAL)
    app.state.agent_quota_service.preferences = prefs
    app.state.host_registry.register(
        HOST,
        FakeWebSocket(),
        HostHelloFrame(version="test", frame_protocol_version=1, name="sample-host"),
        owner=RESERVED_USER_LOCAL,
        registered_with_managed_token=True,
    )
    link = {"agent": agent["id"], "model": "test-model", "meter": "pool-0"}
    settings = {
        "enabled": True,
        "workTypes": [{"id": "work", "label": "Work", "ifFull": "queue"}],
        "presets": [{"id": "p0", "name": "Choice 0", "links": [link]}],
        "hosts": {HOST: {"work": [[{"preset": "p0", "links": [link], "weight": 1}]]}},
        "limits": {"pool-0": {"maxRunning": 2}},
    }
    prefs.replace_session_choice(
        RESERVED_USER_LOCAL, settings, prefs.session_choice(RESERVED_USER_LOCAL)["revision"]
    )
    state_for(app).cooldowns[(RESERVED_USER_LOCAL, "pool-0")] = clears_at

    monkeypatch.setattr(
        orchestration, "_validate_session_workspace", AsyncMock(return_value="/opt/work/project")
    )
    forwarded: list[dict] = []
    runner = _stub_runner(monkeypatch, forwarded)
    runner_available = False

    async def get_runner(session_id, router, *, conversation=None):
        return runner if runner_available else None

    async def launch_runner(conv, *args):
        nonlocal runner_available
        runner_available = True
        store.set_runner_id(conv.id, RUNNER)
        return SimpleNamespace(error=None, error_code=None)

    monkeypatch.setattr(sessions, "_get_runner_client", get_runner)
    monkeypatch.setattr(
        sessions,
        "_wait_for_runner_client",
        AsyncMock(side_effect=lambda *args, **kwargs: runner if runner_available else None),
    )
    monkeypatch.setattr(sessions, "_launch_runner_on_host", launch_runner)
    monkeypatch.setattr(
        "omnigent.server.routes.sessions.routes_events._ensure_runner_session_initialized",
        AsyncMock(return_value=True),
    )
    monkeypatch.setattr(
        "omnigent.server.routes.sessions.routes_events._ensure_runner_relay_ready",
        AsyncMock(),
    )
    app.state.runner_session_initializer.initialize = AsyncMock(
        return_value=httpx.Response(
            201, request=httpx.Request("POST", "http://runner/v1/sessions")
        )
    )
    return store, parent, forwarded, runner


@pytest.mark.asyncio
async def test_pool_full_hold_releases_when_slot_opens_and_delivers_first_message(
    client, app, db_uri, monkeypatch
):
    """Cooldown refuses upfront and a temporary concurrency hold delivers once."""
    import time

    from omnigent.runner import subagent_work, tool_dispatch
    from omnigent.server.auth import RESERVED_USER_LOCAL
    from omnigent.server.session_choice import SLOT_LABEL, state_for

    store, parent, forwarded, runner = await _setup_pool_full_clears_at_env(
        client, app, db_uri, monkeypatch, name="clears-at-child", clears_at=time.time() + 60.0
    )
    release_gate = asyncio.Event()
    real_release = app.state.host_load_queue.release

    async def gated_release(app_arg, session_id, host, *, _scheduled_at=None):
        if _scheduled_at is not None:
            await asyncio.wait_for(release_gate.wait(), timeout=10.0)
        return await real_release(app_arg, session_id, host, _scheduled_at=_scheduled_at)

    monkeypatch.setattr(app.state.host_load_queue, "release", gated_release)
    # Cooldown must refuse immediately (409) instead of queuing a child start.
    clears_at = time.time() + 60.0
    state_for(app).cooldowns[(RESERVED_USER_LOCAL, "pool-0")] = clears_at
    refused = await client.post(
        "/v1/sessions",
        headers={"X-Omnigent-Create-Origin": "agent", "X-Omnigent-Session-Choice": "1"},
        json={"reasoning_effort": "high", "parent_session_id": parent.id, "work_type": "work"},
    )
    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"]["code"] == "session_choice_ask"
    assert refused.json()["detail"]["skipped"][0]["why"] == "cooldown"

    # Now switch to temporary concurrency (maxRunning=1 occupied by a running sibling).
    state_for(app).cooldowns.clear()
    prefs = app.state.user_preferences_store
    cfg = prefs.session_choice(RESERVED_USER_LOCAL)["settings"]
    cfg["limits"]["pool-0"] = {"maxRunning": 1}
    prefs.replace_session_choice(
        RESERVED_USER_LOCAL, cfg, prefs.session_choice(RESERVED_USER_LOCAL)["revision"]
    )
    sibling = await client.post(
        "/v1/sessions",
        headers={"X-Omnigent-Create-Origin": "agent", "X-Omnigent-Session-Choice": "1"},
        json={"reasoning_effort": "high", "parent_session_id": parent.id, "work_type": "work"},
    )
    assert sibling.status_code == 201, sibling.text
    sibling_id = sibling.json()["id"]
    store.set_runner_id(sibling_id, RUNNER)
    store.touch_runner_liveness([RUNNER], int(time.time()))
    store.set_session_live_status(sibling_id, "running")

    created = await client.post(
        "/v1/sessions",
        headers={"X-Omnigent-Create-Origin": "agent", "X-Omnigent-Session-Choice": "1"},
        json={"reasoning_effort": "high", "parent_session_id": parent.id, "work_type": "work"},
    )
    assert created.status_code == 201, created.text
    data = created.json()
    child_id = data["id"]
    assert data["startup"]["status"] == "queued"
    assert data["startup"]["reason"] == "pool_full"
    assert data["labels"][SLOT_LABEL] == f"queued@{HOST}@pool-0"

    try:
        completed = json.loads(
            await tool_dispatch._finalize_created_session(
                data,
                server_client=client,
                conversation_id=parent.id,
                agent_id=data["agent_id"],
                title="clears-at-child",
                publish_event=None,
                message="queued past busy",
            )
        )
        assert completed["initial_message"] == {"status": "queued", "reason": "pool_full"}
        assert forwarded == []
        before_release = await client.get(f"/v1/sessions/{child_id}")
        assert before_release.status_code == 200
        assert before_release.json()["startup_hold"]["reason"] == "pool_full"
        assert before_release.json()["startup_hold"]["cancellable"] is True
        release_gate.set()

        # Free sibling concurrency slot and trigger release.
        store.set_session_live_status(sibling_id, "idle")
        assert await app.state.host_load_queue.release(app, child_id, HOST)

        updated = store.get_conversation(child_id)
        assert updated is not None
        assert held_host(updated) is None
        assert updated.labels.get(SLOT_LABEL, "").startswith(f"admitted@{HOST}@pool-0@")
        assert [
            event["content"][0]["text"] for event in forwarded if event.get("type") == "message"
        ] == ["queued past busy"]
        assert json.loads(updated.labels["omnigent.initial_message"]) == {"status": "sent"}
        after_release = await client.get(f"/v1/sessions/{child_id}")
        assert after_release.status_code == 200
        assert after_release.json()["startup_hold"] is None
    finally:
        subagent_work.unregister_child_session(child_id)
        subagent_work.unregister_subagent_work(child_id)
        await runner.aclose()


@pytest.mark.asyncio
async def test_pool_full_hold_cancels_when_cooldown_begins(client, app, db_uri, monkeypatch):
    """Cooldown beginning after a concurrency hold drops the queued input."""
    import time

    from omnigent.runner import subagent_work, tool_dispatch
    from omnigent.server.auth import RESERVED_USER_LOCAL
    from omnigent.server.host_load_queue import INITIAL_INPUT_ID_LABEL
    from omnigent.server.session_choice import SLOT_LABEL, state_for
    from tests._helpers.statements import recorded_statements

    store, parent, _forwarded, runner = await _setup_pool_full_clears_at_env(
        client, app, db_uri, monkeypatch, name="clears-at-extend", clears_at=time.time() + 60.0
    )
    # Seed a concurrency-queued child, then turn its pool into cooldown -> abort_outage.
    state_for(app).cooldowns.clear()
    prefs = app.state.user_preferences_store
    cfg = prefs.session_choice(RESERVED_USER_LOCAL)["settings"]
    cfg["limits"]["pool-0"] = {"maxRunning": 1}
    prefs.replace_session_choice(
        RESERVED_USER_LOCAL, cfg, prefs.session_choice(RESERVED_USER_LOCAL)["revision"]
    )
    sibling = await client.post(
        "/v1/sessions",
        headers={"X-Omnigent-Create-Origin": "agent", "X-Omnigent-Session-Choice": "1"},
        json={"reasoning_effort": "high", "parent_session_id": parent.id, "work_type": "work"},
    )
    assert sibling.status_code == 201, sibling.text
    sibling_id = sibling.json()["id"]
    store.set_runner_id(sibling_id, RUNNER)
    store.touch_runner_liveness([RUNNER], int(time.time()))
    store.set_session_live_status(sibling_id, "running")

    created = await client.post(
        "/v1/sessions",
        headers={"X-Omnigent-Create-Origin": "agent", "X-Omnigent-Session-Choice": "1"},
        json={"reasoning_effort": "high", "parent_session_id": parent.id, "work_type": "work"},
    )
    assert created.status_code == 201, created.text
    data = created.json()
    child_id = data["id"]
    try:
        completed = json.loads(
            await tool_dispatch._finalize_created_session(
                data,
                server_client=client,
                conversation_id=parent.id,
                agent_id=data["agent_id"],
                title="clears-at-extend",
                publish_event=None,
                message="must drop on outage",
            )
        )
        assert completed["initial_message"] == {"status": "queued", "reason": "pool_full"}
        state_for(app).cooldowns[(RESERVED_USER_LOCAL, "pool-0")] = time.time() + 120.0
        assert not await app.state.host_load_queue.release(app, child_id, HOST)
        updated = store.get_conversation(child_id)
        assert updated is not None
        assert held_host(updated) is None
        assert SLOT_LABEL not in updated.labels
        assert not store.list_pending_inputs(child_id)
        assert json.loads(updated.labels["omnigent.initial_message"]) == {
            "status": "cancelled",
            "reason": "cooldown",
        }
        # A late duplicate first-input POST must still be rejected after recovery.
        state_for(app).cooldowns.clear()
        read_labels = store.get_conversation_labels
        cancellation_reads: list[str] = []

        def read_under_barrier(session_id, *, keys):
            assert app.state.host_load_inputs.session_barrier(session_id).locked()
            with recorded_statements(db_uri) as statements:
                labels = read_labels(session_id, keys=keys)
            cancellation_reads.extend(
                sql for sql in statements if sql.lstrip().startswith("SELECT")
            )
            return labels

        monkeypatch.setattr(store, "get_conversation_labels", read_under_barrier)
        replay = await client.post(
            f"/v1/sessions/{child_id}/events",
            json={
                **MESSAGE,
                "data": {**MESSAGE["data"], "stable_id": updated.labels[INITIAL_INPUT_ID_LABEL]},
            },
        )
        assert replay.status_code == 409, replay.text
        (cancellation_read,) = cancellation_reads
        assert "FROM conversation_labels" in cancellation_read
        assert "conversation_labels.key IN" in cancellation_read.replace('"', "").replace("`", "")
        # Older finalizers can lose the initial-ID PATCH but persist their dispatch stamp.
        store.delete_label(child_id, INITIAL_INPUT_ID_LABEL)
        late_patch = await client.patch(
            f"/v1/sessions/{child_id}",
            json={"labels": {"omnigent.initial_message": json.dumps({"status": "pending"})}},
        )
        assert late_patch.status_code == 200, late_patch.text
        assert json.loads(store.get_conversation(child_id).labels["omnigent.initial_message"]) == {
            "status": "cancelled",
            "reason": "cooldown",
        }
        dispatch_only_replay = await client.post(
            f"/v1/sessions/{child_id}/events",
            json={
                **MESSAGE,
                "data": {**MESSAGE["data"], "stable_id": updated.labels[INITIAL_INPUT_ID_LABEL]},
            },
        )
        assert dispatch_only_replay.status_code == 409, dispatch_only_replay.text
        assert not store.list_pending_inputs(child_id)
    finally:
        subagent_work.unregister_child_session(child_id)
        subagent_work.unregister_subagent_work(child_id)
        await runner.aclose()


@pytest.mark.asyncio
async def test_concurrent_tick_does_not_cancel_in_flight_timer_release(queue_env, monkeypatch):
    """A concurrent host tick seeing releasing@ must not cancel an active timer release."""
    import time

    e = queue_env
    row = child(e)
    start_entered = asyncio.Event()
    release_proceed = asyncio.Event()
    release_cancelled = False

    async def blocked_start(app, conv, host, was_queued):
        nonlocal release_cancelled
        start_entered.set()
        try:
            await release_proceed.wait()
        except asyncio.CancelledError:
            release_cancelled = True
            raise

    monkeypatch.setattr(e.queue, "_start", blocked_start)
    monkeypatch.setattr(e.inputs, "deliver_session", AsyncMock(return_value=0))
    from omnigent.server.session_choice_runtime import ChoiceReleasePlan

    monkeypatch.setattr(
        "omnigent.server.session_choice_runtime.plan_release_choice",
        AsyncMock(
            return_value=ChoiceReleasePlan(
                action="admit",
                marker=f"queued@{HOST}@p0",
                next_slot_value=f"releasing@{HOST}@p0@1",
                pool="p0",
            )
        ),
    )
    e.queue.schedule_release(e.app, row.id, HOST, release_at=time.time() + 0.05)
    await asyncio.wait_for(start_entered.wait(), timeout=2.0)

    hub = SimpleNamespace(
        host_load_keys=lambda: [(0, HOST)],
        set_queued_children=Mock(),
        queue_enabled=lambda _ws: False,
        host_load=lambda _ws, _host: {"level": "normal"},
    )
    await e.queue.tick(hub, e.app)
    for task in list(e.queue._tasks.values()):
        await task

    assert not release_cancelled
    # An active in-flight release must not have a spurious backoff timer armed beside it.
    assert (0, row.id) not in e.queue._timers
    release_proceed.set()
    deadline = time.time() + 2.0
    while time.time() < deadline:
        if held_host(e.store.get_conversation(row.id)) is None:
            break
        await asyncio.sleep(0.02)
    assert held_host(e.store.get_conversation(row.id)) is None
    await e.queue.shutdown()


@pytest.mark.asyncio
async def test_shutdown_cancels_and_awaits_in_flight_timer_release(queue_env, monkeypatch):
    """shutdown() cancels and awaits a timer release already inside _start()."""
    import time

    e = queue_env
    row = child(e)
    start_entered = asyncio.Event()
    release_proceed = asyncio.Event()
    start_done = False

    async def blocked_start(app, conv, host, was_queued):
        nonlocal start_done
        start_entered.set()
        try:
            await release_proceed.wait()
        finally:
            start_done = True

    monkeypatch.setattr(e.queue, "_start", blocked_start)
    from omnigent.server.session_choice_runtime import ChoiceReleasePlan

    monkeypatch.setattr(
        "omnigent.server.session_choice_runtime.plan_release_choice",
        AsyncMock(
            return_value=ChoiceReleasePlan(
                action="admit",
                marker=f"queued@{HOST}@p0",
                next_slot_value=f"releasing@{HOST}@p0@1",
                pool="p0",
            )
        ),
    )
    e.queue.schedule_release(e.app, row.id, HOST, release_at=time.time() + 0.05)
    await asyncio.wait_for(start_entered.wait(), timeout=2.0)

    await e.queue.shutdown()
    assert start_done


@pytest.mark.asyncio
async def test_tick_host_deduplicates_concurrent_calls(queue_env, monkeypatch):
    """Concurrent tick_host calls do not overlap _rows scans or spawn duplicate drains."""
    import threading

    e = queue_env
    row = child(e)
    rows_entered = threading.Event()
    rows_allow = threading.Event()
    rows_calls = 0

    def slow_rows():
        nonlocal rows_calls
        rows_calls += 1
        rows_entered.set()
        rows_allow.wait(timeout=2.0)
        return [row]

    release_host_calls = 0

    async def fake_release_host(*args, **kwargs):
        nonlocal release_host_calls
        release_host_calls += 1

    monkeypatch.setattr(e.queue, "_rows", slow_rows)
    monkeypatch.setattr(e.queue, "_release_host", fake_release_host)
    hub = SimpleNamespace(
        set_queued_children=Mock(),
        queue_enabled=lambda _ws: False,
        host_load=lambda _ws, _host: {"level": "normal"},
    )

    t1 = asyncio.create_task(e.queue.tick_host(hub, e.app, 0, HOST))
    assert await asyncio.to_thread(rows_entered.wait, 2.0)
    t2 = asyncio.create_task(e.queue.tick_host(hub, e.app, 0, HOST))
    await asyncio.sleep(0.05)
    rows_allow.set()
    await asyncio.gather(t1, t2)
    for task in list(e.queue._tasks.values()):
        await task

    assert rows_calls == 1
    assert release_host_calls == 1
    assert (0, HOST) not in e.queue._tasks


@pytest.mark.asyncio
async def test_release_captures_live_failure_deadline_from_release_choice(
    client, app, db_uri, monkeypatch
):
    """A pure busy hold retries at the live slot deadline despite unrelated route holds."""
    import time

    from omnigent.server.auth import RESERVED_USER_LOCAL
    from omnigent.server.session_choice import SLOT_LABEL, provider_route, state_for
    from omnigent.server.session_choice_runtime import release_choice_retry_at
    from omnigent.stores.usage_snapshot_store import UsageSnapshotStore
    from omnigent.usage.route_holds import RouteHold

    store, parent, _forwarded, runner = await _setup_pool_full_clears_at_env(
        client,
        app,
        db_uri,
        monkeypatch,
        name="clears-at-live-failure",
        clears_at=time.time() + 60.0,
    )
    try:
        state_for(app).cooldowns.clear()
        prefs = app.state.user_preferences_store
        cfg = prefs.session_choice(RESERVED_USER_LOCAL)["settings"]
        cfg["limits"]["pool-0"] = {"maxRunning": 1}
        prefs.replace_session_choice(
            RESERVED_USER_LOCAL, cfg, prefs.session_choice(RESERVED_USER_LOCAL)["revision"]
        )
        sibling = await client.post(
            "/v1/sessions",
            headers={"X-Omnigent-Create-Origin": "agent", "X-Omnigent-Session-Choice": "1"},
            json={"reasoning_effort": "high", "parent_session_id": parent.id, "work_type": "work"},
        )
        assert sibling.status_code == 201
        sib_id = sibling.json()["id"]
        store.set_runner_id(sib_id, RUNNER)
        store.touch_runner_liveness([RUNNER], int(time.time()))
        store.set_session_live_status(sib_id, "running")
        admitted_ts = time.time() - 5.0
        store.set_labels(sib_id, {SLOT_LABEL: f"admitted@{HOST}@pool-0@{admitted_ts}"})

        created = await client.post(
            "/v1/sessions",
            headers={"X-Omnigent-Create-Origin": "agent", "X-Omnigent-Session-Choice": "1"},
            json={"reasoning_effort": "high", "parent_session_id": parent.id, "work_type": "work"},
        )
        assert created.status_code == 201
        child_id = created.json()["id"]
        assert state_for(app).route_holds.record(
            RESERVED_USER_LOCAL,
            RouteHold(
                route=provider_route("d" * 32, "e" * 32, None),
                state="limited",
                until=admitted_ts + 600,
                observed_at=admitted_ts,
            ),
            UsageSnapshotStore(db_uri),
        )
        queued = store.get_conversation(child_id)
        assert queued is not None
        assert release_choice_retry_at(app, queued, HOST, now=admitted_ts + 5) is None
        app.state.host_load_queue._cancel_timer(0, child_id)
        assert not await app.state.host_load_queue.release(app, child_id, HOST)
        scheduled = app.state.host_load_queue._timers.get((0, child_id))
        assert scheduled is not None
        assert scheduled[0] == pytest.approx(admitted_ts + 120.0, abs=2.0)
    finally:
        await app.state.host_load_queue.shutdown()
        await runner.aclose()


@pytest.mark.asyncio
async def test_release_timeout_preserves_releasing_marker_and_fences_duplicate_release(
    client, app, db_uri, monkeypatch
):
    """A TimeoutError during _start keeps releasing@ and arms a jittered backoff timer."""
    import time

    from omnigent.server.auth import RESERVED_USER_LOCAL
    from omnigent.server.session_choice import SLOT_LABEL, state_for

    store, parent, _forwarded, runner = await _setup_pool_full_clears_at_env(
        client, app, db_uri, monkeypatch, name="clears-at-timeout", clears_at=time.time() + 60.0
    )
    try:
        state_for(app).cooldowns.clear()
        prefs = app.state.user_preferences_store
        cfg = prefs.session_choice(RESERVED_USER_LOCAL)["settings"]
        cfg["limits"]["pool-0"] = {"maxRunning": 1}
        prefs.replace_session_choice(
            RESERVED_USER_LOCAL, cfg, prefs.session_choice(RESERVED_USER_LOCAL)["revision"]
        )
        sibling = await client.post(
            "/v1/sessions",
            headers={"X-Omnigent-Create-Origin": "agent", "X-Omnigent-Session-Choice": "1"},
            json={"reasoning_effort": "high", "parent_session_id": parent.id, "work_type": "work"},
        )
        assert sibling.status_code == 201
        sib_id = sibling.json()["id"]
        store.set_runner_id(sib_id, RUNNER)
        store.touch_runner_liveness([RUNNER], int(time.time()))
        store.set_session_live_status(sib_id, "running")

        created = await client.post(
            "/v1/sessions",
            headers={"X-Omnigent-Create-Origin": "agent", "X-Omnigent-Session-Choice": "1"},
            json={"reasoning_effort": "high", "parent_session_id": parent.id, "work_type": "work"},
        )
        assert created.status_code == 201
        child_id = created.json()["id"]
        app.state.host_load_queue._cancel_timer(0, child_id)
        store.set_session_live_status(sib_id, "idle")
        monkeypatch.setattr(
            app.state.host_load_queue,
            "_start",
            AsyncMock(side_effect=TimeoutError("runner timeout")),
        )
        before = time.time()
        await app.state.host_load_queue.release(app, child_id, HOST)
        updated = store.get_conversation(child_id)
        assert updated is not None
        assert updated.labels.get(SLOT_LABEL, "").startswith(f"releasing@{HOST}@pool-0@")
        scheduled = app.state.host_load_queue._timers.get((0, child_id))
        assert scheduled is not None
        assert before + 119.0 <= scheduled[0] <= before + 185.0

        # A second release during the automatic backoff is fenced and does not
        # start the runner a second time. This is queue-level fencing only.
        assert not await app.state.host_load_queue.release(app, child_id, HOST)
        assert app.state.host_load_queue._start.await_count == 1
        assert (
            store.get_conversation(child_id)
            .labels[SLOT_LABEL]
            .startswith(f"releasing@{HOST}@pool-0@")
        )
    finally:
        await app.state.host_load_queue.shutdown()
        await runner.aclose()


@pytest.mark.asyncio
async def test_dual_hold_schedules_timer_and_archive_or_subtree_cancel_clears_it(
    client, app, db_uri, monkeypatch
):
    """Dual host_load + pool_full holds clear eagerly on archive and subtree cancel."""
    import time

    from omnigent.server.auth import RESERVED_USER_LOCAL
    from omnigent.server.session_choice import state_for

    store, parent, _forwarded, runner = await _setup_pool_full_clears_at_env(
        client,
        app,
        db_uri,
        monkeypatch,
        name="clears-at-dual-cancel",
        clears_at=time.time() + 120.0,
    )
    try:
        state_for(app).cooldowns.clear()
        prefs = app.state.user_preferences_store
        cfg = prefs.session_choice(RESERVED_USER_LOCAL)["settings"]
        cfg["limits"]["pool-0"] = {"maxRunning": 1}
        prefs.replace_session_choice(
            RESERVED_USER_LOCAL, cfg, prefs.session_choice(RESERVED_USER_LOCAL)["revision"]
        )
        sibling = await client.post(
            "/v1/sessions",
            headers={"X-Omnigent-Create-Origin": "agent", "X-Omnigent-Session-Choice": "1"},
            json={"reasoning_effort": "high", "parent_session_id": parent.id, "work_type": "work"},
        )
        assert sibling.status_code == 201
        sib_id = sibling.json()["id"]
        store.set_runner_id(sib_id, RUNNER)
        store.touch_runner_liveness([RUNNER], int(time.time()))
        store.set_session_live_status(sib_id, "running")

        resp_a = await client.post(
            "/v1/sessions",
            headers={"X-Omnigent-Create-Origin": "agent", "X-Omnigent-Session-Choice": "1"},
            json={"reasoning_effort": "high", "parent_session_id": parent.id, "work_type": "work"},
        )
        resp_b = await client.post(
            "/v1/sessions",
            headers={"X-Omnigent-Create-Origin": "agent", "X-Omnigent-Session-Choice": "1"},
            json={"reasoning_effort": "high", "parent_session_id": parent.id, "work_type": "work"},
        )
        assert resp_a.status_code == 201 and resp_b.status_code == 201
        id_a, id_b = resp_a.json()["id"], resp_b.json()["id"]
        app.state.host_load_queue._cancel_timer(0, id_a)
        app.state.host_load_queue._cancel_timer(0, id_b)
        store.set_labels(id_a, {LABEL: f"queued@{HOST}"})
        store.set_labels(id_b, {LABEL: f"queued@{HOST}"})
        app.state.host_load_queue.schedule_release(app, id_a, HOST, release_at=time.time() + 120.0)
        app.state.host_load_queue.schedule_release(app, id_b, HOST, release_at=time.time() + 120.0)
        assert (0, id_a) in app.state.host_load_queue._timers
        assert (0, id_b) in app.state.host_load_queue._timers

        # Host offline ensures only eager archive/cancel cleanup can drop the sleeping timer.
        app.state.host_registry.deregister(HOST)
        archived = await client.patch(f"/v1/sessions/{id_a}", json={"archived": True})
        assert archived.status_code == 200
        assert (0, id_a) not in app.state.host_load_queue._timers

        subtree_cancel = app.state.subtree_cancel_coordinator
        await subtree_cancel._cleanup_server_queues(
            SimpleNamespace(targets=[SimpleNamespace(target_id=id_b, parent_id=parent.id)]),
            {id_b},
        )
        assert (0, id_b) not in app.state.host_load_queue._timers
    finally:
        await app.state.host_load_queue.shutdown()
        await runner.aclose()


@pytest.mark.asyncio
async def test_cancel_hold_clears_queued_dual_hold_and_refuses_releasing(queue_env):
    """cancel_hold clears queued@ atomically across both labels and never clobbers releasing@."""
    from omnigent.server.session_choice import SLOT_LABEL

    e = queue_env
    queued_row = e.store.create_conversation(
        parent_conversation_id=e.parent.id,
        kind="sub_agent",
        host_id=HOST,
        workspace="/opt/work/project",
        labels={
            LABEL: f"queued@{HOST}",
            SLOT_LABEL: f"queued@{HOST}@pool-a",
        },
    )
    releasing_row = e.store.create_conversation(
        parent_conversation_id=e.parent.id,
        kind="sub_agent",
        host_id=HOST,
        workspace="/opt/work/project",
        labels={
            LABEL: f"releasing@{HOST}@100",
            SLOT_LABEL: f"releasing@{HOST}@pool-a@100",
        },
    )
    await e.inputs.enqueue(
        queued_row.id, SessionEventInput.model_validate(MESSAGE), user_id=None, headers=Headers()
    )
    assert e.store.list_pending_inputs(queued_row.id)
    res_q = await e.queue.cancel_hold(queued_row.id)
    assert res_q == {"cancelled": True, "state": "cancelled"}
    after_q = e.store.get_conversation(queued_row.id)
    assert after_q is not None and held_host(after_q) is None
    assert LABEL not in after_q.labels and SLOT_LABEL not in after_q.labels
    assert json.loads(after_q.labels["omnigent.initial_message"]) == {"status": "cancelled"}
    assert not e.store.list_pending_inputs(queued_row.id)

    res_r = await e.queue.cancel_hold(releasing_row.id)
    assert res_r == {"cancelled": False, "state": "releasing"}
    after_r = e.store.get_conversation(releasing_row.id)
    assert after_r is not None and LABEL in after_r.labels and SLOT_LABEL in after_r.labels


@pytest.mark.asyncio
async def test_notify_host_coalesces_bursts_and_start_rearms_releasing(queue_env, monkeypatch):
    """Multiple host wakes collapse into one tick_host call; start() rearms releasing@ timers."""
    import time

    e = queue_env
    e.store.create_conversation(
        parent_conversation_id=e.parent.id,
        kind="sub_agent",
        host_id=HOST,
        workspace="/opt/work/project",
        labels={LABEL: f"releasing@{HOST}@{time.time() - 5.0}"},
    )
    e.app.state.system_status = SimpleNamespace(
        host_load_keys=lambda: [(0, HOST)],
        set_queued_children=Mock(),
        queue_enabled=lambda _ws: False,
        host_load=lambda _ws, _host: {"level": "normal"},
    )
    tick_spy = AsyncMock()
    monkeypatch.setattr(e.queue, "tick_host", tick_spy)
    try:
        for _ in range(10):
            e.queue.notify_host(e.app, 0, HOST, reason="burst")
        await asyncio.wait_for(e.queue._wake_tasks[(0, HOST)], timeout=5)
        assert tick_spy.await_count == 1

        await e.queue.start(e.app)
        assert len(e.queue._timers) == 1
    finally:
        await e.queue.shutdown()


def _create_deferred_peer_input(
    store,
    peers,
    *,
    sender_id: str,
    receiver_id: str,
    peer_id: str,
    text: str = "peer message",
    attempt_reason: str | None = None,
    state: str = "delivering",
    handoff: bool = True,
):
    from omnigent.db.utils import now_epoch
    from omnigent.entities import SessionPeerMessage
    from omnigent.entities.conversation import (
        MessageData,
        NewConversationItem,
        PeerInputOrigin,
        StartupInputOptions,
    )
    from omnigent.server.peer_input import defer_input
    from omnigent.stores.conversation_store import PENDING_INPUT_RESPONSE_ID

    record = peers.create(
        SessionPeerMessage(
            id=peer_id,
            sender_session_id=sender_id,
            receiver_session_id=receiver_id,
            text=text,
            ref=f"ref-{peer_id[:8]}",
            state="delivering",
            reason=attempt_reason,
            expires_at=now_epoch() + 300,
        )
    )
    origin = PeerInputOrigin(
        source_id=sender_id,
        peer_id=peer_id,
        attempt_reason=attempt_reason,
    )
    item = NewConversationItem(
        type="message",
        response_id=PENDING_INPUT_RESPONSE_ID,
        status="in_progress",
        data=MessageData(
            role="user",
            content=[{"type": "input_text", "text": text}],
            startup_options=StartupInputOptions(
                producer="peer",
                peer_origin=origin.model_dump(),
            ),
        ),
    )
    [saved] = store.append(receiver_id, [item])
    if handoff:
        defer_input(peers, receiver_id, origin, saved.id)
    if state != "delivering":
        assert peers.transition(
            peer_id,
            state,
            f"deferred:{saved.id}",
            ("delivering",),
            expected_receiver_id=receiver_id,
            expected_reason=f"deferred:{saved.id}",
        )
    return saved, origin, record


@pytest.fixture
def peer_app(runtime_init: None, db_uri: str, tmp_path):
    """FastAPI app wired with a real SQLAlchemy peer message store."""
    from omnigent.runtime.agent_cache import AgentCache
    from omnigent.server.app import create_app
    from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
    from omnigent.stores.artifact_store.local import LocalArtifactStore
    from omnigent.stores.comment_store.sqlalchemy_store import SqlAlchemyCommentStore
    from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
    from omnigent.stores.peer_message_store.sqlalchemy_store import SqlAlchemyPeerMessageStore

    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    return create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
        comment_store=SqlAlchemyCommentStore(db_uri),
        peer_message_store=SqlAlchemyPeerMessageStore(db_uri),
    )


@pytest.fixture
async def peer_client(peer_app):
    """HTTP client bound directly to peer_app without spawning a harness manager."""
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=peer_app), base_url="http://test"
    ) as client:
        yield client


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["deleted", "failed"])
async def test_startup_cancel_restart_recovers_only_the_abandoned_input(peer_app, failure):
    from omnigent.db.utils import now_epoch
    from omnigent.server.peer_input import defer_pending_input
    from omnigent.server.peer_sweeper import PeerSweeper

    store = peer_app.state.conversation_store
    peers = peer_app.state.peer_message_store
    sender = store.create_conversation(title="sender")
    receiver = store.create_conversation(title="receiver")
    saved, origin, _ = _create_deferred_peer_input(
        store,
        peers,
        sender_id=sender.id,
        receiver_id=receiver.id,
        peer_id="a1" * 16,
        handoff=False,
    )
    assert await defer_pending_input(peers, store, receiver.id, origin, saved)
    # Lose the server immediately after the input transaction commits.
    if failure == "deleted":
        store.settle_pending_inputs(receiver.id, cancel=True)
    else:
        assert store.transition_pending_input(
            receiver.id, saved.id, expected="in_progress", status="failed"
        )
    live, other, _ = _create_deferred_peer_input(
        store,
        peers,
        sender_id=sender.id,
        receiver_id=receiver.id,
        peer_id="a2" * 16,
        handoff=False,
    )
    assert await defer_pending_input(peers, store, receiver.id, other, live)
    assert store.transition_pending_input(
        receiver.id, live.id, expected="in_progress", status="incomplete"
    )
    # A discussion owns its own queue, so an absent conversation item proves nothing.
    discussion, _, _ = _create_deferred_peer_input(
        store, peers, sender_id=sender.id, receiver_id=receiver.id, peer_id="a3" * 16
    )
    assert store.transition_pending_input(
        receiver.id, discussion.id, expected="in_progress", status=None
    )
    post = AsyncMock()
    dispatch = AsyncMock()
    later = now_epoch() + 150
    sweeper = PeerSweeper(
        peer_store=peers,
        conversation_store=store,
        permission_store=None,
        true_state=AsyncMock(return_value=("idle", True)),
        deliver=dispatch,
        post_event_impl=post,
        clock=lambda: later,
    )
    sweeper._app = peer_app
    await sweeper._reconcile_startup()
    await sweeper._replay_owed_notices()
    await sweeper._tick()
    cancelled = peers.get("a1" * 16)
    assert (cancelled.state, cancelled.reason) == ("failed", "cancelled")
    assert peers.get("a2" * 16).state == "delivering"
    assert peers.get("a3" * 16).state == "delivering"
    dispatch.assert_not_awaited()
    post.assert_awaited_once()
    assert post.await_args.args[1] == sender.id
    assert "receiver" in post.await_args.args[2].data["content"][0]["text"]


@pytest.mark.asyncio
async def test_startup_cancel_finishes_before_runner_notice(peer_app):
    from omnigent.db.db_models import current_workspace_id
    from omnigent.server.peer_sweeper import PeerSweeper

    store = peer_app.state.conversation_store
    peers = peer_app.state.peer_message_store
    sender = store.create_conversation(title="sender")
    receiver = store.create_conversation(title="receiver", labels={"omnigent.startup": "pending"})
    _create_deferred_peer_input(
        store, peers, sender_id=sender.id, receiver_id=receiver.id, peer_id="a4" * 16
    )
    state = AsyncMock(return_value=("idle", True))
    post = AsyncMock()
    sweeper = PeerSweeper(
        peer_store=peers,
        conversation_store=store,
        permission_store=None,
        true_state=state,
        deliver=AsyncMock(),
        post_event_impl=post,
    )
    peer_app.state.peer_sweeper = sweeper
    sweeper._app = peer_app
    startup = peer_app.state.startup_inputs
    delivery = asyncio.create_task(asyncio.Event().wait())
    startup._deliveries[current_workspace_id(), receiver.id] = delivery
    assert await startup.cancel(receiver.id, app=peer_app)
    assert delivery.cancelled()
    state.assert_not_awaited()
    post.assert_not_awaited()
    assert peers.get("a4" * 16).notice_owed_at is not None
    await sweeper._tick()
    await sweeper._tick()
    post.assert_awaited_once()
    assert peers.get("a4" * 16).notice_owed_at is None


@pytest.mark.asyncio
async def test_startup_cancel_release_yields_to_installed_subtree_fence(peer_app):
    store = peer_app.state.conversation_store
    peers = peer_app.state.peer_message_store
    assert store._conv_engine is peers._engine
    parent = store.create_conversation(host_id=HOST, workspace="/opt/work/project")
    outside = store.create_conversation(title="outside")
    receiver = store.create_conversation(
        host_id=HOST,
        workspace="/opt/work/project",
        parent_conversation_id=parent.id,
        kind="sub_agent",
        labels={LABEL: f"queued@{HOST}"},
    )
    for sender, peer_id in ((parent, "a5" * 16), (outside, "a6" * 16)):
        _create_deferred_peer_input(
            store, peers, sender_id=sender.id, receiver_id=receiver.id, peer_id=peer_id
        )
    op = store.install_subtree_cancel(parent.id).op
    assert not await peer_app.state.host_load_queue.release(peer_app, receiver.id, HOST)
    await peer_app.state.subtree_cancel_coordinator._cleanup_server_queues(
        op, {parent.id, receiver.id}
    )
    internal, external = peers.get("a5" * 16), peers.get("a6" * 16)
    assert internal.reason == external.reason == "subtree_cancelled"
    assert internal.notice_owed_at is None
    assert external.notice_owed_at is not None


@pytest.mark.asyncio
async def test_startup_cancel_restart_recovers_hard_deleted_receiver(peer_app):
    from omnigent.db.utils import now_epoch
    from omnigent.server.peer_input import defer_pending_input
    from omnigent.server.peer_sweeper import PeerSweeper

    store = peer_app.state.conversation_store
    peers = peer_app.state.peer_message_store
    sender = store.create_conversation(title="sender")
    receiver = store.create_conversation(title="gone-receiver")
    saved, origin, _ = _create_deferred_peer_input(
        store,
        peers,
        sender_id=sender.id,
        receiver_id=receiver.id,
        peer_id="a7" * 16,
        handoff=False,
    )
    assert await defer_pending_input(peers, store, receiver.id, origin, saved)
    assert await store.delete_conversation(receiver.id)

    state = AsyncMock(return_value=("busy", True))
    post = AsyncMock()
    dispatch = AsyncMock()
    later = now_epoch() + 150
    sweeper = PeerSweeper(
        peer_store=peers,
        conversation_store=store,
        permission_store=None,
        true_state=state,
        deliver=dispatch,
        post_event_impl=post,
        clock=lambda: later,
    )
    sweeper._app = peer_app
    await sweeper._reconcile_startup()
    await sweeper._replay_owed_notices()
    assert len(sweeper._parked[sender.id]) == 1

    state.return_value = ("idle", True)
    await sweeper._tick()
    await sweeper._tick()
    cancelled = peers.get("a7" * 16)
    assert (cancelled.state, cancelled.reason) == ("failed", "cancelled")
    assert cancelled.notice_owed_at is None
    dispatch.assert_not_awaited()
    post.assert_awaited_once()
    assert post.await_args.args[1] == sender.id


@pytest.mark.asyncio
async def test_abort_hold_defers_notice_flush_and_coalesces_on_tick(peer_app):
    from omnigent.server.peer_sweeper import PeerSweeper

    store = peer_app.state.conversation_store
    peers = peer_app.state.peer_message_store
    parent = store.create_conversation(host_id=HOST, workspace="/opt/work/project", title="parent")
    child_conv = store.create_conversation(
        parent_conversation_id=parent.id,
        kind="sub_agent",
        host_id=HOST,
        workspace="/opt/work/project",
        title="aborted-child",
        labels={LABEL: f"queued@{HOST}"},
    )
    peer_id = "a8" * 16
    _create_deferred_peer_input(
        store, peers, sender_id=parent.id, receiver_id=child_conv.id, peer_id=peer_id
    )
    state = AsyncMock(return_value=("idle", True))
    post = AsyncMock()
    sweeper = PeerSweeper(
        peer_store=peers,
        conversation_store=store,
        permission_store=None,
        true_state=state,
        deliver=AsyncMock(),
        post_event_impl=post,
    )
    peer_app.state.peer_sweeper = sweeper
    sweeper._app = peer_app
    aborted = await peer_app.state.host_load_queue._abort_hold(
        peer_app,
        0,
        child_conv.id,
        expected_labels={LABEL: f"queued@{HOST}"},
        cancel_reason="outage",
        parent_id=parent.id,
        notice_line="hold aborted",
    )
    assert aborted is True
    state.assert_not_awaited()
    post.assert_not_awaited()
    assert peers.get(peer_id).notice_owed_at is not None

    await sweeper._tick()
    await sweeper._tick()
    post.assert_awaited_once()
    posted_text = post.await_args.args[2].data["content"][0]["text"]
    assert peer_id in posted_text
    assert "hold aborted" in posted_text
    assert peers.get(peer_id).notice_owed_at is None


@pytest.mark.asyncio
async def test_startup_cancel_list_due_error_does_not_suppress_next_tick_and_split_db_cancel(
    peer_app, db_uri, tmp_path
):
    from omnigent.db.utils import now_epoch
    from omnigent.server.peer_input import defer_pending_input
    from omnigent.server.peer_sweeper import _RECONCILE_GRACE_S, PeerSweeper
    from omnigent.stores.peer_message_store.sqlalchemy_store import SqlAlchemyPeerMessageStore

    store = peer_app.state.conversation_store
    peers = peer_app.state.peer_message_store
    sender = store.create_conversation(title="sender")
    receiver = store.create_conversation(title="retry-receiver")
    saved, origin, _ = _create_deferred_peer_input(
        store,
        peers,
        sender_id=sender.id,
        receiver_id=receiver.id,
        peer_id="a9" * 16,
        handoff=False,
    )
    assert await defer_pending_input(peers, store, receiver.id, origin, saved)
    store.settle_pending_inputs(receiver.id, cancel=True)

    later = now_epoch() + 10
    sweeper = PeerSweeper(
        peer_store=peers,
        conversation_store=store,
        permission_store=None,
        true_state=AsyncMock(return_value=("idle", True)),
        deliver=AsyncMock(),
        post_event_impl=AsyncMock(),
        clock=lambda: later,
    )
    sweeper._app = peer_app
    orig_list_due = peers.list_due
    failed_once = False

    def flaky_list_due(states, limit):
        nonlocal failed_once
        if not failed_once and states == ("delivering",):
            failed_once = True
            raise RuntimeError("transient list_due failure")
        return orig_list_due(states, limit)

    peers.list_due = flaky_list_due
    try:
        await sweeper._tick()
        assert failed_once is True
        assert sweeper._next_startup_check == 0
        assert peers.get("a9" * 16).state == "delivering"
        await sweeper._tick()
    finally:
        peers.list_due = orig_list_due
    assert sweeper._next_startup_check == later + _RECONCILE_GRACE_S
    assert (peers.get("a9" * 16).state, peers.get("a9" * 16).reason) == ("failed", "cancelled")

    split_store = SqlAlchemyConversationStore(
        db_uri, conversation_storage_location=f"sqlite:///{tmp_path / 'ap_split.db'}"
    )
    split_peers = SqlAlchemyPeerMessageStore(db_uri)
    assert split_store._conv_engine is not split_peers._engine
    split_sender = split_store.create_conversation(title="split-sender")

    fenced = split_store.create_conversation(host_id=HOST, workspace="/opt/work/project")
    fenced_saved, fenced_origin, _ = _create_deferred_peer_input(
        split_store,
        split_peers,
        sender_id=split_sender.id,
        receiver_id=fenced.id,
        peer_id="b1" * 16,
        handoff=False,
    )
    assert await defer_pending_input(
        split_peers, split_store, fenced.id, fenced_origin, fenced_saved
    )
    split_store.install_subtree_cancel(fenced.id)
    assert (
        split_peers.cancel_deferred_input(
            split_store,
            fenced.id,
            "b1" * 16,
            fenced_saved.id,
            f"deferred:startup:{fenced_saved.id}",
        )
        is False
    )
    assert split_peers.get("b1" * 16).state == "delivering"

    unfenced = split_store.create_conversation(host_id=HOST, workspace="/opt/work/project")
    del_saved, del_origin, _ = _create_deferred_peer_input(
        split_store,
        split_peers,
        sender_id=split_sender.id,
        receiver_id=unfenced.id,
        peer_id="b2" * 16,
        handoff=False,
    )
    assert await defer_pending_input(split_peers, split_store, unfenced.id, del_origin, del_saved)
    split_store.settle_pending_inputs(unfenced.id, cancel=True)
    assert (
        split_peers.cancel_deferred_input(
            split_store,
            unfenced.id,
            "b2" * 16,
            del_saved.id,
            f"deferred:startup:{del_saved.id}",
        )
        is True
    )
    rec_unfenced = split_peers.get("b2" * 16)
    assert (rec_unfenced.state, rec_unfenced.reason) == ("failed", "cancelled")
    assert rec_unfenced.notice_owed_at is not None

    gone = split_store.create_conversation(host_id=HOST, workspace="/opt/work/project")
    gone_saved, gone_origin, _ = _create_deferred_peer_input(
        split_store,
        split_peers,
        sender_id=split_sender.id,
        receiver_id=gone.id,
        peer_id="b3" * 16,
        handoff=False,
    )
    assert await defer_pending_input(split_peers, split_store, gone.id, gone_origin, gone_saved)
    assert await split_store.delete_conversation(gone.id)
    assert (
        split_peers.cancel_deferred_input(
            split_store,
            gone.id,
            "b3" * 16,
            gone_saved.id,
            f"deferred:startup:{gone_saved.id}",
        )
        is True
    )
    rec_gone = split_peers.get("b3" * 16)
    assert (rec_gone.state, rec_gone.reason) == ("failed", "cancelled")
    assert rec_gone.notice_owed_at is not None


@pytest.mark.asyncio
async def test_split_db_cancel_deferred_input_lock_order_and_retry_safety(
    db_uri, tmp_path, monkeypatch
):
    """Split-DB cancel locks peer DB before conv DB and never replays after peer commit."""
    from contextlib import contextmanager

    from sqlalchemy.exc import DBAPIError

    from omnigent.db import utils as db_utils
    from omnigent.server.peer_input import defer_pending_input
    from omnigent.stores.peer_message_store.sqlalchemy_store import SqlAlchemyPeerMessageStore

    split_store = SqlAlchemyConversationStore(
        db_uri, conversation_storage_location=f"sqlite:///{tmp_path / 'ap_r2_split.db'}"
    )
    split_peers = SqlAlchemyPeerMessageStore(db_uri)
    assert split_store._conv_engine is not split_peers._engine
    split_sender = split_store.create_conversation(title="split-sender")

    def _wrap_maker(orig, label, events, *, fail_exit_once=None, count=None):
        class _WrappedMaker:
            engine = orig.engine
            query_name_prefix = orig.query_name_prefix

            @contextmanager
            def __call__(self, query_name: str):
                if count is not None:
                    count.append(query_name)
                events.append(f"{label}_enter")
                with orig(query_name) as session:
                    yield session
                if fail_exit_once is not None and not fail_exit_once:
                    fail_exit_once.append(True)
                    raise DBAPIError("SELECT 1", {}, SimpleNamespace(sqlstate="40001"))
                events.append(f"{label}_exit")

        return _WrappedMaker()

    orig_peer_maker = split_peers._session_immediate
    orig_conv_maker = split_store._conv_session_immediate

    # 1. Lock order: peer DB acquired before AP conv DB, released after AP conv DB.
    target1 = split_store.create_conversation(host_id=HOST, workspace="/opt/work/project")
    saved1, origin1, _ = _create_deferred_peer_input(
        split_store,
        split_peers,
        sender_id=split_sender.id,
        receiver_id=target1.id,
        peer_id="d1" * 16,
        handoff=False,
    )
    assert await defer_pending_input(split_peers, split_store, target1.id, origin1, saved1)
    split_store.settle_pending_inputs(target1.id, cancel=True)

    events1: list[str] = []
    split_peers._session_immediate = _wrap_maker(orig_peer_maker, "peer", events1)
    split_store._conv_session_immediate = _wrap_maker(orig_conv_maker, "conv", events1)
    try:
        assert (
            split_peers.cancel_deferred_input(
                split_store,
                target1.id,
                "d1" * 16,
                saved1.id,
                f"deferred:startup:{saved1.id}",
            )
            is True
        )
    finally:
        split_peers._session_immediate = orig_peer_maker
        split_store._conv_session_immediate = orig_conv_maker

    assert events1.index("peer_enter") < events1.index("conv_enter")
    assert events1.index("conv_exit") < events1.index("peer_exit")

    # 2. Conv teardown 40001 after peer commit must not replay or return False.
    target2 = split_store.create_conversation(host_id=HOST, workspace="/opt/work/project")
    saved2, origin2, _ = _create_deferred_peer_input(
        split_store,
        split_peers,
        sender_id=split_sender.id,
        receiver_id=target2.id,
        peer_id="d2" * 16,
        handoff=False,
    )
    assert await defer_pending_input(split_peers, split_store, target2.id, origin2, saved2)
    split_store.settle_pending_inputs(target2.id, cancel=True)

    monkeypatch.setattr(db_utils, "is_cockroachdb", lambda _dialect: True)
    events2: list[str] = []
    conv_enters: list[str] = []
    fail_once: list[bool] = []
    split_store._conv_session_immediate = _wrap_maker(
        orig_conv_maker, "conv", events2, fail_exit_once=fail_once, count=conv_enters
    )
    try:
        assert (
            split_peers.cancel_deferred_input(
                split_store,
                target2.id,
                "d2" * 16,
                saved2.id,
                f"deferred:startup:{saved2.id}",
            )
            is True
        )
    finally:
        split_store._conv_session_immediate = orig_conv_maker

    assert len(conv_enters) == 1
    rec2 = split_peers.get("d2" * 16)
    assert (rec2.state, rec2.reason) == ("failed", "cancelled")
    assert rec2.notice_owed_at is not None

    # 3. Pre-commit retry sees a newly installed subtree fence without cancelling.
    target3 = split_store.create_conversation(host_id=HOST, workspace="/opt/work/project")
    saved3, origin3, _ = _create_deferred_peer_input(
        split_store,
        split_peers,
        sender_id=split_sender.id,
        receiver_id=target3.id,
        peer_id="d3" * 16,
        handoff=False,
    )
    assert await defer_pending_input(split_peers, split_store, target3.id, origin3, saved3)
    split_store.settle_pending_inputs(target3.id, cancel=True)

    orig_load = split_store._load_locked_conversation
    orig_retry_metric = db_utils.record_transaction_retry
    injected: list[bool] = []
    fenced_between_attempts: list[bool] = []

    def fail_first_load(session, conversation_id):
        if not injected:
            injected.append(True)
            raise DBAPIError("SELECT 1", {}, SimpleNamespace(sqlstate="40001"))
        return orig_load(session, conversation_id)

    def fence_on_retry(op_name, outcome):
        if outcome == "scheduled" and not fenced_between_attempts:
            fenced_between_attempts.append(True)
            split_store.install_subtree_cancel(target3.id)
        return orig_retry_metric(op_name, outcome)

    monkeypatch.setattr(split_store, "_load_locked_conversation", fail_first_load)
    monkeypatch.setattr(db_utils, "record_transaction_retry", fence_on_retry)
    assert (
        split_peers.cancel_deferred_input(
            split_store,
            target3.id,
            "d3" * 16,
            saved3.id,
            f"deferred:startup:{saved3.id}",
        )
        is False
    )
    assert injected == [True]
    assert fenced_between_attempts == [True]
    assert split_peers.get("d3" * 16).state == "delivering"


@pytest.mark.asyncio
async def test_startup_cancel_restart_yields_to_installed_subtree_fence_even_past_expiry(peer_app):
    from omnigent.db.utils import now_epoch
    from omnigent.server.peer_input import defer_pending_input
    from omnigent.server.peer_sweeper import PeerSweeper

    store = peer_app.state.conversation_store
    peers = peer_app.state.peer_message_store
    parent = store.create_conversation(host_id=HOST, workspace="/opt/work/project", title="parent")
    receiver = store.create_conversation(
        parent_conversation_id=parent.id,
        kind="sub_agent",
        host_id=HOST,
        workspace="/opt/work/project",
        title="fenced-child",
    )
    peer_id = "d4" * 16
    saved, origin, record = _create_deferred_peer_input(
        store,
        peers,
        sender_id=parent.id,
        receiver_id=receiver.id,
        peer_id=peer_id,
        handoff=False,
    )
    assert await defer_pending_input(peers, store, receiver.id, origin, saved)
    store.settle_pending_inputs(receiver.id, cancel=True)
    op = store.install_subtree_cancel(parent.id).op

    past_expiry = max(record.expires_at, now_epoch()) + 60
    sweeper = PeerSweeper(
        peer_store=peers,
        conversation_store=store,
        permission_store=None,
        true_state=AsyncMock(return_value=("idle", True)),
        deliver=AsyncMock(),
        post_event_impl=AsyncMock(),
        clock=lambda: past_expiry,
    )
    sweeper._app = peer_app
    await sweeper._reconcile_startup()
    await sweeper._tick()
    assert peers.get(peer_id).state == "delivering"

    await peer_app.state.subtree_cancel_coordinator._cleanup_server_queues(
        op, {parent.id, receiver.id}
    )
    settled = peers.get(peer_id)
    assert settled.state == "failed"
    assert settled.reason == "subtree_cancelled"
    assert settled.notice_owed_at is None


@pytest.mark.asyncio
async def test_peer_sweeper_maybe_flush_restore_dedupes_concurrent_parked_peer_id(peer_app):
    from omnigent.server.peer_sweeper import PeerSweeper

    store = peer_app.state.conversation_store
    peers = peer_app.state.peer_message_store
    sender = store.create_conversation(title="sender")
    receiver = store.create_conversation(title="receiver")
    peer_id = "d5" * 16
    _create_deferred_peer_input(
        store, peers, sender_id=sender.id, receiver_id=receiver.id, peer_id=peer_id
    )
    assert peers.transition(
        peer_id,
        "failed",
        "cancelled",
        ("delivering",),
        expected_receiver_id=receiver.id,
        expected_reason=peers.get(peer_id).reason,
        notice=True,
    )
    line = f"[System: peer message {peer_id} cancelled]"
    post = AsyncMock(side_effect=[RuntimeError("transient post failure"), None])
    sweeper_holder: list[PeerSweeper] = []

    async def busy_and_duplicate(_conv):
        sweeper_holder[0]._parked.setdefault(sender.id, []).append((peer_id, line))
        return ("busy", True)

    async def idle_and_duplicate(_conv):
        sweeper_holder[0]._parked.setdefault(sender.id, []).append((peer_id, line))
        return ("idle", True)

    state = AsyncMock(side_effect=busy_and_duplicate)
    sweeper = PeerSweeper(
        peer_store=peers,
        conversation_store=store,
        permission_store=None,
        true_state=state,
        deliver=AsyncMock(),
        post_event_impl=post,
    )
    sweeper_holder.append(sweeper)
    sweeper._app = peer_app
    await sweeper.notify_line(sender.id, line, app=peer_app, peer_id=peer_id, flush=False)
    await sweeper._maybe_flush(sender, peer_app)
    assert len(sweeper._parked[sender.id]) == 1

    state.side_effect = idle_and_duplicate
    await sweeper._maybe_flush(sender, peer_app)
    assert len(sweeper._parked[sender.id]) == 1
    assert peers.get(peer_id).notice_owed_at is not None

    state.side_effect = None
    state.return_value = ("idle", True)
    await sweeper._maybe_flush(sender, peer_app)
    assert post.await_count == 2
    assert sweeper._parked[sender.id] == []
    assert peers.get(peer_id).notice_owed_at is None


@pytest.mark.asyncio
async def test_deferred_peer_cancel_hold_settles_once_and_preserves_isolation(
    peer_client, peer_app
):
    """cancel_hold settles only its own deferred peer record once and notifies sweeper."""
    from omnigent.server.routes.sessions.routes_peer import _public_peer_reason
    from omnigent.server.session_choice import SLOT_LABEL

    app = peer_app
    store = app.state.conversation_store
    peers = app.state.peer_message_store
    assert peers is not None
    sweeper = SimpleNamespace(notify=AsyncMock(), notify_line=AsyncMock())
    app.state.peer_sweeper = sweeper
    sender = store.create_conversation(host_id=HOST, workspace="/opt/work/project", title="sender")
    receiver = store.create_conversation(
        parent_conversation_id=sender.id,
        kind="sub_agent",
        host_id=HOST,
        workspace="/opt/work/project",
        title="receiver",
        labels={LABEL: f"queued@{HOST}", SLOT_LABEL: f"queued@{HOST}@pool-a"},
    )
    other = store.create_conversation(
        parent_conversation_id=sender.id,
        kind="sub_agent",
        host_id=HOST,
        workspace="/opt/work/project",
        title="other",
        labels={LABEL: f"queued@{HOST}"},
    )
    saved_target, _origin_target, _ = _create_deferred_peer_input(
        store, peers, sender_id=sender.id, receiver_id=receiver.id, peer_id="a" * 32
    )
    saved_other, _origin_other, _ = _create_deferred_peer_input(
        store, peers, sender_id=sender.id, receiver_id=other.id, peer_id="b" * 32
    )
    await app.state.host_load_inputs.enqueue(
        receiver.id, SessionEventInput.model_validate(MESSAGE), user_id=None, headers=Headers()
    )
    # Route call covers app=request.app even when host_load_queue._app is unset.
    app.state.host_load_queue._app = None
    resp = await peer_client.post(f"/v1/sessions/{receiver.id}/startup-hold/cancel")
    assert resp.status_code == 200
    assert resp.json() == {"cancelled": True, "state": "cancelled"}
    assert not store.list_pending_inputs(receiver.id)

    settled = peers.get("a" * 32)
    assert settled is not None
    assert settled.state == "failed"
    assert settled.reason == "cancelled"
    assert settled.notice_owed_at is not None
    assert _public_peer_reason(settled) == "cancelled"
    assert sweeper.notify.await_count == 1
    assert sweeper.notify.await_args.args[1] == "receiver"

    untouched = peers.get("b" * 32)
    assert untouched is not None
    assert untouched.state == "delivering"
    assert untouched.reason == f"deferred:{saved_other.id}"
    assert untouched.notice_owed_at is None

    # Repeated cancel_hold is idempotent and does not notify a second time.
    repeat = await app.state.host_load_queue.cancel_hold(receiver.id)
    assert repeat == {"cancelled": False, "state": "cancelled"}
    assert sweeper.notify.await_count == 1
    assert saved_target.id not in [item.id for item in store.list_pending_inputs(receiver.id)]


@pytest.mark.asyncio
async def test_deferred_peer_abort_hold_settles_and_preserves_parent_notice(peer_app):
    """_abort_hold fails deferred peer input with notice while keeping parent abort notice."""
    app = peer_app
    store = app.state.conversation_store
    peers = app.state.peer_message_store
    assert peers is not None
    sweeper = SimpleNamespace(notify=AsyncMock(), notify_line=AsyncMock())
    app.state.peer_sweeper = sweeper
    parent = store.create_conversation(host_id=HOST, workspace="/opt/work/project", title="parent")
    child_conv = store.create_conversation(
        parent_conversation_id=parent.id,
        kind="sub_agent",
        host_id=HOST,
        workspace="/opt/work/project",
        title="aborted-child",
        labels={LABEL: f"queued@{HOST}"},
    )
    _create_deferred_peer_input(
        store, peers, sender_id=parent.id, receiver_id=child_conv.id, peer_id="c" * 32
    )
    aborted = await app.state.host_load_queue._abort_hold(
        app,
        0,
        child_conv.id,
        expected_labels={LABEL: f"queued@{HOST}"},
        cancel_reason="outage",
        parent_id=parent.id,
        notice_line="hold aborted",
    )
    assert aborted is True
    settled = peers.get("c" * 32)
    assert settled is not None
    assert settled.state == "failed"
    assert settled.reason == "cancelled"
    assert settled.notice_owed_at is not None
    assert sweeper.notify.await_count == 1
    assert sweeper.notify_line.await_count == 1
    assert sweeper.notify_line.await_args.args == (parent.id, "hold aborted")


@pytest.mark.asyncio
async def test_deferred_peer_startup_cancel_dead_parent_and_subtree_cancel(peer_app):
    """Startup cancel settles unsent deferred peers; preserves submitted and subtree rules."""
    from omnigent.util.session_lifecycle import CLOSED_LABEL_KEY, CLOSED_LABEL_VALUE

    app = peer_app
    store = app.state.conversation_store
    peers = app.state.peer_message_store
    assert peers is not None
    sweeper = SimpleNamespace(notify=AsyncMock(), notify_line=AsyncMock())
    app.state.peer_sweeper = sweeper

    sender = store.create_conversation(host_id=HOST, workspace="/opt/work/project", title="sender")
    child_conv = store.create_conversation(
        parent_conversation_id=sender.id,
        kind="sub_agent",
        host_id=HOST,
        workspace="/opt/work/project",
        title="child",
        labels={"omnigent.startup": "pending"},
    )
    unsent, _, _ = _create_deferred_peer_input(
        store, peers, sender_id=sender.id, receiver_id=child_conv.id, peer_id="d" * 32
    )
    submitted, _, _ = _create_deferred_peer_input(
        store, peers, sender_id=sender.id, receiver_id=child_conv.id, peer_id="e" * 32
    )
    assert store.transition_pending_input(
        child_conv.id, submitted.id, expected="in_progress", status="incomplete"
    )
    await app.state.startup_inputs.cancel(child_conv.id)
    assert store.get_item(child_conv.id, unsent.id) is None
    assert store.get_item(child_conv.id, submitted.id) is not None
    assert peers.get("d" * 32).state == "failed"
    assert peers.get("d" * 32).reason == "cancelled"
    assert peers.get("d" * 32).notice_owed_at is not None
    assert peers.get("e" * 32).state == "delivering"
    assert peers.get("e" * 32).notice_owed_at is None

    # Dead-parent release() path cancels host_load_inputs and settles deferred peer record.
    dead_parent = store.create_conversation(
        host_id=HOST, workspace="/opt/work/project", labels={CLOSED_LABEL_KEY: CLOSED_LABEL_VALUE}
    )
    orphaned = store.create_conversation(
        parent_conversation_id=dead_parent.id,
        kind="sub_agent",
        host_id=HOST,
        workspace="/opt/work/project",
        labels={LABEL: f"queued@{HOST}"},
    )
    _create_deferred_peer_input(
        store, peers, sender_id=sender.id, receiver_id=orphaned.id, peer_id="f" * 32
    )
    assert not await app.state.host_load_queue.release(app, orphaned.id, HOST)
    assert peers.get("f" * 32).state == "failed"
    assert peers.get("f" * 32).reason == "cancelled"
    assert peers.get("f" * 32).notice_owed_at is not None

    # SubtreeCancelCoordinator preserves subtree_cancelled and internal-vs-external notice rules.
    internal_sender = store.create_conversation(host_id=HOST, workspace="/opt/work/project")
    external_sender = store.create_conversation(host_id=HOST, workspace="/opt/work/project")
    target = store.create_conversation(
        parent_conversation_id=internal_sender.id,
        kind="sub_agent",
        host_id=HOST,
        workspace="/opt/work/project",
        labels={"omnigent.startup": "pending"},
    )
    _create_deferred_peer_input(
        store, peers, sender_id=internal_sender.id, receiver_id=target.id, peer_id="1" * 32
    )
    _create_deferred_peer_input(
        store, peers, sender_id=external_sender.id, receiver_id=target.id, peer_id="2" * 32
    )
    app.state.subtree_cancel_coordinator.bind_runtime(
        startup_inputs=app.state.startup_inputs,
        host_load_inputs=app.state.host_load_inputs,
    )
    await app.state.subtree_cancel_coordinator._cleanup_server_queues(
        SimpleNamespace(
            targets=[SimpleNamespace(target_id=target.id, parent_id=internal_sender.id)]
        ),
        {internal_sender.id, target.id},
    )
    internal_rec = peers.get("1" * 32)
    external_rec = peers.get("2" * 32)
    assert internal_rec.state == "failed"
    assert internal_rec.reason == "subtree_cancelled"
    assert internal_rec.notice_owed_at is None
    assert external_rec.state == "failed"
    assert external_rec.reason == "subtree_cancelled"
    assert external_rec.notice_owed_at is not None


@pytest.mark.asyncio
async def test_deferred_peer_launch_failure_withdrawn_and_deliver_scoped_paths(peer_app):
    """record_launch_failure, release_held_inputs, and _deliver_scoped settle deferred peers."""
    from omnigent.entities.conversation import (
        MessageData,
        NewConversationItem,
        PeerInputOrigin,
        StartupInputOptions,
    )
    from omnigent.errors import ErrorCode
    from omnigent.server.peer_input import defer_input
    from omnigent.server.startup_inputs import STARTUP_WITHDRAWN_MOVE_PREFIX, _managed_move_attempt
    from omnigent.stores.conversation_store import PENDING_INPUT_RESPONSE_ID

    app = peer_app
    store = app.state.conversation_store
    peers = app.state.peer_message_store
    assert peers is not None
    sweeper = SimpleNamespace(notify=AsyncMock(), notify_line=AsyncMock())
    app.state.peer_sweeper = sweeper
    inputs = app.state.startup_inputs
    sender = store.create_conversation(host_id=HOST, workspace="/opt/work/project")

    # 1. record_launch_failure
    c1 = store.create_conversation(host_id=HOST, workspace="/opt/work/project")
    _create_deferred_peer_input(
        store, peers, sender_id=sender.id, receiver_id=c1.id, peer_id="3" * 32
    )
    await inputs.record_launch_failure(c1.id, "boom")
    assert peers.get("3" * 32).state == "failed"
    assert peers.get("3" * 32).reason == "cancelled"
    assert peers.get("3" * 32).notice_owed_at is not None
    assert sweeper.notify.await_count == 1

    # 2. release_held_inputs
    c2 = store.create_conversation(host_id=HOST, workspace="/opt/work/project")
    _create_deferred_peer_input(
        store, peers, sender_id=sender.id, receiver_id=c2.id, peer_id="4" * 32
    )
    await inputs.release_held_inputs(c2.id, "withdrawn", move_claim=None)
    assert peers.get("4" * 32).state == "failed"
    assert peers.get("4" * 32).reason == "cancelled"
    assert peers.get("4" * 32).notice_owed_at is not None
    assert sweeper.notify.await_count == 2

    # 3. _deliver_scoped: withdrawn_move_input
    from omnigent.server.managed_hosts import new_move_claim

    attempt = _managed_move_attempt(new_move_claim())
    assert attempt is not None
    c3 = store.create_conversation(
        host_id=HOST,
        workspace="/opt/work/project",
        labels={STARTUP_WITHDRAWN_MOVE_PREFIX + attempt: "true"},
    )
    from omnigent.db.utils import now_epoch
    from omnigent.entities import SessionPeerMessage

    peers.create(
        SessionPeerMessage(
            id="5" * 32,
            sender_session_id=sender.id,
            receiver_session_id=c3.id,
            text="w",
            ref="rw",
            state="delivering",
            expires_at=now_epoch() + 300,
        )
    )
    origin3 = PeerInputOrigin(source_id=sender.id, peer_id="5" * 32)
    [saved3] = store.append(
        c3.id,
        [
            NewConversationItem(
                type="message",
                response_id=PENDING_INPUT_RESPONSE_ID,
                status="in_progress",
                data=MessageData(
                    role="user",
                    content=[{"type": "input_text", "text": "w"}],
                    startup_options=StartupInputOptions(
                        producer="peer",
                        peer_origin=origin3.model_dump(),
                        managed_move_attempt=attempt,
                    ),
                ),
            )
        ],
    )
    defer_input(peers, c3.id, origin3, saved3.id)
    inputs.dispatch = AsyncMock()
    assert await inputs._deliver_scoped(app, c3.id, saved3) == "not_dispatched"
    assert peers.get("5" * 32).state == "failed"
    assert peers.get("5" * 32).reason == "cancelled"
    assert peers.get("5" * 32).notice_owed_at is not None

    # 4. _deliver_scoped: stale cancel_generation
    from sqlalchemy import update

    from omnigent.db.db_models import SqlConversation

    c4 = store.create_conversation(host_id=HOST, workspace="/opt/work/project")
    with store._conv_session("test_set_cancel_gen") as session:
        session.execute(
            update(SqlConversation).where(SqlConversation.id == c4.id).values(cancel_generation=1)
        )
        session.commit()
    peers.create(
        SessionPeerMessage(
            id="6" * 32,
            sender_session_id=sender.id,
            receiver_session_id=c4.id,
            text="sg",
            ref="rsg",
            state="delivering",
            expires_at=now_epoch() + 300,
        )
    )
    origin4 = PeerInputOrigin(source_id=sender.id, peer_id="6" * 32)
    [saved4] = store.append(
        c4.id,
        [
            NewConversationItem(
                type="message",
                response_id=PENDING_INPUT_RESPONSE_ID,
                status="in_progress",
                data=MessageData(
                    role="user",
                    content=[{"type": "input_text", "text": "sg"}],
                    startup_options=StartupInputOptions(
                        producer="peer",
                        peer_origin=origin4.model_dump(),
                        cancel_generation=0,
                    ),
                ),
            )
        ],
    )
    defer_input(peers, c4.id, origin4, saved4.id)
    assert await inputs._deliver_scoped(app, c4.id, saved4) == "not_dispatched"
    assert peers.get("6" * 32).state == "failed"
    assert peers.get("6" * 32).reason == "cancelled"
    assert peers.get("6" * 32).notice_owed_at is not None

    # 5. _deliver_scoped: QUOTA_STOPPED and pre-submit exception
    for idx, exc in enumerate(
        (
            OmnigentError("quota stopped", code=ErrorCode.QUOTA_STOPPED),
            RuntimeError("transport down"),
        ),
        start=7,
    ):
        cid = store.create_conversation(host_id=HOST, workspace="/opt/work/project").id
        pid = str(idx) * 32
        saved, _, _ = _create_deferred_peer_input(
            store, peers, sender_id=sender.id, receiver_id=cid, peer_id=pid
        )
        inputs.dispatch = AsyncMock(side_effect=exc)
        assert await inputs._deliver_scoped(app, cid, saved) == "not_dispatched"
        rec = peers.get(pid)
        assert rec.state == "failed"
        assert rec.reason == "cancelled"
        assert rec.notice_owed_at is not None


@pytest.mark.asyncio
async def test_deferred_peer_delivery_vs_cancel_race_and_preserved_states(peer_app):
    """Both CAS orderings settle exactly once and leave expired/held records untouched."""
    from omnigent.errors import ErrorCode
    from omnigent.server.peer_input import resume_input, settle_input

    app = peer_app
    store = app.state.conversation_store
    peers = app.state.peer_message_store
    assert peers is not None
    app.state.peer_sweeper = SimpleNamespace(notify=AsyncMock(), notify_line=AsyncMock())
    sender = store.create_conversation(host_id=HOST, workspace="/opt/work/project")

    # Ordering 1: cancel wins CAS before resume_input.
    c1 = store.create_conversation(
        parent_conversation_id=sender.id,
        kind="sub_agent",
        host_id=HOST,
        workspace="/opt/work/project",
        labels={LABEL: f"queued@{HOST}"},
    )
    saved1, origin1, _ = _create_deferred_peer_input(
        store, peers, sender_id=sender.id, receiver_id=c1.id, peer_id="9" * 32
    )
    assert (await app.state.host_load_queue.cancel_hold(c1.id))["cancelled"] is True
    with pytest.raises(OmnigentError, match="Peer input unavailable") as exc_info:
        resume_input(peers, c1.id, origin1.model_copy(), saved1.id, {})
    assert exc_info.value.code == ErrorCode.FORBIDDEN
    assert peers.get("9" * 32).state == "failed"
    assert peers.get("9" * 32).reason == "cancelled"
    assert peers.get("9" * 32).accepted_at is None

    # Ordering 2: resume_input wins CAS before cancel; subsequent settle_input marks delivered.
    c2 = store.create_conversation(
        parent_conversation_id=sender.id,
        kind="sub_agent",
        host_id=HOST,
        workspace="/opt/work/project",
        labels={LABEL: f"queued@{HOST}"},
    )
    saved2, origin2, _ = _create_deferred_peer_input(
        store,
        peers,
        sender_id=sender.id,
        receiver_id=c2.id,
        peer_id="0" * 32,
        attempt_reason="native:abc",
    )
    resumed_origin = origin2.model_copy()
    resume_input(peers, c2.id, resumed_origin, saved2.id, {})
    assert (await app.state.host_load_queue.cancel_hold(c2.id))["cancelled"] is True
    inflight = peers.get("0" * 32)
    assert inflight.state == "delivering"
    assert inflight.reason == "native:abc"
    assert inflight.notice_owed_at is None
    settle_input(peers, c2.id, resumed_origin)
    delivered = peers.get("0" * 32)
    assert delivered.state == "delivered"
    assert delivered.accepted_at is not None

    # Preserved states: expired and held remain untouched by cancel_hold.
    c3 = store.create_conversation(
        parent_conversation_id=sender.id,
        kind="sub_agent",
        host_id=HOST,
        workspace="/opt/work/project",
        labels={LABEL: f"queued@{HOST}"},
    )
    _create_deferred_peer_input(
        store, peers, sender_id=sender.id, receiver_id=c3.id, peer_id="a1" * 16, state="expired"
    )
    _create_deferred_peer_input(
        store, peers, sender_id=sender.id, receiver_id=c3.id, peer_id="b2" * 16, state="held"
    )
    assert (await app.state.host_load_queue.cancel_hold(c3.id))["cancelled"] is True
    assert peers.get("a1" * 16).state == "expired"
    assert peers.get("b2" * 16).state == "held"


@pytest.mark.asyncio
async def test_deferred_peer_post_defer_race_settles_deleted_and_failed_rows(
    peer_client, peer_app
):
    """defer_pending_input settles cancelled handoffs without touching live or terminal peers."""
    from omnigent.db.utils import now_epoch
    from omnigent.entities import SessionPeerMessage
    from omnigent.entities.conversation import (
        MessageData,
        NewConversationItem,
        PeerInputOrigin,
        StartupInputOptions,
    )
    from omnigent.server.peer_input import defer_pending_input
    from omnigent.stores.conversation_store import PENDING_INPUT_RESPONSE_ID

    app = peer_app
    store = app.state.conversation_store
    peers = app.state.peer_message_store
    assert peers is not None
    sweeper = SimpleNamespace(notify=AsyncMock(), notify_line=AsyncMock())
    app.state.peer_sweeper = sweeper
    sender = store.create_conversation(host_id=HOST, workspace="/opt/work/project", title="sender")
    receiver = store.create_conversation(
        parent_conversation_id=sender.id,
        kind="sub_agent",
        host_id=HOST,
        workspace="/opt/work/project",
        title="receiver",
    )

    def seed(peer_id: str, *, state: str = "delivering", reason: str | None = None):
        peers.create(
            SessionPeerMessage(
                id=peer_id,
                sender_session_id=sender.id,
                receiver_session_id=receiver.id,
                text=peer_id[:4],
                ref=f"ref-{peer_id[:6]}",
                state=state,
                reason=reason,
                expires_at=now_epoch() + 300,
            )
        )
        origin = PeerInputOrigin(source_id=sender.id, peer_id=peer_id, attempt_reason=reason)
        [saved] = store.append(
            receiver.id,
            [
                NewConversationItem(
                    type="message",
                    response_id=PENDING_INPUT_RESPONSE_ID,
                    status="in_progress",
                    data=MessageData(
                        role="user",
                        content=[{"type": "input_text", "text": peer_id[:4]}],
                        startup_options=StartupInputOptions(
                            producer="peer",
                            peer_origin=origin.model_dump(),
                        ),
                    ),
                )
            ],
        )
        return origin, saved

    # 1. Row deleted between enqueue and defer_input -> settled as failed/cancelled.
    origin_del, saved_del = seed("c1" * 16)
    store.settle_pending_inputs(receiver.id, cancel=True)
    assert store.get_item(receiver.id, saved_del.id) is None
    assert (
        await defer_pending_input(peers, store, receiver.id, origin_del, saved_del, app=app)
        is True
    )
    rec_del = peers.get("c1" * 16)
    assert rec_del.state == "failed" and rec_del.reason == "cancelled"
    assert rec_del.notice_owed_at is not None

    # 2. Row transitioned to failed between enqueue and defer_input -> settled as failed/cancelled.
    origin_fail, saved_fail = seed("c2" * 16)
    assert store.transition_pending_input(
        receiver.id, saved_fail.id, expected="in_progress", status="failed"
    )
    assert (
        await defer_pending_input(peers, store, receiver.id, origin_fail, saved_fail, app=app)
        is True
    )
    rec_fail = peers.get("c2" * 16)
    assert rec_fail.state == "failed" and rec_fail.reason == "cancelled"
    assert rec_fail.notice_owed_at is not None

    # 3. Still in_progress row remains deferred.
    origin_live, saved_live = seed("c3" * 16)
    assert (
        await defer_pending_input(peers, store, receiver.id, origin_live, saved_live, app=app)
        is True
    )
    rec_live = peers.get("c3" * 16)
    assert (
        rec_live.state == "delivering" and rec_live.reason == f"deferred:startup:{saved_live.id}"
    )
    assert rec_live.notice_owed_at is None

    # 4. Already incomplete row remains deferred.
    origin_inc, saved_inc = seed("c4" * 16)
    assert store.transition_pending_input(
        receiver.id, saved_inc.id, expected="in_progress", status="incomplete"
    )
    assert (
        await defer_pending_input(peers, store, receiver.id, origin_inc, saved_inc, app=app)
        is True
    )
    rec_inc = peers.get("c4" * 16)
    assert rec_inc.state == "delivering" and rec_inc.reason == f"deferred:startup:{saved_inc.id}"
    assert rec_inc.notice_owed_at is None

    # 5. Peer already subtree_cancelled -> defer_input returns False and leaves it intact.
    origin_sub, saved_sub = seed("c5" * 16, state="failed", reason="subtree_cancelled")
    assert (
        await defer_pending_input(peers, store, receiver.id, origin_sub, saved_sub, app=app)
        is False
    )
    rec_sub = peers.get("c5" * 16)
    assert rec_sub.state == "failed" and rec_sub.reason == "subtree_cancelled"
    assert sweeper.notify.await_count == 2

    # 6. POST /v1/sessions/{id}/events interrupt passes app=request.app even when _app is unset.
    int_child = store.create_conversation(
        parent_conversation_id=sender.id,
        kind="sub_agent",
        host_id=HOST,
        workspace="/opt/work/project",
        title="interrupt-child",
        labels={"omnigent.startup": "pending"},
    )
    _create_deferred_peer_input(
        store, peers, sender_id=sender.id, receiver_id=int_child.id, peer_id="c6" * 16
    )
    app.state.startup_inputs._app = None
    sweeper.notify.reset_mock()
    resp = await peer_client.post(
        f"/v1/sessions/{int_child.id}/events",
        json={"type": "interrupt", "data": {}},
    )
    assert resp.status_code == 202
    rec_int = peers.get("c6" * 16)
    assert rec_int.state == "failed" and rec_int.reason == "cancelled"
    assert rec_int.notice_owed_at is not None
    assert sweeper.notify.await_count == 1


@pytest.mark.asyncio
async def test_b81_releasing_continuation_context_and_initializer_guard(tmp_path) -> None:
    """Only a typed matching ReleasingContinuationContext passes RunnerSessionInitializer."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    import httpx

    from omnigent.db.db_models import ConversationBase, OmnigentBase
    from omnigent.db.utils import get_or_create_engine
    from omnigent.errors import ErrorCode
    from omnigent.server.host_load_queue import (
        LABEL as HOST_LOAD_LABEL,
    )
    from omnigent.server.host_load_queue import (
        ReleasingContinuationContext,
        releasing_continuation_context_matches,
    )
    from omnigent.server.runner_session_init import RunnerSessionInitializer

    db_uri = f"sqlite:///{tmp_path / 'init_guard.db'}"
    engine = get_or_create_engine(db_uri)
    OmnigentBase.metadata.create_all(engine)
    ConversationBase.metadata.create_all(engine)
    store = SqlAlchemyConversationStore(db_uri)
    try:
        conv = store.create_conversation(
            host_id=HOST,
            runner_id="runner-1",
            agent_id="b" * 32,
            workspace="/opt/work/project",
            labels={
                HOST_LOAD_LABEL: f"releasing@{HOST}@1000.0",
                "omnigent.initial_message": json.dumps({"status": "sent"}),
            },
        )
        ctx = ReleasingContinuationContext(session_id=conv.id, runner_id="runner-1")
        assert releasing_continuation_context_matches(conv, ctx) is True
        assert (
            releasing_continuation_context_matches(
                conv, ReleasingContinuationContext(session_id=conv.id, runner_id="runner-2")
            )
            is False
        )
        posts: list[str] = []

        async def _post(url: str, json=None, **_kw):
            posts.append(url)
            return httpx.Response(
                200, json={"status": "ready"}, request=httpx.Request("POST", f"http://r{url}")
            )

        initializer = RunnerSessionInitializer(
            registry=SimpleNamespace(get=lambda _rid: None),
            server_version="0.0.0-test",
            conversation_store=store,
        )
        client = SimpleNamespace(post=AsyncMock(side_effect=_post))
        with pytest.raises(OmnigentError) as exc_info:
            await initializer.initialize(conv, client, timeout=5.0)
        assert exc_info.value.code == ErrorCode.CONFLICT
        with pytest.raises(OmnigentError):
            await initializer.initialize(
                conv,
                client,
                timeout=5.0,
                releasing_continuation=True,  # type: ignore[arg-type]
            )
        resp = await initializer.initialize(conv, client, timeout=5.0, releasing_continuation=ctx)
        assert resp.status_code == 200 and posts == ["/v1/sessions"]
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_b81_barrier_rollback_requeues_and_workflow_answer_returns_409(tmp_path) -> None:
    """Barrier rollback requeues with stable_id; held workflow_answer returns retryable 409."""
    import contextlib
    import hashlib
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, patch

    import httpx
    from fastapi import FastAPI
    from fastapi.responses import JSONResponse

    from omnigent.db.db_models import ConversationBase, OmnigentBase
    from omnigent.db.utils import get_or_create_engine
    from omnigent.entities.workflow_questions import workflow_answer_input_id
    from omnigent.errors import ErrorCode
    from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER
    from omnigent.server.auth import LEVEL_OWNER
    from omnigent.server.child_cap import ChildCapLocks
    from omnigent.server.feature_flags import FeatureFlags
    from omnigent.server.host_load_queue import LABEL as HOST_LOAD_LABEL
    from omnigent.server.managed_hosts import new_move_claim
    from omnigent.server.routes._sessions import orchestration
    from omnigent.server.routes.sessions import create_sessions_router
    from omnigent.server.routes.sessions import routes_events as re_mod
    from omnigent.stores.conversation_store import STARTUP_LABEL
    from omnigent.stores.host_store import HostStore
    from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
    from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore

    db_uri = f"sqlite:///{tmp_path / 'd2_d3.db'}"
    engine = get_or_create_engine(db_uri)
    OmnigentBase.metadata.create_all(engine)
    ConversationBase.metadata.create_all(engine)
    store = SqlAlchemyConversationStore(db_uri)
    perms = SqlAlchemyPermissionStore(db_uri)
    projects = SqlAlchemyProjectStore(db_uri)
    host_store = HostStore(db_uri)
    hosts = HostRegistry()
    owner = "owner@example.test"
    perms.ensure_user(owner, is_admin=False)
    host_store.upsert_on_connect(HOST, "Synthetic Host", owner)

    app = FastAPI()

    @app.exception_handler(OmnigentError)
    async def _on_err(_req, exc: OmnigentError) -> JSONResponse:
        status = 409 if exc.code == ErrorCode.CONFLICT else 403
        return JSONResponse(status_code=status, content={"code": str(exc.code)})

    inputs = ManagedStartupInputs(store, hosts, app=app)
    app.state.conversation_store = store
    app.state.permission_store = perms
    app.state.project_store = projects
    app.state.host_store = host_store
    app.state.host_registry = hosts
    app.state.host_load_inputs = inputs
    app.state.startup_inputs = inputs
    app.state.host_load_queue = HostLoadQueue(store, app=app)
    app.state.child_cap_locks = ChildCapLocks()
    app.state.user_preferences_store = None
    app.state.system_status = None
    app.state.agent_store = None
    app.state.agent_cache = None
    app.state.file_store = None
    app.state.artifact_store = None
    app.state.feature_flags = FeatureFlags(frozenset())
    app.state.standing_approval_service = SimpleNamespace(first_message=lambda _c, b: b)
    app.state.auth_provider = SimpleNamespace(
        get_user_id=lambda _r: owner,
        is_admin=lambda _u: False,
        is_enabled=lambda: True,
    )
    tunnel_tok = "tok-runner-1"
    app.include_router(
        create_sessions_router(
            conversation_store=store,
            agent_store=SimpleNamespace(get=lambda _id: None),
            permission_store=perms,
            auth_provider=app.state.auth_provider,
            host_registry=hosts,
            project_store=projects,
            app_state=app.state,
            runner_tunnel_tokens={tunnel_tok},
        ),
        prefix="/v1",
    )
    try:
        parent = store.create_conversation(host_id=HOST, workspace="/opt/work/project")
        perms.grant(owner, parent.id, LEVEL_OWNER)
        child = store.create_conversation(
            parent_conversation_id=parent.id,
            kind="sub_agent",
            host_id=HOST,
            runner_id="runner-1",
            workspace="/opt/work/child",
            labels={
                HOST_LOAD_LABEL: f"releasing@{HOST}@1000.0",
                "omnigent.initial_message": json.dumps({"status": "sent"}),
            },
        )
        perms.grant(owner, child.id, LEVEL_OWNER)
        entered = asyncio.Event()
        real_barrier = inputs.session_barrier

        @contextlib.asynccontextmanager
        async def obs_barrier(sid: str):
            lock = real_barrier(sid)
            if sid == child.id and lock.locked():
                entered.set()
            async with lock:
                yield

        fwd = AsyncMock(return_value="it-fwd")
        stable_id = "7" * 32
        with (
            patch.object(inputs, "session_barrier", side_effect=obs_barrier),
            patch.object(re_mod, "_get_runner_client", AsyncMock(return_value=object())),
            patch.object(re_mod, "_ensure_runner_relay_ready", AsyncMock(return_value=None)),
            patch.object(
                re_mod, "_ensure_runner_session_initialized", AsyncMock(return_value=True)
            ),
            patch.object(orchestration, "_forward_event_to_runner", fwd),
            patch.object(re_mod, "token_bound_runner_id", return_value="runner-1"),
        ):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://testserver"
            ) as client:
                lock = real_barrier(child.id)
                await lock.acquire()
                try:
                    task = asyncio.create_task(
                        client.post(
                            f"/v1/sessions/{child.id}/events",
                            json={
                                "type": "message",
                                "data": {
                                    "role": "user",
                                    "stable_id": stable_id,
                                    "content": [{"type": "input_text", "text": "rollback"}],
                                },
                            },
                        )
                    )
                    await asyncio.wait_for(entered.wait(), timeout=2.0)
                    store.set_labels(child.id, {HOST_LOAD_LABEL: f"queued@{HOST}"})
                finally:
                    lock.release()
                resp = await asyncio.wait_for(task, timeout=5.0)
                assert resp.status_code == 202 and resp.json()["startup_held"] is True
                assert [p.id for p in store.list_pending_inputs(child.id)] == [stable_id]
                assert fwd.await_count == 0

                # Verified workflow_answer returns 409 during hold, then delivers once after clear.
                wa_child = store.create_conversation(
                    parent_conversation_id=parent.id,
                    kind="sub_agent",
                    host_id=HOST,
                    runner_id="runner-1",
                    workspace="/opt/work/wa",
                    labels={HOST_LOAD_LABEL: f"queued@{HOST}"},
                )
                perms.grant(owner, wa_child.id, LEVEL_OWNER)
                aid = f"elicit_journal_{'a' * 32}"
                content = [{"type": "input_text", "text": "ans"}]
                payload = {
                    "type": "message",
                    "data": {
                        "role": "user",
                        "content": content,
                        "runtime_notice": True,
                        "workflow_answer": aid,
                        "stable_id": workflow_answer_input_id(aid),
                    },
                }
                url = f"/v1/sessions/{wa_child.id}/events"
                headers = {RUNNER_TUNNEL_TOKEN_HEADER: tunnel_tok}

                async def assert_held_answer() -> None:
                    response = await client.post(url, headers=headers, json=payload)
                    assert response.status_code == 409
                    assert store.list_pending_inputs(wa_child.id) == []
                    fwd.assert_not_awaited()

                await assert_held_answer()
                store.delete_label(wa_child.id, HOST_LOAD_LABEL)
                store.set_labels(wa_child.id, {STARTUP_LABEL: "pending"})
                await assert_held_answer()
                store.delete_label(wa_child.id, STARTUP_LABEL)
                store.replace_runner_id(wa_child.id, new_move_claim())
                await assert_held_answer()

                store.replace_runner_id(wa_child.id, "runner-1")
                r2 = await client.post(url, headers=headers, json=payload)
                assert r2.status_code == 202 and fwd.await_count == 1
                assert fwd.await_args is not None
                sent = fwd.await_args.args[2].data
                assert sent["workflow_answer"] is True
                assert sent["stable_id"] == workflow_answer_input_id(aid)
                raw = json.dumps([aid, owner, content], sort_keys=True, separators=(",", ":"))
                assert sent["workflow_answer_digest"] == hashlib.sha256(raw.encode()).hexdigest()

                # Ordinary input still waits behind a sandbox move.
                store.replace_runner_id(wa_child.id, new_move_claim())
                ordinary = await client.post(url, json=MESSAGE)
                assert ordinary.status_code == 202 and ordinary.json()["startup_held"] is True
                assert len(store.list_pending_inputs(wa_child.id)) == 1
                fwd.assert_awaited_once()
    finally:
        engine.dispose()
