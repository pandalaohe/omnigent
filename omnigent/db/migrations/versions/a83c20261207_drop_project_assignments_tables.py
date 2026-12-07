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

revision: str = "a83c20261207"
down_revision: str | None = "a82c20261207"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Drop retired assignment tables and legacy ``projects`` collaboration columns."""
    op.drop_index("ix_assignment_messages_assignment", table_name="assignment_messages")
    op.drop_table("assignment_messages")
    op.drop_index("ix_assignment_attempts_assignment", table_name="assignment_attempts")
    op.drop_table("assignment_attempts")
    op.drop_index("ix_assignments_host", table_name="assignments")
    op.drop_index("ix_assignments_due", table_name="assignments")
    op.drop_table("assignments")
    with op.batch_alter_table("projects") as batch_op:
        batch_op.drop_column("collaboration_revision")
        batch_op.drop_column("collaboration_enabled")


def downgrade() -> None:
    """Restore the retired assignment tables and ``projects`` collaboration columns."""
    with op.batch_alter_table("projects") as batch_op:
        batch_op.add_column(
            sa.Column(
                "collaboration_enabled",
                sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
            )
        )
        batch_op.add_column(
            sa.Column(
                "collaboration_revision",
                sa.Integer(),
                nullable=False,
                server_default="0",
            )
        )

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
        sa.Column("binding_name", sa.String(128), nullable=False, server_default="primary"),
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
    op.create_index(
        "ix_assignments_due",
        "assignments",
        ["workspace_id", "state", "next_check_at", "id"],
        unique=False,
    )
    op.create_index(
        "ix_assignments_host",
        "assignments",
        ["workspace_id", "resolved_host_id", "state", "id"],
        unique=False,
    )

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
    op.create_index(
        "ix_assignment_attempts_assignment",
        "assignment_attempts",
        ["workspace_id", "assignment_id", "id"],
        unique=False,
    )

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
    op.create_index(
        "ix_assignment_messages_assignment",
        "assignment_messages",
        ["workspace_id", "assignment_id", "created_at", "id"],
        unique=False,
    )
