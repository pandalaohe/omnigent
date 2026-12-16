from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime
from threading import Event
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, insert, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session
from uvicorn import Config
from uvicorn.lifespan.on import LifespanOn

from omnigent.db.db_models import SqlConversation, SqlConversationMetadata, SqlHost
from omnigent.db.enum_codecs import encode_host_status
from omnigent.db.utils import get_or_create_engine
from omnigent.entities.conversation import MessageData, NewConversationItem
from omnigent.native import native_cost_popup
from omnigent.runner.app import create_runner_app
from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER, token_bound_runner_id
from omnigent.runner.resource_registry import SessionResourceRegistry
from omnigent.server import session_live_state
from omnigent.server.auth import RESERVED_USER_LOCAL
from omnigent.server.task_board.models import utc_text
from omnigent.session_liveness import (
    MOVING_LIVENESS,
    Liveness,
    derive_liveness,
    stored_state,
)
from omnigent.stores.conversation_store import (
    OPEN_USER_TERMINALS_GEN_LABEL_KEY,
    OPEN_USER_TERMINALS_LABEL_KEY,
    QUOTA_STOPPED_AT_LABEL_KEY,
    RUN_INTERRUPTED_AT_LABEL_KEY,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.host_store import HostStore
from omnigent.terminals.registry import TerminalRegistry
from tests._helpers.polling import poll_until_async
from tests.harnesses.antigravity_native.test_antigravity_native_bridge import (
    _AGY_TASK_DRAFT_FOOTER,
    _AGY_TASK_ROWS,
    _agy_task_panel_pane,
)
from tests.runner.helpers import make_test_terminal_instance
from tests.server.helpers import create_test_agent
from tests.server.integration.test_sessions_endpoints import _create_session
from tests.server.test_task_board_overview import _group, _parse, _task

NOW = 100_000.0


@pytest.fixture
def session_history(db_uri):
    archive_count = 13_500
    session_count = 15_000
    ids = [UUID(int=i + 1).hex for i in range(session_count)]
    agent_id = uuid4().hex
    with Session(get_or_create_engine(db_uri)) as db, db.begin():
        db.execute(
            insert(SqlConversation),
            [
                {
                    "id": session_id,
                    "root_conversation_id": session_id,
                    "agent_id": agent_id,
                    "archived": index < archive_count,
                    "created_at": int(NOW) - 500,
                    "updated_at": int(NOW) - 500,
                }
                for index, session_id in enumerate(ids)
            ],
        )
        db.execute(insert(SqlConversationMetadata), [{"id": session_id} for session_id in ids])
    return ids[archive_count]


async def test_application_startup_precedes_session_liveness_seed(
    app, db_uri, session_history, monkeypatch
):
    store = app.state.session_liveness_store
    release, refreshed = Event(), Event()
    entered = asyncio.Event()
    loop = asyncio.get_running_loop()
    refresh = store.refresh
    seed = store.seed_existing_sessions
    seed_archived = store._seed_archived_rows
    seed_attempts = 0

    def wait_before_seed(**kwargs):
        nonlocal seed_attempts
        seed_attempts += 1
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(30)
        if seed_attempts == 1:
            raise OperationalError(None, None, RuntimeError("transient database error"))
        seed(**kwargs)

    def record_refresh(session_id, **kwargs):
        result = refresh(session_id, **kwargs)
        if session_id == session_history:
            refreshed.set()
        return result

    def measure_archived_seed(archived):
        start = time.perf_counter()
        seed_archived(archived)
        print(f"Archived liveness backfill finished in {time.perf_counter() - start:.3f} s")

    monkeypatch.setattr(store, "seed_existing_sessions", wait_before_seed)
    monkeypatch.setattr(store, "_seed_archived_rows", measure_archived_seed)
    monkeypatch.setattr(store, "refresh", record_refresh)
    lifespan = LifespanOn(Config(app, lifespan="on", log_config=None))

    async def startup():
        start = time.perf_counter()
        await lifespan.startup()
        return time.perf_counter() - start

    startup_task = asyncio.create_task(startup())
    try:
        await asyncio.wait_for(entered.wait(), timeout=30)
        assert startup_task.done(), "the liveness backfill must start after ASGI readiness"
        seconds = startup_task.result()
        assert not lifespan.should_exit
        print(
            f"Application startup complete in {seconds:.3f} s with 15,000 sessions (90% archived)"
        )
        assert store.get_many(RESERVED_USER_LOCAL, [session_history], (), now=NOW) == {}
        release.set()
        assert await asyncio.to_thread(refreshed.wait, 30)
        assert seed_attempts == 2
        with Session(get_or_create_engine(db_uri)) as db:
            assert (
                db.scalar(
                    select(func.count())
                    .select_from(SqlConversationMetadata)
                    .where(
                        SqlConversationMetadata.liveness_archived.is_(True),
                        SqlConversationMetadata.liveness_seeded.is_(True),
                    )
                )
                == 13_500
            )
        assert store.get_many(RESERVED_USER_LOCAL, [session_history], (), now=NOW) == {
            session_history: "stopped"
        }
    finally:
        release.set()
        await startup_task
        await lifespan.shutdown()
    assert not lifespan.should_exit


@pytest.mark.parametrize(
    ("signals", "expected"),
    [
        ({"archived": True, "inbox": True, "turn": "running"}, "archived"),
        ({"inbox": True, "parent_wait": True, "turn": "running"}, "inbox"),
        ({"parent_wait": True, "turn": "running"}, "parent_wait"),
        ({"turn": "running", "child_active": True}, "running"),
        ({"turn": "failed", "child_active": True, "background": True}, "children"),
        ({"turn": "failed", "background": True}, "failed"),
        ({"background": True}, "background"),
        ({"background": True, "keep_warm": True}, "background"),
        ({"turn": "failed", "keep_warm": True}, "failed"),
        ({"keep_warm": True}, "keep_warm"),
        ({}, "idle"),
    ],
)
def test_stored_signal_priority(signals, expected):
    assert stored_state(**signals) == expected
    assert "keep_warm" not in MOVING_LIVENESS


@pytest.mark.parametrize(
    ("snapshot", "online", "expected"),
    [
        (Liveness("archived"), False, "archived"),
        (Liveness("running"), False, "offline"),
        (Liveness("failed", next_wake_at=NOW), True, "failed"),
        (Liveness("failed", next_wake_at=NOW), False, "offline"),
        (Liveness("idle", idle_since=NOW - 120), True, "stopped"),
        (Liveness("idle", idle_since=NOW - 119), True, "settling"),
        (Liveness("idle", next_wake_at=NOW + 86_400), True, "timer"),
        (Liveness("idle", next_wake_at=NOW + 86_401), True, "stopped"),
        (Liveness("failed", child_idle_until=NOW + 1), True, "children"),
        (Liveness("failed", child_idle_until=NOW), True, "failed"),
        (Liveness("idle", child_next_wake_at=NOW + 86_400), True, "children"),
        (Liveness("keep_warm", idle_since=NOW - 10_000), True, "keep_warm"),
        (Liveness("keep_warm"), False, "offline"),
    ],
)
def test_read_time_rules(snapshot, online, expected):
    assert derive_liveness(snapshot, now=NOW, online=online) == expected


async def test_overview_stopped_count_matches_the_paginated_session_list(client, app, db_uri):
    now = time.time()
    host = uuid4().hex
    parent, child, failed, inbox = [uuid4().hex for _ in range(4)]
    app.state.host_store = HostStore(db_uri)
    with Session(get_or_create_engine(db_uri)) as db, db.begin():
        db.add(
            SqlHost(
                host_id=host,
                user_id="local",
                name="Another replica",
                status=encode_host_status("online"),
                created_at=int(now),
                updated_at=int(now),
            )
        )
        for sid, status in (
            (parent, "running"),
            (child, "idle"),
            (failed, "failed"),
            (inbox, "inbox"),
        ):
            db.add(
                SqlConversation(
                    id=sid,
                    root_conversation_id=parent if sid == child else sid,
                    parent_conversation_id=parent if sid == child else None,
                    title=status,
                    agent_id=uuid4().hex,
                    created_at=int(now) - 600,
                    updated_at=int(now) - 200,
                )
            )
            db.add(
                SqlConversationMetadata(
                    id=sid,
                    liveness_owner_id="local",
                    host_id=host,
                    workspace="/opt/work",
                    liveness_root_id=parent if sid == child else sid,
                    liveness_state=status,
                    idle_since=now - 150 if status == "idle" else None,
                    liveness_last_activity=int(now) - 200,
                )
            )

    SqlAlchemyConversationStore(db_uri).append(
        child,
        [
            NewConversationItem(
                type="message",
                response_id="response-1",
                data=MessageData(
                    role="assistant",
                    agent="example-agent",
                    content=[
                        {"type": "output_text", "text": "Work finished.\n\nKeep this paragraph."}
                    ],
                ),
            )
        ],
    )
    updated = datetime.fromtimestamp(now, UTC)
    linked_task = _task(
        "task-with-two-sessions",
        updated=updated,
        **{
            "omnigent.ai:key": "WORK-1",
            "omnigent.ai:waiting": {
                "on": "user",
                "note": "Recorded decision",
                "since": utc_text(now),
            },
            "omnigent.ai:workedBy": [
                {"session": sid, "from": utc_text(now)} for sid in (child, inbox)
            ],
        },
    )
    app.state.task_board_store.write(
        "local", "demo", _parse(_group(linked_task, updated=updated)), updated
    )
    overview = await client.get("/v1/me/tasks/overview")
    assert overview.status_code == 200, overview.text
    sessions = overview.json()["sessions"]
    assert sessions["stopped"] == 2
    assert sessions["failed"] == 1
    [task] = overview.json()["now"]["items"]
    assert task["state"] == "waiting"
    assert task["waitingNote"] == "Recorded decision"
    [decision] = overview.json()["waiting"]["decide"]
    assert decision["uid"] == task["uid"]
    assert decision["waitingNote"] == "Recorded decision"
    first = await client.get("/v1/me/sessions", params={"liveness": "stopped", "limit": 1})
    assert first.status_code == 200, first.text
    payload = first.json()
    assert [row["id"] for row in payload["items"]] == [failed]
    assert payload["items"][0]["liveness"] == "failed"
    second = await client.get(
        "/v1/me/sessions",
        params={"liveness": "stopped", "limit": 1, "cursor": payload["next_cursor"]},
    )
    assert second.status_code == 200, second.text
    assert second.json()["next_cursor"] is None
    assert [row["id"] for row in second.json()["items"]] == [child]
    assert second.json()["items"][0]["liveness"] == "stopped"
    assert (
        second.json()["items"][0]["last_message_preview"]
        == "Work finished.\n\nKeep this paragraph."
    )
    assert second.json()["items"][0]["linked_task"]["waitingNote"] == "Recorded decision"

    # Continue clicked from a stale page must not enter a running turn or its successor.
    guarded = await client.post(
        f"/v1/sessions/{parent}/events",
        headers={"X-Omnigent-If-Stopped": "1", "X-Omnigent-Permission-Tiers": "1"},
        json={
            "type": "message",
            "data": {"role": "user", "content": [{"type": "input_text", "text": "Continue"}]},
        },
    )
    assert guarded.status_code == 409, guarded.text
    assert not SqlAlchemyConversationStore(db_uri).list_items(parent).data


async def test_pending_work_reports_validate_binding_and_order(client, db_uri):
    agent = await create_test_agent(client)
    session = await _create_session(client, agent["id"])
    sid = session["id"]
    conversations = SqlAlchemyConversationStore(db_uri)
    runner = token_bound_runner_id("example-runner")
    assert conversations.set_runner_id(sid, runner)

    async def report(credential, reported_at, queued_inputs, handoffs=0):
        return await client.post(
            f"/v1/sessions/{sid}/events",
            headers={RUNNER_TUNNEL_TOKEN_HEADER: credential} if credential else {},
            json={
                "type": "pending_work",
                "data": {
                    "session_id": sid,
                    "runner_id": runner,
                    "handoffs": handoffs,
                    "reported_at": reported_at,
                    "async_calls": 0,
                    "sub_agents": 0,
                    "queued_inputs": queued_inputs,
                    "next_timer_at": None,
                },
            },
        )

    assert (await report(None, 1, 1)).status_code == 403
    assert (await report("another-runner", 1, 1)).status_code == 403
    assert (await report("example-runner", 1, -1)).status_code == 400
    accepted = await report("example-runner", 2, 1)
    assert accepted.status_code == 202, accepted.text
    assert (await report("example-runner", 1, 0)).status_code == 202
    assert conversations.get_conversation(sid).task_board_liveness.state == "background"
    session_live_state.forget_live_status(sid)
    delayed = await report("example-runner", 3, 0)
    assert delayed.status_code == 503
    assert delayed.headers["X-Omnigent-Session-Handoffs"] == "1"
    assert conversations.get_conversation(sid).task_board_liveness.state == "background"
    assert (await report("example-runner", 4, 2, handoffs=1)).status_code == 202
    session_live_state.clear_pending_work(runner)
    session_live_state.submit("test_barrier", lambda: None).result(timeout=10)
    assert conversations.get_conversation(sid).task_board_liveness.state == "idle"


@pytest.mark.parametrize("idle_timeout", [0.0, 300.0])
async def test_agy_pane_reports_changes_and_resets_the_stopped_hold(
    client, db_uri, tmp_path, monkeypatch, idle_timeout
):
    agent = await create_test_agent(client)
    sid = (await _create_session(client, agent["id"]))["id"]
    conversations = SqlAlchemyConversationStore(db_uri)
    binding = "example-background-runner"
    runner_id = token_bound_runner_id(binding)
    assert conversations.set_runner_id(sid, runner_id)

    terminal = make_test_terminal_instance("antigravity", "main", tmp_path)
    registry = TerminalRegistry()
    registry._by_conversation[sid] = {("antigravity", "main"): terminal}
    monkeypatch.setattr(native_cost_popup, "_tmux_last_client_input_at", lambda *_: None)
    monkeypatch.setattr(native_cost_popup, "_tmux_window_activity_at", lambda *_: None)
    screen = _agy_task_panel_pane(">", _AGY_TASK_DRAFT_FOOTER, _AGY_TASK_ROWS["one_task"])
    capture = AsyncMock(return_value={"screen": screen})
    monkeypatch.setattr(terminal, "read", capture)
    post = AsyncMock(wraps=client.post)
    monkeypatch.setattr(client, "post", post)
    resources = SessionResourceRegistry(terminal_registry=registry)
    monkeypatch.setattr(resources, "terminal_resource_role", lambda *_: "antigravity-native")
    runner = create_runner_app(
        server_client=client,
        terminal_registry=registry,
        resource_registry=resources,
        auth_token=binding,
        native_pane_idle_timeout_s=idle_timeout,
    )
    reaper = runner.state.native_pane_reaper

    def has_report(count):
        pending = session_live_state.pending_work_for(sid, runner_id)
        return pending is not None and pending.async_calls == count

    await reaper._scan_once()
    await poll_until_async(lambda: has_report(1), timeout_s=10)
    busy = conversations.get_conversation(sid).task_board_liveness
    assert derive_liveness(busy, now=time.time() + 120, online=True) == "background"
    await reaper._scan_once()

    capture.return_value = {"screen": screen.replace("running", "completed")}
    await reaper._scan_once()
    await poll_until_async(lambda: has_report(0), timeout_s=10)
    idle = conversations.get_conversation(sid).task_board_liveness
    assert derive_liveness(idle, now=idle.idle_since + 119, online=True) == "settling"
    assert derive_liveness(idle, now=idle.idle_since + 120, online=True) == "stopped"
    assert [call.kwargs["json"]["data"]["async_calls"] for call in post.await_args_list] == [1, 0]


async def test_pi_session_lists_background_coverage_as_unknown(client, db_uri):
    agent = await create_test_agent(client)
    sid = (await _create_session(client, agent["id"]))["id"]
    conversations = SqlAlchemyConversationStore(db_uri)
    assert conversations.update_conversation(sid, harness_override="pi-native") is not None
    runner_id = token_bound_runner_id("example-pi-runner")
    assert conversations.set_runner_id(sid, runner_id)
    assert (
        session_live_state.report_pending_work(
            sid,
            runner_id,
            reported_at=1,
            handoffs=0,
            work=session_live_state.PendingWork(0, 0, 0, None),
        ).result(timeout=10)
        is True
    )

    response = await client.get("/v1/sessions")
    assert response.status_code == 200, response.text
    row = next(row for row in response.json()["data"] if row["id"] == sid)
    assert row["background"]["unknown"] is True


async def test_me_sessions_stopped_top_level_only_filters_children(client, app, db_uri):
    now = time.time()
    host = uuid4().hex
    top_sid, child_sid = uuid4().hex, uuid4().hex
    app.state.host_store = HostStore(db_uri)
    with Session(get_or_create_engine(db_uri)) as db, db.begin():
        db.add(
            SqlHost(
                host_id=host,
                user_id="local",
                name="Online host",
                status=encode_host_status("online"),
                created_at=int(now),
                updated_at=int(now),
            )
        )
        for sid, parent in ((top_sid, None), (child_sid, top_sid)):
            db.add(
                SqlConversation(
                    id=sid,
                    root_conversation_id=top_sid,
                    parent_conversation_id=parent,
                    title=f"session-{sid[:6]}",
                    agent_id=uuid4().hex,
                    created_at=int(now) - 600,
                    updated_at=int(now) - 200,
                )
            )
            db.add(
                SqlConversationMetadata(
                    id=sid,
                    liveness_owner_id="local",
                    host_id=host,
                    workspace="/opt/work/repo",
                    liveness_root_id=top_sid,
                    liveness_state="idle",
                    idle_since=now - 150,
                    liveness_last_activity=int(now) - 200,
                )
            )

    all_rows = await client.get("/v1/me/sessions", params={"liveness": "stopped"})
    assert all_rows.status_code == 200, all_rows.text
    assert {item["id"] for item in all_rows.json()["items"]} == {top_sid, child_sid}

    top_only = await client.get(
        "/v1/me/sessions", params={"liveness": "stopped", "top_level_only": "true"}
    )
    assert top_only.status_code == 200, top_only.text
    assert [item["id"] for item in top_only.json()["items"]] == [top_sid]


async def test_interruption_quota_and_user_terminal_signal_lifecycle(app, client, monkeypatch):
    from omnigent.server.routes._sessions.helpers import _persist_session_status_error_labels
    from omnigent.server.schemas import ErrorDetail

    agent = await create_test_agent(client)
    sid = (await _create_session(client, agent["id"]))["id"]
    conversations = app.state.conversation_store
    runner = token_bound_runner_id("signal-runner")
    assert conversations.set_runner_id(sid, runner)

    # Disconnection error code stamps run_interrupted_at; passive recovery keeps it.
    await _persist_session_status_error_labels(
        sid,
        ErrorDetail(code="runner_disconnected", message="lost tunnel"),
        conversations,
    )
    assert conversations.get_conversation(sid).labels.get(RUN_INTERRUPTED_AT_LABEL_KEY)
    await _persist_session_status_error_labels(
        sid, None, conversations, keep_run_interruption=True
    )
    assert conversations.get_conversation(sid).labels.get(RUN_INTERRUPTED_AT_LABEL_KEY)

    conversations.set_labels(sid, {QUOTA_STOPPED_AT_LABEL_KEY: "1700000000"})

    # Non-resuming assistant messages keep both markers intact.
    conversations.append(
        sid,
        [
            NewConversationItem(
                type="message",
                response_id="resp-meta",
                data=MessageData(
                    role="assistant",
                    agent="example-agent",
                    is_meta=True,
                    content=[{"type": "output_text", "text": "meta"}],
                ),
            ),
            NewConversationItem(
                type="message",
                response_id="resp-interrupted",
                data=MessageData(
                    role="assistant",
                    agent="example-agent",
                    interrupted=True,
                    content=[{"type": "output_text", "text": "partial"}],
                ),
            ),
            NewConversationItem(
                type="message",
                response_id="resp-handover",
                data=MessageData(
                    role="assistant",
                    agent="system",
                    is_handover_note=True,
                    content=[{"type": "output_text", "text": "summary"}],
                ),
            ),
            NewConversationItem(
                type="message",
                response_id="resp-system",
                data=MessageData(
                    role="assistant",
                    agent="system",
                    content=[{"type": "output_text", "text": "Stopped: quota"}],
                ),
            ),
        ],
    )
    labels = conversations.get_conversation(sid).labels
    assert labels.get(RUN_INTERRUPTED_AT_LABEL_KEY)
    assert labels.get(QUOTA_STOPPED_AT_LABEL_KEY) == "1700000000"

    # Genuine assistant output clears both via CAS.
    conversations.append(
        sid,
        [
            NewConversationItem(
                type="message",
                response_id="resp-real",
                data=MessageData(
                    role="assistant",
                    agent="example-agent",
                    content=[{"type": "output_text", "text": "Resumed answer."}],
                ),
            )
        ],
    )
    labels = conversations.get_conversation(sid).labels
    assert labels.get(RUN_INTERRUPTED_AT_LABEL_KEY) == ""
    assert labels.get(QUOTA_STOPPED_AT_LABEL_KEY) == ""

    # Running transition clears quota_stopped_at; stop_session clears both.
    conversations.set_labels(sid, {QUOTA_STOPPED_AT_LABEL_KEY: "1700000001"})
    session_live_state.persist_live_status(sid, "running")
    session_live_state.submit("test_barrier", lambda: None).result(timeout=10)
    assert conversations.get_conversation(sid).labels.get(QUOTA_STOPPED_AT_LABEL_KEY) == ""

    conversations.set_labels(
        sid,
        {
            RUN_INTERRUPTED_AT_LABEL_KEY: "1700000002",
            QUOTA_STOPPED_AT_LABEL_KEY: "1700000003",
        },
    )
    stopped = await client.post(
        f"/v1/sessions/{sid}/events",
        json={"type": "stop_session", "data": {}},
    )
    assert stopped.status_code == 202, stopped.text
    labels = conversations.get_conversation(sid).labels
    assert labels.get(RUN_INTERRUPTED_AT_LABEL_KEY) == ""
    assert labels.get(QUOTA_STOPPED_AT_LABEL_KEY) == ""

    # pending_work user_terminals: 0 writes nothing on first report, >0 writes, disconnect clears.
    if conversations.get_conversation(sid).runner_id != runner:
        assert conversations.set_runner_id(sid, runner)
    set_labels_calls: list[dict[str, str]] = []
    real_mutate_label_group = conversations.mutate_label_group

    def spy_mutate_label_group(cid, prefix, change):
        def tracked_change(current):
            res = change(current)
            if prefix == OPEN_USER_TERMINALS_LABEL_KEY and (res.upserts or res.deletes):
                set_labels_calls.append(dict(res.upserts))
            return res

        return real_mutate_label_group(cid, prefix, tracked_change)

    monkeypatch.setattr(conversations, "mutate_label_group", spy_mutate_label_group)

    async def post_pending(reported_at: int, user_terminals: int):
        return await client.post(
            f"/v1/sessions/{sid}/events",
            headers={RUNNER_TUNNEL_TOKEN_HEADER: "signal-runner"},
            json={
                "type": "pending_work",
                "data": {
                    "session_id": sid,
                    "runner_id": runner,
                    "handoffs": 0,
                    "reported_at": reported_at,
                    "async_calls": 0,
                    "sub_agents": 0,
                    "queued_inputs": 0,
                    "next_timer_at": None,
                    "user_terminals": user_terminals,
                },
            },
        )

    assert (await post_pending(10, 0)).status_code == 202
    assert set_labels_calls == []
    assert (await post_pending(11, 2)).status_code == 202
    assert conversations.get_conversation(sid).labels.get(OPEN_USER_TERMINALS_LABEL_KEY) == "2"

    # Failed label write rejects report (503) without caching, allowing same reported_at retry.
    fail_once = [True]

    def flaky_mutate_label_group(cid, prefix, change):
        if prefix == OPEN_USER_TERMINALS_LABEL_KEY and fail_once[0]:
            fail_once[0] = False
            raise OperationalError("SELECT 1", {}, Exception("transient"))
        return spy_mutate_label_group(cid, prefix, change)

    monkeypatch.setattr(conversations, "mutate_label_group", flaky_mutate_label_group)
    assert (await post_pending(12, 3)).status_code == 503
    assert conversations.get_conversation(sid).labels.get(OPEN_USER_TERMINALS_LABEL_KEY) == "2"
    assert (await post_pending(12, 3)).status_code == 202
    assert conversations.get_conversation(sid).labels.get(OPEN_USER_TERMINALS_LABEL_KEY) == "3"

    # R2-5: cross-generation fence protects replacement connection even for same runner_id.
    from omnigent.stores.session_liveness_store import sync_user_terminals_label

    assert (
        session_live_state.report_pending_work(
            sid,
            runner,
            reported_at=20,
            handoffs=session_live_state.handoff_count(sid),
            connection_at=100.0,
            work=session_live_state.PendingWork(0, 0, 0, None, user_terminals=2),
        ).result(timeout=10)
        is True
    )
    assert (
        session_live_state.report_pending_work(
            sid,
            runner,
            reported_at=1,
            handoffs=session_live_state.handoff_count(sid),
            connection_at=200.0,
            work=session_live_state.PendingWork(0, 0, 0, None, user_terminals=4),
        ).result(timeout=10)
        is True
    )
    assert conversations.get_conversation(sid).labels.get(OPEN_USER_TERMINALS_LABEL_KEY) == "4"
    # Delayed disconnect cleanup or late retry from connection 100 must not clobber 200.
    session_live_state.clear_pending_work(runner, connection_at=100.0, reconnect=False)
    session_live_state.submit("test_barrier", lambda: None).result(timeout=10)
    sync_user_terminals_label(
        conversations,
        sid,
        runner_id=runner,
        connection_at=100.0,
        reported_at=999,
        user_terminals=1,
    )
    assert conversations.get_conversation(sid).labels.get(OPEN_USER_TERMINALS_LABEL_KEY) == "4"

    # R2-6: terminal-only report sets liveness_pending_active and cleans up after retry.
    db_engine = conversations._engine
    with Session(db_engine) as db:
        meta = db.get(SqlConversationMetadata, (0, sid))
        assert meta is not None and meta.liveness_pending_active is True

    with session_live_state._pending_work_lock:
        session_live_state._pending_work.clear()
        session_live_state._last_user_terminals.clear()
    fail_clear = [True]

    def flaky_clear_mutate(cid, prefix, change):
        if prefix == OPEN_USER_TERMINALS_LABEL_KEY and fail_clear[0]:
            fail_clear[0] = False
            raise OperationalError("SELECT 1", {}, Exception("clear_failed"))
        return real_mutate_label_group(cid, prefix, change)

    monkeypatch.setattr(conversations, "mutate_label_group", flaky_clear_mutate)
    session_live_state.clear_pending_work(runner, connection_at=200.0, reconnect=False)
    session_live_state.submit("test_barrier", lambda: None).result(timeout=10)
    assert conversations.get_conversation(sid).labels.get(OPEN_USER_TERMINALS_LABEL_KEY) == "4"
    with Session(db_engine) as db:
        meta = db.get(SqlConversationMetadata, (0, sid))
        assert meta is not None and meta.liveness_pending_active is True

    monkeypatch.setattr(conversations, "mutate_label_group", real_mutate_label_group)
    session_live_state.clear_pending_work(runner, connection_at=200.0, reconnect=False)
    session_live_state.submit("test_barrier", lambda: None).result(timeout=10)
    assert conversations.get_conversation(sid).labels.get(OPEN_USER_TERMINALS_LABEL_KEY) == ""
    assert conversations.get_conversation(sid).labels.get(OPEN_USER_TERMINALS_GEN_LABEL_KEY) != ""
    with Session(db_engine) as db:
        meta = db.get(SqlConversationMetadata, (0, sid))
        assert meta is not None and meta.liveness_pending_active is False

    # stop_session without a live runner also clears OPEN_USER_TERMINALS_LABEL_KEY,
    # and runner_process_crash preserves RUN_INTERRUPTED_AT_LABEL_KEY.
    conversations.set_labels(
        sid,
        {
            OPEN_USER_TERMINALS_LABEL_KEY: "1",
            OPEN_USER_TERMINALS_GEN_LABEL_KEY: f"{runner}|300.0|1",
        },
    )
    stop_res = await client.post(
        f"/v1/sessions/{sid}/events",
        json={"type": "stop_session", "data": {}},
    )
    assert stop_res.status_code == 202
    assert conversations.get_conversation(sid).labels.get(OPEN_USER_TERMINALS_LABEL_KEY) == ""
    assert conversations.get_conversation(sid).labels.get(OPEN_USER_TERMINALS_GEN_LABEL_KEY) == ""

    await _persist_session_status_error_labels(
        sid,
        ErrorDetail(code="runner_process_crash", message="Runner exited cleanly=false"),
        conversations,
    )
    assert conversations.get_conversation(sid).labels.get(RUN_INTERRUPTED_AT_LABEL_KEY) != ""
