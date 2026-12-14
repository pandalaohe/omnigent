"""Add session_search_index table and dialect-native full-text search indexes."""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from omnigent.db.migrations.versions.a82c20261207_drop_legacy_session_todos_column import (
    flush_cockroachdb_schema_change,
    sqlite_ddl_savepoint,
)
from omnigent.db.migrations.versions.a97c20261213_add_scheduled_run_lead_notices import (
    preflight_deeper_downgrade,
)
from omnigent.db.session_search_ddl import drop_session_search_fts, ensure_session_search_fts

revision: str = "a98c20261213"
down_revision: str | Sequence[str] | None = "a97c20261213"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "session_search_index"


def _uuid16_column(name: str, *, nullable: bool) -> sa.Column[bytes]:
    return sa.Column(
        name,
        sa.LargeBinary(16).with_variant(sa.BINARY(16), "mysql"),
        nullable=nullable,
    )


def upgrade() -> None:
    """Create ``session_search_index``, its B-tree indexes, and dialect FTS structures."""
    if op.get_context().as_sql:
        raise RuntimeError(
            "Offline SQL upgrade of a98c20261213 is unsupported; run online so dialect FTS "
            "structures can be inspected and created."
        )
    bind = op.get_bind()
    with sqlite_ddl_savepoint("a98_upgrade"):
        flush_cockroachdb_schema_change()
        existing_tables = set(sa.inspect(bind).get_table_names())
        if _TABLE not in existing_tables:
            op.create_table(
                _TABLE,
                sa.Column("workspace_id", sa.BigInteger(), nullable=False, server_default="0"),
                _uuid16_column("session_id", nullable=False),
                _uuid16_column("root_id", nullable=False),
                _uuid16_column("parent_id", nullable=True),
                sa.Column("kind", sa.SmallInteger(), nullable=False, server_default="1"),
                sa.Column("owner_id", sa.String(128), nullable=True),
                sa.Column("title", sa.String(768), nullable=False, server_default=""),
                _uuid16_column("project_id", nullable=True),
                sa.Column("project_name", sa.String(255), nullable=True),
                _uuid16_column("host_id", nullable=True),
                sa.Column("agent_name", sa.String(128), nullable=True),
                sa.Column("workspace_path", sa.String(2048), nullable=True),
                sa.Column("git_branch", sa.String(255), nullable=True),
                sa.Column("labels_text", sa.String(512), nullable=False, server_default=""),
                sa.Column("meta_text", sa.String(1024), nullable=False, server_default=""),
                sa.Column("created_at", sa.Integer(), nullable=False, server_default="0"),
                sa.Column("updated_at", sa.Integer(), nullable=False, server_default="0"),
                sa.Column("archived_at", sa.Integer(), nullable=True),
                sa.Column("storage_tier", sa.SmallInteger(), nullable=False, server_default="1"),
                sa.Column("archive_month", sa.String(7), nullable=True),
                sa.Column("packed_at", sa.Integer(), nullable=True),
                sa.Column("item_count", sa.Integer(), nullable=False, server_default="0"),
                sa.Column(
                    "latest_visible_position", sa.Integer(), nullable=False, server_default="-1"
                ),
                sa.Column("indexed_position", sa.Integer(), nullable=False, server_default="-1"),
                sa.Column("digest_version", sa.SmallInteger(), nullable=False, server_default="0"),
                sa.Column("digest_dirty", sa.Boolean(), nullable=False, server_default=sa.false()),
                sa.Column("digest_text", sa.Text(), nullable=False),
                sa.Column("title_tokens", sa.Text(), nullable=False),
                sa.Column("meta_tokens", sa.Text(), nullable=False),
                sa.Column("body_tokens", sa.Text(), nullable=False),
                sa.CheckConstraint("kind IN (1, 2)", name="ck_session_search_index_kind"),
                sa.CheckConstraint(
                    "storage_tier IN (1, 2)", name="ck_session_search_index_storage_tier"
                ),
                sa.PrimaryKeyConstraint("workspace_id", "session_id"),
            )
            flush_cockroachdb_schema_change()
        existing_indexes = {idx["name"] for idx in sa.inspect(bind).get_indexes(_TABLE)}
        if "ix_session_search_owner_updated" not in existing_indexes:
            op.create_index(
                "ix_session_search_owner_updated",
                _TABLE,
                ["workspace_id", "owner_id", "storage_tier", "updated_at", "session_id"],
            )
            flush_cockroachdb_schema_change()
        if "ix_session_search_dirty" not in existing_indexes:
            op.create_index(
                "ix_session_search_dirty",
                _TABLE,
                ["digest_dirty", "storage_tier", "updated_at", "workspace_id"],
                postgresql_where=sa.text("digest_dirty = true"),
                sqlite_where=sa.text("digest_dirty = 1"),
            )
            flush_cockroachdb_schema_change()
        if "ix_session_search_tier_month" not in existing_indexes:
            op.create_index(
                "ix_session_search_tier_month",
                _TABLE,
                ["workspace_id", "storage_tier", "archive_month", "session_id"],
            )
            flush_cockroachdb_schema_change()
        ensure_session_search_fts(bind, flush_crdb=flush_cockroachdb_schema_change)


def downgrade() -> None:
    """Drop FTS objects and ``session_search_index`` cleanly."""
    if op.get_context().as_sql:
        raise RuntimeError("Offline SQL downgrade of a98c20261213 is unsupported; run online.")
    preflight_deeper_downgrade()
    bind = op.get_bind()
    with sqlite_ddl_savepoint("a98_downgrade"):
        flush_cockroachdb_schema_change()
        if _TABLE not in set(sa.inspect(bind).get_table_names()):
            return
        drop_session_search_fts(bind, flush_crdb=flush_cockroachdb_schema_change)
        for idx_name in (
            "ix_session_search_tier_month",
            "ix_session_search_dirty",
            "ix_session_search_owner_updated",
        ):
            if idx_name in {idx["name"] for idx in sa.inspect(bind).get_indexes(_TABLE)}:
                op.drop_index(idx_name, table_name=_TABLE)
                flush_cockroachdb_schema_change()
        op.drop_table(_TABLE)
        flush_cockroachdb_schema_change()
