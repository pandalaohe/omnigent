"""Drop the retired project-assignment tables and legacy project collaboration columns.

Removes ``assignment_messages``, ``assignment_attempts``, ``assignments``, and
the unused ``projects.collaboration_enabled`` / ``projects.collaboration_revision``
columns while keeping Project Code Locations (``project_repositories`` and
``project_host_bindings``) intact.

Revision ID: a83c20261207
Revises: a82c20261207
Create Date: 2026-12-07 11:05:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from omnigent.db.db_models import Uuid16
from omnigent.db.migrations.versions.a82c20261207_drop_legacy_session_todos_column import (
    flush_cockroachdb_schema_change,
    preflight_mysql_deep_downgrade,
    sqlite_ddl_savepoint,
)

revision: str = "a83c20261207"
down_revision: str | None = "a82c20261207"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _index_names(
    inspector: sa.Inspector | None, table_name: str, existing_tables: set[str] | None
) -> set[str] | None:
    if inspector is None or existing_tables is None:
        return None
    if table_name not in existing_tables:
        return set()
    return {idx["name"] for idx in inspector.get_indexes(table_name) if idx.get("name")}


def upgrade() -> None:
    """Drop retired assignment tables and legacy ``projects`` collaboration columns."""
    flush_cockroachdb_schema_change()
    with sqlite_ddl_savepoint("sp_a83c20261207_upgrade"):
        inspector = None if op.get_context().as_sql else sa.inspect(op.get_bind())
        tables = None if inspector is None else set(inspector.get_table_names())
        for table_name in ("assignment_messages", "assignment_attempts", "assignments"):
            if tables is None or table_name in tables:
                op.drop_table(table_name)
        project_columns = (
            None if inspector is None else {c["name"] for c in inspector.get_columns("projects")}
        )
        cols_to_drop = [
            col
            for col in ("collaboration_revision", "collaboration_enabled")
            if project_columns is None or col in project_columns
        ]
        if cols_to_drop:
            with op.batch_alter_table("projects") as batch_op:
                for col in cols_to_drop:
                    batch_op.drop_column(col)


def downgrade() -> None:
    """Restore the retired assignment tables and ``projects`` collaboration columns."""
    preflight_mysql_deep_downgrade()
    with sqlite_ddl_savepoint("sp_a83c20261207_downgrade"):
        inspector = None if op.get_context().as_sql else sa.inspect(op.get_bind())
        tables = None if inspector is None else set(inspector.get_table_names())
        project_columns = (
            None if inspector is None else {c["name"] for c in inspector.get_columns("projects")}
        )
        add_enabled = project_columns is None or "collaboration_enabled" not in project_columns
        add_revision = project_columns is None or "collaboration_revision" not in project_columns
        if add_enabled or add_revision:
            with op.batch_alter_table("projects") as batch_op:
                if add_enabled:
                    batch_op.add_column(
                        sa.Column(
                            "collaboration_enabled",
                            sa.Boolean(),
                            nullable=False,
                            server_default=sa.false(),
                        )
                    )
                if add_revision:
                    batch_op.add_column(
                        sa.Column(
                            "collaboration_revision",
                            sa.Integer(),
                            nullable=False,
                            server_default="0",
                        )
                    )

        assignments_indexes = _index_names(inspector, "assignments", tables)
        if tables is None or "assignments" not in tables:
            op.create_table(
                "assignments",
                sa.Column("workspace_id", sa.BigInteger(), nullable=False, server_default="0"),
                sa.Column("id", Uuid16(), nullable=False),
                sa.Column("project_id", Uuid16(), nullable=False),
                sa.Column("source_session_id", Uuid16(), nullable=False),
                sa.Column("owner_user_id", sa.String(128), nullable=True),
                sa.Column("target_agent_id", Uuid16(), nullable=True),
                sa.Column("requested_host_id", Uuid16(), nullable=True),
                sa.Column("resolved_host_id", Uuid16(), nullable=True),
                sa.Column(
                    "binding_name", sa.String(128), nullable=False, server_default="primary"
                ),
                sa.Column("resolved_binding_id", Uuid16(), nullable=True),
                sa.Column("resolved_binding_revision", sa.Integer(), nullable=True),
                sa.Column("project_revision", sa.Integer(), nullable=False, server_default="0"),
                sa.Column("task", sa.LargeBinary(), nullable=False),
                sa.Column("metadata_json", sa.LargeBinary(), nullable=True),
                sa.Column("inputs_json", sa.LargeBinary(), nullable=False),
                sa.Column("model_override", sa.String(128), nullable=True),
                sa.Column("harness_override", sa.String(128), nullable=True),
                sa.Column("reasoning_effort", sa.String(32), nullable=True),
                sa.Column("explicit_null_fields", sa.Text(), nullable=True),
                sa.Column("start_deadline", sa.Integer(), nullable=True),
                sa.Column("idempotency_key", sa.String(128), nullable=False),
                sa.Column("request_digest", sa.String(128), nullable=False),
                sa.Column("state", sa.String(32), nullable=False, server_default="preparing"),
                sa.Column("wait_reason", sa.String(256), nullable=True),
                sa.Column("next_check_at", sa.Integer(), nullable=True),
                sa.Column("active_attempt_id", Uuid16(), nullable=True),
                sa.Column("outputs_json", sa.LargeBinary(), nullable=True),
                sa.Column("result_summary", sa.LargeBinary(), nullable=True),
                sa.Column("error_code", sa.String(64), nullable=True),
                sa.Column("cancel_requested_at", sa.Integer(), nullable=True),
                sa.Column("created_at", sa.Integer(), nullable=False),
                sa.Column("updated_at", sa.Integer(), nullable=True),
                sa.PrimaryKeyConstraint("workspace_id", "id"),
                sa.UniqueConstraint(
                    "workspace_id",
                    "source_session_id",
                    "idempotency_key",
                    name="uq_assignments_source_idempotency",
                ),
            )
        if assignments_indexes is None or "ix_assignments_due" not in assignments_indexes:
            op.create_index(
                "ix_assignments_due",
                "assignments",
                ["workspace_id", "state", "next_check_at", "id"],
                unique=False,
            )
        if assignments_indexes is None or "ix_assignments_host" not in assignments_indexes:
            op.create_index(
                "ix_assignments_host",
                "assignments",
                ["workspace_id", "resolved_host_id", "state", "id"],
                unique=False,
            )

        attempts_indexes = _index_names(inspector, "assignment_attempts", tables)
        if tables is None or "assignment_attempts" not in tables:
            op.create_table(
                "assignment_attempts",
                sa.Column("workspace_id", sa.BigInteger(), nullable=False, server_default="0"),
                sa.Column("id", Uuid16(), nullable=False),
                sa.Column("assignment_id", Uuid16(), nullable=False),
                sa.Column("number", sa.Integer(), nullable=False),
                sa.Column("host_id", Uuid16(), nullable=False),
                sa.Column("runner_id", sa.String(128), nullable=True),
                sa.Column("session_id", Uuid16(), nullable=True),
                sa.Column("state", sa.String(16), nullable=False, server_default="active"),
                sa.Column("lease_expires_at", sa.Integer(), nullable=True),
                sa.Column("event_dispatched_at", sa.Integer(), nullable=True),
                sa.Column("started_at", sa.Integer(), nullable=True),
                sa.Column("ended_at", sa.Integer(), nullable=True),
                sa.Column("error_code", sa.String(64), nullable=True),
                sa.Column("created_at", sa.Integer(), nullable=False),
                sa.Column("updated_at", sa.Integer(), nullable=True),
                sa.PrimaryKeyConstraint("workspace_id", "id"),
                sa.UniqueConstraint(
                    "workspace_id",
                    "assignment_id",
                    "number",
                    name="uq_assignment_attempts_number",
                ),
            )
        if attempts_indexes is None or "ix_assignment_attempts_assignment" not in attempts_indexes:
            op.create_index(
                "ix_assignment_attempts_assignment",
                "assignment_attempts",
                ["workspace_id", "assignment_id", "id"],
                unique=False,
            )

        messages_indexes = _index_names(inspector, "assignment_messages", tables)
        if tables is None or "assignment_messages" not in tables:
            op.create_table(
                "assignment_messages",
                sa.Column("workspace_id", sa.BigInteger(), nullable=False, server_default="0"),
                sa.Column("id", Uuid16(), nullable=False),
                sa.Column("assignment_id", Uuid16(), nullable=False),
                sa.Column("sender_session_id", Uuid16(), nullable=True),
                sa.Column("kind", sa.String(16), nullable=False),
                sa.Column("body", sa.LargeBinary(), nullable=False),
                sa.Column("idempotency_key", sa.String(128), nullable=True),
                sa.Column("created_at", sa.Integer(), nullable=False),
                sa.Column("updated_at", sa.Integer(), nullable=True),
                sa.PrimaryKeyConstraint("workspace_id", "id"),
                sa.UniqueConstraint(
                    "workspace_id",
                    "assignment_id",
                    "sender_session_id",
                    "idempotency_key",
                    name="uq_assignment_messages_idempotency",
                ),
            )
        if messages_indexes is None or "ix_assignment_messages_assignment" not in messages_indexes:
            op.create_index(
                "ix_assignment_messages_assignment",
                "assignment_messages",
                ["workspace_id", "assignment_id", "created_at", "id"],
                unique=False,
            )
    flush_cockroachdb_schema_change()
