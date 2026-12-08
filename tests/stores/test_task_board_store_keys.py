"""Store, API, counter, and query-plan tests for task board S3 store keys."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
from fastapi import FastAPI
from sqlalchemy import event

from omnigent.db.db_models import (
    SqlTaskBoardCloseHour,
    SqlTaskBoardItem,
    SqlTaskBoardScopeCount,
    SqlTaskBoardSource,
)
from omnigent.db.utils import get_or_create_engine
from omnigent.server.auth import UnifiedAuthProvider
from omnigent.server.routes.task_board import create_task_board_router
from omnigent.server.task_board.models import (
    ReportError,
    TaskBoardLimits,
    parse_report,
    utc_text,
)
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from omnigent.stores.task_board_store import ItemQuery, TaskBoardStore

STAMP = "2026-12-08T06:30:00Z"
NOW = datetime(2026, 12, 8, 7, 0, 0, tzinfo=UTC)


def _task(uid: str = "t-1", **changes: Any) -> dict[str, Any]:
    return {
        "@type": "Task",
        "uid": uid,
        "updated": STAMP,
        "created": "2026-12-08T05:15:00Z",
        "title": f"Task {uid}",
        "progress": "needs-action",
        **changes,
    }


def _group(*tasks: dict[str, Any], **changes: Any) -> dict[str, Any]:
    return {
        "@type": "Group",
        "uid": "feed-1",
        "updated": STAMP,
        "entries": list(tasks),
        **changes,
    }


def _parse(payload: dict[str, Any]):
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
async def api_client(
    store: TaskBoardStore,
    project_store: SqlAlchemyProjectStore,
):
    auth = UnifiedAuthProvider(source="header", local_single_user=False)
    app = FastAPI()
    app.state.project_store = project_store
    app.include_router(
        create_task_board_router(store, auth_provider=auth),
        prefix="/v1",
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app),
        base_url="http://test",
        headers={"X-Forwarded-Email": "owner@example.test"},
    ) as client:
        yield client


def _collect_plan_nodes(node: dict[str, Any], out: list[str]) -> None:
    node_type = node.get("Node Type")
    if isinstance(node_type, str):
        out.append(node_type)
    for child in node.get("Plans", []):
        if isinstance(child, dict):
            _collect_plan_nodes(child, out)


async def test_project_resolution_native_and_reported_sources(
    api_client: httpx.AsyncClient,
    project_store: SqlAlchemyProjectStore,
) -> None:
    proj_a = project_store.create(
        "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "Alpha Project", "owner@example.test"
    )
    proj_b = project_store.create(
        "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", "Beta Project", "owner@example.test"
    )

    # Native task with explicit project + optional series group + key + planned time.
    create_resp = await api_client.post(
        "/v1/me/tasks/native",
        json={
            "title": "Native with explicit project",
            "project": proj_a.id,
            "group": {"id": "sprint-1", "name": "Sprint 1"},
            "key": "ALPHA-1",
            "due": "2026-12-09T10:00:00",
        },
    )
    assert create_resp.status_code == 200
    nat = create_resp.json()
    assert nat["omnigent.ai:project"] == proj_a.id
    assert nat["omnigent.ai:group"] == {"id": "sprint-1", "name": "Sprint 1"}
    assert nat["omnigent.ai:key"] == "ALPHA-1"

    # Legacy native create (group=project id, no project field) still resolves project_key.
    legacy_resp = await api_client.post(
        "/v1/me/tasks/native",
        json={"title": "Legacy native", "group": {"id": proj_b.id}},
    )
    assert legacy_resp.status_code == 200
    legacy = legacy_resp.json()
    assert legacy["omnigent.ai:project"] == proj_b.id

    # Reported source without omnigent.ai:project resolves to src:<source_id>.
    put_unassigned = await api_client.put(
        "/v1/me/tasks/sources/feed-a",
        content=json.dumps(_group(_task("a-1", **{"omnigent.ai:key": "FA-1"}))),
        headers={"Content-Type": "application/jscalendar+json"},
    )
    assert put_unassigned.status_code == 200
    got_a = (
        await api_client.get("/v1/me/tasks/item", params={"source": "feed-a", "uid": "a-1"})
    ).json()
    assert got_a["omnigent.ai:project"] == "src:feed-a"

    # Reported Group carrying omnigent.ai:project resolves against owner's project name.
    put_named = await api_client.put(
        "/v1/me/tasks/sources/feed-b",
        content=json.dumps(
            _group(
                _task("b-1", **{"omnigent.ai:group": {"id": "series-x", "name": "Series X"}}),
                **{"omnigent.ai:project": "Alpha Project"},
            )
        ),
        headers={"Content-Type": "application/jscalendar+json"},
    )
    assert put_named.status_code == 200
    got_b = (
        await api_client.get("/v1/me/tasks/item", params={"source": "feed-b", "uid": "b-1"})
    ).json()
    assert got_b["omnigent.ai:project"] == proj_a.id
    assert got_b["omnigent.ai:group"] == {"id": "series-x", "name": "Series X"}

    # Unknown project name in report does not fail write; falls back to src:<source_id>.
    put_unknown = await api_client.put(
        "/v1/me/tasks/sources/feed-unknown",
        content=json.dumps(_group(_task("u-1"), **{"omnigent.ai:project": "No Such Project"})),
        headers={"Content-Type": "application/jscalendar+json"},
    )
    assert put_unknown.status_code == 200
    got_u = (
        await api_client.get("/v1/me/tasks/item", params={"source": "feed-unknown", "uid": "u-1"})
    ).json()
    assert got_u["omnigent.ai:project"] == "src:feed-unknown"

    # Reported Task cannot set read-only omnigent.ai:project directly.
    put_spoof = await api_client.put(
        "/v1/me/tasks/sources/feed-a",
        content=json.dumps(_task("bad-1", **{"omnigent.ai:project": proj_a.id})),
        headers={"Content-Type": "application/jscalendar+json"},
    )
    assert put_spoof.status_code == 422

    # GET /v1/me/tasks?project=<proj_a.id> returns both native and reported items in Alpha Project.
    alpha_list = (await api_client.get("/v1/me/tasks", params={"project": proj_a.id})).json()
    alpha_refs = {(e["omnigent.ai:source"], e["uid"]) for e in alpha_list["entries"]}
    assert alpha_refs == {("native", nat["uid"]), ("feed-b", "b-1")}

    # GET /v1/me/tasks/sources includes project_id and project_key.
    sources_by_id = {
        s["id"]: s for s in (await api_client.get("/v1/me/tasks/sources")).json()["sources"]
    }
    assert sources_by_id["feed-a"]["project_id"] is None
    assert sources_by_id["feed-a"]["project_key"] == "src:feed-a"
    assert sources_by_id["feed-b"]["project_id"] == proj_a.id
    assert sources_by_id["feed-b"]["project_key"] == proj_a.id


async def test_source_reassignment_moves_items_and_counters(
    api_client: httpx.AsyncClient,
    store: TaskBoardStore,
    project_store: SqlAlchemyProjectStore,
) -> None:
    proj = project_store.create(
        "cccccccccccccccccccccccccccccccc", "Target Project", "owner@example.test"
    )
    owner = "owner@example.test"

    # Write 2 open items and 1 closed item to feed-move.
    payload = _group(
        _task(
            "m-1",
            created="2026-12-08T01:10:00Z",
            **{"omnigent.ai:group": {"id": "s1", "name": "S1"}},
        ),
        _task(
            "m-2",
            created="2026-12-08T01:20:00Z",
            **{"omnigent.ai:group": {"id": "s2", "name": "S2"}},
        ),
        _task(
            "m-3",
            created="2026-12-08T02:15:00Z",
            progress="completed",
            progressUpdated="2026-12-08T04:30:00Z",
            **{"omnigent.ai:group": {"id": "s1", "name": "S1"}},
        ),
    )
    resp = await api_client.put(
        "/v1/me/tasks/sources/feed-move",
        content=json.dumps(payload),
        headers={"Content-Type": "application/jscalendar+json"},
    )
    assert resp.status_code == 200
    assert store.read_scope_counts(owner) == {
        ("src:feed-move", "s1"): 1,
        ("src:feed-move", "s2"): 1,
    }

    # Assign feed-move -> proj.id via PATCH /v1/me/tasks/sources/{source_id}.
    patch_resp = await api_client.patch(
        "/v1/me/tasks/sources/feed-move",
        json={"project_id": proj.id},
    )
    assert patch_resp.status_code == 200
    assert patch_resp.json()["project_id"] == proj.id
    assert patch_resp.json()["project_key"] == proj.id

    # Items and both counter tables moved cleanly; old project_key has zero leftover rows.
    assert store.read_scope_counts(owner) == {
        (proj.id, "s1"): 1,
        (proj.id, "s2"): 1,
    }
    old_counts = (
        await api_client.get(
            "/v1/me/tasks/counts",
            params={
                "project": "src:feed-move",
                "from": "2026-12-08T00:00:00Z",
                "to": "2026-12-09T00:00:00Z",
            },
        )
    ).json()
    assert old_counts["closed"] == 0
    assert old_counts["opened"] == 0

    new_counts = (
        await api_client.get(
            "/v1/me/tasks/counts",
            params={
                "project": proj.id,
                "from": "2026-12-08T00:00:00Z",
                "to": "2026-12-09T00:00:00Z",
            },
        )
    ).json()
    assert new_counts["closed"] == 1
    assert new_counts["opened"] == 3

    # Subsequent report with a different omnigent.ai:project does NOT overwrite user assignment.
    project_store.create("dddddddddddddddddddddddddddddddd", "Other Project", owner)
    resp2 = await api_client.put(
        "/v1/me/tasks/sources/feed-move",
        content=json.dumps(
            _group(
                _task("m-4", updated="2026-12-08T07:00:00Z"),
                updated="2026-12-08T07:00:00Z",
                **{"omnigent.ai:project": "Other Project"},
            )
        ),
        headers={"Content-Type": "application/jscalendar+json"},
    )
    assert resp2.status_code == 200
    got_m4 = (
        await api_client.get("/v1/me/tasks/item", params={"source": "feed-move", "uid": "m-4"})
    ).json()
    assert got_m4["omnigent.ai:project"] == proj.id

    # Clearing project_id (null) moves everything back to src:feed-move.
    clear_resp = await api_client.patch(
        "/v1/me/tasks/sources/feed-move",
        json={"project_id": None},
    )
    assert clear_resp.status_code == 200
    assert clear_resp.json()["project_id"] is None
    assert clear_resp.json()["project_key"] == "src:feed-move"
    assert store.read_scope_counts(owner, project=proj.id) == {}
    assert store.read_scope_counts(owner, project="src:feed-move") == {
        ("src:feed-move", ""): 1,
        ("src:feed-move", "s1"): 1,
        ("src:feed-move", "s2"): 1,
    }


async def test_order_closed_keyset_pagination_and_sargable_window(
    api_client: httpx.AsyncClient,
) -> None:
    # Write 5 closed tasks (including an exact closed_key tie and sub-microsecond timestamps)
    # plus 2 open tasks that must never appear in order=closed.
    tasks = [
        _task("open-1", progress="needs-action"),
        _task("open-2", progress="in-process"),
        _task("c-1", progress="completed", progressUpdated="2026-12-08T01:00:00Z"),
        _task("c-2", progress="completed", progressUpdated="2026-12-08T02:00:00Z"),
        _task("c-3a", progress="completed", progressUpdated="2026-12-08T03:00:00Z"),
        _task("c-3b", progress="completed", progressUpdated="2026-12-08T03:00:00Z"),
        _task("c-4", progress="completed", progressUpdated="2026-12-08T04:00:00.0000005Z"),
    ]
    resp = await api_client.put(
        "/v1/me/tasks/sources/src-closed",
        content=json.dumps(_group(*tasks)),
        headers={"Content-Type": "application/jscalendar+json"},
    )
    assert resp.status_code == 200

    # order=closed cannot be combined with changed_after.
    bad = await api_client.get(
        "/v1/me/tasks",
        params={"order": "closed", "changed_after": "2026-12-08T00:00:00Z"},
    )
    assert bad.status_code == 422

    # Keyset paginate 2 at a time and collect exact descending order.
    collected: list[str] = []
    cursor: str | None = None
    pages = 0
    while True:
        params: dict[str, Any] = {
            "project": "src:src-closed",
            "order": "closed",
            "limit": 2,
        }
        if cursor is not None:
            params["cursor"] = cursor
        page = (await api_client.get("/v1/me/tasks", params=params)).json()
        pages += 1
        collected.extend(entry["uid"] for entry in page["entries"])
        cursor = page.get("omnigent.ai:cursor")
        if cursor is None:
            break
    assert pages == 3
    assert collected == ["c-4", "c-3b", "c-3a", "c-2", "c-1"]

    # Sargable closed_after / closed_before keeps sub-microsecond accuracy.
    sub_after = (
        await api_client.get(
            "/v1/me/tasks",
            params={
                "project": "src:src-closed",
                "closed_after": "2026-12-08T04:00:00.0000006Z",
            },
        )
    ).json()
    assert sub_after["entries"] == []

    sub_hit = (
        await api_client.get(
            "/v1/me/tasks",
            params={
                "project": "src:src-closed",
                "closed_after": "2026-12-08T04:00:00.0000004Z",
                "closed_before": "2026-12-08T04:00:00.0000006Z",
            },
        )
    ).json()
    assert [e["uid"] for e in sub_hit["entries"]] == ["c-4"]


async def test_planned_before_and_lifecycle_transitions(
    api_client: httpx.AsyncClient,
) -> None:
    payload = _group(
        _task("p-soon", start="2026-12-08T10:00:00", due="2026-12-09T10:00:00"),
        _task(
            "p-tz",
            due="2026-12-08T19:00:00",
            timeZone="Asia/Shanghai",  # 2026-12-08T11:00:00Z
        ),
        _task("p-later", due="2026-12-12T10:00:00"),
        _task("p-none"),
        _task("p-closed", due="2026-12-08T08:00:00", progress="completed"),
    )
    resp = await api_client.put(
        "/v1/me/tasks/sources/src-plan",
        content=json.dumps(payload),
        headers={"Content-Type": "application/jscalendar+json"},
    )
    assert resp.status_code == 200

    res = (
        await api_client.get(
            "/v1/me/tasks",
            params={"planned_before": "2026-12-08T12:00:00Z"},
        )
    ).json()
    assert {e["uid"] for e in res["entries"]} == {"p-soon", "p-tz"}

    # Closing p-soon clears planned_key; reopening restores it.
    close_resp = await api_client.put(
        "/v1/me/tasks/sources/src-plan",
        content=json.dumps(
            _task(
                "p-soon",
                updated="2026-12-08T08:00:00Z",
                start="2026-12-08T10:00:00",
                due="2026-12-09T10:00:00",
                progress="completed",
                progressUpdated="2026-12-08T08:00:00Z",
            )
        ),
        headers={"Content-Type": "application/jscalendar+json"},
    )
    assert close_resp.status_code == 200
    res2 = (
        await api_client.get(
            "/v1/me/tasks",
            params={"planned_before": "2026-12-08T12:00:00Z"},
        )
    ).json()
    assert {e["uid"] for e in res2["entries"]} == {"p-tz"}

    reopen_resp = await api_client.put(
        "/v1/me/tasks/sources/src-plan",
        content=json.dumps(
            _task(
                "p-soon",
                updated="2026-12-08T09:00:00Z",
                start="2026-12-08T10:00:00",
                due="2026-12-09T10:00:00",
                progress="in-process",
            )
        ),
        headers={"Content-Type": "application/jscalendar+json"},
    )
    assert reopen_resp.status_code == 200
    res3 = (
        await api_client.get(
            "/v1/me/tasks",
            params={"planned_before": "2026-12-08T12:00:00Z"},
        )
    ).json()
    assert {e["uid"] for e in res3["entries"]} == {"p-soon", "p-tz"}


async def test_counters_exact_on_close_reopen_gone_shadow_and_delete(
    api_client: httpx.AsyncClient,
    store: TaskBoardStore,
) -> None:
    owner = "owner@example.test"

    # Create 2 open tasks in series g1.
    await api_client.put(
        "/v1/me/tasks/sources/src-cnt",
        content=json.dumps(
            _group(
                _task(
                    "k-1",
                    created="2026-12-08T01:10:00Z",
                    **{"omnigent.ai:group": {"id": "g1"}},
                ),
                _task(
                    "k-2",
                    created="2026-12-08T01:20:00Z",
                    **{"omnigent.ai:group": {"id": "g1"}},
                ),
            )
        ),
        headers={"Content-Type": "application/jscalendar+json"},
    )
    assert store.read_scope_counts(owner, project="src:src-cnt") == {("src:src-cnt", "g1"): 2}
    c0 = (
        await api_client.get(
            "/v1/me/tasks/counts",
            params={
                "project": "src:src-cnt",
                "from": "2026-12-08T00:00:00Z",
                "to": "2026-12-09T00:00:00Z",
            },
        )
    ).json()
    assert (c0["opened"], c0["closed"]) == (2, 0)

    # Close k-1 -> open_n drops to 1, closed rises to 1, opened stays 2.
    close_resp = await api_client.put(
        "/v1/me/tasks/sources/src-cnt",
        content=json.dumps(
            _task(
                "k-1",
                updated="2026-12-08T07:00:00Z",
                created="2026-12-08T01:10:00Z",
                progress="completed",
                progressUpdated="2026-12-08T07:00:00Z",
                **{"omnigent.ai:group": {"id": "g1"}},
            )
        ),
        headers={"Content-Type": "application/jscalendar+json"},
    )
    assert close_resp.status_code == 200
    assert close_resp.json()["applied"] == 1
    assert store.read_scope_counts(owner, project="src:src-cnt") == {("src:src-cnt", "g1"): 1}
    c1 = (
        await api_client.get(
            "/v1/me/tasks/counts",
            params={
                "project": "src:src-cnt",
                "from": "2026-12-08T00:00:00Z",
                "to": "2026-12-09T00:00:00Z",
            },
        )
    ).json()
    assert (c1["opened"], c1["closed"]) == (2, 1)

    # Reopen k-1 and move to series g2 -> g1=1, g2=1, closed drops back to 0.
    reopen_resp = await api_client.put(
        "/v1/me/tasks/sources/src-cnt",
        content=json.dumps(
            _task(
                "k-1",
                updated="2026-12-08T08:00:00Z",
                created="2026-12-08T01:10:00Z",
                progress="in-process",
                **{"omnigent.ai:group": {"id": "g2"}},
            )
        ),
        headers={"Content-Type": "application/jscalendar+json"},
    )
    assert reopen_resp.status_code == 200
    assert reopen_resp.json()["applied"] == 1
    assert store.read_scope_counts(owner, project="src:src-cnt") == {
        ("src:src-cnt", "g1"): 1,
        ("src:src-cnt", "g2"): 1,
    }
    c2 = (
        await api_client.get(
            "/v1/me/tasks/counts",
            params={
                "project": "src:src-cnt",
                "from": "2026-12-08T00:00:00Z",
                "to": "2026-12-09T00:00:00Z",
            },
        )
    ).json()
    assert (c2["opened"], c2["closed"]) == (2, 0)

    # Mark k-2 gone via complete=all -> g1 row deleted, opened drops to 1.
    gone_resp = await api_client.put(
        "/v1/me/tasks/sources/src-cnt",
        content=json.dumps(
            _group(
                _task(
                    "k-1",
                    updated="2026-12-08T09:00:00Z",
                    created="2026-12-08T01:10:00Z",
                    progress="in-process",
                    **{"omnigent.ai:group": {"id": "g2"}},
                ),
                updated="2026-12-08T09:00:00Z",
                **{"omnigent.ai:complete": "all"},
            )
        ),
        headers={"Content-Type": "application/jscalendar+json"},
    )
    assert gone_resp.status_code == 200
    assert gone_resp.json()["gone"] == 1
    assert store.read_scope_counts(owner, project="src:src-cnt") == {("src:src-cnt", "g2"): 1}
    c3 = (
        await api_client.get(
            "/v1/me/tasks/counts",
            params={
                "project": "src:src-cnt",
                "from": "2026-12-08T00:00:00Z",
                "to": "2026-12-09T00:00:00Z",
            },
        )
    ).json()
    assert (c3["opened"], c3["closed"]) == (1, 0)

    # Shadow=true removes source from counters; shadow=false restores it.
    await api_client.put(
        "/v1/me/tasks/sources/src-cnt",
        content=json.dumps(
            _group(
                updated="2026-12-08T09:10:00Z",
                **{"omnigent.ai:shadow": True},
            )
        ),
        headers={"Content-Type": "application/jscalendar+json"},
    )
    assert store.read_scope_counts(owner, project="src:src-cnt") == {}
    assert store.read_counts(owner, project="src:src-cnt")["opened"] == 0

    await api_client.put(
        "/v1/me/tasks/sources/src-cnt",
        content=json.dumps(
            _group(
                updated="2026-12-08T09:20:00Z",
                **{"omnigent.ai:shadow": False},
            )
        ),
        headers={"Content-Type": "application/jscalendar+json"},
    )
    assert store.read_scope_counts(owner, project="src:src-cnt") == {("src:src-cnt", "g2"): 1}
    assert store.read_counts(owner, project="src:src-cnt")["opened"] == 1

    # Delete source clears all counters.
    del_resp = await api_client.delete("/v1/me/tasks/sources/src-cnt")
    assert del_resp.status_code == 204
    assert store.read_scope_counts(owner, project="src:src-cnt") == {}
    assert store.read_counts(owner, project="src:src-cnt")["opened"] == 0


async def test_snapshot_begin_project_hint_and_append_removals_update_counters(
    api_client: httpx.AsyncClient,
    store: TaskBoardStore,
    project_store: SqlAlchemyProjectStore,
) -> None:
    owner = "owner@example.test"
    proj = project_store.create("eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee", "Snap Project", owner)
    base_display = {
        "version": 1,
        "asOf": "2026-12-08T10:00:00Z",
        "timeZone": "UTC",
    }
    snap_header = {
        "id": "snap-1",
        "baseId": None,
        "operation": "begin",
        "chunkCount": 1,
        "expectedTaskCount": 2,
        "contentHash": "0" * 64,
        "coverageFrom": "2026-12-01",
        "coverageTo": "2026-12-09",
    }
    begin_resp = await api_client.put(
        "/v1/me/tasks/sources/snap-src",
        content=json.dumps(
            _group(
                updated="2026-12-08T10:00:00Z",
                **{
                    "omnigent.ai:project": "Snap Project",
                    "omnigent.ai:sourceDisplay": {**base_display, "snapshot": snap_header},
                },
            )
        ),
        headers={"Content-Type": "application/jscalendar+json"},
    )
    assert begin_resp.status_code == 200
    sources_by_id = {
        s["id"]: s for s in (await api_client.get("/v1/me/tasks/sources")).json()["sources"]
    }
    assert sources_by_id["snap-src"]["project_id"] == proj.id
    assert sources_by_id["snap-src"]["project_key"] == proj.id

    # Append two open tasks under Snap Project; counters reflect both.
    append_resp = await api_client.put(
        "/v1/me/tasks/sources/snap-src",
        content=json.dumps(
            _group(
                _task(
                    "s-1",
                    updated="2026-12-08T10:00:00Z",
                    created="2026-12-08T01:00:00Z",
                    due="2026-12-09T10:00:00",
                    **{"omnigent.ai:group": {"id": "ser-1"}},
                ),
                _task(
                    "s-2",
                    updated="2026-12-08T10:00:00Z",
                    created="2026-12-08T01:00:00Z",
                    due="2026-12-09T10:00:00",
                    **{"omnigent.ai:group": {"id": "ser-1"}},
                ),
                updated="2026-12-08T10:00:00Z",
                **{
                    "omnigent.ai:sourceDisplay": {
                        **base_display,
                        "snapshot": {
                            **snap_header,
                            "operation": "append",
                            "chunkIndex": 0,
                            "sourceGeneration": sources_by_id["snap-src"]["snapshot"][
                                "sourceGeneration"
                            ],
                        },
                    }
                },
            )
        ),
        headers={"Content-Type": "application/jscalendar+json"},
    )
    assert append_resp.status_code == 200
    assert store.read_scope_counts(owner, project=proj.id) == {(proj.id, "ser-1"): 2}
    assert store.read_counts(owner, project=proj.id)["opened"] == 2

    # Begin a replacement snapshot and remove s-2 via removedUids; counters and planned_key drop.
    snap2_header = {
        "id": "snap-2",
        "baseId": None,
        "operation": "begin",
        "abandons": "snap-1",
        "chunkCount": 1,
        "expectedTaskCount": 1,
        "contentHash": "1" * 64,
        "coverageFrom": "2026-12-01",
        "coverageTo": "2026-12-09",
        "sourceGeneration": sources_by_id["snap-src"]["snapshot"]["sourceGeneration"],
    }
    begin2 = await api_client.put(
        "/v1/me/tasks/sources/snap-src",
        content=json.dumps(
            _group(
                updated="2026-12-08T11:00:00Z",
                **{
                    "omnigent.ai:sourceDisplay": {
                        "version": 1,
                        "asOf": "2026-12-08T11:00:00Z",
                        "timeZone": "UTC",
                        "snapshot": snap2_header,
                    }
                },
            )
        ),
        headers={"Content-Type": "application/jscalendar+json"},
    )
    assert begin2.status_code == 200
    append2 = await api_client.put(
        "/v1/me/tasks/sources/snap-src",
        content=json.dumps(
            _group(
                updated="2026-12-08T11:00:00Z",
                **{
                    "omnigent.ai:sourceDisplay": {
                        "version": 1,
                        "asOf": "2026-12-08T11:00:00Z",
                        "timeZone": "UTC",
                        "snapshot": {
                            **snap2_header,
                            "operation": "append",
                            "chunkIndex": 0,
                            "removedUids": ["s-2"],
                        },
                    }
                },
            )
        ),
        headers={"Content-Type": "application/jscalendar+json"},
    )
    assert append2.status_code == 200
    assert store.read_scope_counts(owner, project=proj.id) == {(proj.id, "ser-1"): 1}
    assert store.read_counts(owner, project=proj.id)["opened"] == 1


def test_cost_per_trigger_and_pg_explain(db_uri: str, store: TaskBoardStore) -> None:
    """Writes and index-range reads stay O(delta / page) with >= 2,000 unrelated rows."""
    owner = "cost-owner@example.test"
    engine = get_or_create_engine(db_uri)

    # Seed 2,100 unrelated items across 3 noise sources + 1 target source with 25 items.
    base_dt = datetime(2026, 11, 1, 0, 0, 0, tzinfo=UTC)
    noise_tasks = []
    for i in range(2100):
        dt = base_dt + timedelta(minutes=i * 15)
        closed = i % 2 == 0
        item: dict[str, Any] = {
            "@type": "Task",
            "uid": f"noise-{i:04d}",
            "updated": utc_text(dt.timestamp()),
            "created": utc_text(dt.timestamp()),
            "title": f"Noise {i}",
            "progress": "completed" if closed else "needs-action",
            "omnigent.ai:group": {"id": f"grp-{i % 500}"},
            "omnigent.ai:key": f"N-{i}",
        }
        if closed:
            item["progressUpdated"] = utc_text((dt + timedelta(hours=1)).timestamp())
        elif i % 25 == 1:
            item["due"] = (dt + timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%S")
        noise_tasks.append(item)

    store.write(owner, "noise-src", _parse(_group(*noise_tasks)), NOW)

    target_tasks = []
    target_base = datetime(2026, 12, 8, 0, 0, 0, tzinfo=UTC)
    for i in range(25):
        dt = target_base + timedelta(minutes=i * 10)
        closed = i < 20
        item = {
            "@type": "Task",
            "uid": f"tgt-{i:02d}",
            "updated": utc_text(dt.timestamp()),
            "created": utc_text(dt.timestamp()),
            "title": f"Target {i}",
            "progress": "completed" if closed else "needs-action",
            "omnigent.ai:group": {"id": "main"},
            "omnigent.ai:key": f"T-{i}",
        }
        if closed:
            item["progressUpdated"] = utc_text((dt + timedelta(minutes=5)).timestamp())
        else:
            item["due"] = (target_base + timedelta(hours=2 + i)).strftime("%Y-%m-%dT%H:%M:%S")
        target_tasks.append(item)
    store.write(owner, "target-src", _parse(_group(*target_tasks)), NOW)

    # Measure statement counts with before_cursor_execute.
    statements: list[str] = []

    def _record(_conn, _cursor, statement, _params, _context, _executemany):
        upper = statement.lstrip().upper()
        if upper.startswith(("SELECT", "INSERT", "UPDATE", "DELETE")):
            statements.append(statement)

    event.listen(engine, "before_cursor_execute", _record)
    try:
        # 1. Single-item delta write (open -> closed) on noise-src (2,100 rows):
        #    must NOT scan all 2,100 rows of noise-src.
        statements.clear()
        store.write(
            owner,
            "noise-src",
            _parse(
                _task(
                    "noise-0001",
                    updated="2026-12-08T10:00:00Z",
                    created=utc_text((base_dt + timedelta(minutes=15)).timestamp()),
                    progress="completed",
                    progressUpdated="2026-12-08T10:00:00Z",
                    **{"omnigent.ai:group": {"id": "grp-1"}},
                )
            ),
            NOW + timedelta(hours=3),
        )
        delta_write_stmts = len(statements)
        assert delta_write_stmts <= 15, f"unexpectedly high statement count: {delta_write_stmts}"

        # 2. order=closed page of 5 on target project.
        statements.clear()
        entries, cursor = store.list_items(
            owner,
            ItemQuery(project="src:target-src", order="closed", limit=5),
        )
        assert len(entries) == 5
        assert cursor is not None
        assert len(statements) <= 8

        # 3. Sargable closed window read.
        statements.clear()
        window_entries, _ = store.list_items(
            owner,
            ItemQuery(
                project="src:target-src",
                closed_after="2026-12-08T01:00:00Z",
                closed_before="2026-12-08T02:00:00Z",
            ),
        )
        assert len(window_entries) > 0
        assert len(statements) <= 8

        # 4. planned_before read.
        statements.clear()
        planned_entries, _ = store.list_items(
            owner,
            ItemQuery(planned_before="2026-12-08T06:00:00Z"),
        )
        assert len(planned_entries) > 0
        assert len(statements) <= 8

        # 5. read_counts over 7 days reads only task_board_close_hours (1 query).
        statements.clear()
        counts = store.read_counts(
            owner,
            project="src:target-src",
            after="2026-12-07T00:00:00Z",
            before="2026-12-10T00:00:00Z",
        )
        assert counts["closed"] == 20
        assert counts["opened"] == 25
        assert len(statements) == 1

        # 6. read_scope_counts reads only task_board_scope_counts (1 query).
        statements.clear()
        scopes = store.read_scope_counts(owner, project="src:target-src")
        assert scopes == {("src:target-src", "main"): 5}
        assert len(statements) == 1
    finally:
        event.remove(engine, "before_cursor_execute", _record)

    # PostgreSQL EXPLAIN verification: index scan on every S3 query path, zero Seq Scan.
    if engine.dialect.name == "postgresql":
        t_start = target_base.timestamp()
        t_end = (target_base + timedelta(hours=2)).timestamp()
        h_start = int(target_base.timestamp())
        h_end = int((target_base + timedelta(days=7)).timestamp())
        with engine.begin() as conn:
            conn.exec_driver_sql("ANALYZE task_board_items")
            conn.exec_driver_sql("ANALYZE task_board_close_hours")
            conn.exec_driver_sql("ANALYZE task_board_scope_counts")
            conn.exec_driver_sql("SET LOCAL random_page_cost = 1.1")
            plan_queries = [
                (
                    "project_order_closed",
                    "EXPLAIN (FORMAT JSON) SELECT uid, closed_key FROM task_board_items "
                    "WHERE workspace_id = 0 AND owner_id = %s AND project_key = %s "
                    "AND closed_key IS NOT NULL "
                    "ORDER BY closed_key DESC, uid DESC, source_id DESC LIMIT 10",
                    (owner, "src:target-src"),
                ),
                (
                    "sargable_closed_window",
                    "EXPLAIN (FORMAT JSON) SELECT uid FROM task_board_items "
                    "WHERE workspace_id = 0 AND owner_id = %s AND project_key = %s "
                    "AND closed_key >= %s AND closed_key <= %s",
                    (owner, "src:target-src", t_start, t_end),
                ),
                (
                    "planned_before",
                    "EXPLAIN (FORMAT JSON) SELECT uid FROM task_board_items "
                    "WHERE workspace_id = 0 AND owner_id = %s "
                    "AND planned_key IS NOT NULL AND planned_key <= %s",
                    (owner, (target_base + timedelta(hours=6)).timestamp()),
                ),
                (
                    "close_hours_range",
                    "EXPLAIN (FORMAT JSON) SELECT hour_utc, closed_n, opened_n "
                    "FROM task_board_close_hours "
                    "WHERE workspace_id = 0 AND owner_id = %s AND project_key = %s "
                    "AND hour_utc >= %s AND hour_utc < %s",
                    (owner, "src:target-src", h_start, h_end),
                ),
                (
                    "scope_counts_project",
                    "EXPLAIN (FORMAT JSON) SELECT group_id, open_n FROM task_board_scope_counts "
                    "WHERE workspace_id = 0 AND owner_id = %s AND project_key = %s",
                    (owner, "src:target-src"),
                ),
            ]
            for label, sql, params in plan_queries:
                raw_plan = conn.exec_driver_sql(sql, params).scalar_one()
                nodes: list[str] = []
                _collect_plan_nodes(raw_plan[0]["Plan"], nodes)
                assert "Seq Scan" not in nodes, f"{label} used Seq Scan: {nodes}"
                assert any("Index" in n for n in nodes), f"{label} did not use an index: {nodes}"


def test_models_export_new_tables() -> None:
    """ORM exposes both new counter tables and new columns cleanly."""
    assert SqlTaskBoardCloseHour.__tablename__ == "task_board_close_hours"
    assert SqlTaskBoardScopeCount.__tablename__ == "task_board_scope_counts"
    assert hasattr(SqlTaskBoardSource, "project_id")
    assert hasattr(SqlTaskBoardItem, "project_key")
    assert hasattr(SqlTaskBoardItem, "closed_key")
    assert hasattr(SqlTaskBoardItem, "planned_key")
    assert hasattr(SqlTaskBoardItem, "key_text")
    assert ReportError is not None
    assert sa is not None
