"""Add project, closed, planned, and key indexes plus task board counter tables."""

from __future__ import annotations

import json
import math
from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op

from omnigent.db.migrations.versions.a82c20261207_drop_legacy_session_todos_column import (
    flush_cockroachdb_schema_change,
)
from omnigent.server.task_board.models import (
    NATIVE_SOURCE,
    OPEN_PROGRESS,
    planned_timestamp,
    utc_timestamp,
)

revision: str = "a88c20261209"
down_revision: str | Sequence[str] | None = "a87p20261208"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_BATCH_SIZE = 500
_ITEM_INDEXES: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "ix_task_board_items_project_group_closed",
        ("workspace_id", "owner_id", "project_key", "group_id", "closed_key", "uid", "source_id"),
    ),
    (
        "ix_task_board_items_project_closed",
        ("workspace_id", "owner_id", "project_key", "closed_key", "uid", "source_id"),
    ),
    (
        "ix_task_board_items_source_group_closed",
        ("workspace_id", "owner_id", "source_id", "group_id", "closed_key", "uid"),
    ),
    (
        "ix_task_board_items_closed_key",
        ("workspace_id", "owner_id", "closed_key", "uid", "source_id"),
    ),
    ("ix_task_board_items_planned_key", ("workspace_id", "owner_id", "planned_key")),
    ("ix_task_board_items_key_text", ("workspace_id", "owner_id", "key_text")),
)


def _key(length: int) -> sa.String:
    return sa.String(length).with_variant(sa.String(length, collation="utf8mb4_0900_bin"), "mysql")


def _hour_bucket(ts: float) -> int:
    return math.floor(ts / 3600.0) * 3600


def _decode_json(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return dict(value)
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


def _created_timestamp(body: dict[str, Any], fallback: float) -> float:
    raw = body.get("created")
    if isinstance(raw, str) and raw:
        try:
            return utc_timestamp(raw)
        except ValueError:
            return fallback
    return fallback


def _backfill_upgrade(conn: sa.Connection) -> None:
    meta = sa.MetaData()
    sources = sa.Table(
        "task_board_sources",
        meta,
        sa.Column("workspace_id", sa.BigInteger),
        sa.Column("owner_id", _key(128)),
        sa.Column("source_id", _key(64)),
        sa.Column("snapshot_state", sa.JSON),
        sa.Column("project_id", _key(64)),
    )
    items = sa.Table(
        "task_board_items",
        meta,
        sa.Column("workspace_id", sa.BigInteger),
        sa.Column("owner_id", _key(128)),
        sa.Column("source_id", _key(64)),
        sa.Column("uid", _key(255)),
        sa.Column("body", sa.JSON),
        sa.Column("progress", sa.String(16)),
        sa.Column("group_id", _key(64)),
        sa.Column("project_key", _key(72)),
        sa.Column("source_updated", sa.Double),
        sa.Column("closed_at", sa.Double),
        sa.Column("closed_seen_at", sa.Double),
        sa.Column("closed_key", sa.Double),
        sa.Column("planned_key", sa.Double),
        sa.Column("key_text", _key(64)),
        sa.Column("gone_at", sa.Double),
    )
    close_hours = sa.Table(
        "task_board_close_hours",
        meta,
        sa.Column("workspace_id", sa.BigInteger),
        sa.Column("owner_id", _key(128)),
        sa.Column("project_key", _key(72)),
        sa.Column("hour_utc", sa.BigInteger),
        sa.Column("closed_n", sa.Integer),
        sa.Column("opened_n", sa.Integer),
    )
    scope_counts = sa.Table(
        "task_board_scope_counts",
        meta,
        sa.Column("workspace_id", sa.BigInteger),
        sa.Column("owner_id", _key(128)),
        sa.Column("project_key", _key(72)),
        sa.Column("group_id", _key(64)),
        sa.Column("open_n", sa.Integer),
    )

    source_meta: dict[tuple[int, str, str], tuple[str | None, bool]] = {}
    for row in conn.execute(
        sa.select(
            sources.c.workspace_id,
            sources.c.owner_id,
            sources.c.source_id,
            sources.c.project_id,
            sources.c.snapshot_state,
        )
    ):
        state = _decode_json(row.snapshot_state)
        phase = state.get("phase")
        visible = not bool(state.get("shadow")) and (not phase or phase == "published")
        source_meta[(int(row.workspace_id), str(row.owner_id), str(row.source_id))] = (
            str(row.project_id) if row.project_id else None,
            visible,
        )

    hour_totals: dict[tuple[int, str, str, int], list[int]] = {}
    scope_totals: dict[tuple[int, str, str, str], int] = {}

    last_pk: tuple[int, str, str, str] | None = None
    while True:
        stmt = (
            sa.select(
                items.c.workspace_id,
                items.c.owner_id,
                items.c.source_id,
                items.c.uid,
                items.c.body,
                items.c.progress,
                items.c.group_id,
                items.c.source_updated,
                items.c.closed_at,
                items.c.closed_seen_at,
                items.c.gone_at,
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
            ws = int(row.workspace_id)
            owner = str(row.owner_id)
            src = str(row.source_id)
            uid = str(row.uid)
            body = _decode_json(row.body)
            progress = str(row.progress)
            group_id = str(row.group_id or "")
            source_project_id, visible = source_meta.get((ws, owner, src), (None, True))

            body_changed = False
            new_group_id = group_id
            if src == NATIVE_SOURCE:
                existing_project = body.get("omnigent.ai:project")
                if isinstance(existing_project, str) and existing_project:
                    project_key = existing_project[:72]
                else:
                    raw_group = body.get("omnigent.ai:group")
                    legacy_proj = group_id
                    if not legacy_proj and isinstance(raw_group, dict):
                        raw_id = raw_group.get("id")
                        if isinstance(raw_id, str):
                            legacy_proj = raw_id
                    project_key = legacy_proj[:72]
                    if project_key:
                        body["omnigent.ai:project"] = project_key
                        body.pop("omnigent.ai:group", None)
                        new_group_id = ""
                        body_changed = True
            else:
                project_key = (source_project_id or f"src:{src}")[:72]

            is_open = progress in OPEN_PROGRESS
            if is_open:
                closed_key = None
            else:
                supplied_closed = None
                raw_pu = body.get("progressUpdated")
                if isinstance(raw_pu, str) and raw_pu:
                    try:
                        supplied_closed = utc_timestamp(raw_pu)
                    except ValueError:
                        supplied_closed = None
                closed_key = (
                    supplied_closed
                    if supplied_closed is not None
                    else (
                        float(row.closed_at)
                        if row.closed_at is not None
                        else (
                            float(row.closed_seen_at) if row.closed_seen_at is not None else None
                        )
                    )
                )
            planned_key = planned_timestamp(body) if (is_open and row.gone_at is None) else None
            raw_key = body.get("omnigent.ai:key")
            key_text = raw_key[:64] if isinstance(raw_key, str) else ""

            values: dict[str, Any] = {
                "project_key": project_key,
                "closed_key": closed_key,
                "planned_key": planned_key,
                "key_text": key_text,
            }
            if new_group_id != group_id:
                values["group_id"] = new_group_id
            if body_changed:
                values["body"] = body

            conn.execute(
                sa.update(items)
                .where(
                    items.c.workspace_id == ws,
                    items.c.owner_id == owner,
                    items.c.source_id == src,
                    items.c.uid == uid,
                )
                .values(**values)
            )

            if row.gone_at is None and visible:
                opened_hour = _hour_bucket(_created_timestamp(body, float(row.source_updated)))
                o_key = (ws, owner, project_key, opened_hour)
                bucket = hour_totals.get(o_key)
                if bucket is None:
                    hour_totals[o_key] = [0, 1]
                else:
                    bucket[1] += 1

                if is_open:
                    s_key = (ws, owner, project_key, new_group_id)
                    scope_totals[s_key] = scope_totals.get(s_key, 0) + 1
                elif closed_key is not None:
                    closed_hour = _hour_bucket(closed_key)
                    c_key = (ws, owner, project_key, closed_hour)
                    c_bucket = hour_totals.get(c_key)
                    if c_bucket is None:
                        hour_totals[c_key] = [1, 0]
                    else:
                        c_bucket[0] += 1

        last_row = batch[-1]
        last_pk = (
            int(last_row.workspace_id),
            str(last_row.owner_id),
            str(last_row.source_id),
            str(last_row.uid),
        )

    hour_rows = [
        {
            "workspace_id": ws,
            "owner_id": owner,
            "project_key": project_key,
            "hour_utc": hour_utc,
            "closed_n": counts[0],
            "opened_n": counts[1],
        }
        for (ws, owner, project_key, hour_utc), counts in hour_totals.items()
        if counts[0] or counts[1]
    ]
    for offset in range(0, len(hour_rows), _BATCH_SIZE):
        conn.execute(sa.insert(close_hours), hour_rows[offset : offset + _BATCH_SIZE])

    scope_rows = [
        {
            "workspace_id": ws,
            "owner_id": owner,
            "project_key": project_key,
            "group_id": group_id,
            "open_n": open_n,
        }
        for (ws, owner, project_key, group_id), open_n in scope_totals.items()
        if open_n > 0
    ]
    for offset in range(0, len(scope_rows), _BATCH_SIZE):
        conn.execute(sa.insert(scope_counts), scope_rows[offset : offset + _BATCH_SIZE])


def _preflight_lossless_downgrade(conn: sa.Connection) -> None:
    """Refuse downgrade before mutation when S3-only assignments or series cannot round-trip."""
    assigned = conn.execute(
        sa.text("SELECT 1 FROM task_board_sources WHERE project_id IS NOT NULL LIMIT 1")
    ).first()
    if assigned is not None:
        raise RuntimeError(
            "Clear task_board_sources.project_id assignments before downgrading a88c20261209"
        )
    mixed = conn.execute(
        sa.text(
            "SELECT 1 FROM task_board_items "
            "WHERE source_id = :native AND project_key != '' AND group_id != '' "
            "AND project_key != group_id LIMIT 1"
        ),
        {"native": NATIVE_SOURCE},
    ).first()
    if mixed is not None:
        raise RuntimeError(
            "Native tasks carrying both a project and a separate series cannot downgrade cleanly"
        )


def _restore_native_groups_for_downgrade(conn: sa.Connection) -> None:
    meta = sa.MetaData()
    items = sa.Table(
        "task_board_items",
        meta,
        sa.Column("workspace_id", sa.BigInteger),
        sa.Column("owner_id", _key(128)),
        sa.Column("source_id", _key(64)),
        sa.Column("uid", _key(255)),
        sa.Column("body", sa.JSON),
        sa.Column("group_id", _key(64)),
        sa.Column("project_key", _key(72)),
    )
    project_names: dict[tuple[int, str], str] = {}
    inspector = sa.inspect(conn)
    if "projects" in inspector.get_table_names():
        for ws_id, proj_id, proj_name in conn.execute(
            sa.text("SELECT workspace_id, id, name FROM projects")
        ):
            if proj_id and proj_name:
                pid_str = (
                    bytes(proj_id).hex()
                    if isinstance(proj_id, (bytes, bytearray, memoryview))
                    else str(proj_id)
                )
                project_names[(int(ws_id), pid_str)] = str(proj_name)
    last_pk: tuple[int, str, str, str] | None = None
    while True:
        stmt = (
            sa.select(
                items.c.workspace_id,
                items.c.owner_id,
                items.c.source_id,
                items.c.uid,
                items.c.body,
                items.c.group_id,
                items.c.project_key,
            )
            .where(items.c.source_id == NATIVE_SOURCE)
            .order_by(items.c.workspace_id, items.c.owner_id, items.c.source_id, items.c.uid)
            .limit(_BATCH_SIZE)
        )
        if last_pk is not None:
            stmt = stmt.where(_pk_after(items, last_pk))
        batch = conn.execute(stmt).all()
        if not batch:
            break
        for row in batch:
            ws = int(row.workspace_id)
            owner = str(row.owner_id)
            src = str(row.source_id)
            uid = str(row.uid)
            project_key = str(row.project_key or "")
            group_id = str(row.group_id or "")
            body = _decode_json(row.body)
            changed = False
            restored_group = group_id
            if project_key and not group_id:
                restored_group = project_key[:64]
                changed = True
            if "omnigent.ai:project" in body:
                proj = body.pop("omnigent.ai:project")
                if "omnigent.ai:group" not in body and isinstance(proj, str) and proj:
                    group_payload: dict[str, str] = {"id": proj[:64]}
                    proj_name = project_names.get((ws, proj))
                    if proj_name:
                        group_payload["name"] = proj_name
                    body["omnigent.ai:group"] = group_payload
                changed = True
            if changed:
                conn.execute(
                    sa.update(items)
                    .where(
                        items.c.workspace_id == ws,
                        items.c.owner_id == owner,
                        items.c.source_id == src,
                        items.c.uid == uid,
                    )
                    .values(group_id=restored_group, body=body)
                )
        last_row = batch[-1]
        last_pk = (
            int(last_row.workspace_id),
            str(last_row.owner_id),
            str(last_row.source_id),
            str(last_row.uid),
        )


def upgrade() -> None:
    """Add store keys, secondary indexes, and counter tables, then backfill."""
    with op.batch_alter_table("task_board_sources") as batch_op:
        batch_op.add_column(sa.Column("project_id", _key(64), nullable=True))

    with op.batch_alter_table("task_board_items") as batch_op:
        batch_op.add_column(sa.Column("project_key", _key(72), nullable=False, server_default=""))
        batch_op.add_column(sa.Column("closed_key", sa.Double(), nullable=True))
        batch_op.add_column(sa.Column("planned_key", sa.Double(), nullable=True))
        batch_op.add_column(sa.Column("key_text", _key(64), nullable=False, server_default=""))

    for index_name, columns in _ITEM_INDEXES:
        op.create_index(index_name, "task_board_items", list(columns))

    op.create_table(
        "task_board_close_hours",
        sa.Column("workspace_id", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("owner_id", _key(128), nullable=False),
        sa.Column("project_key", _key(72), nullable=False),
        sa.Column("hour_utc", sa.BigInteger(), nullable=False),
        sa.Column("closed_n", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("opened_n", sa.Integer(), nullable=False, server_default="0"),
        sa.PrimaryKeyConstraint("workspace_id", "owner_id", "project_key", "hour_utc"),
    )
    op.create_index(
        "ix_task_board_close_hours_owner_hour",
        "task_board_close_hours",
        ["workspace_id", "owner_id", "hour_utc", "project_key"],
    )

    op.create_table(
        "task_board_scope_counts",
        sa.Column("workspace_id", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("owner_id", _key(128), nullable=False),
        sa.Column("project_key", _key(72), nullable=False),
        sa.Column("group_id", _key(64), nullable=False),
        sa.Column("open_n", sa.Integer(), nullable=False, server_default="0"),
        sa.PrimaryKeyConstraint("workspace_id", "owner_id", "project_key", "group_id"),
    )

    flush_cockroachdb_schema_change()

    if not op.get_context().as_sql:
        _backfill_upgrade(op.get_bind())


def downgrade() -> None:
    """Preflight downstream downgrade refusals, restore native groups, then drop schema."""
    from omnigent.db.migrations.versions import (
        a86c20261208_join_task_attention_and_retirements as parent_join,
    )

    parent_join.downgrade()
    if op.get_context().as_sql:
        raise RuntimeError(
            "Offline SQL downgrade of a88c20261209 is unsupported; run online so preflight "
            "and native group restoration can execute."
        )
    _preflight_lossless_downgrade(op.get_bind())
    _restore_native_groups_for_downgrade(op.get_bind())

    op.drop_table("task_board_scope_counts")
    op.drop_index("ix_task_board_close_hours_owner_hour", table_name="task_board_close_hours")
    op.drop_table("task_board_close_hours")

    for index_name, _ in reversed(_ITEM_INDEXES):
        op.drop_index(index_name, table_name="task_board_items")

    with op.batch_alter_table("task_board_items") as batch_op:
        batch_op.drop_column("key_text")
        batch_op.drop_column("planned_key")
        batch_op.drop_column("closed_key")
        batch_op.drop_column("project_key")

    with op.batch_alter_table("task_board_sources") as batch_op:
        batch_op.drop_column("project_id")

    flush_cockroachdb_schema_change()
