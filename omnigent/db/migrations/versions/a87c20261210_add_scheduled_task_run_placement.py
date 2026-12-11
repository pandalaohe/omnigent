"""Add nullable run_placement column to scheduled_tasks.

Revision ID: a87c20261210
Revises: a86c20261208
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from omnigent.db.migrations.versions.a82c20261207_drop_legacy_session_todos_column import (
    flush_cockroachdb_schema_change,
    sqlite_ddl_savepoint,
)

revision: str = "a87c20261210"
down_revision: str | None = "a86c20261208"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "scheduled_tasks"
_COLUMN = "run_placement"
_CHECK = "ck_scheduled_tasks_run_placement"


def _schema_state() -> tuple[set[str] | None, set[str] | None]:
    """Return existing column and check-constraint names, or ``(None, None)`` offline."""
    if op.get_context().as_sql:
        return None, None
    inspector = sa.inspect(op.get_bind())
    columns = {col["name"] for col in inspector.get_columns(_TABLE)}
    checks = {chk["name"] for chk in inspector.get_check_constraints(_TABLE) if chk.get("name")}
    return columns, checks


def upgrade() -> None:
    """Add nullable run_placement with its closed-set check constraint."""
    flush_cockroachdb_schema_change()
    columns, checks = _schema_state()
    need_col = columns is None or _COLUMN not in columns
    need_check = checks is None or _CHECK not in checks
    if not need_col and not need_check:
        return
    with (
        sqlite_ddl_savepoint("sp_a87c20261210_upgrade"),
        op.batch_alter_table(_TABLE) as batch,
    ):
        if need_col:
            batch.add_column(sa.Column(_COLUMN, sa.SmallInteger(), nullable=True))
        if need_check:
            batch.create_check_constraint(_CHECK, "run_placement IN (1, 2)")


def downgrade() -> None:
    """Drop run_placement and its check constraint after deep-downgrade preflights."""
    from omnigent.db.migrations.versions import (
        a86c20261208_join_task_attention_and_retirements as previous_head,
    )

    previous_head.downgrade()
    flush_cockroachdb_schema_change()
    columns, checks = _schema_state()
    has_check = checks is None or _CHECK in checks
    has_col = columns is None or _COLUMN in columns
    if not has_check and not has_col:
        return
    with (
        sqlite_ddl_savepoint("sp_a87c20261210_downgrade"),
        op.batch_alter_table(_TABLE) as batch,
    ):
        if has_check:
            batch.drop_constraint(_CHECK, type_="check")
        if has_col:
            batch.drop_column(_COLUMN)
