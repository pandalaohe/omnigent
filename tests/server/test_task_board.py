"""Exercise the report boundary against the actual store, not an in-memory substitute."""

from __future__ import annotations

import json
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import jsonschema
import pytest
from fastapi import FastAPI
from sqlalchemy import event, select, update

from omnigent.db.db_models import (
    SqlTaskBoardHistory,
    SqlTaskBoardItem,
    SqlTaskBoardSource,
    workspace_scope,
)
from omnigent.db.utils import get_or_create_engine
from omnigent.server.auth import UnifiedAuthProvider
from omnigent.server.routes.task_board import create_task_board_router
from omnigent.server.task_board.models import ReportError, TaskBoardLimits, parse_report, utc_text
from omnigent.stores.task_board_attention_store import AttentionStore
from omnigent.stores.task_board_store import ItemQuery, TaskBoardStore

STAMP = "2026-11-06T06:30:00Z"
NOW = datetime(2026, 11, 6, 7, tzinfo=UTC)


def task(uid="eng-1", **changes):
    return {"@type": "Task", "uid": uid, "updated": STAMP, "title": "Retry uploads", **changes}


def group(*tasks, **changes):
    return {
        "@type": "Group",
        "uid": "example-feed",
        "updated": STAMP,
        "entries": list(tasks),
        **changes,
    }


def parse(value):
    return parse_report(
        json.dumps(value).encode(), "application/jscalendar+json", TaskBoardLimits()
    )


@pytest.fixture
def store(db_uri):
    return TaskBoardStore(db_uri)


@pytest.fixture
async def board_client(store):
    app = FastAPI()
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
        headers={"X-Forwarded-Email": "owner@example.com"},
    ) as client:
        yield client


@pytest.mark.parametrize("fraction", ["0", "090", "100", "0000000"])
async def test_query_accepts_iso_fraction_with_trailing_zero(board_client, fraction):
    response = await board_client.get(
        "/v1/me/tasks", params={"changed_after": f"2026-11-06T06:30:00.{fraction}Z"}
    )
    assert response.status_code == 200


async def test_native_source_is_reserved(board_client, store):
    response = await board_client.put(
        "/v1/me/tasks/sources/native",
        content=b"invalid JSON",
        headers={"Content-Type": "application/jscalendar+json"},
    )
    assert response.status_code == 409
    assert store.list_sources("owner@example.com") == []
    assert (await board_client.delete("/v1/me/tasks/sources/native")).status_code == 409


def test_native_task_lifecycle_and_refresh(store):
    item = store.native_create("owner", "user:owner", {"title": "Write tests"})
    uid = item["uid"]
    assert uid.startswith("n-") and len(uid) == 28
    assert item["sequence"] == 0
    assert item["progress"] == "needs-action"
    first_write = store.list_sources("owner")[0]["last_write"]
    edited = store.native_patch("owner", "user:owner", uid, {"title": "Review tests"}, 0)
    assert edited["sequence"] == 1
    with pytest.raises(ReportError):
        store.native_patch("owner", "user:owner", uid, {"title": "Stale"}, 0)
    store.native_comment("owner", "user:owner", uid, "Checked")
    store.native_close("owner", "user:owner", uid, "done")
    assert store.get_item("owner", "native", uid)["progress"] == "completed"
    assert store.get_item("different", "native", uid) is None
    store.native_reopen("owner", "user:owner", uid)
    restored = store.get_item("owner", "native", uid)
    assert restored["progress"] == "in-process"
    assert [entry["kind"] for entry in restored["omnigent.ai:history"]] == [
        "created",
        "field",
        "comment",
        "closed",
        "reopened",
    ]
    assert store.list_sources("owner")[0]["last_write"] != first_write


async def test_native_attention_rest_roundtrip(board_client, store):
    created = await board_client.post("/v1/me/tasks/native", json={"title": "Test it"})
    assert created.status_code == 200
    uid = created.json()["uid"]
    ref = f"native/{uid}"
    attention = (await board_client.get("/v1/me/tasks/attention/item", params={"ref": ref})).json()
    assert attention["watch"] is True and attention["watch_reason"] == "created"
    added = await board_client.post(
        "/v1/me/tasks/attention/checklist", params={"ref": ref}, json={"text": "Check output"}
    )
    assert added.status_code == 200
    line = added.json()["checklist"][0]["id"]
    refused = await board_client.post(
        "/v1/me/tasks/native/close", params={"uid": uid}, json={"disposition": "done"}
    )
    assert refused.status_code == 409
    assert refused.json()["code"] == "checklist_incomplete"
    closed = await board_client.post(
        "/v1/me/tasks/native/close",
        params={"uid": uid},
        json={"disposition": "done", "reason": "Deferred"},
    )
    assert closed.json()["progress"] == "completed"
    listed = await board_client.get("/v1/me/tasks/attention", params={"filter": "closed_unticked"})
    assert [row["ref"] for row in listed.json()["items"]] == [ref]
    ticked = await board_client.patch(
        "/v1/me/tasks/attention/checklist",
        params={"ref": ref, "line": line},
        json={"done": True, "evidence": "Verified"},
    )
    assert ticked.status_code == 200
    assert ticked.json()["checklist"][0]["evidence"] == "Verified"
    assert (await board_client.get("/v1/me/tasks/attention/item", params={"ref": ref})).json()[
        "events"
    ][-2]["kind"] == "close_reason"


def test_attention_survives_gone_and_isolated_by_workspace(store, db_uri):
    attention = AttentionStore(db_uri, board=store)
    store.write("owner", "feed", parse(task("One")), NOW)
    attention.set("owner", "user:owner", "feed/One", star=1, pinned_note="Watch this")
    store.write(
        "owner",
        "feed",
        parse(group(**{"omnigent.ai:complete": "all"})),
        NOW + timedelta(minutes=1),
    )
    listed = attention.list("owner", "starred")
    assert listed["items"][0]["gone"] is True
    assert listed["items"][0]["pinned_note"] == "Watch this"
    assert attention.get("other", "feed/One")["star"] == 0
    with workspace_scope(42):
        assert attention.get("owner", "feed/One")["star"] == 0
    store.write("owner", "feed", parse(task("One")), NOW + timedelta(minutes=2))
    assert attention.list("owner", "starred")["items"][0]["gone"] is False


def test_native_work_spans_close_on_owner_change_and_archive(store):
    actor = "session:one"
    item = store.native_create(
        "owner", actor, {"title": "Work", "owner": actor}, label="agent", host="host"
    )
    uid = item["uid"]
    store.native_comment("owner", actor, uid, "More")
    item = store.native_patch("owner", "user:owner", uid, {"owner": "session:two"})
    assert len(item["omnigent.ai:workedBy"]) == 1
    assert item["omnigent.ai:workedBy"][0]["to"]
    store.native_comment("owner", "session:two", uid, "New owner")
    assert store.close_worked_by("owner", {"two"}, NOW.timestamp()) == 1
    assert store.close_worked_by("owner", {"two"}, NOW.timestamp()) == 0
    archived = store.get_item("owner", "native", uid)
    assert archived["omnigent.ai:workedBy"][-1]["to"]
    assert archived["omnigent.ai:history"][-1]["field"] == "omnigent.ai:workedBy"


def test_native_work_span_uses_timestamp_order_within_one_second(store):
    item = store.native_create("owner", "session:one", {"title": "Work"})
    start = "2026-11-06T06:30:00.5Z"
    with store._writes("set_work_span_start") as session:
        row = session.get(SqlTaskBoardItem, (0, "owner", "native", item["uid"]))
        row.body = {**row.body, "omnigent.ai:workedBy": [{"session": "one", "from": start}]}
    seconds = datetime.fromisoformat(STAMP).timestamp()
    assert store.close_worked_by("owner", {"one"}, seconds) == 1
    assert store.get_item("owner", "native", item["uid"])["omnigent.ai:workedBy"][0]["to"] == start


def test_native_writer_refuses_unmarked_legacy_source(store):
    with store._writes("seed_legacy_native_source") as session:
        session.add(SqlTaskBoardSource(owner_id="owner", source_id="native", created_at=1))
    with pytest.raises(ReportError, match="Rename the legacy native source"):
        store.native_create("owner", "user:owner", {"title": "Work"})


def test_session_prefix_with_literal_uid_is_still_an_item_relation(store):
    reference = "session:backlog"
    store.write(
        "owner",
        "feed",
        parse(
            group(
                task(reference),
                task(
                    "related",
                    relatedTo={
                        reference: {"@type": "Relation", "relation": {"parent": True}},
                    },
                ),
            )
        ),
        NOW,
    )
    item = store.get_item("owner", "feed", "related")
    assert item["omnigent.ai:relatedTargets"] == {reference: {"source": "feed", "uid": reference}}
    assert "omnigent.ai:unresolved" not in item


def test_unknown_mirrored_timezone_leaves_other_deadlines_available(store, db_uri):
    attention = AttentionStore(db_uri, board=store)
    due = "2026-11-06T10:00:00"
    store.write(
        "owner",
        "feed",
        parse(
            group(
                task("unknown", due=due, timeZone="UTC"),
                task("known", due=due, timeZone="UTC"),
            )
        ),
        NOW,
    )
    with store._writes("seed_legacy_timezone") as session:
        row = session.get(SqlTaskBoardItem, (0, "owner", "feed", "unknown"))
        row.body = {**row.body, "timeZone": "Example/Unknown"}
    for uid in ("unknown", "known"):
        attention.set("owner", "user:owner", f"feed/{uid}", star=1)
    items = {
        item["ref"]: item["effective_expected_by"]
        for item in attention.list("owner", "starred")["items"]
    }
    assert items == {
        "feed/unknown": None,
        "feed/known": datetime.fromisoformat(due).replace(tzinfo=UTC).timestamp(),
    }


def test_native_limits_and_close_gate(db_uri):
    board = TaskBoardStore(
        db_uri, TaskBoardLimits(max_sources=1, max_entries=1, max_history_per_task=2)
    )
    board.write("owner", "feed", parse(task()), NOW)
    item = board.native_create("owner", "user:owner", {"title": "Work"})
    uid = item["uid"]
    with pytest.raises(ReportError, match="Native task limit"):
        board.native_create("owner", "user:owner", {"title": "Overflow"})
    with pytest.raises(ReportError, match="Reserved source"):
        board.write("owner", "native", parse(task()))
    with pytest.raises(ReportError, match="Reserved source"):
        board.delete_source("owner", "native")
    attention = AttentionStore(db_uri, board)
    attention.checklist_add("owner", "user:owner", f"native/{uid}", "Test")
    with pytest.raises(ReportError, match="Checklist"):
        board.native_close("owner", "user:owner", uid, "done", "Reason", close_gate="block")
    board.native_close("owner", "user:owner", uid, "done", close_gate="off")
    with pytest.raises(ReportError, match="Task history limit"):
        board.native_reopen("owner", "user:owner", uid)


def test_item_reference_parser_and_scope():
    from omnigent.server.auth import scope_allows
    from omnigent.server.task_board.references import BareUid, ItemRef, SessionRef, parse_ref

    assert parse_ref("feed/A/B") == ItemRef("feed", "A/B")
    assert parse_ref("bad prefix/A") == BareUid("bad prefix/A")
    assert parse_ref("session:abc") == BareUid("session:abc")
    assert parse_ref("session:710290ef-80a0-49d9-9194-752e4c4ea7e2") == SessionRef(
        "710290ef80a049d99194752e4c4ea7e2"
    )
    assert parse_ref("x" * 64 + "/" + "x" * 255) == ItemRef("x" * 64, "x" * 255)
    with pytest.raises(ReportError):
        parse_ref("x" * 321)
    allowed = {
        ("POST", "/v1/me/tasks/native"),
        ("PATCH", "/v1/me/tasks/native"),
        ("POST", "/v1/me/tasks/native/comment"),
        ("POST", "/v1/me/tasks/native/close"),
        ("POST", "/v1/me/tasks/native/reopen"),
        ("GET", "/v1/me/tasks/attention"),
        ("GET", "/v1/me/tasks/attention/item"),
        ("PATCH", "/v1/me/tasks/attention/item"),
        ("POST", "/v1/me/tasks/attention/checklist"),
        ("PATCH", "/v1/me/tasks/attention/checklist"),
        ("DELETE", "/v1/me/tasks/attention/checklist"),
        ("GET", "/v1/me/schedule"),
    }
    paths = {path for _, path in allowed} | {
        "/v1/me/schedule/reminders",
        "/v1/me/schedule/merge",
        "/v1/me/attention/settings",
        "/v1/projects/p/attention",
        "/v1/me/preferences/attention",
        "/v1/me/digests/preview",
    }
    for path in paths:
        for method in ("GET", "POST", "PATCH", "DELETE", "PUT"):
            assert scope_allows("tasks", method, path) == ((method, path) in allowed)


def test_read_endpoints_do_not_acquire_owner_write_lock(store, monkeypatch):
    store.write("owner", "example", parse(task()), NOW)

    def no_write_lock(*args):
        pytest.fail("Read attempted to acquire the feeder write lock")

    monkeypatch.setattr(store, "_lock_owner", no_write_lock)
    from omnigent.stores.task_board_store import HistoryQuery, SearchQuery

    assert store.list_items("owner", ItemQuery())[0]
    assert store.get_item("owner", "example", "eng-1")
    store.list_history("owner", HistoryQuery())
    store.list_sources("owner")
    store.search_items("owner", SearchQuery(state="open"))
    store.read_search_options("owner")
    store.read_project_summary("owner")


def test_history_pages_materialize_only_the_page_and_lookahead(store):
    from omnigent.stores.task_board_store import HistoryQuery

    store.write(
        "owner",
        "example",
        parse(
            task(
                **{
                    "omnigent.ai:history": [
                        {"id": str(index), "time": STAMP, "kind": "comment"} for index in range(20)
                    ]
                }
            )
        ),
        NOW,
    )
    loaded = []

    def record(row, context):
        loaded.append(row.entry_id)

    event.listen(SqlTaskBoardHistory, "load", record)
    try:
        entries, cursor = store.list_history("owner", HistoryQuery(limit=2))
        assert len(entries) == 2 and cursor
        assert len(loaded) <= 3
    finally:
        event.remove(SqlTaskBoardHistory, "load", record)


async def test_history_incremental_refresh_includes_backdated_append(board_client, store):
    store.write("owner@example.com", "example", parse(task()), NOW)
    store.write(
        "owner@example.com",
        "example",
        parse(task(**{"omnigent.ai:history": [{"id": "late", "time": STAMP, "kind": "comment"}]})),
        NOW + timedelta(minutes=2),
    )
    response = await board_client.get(
        "/v1/me/tasks/history",
        params={
            "changed_after": utc_text((NOW + timedelta(minutes=1)).timestamp()),
            "after": utc_text((NOW - timedelta(days=3)).timestamp()),
            "uid": "eng-1",
            "source": "example",
        },
    )
    assert response.status_code == 200
    assert [row["id"] for row in response.json()["entries"]] == ["late"]


async def test_repository_daily_snapshot_hash_and_pinned_paging(board_client):
    from omnigent.stores.task_board_snapshots import digest

    days = [
        {
            "repository": f"Repository {i}",
            "date": "2026-11-03",
            "timeZone": "Asia/Taipei",
            "totalCommits": count,
            "refs": ["refs/heads/main"],
            "head": "a" * 40,
            "collectedAt": STAMP,
        }
        for i, count in enumerate([26, 18, 18, 155, 4, 4])
    ]
    metadata = group(
        **{
            "omnigent.ai:sourceDisplay": {
                "version": 1,
                "asOf": STAMP,
                "timeZone": "Asia/Taipei",
                "repositoryDailyCommits": days,
            }
        }
    )
    del metadata["entries"]
    header = {
        "id": "daily",
        "baseId": None,
        "chunkCount": 0,
        "expectedTaskCount": 0,
        "contentHash": digest({"group": metadata, "tasks": [], "removedUids": []}),
        "coverageFrom": "2026-11-03",
        "coverageTo": "2026-11-04",
    }

    def envelope(operation):
        display = metadata["omnigent.ai:sourceDisplay"]
        if operation != "begin":
            display = {
                key: value for key, value in display.items() if key != "repositoryDailyCommits"
            }
        return {
            **metadata,
            "entries": [],
            "omnigent.ai:sourceDisplay": {
                **display,
                "snapshot": {**header, "operation": operation},
            },
        }

    begin = await board_client.put("/v1/me/tasks/sources/example", json=envelope("begin"))
    assert begin.status_code == 200
    header["sourceGeneration"] = begin.json()["snapshot"]["sourceGeneration"]
    published = await board_client.put("/v1/me/tasks/sources/example", json=envelope("publish"))
    assert published.status_code == 200
    params = {
        "snapshot": "daily",
        "source_generation": header["sourceGeneration"],
        "part": "repositoryDailyCommits",
        "limit": 2,
    }
    rows = []
    while True:
        page = await board_client.get("/v1/me/tasks/sources/example/display", params=params)
        assert page.status_code == 200
        rows.extend(page.json()["entries"])
        cursor = page.json().get("cursor")
        if not cursor:
            break
        params["cursor"] = cursor
    assert rows == days
    assert sum(row["totalCommits"] for row in rows) == 225


async def test_report_read_replay_and_owner_isolation(board_client, store, db_uri):
    locations = {"room": {"@type": "Location", "name": "Workshop"}}
    body = group(
        task(locations=locations, **{"omnigent.ai:group": {"id": "v2", "name": "Version two"}}),
        task("eng-2", progress="completed", progressUpdated=STAMP),
        task("eng-3", participants={"p1": {"@type": "Participant", "roles": {"owner": True}}}),
        title="Example tracker",
        source="https://tracker.example.com",
    )
    response = await board_client.put("/v1/me/tasks/sources/example", json=body)
    assert response.status_code == 200
    assert response.json() == {
        "applied": 3,
        "unchanged": 0,
        "held": [],
        "returned": 0,
        "gone": 0,
        "complete": None,
        "history_added": 0,
    }
    read = (await board_client.get("/v1/me/tasks")).json()
    assert read["@type"] == "Group" and read["uid"] == "omnigent:tasks" and read["updated"]
    entries = {entry["uid"]: entry for entry in read["entries"]}
    assert entries["eng-1"]["locations"] == locations
    assert entries["eng-1"]["omnigent.ai:source"] == "example"
    assert entries["eng-1"]["progress"] == "needs-action"
    assert "percentComplete" not in entries["eng-1"]
    sources = (await board_client.get("/v1/me/tasks/sources")).json()["sources"]
    assert sources[0]["name"] == "Example tracker"
    assert sources[0]["counts"] == {"open": 2, "closed": 1, "gone": 0}
    with get_or_create_engine(db_uri).connect() as connection:
        before = connection.execute(
            select(SqlTaskBoardItem.uid, SqlTaskBoardItem.changed_at)
        ).all()
    replay = (await board_client.put("/v1/me/tasks/sources/example", json=body)).json()
    assert replay["applied"] == 0 and replay["unchanged"] == 3
    with get_or_create_engine(db_uri).connect() as connection:
        assert (
            connection.execute(select(SqlTaskBoardItem.uid, SqlTaskBoardItem.changed_at)).all()
            == before
        )
    assert store.list_items("other@example.com", ItemQuery())[0] == []
    with workspace_scope(37):
        assert store.list_sources("owner@example.com") == []
    assert (
        await board_client.get("/v1/me/tasks", headers={"X-Forwarded-Email": "other@example.com"})
    ).json()["entries"] == []


def test_ordering_whole_body_replacement_and_history_for_every_outcome(store):
    store.write("owner", "example", parse(task(percentComplete=10)), NOW)
    old = task(updated="2026-11-05T06:30:00Z", title="Old title")
    outcome = store.write("owner", "example", parse(old), NOW + timedelta(seconds=1))
    assert outcome.held == [{"uid": "eng-1", "reason": "older"}]
    assert store.list_items("owner", ItemQuery())[0][0]["title"] == "Retry uploads"
    replacement = task(sequence=1)
    assert store.write("owner", "example", parse(replacement), NOW).applied == 1
    assert "percentComplete" not in store.list_items("owner", ItemQuery())[0][0]
    same_version = task(sequence=1, title="Conflicting title")
    assert store.write("owner", "example", parse(same_version), NOW).held
    for index, report in enumerate((task(sequence=2), task(sequence=2), old)):
        history = {"id": f"h-{index}", "time": STAMP, "kind": "comment", "note": "Review"}
        report["omnigent.ai:history"] = [history, history]
        outcome = store.write(
            "owner", "example", parse(report), NOW + timedelta(minutes=index + 1)
        )
        assert outcome.history_added == 1
        assert [outcome.applied, outcome.unchanged, len(outcome.held)][index] == 1
        assert store.write("owner", "example", parse(report), NOW).history_added == 0
    item = store.list_items("owner", ItemQuery(include_history=True))[0][0]
    assert [entry["id"] for entry in item["omnigent.ai:history"]] == ["h-0", "h-1", "h-2"]


@pytest.mark.parametrize("body_outcome", ["unchanged", "held"])
def test_presence_clears_gone_even_without_a_body_replacement(store, db_uri, body_outcome):
    store.write("owner", "example", parse(task()), NOW)
    with get_or_create_engine(db_uri).begin() as connection:
        connection.execute(update(SqlTaskBoardItem).values(gone_at=NOW.timestamp()))
    report = task() if body_outcome == "unchanged" else task(updated="2026-11-05T06:30:00Z")
    outcome = store.write("owner", "example", parse(report), NOW + timedelta(minutes=1))
    assert outcome.returned == 1
    assert outcome.unchanged == 1 if body_outcome == "unchanged" else len(outcome.held) == 1
    assert len(store.list_items("owner", ItemQuery())[0]) == 1


@pytest.mark.parametrize(
    ("body", "code", "path"),
    [
        ({"@type": "Group", "updated": STAMP, "entries": []}, "missing_property", "uid"),
        (group({"@type": "Task", "uid": "missing"}), "missing_property", "entries[0].updated"),
        (
            group(task(participants={"p1": {"@type": "Participant", "name": "Alice"}})),
            "missing_property",
            "entries[0].participants.p1.roles",
        ),
        (group(task(), task()), "duplicate_uid", "entries[1].uid"),
        (task(percentComplete=True), "bad_type", "percentComplete"),
        (task(updated="2026-11-06T06:30:00+00:00"), "bad_value", "updated"),
        (task(progress="blocked"), "bad_value", "progress"),
        (task(title="x" * 501), "too_long", "title"),
        (task(**{"omnigent.ai:gone": {"at": STAMP}}), "bad_value", "omnigent.ai:gone"),
    ],
)
def test_invalid_report_has_stable_first_error(body, code, path):
    with pytest.raises(ReportError) as error:
        parse(body)
    assert error.value.code == code
    assert error.value.path == path


async def test_rejected_report_writes_no_tasks_and_records_only_issue_metadata(board_client):
    body = group(task(), {"@type": "Task", "uid": "bad"})
    response = await board_client.put("/v1/me/tasks/sources/example", json=body)
    assert response.status_code == 422
    assert response.json()["path"] == "entries[1].updated"
    assert (await board_client.get("/v1/me/tasks")).json()["entries"] == []
    source = (await board_client.get("/v1/me/tasks/sources")).json()["sources"][0]
    assert source["last_write"] is None
    assert source["issues"][0]["code"] == "missing_property"
    assert source["issues"][0]["path"] == "entries[1].updated"
    assert "Retry uploads" not in json.dumps(source)
    assert (
        await board_client.put(
            "/v1/me/tasks/sources/example",
            content=json.dumps(task()),
            headers={"Content-Type": "text/plain"},
        )
    ).status_code == 415
    assert (
        await board_client.put(
            "/v1/me/tasks/sources/example",
            json=task(),
            headers={"Origin": "https://untrusted.example.com"},
        )
    ).status_code == 403


def test_filters_and_cursor_remain_bound_to_the_query(store):
    store.write(
        "owner",
        "example",
        parse(group(task("c"), task("a"), task("b", progress="completed", progressUpdated=STAMP))),
        NOW,
    )
    first, cursor = store.list_items("owner", ItemQuery(state="open", limit=1))
    assert [entry["uid"] for entry in first] == ["a"]
    second, end = store.list_items("owner", ItemQuery(state="open", limit=1, cursor=cursor))
    assert [entry["uid"] for entry in second] == ["c"] and end is None
    with pytest.raises(ReportError):
        store.list_items("owner", ItemQuery(state="closed", cursor=cursor))
    closed = store.list_items(
        "owner", ItemQuery(state="closed", closed_after=utc_text(NOW.timestamp() - 7200))
    )[0]
    assert [entry["uid"] for entry in closed] == ["b"]


@pytest.mark.parametrize(
    ("progresses", "expected"),
    [
        ([], "needs-action"),
        (["completed"], "completed"),
        (["failed", "completed"], "failed"),
        (["in-process", "needs-action"], "in-process"),
    ],
)
def test_rfc_participant_progress_default(store, progresses, expected):
    participants = {
        str(index): {"@type": "Participant", "roles": {"owner": True}, "progress": progress}
        for index, progress in enumerate(progresses)
    }
    store.write("owner", "example", parse(task(participants=participants)), NOW)
    assert store.list_items("owner", ItemQuery())[0][0]["progress"] == expected


def test_group_ignores_members_of_other_types():
    report = parse(
        group(
            {"@type": "Event", "title": "Calendar event"}, {"@type": "example.com:Other"}, task()
        )
    )
    assert [entry["uid"] for entry in report.tasks] == ["eng-1"]


def test_source_versions_preserve_sub_microsecond_precision(store):
    earlier = task(updated="2026-11-06T06:30:00.0000001Z", title="Earlier")
    later = task(updated="2026-11-06T06:30:00.0000002Z", title="Later")
    assert store.write("owner", "example", parse(earlier), NOW).applied == 1
    assert store.write("owner", "example", parse(later), NOW).applied == 1
    assert store.write("owner", "example", parse(earlier), NOW).held == [
        {"uid": "eng-1", "reason": "older"}
    ]
    assert store.list_items("owner", ItemQuery())[0][0]["title"] == "Later"


def test_created_order_compares_integer_and_fractional_seconds_exactly(store):
    body = group(
        task("a", created="2026-11-06T06:30:00.1Z"),
        task("b", created="2026-11-06T06:30:00Z"),
        task("c", created="2026-11-06T06:30:00.0000001Z"),
        task("d"),
    )
    store.write("owner", "example", parse(body), NOW)
    assert [entry["uid"] for entry in store.list_items("owner", ItemQuery())[0]] == [
        "d",
        "b",
        "c",
        "a",
    ]


@pytest.mark.parametrize(
    "changes",
    [
        {"updated": "2026-11-06T06:30:00.000Z"},
        {"updated": "2026-11-06T06:30:00.10Z"},
        {"start": "2026-11-06T06:30:00.100"},
    ],
)
def test_noncanonical_fractional_times_are_rejected(changes):
    with pytest.raises(ReportError) as error:
        parse(task(**changes))
    assert error.value.code == "bad_value"


def test_generated_times_are_canonical():
    assert utc_text(0) == "1970-01-01T00:00:00Z"
    assert utc_text(0.1) == "1970-01-01T00:00:00.1Z"
    assert utc_text(0.000001) == "1970-01-01T00:00:00.000001Z"


@pytest.mark.parametrize(
    ("query", "code", "path"),
    [
        ("limit=0", "bad_value", "limit"),
        ("limit=invalid", "bad_type", "limit"),
        ("state=unknown", "bad_value", "state"),
        ("include_history=2", "bad_value", "include_history"),
        ("cursor=" + "x" * 4097, "too_long", "cursor"),
    ],
)
async def test_query_errors_use_the_report_error_contract(board_client, query, code, path):
    response = await board_client.get("/v1/me/tasks?" + query)
    assert response.status_code == 422
    assert response.json()["code"] == code and response.json()["path"] == path
    assert "detail" not in response.json()


def test_group_filters_preserve_case_and_trailing_spaces(store):
    store.write(
        "owner",
        "example",
        parse(
            group(*[task(uid, **{"omnigent.ai:group": {"id": uid}}) for uid in ("A", "a", "A ")])
        ),
        NOW,
    )
    for group_id in ("A", "a", "A "):
        assert [
            entry["uid"] for entry in store.list_items("owner", ItemQuery(group=group_id))[0]
        ] == [group_id]


def test_completeness_scope_versions_and_returned_bodies(store):
    entries = [task("open"), task("closed", progress="completed")]
    store.write("owner", "example", parse(group(*entries)), NOW)
    complete = {"omnigent.ai:complete": "open", "updated": "2026-11-06T06:30:00.0000002Z"}
    outcome = store.write("owner", "example", parse(group(**complete)), NOW)
    assert (outcome.gone, outcome.complete) == (1, "applied")
    assert [row["uid"] for row in store.list_items("owner", ItemQuery())[0]] == ["closed"]
    assert store.get_item("owner", "example", "open")["omnigent.ai:gone"]
    assert store.get_item("owner", "example", "open")["progress"] == "needs-action"
    older = {**complete, "omnigent.ai:complete": "all", "updated": "2026-11-06T06:30:00.0000001Z"}
    outcome = store.write("owner", "example", parse(group(*entries, **older)), NOW)
    assert (outcome.returned, outcome.gone, outcome.complete) == (1, 0, "skipped_older")
    assert store.write("owner", "example", parse(task("extra")), NOW).complete is None
    assert len(store.list_items("owner", ItemQuery())[0]) == 3
    outcome = store.write(
        "owner", "example", parse(group(**{**complete, "omnigent.ai:complete": "all"})), NOW
    )
    assert (outcome.gone, outcome.complete) == (3, "applied")
    assert store.list_items("owner", ItemQuery())[0] == []
    assert store.write("owner", "example", parse(group(**complete)), NOW).gone == 0
    assert len(store.list_items("owner", ItemQuery(include_gone=True))[0]) == 3


async def test_item_history_closed_seen_and_lazy_relations(board_client, store):
    history = [{"id": "new", "time": STAMP, "kind": "closed"}]
    relation = {"@type": "Relation", "relation": {"parent": True}}
    body = task(
        progress="completed",
        relatedTo={"target": relation, "missing": relation},
        **{"omnigent.ai:history": history},
    )
    store.write("owner@example.com", "example", parse(body), NOW)
    item_url = "/v1/me/tasks/item?source=example&uid=eng-1"
    item = (await board_client.get(item_url)).json()
    assert item["omnigent.ai:closedSeen"] == utc_text(NOW.timestamp())
    assert "progressUpdated" not in item
    assert item["omnigent.ai:history"] == history
    assert sorted(item["omnigent.ai:unresolved"]) == ["missing", "target"]
    store.write("other@example.com", "other", parse(task("target")), NOW)
    assert sorted((await board_client.get(item_url)).json()["omnigent.ai:unresolved"]) == [
        "missing",
        "target",
    ]
    store.write("owner@example.com", "other", parse(task("target")), NOW)
    assert (await board_client.get(item_url)).json()["omnigent.ai:unresolved"] == ["missing"]
    read = await board_client.get(
        "/v1/me/tasks", params={"closed_after": utc_text(NOW.timestamp())}
    )
    assert [entry["uid"] for entry in read.json()["entries"]] == ["eng-1"]
    assert (
        await board_client.get(item_url, headers={"X-Forwarded-Email": "other@example.com"})
    ).status_code == 404
    store.write(
        "owner@example.com",
        "example",
        parse(task(sequence=1, progress="completed")),
        NOW + timedelta(seconds=1),
    )
    assert (await board_client.get(item_url)).json()["omnigent.ai:closedSeen"] == utc_text(
        NOW.timestamp()
    )
    store.write(
        "owner@example.com", "example", parse(task(sequence=2)), NOW + timedelta(seconds=2)
    )
    assert "omnigent.ai:closedSeen" not in (await board_client.get(item_url)).json()


async def test_history_time_order_cursor_and_query_errors(board_client, store):
    for source in ("a", "b"):
        body = task(
            **{
                "omnigent.ai:history": [
                    {"id": "later", "time": "2026-11-06T06:30:00.0000002Z", "kind": "comment"},
                    {"id": "earlier", "time": "2026-11-06T06:30:00.0000001Z", "kind": "created"},
                ]
            }
        )
        store.write("owner@example.com", source, parse(body), NOW)
    params = {"limit": 1}
    found = []
    while True:
        response = await board_client.get("/v1/me/tasks/history", params=params)
        assert response.status_code == 200
        page = response.json()
        found.extend((entry["source"], entry["id"]) for entry in page["entries"])
        if "cursor" not in page:
            break
        params["cursor"] = page["cursor"]
    assert found == [("b", "later"), ("a", "later"), ("b", "earlier"), ("a", "earlier")]
    precise = (
        await board_client.get(
            "/v1/me/tasks/history",
            params={
                "after": "2026-11-06T06:30:00.0000001Z",
                "before": "2026-11-06T06:30:00.0000002Z",
            },
        )
    ).json()
    assert [(entry["source"], entry["id"]) for entry in precise["entries"]] == [
        ("b", "earlier"),
        ("a", "earlier"),
    ]
    assert (
        await board_client.get("/v1/me/tasks/history", params={**params, "source": "a"})
    ).status_code == 422
    filtered = (
        await board_client.get(
            "/v1/me/tasks/history",
            params={"source": "a", "after": STAMP, "before": "2026-11-07T00:00:00Z"},
        )
    ).json()
    assert len(filtered["entries"]) == 2
    assert (await board_client.get("/v1/me/tasks/history?before=invalid")).json()[
        "path"
    ] == "before"
    assert (await board_client.get("/v1/me/tasks?changed_after=invalid")).json()[
        "path"
    ] == "changed_after"
    for cursor in ("not-base64", "W10=", "e30=", "bnVsbA=="):
        assert (
            await board_client.get("/v1/me/tasks", params={"cursor": cursor})
        ).status_code == 422


async def test_delete_source_is_owner_scoped_atomic_and_recreation_is_new(board_client, store):
    body = task(**{"omnigent.ai:history": [{"id": "h", "time": STAMP, "kind": "created"}]})
    for owner in ("owner@example.com", "other@example.com"):
        store.write(owner, "example", parse(body), NOW)
    created = (await board_client.get("/v1/me/tasks/sources")).json()["sources"][0]["created"]
    cached_sources = {"example": created}
    cache = {
        (item["omnigent.ai:source"], item["uid"]): item
        for item in (await board_client.get("/v1/me/tasks")).json()["entries"]
    }
    assert ("example", "eng-1") in cache
    assert (
        await board_client.delete(
            "/v1/me/tasks/sources/example", headers={"Origin": "https://untrusted.example.com"}
        )
    ).status_code == 403
    response = await board_client.delete("/v1/me/tasks/sources/example")
    assert response.status_code == 204 and response.content == b""
    assert (await board_client.get("/v1/me/tasks/sources")).json()["sources"] == []
    assert (await board_client.get("/v1/me/tasks/history")).json()["entries"] == []
    assert (
        await board_client.get("/v1/me/tasks/item?source=example&uid=eng-1")
    ).status_code == 404
    assert store.get_item("other@example.com", "example", "eng-1") is not None
    assert (await board_client.delete("/v1/me/tasks/sources/example")).status_code == 404
    store.write(
        "owner@example.com", "example", parse(task("replacement")), NOW + timedelta(seconds=1)
    )
    source = (await board_client.get("/v1/me/tasks/sources")).json()["sources"][0]
    assert source["created"] != created
    # Reader skipped the deletion interval; the source generation invalidates its cache.
    live_sources = {source["id"]: source["created"]}
    cache = {
        identity: item
        for identity, item in cache.items()
        if cached_sources.get(identity[0]) == live_sources.get(identity[0])
    }
    assert cache == {}
    for source_id, generation in live_sources.items():
        if cached_sources.get(source_id) != generation:
            page = (await board_client.get("/v1/me/tasks", params={"source": source_id})).json()
            cache.update(
                ((item["omnigent.ai:source"], item["uid"]), item) for item in page["entries"]
            )
    assert cache == {
        ("example", "replacement"): {
            **task("replacement"),
            "progress": "needs-action",
            "omnigent.ai:source": "example",
            "omnigent.ai:project": "src:example",
        }
    }


async def test_change_reader_converges_across_pages_and_concurrent_reports(board_client, store):
    owner = "owner@example.com"
    entries = [task(f"eng-{index:04}") for index in range(2500)]
    store.write(owner, "example", parse(group(*entries)), NOW)
    params = {"changed_after": STAMP, "limit": 1000}
    first = (await board_client.get("/v1/me/tasks", params=params)).json()
    assert len(first["entries"]) == 1000
    through = first["omnigent.ai:changedThrough"]
    cache = {item["uid"]: item for item in first["entries"]}
    changed = datetime.now(UTC)
    entries[0] = task("eng-0000", sequence=1, title="Changed during read")
    store.write(
        owner,
        "example",
        parse(group(*entries[:-20], task("new"), **{"omnigent.ai:complete": "open"})),
        changed,
    )
    page = first
    pages = 1
    while "omnigent.ai:cursor" in page:
        page = (
            await board_client.get(
                "/v1/me/tasks", params={**params, "cursor": page["omnigent.ai:cursor"]}
            )
        ).json()
        pages += 1
        cache.update((item["uid"], item) for item in page["entries"])
    assert pages == 3
    params = {
        "changed_after": utc_text(datetime.fromisoformat(through).timestamp() - 60),
        "limit": 7,
    }
    page = (await board_client.get("/v1/me/tasks", params=params)).json()
    tombstones = 0
    while True:
        for item in page["entries"]:
            if "omnigent.ai:gone" in item:
                cache.pop(item["uid"], None)
                tombstones += 1
            else:
                cache[item["uid"]] = item
        if "omnigent.ai:cursor" not in page:
            break
        page = (
            await board_client.get(
                "/v1/me/tasks", params={**params, "cursor": page["omnigent.ai:cursor"]}
            )
        ).json()
    assert tombstones == 20
    assert cache == {
        entry["uid"]: {
            **entry,
            "progress": "needs-action",
            "omnigent.ai:source": "example",
            "omnigent.ai:project": "src:example",
        }
        for entry in [*entries[:-20], task("new")]
    }


def test_history_only_and_returned_are_changes_for_every_body_outcome(store):
    for index, body in enumerate((task(sequence=1), task(sequence=1), task())):
        body["omnigent.ai:history"] = [{"id": str(index), "time": STAMP, "kind": "comment"}]
        when = NOW + timedelta(seconds=index)
        store.write("owner", "example", parse(body), when)
        entries, _ = store.list_items(
            "owner", ItemQuery(changed_after=utc_text(when.timestamp()), read_at=when.timestamp())
        )
        assert [entry["uid"] for entry in entries] == ["eng-1"]
    when = NOW + timedelta(minutes=1)
    store.write("owner", "example", parse(group(**{"omnigent.ai:complete": "all"})), when)
    store.write("owner", "example", parse(task()), when + timedelta(seconds=1))
    entries, _ = store.list_items(
        "owner",
        ItemQuery(changed_after=utc_text(when.timestamp() + 1), read_at=when.timestamp() + 1),
    )
    assert len(entries) == 1 and "omnigent.ai:gone" not in entries[0]


async def test_default_report_limits_never_truncate_or_partially_write(board_client):
    oversized = group(*(task(str(index)) for index in range(10_001)))
    response = await board_client.put("/v1/me/tasks/sources/entries", json=oversized)
    assert response.status_code == 413 and response.json()["code"] == "too_many_entries"
    response = await board_client.put(
        "/v1/me/tasks/sources/body",
        content=b" " * (8 * 1024 * 1024 + 1),
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 413 and response.json()["code"] == "body_too_large"
    assert (await board_client.get("/v1/me/tasks")).json()["entries"] == []
    for index in range(62):
        assert (
            await board_client.put(f"/v1/me/tasks/sources/source-{index}", json=task())
        ).status_code == 200
    response = await board_client.put("/v1/me/tasks/sources/extra", json=task())
    assert response.status_code == 409 and response.json()["code"] == "source_limit"
    sources = (await board_client.get("/v1/me/tasks/sources")).json()["sources"]
    assert len(sources) == 64 and "extra" not in {source["id"] for source in sources}
    for source in sources[:2]:
        assert source["issues"][0]["code"] in {"too_many_entries", "body_too_large"}


async def test_issue_retention_keeps_only_twenty_metadata_records(board_client):
    for _ in range(22):
        response = await board_client.put(
            "/v1/me/tasks/sources/example", json={"@type": "Task", "uid": "private task text"}
        )
        assert response.status_code == 422
    source = (await board_client.get("/v1/me/tasks/sources")).json()["sources"][0]
    assert len(source["issues"]) == 20
    assert "private task text" not in json.dumps(source)


@pytest.mark.parametrize("limits", [{"max_entries": 0}, {"max_sources": True}, {"unknown": 3}, []])
def test_limits_reject_invalid_configuration(limits):
    with pytest.raises(ValueError):
        TaskBoardLimits.from_config({"task_board": {"limits": limits}})


async def test_upload_finished_after_a_read_watermark_is_seen_by_the_next_read(
    board_client, monkeypatch
):
    clock = [NOW]

    class RequestClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0]

    monkeypatch.setattr("omnigent.server.routes.task_board.datetime", RequestClock)
    monkeypatch.setattr("omnigent.stores.task_board_store.datetime", RequestClock)
    report = json.dumps(task()).encode()
    observed = []

    async def upload():
        yield report[:20]
        clock[0] = NOW + timedelta(seconds=70)
        response = await board_client.get("/v1/me/tasks", params={"changed_after": STAMP})
        observed.append(response.json()["omnigent.ai:changedThrough"])
        clock[0] = NOW + timedelta(seconds=80)
        yield report[20:]

    response = await board_client.put(
        "/v1/me/tasks/sources/example",
        content=upload(),
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 200
    response = await board_client.get(
        "/v1/me/tasks",
        params={
            "changed_after": utc_text(datetime.fromisoformat(observed[0]).timestamp() - 60),
        },
    )
    assert [item["uid"] for item in response.json()["entries"]] == ["eng-1"]


def test_parallel_new_sources_cannot_overrun_the_owner_limit(store):
    for index in range(63):
        store.write("owner", f"source-{index}", parse(task()), NOW)

    def write(source):
        try:
            return store.write("owner", source, parse(task()), NOW).applied
        except ReportError as error:
            return error.code

    with ThreadPoolExecutor(max_workers=2) as workers:
        outcomes = list(workers.map(write, ["last-a", "last-b"]))
    assert sorted(outcomes, key=str) == [1, "source_limit"]
    assert len(store.list_sources("owner")) == 64


async def test_time_window_queries_keep_fractional_precision(board_client, store):
    store.write(
        "owner@example.com",
        "example",
        parse(
            group(
                task(
                    "earlier", progress="completed", progressUpdated="2026-11-06T06:30:00.0000001Z"
                ),
                task(
                    "later", progress="completed", progressUpdated="2026-11-06T06:30:00.0000002Z"
                ),
            )
        ),
        NOW,
    )
    after, before = "2026-11-06T06:30:00.0000001Z", "2026-11-06T06:30:00.0000002Z"
    response = await board_client.get(
        "/v1/me/tasks", params={"closed_after": after, "closed_before": before}
    )
    assert [item["uid"] for item in response.json()["entries"]] == ["earlier"]
    response = await board_client.get(
        "/v1/me/tasks", params={"changed_after": "2026-11-06T07:00:00.0000001Z"}
    )
    assert response.json()["entries"] == []


async def test_sources_doc_example_and_report_json_schema(board_client):
    root = Path(__file__).resolve().parents[2]
    doc_text = (root / "docs" / "task-board-sources.md").read_text(encoding="utf-8")
    schema = json.loads(
        (root / "docs" / "schemas" / "task-board-report.schema.json").read_text(encoding="utf-8")
    )
    jsonschema.Draft202012Validator.check_schema(schema)
    validator = jsonschema.Draft202012Validator(schema)

    json_blocks = [
        json.loads(block)
        for block in re.findall(r"```json\n(.*?)\n```", doc_text, flags=re.DOTALL)
    ]
    report_example = next(block for block in json_blocks if block.get("@type") == "Group")
    for valid_body in (
        report_example,
        task(
            **{
                "omnigent.ai:actions": [
                    {
                        "kind": "new-session",
                        "label": "Continue",
                        "prompt": "",
                        "project": "Example",
                    }
                ]
                * 8
            }
        ),
        task(recurrenceRules=[{"@type": "RecurrenceRule", "frequency": "daily"}]),
        task(
            participants={
                "alice": {
                    "@type": "Participant",
                    "roles": {"owner": True},
                    "sendTo": {"imip": "mailto:alice@example.com"},
                }
            }
        ),
        group(task(), {"@type": "Event", "uid": "ev-1", "updated": "2026-11-06T07:00:00Z"}),
    ):
        validator.validate(valid_body)
        parse(valid_body)

    for invalid in (
        *(
            task(**{"omnigent.ai:actions": value})
            for value in (
                None,
                {},
                [None],
                [{"kind": "future", "label": "Go", "prompt": ""}],
                [{"kind": "new-session", "label": "Go"}],
                [{"kind": "new-session", "label": "", "prompt": ""}],
                [{"kind": "new-session", "label": " ", "prompt": ""}],
                [{"kind": "new-session", "label": "x" * 65, "prompt": ""}],
                [{"kind": "new-session", "label": "Go", "prompt": "x" * 2001}],
                [{"kind": "new-session", "label": "Go", "prompt": "", "project": "x" * 129}],
                [{"kind": "new-session", "label": "Go", "prompt": "", "project": None}],
                [{"kind": "new-session", "label": "Go", "prompt": ""}] * 9,
            )
        ),
        {"@type": "Group", "updated": STAMP, "entries": []},
        {"@type": "Group", "uid": "g", "entries": []},
        {"@type": "Group", "uid": "g", "updated": STAMP},
        {"@type": "Group", "uid": "g", "updated": STAMP, "entries": [{"@type": "Task"}]},
        {"@type": "Task", "updated": STAMP},
        {"@type": "Task", "uid": "eng-1"},
        task(updated="2026-11-06T06:30:00.000Z"),
        task(updated="2026-99-99T99:99:99Z"),
        task(updated="2026-02-31T06:30:00Z"),
        task(updated="0000-11-06T06:30:00Z"),
        task(updated="2026-11-06T06:30:00Z\n"),
        task(due="2026-11-10T18:00:00Z"),
        task(due="2026-13-40T25:00:00"),
        task(due="2026-02-29T18:00:00"),
        task(progress="done"),
        task(title=None),
        task(participants={"alice": {"@type": "Participant", "name": "Alice"}}),
        task(participants={"alice": {"name": "Alice", "roles": {"owner": True}}}),
        task(links={"page": {"@type": "Link", "rel": "alternate"}}),
        task(links={"page": {"@type": "Link", "href": "/relative"}}),
        task(**{"omnigent.ai:source": "example"}),
        task(**{"omnigent.ai:gone": STAMP}),
        task(**{"omnigent.ai:closedSeen": STAMP}),
        task(**{"omnigent.ai:unresolved": ["eng-2"]}),
        task(**{"omnigent.ai:relatedTargets": {"eng-2": {"source": "example", "uid": "eng-2"}}}),
    ):
        with pytest.raises(jsonschema.ValidationError):
            validator.validate(invalid)
        with pytest.raises(ReportError):
            parse(invalid)
    with pytest.raises(jsonschema.ValidationError):
        validator.validate(
            task(participants={"alice": {"@type": "Participant", "name": "Alice", "roles": {}}})
        )

    response = await board_client.put(
        "/v1/me/tasks/sources/example-eng",
        content=json.dumps(report_example),
        headers={"Content-Type": "application/jscalendar+json"},
    )
    assert response.status_code == 200
    expected_summary = {
        "applied": 1,
        "unchanged": 0,
        "held": [],
        "returned": 0,
        "gone": 0,
        "complete": "applied",
        "history_added": 2,
    }
    assert response.json() == expected_summary
    assert expected_summary in json_blocks
    stored = (
        await board_client.get(
            "/v1/me/tasks/item", params={"source": "example-eng", "uid": "eng-123"}
        )
    ).json()
    assert stored["omnigent.ai:key"] == "ENG-123"
    assert stored["omnigent.ai:actions"] == report_example["entries"][0]["omnigent.ai:actions"]
    assert stored["omnigent.ai:group"] == {"id": "transfer-v2", "name": "Transfer reliability"}
    assert stored["omnigent.ai:waiting"]["on"] == "dependency"
    assert stored["omnigent.ai:unresolved"] == ["eng-100", "eng-120"]
    assert [event["id"] for event in stored["omnigent.ai:history"]] == ["evt-1", "evt-2"]

    for prop in (
        "omnigent.ai:complete",
        "omnigent.ai:depends-on",
        "omnigent.ai:key",
        "omnigent.ai:sourceState",
        "omnigent.ai:resolution",
        "omnigent.ai:waiting",
        "omnigent.ai:group",
        "omnigent.ai:next",
        "omnigent.ai:actions",
        "omnigent.ai:workedBy",
        "omnigent.ai:sourceFields",
        "omnigent.ai:history",
        "omnigent.ai:source",
        "omnigent.ai:gone",
        "omnigent.ai:closedSeen",
        "omnigent.ai:unresolved",
        "omnigent.ai:cursor",
        "omnigent.ai:changedThrough",
    ):
        assert re.search(
            rf"^\| `{re.escape(prop)}` \| \*\*Omnigent-defined\*\* \|",
            doc_text,
            flags=re.MULTILINE,
        ), f"Missing Omnigent-defined table row for {prop}"
    for fragment in (
        "scopes: [usage, tasks]",
        "OMNIGENT_USAGE_READ_TOKEN",
        "OMNIGENT_AUTH_ENABLED=0",
        "changed_after",
        "DELETE",
    ):
        assert fragment in doc_text


async def test_shadow_group_property_validation_and_persistence(board_client):
    for bad_value, expected_code in ((None, "bad_value"), ("true", "bad_type"), (1, "bad_type")):
        with pytest.raises(ReportError) as error:
            parse(group(task(), **{"omnigent.ai:shadow": bad_value}))
        assert error.value.code == expected_code
        assert error.value.path == "omnigent.ai:shadow"

    primary_task = task(
        "primary-1",
        progress="completed",
        progressUpdated=STAMP,
        **{"omnigent.ai:history": [{"id": "h-primary", "time": STAMP, "kind": "closed"}]},
    )
    assert (
        await board_client.put("/v1/me/tasks/sources/primary", json=group(primary_task))
    ).status_code == 200

    shadow_task = task(
        "shadow-1",
        progress="completed",
        progressUpdated=STAMP,
        **{"omnigent.ai:history": [{"id": "h-shadow", "time": STAMP, "kind": "closed"}]},
    )
    shadow_group = group(shadow_task, **{"omnigent.ai:shadow": True})
    assert (
        await board_client.put("/v1/me/tasks/sources/shadow-src", json=shadow_group)
    ).status_code == 200

    # Excluded from all unfiltered reads.
    assert [
        s["id"] for s in (await board_client.get("/v1/me/tasks/sources")).json()["sources"]
    ] == ["primary"]
    assert [t["uid"] for t in (await board_client.get("/v1/me/tasks")).json()["entries"]] == [
        "primary-1"
    ]
    assert [
        t["uid"]
        for t in (
            await board_client.get(
                "/v1/me/tasks", params={"changed_after": "2026-11-01T00:00:00Z"}
            )
        ).json()["entries"]
    ] == ["primary-1"]
    assert [
        e["id"] for e in (await board_client.get("/v1/me/tasks/history")).json()["entries"]
    ] == ["h-primary"]
    assert [
        (e["omnigent.ai:source"], e["uid"])
        for e in (await board_client.get("/v1/me/tasks/search")).json()["entries"]
    ] == [("primary", "primary-1")]

    # Explicit source=<id> reads behave as today.
    assert [
        t["uid"]
        for t in (await board_client.get("/v1/me/tasks", params={"source": "shadow-src"})).json()[
            "entries"
        ]
    ] == ["shadow-1"]
    assert (
        await board_client.get(
            "/v1/me/tasks/item", params={"source": "shadow-src", "uid": "shadow-1"}
        )
    ).json()["uid"] == "shadow-1"
    assert [
        e["id"]
        for e in (
            await board_client.get("/v1/me/tasks/history", params={"source": "shadow-src"})
        ).json()["entries"]
    ] == ["h-shadow"]

    # Omitting omnigent.ai:shadow preserves shadow state (Group and single-Task PUT).
    assert (
        await board_client.put(
            "/v1/me/tasks/sources/shadow-src",
            json=group(task("shadow-2", sequence=1)),
        )
    ).status_code == 200
    assert (
        await board_client.put(
            "/v1/me/tasks/sources/shadow-src",
            json=task("shadow-3"),
        )
    ).status_code == 200
    assert [
        s["id"] for s in (await board_client.get("/v1/me/tasks/sources")).json()["sources"]
    ] == ["primary"]
    assert [t["uid"] for t in (await board_client.get("/v1/me/tasks")).json()["entries"]] == [
        "primary-1"
    ]

    # Only an explicit false clears shadow state.
    assert (
        await board_client.put(
            "/v1/me/tasks/sources/shadow-src",
            json=group(shadow_task, **{"omnigent.ai:shadow": False}),
        )
    ).status_code == 200
    assert [
        s["id"] for s in (await board_client.get("/v1/me/tasks/sources")).json()["sources"]
    ] == [
        "primary",
        "shadow-src",
    ]
    assert {t["uid"] for t in (await board_client.get("/v1/me/tasks")).json()["entries"]} == {
        "primary-1",
        "shadow-1",
        "shadow-2",
        "shadow-3",
    }


async def test_related_to_qualified_keys_and_shadow_isolation(board_client):
    rel = {"@type": "Relation", "relation": {"omnigent.ai:depends-on": True}}
    uri_uid = "https://tracker.example.com/issues/7"
    shadow_uri_uid = "https://tracker.example.com/issues/shadow"
    assert (
        await board_client.put(
            "/v1/me/tasks/sources/beta",
            json=group(task("shared-uid"), task("beta-only"), task(uri_uid)),
        )
    ).status_code == 200
    assert (
        await board_client.put(
            "/v1/me/tasks/sources/gamma",
            json=group(
                task("shared-uid"),
                task("gamma-only"),
                task("repo/item-1"),
                task("shadow-a/shadow-only"),
            ),
        )
    ).status_code == 200
    assert (
        await board_client.put(
            "/v1/me/tasks/sources/shadow-a",
            json=group(
                task(
                    "shadow-host",
                    relatedTo={
                        "shadow-only": rel,
                        "other-shadow-only": rel,
                        "beta-only": rel,
                        shadow_uri_uid: rel,
                    },
                ),
                task("shadow-only"),
                task("shared-uid"),
                task(shadow_uri_uid),
                **{"omnigent.ai:shadow": True},
            ),
        )
    ).status_code == 200
    assert (
        await board_client.put(
            "/v1/me/tasks/sources/shadow-b",
            json=group(task("other-shadow-only"), **{"omnigent.ai:shadow": True}),
        )
    ).status_code == 200
    assert (
        await board_client.put(
            "/v1/me/tasks/sources/alpha",
            json=group(
                task(
                    "alpha-1",
                    relatedTo={
                        "beta/shared-uid": rel,
                        "beta/gamma-only": rel,
                        "shadow-a/shadow-only": rel,
                        "shadow-only": rel,
                        "shared-uid": rel,
                        uri_uid: rel,
                        shadow_uri_uid: rel,
                        "repo/item-1": rel,
                        "/shared-uid": rel,
                        "alpha/": rel,
                    },
                )
            ),
        )
    ).status_code == 200

    alpha_item = (
        await board_client.get("/v1/me/tasks/item", params={"source": "alpha", "uid": "alpha-1"})
    ).json()
    assert sorted(alpha_item["omnigent.ai:unresolved"]) == [
        "/shared-uid",
        "alpha/",
        "beta/gamma-only",
        shadow_uri_uid,
        "shadow-only",
    ]
    assert alpha_item["omnigent.ai:relatedTargets"] == {
        "beta/shared-uid": {"source": "beta", "uid": "shared-uid"},
        "shadow-a/shadow-only": {"source": "shadow-a", "uid": "shadow-only"},
        uri_uid: {"source": "beta", "uid": uri_uid},
        "repo/item-1": {"source": "gamma", "uid": "repo/item-1"},
    }

    shadow_item = (
        await board_client.get(
            "/v1/me/tasks/item", params={"source": "shadow-a", "uid": "shadow-host"}
        )
    ).json()
    assert shadow_item["omnigent.ai:unresolved"] == ["other-shadow-only"]


def test_shadow_clear_bumps_incremental_visibility(store):
    from omnigent.stores.task_board_store import HistoryQuery

    shadow_task = task(
        "shadow-1",
        **{"omnigent.ai:history": [{"id": "h-shadow", "time": STAMP, "kind": "comment"}]},
    )
    store.write(
        "owner",
        "shadow-src",
        parse(group(shadow_task, **{"omnigent.ai:shadow": True})),
        NOW,
    )
    delta_since = utc_text((NOW + timedelta(minutes=1)).timestamp())
    assert store.list_items("owner", ItemQuery(changed_after=delta_since))[0] == []
    assert store.list_history("owner", HistoryQuery(changed_after=delta_since))[0] == []

    outcome = store.write(
        "owner",
        "shadow-src",
        parse(group(shadow_task, **{"omnigent.ai:shadow": False})),
        NOW + timedelta(minutes=2),
    )
    assert outcome.unchanged == 1
    assert [
        row["uid"] for row in store.list_items("owner", ItemQuery(changed_after=delta_since))[0]
    ] == ["shadow-1"]
    assert [
        row["id"]
        for row in store.list_history("owner", HistoryQuery(changed_after=delta_since))[0]
    ] == ["h-shadow"]


async def test_sources_explicit_query_exposes_shadow_metadata_and_pins(board_client):
    from omnigent.server.auth import scope_allows

    assert scope_allows("tasks", "GET", "/v1/me/tasks/sources") is True
    assert (
        await board_client.put(
            "/v1/me/tasks/sources/primary",
            json=group(task("p-1")),
        )
    ).status_code == 200
    assert (
        await board_client.put(
            "/v1/me/tasks/sources/shadow-src",
            json=group(task("s-1"), **{"omnigent.ai:shadow": True}),
        )
    ).status_code == 200

    unfiltered = (await board_client.get("/v1/me/tasks/sources")).json()["sources"]
    assert [src["id"] for src in unfiltered] == ["primary"]

    explicit = (
        await board_client.get("/v1/me/tasks/sources", params={"source": "shadow-src"})
    ).json()["sources"]
    assert len(explicit) == 1
    assert explicit[0]["id"] == "shadow-src"
    assert explicit[0]["snapshot"]["phase"] == "legacy"
    assert explicit[0]["snapshot"]["sourceGeneration"]
    assert (await board_client.get("/v1/me/tasks/sources", params={"source": ""})).json()[
        "sources"
    ] == []


def test_related_to_skips_full_source_load_and_redundant_literal_lookup(db_uri):
    from omnigent.db.db_models import SqlTaskBoardSource

    store = TaskBoardStore(db_uri)
    rel = {"@type": "Relation", "relation": {"omnigent.ai:depends-on": True}}
    store.write("owner", "beta", parse(group(task("target"))), NOW)
    store.write(
        "owner",
        "alpha",
        parse(group(task("source-task", relatedTo={"beta/target": rel}))),
        NOW,
    )

    loaded_sources = []
    statements = []

    def record_source(row, context):
        loaded_sources.append(row.source_id)

    def record_sql(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    engine = get_or_create_engine(db_uri)
    event.listen(SqlTaskBoardSource, "load", record_source)
    event.listen(engine, "before_cursor_execute", record_sql)
    try:
        items, _ = store.list_items("owner", ItemQuery(source="alpha"))
    finally:
        event.remove(SqlTaskBoardSource, "load", record_source)
        event.remove(engine, "before_cursor_execute", record_sql)

    assert "omnigent.ai:unresolved" not in items[0]
    # guard_sources loads the queried source ("alpha"); _entries must not load ORM source rows.
    assert loaded_sources == ["alpha"]
    item_queries = [stmt for stmt in statements if "task_board_items" in stmt]
    assert not any("uid IN" in stmt for stmt in item_queries)


def test_shadow_clear_preserves_explicit_source_cursor_and_orders_unfiltered_deltas(store):
    t1 = task("t-1", created="2026-11-06T06:00:00Z")
    t2 = task("t-2", created="2026-11-06T06:01:00Z")
    t3 = task("t-3", created="2026-11-06T06:02:00Z")
    store.write(
        "owner",
        "shadow-src",
        parse(group(t1, t2, t3, **{"omnigent.ai:shadow": True})),
        NOW,
    )
    store.write(
        "owner",
        "other-src",
        parse(group(task("o-1", created="2026-11-06T06:00:00Z"))),
        NOW + timedelta(minutes=1),
    )

    page1, cursor = store.list_items(
        "owner",
        ItemQuery(source="shadow-src", limit=1, read_at=(NOW + timedelta(seconds=30)).timestamp()),
    )
    assert [row["uid"] for row in page1] == ["t-1"]
    assert cursor is not None

    # Clear shadow with unchanged tasks; explicit-source cursor must still return t-2 and t-3.
    outcome = store.write(
        "owner",
        "shadow-src",
        parse(group(t1, t2, t3, **{"omnigent.ai:shadow": False})),
        NOW + timedelta(minutes=2),
    )
    assert outcome.unchanged == 3
    page2, cursor2 = store.list_items(
        "owner", ItemQuery(source="shadow-src", limit=1, cursor=cursor)
    )
    assert [row["uid"] for row in page2] == ["t-2"]
    page3, cursor3 = store.list_items(
        "owner", ItemQuery(source="shadow-src", limit=1, cursor=cursor2)
    )
    assert [row["uid"] for row in page3] == ["t-3"]
    assert cursor3 is None

    # Unfiltered incremental delta orders other-src (NOW+1m) before shadow-src
    # (visible_since=NOW+2m) and pages cleanly across the boundary.
    delta_since = utc_text((NOW + timedelta(seconds=30)).timestamp())
    read_at = (NOW + timedelta(minutes=3)).timestamp()
    d1, dc1 = store.list_items(
        "owner", ItemQuery(changed_after=delta_since, read_at=read_at, limit=2)
    )
    assert [(row["omnigent.ai:source"], row["uid"]) for row in d1] == [
        ("other-src", "o-1"),
        ("shadow-src", "t-1"),
    ]
    d2, dc2 = store.list_items(
        "owner", ItemQuery(changed_after=delta_since, read_at=read_at, limit=2, cursor=dc1)
    )
    assert [(row["omnigent.ai:source"], row["uid"]) for row in d2] == [
        ("shadow-src", "t-2"),
        ("shadow-src", "t-3"),
    ]
    assert dc2 is None


def test_literal_lookup_stays_within_sqlite_bind_limit_with_many_staging_sources(db_uri):
    from omnigent.stores.task_board_snapshots import digest

    store = TaskBoardStore(db_uri, limits=TaskBoardLimits(max_sources=600))
    rel = {"@type": "Relation", "relation": {"omnigent.ai:depends-on": True}}
    for idx in range(500):
        stg_task = task(f"bare-{idx:03d}")
        meta = {
            "@type": "Group",
            "uid": f"stg-feed-{idx}",
            "updated": STAMP,
            "sequence": 1,
            "omnigent.ai:sourceDisplay": {"version": 1, "asOf": STAMP, "timeZone": "UTC"},
        }
        header = {
            "id": f"snap-{idx}",
            "baseId": None,
            "chunkCount": 1,
            "expectedTaskCount": 1,
            "contentHash": digest({"group": meta, "tasks": [stg_task], "removedUids": []}),
            "coverageFrom": "2025-11-12",
            "coverageTo": "2026-11-13",
        }
        begin_meta = {
            **meta,
            "entries": [],
            "omnigent.ai:sourceDisplay": {
                **meta["omnigent.ai:sourceDisplay"],
                "snapshot": {**header, "operation": "begin"},
            },
        }
        receipt = store.write("owner", f"stg-{idx:03d}", parse(begin_meta), NOW)
        append_header = {
            **header,
            "operation": "append",
            "chunkIndex": 0,
            "sourceGeneration": receipt.snapshot["sourceGeneration"],
        }
        append_body = {
            "@type": "Group",
            "uid": f"stg-feed-{idx}",
            "updated": STAMP,
            "sequence": 1,
            "omnigent.ai:sourceDisplay": {
                "version": 1,
                "asOf": STAMP,
                "timeZone": "UTC",
                "snapshot": append_header,
            },
            "entries": [stg_task],
        }
        store.write("owner", f"stg-{idx:03d}", parse(append_body), NOW)

    refs = {f"bare-{idx:03d}": rel for idx in range(500)}
    store.write("owner", "main", parse(group(task("main-1", relatedTo=refs))), NOW)

    items, _ = store.list_items("owner", ItemQuery(source="main"))
    assert len(items[0]["omnigent.ai:unresolved"]) == 500


# ------------------------------------------------------------ history summary


def _closed_task(uid, *, progress="completed", closed=STAMP, group=("g1", "Group One")):
    return task(
        uid,
        progress=progress,
        progressUpdated=closed,
        **{
            "omnigent.ai:key": uid.upper(),
            "omnigent.ai:group": {"id": group[0], "name": group[1]},
        },
    )


def test_close_counts_split_outcomes_and_reopen_moves(store):
    """Close-hour counters keep done / failed / cancelled and follow reopen + re-close."""
    # Native task projects are project ids, which are uuid hex keys.
    p1, p2 = "1" * 32, "2" * 32
    done = store.native_create("owner", "user:owner", {"title": "A", "project": p1})
    dropped = store.native_create("owner", "user:owner", {"title": "B", "project": p1})
    other = store.native_create("owner", "user:owner", {"title": "C", "project": p2})
    store.native_create("owner", "user:owner", {"title": "D", "project": p1})
    store.native_close("owner", "user:owner", done["uid"], "done")
    store.native_close("owner", "user:owner", dropped["uid"], "cancelled")
    store.native_close("owner", "user:owner", other["uid"], "done")

    counts = store.read_counts("owner")
    assert (counts["closed"], counts["done"], counts["failed"], counts["cancelled"]) == (
        3,
        2,
        0,
        1,
    )
    assert counts["opened"] == 4
    # The distinct-series count costs an item read, so it stays opt-in and bounded.
    assert counts["groups"] is None
    # Native closes use the live clock, so the window follows it too; tasks without a
    # series fall in their project's default series, so the two projects count twice.
    live = datetime.now(UTC)
    bounded = store.read_counts(
        "owner",
        after=utc_text((live - timedelta(minutes=5)).timestamp()),
        before=utc_text((live + timedelta(minutes=5)).timestamp()),
        include_groups=True,
    )
    assert bounded["groups"] == 2
    assert {
        row["project"]: (row["closed"], row["done"], row["cancelled"])
        for row in counts["projects"]
    } == {p1: (2, 1, 1), p2: (1, 1, 0)}

    store.native_reopen("owner", "user:owner", done["uid"])
    reopened = store.read_counts("owner", project=p1)
    assert (reopened["closed"], reopened["done"], reopened["cancelled"]) == (1, 0, 1)
    store.native_close("owner", "user:owner", done["uid"], "done")
    again = store.read_counts("owner", project=p1)
    assert (again["closed"], again["done"], again["cancelled"]) == (2, 1, 1)

    # Day bucket at a whole-hour local offset: one row per project for the local day.
    local_now = datetime.now(UTC) + timedelta(hours=8)
    day = local_now.date().isoformat()
    midnight = local_now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(hours=8)
    window = {
        "after": utc_text(midnight.timestamp()),
        "before": utc_text((midnight + timedelta(days=1)).timestamp()),
    }
    daily = store.read_counts(
        "owner", bucket="day", tz_offset_minutes=480, include_groups=True, **window
    )
    assert "hours" not in daily and "days" in daily
    assert {
        (row["day"], row["project"]): (row["closed"], row["done"], row["cancelled"])
        for row in daily["days"]
    } == {
        (day, p1): (2, 1, 1),
        (day, p2): (1, 1, 0),
    }
    # The same closes fall on the previous local day at UTC+0 only if they crossed its day
    # boundary; at offset 0 the row's day is the UTC day of the close.
    utc_daily = store.read_counts("owner", project=p1, bucket="day", tz_offset_minutes=0)
    assert sum(row["closed"] for row in utc_daily["days"]) == 2

    # A window outside the closes returns no day rows.
    past = midnight - timedelta(days=3)
    assert (
        store.read_counts(
            "owner",
            bucket="day",
            tz_offset_minutes=480,
            after=utc_text(past.timestamp()),
            before=utc_text((past + timedelta(days=1)).timestamp()),
        )["days"]
        == []
    )
    with pytest.raises(ReportError):
        store.read_counts("owner", bucket="week")
    with pytest.raises(ReportError):
        store.read_counts("owner", bucket="day", tz_offset_minutes=1440)


def test_close_counts_failed_split_from_reports(store):
    """A reported failed close lands in failed_n, not cancelled."""
    store.write(
        "owner",
        "example",
        parse(group(_closed_task("f1", progress="failed"), _closed_task("d1"))),
        NOW,
    )
    counts = store.read_counts("owner", project="src:example")
    assert (counts["closed"], counts["done"], counts["failed"], counts["cancelled"]) == (
        2,
        1,
        1,
        0,
    )
    day = store.read_counts("owner", project="src:example", bucket="day")["days"]
    assert [(row["day"], row["done"], row["failed"]) for row in day] == [("2026-11-06", 1, 1)]


def test_project_groups_reads_one_project_in_bounded_statements(db_uri, store):
    """The expanded project's payload does not grow its statement count with task count."""
    owner = "owner"
    base = datetime(2026, 11, 6, 6, 0, tzinfo=UTC).timestamp()

    def write(count: int, source: str) -> None:
        tasks = [
            _closed_task(
                f"{source}-{index}",
                progress=(
                    "completed" if index % 3 == 0 else "failed" if index % 3 == 1 else "cancelled"
                ),
                closed=utc_text(base + index),
                group=(f"g{index % 4}", f"Group {index % 4}"),
            )
            for index in range(count)
        ]
        for offset in range(0, count, 500):
            store.write(owner, source, parse(group(*tasks[offset : offset + 500])), NOW)

    write(10, "small")
    write(400, "large")
    engine = get_or_create_engine(db_uri)
    statements: list[str] = []

    def record(_conn, _cursor, statement, _parameters, _context, _many):
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", record)
    try:
        statements.clear()
        small = store.read_project_groups(owner, "src:small")
        small_count = len(statements)
        statements.clear()
        large = store.read_project_groups(owner, "src:large")
        large_count = len(statements)
        large_statements = list(statements)
    finally:
        event.remove(engine, "before_cursor_execute", record)

    assert small_count == large_count
    assert sum("FROM task_board_items" in statement for statement in large_statements) == 1
    assert large["project"] == "src:large"
    assert len(large["groups"]) == 4
    assert sum(row["closed"] for row in large["groups"]) == 400
    assert sum(row["done"] + row["failed"] + row["cancelled"] for row in large["groups"]) == 400
    for row in large["groups"]:
        assert row["label"] == f"Group {row['group'][-1:]}"
        assert sum(day["closed"] for day in row["days"]) == row["closed"]
        assert row["latest"] is not None
    assert sum(row["closed"] for row in small["groups"]) == 10


async def test_summary_routes_serve_the_expanded_reads(board_client, store):
    owner = "owner@example.com"
    store.write(owner, "example", parse(group(_closed_task("s1"))), NOW)
    response = await board_client.get(
        "/v1/me/tasks/counts",
        params={
            "bucket": "day",
            "tz_offset_minutes": 480,
            "include_groups": "1",
            "from": utc_text((NOW - timedelta(days=1)).timestamp()),
            "to": utc_text((NOW + timedelta(days=1)).timestamp()),
        },
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["days"][0]["project"] == "src:example"
    assert payload["groups"] == 1
    without = (await board_client.get("/v1/me/tasks/counts", params={"bucket": "day"})).json()
    assert without["groups"] is None
    assert (await board_client.get("/v1/me/tasks/counts?bucket=week")).status_code == 422
    assert (
        await board_client.get("/v1/me/tasks/counts?tz_offset_minutes=1440")
    ).status_code == 422
    bounds = {
        "from": utc_text((NOW - timedelta(days=1)).timestamp()),
        "to": utc_text((NOW + timedelta(days=1)).timestamp()),
    }
    groups = await board_client.get(
        "/v1/me/tasks/summary/groups", params={"project": "src:example", **bounds}
    )
    assert groups.status_code == 200
    assert [row["group"] for row in groups.json()["groups"]] == ["g1"]
    # An unbounded expansion would scan every item, so both bounds are required.
    assert (
        await board_client.get("/v1/me/tasks/summary/groups", params={"project": "src:example"})
    ).status_code == 422


def test_item_sessions_reads_only_the_task_spans(store):
    """Task spills stay spans; session metadata is read behind the session routes."""
    import uuid as uuid_module

    owner = "owner"
    first_session, second_session = uuid_module.uuid4().hex, uuid_module.uuid4().hex
    store.write(
        owner,
        "example",
        parse(
            group(
                task(
                    "eng-1",
                    **{
                        "omnigent.ai:workedBy": [
                            {"session": first_session, "from": STAMP, "to": STAMP},
                            {"session": second_session, "from": STAMP, "to": STAMP},
                        ]
                    },
                )
            )
        ),
        NOW,
    )
    payload = store.read_item_sessions(owner, "example", "eng-1")
    assert {row["session"] for row in payload["sessions"]} == {first_session, second_session}
    for row in payload["sessions"]:
        assert row["firstAt"] == STAMP
        assert set(row) == {"session", "firstAt", "lastAt"}
    assert payload["truncated"] is False
    assert store.read_item_sessions(owner, "example", "eng-1", limit=1)["truncated"] is True
    assert store.read_item_sessions(owner, "example", "no-such-task")["sessions"] == []
