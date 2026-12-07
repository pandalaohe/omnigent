"""Tests for the project-assignments migration (``a12c20260913``).

Upgrades to head, inserts one non-terminal and one terminal assignment,
downgrades one step to ``a11c20260912`` and asserts the five tables and
the two ``projects`` columns are gone.
"""

from __future__ import annotations

import logging
import uuid
from pathlib import Path

import sqlalchemy as sa
from alembic import command

from omnigent.db.utils import _build_alembic_config, clear_engine_cache

_ASSIGNMENT_TABLES = (
    "project_repositories",
    "project_host_bindings",
    "assignments",
    "assignment_attempts",
    "assignment_messages",
)


def _upgrade(uri: str, engine: sa.Engine, revision: str) -> None:
    config = _build_alembic_config(uri)
    with engine.begin() as conn:
        config.attributes["connection"] = conn
        command.upgrade(config, revision)


def _downgrade(uri: str, engine: sa.Engine, revision: str) -> None:
    config = _build_alembic_config(uri)
    with engine.begin() as conn:
        config.attributes["connection"] = conn
        command.downgrade(config, revision)


def test_downgrade_drops_assignment_tables_and_columns(tmp_path: Path) -> None:
    """Non-terminal rows do not block the downgrade; schema reverts.

    One ``waiting`` plus one ``succeeded`` row are present, so the
    downgrade logs exactly one non-terminal row before dropping.
    """
    uri = f"sqlite:///{tmp_path / 'assignments-migration.db'}"
    engine = sa.create_engine(uri)

    _upgrade(uri, engine, "a12c20260913")
    inspector = sa.inspect(engine)
    tables = set(inspector.get_table_names())
    assert set(_ASSIGNMENT_TABLES) <= tables
    project_columns = {c["name"] for c in inspector.get_columns("projects")}
    assert {"collaboration_enabled", "collaboration_revision"} <= project_columns

    # One non-terminal and one terminal assignment: the downgrade logs
    # its non-terminal count, then drops.
    insert_stmt = sa.text(
        "INSERT INTO assignments "
        "(workspace_id, id, project_id, source_session_id, "
        "target_agent_id, task, inputs_json, idempotency_key, "
        "request_digest, state, created_at) "
        "VALUES (0, :id, :project_id, :source, :agent, :task, :inputs, "
        ":key, :digest, :state, 1700000000)"
    )
    with engine.begin() as conn:
        conn.execute(
            insert_stmt,
            {
                "id": uuid.uuid5(uuid.NAMESPACE_DNS, "assign-1").bytes,
                "project_id": uuid.uuid5(uuid.NAMESPACE_DNS, "proj-1").bytes,
                "source": uuid.uuid5(uuid.NAMESPACE_DNS, "sess-1").bytes,
                "agent": uuid.uuid5(uuid.NAMESPACE_DNS, "agent-1").bytes,
                "task": b"do the thing",
                "inputs": b"[]",
                "key": "key-1",
                "digest": "d" * 64,
                "state": "waiting",
            },
        )
        conn.execute(
            insert_stmt,
            {
                "id": uuid.uuid5(uuid.NAMESPACE_DNS, "assign-2").bytes,
                "project_id": uuid.uuid5(uuid.NAMESPACE_DNS, "proj-1").bytes,
                "source": uuid.uuid5(uuid.NAMESPACE_DNS, "sess-2").bytes,
                "agent": uuid.uuid5(uuid.NAMESPACE_DNS, "agent-1").bytes,
                "task": b"do the other thing",
                "inputs": b"[]",
                "key": "key-2",
                "digest": "d" * 64,
                "state": "succeeded",
            },
        )

    # Alembic routes migration logs to stderr, past caplog, and loads the
    # version file as ``<basename>_py`` (``.`` → ``_``): capture on that
    # runtime logger.
    messages: list[str] = []

    class _Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            messages.append(record.getMessage())

    migration_logger = logging.getLogger("a12c20260913_add_project_assignments_py")
    capture = _Capture()
    migration_logger.addHandler(capture)
    try:
        _downgrade(uri, engine, "a11c20260912")
    finally:
        migration_logger.removeHandler(capture)
    assert any("with 1 non-terminal assignments" in message for message in messages)

    inspector = sa.inspect(engine)
    tables = set(inspector.get_table_names())
    assert not (set(_ASSIGNMENT_TABLES) & tables)
    project_columns = {c["name"] for c in inspector.get_columns("projects")}
    assert not ({"collaboration_enabled", "collaboration_revision"} & project_columns)
    with engine.connect() as conn:
        # The chain forks at each upstream mergepoint, so unwinding this branch
        # leaves the other branch's head stamped alongside it; assert this
        # branch landed rather than that it is the only row.
        stamped = set(conn.scalars(sa.text("SELECT version_num FROM alembic_version")))
        assert "a11c20260912" in stamped, stamped

    engine.dispose()
    clear_engine_cache()


def test_drop_project_assignments_tables_upgrade_and_downgrade(tmp_path: Path) -> None:
    """Migration ``a83c20261207`` drops assignment tables while keeping code locations."""
    previous = "a82c20261207"
    target = "a83c20261207"
    retired_tables = {"assignments", "assignment_attempts", "assignment_messages"}
    kept_tables = {"project_repositories", "project_host_bindings"}
    uri = f"sqlite:///{tmp_path / 'drop-assignments.db'}"
    engine = sa.create_engine(uri)

    _upgrade(uri, engine, previous)
    inspector = sa.inspect(engine)
    assert retired_tables <= set(inspector.get_table_names())
    assert kept_tables <= set(inspector.get_table_names())
    assert {"collaboration_enabled", "collaboration_revision"} <= {
        c["name"] for c in inspector.get_columns("projects")
    }

    _upgrade(uri, engine, target)
    inspector = sa.inspect(engine)
    tables_after = set(inspector.get_table_names())
    assert not (retired_tables & tables_after)
    assert kept_tables <= tables_after
    project_cols_after = {c["name"] for c in inspector.get_columns("projects")}
    assert not ({"collaboration_enabled", "collaboration_revision"} & project_cols_after)

    _downgrade(uri, engine, previous)
    inspector = sa.inspect(engine)
    tables_restored = set(inspector.get_table_names())
    assert retired_tables <= tables_restored
    assert kept_tables <= tables_restored
    assert {"collaboration_enabled", "collaboration_revision"} <= {
        c["name"] for c in inspector.get_columns("projects")
    }
    assignment_cols = {c["name"]: c for c in inspector.get_columns("assignments")}
    assert assignment_cols["target_agent_id"]["nullable"] is True
    assert "reasoning_effort" in assignment_cols
    assert "explicit_null_fields" in assignment_cols

    engine.dispose()
    clear_engine_cache()


def test_drop_project_assignments_migration_resumes_after_partial_drop(tmp_path: Path) -> None:
    """Migration ``a83c20261207`` resumes cleanly if a prior attempt dropped part of its DDL."""
    previous = "a82c20261207"
    target = "a83c20261207"
    uri = f"sqlite:///{tmp_path / 'drop-assignments-resume.db'}"
    engine = sa.create_engine(uri)
    try:
        _upgrade(uri, engine, previous)
        # Simulate an interrupted upgrade that dropped assignment_messages and one index
        # before failing while alembic_version remained at a82c20261207.
        with engine.begin() as conn:
            conn.execute(sa.text("DROP TABLE assignment_messages"))
            conn.execute(sa.text("DROP INDEX ix_assignments_host"))

        _upgrade(uri, engine, target)
        inspector = sa.inspect(engine)
        tables = set(inspector.get_table_names())
        assert not ({"assignments", "assignment_attempts", "assignment_messages"} & tables)
        assert {"project_repositories", "project_host_bindings"} <= tables
        project_cols = {c["name"] for c in inspector.get_columns("projects")}
        assert not ({"collaboration_enabled", "collaboration_revision"} & project_cols)

        # Simulate an interrupted downgrade that recreated assignments without ix_assignments_host.
        _downgrade(uri, engine, previous)
        with engine.begin() as conn:
            conn.execute(sa.text("DROP INDEX ix_assignments_host"))
            conn.execute(sa.text("DROP TABLE assignment_messages"))
            conn.execute(sa.text("UPDATE alembic_version SET version_num = :rev"), {"rev": target})
        _downgrade(uri, engine, previous)
        inspector = sa.inspect(engine)
        assert {"assignments", "assignment_attempts", "assignment_messages"} <= set(
            inspector.get_table_names()
        )
        assignment_indexes = {
            idx["name"] for idx in inspector.get_indexes("assignments") if idx.get("name")
        }
        assert {"ix_assignments_due", "ix_assignments_host"} <= assignment_indexes
    finally:
        engine.dispose()
        clear_engine_cache()
