"""Native-harness plans have a durable metadata owner."""

from __future__ import annotations

from pathlib import Path

import sqlalchemy as sa
from alembic import command

from omnigent.db.utils import _build_alembic_config, _create_engine, _get_current_db_revision

_PREVIOUS = "fa1b2c3d4e5"
_HEAD = "fb1b2c3d4e5"


def test_session_todos_column_upgrade_and_downgrade(tmp_path: Path) -> None:
    uri = f"sqlite:///{tmp_path / 'chat.db'}"
    engine = _create_engine(uri)
    config = _build_alembic_config(uri)

    with engine.connect() as connection:
        config.attributes["connection"] = connection
        command.upgrade(config, _PREVIOUS)
    with engine.connect() as connection:
        before = {
            row[1]
            for row in connection.execute(
                sa.text("PRAGMA table_info(omnigent_conversation_metadata)")
            )
        }
    assert "session_todos" not in before

    with engine.connect() as connection:
        config.attributes["connection"] = connection
        command.upgrade(config, _HEAD)
    assert _get_current_db_revision(engine) == _HEAD
    with engine.connect() as connection:
        after = {
            row[1]
            for row in connection.execute(
                sa.text("PRAGMA table_info(omnigent_conversation_metadata)")
            )
        }
    assert "session_todos" in after

    with engine.connect() as connection:
        config.attributes["connection"] = connection
        command.downgrade(config, _PREVIOUS)
    with engine.connect() as connection:
        downgraded = {
            row[1]
            for row in connection.execute(
                sa.text("PRAGMA table_info(omnigent_conversation_metadata)")
            )
        }
    assert "session_todos" not in downgraded
    engine.dispose()


def test_drop_legacy_session_todos_column_upgrade_and_downgrade(tmp_path: Path) -> None:
    """Migration ``a82c20261207`` drops ``session_todos`` and restores it on downgrade."""
    previous = "a81c20261204"
    target = "a82c20261207"
    uri = f"sqlite:///{tmp_path / 'drop_session_todos.db'}"
    engine = _create_engine(uri)
    config = _build_alembic_config(uri)

    with engine.begin() as connection:
        config.attributes["connection"] = connection
        command.upgrade(config, previous)
    with engine.connect() as connection:
        before = {
            c["name"] for c in sa.inspect(connection).get_columns("omnigent_conversation_metadata")
        }
    assert "session_todos" in before

    with engine.begin() as connection:
        config.attributes["connection"] = connection
        command.upgrade(config, target)
    assert _get_current_db_revision(engine) == target
    with engine.connect() as connection:
        after = {
            c["name"] for c in sa.inspect(connection).get_columns("omnigent_conversation_metadata")
        }
    assert "session_todos" not in after

    with engine.begin() as connection:
        config.attributes["connection"] = connection
        command.downgrade(config, previous)
    with engine.connect() as connection:
        restored = {
            c["name"] for c in sa.inspect(connection).get_columns("omnigent_conversation_metadata")
        }
    assert "session_todos" in restored
    engine.dispose()


def test_drop_legacy_session_todos_sqlite_rename_failure_rolls_back_and_retries(
    tmp_path: Path,
) -> None:
    """Interrupted SQLite table rename in ``a82c20261207`` leaves no temp table and retries."""
    import pytest

    previous = "a81c20261204"
    target = "a82c20261207"
    uri = f"sqlite:///{tmp_path / 'drop_session_todos_rename_retry.db'}"
    config = _build_alembic_config(uri)
    engine = sa.create_engine(uri)
    try:
        command.upgrade(config, previous)
        triggered = False

        def fail_rename(_conn, _cursor, statement, _params, _ctx, _execmany) -> None:
            nonlocal triggered
            upper = statement.upper()
            if (
                not triggered
                and "RENAME TO" in upper
                and "OMNIGENT_CONVERSATION_METADATA" in upper
            ):
                triggered = True
                raise RuntimeError("injected session_todos rename failure")

        sa.event.listen(sa.Engine, "before_cursor_execute", fail_rename)
        try:
            with pytest.raises(RuntimeError, match="injected session_todos rename failure"):
                command.upgrade(config, target)
        finally:
            sa.event.remove(sa.Engine, "before_cursor_execute", fail_rename)

        assert triggered
        assert _get_current_db_revision(engine) == previous
        inspector = sa.inspect(engine)
        assert not [t for t in inspector.get_table_names() if t.startswith("_alembic_tmp_")]
        assert "session_todos" in {
            c["name"] for c in inspector.get_columns("omnigent_conversation_metadata")
        }

        command.upgrade(config, target)
        assert _get_current_db_revision(engine) == target
        assert "session_todos" not in {
            c["name"] for c in sa.inspect(engine).get_columns("omnigent_conversation_metadata")
        }
    finally:
        engine.dispose()
