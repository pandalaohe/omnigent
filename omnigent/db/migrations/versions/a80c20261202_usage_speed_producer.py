"""Add producer identity to speed points.

Revision ID: a80c20261202
Revises: a79c20261130
Create Date: 2026-12-02 00:00:01.000000
"""

from __future__ import annotations

import warnings
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a80c20261202"
down_revision: str | None = "a79c20261130"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "usage_speed_points"
_OLD_PK = ["workspace_id", "owner_id", "account_id", "model", "metric", "start_utc", "end_utc"]
_NEW_PK = [
    "workspace_id",
    "owner_id",
    "account_id",
    "model",
    "producer",
    "metric",
    "start_utc",
    "end_utc",
]


def _rebuild_key(new_pk: list[str], *, add_producer: bool) -> None:
    connection = op.get_bind()
    dialect = connection.dialect.name
    if dialect == "mysql":
        columns = ", ".join(f"`{column}`" for column in new_pk)
        change = (
            "ADD COLUMN `producer` VARCHAR(128) CHARACTER SET utf8mb4 "
            "COLLATE utf8mb4_0900_bin NOT NULL DEFAULT '' AFTER `model`, "
            "DROP PRIMARY KEY, "
            if add_producer
            else "DROP PRIMARY KEY, DROP COLUMN `producer`, "
        )
        op.execute(
            sa.text(
                f"ALTER TABLE `{_TABLE}` {change}"
                f"ADD CONSTRAINT `pk_{_TABLE}` PRIMARY KEY ({columns})"
            )
        )
        return

    sqlite = dialect == "sqlite"
    old_pk_name = None if sqlite else sa.inspect(connection).get_pk_constraint(_TABLE).get("name")
    with warnings.catch_warnings():
        warnings.filterwarnings(
            "ignore",
            message=r".*not matching locally specified columns.*",
            category=sa.exc.SAWarning,
        )
        with op.batch_alter_table(_TABLE, recreate="always" if sqlite else "auto") as batch_op:
            if add_producer:
                batch_op.add_column(
                    sa.Column("producer", sa.String(128), nullable=False, server_default="")
                )
            if old_pk_name is not None:
                batch_op.drop_constraint(old_pk_name, type_="primary")
            if not add_producer:
                batch_op.drop_column("producer")
            batch_op.create_primary_key(f"pk_{_TABLE}", new_pk)


def upgrade() -> None:
    _rebuild_key(_NEW_PK, add_producer=True)


def downgrade() -> None:
    old_columns = [sa.column(column) for column in _OLD_PK]
    collision = (
        sa.select(*old_columns)
        .select_from(sa.table(_TABLE, *old_columns))
        .group_by(*old_columns)
        .having(sa.func.count() > 1)
        .limit(1)
    )
    if op.get_bind().execute(collision).first() is not None:
        raise RuntimeError(
            "Cannot downgrade usage_speed_points: multiple producers share a legacy key; "
            "merge or remove those rows first"
        )
    _rebuild_key(_OLD_PK, add_producer=False)
