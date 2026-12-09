"""Per-project task counters for the History summary: deltas, extremes, recount, cost."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import event, select
from sqlalchemy.orm import Session

from omnigent.db.db_models import SqlTaskBoardItem, SqlTaskBoardSource
from omnigent.db.utils import get_or_create_engine
from omnigent.server.task_board.models import (
    OPEN_PROGRESS,
    TaskBoardLimits,
    parse_report,
    utc_text,
)
from omnigent.stores.task_board_snapshots import is_counter_visible
from omnigent.stores.task_board_store import (
    TaskBoardStore,
    _created_timestamp,
    _hour_bucket,
)

OWNER = "owner@example.test"
OTHER = "other@example.test"
STAMP = "2026-12-08T06:30:00Z"
NOW = datetime(2026, 12, 8, 7, 0, 0, tzinfo=UTC)


def _task(uid: str, **changes: Any) -> dict[str, Any]:
    return {
        "@type": "Task",
        "uid": uid,
        "updated": STAMP,
        "created": "2026-12-08T01:10:00Z",
        "title": f"Task {uid}",
        "progress": "needs-action",
        **changes,
    }


def _closed(uid: str, at: str, progress: str = "completed", **changes: Any) -> dict[str, Any]:
    return _task(uid, progress=progress, progressUpdated=at, **changes)


def _group(*tasks: dict[str, Any], **changes: Any) -> dict[str, Any]:
    return {"@type": "Group", "uid": "feed", "updated": STAMP, "entries": list(tasks), **changes}


def _write(store: TaskBoardStore, source: str, payload: dict[str, Any], owner: str = OWNER):
    report = parse_report(
        json.dumps(payload).encode(), "application/jscalendar+json", TaskBoardLimits()
    )
    return store.write(owner, source, report, NOW)


def _summary(store: TaskBoardStore, owner: str = OWNER) -> dict[str, dict[str, Any]]:
    return {row["project"]: row for row in store.read_project_summary(owner)["projects"]}


def _recount(db_uri: str, owner: str = OWNER) -> dict[str, dict[str, Any]]:
    """Recount every project's totals from the items, the way the counters define them."""
    engine = get_or_create_engine(db_uri)
    totals: dict[str, dict[str, Any]] = {}
    with Session(engine) as session:
        sources = {
            row.source_id: is_counter_visible(row)
            for row in session.scalars(
                select(SqlTaskBoardSource).where(SqlTaskBoardSource.owner_id == owner)
            )
        }
        for row in session.scalars(
            select(SqlTaskBoardItem).where(
                SqlTaskBoardItem.owner_id == owner, SqlTaskBoardItem.gone_at.is_(None)
            )
        ):
            if not sources.get(row.source_id, False):
                continue
            entry = totals.setdefault(
                row.project_key,
                {"open": 0, "done": 0, "cancelled": 0, "first": None, "last": None},
            )
            if row.progress in OPEN_PROGRESS:
                entry["open"] += 1
            elif row.progress == "completed":
                entry["done"] += 1
                if row.closed_key is not None and (
                    entry["last"] is None or row.closed_key > entry["last"]
                ):
                    entry["last"] = row.closed_key
            else:
                entry["cancelled"] += 1
            opened = _hour_bucket(_created_timestamp(row.body, row.source_updated))
            if entry["first"] is None or opened < entry["first"]:
                entry["first"] = opened
    return {
        project: {
            "project": project,
            "open": entry["open"],
            "done": entry["done"],
            "cancelled": entry["cancelled"],
            "firstAt": utc_text(float(entry["first"])) if entry["first"] is not None else None,
            "lastDoneAt": utc_text(float(entry["last"])) if entry["last"] is not None else None,
        }
        for project, entry in totals.items()
    }


def _assert_recount(store: TaskBoardStore, db_uri: str) -> dict[str, dict[str, Any]]:
    summary = _summary(store)
    assert summary == _recount(db_uri)
    return summary


@pytest.fixture
def store(db_uri: str) -> TaskBoardStore:
    return TaskBoardStore(db_uri)


def test_close_reopen_cancel_gone_and_reports_move_project_counters(
    store: TaskBoardStore, db_uri: str
) -> None:
    _write(
        store,
        "feed-a",
        _group(
            _task("a-1", created="2026-12-08T01:10:00Z"),
            _task("a-2", created="2026-12-08T03:20:00Z"),
            _closed("a-3", "2026-12-08T05:00:00Z", created="2026-12-08T02:00:00Z"),
            _closed("a-4", "2026-12-08T04:00:00Z", progress="cancelled"),
            _closed("a-5", "2026-12-08T04:30:00Z", progress="failed"),
        ),
    )
    row = _assert_recount(store, db_uri)["src:feed-a"]
    assert (row["open"], row["done"], row["cancelled"]) == (2, 1, 2)
    assert row["firstAt"] == "2026-12-08T01:00:00Z"
    assert row["lastDoneAt"] == "2026-12-08T05:00:00Z"

    # Close a-1 later than a-3: last done moves forward, open drops.
    _write(
        store,
        "feed-a",
        _closed(
            "a-1",
            "2026-12-08T06:00:00Z",
            created="2026-12-08T01:10:00Z",
            updated="2026-12-08T06:40:00Z",
        ),
    )
    row = _assert_recount(store, db_uri)["src:feed-a"]
    assert (row["open"], row["done"]) == (1, 2)
    assert row["lastDoneAt"] == "2026-12-08T06:00:00Z"

    # Reopen the newest done task: last done falls back to a-3.
    _write(
        store,
        "feed-a",
        _task("a-1", created="2026-12-08T01:10:00Z", updated="2026-12-08T06:50:00Z"),
    )
    row = _assert_recount(store, db_uri)["src:feed-a"]
    assert (row["open"], row["done"]) == (2, 1)
    assert row["lastDoneAt"] == "2026-12-08T05:00:00Z"

    # The earliest task goes away (complete report): first opened hour moves to a-3's.
    _write(
        store,
        "feed-a",
        _group(
            _task("a-2", created="2026-12-08T03:20:00Z"),
            _closed("a-3", "2026-12-08T05:00:00Z", created="2026-12-08T02:00:00Z"),
            _closed("a-4", "2026-12-08T04:00:00Z", progress="cancelled"),
            _closed("a-5", "2026-12-08T04:30:00Z", progress="failed"),
            updated="2026-12-08T06:55:00Z",
            **{"omnigent.ai:complete": "all"},
        ),
    )
    row = _assert_recount(store, db_uri)["src:feed-a"]
    assert row["open"] == 1
    assert row["firstAt"] == "2026-12-08T01:00:00Z"  # a-4 / a-5 carry the default created


def test_extremes_recompute_when_the_extreme_item_leaves(
    store: TaskBoardStore, db_uri: str
) -> None:
    _write(
        store,
        "feed-b",
        _group(
            _closed("b-1", "2026-12-08T02:00:00Z", created="2026-12-07T10:00:00Z"),
            _closed("b-2", "2026-12-08T04:00:00Z", created="2026-12-08T03:00:00Z"),
        ),
    )
    row = _assert_recount(store, db_uri)["src:feed-b"]
    assert row["firstAt"] == "2026-12-07T10:00:00Z"
    assert row["lastDoneAt"] == "2026-12-08T04:00:00Z"

    _write(
        store,
        "feed-b",
        _group(
            _closed("b-2", "2026-12-08T04:00:00Z", created="2026-12-08T03:00:00Z"),
            updated="2026-12-08T06:40:00Z",
            **{"omnigent.ai:complete": "all"},
        ),
    )
    row = _assert_recount(store, db_uri)["src:feed-b"]
    assert row["firstAt"] == "2026-12-08T03:00:00Z"

    # Cancelling the only done task clears last done but keeps the row.
    _write(
        store,
        "feed-b",
        _closed(
            "b-2",
            "2026-12-08T06:00:00Z",
            progress="cancelled",
            created="2026-12-08T03:00:00Z",
            updated="2026-12-08T06:45:00Z",
        ),
    )
    row = _assert_recount(store, db_uri)["src:feed-b"]
    assert (row["done"], row["cancelled"], row["lastDoneAt"]) == (0, 1, None)


def test_shadow_reassignment_and_delete_move_project_counters(
    store: TaskBoardStore, db_uri: str
) -> None:
    _write(
        store,
        "feed-c",
        _group(_task("c-1"), _closed("c-2", "2026-12-08T05:00:00Z")),
    )
    _write(store, "feed-d", _group(_closed("d-1", "2026-12-08T03:00:00Z")))
    assert set(_assert_recount(store, db_uri)) == {"src:feed-c", "src:feed-d"}

    _write(store, "feed-c", _group(updated="2026-12-08T06:40:00Z", **{"omnigent.ai:shadow": True}))
    assert set(_assert_recount(store, db_uri)) == {"src:feed-d"}
    _write(
        store, "feed-c", _group(updated="2026-12-08T06:41:00Z", **{"omnigent.ai:shadow": False})
    )
    assert set(_assert_recount(store, db_uri)) == {"src:feed-c", "src:feed-d"}

    # Both sources move into one project: the project holds both, the old keys are gone.
    project = "f" * 32
    assert store.assign_source_project(OWNER, "feed-c", project) is not None
    assert store.assign_source_project(OWNER, "feed-d", project) is not None
    summary = _assert_recount(store, db_uri)
    assert set(summary) == {project}
    assert (summary[project]["open"], summary[project]["done"]) == (1, 2)
    assert summary[project]["lastDoneAt"] == "2026-12-08T05:00:00Z"

    # Deleting the source holding the latest done task falls back to the other source's.
    assert store.delete_source(OWNER, "feed-c")
    summary = _assert_recount(store, db_uri)
    assert (summary[project]["open"], summary[project]["done"]) == (0, 1)
    assert summary[project]["lastDoneAt"] == "2026-12-08T03:00:00Z"

    assert store.delete_source(OWNER, "feed-d")
    assert _assert_recount(store, db_uri) == {}


def test_native_close_reopen_and_cancel_move_project_counters(
    store: TaskBoardStore, db_uri: str
) -> None:
    created = store.native_create(OWNER, "user", {"title": "Native one", "project": "a" * 32})
    uid = created["uid"]
    project = _summary(store)
    assert len(project) == 1
    key = next(iter(project))
    assert project[key]["open"] == 1

    store.native_close(OWNER, "user", uid, "done", close_gate="off")
    row = _assert_recount(store, db_uri)[key]
    assert (row["open"], row["done"]) == (0, 1)
    assert row["lastDoneAt"] is not None

    store.native_reopen(OWNER, "user", uid)
    row = _assert_recount(store, db_uri)[key]
    assert (row["open"], row["done"], row["lastDoneAt"]) == (1, 0, None)

    store.native_close(OWNER, "user", uid, "cancelled", close_gate="off")
    row = _assert_recount(store, db_uri)[key]
    assert (row["open"], row["cancelled"]) == (0, 1)


def test_summary_and_progress_write_cost_stay_flat_with_unrelated_rows(
    store: TaskBoardStore, db_uri: str
) -> None:
    engine = get_or_create_engine(db_uri)
    _write(store, "target", _group(*(_task(f"t-{index:02d}") for index in range(10))))

    def noise(owner: str, start: int, count: int) -> None:
        _write(
            store,
            "noise",
            _group(
                *(
                    _closed(f"n-{index:05d}", "2026-12-08T04:00:00Z")
                    for index in range(start, start + count)
                ),
                updated=f"2026-12-08T06:{30 + start // 1000:02d}:00Z",
            ),
            owner=owner,
        )

    noise(OWNER, 0, 50)
    noise(OTHER, 0, 50)
    captured: list[str] = []

    def record(_conn, _cursor, statement, _parameters, _context, _executemany):
        if statement.lstrip().upper().startswith(("SELECT", "INSERT", "UPDATE", "DELETE")):
            captured.append(statement)

    def measure(round_index: int) -> tuple[int, int, int]:
        captured.clear()
        store.read_project_summary(OWNER)
        summary_count = len(captured)
        captured.clear()
        _write(
            store,
            "target",
            _closed(
                "t-00",
                f"2026-12-08T05:0{round_index}:00Z",
                updated=f"2026-12-08T06:{40 + 2 * round_index}:00Z",
            ),
        )
        close_count = len(captured)
        captured.clear()
        _write(store, "target", _task("t-00", updated=f"2026-12-08T06:{41 + 2 * round_index}:00Z"))
        reopen_count = len(captured)
        return summary_count, close_count, reopen_count

    event.listen(engine, "before_cursor_execute", record)
    try:
        measure(0)  # settle first-write effects so both measured rounds see the same transition
        small = measure(1)
        noise(OWNER, 50, 2000)
        noise(OTHER, 50, 2000)
        large = measure(5)
    finally:
        event.remove(engine, "before_cursor_execute", record)
    assert large == small, f"statement counts grew with unrelated rows: {small} -> {large}"
    assert large[0] == 1
    assert _summary(store) == _recount(db_uri)

    if engine.dialect.name != "postgresql":
        return
    # The table holds one row per project, so force the planner off a sequential scan to prove
    # the primary key serves the owner's range.
    with engine.begin() as conn:
        conn.exec_driver_sql("SET LOCAL enable_seqscan = off")
        plan = json.dumps(
            conn.exec_driver_sql(
                "EXPLAIN (FORMAT JSON) SELECT project_key, open_n FROM task_board_project_counts "
                "WHERE workspace_id = 0 AND owner_id = %(owner)s ORDER BY project_key",
                {"owner": OWNER},
            ).scalar_one()
        )
    assert "Index" in plan and "Seq Scan" not in plan, plan


def test_extremes_are_not_reread_when_their_holder_stays_counted(
    store: TaskBoardStore, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Closing the earliest task or moving the latest done task re-reads no extreme."""
    from omnigent.stores import task_board_store as module

    _write(
        store,
        "feed-e",
        _group(
            _task("e-1", created="2026-12-07T10:00:00Z"),
            _closed("e-2", "2026-12-08T05:00:00Z", created="2026-12-08T03:00:00Z"),
        ),
    )

    def fail(*_args: Any) -> None:
        raise AssertionError("extreme re-read on a write that keeps it")

    monkeypatch.setattr(module, "_first_opened_hour", fail)
    monkeypatch.setattr(module, "_last_done_time", fail)
    _write(
        store,
        "feed-e",
        _closed(
            "e-1",
            "2026-12-08T04:00:00Z",
            progress="cancelled",
            created="2026-12-07T10:00:00Z",
            updated="2026-12-08T06:40:00Z",
        ),
    )
    _write(
        store,
        "feed-e",
        _closed(
            "e-2",
            "2026-12-08T05:00:00Z",
            created="2026-12-08T03:00:00Z",
            updated="2026-12-08T06:41:00Z",
            **{"omnigent.ai:group": {"id": "other-series"}},
        ),
    )
    row = _assert_recount(store, db_uri)["src:feed-e"]
    assert row["firstAt"] == "2026-12-07T10:00:00Z"
    assert row["lastDoneAt"] == "2026-12-08T05:00:00Z"
