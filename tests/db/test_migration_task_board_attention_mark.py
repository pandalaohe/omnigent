"""Migration tests for board-local task attention marks and downgrade refusal chaining."""

from __future__ import annotations

import pytest
import sqlalchemy as sa
from alembic.script import ScriptDirectory

from omnigent.db.db_models import SqlTaskBoardAttention
from omnigent.db.utils import _build_alembic_config, get_or_create_engine
from tests.db.test_migration_task_board_follows import _alembic_command

_MARK_REVISION = "a95m20261209"
_MARK_PARENT = "a94d20261209"
_DEEP_BASE = "a91f20261209"
_OWNER = "mig-board-mark@example.test"


def _mark_state(engine: sa.Engine) -> tuple[frozenset[str], bool, bool, bool]:
    inspector = sa.inspect(engine)
    with engine.connect() as conn:
        versions = frozenset(
            conn.execute(sa.text("SELECT version_num FROM alembic_version")).scalars().all()
        )
    columns = {column["name"] for column in inspector.get_columns("task_board_attention")}
    indexes = {index["name"] for index in inspector.get_indexes("task_board_attention")}
    return (
        versions,
        "board_mark" in columns,
        "board_mark_source_updated" in columns,
        "ix_task_board_attention_mark" in indexes,
    )


def test_task_board_attention_mark_is_single_head() -> None:
    script = ScriptDirectory.from_config(_build_alembic_config("sqlite://"))
    heads = script.get_heads()
    assert len(heads) == 1, f"expected a single head, got {heads!r}"
    lineage = {rev.revision for rev in script.iterate_revisions(heads[0], "base")}
    assert _MARK_REVISION in lineage
    revision = script.get_revision(_MARK_REVISION)
    assert revision is not None and revision.down_revision == _MARK_PARENT


def test_task_board_attention_mark_upgrade_downgrade_and_refusal_chain(db_uri: str) -> None:
    """Adds board_mark columns/index cleanly and chains downgrade refusal through a94d."""
    engine = get_or_create_engine(db_uri)
    assert hasattr(SqlTaskBoardAttention, "board_mark")
    assert hasattr(SqlTaskBoardAttention, "board_mark_source_updated")

    heads = frozenset(ScriptDirectory.from_config(_build_alembic_config("sqlite://")).get_heads())
    _alembic_command(db_uri, engine, "upgrade", _MARK_REVISION)
    try:
        assert _mark_state(engine) == (heads, True, True, True)

        # Stepping back one revision drops only the mark columns and index cleanly.
        _alembic_command(db_uri, engine, "downgrade", _MARK_PARENT)
        engine.dispose()
        downgraded_versions, has_mark, has_updated, has_idx = _mark_state(engine)
        assert _MARK_PARENT in downgraded_versions and _MARK_REVISION not in downgraded_versions
        assert (has_mark, has_updated, has_idx) == (False, False, False)

        # Stepping back below a92s with recorded running time must refuse BEFORE any DDL.
        _alembic_command(db_uri, engine, "upgrade", "head")
        engine.dispose()
        with engine.begin() as conn:
            conn.execute(
                sa.text(
                    "INSERT INTO usage_project_days (workspace_id, owner_id, project_id, day_utc, "
                    "model, input_tokens, cached_tokens, cache_write_tokens, output_tokens, "
                    "total_tokens, cost_usd, sessions, project_sessions, updated_at, "
                    "active_seconds) VALUES "
                    "(0, :owner, 'p1', '2026-12-08', 'm', 1, 0, 0, 1, 2, 0.5, 1, 1, 1, 9)"
                ),
                {"owner": _OWNER},
            )
        before = _mark_state(engine)
        assert before == (heads, True, True, True)
        with pytest.raises(RuntimeError, match="running time"):
            _alembic_command(db_uri, engine, "downgrade", _DEEP_BASE)
        engine.dispose()
        assert _mark_state(engine) == before
    finally:
        with engine.begin() as conn:
            conn.execute(
                sa.text("DELETE FROM usage_project_days WHERE owner_id = :owner"),
                {"owner": _OWNER},
            )
        _alembic_command(db_uri, engine, "upgrade", "head")
