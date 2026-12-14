"""Migration tests for the task board documents index across SQLite, PG, CockroachDB and MySQL."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import sqlalchemy as sa
from alembic.script import ScriptDirectory
from sqlalchemy.orm import Session

from omnigent.db.db_models import (
    SqlTaskBoardFile,
    SqlTaskBoardFileCount,
    SqlTaskBoardFileSeriesCount,
)
from omnigent.db.utils import _build_alembic_config, get_or_create_engine
from omnigent.server.task_board.models import TaskBoardLimits, parse_report
from omnigent.stores.task_board_store import TaskBoardStore
from tests.db.test_migration_task_board_follows import _alembic_command

_FILES_REVISION = "a94d20261209"
_FILES_PARENT = "a93c20261209"
_TABLES = ("task_board_files", "task_board_file_counts", "task_board_file_series_counts")
OWNER = "mig-files@example.test"


def _task(uid: str, *paths: str, group: str = "g1", **changes: Any) -> dict[str, Any]:
    return {
        "@type": "Task",
        "uid": uid,
        "updated": "2026-12-08T06:30:00Z",
        "title": f"Task {uid}",
        "progress": "needs-action",
        "omnigent.ai:group": {"id": group, "name": f"Series {group}"},
        "omnigent.ai:sourceDisplay": {
            "version": 1,
            "rows": [
                {"id": f"path-{i}", "label": "file", "value": p, "file": {"host": "Host-A"}}
                for i, p in enumerate(paths)
            ],
        },
        **changes,
    }


def _write(store: TaskBoardStore, source: str, *tasks: dict[str, Any], **group: Any) -> None:
    payload = {
        "@type": "Group",
        "uid": "feed-1",
        "updated": "2026-12-08T06:30:00Z",
        "entries": list(tasks),
        **group,
    }
    report = parse_report(
        json.dumps(payload).encode(), "application/jscalendar+json", TaskBoardLimits()
    )
    store.write(OWNER, source, report, datetime(2026, 12, 8, 7, tzinfo=UTC))


def _snapshot(
    engine: sa.Engine,
) -> tuple[set[tuple[Any, ...]], set[tuple[Any, ...]], set[tuple[Any, ...]]]:
    with Session(engine) as session:
        files = {
            (r.source_id, r.uid, r.file_id, r.project_key, r.group_id, r.is_open, r.host, r.path)
            for r in session.scalars(
                sa.select(SqlTaskBoardFile).where(SqlTaskBoardFile.owner_id == OWNER)
            )
        }
        hosts = {
            (r.project_key, r.host, r.files_n)
            for r in session.scalars(
                sa.select(SqlTaskBoardFileCount).where(SqlTaskBoardFileCount.owner_id == OWNER)
            )
        }
        series = {
            (r.project_key, r.group_id, r.files_n, r.tasks_n)
            for r in session.scalars(
                sa.select(SqlTaskBoardFileSeriesCount).where(
                    SqlTaskBoardFileSeriesCount.owner_id == OWNER
                )
            )
        }
    return files, hosts, series


def test_task_board_files_is_single_head() -> None:
    script = ScriptDirectory.from_config(_build_alembic_config("sqlite://"))
    heads = script.get_heads()
    assert len(heads) == 1, f"expected a single head, got {heads!r}"
    revision = script.get_revision(_FILES_REVISION)
    assert revision is not None and revision.down_revision == _FILES_PARENT


def test_task_board_files_backfill_equals_live_rebuild(db_uri: str) -> None:
    """Rows and counters written live equal what the migration derives from the items."""
    engine = get_or_create_engine(db_uri)
    store = TaskBoardStore(db_uri)
    _write(
        store,
        "src-a",
        _task("t1", "docs/a_design.html", "docs/b.md"),
        _task("t2", "notes/c.md", group="g2"),
        _task(
            "t3",
            "done/d.pdf",
            progress="completed",
            progressUpdated="2026-12-08T06:30:00Z",
        ),
    )
    # Case-distinct hosts and paths stay distinct (binary key collation on MySQL).
    _write(store, "src-b", _task("u1", "x/Case.md", "x/case.md", group=""))
    # A shadow source is not visible: it has no rows live or after backfill.
    _write(store, "src-hidden", _task("h1", "secret/plan.md"), **{"omnigent.ai:shadow": True})
    live = _snapshot(engine)
    assert len(live[0]) == 6
    assert {row[0] for row in live[0]} == {"src-a", "src-b"}
    assert live[2] == {
        ("src:src-a", "g1", 3, 2),
        ("src:src-a", "g2", 1, 1),
        ("src:src-b", "", 2, 1),
    }

    _alembic_command(db_uri, engine, "downgrade", _FILES_PARENT)
    try:
        names = set(sa.inspect(engine).get_table_names())
        assert not names & set(_TABLES)
        _alembic_command(db_uri, engine, "upgrade", _FILES_REVISION)
        # Pooled SQLite connections can reflect a stale index list after DDL.
        engine.dispose()
        inspector = sa.inspect(engine)
        assert inspector.get_pk_constraint("task_board_files")["constrained_columns"] == [
            "workspace_id",
            "owner_id",
            "file_id",
        ]
        indexes = {idx["name"] for idx in inspector.get_indexes("task_board_files")}
        assert "ix_task_board_files_series_modified" in indexes
        assert _snapshot(engine) == live
    finally:
        _alembic_command(db_uri, engine, "upgrade", "head")
