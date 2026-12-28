"""Exercise work assignments through the bound runner and the shared journal."""

from unittest.mock import patch

import httpx
from fastapi import FastAPI

from omnigent.db.db_models import SqlTaskBoardItem, SqlTaskBoardSource
from omnigent.stores.task_board_store import TaskBoardStore
from tests.server.integration.test_session_journal_routes import (
    ALICE,
    BOB,
    _headers,
    _runner,
    _session,
    _write,
    app,
    client,
)

__all__ = ["app", "client"]


async def test_group_completion_clock_survives_relinks_until_reopened(
    client: httpx.AsyncClient, db_uri: str
) -> None:
    sid = _session(db_uri)
    url = f"/v1/sessions/{sid}/journal"
    headers = _runner(sid)
    plan = _write("plan", {"name": "Build", "steps": [{"id": "a", "name": "A"}]}, "plan")
    base = (await client.post(url, headers=headers, json=plan)).json()["id"]
    op = {
        "op": "create",
        "project_id": "tools",
        "series_id": "build",
        "title": "A",
        "outcome": "Built",
        "steps": ["a"],
    }
    edit = _write("plan", {"require_plan_id": base, "work_ops": [op]}, "group")
    assert (await client.post(url, headers=headers, json=edit)).status_code == 200
    for hour, status in enumerate(("done", "done", "done", "started", "done")):
        stamp = 1_800_000_000 + hour * 49 * 3600
        content = {"status": status, "text": "Update", "linked_sessions": []}
        with patch("omnigent.stores.session_journal_store.now_epoch", return_value=stamp):
            response = await client.post(
                url, headers=headers, json=_write("status", content, str(hour), step="a")
            )
        assert response.status_code == 200
        detail = (await client.get(url + "/work-blocks", headers=_headers())).json()["items"][0][
            "step_details"
        ][0]
        assert detail["updated_at"] == stamp
        if hour in (1, 2):
            assert (
                detail["completed_at"]
                == response.json()["content"]["work_completed_at"]
                == 1_800_000_000
            )
        else:
            assert "completed_at" not in detail


async def test_work_blocks_require_owner_and_keep_stream_public(
    client: httpx.AsyncClient, db_uri: str
) -> None:
    sid = _session(db_uri)
    child = _session(db_uri, parent_conversation_id=sid)
    outsider = _session(db_uri, owner=BOB)
    foreign_child = _session(db_uri, parent_conversation_id=sid, owner=BOB)
    url = f"/v1/sessions/{sid}/journal"
    read_url = f"{url}/work-blocks"
    plan = _write("plan", {"name": "Build", "steps": [{"id": "a", "name": "A"}]}, "one")
    first = await client.post(url, headers=_runner(sid), json=plan)
    assert first.status_code == 200
    ops = [
        {
            "op": "create",
            "project_id": "example",
            "series_id": "build",
            "title": title,
            "outcome": "Checked",
            "steps": ["a"] if title == "A" else [],
        }
        for title in ("A", "B")
    ]
    request = _write("plan", {"require_plan_id": first.json()["id"], "work_ops": ops}, "two")
    assert (await client.post(url, headers=_runner(child), json=request)).status_code == 403
    grouped = await client.post(url, headers=_runner(sid), json=request)
    assert grouped.status_code == 200, grouped.text
    assert "work_request" not in grouped.text
    first_page = (await client.get(read_url, headers=_headers(ALICE), params={"limit": 1})).json()
    assert first_page["revision"] == grouped.json()["id"]
    assert first_page["lineage_id"] == first.json()["id"]
    assert [item["title"] for item in first_page["items"]] == ["A"]
    key = first_page["items"][0]["block_id"]
    page = await client.get(
        read_url, headers=_headers(ALICE), params={"after": first_page["next"]}
    )
    assert [item["title"] for item in page.json()["items"]] == ["B"]
    unchanged = await client.get(
        read_url, headers=_headers(ALICE), params={"after": page.json()["cursor"]}
    )
    assert unchanged.json()["items"] == []
    status = await client.post(
        url, headers=_runner(sid), json=_write("status", {"status": "started"}, "begin", step="a")
    )
    assert status.status_code == 200
    delta = await client.get(
        read_url, headers=_headers(ALICE), params={"after": page.json()["cursor"]}
    )
    assert [(item["title"], item["state"]) for item in delta.json()["items"]] == [("A", "started")]
    assert (await client.get(read_url, headers=_headers(BOB))).status_code in (403, 404)
    for target, expected in ((outsider, 404), (foreign_child, 404), (child, 200)):
        body = _write(
            "plan",
            {
                "require_plan_id": grouped.json()["id"],
                "work_ops": [{"op": "transfer", "block_id": key, "owner_session": target}],
            },
            "transfer",
        )
        result = await client.post(url, headers=_runner(sid), json=body)
        assert result.status_code == expected, result.text
        assert target not in result.text
    stale = await client.get(
        read_url, headers=_headers(ALICE), params={"after": first_page["next"]}
    )
    assert stale.json()["reset_required"]
    owner = (await client.get(read_url, headers=_headers(ALICE), params={"block_id": key})).json()
    assert owner["items"][0]["owner_session"] == child
    assert owner["items"][0]["owner_epoch"] == 2
    assert child not in (await client.get(url, headers=_headers(ALICE))).text


async def test_work_reference_loss_resets_snapshot_without_disclosing_the_target(
    app: FastAPI, client: httpx.AsyncClient, db_uri: str
) -> None:
    sid = _session(db_uri)
    url = f"/v1/sessions/{sid}/journal"
    read_url = f"{url}/work-blocks"
    board = TaskBoardStore(db_uri)
    app.state.task_board_store = board
    source, uid = "kit2-west", "A01@west"
    with board._writes("seed") as session:
        session.add(SqlTaskBoardSource(owner_id=ALICE, source_id=source, created_at=10, issues=[]))
        session.add(
            SqlTaskBoardItem(
                owner_id=ALICE,
                source_id=source,
                uid=uid,
                body={},
                progress="completed",
                changed_at=10,
                source_updated=10,
                sequence=1,
            )
        )
    plan = _write(
        "plan",
        {
            "name": "P",
            "steps": [{"id": "a", "name": "A"}, {"id": "b", "name": "B", "depends_on": ["a"]}],
        },
        "one",
    )
    base = (await client.post(url, headers=_runner(sid), json=plan)).json()["id"]
    ref = {"source_id": source, "uid": uid}
    ops = [
        {
            "op": "create",
            "project_id": "tools",
            "series_id": "build",
            "title": "A",
            "outcome": "Built",
            "steps": ["a"],
            "task_refs": [ref],
        }
    ]
    req = _write("plan", {"require_plan_id": base, "work_ops": ops}, "bind")
    result = await client.post(url, headers=_runner(sid), json=req)
    assert result.status_code == 200, result.text
    assert uid not in result.text
    before = (await client.get(read_url, headers=_headers(ALICE))).json()
    assert before["ungrouped"][0]["waiting_on"] == ["a"]
    status = _write(
        "status",
        {"status": "done", "text": "Built", "result_plan_id": result.json()["id"]},
        "done",
        step="a",
    )
    assert (await client.post(url, headers=_runner(sid), json=status)).status_code == 200
    initial = (await client.get(read_url, headers=_headers(ALICE))).json()
    change = (
        await client.get(read_url, headers=_headers(ALICE), params={"after": before["cursor"]})
    ).json()
    assert not change.get("reset_required")
    assert change["ungrouped"] == initial["ungrouped"]
    assert change["items"] == initial["items"]
    assert initial["items"][0]["state"] == "done"
    assert [(step["id"], step["waiting_on"]) for step in initial["ungrouped"]] == [("b", [])]
    for hidden in (True, False):
        with board._writes("toggle") as session:
            row = (
                session.query(SqlTaskBoardSource).filter_by(owner_id=ALICE, source_id=source).one()
            )
            row.snapshot_state = {"shadow": hidden}
        if hidden:
            delta = await client.get(
                read_url, headers=_headers(ALICE), params={"after": initial["cursor"]}
            )
            assert delta.json() == {"reset_required": True, "items": []}
        page = await client.get(read_url, headers=_headers(ALICE))
        assert (uid in page.text) is not hidden
        assert (source in page.text) is not hidden
        assert page.json()["items"][0]["state"] == ("unverified" if hidden else "done")
