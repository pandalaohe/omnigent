from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from uuid import uuid4

import pytest
from sqlalchemy import event, insert, select, update
from sqlalchemy.orm import Session

from omnigent.db.db_models import SqlConversation, SqlConversationMetadata, SqlSessionPermission
from omnigent.db.utils import get_or_create_engine
from omnigent.runtime import pending_elicitations
from omnigent.server import session_live_state
from omnigent.server.attention.reminders import ReminderStore
from omnigent.server.auth import LEVEL_OWNER, RESERVED_USER_LOCAL
from omnigent.server.scheduled.schedule import timer_rule
from omnigent.session_liveness import RunnerLivenessEdge
from omnigent.stores.conversation_store import RUNNER_LIVENESS_TTL_S
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore
from omnigent.stores.session_liveness_store import SessionLivenessStore
from tests._helpers.statements import recorded_statements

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


@pytest.mark.parametrize("move_before_create_refresh", [False, True])
def test_succession_refreshes_moved_sessions_and_both_roots(
    db_uri, monkeypatch, move_before_create_refresh
):
    conversations = SqlAlchemyConversationStore(db_uri)
    store = SessionLivenessStore(conversations)
    monkeypatch.setattr(session_live_state, "_liveness_store", store)
    old_root = _seed(db_uri)
    new_root = _seed(db_uri)
    existing_child = _seed(db_uri, parent=old_root, root=old_root)
    new_child = _seed(db_uri, parent=existing_child, root=old_root)
    siblings = [_seed(db_uri, parent=old_root, root=old_root) for _ in range(8)]
    store.refresh(new_root)
    store.refresh(existing_child, shells=1)

    assert conversations.get_conversation(old_root).task_board_liveness.state == "children"
    if not move_before_create_refresh:
        session_live_state.note_liveness_edge(new_child)
        session_live_state.submit("test_barrier", lambda: None).result(timeout=10)

    engine = get_or_create_engine(db_uri)
    child_reads = []

    def count_child_reads(_conn, _cursor, stmt, _parameters, _context, _executemany):
        if (
            stmt.split()[:4] == ["SELECT", "conversations.id", "FROM", "conversations"]
            and "conversations.parent_conversation_id =" in stmt
        ):
            child_reads.append(stmt)

    event.listen(engine, "before_cursor_execute", count_child_reads)
    try:
        _, moved = conversations.reassign_live_children(old_root, new_root, "rcpt-liveness")
        assert set(moved) == {existing_child, new_child, *siblings}
        if move_before_create_refresh:
            session_live_state.note_liveness_edge(new_child)
        session_live_state.submit("test_barrier", lambda: None).result(timeout=10)
    finally:
        event.remove(engine, "before_cursor_execute", count_child_reads)
    assert len(child_reads) == len(moved) + 2 + int(move_before_create_refresh)

    metadata = SqlConversationMetadata
    with Session(get_or_create_engine(db_uri)) as db:
        roots = dict(
            db.execute(
                select(metadata.id, metadata.liveness_root_id).where(
                    metadata.id.in_([existing_child, new_child])
                )
            )
            .tuples()
            .all()
        )
    assert roots == {existing_child: new_root, new_child: new_root}
    assert conversations.get_conversation(old_root).task_board_liveness.state == "idle"
    assert conversations.get_conversation(new_root).task_board_liveness.state == "children"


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


def test_seed_backfills_archived_rows_in_one_update_and_keeps_live_edges(db_uri, monkeypatch):
    store = SessionLivenessStore(SqlAlchemyConversationStore(db_uri))
    root = _seed(db_uri)
    archived = [_seed(db_uri, parent=root, root=root) for _ in range(2)]
    idle = _seed(db_uri)
    edge = _seed(db_uri)
    owner = "owner@example.test"
    engine = get_or_create_engine(db_uri)
    with engine.begin() as db:
        db.execute(
            update(SqlConversation).where(SqlConversation.id.in_(archived)).values(archived=True)
        )
        db.execute(
            update(SqlConversationMetadata)
            .where(SqlConversationMetadata.id.in_(archived))
            .values(next_wake_at=NOW + 500)
        )
        db.execute(
            insert(SqlSessionPermission),
            {"conversation_id": root, "user_id": owner, "level": LEVEL_OWNER},
        )
    store.refresh(edge, shells=1, now=NOW)

    refreshed = []
    refresh = store.refresh

    def record_refresh(session_id, **kwargs):
        refreshed.append(session_id)
        return refresh(session_id, **kwargs)

    monkeypatch.setattr(store, "refresh", record_refresh)
    with recorded_statements(engines=[store._writes.engine]) as statements:
        store.seed_existing_sessions()
    assert set(refreshed) == {root, idle}
    bulk_updates = [
        sql for sql in statements if sql.startswith("UPDATE") and "conversations" in sql
    ]
    assert len(bulk_updates) == 1
    assert store.get_many(owner, archived, (), now=NOW) == dict.fromkeys(archived, "archived")
    assert store.get_many(RESERVED_USER_LOCAL, [idle, edge], (), now=NOW) == {
        idle: "stopped",
        edge: "background",
    }
    with Session(engine) as db:
        for session_id in archived:
            row = db.get(SqlConversationMetadata, (0, session_id))
            assert row.liveness_seeded and row.liveness_archived
            assert row.liveness_root_id == root and row.next_wake_at is None

    refreshed.clear()
    store.seed_existing_sessions()
    assert refreshed == []


def test_split_database_startup_seeds_existing_timers_and_children(db_uri, tmp_path, monkeypatch):
    conversations = SqlAlchemyConversationStore(db_uri, f"sqlite:///{tmp_path}/conversations.db")
    store = SessionLivenessStore(conversations)
    agent = uuid4().hex
    parent = conversations.create_conversation(agent_id=agent)
    child = conversations.create_conversation(agent_id=agent, parent_conversation_id=parent.id)
    scheduled = conversations.create_conversation(agent_id=agent)
    # UUIDs can contain bytes that are invalid as text in the metadata DB.
    archived = {
        conversations.create_conversation(agent_id=agent, conversation_id="ff" * 15 + suffix).id
        for suffix in ("01", "02")
    }
    with conversations._conv_session("archive_test_fixture") as db:
        db.execute(
            update(SqlConversation).where(SqlConversation.id.in_(archived)).values(archived=True)
        )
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
    ids = {parent.id, child.id, scheduled.id, *archived}
    assert store.get_many(owner, ids, (), now=now) == {}
    refresh = store.refresh

    def refresh_live(session_id, **kwargs):
        assert session_id not in archived
        return refresh(session_id, **kwargs)

    monkeypatch.setattr(store, "refresh", refresh_live)
    store.seed_existing_sessions()
    assert store.get_many(owner, ids, (), now=now) == {
        parent.id: "children",
        child.id: "running",
        scheduled.id: "timer",
        **dict.fromkeys(archived, "archived"),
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
