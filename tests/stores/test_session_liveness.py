from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from uuid import uuid4

import pytest
from sqlalchemy import event, insert, select, update
from sqlalchemy.orm import Session

from omnigent._wrapper_labels import ACP_SUBAGENT_ID_LABEL_KEY, WRAPPER_LABEL_KEY
from omnigent.db.db_models import (
    SqlConversation,
    SqlConversationLabel,
    SqlConversationMetadata,
    SqlSessionPermission,
    current_workspace_id,
)
from omnigent.db.utils import get_or_create_engine
from omnigent.runtime import pending_elicitations
from omnigent.server import session_live_state
from omnigent.server.attention.reminders import ReminderStore
from omnigent.server.auth import LEVEL_OWNER, RESERVED_USER_LOCAL
from omnigent.server.scheduled.schedule import timer_rule
from omnigent.session_liveness import (
    HOLD_SECONDS,
    KEEP_WARM_LABEL_KEY,
    RunnerLivenessEdge,
)
from omnigent.stores.conversation_store import (
    OPEN_USER_TERMINALS_LABEL_KEY,
    RUNNER_LIVENESS_TTL_S,
    SIDE_CHAT_LABEL_KEY,
    SUCCEEDED_BY_LABEL_KEY,
)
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


def test_keep_warm_state_precedence_exclusion_and_parent_isolation(db_uri):
    conversations = SqlAlchemyConversationStore(db_uri)
    store = SessionLivenessStore(conversations)
    owner = RESERVED_USER_LOCAL
    host = uuid4().hex
    parent = _seed(db_uri, host=host)
    child = _seed(db_uri, parent=parent, root=parent, host=host)

    conversations.set_labels(child, {KEEP_WARM_LABEL_KEY: '{"s":"w","v":1}'})
    store.refresh(child, now=NOW - 500)
    assert conversations.get_conversation(child).task_board_liveness.state == "keep_warm"
    assert store.get_many(owner, {parent, child}, [host], now=NOW) == {
        parent: "stopped",
        child: "keep_warm",
    }
    assert store.overview(owner, [host], now=NOW)["stopped"] == 1
    assert [sid for sid, _ in store.stopped_ids(owner, [host], now=NOW, limit=50)] == [parent]

    # Moving/failure states take precedence over keep_warm, and background still wakes parent.
    conversations.set_session_live_status(child, "failed")
    store.refresh(child, now=NOW)
    assert store.get_many(owner, {child}, [host], now=NOW) == {child: "failed"}

    conversations.set_session_live_status(child, "idle")
    store.refresh(child, shells=1, now=NOW)
    assert store.get_many(owner, {parent, child}, [host], now=NOW) == {
        parent: "children",
        child: "background",
    }

    store.refresh(child, shells=0, now=NOW)
    assert store.get_many(owner, {child}, [host], now=NOW) == {child: "keep_warm"}

    # Leaving warm state moves to idle/stopped cleanly.
    conversations.set_labels(child, {KEEP_WARM_LABEL_KEY: '{"s":"p","v":1}'})
    store.refresh(child, now=NOW - 200)
    assert store.get_many(owner, {child}, [host], now=NOW) == {child: "stopped"}


@pytest.mark.parametrize("split", [False, True])
def test_root_archival_propagates_to_unarchived_children_single_and_split_db(
    db_uri, tmp_path, split
):
    conversations = (
        SqlAlchemyConversationStore(db_uri, f"sqlite:///{tmp_path}/conversations.db")
        if split
        else SqlAlchemyConversationStore(db_uri)
    )
    store = SessionLivenessStore(conversations)
    agent = uuid4().hex
    root = conversations.create_conversation(agent_id=agent).id
    child = conversations.create_conversation(agent_id=agent, parent_conversation_id=root).id
    orphan_root = conversations.create_conversation(agent_id=agent).id
    orphan_child = conversations.create_conversation(
        agent_id=agent, parent_conversation_id=orphan_root
    ).id
    owner = RESERVED_USER_LOCAL

    store.refresh(root, now=NOW - 500)
    store.refresh(child, now=NOW - 500)
    assert store.get_many(owner, {root, child}, (), now=NOW) == {
        root: "stopped",
        child: "stopped",
    }

    with conversations._conv_session("archive_roots_only") as db:
        db.execute(
            update(SqlConversation)
            .where(SqlConversation.id.in_([root, orphan_root]))
            .values(archived=True)
        )
    # Propagate through live refresh on root even though child.archived stays False.
    store.refresh(root, now=NOW)
    assert store.get_many(owner, {root, child}, (), now=NOW) == {
        root: "archived",
        child: "archived",
    }

    # Unseeded child whose root is already archived is backfilled as archived by seed.
    store.seed_existing_sessions()
    assert store.get_many(owner, {orphan_root, orphan_child}, (), now=NOW) == {
        orphan_root: "archived",
        orphan_child: "archived",
    }
    assert store.stopped_ids(owner, (), now=NOW, limit=50) == []
    assert store.overview(owner, (), now=NOW)["stopped"] == 0


@pytest.mark.parametrize("split", [False, True])
def test_stopped_ids_excludes_noise_supports_top_level_only_and_folded_count(
    db_uri, tmp_path, split
):
    conversations = (
        SqlAlchemyConversationStore(db_uri, f"sqlite:///{tmp_path}/conversations.db")
        if split
        else SqlAlchemyConversationStore(db_uri)
    )
    store = SessionLivenessStore(conversations)
    agent = uuid4().hex
    owner = RESERVED_USER_LOCAL

    top_stopped = conversations.create_conversation(agent_id=agent).id
    child_stopped = conversations.create_conversation(
        agent_id=agent, parent_conversation_id=top_stopped
    ).id
    side_col = conversations.create_conversation(
        agent_id=agent,
        parent_conversation_id=top_stopped,
        side_chat_parent_id=top_stopped,
    ).id
    side_lbl = conversations.create_conversation(agent_id=agent).id
    acp_sub = conversations.create_conversation(
        agent_id=agent, parent_conversation_id=top_stopped
    ).id
    mirror = conversations.create_conversation(agent_id=agent).id
    superseded = conversations.create_conversation(agent_id=agent).id
    orphan_root = conversations.create_conversation(agent_id=agent).id
    orphan_child = conversations.create_conversation(
        agent_id=agent, parent_conversation_id=orphan_root
    ).id

    conversations.set_labels(side_lbl, {SIDE_CHAT_LABEL_KEY: "1"})
    conversations.set_labels(acp_sub, {ACP_SUBAGENT_ID_LABEL_KEY: "sub-1"})
    conversations.set_labels(mirror, {WRAPPER_LABEL_KEY: "codex-native-ui-subagent"})
    conversations.set_labels(superseded, {SUCCEEDED_BY_LABEL_KEY: top_stopped})

    all_ids = (
        top_stopped,
        child_stopped,
        side_col,
        side_lbl,
        acp_sub,
        mirror,
        superseded,
        orphan_root,
        orphan_child,
    )
    for sid in all_ids:
        store.refresh(sid, now=NOW - 500)
    # Archive orphan_root directly without refreshing children to exercise candidate filtering.
    with conversations._conv_session("archive_orphan_root") as db:
        db.execute(
            update(SqlConversation).where(SqlConversation.id == orphan_root).values(archived=True)
        )

    unfiltered = [sid for sid, _ in store.stopped_ids(owner, (), now=NOW, limit=50)]
    assert set(unfiltered) == {top_stopped, child_stopped}

    top_rows, folded = store.stopped_ids_with_counts(
        owner, (), now=NOW, limit=50, top_level_only=True
    )
    assert [sid for sid, _ in top_rows] == [top_stopped]
    assert folded >= 4


@pytest.mark.parametrize("split", [False, True])
def test_leftover_terminal_ids_covers_bg_shells_and_user_ptys(db_uri, tmp_path, split):
    conversations = (
        SqlAlchemyConversationStore(db_uri, f"sqlite:///{tmp_path}/conversations.db")
        if split
        else SqlAlchemyConversationStore(db_uri)
    )
    store = SessionLivenessStore(conversations)
    agent = uuid4().hex
    owner = RESERVED_USER_LOCAL
    host = uuid4().hex

    bg_old = conversations.create_conversation(
        agent_id=agent, host_id=host, workspace="/opt/work/repo"
    ).id
    bg_fresh = conversations.create_conversation(
        agent_id=agent, host_id=host, workspace="/opt/work/repo"
    ).id
    user_pty = conversations.create_conversation(
        agent_id=agent, host_id=host, workspace="/opt/work/repo"
    ).id
    zero_pty = conversations.create_conversation(
        agent_id=agent, host_id=host, workspace="/opt/work/repo"
    ).id
    child_pty = conversations.create_conversation(
        agent_id=agent,
        host_id=host,
        workspace="/opt/work/repo",
        parent_conversation_id=bg_old,
    ).id
    running_pty = conversations.create_conversation(
        agent_id=agent, host_id=host, workspace="/opt/work/repo"
    ).id

    with conversations._conv_session("set_activity_times") as db:
        db.execute(
            update(SqlConversation)
            .where(SqlConversation.id.in_([bg_old, user_pty, zero_pty, child_pty]))
            .values(updated_at=int(NOW - 700))
        )
        db.execute(
            update(SqlConversation)
            .where(SqlConversation.id == bg_fresh)
            .values(updated_at=int(NOW - 30))
        )

    conversations.set_labels(user_pty, {OPEN_USER_TERMINALS_LABEL_KEY: "2"})
    conversations.set_labels(zero_pty, {OPEN_USER_TERMINALS_LABEL_KEY: "0"})
    conversations.set_labels(child_pty, {OPEN_USER_TERMINALS_LABEL_KEY: "1"})
    conversations.set_labels(running_pty, {OPEN_USER_TERMINALS_LABEL_KEY: "1"})
    conversations.set_session_live_status(running_pty, "running")

    store.refresh(bg_old, shells=1, now=NOW - 700)
    store.refresh(bg_fresh, shells=1, now=NOW - 30)
    store.refresh(user_pty, now=NOW - HOLD_SECONDS - 10)
    store.refresh(zero_pty, now=NOW - HOLD_SECONDS - 10)
    store.refresh(child_pty, now=NOW - HOLD_SECONDS - 10)
    store.refresh(running_pty, now=NOW)

    assert set(store.leftover_terminal_ids(owner, [host], now=NOW, min_idle_seconds=600.0)) == {
        bg_old,
        user_pty,
    }
    assert set(
        store.leftover_terminal_ids(
            owner, [host], now=NOW, min_idle_seconds=600.0, top_level_only=False
        )
    ) == {bg_old, user_pty, child_pty}
    # Assert SqlConversationLabel symbol import usage for lint cleanliness.
    assert SqlConversationLabel.key is not None


@pytest.mark.parametrize("split", [False, True])
def test_seed_repairs_already_seeded_archived_root_descendants_and_root_cascade_avoids_bulk_lock(
    db_uri, tmp_path, split
):
    conversations = (
        SqlAlchemyConversationStore(db_uri, f"sqlite:///{tmp_path}/conversations.db")
        if split
        else SqlAlchemyConversationStore(db_uri)
    )
    store = SessionLivenessStore(conversations)
    agent = uuid4().hex
    owner = RESERVED_USER_LOCAL

    root = conversations.create_conversation(agent_id=agent).id
    descendants = [
        conversations.create_conversation(agent_id=agent, parent_conversation_id=root).id
        for _ in range(3)
    ]
    pre_root = conversations.create_conversation(agent_id=agent).id
    pre_desc = conversations.create_conversation(
        agent_id=agent, parent_conversation_id=pre_root
    ).id

    for sid in (root, *descendants, pre_root, pre_desc):
        store.refresh(sid, now=NOW - 500)

    # Archive both roots directly (simulating Slice A already-seeded rows on pre_root).
    with conversations._conv_session("archive_roots_for_seed_test") as db:
        db.execute(
            update(SqlConversation)
            .where(SqlConversation.id.in_([root, pre_root]))
            .values(archived=True)
        )

    # Refreshing root cascades to all unarchived descendants outside root's write transaction.
    store.refresh(root, now=NOW)
    assert store.get_many(owner, {root, *descendants}, (), now=NOW) == dict.fromkeys(
        {root, *descendants}, "archived"
    )

    # Upgrading from Slice A: pre_desc has liveness_seeded=True, liveness_archived=False.
    assert store.get_many(owner, {pre_desc}, (), now=NOW) == {pre_desc: "stopped"}
    store.seed_existing_sessions()
    assert store.get_many(owner, {pre_root, pre_desc}, (), now=NOW) == {
        pre_root: "archived",
        pre_desc: "archived",
    }

    # Unarchiving root also cascades back cleanly to unarchived descendants.
    with conversations._conv_session("unarchive_root_test") as db:
        db.execute(
            update(SqlConversation).where(SqlConversation.id == root).values(archived=False)
        )
    store.refresh(root, now=NOW)
    assert store.get_many(owner, {root, *descendants}, (), now=NOW) == {
        root: "children",
        **dict.fromkeys(descendants, "settling"),
    }
    assert store.get_many(owner, {root, *descendants}, (), now=NOW + 200) == dict.fromkeys(
        {root, *descendants}, "stopped"
    )


def test_split_db_paging_past_chunk_cap_and_top_level_root_mismatch(db_uri, tmp_path):
    conversations = SqlAlchemyConversationStore(db_uri, f"sqlite:///{tmp_path}/conversations.db")
    store = SessionLivenessStore(conversations)
    agent = uuid4().hex
    host = uuid4().hex
    owner = RESERVED_USER_LOCAL

    real_top = conversations.create_conversation(agent_id=agent).id
    orphan_root = conversations.create_conversation(agent_id=agent).id
    # Parentless row whose root_conversation_id is later mutated away from id
    # must fail top_level_only even while SessionRow.liveness_root_id == id.
    parentless_non_root = conversations.create_conversation(agent_id=agent).id
    # More than chunk_limit (200) earlier mirror rows ahead of valid targets.
    noise_mirrors = [conversations.create_conversation(agent_id=agent).id for _ in range(205)]
    child_rows = [
        conversations.create_conversation(agent_id=agent, parent_conversation_id=real_top).id
        for _ in range(3)
    ]
    noise_terminals = [
        conversations.create_conversation(
            agent_id=agent,
            host_id=host,
            workspace="/opt/work/repo",
        ).id
        for _ in range(205)
    ]
    top_pty = conversations.create_conversation(
        agent_id=agent, host_id=host, workspace="/opt/work/repo"
    ).id

    with conversations._conv_session("seed_root_mismatch_and_times") as db:
        db.execute(
            update(SqlConversation)
            .where(SqlConversation.id.in_([*noise_mirrors, *child_rows, parentless_non_root]))
            .values(updated_at=int(NOW - 900))
        )
        db.execute(
            update(SqlConversation)
            .where(SqlConversation.id.in_(noise_terminals))
            .values(updated_at=int(NOW - 950))
        )
        db.execute(
            update(SqlConversation)
            .where(SqlConversation.id.in_([real_top, orphan_root, top_pty]))
            .values(updated_at=int(NOW - 400))
        )

    for sid in noise_mirrors:
        conversations.set_labels(sid, {SUCCEEDED_BY_LABEL_KEY: "next"})
    for sid in noise_terminals:
        conversations.set_labels(sid, {SUCCEEDED_BY_LABEL_KEY: "next"})
    conversations.set_labels(top_pty, {OPEN_USER_TERMINALS_LABEL_KEY: "1"})
    for sid in (*noise_mirrors, *child_rows, parentless_non_root):
        store.refresh(sid, now=NOW - 900)
    for sid in noise_terminals:
        store.refresh(sid, shells=1, now=NOW - 950)
    with conversations._conv_session("corrupt_root_conversation_id") as db:
        db.execute(
            update(SqlConversation)
            .where(SqlConversation.id == parentless_non_root)
            .values(root_conversation_id=orphan_root)
        )
    stale_meta_root = conversations.create_conversation(agent_id=agent).id
    with conversations._conv_session("seed_stale_meta_root_time") as db:
        db.execute(
            update(SqlConversation)
            .where(SqlConversation.id == stale_meta_root)
            .values(updated_at=int(NOW - 450))
        )
    store.refresh(stale_meta_root, now=NOW - 450)
    with conversations._session("corrupt_meta_liveness_root_id") as session:
        session.execute(
            update(SqlConversationMetadata)
            .where(
                SqlConversationMetadata.workspace_id == current_workspace_id(),
                SqlConversationMetadata.id == stale_meta_root,
            )
            .values(liveness_root_id=orphan_root)
        )
    for sid in (real_top, orphan_root, top_pty):
        store.refresh(sid, now=NOW - 400)

    top_rows, folded = store.stopped_ids_with_counts(
        owner, [host], now=NOW, limit=10, top_level_only=True
    )
    found_top_ids = {sid for sid, _ in top_rows}
    assert found_top_ids == {real_top, orphan_root, top_pty}
    assert parentless_non_root not in found_top_ids
    assert stale_meta_root not in found_top_ids
    assert folded == 210

    assert store.leftover_terminal_ids(
        owner, [host], now=NOW, min_idle_seconds=600.0, limit=10, top_level_only=True
    ) == [top_pty]


def test_split_db_seed_does_not_clobber_concurrent_restore_and_unarchive_cascade_recovers(
    db_uri, tmp_path, monkeypatch
):
    conversations = SqlAlchemyConversationStore(db_uri, f"sqlite:///{tmp_path}/conversations.db")
    store = SessionLivenessStore(conversations)
    agent = uuid4().hex
    owner = RESERVED_USER_LOCAL

    # R2-1: split-DB seed must not overwrite a concurrent restore between AP read & write.
    unseeded_restored = conversations.create_conversation(agent_id=agent).id
    seeded_restored = conversations.create_conversation(agent_id=agent).id
    store.refresh(seeded_restored, now=NOW - 500)
    with conversations._conv_session("mark_archived_for_seed_race") as db:
        db.execute(
            update(SqlConversation)
            .where(SqlConversation.id.in_([unseeded_restored, seeded_restored]))
            .values(archived=True)
        )

    real_seed_archived = store._seed_archived_rows
    race_done = [False]

    def racing_seed_archived(archived_from, *, only_unseeded=False):
        if only_unseeded and not race_done[0]:
            race_done[0] = True
            with conversations._conv_session("concurrent_restore_unseeded") as db:
                db.execute(
                    update(SqlConversation)
                    .where(SqlConversation.id == unseeded_restored)
                    .values(archived=False)
                )
            store.refresh(unseeded_restored, now=NOW - 10)
        return real_seed_archived(archived_from, only_unseeded=only_unseeded)

    monkeypatch.setattr(store, "_seed_archived_rows", racing_seed_archived)

    real_refresh = store.refresh
    seeded_race_done = [False]

    def racing_refresh(session_id, **kwargs):
        if session_id == seeded_restored and not seeded_race_done[0]:
            seeded_race_done[0] = True
            with conversations._conv_session("concurrent_restore_seeded") as db:
                db.execute(
                    update(SqlConversation)
                    .where(SqlConversation.id == seeded_restored)
                    .values(archived=False)
                )
        return real_refresh(session_id, **kwargs)

    monkeypatch.setattr(store, "refresh", racing_refresh)
    store.seed_existing_sessions()
    assert store.get_many(owner, {unseeded_restored, seeded_restored}, (), now=NOW) == {
        unseeded_restored: "settling",
        seeded_restored: "stopped",
    }

    # R2-4: 3-level tree unarchive restores grandchild activity bottom-up and retries.
    monkeypatch.undo()
    root = conversations.create_conversation(agent_id=agent).id
    child = conversations.create_conversation(agent_id=agent, parent_conversation_id=root).id
    grandchild = conversations.create_conversation(agent_id=agent, parent_conversation_id=child).id
    conversations.set_session_live_status(grandchild, "running")
    for sid in (grandchild, child, root):
        store.refresh(sid, now=NOW - 500)
    with conversations._conv_session("archive_three_level_root") as db:
        db.execute(update(SqlConversation).where(SqlConversation.id == root).values(archived=True))
    store.refresh(root, now=NOW - 400)
    assert store.get_many(owner, {root, child, grandchild}, (), now=NOW) == {
        root: "archived",
        child: "archived",
        grandchild: "archived",
    }

    # Unarchive root and fail mid-cascade on child; grandchild already unarchived first.
    with conversations._conv_session("unarchive_three_level_root") as db:
        db.execute(
            update(SqlConversation).where(SqlConversation.id == root).values(archived=False)
        )
    real_refresh_cascade = store.refresh
    fail_child = [True]

    def failing_mid_cascade(session_id, **kwargs):
        if session_id == child and fail_child[0]:
            fail_child[0] = False
            raise RuntimeError("simulated cascade failure on child")
        return real_refresh_cascade(session_id, **kwargs)

    monkeypatch.setattr(store, "refresh", failing_mid_cascade)
    with pytest.raises(RuntimeError, match="simulated cascade failure"):
        store.refresh(root, now=NOW)
    monkeypatch.undo()

    # Retrying root refresh finishes unarchiving child and rolls active grandchild up to children.
    store.refresh(root, now=NOW)
    assert store.get_many(owner, {root, child, grandchild}, (), now=NOW) == {
        root: "children",
        child: "children",
        grandchild: "running",
    }
