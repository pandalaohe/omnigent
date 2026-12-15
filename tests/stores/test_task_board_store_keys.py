"""Store, API, counter, and query-plan tests for task board S3 store keys."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from sqlalchemy import event

from omnigent.db.db_models import (
    SqlTaskBoardCloseHour,
    SqlTaskBoardItem,
    SqlTaskBoardScopeCount,
    SqlTaskBoardSource,
)
from omnigent.db.utils import get_or_create_engine
from omnigent.errors import OmnigentError
from omnigent.server.auth import UnifiedAuthProvider
from omnigent.server.routes.task_board import create_task_board_router
from omnigent.server.task_board.models import (
    ReportError,
    TaskBoardLimits,
    parse_report,
    planned_timestamp,
    utc_text,
)
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from omnigent.stores.task_board_snapshots import digest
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

    @app.exception_handler(OmnigentError)
    async def _handle_omnigent_error(_request, exc: OmnigentError):
        return JSONResponse({"detail": str(exc)}, status_code=exc.http_status)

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
    """Staging snapshots stay invisible to counters until publish, replacement, or abandon."""
    owner = "owner@example.test"
    proj = project_store.create("eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee", "Snap Project", owner)

    def _build_snap(
        snap_id: str,
        *,
        base_id: str | None,
        updated: str,
        sequence: int,
        tasks_all: list[dict[str, Any]],
        removed: list[str] | None = None,
        extra_group: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        meta: dict[str, Any] = {
            "@type": "Group",
            "uid": "feed-1",
            "updated": updated,
            "sequence": sequence,
            "omnigent.ai:sourceDisplay": {"version": 1, "asOf": updated, "timeZone": "UTC"},
            **(extra_group or {}),
        }
        doc = {
            "group": meta,
            "tasks": sorted(tasks_all, key=lambda item: item["uid"]),
            "removedUids": sorted(removed or []),
        }
        header: dict[str, Any] = {
            "id": snap_id,
            "baseId": base_id,
            "chunkCount": 1,
            "expectedTaskCount": len(tasks_all) - len(removed or []),
            "contentHash": digest(doc),
            "coverageFrom": "2026-12-01",
            "coverageTo": "2026-12-09",
        }
        return meta, header

    def _op_body(
        meta: dict[str, Any],
        header: dict[str, Any],
        op_name: str,
        entries: list[dict[str, Any]],
        **kw,
    ) -> dict[str, Any]:
        body = json.loads(json.dumps(meta))
        body["entries"] = entries
        body["omnigent.ai:sourceDisplay"]["snapshot"] = {**header, "operation": op_name, **kw}
        return body

    t1 = _task(
        "s-1",
        updated="2026-12-08T10:00:00Z",
        created="2026-12-08T01:00:00Z",
        due="2026-12-09T10:00:00",
        **{"omnigent.ai:group": {"id": "ser-1"}},
    )
    t2 = _task(
        "s-2",
        updated="2026-12-08T10:00:00Z",
        created="2026-12-08T01:00:00Z",
        due="2026-12-09T10:00:00",
        **{"omnigent.ai:group": {"id": "ser-1"}},
    )
    meta1, hdr1 = _build_snap(
        "snap-1",
        base_id=None,
        updated="2026-12-08T10:00:00Z",
        sequence=1,
        tasks_all=[t1, t2],
        extra_group={"omnigent.ai:project": "Snap Project"},
    )
    begin_resp = await api_client.put(
        "/v1/me/tasks/sources/snap-src",
        content=json.dumps(_op_body(meta1, hdr1, "begin", [])),
        headers={"Content-Type": "application/jscalendar+json"},
    )
    assert begin_resp.status_code == 200
    gen = begin_resp.json()["snapshot"]["sourceGeneration"]
    hdr1["sourceGeneration"] = gen

    sources_by_id = {
        s["id"]: s for s in (await api_client.get("/v1/me/tasks/sources")).json()["sources"]
    }
    assert sources_by_id["snap-src"]["project_id"] == proj.id
    assert sources_by_id["snap-src"]["project_key"] == proj.id

    # Append during staging MUST NOT leak counts before publish.
    append_resp = await api_client.put(
        "/v1/me/tasks/sources/snap-src",
        content=json.dumps(_op_body(meta1, hdr1, "append", [t1, t2], chunkIndex=0)),
        headers={"Content-Type": "application/jscalendar+json"},
    )
    assert append_resp.status_code == 200
    assert store.read_scope_counts(owner, project=proj.id) == {}
    assert store.read_counts(owner, project=proj.id)["opened"] == 0

    # Publish exposes both items to counters.
    pub_resp = await api_client.put(
        "/v1/me/tasks/sources/snap-src",
        content=json.dumps(_op_body(meta1, hdr1, "publish", [])),
        headers={"Content-Type": "application/jscalendar+json"},
    )
    assert pub_resp.status_code == 200
    assert store.read_scope_counts(owner, project=proj.id) == {(proj.id, "ser-1"): 2}
    assert store.read_counts(owner, project=proj.id)["opened"] == 2

    # Begin replacement removing s-2 -> staging hides old counts until publish.
    meta2, hdr2 = _build_snap(
        "snap-2",
        base_id="snap-1",
        updated="2026-12-08T11:00:00Z",
        sequence=2,
        tasks_all=[t1, t2],
        removed=["s-2"],
    )
    hdr2["sourceGeneration"] = gen
    begin2 = await api_client.put(
        "/v1/me/tasks/sources/snap-src",
        content=json.dumps(_op_body(meta2, hdr2, "begin", [])),
        headers={"Content-Type": "application/jscalendar+json"},
    )
    assert begin2.status_code == 200
    assert store.read_scope_counts(owner, project=proj.id) == {}
    assert store.read_counts(owner, project=proj.id)["opened"] == 0

    append2 = await api_client.put(
        "/v1/me/tasks/sources/snap-src",
        content=json.dumps(_op_body(meta2, hdr2, "append", [], chunkIndex=0, removedUids=["s-2"])),
        headers={"Content-Type": "application/jscalendar+json"},
    )
    assert append2.status_code == 200
    assert store.read_scope_counts(owner, project=proj.id) == {}

    pub2 = await api_client.put(
        "/v1/me/tasks/sources/snap-src",
        content=json.dumps(_op_body(meta2, hdr2, "publish", [])),
        headers={"Content-Type": "application/jscalendar+json"},
    )
    assert pub2.status_code == 200
    assert store.read_scope_counts(owner, project=proj.id) == {(proj.id, "ser-1"): 1}
    assert store.read_counts(owner, project=proj.id)["opened"] == 1

    # Abandoned staging snapshot never leaks counts.
    t3 = _task("s-3", updated="2026-12-08T12:00:00Z", created="2026-12-08T01:00:00Z")
    meta3, hdr3 = _build_snap(
        "snap-3",
        base_id="snap-2",
        updated="2026-12-08T12:00:00Z",
        sequence=3,
        tasks_all=[t1, t2, t3],
        removed=["s-2"],
    )
    hdr3["sourceGeneration"] = gen
    assert (
        await api_client.put(
            "/v1/me/tasks/sources/snap-src",
            content=json.dumps(_op_body(meta3, hdr3, "begin", [])),
            headers={"Content-Type": "application/jscalendar+json"},
        )
    ).status_code == 200
    assert (
        await api_client.put(
            "/v1/me/tasks/sources/snap-src",
            content=json.dumps(_op_body(meta3, hdr3, "append", [t3], chunkIndex=0)),
            headers={"Content-Type": "application/jscalendar+json"},
        )
    ).status_code == 200
    assert store.read_scope_counts(owner, project=proj.id) == {}
    assert store.read_counts(owner, project=proj.id)["opened"] == 0


async def test_legacy_native_patch_consistent_and_normalized_scope_counts(
    api_client: httpx.AsyncClient,
    store: TaskBoardStore,
    project_store: SqlAlchemyProjectStore,
) -> None:
    """Legacy group-only native create/PATCH normalizes group_id='' and moves project cleanly."""
    owner = "owner@example.test"
    proj_a = project_store.create("10101010101010101010101010101010", "Proj Alpha", owner)
    proj_b = project_store.create("20202020202020202020202020202020", "Proj Beta", owner)

    created = (
        await api_client.post(
            "/v1/me/tasks/native",
            json={"title": "Legacy task", "group": {"id": proj_a.id}},
        )
    ).json()
    uid = created["uid"]
    assert created["omnigent.ai:project"] == proj_a.id
    # Wire response projects omnigent.ai:group for legacy web readers.
    assert created["omnigent.ai:group"] == {"id": proj_a.id, "name": "Proj Alpha"}
    # Persisted scope_counts normalizes series group_id to "".
    assert store.read_scope_counts(owner, project=proj_a.id) == {(proj_a.id, ""): 1}
    assert store.get_native_scope(owner, uid) == (proj_a.id, "")

    # Legacy group-only PATCH moves project_key identically whether migrated or newly created.
    patched = (
        await api_client.patch(
            "/v1/me/tasks/native",
            params={"uid": uid},
            json={"group": {"id": proj_b.id}},
        )
    ).json()
    assert patched["omnigent.ai:project"] == proj_b.id
    assert patched["omnigent.ai:group"] == {"id": proj_b.id, "name": "Proj Beta"}
    assert store.read_scope_counts(owner, project=proj_a.id) == {}
    assert store.read_scope_counts(owner, project=proj_b.id) == {(proj_b.id, ""): 1}

    # Legacy ?group=<project_id> filter (used by sys_task) still finds native items.
    listed = (await api_client.get("/v1/me/tasks", params={"group": proj_b.id})).json()
    assert [entry["uid"] for entry in listed["entries"]] == [uid]

    # Legacy group-only PATCH with an unowned/unknown project UUID fails 404 (not series).
    other_proj = project_store.create(
        "90909090909090909090909090909090", "Other User Proj", "other@example.test"
    )
    unowned_resp = await api_client.patch(
        "/v1/me/tasks/native",
        params={"uid": uid},
        json={"group": {"id": other_proj.id}},
    )
    assert unowned_resp.status_code == 404

    # Series-only native item (project=None, group=series) keeps project_key="" on title PATCH.
    series_only = (
        await api_client.post(
            "/v1/me/tasks/native",
            json={"title": "Series only", "project": None, "group": {"id": "s-only"}},
        )
    ).json()
    s_uid = series_only["uid"]
    assert store.get_native_scope(owner, s_uid) == ("", "s-only")
    title_edit = await api_client.patch(
        "/v1/me/tasks/native",
        params={"uid": s_uid},
        json={"title": "Series only renamed"},
    )
    assert title_edit.status_code == 200
    assert store.get_native_scope(owner, s_uid) == ("", "s-only")


async def test_terminal_change_updates_closed_key_and_extreme_date_rejected(
    api_client: httpx.AsyncClient,
    store: TaskBoardStore,
) -> None:
    """Terminal-to-terminal native close updates closed_key; UTC overflow dates return 422."""
    created = (await api_client.post("/v1/me/tasks/native", json={"title": "Close twice"})).json()
    uid = created["uid"]
    closed_done = (
        await api_client.post(
            "/v1/me/tasks/native/close",
            params={"uid": uid},
            json={"disposition": "done"},
        )
    ).json()
    first_closed_at = closed_done["progressUpdated"]

    closed_cancel = (
        await api_client.post(
            "/v1/me/tasks/native/close",
            params={"uid": uid},
            json={"disposition": "cancelled"},
        )
    ).json()
    second_closed_at = closed_cancel["progressUpdated"]
    assert second_closed_at > first_closed_at

    # Sargable closed_after between first and second progressUpdated MUST find the updated item.
    after_first = (
        await api_client.get(
            "/v1/me/tasks",
            params={"source": "native", "closed_after": second_closed_at},
        )
    ).json()
    assert [entry["uid"] for entry in after_first["entries"]] == [uid]

    # Out-of-range LocalDateTime + timeZone is rejected cleanly (no OverflowError).
    overflow_resp = await api_client.put(
        "/v1/me/tasks/sources/src-overflow",
        content=json.dumps(
            _task(
                "ov-1",
                start="0001-01-01T00:00:00",
                timeZone="Asia/Shanghai",
            )
        ),
        headers={"Content-Type": "application/jscalendar+json"},
    )
    assert overflow_resp.status_code == 422
    assert planned_timestamp({"start": "0001-01-01T00:00:00", "timeZone": "Asia/Shanghai"}) is None

    # Unrelated title-only PATCH on a pre-S3 native row holding an overflow date still succeeds.
    legacy_ov = (
        await api_client.post("/v1/me/tasks/native", json={"title": "Legacy overflow date"})
    ).json()
    ov_uid = legacy_ov["uid"]
    with store._writes("seed_legacy_overflow") as session:
        row = session.scalar(
            sa.select(SqlTaskBoardItem).where(
                SqlTaskBoardItem.owner_id == "owner@example.test",
                SqlTaskBoardItem.source_id == "native",
                SqlTaskBoardItem.uid == ov_uid,
            )
        )
        assert row is not None
        row.body = {**row.body, "start": "0001-01-01T00:00:00", "timeZone": "Asia/Shanghai"}
    title_only = await api_client.patch(
        "/v1/me/tasks/native",
        params={"uid": ov_uid},
        json={"title": "Still editable"},
    )
    assert title_only.status_code == 200
    assert title_only.json()["title"] == "Still editable"
    bad_date_edit = await api_client.patch(
        "/v1/me/tasks/native",
        params={"uid": ov_uid},
        json={"due": "0001-01-01T00:00:00"},
    )
    assert bad_date_edit.status_code == 422


async def test_patch_source_auth_origin_and_validation_guards(
    store: TaskBoardStore,
    project_store: SqlAlchemyProjectStore,
) -> None:
    """PATCH /sources/{id} rejects empty body, unauthenticated, untrusted origin, wrong owner."""
    auth = UnifiedAuthProvider(source="header", local_single_user=False)
    app = FastAPI()

    @app.exception_handler(OmnigentError)
    async def _handle_omnigent_error(_request, exc: OmnigentError):
        return JSONResponse({"detail": str(exc)}, status_code=exc.http_status)

    app.state.project_store = project_store
    app.include_router(create_task_board_router(store, auth_provider=auth), prefix="/v1")
    proj = project_store.create("30303030303030303030303030303030", "Guard Proj", "a@example.test")

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://test"
    ) as client:
        put_resp = await client.put(
            "/v1/me/tasks/sources/guard-src",
            content=json.dumps(_task("g-1")),
            headers={
                "Content-Type": "application/jscalendar+json",
                "X-Forwarded-Email": "a@example.test",
            },
        )
        assert put_resp.status_code == 200

        # Empty body {} must not silently clear project_id.
        empty_resp = await client.patch(
            "/v1/me/tasks/sources/guard-src",
            json={},
            headers={"X-Forwarded-Email": "a@example.test"},
        )
        assert empty_resp.status_code == 422

        # Unauthenticated request is rejected.
        unauth_resp = await client.patch(
            "/v1/me/tasks/sources/guard-src",
            json={"project_id": proj.id},
        )
        assert unauth_resp.status_code == 401

        # Cross-site untrusted Origin is rejected.
        bad_origin = await client.patch(
            "/v1/me/tasks/sources/guard-src",
            json={"project_id": proj.id},
            headers={
                "X-Forwarded-Email": "a@example.test",
                "Origin": "https://evil.example",
            },
        )
        assert bad_origin.status_code == 403

        # Another owner cannot see or reassign a@example.test's source.
        other_proj = project_store.create(
            "40404040404040404040404040404040", "Other Proj", "b@example.test"
        )
        other_owner = await client.patch(
            "/v1/me/tasks/sources/guard-src",
            json={"project_id": other_proj.id},
            headers={"X-Forwarded-Email": "b@example.test"},
        )
        assert other_owner.status_code == 404


def _collect_scan_work(node: dict[str, Any], out: list[tuple[str, int]]) -> None:
    node_type = node.get("Node Type")
    if isinstance(node_type, str) and "Scan" in node_type:
        scanned = int(node.get("Actual Rows", 0)) + int(node.get("Rows Removed by Filter", 0))
        out.append((node_type, scanned))
    for child in node.get("Plans", []):
        if isinstance(child, dict):
            _collect_scan_work(child, out)


def test_cost_per_trigger_and_pg_explain(db_uri: str, store: TaskBoardStore) -> None:
    """Writes and index-range reads stay flat from 200 -> 2,200 rows; PG EXPLAIN uses indexes."""
    owner = "cost-owner@example.test"
    engine = get_or_create_engine(db_uri)
    base_dt = datetime(2026, 11, 1, 0, 0, 0, tzinfo=UTC)
    target_base = datetime(2026, 12, 8, 0, 0, 0, tzinfo=UTC)
    tie_closed_stamp = "2026-12-08T01:30:00Z"

    def _make_noise(start_idx: int, count: int) -> list[dict[str, Any]]:
        batch = []
        for i in range(start_idx, start_idx + count):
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
            batch.append(item)
        return batch

    # Seed target source (including 15 items tied at exact closed_key) + 200 initial noise rows.
    target_tasks: list[dict[str, Any]] = []
    for i in range(25):
        dt = target_base + timedelta(minutes=i * 10)
        closed = i < 20
        item: dict[str, Any] = {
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
            item["progressUpdated"] = (
                tie_closed_stamp if i < 15 else utc_text((dt + timedelta(minutes=5)).timestamp())
            )
        else:
            item["due"] = (target_base + timedelta(hours=2 + i)).strftime("%Y-%m-%dT%H:%M:%S")
        target_tasks.append(item)
    store.write(owner, "target-src", _parse(_group(*target_tasks)), NOW)
    store.write(owner, "noise-src", _parse(_group(*_make_noise(0, 200))), NOW)

    def _run_snapshot_append(
        src_id: str,
        snap_id: str,
        base_id: str | None,
        seq: int,
        gen: str | None,
        all_tasks: list[dict[str, Any]],
        delta_tasks: list[dict[str, Any]],
        when_stamp: str,
        *,
        measure: bool,
    ) -> str:
        meta: dict[str, Any] = {
            "@type": "Group",
            "uid": "snap-cost",
            "updated": when_stamp,
            "sequence": seq,
            "omnigent.ai:sourceDisplay": {"version": 1, "asOf": when_stamp, "timeZone": "UTC"},
        }
        hdr: dict[str, Any] = {
            "id": snap_id,
            "baseId": base_id,
            "chunkCount": 1,
            "expectedTaskCount": len(all_tasks),
            "contentHash": digest(
                {
                    "group": meta,
                    "tasks": sorted(all_tasks, key=lambda t: t["uid"]),
                    "removedUids": [],
                }
            ),
            "coverageFrom": "2026-11-01",
            "coverageTo": "2026-12-09",
        }
        if gen is not None:
            hdr["sourceGeneration"] = gen

        def _op(name: str, entries: list[dict[str, Any]], **kw: Any) -> Any:
            body = json.loads(json.dumps(meta))
            body["entries"] = entries
            body["omnigent.ai:sourceDisplay"]["snapshot"] = {**hdr, "operation": name, **kw}
            return _parse(body)

        r_begin = store.write(owner, src_id, _op("begin", []), NOW)
        out_gen = r_begin.snapshot["sourceGeneration"]
        hdr["sourceGeneration"] = out_gen
        if measure:
            captured.clear()
        store.write(owner, src_id, _op("append", delta_tasks, chunkIndex=0), NOW)
        append_stmts = len(captured) if measure else 0
        store.write(owner, src_id, _op("publish", []), NOW)
        if measure:
            captured[:] = [("__append_count__", append_stmts)]
        return out_gen

    snap_initial = _make_noise(5000, 200)
    snap_gen = _run_snapshot_append(
        "snap-cost-src",
        "sc-1",
        None,
        1,
        None,
        snap_initial,
        snap_initial,
        "2026-12-08T01:00:00Z",
        measure=False,
    )

    captured: list[tuple[str, Any]] = []

    def _record(_conn, _cursor, statement, parameters, _context, _executemany):
        upper = statement.lstrip().upper()
        if upper.startswith(("SELECT", "INSERT", "UPDATE", "DELETE")):
            captured.append((statement, parameters))

    def _measure_round(update_uid: str, when: datetime) -> dict[str, int]:
        counts_out: dict[str, int] = {}
        captured.clear()
        store.write(
            owner,
            "noise-src",
            _parse(
                _task(
                    update_uid,
                    updated=utc_text(when.timestamp()),
                    created=utc_text((base_dt + timedelta(minutes=15)).timestamp()),
                    progress="completed",
                    progressUpdated=utc_text(when.timestamp()),
                    **{"omnigent.ai:group": {"id": "grp-1"}},
                )
            ),
            when,
        )
        counts_out["delta_write"] = len(captured)

        captured.clear()
        page1, cursor1 = store.list_items(
            owner, ItemQuery(project="src:target-src", order="closed", limit=5)
        )
        assert len(page1) == 5 and cursor1 is not None
        counts_out["closed_page1"] = len(captured)

        captured.clear()
        page2, cursor2 = store.list_items(
            owner, ItemQuery(project="src:target-src", order="closed", limit=5, cursor=cursor1)
        )
        assert len(page2) == 5 and cursor2 is not None
        assert not ({e["uid"] for e in page1} & {e["uid"] for e in page2})
        counts_out["closed_page2"] = len(captured)

        captured.clear()
        window_entries, _ = store.list_items(
            owner,
            ItemQuery(
                project="src:target-src",
                closed_after="2026-12-08T01:00:00Z",
                closed_before="2026-12-08T02:00:00Z",
            ),
        )
        assert len(window_entries) > 0
        counts_out["closed_window"] = len(captured)

        captured.clear()
        planned_entries, _ = store.list_items(
            owner, ItemQuery(planned_before="2026-12-08T06:00:00Z")
        )
        assert len(planned_entries) > 0
        counts_out["planned_before"] = len(captured)

        captured.clear()
        counts = store.read_counts(
            owner,
            project="src:target-src",
            after="2026-12-07T00:00:00Z",
            before="2026-12-10T00:00:00Z",
        )
        assert counts["closed"] >= 20 and counts["opened"] >= 25
        counts_out["read_counts"] = len(captured)

        captured.clear()
        scopes = store.read_scope_counts(owner, project="src:target-src")
        assert scopes == {("src:target-src", "main"): 5}
        counts_out["read_scope_counts"] = len(captured)
        return counts_out

    event.listen(engine, "before_cursor_execute", _record)
    try:
        small_counts = _measure_round("noise-0001", NOW + timedelta(hours=2))
        snap_one = _task("snap-delta-1", updated="2026-12-08T02:00:00Z")
        snap_all = [*snap_initial, snap_one]
        snap_gen = _run_snapshot_append(
            "snap-cost-src",
            "sc-2",
            "sc-1",
            2,
            snap_gen,
            snap_all,
            [snap_one],
            "2026-12-08T02:00:00Z",
            measure=True,
        )
        small_append_stmts = captured[0][1]

        # Grow noise-src 11x (200 -> 2,200), tied closed_key set (15 -> 215), and snap-cost-src.
        store.write(owner, "noise-src", _parse(_group(*_make_noise(200, 2000))), NOW)
        extra_ties = [
            {
                "@type": "Task",
                "uid": f"tie-{i:04d}",
                "updated": tie_closed_stamp,
                "created": "2026-12-08T00:10:00Z",
                "title": f"Tie {i}",
                "progress": "completed",
                "progressUpdated": tie_closed_stamp,
                "omnigent.ai:group": {"id": "main"},
            }
            for i in range(200)
        ]
        store.write(owner, "target-src", _parse(_group(*extra_ties)), NOW)
        snap_bulk = _make_noise(5200, 2000)
        snap_all = [*snap_all, *snap_bulk]
        snap_gen = _run_snapshot_append(
            "snap-cost-src",
            "sc-3",
            "sc-2",
            3,
            snap_gen,
            snap_all,
            snap_bulk,
            "2026-12-08T03:00:00Z",
            measure=False,
        )
        snap_two = _task("snap-delta-2", updated="2026-12-08T04:00:00Z")
        snap_all = [*snap_all, snap_two]
        snap_gen = _run_snapshot_append(
            "snap-cost-src",
            "sc-4",
            "sc-3",
            4,
            snap_gen,
            snap_all,
            [snap_two],
            "2026-12-08T04:00:00Z",
            measure=True,
        )
        large_append_stmts = captured[0][1]
        assert large_append_stmts == small_append_stmts, (
            f"snapshot append grew: {small_append_stmts} -> {large_append_stmts}"
        )

        large_counts = _measure_round("noise-0003", NOW + timedelta(hours=3))
        assert large_counts == small_counts, (
            f"work grew with data: {small_counts} -> {large_counts}"
        )
        # One close moves the scope, close-hour and project counter rows (read + write each),
        # reads the item's stored file rows once, clears any stale board mark on the changed
        # reported ref via PK lookup, and runs 1 batched Ask-link check + 1 organizer queue upsert.
        assert large_counts["delta_write"] <= 21
        assert large_counts["read_counts"] == 1
        assert large_counts["read_scope_counts"] == 1

        # Capture the ACTUAL store SQL + parameters at 2,200 rows for PostgreSQL EXPLAIN ANALYZE.
        if engine.dialect.name == "postgresql":
            with engine.begin() as conn:
                conn.exec_driver_sql("ANALYZE task_board_items")
                conn.exec_driver_sql("ANALYZE task_board_close_hours")
                conn.exec_driver_sql("ANALYZE task_board_scope_counts")

            pg_targets: list[tuple[str, str, Any, int]] = []

            def _capture_first(label: str, table_hint: str, fn: Any, max_rows: int) -> Any:
                captured.clear()
                res = fn()
                match = next(
                    (
                        (stmt, params)
                        for stmt, params in captured
                        if stmt.lstrip().upper().startswith("SELECT") and table_hint in stmt
                    ),
                    None,
                )
                assert match is not None, f"no SELECT on {table_hint} captured for {label}"
                pg_targets.append((label, match[0], match[1], max_rows))
                return res

            _, p1_cursor = _capture_first(
                "order_closed_page1",
                "FROM task_board_items",
                lambda: store.list_items(
                    owner, ItemQuery(project="src:target-src", order="closed", limit=5)
                ),
                20,
            )
            _, p2_cursor = _capture_first(
                "order_closed_page2",
                "FROM task_board_items",
                lambda: store.list_items(
                    owner,
                    ItemQuery(project="src:target-src", order="closed", limit=5, cursor=p1_cursor),
                ),
                20,
            )
            # Page 3 lands right inside the 215-row closed_key tie; scan node work must stay <= 20.
            _capture_first(
                "order_closed_page3_inside_tie",
                "FROM task_board_items",
                lambda: store.list_items(
                    owner,
                    ItemQuery(project="src:target-src", order="closed", limit=5, cursor=p2_cursor),
                ),
                20,
            )
            _capture_first(
                "sargable_closed_window",
                "FROM task_board_items",
                lambda: store.list_items(
                    owner,
                    ItemQuery(
                        project="src:target-src",
                        closed_after="2026-12-08T01:35:00Z",
                        closed_before="2026-12-08T03:00:00Z",
                    ),
                ),
                40,
            )
            _capture_first(
                "planned_before",
                "FROM task_board_items",
                lambda: store.list_items(owner, ItemQuery(planned_before="2026-12-08T06:00:00Z")),
                40,
            )
            _capture_first(
                "read_counts",
                "FROM task_board_close_hours",
                lambda: store.read_counts(
                    owner,
                    project="src:target-src",
                    after="2026-12-07T00:00:00Z",
                    before="2026-12-10T00:00:00Z",
                ),
                40,
            )
            _capture_first(
                "read_scope_counts",
                "FROM task_board_scope_counts",
                lambda: store.read_scope_counts(owner, project="src:target-src"),
                40,
            )
            with engine.begin() as conn:
                conn.exec_driver_sql("SET LOCAL random_page_cost = 1.1")
                for label, sql, params, max_rows in pg_targets:
                    raw_plan = conn.exec_driver_sql(
                        f"EXPLAIN (ANALYZE, FORMAT JSON) {sql}", params
                    ).scalar_one()
                    root = raw_plan[0]["Plan"]
                    nodes: list[str] = []
                    _collect_plan_nodes(root, nodes)
                    assert "Seq Scan" not in nodes, f"{label} used Seq Scan: {nodes}"
                    assert any("Index" in n for n in nodes), f"{label} lacked index: {nodes}"
                    scan_work: list[tuple[str, int]] = []
                    _collect_scan_work(root, scan_work)
                    assert scan_work, f"{label} had no scan nodes: {nodes}"
                    for scan_type, touched in scan_work:
                        assert touched <= max_rows, (
                            f"{label} {scan_type} touched {touched} rows (limit {max_rows})"
                        )
    finally:
        event.remove(engine, "before_cursor_execute", _record)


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


async def test_native_close_and_attention_with_group_only_and_non_uuid_project(
    api_client: httpx.AsyncClient,
    store: TaskBoardStore,
    project_store: SqlAlchemyProjectStore,
) -> None:
    """Grouped projectless native tasks (and non-UUID project ids) close and read cleanly."""
    owner = "owner@example.test"
    # 1. Grouped native task without a project (series-only) closes and reads attention -> 200.
    grouped = await api_client.post(
        "/v1/me/tasks/native",
        json={
            "title": "Grouped task without project",
            "project": None,
            "group": {"id": "kit-45032f", "name": "kit release"},
        },
    )
    assert grouped.status_code == 200
    grouped_uid = grouped.json()["uid"]

    closed_grouped = await api_client.post(
        "/v1/me/tasks/native/close",
        params={"uid": grouped_uid},
        json={"disposition": "done", "reason": "Finished"},
    )
    assert closed_grouped.status_code == 200
    assert closed_grouped.json()["progress"] == "completed"

    att_item = await api_client.get(
        "/v1/me/tasks/attention/item", params={"ref": f"native/{grouped_uid}"}
    )
    assert att_item.status_code == 200
    att_list = await api_client.get("/v1/me/tasks/attention")
    assert att_list.status_code == 200

    # 2. Native item holding a non-UUID omnigent.ai:project value still closes and reads cleanly.
    seeded = await api_client.post("/v1/me/tasks/native", json={"title": "Non-UUID project"})
    assert seeded.status_code == 200
    seeded_uid = seeded.json()["uid"]
    with store._writes("seed_non_uuid_project") as session:
        row = session.scalar(
            sa.select(SqlTaskBoardItem).where(
                SqlTaskBoardItem.owner_id == owner,
                SqlTaskBoardItem.source_id == "native",
                SqlTaskBoardItem.uid == seeded_uid,
            )
        )
        assert row is not None
        row.project_key = "non-uuid-project"
        row.body = {**row.body, "omnigent.ai:project": "non-uuid-project"}

    closed_non_uuid = await api_client.post(
        "/v1/me/tasks/native/close",
        params={"uid": seeded_uid},
        json={"disposition": "done"},
    )
    assert closed_non_uuid.status_code == 200
    assert closed_non_uuid.json()["progress"] == "completed"
    assert (
        await api_client.get("/v1/me/tasks/attention/item", params={"ref": f"native/{seeded_uid}"})
    ).status_code == 200
    assert (await api_client.get("/v1/me/tasks/attention")).status_code == 200

    # 3. Legacy UUID group fallback still resolves real project settings (e.g. close_gate=block).
    proj = project_store.create(
        "30303030303030303030303030303030",
        "Blocked Project",
        owner,
        config={"orchestration": {"attention": {"close_gate": "block"}}},
    )
    legacy = store.native_create(
        owner,
        f"user:{owner}",
        {"title": "Legacy UUID group", "group": {"id": proj.id, "name": proj.name}},
    )
    with store._writes("clear_legacy_project_key") as session:
        legacy_row = session.scalar(
            sa.select(SqlTaskBoardItem).where(
                SqlTaskBoardItem.owner_id == owner,
                SqlTaskBoardItem.source_id == "native",
                SqlTaskBoardItem.uid == legacy["uid"],
            )
        )
        assert legacy_row is not None
        legacy_row.project_key = ""
    added_check = await api_client.post(
        "/v1/me/tasks/attention/checklist",
        params={"ref": f"native/{legacy['uid']}"},
        json={"text": "Must verify"},
    )
    assert added_check.status_code == 200
    blocked = await api_client.post(
        "/v1/me/tasks/native/close",
        params={"uid": legacy["uid"]},
        json={"disposition": "done", "reason": "Try anyway"},
    )
    assert blocked.status_code == 409
    assert blocked.json()["code"] == "checklist_incomplete"

    # 4. Explicit non-UUID project write fails cleanly with ReportError 404 (not InvalidUuidError).
    bad_proj = await api_client.post(
        "/v1/me/tasks/native",
        json={"title": "Invalid project", "project": "not-a-uuid"},
    )
    assert bad_proj.status_code == 404
    assert bad_proj.json()["code"] == "not_found"
    assert bad_proj.json()["path"] == "project"
