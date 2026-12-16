"""Add task_board_asks, task_board_ask_links, task_board_acceptance_offers, and organizer queue."""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from omnigent.db.db_models import _task_board_key
from omnigent.db.migrations.versions.a82c20261207_drop_legacy_session_todos_column import (
    flush_cockroachdb_schema_change,
    sqlite_ddl_savepoint,
)
from omnigent.db.migrations.versions.a97c20261213_add_scheduled_run_lead_notices import (
    preflight_deeper_downgrade,
)

revision: str = "a9ac20261215"
down_revision: str | Sequence[str] | None = "a99c20261214"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE_INDEXES: tuple[tuple[str, tuple[tuple[str, list[str], bool], ...]], ...] = (
    (
        "task_board_asks",
        (
            (
                "uq_task_board_asks_source_ext",
                ["workspace_id", "owner_id", "source_id", "external_ask_id"],
                True,
            ),
            (
                "uq_task_board_asks_origin_dedupe",
                ["workspace_id", "owner_id", "origin_dedupe_key"],
                True,
            ),
            (
                "ix_task_board_asks_project_updated",
                ["workspace_id", "owner_id", "project_key", "updated_at", "ask_id"],
                False,
            ),
            (
                "ix_task_board_asks_origin_session",
                ["workspace_id", "owner_id", "origin_session_id", "updated_at", "ask_id"],
                False,
            ),
        ),
    ),
    (
        "task_board_ask_links",
        (
            (
                "uq_task_board_ask_links_confirmed_item",
                ["workspace_id", "owner_id", "confirmed_item_key"],
                True,
            ),
            (
                "ix_task_board_ask_links_item",
                ["workspace_id", "owner_id", "source_id", "uid", "ask_id"],
                False,
            ),
            (
                "ix_task_board_ask_links_state",
                ["workspace_id", "owner_id", "ask_id", "link_state", "source_id", "uid"],
                False,
            ),
        ),
    ),
    (
        "task_board_acceptance_offers",
        (
            (
                "ix_task_board_offers_project_state",
                [
                    "workspace_id",
                    "owner_id",
                    "project_key",
                    "state",
                    "expires_at",
                    "source_id",
                    "offer_id",
                ],
                False,
            ),
            (
                "ix_task_board_offers_ask",
                ["workspace_id", "owner_id", "ask_id", "state", "source_id", "offer_id"],
                False,
            ),
            (
                "ix_task_board_offers_expiry",
                ["state", "expires_at", "workspace_id", "owner_id", "source_id", "offer_id"],
                False,
            ),
        ),
    ),
    (
        "task_board_organizer_queue",
        (
            (
                "ix_task_board_organizer_queue_due",
                ["next_due_at", "workspace_id", "owner_id", "project_key"],
                False,
            ),
        ),
    ),
)


def upgrade() -> None:
    """Create the four task-board progress digest tables and non-partial indexes."""
    offline = op.get_context().as_sql
    bind = op.get_bind()

    with sqlite_ddl_savepoint("a9ac_upgrade"):
        flush_cockroachdb_schema_change()
        existing_tables = set() if offline else set(sa.inspect(bind).get_table_names())

        if "task_board_asks" not in existing_tables:
            op.create_table(
                "task_board_asks",
                sa.Column("workspace_id", sa.BigInteger(), nullable=False, server_default="0"),
                sa.Column("owner_id", _task_board_key(128), nullable=False),
                sa.Column("ask_id", _task_board_key(128), nullable=False),
                sa.Column("source_id", _task_board_key(64), nullable=True),
                sa.Column("external_ask_id", _task_board_key(128), nullable=True),
                sa.Column("project_key", _task_board_key(72), nullable=False, server_default=""),
                sa.Column("source_kind", sa.String(16), nullable=False, server_default="native"),
                sa.Column("title", sa.String(500), nullable=False),
                sa.Column("quote", sa.Text(), nullable=True),
                sa.Column("origin_session_id", _task_board_key(128), nullable=True),
                sa.Column("origin_message_id", _task_board_key(128), nullable=True),
                sa.Column("origin_url", sa.String(500), nullable=True),
                sa.Column("origin_dedupe_key", _task_board_key(128), nullable=True),
                sa.Column("reopened_from_ask_id", _task_board_key(128), nullable=True),
                sa.Column("shelved_at", sa.Double(), nullable=True),
                sa.Column("closed_at", sa.Double(), nullable=True),
                sa.Column("evidence_rev", sa.BigInteger(), nullable=False, server_default="1"),
                sa.Column("summary_text", sa.String(600), nullable=True),
                sa.Column("summary_evidence_rev", sa.BigInteger(), nullable=True),
                sa.Column("summary_updated_at", sa.Double(), nullable=True),
                sa.Column("content_sha", sa.String(64), nullable=False, server_default=""),
                sa.Column("created_at", sa.Double(), nullable=False),
                sa.Column("updated_at", sa.Double(), nullable=False),
                sa.PrimaryKeyConstraint("workspace_id", "owner_id", "ask_id"),
            )
            flush_cockroachdb_schema_change()

        if "task_board_ask_links" not in existing_tables:
            op.create_table(
                "task_board_ask_links",
                sa.Column("workspace_id", sa.BigInteger(), nullable=False, server_default="0"),
                sa.Column("owner_id", _task_board_key(128), nullable=False),
                sa.Column("ask_id", _task_board_key(128), nullable=False),
                sa.Column("source_id", _task_board_key(64), nullable=False),
                sa.Column("uid", _task_board_key(255), nullable=False),
                sa.Column("link_state", sa.String(16), nullable=False),
                sa.Column("link_origin", sa.String(16), nullable=False),
                sa.Column("user_locked", sa.Boolean(), nullable=False, server_default=sa.false()),
                sa.Column("suggested_group_id", _task_board_key(128), nullable=True),
                sa.Column("confirmed_item_key", _task_board_key(320), nullable=True),
                sa.Column("confidence", sa.Double(), nullable=True),
                sa.Column("reason", sa.String(255), nullable=True),
                sa.Column("updated_at", sa.Double(), nullable=False),
                sa.PrimaryKeyConstraint("workspace_id", "owner_id", "ask_id", "source_id", "uid"),
            )
            flush_cockroachdb_schema_change()

        if "task_board_acceptance_offers" not in existing_tables:
            op.create_table(
                "task_board_acceptance_offers",
                sa.Column("workspace_id", sa.BigInteger(), nullable=False, server_default="0"),
                sa.Column("owner_id", _task_board_key(128), nullable=False),
                sa.Column("source_id", _task_board_key(64), nullable=False),
                sa.Column("offer_id", _task_board_key(128), nullable=False),
                sa.Column("ask_id", _task_board_key(128), nullable=True),
                sa.Column("uid", _task_board_key(255), nullable=True),
                sa.Column("project_key", _task_board_key(72), nullable=False, server_default=""),
                sa.Column("state", sa.String(24), nullable=False),
                sa.Column("offered_at", sa.Double(), nullable=False),
                sa.Column("expires_at", sa.Double(), nullable=True),
                sa.Column("decided_at", sa.Double(), nullable=True),
                sa.Column("delivery_summary", sa.String(500), nullable=True),
                sa.Column("delivery_ref", sa.String(255), nullable=True),
                sa.Column("feedback_text", sa.String(1000), nullable=True),
                sa.Column("followup_ask_id", _task_board_key(128), nullable=True),
                sa.Column("undo_until", sa.Double(), nullable=True),
                sa.Column("daily_notice_date", sa.String(10), nullable=True),
                sa.Column("responded_rev", sa.BigInteger(), nullable=False, server_default="0"),
                sa.PrimaryKeyConstraint("workspace_id", "owner_id", "source_id", "offer_id"),
            )
            flush_cockroachdb_schema_change()

        if "task_board_organizer_queue" not in existing_tables:
            op.create_table(
                "task_board_organizer_queue",
                sa.Column("workspace_id", sa.BigInteger(), nullable=False, server_default="0"),
                sa.Column("owner_id", _task_board_key(128), nullable=False),
                sa.Column("project_key", _task_board_key(72), nullable=False),
                sa.Column("dirty_rev", sa.BigInteger(), nullable=False, server_default="0"),
                sa.Column("processed_rev", sa.BigInteger(), nullable=False, server_default="0"),
                sa.Column("remaining_backlog", sa.Integer(), nullable=False, server_default="0"),
                sa.Column("last_run_at", sa.Double(), nullable=True),
                sa.Column("next_due_at", sa.Double(), nullable=True),
                sa.Column("lease_id", sa.String(64), nullable=True),
                sa.Column("lease_until", sa.Double(), nullable=True),
                sa.Column("last_error", sa.String(255), nullable=True),
                sa.Column("last_summary", sa.String(500), nullable=True),
                sa.Column("last_summary_rev", sa.BigInteger(), nullable=True),
                sa.Column("updated_at", sa.Double(), nullable=False),
                sa.PrimaryKeyConstraint("workspace_id", "owner_id", "project_key"),
            )
            flush_cockroachdb_schema_change()

        inspector = None if offline else sa.inspect(bind)
        for table_name, indexes in _TABLE_INDEXES:
            existing_indexes = (
                set()
                if inspector is None
                else {idx["name"] for idx in inspector.get_indexes(table_name)}
            )
            for index_name, columns, is_unique in indexes:
                if index_name not in existing_indexes:
                    op.create_index(index_name, table_name, columns, unique=is_unique)
                    flush_cockroachdb_schema_change()


def _preflight_discussion_downgrade(bind: sa.Connection) -> None:
    """Refuse deep downgrade before mutation if discussion tables still hold rows."""
    inspector = sa.inspect(bind)
    for table_name, col_name, message in (
        (
            "discussion_release_obligations",
            "session_id",
            "Discussion release obligations remain present; clear obligations "
            "before downgrading discussion tables.",
        ),
        (
            "discussion_held_inputs",
            "session_id",
            "Discussion held inputs remain present; clear held inputs "
            "before downgrading discussion tables.",
        ),
        (
            "discussions",
            "id",
            "Discussion records remain present; purge populated discussions "
            "before downgrading discussion tables.",
        ),
    ):
        if inspector.has_table(table_name):
            tbl = sa.table(table_name, sa.column(col_name))
            if bind.execute(sa.select(tbl.c[col_name]).limit(1)).first() is not None:
                raise RuntimeError(message)


def downgrade() -> None:
    """Drop all four task-board progress digest tables and indexes."""
    preflight_deeper_downgrade()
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

    offline = context.as_sql
    bind = op.get_bind()
    with sqlite_ddl_savepoint("a9ac_downgrade"):
        flush_cockroachdb_schema_change()
        inspector = None if offline else sa.inspect(bind)
        existing_tables = set() if inspector is None else set(inspector.get_table_names())
        for table_name, indexes in reversed(_TABLE_INDEXES):
            if not offline and table_name not in existing_tables:
                continue
            existing_indexes = (
                set()
                if inspector is None
                else {idx["name"] for idx in inspector.get_indexes(table_name)}
            )
            for index_name, _cols, _unique in reversed(indexes):
                if offline or index_name in existing_indexes:
                    op.drop_index(index_name, table_name=table_name)
                    flush_cockroachdb_schema_change()
            op.drop_table(table_name)
            flush_cockroachdb_schema_change()
