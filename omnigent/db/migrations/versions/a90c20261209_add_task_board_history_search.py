"""Add task board history search text, workedBy label columns, and the label table.

The history query matches a substring of key, title, and next step. PostgreSQL gets a
``pg_trgm`` GIN index and CockroachDB a trigram inverted index on ``search_text``. MySQL
keeps no full-text index: ``MATCH`` always reads the whole InnoDB full-text index across
every owner, so it would grow with unrelated rows; the bounded btree range plus ``LIKE``
serves it instead. SQLite uses the same ``LIKE`` residual.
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
from omnigent.server.task_board.models import (
    joined_work_labels,
    task_search_text,
    task_work_labels,
)

revision: str = "a90c20261209"
down_revision: str | Sequence[str] | None = "a89c20261209"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_BATCH_SIZE = 500
_TRGM_INDEX = "ix_task_board_items_search_trgm"
_KEY_INDEX = "ix_task_board_items_key_text"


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
        sa.Column("search_text", sa.String(1024)),
        sa.Column("work_hosts", _key(512)),
        sa.Column("work_agents", _key(512)),
    )
    labels = sa.Table(
        "task_board_work_labels",
        meta,
        sa.Column("workspace_id", sa.BigInteger),
        sa.Column("owner_id", _key(128)),
        sa.Column("kind", sa.String(8)),
        sa.Column("value", _key(128)),
    )
    seen: set[tuple[int, str, str, str]] = set()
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
        new_labels: list[dict[str, Any]] = []
        updates: list[dict[str, Any]] = []
        for row in batch:
            body = _decode_json(row.body)
            hosts, agents = task_work_labels(body)
            values = {
                "v_search": task_search_text(body),
                "v_hosts": joined_work_labels(hosts),
                "v_agents": joined_work_labels(agents),
            }
            if any(values.values()):
                updates.append(
                    {
                        "k_ws": row.workspace_id,
                        "k_owner": row.owner_id,
                        "k_source": row.source_id,
                        "k_uid": row.uid,
                        **values,
                    }
                )
            for kind, found in (("host", hosts), ("agent", agents)):
                for value in found:
                    label = (int(row.workspace_id), str(row.owner_id), kind, value[:128])
                    if label not in seen:
                        seen.add(label)
                        new_labels.append(
                            dict(
                                zip(
                                    ("workspace_id", "owner_id", "kind", "value"),
                                    label,
                                    strict=True,
                                )
                            )
                        )
        if updates:
            conn.execute(
                sa.update(items)
                .where(
                    items.c.workspace_id == sa.bindparam("k_ws"),
                    items.c.owner_id == sa.bindparam("k_owner"),
                    items.c.source_id == sa.bindparam("k_source"),
                    items.c.uid == sa.bindparam("k_uid"),
                )
                .values(
                    search_text=sa.bindparam("v_search"),
                    work_hosts=sa.bindparam("v_hosts"),
                    work_agents=sa.bindparam("v_agents"),
                ),
                updates,
            )
        if new_labels:
            conn.execute(sa.insert(labels), new_labels)
        last = batch[-1]
        last_pk = (int(last.workspace_id), str(last.owner_id), str(last.source_id), str(last.uid))


def _create_text_index() -> None:
    dialect = op.get_context().dialect.name
    if dialect not in {"postgresql", "cockroachdb"}:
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
    """Add search columns and the label table, widen the key index, and backfill."""
    if op.get_context().as_sql:
        raise RuntimeError(
            "Offline SQL upgrade of a90c20261209 is unsupported; run online so the "
            "history search backfill can execute."
        )
    with op.batch_alter_table("task_board_items") as batch_op:
        batch_op.add_column(
            sa.Column("search_text", sa.String(1024), nullable=False, server_default="")
        )
        batch_op.add_column(sa.Column("work_hosts", _key(512), nullable=False, server_default=""))
        batch_op.add_column(sa.Column("work_agents", _key(512), nullable=False, server_default=""))
    op.drop_index(_KEY_INDEX, table_name="task_board_items")
    op.create_index(
        _KEY_INDEX,
        "task_board_items",
        ["workspace_id", "owner_id", "key_text", "uid", "source_id"],
    )
    op.create_table(
        "task_board_work_labels",
        sa.Column("workspace_id", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("owner_id", _key(128), nullable=False),
        sa.Column("kind", sa.String(8), nullable=False),
        sa.Column("value", _key(128), nullable=False),
        sa.PrimaryKeyConstraint("workspace_id", "owner_id", "kind", "value"),
    )
    flush_cockroachdb_schema_change()
    _backfill_upgrade(op.get_bind())
    flush_cockroachdb_schema_change()
    _create_text_index()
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


def downgrade() -> None:
    """Drop derived search columns, the label table, and restore the narrow key index."""
    _preflight_deeper_downgrade()
    if op.get_context().dialect.name in {"postgresql", "cockroachdb"}:
        op.drop_index(_TRGM_INDEX, table_name="task_board_items")
        flush_cockroachdb_schema_change()
    op.drop_table("task_board_work_labels")
    op.drop_index(_KEY_INDEX, table_name="task_board_items")
    op.create_index(_KEY_INDEX, "task_board_items", ["workspace_id", "owner_id", "key_text"])
    flush_cockroachdb_schema_change()
    with op.batch_alter_table("task_board_items") as batch_op:
        batch_op.drop_column("work_agents")
        batch_op.drop_column("work_hosts")
        batch_op.drop_column("search_text")
    flush_cockroachdb_schema_change()
