"""Drop retired per-session session_prompt column from conversations."""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from omnigent.db.migrations.versions.a82c20261207_drop_legacy_session_todos_column import (
    preflight_mysql_deep_downgrade,
)

revision: str = "a84c20261207"
down_revision: str | None = "a83c20261207"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_PARENT_INDEX = "idx_conversations_parent"
_SQLITE_SAVEPOINT = "sp_a84c20261207_drop_session_prompt"


def _create_parent_index() -> None:
    op.create_index(
        _PARENT_INDEX,
        "conversations",
        [
            "workspace_id",
            "parent_conversation_id",
            sa.text("created_at DESC"),
            sa.text("id DESC"),
        ],
    )


def _parent_index_sql(bind: sa.Connection) -> str | None:
    return bind.scalar(
        sa.text("SELECT sql FROM sqlite_master WHERE type = 'index' AND name = :name"),
        {"name": _PARENT_INDEX},
    )


def upgrade() -> None:
    migration_context = op.get_context()
    sqlite = migration_context.dialect.name == "sqlite"
    if migration_context.as_sql:
        if sqlite:
            op.drop_index(_PARENT_INDEX, table_name="conversations")
        with op.batch_alter_table("conversations") as batch_op:
            batch_op.drop_column("session_prompt")
        if sqlite:
            _create_parent_index()
        return

    bind = op.get_bind()
    has_col = "session_prompt" in {
        c["name"] for c in sa.inspect(bind).get_columns("conversations")
    }
    if sqlite:
        # Wrap index drop, table rebuild, and DESC index recreation in one SQLite savepoint
        # so an interrupted rebuild rolls back atomically instead of dropping the index early.
        op.execute(sa.text(f"SAVEPOINT {_SQLITE_SAVEPOINT}"))
        try:
            if has_col:
                if _parent_index_sql(bind) is not None:
                    # SQLite reflection loses DESC ordering during the table rebuild.
                    op.drop_index(_PARENT_INDEX, table_name="conversations")
                with op.batch_alter_table("conversations") as batch_op:
                    batch_op.drop_column("session_prompt")
            index_sql = _parent_index_sql(bind)
            if not (index_sql and "created_at DESC" in index_sql and "id DESC" in index_sql):
                if index_sql is not None:
                    op.drop_index(_PARENT_INDEX, table_name="conversations")
                _create_parent_index()
        except BaseException:
            op.execute(sa.text(f"ROLLBACK TO SAVEPOINT {_SQLITE_SAVEPOINT}"))
            op.execute(sa.text(f"RELEASE SAVEPOINT {_SQLITE_SAVEPOINT}"))
            raise
        else:
            op.execute(sa.text(f"RELEASE SAVEPOINT {_SQLITE_SAVEPOINT}"))
    elif has_col:
        with op.batch_alter_table("conversations") as batch_op:
            batch_op.drop_column("session_prompt")


def downgrade() -> None:
    preflight_mysql_deep_downgrade()
    if op.get_context().as_sql:
        op.add_column("conversations", sa.Column("session_prompt", sa.Text(), nullable=True))
        return
    columns = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("conversations")}
    if "session_prompt" not in columns:
        op.add_column("conversations", sa.Column("session_prompt", sa.Text(), nullable=True))
