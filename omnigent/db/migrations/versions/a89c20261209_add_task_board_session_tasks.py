"""Add task_board_session_tasks reverse index table and backfill from workedBy spans."""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op

from omnigent.db.migrations.versions.a82c20261207_drop_legacy_session_todos_column import (
    flush_cockroachdb_schema_change,
)
from omnigent.server.task_board.models import extract_worked_by_sessions

revision: str = "a89c20261209"
down_revision: str | Sequence[str] | None = "a88c20261209"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_BATCH_SIZE = 500
_INSERT_CHUNK = 500


def _key(length: int) -> sa.String:
    return sa.String(length).with_variant(sa.String(length, collation="utf8mb4_0900_bin"), "mysql")


def _decode_json(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value:
        loaded = json.loads(value)
        if isinstance(loaded, dict):
            return loaded
    return {}


def _pk_after(table: sa.Table, last_pk: tuple[int, str, str, str]) -> sa.ColumnElement[bool]:
    ws, owner, src, uid = last_pk
    c = table.c
    return sa.or_(
        c.workspace_id > ws,
        sa.and_(c.workspace_id == ws, c.owner_id > owner),
        sa.and_(c.workspace_id == ws, c.owner_id == owner, c.source_id > src),
        sa.and_(c.workspace_id == ws, c.owner_id == owner, c.source_id == src, c.uid > uid),
    )


def _backfill_upgrade(conn: sa.Connection) -> None:
    meta = sa.MetaData()
    items = sa.Table(
        "task_board_items",
        meta,
        sa.Column("workspace_id", sa.BigInteger),
        sa.Column("owner_id", _key(128)),
        sa.Column("source_id", _key(64)),
        sa.Column("uid", _key(255)),
        sa.Column("body", sa.JSON),
    )
    session_tasks = sa.Table(
        "task_board_session_tasks",
        meta,
        sa.Column("workspace_id", sa.BigInteger),
        sa.Column("owner_id", _key(128)),
        sa.Column("session_id", _key(128)),
        sa.Column("source_id", _key(64)),
        sa.Column("uid", _key(255)),
        sa.Column("first_at", sa.Double),
        sa.Column("last_at", sa.Double),
    )

    last_pk: tuple[int, str, str, str] | None = None
    while True:
        stmt = (
            sa.select(
                items.c.workspace_id,
                items.c.owner_id,
                items.c.source_id,
                items.c.uid,
                items.c.body,
            )
            .order_by(items.c.workspace_id, items.c.owner_id, items.c.source_id, items.c.uid)
            .limit(_BATCH_SIZE)
        )
        if last_pk is not None:
            stmt = stmt.where(_pk_after(items, last_pk))
        batch = conn.execute(stmt).all()
        if not batch:
            break

        to_insert: list[dict[str, Any]] = []
        for row in batch:
            body = _decode_json(row.body)
            sessions = extract_worked_by_sessions(body.get("omnigent.ai:workedBy"))
            if not sessions:
                continue
            ws = int(row.workspace_id)
            owner = str(row.owner_id)
            src = str(row.source_id)
            uid = str(row.uid)
            for sid, (first_at, last_at) in sessions.items():
                to_insert.append(
                    {
                        "workspace_id": ws,
                        "owner_id": owner,
                        "session_id": sid,
                        "source_id": src,
                        "uid": uid,
                        "first_at": first_at,
                        "last_at": last_at,
                    }
                )
        for offset in range(0, len(to_insert), _INSERT_CHUNK):
            conn.execute(sa.insert(session_tasks), to_insert[offset : offset + _INSERT_CHUNK])

        last_row = batch[-1]
        last_pk = (
            int(last_row.workspace_id),
            str(last_row.owner_id),
            str(last_row.source_id),
            str(last_row.uid),
        )


def _preflight_lossless_downgrade(conn: sa.Connection) -> None:
    """Refuse downgrade before dropping the index if compacted session links would be lost."""
    meta = sa.MetaData()
    items = sa.Table(
        "task_board_items",
        meta,
        sa.Column("workspace_id", sa.BigInteger),
        sa.Column("owner_id", _key(128)),
        sa.Column("source_id", _key(64)),
        sa.Column("uid", _key(255)),
        sa.Column("body", sa.JSON),
    )
    session_tasks = sa.Table(
        "task_board_session_tasks",
        meta,
        sa.Column("workspace_id", sa.BigInteger),
        sa.Column("owner_id", _key(128)),
        sa.Column("session_id", _key(128)),
        sa.Column("source_id", _key(64)),
        sa.Column("uid", _key(255)),
        sa.Column("first_at", sa.Double),
        sa.Column("last_at", sa.Double),
    )

    last_pk: tuple[int, str, str, str] | None = None
    while True:
        stmt = (
            sa.select(
                items.c.workspace_id,
                items.c.owner_id,
                items.c.source_id,
                items.c.uid,
                items.c.body,
            )
            .order_by(items.c.workspace_id, items.c.owner_id, items.c.source_id, items.c.uid)
            .limit(_BATCH_SIZE)
        )
        if last_pk is not None:
            stmt = stmt.where(_pk_after(items, last_pk))
        batch = conn.execute(stmt).all()
        if not batch:
            break

        for row in batch:
            body = _decode_json(row.body)
            compacted = body.get("omnigent.ai:workedByCompacted")
            if not (type(compacted) is int and compacted > 0):
                continue
            recoverable = extract_worked_by_sessions(body.get("omnigent.ai:workedBy"))
            indexed = conn.execute(
                sa.select(
                    session_tasks.c.session_id,
                    session_tasks.c.first_at,
                    session_tasks.c.last_at,
                ).where(
                    session_tasks.c.workspace_id == int(row.workspace_id),
                    session_tasks.c.owner_id == str(row.owner_id),
                    session_tasks.c.source_id == str(row.source_id),
                    session_tasks.c.uid == str(row.uid),
                )
            ).all()
            for st_row in indexed:
                sid = str(st_row.session_id)
                bounds = recoverable.get(sid)
                if (
                    bounds is None
                    or float(st_row.first_at) < bounds[0]
                    or float(st_row.last_at) > bounds[1]
                ):
                    raise RuntimeError(
                        "Compacted workedBy session links exist only in "
                        "task_board_session_tasks; downgrade would lose them."
                    )

        last_row = batch[-1]
        last_pk = (
            int(last_row.workspace_id),
            str(last_row.owner_id),
            str(last_row.source_id),
            str(last_row.uid),
        )


def _preflight_parent_downgrade() -> None:
    """Run parent refusals before dropping this table on multi-step downgrades."""
    from omnigent.db.migrations.versions import (
        a86c20261208_join_task_attention_and_retirements as parent_join,
    )
    from omnigent.db.migrations.versions import (
        a88c20261209_add_task_board_store_keys as store_keys,
    )

    parent_join.downgrade()
    context = op.get_context()
    if context.as_sql:
        raise RuntimeError(
            "Offline SQL downgrade of a89c20261209 is unsupported; run online so preflight "
            "can verify no compacted session links would be lost."
        )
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
    if "a88c20261209" in steps:
        store_keys._preflight_lossless_downgrade(op.get_bind())


def upgrade() -> None:
    """Create task_board_session_tasks reverse index and backfill existing workedBy spans."""
    if op.get_context().as_sql:
        raise RuntimeError(
            "Offline SQL upgrade of a89c20261209 is unsupported; run online so workedBy "
            "backfill into task_board_session_tasks can execute."
        )
    op.create_table(
        "task_board_session_tasks",
        sa.Column("workspace_id", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("owner_id", _key(128), nullable=False),
        sa.Column("session_id", _key(128), nullable=False),
        sa.Column("source_id", _key(64), nullable=False),
        sa.Column("uid", _key(255), nullable=False),
        sa.Column("first_at", sa.Double(), nullable=False),
        sa.Column("last_at", sa.Double(), nullable=False),
        sa.PrimaryKeyConstraint("workspace_id", "owner_id", "session_id", "source_id", "uid"),
    )
    op.create_index(
        "ix_task_board_session_tasks_session_last",
        "task_board_session_tasks",
        ["workspace_id", "owner_id", "session_id", "last_at", "source_id", "uid"],
    )
    op.create_index(
        "ix_task_board_session_tasks_item",
        "task_board_session_tasks",
        ["workspace_id", "owner_id", "source_id", "uid"],
    )

    flush_cockroachdb_schema_change()

    _backfill_upgrade(op.get_bind())


def downgrade() -> None:
    """Preflight parent and lossless downgrade refusals, then drop task_board_session_tasks."""
    _preflight_parent_downgrade()
    _preflight_lossless_downgrade(op.get_bind())
    op.drop_index("ix_task_board_session_tasks_item", table_name="task_board_session_tasks")
    op.drop_index(
        "ix_task_board_session_tasks_session_last", table_name="task_board_session_tasks"
    )
    op.drop_table("task_board_session_tasks")
    flush_cockroachdb_schema_change()
