"""Drop the unused legacy ``omnigent_conversation_metadata.session_todos`` column.

Native Plan persistence moved into the reserved key inside ``session_state``;
the standalone ``session_todos`` column is no longer read or written.

Revision ID: a82c20261207
Revises: a81c20261204
Create Date: 2026-12-07 10:55:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a82c20261207"
down_revision: str | None = "a81c20261204"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Remove the unused standalone ``session_todos`` metadata column."""
    with op.batch_alter_table("omnigent_conversation_metadata") as batch_op:
        batch_op.drop_column("session_todos")


def downgrade() -> None:
    """Restore the legacy ``session_todos`` metadata column."""
    op.add_column(
        "omnigent_conversation_metadata",
        sa.Column("session_todos", sa.LargeBinary(), nullable=True),
    )
