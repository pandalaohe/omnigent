"""Schema migration checks for durable subtree cascade-cancel state."""

from __future__ import annotations

from pathlib import Path

import sqlalchemy as sa
from alembic import command

from omnigent.db.utils import _build_alembic_config, _create_engine

_PREVIOUS = "a78c20261127"
_MIGRATION = "a79c20261130"


def test_upgrade_adds_subtree_cancel_columns_and_tables(tmp_path: Path) -> None:
    uri = f"sqlite:///{tmp_path / 'chat.db'}"
    engine = _create_engine(uri)
    config = _build_alembic_config(uri)
    with engine.begin() as connection:
        config.attributes["connection"] = connection
        command.upgrade(config, _PREVIOUS)
        command.upgrade(config, _MIGRATION)

    inspector = sa.inspect(engine)
    conversation_columns = {column["name"] for column in inspector.get_columns("conversations")}
    assert {"cancel_generation", "cancel_fenced_generation"} <= conversation_columns
    tables = set(inspector.get_table_names())
    assert {"subtree_cancel_ops", "subtree_cancel_targets"} <= tables
    assert "ix_subtree_cancel_ops_state" in {
        index["name"] for index in inspector.get_indexes("subtree_cancel_ops")
    }
    assert "ix_subtree_cancel_targets_target" in {
        index["name"] for index in inspector.get_indexes("subtree_cancel_targets")
    }
    engine.dispose()


def test_downgrade_removes_subtree_cancel_columns_and_tables(tmp_path: Path) -> None:
    uri = f"sqlite:///{tmp_path / 'downgrade.db'}"
    engine = _create_engine(uri)
    config = _build_alembic_config(uri)
    with engine.begin() as connection:
        config.attributes["connection"] = connection
        command.upgrade(config, _MIGRATION)
        command.downgrade(config, _PREVIOUS)

    inspector = sa.inspect(engine)
    tables = set(inspector.get_table_names())
    assert "subtree_cancel_ops" not in tables
    assert "subtree_cancel_targets" not in tables
    conversation_columns = {column["name"] for column in inspector.get_columns("conversations")}
    assert "cancel_generation" not in conversation_columns
    assert "cancel_fenced_generation" not in conversation_columns
    engine.dispose()
