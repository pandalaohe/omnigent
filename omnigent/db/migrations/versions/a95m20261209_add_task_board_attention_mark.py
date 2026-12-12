"""Add board_mark fields and index on task_board_attention for reported tasks."""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from omnigent.db.migrations.versions.a82c20261207_drop_legacy_session_todos_column import (
    flush_cockroachdb_schema_change,
)

revision: str = "a95m20261209"
down_revision: str | Sequence[str] | None = "a94d20261209"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "task_board_attention"
_INDEX = "ix_task_board_attention_mark"


def preflight_deeper_downgrade() -> None:
    """Run downstream downgrade refusals via a94d20261209 before any DDL."""
    from omnigent.db.migrations.versions.a94d20261209_add_task_board_files import (
        _preflight_deeper_downgrade,
    )

    _preflight_deeper_downgrade()


_preflight_deeper_downgrade = preflight_deeper_downgrade


def upgrade() -> None:
    op.add_column(_TABLE, sa.Column("board_mark", sa.String(16), nullable=True))
    op.add_column(_TABLE, sa.Column("board_mark_source_updated", sa.Double(), nullable=True))
    flush_cockroachdb_schema_change()
    op.create_index(_INDEX, _TABLE, ["workspace_id", "owner_id", "board_mark"])
    flush_cockroachdb_schema_change()


def downgrade() -> None:
    preflight_deeper_downgrade()
    op.drop_index(_INDEX, table_name=_TABLE)
    flush_cockroachdb_schema_change()
    columns = ("board_mark_source_updated", "board_mark")
    if op.get_context().dialect.name == "cockroachdb":
        for column in columns:
            with op.batch_alter_table(_TABLE) as batch_op:
                batch_op.drop_column(column)
            flush_cockroachdb_schema_change()
    else:
        with op.batch_alter_table(_TABLE) as batch_op:
            for column in columns:
                batch_op.drop_column(column)
        flush_cockroachdb_schema_change()
