"""Add per-project daily usage rollup tables.

Revision ID: a87p20261208
Revises: a86c20261208
Create Date: 2026-12-08 00:00:00.000000

Adds ``usage_project_days`` (one row per workspace, owner, project, UTC day,
and model) and its companion deduplication set ``usage_project_day_sessions``
so per-project cost, tokens by kind, model breakdown, and session counts are
maintained O(1) at usage write time without scanning conversations.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.mysql import VARCHAR

revision: str = "a87p20261208"
down_revision: str | None = "a86c20261208"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _key(length: int) -> sa.String:
    return sa.String(length).with_variant(
        VARCHAR(length, charset="utf8mb4", collation="utf8mb4_0900_bin"), "mysql"
    )


def upgrade() -> None:
    """Create ``usage_project_days`` and ``usage_project_day_sessions``."""
    op.create_table(
        "usage_project_days",
        sa.Column("workspace_id", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("owner_id", _key(128), nullable=False),
        sa.Column("project_id", _key(64), nullable=False),
        sa.Column("day_utc", _key(10), nullable=False),
        sa.Column("model", _key(128), nullable=False),
        sa.Column("input_tokens", sa.BigInteger(), nullable=False),
        sa.Column("cached_tokens", sa.BigInteger(), nullable=False),
        sa.Column("cache_write_tokens", sa.BigInteger(), nullable=False),
        sa.Column("output_tokens", sa.BigInteger(), nullable=False),
        sa.Column("total_tokens", sa.BigInteger(), nullable=False),
        sa.Column("cost_usd", sa.Double(), nullable=False),
        sa.Column("sessions", sa.Integer(), nullable=False),
        sa.Column("project_sessions", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("updated_at", sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint(
            "workspace_id",
            "owner_id",
            "project_id",
            "day_utc",
            "model",
        ),
    )
    op.create_index(
        "ix_usage_project_days_owner_day",
        "usage_project_days",
        ["workspace_id", "owner_id", "day_utc", "project_id", "model"],
        unique=False,
    )
    op.create_table(
        "usage_project_day_sessions",
        sa.Column("workspace_id", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("owner_id", _key(128), nullable=False),
        sa.Column("project_id", _key(64), nullable=False),
        sa.Column("day_utc", _key(10), nullable=False),
        sa.Column("bucket_kind", _key(16), nullable=False),
        sa.Column("model", _key(128), nullable=False),
        sa.Column("session_id", _key(64), nullable=False),
        sa.PrimaryKeyConstraint(
            "workspace_id",
            "owner_id",
            "project_id",
            "day_utc",
            "bucket_kind",
            "model",
            "session_id",
        ),
    )


def downgrade() -> None:
    """Preflight downstream downgrade refusals, then drop both rollup tables."""
    from omnigent.db.migrations.versions import (
        a86c20261208_join_task_attention_and_retirements as parent_join,
    )

    parent_join.downgrade()
    op.drop_table("usage_project_day_sessions")
    op.drop_index("ix_usage_project_days_owner_day", table_name="usage_project_days")
    op.drop_table("usage_project_days")
