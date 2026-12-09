"""Add task_board_follows table for per-user project and series follows."""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from omnigent.db.migrations.versions.a82c20261207_drop_legacy_session_todos_column import (
    flush_cockroachdb_schema_change,
)

revision: str = "a91f20261209"
down_revision: str | Sequence[str] | None = "a90c20261209"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _key(length: int) -> sa.String:
    return sa.String(length).with_variant(sa.String(length, collation="utf8mb4_0900_bin"), "mysql")


def upgrade() -> None:
    """Create the task_board_follows table and notice lookup index."""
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
    op.create_index(
        "ix_task_board_attention_events_owner_ref_time",
        "task_board_attention_events",
        ["workspace_id", "owner_id", "ref", "kind", "time", "event_id"],
    )
    flush_cockroachdb_schema_change()


def preflight_deeper_downgrade() -> None:
    """Check inherited refusal conditions before any revision changes the schema."""
    from omnigent.db.migrations.versions import (
        a86c20261208_join_task_attention_and_retirements as parent_join,
    )
    from omnigent.db.migrations.versions import (
        a90c20261209_add_task_board_history_search as history_search,
    )

    parent_join.downgrade()
    context = op.get_context()
    if (
        not context.as_sql
        and context.script is not None
        and {"destination_rev", "starting_heads"} <= context.opts.keys()
    ):
        steps = {
            step.revision
            for step in context.script.iterate_revisions(
                context.opts["starting_heads"],
                context.opts["destination_rev"],
                select_for_downgrade=True,
            )
        }
        if "a90c20261209" in steps:
            history_search._preflight_deeper_downgrade()
            history_search._preflight_lossless_downgrade(op.get_bind())


def downgrade() -> None:
    preflight_deeper_downgrade()
    op.drop_index(
        "ix_task_board_attention_events_owner_ref_time",
        table_name="task_board_attention_events",
    )
    op.drop_table("task_board_follows")
    flush_cockroachdb_schema_change()
