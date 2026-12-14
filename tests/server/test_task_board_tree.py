"""Server tests and cost proof for GET /v1/me/tasks/tree."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import event

from omnigent.db.db_models import SqlUser, workspace_scope
from omnigent.db.utils import get_or_create_engine
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.auth import LEVEL_OWNER, UnifiedAuthProvider
from omnigent.server.routes.task_board import create_task_board_router
from omnigent.server.task_board import tree
from omnigent.server.task_board.models import ReportError, TaskBoardLimits, parse_report, utc_text
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from omnigent.stores.task_board_store import ItemQuery, TaskBoardStore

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
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tree reads counter rows for all projects and computes now counts only for opened project."""
    monkeypatch.setattr(tree, "time", SimpleNamespace(time=NOW.timestamp))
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
                "omnigent.ai:waiting": {
                    "on": "user",
                    "note": "Approve schema",
                    "since": utc_text((NOW - timedelta(hours=3)).timestamp()),
                },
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
            "t-open-2",
            updated=NOW - timedelta(hours=1),
            progress="needs-action",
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

    # Also prove order="scope" indexed keyset pagination on open project items (2,202 rows).
    scope_stmts: list[tuple[str, Any]] = []

    def _before_scope(_c: Any, _cur: Any, stmt: str, params: Any, _ctx: Any, _many: bool) -> None:
        if stmt.lstrip().upper().startswith("SELECT"):
            scope_stmts.append((stmt, params))

    event.listen(engine, "before_cursor_execute", _before_scope)
    try:
        p1, cur1 = store.list_items(
            OWNER,
            ItemQuery(project="src:target-src", state="open", order="scope", limit=1),
        )
        assert len(p1) == 1 and cur1 is not None
        p2, cur2 = store.list_items(
            OWNER,
            ItemQuery(project="src:target-src", state="open", order="scope", limit=1, cursor=cur1),
        )
        assert len(p2) == 1 and cur2 is None
        assert {p1[0]["uid"], p2[0]["uid"]} == {"t-open-1", "t-open-2"}
    finally:
        event.remove(engine, "before_cursor_execute", _before_scope)

    if is_pg:
        with engine.begin() as conn:
            for stmt, params in scope_stmts:
                if "task_board_items" not in stmt:
                    continue
                rows = conn.exec_driver_sql(
                    f"EXPLAIN (ANALYZE, FORMAT JSON) {stmt}", params
                ).scalar()
                if isinstance(rows, list) and rows and isinstance(rows[0], dict):
                    scans = []
                    _collect_scan_work(rows[0]["Plan"], scans)
                    for scan_type, work in scans:
                        assert "Seq Scan" not in scan_type, f"order=scope used Seq Scan: {stmt}"
                        assert work < 50, f"order=scope scanned too many rows ({work}): {stmt}"

    with pytest.raises(ReportError):
        store.list_items(OWNER, ItemQuery(state="open", order="scope"))
    with pytest.raises(ReportError):
        store.list_items(OWNER, ItemQuery(project="src:target-src", state="closed", order="scope"))


async def test_tree_large_project_fallback_uses_changed_and_planned_ranges(
    db_uri: str,
    store: TaskBoardStore,
) -> None:
    """Above the real 500 open cap, tree scans only changed<=24h and planned<=12h ranges."""
    import base64

    from omnigent.server.task_board import tree as tree_mod

    now_ts = NOW.timestamp()
    entries = [
        *[
            _task(
                f"stale-{i:04d}",
                updated=NOW - timedelta(days=10),
                progress="in-process",
                **{"omnigent.ai:group": {"id": "OLD", "name": "Old Series"}},
            )
            for i in range(505)
        ],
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
    # Seed 1,200 unrelated rows (including recent and planned rows in another source)
    # to prove fallback queries remain indexed and ignore other projects.
    unrelated = [
        _task(
            f"other-{i:04d}",
            updated=NOW - timedelta(days=30),
            progress="completed" if i % 2 == 0 else "in-process",
            **(
                {"progressUpdated": utc_text((NOW - timedelta(days=30)).timestamp())}
                if i % 2 == 0
                else {}
            ),
        )
        for i in range(1200)
    ]
    store.write(OWNER, "other-noise", _parse(_group(*unrelated)), NOW - timedelta(days=30))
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
    # Also seed a recently changed & planned item in an unrelated project.
    store.write(
        OWNER,
        "other-recent",
        _parse(
            _group(
                _task(
                    "other-live",
                    updated=NOW - timedelta(hours=1),
                    progress="needs-action",
                    start="2026-12-09T14:00:00",
                    timeZone="UTC",
                )
            )
        ),
        NOW - timedelta(hours=1),
    )

    engine = get_or_create_engine(db_uri)
    is_pg = engine.dialect.name == "postgresql"
    if is_pg:
        with engine.begin() as conn:
            conn.exec_driver_sql("ANALYZE task_board_items")
            conn.exec_driver_sql("ANALYZE task_board_scope_counts")
            conn.exec_driver_sql("ANALYZE task_board_sources")

    fb_stmts: list[tuple[str, Any]] = []

    def _before_fb(_c: Any, _cur: Any, stmt: str, params: Any, _ctx: Any, _many: bool) -> None:
        if stmt.lstrip().upper().startswith("SELECT"):
            fb_stmts.append((stmt, params))

    event.listen(engine, "before_cursor_execute", _before_fb)
    try:
        result = tree_mod.read_task_board_tree(store, OWNER, project="src:big-src", now=now_ts)
    finally:
        event.remove(engine, "before_cursor_execute", _before_fb)

    proj = next(p for p in result["projects"] if p["key"] == "src:big-src")
    assert proj["nowComputed"] is True
    assert proj["open"] == 507
    assert proj["now"] == 2
    by_series = {s["id"]: s for s in proj["series"]}
    assert by_series["ACTIVE"]["now"] == 1
    assert by_series["PLAN"]["now"] == 1
    assert by_series["OLD"]["now"] == 0

    if is_pg:
        with engine.begin() as conn:
            for stmt, params in fb_stmts:
                if "task_board_items" not in stmt:
                    continue
                rows = conn.exec_driver_sql(
                    f"EXPLAIN (ANALYZE, FORMAT JSON) {stmt}", params
                ).scalar()
                if isinstance(rows, list) and rows and isinstance(rows[0], dict):
                    scans = []
                    _collect_scan_work(rows[0]["Plan"], scans)
                    for scan_type, work in scans:
                        assert "Seq Scan" not in scan_type, f"Fallback used Seq Scan: {stmt}"
                        assert work < 50, f"Fallback scanned too many rows ({work}): {stmt}"

    # Verify order=scope cursor range seek across 507 open rows (page 2 & 3 must seek, not rescan).
    p1, cur1 = store.list_items(
        OWNER,
        ItemQuery(project="src:big-src", state="open", order="scope", limit=200, read_at=now_ts),
    )
    assert len(p1) == 200 and cur1 is not None

    seek_stmts: list[tuple[str, Any]] = []

    def _before_seek(_c: Any, _cur: Any, stmt: str, params: Any, _ctx: Any, _many: bool) -> None:
        if stmt.lstrip().upper().startswith("SELECT"):
            seek_stmts.append((stmt, params))

    event.listen(engine, "before_cursor_execute", _before_seek)
    try:
        p2, cur2 = store.list_items(
            OWNER,
            ItemQuery(
                project="src:big-src",
                state="open",
                order="scope",
                limit=200,
                cursor=cur1,
                read_at=now_ts,
            ),
        )
        assert len(p2) == 200 and cur2 is not None
        p3, cur3 = store.list_items(
            OWNER,
            ItemQuery(
                project="src:big-src",
                state="open",
                order="scope",
                limit=200,
                cursor=cur2,
                read_at=now_ts,
            ),
        )
        assert len(p3) == 107 and cur3 is None
    finally:
        event.remove(engine, "before_cursor_execute", _before_seek)

    seen_uids = {item["uid"] for item in [*p1, *p2, *p3]}
    assert len(seen_uids) == 507

    if is_pg:
        page_works: list[int] = []
        with engine.begin() as conn:
            for stmt, params in seek_stmts:
                if "task_board_items" not in stmt:
                    continue
                rows = conn.exec_driver_sql(
                    f"EXPLAIN (ANALYZE, FORMAT JSON) {stmt}", params
                ).scalar()
                if isinstance(rows, list) and rows and isinstance(rows[0], dict):
                    scans = []
                    _collect_scan_work(rows[0]["Plan"], scans)
                    for scan_type, work in scans:
                        assert "Seq Scan" not in scan_type, f"Scope seek used Seq Scan: {stmt}"
                        page_works.append(work)
        # Page 2 skips the first 200 rows (<= 315 of 507); Page 3 skips the first 400 (<= 115).
        assert len(page_works) >= 2
        assert max(page_works) <= 320, f"Scope seek scanned too many rows: {page_works}"
        assert min(page_works) <= 120, f"Page 3 did not seek past first 400 rows: {page_works}"

    # Malformed `through` timestamp in a scope cursor must return 422 ReportError (never 500).
    raw_cursor = json.loads(base64.urlsafe_b64decode(cur1.encode()))
    raw_cursor["through"] = "not-a-timestamp"
    bad_cursor = base64.urlsafe_b64encode(json.dumps(raw_cursor).encode()).decode()
    with pytest.raises(ReportError) as bad_err:
        store.list_items(
            OWNER,
            ItemQuery(
                project="src:big-src", state="open", order="scope", limit=200, cursor=bad_cursor
            ),
        )
    assert bad_err.value.code == "bad_value" and bad_err.value.path == "cursor"


@pytest.mark.asyncio
async def test_tree_http_auth_owner_workspace_and_batched_session_permissions(
    db_uri: str,
    store: TaskBoardStore,
    project_store: SqlAlchemyProjectStore,
) -> None:
    """Enforce 401 auth, owner/workspace isolation, and batched session permission lookup."""
    from omnigent.server.task_board.tree import read_task_board_tree

    owner_a = "alice-tree@example.test"
    owner_b = "bob-tree@example.test"
    proj_a = project_store.create(
        "cccccccccccccccccccccccccccccccc", "Alice Private Project", owner_a
    )
    store.write(
        owner_a,
        "alice-src",
        _parse(_group(_task("a-1", updated=NOW - timedelta(hours=1), progress="in-process"))),
        NOW,
    )
    assert store.assign_source_project(owner_a, "alice-src", proj_a.id) is not None

    store.write(
        owner_b,
        "bob-src",
        _parse(_group(_task("b-1", updated=NOW - timedelta(hours=1), progress="in-process"))),
        NOW,
    )
    # Bob assigns Alice's project UUID to his own source; Alice's project name must NOT leak.
    assert store.assign_source_project(owner_b, "bob-src", proj_a.id) is not None

    # Workspace isolation: workspace 2 sees zero projects from workspace 0.
    ws0 = read_task_board_tree(store, owner_a, project_owner=owner_a, now=NOW.timestamp())
    assert len(ws0["projects"]) == 1
    with workspace_scope(2):
        ws2 = read_task_board_tree(store, owner_a, project_owner=owner_a, now=NOW.timestamp())
        assert ws2["projects"] == []

    # Auth enforcement + cross-owner isolation over HTTP.
    auth = UnifiedAuthProvider(source="header", local_single_user=False)
    app = FastAPI()
    app.state.project_store = project_store
    app.include_router(create_task_board_router(store, auth_provider=auth), prefix="/v1")
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        with pytest.raises(OmnigentError) as exc_info:
            await client.get("/v1/me/tasks/tree")
        assert exc_info.value.code == ErrorCode.UNAUTHORIZED

        resp_a = await client.get(
            "/v1/me/tasks/tree",
            params={"project": proj_a.id},
            headers={"X-Forwarded-Email": owner_a},
        )
        assert resp_a.status_code == 200
        body_a = resp_a.json()
        assert [p["key"] for p in body_a["projects"]] == [proj_a.id]
        assert body_a["projects"][0]["name"] == "Alice Private Project"

        resp_b = await client.get(
            "/v1/me/tasks/tree",
            params={"project": proj_a.id},
            headers={"X-Forwarded-Email": owner_b},
        )
        assert resp_b.status_code == 200
        body_b = resp_b.json()
        assert body_b["projects"][0]["name"] != "Alice Private Project"

    # Batched permission lookup via production helper: 15 distinct roots -> 1 SELECT.
    from omnigent.server.app import build_owned_task_session_lookup

    conv_store = SqlAlchemyConversationStore(db_uri)
    perm_store = SqlAlchemyPermissionStore(db_uri)
    with store._writes("test_seed_user") as session:
        if session.get(SqlUser, (0, owner_a)) is None:
            session.add(SqlUser(id=owner_a, is_admin=False))
    root_ids: list[str] = []
    for idx in range(15):
        sid = f"{idx + 1:032x}"
        root_ids.append(sid)
        conv_store.create_conversation(conversation_id=sid, title=f"Root {idx}")
        perm_store.grant(owner_a, sid, LEVEL_OWNER)

    store.session_lookup = build_owned_task_session_lookup(conv_store, auth, perm_store)
    proj_spans = project_store.create(
        "dddddddddddddddddddddddddddddddd", "Alice Spans Project", owner_a
    )
    for idx, sid in enumerate(root_ids):
        store.native_create(
            owner_a,
            f"session:{sid}",
            {
                "title": f"Native span {idx}",
                "progress": "in-process",
                "omnigent.ai:project": proj_spans.id,
            },
        )

    engine = get_or_create_engine(db_uri)
    perm_selects: list[str] = []

    def _rec_perm(_c: Any, _cur: Any, sql: str, _p: Any, _ctx: Any, _em: Any) -> None:
        if sql.lstrip().upper().startswith("SELECT") and "session_permissions" in sql:
            perm_selects.append(sql)

    event.listen(engine, "before_cursor_execute", _rec_perm)
    try:
        spanned = read_task_board_tree(
            store, owner_a, project=proj_spans.id, project_owner=owner_a, now=NOW.timestamp()
        )
    finally:
        event.remove(engine, "before_cursor_execute", _rec_perm)
    span_proj = next(p for p in spanned["projects"] if p["key"] == proj_spans.id)
    assert span_proj["run"] == 15
    assert len(perm_selects) == 1, f"Expected 1 batched permission query, got {len(perm_selects)}"


def test_tree_large_project_counts_older_stopped_session(db_uri: str) -> None:
    from omnigent.db.db_models import SqlConversation, SqlConversationMetadata
    from omnigent.server.task_board import tree as tree_mod
    from omnigent.stores.session_liveness_store import SessionLivenessStore

    now_dt = NOW
    now_ts = now_dt.timestamp()
    stale_dt = now_dt - timedelta(days=5)
    store = TaskBoardStore(db_uri)
    convs = SqlAlchemyConversationStore(db_uri)
    liveness = SessionLivenessStore(convs)

    sid = "beef" * 8
    host_uuid = "bbbb" * 8
    perm_store = SqlAlchemyPermissionStore(db_uri)
    engine = get_or_create_engine(db_uri)
    with store._writes("test_seed_stopped") as db:
        if db.get(SqlUser, (0, OWNER)) is None:
            db.add(SqlUser(id=OWNER, is_admin=False))
        db.add(
            SqlConversation(
                id=sid,
                root_conversation_id=sid,
                agent_id="aaaa" * 8,
                title="Stopped worker",
                created_at=int(stale_dt.timestamp()),
                updated_at=int(stale_dt.timestamp()),
            )
        )
        db.add(
            SqlConversationMetadata(
                id=sid,
                host_id=host_uuid,
                workspace="/tmp/w",
            )
        )
    perm_store.grant(OWNER, sid, LEVEL_OWNER)
    assert liveness.refresh(sid, now=stale_dt.timestamp())

    entries = [_task(f"idle-{i:03d}", updated=stale_dt, progress="in-process") for i in range(505)]
    entries.append(
        _task(
            "stopped-old-1",
            updated=stale_dt,
            progress="in-process",
            **{"omnigent.ai:workedBy": [{"session": sid, "from": utc_text(stale_dt.timestamp())}]},
        )
    )
    store.write(
        OWNER,
        "huge-stopped-src",
        parse_report(
            json.dumps(_group(*entries, title="Huge Stopped Project")).encode(),
            "application/jscalendar+json",
            TaskBoardLimits(),
        ),
        stale_dt,
    )

    result = tree_mod.read_task_board_tree(
        store,
        OWNER,
        project="src:huge-stopped-src",
        now=now_ts,
        liveness_store=liveness,
        online_hosts={host_uuid},
    )
    proj = next(p for p in result["projects"] if p["key"] == "src:huge-stopped-src")
    assert proj["nowComputed"] is True
    assert proj["open"] == 506
    assert proj["stopped"] == 1
    assert "stoppedPartial" not in proj
    assert engine is not None


def test_tree_large_project_stopped_scan_not_starved_by_other_projects(db_uri: str) -> None:
    """Stopped sessions in other projects must not starve opened-project stopped counts."""
    from omnigent.db.db_models import SqlConversation, SqlConversationMetadata
    from omnigent.server.task_board import tree as tree_mod
    from omnigent.stores.session_liveness_store import SessionLivenessStore

    now_dt = NOW
    now_ts = now_dt.timestamp()
    stale_dt = now_dt - timedelta(days=5)
    earlier_dt = now_dt - timedelta(days=10)
    store = TaskBoardStore(db_uri)
    convs = SqlAlchemyConversationStore(db_uri)
    liveness = SessionLivenessStore(convs)
    perm_store = SqlAlchemyPermissionStore(db_uri)
    host_uuid = "cccc" * 8

    other_sids = [f"{idx + 10:032x}" for idx in range(505)]
    target_sid = "dddd" * 8
    with store._writes("test_seed_starve_stopped") as db:
        if db.get(SqlUser, (0, OWNER)) is None:
            db.add(SqlUser(id=OWNER, is_admin=False))
        for sid, dt in [
            *((s, earlier_dt) for s in other_sids),
            (target_sid, stale_dt),
        ]:
            db.add(
                SqlConversation(
                    id=sid,
                    root_conversation_id=sid,
                    agent_id="aaaa" * 8,
                    title="Stopped",
                    created_at=int(dt.timestamp()),
                    updated_at=int(dt.timestamp()),
                )
            )
            db.add(
                SqlConversationMetadata(
                    id=sid,
                    host_id=host_uuid,
                    workspace="/tmp/w",
                )
            )
    for sid in other_sids:
        perm_store.grant(OWNER, sid, LEVEL_OWNER)
        liveness.refresh(sid, now=earlier_dt.timestamp())
    perm_store.grant(OWNER, target_sid, LEVEL_OWNER)
    liveness.refresh(target_sid, now=stale_dt.timestamp())

    other_entries = [
        _task(
            f"other-stop-{idx:03d}",
            updated=earlier_dt,
            progress="in-process",
            **{
                "omnigent.ai:workedBy": [
                    {"session": sid, "from": utc_text(earlier_dt.timestamp())}
                ]
            },
        )
        for idx, sid in enumerate(other_sids)
    ]
    store.write(
        OWNER,
        "other-stopped-src",
        parse_report(
            json.dumps(_group(*other_entries, title="Other Stopped")).encode(),
            "application/jscalendar+json",
            TaskBoardLimits(),
        ),
        earlier_dt,
    )

    target_entries = [
        _task(f"idle-{i:03d}", updated=stale_dt, progress="in-process") for i in range(505)
    ]
    target_entries.append(
        _task(
            "target-stopped-1",
            updated=stale_dt,
            progress="in-process",
            **{
                "omnigent.ai:workedBy": [
                    {"session": target_sid, "from": utc_text(stale_dt.timestamp())}
                ]
            },
        )
    )
    store.write(
        OWNER,
        "target-stopped-src",
        parse_report(
            json.dumps(_group(*target_entries, title="Target Stopped")).encode(),
            "application/jscalendar+json",
            TaskBoardLimits(),
        ),
        stale_dt,
    )

    result = tree_mod.read_task_board_tree(
        store,
        OWNER,
        project="src:target-stopped-src",
        now=now_ts,
        liveness_store=liveness,
        online_hosts={host_uuid},
    )
    proj = next(p for p in result["projects"] if p["key"] == "src:target-stopped-src")
    assert proj["stopped"] == 1
    assert "stoppedPartial" not in proj
