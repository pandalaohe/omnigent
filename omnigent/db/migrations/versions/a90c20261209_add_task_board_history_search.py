"""Add task board history search text, exact workedBy label tables, and range indexes.

The history query matches a substring of key, title, and next step. PostgreSQL gets a
``pg_trgm`` GIN index and CockroachDB a trigram inverted index on ``search_text``. MySQL
keeps no full-text index: ``MATCH`` always reads the whole InnoDB full-text index across
every owner, so it would grow with unrelated rows; the bounded btree range plus ``LIKE``
serves it instead. SQLite uses the same ``LIKE`` residual. Host and agent filters use the
exact indexed ``task_board_item_work_labels`` membership table rather than a truncated string.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op

from omnigent.db.migrations.versions.a82c20261207_drop_legacy_session_todos_column import (
    flush_cockroachdb_schema_change,
    sqlite_ddl_savepoint,
)
from omnigent.server.task_board.models import task_search_text, task_work_labels

revision: str = "a90c20261209"
down_revision: str | Sequence[str] | None = "a89c20261209"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_BATCH_SIZE = 500
_TRGM_INDEX = "ix_task_board_items_search_trgm"
_KEY_INDEX = "ix_task_board_items_key_text"
_PROJECT_KEY_INDEX = "ix_task_board_items_project_key_text"
_PROJECT_CHANGED_INDEX = "ix_task_board_items_project_changed"
_GROUP_CLOSED_INDEX = "ix_task_board_items_group_closed"
_ITEM_LABELS_TABLE = "task_board_item_work_labels"
_ITEM_LABELS_INDEX = "ix_task_board_item_work_labels_item"
_WIDE_KEY_COLS = ["workspace_id", "owner_id", "key_text", "uid", "source_id"]
_NARROW_KEY_COLS = ["workspace_id", "owner_id", "key_text"]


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


def _index_columns(inspector: sa.Inspector, table: str, name: str) -> list[str] | None:
    for idx in inspector.get_indexes(table):
        if idx["name"] == name:
            return [col for col in (idx.get("column_names") or []) if col is not None]
    return None


def _has_index(inspector: sa.Inspector, table: str, name: str) -> bool:
    return any(idx["name"] == name for idx in inspector.get_indexes(table))


def _backfill_upgrade(conn: sa.Connection) -> None:
    meta = sa.MetaData()
    items = sa.Table(
        "task_board_items",
        meta,
        sa.Column("workspace_id", sa.BigInteger),
        sa.Column("owner_id", _key(128)),
        sa.Column("source_id", _key(64)),
        sa.Column("uid", _key(255)),
        sa.Column("group_id", _key(64)),
        sa.Column("body", sa.JSON),
        sa.Column("search_text", sa.String(1024)),
    )
    labels = sa.Table(
        "task_board_work_labels",
        meta,
        sa.Column("workspace_id", sa.BigInteger),
        sa.Column("owner_id", _key(128)),
        sa.Column("kind", sa.String(8)),
        sa.Column("value", _key(128)),
    )
    item_labels = sa.Table(
        _ITEM_LABELS_TABLE,
        meta,
        sa.Column("workspace_id", sa.BigInteger),
        sa.Column("owner_id", _key(128)),
        sa.Column("kind", sa.String(8)),
        sa.Column("value", _key(128)),
        sa.Column("source_id", _key(64)),
        sa.Column("uid", _key(255)),
    )
    sources = sa.Table(
        "task_board_sources",
        meta,
        sa.Column("workspace_id", sa.BigInteger),
        sa.Column("owner_id", _key(128)),
        sa.Column("source_id", _key(64)),
        sa.Column("snapshot_state", sa.JSON),
    )
    visible_sources: set[tuple[int, str, str]] = set()
    for ws, owner, src_id, snap_state in conn.execute(
        sa.select(
            sources.c.workspace_id,
            sources.c.owner_id,
            sources.c.source_id,
            sources.c.snapshot_state,
        )
    ):
        state = _decode_json(snap_state)
        if state.get("shadow") or state.get("phase") == "staging":
            continue
        visible_sources.add((int(ws), str(owner), str(src_id)))
    seen_catalog: set[tuple[int, str, str, str]] = {
        (int(ws), str(owner), str(kind), str(value))
        for ws, owner, kind, value in conn.execute(
            sa.select(labels.c.workspace_id, labels.c.owner_id, labels.c.kind, labels.c.value)
        )
    }
    last_pk: tuple[int, str, str, str] | None = None
    while True:
        stmt = (
            sa.select(
                items.c.workspace_id,
                items.c.owner_id,
                items.c.source_id,
                items.c.uid,
                items.c.group_id,
                items.c.body,
                items.c.search_text,
            )
            .order_by(items.c.workspace_id, items.c.owner_id, items.c.source_id, items.c.uid)
            .limit(_BATCH_SIZE)
        )
        if last_pk is not None:
            stmt = stmt.where(_pk_after(items, last_pk))
        batch = conn.execute(stmt).all()
        if not batch:
            break
        new_catalog: list[dict[str, Any]] = []
        desired_item_labels: list[tuple[int, str, str, str, str, str]] = []
        updates: list[dict[str, Any]] = []
        batch_item_keys: list[tuple[int, str, str, str]] = []
        for row in batch:
            ws = int(row.workspace_id)
            owner = str(row.owner_id)
            src = str(row.source_id)
            uid = str(row.uid)
            body = _decode_json(row.body)
            hosts, agents = task_work_labels(body)
            search = task_search_text(body)
            if search != (row.search_text or ""):
                updates.append(
                    {
                        "k_ws": ws,
                        "k_owner": owner,
                        "k_source": src,
                        "k_uid": uid,
                        "v_search": search,
                    }
                )
            is_visible = (ws, owner, src) in visible_sources
            group_id = str(row.group_id or "")
            if is_visible and group_id:
                series_key = (ws, owner, "series", group_id[:128])
                if series_key not in seen_catalog:
                    seen_catalog.add(series_key)
                    new_catalog.append(
                        {
                            "workspace_id": ws,
                            "owner_id": owner,
                            "kind": "series",
                            "value": group_id[:128],
                        }
                    )
            if hosts or agents:
                batch_item_keys.append((ws, owner, src, uid))
                for kind, found in (("host", hosts), ("agent", agents)):
                    for value in found:
                        if is_visible:
                            cat_key = (ws, owner, kind, value)
                            if cat_key not in seen_catalog:
                                seen_catalog.add(cat_key)
                                new_catalog.append(
                                    {
                                        "workspace_id": ws,
                                        "owner_id": owner,
                                        "kind": kind,
                                        "value": value,
                                    }
                                )
                        desired_item_labels.append((ws, owner, kind, value, src, uid))
        if updates:
            conn.execute(
                sa.update(items)
                .where(
                    items.c.workspace_id == sa.bindparam("k_ws"),
                    items.c.owner_id == sa.bindparam("k_owner"),
                    items.c.source_id == sa.bindparam("k_source"),
                    items.c.uid == sa.bindparam("k_uid"),
                )
                .values(search_text=sa.bindparam("v_search")),
                updates,
            )
        if new_catalog:
            conn.execute(sa.insert(labels), new_catalog)
        if desired_item_labels:
            existing_item_labels: set[tuple[int, str, str, str, str, str]] = set()
            for offset in range(0, len(batch_item_keys), 200):
                chunk = batch_item_keys[offset : offset + 200]
                for ws, owner, kind, value, src, uid in conn.execute(
                    sa.select(
                        item_labels.c.workspace_id,
                        item_labels.c.owner_id,
                        item_labels.c.kind,
                        item_labels.c.value,
                        item_labels.c.source_id,
                        item_labels.c.uid,
                    ).where(
                        sa.tuple_(
                            item_labels.c.workspace_id,
                            item_labels.c.owner_id,
                            item_labels.c.source_id,
                            item_labels.c.uid,
                        ).in_(chunk)
                    )
                ):
                    existing_item_labels.add(
                        (int(ws), str(owner), str(kind), str(value), str(src), str(uid))
                    )
            to_insert = [
                {
                    "workspace_id": ws,
                    "owner_id": owner,
                    "kind": kind,
                    "value": value,
                    "source_id": src,
                    "uid": uid,
                }
                for ws, owner, kind, value, src, uid in desired_item_labels
                if (ws, owner, kind, value, src, uid) not in existing_item_labels
            ]
            if to_insert:
                conn.execute(sa.insert(item_labels), to_insert)
        last = batch[-1]
        last_pk = (int(last.workspace_id), str(last.owner_id), str(last.source_id), str(last.uid))


def _create_text_index(bind: sa.Connection) -> None:
    dialect = op.get_context().dialect.name
    if dialect not in {"postgresql", "cockroachdb"}:
        return
    inspector = sa.inspect(bind)
    if _has_index(inspector, "task_board_items", _TRGM_INDEX):
        return
    if dialect == "postgresql":
        op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
    op.create_index(
        _TRGM_INDEX,
        "task_board_items",
        ["search_text"],
        postgresql_using="gin",
        postgresql_ops={"search_text": "gin_trgm_ops"},
    )


def upgrade() -> None:
    """Add search_text, exact work-label tables, and range indexes; backfill idempotently."""
    if op.get_context().as_sql:
        raise RuntimeError(
            "Offline SQL upgrade of a90c20261209 is unsupported; run online so the "
            "history search backfill can execute."
        )
    bind = op.get_bind()
    with sqlite_ddl_savepoint("a90_upgrade"):
        flush_cockroachdb_schema_change()
        inspector = sa.inspect(bind)
        item_cols = {col["name"] for col in inspector.get_columns("task_board_items")}
        if "search_text" not in item_cols:
            op.add_column(
                "task_board_items",
                sa.Column("search_text", sa.String(1024), nullable=False, server_default=""),
            )
        key_cols = _index_columns(inspector, "task_board_items", _KEY_INDEX)
        if key_cols != _WIDE_KEY_COLS:
            if key_cols is not None:
                op.drop_index(_KEY_INDEX, table_name="task_board_items")
                flush_cockroachdb_schema_change()
            op.create_index(_KEY_INDEX, "task_board_items", _WIDE_KEY_COLS)
        if not _has_index(inspector, "task_board_items", _PROJECT_KEY_INDEX):
            op.create_index(
                _PROJECT_KEY_INDEX,
                "task_board_items",
                ["workspace_id", "owner_id", "project_key", "key_text", "uid", "source_id"],
            )
        if not _has_index(inspector, "task_board_items", _PROJECT_CHANGED_INDEX):
            op.create_index(
                _PROJECT_CHANGED_INDEX,
                "task_board_items",
                ["workspace_id", "owner_id", "project_key", "changed_at", "uid", "source_id"],
            )
        if not _has_index(inspector, "task_board_items", _GROUP_CLOSED_INDEX):
            op.create_index(
                _GROUP_CLOSED_INDEX,
                "task_board_items",
                ["workspace_id", "owner_id", "group_id", "closed_key", "uid", "source_id"],
            )
        existing_tables = set(inspector.get_table_names())
        if "task_board_work_labels" not in existing_tables:
            op.create_table(
                "task_board_work_labels",
                sa.Column("workspace_id", sa.BigInteger(), nullable=False, server_default="0"),
                sa.Column("owner_id", _key(128), nullable=False),
                sa.Column("kind", sa.String(8), nullable=False),
                sa.Column("value", _key(128), nullable=False),
                sa.PrimaryKeyConstraint("workspace_id", "owner_id", "kind", "value"),
            )
        if _ITEM_LABELS_TABLE not in existing_tables:
            op.create_table(
                _ITEM_LABELS_TABLE,
                sa.Column("workspace_id", sa.BigInteger(), nullable=False, server_default="0"),
                sa.Column("owner_id", _key(128), nullable=False),
                sa.Column("kind", sa.String(8), nullable=False),
                sa.Column("value", _key(128), nullable=False),
                sa.Column("source_id", _key(64), nullable=False),
                sa.Column("uid", _key(255), nullable=False),
                sa.PrimaryKeyConstraint(
                    "workspace_id", "owner_id", "kind", "value", "source_id", "uid"
                ),
            )
            op.create_index(
                _ITEM_LABELS_INDEX,
                _ITEM_LABELS_TABLE,
                ["workspace_id", "owner_id", "source_id", "uid", "kind", "value"],
            )
        elif _index_columns(inspector, _ITEM_LABELS_TABLE, _ITEM_LABELS_INDEX) != [
            "workspace_id",
            "owner_id",
            "source_id",
            "uid",
            "kind",
            "value",
        ]:
            if _has_index(inspector, _ITEM_LABELS_TABLE, _ITEM_LABELS_INDEX):
                op.drop_index(_ITEM_LABELS_INDEX, table_name=_ITEM_LABELS_TABLE)
                flush_cockroachdb_schema_change()
            op.create_index(
                _ITEM_LABELS_INDEX,
                _ITEM_LABELS_TABLE,
                ["workspace_id", "owner_id", "source_id", "uid", "kind", "value"],
            )
        flush_cockroachdb_schema_change()
        _backfill_upgrade(bind)
        flush_cockroachdb_schema_change()
        _create_text_index(bind)
        flush_cockroachdb_schema_change()


def _preflight_deeper_downgrade() -> None:
    """Run the session index refusals first when the downgrade continues past a89c20261209."""
    from omnigent.db.migrations.versions import (
        a89c20261209_add_task_board_session_tasks as session_tasks,
    )

    context = op.get_context()
    if context.as_sql:
        raise RuntimeError(
            "Offline SQL downgrade of a90c20261209 is unsupported; run online so deeper "
            "downgrade preflights can execute."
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
    if "a89c20261209" in steps:
        session_tasks._preflight_parent_downgrade()
        session_tasks._preflight_lossless_downgrade(op.get_bind())


def _preflight_lossless_downgrade(conn: sa.Connection) -> None:
    """Refuse downgrade before any DDL if compacted work labels cannot be rebuilt from body."""
    inspector = sa.inspect(conn)
    if _ITEM_LABELS_TABLE not in set(inspector.get_table_names()):
        return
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
    item_labels = sa.Table(
        _ITEM_LABELS_TABLE,
        meta,
        sa.Column("workspace_id", sa.BigInteger),
        sa.Column("owner_id", _key(128)),
        sa.Column("kind", sa.String(8)),
        sa.Column("value", _key(128)),
        sa.Column("source_id", _key(64)),
        sa.Column("uid", _key(255)),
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
            hosts, agents = task_work_labels(body)
            recoverable = {("host", h) for h in hosts} | {("agent", a) for a in agents}
            indexed = {
                (str(kind), str(val))
                for kind, val in conn.execute(
                    sa.select(item_labels.c.kind, item_labels.c.value).where(
                        item_labels.c.workspace_id == int(row.workspace_id),
                        item_labels.c.owner_id == str(row.owner_id),
                        item_labels.c.source_id == str(row.source_id),
                        item_labels.c.uid == str(row.uid),
                    )
                )
            }
            if indexed - recoverable:
                raise RuntimeError(
                    "Cannot downgrade a90c20261209: task_board_item_work_labels retains "
                    f"compacted work labels for ({row.source_id}, {row.uid}) not present in body"
                )
        last = batch[-1]
        last_pk = (int(last.workspace_id), str(last.owner_id), str(last.source_id), str(last.uid))


def downgrade() -> None:
    """Drop derived search structures and restore the narrow key index idempotently."""
    _preflight_deeper_downgrade()
    bind = op.get_bind()
    _preflight_lossless_downgrade(bind)
    with sqlite_ddl_savepoint("a90_downgrade"):
        flush_cockroachdb_schema_change()
        inspector = sa.inspect(bind)
        if op.get_context().dialect.name in {"postgresql", "cockroachdb"} and _has_index(
            inspector, "task_board_items", _TRGM_INDEX
        ):
            op.drop_index(_TRGM_INDEX, table_name="task_board_items")
            flush_cockroachdb_schema_change()
        existing_tables = set(inspector.get_table_names())
        if _ITEM_LABELS_TABLE in existing_tables:
            op.drop_table(_ITEM_LABELS_TABLE)
        if "task_board_work_labels" in existing_tables:
            op.drop_table("task_board_work_labels")
        if _has_index(inspector, "task_board_items", _GROUP_CLOSED_INDEX):
            op.drop_index(_GROUP_CLOSED_INDEX, table_name="task_board_items")
        if _has_index(inspector, "task_board_items", _PROJECT_CHANGED_INDEX):
            op.drop_index(_PROJECT_CHANGED_INDEX, table_name="task_board_items")
        if _has_index(inspector, "task_board_items", _PROJECT_KEY_INDEX):
            op.drop_index(_PROJECT_KEY_INDEX, table_name="task_board_items")
        key_cols = _index_columns(inspector, "task_board_items", _KEY_INDEX)
        if key_cols != _NARROW_KEY_COLS:
            if key_cols is not None:
                op.drop_index(_KEY_INDEX, table_name="task_board_items")
                flush_cockroachdb_schema_change()
            op.create_index(_KEY_INDEX, "task_board_items", _NARROW_KEY_COLS)
        flush_cockroachdb_schema_change()
        item_cols = {col["name"] for col in sa.inspect(bind).get_columns("task_board_items")}
        if "search_text" in item_cols:
            with op.batch_alter_table("task_board_items") as batch_op:
                batch_op.drop_column("search_text")
        flush_cockroachdb_schema_change()
