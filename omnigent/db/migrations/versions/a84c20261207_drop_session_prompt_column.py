"""Drop retired per-session session_prompt column from conversations."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a84c20261207"
down_revision: str = "a83c20261207"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    sqlite = op.get_bind().dialect.name == "sqlite"
    if sqlite:
        # SQLite reflection loses DESC ordering during the table rebuild.
        op.drop_index("idx_conversations_parent", table_name="conversations")
    with op.batch_alter_table("conversations") as batch_op:
        batch_op.drop_column("session_prompt")
    if sqlite:
        op.create_index(
            "idx_conversations_parent",
            "conversations",
            [
                "workspace_id",
                "parent_conversation_id",
                sa.text("created_at DESC"),
                sa.text("id DESC"),
            ],
        )


def downgrade() -> None:
    op.add_column("conversations", sa.Column("session_prompt", sa.Text(), nullable=True))
