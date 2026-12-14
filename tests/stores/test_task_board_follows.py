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
from fastapi.responses import JSONResponse
from sqlalchemy import event
from sqlalchemy.orm import Session

from omnigent.db.db_models import (
    SqlTaskBoardAttentionEvent,
    SqlTaskBoardFollow,
    SqlTaskBoardScopeCount,
    workspace_scope,
)
from omnigent.db.utils import get_or_create_engine
from omnigent.errors import OmnigentError
from omnigent.server.auth import UnifiedAuthProvider
from omnigent.server.routes.task_board import create_task_board_router
from omnigent.server.task_board.follows import (
    FOLLOW_NOTICE_KIND,
    FOLLOW_NOTICE_REF,
    make_follow_notice_id,
    read_task_board_follows,
    upsert_task_board_follow,
)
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

    @app.exception_handler(OmnigentError)
    async def _handle_err(_request: Any, exc: OmnigentError) -> JSONResponse:
        return JSONResponse({"error": str(exc)}, status_code=exc.http_status)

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


async def test_snapshot_abandon_recovery_and_staging_reassignment(
    follow_client: httpx.AsyncClient,
    store: TaskBoardStore,
    project_store: SqlAlchemyProjectStore,
) -> None:
    """Abandoning a staging snapshot keeps closures; reassigning mid-staging drops old ones."""
    proj_old = project_store.create("22222222222222222222222222222222", "Old Project", OWNER)
    proj_new = project_store.create("33333333333333333333333333333333", "New Project", OWNER)
    source_id = "snap-rec"

    def _begin(
        snap_id: str,
        base_id: str | None,
        as_of: datetime,
        tasks: list[dict[str, Any]],
        *,
        generation: str | None = None,
        abandons: str | None = None,
    ) -> tuple[str, dict[str, Any], dict[str, Any]]:
        as_of_s = utc_text(as_of.timestamp())
        meta_group = {
            "@type": "Group",
            "uid": "snap-rec-group",
            "updated": as_of_s,
            "title": "Recovery Feed",
            "omnigent.ai:sourceDisplay": {"version": 1, "asOf": as_of_s, "timeZone": "UTC"},
        }
        doc = {"group": meta_group, "tasks": tasks, "removedUids": []}
        header: dict[str, Any] = {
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
            header["sourceGeneration"] = generation
        if abandons is not None:
            header["abandons"] = abandons
        res = store.write(
            OWNER,
            source_id,
            _parse(
                {
                    "@type": "Group",
                    "uid": "snap-rec-group",
                    "updated": as_of_s,
                    "title": "Recovery Feed",
                    "entries": [],
                    "omnigent.ai:sourceDisplay": {
                        "version": 1,
                        "asOf": as_of_s,
                        "timeZone": "UTC",
                        "snapshot": header,
                    },
                }
            ),
            now=as_of,
        )
        gen = res.snapshot["sourceGeneration"]
        return gen, header, {"as_of_s": as_of_s, "gen": gen}

    def _append(
        header: dict[str, Any], as_of: datetime, tasks: list[dict[str, Any]], gen: str
    ) -> None:
        as_of_s = utc_text(as_of.timestamp())
        append_h = {**header, "operation": "append", "chunkIndex": 0, "sourceGeneration": gen}
        append_h.pop("abandons", None)
        store.write(
            OWNER,
            source_id,
            _parse(
                {
                    "@type": "Group",
                    "uid": "snap-rec-group",
                    "updated": as_of_s,
                    "entries": tasks,
                    "omnigent.ai:sourceDisplay": {
                        "version": 1,
                        "asOf": as_of_s,
                        "timeZone": "UTC",
                        "snapshot": append_h,
                    },
                }
            ),
            now=as_of,
        )

    def _publish(header: dict[str, Any], as_of: datetime, gen: str) -> None:
        as_of_s = utc_text(as_of.timestamp())
        pub_h = {**header, "operation": "publish", "sourceGeneration": gen}
        pub_h.pop("abandons", None)
        store.write(
            OWNER,
            source_id,
            _parse(
                {
                    "@type": "Group",
                    "uid": "snap-rec-group",
                    "updated": as_of_s,
                    "entries": [],
                    "omnigent.ai:sourceDisplay": {
                        "version": 1,
                        "asOf": as_of_s,
                        "timeZone": "UTC",
                        "snapshot": pub_h,
                    },
                }
            ),
            now=as_of,
        )

    # 1. Publish initial open task under source_id (src:snap-rec|REC).
    t_open = _task(
        "r-1", updated=NOW, progress="in-process", **{"omnigent.ai:group": {"id": "REC"}}
    )
    gen, h1, _ = _begin("s-1", None, NOW, [t_open])
    _append(h1, NOW, [t_open], gen)
    _publish(h1, NOW, gen)

    await follow_client.put(
        "/v1/me/tasks/follows", json={"scope_kind": "series", "scope_id": "src:snap-rec|REC"}
    )

    # 2. Start s-2 closing r-1, append it (DB row now closed!), then abandon s-2 with s-3.
    t_closed = _task(
        "r-1",
        updated=NOW + timedelta(minutes=2),
        progress="completed",
        progressUpdated=utc_text((NOW + timedelta(minutes=2)).timestamp()),
        **{"omnigent.ai:group": {"id": "REC"}},
    )
    gen, h2, _ = _begin("s-2", "s-1", NOW + timedelta(minutes=2), [t_closed], generation=gen)
    _append(h2, NOW + timedelta(minutes=2), [t_closed], gen)

    # Replacement snapshot s-3 abandons s-2, appends the already-closed r-1, and publishes.
    t_closed_r3 = _task(
        "r-1",
        updated=NOW + timedelta(minutes=3),
        progress="completed",
        progressUpdated=utc_text((NOW + timedelta(minutes=3)).timestamp()),
        **{"omnigent.ai:group": {"id": "REC"}},
    )
    gen, h3, _ = _begin(
        "s-3",
        "s-1",
        NOW + timedelta(minutes=3),
        [t_closed_r3],
        generation=gen,
        abandons="s-2",
    )
    _append(h3, NOW + timedelta(minutes=3), [t_closed_r3], gen)
    _publish(h3, NOW + timedelta(minutes=3), gen)

    after_recovery = (await follow_client.get("/v1/me/tasks/follows")).json()
    assert after_recovery["follows"] == []
    assert [n["scope_id"] for n in after_recovery["notices"]] == ["src:snap-rec|REC"]
    await follow_client.delete(
        "/v1/me/tasks/follows", params={"notice_id": after_recovery["notices"][0]["id"]}
    )

    # 3. Assign source to proj_old, publish open task, follow proj_old, stage closure,
    #    then reassign to proj_new mid-staging -> publish must NOT falsely unfollow proj_old.
    store.assign_source_project(OWNER, source_id, proj_old.id)
    t_open2 = _task(
        "r-2",
        updated=NOW + timedelta(minutes=5),
        progress="in-process",
        **{"omnigent.ai:group": {"id": "REC"}},
    )
    gen, h4, _ = _begin(
        "s-4", "s-3", NOW + timedelta(minutes=5), [t_closed_r3, t_open2], generation=gen
    )
    _append(h4, NOW + timedelta(minutes=5), [t_closed_r3, t_open2], gen)
    _publish(h4, NOW + timedelta(minutes=5), gen)

    await follow_client.put(
        "/v1/me/tasks/follows", json={"scope_kind": "project", "scope_id": proj_old.id}
    )
    await follow_client.put(
        "/v1/me/tasks/follows", json={"scope_kind": "project", "scope_id": proj_new.id}
    )

    t_closed2 = _task(
        "r-2",
        updated=NOW + timedelta(minutes=6),
        progress="completed",
        progressUpdated=utc_text((NOW + timedelta(minutes=6)).timestamp()),
        **{"omnigent.ai:group": {"id": "REC"}},
    )
    gen, h5, _ = _begin(
        "s-5", "s-4", NOW + timedelta(minutes=6), [t_closed_r3, t_closed2], generation=gen
    )
    _append(h5, NOW + timedelta(minutes=6), [t_closed_r3, t_closed2], gen)
    store.assign_source_project(OWNER, source_id, proj_new.id)
    _publish(h5, NOW + timedelta(minutes=6), gen)

    after_reassign = (await follow_client.get("/v1/me/tasks/follows")).json()
    assert {f["scope_id"] for f in after_reassign["follows"]} == {proj_old.id, proj_new.id}
    assert after_reassign["notices"] == []

    # 4. Published closed task opened in abandoned snapshot s-6 then closed in replacement s-7
    #    must NOT clear keep_until_new or auto-unfollow (published state never became open).
    await follow_client.put(
        "/v1/me/tasks/follows",
        json={"scope_kind": "series", "scope_id": f"{proj_new.id}|REC", "keep_until_new": True},
    )
    t_reopen_abandoned = _task(
        "r-2",
        updated=NOW + timedelta(minutes=7),
        progress="in-process",
        **{"omnigent.ai:group": {"id": "REC"}},
    )
    gen, h6, _ = _begin(
        "s-6", "s-5", NOW + timedelta(minutes=7), [t_closed_r3, t_reopen_abandoned], generation=gen
    )
    _append(h6, NOW + timedelta(minutes=7), [t_closed_r3, t_reopen_abandoned], gen)

    t_closed_again = _task(
        "r-2",
        updated=NOW + timedelta(minutes=8),
        progress="completed",
        progressUpdated=utc_text((NOW + timedelta(minutes=8)).timestamp()),
        **{"omnigent.ai:group": {"id": "REC"}},
    )
    gen, h7, _ = _begin(
        "s-7",
        "s-5",
        NOW + timedelta(minutes=8),
        [t_closed_r3, t_closed_again],
        generation=gen,
        abandons="s-6",
    )
    _append(h7, NOW + timedelta(minutes=8), [t_closed_r3, t_closed_again], gen)
    _publish(h7, NOW + timedelta(minutes=8), gen)

    after_noop_recovery = (await follow_client.get("/v1/me/tasks/follows")).json()
    rec_follow = next(
        (f for f in after_noop_recovery["follows"] if f["scope_id"] == f"{proj_new.id}|REC"),
        None,
    )
    assert rec_follow is not None
    assert rec_follow["keep_until_new"] is True
    assert after_noop_recovery["notices"] == []

    # 5. Source has unchanged open series A; staging opens series B; source moves to proj_dest
    #    mid-staging -> publish must clear keep_until_new on proj_dest|A.
    proj_dest = project_store.create("55555555555555555555555555555555", "Dest Proj", OWNER)
    t_a_open = _task(
        "r-a",
        updated=NOW + timedelta(minutes=9),
        progress="in-process",
        **{"omnigent.ai:group": {"id": "SER_A"}},
    )
    gen, h8, _ = _begin(
        "s-8",
        "s-7",
        NOW + timedelta(minutes=9),
        [t_closed_r3, t_closed_again, t_a_open],
        generation=gen,
    )
    _append(h8, NOW + timedelta(minutes=9), [t_a_open], gen)
    _publish(h8, NOW + timedelta(minutes=9), gen)

    await follow_client.put(
        "/v1/me/tasks/follows",
        json={"scope_kind": "series", "scope_id": f"{proj_dest.id}|SER_A", "keep_until_new": True},
    )
    t_b_open = _task(
        "r-b",
        updated=NOW + timedelta(minutes=10),
        progress="in-process",
        **{"omnigent.ai:group": {"id": "SER_B"}},
    )
    gen, h9, _ = _begin(
        "s-9",
        "s-8",
        NOW + timedelta(minutes=10),
        [t_closed_r3, t_closed_again, t_a_open, t_b_open],
        generation=gen,
    )
    _append(h9, NOW + timedelta(minutes=10), [t_b_open], gen)
    store.assign_source_project(OWNER, source_id, proj_dest.id)
    _publish(h9, NOW + timedelta(minutes=10), gen)

    after_dest_pub = (await follow_client.get("/v1/me/tasks/follows")).json()
    dest_a_follow = next(
        (f for f in after_dest_pub["follows"] if f["scope_id"] == f"{proj_dest.id}|SER_A"),
        None,
    )
    assert dest_a_follow is not None
    assert dest_a_follow["keep_until_new"] is False

    t_a_closed = _task(
        "r-a",
        updated=NOW + timedelta(minutes=11),
        progress="completed",
        progressUpdated=utc_text((NOW + timedelta(minutes=11)).timestamp()),
        **{"omnigent.ai:group": {"id": "SER_A"}},
    )
    gen, h10, _ = _begin(
        "s-10",
        "s-9",
        NOW + timedelta(minutes=11),
        [t_closed_r3, t_closed_again, t_a_closed, t_b_open],
        generation=gen,
    )
    _append(h10, NOW + timedelta(minutes=11), [t_a_closed], gen)
    _publish(h10, NOW + timedelta(minutes=11), gen)
    after_a_close = (await follow_client.get("/v1/me/tasks/follows")).json()
    assert all(f["scope_id"] != f"{proj_dest.id}|SER_A" for f in after_a_close["follows"])
    assert any(n["scope_id"] == f"{proj_dest.id}|SER_A" for n in after_a_close["notices"])


async def test_delayed_notice_dismiss_and_legacy_uuid_undo_compatibility(
    follow_client: httpx.AsyncClient,
    store: TaskBoardStore,
    db_uri: str,
) -> None:
    """Each auto-unfollow gets a unique notice ID, and Undo also clears legacy UUID notices."""
    engine = get_or_create_engine(db_uri)
    store.write(
        OWNER,
        "dup-src",
        _parse(_group(_task("d-1", **{"omnigent.ai:group": {"id": "D1", "name": "Dup"}}))),
        now=NOW,
    )
    scope_id = "src:dup-src|D1"
    await follow_client.put(
        "/v1/me/tasks/follows", json={"scope_kind": "series", "scope_id": scope_id}
    )

    # First auto-unfollow event -> id1.
    store.write(
        OWNER,
        "dup-src",
        _parse(
            _task(
                "d-1",
                updated=NOW + timedelta(minutes=1),
                progress="completed",
                progressUpdated=utc_text((NOW + timedelta(minutes=1)).timestamp()),
                **{"omnigent.ai:group": {"id": "D1", "name": "Dup"}},
            )
        ),
        now=NOW + timedelta(minutes=1),
    )
    n1_list = (await follow_client.get("/v1/me/tasks/follows")).json()["notices"]
    assert len(n1_list) == 1
    id1 = n1_list[0]["id"]

    # Undo -> reopen -> close again -> second auto-unfollow event -> id2 != id1.
    await follow_client.put(
        "/v1/me/tasks/follows",
        json={"scope_kind": "series", "scope_id": scope_id, "keep_until_new": True},
    )
    store.write(
        OWNER,
        "dup-src",
        _parse(
            _task(
                "d-1",
                updated=NOW + timedelta(minutes=2),
                progress="in-process",
                **{"omnigent.ai:group": {"id": "D1", "name": "Dup"}},
            )
        ),
        now=NOW + timedelta(minutes=2),
    )
    store.write(
        OWNER,
        "dup-src",
        _parse(
            _task(
                "d-1",
                updated=NOW + timedelta(minutes=3),
                progress="completed",
                progressUpdated=utc_text((NOW + timedelta(minutes=3)).timestamp()),
                **{"omnigent.ai:group": {"id": "D1", "name": "Dup"}},
            )
        ),
        now=NOW + timedelta(minutes=3),
    )
    n2_list = (await follow_client.get("/v1/me/tasks/follows")).json()["notices"]
    assert len(n2_list) == 1
    id2 = n2_list[0]["id"]
    assert id2 != id1

    # Delayed DELETE from event #1 must NOT delete event #2.
    stale_del = await follow_client.delete("/v1/me/tasks/follows", params={"notice_id": id1})
    assert stale_del.status_code == 204
    still_there = (await follow_client.get("/v1/me/tasks/follows")).json()["notices"]
    assert [n["id"] for n in still_there] == [id2]
    await follow_client.delete("/v1/me/tasks/follows", params={"notice_id": id2})

    # Pre-fix UUID notice row is still consumed by Undo (PUT keep_until_new=True).
    legacy_id = "0123456789abcdef0123456789abcdef"
    with Session(engine) as session:
        session.add(
            SqlTaskBoardAttentionEvent(
                workspace_id=0,
                owner_id=OWNER,
                ref=FOLLOW_NOTICE_REF,
                event_id=legacy_id,
                time=(NOW + timedelta(minutes=5)).timestamp(),
                actor="source:dup-src",
                kind=FOLLOW_NOTICE_KIND,
                payload={
                    "scope_kind": "series",
                    "scope_id": scope_id,
                    "project_key": "src:dup-src",
                    "group_id": "D1",
                    "label": "Dup",
                },
            )
        )
        session.commit()

    await follow_client.put(
        "/v1/me/tasks/follows",
        json={"scope_kind": "series", "scope_id": scope_id, "keep_until_new": True},
    )
    after_legacy_undo = (await follow_client.get("/v1/me/tasks/follows")).json()
    assert after_legacy_undo["notices"] == []


async def test_ungrouped_native_task_exposes_canonical_group_id_and_auto_unfollows(
    follow_client: httpx.AsyncClient,
    store: TaskBoardStore,
    project_store: SqlAlchemyProjectStore,
) -> None:
    """Ungrouped native tasks keep canonical groupId='' even when compat group mirrors project."""
    proj = project_store.create("44444444444444444444444444444444", "Native Proj", OWNER)
    created = store.native_create(OWNER, OWNER, {"title": "Ungrouped work", "project": proj.id})
    fetched = store.get_item(OWNER, "native", created["uid"])
    assert fetched is not None
    assert fetched["omnigent.ai:project"] == proj.id
    assert fetched["omnigent.ai:group"]["id"] == proj.id
    assert fetched["omnigent.ai:groupId"] == ""

    series_id = f"{proj.id}|"
    await follow_client.put(
        "/v1/me/tasks/follows", json={"scope_kind": "series", "scope_id": series_id}
    )
    store.native_close(OWNER, OWNER, created["uid"], "done")
    after = (await follow_client.get("/v1/me/tasks/follows")).json()
    assert after["follows"] == []
    assert [n["scope_id"] for n in after["notices"]] == [series_id]


async def test_follows_auth_cross_owner_notice_and_workspace_isolation(
    store: TaskBoardStore,
    project_store: SqlAlchemyProjectStore,
) -> None:
    """Unauthenticated callers get 401; owners and workspaces cannot cross-read or dismiss."""
    app = FastAPI()
    app.state.project_store = project_store

    @app.exception_handler(OmnigentError)
    async def _handle_err(_request: Any, exc: OmnigentError) -> JSONResponse:
        return JSONResponse({"error": str(exc)}, status_code=exc.http_status)

    app.include_router(
        create_task_board_router(
            store,
            auth_provider=UnifiedAuthProvider(source="header", local_single_user=False),
        ),
        prefix="/v1",
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://test"
    ) as client:
        assert (await client.get("/v1/me/tasks/follows")).status_code == 401
        assert (
            await client.put(
                "/v1/me/tasks/follows",
                json={"scope_kind": "project", "scope_id": "src:unauth"},
            )
        ).status_code == 401
        assert (
            await client.delete("/v1/me/tasks/follows", params={"notice_id": "f:abc"})
        ).status_code == 401

        # Create a real auto-unfollow notice for OWNER.
        store.write(
            OWNER,
            "iso-src",
            _parse(_group(_task("i-1", **{"omnigent.ai:group": {"id": "ISO"}}))),
            now=NOW,
        )
        put_res = await client.put(
            "/v1/me/tasks/follows",
            headers={"X-Forwarded-Email": OWNER},
            json={"scope_kind": "series", "scope_id": "src:iso-src|ISO"},
        )
        assert put_res.status_code == 200
        store.write(
            OWNER,
            "iso-src",
            _parse(
                _task(
                    "i-1",
                    updated=NOW + timedelta(minutes=1),
                    progress="completed",
                    progressUpdated=utc_text((NOW + timedelta(minutes=1)).timestamp()),
                    **{"omnigent.ai:group": {"id": "ISO"}},
                )
            ),
            now=NOW + timedelta(minutes=1),
        )
        owner_state = (
            await client.get("/v1/me/tasks/follows", headers={"X-Forwarded-Email": OWNER})
        ).json()
        assert len(owner_state["notices"]) == 1
        notice_id = owner_state["notices"][0]["id"]

        # OTHER_OWNER attempting to dismiss OWNER's notice must leave OWNER's notice intact.
        cross_del = await client.delete(
            "/v1/me/tasks/follows",
            headers={"X-Forwarded-Email": OTHER_OWNER},
            params={"notice_id": notice_id},
        )
        assert cross_del.status_code == 204
        still_there = (
            await client.get("/v1/me/tasks/follows", headers={"X-Forwarded-Email": OWNER})
        ).json()
        assert [n["id"] for n in still_there["notices"]] == [notice_id]

    # Workspace isolation: same OWNER in workspace 0 vs workspace 1 sees separate follows/notices.
    with workspace_scope(1):
        upsert_task_board_follow(store, OWNER, "project", "src:ws1-only")
        ws1_state = read_task_board_follows(store, OWNER)
        assert [f["scope_id"] for f in ws1_state["follows"]] == ["src:ws1-only"]
        assert ws1_state["notices"] == []

    ws0_state = read_task_board_follows(store, OWNER)
    assert all(f["scope_id"] != "src:ws1-only" for f in ws0_state["follows"])
    assert len(ws0_state["notices"]) == 1


async def test_follow_close_and_read_cost_is_constant_over_2000_unrelated_items(
    follow_client: httpx.AsyncClient,
    store: TaskBoardStore,
    db_uri: str,
) -> None:
    """Closing a followed task, reading follows, and bulk unfollowed writes stay O(1) at scale."""
    engine = get_or_create_engine(db_uri)

    def _capture_sql() -> tuple[list[tuple[str, Any]], Any]:
        captured: list[tuple[str, Any]] = []

        def _listener(
            _conn: Any, _cursor: Any, statement: str, parameters: Any, _ctx: Any, _many: bool
        ) -> None:
            captured.append((statement, parameters))

        return captured, _listener

    # 1. Baseline counts BEFORE seeding 2,000+ noise rows.
    base_start = NOW - timedelta(hours=3)
    store.write(
        OWNER,
        "base-src",
        _parse(
            _group(
                _task(
                    "b-1",
                    updated=base_start,
                    **{"omnigent.ai:group": {"id": "B1", "name": "Base"}},
                ),
                updated=base_start,
            )
        ),
        now=base_start,
    )
    await follow_client.put(
        "/v1/me/tasks/follows", json={"scope_kind": "project", "scope_id": "src:base-src"}
    )
    await follow_client.put(
        "/v1/me/tasks/follows", json={"scope_kind": "series", "scope_id": "src:base-src|B1"}
    )

    base_write_sql, base_write_fn = _capture_sql()
    event.listen(engine, "before_cursor_execute", base_write_fn)
    try:
        store.write(
            OWNER,
            "base-src",
            _parse(
                _task(
                    "b-1",
                    updated=NOW - timedelta(hours=2, minutes=59),
                    progress="completed",
                    progressUpdated=utc_text((NOW - timedelta(hours=2, minutes=59)).timestamp()),
                    **{"omnigent.ai:group": {"id": "B1", "name": "Base"}},
                )
            ),
            now=NOW - timedelta(hours=2, minutes=59),
        )
    finally:
        event.remove(engine, "before_cursor_execute", base_write_fn)

    base_read_sql, base_read_fn = _capture_sql()
    event.listen(engine, "before_cursor_execute", base_read_fn)
    try:
        base_resp = await follow_client.get("/v1/me/tasks/follows")
        assert base_resp.status_code == 200
        assert len(base_resp.json()["notices"]) == 2
    finally:
        event.remove(engine, "before_cursor_execute", base_read_fn)

    # 2. Seed 2,000 unrelated items (20 sources x 100), 1,000 unrelated attention events,
    #    50 pending follow notices (backlog), and 200 other-owner follow rows.
    for batch_idx in range(20):
        src = f"noise-{batch_idx:02d}"
        batch_tasks = [
            _task(
                f"n-{batch_idx}-{i}",
                updated=NOW - timedelta(hours=2),
                progress="in-process",
                **{"omnigent.ai:group": {"id": f"G{i % 25}"}},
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
                for i in range(1000)
            ]
        )
        session.add_all(
            [
                SqlTaskBoardAttentionEvent(
                    workspace_id=0,
                    owner_id=OWNER,
                    ref=FOLLOW_NOTICE_REF,
                    event_id=make_follow_notice_id("series", f"src:backlog|S{i}"),
                    time=NOW.timestamp() - 5000 - i,
                    actor="source:backlog",
                    kind=FOLLOW_NOTICE_KIND,
                    payload={
                        "scope_kind": "series",
                        "scope_id": f"src:backlog|S{i}",
                        "project_key": "src:backlog",
                        "group_id": f"S{i}",
                        "label": f"S{i}",
                    },
                )
                for i in range(50)
            ]
        )
        session.add_all(
            [
                SqlTaskBoardFollow(
                    workspace_id=0,
                    owner_id=f"noise-owner-{i // 10:03d}@example.test",
                    scope_kind="series",
                    scope_id=f"src:noise-{i % 20:02d}|G{i % 10}",
                    created_at=NOW.timestamp() - i,
                    keep_until_new=False,
                )
                for i in range(2000)
            ]
        )
        session.add_all(
            [
                SqlTaskBoardScopeCount(
                    workspace_id=0,
                    owner_id=f"noise-owner-{i // 20:03d}@example.test",
                    project_key=f"src:noise-{i % 20:02d}",
                    group_id=f"S{i % 20:02d}",
                    open_n=1,
                )
                for i in range(1500)
            ]
        )
        session.commit()

    # 3. Measure closing write and GET /follows AFTER seeding noise.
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

    scaled_write_sql, scaled_write_fn = _capture_sql()
    event.listen(engine, "before_cursor_execute", scaled_write_fn)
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
        event.remove(engine, "before_cursor_execute", scaled_write_fn)

    assert len(scaled_write_sql) <= len(base_write_sql) + 2, (
        f"write SQL grew with noise: base={len(base_write_sql)} scaled={len(scaled_write_sql)}"
    )

    scaled_read_sql, scaled_read_fn = _capture_sql()
    event.listen(engine, "before_cursor_execute", scaled_read_fn)
    try:
        resp = await follow_client.get("/v1/me/tasks/follows")
        assert resp.status_code == 200
        body = resp.json()
    finally:
        event.remove(engine, "before_cursor_execute", scaled_read_fn)

    assert body["follows"] == []
    assert any(n["scope_id"] == "src:target-src|T1" for n in body["notices"])
    assert len(scaled_read_sql) <= len(base_read_sql) + 1, (
        f"read SQL grew with noise: base={len(base_read_sql)} scaled={len(scaled_read_sql)}"
    )

    # 4. Bulk report touching 25 unfollowed series must batch follow lookups (not 25+ SELECTs).
    bulk_close_tasks = [
        _task(
            f"n-00-{i}",
            updated=NOW + timedelta(minutes=2),
            progress="completed",
            progressUpdated=utc_text((NOW + timedelta(minutes=2)).timestamp()),
            **{"omnigent.ai:group": {"id": f"G{i % 25}"}},
        )
        for i in range(25)
    ]
    bulk_sql, bulk_fn = _capture_sql()
    event.listen(engine, "before_cursor_execute", bulk_fn)
    try:
        store.write(
            OWNER,
            "noise-00",
            _parse(_group(*bulk_close_tasks, updated=NOW + timedelta(minutes=2))),
            now=NOW + timedelta(minutes=2),
        )
    finally:
        event.remove(engine, "before_cursor_execute", bulk_fn)
    follow_selects = [
        s
        for s, _ in bulk_sql
        if "task_board_follows" in s and s.lstrip().upper().startswith("SELECT")
    ]
    assert len(follow_selects) <= 2, f"expected batched follow selects, got {len(follow_selects)}"

    # 5. PUT follow/undo with a notice backlog clears its notice via indexed PK range scan.
    undo_sql, undo_fn = _capture_sql()
    event.listen(engine, "before_cursor_execute", undo_fn)
    try:
        undo_res = await follow_client.put(
            "/v1/me/tasks/follows",
            json={
                "scope_kind": "series",
                "scope_id": "src:target-src|T1",
                "keep_until_new": True,
            },
        )
        assert undo_res.status_code == 200
    finally:
        event.remove(engine, "before_cursor_execute", undo_fn)
    notice_selects = [
        s
        for s, _ in undo_sql
        if "task_board_attention_events" in s and s.lstrip().upper().startswith("SELECT")
    ]
    assert len(notice_selects) >= 1
    assert "event_id >=" in notice_selects[0] or "event_id =" in notice_selects[0]

    # 6. Compare notice GET scan work at two backlogs above the 50-row limit (100 vs 500).
    def _seed_backlog(start: int, end: int) -> None:
        with Session(engine) as session:
            session.add_all(
                [
                    SqlTaskBoardAttentionEvent(
                        workspace_id=0,
                        owner_id=OWNER,
                        ref=FOLLOW_NOTICE_REF,
                        event_id=make_follow_notice_id("series", f"src:backlog|S{i}"),
                        time=NOW.timestamp() - 5000 - i,
                        actor="source:backlog",
                        kind=FOLLOW_NOTICE_KIND,
                        payload={
                            "scope_kind": "series",
                            "scope_id": f"src:backlog|S{i}",
                            "project_key": "src:backlog",
                            "group_id": f"S{i}",
                            "label": f"S{i}",
                        },
                    )
                    for i in range(start, end)
                ]
            )
            session.commit()

    def _capture_notice_get_sql() -> tuple[str, Any]:
        captured: list[tuple[str, Any]] = []

        def _cap(conn: Any, cursor: Any, stmt: str, params: Any, ctx: Any, execmany: bool) -> None:
            if "task_board_attention_events" in stmt and stmt.lstrip().upper().startswith(
                "SELECT"
            ):
                captured.append((stmt, params))

        event.listen(engine, "before_cursor_execute", _cap)
        try:
            payload = read_task_board_follows(store, OWNER)
            assert len(payload["notices"]) == 50
        finally:
            event.remove(engine, "before_cursor_execute", _cap)
        assert len(captured) == 1
        return captured[0]

    _seed_backlog(50, 100)
    stmt_100, params_100 = _capture_notice_get_sql()

    if engine.dialect.name == "sqlite":

        def _sqlite_steps(stmt: str, params: Any) -> int:
            ticks = 0
            with engine.connect() as conn:
                raw = conn.connection.driver_connection
                assert raw is not None

                def _cb() -> int:
                    nonlocal ticks
                    ticks += 1
                    return 0

                raw.set_progress_handler(_cb, 10)
                try:
                    rows = conn.exec_driver_sql(stmt, params).fetchall()
                    assert len(rows) == 50
                finally:
                    raw.set_progress_handler(None, 0)
            return ticks

        steps_100 = _sqlite_steps(stmt_100, params_100)
        _seed_backlog(100, 500)
        stmt_500, params_500 = _capture_notice_get_sql()
        steps_500 = _sqlite_steps(stmt_500, params_500)
        with engine.connect() as conn:
            plan_lines = [
                str(r)
                for r in conn.exec_driver_sql(
                    f"EXPLAIN QUERY PLAN {stmt_500}", params_500
                ).fetchall()
            ]
        joined_plan = " ".join(plan_lines)
        assert "TEMP B-TREE" not in joined_plan.upper(), f"SQLite sorted backlog: {plan_lines}"
        assert "ix_task_board_attention_events_owner_ref_time" in joined_plan, (
            f"SQLite missed notice index: {plan_lines}"
        )
        assert steps_500 <= max(steps_100 * 1.25, steps_100 + 25), (
            f"SQLite notice GET scaled with backlog: steps_100={steps_100} steps_500={steps_500}"
        )
    elif engine.dialect.name == "postgresql":

        def _pg_explain(
            conn: Any, stmt: str, params: Any
        ) -> tuple[list[str], list[tuple[str, int]]]:
            plan_rows = conn.exec_driver_sql(
                f"EXPLAIN (ANALYZE, FORMAT JSON) {stmt}", params
            ).scalar_one()
            root_plan = plan_rows[0]["Plan"]
            nodes: list[str] = []
            work: list[tuple[str, int]] = []
            _collect_plan_nodes(root_plan, nodes)
            _collect_scan_work(root_plan, work)
            return nodes, work

        with engine.connect() as conn:
            conn.exec_driver_sql("ANALYZE task_board_attention_events")
            nodes_100, work_100 = _pg_explain(conn, stmt_100, params_100)
            assert "Seq Scan" not in nodes_100 and "Sort" not in nodes_100, (
                f"PG scanned/sorted 100-notice backlog: {nodes_100}"
            )
            rows_100 = max((rows for _, rows in work_100), default=0)
            assert rows_100 <= 55, f"PG scanned {rows_100} rows at 100 backlog: {work_100}"

        _seed_backlog(100, 500)
        stmt_500, params_500 = _capture_notice_get_sql()
        with engine.connect() as conn:
            for tbl in (
                "task_board_follows",
                "task_board_scope_counts",
                "task_board_attention_events",
                "task_board_items",
            ):
                conn.exec_driver_sql(f"ANALYZE {tbl}")

            nodes_500, work_500 = _pg_explain(conn, stmt_500, params_500)
            assert "Seq Scan" not in nodes_500 and "Sort" not in nodes_500, (
                f"PG scanned/sorted 500-notice backlog: {nodes_500}"
            )
            rows_500 = max((rows for _, rows in work_500), default=0)
            assert rows_500 <= 55, f"PG scanned {rows_500} rows at 500 backlog: {work_500}"
            assert rows_500 <= rows_100 + 5, (
                f"PG notice GET scaled with backlog: rows_100={rows_100} rows_500={rows_500}"
            )

            explained_tables: set[str] = set()
            for stmt, params in [*scaled_write_sql, *scaled_read_sql]:
                if not stmt.lstrip().upper().startswith("SELECT"):
                    continue
                matched_table = next(
                    (
                        t
                        for t in (
                            "task_board_follows",
                            "task_board_scope_counts",
                            "task_board_attention_events",
                            "task_board_items",
                        )
                        if t in stmt
                    ),
                    None,
                )
                if matched_table is None:
                    continue
                nodes, work = _pg_explain(conn, stmt, params)
                assert "Seq Scan" not in nodes, (
                    f"{matched_table} used Seq Scan for {stmt}: {nodes}"
                )
                max_scan_rows = max((rows for _, rows in work), default=0)
                assert max_scan_rows <= 60, (
                    f"{matched_table} scanned too many rows ({max_scan_rows}) for {stmt}: {work}"
                )
                explained_tables.add(matched_table)

            assert explained_tables == {
                "task_board_follows",
                "task_board_scope_counts",
                "task_board_attention_events",
                "task_board_items",
            }, f"missing EXPLAIN coverage: {explained_tables}"
