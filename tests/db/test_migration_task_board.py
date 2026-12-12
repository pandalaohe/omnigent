"""The additive task schema rolls forward and back without touching existing tables."""

from __future__ import annotations

import importlib
import json
from datetime import UTC, datetime

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from sqlalchemy.orm import Session

from omnigent.db.cockroachdb import _crdb_server_version, _prepare_crdb_schema_transaction
from omnigent.db.db_models import (
    SqlProject,
    SqlTaskBoardHistory,
    SqlTaskBoardItem,
    SqlTaskBoardSource,
)
from omnigent.db.utils import _build_alembic_config, get_or_create_engine

_STORE_KEYS_REVISION = "a88c20261209"
_STORE_KEYS_PARENT = "a87p20261208"
_SESSION_TASKS_REVISION = "a89c20261209"
_SESSION_TASKS_PARENT = "a88c20261209"
_HISTORY_SEARCH_REVISION = "a90c20261209"
_HISTORY_SEARCH_PARENT = "a89c20261209"


def _alembic_command(uri: str, engine: sa.Engine, direction: str, revision: str) -> None:
    """Run Alembic on one connection matching startup's CockroachDB handling."""
    config = _build_alembic_config(uri)
    crdb_version = _crdb_server_version(engine) if engine.dialect.name == "cockroachdb" else None
    with engine.connect() as conn:
        if crdb_version is not None:
            _prepare_crdb_schema_transaction(conn, crdb_version)
        config.attributes["connection"] = conn
        if direction == "upgrade":
            command.upgrade(config, revision)
        else:
            command.downgrade(config, revision)
        conn.commit()


def test_task_board_sqlite_migration_round_trip():
    migration = importlib.import_module(
        "omnigent.db.migrations.versions.a54c20261106_add_task_board"
    )
    precision = importlib.import_module(
        "omnigent.db.migrations.versions.a55c20261106_task_board_complete_version"
    )
    snapshots = importlib.import_module(
        "omnigent.db.migrations.versions.a66c20261112_task_source_snapshots"
    )
    store_keys = importlib.import_module(
        "omnigent.db.migrations.versions.a88c20261209_add_task_board_store_keys"
    )
    session_tasks = importlib.import_module(
        "omnigent.db.migrations.versions.a89c20261209_add_task_board_session_tasks"
    )
    history_search = importlib.import_module(
        "omnigent.db.migrations.versions.a90c20261209_add_task_board_history_search"
    )
    engine = sa.create_engine("sqlite://")
    try:
        with engine.begin() as connection:
            connection.execute(sa.text("CREATE TABLE existing_data (value TEXT)"))
            with Operations.context(MigrationContext.configure(connection)):
                migration.upgrade()
                precision.upgrade()
                snapshots.upgrade()
                store_keys.upgrade()
                session_tasks.upgrade()
                history_search.upgrade()
                connection.execute(
                    sa.text(
                        "INSERT INTO task_board_sources "
                        "(owner_id, source_id, created_at, issues, source_generation) "
                        "VALUES ('retained', 'example', 1, '[]', 'generation')"
                    )
                )
                history_search.downgrade()
                session_tasks.downgrade()
                store_keys.downgrade()
                snapshots.downgrade()
                snapshots.upgrade()
                store_keys.upgrade()
                session_tasks.upgrade()
                history_search.upgrade()
                assert (
                    connection.scalar(
                        sa.text(
                            "SELECT source_generation FROM task_board_sources "
                            "WHERE owner_id = 'retained'"
                        )
                    )
                    == "generation"
                )
        with Session(engine) as session:
            session.add(
                SqlTaskBoardSource(
                    owner_id="owner",
                    source_id="example",
                    created_at=1,
                    issues=[],
                    complete_version="2026-11-06T06:30:00.0000001Z",
                )
            )
            session.add(
                SqlTaskBoardItem(
                    owner_id="owner",
                    source_id="example",
                    uid="one",
                    body={"@type": "Task", "uid": "one"},
                    progress="needs-action",
                    group_id="",
                    source_updated=1,
                    sequence=0,
                    changed_at=1,
                )
            )
            session.add(
                SqlTaskBoardHistory(
                    owner_id="owner",
                    source_id="example",
                    uid="one",
                    entry_id="created",
                    time=1,
                    kind="created",
                    entry={"id": "created"},
                )
            )
            session.commit()
            assert (
                session.scalar(
                    sa.select(SqlTaskBoardSource.complete_version).where(
                        SqlTaskBoardSource.owner_id == "owner",
                        SqlTaskBoardSource.source_id == "example",
                    )
                )
                == "2026-11-06T06:30:00.0000001Z"
            )
            assert session.scalar(sa.select(SqlTaskBoardItem.body)) == {
                "@type": "Task",
                "uid": "one",
            }
        with engine.begin() as connection:
            with Operations.context(MigrationContext.configure(connection)):
                history_search.downgrade()
                session_tasks.downgrade()
                store_keys.downgrade()
                precision.downgrade()
                migration.downgrade()
            assert set(sa.inspect(connection).get_table_names()) == {"existing_data"}
            with Operations.context(MigrationContext.configure(connection)):
                migration.upgrade()
                precision.upgrade()
                snapshots.upgrade()
                store_keys.upgrade()
                session_tasks.upgrade()
                history_search.upgrade()
            assert {
                "task_board_sources",
                "task_board_items",
                "task_board_history",
                "task_board_close_hours",
                "task_board_scope_counts",
                "task_board_session_tasks",
                "task_board_work_labels",
            } <= set(sa.inspect(connection).get_table_names())
    finally:
        engine.dispose()


def test_task_board_store_keys_is_single_head() -> None:
    """One Alembic head exists and chains a88c20261209 directly on a87p20261208."""
    script = ScriptDirectory.from_config(_build_alembic_config("sqlite://"))
    heads = script.get_heads()
    assert len(heads) == 1, f"expected a single head, got {heads!r}"
    lineage = {rev.revision for rev in script.iterate_revisions(heads[0], "base")}
    assert _STORE_KEYS_REVISION in lineage
    rev = script.get_revision(_STORE_KEYS_REVISION)
    assert rev is not None
    assert rev.down_revision == _STORE_KEYS_PARENT


def test_task_board_store_keys_migration_upgrade_backfill_downgrade(db_uri: str) -> None:
    """Upgrade creates keys/tables, backfills native + reported items, and downgrades cleanly."""
    engine = get_or_create_engine(db_uri)
    _alembic_command(db_uri, engine, "downgrade", _STORE_KEYS_PARENT)
    owner = "mig-owner@example.test"
    proj_native = "11111111111111111111111111111111"
    created_open_ts = datetime(2026, 12, 8, 1, 15, 0, tzinfo=UTC).timestamp()
    closed_ts = datetime(2026, 12, 8, 4, 45, 0, tzinfo=UTC).timestamp()
    closed_seen_ts = datetime(2026, 12, 8, 5, 10, 0, tzinfo=UTC).timestamp()
    terminal_updated_ts = datetime(2026, 12, 8, 6, 30, 0, tzinfo=UTC).timestamp()
    planned_due_ts = datetime(2026, 12, 9, 10, 0, 0, tzinfo=UTC).timestamp()
    planned_tz_ts = datetime(2026, 12, 9, 4, 0, 0, tzinfo=UTC).timestamp()  # 12:00 Asia/Shanghai

    try:
        with engine.begin() as conn:
            conn.execute(
                sa.insert(SqlProject.__table__).values(
                    workspace_id=0,
                    id=proj_native,
                    name="Native Proj",
                    user_id=owner,
                    created_at=int(created_open_ts),
                )
            )
            conn.execute(
                sa.text(
                    "INSERT INTO task_board_sources "
                    "(workspace_id, owner_id, source_id, created_at, issues, snapshot_state) "
                    "VALUES "
                    "(0, :owner, 'native', :t0, '[]', NULL), "
                    "(0, :owner, 'example-eng', :t0, '[]', NULL), "
                    "(0, :owner, 'shadow-src', :t0, '[]', :shadow_state), "
                    "(0, :owner, 'staging-src', :t0, '[]', :staging_state)"
                ),
                {
                    "owner": owner,
                    "t0": created_open_ts,
                    "shadow_state": json.dumps({"shadow": True}),
                    "staging_state": json.dumps({"phase": "staging", "id": "snap-1"}),
                },
            )
            seed_items = [
                # Native open with legacy group=project id and start/due in timeZone.
                (
                    0,
                    owner,
                    "native",
                    "nat-open",
                    json.dumps(
                        {
                            "@type": "Task",
                            "uid": "nat-open",
                            "updated": "2026-12-08T01:15:00Z",
                            "created": "2026-12-08T01:15:00Z",
                            "title": "Native open",
                            "progress": "in-process",
                            "start": "2026-12-09T12:00:00",
                            "due": "2026-12-09T18:00:00",
                            "timeZone": "Asia/Shanghai",
                            "omnigent.ai:key": "NAT-1",
                            "omnigent.ai:group": {"id": proj_native, "name": "Native Proj"},
                        }
                    ),
                    "in-process",
                    proj_native,
                    created_open_ts,
                    0,
                    None,
                    None,
                    created_open_ts,
                    None,
                ),
                # Native closed item with legacy group=project id.
                (
                    0,
                    owner,
                    "native",
                    "nat-closed",
                    json.dumps(
                        {
                            "@type": "Task",
                            "uid": "nat-closed",
                            "updated": "2026-12-08T04:45:00Z",
                            "created": "2026-12-08T02:20:00Z",
                            "title": "Native closed",
                            "progress": "completed",
                            "progressUpdated": "2026-12-08T04:45:00Z",
                            "due": "2026-12-09T10:00:00",
                            "omnigent.ai:group": {"id": proj_native, "name": "Native Proj"},
                        }
                    ),
                    "completed",
                    proj_native,
                    closed_ts,
                    1,
                    closed_ts,
                    closed_ts,
                    closed_ts,
                    None,
                ),
                # Reported open item with series group, key, and due.
                (
                    0,
                    owner,
                    "example-eng",
                    "rep-open",
                    json.dumps(
                        {
                            "@type": "Task",
                            "uid": "rep-open",
                            "updated": "2026-12-08T01:15:00Z",
                            "created": "2026-12-08T01:15:00Z",
                            "title": "Reported open",
                            "progress": "needs-action",
                            "due": "2026-12-09T10:00:00",
                            "omnigent.ai:key": "ENG-10",
                            "omnigent.ai:group": {"id": "series-a", "name": "Series A"},
                        }
                    ),
                    "needs-action",
                    "series-a",
                    created_open_ts,
                    0,
                    None,
                    None,
                    created_open_ts,
                    None,
                ),
                # Reported closed item without closed_at (falls back to closed_seen_at).
                (
                    0,
                    owner,
                    "example-eng",
                    "rep-closed-seen",
                    json.dumps(
                        {
                            "@type": "Task",
                            "uid": "rep-closed-seen",
                            "updated": "2026-12-08T05:10:00Z",
                            "created": "2026-12-08T02:20:00Z",
                            "title": "Reported closed seen",
                            "progress": "completed",
                            "omnigent.ai:key": "ENG-11",
                            "omnigent.ai:group": {"id": "series-a", "name": "Series A"},
                        }
                    ),
                    "completed",
                    "series-a",
                    closed_seen_ts,
                    0,
                    None,
                    closed_seen_ts,
                    closed_seen_ts,
                    None,
                ),
                # Legacy terminal-to-terminal item: progressUpdated (06:30) > closed_at (04:45).
                (
                    0,
                    owner,
                    "example-eng",
                    "rep-terminal-updated",
                    json.dumps(
                        {
                            "@type": "Task",
                            "uid": "rep-terminal-updated",
                            "updated": "2026-12-08T06:30:00Z",
                            "created": "2026-12-08T02:20:00Z",
                            "title": "Terminal updated",
                            "progress": "cancelled",
                            "progressUpdated": "2026-12-08T06:30:00Z",
                            "omnigent.ai:group": {"id": "series-a", "name": "Series A"},
                        }
                    ),
                    "cancelled",
                    "series-a",
                    terminal_updated_ts,
                    1,
                    closed_ts,
                    closed_ts,
                    terminal_updated_ts,
                    None,
                ),
                # Reported gone item: excluded from planned_key and counter tables.
                (
                    0,
                    owner,
                    "example-eng",
                    "rep-gone",
                    json.dumps(
                        {
                            "@type": "Task",
                            "uid": "rep-gone",
                            "updated": "2026-12-08T01:15:00Z",
                            "created": "2026-12-08T01:15:00Z",
                            "title": "Reported gone",
                            "progress": "needs-action",
                            "due": "2026-12-09T10:00:00",
                        }
                    ),
                    "needs-action",
                    "series-a",
                    created_open_ts,
                    0,
                    None,
                    None,
                    created_open_ts,
                    closed_ts,
                ),
                # Shadow source item: excluded from counters, still backfills project_key.
                (
                    0,
                    owner,
                    "shadow-src",
                    "sh-1",
                    json.dumps(
                        {
                            "@type": "Task",
                            "uid": "sh-1",
                            "updated": "2026-12-08T01:15:00Z",
                            "created": "2026-12-08T01:15:00Z",
                            "title": "Shadow item",
                            "progress": "needs-action",
                        }
                    ),
                    "needs-action",
                    "",
                    created_open_ts,
                    0,
                    None,
                    None,
                    created_open_ts,
                    None,
                ),
                # Staging snapshot source item: excluded from counters until published.
                (
                    0,
                    owner,
                    "staging-src",
                    "stg-1",
                    json.dumps(
                        {
                            "@type": "Task",
                            "uid": "stg-1",
                            "updated": "2026-12-08T01:15:00Z",
                            "created": "2026-12-08T01:15:00Z",
                            "title": "Staging item",
                            "progress": "needs-action",
                        }
                    ),
                    "needs-action",
                    "stg",
                    created_open_ts,
                    0,
                    None,
                    None,
                    created_open_ts,
                    None,
                ),
                # Trailing-space series ('x' vs 'x ') verify MySQL utf8mb4_0900_bin no-pad PK.
                (
                    0,
                    owner,
                    "example-eng",
                    "space-plain",
                    json.dumps(
                        {
                            "@type": "Task",
                            "uid": "space-plain",
                            "updated": "2026-12-08T01:15:00Z",
                            "created": "2026-12-08T01:15:00Z",
                            "title": "Series x",
                            "progress": "needs-action",
                            "omnigent.ai:group": {"id": "x"},
                        }
                    ),
                    "needs-action",
                    "x",
                    created_open_ts,
                    0,
                    None,
                    None,
                    created_open_ts,
                    None,
                ),
                (
                    0,
                    owner,
                    "example-eng",
                    "space-trailing",
                    json.dumps(
                        {
                            "@type": "Task",
                            "uid": "space-trailing",
                            "updated": "2026-12-08T01:15:00Z",
                            "created": "2026-12-08T01:15:00Z",
                            "title": "Series x space",
                            "progress": "needs-action",
                            "omnigent.ai:group": {"id": "x "},
                        }
                    ),
                    "needs-action",
                    "x ",
                    created_open_ts,
                    0,
                    None,
                    None,
                    created_open_ts,
                    None,
                ),
            ]
            # Add 520 extra reported items so PK-batched backfill crosses multiple batches.
            for idx in range(520):
                uid = f"batch-{idx:04d}"
                seed_items.append(
                    (
                        0,
                        owner,
                        "example-eng",
                        uid,
                        json.dumps(
                            {
                                "@type": "Task",
                                "uid": uid,
                                "updated": "2026-12-08T01:15:00Z",
                                "created": "2026-12-08T01:15:00Z",
                                "title": f"Batch {idx}",
                                "progress": "needs-action",
                                "omnigent.ai:key": f"B-{idx}",
                                "omnigent.ai:group": {"id": "series-b", "name": "Series B"},
                            }
                        ),
                        "needs-action",
                        "series-b",
                        created_open_ts,
                        0,
                        None,
                        None,
                        created_open_ts,
                        None,
                    )
                )
            insert_sql = sa.text(
                "INSERT INTO task_board_items "
                "(workspace_id, owner_id, source_id, uid, body, progress, group_id, "
                "source_updated, sequence, closed_at, closed_seen_at, changed_at, gone_at) "
                "VALUES (:ws, :owner, :src, :uid, :body, :prog, :grp, "
                ":upd, :seq, :cat, :csat, :chg, :gone)"
            )
            conn.execute(
                insert_sql,
                [
                    {
                        "ws": row[0],
                        "owner": row[1],
                        "src": row[2],
                        "uid": row[3],
                        "body": row[4],
                        "prog": row[5],
                        "grp": row[6],
                        "upd": row[7],
                        "seq": row[8],
                        "cat": row[9],
                        "csat": row[10],
                        "chg": row[11],
                        "gone": row[12],
                    }
                    for row in seed_items
                ],
            )

        _alembic_command(db_uri, engine, "upgrade", "head")

        inspector = sa.inspect(engine)
        tables = set(inspector.get_table_names())
        assert {"task_board_close_hours", "task_board_scope_counts"} <= tables
        source_cols = {c["name"] for c in inspector.get_columns("task_board_sources")}
        assert "project_id" in source_cols
        item_cols = {c["name"] for c in inspector.get_columns("task_board_items")}
        assert {"project_key", "closed_key", "planned_key", "key_text"} <= item_cols
        item_indexes = {idx["name"] for idx in inspector.get_indexes("task_board_items")}
        assert {
            "ix_task_board_items_project_group_closed",
            "ix_task_board_items_project_closed",
            "ix_task_board_items_source_group_closed",
            "ix_task_board_items_closed_key",
            "ix_task_board_items_planned_key",
            "ix_task_board_items_key_text",
        } <= item_indexes
        close_hour_indexes = {
            idx["name"] for idx in inspector.get_indexes("task_board_close_hours")
        }
        assert "ix_task_board_close_hours_owner_hour" in close_hour_indexes

        with engine.connect() as conn:
            rows = {
                (r[0], r[1]): {
                    "project_key": r[2],
                    "group_id": r[3],
                    "closed_key": r[4],
                    "planned_key": r[5],
                    "key_text": r[6],
                    "body": json.loads(r[7]) if isinstance(r[7], str) else r[7],
                }
                for r in conn.execute(
                    sa.text(
                        "SELECT source_id, uid, project_key, group_id, closed_key, "
                        "planned_key, key_text, body FROM task_board_items WHERE owner_id = :owner"
                    ),
                    {"owner": owner},
                )
            }
            # Every item has a resolved non-empty project_key.
            assert all(item["project_key"] for item in rows.values())
            # Native items kept their project and cleared group_id (series).
            nat_open = rows[("native", "nat-open")]
            assert nat_open["project_key"] == proj_native
            assert nat_open["group_id"] == ""
            assert nat_open["closed_key"] is None
            assert nat_open["planned_key"] == planned_tz_ts
            assert nat_open["key_text"] == "NAT-1"
            assert nat_open["body"]["omnigent.ai:project"] == proj_native
            assert "omnigent.ai:group" not in nat_open["body"]

            nat_closed = rows[("native", "nat-closed")]
            assert nat_closed["project_key"] == proj_native
            assert nat_closed["group_id"] == ""
            assert nat_closed["closed_key"] == closed_ts
            assert nat_closed["planned_key"] is None
            assert nat_closed["body"]["omnigent.ai:project"] == proj_native

            rep_open = rows[("example-eng", "rep-open")]
            assert rep_open["project_key"] == "src:example-eng"
            assert rep_open["group_id"] == "series-a"
            assert rep_open["closed_key"] is None
            assert rep_open["planned_key"] == planned_due_ts
            assert rep_open["key_text"] == "ENG-10"

            rep_closed = rows[("example-eng", "rep-closed-seen")]
            assert rep_closed["project_key"] == "src:example-eng"
            assert rep_closed["closed_key"] == closed_seen_ts
            assert rep_closed["planned_key"] is None
            assert rep_closed["key_text"] == "ENG-11"

            rep_term = rows[("example-eng", "rep-terminal-updated")]
            assert rep_term["closed_key"] == terminal_updated_ts

            assert rows[("example-eng", "rep-gone")]["planned_key"] is None
            assert rows[("shadow-src", "sh-1")]["project_key"] == "src:shadow-src"
            assert rows[("example-eng", "batch-0519")]["project_key"] == "src:example-eng"
            assert rows[("example-eng", "batch-0519")]["key_text"] == "B-519"

            scope_counts = {
                (r[0], r[1]): r[2]
                for r in conn.execute(
                    sa.text(
                        "SELECT project_key, group_id, open_n FROM task_board_scope_counts "
                        "WHERE owner_id = :owner"
                    ),
                    {"owner": owner},
                )
            }
            assert scope_counts == {
                (proj_native, ""): 1,
                ("src:example-eng", "series-a"): 1,
                ("src:example-eng", "series-b"): 520,
                ("src:example-eng", "x"): 1,
                ("src:example-eng", "x "): 1,
            }

            hour_01 = int(datetime(2026, 12, 8, 1, 0, 0, tzinfo=UTC).timestamp())
            hour_02 = int(datetime(2026, 12, 8, 2, 0, 0, tzinfo=UTC).timestamp())
            hour_04 = int(datetime(2026, 12, 8, 4, 0, 0, tzinfo=UTC).timestamp())
            hour_05 = int(datetime(2026, 12, 8, 5, 0, 0, tzinfo=UTC).timestamp())
            hour_06 = int(datetime(2026, 12, 8, 6, 0, 0, tzinfo=UTC).timestamp())
            close_hours = {
                (r[0], int(r[1])): (int(r[2]), int(r[3]))
                for r in conn.execute(
                    sa.text(
                        "SELECT project_key, hour_utc, closed_n, opened_n "
                        "FROM task_board_close_hours WHERE owner_id = :owner"
                    ),
                    {"owner": owner},
                )
            }
            assert close_hours == {
                (proj_native, hour_01): (0, 1),
                (proj_native, hour_02): (0, 1),
                (proj_native, hour_04): (1, 0),
                ("src:example-eng", hour_01): (0, 523),
                ("src:example-eng", hour_02): (0, 2),
                ("src:example-eng", hour_05): (1, 0),
                ("src:example-eng", hour_06): (1, 0),
            }

        # Downgrade restores native group_id / body and drops the new schema cleanly.
        _alembic_command(db_uri, engine, "downgrade", _STORE_KEYS_PARENT)
        down_inspector = sa.inspect(engine)
        assert "task_board_close_hours" not in down_inspector.get_table_names()
        assert "task_board_scope_counts" not in down_inspector.get_table_names()
        assert "project_id" not in {
            c["name"] for c in down_inspector.get_columns("task_board_sources")
        }
        assert not (
            {"project_key", "closed_key", "planned_key", "key_text"}
            & {c["name"] for c in down_inspector.get_columns("task_board_items")}
        )
        with engine.connect() as conn:
            restored = conn.execute(
                sa.text(
                    "SELECT group_id, body FROM task_board_items "
                    "WHERE owner_id = :owner AND source_id = 'native' AND uid = 'nat-open'"
                ),
                {"owner": owner},
            ).one()
            assert restored[0] == proj_native
            restored_body = (
                json.loads(restored[1]) if isinstance(restored[1], str) else restored[1]
            )
            assert restored_body["omnigent.ai:group"] == {
                "id": proj_native,
                "name": "Native Proj",
            }
            assert "omnigent.ai:project" not in restored_body
    finally:
        with engine.begin() as conn:
            conn.execute(
                sa.text("DELETE FROM task_board_items WHERE owner_id = :owner"), {"owner": owner}
            )
            conn.execute(
                sa.text("DELETE FROM task_board_sources WHERE owner_id = :owner"), {"owner": owner}
            )
            conn.execute(sa.delete(SqlProject.__table__).where(SqlProject.id == proj_native))
        _alembic_command(db_uri, engine, "upgrade", "head")
        with engine.begin() as conn:
            conn.execute(
                sa.text("DELETE FROM task_board_close_hours WHERE owner_id = :owner"),
                {"owner": owner},
            )
            conn.execute(
                sa.text("DELETE FROM task_board_scope_counts WHERE owner_id = :owner"),
                {"owner": owner},
            )


def test_task_board_store_keys_downgrade_refuses_lossy_s3_state(db_uri: str) -> None:
    """Downgrade refuses before mutating schema when S3-only assignments or series exist."""
    import pytest

    engine = get_or_create_engine(db_uri)
    owner = "lossy-owner@example.test"
    proj_id = "22222222222222222222222222222222"
    try:
        with engine.begin() as conn:
            conn.execute(
                sa.text(
                    "INSERT INTO task_board_sources "
                    "(workspace_id, owner_id, source_id, created_at, issues, project_id) "
                    "VALUES (0, :owner, 'assigned-src', 1.0, '[]', :pid)"
                ),
                {"owner": owner, "pid": proj_id},
            )
        with pytest.raises(RuntimeError, match="project_id"):
            _alembic_command(db_uri, engine, "downgrade", _STORE_KEYS_PARENT)
        tables_after_refusal = set(sa.inspect(engine).get_table_names())
        assert "task_board_close_hours" in tables_after_refusal
        assert "task_board_session_tasks" in tables_after_refusal

        with engine.begin() as conn:
            conn.execute(
                sa.text(
                    "UPDATE task_board_sources SET project_id = NULL "
                    "WHERE owner_id = :owner AND source_id = 'assigned-src'"
                ),
                {"owner": owner},
            )
            conn.execute(
                sa.text(
                    "INSERT INTO task_board_sources "
                    "(workspace_id, owner_id, source_id, created_at, issues, snapshot_state) "
                    "VALUES (0, :owner, 'native', 1.0, '[]', :native_state)"
                ),
                {"owner": owner, "native_state": json.dumps({"native": True})},
            )
            conn.execute(
                sa.text(
                    "INSERT INTO task_board_items "
                    "(workspace_id, owner_id, source_id, uid, body, progress, group_id, "
                    "project_key, source_updated, sequence, changed_at, key_text) "
                    "VALUES (0, :owner, 'native', 'nat-mixed', :body, 'needs-action', "
                    "'series-1', :pid, 1.0, 0, 1.0, '')"
                ),
                {
                    "owner": owner,
                    "pid": proj_id,
                    "body": json.dumps(
                        {
                            "@type": "Task",
                            "uid": "nat-mixed",
                            "updated": "2026-12-08T01:00:00Z",
                            "title": "Mixed",
                            "omnigent.ai:project": proj_id,
                            "omnigent.ai:group": {"id": "series-1"},
                        }
                    ),
                },
            )
        with pytest.raises(RuntimeError, match="separate series"):
            _alembic_command(db_uri, engine, "downgrade", _STORE_KEYS_PARENT)
        assert "task_board_scope_counts" in sa.inspect(engine).get_table_names()

        # Offline SQL downgrade is refused because preflight and data restoration require a DB.
        config = _build_alembic_config(db_uri)
        with pytest.raises(RuntimeError, match="Offline SQL downgrade"):
            command.downgrade(config, f"{_STORE_KEYS_REVISION}:{_STORE_KEYS_PARENT}", sql=True)
    finally:
        with engine.begin() as conn:
            conn.execute(
                sa.text("DELETE FROM task_board_items WHERE owner_id = :owner"), {"owner": owner}
            )
            conn.execute(
                sa.text("DELETE FROM task_board_sources WHERE owner_id = :owner"), {"owner": owner}
            )


def test_task_board_session_tasks_is_single_head() -> None:
    """One Alembic head exists and chains a89c20261209 directly on a88c20261209."""
    script = ScriptDirectory.from_config(_build_alembic_config("sqlite://"))
    heads = script.get_heads()
    assert len(heads) == 1, f"expected a single head, got {heads!r}"
    lineage = {rev.revision for rev in script.iterate_revisions(heads[0], "base")}
    assert _SESSION_TASKS_REVISION in lineage
    rev = script.get_revision(_SESSION_TASKS_REVISION)
    assert rev is not None
    assert rev.down_revision == _SESSION_TASKS_PARENT


def test_task_board_session_tasks_migration_upgrade_backfill_downgrade(db_uri: str) -> None:
    """Upgrade creates task_board_session_tasks, backfills workedBy in batches, and downgrades."""
    import pytest

    engine = get_or_create_engine(db_uri)
    _alembic_command(db_uri, engine, "downgrade", _SESSION_TASKS_PARENT)
    owner = "s9-mig-owner@example.test"
    uuid_hex = "dddddddddddddddddddddddddddddddd"
    uuid_dashed = "dddddddd-dddd-dddd-dddd-dddddddddddd"
    t1 = datetime(2026, 12, 8, 1, 0, 0, tzinfo=UTC).timestamp()
    t2 = datetime(2026, 12, 8, 2, 30, 0, tzinfo=UTC).timestamp()
    t3 = datetime(2026, 12, 8, 4, 15, 0, tzinfo=UTC).timestamp()
    t4 = datetime(2026, 12, 8, 5, 45, 0, tzinfo=UTC).timestamp()

    try:
        with engine.begin() as conn:
            conn.execute(
                sa.text(
                    "INSERT INTO task_board_sources "
                    "(workspace_id, owner_id, source_id, created_at, issues, snapshot_state) "
                    "VALUES (0, :owner, 'native', :ts, '[]', :native_state)"
                ),
                {"owner": owner, "ts": t1, "native_state": json.dumps({"native": True})},
            )
            conn.execute(
                sa.text(
                    "INSERT INTO task_board_sources "
                    "(workspace_id, owner_id, source_id, created_at, issues) "
                    "VALUES (0, :owner, 'feed-mig', :ts, '[]')"
                ),
                {"owner": owner, "ts": t1},
            )

            insert_item = sa.text(
                "INSERT INTO task_board_items "
                "(workspace_id, owner_id, source_id, uid, body, progress, group_id, "
                "project_key, source_updated, sequence, changed_at, key_text) "
                "VALUES (0, :owner, :src, :uid, :body, 'needs-action', '', 'src:feed-mig', "
                ":ts, 0, :ts, '')"
            )
            # 1. Native item with multi-span UUID, plain session, and malformed spans.
            conn.execute(
                insert_item,
                {
                    "owner": owner,
                    "src": "native",
                    "uid": "nat-1",
                    "ts": t4,
                    "body": json.dumps(
                        {
                            "@type": "Task",
                            "uid": "nat-1",
                            "updated": "2026-12-08T05:45:00Z",
                            "title": "Native with workedBy",
                            "omnigent.ai:workedBy": [
                                {
                                    "session": f"session:{uuid_dashed}",
                                    "from": "2026-12-08T01:00:00Z",
                                    "to": "2026-12-08T02:30:00Z",
                                },
                                {
                                    "session": uuid_hex,
                                    "from": "2026-12-08T04:15:00Z",
                                },
                                {
                                    "session": "worker-plain",
                                    "from": "2026-12-08T02:30:00Z",
                                    "to": "2026-12-08T05:45:00Z",
                                },
                                {"session": "", "from": "2026-12-08T01:00:00Z"},
                                *(
                                    [{"session": "bad\x00nul", "from": "2026-12-08T01:00:00Z"}]
                                    if engine.dialect.name != "cockroachdb"
                                    else []
                                ),
                                {"session": "bad-time", "from": "invalid"},
                            ],
                        }
                    ),
                },
            )
            # 2. Item with no workedBy (produces zero rows).
            conn.execute(
                insert_item,
                {
                    "owner": owner,
                    "src": "feed-mig",
                    "uid": "no-wb",
                    "ts": t1,
                    "body": json.dumps(
                        {
                            "@type": "Task",
                            "uid": "no-wb",
                            "updated": "2026-12-08T01:00:00Z",
                            "title": "No workedBy",
                        }
                    ),
                },
            )
            # 3. 520 batch items (> _BATCH_SIZE=500) to exercise multi-batch PK backfill.
            batch_params = [
                {
                    "owner": owner,
                    "src": "feed-mig",
                    "uid": f"batch-{i:04d}",
                    "ts": t2,
                    "body": json.dumps(
                        {
                            "@type": "Task",
                            "uid": f"batch-{i:04d}",
                            "updated": "2026-12-08T02:30:00Z",
                            "title": f"Batch {i}",
                            "omnigent.ai:workedBy": [
                                {"session": "batch-sess", "from": "2026-12-08T02:30:00Z"}
                            ],
                        }
                    ),
                }
                for i in range(520)
            ]
            conn.execute(insert_item, batch_params)

        # Offline SQL upgrade is refused before DDL because backfill requires an online connection.
        config = _build_alembic_config(db_uri)
        with pytest.raises(RuntimeError, match="Offline SQL upgrade"):
            command.upgrade(config, f"{_SESSION_TASKS_PARENT}:{_SESSION_TASKS_REVISION}", sql=True)

        # Upgrade to a89c20261209 and verify table, indexes, and backfilled rows.
        _alembic_command(db_uri, engine, "upgrade", _SESSION_TASKS_REVISION)
        with engine.connect() as conn:
            inspector = sa.inspect(conn)
            assert "task_board_session_tasks" in inspector.get_table_names()
            idx_names = {idx["name"] for idx in inspector.get_indexes("task_board_session_tasks")}
            assert {
                "ix_task_board_session_tasks_session_last",
                "ix_task_board_session_tasks_item",
            } <= idx_names

            nat_rows = {
                r[0]: (float(r[1]), float(r[2]))
                for r in conn.execute(
                    sa.text(
                        "SELECT session_id, first_at, last_at FROM task_board_session_tasks "
                        "WHERE owner_id = :owner AND source_id = 'native' AND uid = 'nat-1'"
                    ),
                    {"owner": owner},
                )
            }
            assert nat_rows == {
                uuid_hex: (t1, t3),
                "worker-plain": (t2, t4),
            }
            batch_count = conn.execute(
                sa.text(
                    "SELECT COUNT(*) FROM task_board_session_tasks "
                    "WHERE owner_id = :owner AND session_id = 'batch-sess'"
                ),
                {"owner": owner},
            ).scalar_one()
            assert batch_count == 520

        # Downgrade refuses lossy compacted links and offline SQL mode before dropping the table.
        with engine.begin() as conn:
            conn.execute(
                sa.text(
                    "UPDATE task_board_items SET body = :body "
                    "WHERE owner_id = :owner AND source_id = 'native' AND uid = 'nat-1'"
                ),
                {
                    "owner": owner,
                    "body": json.dumps(
                        {
                            "@type": "Task",
                            "uid": "nat-1",
                            "updated": "2026-12-08T05:45:00Z",
                            "title": "Compacted native",
                            "omnigent.ai:workedByCompacted": 1,
                            "omnigent.ai:workedBy": [
                                {
                                    "session": uuid_hex,
                                    "from": "2026-12-08T01:00:00Z",
                                    "to": "2026-12-08T04:15:00Z",
                                }
                            ],
                        }
                    ),
                },
            )
        with pytest.raises(RuntimeError, match="Compacted workedBy"):
            _alembic_command(db_uri, engine, "downgrade", _SESSION_TASKS_PARENT)
        with engine.connect() as conn:
            assert "task_board_session_tasks" in sa.inspect(conn).get_table_names()

        config = _build_alembic_config(db_uri)
        with pytest.raises(RuntimeError, match="Offline SQL downgrade"):
            command.downgrade(
                config, f"{_SESSION_TASKS_REVISION}:{_SESSION_TASKS_PARENT}", sql=True
            )

        # Clear compacted flag -> lossless downgrade to a88c20261209 cleanly drops the table.
        with engine.begin() as conn:
            conn.execute(
                sa.text(
                    "UPDATE task_board_items SET body = :body "
                    "WHERE owner_id = :owner AND source_id = 'native' AND uid = 'nat-1'"
                ),
                {
                    "owner": owner,
                    "body": json.dumps(
                        {
                            "@type": "Task",
                            "uid": "nat-1",
                            "updated": "2026-12-08T05:45:00Z",
                            "title": "Native uncompacted",
                        }
                    ),
                },
            )
        _alembic_command(db_uri, engine, "downgrade", _SESSION_TASKS_PARENT)
        assert "task_board_session_tasks" not in sa.inspect(engine).get_table_names()
    finally:
        with engine.begin() as conn:
            conn.execute(
                sa.text("DELETE FROM task_board_items WHERE owner_id = :owner"), {"owner": owner}
            )
            conn.execute(
                sa.text("DELETE FROM task_board_sources WHERE owner_id = :owner"), {"owner": owner}
            )
        _alembic_command(db_uri, engine, "upgrade", "head")
        with engine.begin() as conn:
            conn.execute(
                sa.text("DELETE FROM task_board_session_tasks WHERE owner_id = :owner"),
                {"owner": owner},
            )


def test_task_board_history_search_is_single_head() -> None:
    """One Alembic head exists and chains a90c20261209 directly on a89c20261209."""
    script = ScriptDirectory.from_config(_build_alembic_config("sqlite://"))
    heads = script.get_heads()
    assert len(heads) == 1, f"expected a single head, got {heads!r}"
    lineage = {rev.revision for rev in script.iterate_revisions(heads[0], "base")}
    assert _HISTORY_SEARCH_REVISION in lineage
    rev = script.get_revision(_HISTORY_SEARCH_REVISION)
    assert rev is not None
    assert rev.down_revision == _HISTORY_SEARCH_PARENT


def test_task_board_history_search_migration_upgrade_backfill_downgrade(db_uri: str) -> None:
    """Upgrade backfills search text and workedBy labels in batches; downgrade drops them."""
    import pytest

    engine = get_or_create_engine(db_uri)
    _alembic_command(db_uri, engine, "downgrade", _HISTORY_SEARCH_PARENT)
    owner = "s12-mig-owner@example.test"
    ts = datetime(2026, 12, 8, 1, 0, 0, tzinfo=UTC).timestamp()
    try:
        with engine.begin() as conn:
            conn.execute(
                sa.text(
                    "INSERT INTO task_board_sources "
                    "(workspace_id, owner_id, source_id, created_at, issues) "
                    "VALUES (0, :owner, 'feed-mig', :ts, '[]')"
                ),
                {"owner": owner, "ts": ts},
            )
            insert_item = sa.text(
                "INSERT INTO task_board_items "
                "(workspace_id, owner_id, source_id, uid, body, progress, group_id, "
                "project_key, source_updated, sequence, changed_at, key_text) "
                "VALUES (0, :owner, 'feed-mig', :uid, :body, 'needs-action', '', "
                "'src:feed-mig', :ts, 0, :ts, :key)"
            )
            conn.execute(
                insert_item,
                [
                    {
                        "owner": owner,
                        "uid": f"item-{index:04d}",
                        "ts": ts,
                        "key": f"MIG-{index}",
                        "body": json.dumps(
                            {
                                "@type": "Task",
                                "uid": f"item-{index:04d}",
                                "updated": "2026-12-08T01:00:00Z",
                                "title": f"Board Item {index}",
                                "omnigent.ai:key": f"MIG-{index}",
                                "omnigent.ai:next": "Write the Docs",
                                "omnigent.ai:workedBy": [
                                    {
                                        "session": "s-1",
                                        "agent": "claude" if index % 2 else "codex",
                                        "host": f"host-{index % 3}",
                                        "from": "2026-12-08T01:00:00Z",
                                    }
                                ],
                            }
                        ),
                    }
                    for index in range(520)
                ]
                + [
                    {
                        "owner": owner,
                        "uid": "bare",
                        "ts": ts,
                        "key": "",
                        "body": json.dumps({"@type": "Task", "uid": "bare"}),
                    }
                ],
            )

        config = _build_alembic_config(db_uri)
        with pytest.raises(RuntimeError, match="Offline SQL upgrade"):
            command.upgrade(
                config, f"{_HISTORY_SEARCH_PARENT}:{_HISTORY_SEARCH_REVISION}", sql=True
            )

        _alembic_command(db_uri, engine, "upgrade", _HISTORY_SEARCH_REVISION)
        with engine.connect() as conn:
            inspector = sa.inspect(conn)
            indexes = {idx["name"]: idx for idx in inspector.get_indexes("task_board_items")}
            assert indexes["ix_task_board_items_key_text"]["column_names"] == [
                "workspace_id",
                "owner_id",
                "key_text",
                "uid",
                "source_id",
            ]
            assert "ix_task_board_items_project_key_text" in indexes
            assert "ix_task_board_items_project_changed" in indexes
            assert "ix_task_board_items_group_closed" in indexes
            assert "task_board_item_work_labels" in inspector.get_table_names()
            if engine.dialect.name in {"postgresql", "cockroachdb"}:
                assert "ix_task_board_items_search_trgm" in indexes
            row = conn.execute(
                sa.text(
                    "SELECT search_text FROM task_board_items "
                    "WHERE owner_id = :owner AND uid = 'item-0007'"
                ),
                {"owner": owner},
            ).one()
            assert tuple(row) == ("mig-7\nboard item 7\nwrite the docs",)
            item_lbls = set(
                conn.execute(
                    sa.text(
                        "SELECT kind, value FROM task_board_item_work_labels "
                        "WHERE owner_id = :owner AND source_id = 'feed-mig' AND uid = 'item-0007'"
                    ),
                    {"owner": owner},
                ).tuples()
            )
            assert item_lbls == {("host", "host-1"), ("agent", "claude")}
            bare = conn.execute(
                sa.text(
                    "SELECT search_text FROM task_board_items "
                    "WHERE owner_id = :owner AND uid = 'bare'"
                ),
                {"owner": owner},
            ).one()
            assert tuple(bare) == ("",)
            backfilled = conn.execute(
                sa.text(
                    "SELECT COUNT(*) FROM task_board_items "
                    "WHERE owner_id = :owner AND search_text LIKE 'mig-%'"
                ),
                {"owner": owner},
            ).scalar_one()
            assert backfilled == 520
            item_label_count = conn.execute(
                sa.text(
                    "SELECT COUNT(*) FROM task_board_item_work_labels WHERE owner_id = :owner"
                ),
                {"owner": owner},
            ).scalar_one()
            assert item_label_count == 1040
            labels = set(
                conn.execute(
                    sa.text(
                        "SELECT kind, value FROM task_board_work_labels WHERE owner_id = :owner"
                    ),
                    {"owner": owner},
                ).tuples()
            )
            assert labels == {
                ("agent", "claude"),
                ("agent", "codex"),
                ("host", "host-0"),
                ("host", "host-1"),
                ("host", "host-2"),
            }

        # Interrupted upgrade before backfill rolls back atomically on SQLite and retries cleanly
        # everywhere (including after committed DDL on nontransactional backends).
        _alembic_command(db_uri, engine, "downgrade", _HISTORY_SEARCH_PARENT)
        tripped_upgrade = False

        def _interrupt_before_backfill(_conn, _cursor, statement, _params, _ctx, _em):
            nonlocal tripped_upgrade
            if (
                not tripped_upgrade
                and "FROM task_board_work_labels" in statement
                and statement.lstrip().upper().startswith("SELECT")
            ):
                tripped_upgrade = True
                raise RuntimeError("simulated interruption before backfill")

        sa.event.listen(engine, "before_cursor_execute", _interrupt_before_backfill)
        try:
            with pytest.raises(RuntimeError, match="simulated interruption before backfill"):
                _alembic_command(db_uri, engine, "upgrade", _HISTORY_SEARCH_REVISION)
        finally:
            sa.event.remove(engine, "before_cursor_execute", _interrupt_before_backfill)
        if engine.dialect.name == "sqlite":
            # SQLite rolled back the DDL savepoint atomically.
            sqlite_insp = sa.inspect(engine)
            assert "task_board_work_labels" not in sqlite_insp.get_table_names()
            assert "search_text" not in {
                col["name"] for col in sqlite_insp.get_columns("task_board_items")
            }
        # Retry completes cleanly on all backends.
        _alembic_command(db_uri, engine, "upgrade", _HISTORY_SEARCH_REVISION)
        with engine.connect() as conn:
            assert (
                conn.execute(
                    sa.text(
                        "SELECT COUNT(*) FROM task_board_item_work_labels WHERE owner_id = :owner"
                    ),
                    {"owner": owner},
                ).scalar_one()
                == 1040
            )

        # Interrupted downgrade after dropping task_board_item_work_labels retries cleanly.
        tripped_downgrade = False

        def _interrupt_mid_downgrade(_conn, _cursor, statement, _params, _ctx, _em):
            nonlocal tripped_downgrade
            if (
                not tripped_downgrade
                and "DROP TABLE" in statement.upper()
                and "task_board_work_labels" in statement
            ):
                tripped_downgrade = True
                raise RuntimeError("simulated interruption during downgrade")

        sa.event.listen(engine, "before_cursor_execute", _interrupt_mid_downgrade)
        try:
            with pytest.raises(RuntimeError, match="simulated interruption during downgrade"):
                _alembic_command(db_uri, engine, "downgrade", _HISTORY_SEARCH_PARENT)
        finally:
            sa.event.remove(engine, "before_cursor_execute", _interrupt_mid_downgrade)

        _alembic_command(db_uri, engine, "downgrade", _HISTORY_SEARCH_PARENT)
        inspector = sa.inspect(engine)
        assert "task_board_work_labels" not in inspector.get_table_names()
        assert "task_board_item_work_labels" not in inspector.get_table_names()
        columns = {column["name"] for column in inspector.get_columns("task_board_items")}
        assert "search_text" not in columns
        indexes = {idx["name"]: idx for idx in inspector.get_indexes("task_board_items")}
        assert indexes["ix_task_board_items_key_text"]["column_names"] == [
            "workspace_id",
            "owner_id",
            "key_text",
        ]
        assert "ix_task_board_items_project_key_text" not in indexes
        assert "ix_task_board_items_project_changed" not in indexes
        assert "ix_task_board_items_group_closed" not in indexes
        assert "ix_task_board_items_search_trgm" not in indexes
    finally:
        with engine.begin() as conn:
            conn.execute(
                sa.text("DELETE FROM task_board_items WHERE owner_id = :owner"), {"owner": owner}
            )
            conn.execute(
                sa.text("DELETE FROM task_board_sources WHERE owner_id = :owner"), {"owner": owner}
            )
        _alembic_command(db_uri, engine, "upgrade", "head")
        with engine.begin() as conn:
            conn.execute(
                sa.text("DELETE FROM task_board_item_work_labels WHERE owner_id = :owner"),
                {"owner": owner},
            )
            conn.execute(
                sa.text("DELETE FROM task_board_work_labels WHERE owner_id = :owner"),
                {"owner": owner},
            )


def test_task_board_history_search_downgrade_refuses_lossy_compacted_labels(
    db_uri: str,
) -> None:
    """Downgrade refuses before any DDL if compacted work labels cannot be rebuilt from body."""
    engine = get_or_create_engine(db_uri)
    owner = "mig-lossy-labels@example.test"
    t0 = datetime(2026, 12, 8, 5, 0, 0, tzinfo=UTC).timestamp()
    body = json.dumps(
        {
            "@type": "Task",
            "uid": "compacted-1",
            "updated": "2026-12-08T05:00:00Z",
            "title": "Compacted item",
            "progress": "completed",
            "omnigent.ai:workedByCompacted": 1,
            "omnigent.ai:workedBy": [
                {
                    "session": "s-kept",
                    "host": "kept-host",
                    "agent": "kept-agent",
                    "from": "2026-12-08T05:00:00Z",
                }
            ],
        }
    )
    try:
        with engine.begin() as conn:
            conn.execute(
                sa.text(
                    "INSERT INTO task_board_sources "
                    "(workspace_id, owner_id, source_id, created_at, issues, snapshot_state) "
                    "VALUES (0, :owner, 'feed-cmp', :t0, '[]', NULL)"
                ),
                {"owner": owner, "t0": t0},
            )
            conn.execute(
                sa.text(
                    "INSERT INTO task_board_items "
                    "(workspace_id, owner_id, source_id, uid, body, progress, group_id, "
                    "project_key, key_text, search_text, source_updated, sequence, changed_at) "
                    "VALUES (0, :owner, 'feed-cmp', 'compacted-1', :body, 'completed', '', "
                    "'src:feed-cmp', '', 'compacted item', :t0, 0, :t0)"
                ),
                {"owner": owner, "body": body, "t0": t0},
            )
            conn.execute(
                sa.text(
                    "INSERT INTO task_board_item_work_labels "
                    "(workspace_id, owner_id, kind, value, source_id, uid) VALUES "
                    "(0, :owner, 'host', 'kept-host', 'feed-cmp', 'compacted-1'), "
                    "(0, :owner, 'host', 'folded-host', 'feed-cmp', 'compacted-1')"
                ),
                {"owner": owner},
            )
        with pytest.raises(RuntimeError, match="task_board_item_work_labels"):
            _alembic_command(db_uri, engine, "downgrade", _HISTORY_SEARCH_PARENT)
        inspector = sa.inspect(engine)
        assert "task_board_item_work_labels" in inspector.get_table_names()
        assert "task_board_work_labels" in inspector.get_table_names()
        assert "search_text" in {col["name"] for col in inspector.get_columns("task_board_items")}
    finally:
        _alembic_command(db_uri, engine, "upgrade", "head")
        with engine.begin() as conn:
            conn.execute(
                sa.text("DELETE FROM task_board_item_work_labels WHERE owner_id = :owner"),
                {"owner": owner},
            )
            conn.execute(
                sa.text("DELETE FROM task_board_items WHERE owner_id = :owner"), {"owner": owner}
            )
            conn.execute(
                sa.text("DELETE FROM task_board_sources WHERE owner_id = :owner"), {"owner": owner}
            )


_OUTCOME_REVISION = "a93c20261211"
_OUTCOME_PARENT = "a94d20261209"


def _parse_group(*tasks: dict, shadow: bool = False) -> object:
    from omnigent.server.task_board.models import (
        TaskBoardLimits,
        parse_report,
    )

    body = {
        "@type": "Group",
        "uid": "outcome-feed",
        "updated": "2026-11-06T06:30:00Z",
        "entries": list(tasks),
    }
    if shadow:
        body["omnigent.ai:shadow"] = True
    return parse_report(
        json.dumps(body).encode(), "application/jscalendar+json", TaskBoardLimits()
    )


def test_close_hour_outcomes_backfill_and_downgrade(db_uri: str) -> None:
    """Outcome columns backfill from items, survive a downgrade round trip, skip shadows."""
    from datetime import UTC, datetime, timedelta

    import sqlalchemy as sa
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    from omnigent.db.migrations.versions import a93c20261211_close_hour_outcomes as outcomes
    from omnigent.db.utils import get_or_create_engine
    from omnigent.stores.task_board_store import TaskBoardStore

    outcomes_module = importlib.import_module(
        "omnigent.db.migrations.versions.a93c20261211_close_hour_outcomes"
    )
    assert outcomes_module is outcomes
    store = TaskBoardStore(db_uri)
    engine = get_or_create_engine(db_uri)
    now = datetime(2026, 11, 6, 7, tzinfo=UTC)
    stamp = "2026-11-06T06:30:00Z"
    # 2026-11-06T06:00:00Z: the hour bucket holding *stamp*.
    hour = int(datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp() // 3600 * 3600)

    def task(uid: str, progress: str) -> dict:
        return {
            "@type": "Task",
            "uid": uid,
            "updated": stamp,
            "title": uid,
            "progress": progress,
            "progressUpdated": stamp,
        }

    store.write(
        "owner",
        "example",
        _parse_group(
            task("done", "completed"),
            task("failed", "failed"),
            task("dropped", "cancelled"),
        ),
        now,
    )
    store.write(
        "owner",
        "shadow-src",
        _parse_group(task("hidden", "completed"), shadow=True),
        now + timedelta(minutes=1),
    )

    def row() -> tuple[int, int, int]:
        with engine.connect() as connection:
            return tuple(
                connection.execute(
                    sa.text(
                        "SELECT closed_n, done_n, failed_n FROM task_board_close_hours "
                        "WHERE owner_id = 'owner' AND project_key = 'src:example' "
                        "AND hour_utc = :hour"
                    ),
                    {"hour": hour},
                ).one()
            )

    # A counter row for a hidden source must not gain outcomes from its items.
    with engine.begin() as connection:
        connection.execute(
            sa.text(
                "INSERT INTO task_board_close_hours (workspace_id, owner_id, project_key, "
                "hour_utc, closed_n, opened_n, done_n, failed_n) "
                "VALUES (0, 'owner', 'src:shadow-src', :hour, 1, 0, 0, 0)"
            ),
            {"hour": hour},
        )

    def reset() -> None:
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    "UPDATE task_board_close_hours SET done_n = 0, failed_n = 0 "
                    "WHERE owner_id = 'owner'"
                )
            )

    def shadow_row() -> tuple[int, int, int]:
        with engine.connect() as connection:
            return tuple(
                connection.execute(
                    sa.text(
                        "SELECT closed_n, done_n, failed_n FROM task_board_close_hours "
                        "WHERE owner_id = 'owner' AND project_key = 'src:shadow-src' "
                        "AND hour_utc = :hour"
                    ),
                    {"hour": hour},
                ).one()
            )

    assert row() == (3, 1, 1)
    reset()
    assert row() == (3, 0, 0)

    # The real Alembic transition drops the columns and the upgrade backfills them
    # again from the items, leaving a hidden source's row alone.
    try:
        _alembic_command(db_uri, engine, "downgrade", _OUTCOME_PARENT)
        with engine.connect() as connection:
            columns = {
                column["name"]
                for column in sa.inspect(connection).get_columns("task_board_close_hours")
            }
        assert "done_n" not in columns and "failed_n" not in columns
        _alembic_command(db_uri, engine, "upgrade", _OUTCOME_REVISION)
        assert row() == (3, 1, 1)
        assert shadow_row() == (1, 0, 0)

        # Retrying after the schema commits writes absolute counter values.
        reset()
        assert row() == (3, 0, 0)
        with engine.connect() as connection:
            crdb_version = (
                _crdb_server_version(engine) if engine.dialect.name == "cockroachdb" else None
            )
            if crdb_version is not None:
                _prepare_crdb_schema_transaction(connection, crdb_version)
            with Operations.context(MigrationContext.configure(connection)):
                outcomes.upgrade()
            connection.commit()
        assert row() == (3, 1, 1)
        assert shadow_row() == (1, 0, 0)
    finally:
        # Restore sibling migrations before the next test uses the worker database.
        _alembic_command(db_uri, engine, "upgrade", "head")


def test_close_hour_outcomes_chains_on_the_files_head() -> None:
    script = ScriptDirectory.from_config(_build_alembic_config("sqlite://"))
    revision = script.get_revision(_OUTCOME_REVISION)
    assert revision is not None
    assert revision.down_revision == _OUTCOME_PARENT
    heads = script.get_heads()
    assert len(heads) == 1, f"expected a single head, got {heads!r}"
    lineage = {rev.revision for rev in script.iterate_revisions(heads[0], "base")}
    assert _OUTCOME_REVISION in lineage
