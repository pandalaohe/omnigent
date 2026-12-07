"""Drop the never-activated child-retry chain tables and the startup admission store.

The automatic child-retry scheduler was never constructed in production, so
``subagent_retry_owners``, ``subagent_retry_chains``, ``subagent_retry_terminals``
and ``subagent_retry_finals`` were never written. ``subagent_retry_inputs`` and
``subagent_retry_controls`` stay: they hold the live input-admission receipts.

The per-host startup admission store is removed: ``session_startups`` and
``session_startup_budgets``. Host restart recovery does not use either table.

Downgrade recreates the dropped tables empty in their final shape; the startup
store recreated its budget rows on demand.
A MySQL or CockroachDB downgrade below ``a51c20261029`` is refused up front while
the retained tables hold receipts, because a51 would refuse only after DDL had committed.

Revision ID: a85c20261207
Revises: a84c20261207
Create Date: 2026-12-07 14:00:00.000000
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

revision: str = "a85c20261207"
down_revision: str | None = "a84c20261207"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

DROPPED_TABLES = (
    "subagent_retry_owners",
    "subagent_retry_chains",
    "subagent_retry_terminals",
    "subagent_retry_finals",
    "session_startups",
    "session_startup_budgets",
)
# a51c20261029 refuses to downgrade while these retained tables hold receipts.
_RETRY_JOURNAL_REVISION = "a51c20261029"
_RETAINED_RECEIPT_TABLES = ("subagent_retry_inputs", "subagent_retry_controls")


def _existing_tables() -> set[str] | None:
    if op.get_context().as_sql:
        return None
    return set(sa.inspect(op.get_bind()).get_table_names())


def upgrade() -> None:
    """Drop the retired tables; no foreign key references them."""
    flush_cockroachdb_schema_change()
    with sqlite_ddl_savepoint("sp_a85c20261207_upgrade"):
        tables = _existing_tables()
        for name in DROPPED_TABLES:
            if tables is None or name in tables:
                # Dropping a table drops its indexes on every supported backend.
                op.drop_table(name)


def _workspace() -> sa.Column:
    return sa.Column("workspace_id", sa.BigInteger(), primary_key=True, server_default="0")


def _creators(tables: set[str] | None, indexes: dict[str, set[str]]):
    """Create only what an interrupted downgrade left missing (MySQL DDL is not transactional)."""

    def table(name: str, *columns: sa.schema.SchemaItem) -> None:
        if tables is None or name not in tables:
            op.create_table(name, *columns)

    def index(name: str, table_name: str, columns: list[str]) -> None:
        if name not in indexes.get(table_name, set()):
            op.create_index(name, table_name, columns)

    return table, index


def _create_retry_tables(tables: set[str] | None, indexes: dict[str, set[str]]) -> None:
    _table, _index = _creators(tables, indexes)
    _table(
        "subagent_retry_owners",
        _workspace(),
        sa.Column("parent_id", Uuid16(), primary_key=True),
        sa.Column("runner_id", sa.String(64), nullable=False),
        sa.Column("epoch", sa.BigInteger(), nullable=False),
    )
    _table(
        "subagent_retry_chains",
        _workspace(),
        sa.Column("chain_id", Uuid16(), primary_key=True),
        sa.Column("child_id", Uuid16(), nullable=False),
        sa.Column("parent_id", Uuid16(), nullable=False),
        sa.Column("owner_runner_id", sa.String(64), nullable=False),
        sa.Column("inbox_epoch", sa.BigInteger(), nullable=False),
        sa.Column("root_turn_id", sa.String(256), nullable=False),
        sa.Column("expected_turn_id", sa.String(256), nullable=False),
        sa.Column("expected_input_generation", sa.BigInteger(), nullable=False),
        sa.Column("version", sa.BigInteger(), nullable=False),
        sa.Column("retry_limit", sa.Integer(), nullable=False),
        sa.Column("accepted_attempts", sa.Integer(), nullable=False),
        sa.Column("phase", sa.String(16), nullable=False),
        sa.Column("latest_error", sa.JSON(), nullable=True),
        sa.Column("latest_terminal", sa.JSON(), nullable=False),
        sa.Column("observed_failure_at", sa.Float(), nullable=False),
        sa.Column("due_at", sa.Float(), nullable=True),
        sa.Column("pending_input_id", sa.String(256), nullable=True),
        sa.Column("retry_closed", sa.Boolean(), nullable=False),
        sa.UniqueConstraint("workspace_id", "child_id", "root_turn_id"),
    )
    _index(
        "ix_retry_chains_parent_phase",
        "subagent_retry_chains",
        ["workspace_id", "parent_id", "phase"],
    )
    _table(
        "subagent_retry_terminals",
        _workspace(),
        sa.Column("child_id", Uuid16(), primary_key=True),
        sa.Column("turn_id", sa.String(256), primary_key=True),
        sa.Column("status", sa.String(16), primary_key=True),
        sa.Column("chain_id", Uuid16(), nullable=False),
        sa.Column("envelope", sa.JSON(), nullable=False),
    )
    _table(
        "subagent_retry_finals",
        _workspace(),
        sa.Column("chain_id", Uuid16(), primary_key=True),
        sa.Column("child_id", Uuid16(), nullable=False),
        sa.Column("parent_id", Uuid16(), nullable=False),
        sa.Column("result_id", Uuid16(), nullable=False),
        sa.Column("notice_id", Uuid16(), nullable=False),
        sa.Column("outcome", sa.JSON(), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("retry_limit", sa.Integer(), nullable=False),
        sa.Column("inbox_parent_id", Uuid16(), nullable=True),
        sa.Column("wake_receipt", sa.String(256), nullable=True),
        sa.Column("drain_receipt", sa.String(256), nullable=True),
        sa.UniqueConstraint("workspace_id", "result_id"),
        sa.UniqueConstraint("workspace_id", "notice_id"),
    )
    _index(
        "ix_retry_finals_parent_drain",
        "subagent_retry_finals",
        ["workspace_id", "parent_id", "drain_receipt"],
    )


def _create_startup_tables(tables: set[str] | None, indexes: dict[str, set[str]]) -> None:
    _table, _index = _creators(tables, indexes)
    _table(
        "session_startups",
        _workspace(),
        sa.Column("id", Uuid16(), primary_key=True),
        sa.Column("owner_user_id", sa.String(128), nullable=False),
        sa.Column("host_id", Uuid16(), nullable=False),
        sa.Column("session_id", Uuid16(), nullable=False),
        sa.Column("operation_key", sa.String(128), nullable=False),
        sa.Column("runtime_generation", sa.Integer(), nullable=False),
        sa.Column("input_id", Uuid16(), nullable=True),
        sa.Column("parent_startup_id", Uuid16(), nullable=True),
        sa.Column("family_id", Uuid16(), nullable=False),
        sa.Column("sequence", sa.BigInteger(), nullable=False),
        sa.Column("state", sa.String(32), nullable=False),
        sa.Column("admission_mode", sa.String(32), nullable=False, server_default="guarded"),
        sa.Column("policy_revision", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("reason", sa.String(128), nullable=True),
        sa.Column("attempt_id", Uuid16(), nullable=True),
        sa.Column("runtime_id", sa.String(128), nullable=True),
        sa.Column("proof_source", sa.String(64), nullable=True),
        sa.Column("vendor_session_id", sa.String(256), nullable=True),
        sa.Column("vendor_turn_id", sa.String(256), nullable=True),
        sa.Column("runtime_ready", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("tools_ready", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("input_accepted", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("work_started", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("occupied", sa.Boolean(), nullable=False),
        sa.Column("resident", sa.Boolean(), nullable=False),
        sa.Column("cancel_requested", sa.Boolean(), nullable=False),
        sa.Column("cold_claims", sa.JSON(), nullable=False, server_default=sa.text("('{}')")),
        sa.Column("host_generation", sa.String(128), nullable=True),
        sa.Column("preparation", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.BigInteger(), nullable=False),
        sa.Column("updated_at", sa.BigInteger(), nullable=False),
        sa.Column("admitted_at", sa.BigInteger(), nullable=True),
        sa.Column("first_dispatch_at", sa.BigInteger(), nullable=True),
        sa.Column("release_receipt", sa.JSON(), nullable=True),
        sa.UniqueConstraint("workspace_id", "owner_user_id", "operation_key"),
        sa.UniqueConstraint("workspace_id", "session_id", "runtime_generation"),
    )
    _index(
        "ix_session_startups_host_queue",
        "session_startups",
        ["workspace_id", "host_id", "state", "sequence"],
    )
    _index("ix_session_startups_resident", "session_startups", ["resident"])
    _table(
        "session_startup_budgets",
        sa.Column("scope", sa.String(80), primary_key=True),
        sa.Column("resident_limit", sa.Integer(), nullable=False),
        sa.Column("startup_limit", sa.Integer(), nullable=False, server_default="2"),
        sa.Column("admission_mode", sa.String(32), nullable=False, server_default="guarded"),
        sa.Column("policy_revision", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("next_sequence", sa.BigInteger(), nullable=False),
        sa.Column("last_family_id", Uuid16(), nullable=True),
        sa.Column("fenced", sa.Boolean(), nullable=False),
        sa.Column("work_revision", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("work_fence_epoch", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("recovery", sa.JSON(), nullable=True),
        sa.Column("current_generation", sa.String(128), nullable=True),
        sa.Column(
            "resident_inventory_unknown", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
    )


def _preflight_retry_journal_downgrade() -> None:
    """Refuse before any DDL when a deeper downgrade would end in a51's refusal.

    MySQL DDL and CockroachDB schema flushes commit part way, so a late refusal
    would leave earlier revisions' DDL committed under a stale revision stamp.
    """
    migration_context = op.get_context()
    if migration_context.as_sql or migration_context.dialect.name not in ("mysql", "cockroachdb"):
        return
    script = migration_context.script
    if (
        script is None
        or not {"destination_rev", "starting_heads"} <= migration_context.opts.keys()
    ):
        raise RuntimeError("cannot validate retry journal downgrade target")
    steps = script.iterate_revisions(
        migration_context.opts["starting_heads"],
        migration_context.opts["destination_rev"],
        select_for_downgrade=True,
    )
    if not any(step.revision == _RETRY_JOURNAL_REVISION for step in steps):
        return
    connection = op.get_bind()
    for name in _RETAINED_RECEIPT_TABLES:
        table = sa.table(name, sa.column("workspace_id"))
        if connection.execute(sa.select(table.c.workspace_id).limit(1)).first():
            raise RuntimeError("Retry journal contains receipts; retain its additive schema.")


def downgrade() -> None:
    """Recreate the retired tables empty in their final shape, resuming a partial run."""
    preflight_mysql_deep_downgrade()
    _preflight_retry_journal_downgrade()
    with sqlite_ddl_savepoint("sp_a85c20261207_downgrade"):
        tables = _existing_tables()
        indexes: dict[str, set[str]] = {}
        if tables is not None:
            inspector = sa.inspect(op.get_bind())
            indexes = {
                name: {index["name"] for index in inspector.get_indexes(name) if index.get("name")}
                for name in DROPPED_TABLES
                if name in tables
            }
        _create_retry_tables(tables, indexes)
        _create_startup_tables(tables, indexes)
