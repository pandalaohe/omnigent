"""Task board checklist: close-time snapshots, close gates, reported validation, and cost."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import event

from omnigent.db.db_models import (
    SqlTaskBoardAttention,
    SqlTaskBoardHistory,
    SqlTaskBoardItem,
    current_workspace_id,
)
from omnigent.db.utils import get_or_create_engine, run_write_transaction
from omnigent.server.auth import UnifiedAuthProvider
from omnigent.server.routes.task_board import create_task_board_router
from omnigent.server.task_board.models import ReportError, TaskBoardLimits, parse_report, utc_text
from omnigent.stores.task_board_attention_store import AttentionStore
from omnigent.stores.task_board_store import HistoryQuery, TaskBoardStore

STAMP = "2026-12-08T06:30:00Z"
NOW = datetime(2026, 12, 8, 7, 0, 0, tzinfo=UTC)
OWNER = "owner@example.test"
ACTOR = "user:owner@example.test"


def _report_task(uid: str, **changes: Any) -> dict[str, Any]:
    return {
        "@type": "Task",
        "uid": uid,
        "updated": STAMP,
        "created": "2026-12-08T05:15:00Z",
        "title": f"Task {uid}",
        "progress": "needs-action",
        **changes,
    }


def _parse(*tasks: dict[str, Any]):
    payload = {"@type": "Group", "uid": "feed-1", "updated": STAMP, "entries": list(tasks)}
    return parse_report(
        json.dumps(payload).encode(), "application/jscalendar+json", TaskBoardLimits()
    )


@pytest.fixture
def store(db_uri: str) -> TaskBoardStore:
    return TaskBoardStore(db_uri)


@pytest.fixture
def attention(db_uri: str, store: TaskBoardStore) -> AttentionStore:
    return AttentionStore(db_uri, board=store)


def test_native_close_snapshots_checklist_in_history_and_stays_immutable(
    store: TaskBoardStore, attention: AttentionStore
) -> None:
    created = store.native_create(OWNER, ACTOR, {"title": "Ship release checklist"})
    uid = created["uid"]
    ref = f"native/{uid}"

    added_a = attention.checklist_add(OWNER, ACTOR, ref, "Run unit tests")
    line_a = added_a["checklist"][0]["id"]
    attention.checklist_tick(OWNER, ACTOR, ref, line_a, "12 passed")
    added_b = attention.checklist_add(OWNER, ACTOR, ref, "Update docs")
    line_b = added_b["checklist"][1]["id"]

    closed = store.native_close(OWNER, ACTOR, uid, "done", "Docs follow up", close_gate="remind")
    close_entry = [e for e in closed["omnigent.ai:history"] if e["kind"] == "closed"][-1]
    assert [
        (item["id"], item["text"], item["done"], item["state"], item["evidence"])
        for item in close_entry["checklist"]
    ] == [
        (line_a, "Run unit tests", True, "done", "12 passed"),
        (line_b, "Update docs", False, "open", None),
    ]

    # Post-close edits to the live attention checklist must not mutate the close snapshot.
    attention.checklist_tick(OWNER, ACTOR, ref, line_b, "Docs updated later")
    attention.checklist_remove(OWNER, ACTOR, ref, line_a)
    attention.checklist_add(OWNER, ACTOR, ref, "Post-close extra")

    fetched = store.get_item(OWNER, "native", uid)
    assert fetched is not None
    fetched_close = [e for e in fetched["omnigent.ai:history"] if e["kind"] == "closed"][-1]
    assert [
        (item["id"], item["text"], item["done"], item["state"], item["evidence"])
        for item in fetched_close["checklist"]
    ] == [
        (line_a, "Run unit tests", True, "done", "12 passed"),
        (line_b, "Update docs", False, "open", None),
    ]

    history_rows, _ = store.list_history(OWNER, HistoryQuery(source="native", uid=uid))
    history_close = [row for row in history_rows if row["kind"] == "closed"][-1]
    assert len(history_close["checklist"]) == 2
    assert history_close["checklist"][1]["done"] is False


def test_native_close_empty_checklist_and_reopen_reclose_snapshots(
    store: TaskBoardStore, attention: AttentionStore
) -> None:
    created = store.native_create(OWNER, ACTOR, {"title": "Reopenable native task"})
    uid = created["uid"]
    ref = f"native/{uid}"

    first_close = store.native_close(OWNER, ACTOR, uid, "done")
    first_entries = [e for e in first_close["omnigent.ai:history"] if e["kind"] == "closed"]
    assert len(first_entries) == 1
    assert first_entries[0]["checklist"] == []

    store.native_reopen(OWNER, ACTOR, uid)
    added = attention.checklist_add(OWNER, ACTOR, ref, "Verify second pass")
    attention.checklist_tick(OWNER, ACTOR, ref, added["checklist"][0]["id"], "green")

    second_close = store.native_close(OWNER, ACTOR, uid, "done")
    closed_entries = [e for e in second_close["omnigent.ai:history"] if e["kind"] == "closed"]
    assert len(closed_entries) == 2
    assert closed_entries[0]["checklist"] == []
    assert [
        (item["text"], item["done"], item["state"], item["evidence"])
        for item in closed_entries[1]["checklist"]
    ] == [("Verify second pass", True, "done", "green")]


def test_same_disposition_close_retry_preserves_original_snapshot(
    db_uri: str, store: TaskBoardStore, attention: AttentionStore
) -> None:
    created = store.native_create(OWNER, ACTOR, {"title": "Idempotent close retry"})
    uid = created["uid"]
    ref = f"native/{uid}"
    added = attention.checklist_add(OWNER, ACTOR, ref, "Verify after close")
    line_id = added["checklist"][0]["id"]

    first = store.native_close(OWNER, ACTOR, uid, "done", "Deferred", close_gate="remind")
    assert len([e for e in first["omnigent.ai:history"] if e["kind"] == "closed"]) == 1
    assert first["omnigent.ai:history"][-1]["checklist"][0]["done"] is False

    # Mutate live checklist, then retry closing with the same disposition (even carrying the
    # pre-close sequence from a concurrent caller): snapshot stays intact without conflict.
    attention.checklist_tick(OWNER, ACTOR, ref, line_id, "Done later")
    retried = store.native_close(
        OWNER,
        ACTOR,
        uid,
        "done",
        "Retry",
        close_gate="remind",
        expected_sequence=created["sequence"],
    )
    closed_entries = [e for e in retried["omnigent.ai:history"] if e["kind"] == "closed"]
    assert len(closed_entries) == 1
    assert closed_entries[0]["checklist"][0]["done"] is False
    assert retried["sequence"] == first["sequence"]

    # A different-disposition close still enforces expected_sequence.
    with pytest.raises(ReportError) as stale_exc:
        store.native_close(
            OWNER,
            ACTOR,
            uid,
            "cancelled",
            "Stale change",
            expected_sequence=created["sequence"],
        )
    assert stale_exc.value.code == "sequence_conflict"

    # Changing terminal disposition (done -> cancelled) with current sequence still records it.
    changed = store.native_close(
        OWNER,
        ACTOR,
        uid,
        "cancelled",
        "Actually cancelled",
        expected_sequence=first["sequence"],
    )
    changed_entries = [e for e in changed["omnigent.ai:history"] if e["kind"] == "closed"]
    assert len(changed_entries) == 2
    assert changed["progress"] == "cancelled"
    assert changed["omnigent.ai:resolution"] == "cancelled"
    assert changed_entries[1]["checklist"][0]["done"] is True

    # Changing resolution within the same cancelled progress (cancelled -> duplicate) also records.
    duplicate = store.native_close(
        OWNER,
        ACTOR,
        uid,
        "duplicate",
        "Actually duplicate",
        expected_sequence=changed["sequence"],
    )
    assert duplicate["omnigent.ai:resolution"] == "duplicate"
    assert len([e for e in duplicate["omnigent.ai:history"] if e["kind"] == "closed"]) == 3

    # A close that fills the last history slot stays idempotent on same-disposition retry,
    # while a new disposition transition still fails with history_limit.
    tight_store = TaskBoardStore(db_uri, limits=TaskBoardLimits(max_history_per_task=2))
    capped = tight_store.native_create(OWNER, ACTOR, {"title": "History cap"})
    cap_uid = capped["uid"]
    cap_closed = tight_store.native_close(OWNER, ACTOR, cap_uid, "done", "Fill slot 2")
    cap_retry = tight_store.native_close(
        OWNER,
        ACTOR,
        cap_uid,
        "done",
        "Retry at cap",
        expected_sequence=capped["sequence"],
    )
    assert cap_retry["sequence"] == cap_closed["sequence"]
    with pytest.raises(ReportError) as cap_exc:
        tight_store.native_close(OWNER, ACTOR, cap_uid, "cancelled", "Exceeds cap")
    assert cap_exc.value.code == "history_limit"


async def test_checklist_add_done_is_atomic_in_store_and_route(
    store: TaskBoardStore, attention: AttentionStore
) -> None:
    created = store.native_create(OWNER, ACTOR, {"title": "Atomic done mount"})
    ref = f"native/{created['uid']}"

    added = attention.checklist_add(OWNER, ACTOR, ref, "Already verified", done=True)
    assert len(added["checklist"]) == 1
    assert added["checklist"][0]["text"] == "Already verified"
    assert added["checklist"][0]["done"] is True

    app = FastAPI()
    app.include_router(
        create_task_board_router(
            store, auth_provider=UnifiedAuthProvider(source="header", local_single_user=False)
        ),
        prefix="/v1",
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app),
        base_url="http://test",
        headers={"X-Forwarded-Email": OWNER},
    ) as client:
        resp = await client.post(
            "/v1/me/tasks/attention/checklist",
            params={"ref": ref},
            json={"text": "Mounted via HTTP", "done": True},
        )
        assert resp.status_code == 200
        lines = resp.json()["checklist"]
        assert lines[-1]["text"] == "Mounted via HTTP"
        assert lines[-1]["done"] is True


def test_native_close_gate_modes_and_error_paths(
    store: TaskBoardStore, attention: AttentionStore
) -> None:
    # Block mode refuses even with a reason and reports path="checklist".
    blocked_uid = store.native_create(OWNER, ACTOR, {"title": "Block gate task"})["uid"]
    blocked_ref = f"native/{blocked_uid}"
    added = attention.checklist_add(OWNER, ACTOR, blocked_ref, "Required check")
    line_id = added["checklist"][0]["id"]
    with pytest.raises(ReportError) as exc_block:
        store.native_close(OWNER, ACTOR, blocked_uid, "done", "Trying anyway", close_gate="block")
    assert exc_block.value.status == 409
    assert exc_block.value.code == "checklist_incomplete"
    assert exc_block.value.path == "checklist"
    still_open = store.get_item(OWNER, "native", blocked_uid)
    assert still_open is not None and still_open["progress"] == "needs-action"
    assert not any(e["kind"] == "closed" for e in still_open["omnigent.ai:history"])

    # Once ticked, block mode allows close without a reason and snapshots the ticked item.
    attention.checklist_tick(OWNER, ACTOR, blocked_ref, line_id)
    closed_after_tick = store.native_close(OWNER, ACTOR, blocked_uid, "done", close_gate="block")
    assert closed_after_tick["progress"] == "completed"
    assert closed_after_tick["omnigent.ai:history"][-1]["checklist"][0]["done"] is True

    # Remind mode rejects blank reason with path="reason", accepts non-blank reason + event.
    remind_uid = store.native_create(OWNER, ACTOR, {"title": "Remind gate task"})["uid"]
    remind_ref = f"native/{remind_uid}"
    attention.checklist_add(OWNER, ACTOR, remind_ref, "Optional check")
    with pytest.raises(ReportError) as exc_remind:
        store.native_close(OWNER, ACTOR, remind_uid, "done", "   ", close_gate="remind")
    assert exc_remind.value.status == 409
    assert exc_remind.value.code == "checklist_incomplete"
    assert exc_remind.value.path == "reason"
    remind_closed = store.native_close(
        OWNER, ACTOR, remind_uid, "done", "Deferred", close_gate="remind"
    )
    assert remind_closed["omnigent.ai:history"][-1]["checklist"][0]["done"] is False
    assert any(ev["kind"] == "close_reason" for ev in attention.events(OWNER, remind_ref))

    # Off mode allows unticked close with no reason and no close_reason event.
    off_uid = store.native_create(OWNER, ACTOR, {"title": "Off gate task"})["uid"]
    off_ref = f"native/{off_uid}"
    attention.checklist_add(OWNER, ACTOR, off_ref, "Ignored check")
    off_closed = store.native_close(OWNER, ACTOR, off_uid, "done", close_gate="off")
    assert off_closed["omnigent.ai:history"][-1]["checklist"][0]["done"] is False
    assert not any(ev["kind"] == "close_reason" for ev in attention.events(OWNER, off_ref))


def test_reported_checklist_validation_and_roundtrip(store: TaskBoardStore) -> None:
    open_task = _report_task(
        "open-1",
        progress="in-process",
        **{
            "omnigent.ai:checklist": [
                {"state": "done", "text": "Design approved"},
                {"state": "open", "text": "Run DB lanes"},
                {"state": "dropped", "text": "Old step"},
            ]
        },
    )
    closed_task = _report_task(
        "closed-1",
        progress="completed",
        progressUpdated="2026-12-08T06:00:00Z",
        **{
            "omnigent.ai:checklist": [
                {"state": "done", "text": "Tests green"},
                {"state": "dropped", "text": "Skipped"},
            ]
        },
    )
    store.write(OWNER, "feed", _parse(open_task, closed_task), NOW)

    fetched_open = store.get_item(OWNER, "feed", "open-1")
    fetched_closed = store.get_item(OWNER, "feed", "closed-1")
    assert fetched_open is not None
    assert fetched_closed is not None
    assert fetched_open["omnigent.ai:checklist"] == open_task["omnigent.ai:checklist"]
    assert fetched_closed["omnigent.ai:checklist"] == closed_task["omnigent.ai:checklist"]

    for bad_value, expected_code in (
        ("not-a-list", "bad_type"),
        ([{"state": "bogus", "text": "x"}], "bad_value"),
        ([{"state": "open"}], "missing_property"),
        ([{"state": "open", "text": "x" * 501}], "too_long"),
        (None, "bad_value"),
    ):
        with pytest.raises(ReportError) as exc:
            _parse(_report_task("bad", **{"omnigent.ai:checklist": bad_value}))
        assert exc.value.status == 422
        assert exc.value.code == expected_code


def _collect_plan_nodes(node: dict[str, Any], out: list[dict[str, Any]]) -> None:
    if isinstance(node.get("Node Type"), str):
        out.append(node)
    for child in node.get("Plans", []):
        _collect_plan_nodes(child, out)


def test_close_and_card_read_cost_stays_flat_over_unrelated_rows(
    db_uri: str, store: TaskBoardStore, attention: AttentionStore
) -> None:
    """Close writes one history row; card reads touch only the item, history, and attention."""

    def make_native(title: str) -> str:
        uid = store.native_create(OWNER, ACTOR, {"title": title})["uid"]
        ref = f"native/{uid}"
        added = attention.checklist_add(OWNER, ACTOR, ref, "First check")
        attention.checklist_tick(OWNER, ACTOR, ref, added["checklist"][0]["id"], "ok")
        attention.checklist_add(OWNER, ACTOR, ref, "Second check")
        return uid

    uid_small = make_native("Small dataset close")
    uid_large = make_native("Large dataset close")

    engine = get_or_create_engine(db_uri)
    captured: list[tuple[str, Any]] = []

    def record(_conn, _cursor, statement, parameters, _context, _many) -> None:
        captured.append((statement, parameters))

    def measure_close_and_read(uid: str) -> tuple[int, int]:
        captured.clear()
        closed = store.native_close(
            OWNER, ACTOR, uid, "done", "Done with note", close_gate="remind"
        )
        assert len(closed["omnigent.ai:history"][-1]["checklist"]) == 2
        close_stmts = len(captured)

        captured.clear()
        item = store.get_item(OWNER, "native", uid)
        att = attention.get(OWNER, f"native/{uid}")
        assert item is not None and len(att["checklist"]) == 2
        read_stmts = len(captured)
        return close_stmts, read_stmts

    event.listen(engine, "before_cursor_execute", record)
    try:
        small = measure_close_and_read(uid_small)

        noise = [
            _report_task(
                f"noise-{i:04d}",
                updated=utc_text((NOW - timedelta(minutes=i)).timestamp()),
                progress="completed" if i % 2 else "needs-action",
                **{
                    "omnigent.ai:history": [
                        {
                            "id": f"h-{i:04d}",
                            "time": utc_text((NOW - timedelta(minutes=i)).timestamp()),
                            "kind": "closed" if i % 2 else "created",
                        }
                    ]
                },
            )
            for i in range(2000)
        ]
        store.write(OWNER, "noise", _parse(*noise), NOW)
        ws = current_workspace_id()
        now_ts = NOW.timestamp()

        def seed_native_noise(session: Any) -> None:
            session.bulk_save_objects(
                [
                    SqlTaskBoardItem(
                        workspace_id=ws,
                        owner_id=OWNER,
                        source_id="native",
                        uid=f"native-noise-{i:04d}",
                        body={
                            "@type": "Task",
                            "uid": f"native-noise-{i:04d}",
                            "title": f"Native noise {i}",
                            "progress": "completed" if i % 2 else "needs-action",
                            "sequence": 1,
                            "updated": utc_text((NOW - timedelta(minutes=i)).timestamp()),
                        },
                        progress="completed" if i % 2 else "needs-action",
                        group_id="",
                        project_key="",
                        source_updated=(NOW - timedelta(minutes=i)).timestamp(),
                        sequence=1,
                        changed_at=(NOW - timedelta(minutes=i)).timestamp(),
                    )
                    for i in range(2000)
                ]
            )
            session.bulk_save_objects(
                [
                    SqlTaskBoardHistory(
                        workspace_id=ws,
                        owner_id=OWNER,
                        source_id="native",
                        uid=f"native-noise-{i:04d}",
                        entry_id=f"nh-{i:04d}",
                        time=(NOW - timedelta(minutes=i)).timestamp(),
                        kind="closed" if i % 2 else "created",
                        entry={
                            "id": f"nh-{i:04d}",
                            "time": utc_text((NOW - timedelta(minutes=i)).timestamp()),
                            "kind": "closed" if i % 2 else "created",
                        },
                    )
                    for i in range(2000)
                ]
            )
            session.bulk_save_objects(
                [
                    SqlTaskBoardAttention(
                        workspace_id=ws,
                        owner_id=OWNER,
                        ref=f"native/native-noise-{i:04d}",
                        star=0,
                        watch=False,
                        snooze_on_activity=False,
                        checklist=[],
                        updated_at=now_ts,
                    )
                    for i in range(2000)
                ]
            )

        run_write_transaction(store._writes, "seed_native_noise", seed_native_noise)

        large = measure_close_and_read(uid_large)
        assert small == large

        if engine.dialect.name == "postgresql":
            uid_explain = make_native("PG explain close")
            with engine.begin() as conn:
                conn.exec_driver_sql("ANALYZE task_board_items")
                conn.exec_driver_sql("ANALYZE task_board_history")
                conn.exec_driver_sql("ANALYZE task_board_attention")
            captured.clear()
            store.native_close(
                OWNER, ACTOR, uid_explain, "done", "Done with note", close_gate="remind"
            )
            close_selects = [
                (stmt, params)
                for stmt, params in captured
                if stmt.lstrip().upper().startswith("SELECT")
                and any(
                    tbl in stmt
                    for tbl in ("task_board_items", "task_board_history", "task_board_attention")
                )
            ]
            assert close_selects

            captured.clear()
            store.get_item(OWNER, "native", uid_explain)
            attention.get(OWNER, f"native/{uid_explain}")
            read_selects = [
                (stmt, params)
                for stmt, params in captured
                if stmt.lstrip().upper().startswith("SELECT")
                and any(
                    tbl in stmt
                    for tbl in ("task_board_items", "task_board_history", "task_board_attention")
                )
            ]
            assert read_selects
            with engine.begin() as conn:
                conn.exec_driver_sql("SET LOCAL random_page_cost = 1.1")
                for sql, params in [*close_selects, *read_selects]:
                    plan = conn.exec_driver_sql(
                        f"EXPLAIN (ANALYZE, FORMAT JSON) {sql}", params
                    ).scalar_one()
                    nodes: list[dict[str, Any]] = []
                    _collect_plan_nodes(plan[0]["Plan"], nodes)
                    types = [node["Node Type"] for node in nodes]
                    assert "Seq Scan" not in types, (sql, types)
                    for node in nodes:
                        if "Scan" in node["Node Type"]:
                            assert node.get("Actual Rows", 0) <= 5, (sql, node)
    finally:
        event.remove(engine, "before_cursor_execute", record)
