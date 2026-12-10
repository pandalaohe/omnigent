"""Tests for reported-task board_mark (shelved/closed), source restore, waiting clear, cost."""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
from fastapi import FastAPI
from sqlalchemy import event

from omnigent.db.utils import get_or_create_engine
from omnigent.server.auth import UnifiedAuthProvider
from omnigent.server.routes.task_board import create_task_board_router
from omnigent.server.task_board.models import TaskBoardLimits, parse_report, utc_text
from omnigent.server.task_board.overview import read_task_board_overview
from omnigent.server.task_board.tree import read_task_board_tree
from omnigent.stores.task_board_attention_store import AttentionStore
from omnigent.stores.task_board_store import TaskBoardStore

OWNER = "user-board-mark@example.test"


def _collect_plan_nodes(node: dict[str, Any], out: list[str]) -> None:
    node_type = node.get("Node Type")
    if isinstance(node_type, str):
        out.append(node_type)
    for child in node.get("Plans", []) or []:
        _collect_plan_nodes(child, out)


def _collect_scan_work(node: dict[str, Any], out: list[tuple[str, int]]) -> None:
    node_type = node.get("Node Type")
    if isinstance(node_type, str) and "Scan" in node_type:
        out.append(
            (
                node_type,
                int(node.get("Actual Rows", 0)) + int(node.get("Rows Removed by Filter", 0)),
            )
        )
    for child in node.get("Plans", []) or []:
        _collect_scan_work(child, out)


def _report(
    store: TaskBoardStore,
    source: str,
    tasks: list[dict[str, Any]],
    *,
    when: datetime,
    project_id: str | None = "proj-alpha",
) -> None:
    payload = {
        "@type": "Group",
        "uid": f"feed-{source}",
        "updated": utc_text(when.timestamp()),
        "entries": tasks,
    }
    report = parse_report(
        json.dumps(payload).encode(), "application/jscalendar+json", TaskBoardLimits()
    )
    store.write(OWNER, source, report, when)
    if project_id is not None:
        store.assign_source_project(OWNER, source, project_id)


def _task(
    uid: str, *, updated: datetime, progress: str = "in-process", title: str = "Stalled work"
) -> dict[str, Any]:
    stamp = utc_text(updated.timestamp())
    return {
        "@type": "Task",
        "uid": uid,
        "updated": stamp,
        "progressUpdated": stamp,
        "title": title,
        "progress": progress,
        "omnigent.ai:group": {"id": "ser-1", "name": "Series One"},
    }


def test_reported_task_board_mark_hides_and_restores_on_upstream_change(db_uri: str) -> None:
    now = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)
    stale = now - timedelta(days=5)
    store = TaskBoardStore(db_uri)
    attention = AttentionStore(db_uri, board=store)

    _report(
        store,
        "tracker-a",
        [
            _task("t-shelve", updated=stale, title="Reported shelved"),
            _task("t-close", updated=stale, title="Reported closed"),
            _task("t-keep", updated=stale, title="Reported open"),
        ],
        when=stale,
    )

    # Before marking: all 3 reported tasks are in stalled/open.
    before = read_task_board_overview(store, OWNER, project=None, now=now.timestamp())
    assert {item["uid"] for item in before["waiting"]["stalled"]} == {
        "t-shelve",
        "t-close",
        "t-keep",
    }

    shelved_rec = attention.set(OWNER, "user:me", "tracker-a/t-shelve", board_mark="shelved")
    closed_rec = attention.set(OWNER, "user:me", "tracker-a/t-close", board_mark="closed")
    assert shelved_rec["board_mark"] == "shelved"
    assert shelved_rec["board_mark_source_updated"] is not None
    assert closed_rec["board_mark"] == "closed"

    # Re-sending identical feed leaves both marks intact and hidden from stalled/open lists.
    _report(
        store,
        "tracker-a",
        [
            _task("t-shelve", updated=stale, title="Reported shelved"),
            _task("t-close", updated=stale, title="Reported closed"),
            _task("t-keep", updated=stale, title="Reported open"),
        ],
        when=now - timedelta(hours=1),
        project_id=None,
    )

    after_mark = read_task_board_overview(store, OWNER, project=None, now=now.timestamp())
    assert [item["uid"] for item in after_mark["waiting"]["stalled"]] == ["t-keep"]
    assert after_mark["tiles"]["shelved"] >= 1

    proj_stats = {p["key"]: p for p in after_mark["projects"]}["proj-alpha"]
    # Closed task does not count as open; shelved task moves from open to shelved.
    assert proj_stats["open"] == 1
    assert proj_stats["shelved"] == 1
    assert proj_stats["stalled"] == 1

    tree = read_task_board_tree(store, OWNER, project="proj-alpha", now=now.timestamp())
    tree_proj = {p["key"]: p for p in tree["projects"]}["proj-alpha"]
    assert tree_proj["open"] == 2
    assert tree_proj["activeOpen"] == 1
    assert tree_proj["shelved"] == 1

    # Clearing mark restores immediately (undo action).
    cleared = attention.set(OWNER, "user:me", "tracker-a/t-close", board_mark=None)
    assert cleared["board_mark"] is None
    assert cleared["board_mark_source_updated"] is None

    # Upstream change on t-shelve clears its board mark automatically.
    changed_at = now - timedelta(minutes=5)
    _report(
        store,
        "tracker-a",
        [
            _task("t-shelve", updated=changed_at, title="Reported shelved updated"),
            _task("t-close", updated=stale, title="Reported closed"),
            _task("t-keep", updated=stale, title="Reported open"),
        ],
        when=changed_at,
        project_id=None,
    )
    assert attention.get(OWNER, "tracker-a/t-shelve")["board_mark"] is None
    restored = read_task_board_overview(store, OWNER, project=None, now=now.timestamp())
    assert {item["uid"] for item in restored["waiting"]["stalled"]} == {"t-close", "t-keep"}
    assert "t-shelve" in {item["uid"] for item in restored["now"]["items"]}
    assert restored["tiles"]["shelved"] == 0


@pytest.mark.asyncio
async def test_native_patch_clears_waiting_note_and_reported_mark_route(db_uri: str) -> None:
    store = TaskBoardStore(db_uri)
    auth = UnifiedAuthProvider(source="header", local_single_user=False)
    app = FastAPI()
    app.include_router(
        create_task_board_router(store, auth_provider=auth, native_attention=True),
        prefix="/v1",
    )
    now = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)
    created = store.native_create(
        OWNER,
        "user:me",
        {"title": "Native wait", "progress": "in-process"},
    )
    # Seed a recorded waiting note via native_patch (must accept waiting field & None clear).
    updated = store.native_patch(
        OWNER,
        "user:me",
        created["uid"],
        {
            "omnigent.ai:waiting": {
                "on": "user",
                "note": "Check staging",
                "since": utc_text(now.timestamp()),
            }
        },
    )
    assert updated["omnigent.ai:waiting"]["note"] == "Check staging"

    _report(
        store,
        "tracker-b",
        [_task("rep-1", updated=now - timedelta(days=4), title="Upstream task")],
        when=now - timedelta(days=4),
    )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        res = await client.patch(
            f"/v1/me/tasks/native?uid={created['uid']}",
            json={"waiting": None},
            headers={"X-Forwarded-Email": OWNER},
        )
        assert res.status_code == 200, res.text
        assert "omnigent.ai:waiting" not in res.json()

        mark_res = await client.patch(
            "/v1/me/tasks/attention/item",
            params={"ref": "tracker-b/rep-1"},
            json={"board_mark": "shelved"},
            headers={"X-Forwarded-Email": OWNER},
        )
        assert mark_res.status_code == 200, mark_res.text
        assert mark_res.json()["board_mark"] == "shelved"
        assert mark_res.json()["board_mark_active"] is True


def test_board_mark_overview_query_stays_indexed_at_2200_rows(db_uri: str) -> None:
    engine = get_or_create_engine(db_uri)
    store = TaskBoardStore(db_uri)
    attention = AttentionStore(db_uri, board=store)
    now = time.time()
    stale = datetime.fromtimestamp(now - 5 * 86400, tz=UTC)

    _report(
        store,
        "tracker-cost",
        [_task("marked-1", updated=stale), _task("open-1", updated=stale)],
        when=stale,
    )
    attention.set(OWNER, "user:me", "tracker-cost/marked-1", board_mark="closed")

    # Insert 2,200 unmarked attention rows so only an index on board_mark avoids a full scan.
    with sa.orm.Session(engine) as session:
        rows = [
            {
                "workspace_id": 0,
                "owner_id": OWNER,
                "ref": f"noise/{i}",
                "star": 0,
                "watch": False,
                "snooze_on_activity": False,
                "checklist": [],
                "updated_at": now,
                "board_mark": None,
                "board_mark_source_updated": None,
            }
            for i in range(2200)
        ]
        from omnigent.db.db_models import SqlTaskBoardAttention

        session.execute(sa.insert(SqlTaskBoardAttention), rows)
        if engine.dialect.name == "postgresql":
            session.execute(sa.text("ANALYZE task_board_attention"))
        session.commit()

    captured: list[tuple[str, Any]] = []

    def _capture(
        _conn: Any, _cursor: Any, statement: str, parameters: Any, _ctx: Any, _many: bool
    ) -> None:
        if "task_board_attention" in statement and "board_mark" in statement:
            captured.append((statement, parameters))

    event.listen(engine, "before_cursor_execute", _capture)
    try:
        ov = read_task_board_overview(store, OWNER, project=None, now=now)
        assert [item["uid"] for item in ov["waiting"]["stalled"]] == ["open-1"]
        assert captured, "expected board_mark lookup query"
        if engine.dialect.name == "postgresql":
            with engine.begin() as conn:
                conn.exec_driver_sql("SET LOCAL random_page_cost = 1.1")
                sql, params = captured[0]
                plan_json = conn.exec_driver_sql(
                    f"EXPLAIN (ANALYZE, FORMAT JSON) {sql}", params
                ).scalar_one()
                root = plan_json[0]["Plan"]
                nodes: list[str] = []
                _collect_plan_nodes(root, nodes)
                assert "Seq Scan" not in nodes, f"unexpected Seq Scan: {nodes}"
                assert any("Index" in n for n in nodes), f"missing Index scan: {nodes}"
                work: list[tuple[str, int]] = []
                _collect_scan_work(root, work)
                assert all(rows_read <= 20 for _, rows_read in work), work
    finally:
        event.remove(engine, "before_cursor_execute", _capture)
