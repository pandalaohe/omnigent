"""Migration tests for task_board_project_counts and usage_project_days.active_seconds."""

from __future__ import annotations

import importlib

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory

from omnigent.db.cockroachdb import _crdb_server_version, _prepare_crdb_schema_transaction
from omnigent.db.db_models import (
    OmnigentBase,
    SqlTaskBoardCloseHour,
    SqlTaskBoardItem,
    SqlTaskBoardSource,
)
from omnigent.db.utils import _build_alembic_config, get_or_create_engine

_REVISION = "a92s20261209"
_PARENT = "a91f20261209"
_OWNER = "mig-counts@example.test"
_PROJECT = "src:mig-feed"
_HOUR_0 = 1_796_000_400  # an hour boundary
_HOUR_1 = _HOUR_0 + 3600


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


def test_project_counts_revision_is_the_single_head_on_follows() -> None:
    script = ScriptDirectory.from_config(_build_alembic_config("sqlite://"))
    heads = script.get_heads()
    assert len(heads) == 1, f"expected a single head, got {heads!r}"
    lineage = {rev.revision for rev in script.iterate_revisions(heads[0], "base")}
    assert _REVISION in lineage
    rev = script.get_revision(_REVISION)
    assert rev is not None
    assert rev.down_revision == _PARENT


def _item(source_id: str, uid: str, progress: str, **values: object) -> dict[str, object]:
    # Every row carries the same keys: a multi-row insert takes its columns from the first row.
    return {
        "workspace_id": 0,
        "owner_id": _OWNER,
        "source_id": source_id,
        "uid": uid,
        "body": {"uid": uid, "title": uid, "progress": progress},
        "progress": progress,
        "group_id": "",
        "project_key": _PROJECT,
        "source_updated": float(_HOUR_1),
        "sequence": 1,
        "changed_at": float(_HOUR_1),
        "key_text": "",
        "search_text": uid,
        "closed_key": None,
        "gone_at": None,
        **values,
    }


def test_project_counts_backfill_upgrade_downgrade(db_uri: str) -> None:
    """Upgrade backfills visible, non-gone items per project; downgrade drops the schema."""
    engine = get_or_create_engine(db_uri)
    _alembic_command(db_uri, engine, "downgrade", _PARENT)
    try:
        inspector = sa.inspect(engine)
        assert "task_board_project_counts" not in inspector.get_table_names()
        assert "active_seconds" not in {
            column["name"] for column in inspector.get_columns("usage_project_days")
        }
        with engine.begin() as conn:
            conn.execute(
                sa.insert(SqlTaskBoardSource.__table__),
                [
                    {
                        "workspace_id": 0,
                        "owner_id": _OWNER,
                        "source_id": "mig-feed",
                        "created_at": float(_HOUR_0),
                        "issues": [],
                        "source_generation": "g1",
                        "snapshot_state": None,
                    },
                    {
                        "workspace_id": 0,
                        "owner_id": _OWNER,
                        "source_id": "mig-shadow",
                        "created_at": float(_HOUR_0),
                        "issues": [],
                        "source_generation": "g2",
                        "snapshot_state": {"shadow": True},
                    },
                ],
            )
            conn.execute(
                sa.insert(SqlTaskBoardItem.__table__),
                [
                    _item("mig-feed", "open", "in-process"),
                    _item("mig-feed", "done-1", "completed", closed_key=float(_HOUR_1 + 60)),
                    _item("mig-feed", "done-2", "completed", closed_key=float(_HOUR_1 + 600)),
                    _item("mig-feed", "cancel", "cancelled", closed_key=float(_HOUR_1 + 900)),
                    _item("mig-feed", "fail", "failed", closed_key=float(_HOUR_1 + 950)),
                    _item(
                        "mig-feed",
                        "gone",
                        "completed",
                        closed_key=float(_HOUR_1 + 1800),
                        gone_at=float(_HOUR_1 + 1800),
                    ),
                    _item("mig-shadow", "shadowed", "needs-action"),
                ],
            )
            conn.execute(
                sa.insert(SqlTaskBoardCloseHour.__table__),
                [
                    {
                        "workspace_id": 0,
                        "owner_id": _OWNER,
                        "project_key": _PROJECT,
                        "hour_utc": _HOUR_0,
                        "closed_n": 1,
                        "opened_n": 0,
                    },
                    {
                        "workspace_id": 0,
                        "owner_id": _OWNER,
                        "project_key": _PROJECT,
                        "hour_utc": _HOUR_1,
                        "closed_n": 3,
                        "opened_n": 5,
                    },
                ],
            )
            conn.execute(
                sa.text(
                    "INSERT INTO usage_project_days (workspace_id, owner_id, project_id, day_utc, "
                    "model, input_tokens, cached_tokens, cache_write_tokens, output_tokens, "
                    "total_tokens, cost_usd, sessions, project_sessions, updated_at) VALUES "
                    "(0, :owner, 'p1', '2026-12-08', 'm', 1, 0, 0, 1, 2, 0.5, 1, 1, 1)"
                ),
                {"owner": _OWNER},
            )

        _alembic_command(db_uri, engine, "upgrade", _REVISION)
        with engine.connect() as conn:
            counts = conn.execute(
                sa.text(
                    "SELECT open_n, done_n, cancelled_n, first_at, last_done_at "
                    "FROM task_board_project_counts WHERE owner_id = :owner AND project_key = :p"
                ),
                {"owner": _OWNER, "p": _PROJECT},
            ).all()
            active = conn.execute(
                sa.text("SELECT active_seconds FROM usage_project_days WHERE owner_id = :owner"),
                {"owner": _OWNER},
            ).scalar_one()
        assert len(counts) == 1
        open_n, done_n, cancelled_n, first_at, last_done_at = counts[0]
        assert (open_n, done_n, cancelled_n) == (1, 2, 2)
        assert int(first_at) == _HOUR_1
        assert float(last_done_at) == float(_HOUR_1 + 600)
        assert int(active) == 0

        # Recorded running time cannot be rebuilt: downgrade refuses until it is cleared.
        with engine.begin() as conn:
            conn.execute(
                sa.text(
                    "UPDATE usage_project_days SET active_seconds = 5 WHERE owner_id = :owner"
                ),
                {"owner": _OWNER},
            )
        with pytest.raises(RuntimeError, match="running time"):
            _alembic_command(db_uri, engine, "downgrade", _PARENT)
        assert "task_board_project_counts" in sa.inspect(engine).get_table_names()
        with engine.begin() as conn:
            conn.execute(
                sa.text(
                    "UPDATE usage_project_days SET active_seconds = 0 WHERE owner_id = :owner"
                ),
                {"owner": _OWNER},
            )

        _alembic_command(db_uri, engine, "downgrade", _PARENT)
        inspector = sa.inspect(engine)
        assert "task_board_project_counts" not in inspector.get_table_names()
        assert "active_seconds" not in {
            column["name"] for column in inspector.get_columns("usage_project_days")
        }
    finally:
        with engine.begin() as conn:
            for table in ("task_board_items", "task_board_sources", "task_board_close_hours"):
                conn.execute(
                    sa.text(f"DELETE FROM {table} WHERE owner_id = :owner"), {"owner": _OWNER}
                )
            conn.execute(
                sa.text("DELETE FROM usage_project_days WHERE owner_id = :owner"),
                {"owner": _OWNER},
            )
        _alembic_command(db_uri, engine, "upgrade", "head")
    inspector = sa.inspect(engine)
    assert "task_board_project_counts" in inspector.get_table_names()
    assert "active_seconds" in {
        column["name"] for column in inspector.get_columns("usage_project_days")
    }


def test_project_counts_upgrade_resumes_when_the_schema_is_already_there() -> None:
    """A retried upgrade (MySQL DDL committed, backfill interrupted) only redoes the backfill."""
    migration = importlib.import_module(
        "omnigent.db.migrations.versions.a92s20261209_add_task_board_project_counts"
    )
    engine = sa.create_engine("sqlite://")
    try:
        OmnigentBase.metadata.create_all(
            engine,
            tables=[
                OmnigentBase.metadata.tables[name]
                for name in (
                    "task_board_sources",
                    "task_board_items",
                    "task_board_close_hours",
                    "task_board_project_counts",
                    "usage_project_days",
                )
            ],
        )
        with engine.begin() as conn:
            conn.execute(
                sa.text(
                    "INSERT INTO task_board_project_counts (workspace_id, owner_id, project_key, "
                    "open_n, done_n, cancelled_n) VALUES (0, 'stale', 'p', 9, 9, 9)"
                )
            )
            with Operations.context(MigrationContext.configure(conn)):
                migration.upgrade()
            assert (
                conn.execute(sa.text("SELECT COUNT(*) FROM task_board_project_counts")).scalar()
                == 0
            )
    finally:
        engine.dispose()


def test_project_counts_downgrade_resumes_after_the_column_drop_committed() -> None:
    """A retried downgrade (MySQL dropped the column, then stopped) finishes the table drop."""
    migration = importlib.import_module(
        "omnigent.db.migrations.versions.a92s20261209_add_task_board_project_counts"
    )
    engine = sa.create_engine("sqlite://")
    try:
        OmnigentBase.metadata.create_all(
            engine, tables=[OmnigentBase.metadata.tables["task_board_project_counts"]]
        )
        with engine.begin() as conn:
            conn.execute(
                sa.text(
                    "CREATE TABLE usage_project_days (workspace_id BIGINT NOT NULL, "
                    "owner_id VARCHAR(128) NOT NULL, project_id VARCHAR(64) NOT NULL, "
                    "day_utc VARCHAR(10) NOT NULL, model VARCHAR(128) NOT NULL, "
                    "PRIMARY KEY (workspace_id, owner_id, project_id, day_utc, model))"
                )
            )
            with Operations.context(MigrationContext.configure(conn)):
                migration.downgrade()
            assert "task_board_project_counts" not in sa.inspect(conn).get_table_names()
    finally:
        engine.dispose()
