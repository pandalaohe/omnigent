"""Add the durable queue for scheduled run lead notices."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from omnigent.db.db_models import Uuid16

revision: str = "a97c20261213"
down_revision: str | None = "a96c20261212"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "scheduled_run_lead_notices"
_INDEX = "ix_scheduled_run_lead_notices_due"


def upgrade() -> None:
    offline = op.get_context().as_sql
    if offline or not sa.inspect(op.get_bind()).has_table(_TABLE):
        op.create_table(
            _TABLE,
            sa.Column("workspace_id", sa.BigInteger(), nullable=False),
            sa.Column("run_id", Uuid16(), nullable=False),
            sa.Column("scheduled_task_id", Uuid16(), nullable=False),
            sa.Column("conversation_id", Uuid16(), nullable=False),
            sa.Column("task_name", sa.String(256), nullable=False),
            sa.Column("task_owner", sa.String(128), nullable=True),
            sa.Column("status", sa.SmallInteger(), nullable=False),
            sa.Column("error_code", sa.String(64), nullable=True),
            sa.Column("queued_at", sa.BigInteger(), nullable=False),
            sa.Column("attempt_after", sa.BigInteger(), nullable=False),
            sa.PrimaryKeyConstraint("workspace_id", "run_id"),
        )
    if offline or _INDEX not in {
        index["name"] for index in sa.inspect(op.get_bind()).get_indexes(_TABLE)
    }:
        op.create_index(_INDEX, _TABLE, ["attempt_after", "workspace_id", "run_id"])


def _check_pending_notices() -> None:
    if op.get_context().as_sql:
        raise RuntimeError("Use an online downgrade to check for pending scheduled run notices.")
    connection = op.get_bind()
    if not sa.inspect(connection).has_table(_TABLE):
        return
    notices = sa.table(_TABLE, sa.column("run_id"))
    if connection.execute(sa.select(notices.c.run_id).limit(1)).first() is not None:
        raise RuntimeError("Scheduled run notices are pending; retain the queue until it drains.")


def preflight_deeper_downgrade() -> None:
    """Check this revision's and inherited refusals before any later revision drops schema."""
    from omnigent.db.migrations.versions import a96c20261212_join_batch70_heads as previous_head

    previous_head.downgrade()
    context = op.get_context()
    if context.script is None or not {"destination_rev", "starting_heads"} <= context.opts.keys():
        return
    steps = {
        step.revision
        for step in context.script.iterate_revisions(
            context.opts["starting_heads"],
            context.opts["destination_rev"],
            select_for_downgrade=True,
        )
    }
    if revision in steps:
        _check_pending_notices()


def downgrade() -> None:
    _check_pending_notices()
    if not sa.inspect(op.get_bind()).has_table(_TABLE):
        return

    from omnigent.db.migrations.versions import a96c20261212_join_batch70_heads as previous_head

    previous_head.downgrade()
    op.drop_table(_TABLE)
