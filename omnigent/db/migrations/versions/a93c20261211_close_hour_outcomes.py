"""Split the hourly close counters by outcome.

Revision ID: a93c20261211
Revises: a86c20261208
Create Date: 2026-12-11 00:00:00.000000

Adds ``done_n`` and ``failed_n`` to ``task_board_close_hours`` so the History
summary can show done / failed / cancelled per day without reading tasks, and
backfills them from the visible, non-gone items. Cancelled closes stay derivable
as ``closed_n - done_n - failed_n``.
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

revision: str = "a93c20261211"
down_revision: str | Sequence[str] | None = "a86c20261208"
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


def _backfill_outcomes(conn: sa.Connection) -> None:
    """Recount done / failed closes per project hour from the visible, non-gone items."""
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

    hour_index = sa.func.floor(items.c.closed_key / 3600.0)
    totals: dict[tuple[int, str, str, int], list[int]] = {}
    for row in conn.execute(
        sa.select(
            items.c.workspace_id,
            items.c.owner_id,
            items.c.source_id,
            items.c.project_key,
            hour_index,
            items.c.progress,
            sa.func.count(),
        )
        .where(items.c.gone_at.is_(None), items.c.closed_key.is_not(None))
        .group_by(
            items.c.workspace_id,
            items.c.owner_id,
            items.c.source_id,
            items.c.project_key,
            hour_index,
            items.c.progress,
        )
    ):
        ws, owner, source_id = int(row[0]), str(row[1]), str(row[2])
        if (ws, owner, source_id) in hidden:
            continue
        progress = str(row[5])
        if progress in OPEN_PROGRESS or progress not in {"completed", "failed"}:
            continue
        key = (ws, owner, str(row[3] or ""), int(row[4]) * 3600)
        bucket = totals.setdefault(key, [0, 0])
        bucket[0 if progress == "completed" else 1] += int(row[6] or 0)

    # A retried upgrade (schema committed, backfill interrupted) rewrites absolute values.
    statement = sa.text(
        "UPDATE task_board_close_hours SET done_n = :done_n, failed_n = :failed_n "
        "WHERE workspace_id = :workspace_id AND owner_id = :owner_id "
        "AND project_key = :project_key AND hour_utc = :hour_utc"
    )
    rows = [
        {
            "workspace_id": ws,
            "owner_id": owner,
            "project_key": project_key,
            "hour_utc": hour_utc,
            "done_n": counts[0],
            "failed_n": counts[1],
        }
        for (ws, owner, project_key, hour_utc), counts in totals.items()
    ]
    for offset in range(0, len(rows), _BATCH_SIZE):
        conn.execute(statement, rows[offset : offset + _BATCH_SIZE])


def upgrade() -> None:
    """Add the outcome columns, then backfill them from the items."""
    inspector = sa.inspect(op.get_bind()) if not op.get_context().as_sql else None
    present = (
        set()
        if inspector is None
        else {column["name"] for column in inspector.get_columns("task_board_close_hours")}
    )
    if inspector is None or "done_n" not in present or "failed_n" not in present:
        with op.batch_alter_table("task_board_close_hours") as batch_op:
            if inspector is None or "done_n" not in present:
                batch_op.add_column(
                    sa.Column("done_n", sa.Integer(), nullable=False, server_default="0")
                )
            if inspector is None or "failed_n" not in present:
                batch_op.add_column(
                    sa.Column("failed_n", sa.Integer(), nullable=False, server_default="0")
                )
    flush_cockroachdb_schema_change()

    if not op.get_context().as_sql:
        _backfill_outcomes(op.get_bind())


def downgrade() -> None:
    """Drop the outcome split; it is rebuilt from the items on the next upgrade."""
    inspector = sa.inspect(op.get_bind()) if not op.get_context().as_sql else None
    present = (
        set()
        if inspector is None
        else {column["name"] for column in inspector.get_columns("task_board_close_hours")}
    )
    if inspector is None or present & {"done_n", "failed_n"}:
        with op.batch_alter_table("task_board_close_hours") as batch_op:
            if inspector is None or "done_n" in present:
                batch_op.drop_column("done_n")
            if inspector is None or "failed_n" in present:
                batch_op.drop_column("failed_n")
    flush_cockroachdb_schema_change()
