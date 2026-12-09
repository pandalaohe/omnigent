"""Join the task attention tables with the retired-store cleanup."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a86c20261208"
down_revision: tuple[str, str] = ("a83c20261206", "a85c20261207")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Retain both lineages after their migrations have run."""


def downgrade() -> None:
    """Run both lineages' refusals first so a refused downgrade keeps this stamp."""
    from omnigent.db.migrations.versions import (
        a85c20261207_retire_retry_chains_and_startup_store as retirement,
    )
    from omnigent.db.migrations.versions.a82c20261207_drop_legacy_session_todos_column import (
        preflight_mysql_deep_downgrade,
    )

    preflight_mysql_deep_downgrade()
    retirement._preflight_retry_journal_downgrade()
    context = op.get_context()
    if context.as_sql or context.script is None:
        return
    if not {"destination_rev", "starting_heads"} <= context.opts.keys():
        return
    steps = {
        step.revision
        for step in context.script.iterate_revisions(
            context.opts["starting_heads"],
            context.opts["destination_rev"],
            select_for_downgrade=True,
        )
    }
    if (
        "a82c20261206" in steps
        and op.get_bind()
        .execute(sa.text("SELECT 1 FROM inbox_items WHERE origin = 'system' LIMIT 1"))
        .first()
    ):
        raise RuntimeError("System Inbox notices must be cleared before downgrade")
