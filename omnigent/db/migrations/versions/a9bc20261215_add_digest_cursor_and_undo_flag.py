"""Add ask_closed_by_offer to offers and item_cursor to organizer queue."""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from omnigent.db.migrations.versions.a9ac20261215_add_task_board_digest_tables import (
    _preflight_discussion_downgrade,
)
from omnigent.db.migrations.versions.a82c20261207_drop_legacy_session_todos_column import (
    flush_cockroachdb_schema_change,
    sqlite_ddl_savepoint,
)

revision: str = "a9bc20261215"
down_revision: str | Sequence[str] | None = "a9ac20261215"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _existing_columns(table_name: str) -> set[str] | None:
    if op.get_context().as_sql:
        return None
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if table_name not in set(inspector.get_table_names()):
        return set()
    return {col["name"] for col in inspector.get_columns(table_name)}


def upgrade() -> None:
    """Add ``ask_closed_by_offer`` and ``item_cursor`` columns."""
    with sqlite_ddl_savepoint("a9bc_upgrade"):
        flush_cockroachdb_schema_change()
        offer_cols = _existing_columns("task_board_acceptance_offers")
        if offer_cols is None or "ask_closed_by_offer" not in offer_cols:
            op.add_column(
                "task_board_acceptance_offers",
                sa.Column(
                    "ask_closed_by_offer",
                    sa.Boolean(),
                    nullable=False,
                    server_default=sa.false(),
                ),
            )
            flush_cockroachdb_schema_change()
        if offer_cols is None or "ask_prior_shelved_at" not in offer_cols:
            op.add_column(
                "task_board_acceptance_offers",
                sa.Column("ask_prior_shelved_at", sa.Double(), nullable=True),
            )
            flush_cockroachdb_schema_change()

        queue_cols = _existing_columns("task_board_organizer_queue")
        if queue_cols is None or "item_cursor" not in queue_cols:
            op.add_column(
                "task_board_organizer_queue",
                sa.Column("item_cursor", sa.Text(), nullable=True),
            )
            flush_cockroachdb_schema_change()


def preflight_deeper_downgrade() -> None:
    """Check inherited downgrade refusals before any later revision drops schema."""
    from omnigent.db.migrations.versions.a97c20261213_add_scheduled_run_lead_notices import (
        preflight_deeper_downgrade as _preflight_base,
    )

    _preflight_base()
    context = op.get_context()
    if (
        not context.as_sql
        and context.script is not None
        and {"destination_rev", "starting_heads"} <= context.opts.keys()
    ):
        steps = {
            step.revision
            for step in context.script.iterate_revisions(
                context.opts["starting_heads"],
                context.opts["destination_rev"],
                select_for_downgrade=True,
            )
        }
        if "a99c20261214" in steps:
            _preflight_discussion_downgrade(op.get_bind())


def downgrade() -> None:
    """Drop ``ask_closed_by_offer`` and ``item_cursor`` columns."""
    preflight_deeper_downgrade()

    with sqlite_ddl_savepoint("a9bc_downgrade"):
        flush_cockroachdb_schema_change()
        queue_cols = _existing_columns("task_board_organizer_queue")
        if queue_cols is None or "item_cursor" in queue_cols:
            with op.batch_alter_table("task_board_organizer_queue") as batch_op:
                batch_op.drop_column("item_cursor")
            flush_cockroachdb_schema_change()

        offer_cols = _existing_columns("task_board_acceptance_offers")
        if offer_cols is None or "ask_prior_shelved_at" in offer_cols:
            with op.batch_alter_table("task_board_acceptance_offers") as batch_op:
                batch_op.drop_column("ask_prior_shelved_at")
            flush_cockroachdb_schema_change()
        if offer_cols is None or "ask_closed_by_offer" in offer_cols:
            with op.batch_alter_table("task_board_acceptance_offers") as batch_op:
                batch_op.drop_column("ask_closed_by_offer")
            flush_cockroachdb_schema_change()
