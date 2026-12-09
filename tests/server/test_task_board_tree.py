"""Server tests and cost proof for GET /v1/me/tasks/tree."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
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
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from omnigent.stores.task_board_store import TaskBoardStore

NOW = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
OWNER = "tree-owner@example.test"


def _task(uid: str, *, updated: datetime = NOW, **extra: Any) -> dict[str, Any]:
    return {
        "@type": "Task",
        "uid": uid,
        "updated": utc_text(updated.timestamp()),
        "title": extra.pop("title", f"Task {uid}"),
        **extra,
    }


def _group(*tasks: dict[str, Any], updated: datetime = NOW, **extra: Any) -> dict[str, Any]:
    return {
        "@type": "Group",
        "uid": extra.pop("uid", "feed-group"),
        "updated": utc_text(updated.timestamp()),
        "entries": list(tasks),
        **extra,
    }


def _parse(payload: dict[str, Any]) -> Any:
    return parse_report(
        json.dumps(payload).encode(),
        "application/jscalendar+json",
        TaskBoardLimits(),
    )


@pytest.fixture
def store(db_uri: str) -> TaskBoardStore:
    return TaskBoardStore(db_uri)


@pytest.fixture
def project_store(db_uri: str) -> SqlAlchemyProjectStore:
    return SqlAlchemyProjectStore(db_uri)


@pytest.fixture
async def tree_client(
    store: TaskBoardStore, project_store: SqlAlchemyProjectStore
) -> AsyncIterator[httpx.AsyncClient]:
    app = FastAPI()
    app.state.project_store = project_store
    app.include_router(
        create_task_board_router(
            store,
            auth_provider=UnifiedAuthProvider(source="header", local_single_user=False),
        ),
        prefix="/v1",
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app),
        base_url="http://test",
        headers={"X-Forwarded-Email": OWNER},
    ) as client:
        yield client


def _collect_plan_nodes(plan: dict[str, Any], out: list[str]) -> None:
    node_type = plan.get("Node Type")
    if isinstance(node_type, str):
        out.append(node_type)
    for child in plan.get("Plans", []) or []:
        if isinstance(child, dict):
            _collect_plan_nodes(child, out)


def _collect_scan_work(plan: dict[str, Any], out: list[tuple[str, int]]) -> None:
    node_type = plan.get("Node Type")
    if isinstance(node_type, str) and "Scan" in node_type:
        actual = int(plan.get("Actual Rows", 0) or 0)
        removed = int(plan.get("Rows Removed by Filter", 0) or 0) + int(
            plan.get("Rows Removed by Index Recheck", 0) or 0
        )
        out.append((node_type, actual + removed))
    for child in plan.get("Plans", []) or []:
        if isinstance(child, dict):
            _collect_scan_work(child, out)


async def test_tree_endpoint_reads_scope_counts_and_opened_project_now(
    tree_client: httpx.AsyncClient,
    store: TaskBoardStore,
    project_store: SqlAlchemyProjectStore,
) -> None:
    """Tree reads counter rows for all projects and computes now counts only for opened project."""
    proj_alpha = project_store.create("11111111111111111111111111111111", "Alpha Workspace", OWNER)
    proj_beta = project_store.create("22222222222222222222222222222222", "Beta Service", OWNER)

    alpha_tasks = [
        _task(
            "a-wait",
            updated=NOW - timedelta(hours=30),
            progress="in-process",
            **{
                "omnigent.ai:key": "ALP-1",
                "omnigent.ai:group": {"id": "CORE", "name": "Core Engine"},
                "omnigent.ai:waiting": {"on": "user", "note": "Approve schema"},
            },
        ),
        _task(
            "a-run",
            updated=NOW - timedelta(hours=1),
            progress="in-process",
            **{
                "omnigent.ai:key": "ALP-2",
                "omnigent.ai:group": {"id": "CORE", "name": "Core Engine"},
                "omnigent.ai:workedBy": [
                    {
                        "session": "sess-1",
                        "agent": "claude",
                        "host": "bench",
                        "from": utc_text((NOW - timedelta(hours=1)).timestamp()),
                    }
                ],
            },
        ),
        _task(
            "a-quiet",
            updated=NOW - timedelta(days=5),
            progress="in-process",
            **{
                "omnigent.ai:key": "ALP-3",
                "omnigent.ai:group": {"id": "BACKLOG", "name": "Backlog"},
            },
        ),
        _task(
            "a-shelf",
            updated=NOW - timedelta(hours=2),
            progress="in-process",
            keywords={"shelved": True},
            **{
                "omnigent.ai:key": "ALP-4",
                "omnigent.ai:group": {"id": "PARKED", "name": "Parked Work"},
            },
        ),
    ]
    beta_tasks = [
        _task(
            "b-1",
            updated=NOW - timedelta(minutes=30),
            progress="in-process",
            **{
                "omnigent.ai:key": "BET-1",
                "omnigent.ai:group": {"id": "API", "name": "API Layer"},
            },
        ),
    ]

    store.write(
        OWNER,
        "alpha-feed",
        _parse(_group(*alpha_tasks, title="Alpha Feed")),
        NOW - timedelta(days=5),
    )
    store.assign_source_project(OWNER, "alpha-feed", proj_alpha.id)
    store.write(
        OWNER,
        "beta-feed",
        _parse(_group(*beta_tasks, title="Beta Feed")),
        NOW - timedelta(days=5),
    )
    store.assign_source_project(OWNER, "beta-feed", proj_beta.id)

    # Without project param: only scope counts are read; nowComputed is False everywhere.
    resp_all = await tree_client.get("/v1/me/tasks/tree")
    assert resp_all.status_code == 200
    body_all = resp_all.json()
    assert body_all["openProject"] is None
    assert body_all["seriesDone"] is None
    by_key = {p["key"]: p for p in body_all["projects"]}
    assert set(by_key) == {proj_alpha.id, proj_beta.id}
    assert by_key[proj_alpha.id]["name"] == "Alpha Workspace"
    assert by_key[proj_alpha.id]["open"] == 4
    assert by_key[proj_alpha.id]["nowComputed"] is False
    assert by_key[proj_alpha.id]["now"] is None
    assert by_key[proj_beta.id]["open"] == 1
    assert by_key[proj_beta.id]["nowComputed"] is False

    # With project=proj_alpha: now counts and series display names computed ONLY for proj_alpha.
    resp_open = await tree_client.get("/v1/me/tasks/tree", params={"project": proj_alpha.id})
    assert resp_open.status_code == 200
    body_open = resp_open.json()
    assert body_open["openProject"] == proj_alpha.id
    open_by_key = {p["key"]: p for p in body_open["projects"]}

    alpha = open_by_key[proj_alpha.id]
    assert alpha["nowComputed"] is True
    assert alpha["open"] == 4
    assert alpha["activeOpen"] == 3
    assert alpha["shelved"] == 1
    assert alpha["now"] == 2
    assert alpha["wait"] == 1
    assert alpha["run"] == 1
    series_map = {s["id"]: s for s in alpha["series"]}
    assert series_map["CORE"]["name"] == "Core Engine"
    assert series_map["CORE"]["now"] == 2
    assert series_map["CORE"]["wait"] == 1
    assert series_map["CORE"]["run"] == 1
    assert series_map["CORE"]["activeOpen"] == 2
    assert series_map["BACKLOG"]["name"] == "Backlog"
    assert series_map["BACKLOG"]["now"] == 0
    assert series_map["BACKLOG"]["activeOpen"] == 1
    assert series_map["PARKED"]["name"] == "Parked Work"
    assert series_map["PARKED"]["activeOpen"] == 0
    assert series_map["PARKED"]["shelved"] == 1

    # Beta stays unopened (no now scan for Beta).
    beta = open_by_key[proj_beta.id]
    assert beta["nowComputed"] is False
    assert beta["now"] is None


async def test_tree_series_done_summary_matches_omn_470_shape(
    tree_client: httpx.AsyncClient,
    store: TaskBoardStore,
) -> None:
    """OMN-size fixture (470 done: 28 in 7d, 158 in 8-30d, 284 >30d) reports exact counts."""
    from omnigent.server.task_board.tree import read_task_board_tree

    now_ts = NOW.timestamp()
    entries: list[dict[str, Any]] = [
        _task(
            "omn-open-1",
            updated=NOW - timedelta(hours=1),
            progress="in-process",
            **{
                "omnigent.ai:key": "OMN-OPEN",
                "omnigent.ai:group": {"id": "OMN", "name": "Omnigent Core"},
            },
        )
    ]
    # 28 closed in last 7 days
    for i in range(28):
        closed_at = NOW - timedelta(hours=1 + i * 5)
        entries.append(
            _task(
                f"omn-7d-{i:03d}",
                updated=closed_at,
                progress="completed",
                progressUpdated=utc_text(closed_at.timestamp()),
                **{
                    "omnigent.ai:key": f"OMN-7D-{i:03d}",
                    "omnigent.ai:group": {"id": "OMN", "name": "Omnigent Core"},
                },
            )
        )
    # 158 closed in days 8..30 (total 186 in 30d -> 10 top + 176 earlier = 18 pages of 10)
    for i in range(158):
        closed_at = NOW - timedelta(days=7, hours=2 + i * 3)
        entries.append(
            _task(
                f"omn-30d-{i:03d}",
                updated=closed_at,
                progress="completed",
                progressUpdated=utc_text(closed_at.timestamp()),
                **{
                    "omnigent.ai:key": f"OMN-30D-{i:03d}",
                    "omnigent.ai:group": {"id": "OMN", "name": "Omnigent Core"},
                },
            )
        )
    # 284 closed older than 30 days (total 470 done)
    for i in range(284):
        closed_at = NOW - timedelta(days=31 + i)
        entries.append(
            _task(
                f"omn-old-{i:03d}",
                updated=closed_at,
                progress="completed",
                progressUpdated=utc_text(closed_at.timestamp()),
                **{
                    "omnigent.ai:key": f"OMN-OLD-{i:03d}",
                    "omnigent.ai:group": {"id": "OMN", "name": "Omnigent Core"},
                },
            )
        )

    store.write(OWNER, "omn-feed", _parse(_group(*entries, title="Omnigent Feed")))
    project_key = "src:omn-feed"

    tree = read_task_board_tree(
        store,
        OWNER,
        project=project_key,
        group="OMN",
        now=now_ts,
    )
    assert tree["seriesDone"] == {
        "within7d": 28,
        "within30d": 186,
        "hasOlder": True,
    }

    # First page of 10 in 30d window returns latest 10 (all within 7d) + next cursor.
    month_iso = utc_text((NOW - timedelta(days=30)).timestamp())
    page0_resp = await tree_client.get(
        "/v1/me/tasks",
        params={
            "project": project_key,
            "group": "OMN",
            "state": "closed",
            "order": "closed",
            "closed_after": month_iso,
            "limit": 10,
        },
    )
    assert page0_resp.status_code == 200
    page0 = page0_resp.json()
    assert len(page0["entries"]) == 10
    assert page0["entries"][0]["uid"] == "omn-7d-000"
    cursor = page0.get("omnigent.ai:cursor")
    assert cursor

    # Next page (page 1 of the 18 earlier pages) reads exactly 10 items starting at #11.
    page1_resp = await tree_client.get(
        "/v1/me/tasks",
        params={
            "project": project_key,
            "group": "OMN",
            "state": "closed",
            "order": "closed",
            "closed_after": month_iso,
            "cursor": cursor,
            "limit": 10,
        },
    )
    assert page1_resp.status_code == 200
    page1 = page1_resp.json()
    assert len(page1["entries"]) == 10
    assert page1["entries"][0]["uid"] == "omn-7d-010"


async def test_tree_cost_flat_and_indexed_across_2000_noise_rows(
    store: TaskBoardStore,
    db_uri: str,
) -> None:
    """Statement count and rows stay flat across 200 -> 2,200 noise rows; PG uses indexes."""
    from omnigent.server.task_board.tree import read_task_board_tree

    now_ts = NOW.timestamp()
    target_entries = [
        _task(
            "t-open-1",
            updated=NOW - timedelta(hours=2),
            progress="in-process",
            **{"omnigent.ai:group": {"id": "SER1", "name": "Series One"}},
        ),
        _task(
            "t-closed-1",
            updated=NOW - timedelta(days=2),
            progress="completed",
            progressUpdated=utc_text((NOW - timedelta(days=2)).timestamp()),
            **{"omnigent.ai:group": {"id": "SER1", "name": "Series One"}},
        ),
    ]
    store.write(OWNER, "target-src", _parse(_group(*target_entries, title="Target")))

    def _seed_noise(batch_name: str, count: int) -> None:
        noise: list[dict[str, Any]] = []
        for idx in range(count):
            closed = idx % 2 == 0
            ts = NOW - timedelta(days=45 + (idx % 60))
            item = _task(
                f"{batch_name}-{idx:04d}",
                updated=ts,
                progress="completed" if closed else "in-process",
                **{"omnigent.ai:group": {"id": f"G{idx % 5}", "name": f"Noise {idx % 5}"}},
            )
            if closed:
                item["progressUpdated"] = utc_text(ts.timestamp())
            noise.append(item)
        store.write(
            OWNER,
            batch_name,
            _parse(_group(*noise, title=batch_name)),
            NOW - timedelta(days=45),
        )

    _seed_noise("noise-a", 200)

    engine = get_or_create_engine(db_uri)
    is_pg = engine.dialect.name == "postgresql"

    def _analyze_pg() -> None:
        if is_pg:
            with engine.begin() as conn:
                conn.exec_driver_sql("ANALYZE task_board_items")
                conn.exec_driver_sql("ANALYZE task_board_scope_counts")
                conn.exec_driver_sql("ANALYZE task_board_sources")

    def _measure(
        project: str | None, group: str | None, *, explain: bool = False
    ) -> tuple[int, list[str]]:
        statements: list[tuple[str, Any]] = []

        def _before(conn: Any, cursor: Any, stmt: str, params: Any, ctx: Any, many: bool) -> None:
            if stmt.lstrip().upper().startswith("SELECT"):
                statements.append((stmt, params))

        event.listen(engine, "before_cursor_execute", _before)
        try:
            read_task_board_tree(store, OWNER, project=project, group=group, now=now_ts)
        finally:
            event.remove(engine, "before_cursor_execute", _before)

        plan_nodes: list[str] = []
        if is_pg and explain:
            with engine.begin() as conn:
                conn.exec_driver_sql("SET LOCAL random_page_cost = 1.1")
                for stmt, params in statements:
                    if "task_board_items" not in stmt and "task_board_scope_counts" not in stmt:
                        continue
                    rows = conn.exec_driver_sql(
                        f"EXPLAIN (ANALYZE, FORMAT JSON) {stmt}", params
                    ).scalar()
                    if isinstance(rows, list) and rows and isinstance(rows[0], dict):
                        _collect_plan_nodes(rows[0]["Plan"], plan_nodes)
                        scans: list[tuple[str, int]] = []
                        _collect_scan_work(rows[0]["Plan"], scans)
                        for scan_type, work in scans:
                            if "task_board_items" in stmt:
                                assert "Seq Scan" not in scan_type, (
                                    f"Unexpected Seq Scan in tree items query: {stmt}"
                                )
                            assert work < 50, (
                                f"Tree scan touched too many rows ({work}) for {stmt}"
                            )
        return len(statements), plan_nodes

    _analyze_pg()
    base_tree_stmts, _ = _measure(None, None)
    base_open_stmts, _ = _measure("src:target-src", "SER1")

    # Add 2,000 more unrelated items across other sources (total 2,200 noise rows).
    _seed_noise("noise-b", 1000)
    _seed_noise("noise-c", 1000)
    _analyze_pg()

    scaled_tree_stmts, tree_nodes = _measure(None, None, explain=True)
    scaled_open_stmts, open_nodes = _measure("src:target-src", "SER1", explain=True)

    assert scaled_tree_stmts == base_tree_stmts
    assert scaled_tree_stmts <= 4
    assert scaled_open_stmts == base_open_stmts
    assert scaled_open_stmts <= 7
    if is_pg:
        assert any("Index" in node for node in tree_nodes + open_nodes)


async def test_tree_large_project_fallback_uses_changed_and_planned_ranges(
    store: TaskBoardStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Above the direct open cap, tree scans only changed<=24h and planned<=12h ranges."""
    from omnigent.server.task_board import tree as tree_mod

    monkeypatch.setattr(tree_mod, "_DIRECT_PROJECT_OPEN_CAP", 2)
    now_ts = NOW.timestamp()
    entries = [
        _task(
            "stale-1",
            updated=NOW - timedelta(days=10),
            progress="in-process",
            **{"omnigent.ai:group": {"id": "OLD", "name": "Old Series"}},
        ),
        _task(
            "stale-2",
            updated=NOW - timedelta(days=10),
            progress="in-process",
            **{"omnigent.ai:group": {"id": "OLD", "name": "Old Series"}},
        ),
        _task(
            "planned-soon",
            updated=NOW - timedelta(days=10),
            progress="needs-action",
            start="2026-12-09T15:00:00",
            timeZone="UTC",
            **{"omnigent.ai:group": {"id": "PLAN", "name": "Planned Series"}},
        ),
    ]
    store.write(
        OWNER,
        "big-src",
        _parse(_group(*entries, title="Big Project")),
        NOW - timedelta(days=10),
    )
    # Write one recently changed item so changed_at >= now - 24h picks it up.
    entries.append(
        _task(
            "recent-1",
            updated=NOW - timedelta(hours=2),
            progress="in-process",
            **{"omnigent.ai:group": {"id": "ACTIVE", "name": "Active Series"}},
        )
    )
    store.write(
        OWNER,
        "big-src",
        _parse(_group(*entries, title="Big Project")),
        NOW - timedelta(hours=2),
    )

    result = tree_mod.read_task_board_tree(store, OWNER, project="src:big-src", now=now_ts)
    proj = result["projects"][0]
    assert proj["nowComputed"] is True
    assert proj["open"] == 4
    assert proj["now"] == 2
    by_series = {s["id"]: s for s in proj["series"]}
    assert by_series["ACTIVE"]["now"] == 1
    assert by_series["PLAN"]["now"] == 1
    assert by_series["OLD"]["now"] == 0
