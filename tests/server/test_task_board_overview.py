"""Server tests and cost proof for GET /v1/me/tasks/overview."""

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
from sqlalchemy.orm import Session

from omnigent.db.db_models import SqlConversationMetadata, SqlTaskBoardItem, workspace_scope
from omnigent.db.utils import get_or_create_engine
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.auth import RESERVED_USER_LOCAL, UnifiedAuthProvider
from omnigent.server.routes import task_board as task_board_routes
from omnigent.server.routes.task_board import create_task_board_router
from omnigent.server.task_board import overview
from omnigent.server.task_board.models import TaskBoardLimits, parse_report, utc_text
from omnigent.server.task_board.overview import (
    OverviewOpenIndex,
    _OpenItemSummary,
    read_task_board_overview,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from omnigent.stores.session_liveness_store import SessionLivenessStore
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
    store: TaskBoardStore, project_store: SqlAlchemyProjectStore, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[httpx.AsyncClient]:
    fixed_clock = SimpleNamespace(time=lambda: NOW.timestamp())
    monkeypatch.setattr(overview, "time", fixed_clock)
    # The route reads the clock once for the overview and the session liveness counts.
    monkeypatch.setattr(task_board_routes, "time", fixed_clock)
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
        # 2. An old waiting note stays out of the waiting counts.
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
            **{
                "omnigent.ai:key": "ALP-6",
                "omnigent.ai:group": {"id": "release", "name": "Release"},
            },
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
            **{
                "omnigent.ai:key": "BET-2",
                "omnigent.ai:group": {"id": "shipped", "name": "Shipped"},
            },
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
    # Now set: run-1, planned-3h, due-6h, changed-4h, span-active-10h.
    # Note: span-active-10h has lastActivity = NOW - 10h (within 24h!) -> counts as now!
    # Total non-shelved open = 11 (10 in alpha + 1 in beta); shelved = 1.
    assert data["tiles"]["shelved"] == 1
    assert data["tiles"]["stalled"] == 1
    assert data["tiles"]["waitingTasks"] == 0
    assert data["tiles"]["runningTasks"] == 1
    assert data["tiles"]["now"] == 5
    assert data["tiles"]["otherOpen"] == 6
    assert data["now"]["total"] == 5
    assert len(data["now"]["items"]) == 3  # capped at now_limit

    assert data["waiting"]["decide"] == []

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
    assert {
        "projectKey": proj_beta.id,
        "groupId": "shipped",
        "name": "Shipped",
    } in body["timeline"]["closedScopes"]

    scoped = await overview_client.get(
        "/v1/me/tasks/overview", params={"project": proj_alpha.id, "group": "release"}
    )
    assert scoped.status_code == 200
    assert [item["uid"] for item in scoped.json()["timeline"]["future12h"]["items"]] == [
        "planned-3h"
    ]

    scoped = await overview_client.get(
        "/v1/me/tasks/overview", params={"project": proj_beta.id, "now_limit": 10}
    )
    assert scoped.status_code == 200
    scoped_body = scoped.json()
    assert scoped_body["project"] == proj_beta.id
    assert [p["key"] for p in scoped_body["projects"]] == [proj_beta.id]


def test_overview_waiting_takes_precedence_over_running(
    store: TaskBoardStore, db_uri: str
) -> None:
    owner = RESERVED_USER_LOCAL
    running_id, inbox_id = "a" * 32, "b" * 32
    with store._writes("seed_overview_liveness") as db:
        for session_id, state in ((running_id, "running"), (inbox_id, "inbox")):
            db.add(
                SqlConversationMetadata(
                    id=session_id, liveness_owner_id=owner, liveness_state=state
                )
            )
    running = [{"session": running_id, "from": utc_text(NOW.timestamp())}]
    old_note = {
        "on": "user",
        "note": "Old request",
        "since": utc_text((NOW - timedelta(days=2)).timestamp()),
    }
    store.write(
        owner,
        "waiting-feed",
        _parse(
            _group(
                _task(
                    "inbox",
                    **{
                        "omnigent.ai:owner": f"session:{inbox_id}",
                        "omnigent.ai:workedBy": running,
                        "omnigent.ai:waiting": old_note,
                    },
                ),
                _task(
                    "active-note",
                    **{
                        "omnigent.ai:workedBy": running,
                        "omnigent.ai:waiting": {"on": "user", "note": "Approve change"},
                    },
                ),
                _task(
                    "stale-note",
                    **{"omnigent.ai:workedBy": running, "omnigent.ai:waiting": old_note},
                ),
                _task("title-only", title="Waiting on you", **{"omnigent.ai:workedBy": running}),
            )
        ),
        NOW,
    )

    data = read_task_board_overview(
        store,
        owner,
        now=NOW.timestamp(),
        liveness_store=SessionLivenessStore(SqlAlchemyConversationStore(db_uri)),
    )
    assert data["tiles"]["waitingTasks"] == 2
    assert data["tiles"]["runningTasks"] == 2
    assert [item["state"] for item in data["now"]["items"]] == [
        "waiting",
        "waiting",
        "running",
        "running",
    ]
    assert {item["uid"]: item["waitingNote"] for item in data["waiting"]["decide"]} == {
        "inbox": "Task inbox",
        "active-note": "Approve change",
    }
    assert data["projects"][0]["wait"] == 2


def test_series_overview_does_not_load_unrelated_series(
    db_uri: str, store: TaskBoardStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = NOW - timedelta(days=5)
    target = _task("target", updated=old, **{"omnigent.ai:group": {"id": "target"}})
    engine = get_or_create_engine(db_uri)
    loaded: list[str] = []
    statements: list[str] = []
    touched_groups: list[str] = []
    original_getattribute = _OpenItemSummary.__getattribute__

    def record_access(summary: _OpenItemSummary, name: str) -> Any:
        value = original_getattribute(summary, name)
        if name == "group_id":
            touched_groups.append(value)
        return value

    monkeypatch.setattr(_OpenItemSummary, "__getattribute__", record_access)

    def record_row(row: SqlTaskBoardItem, _context: Any) -> None:
        loaded.append(row.uid)

    def record_statement(
        _conn: Any, _cursor: Any, statement: str, _params: Any, _context: Any, _many: Any
    ) -> None:
        if statement.lstrip().upper().startswith("SELECT"):
            statements.append(statement)

    def measure(noise_count: int) -> tuple[tuple[int, int, int], tuple[int, int, int]]:
        noise = [
            _task(f"noise-{index}", updated=old, **{"omnigent.ai:group": {"id": "other"}})
            for index in range(noise_count)
        ]
        store.write(
            OWNER,
            "same-project",
            _parse(_group(target, *noise)),
            old + timedelta(seconds=noise_count),
        )
        index = OverviewOpenIndex()

        def read_series() -> tuple[int, int, int]:
            loaded.clear()
            statements.clear()
            touched_groups.clear()
            result = read_task_board_overview(
                store,
                OWNER,
                project="src:same-project",
                group="target",
                now=NOW.timestamp(),
                open_index=index,
            )
            assert [item["uid"] for item in result["timeline"]["unplannedTodo"]["items"]] == [
                "target"
            ]
            return len(statements), len(loaded), len(touched_groups)

        cold = read_series()
        read_task_board_overview(store, OWNER, now=NOW.timestamp(), open_index=index)
        return cold, read_series()

    event.listen(SqlTaskBoardItem, "load", record_row)
    event.listen(engine, "before_cursor_execute", record_statement)
    try:
        small = measure(2)
        large = measure(2002)
        assert large == small
        assert all(rows <= 1 for _, rows, _ in large)
    finally:
        event.remove(SqlTaskBoardItem, "load", record_row)
        event.remove(engine, "before_cursor_execute", record_statement)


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

        # Grow noise by 2,000 rows (1,000 old closed + 500 old closed + 500 old open)
        # using a distinct later backdated timestamp and verifying the added open rows appear.
        old_write_2 = old_base + timedelta(days=2)
        store.write(
            owner,
            "noise-closed",
            _parse(_group(*_noise(200, 1000, closed_only=True))),
            old_write_2,
        )
        store.write(
            owner,
            "noise-mixed",
            _parse(_group(*_noise(10200, 1000, closed_only=False))),
            old_write_2,
        )

        # First post-write refresh MUST absorb the backdated bulk write (including +500 open rows).
        captured.clear()
        post_write = read_task_board_overview(store, owner, now=NOW.timestamp())
        assert post_write["tiles"]["otherOpen"] == small["tiles"]["otherOpen"] + 500

        # Subsequent warm refresh stays flat at the exact same statement count.
        captured.clear()
        large = read_task_board_overview(store, owner, now=NOW.timestamp())
        large_stmts = len(captured)
        assert large_stmts == small_stmts, f"statement count grew: {small_stmts} -> {large_stmts}"
        assert large_stmts <= 6
        assert large["tiles"]["done24"] == 1
        assert large["tiles"]["now"] == 2
        assert large["tiles"]["otherOpen"] == small["tiles"]["otherOpen"] + 500
        assert any("planned_key" in sql for sql, _ in captured)

        # Cold overview on a fresh store with 1,200 closed noise rows must touch ZERO closed rows.
        fresh = TaskBoardStore(db_uri)
        captured.clear()
        cold = read_task_board_overview(fresh, owner, now=NOW.timestamp())
        assert cold["tiles"]["done24"] == 1
        assert cold["tiles"]["otherOpen"] == large["tiles"]["otherOpen"]
        cold_sqls = list(captured)

        # Cold single-project read uses ix_task_board_items_project_closed.
        fresh_proj = TaskBoardStore(db_uri)
        captured.clear()
        proj_cold = read_task_board_overview(
            fresh_proj, owner, project="src:active-src", now=NOW.timestamp()
        )
        assert proj_cold["tiles"]["done24"] == 1
        assert proj_cold["tiles"]["otherOpen"] == 0
        proj_cold_sqls = list(captured)

        if engine.dialect.name == "postgresql":
            with engine.begin() as conn:
                conn.exec_driver_sql("ANALYZE task_board_items")
                conn.exec_driver_sql("ANALYZE task_board_close_hours")
                conn.exec_driver_sql("ANALYZE task_board_scope_counts")
                conn.exec_driver_sql("ANALYZE task_board_sources")

            captured.clear()
            read_task_board_overview(store, owner, now=NOW.timestamp())
            warm_sqls = list(captured)

            with engine.begin() as conn:
                conn.exec_driver_sql("SET LOCAL random_page_cost = 1.1")
                for label, queries in (
                    ("warm", warm_sqls),
                    ("cold", cold_sqls),
                    ("proj_cold", proj_cold_sqls),
                ):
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
                        if label in {"warm", "proj_cold"}:
                            scan_work: list[tuple[str, int]] = []
                            _collect_scan_work(root, scan_work)
                            for scan_type, touched in scan_work:
                                assert touched <= 50, (
                                    f"{label}[{idx}] {scan_type} touched {touched} rows"
                                )
    finally:
        event.remove(engine, "before_cursor_execute", _record)


def test_overview_done24_exact_above_200_closes_and_partial_hours(
    db_uri: str, store: TaskBoardStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Above 200 closes/24h, totals and 2h/6h buckets stay exact across partial UTC hours."""
    owner = "overview-200plus@example.test"
    # Non-hour-aligned as_of so both lower and upper UTC hours are partial.
    as_of = datetime(2026, 12, 9, 12, 35, 0, tzinfo=UTC)
    past_from = as_of - timedelta(hours=24)  # 2026-12-08 12:35:00Z
    tasks: list[dict[str, Any]] = []

    # 10 closures in the SAME lower UTC hour (12:00..12:34Z) BEFORE past_from: MUST be excluded!
    for i in range(10):
        closed_at = datetime(2026, 12, 8, 12, 10 + i, 0, tzinfo=UTC)
        tasks.append(
            _task(
                f"outside-before-{i}",
                updated=closed_at,
                progress="completed",
                progressUpdated=utc_text(closed_at.timestamp()),
                **{"omnigent.ai:group": {"id": "outside-window"}},
            )
        )

    # 15 closures in the partial lower boundary (12:36..12:50Z -> bucket 0).
    for i in range(15):
        closed_at = past_from + timedelta(minutes=1 + i)
        tasks.append(
            _task(
                f"in-lower-{i}",
                updated=closed_at,
                progress="completed",
                progressUpdated=utc_text(closed_at.timestamp()),
                **{"omnigent.ai:group": {"id": "outside-detail-cap"}},
            )
        )

    # 200 closures in the interior (15:00..23:20Z -> buckets 1..5).
    for i in range(200):
        closed_at = past_from + timedelta(hours=2, minutes=30 + i * 2)
        tasks.append(
            _task(
                f"in-mid-{i}",
                updated=closed_at,
                progress="completed",
                progressUpdated=utc_text(closed_at.timestamp()),
            )
        )

    # 15 closures in the partial upper boundary (12:05..12:19Z -> bucket 11).
    for i in range(15):
        closed_at = datetime(2026, 12, 9, 12, 5 + i, 0, tzinfo=UTC)
        tasks.append(
            _task(
                f"in-upper-{i}",
                updated=closed_at,
                progress="completed",
                progressUpdated=utc_text(closed_at.timestamp()),
            )
        )

    store.write(owner, "busy-src", _parse(_group(*tasks)), as_of)
    # Seed 1,500 old historical closed rows across 1,500 distinct hours so both
    # task_board_items and task_board_close_hours have realistic multi-page size for PG EXPLAIN.
    old_ts = as_of - timedelta(days=5)
    old_history = [
        _task(
            f"hist-{i}",
            updated=old_ts - timedelta(hours=i),
            progress="completed",
            progressUpdated=utc_text((old_ts - timedelta(hours=i)).timestamp()),
        )
        for i in range(1500)
    ]
    store.write(owner, "hist-src", _parse(_group(*old_history)), old_ts)
    aggregate_rows: list[int] = []
    execute = Session.execute

    def count_aggregate_rows(session: Session, statement: Any, *args: Any, **kwargs: Any) -> Any:
        result = execute(session, statement, *args, **kwargs)
        sql = str(statement).lower()
        if "task_board_items" in sql and "group by" in sql and "count(" in sql:
            frozen = result.freeze()
            aggregate_rows.append(len(frozen.data))
            return frozen()
        return result

    with monkeypatch.context() as patch:
        patch.setattr(Session, "execute", count_aggregate_rows)
        data = read_task_board_overview(store, owner, now=as_of.timestamp())

    expected_total = 15 + 200 + 15
    assert data["tiles"]["done24"] == expected_total
    assert data["timeline"]["done24Total"] == expected_total
    assert sum(b["count"] for b in data["timeline"]["done2h"]) == expected_total
    assert sum(b["count"] for b in data["timeline"]["done6h"]) == expected_total
    # Lower boundary bucket (bucket 0) must keep its 15 count even though detail items cap at 200.
    assert data["timeline"]["done2h"][0]["count"] == 15
    assert data["timeline"]["done2h"][11]["count"] == 15
    assert data["projects"][0]["done24"] == expected_total
    assert {scope["groupId"] for scope in data["timeline"]["closedScopes"]} == {
        "",
        "outside-detail-cap",
    }
    nonempty_buckets = sum(bucket["count"] > 0 for bucket in data["timeline"]["done2h"])
    assert sum(aggregate_rows) == nonempty_buckets + len(data["timeline"]["closedScopes"])

    engine = get_or_create_engine(db_uri)
    captured: list[tuple[str, Any]] = []

    def _rec(_c: Any, _cur: Any, sql: str, params: Any, _ctx: Any, _em: Any) -> None:
        if sql.lstrip().upper().startswith(("SELECT", "WITH")):
            captured.append((sql, params))

    if engine.dialect.name == "postgresql":
        with engine.begin() as conn:
            conn.exec_driver_sql("ANALYZE task_board_items")
            conn.exec_driver_sql("ANALYZE task_board_scope_counts")
            conn.exec_driver_sql("ANALYZE task_board_sources")
    event.listen(engine, "before_cursor_execute", _rec)
    try:
        read_task_board_overview(store, owner, now=as_of.timestamp())
    finally:
        event.remove(engine, "before_cursor_execute", _rec)
    # Warm >200 closes refresh (non-hour-aligned) stays <= 6 SQL statements!
    assert len(captured) <= 6, f"gt200 warm refresh ran {len(captured)} SELECTs"
    if engine.dialect.name == "postgresql":
        with engine.begin() as conn:
            conn.exec_driver_sql("SET LOCAL random_page_cost = 1.1")
            for idx, (sql, params) in enumerate(captured):
                if "task_board_items" not in sql:
                    continue
                plan = conn.exec_driver_sql(
                    f"EXPLAIN (ANALYZE, FORMAT JSON) {sql}", params
                ).scalar_one()
                nodes: list[str] = []
                _collect_plan_nodes(plan[0]["Plan"], nodes)
                assert "Seq Scan" not in nodes, f"gt200[{idx}] used Seq Scan: {nodes}"


def test_overview_archived_native_span_and_changed_at_now(store: TaskBoardStore) -> None:
    """Archived native sessions close unended spans; recent changed_at qualifies for now."""
    owner = "overview-native-span@example.test"
    archived_sid = "11111111111111111111111111111111"
    live_sid = "22222222222222222222222222222222"
    archived_at = int((NOW - timedelta(hours=80)).timestamp())
    store.session_lookup = lambda _s, _o, ids: {
        sid: (archived_at if sid == archived_sid else None) for sid in ids
    }

    # Native task with unended workedBy for an archived session >72h ago -> stalled, not running.
    created_old = NOW - timedelta(hours=90)
    archived_item = store.native_create(
        owner,
        f"session:{archived_sid}",
        {"title": "Archived span task", "progress": "in-process"},
    )
    live_item = store.native_create(
        owner,
        f"session:{live_sid}",
        {"title": "Live span task", "progress": "in-process"},
    )

    with store._writes("test_backdate_native_spans") as session:
        row = session.get(SqlTaskBoardItem, (0, owner, "native", archived_item["uid"]))
        assert row is not None
        old_iso = utc_text(created_old.timestamp())
        row.body = {
            **row.body,
            "created": old_iso,
            "updated": old_iso,
            "progressUpdated": old_iso,
            "omnigent.ai:workedBy": [{"session": archived_sid, "from": old_iso}],
        }
        row.changed_at = created_old.timestamp()
        row.source_updated = created_old.timestamp()
        live_row = session.get(SqlTaskBoardItem, (0, owner, "native", live_item["uid"]))
        assert live_row is not None
        recent_iso = utc_text((NOW - timedelta(hours=2)).timestamp())
        live_row.body = {
            **live_row.body,
            "created": recent_iso,
            "updated": recent_iso,
            "omnigent.ai:workedBy": [{"session": live_sid, "from": recent_iso}],
        }
        live_row.changed_at = (NOW - timedelta(hours=2)).timestamp()
    # Task with old body.updated (5d ago) but recent changed_at (1h ago) -> in now!
    store.write(
        owner,
        "restored-src",
        _parse(
            _group(
                _task(
                    "restored-1",
                    updated=NOW - timedelta(days=5),
                    created=utc_text((NOW - timedelta(days=5)).timestamp()),
                    progress="needs-action",
                )
            )
        ),
        NOW - timedelta(hours=1),
    )

    data = read_task_board_overview(store, owner, now=NOW.timestamp())
    assert data["tiles"]["runningTasks"] == 1
    assert data["tiles"]["stalled"] == 1
    assert [item["title"] for item in data["waiting"]["stalled"]] == ["Archived span task"]
    assert data["waiting"]["stalled"][0]["inNow"] is False
    now_uids = {item["uid"] for item in data["now"]["items"]}
    assert "restored-1" in now_uids


@pytest.mark.asyncio
async def test_overview_http_auth_owner_workspace_and_project_cost(
    db_uri: str,
    store: TaskBoardStore,
    project_store: SqlAlchemyProjectStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Enforce auth, owner/workspace isolation, and HTTP project-scoped cost."""
    fixed_clock = SimpleNamespace(time=lambda: NOW.timestamp())
    monkeypatch.setattr(overview, "time", fixed_clock)
    monkeypatch.setattr(task_board_routes, "time", fixed_clock)
    owner_a = "alice@example.test"
    owner_b = "bob@example.test"
    proj_a = project_store.create(
        "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "Alice Secret Project", owner_a
    )
    proj_b = project_store.create("bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", "Bob Project", owner_b)

    store.write(
        owner_a,
        "alice-src",
        _parse(_group(_task("a-1", updated=NOW - timedelta(hours=1), progress="in-process"))),
        NOW,
    )
    assert store.assign_source_project(owner_a, "alice-src", proj_a.id) is not None
    # Put an item in owner_b referencing proj_a.id to prove cross-owner project name cannot leak.
    store.write(
        owner_b,
        "bob-src",
        _parse(_group(_task("b-1", updated=NOW - timedelta(hours=1), progress="in-process"))),
        NOW,
    )
    assert store.assign_source_project(owner_b, "bob-src", proj_a.id) is not None

    # Warm owner_a in workspace 0, then verify workspace 2 does NOT reuse cached items.
    ws0_data = read_task_board_overview(store, owner_a, project_owner=owner_a, now=NOW.timestamp())
    assert ws0_data["tiles"]["now"] == 1
    with workspace_scope(2):
        ws2_data = read_task_board_overview(
            store, owner_a, project_owner=owner_a, now=NOW.timestamp()
        )
        assert ws2_data["tiles"]["now"] == 0
        assert ws2_data["projects"] == []

    # Auth enforcement via header auth requiring X-Forwarded-User.
    auth = UnifiedAuthProvider(source="header", local_single_user=False)
    app = FastAPI()
    app.state.project_store = project_store
    app.include_router(create_task_board_router(store, auth_provider=auth), prefix="/v1")
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        with pytest.raises(OmnigentError) as exc_info:
            await client.get("/v1/me/tasks/overview")
        assert exc_info.value.code == ErrorCode.UNAUTHORIZED

        # Measure HTTP named-project SQL budget (cold single-project + warm).
        engine = get_or_create_engine(db_uri)
        http_sql: list[str] = []

        def _rec_http(_c: Any, _cur: Any, sql: str, _p: Any, _ctx: Any, _em: Any) -> None:
            if sql.lstrip().upper().startswith("SELECT"):
                http_sql.append(sql)

        event.listen(engine, "before_cursor_execute", _rec_http)
        try:
            resp_a = await client.get(
                "/v1/me/tasks/overview",
                params={"project": proj_a.id},
                headers={"X-Forwarded-Email": owner_a},
            )
            assert resp_a.status_code == 200
            assert len(http_sql) <= 7, f"HTTP project overview ran {len(http_sql)} SELECTs"
        finally:
            event.remove(engine, "before_cursor_execute", _rec_http)
        body_a = resp_a.json()
        assert body_a["projects"][0]["name"] == "Alice Secret Project"
        assert [i["uid"] for i in body_a["now"]["items"]] == ["a-1"]

        resp_b = await client.get(
            "/v1/me/tasks/overview",
            headers={"X-Forwarded-Email": owner_b},
        )
        assert resp_b.status_code == 200
        body_b = resp_b.json()
        assert [i["uid"] for i in body_b["now"]["items"]] == ["b-1"]
        # Owner B must NOT receive Alice's project name!
        assert body_b["projects"][0]["name"] != "Alice Secret Project"
        assert proj_b.name not in [p["name"] for p in body_b["projects"]]
