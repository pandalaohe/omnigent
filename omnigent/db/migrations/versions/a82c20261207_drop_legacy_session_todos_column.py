"""Drop the unused legacy ``omnigent_conversation_metadata.session_todos`` column.

Native Plan persistence moved into the reserved key inside ``session_state``;
the standalone ``session_todos`` column is no longer read or written.

Revision ID: a82c20261207
Revises: a81c20261204
Create Date: 2026-12-07 10:55:00.000000
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator, Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a82c20261207"
down_revision: str | None = "a81c20261204"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


@contextlib.contextmanager
def sqlite_ddl_savepoint(name: str) -> Iterator[None]:
    """Wrap online SQLite DDL in a savepoint so interrupted rebuilds roll back atomically."""
    migration_context = op.get_context()
    if migration_context.as_sql or migration_context.dialect.name != "sqlite":
        yield
        return
    op.execute(sa.text(f"SAVEPOINT {name}"))
    try:
        yield
    except BaseException:
        op.execute(sa.text(f"ROLLBACK TO SAVEPOINT {name}"))
        op.execute(sa.text(f"RELEASE SAVEPOINT {name}"))
        raise
    else:
        op.execute(sa.text(f"RELEASE SAVEPOINT {name}"))


def flush_cockroachdb_schema_change() -> None:
    """Publish pending CockroachDB schema changes before reversing them in the same chain."""
    migration_context = op.get_context()
    if migration_context.as_sql or migration_context.dialect.name != "cockroachdb":
        return
    bind = op.get_bind()
    bind.commit()
    bind.execute(sa.text("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE"))


def preflight_mysql_deep_downgrade() -> None:
    """Refuse MySQL downgrades across guarded revisions before any DDL runs."""
    migration_context = op.get_context()
    if migration_context.as_sql or migration_context.dialect.name != "mysql":
        return
    script = migration_context.script
    if (
        script is None
        or not {"destination_rev", "starting_heads"} <= migration_context.opts.keys()
    ):
        raise RuntimeError("cannot validate subscription downgrade target")
    steps = list(
        script.iterate_revisions(
            migration_context.opts["starting_heads"],
            migration_context.opts["destination_rev"],
            select_for_downgrade=True,
        )
    )
    connection = op.get_bind()
    # MySQL persists DDL before a later migration can refuse its downgrade.
    if any(step.revision == "a71c20261113" for step in steps):
        from omnigent.db.migrations.versions.a71c20261113_usage_renewal import (
            validated_downgrade_cards,
        )

        validated_downgrade_cards(connection)
    if any(step.revision == "a80c20261202" for step in steps):
        from omnigent.db.migrations.versions.a80c20261202_usage_speed_producer import (
            _OLD_PK,
            _TABLE,
        )

        if _TABLE in set(sa.inspect(connection).get_table_names()):
            old_columns = [sa.column(column) for column in _OLD_PK]
            collision = (
                sa.select(*old_columns)
                .select_from(sa.table(_TABLE, *old_columns))
                .group_by(*old_columns)
                .having(sa.func.count() > 1)
                .limit(1)
            )
            if connection.execute(collision).first() is not None:
                raise RuntimeError(
                    "Cannot downgrade usage_speed_points: multiple producers share a legacy key; "
                    "merge or remove those rows first"
                )


def _metadata_columns() -> set[str] | None:
    if op.get_context().as_sql:
        return None
    return {
        column["name"]
        for column in sa.inspect(op.get_bind()).get_columns("omnigent_conversation_metadata")
    }


def upgrade() -> None:
    """Remove the unused standalone ``session_todos`` metadata column."""
    flush_cockroachdb_schema_change()
    columns = _metadata_columns()
    if columns is None or "session_todos" in columns:
        with (
            sqlite_ddl_savepoint("sp_a82c20261207_drop_session_todos"),
            op.batch_alter_table("omnigent_conversation_metadata") as batch_op,
        ):
            batch_op.drop_column("session_todos")


def downgrade() -> None:
    """Restore the legacy ``session_todos`` metadata column."""
    preflight_mysql_deep_downgrade()
    columns = _metadata_columns()
    if columns is None or "session_todos" not in columns:
        op.add_column(
            "omnigent_conversation_metadata",
            sa.Column("session_todos", sa.LargeBinary(), nullable=True),
        )
    flush_cockroachdb_schema_change()
