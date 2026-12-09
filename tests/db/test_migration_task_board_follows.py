"""Migration tests for task_board_follows across SQLite, PG, CockroachDB, and MySQL."""

from __future__ import annotations

import importlib
from datetime import UTC, datetime

import sqlalchemy as sa
from alembic import command
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from sqlalchemy.orm import Session

from omnigent.db.cockroachdb import _crdb_server_version, _prepare_crdb_schema_transaction
from omnigent.db.db_models import SqlTaskBoardFollow
from omnigent.db.utils import _build_alembic_config, get_or_create_engine

_FOLLOWS_REVISION = "a91f20261209"
_FOLLOWS_PARENT = "a88c20261209"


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


def test_task_board_follows_is_single_head() -> None:
    """One Alembic head exists and chains a91f20261209 directly on a88c20261209."""
    script = ScriptDirectory.from_config(_build_alembic_config("sqlite://"))
    heads = script.get_heads()
    assert len(heads) == 1, f"expected a single head, got {heads!r}"
    lineage = {rev.revision for rev in script.iterate_revisions(heads[0], "base")}
    assert _FOLLOWS_REVISION in lineage
    rev = script.get_revision(_FOLLOWS_REVISION)
    assert rev is not None
    assert rev.down_revision == _FOLLOWS_PARENT


def test_task_board_follows_sqlite_round_trip() -> None:
    follows_mig = importlib.import_module(
        "omnigent.db.migrations.versions.a91f20261209_add_task_board_follows"
    )
    engine = sa.create_engine("sqlite://")
    try:
        with engine.begin() as connection:
            connection.execute(sa.text("CREATE TABLE existing_data (value TEXT)"))
            connection.execute(
                sa.text(
                    "CREATE TABLE task_board_attention_events ("
                    "workspace_id BIGINT NOT NULL DEFAULT 0, "
                    "owner_id VARCHAR(128) NOT NULL, "
                    "ref VARCHAR(320) NOT NULL, "
                    "event_id VARCHAR(128) NOT NULL, "
                    "time DOUBLE NOT NULL, "
                    "actor VARCHAR(256) NOT NULL, "
                    "kind VARCHAR(16) NOT NULL, "
                    "payload JSON NOT NULL, "
                    "PRIMARY KEY (workspace_id, owner_id, ref, event_id))"
                )
            )
            with Operations.context(MigrationContext.configure(connection)):
                follows_mig.upgrade()
            insp = sa.inspect(connection)
            assert "task_board_follows" in insp.get_table_names()
            idx_names = {idx["name"] for idx in insp.get_indexes("task_board_attention_events")}
            assert "ix_task_board_attention_events_owner_ref_time" in idx_names

        with Session(engine) as session:
            session.add(
                SqlTaskBoardFollow(
                    owner_id="owner@example.test",
                    scope_kind="project",
                    scope_id="11111111111111111111111111111111",
                    created_at=100.0,
                    keep_until_new=False,
                )
            )
            session.add(
                SqlTaskBoardFollow(
                    owner_id="owner@example.test",
                    scope_kind="series",
                    scope_id="11111111111111111111111111111111|API",
                    created_at=101.0,
                    keep_until_new=True,
                )
            )
            session.commit()
            rows = session.scalars(sa.select(SqlTaskBoardFollow)).all()
            assert len(rows) == 2

        with engine.begin() as connection:
            with Operations.context(MigrationContext.configure(connection)):
                follows_mig.downgrade()
            insp = sa.inspect(connection)
            assert set(insp.get_table_names()) == {
                "existing_data",
                "task_board_attention_events",
            }
            idx_names = {idx["name"] for idx in insp.get_indexes("task_board_attention_events")}
            assert "ix_task_board_attention_events_owner_ref_time" not in idx_names
            with Operations.context(MigrationContext.configure(connection)):
                follows_mig.upgrade()
            assert "task_board_follows" in sa.inspect(connection).get_table_names()
    finally:
        engine.dispose()


def test_task_board_follows_migration_upgrade_downgrade(db_uri: str) -> None:
    """Upgrade creates task_board_follows with binary collation on MySQL and downgrades cleanly."""
    engine = get_or_create_engine(db_uri)
    _alembic_command(db_uri, engine, "downgrade", _FOLLOWS_PARENT)
    assert "task_board_follows" not in sa.inspect(engine).get_table_names()

    _alembic_command(db_uri, engine, "upgrade", _FOLLOWS_REVISION)
    inspector = sa.inspect(engine)
    assert "task_board_follows" in inspector.get_table_names()
    pk_cols = inspector.get_pk_constraint("task_board_follows")["constrained_columns"]
    assert pk_cols == ["workspace_id", "owner_id", "scope_kind", "scope_id"]
    idx_names = {idx["name"] for idx in inspector.get_indexes("task_board_attention_events")}
    assert "ix_task_board_attention_events_owner_ref_time" in idx_names

    now = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC).timestamp()
    with Session(engine) as session:
        # Case-distinct scope_ids verify MySQL utf8mb4_0900_bin key collation.
        session.add_all(
            [
                SqlTaskBoardFollow(
                    workspace_id=0,
                    owner_id="mig-owner@example.test",
                    scope_kind="series",
                    scope_id="src:alpha|Core",
                    created_at=now,
                    keep_until_new=False,
                ),
                SqlTaskBoardFollow(
                    workspace_id=0,
                    owner_id="mig-owner@example.test",
                    scope_kind="series",
                    scope_id="src:alpha|core",
                    created_at=now + 1.0,
                    keep_until_new=True,
                ),
            ]
        )
        session.commit()
        loaded = session.scalars(
            sa.select(SqlTaskBoardFollow)
            .where(SqlTaskBoardFollow.owner_id == "mig-owner@example.test")
            .order_by(SqlTaskBoardFollow.created_at)
        ).all()
        assert [(row.scope_id, row.keep_until_new) for row in loaded] == [
            ("src:alpha|Core", False),
            ("src:alpha|core", True),
        ]

    try:
        _alembic_command(db_uri, engine, "downgrade", _FOLLOWS_PARENT)
        insp_down = sa.inspect(engine)
        assert "task_board_follows" not in insp_down.get_table_names()
        down_idx = {idx["name"] for idx in insp_down.get_indexes("task_board_attention_events")}
        assert "ix_task_board_attention_events_owner_ref_time" not in down_idx
    finally:
        _alembic_command(db_uri, engine, "upgrade", "head")
    insp_up = sa.inspect(engine)
    assert "task_board_follows" in insp_up.get_table_names()
    up_idx = {idx["name"] for idx in insp_up.get_indexes("task_board_attention_events")}
    assert "ix_task_board_attention_events_owner_ref_time" in up_idx
