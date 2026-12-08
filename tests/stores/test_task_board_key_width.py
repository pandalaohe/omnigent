"""Width validation, report strictness switch, native series rename, and cost proofs (S4)."""

from __future__ import annotations

import json
import re
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from sqlalchemy import event

from omnigent.db.db_models import SqlTaskBoardItem, SqlTaskBoardScopeCount, SqlTaskBoardSource
from omnigent.db.utils import get_or_create_engine
from omnigent.errors import OmnigentError
from omnigent.server.auth import UnifiedAuthProvider
from omnigent.server.routes.task_board import create_task_board_router
from omnigent.server.task_board import display_width as tb_width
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
from omnigent.tools.builtins.task_board import validate_task_arguments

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
        ("a" * 19 + "🟠", 21),
        ("😀abc", 5),
        ("e\u0301", 1),
    ],
)
def test_display_width_table(text: str, expected: int) -> None:
    assert MAX_DISPLAY_COLUMNS == 20
    assert display_width(text) == expected


def test_display_width_table_matches_web_ts() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    ts_text = (repo_root / "web/src/pages/taskBoard/taskBoardWidth.ts").read_text(encoding="utf-8")
    ver_match = re.search(r'DISPLAY_WIDTH_UNICODE_VERSION\s*=\s*"([^"]+)"', ts_text)
    assert ver_match is not None
    assert ver_match.group(1) == tb_width.DISPLAY_WIDTH_UNICODE_VERSION

    def _extract_ranges(name: str) -> tuple[tuple[int, int], ...]:
        block = re.search(rf"export const {name}[^=]*=\s*\[(.*?)\];", ts_text, re.DOTALL)
        assert block is not None, f"Missing {name} in taskBoardWidth.ts"
        pairs = re.findall(
            r"\[\s*(0x[0-9a-fA-F]+|\d+)\s*,\s*(0x[0-9a-fA-F]+|\d+)\s*\]",
            block.group(1),
        )
        return tuple((int(lo, 0), int(hi, 0)) for lo, hi in pairs)

    assert _extract_ranges("ZERO_WIDTH_RANGES") == tb_width.ZERO_WIDTH_RANGES
    assert _extract_ranges("WIDE_RANGES") == tb_width.WIDE_RANGES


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

    # Report parsing measures the retained value (untrimmed whitespace counts toward 20 cols).
    with pytest.raises(ReportError) as ws_key_exc:
        _parse(_group(_task("ws-key", **{"omnigent.ai:key": "A" + " " * 21})))
    assert ws_key_exc.value.code == "too_wide"
    assert ws_key_exc.value.status == 422
    assert ws_key_exc.value.path == "entries[0].omnigent.ai:key"

    with pytest.raises(ReportError) as ws_grp_exc:
        _parse(
            _group(
                _task(
                    "ws-grp",
                    **{"omnigent.ai:group": {"id": "ws", "name": "A" + " " * 21}},
                )
            )
        )
    assert ws_grp_exc.value.code == "too_wide"
    assert ws_grp_exc.value.status == 422
    assert ws_grp_exc.value.path == "entries[0].omnigent.ai:group.name"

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

    # Line breaks and C1 control chars in key or group.name are rejected.
    with pytest.raises(ReportError) as nl_exc:
        _parse(_group(_task("nl-key", **{"omnigent.ai:key": "WEB\n12"})))
    assert nl_exc.value.code == "bad_value"
    assert nl_exc.value.status == 422
    with pytest.raises(ReportError) as c1_exc:
        _parse(_group(_task("c1-key", **{"omnigent.ai:key": "WEB\u008512"})))
    assert c1_exc.value.code == "bad_value"
    assert c1_exc.value.status == 422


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

    # Stale create payload carrying the old cached name cannot undo the rename.
    r_stale = await api_client.post(
        "/v1/me/tasks/native",
        json={
            "title": "Stale picker task",
            "project": proj_a.id,
            "group": {"id": series_id, "name": "网站改版"},
        },
    )
    assert r_stale.status_code == 200, r_stale.text
    assert r_stale.json()["omnigent.ai:group"] == {"id": series_id, "name": "首页改版"}

    # Picking existing series by id alone resolves the canonical renamed name.
    r_by_id = await api_client.post(
        "/v1/me/tasks/native",
        json={"title": "Id-only picker task", "project": proj_a.id, "group": {"id": series_id}},
    )
    assert r_by_id.status_code == 200, r_by_id.text
    assert r_by_id.json()["omnigent.ai:group"] == {"id": series_id, "name": "首页改版"}

    # New task using renamed series name still reuses the same series_id.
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

    # Cross-owner rename is denied (404) and leaves owner's items untouched.
    other_owner_ren = await api_client.patch(
        "/v1/me/tasks/native/series",
        headers={"X-Forwarded-Email": "other@example.test"},
        json={"project": proj_a.id, "series_id": series_id, "name": "Hijacked"},
    )
    assert other_owner_ren.status_code == 404
    still_ok = (
        await api_client.get("/v1/me/tasks/item", params={"source": "native", "uid": t1["uid"]})
    ).json()
    assert still_ok["omnigent.ai:group"] == {"id": series_id, "name": "首页改版"}

    # Cross-origin rename is rejected with 403.
    evil_origin_ren = await api_client.patch(
        "/v1/me/tasks/native/series",
        headers={"Origin": "https://evil.example"},
        json={"project": proj_a.id, "series_id": series_id, "name": "Cross Origin"},
    )
    assert evil_origin_ren.status_code == 403

    # Creating a task in a series with NO project selected succeeds (new and existing).
    no_proj_new = await api_client.post(
        "/v1/me/tasks/native",
        json={"title": "Unassigned series task", "series": "无项目系列"},
    )
    assert no_proj_new.status_code == 200, no_proj_new.text
    no_proj_sid = no_proj_new.json()["omnigent.ai:group"]["id"]
    no_proj_existing = await api_client.post(
        "/v1/me/tasks/native",
        json={
            "title": "Unassigned existing series task",
            "project": None,
            "group": {"id": no_proj_sid},
        },
    )
    assert no_proj_existing.status_code == 200, no_proj_existing.text
    assert no_proj_existing.json()["omnigent.ai:group"] == {
        "id": no_proj_sid,
        "name": "无项目系列",
    }

    # Moving a task via project-only PATCH adopts destination project's renamed series name.
    pa_design = await api_client.post(
        "/v1/me/tasks/native",
        json={"title": "Alpha design", "project": proj_a.id, "series": "Design"},
    )
    pb_design = await api_client.post(
        "/v1/me/tasks/native",
        json={"title": "Beta design", "project": proj_b.id, "series": "Design"},
    )
    assert pa_design.status_code == 200 and pb_design.status_code == 200
    pb_ren = await api_client.patch(
        "/v1/me/tasks/native/series",
        json={"project": proj_b.id, "series_id": "design", "name": "Delivery"},
    )
    assert pb_ren.status_code == 200
    moved = await api_client.patch(
        "/v1/me/tasks/native",
        params={"uid": pa_design.json()["uid"]},
        json={"project": proj_b.id},
    )
    assert moved.status_code == 200, moved.text
    assert moved.json()["omnigent.ai:group"] == {"id": "design", "name": "Delivery"}

    # Code-point cap (64 chars) is aligned across route, rename, and sys_task tool.
    combining_65 = "A" + "\u0301" * 64
    assert display_width(combining_65) == 1
    bad_cp_create = await api_client.post(
        "/v1/me/tasks/native",
        json={"title": "Combining key", "project": proj_a.id, "key": combining_65},
    )
    assert bad_cp_create.status_code == 422
    bad_cp_ren = await api_client.patch(
        "/v1/me/tasks/native/series",
        json={"project": proj_a.id, "series_id": series_id, "name": combining_65},
    )
    assert bad_cp_ren.status_code == 422
    with pytest.raises(ValueError, match="within 64"):
        validate_task_arguments({"action": "create", "title": "x", "key": combining_65})


def test_legacy_custom_id_backfill_and_session_fence_on_rename(db_uri: str) -> None:
    owner = "fence-owner@example.test"
    proj_id = "55555555555555555555555555555555"
    now_ts = NOW.timestamp()
    engine = get_or_create_engine(db_uri)

    # Seed a legacy pre-S4 native source lacking series_aliases and an uncatalogued custom ID.
    with engine.begin() as conn:
        conn.execute(
            sa.insert(SqlTaskBoardSource),
            [
                {
                    "workspace_id": 0,
                    "owner_id": owner,
                    "source_id": "native",
                    "created_at": now_ts,
                    "issues": [],
                    "snapshot_state": {"native": True},
                }
            ],
        )
        conn.execute(
            sa.insert(SqlTaskBoardItem),
            [
                {
                    "workspace_id": 0,
                    "owner_id": owner,
                    "source_id": "native",
                    "uid": "legacy-custom-1",
                    "body": {
                        "@type": "Task",
                        "uid": "legacy-custom-1",
                        "created": STAMP,
                        "updated": STAMP,
                        "title": "Legacy custom series",
                        "progress": "needs-action",
                        "sequence": 0,
                        "omnigent.ai:project": proj_id,
                        "omnigent.ai:group": {"id": "legacy-42", "name": "Design"},
                    },
                    "progress": "needs-action",
                    "group_id": "legacy-42",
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
            ],
        )

    store = TaskBoardStore(db_uri)
    created = store.native_create(
        owner,
        f"user:{owner}",
        {"title": "Follow-up design", "project": proj_id, "series": "Design"},
    )
    assert created["omnigent.ai:group"] == {"id": "legacy-42", "name": "Design"}

    # A rejecting session fence must block native_rename_series at commit just like native_update.
    @contextmanager
    def _rejecting_fence(_session: Any, _session_id: str):
        raise ReportError("session_archived", "actor", "Session archived", status=409)
        yield False

    fenced_store = TaskBoardStore(db_uri)
    fenced_store.session_fence = _rejecting_fence
    with pytest.raises(ReportError) as fence_exc:
        fenced_store.native_rename_series(
            owner,
            "session:dead-session",
            "legacy-42",
            "Blocked Rename",
            project=proj_id,
        )
    assert fence_exc.value.code == "session_archived"
    item = store.get_item(owner, "native", "legacy-custom-1")
    assert item is not None
    assert item["omnigent.ai:group"] == {"id": "legacy-42", "name": "Design"}


async def test_native_update_repairs_legacy_wide_fields_independently(
    db_uri: str,
    api_client: httpx.AsyncClient,
    project_store: SqlAlchemyProjectStore,
) -> None:
    owner = "owner@example.test"
    proj = project_store.create("44444444444444444444444444444444", "Legacy", owner)
    # Seed a valid native item first so the native source exists, then write legacy wide fields.
    seed = await api_client.post("/v1/me/tasks/native", json={"title": "Seed", "project": proj.id})
    assert seed.status_code == 200
    engine = get_or_create_engine(db_uri)
    now_ts = NOW.timestamp()
    wide_key = "a" * 21
    wide_series = "任务看板重设计第四步骤"

    def _insert_legacy(uid: str) -> None:
        with engine.begin() as conn:
            conn.execute(
                sa.insert(SqlTaskBoardItem),
                [
                    {
                        "workspace_id": 0,
                        "owner_id": owner,
                        "source_id": "native",
                        "uid": uid,
                        "body": {
                            "@type": "Task",
                            "uid": uid,
                            "created": STAMP,
                            "updated": STAMP,
                            "title": "Legacy wide item",
                            "progress": "needs-action",
                            "sequence": 0,
                            "omnigent.ai:project": proj.id,
                            "omnigent.ai:key": wide_key,
                            "omnigent.ai:group": {"id": "legacy-ser", "name": wide_series},
                        },
                        "progress": "needs-action",
                        "group_id": "legacy-ser",
                        "project_key": proj.id,
                        "source_updated": now_ts,
                        "sequence": 0,
                        "closed_at": None,
                        "closed_seen_at": None,
                        "closed_key": None,
                        "planned_key": None,
                        "key_text": wide_key,
                        "changed_at": now_ts,
                        "gone_at": None,
                    }
                ],
            )

    _insert_legacy("legacy-1")
    _insert_legacy("legacy-2")

    # Repairing series alone succeeds even though the untouched key is 21 cols.
    fix_series = await api_client.patch(
        "/v1/me/tasks/native",
        params={"uid": "legacy-1"},
        json={"series": "短系列"},
    )
    assert fix_series.status_code == 200, fix_series.text
    assert fix_series.json()["omnigent.ai:group"]["name"] == "短系列"
    assert fix_series.json()["omnigent.ai:key"] == wide_key

    # Repairing key alone succeeds even though the untouched series name is 22 cols.
    fix_key = await api_client.patch(
        "/v1/me/tasks/native",
        params={"uid": "legacy-2"},
        json={"key": "FIX-2"},
    )
    assert fix_key.status_code == 200, fix_key.text
    assert fix_key.json()["omnigent.ai:key"] == "FIX-2"
    assert fix_key.json()["omnigent.ai:group"]["name"] == wide_series

    # Editing title alone succeeds on an item with a legacy wide field.
    fix_title = await api_client.patch(
        "/v1/me/tasks/native",
        params={"uid": "legacy-2"},
        json={"title": "Updated legacy title"},
    )
    assert fix_title.status_code == 200, fix_title.text


def test_native_create_and_series_rename_cost_bounded(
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

    def _seed_unrelated(start_idx: int, count: int, group_start: int, group_count: int) -> None:
        batch = []
        scope_counts: dict[str, int] = {}
        for idx in range(start_idx, start_idx + count):
            gid = f"other-{group_start + (idx % group_count)}"
            scope_counts[gid] = scope_counts.get(gid, 0) + 1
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
                        "omnigent.ai:group": {"id": gid, "name": f"Other {gid}"},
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
        scope_rows = [
            {
                "workspace_id": 0,
                "owner_id": owner,
                "project_key": proj_id,
                "group_id": gid,
                "open_n": cnt,
            }
            for gid, cnt in scope_counts.items()
        ]
        with engine.begin() as conn:
            conn.execute(sa.insert(SqlTaskBoardItem), batch)
            conn.execute(sa.insert(SqlTaskBoardScopeCount), scope_rows)

    def _measure_sql(fn) -> tuple[int, list[str]]:
        sqls: list[str] = []

        def _before(_conn, _cursor, stmt, _params, _ctx, _many):
            sqls.append(stmt)

        event.listen(engine, "before_cursor_execute", _before)
        try:
            fn()
        finally:
            event.remove(engine, "before_cursor_execute", _before)
        return len(sqls), sqls

    def _run_rename(new_name: str) -> None:
        outcome = store.native_rename_series(
            owner,
            f"user:{owner}",
            "target-ser",
            new_name,
            project=proj_id,
        )
        assert outcome["updated"] == 3

    def _run_create(tag: str) -> None:
        created = store.native_create(
            owner,
            f"user:{owner}",
            {
                "title": f"Fresh {tag}",
                "project": proj_id,
                "series": f"Fresh Series {tag}",
            },
        )
        assert created["omnigent.ai:group"]["name"] == f"Fresh Series {tag}"

    _seed_unrelated(0, 200, group_start=0, group_count=40)
    create_200, create_sql_200 = _measure_sql(lambda: _run_create("A"))
    rename_200, _ = _measure_sql(lambda: _run_rename("Target Renamed A"))

    # Grow unrelated rows 11x (200 -> 2,200) and uncatalogued groups in the project (40 -> 200).
    _seed_unrelated(200, 2000, group_start=40, group_count=160)
    create_2200, create_sql_2200 = _measure_sql(lambda: _run_create("B"))
    rename_2200, _ = _measure_sql(lambda: _run_rename("Target Renamed B"))

    assert create_2200 == create_200
    assert rename_2200 == rename_200
    # Native create must not issue an owner-wide COUNT(*) scan over task_board_items.
    assert not any(
        "count(" in s.lower() and "task_board_items" in s.lower() for s in create_sql_200
    ), f"Unexpected COUNT(*) scan on native_create: {create_sql_200}"
    assert not any(
        "count(" in s.lower() and "task_board_items" in s.lower() for s in create_sql_2200
    ), f"Unexpected COUNT(*) scan on native_create: {create_sql_2200}"

    # Verify default-ID series in another project do not bloat rename snapshot_state payload.
    other_proj = "66666666666666666666666666666666"

    def _snapshot_state_bytes() -> int:
        with engine.connect() as conn:
            val = conn.execute(
                sa.select(SqlTaskBoardSource.snapshot_state).where(
                    SqlTaskBoardSource.workspace_id == 0,
                    SqlTaskBoardSource.owner_id == owner,
                    SqlTaskBoardSource.source_id == "native",
                )
            ).scalar()
        return len(json.dumps(val))

    for i in range(5):
        store.native_create(
            owner,
            f"user:{owner}",
            {"title": f"Cat {i}", "project": other_proj, "series": f"Other Series {i}"},
        )
    bytes_small = _snapshot_state_bytes()
    for i in range(5, 35):
        store.native_create(
            owner,
            f"user:{owner}",
            {"title": f"Cat {i}", "project": other_proj, "series": f"Other Series {i}"},
        )
    bytes_grown = _snapshot_state_bytes()
    assert bytes_grown == bytes_small

    # Legacy owner already at quota: first rejection backfills item_count; second avoids COUNT(*).
    quota_owner = "quota-legacy@example.test"
    with engine.begin() as conn:
        conn.execute(
            sa.insert(SqlTaskBoardSource),
            [
                {
                    "workspace_id": 0,
                    "owner_id": quota_owner,
                    "source_id": "native",
                    "created_at": now_ts,
                    "issues": [],
                    "snapshot_state": {"native": True},
                }
            ],
        )
        conn.execute(
            sa.insert(SqlTaskBoardItem),
            [
                {
                    "workspace_id": 0,
                    "owner_id": quota_owner,
                    "source_id": "native",
                    "uid": f"q-{i}",
                    "body": {
                        "@type": "Task",
                        "uid": f"q-{i}",
                        "updated": STAMP,
                        "title": f"Q {i}",
                        "progress": "needs-action",
                        "sequence": 0,
                    },
                    "progress": "needs-action",
                    "group_id": "",
                    "project_key": "",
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
                for i in range(2)
            ],
        )
    capped_store = TaskBoardStore(db_uri, limits=TaskBoardLimits(max_entries=2))
    with pytest.raises(ReportError) as q1:
        capped_store.native_create(quota_owner, f"user:{quota_owner}", {"title": "Over 1"})
    assert q1.value.code == "item_limit"

    def _reject_again() -> None:
        with pytest.raises(ReportError) as q2:
            capped_store.native_create(quota_owner, f"user:{quota_owner}", {"title": "Over 2"})
        assert q2.value.code == "item_limit"

    _, quota_sqls = _measure_sql(_reject_again)
    assert not any(
        "count(" in s.lower() and "task_board_items" in s.lower() for s in quota_sqls
    ), f"Repeated COUNT(*) scan on rejected create: {quota_sqls}"

    # On PostgreSQL, EXPLAIN ANALYZE the exact rename SELECT ... FOR UPDATE query.
    if engine.dialect.name == "postgresql":
        rename_stmt = (
            sa.select(SqlTaskBoardItem)
            .where(
                SqlTaskBoardItem.workspace_id == 0,
                SqlTaskBoardItem.owner_id == owner,
                SqlTaskBoardItem.source_id == "native",
                SqlTaskBoardItem.project_key == proj_id,
                SqlTaskBoardItem.group_id == "target-ser",
            )
            .with_for_update()
        )
        compiled = rename_stmt.compile(
            dialect=engine.dialect, compile_kwargs={"literal_binds": True}
        )
        with engine.connect() as conn:
            conn.execute(sa.text("ANALYZE task_board_items"))
            plan_json = conn.execute(
                sa.text(f"EXPLAIN (ANALYZE, FORMAT JSON) {compiled}")
            ).scalar()
        plan_list = json.loads(plan_json) if isinstance(plan_json, str) else plan_json
        root_plan = plan_list[0]["Plan"]
        nodes: list[str] = []
        _collect_plan_nodes(root_plan, nodes)
        assert "Seq Scan" not in nodes, f"Unexpected Seq Scan in plan: {nodes}"
        assert any("Index" in n for n in nodes), f"Expected index scan in plan: {nodes}"
        assert root_plan["Actual Rows"] == 3, f"Expected 3 rows read, got: {root_plan}"
