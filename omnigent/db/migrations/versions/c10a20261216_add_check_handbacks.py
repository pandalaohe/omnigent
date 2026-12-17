"""Add a durable project check inbox and its handoff receipts.

Revision ID: c10a20261216
Revises: a9bc20261215
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

from omnigent.db.db_models import Uuid16
from omnigent.db.migrations.versions.a9bc20261215_add_digest_cursor_and_undo_flag import (
    preflight_deeper_downgrade,
)
from omnigent.db.migrations.versions.a82c20261207_drop_legacy_session_todos_column import (
    flush_cockroachdb_schema_change,
    sqlite_ddl_savepoint,
)

revision = "c10a20261216"
down_revision = "a9bc20261215"
branch_labels = None
depends_on = None


def _scope() -> list[sa.Column]:
    return [
        sa.Column("workspace_id", sa.BigInteger(), primary_key=True),
        sa.Column("project_id", Uuid16(), primary_key=True),
        sa.Column("owner_id", sa.String(128)),
    ]


def upgrade() -> None:
    with sqlite_ddl_savepoint("check_handback_upgrade"):
        _upgrade_tables()


def _upgrade_tables() -> None:
    offline = op.get_context().as_sql
    bind = op.get_bind()
    existing_tables = set() if offline else set(sa.inspect(bind).get_table_names())
    flush_cockroachdb_schema_change()
    if offline or "check_handback_cases" not in existing_tables:
        op.create_table(
            "check_handback_cases",
            sa.Column("id", Uuid16(), primary_key=True),
            sa.Column("source", sa.String(8), nullable=False),
            sa.Column("source_key", Uuid16(), nullable=False),
            sa.Column("logical_key", Uuid16(), nullable=False),
            sa.Column("original_session_id", Uuid16(), nullable=False),
            sa.Column("sequence", sa.BigInteger(), nullable=False),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("updated_at", sa.BigInteger(), nullable=False),
            sa.Column("observation", sa.JSON(), nullable=False),
            sa.Column("location", Uuid16(), nullable=False),
            sa.Column("status", sa.String(16), nullable=False),
            sa.Column("pending_settlement", sa.String(16)),
            sa.Column("arrangement", sa.JSON(none_as_null=True)),
            sa.Column("due_at", sa.BigInteger()),
            sa.Column("group_key", Uuid16()),
            sa.Column("allow_cold", sa.Boolean(), nullable=False),
            sa.Column("reason", sa.String(80)),
            sa.Column("target_session_id", Uuid16()),
            sa.Column("delivery_id", Uuid16()),
            *_scope(),
        )
        flush_cockroachdb_schema_change()
    if offline or "check_handback_defaults" not in existing_tables:
        op.create_table(
            "check_handback_defaults",
            sa.Column("source", sa.String(8), primary_key=True),
            sa.Column("arrangement", sa.JSON(), nullable=False),
            *_scope(),
        )
        flush_cockroachdb_schema_change()
    if offline or "check_handback_watches" not in existing_tables:
        op.create_table(
            "check_handback_watches",
            sa.Column("id", Uuid16(), primary_key=True),
            sa.Column("original_session_id", Uuid16(), nullable=False),
            sa.Column("url", sa.String(512), nullable=False),
            sa.Column("revision", sa.String(64)),
            sa.Column("next_poll", sa.BigInteger(), nullable=False),
            sa.Column("sequence", sa.BigInteger(), nullable=False),
            sa.Column("reason", sa.String(80)),
            *_scope(),
        )
        flush_cockroachdb_schema_change()
    if offline or "check_handback_deliveries" not in existing_tables:
        op.create_table(
            "check_handback_deliveries",
            sa.Column("id", Uuid16(), primary_key=True),
            sa.Column("members", sa.JSON(), nullable=False),
            sa.Column("snapshot", sa.JSON(none_as_null=True)),
            sa.Column("lease", Uuid16(), nullable=False),
            sa.Column("lease_until", sa.BigInteger(), nullable=False),
            sa.Column("state", sa.String(16), nullable=False),
            sa.Column("admitted", sa.Boolean(), nullable=False),
            *_scope(),
        )
        flush_cockroachdb_schema_change()
    inspector = None if offline else sa.inspect(bind)
    index_cache: dict[str, set[str]] = {}
    for table, suffix, columns in (
        ("cases", "case_list", ["workspace_id", "project_id", "updated_at", "id"]),
        ("cases", "case_logical", ["workspace_id", "project_id", "logical_key", "sequence"]),
        ("cases", "case_due", ["status", "due_at", "workspace_id", "project_id", "id"]),
        ("cases", "case_group", ["workspace_id", "project_id", "group_key", "status", "id"]),
        ("cases", "case_source", ["workspace_id", "project_id", "source_key", "status"]),
        ("watches", "watch_due", ["next_poll", "workspace_id", "project_id", "id"]),
        (
            "deliveries",
            "delivery_due",
            ["state", "lease_until", "workspace_id", "project_id", "id"],
        ),
    ):
        table_name = f"check_handback_{table}"
        index_name = f"ix_check_{suffix}"
        if inspector is not None and table_name not in index_cache:
            index_cache[table_name] = {
                idx["name"] for idx in inspector.get_indexes(table_name) if idx.get("name")
            }
        if offline or index_name not in index_cache[table_name]:
            op.create_index(index_name, table_name, columns)
            flush_cockroachdb_schema_change()


def downgrade() -> None:
    preflight_deeper_downgrade()
    tables = (
        "check_handback_deliveries",
        "check_handback_cases",
        "check_handback_watches",
        "check_handback_defaults",
    )
    offline = op.get_context().as_sql
    bind = op.get_bind()
    existing_tables = set() if offline else set(sa.inspect(bind).get_table_names())
    if not offline:
        for table in tables:
            if table in existing_tables and bind.scalar(
                sa.select(sa.literal(1)).select_from(sa.table(table)).limit(1)
            ):
                raise RuntimeError(
                    "Project check handbacks contain data. "
                    "Disable the feature to roll back behavior."
                )
    with sqlite_ddl_savepoint("check_handback_downgrade"):
        flush_cockroachdb_schema_change()
        for table in tables:
            if offline or table in existing_tables:
                op.drop_table(table)
                flush_cockroachdb_schema_change()
