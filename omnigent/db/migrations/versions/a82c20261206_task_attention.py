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
    # Old builds cannot represent system notices. Refuse until they have been
    # exported or cleared explicitly by a deployment owner.
    if (
        op.get_bind()
        .execute(sa.text("SELECT 1 FROM inbox_items WHERE origin = 'system' LIMIT 1"))
        .first()
    ):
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
