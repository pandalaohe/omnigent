"""Tests for ``a85c20261207``: drop retry-chain tables and the startup admission store."""

from __future__ import annotations

import importlib
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory

from omnigent.db.utils import _build_alembic_config, clear_engine_cache

_MIGRATION = importlib.import_module(
    "omnigent.db.migrations.versions.a85c20261207_retire_retry_chains_and_startup_store"
)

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
_JOURNAL = "a51c20261029"
_BEFORE_JOURNAL = "f3c914a721ab"
_RECEIPT_ROWS = {
    "subagent_retry_inputs": (
        "INSERT INTO subagent_retry_inputs "
        "(input_id, target_id, kind, attempt, state, payload, version) "
        "VALUES ('input-1', :id, 'human', 0, 'prepared', '{}', 0)"
    ),
    "subagent_retry_controls": (
        "INSERT INTO subagent_retry_controls (child_id, generation) VALUES (:id, 1)"
    ),
}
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


def _downgrade_as(
    dialect: str, uri: str, engine: sa.Engine, destination: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Run a85's downgrade under another dialect's name; the DDL itself stays SQLite's."""
    script = ScriptDirectory.from_config(_build_alembic_config(uri))
    # a82's shared preflight has its own MySQL-only checks; isolate a85's own.
    monkeypatch.setattr(_MIGRATION, "preflight_mysql_deep_downgrade", lambda: None)
    with engine.begin() as conn:
        context = MigrationContext.configure(
            conn,
            opts={"script": script, "starting_heads": (_TARGET,), "destination_rev": destination},
        )
        monkeypatch.setattr(context.dialect, "name", dialect)
        with Operations.context(context):
            _MIGRATION.downgrade()


@pytest.mark.parametrize("dialect", ["mysql", "cockroachdb"])
@pytest.mark.parametrize("table", sorted(_RECEIPT_ROWS))
@pytest.mark.parametrize(
    ("destination", "refused"),
    [(_BEFORE_JOURNAL, True), (_JOURNAL, False)],
    ids=["through-journal", "stops-above-journal"],
)
def test_downgrade_refuses_retained_receipts_before_any_ddl(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    dialect: str,
    table: str,
    destination: str,
    refused: bool,
) -> None:
    uri = f"sqlite:///{tmp_path / 'retire-mysql.db'}"
    engine = sa.create_engine(uri)
    try:
        _migrate(uri, engine, _TARGET)
        with engine.begin() as conn:
            conn.execute(sa.text(_RECEIPT_ROWS[table]), {"id": b"\x01" * 16})

        if refused:
            with pytest.raises(RuntimeError, match="Retry journal contains receipts"):
                _downgrade_as(dialect, uri, engine, destination, monkeypatch)
            assert not _RETIRED & set(sa.inspect(engine).get_table_names())
        else:
            _downgrade_as(dialect, uri, engine, destination, monkeypatch)
            _assert_restored(engine)
    finally:
        engine.dispose()
        clear_engine_cache()


@pytest.mark.parametrize("dialect", ["mysql", "cockroachdb"])
def test_downgrade_through_journal_proceeds_without_receipts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dialect: str
) -> None:
    uri = f"sqlite:///{tmp_path / 'retire-mysql-empty.db'}"
    engine = sa.create_engine(uri)
    try:
        _migrate(uri, engine, _TARGET)
        _downgrade_as(dialect, uri, engine, _BEFORE_JOURNAL, monkeypatch)
        _assert_restored(engine)
    finally:
        engine.dispose()
        clear_engine_cache()
