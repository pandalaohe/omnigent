"""Add local per-request usage storage tables.

Revision ID: a80c20261203
Revises: a79c20261130
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.mysql import VARBINARY, VARCHAR

revision = "a80c20261203"
down_revision = "a79c20261130"
branch_labels = None
depends_on = None


def _evidence_key(length: int) -> sa.String:
    return sa.String(length).with_variant(
        VARCHAR(length, charset="utf8mb4", collation="utf8mb4_0900_bin"), "mysql"
    )


def upgrade() -> None:
    op.create_table(
        "usage_request_rows",
        sa.Column("workspace_id", sa.BigInteger(), nullable=False),
        sa.Column("owner_id", _evidence_key(128), nullable=False),
        sa.Column("account_id", _evidence_key(32), nullable=False),
        sa.Column("source", _evidence_key(64), nullable=False),
        sa.Column("request_id", _evidence_key(128), nullable=False),
        sa.Column("at", sa.BigInteger(), nullable=False),
        sa.Column("host", sa.String(256), nullable=True),
        sa.Column("agent", sa.String(256), nullable=True),
        sa.Column("request_group", sa.String(256), nullable=True),
        sa.Column("model", sa.String(256), nullable=True),
        sa.Column("model_requested", sa.String(256), nullable=True),
        sa.Column("tokens_input", sa.BigInteger(), nullable=True),
        sa.Column("tokens_cache_read", sa.BigInteger(), nullable=True),
        sa.Column("tokens_cache_write", sa.BigInteger(), nullable=True),
        sa.Column("tokens_output", sa.BigInteger(), nullable=True),
        sa.Column("tokens_reasoning", sa.BigInteger(), nullable=True),
        sa.Column("cost_usd", sa.String(64), nullable=True),
        sa.Column("cost_basis", sa.String(256), nullable=True),
        sa.Column("ttft_ms", sa.Double(), nullable=True),
        sa.Column("duration_ms", sa.Double(), nullable=True),
        sa.Column("tps", sa.Double(), nullable=True),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("http_status", sa.Integer(), nullable=True),
        sa.Column("error_class", sa.String(256), nullable=True),
        sa.Column("fallback", sa.Boolean(), nullable=True),
        sa.PrimaryKeyConstraint("workspace_id", "owner_id", "account_id", "source", "request_id"),
    )
    op.create_index(
        "ix_usage_request_rows_owner_account_at",
        "usage_request_rows",
        ["workspace_id", "owner_id", "account_id", "at", "source", "request_id"],
    )
    op.create_index(
        "ix_usage_request_rows_at",
        "usage_request_rows",
        ["at", "workspace_id", "owner_id", "account_id", "source", "request_id"],
    )

    op.create_table(
        "usage_request_hours",
        sa.Column("workspace_id", sa.BigInteger(), nullable=False),
        sa.Column("owner_id", _evidence_key(128), nullable=False),
        sa.Column("account_id", _evidence_key(32), nullable=False),
        sa.Column("hour_utc", sa.BigInteger(), nullable=False),
        sa.Column(
            "sections_json",
            sa.LargeBinary().with_variant(VARBINARY(16_383), "mysql"),
            nullable=False,
        ),
        sa.Column("updated_at", sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint("workspace_id", "owner_id", "account_id", "hour_utc"),
    )
    op.create_index(
        "ix_usage_request_hours_hour",
        "usage_request_hours",
        ["hour_utc", "workspace_id", "owner_id", "account_id"],
    )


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

    op.drop_index("ix_usage_request_hours_hour", table_name="usage_request_hours")
    op.drop_table("usage_request_hours")
    op.drop_index("ix_usage_request_rows_at", table_name="usage_request_rows")
    op.drop_index("ix_usage_request_rows_owner_account_at", table_name="usage_request_rows")
    op.drop_table("usage_request_rows")
