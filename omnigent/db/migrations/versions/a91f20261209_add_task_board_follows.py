"""Add task_board_follows table for per-user project and series follows."""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from omnigent.db.migrations.versions.a82c20261207_drop_legacy_session_todos_column import (
    flush_cockroachdb_schema_change,
)

revision: str = "a91f20261209"
down_revision: str | Sequence[str] | None = "a88c20261209"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _key(length: int) -> sa.String:
    return sa.String(length).with_variant(sa.String(length, collation="utf8mb4_0900_bin"), "mysql")


def upgrade() -> None:
    """Create the task_board_follows table."""
    op.create_table(
        "task_board_follows",
        sa.Column("workspace_id", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("owner_id", _key(128), nullable=False),
        sa.Column("scope_kind", _key(16), nullable=False),
        sa.Column("scope_id", _key(160), nullable=False),
        sa.Column("created_at", sa.Double(), nullable=False),
        sa.Column("keep_until_new", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.PrimaryKeyConstraint("workspace_id", "owner_id", "scope_kind", "scope_id"),
    )
    flush_cockroachdb_schema_change()


def downgrade() -> None:
    """Drop the task_board_follows table."""
    op.drop_table("task_board_follows")
    flush_cockroachdb_schema_change()
