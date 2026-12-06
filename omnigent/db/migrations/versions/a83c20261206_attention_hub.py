"""Add attention schedule hub tables for reminders and deliveries."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.mysql import VARCHAR

revision: str = "a83c20261206"
down_revision: str = "a82c20261206"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _key(length: int) -> sa.String:
    return sa.String(length).with_variant(
        VARCHAR(length, charset="utf8mb4", collation="utf8mb4_0900_bin"), "mysql"
    )


def upgrade() -> None:
    connection = op.get_bind()
    # Databases stamped a82c20261206 before inbox_system_owners was added to that
    # revision skip a82 on upgrade; repair the missing owner-lock table here.
    if not sa.inspect(connection).has_table("inbox_system_owners"):
        owner_type = sa.String(128)
        if connection.dialect.name == "mysql":
            charset, collation = connection.execute(
                sa.text(
                    "SELECT CHARACTER_SET_NAME, COLLATION_NAME FROM information_schema.COLUMNS "
                    "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'inbox_items' "
                    "AND COLUMN_NAME = 'user_id'"
                )
            ).one()
            owner_type = VARCHAR(128, charset=charset, collation=collation)
        op.create_table(
            "inbox_system_owners",
            sa.Column("workspace_id", sa.BigInteger(), nullable=False, server_default="0"),
            sa.Column("user_id", owner_type, nullable=False),
            sa.PrimaryKeyConstraint("workspace_id", "user_id"),
        )

    op.create_table(
        "attention_reminders",
        sa.Column("workspace_id", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("id", _key(64), nullable=False),
        sa.Column("owner_id", _key(128), nullable=False),
        sa.Column("target", _key(160), nullable=False),
        sa.Column("ref", _key(320)),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("when", sa.JSON(), nullable=False),
        sa.Column("condition_kind", sa.String(32)),
        sa.Column("condition_ref", _key(320)),
        sa.Column("next_due_at", sa.Double()),
        sa.Column("active", sa.Boolean(), nullable=False),
        sa.Column("created_actor", sa.String(256), nullable=False),
        sa.Column("created_at", sa.Double(), nullable=False),
        sa.Column("updated_at", sa.Double(), nullable=False),
        sa.PrimaryKeyConstraint("workspace_id", "id"),
    )
    op.create_index(
        "ix_attention_reminders_due",
        "attention_reminders",
        ["workspace_id", "active", "next_due_at"],
    )
    op.create_index(
        "ix_attention_reminders_target",
        "attention_reminders",
        ["workspace_id", "owner_id", "target", "active"],
    )
    op.create_index(
        "ix_attention_reminders_condition",
        "attention_reminders",
        ["workspace_id", "active", "condition_ref"],
    )

    op.create_table(
        "attention_deliveries",
        sa.Column("workspace_id", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("id", _key(64), nullable=False),
        sa.Column("owner_id", _key(128), nullable=False),
        sa.Column("target", _key(160), nullable=False),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("reminder_id", _key(64)),
        sa.Column("ref", _key(320)),
        sa.Column("dedupe_key", _key(255)),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("due_at", sa.Double(), nullable=False),
        sa.Column("window_at", sa.Double(), nullable=False),
        sa.Column("urgency", sa.String(16), nullable=False),
        sa.Column("mode", sa.String(16), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("attempts", sa.SmallInteger(), nullable=False),
        sa.Column("next_attempt_at", sa.Double(), nullable=False),
        sa.Column("lease_owner", sa.String(128)),
        sa.Column("lease_token", sa.String(64)),
        sa.Column("lease_until", sa.Double()),
        sa.Column("delivered_at", sa.Double()),
        sa.Column("batch_id", _key(64)),
        sa.Column("created_actor", sa.String(256), nullable=False),
        sa.Column("created_at", sa.Double(), nullable=False),
        sa.Column("updated_at", sa.Double(), nullable=False),
        sa.PrimaryKeyConstraint("workspace_id", "id"),
    )
    op.create_index(
        "uq_attention_deliveries_dedupe",
        "attention_deliveries",
        ["workspace_id", "owner_id", "dedupe_key"],
        unique=True,
    )
    op.create_index(
        "ix_attention_deliveries_claim",
        "attention_deliveries",
        ["workspace_id", "state", "window_at"],
    )
    op.create_index(
        "ix_attention_deliveries_ride_along",
        "attention_deliveries",
        ["workspace_id", "target", "mode", "state", "created_at"],
    )
    op.create_index(
        "ix_attention_deliveries_caps",
        "attention_deliveries",
        ["workspace_id", "target", "mode", "state", "window_at"],
    )


def downgrade() -> None:
    connection = op.get_bind()
    context = op.get_context()
    steps: set[str] = set()
    if context.script is not None and {"destination_rev", "starting_heads"} <= context.opts.keys():
        steps = {
            step.revision
            for step in context.script.iterate_revisions(
                context.opts["starting_heads"],
                context.opts["destination_rev"],
                select_for_downgrade=True,
            )
        }
    elif connection.dialect.name == "mysql":
        raise RuntimeError("cannot validate downgrade target")
    if (
        "a82c20261206" in steps
        and connection.execute(
            sa.text("SELECT 1 FROM inbox_items WHERE origin = 'system' LIMIT 1")
        ).first()
    ):
        raise RuntimeError("System Inbox notices must be cleared before downgrade")
    if connection.dialect.name == "mysql":
        # MySQL commits DDL independently of Alembic's revision transaction.
        # Validate downstream downgrade refusals before dropping our tables.
        if "a71c20261113" in steps:
            from omnigent.db.migrations.versions.a71c20261113_usage_renewal import (
                validated_downgrade_cards,
            )

            validated_downgrade_cards(connection)
        if "a80c20261202" in steps:
            from omnigent.db.migrations.versions.a80c20261202_usage_speed_producer import (
                _OLD_PK,
            )

            columns = [sa.column(column) for column in _OLD_PK]
            collision = (
                sa.select(*columns)
                .select_from(sa.table("usage_speed_points", *columns))
                .group_by(*columns)
                .having(sa.func.count() > 1)
                .limit(1)
            )
            if connection.execute(collision).first() is not None:
                raise RuntimeError(
                    "Cannot downgrade usage_speed_points: multiple producers share a legacy key; "
                    "merge or remove those rows first"
                )
    op.drop_table("attention_deliveries")
    op.drop_table("attention_reminders")
