"""Add the edge-maintained task-board session liveness projection."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from omnigent.db.enum_codecs import encode_session_live_status
from omnigent.db.migrations.versions.a82c20261207_drop_legacy_session_todos_column import (
    flush_cockroachdb_schema_change,
)
from omnigent.db.migrations.versions.a92s20261209_add_task_board_project_counts import (
    preflight_deeper_downgrade,
)

revision: str = "a93c20261209"
down_revision: str | Sequence[str] | None = "a92s20261209"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "omnigent_conversation_metadata"
_INDEX = "ix_session_liveness_owner_state_idle"
_ACTIVITY_INDEX = "ix_session_liveness_owner_state_activity"
_SEED_INDEX = "ix_session_liveness_seeded"
_EXPIRY_INDEX = "ix_session_liveness_pending_expiry"
_WAKE_INDEX = "ix_scheduled_tasks_session_wakes"


def upgrade() -> None:
    op.add_column(_TABLE, sa.Column("liveness_state", sa.String(16)))
    op.add_column(_TABLE, sa.Column("idle_since", sa.Double()))
    op.add_column(_TABLE, sa.Column("next_wake_at", sa.Double()))
    op.add_column(_TABLE, sa.Column("child_idle_until", sa.Double()))
    op.add_column(_TABLE, sa.Column("child_next_wake_at", sa.Double()))
    op.add_column(_TABLE, sa.Column("liveness_owner_id", sa.String(128)))
    op.add_column(
        _TABLE,
        sa.Column("liveness_root_id", sa.LargeBinary(16).with_variant(sa.BINARY(16), "mysql")),
    )
    op.add_column(
        _TABLE,
        sa.Column("liveness_archived", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column(_TABLE, sa.Column("liveness_last_activity", sa.BigInteger()))
    op.add_column(_TABLE, sa.Column("liveness_own_prompt", sa.String(16)))
    op.add_column(_TABLE, sa.Column("liveness_shell_count", sa.Integer()))
    op.add_column(_TABLE, sa.Column("liveness_pending_runner", sa.String(64)))
    op.add_column(_TABLE, sa.Column("liveness_pending_connection", sa.Double()))
    op.add_column(_TABLE, sa.Column("liveness_pending_reported_at", sa.BigInteger()))
    op.add_column(_TABLE, sa.Column("liveness_pending_busy", sa.Boolean()))
    op.add_column(_TABLE, sa.Column("liveness_pending_wake_at", sa.Double()))
    op.add_column(
        _TABLE,
        sa.Column(
            "liveness_pending_active", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
    )
    op.add_column(
        _TABLE,
        sa.Column("liveness_seeded", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    flush_cockroachdb_schema_change()
    op.create_index(
        _WAKE_INDEX, "scheduled_tasks", ["workspace_id", "session_id", "state", "next_run_at"]
    )
    op.create_index(
        _INDEX,
        _TABLE,
        [
            "workspace_id",
            "liveness_owner_id",
            "liveness_archived",
            "liveness_state",
            "idle_since",
            "id",
        ],
    )
    op.create_index(
        _ACTIVITY_INDEX,
        _TABLE,
        [
            "workspace_id",
            "liveness_owner_id",
            "liveness_archived",
            "liveness_state",
            "liveness_last_activity",
            "id",
        ],
    )
    op.create_index(_SEED_INDEX, _TABLE, ["liveness_seeded", "workspace_id", "id"])
    op.create_index(
        _EXPIRY_INDEX,
        _TABLE,
        ["liveness_pending_active", "runner_last_seen", "workspace_id", "id"],
    )
    flush_cockroachdb_schema_change()
    connection = op.get_bind()
    if op.get_context().as_sql or not sa.inspect(connection).has_table("conversations"):
        # In split deployments the session plane owns the conversation rows.
        # Its first edge seeds the projection for a session.
        return
    if connection.execute(sa.text(f"SELECT 1 FROM {_TABLE} LIMIT 1")).first() is None:
        return
    connection.execute(
        sa.text(f"""
        UPDATE {_TABLE}
        SET liveness_root_id = (
                SELECT c.root_conversation_id FROM conversations c
                WHERE c.workspace_id = {_TABLE}.workspace_id AND c.id = {_TABLE}.id
            ),
            liveness_archived = COALESCE((
                SELECT c.archived FROM conversations c
                WHERE c.workspace_id = {_TABLE}.workspace_id AND c.id = {_TABLE}.id
            ), FALSE),
            liveness_last_activity = (
                SELECT c.updated_at FROM conversations c
                WHERE c.workspace_id = {_TABLE}.workspace_id AND c.id = {_TABLE}.id
            ),
            next_wake_at = (
                SELECT MIN(s.next_run_at) FROM scheduled_tasks s
                WHERE s.workspace_id = {_TABLE}.workspace_id AND s.session_id = {_TABLE}.id
                  AND s.state = 1
            )
        WHERE EXISTS (
            SELECT 1 FROM conversations c
            WHERE c.workspace_id = {_TABLE}.workspace_id
              AND c.id = {_TABLE}.id AND c.agent_id IS NOT NULL
        )
        """)
    )
    connection.execute(
        sa.text(f"""
        UPDATE {_TABLE}
        SET liveness_owner_id = COALESCE((
                SELECT MIN(g.user_id) FROM session_permissions g
                WHERE g.workspace_id = {_TABLE}.workspace_id
                  AND g.conversation_id = {_TABLE}.liveness_root_id AND g.level = 4
            ), 'local'),
            liveness_state = CASE
                WHEN liveness_archived THEN 'archived'
                WHEN live_status IN (:running, :waiting) THEN 'running'
                WHEN live_status = :failed THEN 'failed'
                WHEN background_work_running THEN 'background'
                ELSE 'idle'
            END,
            idle_since = CASE
                WHEN liveness_archived OR live_status IN (:running, :waiting, :failed)
                  OR background_work_running THEN NULL
                ELSE liveness_last_activity
            END
        WHERE liveness_root_id IS NOT NULL
        """),
        {
            "running": encode_session_live_status("running"),
            "waiting": encode_session_live_status("waiting"),
            "failed": encode_session_live_status("failed"),
        },
    )


def downgrade() -> None:
    preflight_deeper_downgrade()
    op.drop_index(_WAKE_INDEX, table_name="scheduled_tasks")
    op.drop_index(_INDEX, table_name=_TABLE)
    op.drop_index(_ACTIVITY_INDEX, table_name=_TABLE)
    op.drop_index(_SEED_INDEX, table_name=_TABLE)
    op.drop_index(_EXPIRY_INDEX, table_name=_TABLE)
    flush_cockroachdb_schema_change()
    columns = (
        "liveness_last_activity",
        "liveness_seeded",
        "liveness_pending_active",
        "liveness_pending_wake_at",
        "liveness_pending_busy",
        "liveness_pending_reported_at",
        "liveness_pending_runner",
        "liveness_pending_connection",
        "liveness_shell_count",
        "liveness_own_prompt",
        "liveness_archived",
        "liveness_root_id",
        "liveness_owner_id",
        "child_next_wake_at",
        "child_idle_until",
        "next_wake_at",
        "idle_since",
        "liveness_state",
    )
    if op.get_context().dialect.name == "cockroachdb":
        for column in columns:
            with op.batch_alter_table(_TABLE) as batch_op:
                batch_op.drop_column(column)
            flush_cockroachdb_schema_change()
    else:
        with op.batch_alter_table(_TABLE) as batch_op:
            for column in columns:
                batch_op.drop_column(column)
