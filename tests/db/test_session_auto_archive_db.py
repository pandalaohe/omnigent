"""Database-backend tests for idle auto-archive.

Runs against whichever backend ``db_uri`` targets (SQLite, PostgreSQL, MySQL or
CockroachDB) so the candidate scan, the locked conditional archive and every
exclusion are verified on all four engines.
"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import insert, text

from omnigent.db.db_models import (
    SqlConversation,
    SqlConversationMetadata,
    SqlDetachedCard,
    SqlScheduledTask,
    SqlScheduledTaskRun,
    current_workspace_id,
)
from omnigent.db.enum_codecs import (
    encode_scheduled_task_run_status,
    encode_scheduled_task_state,
    encode_session_live_status,
)
from omnigent.db.utils import get_or_create_engine
from omnigent.server.session_auto_archive import PROVENANCE_LABELS
from omnigent.stores.conversation_store import (
    ARCHIVED_AT_LABEL_KEY,
    PINNED_LABEL_KEY,
    RETAIN_LABEL_KEY,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

_DAY = 86_400
_NOW = int(datetime(2026, 12, 13, 12, 0, 0, tzinfo=UTC).timestamp())
_OLD = _NOW - 30 * _DAY


def _idle(engine, *session_ids: str, **values: object) -> None:
    with engine.begin() as connection:
        for session_id in session_ids:
            connection.execute(
                SqlConversation.__table__.update()
                .where(
                    SqlConversation.workspace_id == current_workspace_id(),
                    SqlConversation.id == session_id,
                )
                .values(updated_at=_OLD, **values)
            )


def _explain(engine, sql: str) -> str:
    """Return one statement's plan text on whichever backend is under test."""
    dialect = engine.dialect.name
    with engine.connect() as connection:
        if dialect == "sqlite":
            return "\n".join(
                str(row[-1])
                for row in connection.exec_driver_sql(f"EXPLAIN QUERY PLAN {sql}").all()
            )
        if dialect == "mysql":
            return str(connection.exec_driver_sql(f"EXPLAIN FORMAT=JSON {sql}").scalar())
        return "\n".join(str(row[0]) for row in connection.exec_driver_sql(f"EXPLAIN {sql}").all())


def _assert_no_full_scan(engine, plan: str) -> None:
    """Fail when the plan walks the conversations table instead of the index."""
    print(f"plan on {engine.dialect.name}:\n{plan}")
    assert "ix_conversations_archived_updated" in plan
    if engine.dialect.name == "sqlite":
        for line in plan.splitlines():
            if "SCAN conversations" in line:
                assert "USING" in line, f"heap scan without an index: {line}"
    elif engine.dialect.name == "mysql":
        assert '"type": "ALL"' not in plan, plan
        # A workspace ``ref`` plus a filesort reads and sorts every row of the
        # workspace per page. An equality on the boolean column is what lets
        # MySQL keep walking this index in ``updated_at`` order instead.
        assert '"using_filesort": false' in plan, plan
        assert '"key": "ix_conversations_archived_updated"' in plan, plan
    else:
        assert "Seq Scan on conversations" not in plan, plan
        assert "full scan" not in plan.lower(), plan


def test_db_idle_scans_stay_index_seeks(db_uri: str) -> None:
    """The per-sweep candidate scan must read like the candidate set, not the table.

    Upstream reverted its first auto-archive attempt (#17285 -> #17501) for
    per-replica full-table scans and a backfill. The table here holds far more
    fresh rows than idle ones, so a plan that walks it (heap scan, ``type: ALL``,
    plain ``SCAN``, or a workspace ref with a filesort) makes the hourly sweep's
    cost follow the table instead of its candidates, and this test fails on the
    shape of the plan. Workspace
    discovery is not on this path: the sweeper caches it and refreshes daily
    (tests/server/test_session_auto_archive.py).
    """
    store = SqlAlchemyConversationStore(db_uri)
    engine = get_or_create_engine(db_uri)
    idle = [store.create_conversation(title=f"idle-{index}") for index in range(200)]
    _idle(engine, *[session.id for session in idle])
    bulk = [
        {
            "workspace_id": current_workspace_id(),
            "id": f"{index:032x}",
            "created_at": _NOW - 60,
            "updated_at": _NOW,
            "title": f"fresh-{index}",
            "parent_conversation_id": None,
            "root_conversation_id": f"{index:032x}",
            "next_position": 0,
            "agent_id": None,
            "session_overrides": None,
            "archived": False,
            "archived_at": None,
            "archive_revision": 0,
            "archive_locked": False,
            "cancel_generation": 0,
        }
        for index in range(20_000)
    ]
    with engine.begin() as connection:
        connection.execute(insert(SqlConversation), bulk)
    dialect = engine.dialect.name
    statements = {
        "candidates": store._idle_archive_candidates_stmt(
            updated_before=_NOW, tier="top_level", limit=200
        ),
    }
    compiled = {
        name: str(stmt.compile(dialect=engine.dialect, compile_kwargs={"literal_binds": True}))
        for name, stmt in statements.items()
    }
    # Statistics first, in its own transaction: CockroachDB refuses a multi-statement
    # transaction that mixes a schema change (ANALYZE) with a read.
    with engine.begin() as connection:
        if dialect == "sqlite":
            connection.exec_driver_sql("ANALYZE")
        elif dialect == "mysql":
            connection.exec_driver_sql("ANALYZE TABLE conversations").all()
        else:
            connection.exec_driver_sql("ANALYZE conversations")
    for name, sql in compiled.items():
        plan = _explain(engine, sql)
        print(f"{name} plan on {dialect}:\n{plan}")
        _assert_no_full_scan(engine, plan)


def test_db_conditional_archive_and_exclusions(db_uri: str) -> None:
    """One engine's worth of locked archive decisions, including every exclusion."""
    store = SqlAlchemyConversationStore(db_uri)
    engine = get_or_create_engine(db_uri)

    idle = store.create_conversation(title="idle")
    busy = store.create_conversation(title="busy")
    pinned = store.create_conversation(title="pinned")
    retained = store.create_conversation(title="retained")
    scheduled = store.create_conversation(title="scheduled")
    background = store.create_conversation(title="background")
    _idle(engine, idle.id, busy.id, pinned.id, retained.id, scheduled.id, background.id)
    with engine.begin() as connection:
        connection.execute(
            SqlConversationMetadata.__table__.update()
            .where(SqlConversationMetadata.id == busy.id)
            .values(live_status=encode_session_live_status("waiting"))
        )
        connection.execute(
            SqlConversationMetadata.__table__.update()
            .where(SqlConversationMetadata.id == background.id)
            .values(background_work_running=True)
        )
        connection.execute(
            insert(SqlScheduledTask).values(
                id="5" * 32,
                workspace_id=current_workspace_id(),
                name="timer",
                prompt="go",
                rrule="FREQ=DAILY",
                timezone="UTC",
                state=encode_scheduled_task_state("active"),
                kind=3,
                session_id=scheduled.id,
                agent_id="cd" * 16,
                next_run_at=_NOW + _DAY,
                created_at=_NOW - _DAY,
                updated_at=_NOW - _DAY,
            )
        )
    store.set_labels(pinned.id, {PINNED_LABEL_KEY + ".alice": "1"})
    store.set_labels(retained.id, {RETAIN_LABEL_KEY: "1"})

    cutoff = _NOW - 7 * _DAY
    outcomes = {
        session_id: store.archive_conversation_if_idle(
            session_id, idle_before=cutoff, now=_NOW, provenance=PROVENANCE_LABELS
        )
        for session_id in (idle.id, busy.id, pinned.id, retained.id, scheduled.id, background.id)
    }

    assert outcomes == {
        idle.id: "archived",
        busy.id: "busy",
        pinned.id: "pinned",
        retained.id: "pinned",
        scheduled.id: "scheduled_or_timer",
        background.id: "busy",
    }
    archived = store.get_conversation(idle.id)
    assert archived is not None and archived.archived is True
    assert archived.labels[ARCHIVED_AT_LABEL_KEY] == str(_NOW)
    for session_id in (busy.id, pinned.id, retained.id, scheduled.id, background.id):
        conversation = store.get_conversation(session_id)
        assert conversation is not None and conversation.archived is False


def test_db_scheduled_run_and_detached_card_block(db_uri: str) -> None:
    """Rows that live on the Omnigent database still gate the transition."""
    store = SqlAlchemyConversationStore(db_uri)
    engine = get_or_create_engine(db_uri)
    running_run = store.create_conversation(title="run")
    carded = store.create_conversation(title="card")
    _idle(engine, running_run.id, carded.id)
    with engine.begin() as connection:
        connection.execute(
            insert(SqlScheduledTaskRun).values(
                id="6" * 32,
                workspace_id=current_workspace_id(),
                scheduled_task_id="7" * 32,
                conversation_id=running_run.id,
                status=encode_scheduled_task_run_status("starting"),
                scheduled_at=_NOW - 30,
            )
        )
        connection.execute(
            insert(SqlDetachedCard).values(
                workspace_id=current_workspace_id(),
                elicitation_id="elicit-db",
                session_id=carded.id,
                kind="question",
                state="pending",
                mirror=False,
                params="{}",
                payload="{}",
                created_at=_NOW - 60,
                expires_at=_NOW + 600,
            )
        )

    cutoff = _NOW - 7 * _DAY
    assert (
        store.archive_conversation_if_idle(running_run.id, idle_before=cutoff, now=_NOW)
        == "scheduled_or_timer"
    )
    assert (
        store.archive_conversation_if_idle(carded.id, idle_before=cutoff, now=_NOW)
        == "pending_prompt"
    )


def test_db_blockers_and_parent_ids_are_bulk_reads(db_uri: str) -> None:
    """The preview's bulk classification agrees with the locked transition."""
    store = SqlAlchemyConversationStore(db_uri)
    engine = get_or_create_engine(db_uri)
    parent = store.create_conversation(title="parent")
    child = store.create_conversation(parent_conversation_id=parent.id)
    idle = store.create_conversation(title="idle")
    _idle(engine, parent.id, child.id, idle.id)

    parents = store.idle_archive_parent_ids([parent.id, child.id, idle.id])
    blockers = store.idle_archive_blockers(
        [parent.id, child.id, idle.id], idle_before=_NOW - 7 * _DAY, now=_NOW
    )

    assert parents == {parent.id}
    assert parent.id not in blockers and idle.id not in blockers
    assert (
        store.archive_conversation_if_idle(idle.id, idle_before=_NOW - 7 * _DAY, now=_NOW)
        == "archived"
    )
    # The archived row now reads as not idle: its clock moved to the archive time.
    assert store.idle_archive_blockers([idle.id], idle_before=_NOW - 7 * _DAY, now=_NOW) == {
        idle.id: "not_idle"
    }


def test_db_workspace_discovery(db_uri: str) -> None:
    """The cross-workspace discovery only lists workspaces with idle rows."""
    store = SqlAlchemyConversationStore(db_uri)
    engine = get_or_create_engine(db_uri)
    idle = store.create_conversation(title="idle")
    fresh = store.create_conversation(title="fresh")
    _idle(engine, idle.id)

    assert store.list_workspace_ids_with_unarchived_before(updated_before=_NOW - 7 * _DAY) == [
        current_workspace_id()
    ]
    assert store.list_workspace_ids_with_unarchived_before(updated_before=_OLD) == []
    with engine.begin() as connection:
        connection.execute(text("SELECT 1"))
    assert fresh.updated_at > _OLD
