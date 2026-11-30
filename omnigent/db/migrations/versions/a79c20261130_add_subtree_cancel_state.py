"""Add durable subtree cascade-cancel state.

Revision ID: a79c20261130
Revises: a78c20261127
Create Date: 2026-11-30 00:00:01.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from omnigent.db.db_models import Uuid16

revision: str = "a79c20261130"
down_revision: str | None = "a78c20261127"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add cancel generation columns on conversations and durable op/target tables."""
    with op.batch_alter_table("conversations") as batch_op:
        batch_op.add_column(
            sa.Column(
                "cancel_generation",
                sa.Integer(),
                nullable=False,
                server_default="0",
            )
        )
        batch_op.add_column(sa.Column("cancel_fenced_generation", sa.Integer(), nullable=True))

    op.create_table(
        "subtree_cancel_ops",
        sa.Column("workspace_id", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("root_id", Uuid16(), nullable=False),
        sa.Column("root_generation", sa.Integer(), nullable=False),
        sa.Column("state", sa.String(length=16), server_default="active", nullable=False),
        sa.Column("requested_by", sa.String(length=256), nullable=True),
        sa.Column("claim_token", sa.String(length=64), nullable=True),
        sa.Column("claimed_at", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.Integer(), nullable=False),
        sa.Column("settled_at", sa.Integer(), nullable=True),
        sa.PrimaryKeyConstraint("workspace_id", "root_id", "root_generation"),
    )
    op.create_index(
        "ix_subtree_cancel_ops_state",
        "subtree_cancel_ops",
        ["workspace_id", "state", "created_at", "root_id", "root_generation"],
    )

    op.create_table(
        "subtree_cancel_targets",
        sa.Column("workspace_id", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("root_id", Uuid16(), nullable=False),
        sa.Column("root_generation", sa.Integer(), nullable=False),
        sa.Column("target_id", Uuid16(), nullable=False),
        sa.Column("parent_id", Uuid16(), nullable=True),
        sa.Column("depth", sa.Integer(), server_default="0", nullable=False),
        sa.Column("target_generation", sa.Integer(), nullable=False),
        sa.Column("state", sa.String(length=24), server_default="pending", nullable=False),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("next_attempt_at", sa.Integer(), server_default="0", nullable=False),
        sa.Column("last_status", sa.Integer(), nullable=True),
        sa.Column("last_detail", sa.String(length=512), nullable=True),
        sa.Column("owner_id", Uuid16(), nullable=True),
        sa.Column("updated_at", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("workspace_id", "root_id", "root_generation", "target_id"),
    )
    op.create_index(
        "ix_subtree_cancel_targets_target",
        "subtree_cancel_targets",
        ["workspace_id", "target_id", "root_id", "root_generation"],
    )


def downgrade() -> None:
    """Drop subtree cascade-cancel tables and conversation columns."""
    connection = op.get_bind()
    if connection.dialect.name == "mysql":
        from omnigent.db.migrations.versions.a71c20261113_usage_renewal import (
            validated_downgrade_cards,
        )

        migration_context = op.get_context()
        script = migration_context.script
        if (
            script is None
            or not {"destination_rev", "starting_heads"} <= migration_context.opts.keys()
        ):
            raise RuntimeError("cannot validate subscription downgrade target")
        steps = script.iterate_revisions(
            migration_context.opts["starting_heads"],
            migration_context.opts["destination_rev"],
            select_for_downgrade=True,
        )
        # MySQL commits DDL before a later migration can refuse its downgrade.
        if any(step.revision == "a71c20261113" for step in steps):
            validated_downgrade_cards(connection)
    op.drop_index("ix_subtree_cancel_targets_target", table_name="subtree_cancel_targets")
    op.drop_table("subtree_cancel_targets")
    op.drop_index("ix_subtree_cancel_ops_state", table_name="subtree_cancel_ops")
    op.drop_table("subtree_cancel_ops")
    with op.batch_alter_table("conversations") as batch_op:
        batch_op.drop_column("cancel_fenced_generation")
        batch_op.drop_column("cancel_generation")
