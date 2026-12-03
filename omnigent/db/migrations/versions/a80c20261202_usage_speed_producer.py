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

    if dialect == "cockroachdb":
        temporary = f"_{_TABLE}_new"
        columns = [
            sa.Column("workspace_id", sa.BigInteger(), nullable=False, server_default="0"),
            sa.Column("owner_id", sa.String(128), nullable=False, server_default=""),
            sa.Column("account_id", sa.String(64), nullable=False, server_default=""),
            sa.Column("model", sa.String(128), nullable=False, server_default=""),
        ]
        if add_producer:
            columns.append(
                sa.Column("producer", sa.String(128), nullable=False, server_default="")
            )
        columns.extend(
            [
                sa.Column("metric", sa.String(16), nullable=False),
                sa.Column("start_utc", sa.BigInteger(), nullable=False),
                sa.Column("end_utc", sa.BigInteger(), nullable=False),
                sa.Column("unit", sa.String(16), nullable=False),
                sa.Column("bounds", sa.JSON()),
                sa.Column("bucket_counts", sa.JSON()),
                sa.Column("count", sa.BigInteger(), nullable=False),
                sa.Column("coverage", sa.String(16)),
                sa.Column("description", sa.String(256)),
                sa.Column("updated_at", sa.BigInteger(), nullable=False),
            ]
        )
        op.create_table(temporary, *columns, sa.PrimaryKeyConstraint(*new_pk))
        names = [column.name for column in columns]
        quoted = ", ".join(f'"{name}"' for name in names)
        selected = ", ".join("''" if name == "producer" else f'"{name}"' for name in names)
        op.execute(
            sa.text(f'INSERT INTO "{temporary}" ({quoted}) SELECT {selected} FROM "{_TABLE}"')
        )
        op.drop_table(_TABLE)
        op.rename_table(temporary, _TABLE)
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
