"""Tests for ``a85c20261207``: drop retry-chain tables and the startup admission store."""

from __future__ import annotations

from pathlib import Path

import sqlalchemy as sa
from alembic import command

from omnigent.db.utils import _build_alembic_config, clear_engine_cache

_PREVIOUS = "a84c20261207"
_TARGET = "a85c20261207"
_RETIRED = {
    "subagent_retry_owners",
    "subagent_retry_chains",
    "subagent_retry_terminals",
    "subagent_retry_finals",
    "session_startups",
    "session_startup_budgets",
}
_KEPT = {"subagent_retry_inputs", "subagent_retry_controls"}
_INDEXES = {
    "subagent_retry_chains": {"ix_retry_chains_parent_phase"},
    "subagent_retry_finals": {"ix_retry_finals_parent_drain"},
    "session_startups": {"ix_session_startups_host_queue", "ix_session_startups_resident"},
}


def _migrate(uri: str, engine: sa.Engine, revision: str, *, down: bool = False) -> None:
    config = _build_alembic_config(uri)
    with engine.begin() as conn:
        config.attributes["connection"] = conn
        (command.downgrade if down else command.upgrade)(config, revision)


def _assert_restored(engine: sa.Engine) -> None:
    inspector = sa.inspect(engine)
    assert set(inspector.get_table_names()) >= _RETIRED | _KEPT
    for table, names in _INDEXES.items():
        assert names <= {index["name"] for index in inspector.get_indexes(table)}
    budget_columns = {
        column["name"] for column in inspector.get_columns("session_startup_budgets")
    }
    assert budget_columns >= {
        "current_generation",
        "work_fence_epoch",
        "resident_inventory_unknown",
    }


def test_drop_and_restore_retired_tables(tmp_path: Path) -> None:
    uri = f"sqlite:///{tmp_path / 'retire.db'}"
    engine = sa.create_engine(uri)
    try:
        _migrate(uri, engine, _PREVIOUS)
        assert set(sa.inspect(engine).get_table_names()) >= _RETIRED | _KEPT

        _migrate(uri, engine, _TARGET)
        tables = set(sa.inspect(engine).get_table_names())
        assert not _RETIRED & tables
        assert tables >= _KEPT

        _migrate(uri, engine, _PREVIOUS, down=True)
        _assert_restored(engine)

        _migrate(uri, engine, _TARGET)
        assert not _RETIRED & set(sa.inspect(engine).get_table_names())
    finally:
        engine.dispose()
        clear_engine_cache()


def test_migration_resumes_after_partial_runs(tmp_path: Path) -> None:
    uri = f"sqlite:///{tmp_path / 'retire-resume.db'}"
    engine = sa.create_engine(uri)
    try:
        _migrate(uri, engine, _PREVIOUS)
        # An interrupted upgrade already dropped two tables before the revision was stamped.
        with engine.begin() as conn:
            conn.execute(sa.text("DROP TABLE subagent_retry_finals"))
            conn.execute(sa.text("DROP TABLE session_startups"))
        _migrate(uri, engine, _TARGET)
        assert not _RETIRED & set(sa.inspect(engine).get_table_names())

        # An interrupted downgrade recreated some tables and one index, then stopped.
        _migrate(uri, engine, _PREVIOUS, down=True)
        with engine.begin() as conn:
            conn.execute(sa.text("DROP INDEX ix_session_startups_resident"))
            conn.execute(sa.text("DROP TABLE session_startup_budgets"))
            conn.execute(
                sa.text("UPDATE alembic_version SET version_num = :rev"), {"rev": _TARGET}
            )
        _migrate(uri, engine, _PREVIOUS, down=True)
        _assert_restored(engine)
    finally:
        engine.dispose()
        clear_engine_cache()
