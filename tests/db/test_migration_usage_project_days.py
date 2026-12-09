"""Migration and multi-dialect smoke tests for ``usage_project_days``."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import command
from alembic.script import ScriptDirectory

from omnigent.db.cockroachdb import _crdb_server_version, _prepare_crdb_schema_transaction
from omnigent.db.utils import (
    _build_alembic_config,
    _initialize_or_verify_schema,
    get_or_create_engine,
)
from omnigent.stores.usage_project_rollup_store import UsageProjectRollupStore

_REVISION = "a87p20261208"
_PARENT_REVISION = "a86c20261208"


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


def test_usage_project_days_is_on_the_single_head() -> None:
    """One head, and this migration sits directly above its parent revision."""
    script = ScriptDirectory.from_config(_build_alembic_config("sqlite://"))
    heads = script.get_heads()
    assert len(heads) == 1, f"expected a single head, got {heads!r}"
    lineage = {rev.revision for rev in script.iterate_revisions(heads[0], "base")}
    assert _REVISION in lineage, "usage_project_days migration is not an ancestor of head"
    rev = script.get_revision(_REVISION)
    assert rev is not None
    assert rev.down_revision == _PARENT_REVISION


def test_migrated_store_has_usage_project_days_tables_and_indexes(db_uri: str) -> None:
    """The migrated database carries both rollup tables, keys, and secondary index."""
    engine = get_or_create_engine(db_uri)
    inspector = sa.inspect(engine)
    tables = set(inspector.get_table_names())
    assert "usage_project_days" in tables
    assert "usage_project_day_sessions" in tables

    columns = {column["name"] for column in inspector.get_columns("usage_project_days")}
    assert columns == {
        "workspace_id",
        "owner_id",
        "project_id",
        "day_utc",
        "model",
        "input_tokens",
        "cached_tokens",
        "cache_write_tokens",
        "output_tokens",
        "total_tokens",
        "cost_usd",
        "sessions",
        "project_sessions",
        "active_seconds",
        "updated_at",
    }
    assert inspector.get_pk_constraint("usage_project_days")["constrained_columns"] == [
        "workspace_id",
        "owner_id",
        "project_id",
        "day_utc",
        "model",
    ]
    indexes = {index["name"] for index in inspector.get_indexes("usage_project_days")}
    assert "ix_usage_project_days_owner_day" in indexes

    session_cols = {
        column["name"] for column in inspector.get_columns("usage_project_day_sessions")
    }
    assert session_cols == {
        "workspace_id",
        "owner_id",
        "project_id",
        "day_utc",
        "bucket_kind",
        "model",
        "session_id",
    }
    assert inspector.get_pk_constraint("usage_project_day_sessions")["constrained_columns"] == [
        "workspace_id",
        "owner_id",
        "project_id",
        "day_utc",
        "bucket_kind",
        "model",
        "session_id",
    ]


def test_upsert_session_dedup_and_range_read_work_on_this_dialect(db_uri: str) -> None:
    """Composite-key upsert, session dedup, and summary read behave on the lane's engine."""
    store = UsageProjectRollupStore(db_uri)
    owner = "owner@example.test"
    proj = "11111111111111111111111111111111"
    store.add_turn(
        owner,
        proj,
        "2026-12-08",
        "claude-sonnet-4-5",
        "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        input_tokens=100,
        cached_tokens=20,
        cache_write_tokens=10,
        output_tokens=50,
        total_tokens=180,
        cost_usd=0.25,
    )
    # Second turn in the same session must not increment sessions.
    store.add_turn(
        owner,
        proj,
        "2026-12-08",
        "claude-sonnet-4-5",
        "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        input_tokens=40,
        cached_tokens=5,
        cache_write_tokens=0,
        output_tokens=15,
        total_tokens=60,
        cost_usd=0.10,
    )
    # Distinct session on the same day and model increments sessions to 2.
    store.add_turn(
        owner,
        proj,
        "2026-12-08",
        "claude-sonnet-4-5",
        "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
        input_tokens=10,
        cached_tokens=0,
        cache_write_tokens=0,
        output_tokens=5,
        total_tokens=15,
        cost_usd=0.05,
    )
    # Same session switching to a second model increments that model's sessions
    # without incrementing project_sessions a second time on the same UTC day.
    store.add_turn(
        owner,
        proj,
        "2026-12-08",
        "claude-haiku-4-5",
        "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        input_tokens=20,
        cached_tokens=0,
        cache_write_tokens=0,
        output_tokens=10,
        total_tokens=30,
        cost_usd=0.02,
    )
    rows, has_more = store.list_days(owner, project_id=proj)
    assert has_more is False
    assert len(rows) == 2
    by_model = {row.model: row for row in rows}
    sonnet = by_model["claude-sonnet-4-5"]
    assert (
        sonnet.input_tokens,
        sonnet.cached_tokens,
        sonnet.cache_write_tokens,
        sonnet.output_tokens,
        sonnet.total_tokens,
        sonnet.sessions,
        sonnet.project_sessions,
    ) == (150, 25, 10, 70, 255, 2, 2)
    assert abs(sonnet.cost_usd - 0.40) < 1e-6
    haiku = by_model["claude-haiku-4-5"]
    assert (haiku.sessions, haiku.project_sessions) == (1, 0)

    [summary], _ = store.summarize_by_project(owner, project_id=proj)
    assert summary.session_days == 2
    assert summary.models["claude-sonnet-4-5"].session_days == 2
    assert summary.models["claude-haiku-4-5"].session_days == 1


def test_downgrade_and_reupgrade_work_on_this_dialect(db_uri: str) -> None:
    """Downgrading to the parent revision and upgrading back works on every DB backend."""
    engine = get_or_create_engine(db_uri)
    _alembic_command(db_uri, engine, "downgrade", _PARENT_REVISION)
    try:
        inspector = sa.inspect(engine)
        assert "usage_project_days" not in inspector.get_table_names()
        assert "usage_project_day_sessions" not in inspector.get_table_names()
    finally:
        _alembic_command(db_uri, engine, "upgrade", "head")
    inspector = sa.inspect(engine)
    assert "usage_project_days" in inspector.get_table_names()
    assert "usage_project_day_sessions" in inspector.get_table_names()


def test_downgrade_drops_usage_project_days_tables(tmp_path) -> None:
    """Downgrading to the parent revision removes both tables and the index."""
    uri = f"sqlite:///{tmp_path / 'usage-project-days.db'}"
    engine = sa.create_engine(uri)

    _alembic_command(uri, engine, "upgrade", "head")
    assert "usage_project_days" in sa.inspect(engine).get_table_names()
    assert "usage_project_day_sessions" in sa.inspect(engine).get_table_names()

    _alembic_command(uri, engine, "downgrade", _PARENT_REVISION)
    inspector = sa.inspect(engine)
    assert "usage_project_days" not in inspector.get_table_names()
    assert "usage_project_day_sessions" not in inspector.get_table_names()
    assert "ix_usage_project_days_owner_day" not in {
        index["name"]
        for table in inspector.get_table_names()
        for index in inspector.get_indexes(table)
    }


def test_startup_upgrades_from_previous_revision(tmp_path) -> None:
    """An existing database at the parent revision upgrades to head and accepts writes."""
    uri = f"sqlite:///{tmp_path / 'existing-project-days.db'}"
    engine = sa.create_engine(uri)
    _alembic_command(uri, engine, "upgrade", _PARENT_REVISION)
    assert "usage_project_days" not in sa.inspect(engine).get_table_names()

    _initialize_or_verify_schema(engine, uri)

    assert "usage_project_days" in sa.inspect(engine).get_table_names()
    store = UsageProjectRollupStore(uri)
    store.add_turn(
        "owner@example.test",
        "11111111111111111111111111111111",
        "2026-12-08",
        "model-a",
        "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        input_tokens=10,
        cached_tokens=0,
        cache_write_tokens=0,
        output_tokens=2,
        total_tokens=12,
        cost_usd=0.01,
    )
    rows, _ = store.list_days("owner@example.test")
    assert len(rows) == 1
