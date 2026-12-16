"""Store, compaction, API, and query-plan tests for S9 session -> task reverse index."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from sqlalchemy import event

from omnigent.db.db_models import (
    SqlTaskBoardItem,
    SqlTaskBoardSessionTask,
    workspace_scope,
)
from omnigent.db.utils import get_or_create_engine
from omnigent.errors import OmnigentError
from omnigent.server.auth import UnifiedAuthProvider
from omnigent.server.routes.task_board import create_task_board_router
from omnigent.server.task_board.models import (
    MAX_WORKED_BY_COMPACTED,
    MAX_WORKED_BY_SPANS,
    WORKED_BY_DIGEST_KEY,
    ReportError,
    TaskBoardLimits,
    compact_worked_by,
    normalize_worked_by_session,
    parse_report,
    utc_text,
    utc_timestamp,
)
from omnigent.stores.task_board_snapshots import SnapshotOutcome, digest
from omnigent.stores.task_board_store import SessionTaskQuery, TaskBoardStore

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
async def api_client(store: TaskBoardStore):
    auth = UnifiedAuthProvider(source="header", local_single_user=False)
    app = FastAPI()

    @app.exception_handler(OmnigentError)
    async def _handle_omnigent_error(_request, exc: OmnigentError):
        return JSONResponse({"detail": str(exc)}, status_code=exc.http_status)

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


def _collect_scan_work(node: dict[str, Any], out: list[tuple[str, int]]) -> None:
    node_type = node.get("Node Type", "")
    if isinstance(node_type, str) and "Scan" in node_type:
        actual_rows = int(node.get("Actual Rows", 0) or 0)
        removed = int(node.get("Rows Removed by Filter", 0) or 0) + int(
            node.get("Rows Removed by Index Recheck", 0) or 0
        )
        loops = max(1, int(node.get("Actual Loops", 1) or 1))
        out.append((node_type, (actual_rows + removed) * loops))
    for child in node.get("Plans", []):
        if isinstance(child, dict):
            _collect_scan_work(child, out)


def _index_rows(db_uri: str, owner: str) -> dict[tuple[str, str, str], tuple[float, float]]:
    engine = get_or_create_engine(db_uri)
    with engine.connect() as conn:
        return {
            (str(r[0]), str(r[1]), str(r[2])): (float(r[3]), float(r[4]))
            for r in conn.execute(
                sa.select(
                    SqlTaskBoardSessionTask.session_id,
                    SqlTaskBoardSessionTask.source_id,
                    SqlTaskBoardSessionTask.uid,
                    SqlTaskBoardSessionTask.first_at,
                    SqlTaskBoardSessionTask.last_at,
                ).where(SqlTaskBoardSessionTask.owner_id == owner)
            )
        }


def test_normalize_worked_by_session_handles_prefix_uuid_and_plain() -> None:
    raw_hex = "0123456789abcdef0123456789abcdef"
    dashed = "01234567-89ab-cdef-0123-456789abcdef"
    assert normalize_worked_by_session(raw_hex) == raw_hex
    assert normalize_worked_by_session(dashed) == raw_hex
    assert normalize_worked_by_session(f"session:{dashed}") == raw_hex
    assert normalize_worked_by_session(f"conv_{raw_hex}") == raw_hex
    assert normalize_worked_by_session("session:worker-1") == "worker-1"
    assert normalize_worked_by_session("session:session:worker-1") == "worker-1"
    assert normalize_worked_by_session("worker-1") == "worker-1"
    assert normalize_worked_by_session("bad\x00sid") == ""
    assert normalize_worked_by_session("session:") == ""
    assert normalize_worked_by_session("   ") == ""


def test_report_writes_updates_removals_and_delete_source_maintain_index(
    store: TaskBoardStore, db_uri: str
) -> None:
    owner = "report-idx@example.test"
    sid_hex = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    sid_dashed = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    sid_other = "worker-beta"

    t1_v1 = _task(
        "t-1",
        updated="2026-12-08T03:00:00Z",
        **{
            "omnigent.ai:workedBy": [
                {
                    "session": f"session:{sid_dashed}",
                    "from": "2026-12-08T01:00:00Z",
                    "to": "2026-12-08T01:30:00Z",
                },
                {
                    "session": sid_hex,
                    "from": "2026-12-08T02:00:00Z",
                    "to": "2026-12-08T02:45:00Z",
                },
                {
                    "session": sid_other,
                    "from": "2026-12-08T02:15:00Z",
                },
            ]
        },
    )
    out1 = store.write(owner, "feed-a", _parse(_group(t1_v1)), NOW)
    assert out1.applied == 1

    rows = _index_rows(db_uri, owner)
    assert rows == {
        (sid_hex, "feed-a", "t-1"): (
            utc_timestamp("2026-12-08T01:00:00Z"),
            utc_timestamp("2026-12-08T02:45:00Z"),
        ),
        (sid_other, "feed-a", "t-1"): (
            utc_timestamp("2026-12-08T02:15:00Z"),
            utc_timestamp("2026-12-08T02:15:00Z"),
        ),
    }

    # Older update is held and must not disturb the index.
    t1_older = _task(
        "t-1",
        updated="2026-12-08T02:00:00Z",
        **{"omnigent.ai:workedBy": [{"session": "stale-sess", "from": "2026-12-08T00:30:00Z"}]},
    )
    out_old = store.write(owner, "feed-a", _parse(_group(t1_older)), NOW + timedelta(minutes=1))
    assert len(out_old.held) == 1
    assert _index_rows(db_uri, owner) == rows

    # Newer report drops sid_other and extends sid_hex -> sid_other row is removed.
    t1_v2 = _task(
        "t-1",
        updated="2026-12-08T04:00:00Z",
        **{
            "omnigent.ai:workedBy": [
                {
                    "session": sid_hex,
                    "from": "2026-12-08T01:00:00Z",
                    "to": "2026-12-08T03:50:00Z",
                }
            ]
        },
    )
    out2 = store.write(owner, "feed-a", _parse(_group(t1_v2)), NOW + timedelta(minutes=2))
    assert out2.applied == 1
    assert _index_rows(db_uri, owner) == {
        (sid_hex, "feed-a", "t-1"): (
            utc_timestamp("2026-12-08T01:00:00Z"),
            utc_timestamp("2026-12-08T03:50:00Z"),
        )
    }

    # Deleting source removes all index rows for that source.
    assert store.delete_source(owner, "feed-a") is True
    assert _index_rows(db_uri, owner) == {}


def test_native_lifecycle_and_close_worked_by_maintain_index(
    store: TaskBoardStore, db_uri: str
) -> None:
    owner = "native-idx@example.test"
    s1 = "11111111111111111111111111111111"
    s2 = "22222222222222222222222222222222"

    created = store.native_create(
        owner,
        f"session:{s1}",
        {"title": "Native Indexed", "owner": f"session:{s1}"},
        label="codex",
        host="host-a",
    )
    uid = created["uid"]
    rows_after_create = _index_rows(db_uri, owner)
    assert (s1, "native", uid) in rows_after_create
    s1_first, s1_last = rows_after_create[(s1, "native", uid)]
    assert s1_first == s1_last

    # Transfer owner to s2 (closes s1 span) and let s2 comment (opens s2 span).
    store.native_patch(owner, "user:owner", uid, {"owner": f"session:{s2}"})
    store.native_comment(owner, f"session:{s2}", uid, "Continuing work")
    rows_mid = _index_rows(db_uri, owner)
    assert (s1, "native", uid) in rows_mid
    assert (s2, "native", uid) in rows_mid
    assert rows_mid[(s1, "native", uid)][0] == s1_first
    assert rows_mid[(s1, "native", uid)][1] >= s1_last

    # close_worked_by closes s2's open span and updates s2's last_at in the index.
    archive_ts = (NOW + timedelta(hours=3)).timestamp()
    closed_count = store.close_worked_by(owner, {s2}, archive_ts)
    assert closed_count == 1
    assert store.close_worked_by(owner, {s2}, archive_ts) == 0

    rows_after_close = _index_rows(db_uri, owner)
    assert rows_after_close[(s2, "native", uid)][1] >= archive_ts
    assert rows_after_close[(s2, "native", uid)][0] <= rows_after_close[(s2, "native", uid)][1]


def test_worked_by_compaction_over_200_spans_reported_and_native(
    store: TaskBoardStore, db_uri: str
) -> None:
    owner = "compact-idx@example.test"
    base = datetime(2026, 12, 8, 0, 0, 0, tzinfo=UTC)

    # Unit-check compact_worked_by: earliest 10 + middle open span + newest closed to 200.
    raw_spans: list[dict[str, Any]] = []
    for i in range(250):
        start = utc_text((base + timedelta(minutes=i)).timestamp())
        span: dict[str, Any] = {"session": f"sess-{i:03d}", "from": start}
        if i != 100:  # Keep span 100 open in the middle to verify open-span preservation.
            span["to"] = utc_text((base + timedelta(minutes=i, seconds=30)).timestamp())
        raw_spans.append(span)

    compacted, folded = compact_worked_by(raw_spans)
    assert len(compacted) == MAX_WORKED_BY_SPANS
    assert folded == 50
    kept_sessions = [s["session"] for s in compacted]
    # Earliest 10 preserved
    assert kept_sessions[:10] == [f"sess-{i:03d}" for i in range(10)]
    # Middle open span preserved
    assert "sess-100" in kept_sessions
    # Newest closed spans preserved
    assert kept_sessions[-1] == "sess-249"

    # Reported write with 250 spans succeeds (not rejected 422), compacts body, indexes ALL 250!
    long_task = _task(
        "long-1",
        updated="2026-12-08T10:00:00Z",
        **{"omnigent.ai:workedBy": raw_spans},
    )
    out = store.write(owner, "feed-long", _parse(_group(long_task)), NOW)
    assert out.applied == 1

    got = store.get_item(owner, "feed-long", "long-1")
    assert got is not None
    assert len(got["omnigent.ai:workedBy"]) == MAX_WORKED_BY_SPANS
    assert got["omnigent.ai:workedByCompacted"] == 50
    assert "sess-100" in {s["session"] for s in got["omnigent.ai:workedBy"]}

    # Even compacted-out middle sessions (e.g., sess-050) are indexed in task_board_session_tasks!
    rows = _index_rows(db_uri, owner)
    assert len(rows) == 250
    assert ("sess-050", "feed-long", "long-1") in rows
    assert ("sess-000", "feed-long", "long-1") in rows
    assert ("sess-249", "feed-long", "long-1") in rows

    # Re-sending the exact same 250-span report is idempotent (unchanged == 1).
    out_repeat = store.write(owner, "feed-long", _parse(_group(long_task)), NOW)
    assert out_repeat.unchanged == 1
    assert out_repeat.applied == 0

    # A malformed span at index 220 still fails validation with 422.
    bad_spans = [dict(s) for s in raw_spans]
    bad_spans[220] = {"session": "bad-span", "from": "not-a-timestamp"}
    with pytest.raises(ReportError) as exc_info:
        _parse(_group(_task("bad-long", **{"omnigent.ai:workedBy": bad_spans})))
    assert exc_info.value.status == 422

    # Native task growing past 200 spans compacts cumulatively and keeps historical index rows.
    native = store.native_create(owner, "session:nat-000", {"title": "Long native"})
    nuid = native["uid"]
    # Seed 199 prior closed spans + index rows directly to test crossing 200 -> 201 -> 202.
    seed_spans = [
        {
            "session": f"nat-{i:03d}",
            "from": utc_text((base + timedelta(minutes=i)).timestamp()),
            "to": utc_text((base + timedelta(minutes=i, seconds=10)).timestamp()),
        }
        for i in range(200)
    ]
    with store._writes("seed_native_200_spans") as session:
        row = session.get(SqlTaskBoardItem, (0, owner, "native", nuid))
        assert row is not None
        row.body = {**row.body, "omnigent.ai:workedBy": seed_spans}
        for i in range(1, 200):
            ts = (base + timedelta(minutes=i)).timestamp()
            session.add(
                SqlTaskBoardSessionTask(
                    workspace_id=0,
                    owner_id=owner,
                    session_id=f"nat-{i:03d}",
                    source_id="native",
                    uid=nuid,
                    first_at=ts,
                    last_at=ts + 10.0,
                )
            )
    # 201st span compacts 1; 202nd span compacts 2 cumulatively.
    after_201 = store.native_comment(owner, "session:nat-200", nuid, "Span 201")
    assert len(after_201["omnigent.ai:workedBy"]) == MAX_WORKED_BY_SPANS
    assert after_201["omnigent.ai:workedByCompacted"] == 1
    after_202 = store.native_comment(owner, "session:nat-201", nuid, "Span 202")
    assert len(after_202["omnigent.ai:workedBy"]) == MAX_WORKED_BY_SPANS
    assert after_202["omnigent.ai:workedByCompacted"] == 2
    # Compacted-out nat-010 is still present in task_board_session_tasks!
    native_rows = {
        sid for (sid, src, u) in _index_rows(db_uri, owner) if src == "native" and u == nuid
    }
    assert {"nat-000", "nat-010", "nat-200", "nat-201"} <= native_rows

    # Reverse-ordered spans keep true earliest 10 and true latest 190 in chronological order.
    reversed_spans = [
        {
            "session": f"rev-{i:03d}",
            "from": utc_text((base + timedelta(minutes=i)).timestamp()),
            "to": utc_text((base + timedelta(minutes=i, seconds=30)).timestamp()),
        }
        for i in range(201, 0, -1)
    ]
    rev_kept, rev_folded = compact_worked_by(reversed_spans)
    rev_sessions = [s["session"] for s in rev_kept]
    assert len(rev_kept) == MAX_WORKED_BY_SPANS and rev_folded == 1
    assert rev_sessions[:10] == [f"rev-{i:03d}" for i in range(1, 11)]
    assert rev_sessions[-1] == "rev-201"
    assert "rev-191" in rev_sessions
    assert "rev-011" not in rev_sessions

    # Open spans are never folded even when >MAX_WORKED_BY_SPANS open sessions exist.
    open_201 = [
        {"session": f"op-{i:03d}", "from": utc_text((base + timedelta(minutes=i)).timestamp())}
        for i in range(201)
    ]
    op_kept, op_folded = compact_worked_by(open_201)
    assert len(op_kept) == 201 and op_folded == 0

    # Native task with 201 open spans keeps all 201 open spans so archiving closes the 201st.
    nat_open = store.native_create(owner, "session:nop-000", {"title": "Native 201 open"})
    nop_uid = nat_open["uid"]
    nop_spans = [
        {"session": f"nop-{i:03d}", "from": utc_text((base + timedelta(minutes=i)).timestamp())}
        for i in range(200)
    ]
    with sa.orm.Session(get_or_create_engine(db_uri)) as db_sess, db_sess.begin():
        nrow2 = db_sess.get(SqlTaskBoardItem, (0, owner, "native", nop_uid))
        assert nrow2 is not None
        nrow2.body = {**nrow2.body, "omnigent.ai:workedBy": nop_spans}
        for i in range(1, 200):
            ts = (base + timedelta(minutes=i)).timestamp()
            db_sess.add(
                SqlTaskBoardSessionTask(
                    workspace_id=0,
                    owner_id=owner,
                    session_id=f"nop-{i:03d}",
                    source_id="native",
                    uid=nop_uid,
                    first_at=ts,
                    last_at=ts,
                )
            )
    after_201_open = store.native_comment(owner, "session:nop-200", nop_uid, "201st open")
    assert len(after_201_open["omnigent.ai:workedBy"]) == 201
    assert "omnigent.ai:workedByCompacted" not in after_201_open
    assert store.close_worked_by(owner, {"nop-010"}, (NOW + timedelta(hours=4)).timestamp()) == 1
    # Closing all remaining 200 open spans triggers compaction down to 200 + compacted=1.
    rest_sids = {f"nop-{i:03d}" for i in range(201) if i != 10}
    assert store.close_worked_by(owner, rest_sids, (NOW + timedelta(hours=5)).timestamp()) == 1
    nop_after_all_closed = store.get_item(owner, "native", nop_uid)
    assert nop_after_all_closed is not None
    assert len(nop_after_all_closed["omnigent.ai:workedBy"]) == MAX_WORKED_BY_SPANS
    assert nop_after_all_closed["omnigent.ai:workedByCompacted"] == 1
    assert WORKED_BY_DIGEST_KEY not in nop_after_all_closed
    assert any(sid == "nop-010" and u == nop_uid for (sid, _src, u) in _index_rows(db_uri, owner))

    # Same-version 201-span replay is unchanged; changing only the folded span (even between two
    # sessions that already have wider retained ranges) is held on both report and snapshot writes.
    v1_spans = [
        {
            "session": f"fold-orig-{i:03d}",
            "from": utc_text((base + timedelta(minutes=i)).timestamp()),
            "to": utc_text((base + timedelta(minutes=i, seconds=10)).timestamp()),
        }
        for i in range(201)
    ]
    v1_spans[0]["session"] = "shared-a"
    v1_spans[0]["to"] = utc_text((base + timedelta(minutes=250)).timestamp())
    v1_spans[1]["session"] = "shared-b"
    v1_spans[1]["to"] = utc_text((base + timedelta(minutes=250)).timestamp())
    v1_spans[10]["session"] = "shared-a"
    t_fold = _task(
        "fold-conflict", updated="2026-12-08T10:10:00Z", **{"omnigent.ai:workedBy": v1_spans}
    )
    assert store.write(owner, "compact-feed", _parse(t_fold), NOW).applied == 1
    assert store.write(owner, "compact-feed", _parse(t_fold), NOW).unchanged == 1
    stored_fold = store.get_item(owner, "compact-feed", "fold-conflict")
    assert stored_fold is not None and WORKED_BY_DIGEST_KEY not in stored_fold
    v1_mutated = [dict(s) for s in v1_spans]
    v1_mutated[10]["session"] = "shared-b"
    t_fold_mut = _task(
        "fold-conflict", updated="2026-12-08T10:10:00Z", **{"omnigent.ai:workedBy": v1_mutated}
    )
    out_mut = store.write(owner, "compact-feed", _parse(t_fold_mut), NOW)
    assert out_mut.unchanged == 0 and len(out_mut.held) == 1

    # Snapshot begin -> append -> publish with 201 spans computes hash independently
    # using the documented sort keys (from, to or from, input_index).
    snap_spans = [
        {
            "session": f"snap-s-{i:03d}",
            "from": utc_text((base + timedelta(minutes=i)).timestamp()),
            "to": utc_text((base + timedelta(minutes=i, seconds=10)).timestamp()),
        }
        for i in range(201)
    ]
    snap_meta = {
        "@type": "Group",
        "uid": "snap-201-feed",
        "updated": "2026-12-08T10:20:00Z",
        "omnigent.ai:sourceDisplay": {
            "version": 1,
            "asOf": "2026-12-08T10:20:00Z",
            "timeZone": "UTC",
        },
    }
    snap_task = _task(
        "snap-201-task",
        updated="2026-12-08T10:20:00Z",
        **{"omnigent.ai:workedBy": snap_spans},
    )
    expected_stored_snap_task = {
        **snap_task,
        "omnigent.ai:workedBy": [*snap_spans[:10], *snap_spans[11:]],
        "omnigent.ai:workedByCompacted": 1,
    }
    snap_doc = {
        "group": snap_meta,
        "tasks": [expected_stored_snap_task],
        "removedUids": [],
    }
    snap_hdr = {
        "id": "snap-201-id",
        "baseId": None,
        "chunkCount": 1,
        "expectedTaskCount": 1,
        "contentHash": digest(snap_doc),
        "coverageFrom": "2026-11-01",
        "coverageTo": "2026-12-09",
    }
    s_begin = store.write(
        owner,
        "snap-201-src",
        _parse(
            {
                **snap_meta,
                "entries": [],
                "omnigent.ai:sourceDisplay": {
                    **snap_meta["omnigent.ai:sourceDisplay"],
                    "snapshot": {**snap_hdr, "operation": "begin"},
                },
            }
        ),
        NOW,
    )
    assert isinstance(s_begin, SnapshotOutcome)
    s_gen = s_begin.snapshot["sourceGeneration"]
    store.write(
        owner,
        "snap-201-src",
        _parse(
            {
                **snap_meta,
                "entries": [snap_task],
                "omnigent.ai:sourceDisplay": {
                    **snap_meta["omnigent.ai:sourceDisplay"],
                    "snapshot": {
                        **snap_hdr,
                        "sourceGeneration": s_gen,
                        "operation": "append",
                        "chunkIndex": 0,
                    },
                },
            }
        ),
        NOW,
    )
    s_pub = store.write(
        owner,
        "snap-201-src",
        _parse(
            {
                **snap_meta,
                "entries": [],
                "omnigent.ai:sourceDisplay": {
                    **snap_meta["omnigent.ai:sourceDisplay"],
                    "snapshot": {**snap_hdr, "sourceGeneration": s_gen, "operation": "publish"},
                },
            }
        ),
        NOW,
    )
    assert isinstance(s_pub, SnapshotOutcome)
    assert s_pub.snapshot["phase"] == "published"
    mid_entries, _ = store.list_tasks_by_session(owner, SessionTaskQuery(session="snap-s-010"))
    assert any(e["omnigent.ai:source"] == "snap-201-src" for e in mid_entries)

    # New report or native actor with NUL byte is rejected (422), while an unrelated native edit
    # on a legacy task carrying a preserved NUL span succeeds.
    with pytest.raises(ReportError):
        _parse(
            _task(
                "nul-task",
                updated="2026-12-08T10:25:00Z",
                **{"omnigent.ai:workedBy": [{"session": "bad\x00sid", "from": STAMP}]},
            )
        )
    with pytest.raises(ReportError):
        store.native_create(owner, "session:bad\x00actor", {"title": "Bad actor"})
    leg_nat = store.native_create(owner, "user:owner", {"title": "Legacy NUL span"})
    leg_uid = leg_nat["uid"]
    eng = get_or_create_engine(db_uri)
    if eng.dialect.name != "cockroachdb":
        with sa.orm.Session(eng) as db_sess, db_sess.begin():
            lrow = db_sess.get(SqlTaskBoardItem, (0, owner, "native", leg_uid))
            assert lrow is not None
            lrow.body = {
                **lrow.body,
                "omnigent.ai:workedBy": [{"session": "legacy\x00sid", "from": STAMP}],
            }
        commented = store.native_comment(owner, "user:owner", leg_uid, "Unrelated comment")
        assert commented["uid"] == leg_uid

    # workedByCompacted saturates at schema max instead of overflowing.
    cap_task = _task(
        "cap-task",
        updated="2026-12-08T10:00:00Z",
        **{
            "omnigent.ai:workedBy": reversed_spans,
            "omnigent.ai:workedByCompacted": MAX_WORKED_BY_COMPACTED,
        },
    )
    assert store.write(owner, "compact-feed", _parse(cap_task), NOW).applied == 1
    cap_stored = store.get_item(owner, "compact-feed", "cap-task")
    assert cap_stored is not None
    assert cap_stored["omnigent.ai:workedByCompacted"] == MAX_WORKED_BY_COMPACTED

    # Extreme UTCDateTime boundary round-trips through list_tasks_by_session without error.
    boundary_task = _task(
        "boundary-task",
        updated="2026-12-08T10:05:00Z",
        **{
            "omnigent.ai:workedBy": [
                {"session": "boundary-sess", "from": "9999-12-31T23:59:59.999999Z"}
            ]
        },
    )
    assert store.write(owner, "compact-feed", _parse(boundary_task), NOW).applied == 1
    b_entries, b_cursor = store.list_tasks_by_session(
        owner, SessionTaskQuery(session="boundary-sess")
    )
    assert len(b_entries) == 1 and b_cursor is None
    assert b_entries[0]["omnigent.ai:sessionWork"]["firstAt"].startswith("9999-12-31T23:59:59")


async def test_by_session_api_pagination_visibility_normalization_and_isolation(
    api_client: httpx.AsyncClient,
    store: TaskBoardStore,
) -> None:
    owner = "owner@example.test"
    other_owner = "other@example.test"
    target_hex = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
    target_dashed = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
    base = datetime(2026, 12, 8, 1, 0, 0, tzinfo=UTC)

    # Seed 25 visible tasks across two sources (including 3 tied last_at timestamps)
    # to test default limit=20 pagination, tie-breaking, and multi-source merging.
    feed_a_tasks: list[dict[str, Any]] = []
    for i in range(22):
        ts = base + timedelta(minutes=i)
        feed_a_tasks.append(
            _task(
                f"a-{i:02d}",
                updated=utc_text(ts.timestamp()),
                **{
                    "omnigent.ai:workedBy": [
                        {"session": target_hex, "from": utc_text(ts.timestamp())}
                    ]
                },
            )
        )
    tie_stamp = utc_text((base + timedelta(minutes=30)).timestamp())
    feed_a_tasks.append(
        _task(
            "tie-1",
            updated=tie_stamp,
            **{
                "omnigent.ai:workedBy": [
                    {"session": f"session:{target_dashed}", "from": tie_stamp}
                ]
            },
        )
    )
    feed_a_tasks.append(
        _task(
            "tie-2",
            updated=tie_stamp,
            **{"omnigent.ai:workedBy": [{"session": target_hex, "from": tie_stamp}]},
        )
    )
    resp_a = await api_client.put(
        "/v1/me/tasks/sources/feed-a",
        content=json.dumps(_group(*feed_a_tasks)),
        headers={"Content-Type": "application/jscalendar+json"},
    )
    assert resp_a.status_code == 200

    # A second visible source with the same tie_stamp to verify (last_at, source_id, uid) order.
    resp_b = await api_client.put(
        "/v1/me/tasks/sources/feed-b",
        content=json.dumps(
            _group(
                _task(
                    "tie-0",
                    updated=tie_stamp,
                    **{"omnigent.ai:workedBy": [{"session": target_hex, "from": tie_stamp}]},
                )
            )
        ),
        headers={"Content-Type": "application/jscalendar+json"},
    )
    assert resp_b.status_code == 200

    # Shadow source must NOT appear in /by-session.
    resp_shadow = await api_client.put(
        "/v1/me/tasks/sources/shadow-src",
        content=json.dumps(
            _group(
                _task(
                    "sh-1",
                    updated="2026-12-08T09:00:00Z",
                    **{
                        "omnigent.ai:workedBy": [
                            {"session": target_hex, "from": "2026-12-08T09:00:00Z"}
                        ]
                    },
                ),
                **{"omnigent.ai:shadow": True},
            )
        ),
        headers={"Content-Type": "application/jscalendar+json"},
    )
    assert resp_shadow.status_code == 200

    # Staging snapshot source must NOT appear until published.
    snap_hdr: dict[str, Any] = {
        "id": "snap-1",
        "baseId": None,
        "chunkCount": 1,
        "expectedTaskCount": 1,
        "contentHash": "0" * 64,
        "coverageFrom": "2026-11-01",
        "coverageTo": "2026-12-09",
    }
    snap_begin = _group(
        updated="2026-12-08T08:00:00Z",
        **{
            "omnigent.ai:sourceDisplay": {
                "version": 1,
                "asOf": "2026-12-08T08:00:00Z",
                "timeZone": "UTC",
                "snapshot": {**snap_hdr, "operation": "begin"},
            }
        },
    )
    r_begin = store.write(owner, "staging-src", _parse(snap_begin), NOW)
    assert isinstance(r_begin, SnapshotOutcome)
    snap_append = _group(
        _task(
            "st-1",
            updated="2026-12-08T08:00:00Z",
            **{"omnigent.ai:workedBy": [{"session": target_hex, "from": "2026-12-08T08:00:00Z"}]},
        ),
        updated="2026-12-08T08:00:00Z",
        **{
            "omnigent.ai:sourceDisplay": {
                "version": 1,
                "asOf": "2026-12-08T08:00:00Z",
                "timeZone": "UTC",
                "snapshot": {
                    **snap_hdr,
                    "sourceGeneration": r_begin.snapshot["sourceGeneration"],
                    "operation": "append",
                    "chunkIndex": 0,
                },
            }
        },
    )
    store.write(owner, "staging-src", _parse(snap_append), NOW)

    # Gone task excluded by default, included with include_gone=1.
    store.write(
        owner,
        "gone-src",
        _parse(
            _group(
                _task(
                    "g-1",
                    updated="2026-12-08T07:00:00Z",
                    **{
                        "omnigent.ai:workedBy": [
                            {"session": target_hex, "from": "2026-12-08T07:00:00Z"}
                        ]
                    },
                )
            )
        ),
        NOW,
    )
    store.write(
        owner,
        "gone-src",
        _parse(
            _group(
                updated="2026-12-08T07:05:00Z",
                **{"omnigent.ai:complete": "all"},
            )
        ),
        NOW + timedelta(minutes=5),
    )

    # Other owner and other workspace must be isolated.
    store.write(
        other_owner,
        "feed-a",
        _parse(
            _task(
                "other-owner-task",
                updated="2026-12-08T09:30:00Z",
                **{
                    "omnigent.ai:workedBy": [
                        {"session": target_hex, "from": "2026-12-08T09:30:00Z"}
                    ]
                },
            )
        ),
        NOW,
    )
    with workspace_scope(99):
        store.write(
            owner,
            "feed-a",
            _parse(
                _task(
                    "other-ws-task",
                    updated="2026-12-08T09:30:00Z",
                    **{
                        "omnigent.ai:workedBy": [
                            {"session": target_hex, "from": "2026-12-08T09:30:00Z"}
                        ]
                    },
                )
            ),
            NOW,
        )

    # Page 1 with default limit (20) using dashed + session: query spelling.
    p1_resp = await api_client.get(
        "/v1/me/tasks/by-session",
        params={"session": f"session:{target_dashed}"},
    )
    assert p1_resp.status_code == 200
    p1 = p1_resp.json()
    assert p1["session"] == target_hex
    assert len(p1["entries"]) == 20
    assert "cursor" in p1
    # Top 3 entries are the tied timestamp sorted descending by (source_id, uid):
    # ("feed-b", "tie-0"), ("feed-a", "tie-2"), ("feed-a", "tie-1").
    assert [(e["omnigent.ai:source"], e["uid"]) for e in p1["entries"][:3]] == [
        ("feed-b", "tie-0"),
        ("feed-a", "tie-2"),
        ("feed-a", "tie-1"),
    ]
    assert p1["entries"][0]["omnigent.ai:sessionWork"] == {
        "firstAt": tie_stamp,
        "lastAt": tie_stamp,
    }

    # Page 2 returns remaining 5 items and no cursor.
    p2_resp = await api_client.get(
        "/v1/me/tasks/by-session",
        params={"session": target_hex, "cursor": p1["cursor"]},
    )
    assert p2_resp.status_code == 200
    p2 = p2_resp.json()
    assert len(p2["entries"]) == 5
    assert "cursor" not in p2

    all_ids = [(e["omnigent.ai:source"], e["uid"]) for e in [*p1["entries"], *p2["entries"]]]
    assert len(all_ids) == 25
    assert len(set(all_ids)) == 25
    assert ("shadow-src", "sh-1") not in all_ids
    assert ("staging-src", "st-1") not in all_ids
    assert ("gone-src", "g-1") not in all_ids
    assert ("feed-a", "other-owner-task") not in all_ids
    assert ("feed-a", "other-ws-task") not in all_ids

    # include_gone=1 surfaces the gone task at top (07:00Z > 01:30Z).
    gone_resp = await api_client.get(
        "/v1/me/tasks/by-session",
        params={"session": target_hex, "include_gone": "1", "limit": 5},
    )
    assert gone_resp.status_code == 200
    assert gone_resp.json()["entries"][0]["uid"] == "g-1"
    assert "omnigent.ai:gone" in gone_resp.json()["entries"][0]

    # Double-prefixed session:session:worker normalizes identically in store and HTTP route.
    store.write(
        owner,
        "feed-a",
        _parse(
            _task(
                "dbl-pref",
                updated="2026-12-08T09:40:00Z",
                **{
                    "omnigent.ai:workedBy": [
                        {"session": "session:session:worker-dbl", "from": "2026-12-08T09:40:00Z"}
                    ]
                },
            )
        ),
        NOW,
    )
    dbl_resp = await api_client.get(
        "/v1/me/tasks/by-session",
        params={"session": "session:session:worker-dbl"},
    )
    assert dbl_resp.status_code == 200
    assert dbl_resp.json()["session"] == "worker-dbl"
    assert [e["uid"] for e in dbl_resp.json()["entries"]] == ["dbl-pref"]
    dbl_roundtrip = await api_client.get(
        "/v1/me/tasks/by-session",
        params={"session": dbl_resp.json()["session"]},
    )
    assert dbl_roundtrip.status_code == 200
    assert [e["uid"] for e in dbl_roundtrip.json()["entries"]] == ["dbl-pref"]

    # Invalid / mismatched cursor and blank session fail with 422.
    bad_cursor = await api_client.get(
        "/v1/me/tasks/by-session",
        params={"session": "different-session", "cursor": p1["cursor"]},
    )
    assert bad_cursor.status_code == 422
    bad_session = await api_client.get(
        "/v1/me/tasks/by-session",
        params={"session": "session:"},
    )
    assert bad_session.status_code == 422

    # Unauthenticated fails with 401.
    unauth = await api_client.get(
        "/v1/me/tasks/by-session",
        params={"session": target_hex},
        headers={"X-Forwarded-Email": ""},
    )
    assert unauth.status_code == 401


def test_session_tasks_cost_per_trigger_and_pg_explain(store: TaskBoardStore, db_uri: str) -> None:
    """Writes and by-session reads stay O(touched/page) from 200 to 2,200+ rows."""
    engine = get_or_create_engine(db_uri)
    owner = "cost-s9@example.test"
    target_session = "cccccccccccccccccccccccccccccccc"
    base_dt = datetime(2026, 12, 8, 0, 0, 0, tzinfo=UTC)
    tie_stamp = utc_text((base_dt + timedelta(hours=1)).timestamp())

    def _noise_tasks(start_idx: int, count: int) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for i in range(start_idx, start_idx + count):
            ts = utc_text((base_dt + timedelta(seconds=i)).timestamp())
            out.append(
                {
                    "@type": "Task",
                    "uid": f"noise-{i:04d}",
                    "updated": ts,
                    "created": ts,
                    "title": f"Noise {i}",
                    "progress": "needs-action",
                    "omnigent.ai:workedBy": [{"session": f"other-sess-{i % 40:02d}", "from": ts}],
                }
            )
        return out

    # Seed initial 200 unrelated tasks + 15 tied tasks for target_session + 5 newer tasks.
    store.write(owner, "noise-src", _parse(_group(*_noise_tasks(0, 200))), NOW)
    initial_target = [
        _task(
            f"tie-{i:04d}",
            updated=tie_stamp,
            **{"omnigent.ai:workedBy": [{"session": target_session, "from": tie_stamp}]},
        )
        for i in range(15)
    ] + [
        _task(
            f"new-{i:02d}",
            updated=utc_text((base_dt + timedelta(hours=2, minutes=i)).timestamp()),
            **{
                "omnigent.ai:workedBy": [
                    {
                        "session": target_session,
                        "from": utc_text((base_dt + timedelta(hours=2, minutes=i)).timestamp()),
                    }
                ]
            },
        )
        for i in range(5)
    ]
    store.write(owner, "target-src", _parse(_group(*initial_target)), NOW)

    # Seed 5 unrelated native tasks and 1 target native task for close_worked_by cost check.
    for i in range(5):
        store.native_create(owner, f"session:nat-other-{i}", {"title": f"Nat noise {i}"})
    nat_target = store.native_create(owner, "session:nat-close-1", {"title": "Nat close 1"})
    assert nat_target["uid"]

    captured: list[tuple[str, Any]] = []

    def _record(_conn, _cursor, statement, parameters, _context, _executemany):
        upper = statement.lstrip().upper()
        if upper.startswith(("SELECT", "INSERT", "UPDATE", "DELETE")):
            captured.append((statement, parameters))

    def _measure_round(round_tag: str, close_sid: str, when: datetime) -> dict[str, int]:
        counts: dict[str, int] = {}

        # 1. Single-task report delta write touching 1 session.
        ts = utc_text(when.timestamp())
        captured.clear()
        store.write(
            owner,
            "noise-src",
            _parse(
                _task(
                    f"delta-{round_tag}",
                    updated=ts,
                    **{"omnigent.ai:workedBy": [{"session": f"delta-s-{round_tag}", "from": ts}]},
                )
            ),
            when,
        )
        counts["report_delta"] = len(captured)

        # 2. Native create touching 1 session.
        captured.clear()
        store.native_create(owner, f"session:{close_sid}", {"title": f"Native {round_tag}"})
        counts["native_create"] = len(captured)

        # 3. close_worked_by closing that 1 session (must use index, not scan all native items).
        captured.clear()
        assert (
            store.close_worked_by(owner, {close_sid}, (when + timedelta(minutes=5)).timestamp())
            == 1
        )
        counts["close_worked_by"] = len(captured)

        # 4. list_tasks_by_session page 1 & page 2.
        captured.clear()
        p1, c1 = store.list_tasks_by_session(
            owner, SessionTaskQuery(session=target_session, limit=5)
        )
        assert len(p1) == 5 and c1 is not None
        counts["by_session_p1"] = len(captured)

        captured.clear()
        p2, c2 = store.list_tasks_by_session(
            owner, SessionTaskQuery(session=target_session, limit=5, cursor=c1)
        )
        assert len(p2) == 5 and c2 is not None
        assert not ({e["uid"] for e in p1} & {e["uid"] for e in p2})
        counts["by_session_p2"] = len(captured)

        return counts

    event.listen(engine, "before_cursor_execute", _record)
    try:
        small = _measure_round("r1", "close-s-1", NOW + timedelta(hours=3))

        # Grow noise 11x (200 -> 2,200), tied target rows (15 -> 215), and native tasks (+30).
        store.write(owner, "noise-src", _parse(_group(*_noise_tasks(200, 2000))), NOW)
        extra_ties = [
            _task(
                f"tie-{i:04d}",
                updated=tie_stamp,
                **{"omnigent.ai:workedBy": [{"session": target_session, "from": tie_stamp}]},
            )
            for i in range(15, 215)
        ]
        store.write(owner, "target-src", _parse(_group(*extra_ties)), NOW)
        for i in range(5, 35):
            store.native_create(owner, f"session:nat-other-{i}", {"title": f"Nat noise {i}"})

        large = _measure_round("r2", "close-s-2", NOW + timedelta(hours=4))
        assert large == small, f"statement count grew with data: {small} -> {large}"
        # Project counters, document indexing, indexed mark reset, batched Ask link check, and
        # organizer queue dirty upsert share this O(1) write path.
        assert large["report_delta"] <= 19
        assert large["by_session_p1"] <= 4
        assert large["by_session_p2"] <= 4

        # PostgreSQL EXPLAIN (ANALYZE, FORMAT JSON) on actual captured store SQL + params.
        if engine.dialect.name == "postgresql":
            with engine.begin() as conn:
                conn.exec_driver_sql("ANALYZE task_board_session_tasks")
                conn.exec_driver_sql("ANALYZE task_board_items")
                conn.exec_driver_sql("ANALYZE task_board_sources")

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

            _, c1 = _capture_first(
                "by_session_page1",
                "FROM task_board_session_tasks",
                lambda: store.list_tasks_by_session(
                    owner, SessionTaskQuery(session=target_session, limit=5)
                ),
                20,
            )
            _, c2 = _capture_first(
                "by_session_page2",
                "FROM task_board_session_tasks",
                lambda: store.list_tasks_by_session(
                    owner, SessionTaskQuery(session=target_session, limit=5, cursor=c1)
                ),
                20,
            )
            # Advance deep into the 215-row tie and verify row-value keyset seek stays bounded.
            cur = c2
            for _ in range(10):
                _, cur = store.list_tasks_by_session(
                    owner, SessionTaskQuery(session=target_session, limit=5, cursor=cur)
                )
                assert cur is not None
            _capture_first(
                "by_session_deep_inside_tie",
                "FROM task_board_session_tasks",
                lambda: store.list_tasks_by_session(
                    owner, SessionTaskQuery(session=target_session, limit=5, cursor=cur)
                ),
                20,
            )
            _capture_first(
                "close_worked_by_lookup",
                "FROM task_board_session_tasks",
                lambda: store.close_worked_by(
                    owner, {"nat-close-1"}, (NOW + timedelta(hours=5)).timestamp()
                ),
                20,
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

        # MySQL 8.0 EXPLAIN ANALYZE on a deep page inside the 215-row tie must seek via index.
        if engine.dialect.name == "mysql":
            with engine.begin() as conn:
                conn.exec_driver_sql("ANALYZE TABLE task_board_session_tasks, task_board_items")
            _, cur_m = store.list_tasks_by_session(
                owner, SessionTaskQuery(session=target_session, limit=5)
            )
            for _ in range(11):
                assert cur_m is not None
                _, cur_m = store.list_tasks_by_session(
                    owner, SessionTaskQuery(session=target_session, limit=5, cursor=cur_m)
                )
            assert cur_m is not None
            captured.clear()
            store.list_tasks_by_session(
                owner, SessionTaskQuery(session=target_session, limit=5, cursor=cur_m)
            )
            deep_sql, deep_params = next(
                (stmt, params)
                for stmt, params in captured
                if stmt.lstrip().upper().startswith("SELECT")
                and "FROM task_board_session_tasks" in stmt
            )
            with engine.begin() as conn:
                plan_text = str(
                    conn.exec_driver_sql(f"EXPLAIN ANALYZE {deep_sql}", deep_params).scalar_one()
                )
            assert "Table scan" not in plan_text, f"MySQL used table scan:\n{plan_text}"
            assert "ix_task_board_session_tasks_session_last" in plan_text, plan_text
            for line in plan_text.splitlines():
                if "task_board_session_tasks" in line:
                    m = re.search(r"actual time=[\d.]+\.\.[\d.]+\s+rows=(\d+)\s+loops=(\d+)", line)
                    if m:
                        touched = int(m.group(1)) * int(m.group(2))
                        assert touched <= 20, (
                            f"MySQL deep tie page walked {touched} rows:\n{plan_text}"
                        )

        # preserve_existing compacted update fetches only incoming session PKs, not 2,500 rows.
        hist_uid = "preserve-history-task"
        store.write(
            owner,
            "target-src",
            _parse(
                _task(
                    hist_uid,
                    updated="2026-12-08T06:00:00Z",
                    **{
                        "omnigent.ai:workedBy": [
                            {"session": "hist-0000", "from": "2026-12-08T06:00:00Z"}
                        ],
                        "omnigent.ai:workedByCompacted": 2500,
                    },
                )
            ),
            NOW,
        )
        with sa.orm.Session(engine) as db_sess, db_sess.begin():
            db_sess.bulk_insert_mappings(
                SqlTaskBoardSessionTask,  # type: ignore[arg-type]
                [
                    {
                        "workspace_id": 0,
                        "owner_id": owner,
                        "session_id": f"hist-{i:04d}",
                        "source_id": "target-src",
                        "uid": hist_uid,
                        "first_at": NOW.timestamp(),
                        "last_at": NOW.timestamp(),
                    }
                    for i in range(1, 2501)
                ],
            )
        captured.clear()
        store.write(
            owner,
            "target-src",
            _parse(
                _task(
                    hist_uid,
                    updated="2026-12-08T06:30:00Z",
                    **{
                        "omnigent.ai:workedBy": [
                            {"session": "hist-new-1", "from": "2026-12-08T06:30:00Z"}
                        ],
                        "omnigent.ai:workedByCompacted": 2500,
                    },
                )
            ),
            NOW + timedelta(minutes=30),
        )
        st_selects = [
            stmt
            for stmt, _ in captured
            if stmt.lstrip().upper().startswith("SELECT")
            and "FROM task_board_session_tasks" in stmt
        ]
        assert len(st_selects) == 1 and "session_id" in st_selects[0], st_selects

        # 500-task preserve_existing batch stays batched (<= 5 SELECTs, not 500).
        batch_init = [
            _task(
                f"pb-{i:03d}",
                updated="2026-12-08T06:00:00Z",
                **{
                    "omnigent.ai:workedBy": [
                        {"session": f"pbs-{i:03d}", "from": "2026-12-08T06:00:00Z"}
                    ],
                    "omnigent.ai:workedByCompacted": 10,
                },
            )
            for i in range(500)
        ]
        store.write(owner, "batch-preserve-src", _parse(_group(*batch_init)), NOW)
        batch_upd = [
            _task(
                f"pb-{i:03d}",
                updated="2026-12-08T06:30:00Z",
                **{
                    "omnigent.ai:workedBy": [
                        {"session": f"pbs-next-{i:03d}", "from": "2026-12-08T06:30:00Z"}
                    ],
                    "omnigent.ai:workedByCompacted": 10,
                },
            )
            for i in range(500)
        ]
        captured.clear()
        store.write(
            owner,
            "batch-preserve-src",
            _parse(_group(*batch_upd)),
            NOW + timedelta(minutes=30),
        )
        batch_st_selects = [
            stmt
            for stmt, _ in captured
            if stmt.lstrip().upper().startswith("SELECT")
            and "FROM task_board_session_tasks" in stmt
        ]
        assert 1 <= len(batch_st_selects) <= 5, len(batch_st_selects)
    finally:
        event.remove(engine, "before_cursor_execute", _record)


def test_session_task_model_exported() -> None:
    assert SqlTaskBoardSessionTask.__tablename__ == "task_board_session_tasks"
