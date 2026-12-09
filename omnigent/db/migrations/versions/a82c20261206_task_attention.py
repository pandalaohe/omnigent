"""Add task attention and system-origin Inbox notices."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.mysql import VARCHAR

from omnigent.db.db_models import Uuid16

revision: str = "a82c20261206"
down_revision: str = "a81c20261204"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _key(length: int) -> sa.String:
    return sa.String(length).with_variant(
        VARCHAR(length, charset="utf8mb4", collation="utf8mb4_0900_bin"), "mysql"
    )


def _identity() -> list[sa.Column]:
    return [
        sa.Column("workspace_id", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("owner_id", _key(128), nullable=False),
        sa.Column("ref", _key(320), nullable=False),
    ]


def upgrade() -> None:
    connection = op.get_bind()
    if connection.execute(
        sa.text("SELECT 1 FROM task_board_sources WHERE source_id = 'native' LIMIT 1")
    ).first():
        raise RuntimeError(
            "Cannot upgrade task attention: a legacy feeder uses the reserved source ID "
            "'native'. Rename that feeder to an unused ID, preserving its source, tasks, "
            "history and references, before retrying the upgrade."
        )
    owner_type = sa.String(128)
    if connection.dialect.name == "mysql":
        # Match the existing Inbox column even if the database default changed.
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
        "task_board_attention",
        *_identity(),
        sa.Column("star", sa.SmallInteger(), nullable=False),
        sa.Column("star_actor", sa.String(256)),
        sa.Column("star_at", sa.Double()),
        sa.Column("watch", sa.Boolean(), nullable=False),
        sa.Column("watch_reason", sa.String(16)),
        sa.Column("expected_by", sa.Double()),
        sa.Column("snooze_until", sa.Double()),
        sa.Column("snooze_on_activity", sa.Boolean(), nullable=False),
        sa.Column("pinned_note", sa.Text()),
        sa.Column("pinned_actor", sa.String(256)),
        sa.Column("checklist", sa.JSON(), nullable=False),
        sa.Column("updated_at", sa.Double(), nullable=False),
        sa.PrimaryKeyConstraint("workspace_id", "owner_id", "ref"),
    )
    for field in ("star", "watch"):
        op.create_index(
            f"ix_task_board_attention_{field}",
            "task_board_attention",
            ["workspace_id", "owner_id", field],
        )
    op.create_table(
        "task_board_attention_events",
        *_identity(),
        sa.Column("event_id", _key(128), nullable=False),
        sa.Column("time", sa.Double(), nullable=False),
        sa.Column("actor", sa.String(256), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.PrimaryKeyConstraint("workspace_id", "owner_id", "ref", "event_id"),
    )
    op.create_index(
        "ix_task_board_attention_events_time",
        "task_board_attention_events",
        ["workspace_id", "owner_id", "time"],
    )
    with op.batch_alter_table("inbox_items") as batch:
        batch.add_column(sa.Column("origin", sa.String(8), nullable=False, server_default="agent"))
        for name in ("source_session_id", "agent_id"):
            if op.get_bind().dialect.name == "sqlite":
                batch.drop_constraint(f"ck_inbox_items_{name}_uuid", type_="check")
                batch.create_check_constraint(
                    f"ck_inbox_items_{name}_uuid",
                    f"{name} IS NULL OR length(CAST({name} AS BLOB)) = 16",
                )
            batch.alter_column(name, nullable=True, existing_type=Uuid16())


def downgrade() -> None:
    connection = op.get_bind()
    if connection.dialect.name == "mysql":
        from omnigent.db.migrations.versions.a71c20261113_usage_renewal import (
            validated_downgrade_cards,
        )

        context = op.get_context()
        if (
            context.script is None
            or not {"destination_rev", "starting_heads"} <= context.opts.keys()
        ):
            raise RuntimeError("cannot validate subscription downgrade target")
        steps = {
            step.revision
            for step in context.script.iterate_revisions(
                context.opts["starting_heads"],
                context.opts["destination_rev"],
                select_for_downgrade=True,
            )
        }
        # MySQL commits DDL independently of Alembic's revision transaction.
        # Preserve the existing deep-downgrade refusal before removing our columns/tables.
        if "a71c20261113" in steps:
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
    # Old builds cannot represent system notices. Refuse until they have been
    # exported or cleared explicitly by a deployment owner.
    if connection.execute(
        sa.text("SELECT 1 FROM inbox_items WHERE origin = 'system' LIMIT 1")
    ).first():
        raise RuntimeError("System Inbox notices must be cleared before downgrade")
    with op.batch_alter_table("inbox_items") as batch:
        for name in ("source_session_id", "agent_id"):
            if op.get_bind().dialect.name == "sqlite":
                batch.drop_constraint(f"ck_inbox_items_{name}_uuid", type_="check")
                batch.create_check_constraint(
                    f"ck_inbox_items_{name}_uuid", f"length(CAST({name} AS BLOB)) = 16"
                )
            batch.alter_column(name, nullable=False, existing_type=Uuid16())
        batch.drop_column("origin")
    op.drop_table("task_board_attention_events")
    op.drop_table("task_board_attention")
    op.drop_table("inbox_system_owners")
