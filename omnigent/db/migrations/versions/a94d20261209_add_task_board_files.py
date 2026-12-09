"""Add the task board documents index: file rows plus host and series file counters."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op

from omnigent.db.migrations.versions.a82c20261207_drop_legacy_session_todos_column import (
    flush_cockroachdb_schema_change,
)
from omnigent.db.migrations.versions.a88c20261209_add_task_board_store_keys import (
    _decode_json,
    _pk_after,
)
from omnigent.server.task_board.files import FileRow, item_file_rows

revision: str = "a94d20261209"
down_revision: str | Sequence[str] | None = "a91f20261209"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_BATCH_SIZE = 500
_FILE_INDEXES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("ix_task_board_files_item", ("workspace_id", "owner_id", "source_id", "uid")),
    ("ix_task_board_files_modified", ("workspace_id", "owner_id", "modified", "file_id")),
    (
        "ix_task_board_files_project_modified",
        ("workspace_id", "owner_id", "project_key", "modified", "file_id"),
    ),
    (
        "ix_task_board_files_series_modified",
        ("workspace_id", "owner_id", "project_key", "group_id", "modified", "file_id"),
    ),
)


def _key(length: int) -> sa.String:
    return sa.String(length).with_variant(sa.String(length, collation="utf8mb4_0900_bin"), "mysql")


def _backfill(conn: sa.Connection) -> None:
    """Derive file rows from every visible source's items, then the counters from those rows."""
    meta = sa.MetaData()
    sources = sa.Table(
        "task_board_sources",
        meta,
        sa.Column("workspace_id", sa.BigInteger),
        sa.Column("owner_id", sa.String),
        sa.Column("source_id", sa.String),
        sa.Column("snapshot_state", sa.JSON),
    )
    items = sa.Table(
        "task_board_items",
        meta,
        sa.Column("workspace_id", sa.BigInteger),
        sa.Column("owner_id", sa.String),
        sa.Column("source_id", sa.String),
        sa.Column("uid", sa.String),
        sa.Column("body", sa.JSON),
        sa.Column("progress", sa.String),
        sa.Column("group_id", sa.String),
        sa.Column("project_key", sa.String),
        sa.Column("source_updated", sa.Double),
        sa.Column("gone_at", sa.Double),
    )
    files = sa.Table("task_board_files", sa.MetaData(), autoload_with=conn)
    host_counts = sa.Table("task_board_file_counts", sa.MetaData(), autoload_with=conn)
    series_counts = sa.Table("task_board_file_series_counts", sa.MetaData(), autoload_with=conn)

    visible: dict[tuple[int, str, str], bool] = {}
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
        visible[(int(row.workspace_id), str(row.owner_id), str(row.source_id))] = not bool(
            state.get("shadow")
        ) and (not phase or phase == "published")

    host_totals: dict[tuple[int, str, str, str], int] = {}
    series_totals: dict[tuple[int, str, str, str], list[int]] = {}
    last_pk: tuple[int, str, str, str] | None = None
    while True:
        stmt = (
            sa.select(*items.c)
            .order_by(items.c.workspace_id, items.c.owner_id, items.c.source_id, items.c.uid)
            .limit(_BATCH_SIZE)
        )
        if last_pk is not None:
            stmt = stmt.where(_pk_after(items, last_pk))
        batch = conn.execute(stmt).all()
        if not batch:
            break
        inserts: list[dict[str, Any]] = []
        for row in batch:
            ws, owner = int(row.workspace_id), str(row.owner_id)
            if not visible.get((ws, owner, str(row.source_id)), True):
                continue
            derived: list[FileRow] = item_file_rows(
                source_id=str(row.source_id),
                uid=str(row.uid),
                body=_decode_json(row.body),
                project_key=str(row.project_key or ""),
                group_id=str(row.group_id or ""),
                progress=str(row.progress),
                gone=row.gone_at is not None,
                source_updated=float(row.source_updated),
            )
            groups: set[tuple[str, str]] = set()
            for file in derived:
                values = dict(file.__dict__)
                values.update(workspace_id=ws, owner_id=owner)
                inserts.append(values)
                key = (ws, owner, file.project_key, file.host)
                host_totals[key] = host_totals.get(key, 0) + 1
                series = series_totals.setdefault(
                    (ws, owner, file.project_key, file.group_id), [0, 0]
                )
                series[0] += 1
                groups.add((file.project_key, file.group_id))
            for project_key, group_id in groups:
                series_totals[(ws, owner, project_key, group_id)][1] += 1
        if inserts:
            conn.execute(sa.insert(files), inserts)
        last = batch[-1]
        last_pk = (int(last.workspace_id), str(last.owner_id), str(last.source_id), str(last.uid))

    host_rows = [
        {"workspace_id": ws, "owner_id": owner, "project_key": pk, "host": host, "files_n": n}
        for (ws, owner, pk, host), n in host_totals.items()
    ]
    series_rows = [
        {
            "workspace_id": ws,
            "owner_id": owner,
            "project_key": pk,
            "group_id": gid,
            "files_n": files_n,
            "tasks_n": tasks_n,
        }
        for (ws, owner, pk, gid), (files_n, tasks_n) in series_totals.items()
    ]
    for offset in range(0, len(host_rows), _BATCH_SIZE):
        conn.execute(sa.insert(host_counts), host_rows[offset : offset + _BATCH_SIZE])
    for offset in range(0, len(series_rows), _BATCH_SIZE):
        conn.execute(sa.insert(series_counts), series_rows[offset : offset + _BATCH_SIZE])


def upgrade() -> None:
    """Create the files table, its indexes and the two counter tables; backfill them."""
    op.create_table(
        "task_board_files",
        sa.Column("workspace_id", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("owner_id", _key(128), nullable=False),
        sa.Column("file_id", _key(32), nullable=False),
        sa.Column("source_id", _key(64), nullable=False),
        sa.Column("uid", _key(255), nullable=False),
        sa.Column("project_key", _key(72), nullable=False, server_default=""),
        sa.Column("group_id", _key(64), nullable=False, server_default=""),
        sa.Column("is_open", sa.Boolean(), nullable=False),
        sa.Column("ord", sa.Integer(), nullable=False),
        sa.Column("host", _key(128), nullable=False, server_default=""),
        sa.Column("path", sa.String(2048), nullable=False),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("ext", sa.String(16), nullable=False, server_default=""),
        sa.Column("kind", sa.String(8), nullable=False),
        sa.Column("size", sa.BigInteger(), nullable=True),
        sa.Column("modified", sa.Double(), nullable=False),
        sa.Column("old", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("version", sa.String(128), nullable=True),
        sa.PrimaryKeyConstraint("workspace_id", "owner_id", "file_id"),
    )
    for name, columns in _FILE_INDEXES:
        op.create_index(name, "task_board_files", list(columns))
    op.create_table(
        "task_board_file_counts",
        sa.Column("workspace_id", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("owner_id", _key(128), nullable=False),
        sa.Column("project_key", _key(72), nullable=False),
        sa.Column("host", _key(128), nullable=False),
        sa.Column("files_n", sa.Integer(), nullable=False, server_default="0"),
        sa.PrimaryKeyConstraint("workspace_id", "owner_id", "project_key", "host"),
    )
    op.create_table(
        "task_board_file_series_counts",
        sa.Column("workspace_id", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("owner_id", _key(128), nullable=False),
        sa.Column("project_key", _key(72), nullable=False),
        sa.Column("group_id", _key(64), nullable=False),
        sa.Column("files_n", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("tasks_n", sa.Integer(), nullable=False, server_default="0"),
        sa.PrimaryKeyConstraint("workspace_id", "owner_id", "project_key", "group_id"),
    )
    flush_cockroachdb_schema_change()
    _backfill(op.get_bind())


def _preflight_deeper_downgrade() -> None:
    """Run the refusals of the revisions below (as a91f20261209 does) before any DDL."""
    from omnigent.db.migrations.versions import (
        a86c20261208_join_task_attention_and_retirements as parent_join,
    )
    from omnigent.db.migrations.versions import (
        a90c20261209_add_task_board_history_search as history_search,
    )

    parent_join.downgrade()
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
        if "a90c20261209" in steps:
            history_search._preflight_deeper_downgrade()
            history_search._preflight_lossless_downgrade(op.get_bind())


def downgrade() -> None:
    """Drop the derived index; it is rebuilt from items on the next upgrade."""
    _preflight_deeper_downgrade()
    op.drop_table("task_board_file_series_counts")
    op.drop_table("task_board_file_counts")
    for name, _columns in reversed(_FILE_INDEXES):
        op.drop_index(name, table_name="task_board_files")
    op.drop_table("task_board_files")
    flush_cockroachdb_schema_change()
