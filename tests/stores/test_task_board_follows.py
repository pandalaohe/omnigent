"""Store, API, and query-cost tests for S8 task board follows and auto-unfollow."""

from __future__ import annotations

import hashlib
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
import rfc8785
import sqlalchemy as sa
from fastapi import FastAPI
from sqlalchemy import event
from sqlalchemy.orm import Session

from omnigent.db.db_models import (
    SqlTaskBoardAttentionEvent,
    SqlTaskBoardFollow,
    SqlTaskBoardScopeCount,
)
from omnigent.db.utils import get_or_create_engine
from omnigent.server.auth import UnifiedAuthProvider
from omnigent.server.routes.task_board import create_task_board_router
from omnigent.server.task_board.models import TaskBoardLimits, parse_report, utc_text
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from omnigent.stores.task_board_store import TaskBoardStore

NOW = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
OWNER = "follow-owner@example.test"
OTHER_OWNER = "follow-other@example.test"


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


def _digest(value: Any) -> str:
    return hashlib.sha256(rfc8785.dumps(value)).hexdigest()


@pytest.fixture
def store(db_uri: str) -> TaskBoardStore:
    return TaskBoardStore(db_uri)


@pytest.fixture
def project_store(db_uri: str) -> SqlAlchemyProjectStore:
    return SqlAlchemyProjectStore(db_uri)


@pytest.fixture
async def follow_client(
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


async def test_follows_crud_validation_and_owner_isolation(
    follow_client: httpx.AsyncClient,
    project_store: SqlAlchemyProjectStore,
) -> None:
    proj = project_store.create("11111111111111111111111111111111", "Alpha Proj", OWNER)

    empty = (await follow_client.get("/v1/me/tasks/follows")).json()
    assert empty == {"follows": [], "notices": []}

    put_proj = await follow_client.put(
        "/v1/me/tasks/follows",
        json={"scope_kind": "project", "scope_id": proj.id},
    )
    assert put_proj.status_code == 200
    assert put_proj.json()["scope_kind"] == "project"
    assert put_proj.json()["scope_id"] == proj.id
    assert put_proj.json()["keep_until_new"] is False

    put_series = await follow_client.put(
        "/v1/me/tasks/follows",
        json={"scope_kind": "series", "scope_id": f"{proj.id}|API"},
    )
    assert put_series.status_code == 200
    assert put_series.json()["project_key"] == proj.id
    assert put_series.json()["group_id"] == "API"

    # Ungrouped series uses trailing separator.
    put_ungrouped = await follow_client.put(
        "/v1/me/tasks/follows",
        json={"scope_kind": "series", "scope_id": f"{proj.id}|"},
    )
    assert put_ungrouped.status_code == 200
    assert put_ungrouped.json()["group_id"] == ""

    listed = (await follow_client.get("/v1/me/tasks/follows")).json()
    assert [(f["scope_kind"], f["scope_id"], f["label"]) for f in listed["follows"]] == [
        ("project", proj.id, "Alpha Proj"),
        ("series", f"{proj.id}|API", "API"),
        ("series", f"{proj.id}|", None),
    ]

    # Other owner cannot see OWNER's follows.
    other = (
        await follow_client.get("/v1/me/tasks/follows", headers={"X-Forwarded-Email": OTHER_OWNER})
    ).json()
    assert other == {"follows": [], "notices": []}

    # Validation errors return 422.
    bad_series = await follow_client.put(
        "/v1/me/tasks/follows",
        json={"scope_kind": "series", "scope_id": "missing-separator"},
    )
    assert bad_series.status_code == 422

    bad_proj = await follow_client.put(
        "/v1/me/tasks/follows",
        json={"scope_kind": "project", "scope_id": "has|pipe"},
    )
    assert bad_proj.status_code == 422

    bad_del = await follow_client.delete("/v1/me/tasks/follows")
    assert bad_del.status_code == 422

    # Delete follow is idempotent.
    del_resp = await follow_client.delete(
        "/v1/me/tasks/follows",
        params={"scope_kind": "series", "scope_id": f"{proj.id}|API"},
    )
    assert del_resp.status_code == 204
    del_again = await follow_client.delete(
        "/v1/me/tasks/follows",
        params={"scope_kind": "series", "scope_id": f"{proj.id}|API"},
    )
    assert del_again.status_code == 204

    after_del = (await follow_client.get("/v1/me/tasks/follows")).json()
    assert [f["scope_id"] for f in after_del["follows"]] == [proj.id, f"{proj.id}|"]


async def test_closing_last_open_task_auto_unfollows_series_then_project_and_emits_one_notice(
    follow_client: httpx.AsyncClient,
    store: TaskBoardStore,
    db_uri: str,
) -> None:
    # Seed 2 open tasks in series A and 1 open task in series B under source "feed-a".
    store.write(
        OWNER,
        "feed-a",
        _parse(
            _group(
                _task("a-1", **{"omnigent.ai:group": {"id": "SER-A", "name": "Series Alpha"}}),
                _task("a-2", **{"omnigent.ai:group": {"id": "SER-A", "name": "Series Alpha"}}),
                _task("b-1", **{"omnigent.ai:group": {"id": "SER-B", "name": "Series Beta"}}),
                title="Feed Alpha",
            )
        ),
        now=NOW,
    )
    project_key = "src:feed-a"
    series_a = f"{project_key}|SER-A"
    series_b = f"{project_key}|SER-B"

    await follow_client.put(
        "/v1/me/tasks/follows", json={"scope_kind": "project", "scope_id": project_key}
    )
    await follow_client.put(
        "/v1/me/tasks/follows", json={"scope_kind": "series", "scope_id": series_a}
    )
    await follow_client.put(
        "/v1/me/tasks/follows", json={"scope_kind": "series", "scope_id": series_b}
    )

    # Closing a-1 leaves a-2 open -> no auto-unfollow yet.
    store.write(
        OWNER,
        "feed-a",
        _parse(
            _task(
                "a-1",
                updated=NOW + timedelta(minutes=1),
                progress="completed",
                progressUpdated=utc_text((NOW + timedelta(minutes=1)).timestamp()),
                **{"omnigent.ai:group": {"id": "SER-A", "name": "Series Alpha"}},
            )
        ),
        now=NOW + timedelta(minutes=1),
    )
    state_1 = (await follow_client.get("/v1/me/tasks/follows")).json()
    assert len(state_1["follows"]) == 3
    assert state_1["notices"] == []

    # Closing a-2 empties SER-A while SER-B still has b-1 -> SER-A unfollows, project stays.
    store.write(
        OWNER,
        "feed-a",
        _parse(
            _task(
                "a-2",
                updated=NOW + timedelta(minutes=2),
                progress="completed",
                progressUpdated=utc_text((NOW + timedelta(minutes=2)).timestamp()),
                **{"omnigent.ai:group": {"id": "SER-A", "name": "Series Alpha"}},
            )
        ),
        now=NOW + timedelta(minutes=2),
    )
    state_2 = (await follow_client.get("/v1/me/tasks/follows")).json()
    assert {(f["scope_kind"], f["scope_id"]) for f in state_2["follows"]} == {
        ("project", project_key),
        ("series", series_b),
    }
    assert len(state_2["notices"]) == 1
    notice_a = state_2["notices"][0]
    assert notice_a["scope_kind"] == "series"
    assert notice_a["scope_id"] == series_a
    assert notice_a["label"] == "Series Alpha"

    # Verify the notice row lives in task_board_attention_events.
    engine = get_or_create_engine(db_uri)
    with Session(engine) as session:
        event_rows = session.scalars(
            sa.select(SqlTaskBoardAttentionEvent).where(
                SqlTaskBoardAttentionEvent.owner_id == OWNER,
                SqlTaskBoardAttentionEvent.kind == "auto_unfollow",
            )
        ).all()
        assert len(event_rows) == 1
        assert event_rows[0].event_id == notice_a["id"]

    # Dismissing notice_a makes it one-shot.
    dismiss = await follow_client.delete(
        "/v1/me/tasks/follows", params={"notice_id": notice_a["id"]}
    )
    assert dismiss.status_code == 204
    assert (await follow_client.get("/v1/me/tasks/follows")).json()["notices"] == []

    # Closing b-1 empties both SER-B and the whole project -> both unfollow and emit notices.
    store.write(
        OWNER,
        "feed-a",
        _parse(
            _task(
                "b-1",
                updated=NOW + timedelta(minutes=3),
                progress="completed",
                progressUpdated=utc_text((NOW + timedelta(minutes=3)).timestamp()),
                **{"omnigent.ai:group": {"id": "SER-B", "name": "Series Beta"}},
            )
        ),
        now=NOW + timedelta(minutes=3),
    )
    state_3 = (await follow_client.get("/v1/me/tasks/follows")).json()
    assert state_3["follows"] == []
    assert {(n["scope_kind"], n["scope_id"], n["label"]) for n in state_3["notices"]} == {
        ("series", series_b, "Series Beta"),
        ("project", project_key, "Feed Alpha"),
    }


async def test_undo_keep_until_new_and_clear_on_new_open_task_native_and_reported(
    follow_client: httpx.AsyncClient,
    store: TaskBoardStore,
    project_store: SqlAlchemyProjectStore,
) -> None:
    proj = project_store.create("22222222222222222222222222222222", "Native Proj", OWNER)
    t1 = store.native_create(
        OWNER,
        f"user:{OWNER}",
        {"title": "First native", "project": proj.id, "group": {"id": "S1", "name": "Sprint 1"}},
    )
    series_id = f"{proj.id}|S1"

    await follow_client.put(
        "/v1/me/tasks/follows", json={"scope_kind": "series", "scope_id": series_id}
    )
    await follow_client.put(
        "/v1/me/tasks/follows", json={"scope_kind": "project", "scope_id": proj.id}
    )

    # Native close of the last open task auto-unfollows both series and project.
    store.native_close(OWNER, f"user:{OWNER}", t1["uid"], "done")
    after_close = (await follow_client.get("/v1/me/tasks/follows")).json()
    assert after_close["follows"] == []
    assert {(n["scope_kind"], n["scope_id"]) for n in after_close["notices"]} == {
        ("series", series_id),
        ("project", proj.id),
    }

    # Undo restores series follow with keep_until_new=True and clears its notice atomically.
    undo = await follow_client.put(
        "/v1/me/tasks/follows",
        json={"scope_kind": "series", "scope_id": series_id, "keep_until_new": True},
    )
    assert undo.status_code == 200
    assert undo.json()["keep_until_new"] is True
    after_undo = (await follow_client.get("/v1/me/tasks/follows")).json()
    assert [(f["scope_id"], f["keep_until_new"]) for f in after_undo["follows"]] == [
        (series_id, True)
    ]
    assert [n["scope_id"] for n in after_undo["notices"]] == [proj.id]

    # Updating a closed task in the same scope does NOT auto-unfollow or clear keep_until_new.
    store.native_comment(OWNER, f"user:{OWNER}", t1["uid"], "Post-close note")
    still_kept = (await follow_client.get("/v1/me/tasks/follows")).json()
    assert [(f["scope_id"], f["keep_until_new"]) for f in still_kept["follows"]] == [
        (series_id, True)
    ]

    # Creating a new open task in that series clears keep_until_new to False.
    t2 = store.native_create(
        OWNER,
        f"user:{OWNER}",
        {"title": "Second native", "project": proj.id, "group": {"id": "S1", "name": "Sprint 1"}},
    )
    cleared = (await follow_client.get("/v1/me/tasks/follows")).json()
    assert [(f["scope_id"], f["keep_until_new"]) for f in cleared["follows"]] == [
        (series_id, False)
    ]

    # Closing the new task now auto-unfollows again!
    store.native_close(OWNER, f"user:{OWNER}", t2["uid"], "done")
    second_unfollow = (await follow_client.get("/v1/me/tasks/follows")).json()
    assert second_unfollow["follows"] == []
    assert any(n["scope_id"] == series_id for n in second_unfollow["notices"])


async def test_snapshot_publish_auto_unfollows_only_on_commit_not_staging_or_shadow(
    follow_client: httpx.AsyncClient,
    store: TaskBoardStore,
) -> None:
    source_id = "snap-src"
    project_key = f"src:{source_id}"
    series_id = f"{project_key}|REL"

    def _publish_snapshot(
        snap_id: str,
        base_id: str | None,
        as_of: datetime,
        tasks: list[dict[str, Any]],
        *,
        generation: str | None = None,
        commit: bool = True,
    ) -> str:
        as_of_s = utc_text(as_of.timestamp())
        meta_group = {
            "@type": "Group",
            "uid": "snap-group",
            "updated": as_of_s,
            "title": "Snapshot Feed",
            "omnigent.ai:sourceDisplay": {"version": 1, "asOf": as_of_s, "timeZone": "UTC"},
        }
        doc = {
            "group": meta_group,
            "tasks": sorted(tasks, key=lambda t: t["uid"]),
            "removedUids": [],
        }
        snap_header: dict[str, Any] = {
            "operation": "begin",
            "id": snap_id,
            "baseId": base_id,
            "chunkCount": 1,
            "expectedTaskCount": len(tasks),
            "contentHash": _digest(doc),
            "coverageFrom": "2026-12-01",
            "coverageTo": "2026-12-10",
        }
        if generation is not None:
            snap_header["sourceGeneration"] = generation
        begin_res = store.write(
            OWNER,
            source_id,
            _parse(
                {
                    **meta_group,
                    "entries": [],
                    "omnigent.ai:sourceDisplay": {
                        "version": 1,
                        "asOf": as_of_s,
                        "timeZone": "UTC",
                        "snapshot": snap_header,
                    },
                }
            ),
            now=as_of,
        )
        gen = begin_res.snapshot["sourceGeneration"]
        append_header = {
            **snap_header,
            "operation": "append",
            "chunkIndex": 0,
            "sourceGeneration": gen,
        }
        store.write(
            OWNER,
            source_id,
            _parse(
                {
                    "@type": "Group",
                    "uid": "snap-group",
                    "updated": as_of_s,
                    "entries": tasks,
                    "omnigent.ai:sourceDisplay": {
                        "version": 1,
                        "asOf": as_of_s,
                        "timeZone": "UTC",
                        "snapshot": append_header,
                    },
                }
            ),
            now=as_of,
        )
        if commit:
            publish_header = {**snap_header, "operation": "publish", "sourceGeneration": gen}
            store.write(
                OWNER,
                source_id,
                _parse(
                    {
                        "@type": "Group",
                        "uid": "snap-group",
                        "updated": as_of_s,
                        "entries": [],
                        "omnigent.ai:sourceDisplay": {
                            "version": 1,
                            "asOf": as_of_s,
                            "timeZone": "UTC",
                            "snapshot": publish_header,
                        },
                    }
                ),
                now=as_of,
            )
        return gen

    open_task = _task(
        "s-1",
        updated=NOW,
        progress="in-process",
        **{"omnigent.ai:group": {"id": "REL", "name": "Release"}},
    )
    gen = _publish_snapshot("snap-1", None, NOW, [open_task])

    await follow_client.put(
        "/v1/me/tasks/follows", json={"scope_kind": "series", "scope_id": series_id}
    )
    await follow_client.put(
        "/v1/me/tasks/follows", json={"scope_kind": "project", "scope_id": project_key}
    )

    # Begin + append closing s-1 without publishing -> still staging, NO auto-unfollow yet!
    closed_task = _task(
        "s-1",
        updated=NOW + timedelta(minutes=5),
        progress="completed",
        progressUpdated=utc_text((NOW + timedelta(minutes=5)).timestamp()),
        **{"omnigent.ai:group": {"id": "REL", "name": "Release"}},
    )
    _publish_snapshot(
        "snap-2", "snap-1", NOW + timedelta(minutes=5), [closed_task], generation=gen, commit=False
    )
    during_staging = (await follow_client.get("/v1/me/tasks/follows")).json()
    assert len(during_staging["follows"]) == 2
    assert during_staging["notices"] == []

    # Now publish snap-2 -> auto-unfollow fires for both series and project!
    as_of_s = utc_text((NOW + timedelta(minutes=5)).timestamp())
    meta_group = {
        "@type": "Group",
        "uid": "snap-group",
        "updated": as_of_s,
        "title": "Snapshot Feed",
        "omnigent.ai:sourceDisplay": {"version": 1, "asOf": as_of_s, "timeZone": "UTC"},
    }
    doc = {"group": meta_group, "tasks": [closed_task], "removedUids": []}
    store.write(
        OWNER,
        source_id,
        _parse(
            {
                "@type": "Group",
                "uid": "snap-group",
                "updated": as_of_s,
                "entries": [],
                "omnigent.ai:sourceDisplay": {
                    "version": 1,
                    "asOf": as_of_s,
                    "timeZone": "UTC",
                    "snapshot": {
                        "operation": "publish",
                        "id": "snap-2",
                        "baseId": "snap-1",
                        "chunkCount": 1,
                        "expectedTaskCount": 1,
                        "contentHash": _digest(doc),
                        "coverageFrom": "2026-12-01",
                        "coverageTo": "2026-12-10",
                        "sourceGeneration": gen,
                    },
                },
            }
        ),
        now=NOW + timedelta(minutes=5),
    )
    after_commit = (await follow_client.get("/v1/me/tasks/follows")).json()
    assert after_commit["follows"] == []
    assert {(n["scope_kind"], n["scope_id"], n["label"]) for n in after_commit["notices"]} == {
        ("series", series_id, "Release"),
        ("project", project_key, "Snapshot Feed"),
    }


async def test_shadow_and_delete_source_do_not_emit_false_auto_unfollow(
    follow_client: httpx.AsyncClient,
    store: TaskBoardStore,
) -> None:
    store.write(
        OWNER,
        "src-vis",
        _parse(_group(_task("v-1", **{"omnigent.ai:group": {"id": "G1"}}))),
        now=NOW,
    )
    await follow_client.put(
        "/v1/me/tasks/follows", json={"scope_kind": "series", "scope_id": "src:src-vis|G1"}
    )

    # Setting shadow=True hides counters but must NOT auto-unfollow with "all completed".
    store.write(
        OWNER,
        "src-vis",
        _parse(_group(updated=NOW + timedelta(minutes=1), **{"omnigent.ai:shadow": True})),
        now=NOW + timedelta(minutes=1),
    )
    state_shadow = (await follow_client.get("/v1/me/tasks/follows")).json()
    assert len(state_shadow["follows"]) == 1
    assert state_shadow["notices"] == []

    # Deleting source must NOT emit a fake "all completed" notice.
    store.delete_source(OWNER, "src-vis")
    state_deleted = (await follow_client.get("/v1/me/tasks/follows")).json()
    assert state_deleted["notices"] == []


async def test_follow_close_and_read_cost_is_constant_over_2000_unrelated_items(
    follow_client: httpx.AsyncClient,
    store: TaskBoardStore,
    db_uri: str,
) -> None:
    """Closing a followed task and reading follows stay O(1) with 2,000+ unrelated rows."""
    engine = get_or_create_engine(db_uri)

    # Seed 2,000 unrelated items across 20 sources (100 each) + 200 unrelated attention events.
    for batch_idx in range(20):
        src = f"noise-{batch_idx:02d}"
        batch_tasks = [
            _task(
                f"n-{batch_idx}-{i}",
                updated=NOW - timedelta(hours=2),
                progress="in-process",
                **{"omnigent.ai:group": {"id": f"G{i % 5}"}},
            )
            for i in range(100)
        ]
        store.write(OWNER, src, _parse(_group(*batch_tasks)), now=NOW - timedelta(hours=2))

    with Session(engine) as session:
        session.add_all(
            [
                SqlTaskBoardAttentionEvent(
                    workspace_id=0,
                    owner_id=OWNER,
                    ref=f"noise-00/n-0-{i}",
                    event_id=f"ev-{i}",
                    time=NOW.timestamp() - i,
                    actor=f"user:{OWNER}",
                    kind="watch",
                    payload={"watch": True},
                )
                for i in range(200)
            ]
        )
        session.commit()

    # Create target followed scope with 1 open task.
    store.write(
        OWNER,
        "target-src",
        _parse(_group(_task("t-1", **{"omnigent.ai:group": {"id": "T1", "name": "Target"}}))),
        now=NOW,
    )
    await follow_client.put(
        "/v1/me/tasks/follows", json={"scope_kind": "project", "scope_id": "src:target-src"}
    )
    await follow_client.put(
        "/v1/me/tasks/follows", json={"scope_kind": "series", "scope_id": "src:target-src|T1"}
    )

    # Count SQL statements during the closing write that triggers auto-unfollow.
    write_statements: list[str] = []

    def _on_write_sql(
        _conn: Any, _cursor: Any, statement: str, _params: Any, _ctx: Any, _many: bool
    ) -> None:
        write_statements.append(statement)

    event.listen(engine, "before_cursor_execute", _on_write_sql)
    try:
        store.write(
            OWNER,
            "target-src",
            _parse(
                _task(
                    "t-1",
                    updated=NOW + timedelta(minutes=1),
                    progress="completed",
                    progressUpdated=utc_text((NOW + timedelta(minutes=1)).timestamp()),
                    **{"omnigent.ai:group": {"id": "T1", "name": "Target"}},
                )
            ),
            now=NOW + timedelta(minutes=1),
        )
    finally:
        event.remove(engine, "before_cursor_execute", _on_write_sql)

    # Bounded constant statements (independent of the 2,000 unrelated items).
    assert len(write_statements) <= 25, f"too many statements: {len(write_statements)}"

    # Count SQL statements during GET /v1/me/tasks/follows.
    read_statements: list[str] = []

    def _on_read_sql(
        _conn: Any, _cursor: Any, statement: str, _params: Any, _ctx: Any, _many: bool
    ) -> None:
        read_statements.append(statement)

    event.listen(engine, "before_cursor_execute", _on_read_sql)
    try:
        resp = await follow_client.get("/v1/me/tasks/follows")
        assert resp.status_code == 200
        body = resp.json()
    finally:
        event.remove(engine, "before_cursor_execute", _on_read_sql)

    assert body["follows"] == []
    assert len(body["notices"]) == 2
    assert len(read_statements) <= 6, f"too many read statements: {len(read_statements)}"

    # On PostgreSQL, prove PK/index plans (zero Seq Scan, bounded scanned rows).
    if engine.dialect.name == "postgresql":
        with engine.connect() as conn:
            conn.exec_driver_sql("ANALYZE task_board_follows")
            conn.exec_driver_sql("ANALYZE task_board_scope_counts")
            conn.exec_driver_sql("ANALYZE task_board_attention_events")

            queries = [
                (
                    "follows_by_owner",
                    sa.select(SqlTaskBoardFollow).where(
                        SqlTaskBoardFollow.workspace_id == 0,
                        SqlTaskBoardFollow.owner_id == OWNER,
                    ),
                ),
                (
                    "notices_by_ref",
                    sa.select(SqlTaskBoardAttentionEvent).where(
                        SqlTaskBoardAttentionEvent.workspace_id == 0,
                        SqlTaskBoardAttentionEvent.owner_id == OWNER,
                        SqlTaskBoardAttentionEvent.ref == "follow:auto_unfollow",
                        SqlTaskBoardAttentionEvent.kind == "auto_unfollow",
                    ),
                ),
                (
                    "project_open_probe",
                    sa.select(SqlTaskBoardScopeCount.group_id)
                    .where(
                        SqlTaskBoardScopeCount.workspace_id == 0,
                        SqlTaskBoardScopeCount.owner_id == OWNER,
                        SqlTaskBoardScopeCount.project_key == "src:target-src",
                        SqlTaskBoardScopeCount.open_n > 0,
                    )
                    .limit(1),
                ),
            ]
            for label, stmt in queries:
                compiled = stmt.compile(
                    dialect=engine.dialect, compile_kwargs={"literal_binds": True}
                )
                plan_rows = conn.exec_driver_sql(
                    f"EXPLAIN (ANALYZE, FORMAT JSON) {compiled}"
                ).scalar_one()
                root_plan = plan_rows[0]["Plan"]
                nodes: list[str] = []
                work: list[tuple[str, int]] = []
                _collect_plan_nodes(root_plan, nodes)
                _collect_scan_work(root_plan, work)
                # Notice query & project probe must use index scans, not scanning 200+ noise rows.
                if label in {"notices_by_ref", "project_open_probe"}:
                    assert "Seq Scan" not in nodes, f"{label} used Seq Scan: {nodes}"
                    total_rows = sum(rows for _, rows in work)
                    assert total_rows <= 10, (
                        f"{label} scanned too many rows ({total_rows}): {work}"
                    )
