"""A downgrade below the running-time revision refuses before later revisions drop schema."""

from __future__ import annotations

import itertools

import pytest
import sqlalchemy as sa
from alembic.script import ScriptDirectory

from omnigent.db.utils import _build_alembic_config, get_or_create_engine
from tests.db.test_migration_task_board_follows import _alembic_command

_CHAIN = (
    "a91f20261209",
    "a92s20261209",
    "a93c20261209",
    "a94d20261209",
    "a95m20261209",
)
_OWNER = "running-time-chain-owner"


def _state(engine: sa.Engine) -> tuple[frozenset[str], bool, bool, bool]:
    inspector = sa.inspect(engine)
    with engine.connect() as conn:
        versions = frozenset(
            conn.execute(sa.text("SELECT version_num FROM alembic_version")).scalars().all()
        )
    metadata_columns = {
        column["name"] for column in inspector.get_columns("omnigent_conversation_metadata")
    }
    usage_columns = {column["name"] for column in inspector.get_columns("usage_project_days")}
    return (
        versions,
        "task_board_files" in inspector.get_table_names(),
        "liveness_state" in metadata_columns,
        "active_seconds" in usage_columns,
    )


def test_running_time_chain_is_linear() -> None:
    script = ScriptDirectory.from_config(_build_alembic_config("sqlite://"))
    for parent, child in itertools.pairwise(_CHAIN):
        revision = script.get_revision(child)
        assert revision is not None
        assert revision.down_revision == parent


def test_downgrade_walk_refuses_before_any_schema_change(db_uri: str) -> None:
    engine = get_or_create_engine(db_uri)
    _alembic_command(db_uri, engine, "upgrade", _CHAIN[-1])
    try:
        with engine.begin() as conn:
            conn.execute(
                sa.text(
                    "INSERT INTO usage_project_days (workspace_id, owner_id, project_id, day_utc, "
                    "model, input_tokens, cached_tokens, cache_write_tokens, output_tokens, "
                    "total_tokens, cost_usd, sessions, project_sessions, updated_at, "
                    "active_seconds) VALUES "
                    "(0, :owner, 'p1', '2026-12-08', 'm', 1, 0, 0, 1, 2, 0.5, 1, 1, 1, 5)"
                ),
                {"owner": _OWNER},
            )
        # Each start of the walk refuses before its own or a later revision's DDL runs.
        for start in reversed(_CHAIN[1:]):
            if start != _CHAIN[-1]:
                _alembic_command(db_uri, engine, "downgrade", start)
            before = _state(engine)
            if start != _CHAIN[-1]:
                assert start in before[0]
            with pytest.raises(RuntimeError, match="running time"):
                _alembic_command(db_uri, engine, "downgrade", _CHAIN[0])
            assert _state(engine) == before

        with engine.begin() as conn:
            conn.execute(
                sa.text(
                    "UPDATE usage_project_days SET active_seconds = 0 WHERE owner_id = :owner"
                ),
                {"owner": _OWNER},
            )
        _alembic_command(db_uri, engine, "downgrade", _CHAIN[0])
        after_versions, has_files, has_liveness, has_active = _state(engine)
        assert _CHAIN[0] in after_versions
        assert (has_files, has_liveness, has_active) == (False, False, False)
    finally:
        _alembic_command(db_uri, engine, "upgrade", "head")
        with engine.begin() as conn:
            conn.execute(
                sa.text("DELETE FROM usage_project_days WHERE owner_id = :owner"),
                {"owner": _OWNER},
            )
