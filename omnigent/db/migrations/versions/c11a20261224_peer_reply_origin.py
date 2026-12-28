"""Keep the original peer message on deferred and delivered replies.

Revision ID: c11a20261224
Revises: c10a20261216
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from omnigent.db.db_models import Uuid16
from omnigent.db.migrations.versions.a9bc20261215_add_digest_cursor_and_undo_flag import (
    preflight_deeper_downgrade,
)
from omnigent.db.migrations.versions.a82c20261207_drop_legacy_session_todos_column import (
    flush_cockroachdb_schema_change,
    sqlite_ddl_savepoint,
)

revision: str = "c11a20261224"
down_revision: str | None = "c10a20261216"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "session_peer_messages"
_COLUMNS = ("in_reply_to", "accepted_at")


def _compatible(name: str, kind: sa.types.TypeEngine, bind: sa.Connection) -> bool:
    if name == "in_reply_to":
        if bind.dialect.name == "mysql":
            return isinstance(kind, sa.BINARY) and kind.length == 16
        return isinstance(kind, sa.LargeBinary) and kind.length in (None, 16)
    if not isinstance(kind, sa.INTEGER) or getattr(kind, "unsigned", False):
        return False
    if bind.dialect.name == "cockroachdb":
        # The dialect reflects both INT2 and INT8 as INTEGER.
        precision = bind.scalar(
            sa.text(
                "SELECT numeric_precision FROM information_schema.columns "
                "WHERE table_schema = current_schema() AND table_name = :table "
                "AND column_name = :column"
            ),
            {"table": _TABLE, "column": name},
        )
        return precision in (32, 64)
    return True


def _existing_columns() -> set[str] | None:
    """Validate both retained columns before issuing any potentially committed DDL."""
    if op.get_context().as_sql:
        return None
    bind = op.get_bind()
    existing = set()
    for column in sa.inspect(bind).get_columns(_TABLE):
        name = column["name"]
        if name not in _COLUMNS:
            continue
        if (
            not column["nullable"]
            or column["default"] is not None
            or column.get("computed") is not None
            or not _compatible(name, column["type"], bind)
        ):
            raise RuntimeError(f"Incompatible existing column {_TABLE}.{name}")
        existing.add(name)
    return existing


def _preflight_handbacks() -> None:
    """The parent checks its own rows only after this revision would have dropped columns."""
    context = op.get_context()
    if (
        context.as_sql
        or context.script is None
        or not {"destination_rev", "starting_heads"} <= context.opts.keys()
    ):
        return
    steps = context.script.iterate_revisions(
        context.opts["starting_heads"], context.opts["destination_rev"], select_for_downgrade=True
    )
    if not any(step.revision == down_revision for step in steps):
        return
    bind = op.get_bind()
    tables = set(sa.inspect(bind).get_table_names())
    for name in ("deliveries", "cases", "watches", "defaults"):
        table = f"check_handback_{name}"
        if table in tables and bind.scalar(
            sa.select(sa.literal(1)).select_from(sa.table(table)).limit(1)
        ):
            raise RuntimeError(
                "Project check handbacks contain data. Disable the feature to roll back behavior."
            )


def upgrade() -> None:
    """No legacy state or heuristic reply link proves final acceptance."""
    existing = _existing_columns()
    with sqlite_ddl_savepoint("peer_reply_origin_upgrade"):
        if existing is None or "in_reply_to" not in existing:
            op.add_column(_TABLE, sa.Column("in_reply_to", Uuid16(), nullable=True))
            flush_cockroachdb_schema_change()
        if existing is None or "accepted_at" not in existing:
            op.add_column(_TABLE, sa.Column("accepted_at", sa.Integer(), nullable=True))
            flush_cockroachdb_schema_change()


def downgrade() -> None:
    """Keep the historical forward links and all message bodies."""
    preflight_deeper_downgrade()
    _preflight_handbacks()
    existing = _existing_columns()
    drops = [name for name in reversed(_COLUMNS) if existing is None or name in existing]
    if op.get_context().dialect.name == "cockroachdb":
        for name in drops:
            with op.batch_alter_table(_TABLE) as batch:
                batch.drop_column(name)
            flush_cockroachdb_schema_change()
        return
    with (
        sqlite_ddl_savepoint("peer_reply_origin_downgrade"),
        op.batch_alter_table(_TABLE) as batch,
    ):
        for name in drops:
            batch.drop_column(name)
