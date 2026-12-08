"""Width validation, report strictness switch, native series rename, and cost proofs (S4)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from sqlalchemy import event

from omnigent.db.db_models import SqlTaskBoardItem
from omnigent.db.utils import get_or_create_engine
from omnigent.errors import OmnigentError
from omnigent.server.auth import UnifiedAuthProvider
from omnigent.server.routes.task_board import create_task_board_router
from omnigent.server.task_board import models as tb_models
from omnigent.server.task_board.models import (
    MAX_DISPLAY_COLUMNS,
    ReportError,
    TaskBoardLimits,
    clip_display_width,
    display_width,
    parse_report,
)
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from omnigent.stores.task_board_store import TaskBoardStore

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


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("", 0),
        ("WEB-12", 6),
        ("a" * 20, 20),
        ("a" * 21, 21),
        ("发布-3", 6),
        ("任务看板重设计第四步", 20),
        ("任务看板重设计第四步骤", 22),
        ("ＡＢＣ", 6),
        ("WEB-网站改版-1", 14),
        ("WEB-网站改版第二阶段", 20),
        ("WEB-网站改版第二阶段!", 21),
        ("🚀", 2),
        ("🚀" * 10, 20),
        ("🚀" * 11, 22),
        ("😀abc", 5),
        ("e\u0301", 1),
    ],
)
def test_display_width_table(text: str, expected: int) -> None:
    assert MAX_DISPLAY_COLUMNS == 20
    assert display_width(text) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("WEB-12", "WEB-12"),
        ("a" * 20, "a" * 20),
        ("a" * 21, "a" * 19 + "…"),
        ("任务看板重设计第四步", "任务看板重设计第四步"),
        ("任务看板重设计第四步骤", "任务看板重设计第四…"),
        ("🚀" * 11, "🚀" * 9 + "…"),
    ],
)
def test_clip_display_width(text: str, expected: str) -> None:
    clipped = clip_display_width(text)
    assert clipped == expected
    assert display_width(clipped) <= MAX_DISPLAY_COLUMNS


def test_parse_report_key_and_group_name_strict_and_switch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert tb_models.STRICT_REPORT_GROUP_NAME_WIDTH is True

    # Valid 20-column key, 20-column group.name, and K1 group.description pass.
    valid = _parse(
        _group(
            _task(
                "ok-1",
                **{
                    "omnigent.ai:key": "WEB-网站改版第二阶段",
                    "omnigent.ai:group": {
                        "id": "tkb",
                        "name": "任务看板重设计第四步",
                        "description": "Full series description from K1 feed",
                    },
                },
            )
        )
    )
    assert len(valid.tasks) == 1
    assert valid.tasks[0]["omnigent.ai:group"]["description"] == (
        "Full series description from K1 feed"
    )

    # 21-column key is rejected with too_wide 422.
    with pytest.raises(ReportError) as key_exc:
        _parse(_group(_task("wide-key", **{"omnigent.ai:key": "a" * 21})))
    assert key_exc.value.code == "too_wide"
    assert key_exc.value.status == 422
    assert key_exc.value.path == "entries[0].omnigent.ai:key"
    assert "21 display columns" in key_exc.value.reason
    assert "20" in key_exc.value.reason

    # 22-column CJK group.name is rejected when strict switch is True.
    with pytest.raises(ReportError) as grp_exc:
        _parse(
            _group(
                _task(
                    "wide-grp",
                    **{
                        "omnigent.ai:group": {
                            "id": "tkb",
                            "name": "任务看板重设计第四步骤",
                        }
                    },
                )
            )
        )
    assert grp_exc.value.code == "too_wide"
    assert grp_exc.value.status == 422
    assert grp_exc.value.path == "entries[0].omnigent.ai:group.name"
    assert "22 display columns" in grp_exc.value.reason

    # One-line switch turned off: reported group.name > 20 columns is accepted,
    # while reported key > 20 columns remains rejected.
    monkeypatch.setattr(tb_models, "STRICT_REPORT_GROUP_NAME_WIDTH", False)
    lenient = _parse(
        _group(
            _task(
                "wide-grp-ok",
                **{
                    "omnigent.ai:group": {
                        "id": "tkb",
                        "name": "任务看板重设计第四步骤",
                    }
                },
            )
        )
    )
    assert lenient.tasks[0]["omnigent.ai:group"]["name"] == "任务看板重设计第四步骤"

    with pytest.raises(ReportError) as key_still_strict:
        _parse(_group(_task("wide-key-2", **{"omnigent.ai:key": "🚀" * 11})))
    assert key_still_strict.value.code == "too_wide"

    # Line breaks in key or group.name are rejected.
    with pytest.raises(ReportError) as nl_exc:
        _parse(_group(_task("nl-key", **{"omnigent.ai:key": "WEB\n12"})))
    assert nl_exc.value.code == "bad_value"
    assert nl_exc.value.status == 422


async def test_native_key_series_and_rename_api(
    api_client: httpx.AsyncClient,
    project_store: SqlAlchemyProjectStore,
) -> None:
    owner = "owner@example.test"
    proj_a = project_store.create("11111111111111111111111111111111", "Alpha", owner)
    proj_b = project_store.create("22222222222222222222222222222222", "Beta", owner)

    # Create native task with trimmed key and new series name.
    r1 = await api_client.post(
        "/v1/me/tasks/native",
        json={
            "title": "First task",
            "project": proj_a.id,
            "key": "  WEB-12  ",
            "series": "  网站改版  ",
        },
    )
    assert r1.status_code == 200, r1.text
    t1 = r1.json()
    assert t1["omnigent.ai:key"] == "WEB-12"
    assert t1["omnigent.ai:project"] == proj_a.id
    series_id = t1["omnigent.ai:group"]["id"]
    assert series_id
    assert t1["omnigent.ai:group"]["name"] == "网站改版"

    # Creating a second task in the same project with the same series name reuses series_id.
    r2 = await api_client.post(
        "/v1/me/tasks/native",
        json={
            "title": "Second task",
            "project": proj_a.id,
            "key": "发布-3",
            "series": "网站改版",
        },
    )
    assert r2.status_code == 200, r2.text
    t2 = r2.json()
    assert t2["omnigent.ai:group"] == {"id": series_id, "name": "网站改版"}

    # Unrelated item in another project with same series name gets its own scope.
    r_other = await api_client.post(
        "/v1/me/tasks/native",
        json={"title": "Other project task", "project": proj_b.id, "series": "网站改版"},
    )
    assert r_other.status_code == 200
    t_other = r_other.json()

    # Over-limit key or series returns 422 too_wide naming the field.
    bad_key = await api_client.post(
        "/v1/me/tasks/native",
        json={"title": "Too wide key", "project": proj_a.id, "key": "网站首页改版第二阶段-导航"},
    )
    assert bad_key.status_code == 422
    assert bad_key.json()["code"] == "too_wide"
    assert bad_key.json()["path"] == "omnigent.ai:key"

    bad_series = await api_client.post(
        "/v1/me/tasks/native",
        json={
            "title": "Too wide series",
            "project": proj_a.id,
            "series": "任务看板重设计第四步骤",
        },
    )
    assert bad_series.status_code == 422
    assert bad_series.json()["code"] == "too_wide"
    assert bad_series.json()["path"] == "omnigent.ai:group.name"

    # Rename native series in proj_a: updates t1 and t2, leaves t_other unchanged.
    ren = await api_client.patch(
        "/v1/me/tasks/native/series",
        json={"project": proj_a.id, "series_id": series_id, "name": "  首页改版  "},
    )
    assert ren.status_code == 200, ren.text
    assert ren.json() == {
        "project": proj_a.id,
        "series_id": series_id,
        "name": "首页改版",
        "updated": 2,
    }

    got_1 = (
        await api_client.get("/v1/me/tasks/item", params={"source": "native", "uid": t1["uid"]})
    ).json()
    got_2 = (
        await api_client.get("/v1/me/tasks/item", params={"source": "native", "uid": t2["uid"]})
    ).json()
    got_other = (
        await api_client.get(
            "/v1/me/tasks/item", params={"source": "native", "uid": t_other["uid"]}
        )
    ).json()
    assert got_1["omnigent.ai:group"] == {"id": series_id, "name": "首页改版"}
    assert got_2["omnigent.ai:group"] == {"id": series_id, "name": "首页改版"}
    assert got_other["omnigent.ai:group"]["name"] == "网站改版"

    # New task using renamed series name reuses the same series_id.
    r3 = await api_client.post(
        "/v1/me/tasks/native",
        json={"title": "Third task", "project": proj_a.id, "series": "首页改版"},
    )
    assert r3.status_code == 200
    assert r3.json()["omnigent.ai:group"] == {"id": series_id, "name": "首页改版"}

    # Rename over 20 columns returns 422 too_wide.
    bad_ren = await api_client.patch(
        "/v1/me/tasks/native/series",
        json={"project": proj_a.id, "series_id": series_id, "name": "a" * 21},
    )
    assert bad_ren.status_code == 422
    assert bad_ren.json()["code"] == "too_wide"
    assert bad_ren.json()["path"] == "name"

    # Rename unknown series returns 404.
    missing_ren = await api_client.patch(
        "/v1/me/tasks/native/series",
        json={"project": proj_a.id, "series_id": "no-such-series", "name": "Valid"},
    )
    assert missing_ren.status_code == 404


def test_native_series_rename_cost_bounded_by_series(
    db_uri: str,
    store: TaskBoardStore,
) -> None:
    owner = "cost-owner@example.test"
    proj_id = "33333333333333333333333333333333"
    engine = get_or_create_engine(db_uri)
    now_ts = NOW.timestamp()

    # Create 3 native items in target series.
    for i in range(3):
        store.native_create(
            owner,
            f"user:{owner}",
            {
                "title": f"Target {i}",
                "project": proj_id,
                "group": {"id": "target-ser", "name": "Target Series"},
            },
        )

    def _seed_unrelated(start_idx: int, count: int) -> None:
        batch = []
        for idx in range(start_idx, start_idx + count):
            gid = f"other-{idx % 40}"
            batch.append(
                {
                    "workspace_id": 0,
                    "owner_id": owner,
                    "source_id": "native",
                    "uid": f"unrelated-{idx}",
                    "body": {
                        "@type": "Task",
                        "uid": f"unrelated-{idx}",
                        "updated": STAMP,
                        "title": f"Unrelated {idx}",
                        "progress": "needs-action",
                        "sequence": 0,
                        "omnigent.ai:project": proj_id,
                        "omnigent.ai:group": {"id": gid, "name": f"Other {idx % 40}"},
                    },
                    "progress": "needs-action",
                    "group_id": gid,
                    "project_key": proj_id,
                    "source_updated": now_ts,
                    "sequence": 0,
                    "closed_at": None,
                    "closed_seen_at": None,
                    "closed_key": None,
                    "planned_key": None,
                    "key_text": "",
                    "changed_at": now_ts,
                    "gone_at": None,
                }
            )
        with engine.begin() as conn:
            conn.execute(sa.insert(SqlTaskBoardItem), batch)

    def _count_rename_statements(new_name: str) -> int:
        stmts = 0

        def _before(_conn, _cursor, _stmt, _params, _ctx, _many):
            nonlocal stmts
            stmts += 1

        event.listen(engine, "before_cursor_execute", _before)
        try:
            outcome = store.native_rename_series(
                owner,
                f"user:{owner}",
                "target-ser",
                new_name,
                project=proj_id,
            )
            assert outcome["updated"] == 3
        finally:
            event.remove(engine, "before_cursor_execute", _before)
        return stmts

    _seed_unrelated(0, 200)
    stmts_200 = _count_rename_statements("Target Renamed A")

    _seed_unrelated(200, 2000)
    stmts_2200 = _count_rename_statements("Target Renamed B")
    assert stmts_2200 == stmts_200

    # On PostgreSQL, confirm the series rename SELECT uses the composite index (no Seq Scan).
    if engine.dialect.name == "postgresql":
        with engine.connect() as conn:
            conn.execute(sa.text("ANALYZE task_board_items"))
            plan_json = conn.execute(
                sa.text(
                    "EXPLAIN (ANALYZE, FORMAT JSON) "
                    "SELECT uid FROM task_board_items "
                    "WHERE workspace_id = 0 AND owner_id = :owner "
                    "AND source_id = 'native' AND project_key = :proj AND group_id = :gid"
                ),
                {"owner": owner, "proj": proj_id, "gid": "target-ser"},
            ).scalar()
        plan_list = json.loads(plan_json) if isinstance(plan_json, str) else plan_json
        nodes: list[str] = []
        _collect_plan_nodes(plan_list[0]["Plan"], nodes)
        assert "Seq Scan" not in nodes, f"Unexpected Seq Scan in plan: {nodes}"
        assert any("Index" in n for n in nodes), f"Expected index scan in plan: {nodes}"
