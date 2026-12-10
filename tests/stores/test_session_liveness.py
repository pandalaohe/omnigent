from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from uuid import uuid4

import pytest
from sqlalchemy import event, insert, update
from sqlalchemy.orm import Session

from omnigent.db.db_models import SqlConversation, SqlConversationMetadata, SqlSessionPermission
from omnigent.db.utils import get_or_create_engine
from omnigent.runtime import pending_elicitations
from omnigent.server import session_live_state
from omnigent.server.attention.reminders import ReminderStore
from omnigent.server.auth import LEVEL_OWNER, RESERVED_USER_LOCAL
from omnigent.server.scheduled.schedule import timer_rule
from omnigent.session_liveness import LivenessInputs, RunnerLivenessEdge
from omnigent.stores.conversation_store import RUNNER_LIVENESS_TTL_S
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore
from omnigent.stores.session_liveness_store import SessionLivenessStore

NOW = 100_000.0


def _seed(db_uri, *, parent=None, root=None, host=None, runner=None):
    sid = uuid4().hex
    with Session(get_or_create_engine(db_uri)) as db, db.begin():
        db.add(
            SqlConversation(
                id=sid,
                root_conversation_id=root or sid,
                parent_conversation_id=parent,
                agent_id=uuid4().hex,
                created_at=int(NOW) - 500,
                updated_at=int(NOW) - 500,
            )
        )
        db.add(
            SqlConversationMetadata(
                id=sid, host_id=host, workspace="/opt/work" if host else None, runner_id=runner
            )
        )
    return sid


def test_pending_card_child_timer_failed_and_disconnect(db_uri):
    conversations = SqlAlchemyConversationStore(db_uri)
    store = SessionLivenessStore(conversations)
    runner = "runner-test"
    root = _seed(db_uri)
    middle = _seed(db_uri, parent=root, root=root)
    child = _seed(db_uri, parent=middle, root=root, runner=runner)
    owner = RESERVED_USER_LOCAL
    session_live_state.configure(conversations, liveness_store=store)
    pending_elicitations.set_count_persist_hook(session_live_state.persist_pending_count)

    def settle_worker():
        session_live_state.submit("test_barrier", lambda: None).result(timeout=10)

    def states():
        return store.get_many(owner, {root, middle, child}, (), now=NOW + 200)

    def publish(on_session, target, triage):
        pending_elicitations.record_publish(
            on_session,
            {
                "type": "response.elicitation_request",
                "elicitation_id": "prompt",
                "params": {"target_session_id": target, "triage": {"state": triage}},
            },
        )
        settle_worker()

    try:
        for sid in (root, middle, child):
            store.refresh(sid, now=NOW)
        publish(root, child, "escalated")
        assert states() == {root: "stopped", middle: "stopped", child: "stopped"}

        publish(child, child, "offered")
        assert states() == {root: "children", middle: "children", child: "parent_wait"}
        publish(child, child, "escalated")
        assert states() == {root: "children", middle: "children", child: "inbox"}
        SessionLivenessStore(conversations).refresh(child, now=NOW)
        assert states()[child] == "inbox"
        pending_elicitations.resolve(child, "prompt")
        settle_worker()

        report = session_live_state.report_pending_work(
            child,
            runner,
            reported_at=1,
            handoffs=0,
            work=session_live_state.PendingWork(0, 0, 0, NOW + 1_000),
        )
        assert report.result(timeout=10) is True
        assert states() == {root: "children", middle: "children", child: "timer"}
        SessionLivenessStore(conversations).refresh(child, now=NOW)
        assert states()[child] == "timer"

        session_live_state.persist_live_status(child, "failed")
        settle_worker()
        assert states()[child] == "failed"
        session_live_state.persist_live_status(child, "running")
        settle_worker()
        assert states() == {root: "children", middle: "children", child: "running"}
        session_live_state.persist_live_status(child, "idle")
        assert (
            session_live_state.report_pending_work(
                child,
                runner,
                reported_at=2,
                handoffs=0,
                work=session_live_state.PendingWork(1, 0, 0, None),
            ).result(timeout=10)
            is True
        )
        assert states()[child] == "background"
        session_live_state.clear_pending_work(runner)
        settle_worker()
        assert session_live_state.pending_work_for(child, runner) is None
        assert store.get_many(owner, {root, middle, child}, (), now=10**10) == {
            root: "stopped",
            middle: "stopped",
            child: "stopped",
        }
    finally:
        pending_elicitations.resolve(root, "prompt")
        pending_elicitations.resolve(child, "prompt")
        settle_worker()
        pending_elicitations.set_count_persist_hook(None)
        session_live_state.configure(None)


def test_stopped_counts_and_keyset_are_owner_scoped_and_indexed(db_uri):
    engine = get_or_create_engine(db_uri)
    store = SessionLivenessStore(SqlAlchemyConversationStore(db_uri))
    owner = "owner@example.test"
    host = uuid4().hex
    parent = _seed(db_uri, host=host)
    child = _seed(db_uri, parent=parent, root=parent, host=host)
    failed = _seed(db_uri, host=host)
    archived = _seed(db_uri, host=host)
    with engine.begin() as db:
        db.execute(
            insert(SqlSessionPermission),
            [
                {"conversation_id": sid, "user_id": owner, "level": LEVEL_OWNER}
                for sid in (parent, failed, archived)
            ],
        )
        db.execute(
            update(SqlConversation).where(SqlConversation.id == archived).values(archived=True)
        )
    for sid in (child, failed, archived):
        store.refresh(sid, now=NOW - 150)
    store.refresh(parent, shells=1, now=NOW - 150)
    SqlAlchemyConversationStore(db_uri).set_session_live_status(failed, "failed")
    store.refresh(failed, shells=1, now=NOW)

    def read():
        statements = []

        def capture(_conn, _cursor, statement, parameters, _context, _executemany):
            if "SELECT" in statement:
                statements.append((statement, parameters))

        event.listen(engine, "before_cursor_execute", capture)
        try:
            overview = store.overview(owner, [host], now=NOW)
            page = store.stopped_ids(owner, [host], now=NOW, limit=1)
            sid, stamp = page[-1]
            tail = store.stopped_ids(owner, [host], now=NOW, limit=1, cursor=(stamp, sid))
        finally:
            event.remove(engine, "before_cursor_execute", capture)
        assert {sid, tail[0][0]} == {child, failed}
        assert overview["stopped"] == 2
        assert overview["failed"] == 1
        assert overview["moving"]["background"] == 1
        assert overview["by_project"] == [{"project": None, "stopped": 2, "moving": 1}]
        return statements

    baseline = read()
    with engine.begin() as db:
        db.execute(
            insert(SqlConversationMetadata),
            [
                {
                    "id": uuid4().hex,
                    "liveness_owner_id": "someone-else@example.test",
                    "liveness_state": "idle",
                    "idle_since": NOW - 200,
                }
                for _ in range(2_000)
            ],
        )
        if engine.dialect.name == "postgresql":
            db.exec_driver_sql("ANALYZE omnigent_conversation_metadata")
    seeded = read()
    assert len(seeded) == len(baseline)
    if engine.dialect.name == "postgresql":
        with engine.connect() as db:
            list_query, params = seeded[1]
            plan = db.exec_driver_sql(
                f"EXPLAIN (ANALYZE, FORMAT JSON) {list_query}", params
            ).scalar_one()
        assert "ix_session_liveness_owner_state_idle" in str(plan)
    assert store.overview(owner, [], now=NOW)["stopped"] == 0
    assert store.stopped_ids(owner, [], now=NOW, limit=50) == []
    permissions = SqlAlchemyPermissionStore(db_uri)
    new_owner = "new-owner@example.test"
    permissions.ensure_user(new_owner)
    assert permissions.reassign_user_grants(owner, new_owner) == 3
    assert store.overview(owner, [host], now=NOW)["stopped"] == 0
    assert store.overview(new_owner, [host], now=NOW)["stopped"] == 2


def test_schedule_and_reminder_edges_update_the_earliest_wake(db_uri):
    conversations = SqlAlchemyConversationStore(db_uri)
    store = SessionLivenessStore(conversations)
    scheduled = SqlAlchemyScheduledTaskStore(db_uri)
    scheduled.configure_dispatch(True)
    reminders = ReminderStore(db_uri)
    owner = RESERVED_USER_LOCAL
    first = _seed(db_uri)
    second = _seed(db_uri)
    now = int(time.time())
    session_live_state.configure(conversations, liveness_store=store)

    def snapshot(sid):
        session_live_state.submit("test_barrier", lambda: None).result(timeout=10)
        return conversations.get_conversation(sid).task_board_liveness

    try:
        timer = scheduled.create(
            uuid4().hex,
            "Timer",
            "Wake",
            timer_rule(600, repeat=False),
            None,
            uuid4().hex,
            "UTC",
            session_mode="continue",
            session_id=first,
            first_run_at=now + 600,
            schedule_anchor=now,
            kind="timer",
        )
        assert snapshot(first).next_wake_at == now + 600
        reminder = reminders.create(
            owner,
            "test",
            target=f"session:{first}",
            text="Check in",
            when={"at": now + 300},
            now=now,
        )
        assert snapshot(first).next_wake_at == now + 300
        reminders.update(owner, reminder.id, target=f"session:{second}", now=now)
        assert snapshot(first).next_wake_at == now + 600
        assert snapshot(second).next_wake_at == now + 300
        scheduled.update(timer.id, state="paused")
        assert snapshot(first).next_wake_at is None
        reminders.cancel(owner, reminder.id, now=now)
        assert snapshot(second).next_wake_at is None
    finally:
        session_live_state.configure(None)


def test_split_database_startup_seeds_existing_timers_and_children(split_db_conversation_store):
    conversations = split_db_conversation_store
    store = SessionLivenessStore(conversations)
    agent = uuid4().hex
    parent = conversations.create_conversation(agent_id=agent)
    child = conversations.create_conversation(agent_id=agent, parent_conversation_id=parent.id)
    scheduled = conversations.create_conversation(agent_id=agent)
    now = time.time()
    owner = RESERVED_USER_LOCAL
    conversations.set_session_live_status(child.id, "running")
    ReminderStore(conversations.storage_location).create(
        owner,
        "test",
        target=f"session:{scheduled.id}",
        text="Wake up",
        when={"at": now + 600},
        now=now,
    )
    ids = {parent.id, child.id, scheduled.id}
    assert store.get_many(owner, ids, (), now=now) == {}
    store.seed_existing_sessions()
    assert store.get_many(owner, ids, (), now=now) == {
        parent.id: "children",
        child.id: "running",
        scheduled.id: "timer",
    }


def test_departed_tunnel_clears_shared_reports_without_its_process_cache(db_uri):
    conversations = SqlAlchemyConversationStore(db_uri)
    store = SessionLivenessStore(conversations)
    runner = "runner-test"
    sid = _seed(db_uri, runner=runner)
    store.refresh(sid, runner_edge=RunnerLivenessEdge(runner, 1, True, connection_at=50), now=NOW)
    assert store.get_many(RESERVED_USER_LOCAL, {sid}, (), now=NOW)[sid] == "background"
    other_replica = SessionLivenessStore(SqlAlchemyConversationStore(db_uri))
    other_replica.clear_runner_reports(runner, 50, reconnect=False)
    assert conversations.get_conversation(sid).task_board_liveness.state == "idle"
    assert not store.refresh(
        sid, runner_edge=RunnerLivenessEdge(runner, 2, True, connection_at=50), now=NOW
    )
    assert store.refresh(
        sid, runner_edge=RunnerLivenessEdge(runner, 1, True, connection_at=51), now=NOW
    )
    other_replica.clear_runner_reports(runner, 50, reconnect=False)
    assert conversations.get_conversation(sid).task_board_liveness.state == "background"
    with pytest.raises(ValueError, match="replaced connection"):
        store.refresh(
            sid, runner_edge=RunnerLivenessEdge(runner, 5, True, connection_at=50), now=NOW
        )


def test_replica_crash_expires_runner_work_and_refreshes_ancestors(db_uri):
    conversations = SqlAlchemyConversationStore(db_uri)
    store = SessionLivenessStore(conversations)
    parent = _seed(db_uri)
    worker = _seed(db_uri, parent=parent, root=parent, runner="worker")
    timer = _seed(db_uri, parent=parent, root=parent, runner="timer")
    live = _seed(db_uri, runner="live")
    for session_id, report in (
        (worker, RunnerLivenessEdge("worker", 1, True, connection_at=NOW)),
        (timer, RunnerLivenessEdge("timer", 1, wake_at=NOW + 1000, connection_at=NOW)),
        (live, RunnerLivenessEdge("live", 1, True, connection_at=NOW)),
    ):
        store.refresh(session_id, runner_edge=report, now=NOW)
    conversations.touch_runner_liveness(["worker", "timer", "live"], int(NOW))

    # A different replica survives. No disconnect callback or reconnect reaches it.
    survivor = SessionLivenessStore(SqlAlchemyConversationStore(db_uri))
    expires_at = NOW + RUNNER_LIVENESS_TTL_S
    assert survivor.expire_runner_reports(now=expires_at) == 0
    conversations.touch_runner_liveness(["live"], int(expires_at))
    assert survivor.expire_runner_reports(now=expires_at + 1) == 2
    assert survivor.expire_runner_reports(now=expires_at + 2) == 0

    states = survivor.get_many(
        RESERVED_USER_LOCAL, {parent, worker, timer, live}, (), now=expires_at + 121
    )
    assert states == {parent: "stopped", worker: "stopped", timer: "stopped", live: "background"}


def test_confirmed_host_stop_refreshes_parent_projection(db_uri):
    conversations = SqlAlchemyConversationStore(db_uri)
    store = SessionLivenessStore(conversations)
    runner = "runner-test"
    parent = _seed(db_uri)
    child = _seed(db_uri, parent=parent, root=parent, runner=runner)
    session_live_state.configure(conversations, liveness_store=store)
    try:
        conversations.set_session_live_status(child, "running")
        store.refresh(child, now=NOW)
        assert conversations.get_conversation(parent).task_board_liveness.state == "children"
        assert conversations.settle_intentionally_stopped_session(child, runner)
        session_live_state.submit("test_barrier", lambda: None).result(timeout=10)
        assert conversations.get_conversation(child).task_board_liveness.state == "idle"
        assert conversations.get_conversation(parent).task_board_liveness.state == "idle"
    finally:
        session_live_state.configure(None)


def test_mysql_parent_refresh_observes_the_other_child_commit(db_uri):
    engine = get_or_create_engine(db_uri)
    if engine.dialect.name != "mysql":
        pytest.skip("MySQL repeatable-read regression")
    conversations = SqlAlchemyConversationStore(db_uri)
    store = SessionLivenessStore(conversations)
    parent = _seed(db_uri)
    first = _seed(db_uri, parent=parent, root=parent)
    second = _seed(db_uri, parent=parent, root=parent)
    store.refresh(first, shells=1, now=NOW - 200)
    store.refresh(second, now=NOW - 200)
    read_leaf = Event()
    other_committed = Event()

    def pause_after_read(_conn, _cursor, statement, parameters, _context, _executemany):
        # Stop after the first non-locking AP read has established the
        # consistent snapshot, before that transaction reaches the parent.
        if (
            "SELECT conversations.archived" in statement
            and bytes.fromhex(first) in parameters.values()
        ):
            read_leaf.set()
            assert other_committed.wait(timeout=10)

    event.listen(engine, "after_cursor_execute", pause_after_read)
    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            pending = executor.submit(store.refresh, first, shells=0, now=NOW)
            try:
                assert read_leaf.wait(timeout=10)
                store.refresh(second, shells=1, now=NOW)
            finally:
                other_committed.set()
            pending.result(timeout=10)
    finally:
        event.remove(engine, "after_cursor_execute", pause_after_read)
    assert store.get_many(RESERVED_USER_LOCAL, {parent}, (), now=NOW + 120) == {parent: "children"}


def test_known_create_fields_never_overwrite_a_newer_projection(db_uri):
    conversations = SqlAlchemyConversationStore(db_uri)
    store = SessionLivenessStore(conversations)
    sid = _seed(db_uri)
    created = LivenessInputs(
        archived=False,
        root_conversation_id=sid,
        parent_conversation_id=None,
        updated_at=int(NOW) - 500,
        agent_id=uuid4().hex,
    )
    with Session(get_or_create_engine(db_uri)) as db, db.begin():
        db.execute(update(SqlConversation).where(SqlConversation.id == sid).values(archived=True))
    # The archive's edge refreshes first; the create's edge arrives later with its snapshot.
    store.refresh(sid, now=NOW)
    store.refresh(sid, now=NOW, known=created)
    with Session(get_or_create_engine(db_uri)) as db:
        row = db.get(SqlConversationMetadata, (0, sid))
        assert row is not None
        assert row.liveness_state == "archived"
