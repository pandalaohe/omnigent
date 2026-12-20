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
            host_load_inputs=inputs, startup_inputs=existing, host_registry=hosts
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
                client,
                agent_name=None,
                file_store=None,
                artifact_store=None,
            )
    assert not client.mock_calls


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
    """T17/rollback: disabling new holds still drains rows found after a restart."""
    e = queue_env
    rows = [child(e) for _ in range(3)]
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
    assert start.await_count == 2
    await e.queue.tick(hub, e.app)
    await asyncio.gather(*list(e.queue._tasks.values()))
    assert start.await_count == 3
    assert all(held_host(e.store.get_conversation(row.id)) is None for row in rows)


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
@pytest.mark.parametrize("placement", ["inherited", "explicit", "cross", "bundle"])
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
async def test_input_saved_before_unhold_is_caught_by_final_drain(queue_env, monkeypatch):
    from omnigent.entities import NewConversationItem
    from omnigent.entities.conversation import MessageData
    from omnigent.stores.conversation_store import PENDING_INPUT_RESPONSE_ID

    e = queue_env
    row = child(e, host=None)
    delivered = []
    monkeypatch.setattr(e.queue, "_start", AsyncMock())
    original = e.store.compare_and_set_label

    def save_then_delete(session_id, key, expected, value):
        if key == LABEL and value is None:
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
        return original(session_id, key, expected, value)

    async def dispatch(context, session_id, event):
        assert held_host(e.store.get_conversation(session_id)) is None
        assert await context.claim(e.store, session_id)
        delivered.append(event.data["content"][0]["text"])
        return {}

    e.inputs.dispatch = dispatch
    monkeypatch.setattr(e.store, "compare_and_set_label", save_then_delete)
    await e.queue.release(e.app, row.id, HOST)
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
    original_cas = store.compare_and_set_label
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

    def save_then_delete(session_id, key, expected, value):
        if key == LABEL and value is None:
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
        return original_cas(session_id, key, expected, value)

    async def dispatch(context, session_id, event):
        assert await context.claim(store, session_id)
        forwarded.append({"type": event.type, **event.data})
        return {}

    monkeypatch.setattr(inputs, "enqueue", delayed_enqueue)
    monkeypatch.setattr(inputs, "deliver_session", delayed_drain)
    monkeypatch.setattr(inputs, "session_barrier", observed_barrier)
    monkeypatch.setattr(store, "compare_and_set_label", save_then_delete)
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
    monkeypatch.setattr(session_choice_runtime, "release_choice", AsyncMock(return_value=True))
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
    monkeypatch.setattr(session_choice_runtime, "release_choice", AsyncMock(return_value=True))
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
    monkeypatch.setattr(
        "omnigent.server.session_choice_runtime.release_choice", AsyncMock(return_value=True)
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
    monkeypatch.setattr(
        "omnigent.server.session_choice_runtime.release_choice", AsyncMock(return_value=True)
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
    monkeypatch.setattr(session_choice_runtime, "release_choice", AsyncMock(return_value=True))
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
async def test_pool_full_hold_releases_past_clears_at_and_delivers_first_message(
    client, app, db_uri, monkeypatch
):
    """A pool_full hold past clears_at releases with no other pool event and delivers once."""
    import time

    from omnigent.runner import subagent_work, tool_dispatch
    from omnigent.server.session_choice import SLOT_LABEL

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
    clears_at = time.time() + 0.25
    from omnigent.server.auth import RESERVED_USER_LOCAL
    from omnigent.server.session_choice import state_for

    state_for(app).cooldowns[(RESERVED_USER_LOCAL, "pool-0")] = clears_at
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
    assert data["startup"]["clears_at"] == pytest.approx(clears_at, abs=0.05)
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
                message="queued past clears_at",
            )
        )
        assert completed["initial_message"] == {"status": "queued", "reason": "pool_full"}
        assert forwarded == []
        before_expiry = await client.get(f"/v1/sessions/{child_id}")
        assert before_expiry.status_code == 200
        assert before_expiry.json()["startup_hold"]["reason"] == "pool_full"
        release_gate.set()

        # Wait solely for clears_at to pass, with no extra pool event or manual release/tick call.
        deadline = time.time() + 3.0
        while time.time() < deadline:
            current = store.get_conversation(child_id)
            if current is not None and held_host(current) is None and forwarded:
                break
            await asyncio.sleep(0.05)

        updated = store.get_conversation(child_id)
        assert updated is not None
        assert held_host(updated) is None
        assert updated.labels.get(SLOT_LABEL, "").startswith(f"admitted@{HOST}@pool-0@")
        assert [
            event["content"][0]["text"] for event in forwarded if event.get("type") == "message"
        ] == ["queued past clears_at"]
        assert json.loads(updated.labels["omnigent.initial_message"]) == {"status": "sent"}
        after_expiry = await client.get(f"/v1/sessions/{child_id}")
        assert after_expiry.status_code == 200
        assert after_expiry.json()["startup_hold"] is None
    finally:
        subagent_work.unregister_child_session(child_id)
        subagent_work.unregister_subagent_work(child_id)
        await runner.aclose()


@pytest.mark.asyncio
async def test_pool_full_extended_cooldown_reschedules_until_new_clears_at(
    client, app, db_uri, monkeypatch
):
    """Cooldown extension before clears_at fires reschedules until the new expiry."""
    import time

    from omnigent.runner import subagent_work, tool_dispatch
    from omnigent.server.auth import RESERVED_USER_LOCAL
    from omnigent.server.session_choice import SLOT_LABEL, state_for

    store, parent, forwarded, runner = await _setup_pool_full_clears_at_env(
        client, app, db_uri, monkeypatch, name="clears-at-extend", clears_at=time.time() + 60.0
    )
    first_release_started = asyncio.Event()
    real_release = app.state.host_load_queue.release

    async def spy_release(app_arg, session_id, host, *, _scheduled_at=None):
        if _scheduled_at is not None and not first_release_started.is_set():
            first_release_started.set()
        return await real_release(app_arg, session_id, host, _scheduled_at=_scheduled_at)

    monkeypatch.setattr(app.state.host_load_queue, "release", spy_release)
    first_clears_at = time.time() + 0.6
    state_for(app).cooldowns[(RESERVED_USER_LOCAL, "pool-0")] = first_clears_at
    created = await client.post(
        "/v1/sessions",
        headers={"X-Omnigent-Create-Origin": "agent", "X-Omnigent-Session-Choice": "1"},
        json={"reasoning_effort": "high", "parent_session_id": parent.id, "work_type": "work"},
    )
    assert created.status_code == 201, created.text
    data = created.json()
    child_id = data["id"]
    extended_clears_at = time.time() + 1.4
    state_for(app).cooldowns[(RESERVED_USER_LOCAL, "pool-0")] = extended_clears_at

    try:
        completed = json.loads(
            await tool_dispatch._finalize_created_session(
                data,
                server_client=client,
                conversation_id=parent.id,
                agent_id=data["agent_id"],
                title="clears-at-extend",
                publish_event=None,
                message="rescheduled first msg",
            )
        )
        assert completed["initial_message"] == {"status": "queued", "reason": "pool_full"}

        await asyncio.wait_for(first_release_started.wait(), timeout=2.0)
        assert held_host(store.get_conversation(child_id)) == HOST
        assert forwarded == []

        deadline = extended_clears_at + 2.0
        while time.time() < deadline:
            current = store.get_conversation(child_id)
            if current is not None and held_host(current) is None and forwarded:
                break
            await asyncio.sleep(0.05)

        updated = store.get_conversation(child_id)
        assert updated is not None
        assert held_host(updated) is None
        assert updated.labels.get(SLOT_LABEL, "").startswith(f"admitted@{HOST}@pool-0@")
        assert [
            event["content"][0]["text"] for event in forwarded if event.get("type") == "message"
        ] == ["rescheduled first msg"]
        assert json.loads(updated.labels["omnigent.initial_message"]) == {"status": "sent"}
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
    monkeypatch.setattr(
        "omnigent.server.session_choice_runtime.release_choice",
        AsyncMock(return_value=True),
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
    monkeypatch.setattr(
        "omnigent.server.session_choice_runtime.release_choice", AsyncMock(return_value=True)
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
    """release() arms a timer from the live admission Skipped deadline when quota extends."""
    import time

    from omnigent.server.auth import RESERVED_USER_LOCAL
    from omnigent.server.session_choice import SLOT_LABEL, Skipped, state_for

    store, parent, _forwarded, runner = await _setup_pool_full_clears_at_env(
        client,
        app,
        db_uri,
        monkeypatch,
        name="clears-at-live-failure",
        clears_at=time.time() + 60.0,
    )
    try:
        base_now = time.time()
        state_for(app).cooldowns[(RESERVED_USER_LOCAL, "pool-0")] = base_now + 60.0
        created = await client.post(
            "/v1/sessions",
            headers={"X-Omnigent-Create-Origin": "agent", "X-Omnigent-Session-Choice": "1"},
            json={"reasoning_effort": "high", "parent_session_id": parent.id, "work_type": "work"},
        )
        assert created.status_code == 201
        child_id = created.json()["id"]
        app.state.host_load_queue._cancel_timer(0, child_id)
        # Expire stored clears_at & clear cooldowns; simulate refreshed quota reserve expiry > now.
        state_for(app).cooldowns.clear()
        quota_until = base_now + 180.0
        monkeypatch.setattr(
            "omnigent.server.session_choice._filter_link",
            lambda *args, **kwargs: Skipped(args[2], "quota_reserve", quota_until),
        )
        conv = store.get_conversation(child_id)
        assert conv is not None and SLOT_LABEL in conv.labels
        assert not await app.state.host_load_queue.release(app, child_id, HOST)
        scheduled = app.state.host_load_queue._timers.get((0, child_id))
        assert scheduled is not None
        assert scheduled[0] == pytest.approx(quota_until, abs=1.0)
    finally:
        await app.state.host_load_queue.shutdown()
        await runner.aclose()


@pytest.mark.asyncio
async def test_release_timeout_preserves_releasing_marker_and_schedules_backoff_timer(
    client, app, db_uri, monkeypatch
):
    """A TimeoutError during _start keeps releasing@ and arms the backoff timer."""
    import time

    from omnigent.server.auth import RESERVED_USER_LOCAL
    from omnigent.server.session_choice import SLOT_LABEL, state_for

    store, parent, _forwarded, runner = await _setup_pool_full_clears_at_env(
        client, app, db_uri, monkeypatch, name="clears-at-timeout", clears_at=time.time() + 60.0
    )
    try:
        created = await client.post(
            "/v1/sessions",
            headers={"X-Omnigent-Create-Origin": "agent", "X-Omnigent-Session-Choice": "1"},
            json={"reasoning_effort": "high", "parent_session_id": parent.id, "work_type": "work"},
        )
        assert created.status_code == 201
        child_id = created.json()["id"]
        app.state.host_load_queue._cancel_timer(0, child_id)
        state_for(app).cooldowns[(RESERVED_USER_LOCAL, "pool-0")] = time.time() - 5.0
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
        assert scheduled[0] >= before + 119.0
    finally:
        await app.state.host_load_queue.shutdown()
        await runner.aclose()


@pytest.mark.asyncio
async def test_dual_hold_schedules_timer_and_archive_or_subtree_cancel_clears_it(
    client, app, db_uri, monkeypatch
):
    """Dual host_load + pool_full holds arm a timer, cleared eagerly by archive and cancel."""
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
        state_for(app).cooldowns[(RESERVED_USER_LOCAL, "pool-0")] = time.time() + 120.0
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
        dual_a = store.get_conversation(id_a)
        dual_b = store.get_conversation(id_b)
        assert dual_a is not None and dual_b is not None

        app.state.host_load_queue.schedule_for_conversation(app, dual_a)
        app.state.host_load_queue.schedule_for_conversation(app, dual_b)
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
