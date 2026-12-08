"""Server tests and cost proof for GET /v1/me/tasks/overview."""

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
from omnigent.server.task_board.overview import read_task_board_overview
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from omnigent.stores.task_board_store import TaskBoardStore

NOW = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
OWNER = "overview-owner@example.test"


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
async def overview_client(
    store: TaskBoardStore, project_store: SqlAlchemyProjectStore
) -> httpx.AsyncClient:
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


async def test_overview_endpoint_now_rule_stalled_waiting_timeline_and_projects(
    overview_client: httpx.AsyncClient,
    store: TaskBoardStore,
    project_store: SqlAlchemyProjectStore,
) -> None:
    """Overview computes tiles, waiting, now rule, 72h stalled, K3 future nodes and projects."""
    proj_alpha = project_store.create("11111111111111111111111111111111", "Alpha Workspace", OWNER)
    proj_beta = project_store.create("22222222222222222222222222222222", "Beta Service", OWNER)

    # Seed Alpha source (with K3 start/due/timeZone) assigned to proj_alpha.
    alpha_tasks = [
        # 1. Live span started 3h ago -> now (run), timeline started_6h/3h
        _task(
            "run-1",
            updated=NOW - timedelta(days=5),
            created=utc_text((NOW - timedelta(hours=3)).timestamp()),
            progress="in-process",
            **{
                "omnigent.ai:key": "ALP-1",
                "omnigent.ai:workedBy": [
                    {
                        "session": "sess-live-1",
                        "agent": "claude",
                        "host": "host-a",
                        "from": utc_text((NOW - timedelta(hours=3)).timestamp()),
                    }
                ],
            },
        ),
        # 2. Waiting on user, stale (> 24h, ended span) -> now (wait), waiting.decide(stale=True)
        _task(
            "wait-stale",
            updated=NOW - timedelta(hours=36),
            progress="in-process",
            **{
                "omnigent.ai:key": "ALP-2",
                "omnigent.ai:waiting": {
                    "on": "user",
                    "note": "Approve rollout window",
                    "since": utc_text((NOW - timedelta(hours=36)).timestamp()),
                },
                "omnigent.ai:workedBy": [
                    {
                        "session": "sess-ended-1",
                        "from": utc_text((NOW - timedelta(hours=40)).timestamp()),
                        "to": utc_text((NOW - timedelta(hours=36)).timestamp()),
                    }
                ],
            },
        ),
        # 3. Stalled (> 72h inactive, in-process, no live span) -> waiting.stalled, not now
        _task(
            "stalled-1",
            updated=NOW - timedelta(hours=80),
            created=utc_text((NOW - timedelta(days=5)).timestamp()),
            progress="in-process",
            **{
                "omnigent.ai:key": "ALP-3",
                "omnigent.ai:workedBy": [
                    {
                        "session": "sess-old-1",
                        "from": utc_text((NOW - timedelta(hours=90)).timestamp()),
                        "to": utc_text((NOW - timedelta(hours=80)).timestamp()),
                    }
                ],
            },
        ),
        # 4. In-process idle 71h ago (NOT stalled, NOT now; in earlier)
        _task(
            "idle-71h",
            updated=NOW - timedelta(hours=71),
            created=utc_text((NOW - timedelta(days=4)).timestamp()),
            progress="in-process",
            **{
                "omnigent.ai:key": "ALP-4",
                "omnigent.ai:workedBy": [
                    {
                        "session": "sess-old-2",
                        "from": utc_text((NOW - timedelta(hours=72)).timestamp()),
                        "to": utc_text((NOW - timedelta(hours=71)).timestamp()),
                    }
                ],
            },
        ),
        # 5. In-process updated 90h ago, started 4d ago, second span ended 10h ago -> NOT stalled
        _task(
            "span-active-10h",
            updated=NOW - timedelta(hours=90),
            created=utc_text((NOW - timedelta(days=4)).timestamp()),
            progress="in-process",
            **{
                "omnigent.ai:key": "ALP-5",
                "omnigent.ai:workedBy": [
                    {
                        "session": "sess-older-span",
                        "from": utc_text((NOW - timedelta(days=4)).timestamp()),
                        "to": utc_text((NOW - timedelta(hours=90)).timestamp()),
                    },
                    {
                        "session": "sess-recent-span",
                        "from": utc_text((NOW - timedelta(hours=12)).timestamp()),
                        "to": utc_text((NOW - timedelta(hours=10)).timestamp()),
                    },
                ],
            },
        ),
        # 6. K3 planned within 12h via Asia/Shanghai (2026-12-09 23:00+08 = 15:00Z = NOW+3h)
        _task(
            "planned-3h",
            updated=NOW - timedelta(days=5),
            progress="needs-action",
            start="2026-12-09T23:00:00",
            timeZone="Asia/Shanghai",
            **{"omnigent.ai:key": "ALP-6"},
        ),
        # 7. Started yesterday, due in 6h (18:00Z) -> future_12h at +6h, scheduled, now
        _task(
            "due-6h",
            updated=NOW - timedelta(days=5),
            progress="needs-action",
            start="2026-12-08T08:00:00",
            due="2026-12-09T18:00:00",
            timeZone="UTC",
            **{"omnigent.ai:key": "ALP-7"},
        ),
        # 8. Planned beyond 12h (+30h) -> NOT now, in timeline.later (kind=planned), scheduled=True
        _task(
            "planned-30h",
            updated=NOW - timedelta(days=5),
            progress="needs-action",
            start="2026-12-10T18:00:00",
            timeZone="UTC",
            **{"omnigent.ai:key": "ALP-8"},
        ),
        # 9. Explicitly shelved (even recently updated) -> never now, otherOpen, or stalled
        _task(
            "shelved-1",
            updated=NOW - timedelta(hours=1),
            progress="in-process",
            keywords={"shelved": True},
            **{"omnigent.ai:key": "ALP-9"},
        ),
        # 10. Changed 4h ago (needs-action) -> now (changed <= 24h), also unplannedTodo
        _task(
            "changed-4h",
            updated=NOW - timedelta(hours=4),
            progress="needs-action",
            **{"omnigent.ai:key": "ALP-10"},
        ),
        # 11. Old backlog needs-action -> NOT now, in otherOpen & unplannedTodo
        _task(
            "backlog-1",
            updated=NOW - timedelta(days=10),
            progress="needs-action",
            **{"omnigent.ai:key": "ALP-11"},
        ),
        # 12. Closed 2h ago -> done24, done6h[3], done2h[10]
        _task(
            "done-2h",
            updated=NOW - timedelta(hours=2),
            progress="completed",
            progressUpdated=utc_text((NOW - timedelta(hours=2)).timestamp()),
            **{"omnigent.ai:key": "ALP-12"},
        ),
        # 13. Closed 14h ago -> done24, done6h[1], done2h[4]
        _task(
            "done-14h",
            updated=NOW - timedelta(hours=14),
            progress="completed",
            progressUpdated=utc_text((NOW - timedelta(hours=14)).timestamp()),
            **{"omnigent.ai:key": "ALP-13"},
        ),
        # 14. Closed 30h ago -> excluded from 24h window
        _task(
            "done-30h",
            updated=NOW - timedelta(hours=30),
            progress="completed",
            progressUpdated=utc_text((NOW - timedelta(hours=30)).timestamp()),
            **{"omnigent.ai:key": "ALP-14"},
        ),
    ]
    store.write(
        OWNER,
        "alpha-feed",
        _parse(_group(*alpha_tasks, title="Alpha Feed")),
        NOW - timedelta(hours=80),
    )
    assert store.assign_source_project(OWNER, "alpha-feed", proj_alpha.id) is not None

    # Seed Beta source with NO planned times so it appears in sourcesWithoutPlanned.
    beta_tasks = [
        _task(
            "beta-open",
            updated=NOW - timedelta(days=6),
            progress="needs-action",
            **{"omnigent.ai:key": "BET-1"},
        ),
        _task(
            "beta-done",
            updated=NOW - timedelta(hours=5),
            progress="completed",
            progressUpdated=utc_text((NOW - timedelta(hours=5)).timestamp()),
            **{"omnigent.ai:key": "BET-2"},
        ),
    ]
    store.write(
        OWNER,
        "beta-feed",
        _parse(_group(*beta_tasks, title="Beta Feed")),
        NOW - timedelta(days=6),
    )
    assert store.assign_source_project(OWNER, "beta-feed", proj_beta.id) is not None

    # Call store.read_overview with deterministic NOW via route (override or store direct).
    data = read_task_board_overview(store, OWNER, now=NOW.timestamp(), now_limit=3)
    assert data["tiles"]["done24"] == 3
    assert data["tiles"]["done24Projects"] == 2
    # Now set: run-1, wait-stale, planned-3h, due-6h, changed-4h, span-active-10h?
    # Note: span-active-10h has lastActivity = NOW - 10h (within 24h!) -> counts as now!
    # Total non-shelved open = 11 (10 in alpha + 1 in beta); shelved = 1.
    assert data["tiles"]["shelved"] == 1
    assert data["tiles"]["stalled"] == 1
    assert data["tiles"]["waitingTasks"] == 1
    assert data["tiles"]["runningTasks"] == 1
    assert data["tiles"]["now"] == 6
    assert data["tiles"]["otherOpen"] == 5
    assert data["now"]["total"] == 6
    assert len(data["now"]["items"]) == 3  # capped at now_limit

    assert [item["uid"] for item in data["waiting"]["decide"]] == ["wait-stale"]
    assert data["waiting"]["decide"][0]["stale"] is True
    assert data["waiting"]["decide"][0]["waitingNote"] == "Approve rollout window"

    assert [item["uid"] for item in data["waiting"]["stalled"]] == ["stalled-1"]

    tl = data["timeline"]
    assert tl["done24Total"] == 3
    assert len(tl["done6h"]) == 4
    assert len(tl["done2h"]) == 12
    assert len(tl["started6h"]) == 4
    assert len(tl["started3h"]) == 8
    # done-2h and beta-done (5h ago) fall in bucket 3 ([NOW-6h, NOW]);
    # done-14h falls in bucket 1 ([NOW-18h, NOW-12h]).
    assert tl["done6h"][3]["count"] == 2
    assert tl["done6h"][1]["count"] == 1
    # started in past 24h: run-1 (3h ago -> started6h[3])
    assert tl["started24Total"] == 1
    assert tl["started6h"][3]["count"] == 1
    # future 12h: planned-3h (+3h) then due-6h (+6h), chronological order
    assert [item["uid"] for item in tl["future12h"]["items"]] == ["planned-3h", "due-6h"]
    assert all(item["scheduled"] is True for item in tl["future12h"]["items"])
    # later: planned-30h
    assert [item["uid"] for item in tl["later"]["items"]] == ["planned-30h"]
    assert tl["later"]["items"][0]["laterKind"] == "planned"
    # earlier in-process: wait-stale (no created? fallback), stalled-1, idle-71h, span-active-10h
    earlier_uids = {item["uid"] for item in tl["earlier"]["items"]}
    assert {"stalled-1", "idle-71h", "span-active-10h"}.issubset(earlier_uids)
    # sourcesWithoutPlanned includes beta-feed (open, no planned) and NOT alpha-feed
    assert "beta-feed" in tl["sourcesWithoutPlanned"]
    assert "alpha-feed" not in tl["sourcesWithoutPlanned"]

    # HTTP route test + project name resolution + project scoping
    resp = await overview_client.get("/v1/me/tasks/overview")
    assert resp.status_code == 200
    body = resp.json()
    projects_by_key = {p["key"]: p for p in body["projects"]}
    assert projects_by_key[proj_alpha.id]["name"] == "Alpha Workspace"
    assert projects_by_key[proj_beta.id]["name"] == "Beta Service"

    scoped = await overview_client.get(
        "/v1/me/tasks/overview", params={"project": proj_beta.id, "now_limit": 10}
    )
    assert scoped.status_code == 200
    scoped_body = scoped.json()
    assert scoped_body["project"] == proj_beta.id
    assert [p["key"] for p in scoped_body["projects"]] == [proj_beta.id]


def test_overview_cost_per_trigger_and_pg_explain(db_uri: str, store: TaskBoardStore) -> None:
    """Overview refresh stays flat from 200 -> 2,200 unrelated rows; PG EXPLAIN uses indexes."""
    owner = "overview-cost@example.test"
    engine = get_or_create_engine(db_uri)
    old_base = NOW - timedelta(days=40)

    def _noise(start: int, count: int, *, closed_only: bool) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for i in range(start, start + count):
            dt = old_base + timedelta(minutes=i * 5)
            is_closed = True if closed_only else (i % 2 == 0)
            item: dict[str, Any] = {
                "@type": "Task",
                "uid": f"noise-{i:04d}",
                "updated": utc_text(dt.timestamp()),
                "created": utc_text(dt.timestamp()),
                "title": f"Noise {i}",
                "progress": "completed" if is_closed else "needs-action",
                "omnigent.ai:group": {"id": f"grp-{i % 10}"},
            }
            if is_closed:
                item["progressUpdated"] = utc_text((dt + timedelta(minutes=30)).timestamp())
            rows.append(item)
        return rows

    active_tasks = [
        _task(
            "act-1",
            updated=NOW - timedelta(hours=2),
            progress="in-process",
            **{
                "omnigent.ai:workedBy": [
                    {"session": "s1", "from": utc_text((NOW - timedelta(hours=2)).timestamp())}
                ]
            },
        ),
        _task(
            "act-2",
            updated=NOW - timedelta(hours=1),
            progress="completed",
            progressUpdated=utc_text((NOW - timedelta(hours=1)).timestamp()),
        ),
        _task(
            "act-3",
            updated=NOW - timedelta(days=5),
            progress="needs-action",
            due=(NOW + timedelta(hours=4)).strftime("%Y-%m-%dT%H:%M:%S"),
            timeZone="UTC",
        ),
    ]
    store.write(owner, "active-src", _parse(_group(*active_tasks)), NOW)
    store.write(owner, "noise-closed", _parse(_group(*_noise(0, 200, closed_only=True))), old_base)
    store.write(
        owner, "noise-mixed", _parse(_group(*_noise(10000, 200, closed_only=False))), old_base
    )

    captured: list[tuple[str, Any]] = []

    def _record(
        _conn: Any, _cursor: Any, statement: str, parameters: Any, _ctx: Any, _em: Any
    ) -> None:
        upper = statement.lstrip().upper()
        if upper.startswith(("SELECT", "INSERT", "UPDATE", "DELETE")):
            captured.append((statement, parameters))

    event.listen(engine, "before_cursor_execute", _record)
    try:
        # Warm the index once, then measure at 400 noise rows.
        read_task_board_overview(store, owner, now=NOW.timestamp())
        captured.clear()
        small = read_task_board_overview(store, owner, now=NOW.timestamp())
        small_stmts = len(captured)
        assert small["tiles"]["done24"] == 1
        assert small["tiles"]["now"] == 2

        # Grow noise by 2,000 rows (1,000 old closed + 1,000 old open).
        store.write(
            owner, "noise-closed", _parse(_group(*_noise(200, 1000, closed_only=True))), old_base
        )
        store.write(
            owner, "noise-mixed", _parse(_group(*_noise(10200, 1000, closed_only=False))), old_base
        )

        # One sync absorbs the bulk write; subsequent warm refreshes must stay flat!
        read_task_board_overview(store, owner, now=NOW.timestamp())
        captured.clear()
        large = read_task_board_overview(store, owner, now=NOW.timestamp())
        large_stmts = len(captured)
        assert large_stmts == small_stmts, f"statement count grew: {small_stmts} -> {large_stmts}"
        assert large_stmts <= 6
        assert large["tiles"]["done24"] == 1
        assert large["tiles"]["now"] == 2

        # Cold overview on a fresh store with 1,200 closed noise rows must touch ZERO closed rows.
        fresh = TaskBoardStore(db_uri)
        captured.clear()
        cold = read_task_board_overview(fresh, owner, now=NOW.timestamp())
        assert cold["tiles"]["done24"] == 1
        cold_sqls = list(captured)

        if engine.dialect.name == "postgresql":
            with engine.begin() as conn:
                conn.exec_driver_sql("ANALYZE task_board_items")
                conn.exec_driver_sql("ANALYZE task_board_close_hours")
                conn.exec_driver_sql("ANALYZE task_board_sources")

            captured.clear()
            read_task_board_overview(store, owner, now=NOW.timestamp())
            warm_sqls = list(captured)

            with engine.begin() as conn:
                conn.exec_driver_sql("SET LOCAL random_page_cost = 1.1")
                for label, queries in (("warm", warm_sqls), ("cold", cold_sqls)):
                    for idx, (sql, params) in enumerate(queries):
                        if "task_board_items" not in sql and "task_board_close_hours" not in sql:
                            continue
                        raw_plan = conn.exec_driver_sql(
                            f"EXPLAIN (ANALYZE, FORMAT JSON) {sql}", params
                        ).scalar_one()
                        root = raw_plan[0]["Plan"]
                        nodes: list[str] = []
                        _collect_plan_nodes(root, nodes)
                        assert "Seq Scan" not in nodes, f"{label}[{idx}] used Seq Scan: {nodes}"
                        assert any("Index" in n for n in nodes), (
                            f"{label}[{idx}] lacked index: {nodes}"
                        )
                        if label == "warm":
                            scan_work: list[tuple[str, int]] = []
                            _collect_scan_work(root, scan_work)
                            for scan_type, touched in scan_work:
                                assert touched <= 50, (
                                    f"{label}[{idx}] {scan_type} touched {touched} rows"
                                )
    finally:
        event.remove(engine, "before_cursor_execute", _record)
