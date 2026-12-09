"""Add per-project task counters and per-day session running time.

Revision ID: a92s20261209
Revises: a91f20261209
Create Date: 2026-12-09 00:00:00.000000

Adds ``task_board_project_counts`` (open / done / cancelled totals, first opened
hour and last done time per owner and project key, kept by the task write) and
``usage_project_days.active_seconds`` (session running time added at turn end).
Counters are backfilled from the visible, non-gone items; running time starts
at zero for past days.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op

from omnigent.db.migrations.versions.a82c20261207_drop_legacy_session_todos_column import (
    flush_cockroachdb_schema_change,
)
from omnigent.server.task_board.models import OPEN_PROGRESS

revision: str = "a92s20261209"
down_revision: str | Sequence[str] | None = "a91f20261209"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_BATCH_SIZE = 500


def _key(length: int) -> sa.String:
    return sa.String(length).with_variant(sa.String(length, collation="utf8mb4_0900_bin"), "mysql")


def _decode_json(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, str) and value:
        loaded = json.loads(value)
        if isinstance(loaded, dict):
            return loaded
    return {}


def _backfill_project_counts(conn: sa.Connection) -> None:
    """Recount visible, non-gone items per project; first hour from the close-hour counters."""
    meta = sa.MetaData()
    sources = sa.Table(
        "task_board_sources",
        meta,
        sa.Column("workspace_id", sa.BigInteger),
        sa.Column("owner_id", _key(128)),
        sa.Column("source_id", _key(64)),
        sa.Column("snapshot_state", sa.JSON),
    )
    items = sa.Table(
        "task_board_items",
        meta,
        sa.Column("workspace_id", sa.BigInteger),
        sa.Column("owner_id", _key(128)),
        sa.Column("source_id", _key(64)),
        sa.Column("project_key", _key(72)),
        sa.Column("progress", sa.String(16)),
        sa.Column("closed_key", sa.Double),
        sa.Column("gone_at", sa.Double),
    )
    close_hours = sa.Table(
        "task_board_close_hours",
        meta,
        sa.Column("workspace_id", sa.BigInteger),
        sa.Column("owner_id", _key(128)),
        sa.Column("project_key", _key(72)),
        sa.Column("hour_utc", sa.BigInteger),
        sa.Column("opened_n", sa.Integer),
    )
    project_counts = sa.Table(
        "task_board_project_counts",
        meta,
        sa.Column("workspace_id", sa.BigInteger),
        sa.Column("owner_id", _key(128)),
        sa.Column("project_key", _key(72)),
        sa.Column("open_n", sa.Integer),
        sa.Column("done_n", sa.Integer),
        sa.Column("cancelled_n", sa.Integer),
        sa.Column("first_at", sa.BigInteger),
        sa.Column("last_done_at", sa.Double),
    )

    hidden: set[tuple[int, str, str]] = set()
    for row in conn.execute(
        sa.select(
            sources.c.workspace_id,
            sources.c.owner_id,
            sources.c.source_id,
            sources.c.snapshot_state,
        )
    ):
        state = _decode_json(row.snapshot_state)
        phase = state.get("phase")
        if bool(state.get("shadow")) or (phase and phase != "published"):
            hidden.add((int(row.workspace_id), str(row.owner_id), str(row.source_id)))

    totals: dict[tuple[int, str, str], dict[str, Any]] = {}
    for row in conn.execute(
        sa.select(
            items.c.workspace_id,
            items.c.owner_id,
            items.c.source_id,
            items.c.project_key,
            items.c.progress,
            sa.func.count(),
            sa.func.max(items.c.closed_key),
        )
        .where(items.c.gone_at.is_(None))
        .group_by(
            items.c.workspace_id,
            items.c.owner_id,
            items.c.source_id,
            items.c.project_key,
            items.c.progress,
        )
    ):
        ws, owner, src = int(row[0]), str(row[1]), str(row[2])
        if (ws, owner, src) in hidden:
            continue
        project_key = str(row[3] or "")
        progress = str(row[4])
        count = int(row[5] or 0)
        entry = totals.setdefault(
            (ws, owner, project_key),
            {"open_n": 0, "done_n": 0, "cancelled_n": 0, "first_at": None, "last_done_at": None},
        )
        if progress in OPEN_PROGRESS:
            entry["open_n"] += count
        elif progress == "completed":
            entry["done_n"] += count
            if row[6] is not None:
                done_at = float(row[6])
                if entry["last_done_at"] is None or done_at > entry["last_done_at"]:
                    entry["last_done_at"] = done_at
        else:
            entry["cancelled_n"] += count

    for row in conn.execute(
        sa.select(
            close_hours.c.workspace_id,
            close_hours.c.owner_id,
            close_hours.c.project_key,
            sa.func.min(close_hours.c.hour_utc),
        )
        .where(close_hours.c.opened_n > 0)
        .group_by(close_hours.c.workspace_id, close_hours.c.owner_id, close_hours.c.project_key)
    ):
        entry = totals.get((int(row[0]), str(row[1]), str(row[2])))
        if entry is not None and row[3] is not None:
            entry["first_at"] = int(row[3])

    # A retried upgrade (schema committed, backfill interrupted) starts the recount over.
    conn.execute(sa.delete(project_counts))
    rows = [
        {"workspace_id": ws, "owner_id": owner, "project_key": project_key, **values}
        for (ws, owner, project_key), values in totals.items()
        if values["open_n"] or values["done_n"] or values["cancelled_n"]
    ]
    for offset in range(0, len(rows), _BATCH_SIZE):
        conn.execute(sa.insert(project_counts), rows[offset : offset + _BATCH_SIZE])


def upgrade() -> None:
    """Create the project counter table, add running time, then backfill counters.

    MySQL DDL commits on its own, so a retry after an interrupted backfill finds the schema
    already there and only redoes the backfill.
    """
    inspector = sa.inspect(op.get_bind()) if not op.get_context().as_sql else None
    if inspector is None or not inspector.has_table("task_board_project_counts"):
        _create_project_counts()
    if inspector is None or "active_seconds" not in {
        column["name"] for column in inspector.get_columns("usage_project_days")
    }:
        with op.batch_alter_table("usage_project_days") as batch_op:
            batch_op.add_column(
                sa.Column("active_seconds", sa.BigInteger(), nullable=False, server_default="0")
            )
    flush_cockroachdb_schema_change()

    if not op.get_context().as_sql:
        _backfill_project_counts(op.get_bind())


def _create_project_counts() -> None:
    op.create_table(
        "task_board_project_counts",
        sa.Column("workspace_id", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("owner_id", _key(128), nullable=False),
        sa.Column("project_key", _key(72), nullable=False),
        sa.Column("open_n", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("done_n", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("cancelled_n", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("first_at", sa.BigInteger(), nullable=True),
        sa.Column("last_done_at", sa.Double(), nullable=True),
        sa.PrimaryKeyConstraint("workspace_id", "owner_id", "project_key"),
    )


def _preflight_lossless_downgrade(conn: sa.Connection) -> None:
    """Refuse to drop recorded running time; the project counters can be rebuilt, it cannot."""
    if conn.execute(
        sa.text("SELECT 1 FROM usage_project_days WHERE active_seconds > 0 LIMIT 1")
    ).first():
        raise RuntimeError(
            "usage_project_days holds recorded session running time; downgrading past "
            "a92s20261209 would drop it. Clear active_seconds first to accept the loss."
        )


def preflight_deeper_downgrade() -> None:
    """Check this revision's and the inherited refusals before any revision changes the schema.

    A later revision's downgrade calls this first, so a walk below a92s20261209 refuses
    before any of the later revisions drop their schema.
    """
    from omnigent.db.migrations.versions.a91f20261209_add_task_board_follows import (
        preflight_deeper_downgrade as preflight_follows_downgrade,
    )

    preflight_follows_downgrade()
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
    if revision not in steps:
        return
    if context.as_sql:
        raise RuntimeError(
            "Offline SQL downgrade of a92s20261209 is unsupported; run online so the "
            "running-time preflight can execute."
        )
    if "active_seconds" in {
        column["name"] for column in sa.inspect(op.get_bind()).get_columns("usage_project_days")
    }:
        _preflight_lossless_downgrade(op.get_bind())


def downgrade() -> None:
    """Preflight downstream downgrade refusals, then drop the column and table."""
    from omnigent.db.migrations.versions import (
        a86c20261208_join_task_attention_and_retirements as parent_join,
    )
    from omnigent.db.migrations.versions import (
        a90c20261209_add_task_board_history_search as history_search,
    )

    parent_join.downgrade()
    context = op.get_context()
    if context.as_sql:
        raise RuntimeError(
            "Offline SQL downgrade of a92s20261209 is unsupported; run online so the "
            "running-time preflight can execute."
        )
    # A retried downgrade may find the column already dropped (MySQL DDL commits on its own).
    inspector = sa.inspect(op.get_bind())
    has_active_seconds = "active_seconds" in {
        column["name"] for column in inspector.get_columns("usage_project_days")
    }
    if has_active_seconds:
        _preflight_lossless_downgrade(op.get_bind())
    if context.script is not None and {"destination_rev", "starting_heads"} <= context.opts.keys():
        steps = {
            step.revision
            for step in context.script.iterate_revisions(
                context.opts["starting_heads"],
                context.opts["destination_rev"],
                select_for_downgrade=True,
            )
        }
        if "a90c20261209" in steps:
            history_search._preflight_deeper_downgrade()
            history_search._preflight_lossless_downgrade(op.get_bind())
    if has_active_seconds:
        with op.batch_alter_table("usage_project_days") as batch_op:
            batch_op.drop_column("active_seconds")
    if inspector.has_table("task_board_project_counts"):
        op.drop_table("task_board_project_counts")
    flush_cockroachdb_schema_change()
