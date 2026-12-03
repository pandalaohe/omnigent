"""Migration tests for local per-request usage storage tables."""

from __future__ import annotations

import sqlalchemy as sa
from alembic.script import ScriptDirectory

from omnigent.db.utils import _build_alembic_config, get_or_create_engine
from tests.db.test_migration_usage_hours import _alembic_command


def test_usage_requests_migration_roundtrip(db_uri: str) -> None:
    config = _build_alembic_config(db_uri)
    script = ScriptDirectory.from_config(config)
    assert len(script.get_heads()) == 1

    engine = get_or_create_engine(db_uri)
    migration_engine = (
        engine.execution_options(isolation_level="SERIALIZABLE")
        if engine.dialect.name == "cockroachdb"
        else engine
    )
    try:
        _alembic_command(db_uri, migration_engine, "downgrade", "a79c20261130")
        tables_before = set(sa.inspect(engine).get_table_names())
        assert "usage_request_rows" not in tables_before
        assert "usage_request_hours" not in tables_before

        _alembic_command(db_uri, migration_engine, "upgrade", "head")
        inspector = sa.inspect(engine)
        tables_after = set(inspector.get_table_names())
        assert "usage_request_rows" in tables_after
        assert "usage_request_hours" in tables_after

        assert inspector.get_pk_constraint("usage_request_rows")["constrained_columns"] == [
            "workspace_id",
            "owner_id",
            "account_id",
            "source",
            "request_id",
        ]
        assert inspector.get_pk_constraint("usage_request_hours")["constrained_columns"] == [
            "workspace_id",
            "owner_id",
            "account_id",
            "hour_utc",
        ]

        row_indexes = {
            row["name"]: row["column_names"] for row in inspector.get_indexes("usage_request_rows")
        }
        assert row_indexes["ix_usage_request_rows_owner_account_at"] == [
            "workspace_id",
            "owner_id",
            "account_id",
            "at",
        ]
        assert row_indexes["ix_usage_request_rows_at"] == ["at"]

        hour_indexes = {
            row["name"]: row["column_names"]
            for row in inspector.get_indexes("usage_request_hours")
        }
        assert hour_indexes["ix_usage_request_hours_hour"] == ["hour_utc"]
    finally:
        _alembic_command(db_uri, migration_engine, "upgrade", "head")
