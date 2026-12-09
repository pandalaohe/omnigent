"""Task board checklist: close-time snapshots, close gates, reported validation, and cost."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import event

from omnigent.db.utils import get_or_create_engine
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

        large = measure_close_and_read(uid_large)
        assert small == large

        if engine.dialect.name == "postgresql":
            with engine.begin() as conn:
                conn.exec_driver_sql("ANALYZE task_board_items")
                conn.exec_driver_sql("ANALYZE task_board_history")
                conn.exec_driver_sql("ANALYZE task_board_attention")
            captured.clear()
            store.get_item(OWNER, "native", uid_large)
            attention.get(OWNER, f"native/{uid_large}")
            selects = [
                (stmt, params)
                for stmt, params in captured
                if stmt.lstrip().upper().startswith("SELECT")
                and any(
                    tbl in stmt
                    for tbl in ("task_board_items", "task_board_history", "task_board_attention")
                )
            ]
            assert selects
            with engine.begin() as conn:
                conn.exec_driver_sql("SET LOCAL random_page_cost = 1.1")
                for sql, params in selects:
                    plan = conn.exec_driver_sql(
                        f"EXPLAIN (FORMAT JSON) {sql}", params
                    ).scalar_one()
                    nodes: list[dict[str, Any]] = []
                    _collect_plan_nodes(plan[0]["Plan"], nodes)
                    types = [node["Node Type"] for node in nodes]
                    assert "Seq Scan" not in types, (sql, types)
    finally:
        event.remove(engine, "before_cursor_execute", record)
