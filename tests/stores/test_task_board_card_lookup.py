"""Task card reads: relation states on the item read and the bounded relation lookup."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import event

from omnigent.db.utils import get_or_create_engine
from omnigent.server.auth import UnifiedAuthProvider
from omnigent.server.routes.task_board import create_task_board_router
from omnigent.server.task_board.models import TaskBoardLimits, parse_report, utc_text
from omnigent.stores.task_board_store import ItemQuery, TaskBoardStore

STAMP = "2026-12-08T06:30:00Z"
NOW = datetime(2026, 12, 8, 7, 0, 0, tzinfo=UTC)
OWNER = "owner@example.test"


def _task(uid: str, **changes: Any) -> dict[str, Any]:
    return {
        "@type": "Task",
        "uid": uid,
        "updated": STAMP,
        "created": "2026-12-08T05:15:00Z",
        "title": f"Task {uid}",
        "progress": "needs-action",
        **changes,
    }


def _write(store: TaskBoardStore, owner: str, source: str, *tasks: dict[str, Any]) -> None:
    payload = {"@type": "Group", "uid": "feed-1", "updated": STAMP, "entries": list(tasks)}
    report = parse_report(
        json.dumps(payload).encode(), "application/jscalendar+json", TaskBoardLimits()
    )
    store.write(owner, source, report, NOW)


def _children(*uids: str) -> dict[str, Any]:
    return {uid: {"@type": "Relation", "relation": {"child": True}} for uid in uids}


@pytest.fixture
def store(db_uri: str) -> TaskBoardStore:
    return TaskBoardStore(db_uri)


@pytest.fixture
async def api_client(store: TaskBoardStore):
    app = FastAPI()
    app.include_router(
        create_task_board_router(
            store, auth_provider=UnifiedAuthProvider(source="header", local_single_user=False)
        ),
        prefix="/v1",
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app),
        base_url="http://test",
        headers={"X-Forwarded-Email": OWNER},
    ) as client:
        yield client


def _seed_family(store: TaskBoardStore) -> None:
    _write(
        store,
        OWNER,
        "feed",
        _task("parent", progress="in-process", relatedTo=_children("c1", "c2", "c3", "missing")),
        _task("c1", progress="in-process", **{"omnigent.ai:key": "K-1"}),
        _task(
            "c2",
            progress="completed",
            progressUpdated="2026-12-08T06:00:00Z",
            **{"omnigent.ai:checklist": [{"state": "done", "text": "ship"}]},
        ),
        _task(
            "c3",
            keywords={"shelved": True},
            description="long text the lookup leaves out",
            **{"omnigent.ai:waiting": {"on": "user", "note": "pick one"}},
        ),
    )


def test_item_read_states_every_resolved_relation(store: TaskBoardStore) -> None:
    _seed_family(store)

    item = store.get_item(OWNER, "feed", "parent")

    assert item is not None
    assert item["omnigent.ai:relationStates"] == {
        "c1": {"progress": "in-process"},
        "c2": {"progress": "completed", "closed": "2026-12-08T06:00:00Z"},
        "c3": {"progress": "needs-action"},
    }
    assert item["omnigent.ai:unresolved"] == ["missing"]
    listed, _ = store.list_items(OWNER, ItemQuery(read_at=NOW.timestamp()))
    assert all("omnigent.ai:relationStates" not in entry for entry in listed)


def test_lookup_returns_slim_rows_for_known_refs_only(store: TaskBoardStore) -> None:
    _seed_family(store)
    _write(store, "other@example.test", "feed", _task("c1", title="Not yours"))

    rows = store.lookup_items(
        OWNER, [("feed", "c1"), ("feed", "c2"), ("feed", "c3"), ("feed", "nope"), ("x", "c1")]
    )

    by_uid = {row["uid"]: row for row in rows}
    assert sorted(by_uid) == ["c1", "c2", "c3"]
    assert by_uid["c1"]["title"] == "Task c1"
    assert by_uid["c1"]["omnigent.ai:key"] == "K-1"
    assert by_uid["c1"]["omnigent.ai:source"] == "feed"
    assert by_uid["c2"]["progress"] == "completed"
    assert by_uid["c2"]["progressUpdated"] == "2026-12-08T06:00:00Z"
    assert by_uid["c3"]["keywords"] == {"shelved": True}
    assert by_uid["c3"]["omnigent.ai:waiting"]["on"] == "user"
    assert "description" not in by_uid["c3"]
    assert "omnigent.ai:checklist" not in by_uid["c2"]


async def test_lookup_route_bounds_and_scopes(
    store: TaskBoardStore, api_client: httpx.AsyncClient
) -> None:
    _seed_family(store)

    found = await api_client.post(
        "/v1/me/tasks/lookup",
        json={"refs": [{"source": "feed", "uid": "c1"}, {"source": "feed", "uid": "nope"}]},
    )
    assert found.status_code == 200
    assert [row["uid"] for row in found.json()["entries"]] == ["c1"]

    too_many = await api_client.post(
        "/v1/me/tasks/lookup",
        json={"refs": [{"source": "feed", "uid": f"u{i}"} for i in range(51)]},
    )
    assert too_many.status_code == 422
    assert too_many.json()["path"] == "refs"

    stranger = await api_client.post(
        "/v1/me/tasks/lookup",
        json={"refs": [{"source": "feed", "uid": "c1"}]},
        headers={"X-Forwarded-Email": "stranger@example.test"},
    )
    assert stranger.json()["entries"] == []


def _collect_plan_nodes(node: dict[str, Any], out: list[dict[str, Any]]) -> None:
    if isinstance(node.get("Node Type"), str):
        out.append(node)
    for child in node.get("Plans", []):
        _collect_plan_nodes(child, out)


def test_card_reads_stay_flat_over_unrelated_rows(db_uri: str, store: TaskBoardStore) -> None:
    """Card open = item read + one lookup; statements do not grow with 2,000 unrelated rows."""
    children = [f"child-{i:03d}" for i in range(352)]
    family = [
        _task("lead", progress="in-process", relatedTo=_children(*children)),
        _task("mid", progress="in-process", relatedTo=_children(*children[:10])),
        *(
            _task(
                uid,
                progress="completed" if i % 10 else "in-process",
                **({"progressUpdated": STAMP} if i % 10 else {}),
            )
            for i, uid in enumerate(children)
        ),
    ]
    _write(store, OWNER, "feed", *family)
    shown = [("feed", uid) for uid in children[:20]]
    engine = get_or_create_engine(db_uri)
    captured: list[tuple[str, Any]] = []

    def record(_conn, _cursor, statement, parameters, _context, _many) -> None:
        captured.append((statement, parameters))

    def measure() -> tuple[int, int, int]:
        captured.clear()
        item = store.get_item(OWNER, "feed", "lead")
        assert item is not None and len(item["omnigent.ai:relationStates"]) == 352
        item_statements = len(captured)
        captured.clear()
        rows = store.lookup_items(OWNER, shown)
        assert len(rows) == 20
        return item_statements, len(captured), len(rows)

    event.listen(engine, "before_cursor_execute", record)
    try:
        small = measure()
        noise = [
            _task(
                f"noise-{i:04d}",
                updated=utc_text((NOW - timedelta(minutes=i)).timestamp()),
                progress="completed" if i % 2 else "needs-action",
                relatedTo=_children(f"noise-{(i + 1) % 2000:04d}"),
            )
            for i in range(2000)
        ]
        _write(store, OWNER, "noise", *noise)
        _write(store, "other@example.test", "feed", *family)
        large = measure()
        assert small == large

        if engine.dialect.name == "postgresql":
            with engine.begin() as conn:
                conn.exec_driver_sql("ANALYZE task_board_items")
            captured.clear()
            store.lookup_items(OWNER, shown)
            store.get_item(OWNER, "feed", "mid")
            item_selects = [
                (stmt, params)
                for stmt, params in captured
                if stmt.lstrip().upper().startswith("SELECT") and "FROM task_board_items" in stmt
            ]
            assert item_selects
            with engine.begin() as conn:
                # A card with a handful of relations; the 352-row set above is too large a
                # share of this small table for the planner to prefer an index.
                conn.exec_driver_sql("SET LOCAL random_page_cost = 1.1")
                for sql, params in item_selects:
                    plan = conn.exec_driver_sql(
                        f"EXPLAIN (FORMAT JSON) {sql}", params
                    ).scalar_one()
                    nodes: list[dict[str, Any]] = []
                    _collect_plan_nodes(plan[0]["Plan"], nodes)
                    types = [node["Node Type"] for node in nodes]
                    assert "Seq Scan" not in types, (sql, types)
                    conditions = " ".join(str(node.get("Index Cond", "")) for node in nodes)
                    assert "uid" in conditions, (sql, types, conditions)
    finally:
        event.remove(engine, "before_cursor_execute", record)
