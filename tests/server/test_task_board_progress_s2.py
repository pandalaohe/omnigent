"""Server tests for S2 5+1 classifier truth table, overview/project cursors, and daily history."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from omnigent.db.db_models import (
    SqlConversation,
    SqlConversationMetadata,
    SqlSessionPermission,
    SqlUser,
)
from omnigent.db.utils import get_or_create_engine
from omnigent.errors import OmnigentError
from omnigent.runtime import pending_elicitations
from omnigent.server.auth import LEVEL_OWNER, UnifiedAuthProvider
from omnigent.server.routes.task_board import create_task_board_router
from omnigent.server.task_board.models import TaskBoardLimits, parse_report, utc_text
from omnigent.server.task_board.overview import read_task_board_overview
from omnigent.server.task_board.progress_projection import (
    _digest_future_start_at,
    read_overview_progress,
    read_project_digest,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from omnigent.stores.session_liveness_store import SessionLivenessStore
from omnigent.stores.task_board_snapshots import SnapshotOutcome, digest
from omnigent.stores.task_board_store import TaskBoardStore

OWNER = "alice@example.test"
NOW = datetime(2026, 12, 15, 10, 0, 0, tzinfo=UTC)


def _seed_session(
    db_uri: str,
    *,
    sid: str | None = None,
    parent_id: str | None = None,
    state: str = "idle",
    idle_since: float | None = None,
    next_wake_at: float | None = None,
    host_id: str | None = None,
    last_activity: float | None = None,
) -> str:
    conv_id = sid or uuid4().hex
    root = parent_id or conv_id
    act = int(last_activity if last_activity is not None else NOW.timestamp() - 5)
    with Session(get_or_create_engine(db_uri)) as db, db.begin():
        db.add(
            SqlConversation(
                id=conv_id,
                root_conversation_id=root,
                parent_conversation_id=parent_id,
                agent_id=uuid4().hex,
                created_at=act - 300,
                updated_at=act,
            )
        )
        db.add(
            SqlConversationMetadata(
                id=conv_id,
                host_id=host_id,
                workspace="/opt/work/project" if host_id else None,
                liveness_state=state,
                liveness_owner_id=OWNER,
                liveness_root_id=root,
                liveness_archived=False,
                liveness_last_activity=act,
                idle_since=idle_since,
                next_wake_at=next_wake_at,
            )
        )
        if parent_id is None:
            db.add(
                SqlSessionPermission(
                    conversation_id=root,
                    user_id=OWNER,
                    level=LEVEL_OWNER,
                )
            )
    return conv_id


def _publish_snapshot(
    store: TaskBoardStore,
    source_id: str,
    tasks: list[dict[str, Any]],
    *,
    snapshot_id: str,
    seq: int = 1,
    updated: datetime = NOW,
) -> None:
    stamp = utc_text(updated.timestamp())
    metadata: dict[str, Any] = {
        "@type": "Group",
        "uid": f"group-{source_id}",
        "updated": stamp,
        "sequence": seq,
        "omnigent.ai:sourceDisplay": {"version": 1, "asOf": stamp, "timeZone": "UTC"},
    }
    document = {
        "group": metadata,
        "tasks": sorted(tasks, key=lambda item: item["uid"]),
        "removedUids": [],
    }
    header: dict[str, Any] = {
        "id": snapshot_id,
        "baseId": None,
        "chunkCount": 1,
        "expectedTaskCount": len(tasks),
        "contentHash": digest(document),
        "coverageFrom": "2026-12-15",
        "coverageTo": "2026-12-15",
    }

    def _op(op_name: str, entries: list[dict[str, Any]], **extra: Any) -> Any:
        body = deepcopy(metadata)
        body["entries"] = list(entries)
        body["omnigent.ai:sourceDisplay"]["snapshot"] = {
            **header,
            "operation": op_name,
            **extra,
        }
        return parse_report(
            json.dumps(body).encode(),
            "application/jscalendar+json",
            TaskBoardLimits(),
        )

    receipt = store.write(OWNER, source_id, _op("begin", []), now=updated)
    assert isinstance(receipt, SnapshotOutcome)
    generation = receipt.snapshot["sourceGeneration"]
    store.write(
        OWNER,
        source_id,
        _op("append", tasks, chunkIndex=0, sourceGeneration=generation),
        now=updated,
    )
    store.write(
        OWNER,
        source_id,
        _op("publish", [], sourceGeneration=generation),
        now=updated,
    )


@pytest.fixture
async def progress_env(
    db_uri: str,
) -> AsyncIterator[tuple[httpx.AsyncClient, TaskBoardStore, SessionLivenessStore, str]]:
    store = TaskBoardStore(db_uri)
    conv_store = SqlAlchemyConversationStore(db_uri)
    liveness_store = SessionLivenessStore(conv_store)
    proj_store = SqlAlchemyProjectStore(db_uri)
    with store._writes("seed_owner") as session:
        if session.get(SqlUser, (0, OWNER)) is None:
            session.add(SqlUser(id=OWNER, is_admin=False))
    project = proj_store.create("bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", "Digest Proj", OWNER)

    app = FastAPI()
    app.state.conversation_store = conv_store
    app.state.session_liveness_store = liveness_store
    app.state.project_store = proj_store

    @app.exception_handler(OmnigentError)
    async def _err(_req: Request, exc: OmnigentError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.http_status, content={"error": str(exc), "code": exc.code}
        )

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
        yield client, store, liveness_store, project.id


async def test_5_plus_1_classifier_truth_table_and_8_reasons(
    db_uri: str,
    progress_env: tuple[httpx.AsyncClient, TaskBoardStore, SessionLivenessStore, str],
) -> None:
    _client, store, liveness_store, project_id = progress_env
    now_ts = NOW.timestamp()
    host_offline = "dddd0000000000000000000000000001"

    sid_run = _seed_session(db_uri, state="running")
    sid_bg = _seed_session(db_uri, state="background")
    sid_failed = _seed_session(db_uri, state="failed")
    sid_offline = _seed_session(db_uri, state="idle", idle_since=now_ts - 5, host_id=host_offline)
    sid_timer = _seed_session(
        db_uri, state="idle", idle_since=now_ts - 300, next_wake_at=now_ts + 600
    )
    sid_settling = _seed_session(db_uri, state="idle", idle_since=now_ts - 10)
    sid_inbox_real = _seed_session(db_uri, state="inbox")
    sid_stopped_prose = _seed_session(db_uri, state="idle", idle_since=now_ts - 300)

    # Register real server elicitation only on sid_inbox_real.
    pending_elicitations.record_publish(
        sid_inbox_real,
        {"type": "response.elicitation_request", "elicitation_id": "eli-real", "params": {}},
    )
    try:
        # 1. Empty Ask (0 tasks) -> not_moving / unassigned (never done)
        store.create_ask(
            OWNER,
            project_key=project_id,
            title="Empty 0-task ask",
            origin_session_id=sid_run,
            now=NOW,
        )

        # 2. Accepted Ask whose item still references a running session -> stays done!
        accepted_ask = store.create_ask(
            OWNER, project_key=project_id, title="Accepted ask", now=NOW
        )["ask"]
        acc_task = store.native_create(
            OWNER,
            "user:alice",
            {
                "title": "Accepted work",
                "project": project_id,
                "owner": f"session:{sid_run}",
                "progress": "in-process",
            },
        )
        store.update_ask_link(
            OWNER,
            accepted_ask["ask_id"],
            source_id="native",
            uid=acc_task["uid"],
            action="confirm",
            now=NOW,
        )
        acc_offer = store.create_acceptance_offer(
            OWNER,
            source_id="native",
            ask_id=accepted_ask["ask_id"],
            project_key=project_id,
            now=NOW,
        )
        store.respond_acceptance_offer(
            OWNER, acc_offer["offer_id"], decision="accept", now=NOW + timedelta(seconds=1)
        )

        # 3. Feed tasks exercising 5+1 statuses, 8 not_moving reasons, and _digest_future_start_at.
        stale_ts = utc_text((NOW - timedelta(hours=80)).timestamp())
        feed_tasks = [
            {
                "@type": "Task",
                "uid": "t-shelved-old",
                "updated": utc_text((NOW - timedelta(days=35)).timestamp()),
                "title": "Old shelved 35d",
                "keywords": {"shelved": True},
                "omnigent.ai:shelvedAt": utc_text((NOW - timedelta(days=35)).timestamp()),
            },
            {
                "@type": "Task",
                "uid": "t-await-completed",
                "updated": utc_text(now_ts),
                "title": "Await acceptance over completed",
                "progress": "completed",
                "omnigent.ai:acceptance": {
                    "offerId": "feed-offer-1",
                    "state": "pending",
                    "offeredAt": utc_text(now_ts),
                    "deliverySummary": "Build done",
                },
            },
            {
                "@type": "Task",
                "uid": "t-needs-prompt",
                "updated": utc_text(now_ts),
                "title": "Needs approval prompt",
                "omnigent.ai:owner": f"session:{sid_inbox_real}",
            },
            {
                "@type": "Task",
                "uid": "t-running-bg",
                "updated": utc_text(now_ts),
                "title": "Running background",
                "omnigent.ai:owner": f"session:{sid_bg}",
            },
            {
                "@type": "Task",
                "uid": "t-fail",
                "updated": utc_text(now_ts),
                "title": "Failed session task",
                "omnigent.ai:owner": f"session:{sid_failed}",
            },
            {
                "@type": "Task",
                "uid": "t-offline",
                "updated": utc_text(now_ts),
                "title": "Host offline task",
                "omnigent.ai:owner": f"session:{sid_offline}",
            },
            {
                "@type": "Task",
                "uid": "t-blocker",
                "updated": utc_text(now_ts),
                "title": "Prereq item",
                "progress": "in-process",
                "omnigent.ai:owner": f"session:{sid_run}",
            },
            {
                "@type": "Task",
                "uid": "t-blocked",
                "updated": utc_text(now_ts),
                "title": "Depends on blocker",
                "relatedTo": {
                    "ci-feed/t-blocker": {"@type": "Relation", "relation": {"depends-on": True}}
                },
            },
            {
                "@type": "Task",
                "uid": "t-stopped-prose",
                "updated": utc_text(now_ts),
                "title": "Done? Maybe needs_reply? Do not guess!",
                "omnigent.ai:owner": f"session:{sid_stopped_prose}",
            },
            {
                "@type": "Task",
                "uid": "t-stale-72h",
                "updated": stale_ts,
                "title": "Stale 80h in-process",
                "progress": "in-process",
            },
            {
                "@type": "Task",
                "uid": "t-timer",
                "updated": utc_text(now_ts),
                "title": "Scheduled via timer",
                "omnigent.ai:owner": f"session:{sid_timer}",
            },
            {
                "@type": "Task",
                "uid": "t-active-deadline",
                "updated": utc_text(now_ts),
                "title": "Started yesterday with future due",
                "start": (NOW - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%S"),
                "due": (NOW + timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%S"),
                "timeZone": "Etc/UTC",
                "omnigent.ai:owner": f"session:{sid_settling}",
            },
            {
                "@type": "Task",
                "uid": "t-unknown-telem",
                "updated": utc_text(now_ts),
                "title": "Missing liveness session",
                "omnigent.ai:owner": f"session:{'9' * 32}",
            },
        ]
        _publish_snapshot(store, "ci-feed", feed_tasks, snapshot_id="s-1")
        store.assign_source_project(OWNER, "ci-feed", project_id)

        # Stopped session with prose regex NEVER triggers needs_you; remains session_stopped.
        digest = read_project_digest(
            store,
            OWNER,
            project=project_id,
            liveness_store=liveness_store,
            online_hosts=(),
            page_size=50,
            in_progress_limit=50,
            now=(NOW + timedelta(seconds=2)).timestamp(),
        )

        cards_by_title = {
            c["title"]: c
            for c in (
                *digest["in_progress"]["items"],
                *digest["recent_done_48h"]["items"],
            )
        }
        assert cards_by_title["Empty 0-task ask"]["status"] == "not_moving"
        assert cards_by_title["Empty 0-task ask"]["reason_code"] == "unassigned"
        assert cards_by_title["Accepted ask"]["status"] == "done"
        assert cards_by_title["Accepted ask"]["outcome_code"] == "accepted"
        assert cards_by_title["Await acceptance over completed"]["status"] == "awaiting_acceptance"
        assert cards_by_title["Needs approval prompt"]["status"] == "needs_you"
        assert cards_by_title["Running background"]["status"] == "running"
        assert cards_by_title["Failed session task"]["reason_code"] == "session_failed"
        assert cards_by_title["Host offline task"]["reason_code"] == "host_offline"
        assert cards_by_title["Depends on blocker"]["reason_code"] == "blocked_by_item"
        assert cards_by_title["Depends on blocker"]["blocker_title"] == "Prereq item"
        assert cards_by_title["Done? Maybe needs_reply? Do not guess!"]["status"] == "not_moving"
        assert (
            cards_by_title["Done? Maybe needs_reply? Do not guess!"]["reason_code"]
            == "session_stopped"
        )
        assert cards_by_title["Stale 80h in-process"]["reason_code"] == "inactive_72h"
        assert cards_by_title["Scheduled via timer"]["reason_code"] == "scheduled_future"
        assert cards_by_title["Started yesterday with future due"]["reason_code"] == "unassigned"
        assert cards_by_title["Missing liveness session"]["reason_code"] == "telemetry_unknown"
        assert digest["shelved"]["older_than_30d_count"] == 1

        # overview.py future_planned_at stays intact; _digest_future_start_at checks start only.
        overview_payload = read_task_board_overview(
            store, OWNER, project=project_id, liveness_store=liveness_store, now=now_ts
        )
        later_uids = {item["uid"] for item in overview_payload["timeline"]["later"]["items"]}
        assert "t-active-deadline" in later_uids

        # Confirm _digest_future_start_at directly on open row.
        from omnigent.server.task_board.overview import _summarize_open_row

        with store._writes("check_row") as sess:
            from omnigent.db.db_models import SqlTaskBoardItem

            row = sess.get(SqlTaskBoardItem, (0, OWNER, "ci-feed", "t-active-deadline"))
            assert row is not None
            assert _digest_future_start_at(_summarize_open_row(row), now_ts) is None
    finally:
        pending_elicitations.reset_for_tests()


async def test_overview_progress_filters_keyset_paging_and_eager_expiry(
    db_uri: str,
    progress_env: tuple[httpx.AsyncClient, TaskBoardStore, SessionLivenessStore, str],
) -> None:
    client, store, liveness_store, _proj_id = progress_env
    sid_run = _seed_session(db_uri, state="running")
    sid_stop = _seed_session(db_uri, state="idle", idle_since=NOW.timestamp() - 400)

    # Project 1: need (pending acceptance expired before read -> eager settles to auto_accepted)
    a1 = store.create_ask(OWNER, project_key="proj-need", title="Need ask", now=NOW)["ask"]
    store.create_acceptance_offer(
        OWNER,
        source_id="native",
        ask_id=a1["ask_id"],
        project_key="proj-need",
        auto_accept_days=3,
        now=NOW - timedelta(days=4),
    )
    # Project 2: need (active pending offer)
    a2 = store.create_ask(OWNER, project_key="proj-await", title="Pending offer", now=NOW)["ask"]
    store.create_acceptance_offer(
        OWNER,
        source_id="native",
        ask_id=a2["ask_id"],
        project_key="proj-await",
        auto_accept_days=3,
        now=NOW,
    )
    # Project 3: running
    store.native_create(
        OWNER,
        "user:alice",
        {"title": "Running item", "project": "proj-run", "owner": f"session:{sid_run}"},
    )
    # Project 4: stopped
    store.native_create(
        OWNER,
        "user:alice",
        {"title": "Stopped item", "project": "proj-stop", "owner": f"session:{sid_stop}"},
    )
    # Project 5: old closed > 7d excluded from default 7d backfill
    old_item = store.native_create(
        OWNER, "user:alice", {"title": "Ancient item", "project": "proj-old"}
    )
    store.native_close(
        OWNER,
        "user:alice",
        old_item["uid"],
        disposition="done",
    )
    # Mark ancient item closed_key back in time via update so backfill excludes it.
    with store._writes("backdate") as s:
        from omnigent.db.db_models import SqlTaskBoardItem

        row = s.get(SqlTaskBoardItem, (0, OWNER, "native", old_item["uid"]))
        assert row is not None
        row.closed_key = (NOW - timedelta(days=20)).timestamp()
        row.changed_at = (NOW - timedelta(days=20)).timestamp()

    p1 = read_overview_progress(
        store, OWNER, liveness_store=liveness_store, page_size=2, now=NOW.timestamp()
    )
    assert p1["view_kind"] == "projects"
    assert p1["rows"] == []
    assert p1["filter_counts"]["need"] == 1  # proj-need settled eagerly on read!
    assert p1["filter_counts"]["running"] == 1
    assert p1["filter_counts"]["stopped"] == 1
    assert p1["filter_counts"]["all"] == 4  # proj-old > 7d excluded; proj-need within 7d backfill!
    assert len(p1["projects"]) == 2
    assert p1["has_more"] is True
    assert p1["next_cursor"] is not None

    p2 = read_overview_progress(
        store,
        OWNER,
        liveness_store=liveness_store,
        page_size=2,
        cursor=p1["next_cursor"],
        now=NOW.timestamp(),
    )
    assert len(p2["projects"]) == 2
    assert p2["has_more"] is False

    # HTTP route filter=running
    resp = await client.get(
        "/v1/me/tasks/progress/overview", params={"filter": "running", "page_size": 4}
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["view_kind"] == "projects"
    assert body["rows"] == []
    assert [p["project_key"] for p in body["projects"]] == ["proj-run"]


async def test_project_digest_append_only_daily_reopen_landed_once_and_cursors(
    progress_env: tuple[httpx.AsyncClient, TaskBoardStore, SessionLivenessStore, str],
) -> None:
    client, store, _liveness, proj_id = progress_env
    day1 = (datetime.now(UTC) - timedelta(days=2)).replace(
        hour=14, minute=0, second=0, microsecond=0
    )
    day2 = (datetime.now(UTC) - timedelta(days=1)).replace(
        hour=15, minute=0, second=0, microsecond=0
    )

    # T8: Item closed on Day 1 then reopened on Day 2 retains Day 1 history row.
    ask_reopen = store.create_ask(OWNER, project_key=proj_id, title="Reopen ask", now=day1)["ask"]
    task = store.native_create(
        OWNER,
        "user:alice",
        {"title": "Reopened step", "project": proj_id},
    )
    store.update_ask_link(
        OWNER,
        ask_reopen["ask_id"],
        source_id="native",
        uid=task["uid"],
        action="confirm",
        now=day1,
    )
    store.native_close(OWNER, "user:alice", task["uid"], disposition="done")
    # Backdate history & item timestamps cleanly to Day 1, then reopen today.
    with store._writes("reopen_t8_timestamps") as sess:
        from sqlalchemy import select as sa_select

        from omnigent.db.db_models import SqlTaskBoardHistory

        for h in sess.scalars(sa_select(SqlTaskBoardHistory)):
            if h.uid == task["uid"]:
                h.time = (day1 + timedelta(minutes=30)).timestamp()
    store.native_reopen(OWNER, "user:alice", task["uid"])

    day1_digest = await client.get(
        "/v1/me/tasks/progress/project",
        params={"project": proj_id, "day": day1.date().isoformat(), "tz_offset_minutes": 0},
    )
    assert day1_digest.status_code == 200
    groups = day1_digest.json()["recent_24h"]["groups"]
    assert any(
        ev["kind"] == "closed"
        for g in groups
        if g["ask_id"] == ask_reopen["ask_id"]
        for ev in g["events"]
    )

    # Landed-once check: accept an offer via HTTP, verify landed_notice appears on Day 2 only.
    offer = store.create_acceptance_offer(
        OWNER,
        source_id="native",
        ask_id=ask_reopen["ask_id"],
        project_key=proj_id,
        delivery_summary="Done v1",
        auto_accept_days=3,
        now=day2,
    )
    bad_reject = await client.post(
        f"/v1/me/tasks/offers/{offer['offer_id']}/respond",
        json={"decision": "reject", "feedback": ""},
    )
    assert bad_reject.status_code == 422

    accepted = await client.post(
        f"/v1/me/tasks/offers/{offer['offer_id']}/respond",
        json={"decision": "accept", "tz_offset_minutes": 0},
    )
    assert accepted.status_code == 200
    today_str = datetime.now(UTC).date().isoformat()
    today_digest = read_project_digest(store, OWNER, project=proj_id, day=today_str)
    landed = [g for g in today_digest["recent_24h"]["groups"] if g.get("landed_notice")]
    assert len(landed) == 1

    # Next day shows zero landed notices for that already-landed offer.
    tomorrow_str = (datetime.now(UTC) + timedelta(days=1)).date().isoformat()
    tomorrow_digest = read_project_digest(store, OWNER, project=proj_id, day=tomorrow_str)
    assert [g for g in tomorrow_digest["recent_24h"]["groups"] if g.get("landed_notice")] == []

    # Keyset pagination check across 7 open Asks (first 5, cursor to remaining 2).
    for idx in range(7):
        store.create_ask(
            OWNER,
            project_key=proj_id,
            title=f"Paginated Ask {idx}",
            now=day2 + timedelta(minutes=idx),
        )
    page1 = await client.get(
        "/v1/me/tasks/progress/project",
        params={"project": proj_id, "in_progress_limit": 5, "page_size": 5},
    )
    assert page1.status_code == 200
    b1 = page1.json()["in_progress"]
    assert len(b1["items"]) == 5
    assert b1["has_more"] is True
    assert b1["next_cursor"] is not None

    page2 = await client.get(
        "/v1/me/tasks/progress/project",
        params={"project": proj_id, "open_cursor": b1["next_cursor"], "page_size": 5},
    )
    b2 = page2.json()["in_progress"]
    assert len(b2["items"]) == 2
    assert b2["has_more"] is False
    seen = {x["ask_id"] for x in b1["items"]} | {x["ask_id"] for x in b2["items"]}
    assert len(seen) == 7


async def test_overview_need_and_stopped_rows_views_and_filtering(
    db_uri: str,
    progress_env: tuple[httpx.AsyncClient, TaskBoardStore, SessionLivenessStore, str],
) -> None:
    client, store, _liveness_store, project_id = progress_env
    now_dt = datetime.now(UTC)
    now_ts = now_dt.timestamp()

    sid_failed = _seed_session(db_uri, state="failed", last_activity=now_ts - 60)
    sid_stopped = _seed_session(
        db_uri, state="idle", idle_since=now_ts - 400, last_activity=now_ts - 400
    )
    sid_sched = _seed_session(
        db_uri,
        state="idle",
        idle_since=now_ts - 300,
        next_wake_at=now_ts + 3600,
        last_activity=now_ts - 300,
    )

    # awaiting_acceptance Ask
    ask_offer = store.create_ask(
        OWNER, project_key=project_id, title="Offer pending row", now=now_dt
    )["ask"]
    store.create_acceptance_offer(
        OWNER,
        source_id="native",
        ask_id=ask_offer["ask_id"],
        project_key=project_id,
        auto_accept_days=3,
        now=now_dt,
    )

    # needs_you, session_failed, inactive_72h, session_stopped, unassigned, scheduled_future
    stale_80h = utc_text(now_ts - 80 * 3600)
    _publish_snapshot(
        store,
        "overview-rows-feed",
        [
            {
                "@type": "Task",
                "uid": "row-needs-you",
                "updated": utc_text(now_ts - 10),
                "title": "Waiting on user decision",
                "progress": "in-process",
                "omnigent.ai:waiting": {
                    "on": "user",
                    "since": utc_text(now_ts - 600),
                    "note": "Pick auth mode",
                },
            },
            {
                "@type": "Task",
                "uid": "row-failed",
                "updated": utc_text(now_ts - 20),
                "title": "Failed session task",
                "progress": "in-process",
                "omnigent.ai:owner": f"session:{sid_failed}",
            },
            {
                "@type": "Task",
                "uid": "row-inactive-72h",
                "updated": stale_80h,
                "title": "Inactive 80h task",
                "progress": "in-process",
            },
            {
                "@type": "Task",
                "uid": "row-stopped",
                "updated": utc_text(now_ts - 30),
                "title": "Stopped session task",
                "progress": "in-process",
                "omnigent.ai:owner": f"session:{sid_stopped}",
            },
            {
                "@type": "Task",
                "uid": "row-unassigned",
                "updated": utc_text(now_ts - 40),
                "title": "Unassigned open task",
                "progress": "needs-action",
            },
            {
                "@type": "Task",
                "uid": "row-scheduled",
                "updated": utc_text(now_ts - 50),
                "title": "Scheduled future wake task",
                "progress": "in-process",
                "omnigent.ai:owner": f"session:{sid_sched}",
            },
        ],
        snapshot_id="rows-1",
    )
    store.assign_source_project(OWNER, "overview-rows-feed", project_id)

    all_resp = await client.get("/v1/me/tasks/progress/overview", params={"filter": "all"})
    assert all_resp.status_code == 200
    all_body = all_resp.json()
    assert all_body["view_kind"] == "projects"
    assert all_body["rows"] == []
    assert all_body["filter_counts"]["need"] == 4
    assert all_body["filter_counts"]["stopped"] == 2

    need_p1 = await client.get(
        "/v1/me/tasks/progress/overview", params={"filter": "need", "page_size": 2}
    )
    assert need_p1.status_code == 200
    nb1 = need_p1.json()
    assert nb1["view_kind"] == "action_rows"
    assert nb1["projects"] == []
    assert len(nb1["rows"]) == 2
    assert nb1["has_more"] is True
    assert nb1["next_cursor"] is not None

    need_p2 = await client.get(
        "/v1/me/tasks/progress/overview",
        params={"filter": "need", "cursor": nb1["next_cursor"], "page_size": 2},
    )
    assert need_p2.status_code == 200
    nb2 = need_p2.json()
    assert nb2["view_kind"] == "action_rows"
    assert nb2["has_more"] is False
    need_rows = {row["title"]: row for row in [*nb1["rows"], *nb2["rows"]]}
    assert set(need_rows) == {
        "Offer pending row",
        "Waiting on user decision",
        "Failed session task",
        "Inactive 80h task",
    }
    assert need_rows["Offer pending row"]["actions"] == ["accept", "reject"]
    assert need_rows["Waiting on user decision"]["actions"] == ["handle"]
    assert need_rows["Failed session task"]["actions"] == [
        "view_failed_session",
        "resume_new_session",
        "shelve",
    ]
    assert need_rows["Inactive 80h task"]["actions"] == ["resume_new_session", "shelve"]

    stop_resp = await client.get(
        "/v1/me/tasks/progress/overview", params={"filter": "stopped", "page_size": 10}
    )
    assert stop_resp.status_code == 200
    sb = stop_resp.json()
    assert sb["view_kind"] == "recovery_rows"
    assert sb["projects"] == []
    stop_reasons = {row["title"]: row["reason_code"] for row in sb["rows"]}
    assert stop_reasons == {
        "Failed session task": "session_failed",
        "Stopped session task": "session_stopped",
    }
    assert "Unassigned open task" not in stop_reasons
    assert "Scheduled future wake task" not in stop_reasons


async def test_inprocess_missing_activity_ts_never_triggers_inactive_72h_from_db_changed_at(
    db_uri: str,
    progress_env: tuple[httpx.AsyncClient, TaskBoardStore, SessionLivenessStore, str],
) -> None:
    from omnigent.db.db_models import SqlTaskBoardItem
    from omnigent.server.task_board.progress_projection import (
        _item_activity_ts,
        _OpenItemSummary,
    )

    _client, store, liveness_store, project_id = progress_env
    assert (
        _item_activity_ts(
            _OpenItemSummary(
                source_id="native",
                uid="u-1",
                project_key="p1",
                group_id="",
                key=None,
                title="No body activity",
                progress="in-process",
                shelved=False,
                waiting_on=None,
                waiting_note=None,
                waiting_since_ts=None,
                has_non_native_live_span=False,
                non_native_live_sessions=(),
                unended_native_spans=(),
                worked_session_ids=(),
                linked_session_ids=(),
                last_activity_ts=None,
                started_ts=None,
                updated_ts=None,
                sequence=0,
                changed_at=NOW.timestamp() - 100 * 3600,
                start_ts=None,
                due_ts=None,
                recur_summary=None,
                has_continue_after=False,
            ),
            {},
        )
        is None
    )

    created = store.native_create(
        OWNER, "user:alice", {"title": "In-process missing timestamps", "project": project_id}
    )
    with Session(get_or_create_engine(db_uri)) as db, db.begin():
        row = db.get(SqlTaskBoardItem, (0, OWNER, "native", created["uid"]))
        assert row is not None
        stripped_body = dict(row.body)
        stripped_body["progress"] = "in-process"
        stripped_body.pop("updated", None)
        stripped_body.pop("omnigent.ai:workedBy", None)
        row.body = stripped_body
        row.progress = "in-process"
        row.changed_at = NOW.timestamp() - 90 * 3600

    digest = read_project_digest(
        store,
        OWNER,
        project=project_id,
        liveness_store=liveness_store,
        online_hosts=(),
        now=NOW.timestamp(),
    )
    item_card = next(
        c for c in digest["in_progress"]["items"] if c["title"] == "In-process missing timestamps"
    )
    assert item_card["reason_code"] != "inactive_72h"
    assert item_card["reason_code"] == "unassigned"


async def test_standalone_old_closed_item_auto_accepted_appears_in_48h_on_notice_day_only(
    db_uri: str,
    progress_env: tuple[httpx.AsyncClient, TaskBoardStore, SessionLivenessStore, str],
) -> None:
    from omnigent.db.db_models import SqlTaskBoardItem

    _client, store, liveness_store, project_id = progress_env
    old_item = store.native_create(
        OWNER, "user:alice", {"title": "Old closed accepted today", "project": project_id}
    )
    store.native_close(OWNER, "user:alice", old_item["uid"], disposition="done")
    with Session(get_or_create_engine(db_uri)) as db, db.begin():
        row = db.get(SqlTaskBoardItem, (0, OWNER, "native", old_item["uid"]))
        assert row is not None
        four_days_ago = (NOW - timedelta(days=4)).timestamp()
        row.closed_key = four_days_ago
        row.changed_at = four_days_ago

    store.create_acceptance_offer(
        OWNER,
        source_id="native",
        uid=old_item["uid"],
        project_key=project_id,
        auto_accept_days=3,
        now=NOW - timedelta(days=3, hours=1),
    )

    # Day 1 (notice day): eager expiry sets decided_at=NOW & daily_notice_date=2026-12-15.
    proj_day1 = read_project_digest(
        store,
        OWNER,
        project=project_id,
        liveness_store=liveness_store,
        online_hosts=(),
        now=NOW.timestamp(),
    )
    done_items = proj_day1["recent_done_48h"]["items"]
    assert [it["title"] for it in done_items] == ["Old closed accepted today"]
    assert done_items[0]["outcome_code"] == "auto_accepted"
    assert done_items[0]["closed_at"] == utc_text(NOW.timestamp())
    assert proj_day1["top_line"]["counts"]["done_48h"] == 1

    ov_day1 = read_overview_progress(
        store,
        OWNER,
        liveness_store=liveness_store,
        now=NOW.timestamp(),
    )
    assert ov_day1["totals"]["done_48h"] == 1
    assert [p["counts"]["done_48h"] for p in ov_day1["projects"]] == [1]

    # Day 2 (+25h, <48h from decided_at, next local day): excluded by notice-day gate.
    next_day_ts = (NOW + timedelta(days=1, hours=1)).timestamp()
    proj_day2 = read_project_digest(
        store,
        OWNER,
        project=project_id,
        liveness_store=liveness_store,
        online_hosts=(),
        now=next_day_ts,
    )
    assert proj_day2["recent_done_48h"]["items"] == []
    assert proj_day2["top_line"]["counts"]["done_48h"] == 0

    ov_day2 = read_overview_progress(
        store,
        OWNER,
        liveness_store=liveness_store,
        now=next_day_ts,
    )
    assert ov_day2["totals"]["done_48h"] == 0


async def test_project_progress_255_char_uid_cursor_and_http_undo_requires_expected_rev(
    progress_env: tuple[httpx.AsyncClient, TaskBoardStore, SessionLivenessStore, str],
) -> None:
    client, store, _liveness_store, project_id = progress_env
    uid_255 = "u-a" + ("x" * 252)
    assert len(uid_255) == 255
    _publish_snapshot(
        store,
        "feed-max-uid",
        [
            {
                "@type": "Task",
                "uid": uid_255,
                "updated": utc_text(NOW.timestamp()),
                "title": "Max UID item",
                "progress": "needs-action",
            },
            {
                "@type": "Task",
                "uid": "u-second",
                "updated": utc_text(NOW.timestamp()),
                "title": "Second item",
                "progress": "needs-action",
            },
        ],
        snapshot_id="max-uid-1",
    )
    store.assign_source_project(OWNER, "feed-max-uid", project_id)

    page1 = await client.get(
        "/v1/me/tasks/progress/project",
        params={"project": project_id, "in_progress_limit": 1, "page_size": 1},
    )
    assert page1.status_code == 200
    cursor_255 = page1.json()["in_progress"]["next_cursor"]
    assert isinstance(cursor_255, str) and len(cursor_255) > 256

    page2 = await client.get(
        "/v1/me/tasks/progress/project",
        params={"project": project_id, "open_cursor": cursor_255, "page_size": 1},
    )
    assert page2.status_code == 200
    assert len(page2.json()["in_progress"]["items"]) == 1

    bad_undo = await client.post("/v1/me/tasks/offers/any-offer/undo", json={})
    assert bad_undo.status_code == 422


async def test_s2_feed_sample_end_to_end_ask_progress_waiting_accept_undo_reject_replay(
    db_uri: str,
    progress_env: tuple[httpx.AsyncClient, TaskBoardStore, SessionLivenessStore, str],
) -> None:
    client, store, _liveness_store, project_id = progress_env
    now_dt = datetime.now(UTC)
    now_text = utc_text(now_dt.timestamp())
    sid_origin = _seed_session(db_uri, state="running", last_activity=now_dt.timestamp())

    feed_payload = {
        "@type": "Group",
        "uid": "g-e2e",
        "updated": now_text,
        "entries": [
            {
                "@type": "Task",
                "uid": "t-e2e-1",
                "updated": now_text,
                "title": "Draft billing invariant",
                "progress": "in-process",
                "omnigent.ai:ask": {
                    "id": "ask-e2e",
                    "title": "Build billing audit",
                    "quote": "Audit invoice state transitions",
                    "originSessionId": sid_origin,
                    "originMessageId": "msg-e2e-1",
                },
                "omnigent.ai:planProgress": {"done": 1, "total": 3},
                "omnigent.ai:waiting": {
                    "on": "user",
                    "since": utc_text((now_dt - timedelta(minutes=10)).timestamp()),
                    "note": "Confirm tax mode",
                },
                "omnigent.ai:owner": f"session:{sid_origin}",
            },
            {
                "@type": "Task",
                "uid": "t-e2e-2",
                "updated": now_text,
                "title": "Verify billing CSV export",
                "progress": "completed",
                "relatedTo": {"t-e2e-1": {"@type": "Relation", "relation": {"depends-on": True}}},
                "omnigent.ai:ask": {
                    "id": "ask-e2e",
                    "title": "Build billing audit",
                },
                "omnigent.ai:acceptance": {
                    "offerId": "off-e2e",
                    "state": "pending",
                    "offeredAt": now_text,
                    "deliverySummary": "Billing audit ready",
                },
            },
        ],
    }

    put_resp = await client.put(
        "/v1/me/tasks/sources/feed-e2e",
        content=json.dumps(feed_payload),
        headers={"Content-Type": "application/jscalendar+json"},
    )
    assert put_resp.status_code == 200
    store.assign_source_project(OWNER, "feed-e2e", project_id)

    ov_resp = await client.get("/v1/me/tasks/progress/overview", params={"filter": "all"})
    assert ov_resp.status_code == 200
    proj_entry = next(p for p in ov_resp.json()["projects"] if p["project_key"] == project_id)
    assert proj_entry["counts"]["awaiting_acceptance"] == 1

    dig_resp = await client.get("/v1/me/tasks/progress/project", params={"project": project_id})
    assert dig_resp.status_code == 200
    dig = dig_resp.json()
    waiting_card = dig["waiting_you"]["items"][0]
    assert waiting_card["title"] == "Build billing audit"
    assert waiting_card["status"] == "awaiting_acceptance"
    assert waiting_card["step"] == {"completed": 1, "total": 2, "label": "第 2/2 步"}
    assert waiting_card["pending_offer"]["offer_id"] == "off-e2e"
    ask_id = waiting_card["ask_id"]

    # Accept -> Undo (with expected_rev) -> Reject (creates follow-up Ask)
    accepted = await client.post(
        "/v1/me/tasks/offers/off-e2e/respond",
        json={"decision": "accept", "source": "feed-e2e"},
    )
    assert accepted.status_code == 200
    acc_rev = accepted.json()["offer"]["responded_rev"]

    undone = await client.post(
        "/v1/me/tasks/offers/off-e2e/undo",
        json={"source": "feed-e2e", "expected_rev": acc_rev},
    )
    assert undone.status_code == 200
    assert undone.json()["offer"]["state"] == "pending"
    undo_rev = undone.json()["offer"]["responded_rev"]

    rejected = await client.post(
        "/v1/me/tasks/offers/off-e2e/respond",
        json={
            "decision": "reject",
            "feedback": "Missing CSV check",
            "source": "feed-e2e",
            "expected_rev": undo_rev,
        },
    )
    assert rejected.status_code == 200
    assert rejected.json()["offer"]["state"] == "rejected"
    followup_id = rejected.json()["followup_ask"]["ask_id"]

    # Replay the exact same feed snapshot -> decided offer stays immutable, no extra churn.
    replay = await client.put(
        "/v1/me/tasks/sources/feed-e2e",
        content=json.dumps(feed_payload),
        headers={"Content-Type": "application/jscalendar+json"},
    )
    assert replay.status_code == 200

    dig_after = await client.get("/v1/me/tasks/progress/project", params={"project": project_id})
    assert dig_after.status_code == 200
    da = dig_after.json()
    assert all(c["status"] != "awaiting_acceptance" for c in da["waiting_you"]["items"])
    in_prog_ids = {card["ask_id"] for card in da["in_progress"]["items"]}
    assert followup_id in in_prog_ids
    ask_state = await client.get(f"/v1/me/tasks/asks/{ask_id}")
    assert ask_state.status_code == 200
    assert [o["state"] for o in ask_state.json()["offers"]] == ["rejected"]


async def test_worker_utc_settlement_matches_local_tz_and_done_48h_ignores_historical_day(
    progress_env: tuple[httpx.AsyncClient, TaskBoardStore, SessionLivenessStore, str],
) -> None:
    _client, store, liveness_store, project_id = progress_env
    t_offer = datetime(2026, 12, 12, 23, 20, 0, tzinfo=UTC)
    ask = store.create_ask(OWNER, project_key=project_id, title="Late UTC expiry", now=t_offer)[
        "ask"
    ]
    store.create_acceptance_offer(
        OWNER,
        source_id="native",
        ask_id=ask["ask_id"],
        project_key=project_id,
        auto_accept_days=3,
        now=t_offer,
    )

    # Worker settles at 23:30 UTC (records UTC 2026-12-15, which is 2026-12-16 07:30 at UTC+8).
    t_settle = datetime(2026, 12, 15, 23, 30, 0, tzinfo=UTC)
    assert store.settle_expired_offers_for_workspace(now=t_settle) == 1

    t_read = datetime(2026, 12, 15, 23, 45, 0, tzinfo=UTC).timestamp()
    ov = read_overview_progress(
        store,
        OWNER,
        tz_offset_minutes=480,
        liveness_store=liveness_store,
        now=t_read,
    )
    assert ov["totals"]["done_48h"] == 1
    assert [p["counts"]["done_48h"] for p in ov["projects"]] == [1]

    # Reading historical day="2026-12-14" still includes active-day recent_done_48h at UTC+8.
    dig = read_project_digest(
        store,
        OWNER,
        project=project_id,
        day="2026-12-14",
        tz_offset_minutes=480,
        liveness_store=liveness_store,
        online_hosts=(),
        now=t_read,
    )
    assert [it["title"] for it in dig["recent_done_48h"]["items"]] == ["Late UTC expiry"]

    # After next local midnight (2026-12-17 00:15+08 == 2026-12-16 16:15 UTC, <48h later): dropped.
    t_next_local = datetime(2026, 12, 16, 16, 15, 0, tzinfo=UTC).timestamp()
    ov_next = read_overview_progress(
        store,
        OWNER,
        tz_offset_minutes=480,
        liveness_store=liveness_store,
        now=t_next_local,
    )
    dig_next = read_project_digest(
        store,
        OWNER,
        project=project_id,
        tz_offset_minutes=480,
        liveness_store=liveness_store,
        online_hosts=(),
        now=t_next_local,
    )
    assert ov_next["totals"]["done_48h"] == 0
    assert dig_next["recent_done_48h"]["items"] == []


async def test_supplementary_unicode_255_char_uid_cursors_within_4096_limit(
    progress_env: tuple[httpx.AsyncClient, TaskBoardStore, SessionLivenessStore, str],
) -> None:
    client, store, _liveness_store, project_id = progress_env
    src_64 = "s" * 64
    uid_uni = "\U0001f680" * 255
    assert len(src_64) == 64 and len(uid_uni) == 255
    now_dt = datetime.now(UTC)
    _publish_snapshot(
        store,
        src_64,
        [
            {
                "@type": "Task",
                "uid": uid_uni,
                "updated": utc_text(now_dt.timestamp()),
                "title": "Rocket UID item",
                "progress": "needs-action",
            },
            {
                "@type": "Task",
                "uid": "t-second-uni",
                "updated": utc_text((now_dt - timedelta(seconds=5)).timestamp()),
                "title": "Second uni item",
                "progress": "needs-action",
            },
        ],
        snapshot_id="uni-max-1",
        updated=now_dt,
    )
    store.assign_source_project(OWNER, src_64, project_id)
    store.create_acceptance_offer(
        OWNER,
        source_id=src_64,
        uid=uid_uni,
        project_key=project_id,
        auto_accept_days=3,
        now=now_dt,
    )
    store.create_acceptance_offer(
        OWNER,
        source_id=src_64,
        uid="t-second-uni",
        project_key=project_id,
        auto_accept_days=3,
        now=now_dt - timedelta(seconds=5),
    )

    p1 = await client.get(
        "/v1/me/tasks/progress/project",
        params={"project": project_id, "in_progress_limit": 1, "page_size": 1},
    )
    assert p1.status_code == 200
    open_c = p1.json()["in_progress"]["next_cursor"]
    day_c = p1.json()["recent_24h"]["next_cursor"]
    assert isinstance(open_c, str) and len(open_c) <= 4096
    assert isinstance(day_c, str) and len(day_c) <= 4096

    p2 = await client.get(
        "/v1/me/tasks/progress/project",
        params={
            "project": project_id,
            "open_cursor": open_c,
            "day_cursor": day_c,
            "page_size": 1,
        },
    )
    assert p2.status_code == 200
    assert len(p2.json()["in_progress"]["items"]) == 1
    assert len(p2.json()["recent_24h"]["groups"]) == 1


async def test_overview_stopped_recovery_rows_dedupe_by_session_and_include_blocked_task_session(
    db_uri: str,
    progress_env: tuple[httpx.AsyncClient, TaskBoardStore, SessionLivenessStore, str],
) -> None:
    client, store, _liveness_store, project_id = progress_env
    now_dt = datetime.now(UTC)
    now_ts = now_dt.timestamp()
    sid_shared = _seed_session(db_uri, state="idle", idle_since=now_ts - 400, last_activity=now_ts)
    sid_blocked = _seed_session(
        db_uri, state="idle", idle_since=now_ts - 400, last_activity=now_ts
    )

    _publish_snapshot(
        store,
        "feed-rec",
        [
            {
                "@type": "Task",
                "uid": "rec-blocker",
                "updated": utc_text(now_ts - 30),
                "title": "Open dependency",
                "progress": "needs-action",
            },
            {
                "@type": "Task",
                "uid": "rec-1",
                "updated": utc_text(now_ts - 10),
                "title": "Shared stopped task 1",
                "progress": "in-process",
                "omnigent.ai:owner": f"session:{sid_shared}",
            },
            {
                "@type": "Task",
                "uid": "rec-2",
                "updated": utc_text(now_ts - 20),
                "title": "Shared stopped task 2",
                "progress": "in-process",
                "omnigent.ai:owner": f"session:{sid_shared}",
            },
            {
                "@type": "Task",
                "uid": "rec-3-blocked",
                "updated": utc_text(now_ts - 5),
                "title": "Blocked stopped task",
                "progress": "in-process",
                "omnigent.ai:owner": f"session:{sid_blocked}",
                "relatedTo": {
                    "rec-blocker": {"@type": "Relation", "relation": {"depends-on": True}}
                },
            },
        ],
        snapshot_id="rec-1",
        updated=now_dt,
    )
    store.assign_source_project(OWNER, "feed-rec", project_id)

    resp = await client.get(
        "/v1/me/tasks/progress/overview",
        params={"filter": "stopped", "page_size": 10},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["view_kind"] == "recovery_rows"
    assert body["filter_counts"]["stopped"] == 2
    by_sid = {row["session_id"]: row for row in body["rows"]}
    assert set(by_sid) == {sid_shared, sid_blocked}
    assert by_sid[sid_shared]["affected_count"] == 2
    assert by_sid[sid_blocked]["affected_count"] == 1
    assert set(by_sid[sid_blocked]["actions"]) >= {"resume", "close_session"}


async def test_recovery_filter_includes_only_actionable_top_level_sessions(
    db_uri: str,
    progress_env: tuple[httpx.AsyncClient, TaskBoardStore, SessionLivenessStore, str],
) -> None:
    import time

    from omnigent.db.db_models import SqlConversationLabel

    client, _, _, _ = progress_env
    idle = time.time() - 900
    failed = _seed_session(db_uri, state="failed")
    _seed_session(db_uri, state="failed", parent_id=failed)
    _seed_session(db_uri, idle_since=idle)
    _seed_session(db_uri, state="keep_warm", idle_since=idle)
    quota, lost, interrupted, cancelled, terminal, rotated, mirror = [
        _seed_session(db_uri, idle_since=idle) for _ in range(7)
    ]
    with Session(get_or_create_engine(db_uri)) as db, db.begin():
        for sid, key, value in (
            (quota, "quota_stopped_at", "10"),
            (quota, "last_context_tokens", "107000"),
            (quota, "last_context_window", "1000000"),
            (lost, "run_interrupted_at", "10"),
            (interrupted, "interrupted_turn.recovery_id", uuid4().hex),
            (cancelled, "interrupted_turn.recovery_id", "cancelled:" + uuid4().hex),
            (terminal, "open_user_terminals", "2"),
            (rotated, "succeeded_by", failed),
            (rotated, "quota_stopped_at", "10"),
            (mirror, "wrapper", "codex-native-ui-subagent"),
            (mirror, "quota_stopped_at", "10"),
        ):
            db.add(
                SqlConversationLabel(
                    conversation_id=sid, key="omnigent." + key, value=value, updated_at=int(idle)
                )
            )

    path = "/v1/me/tasks/progress/overview"
    assert (await client.get(path)).json()["filter_counts"]["stopped"] == 5
    params = {"filter": "stopped", "page_size": "2"}
    rows = []
    for _ in range(3):
        page = (await client.get(path, params=params)).json()
        rows.extend(page["rows"])
        if not page["has_more"]:
            break
        params["cursor"] = page["next_cursor"]
    assert len(rows) == 5
    by_id = {row["session_id"]: row for row in rows}
    assert {sid: row["category"] for sid, row in by_id.items()} == {
        failed: "failed_unowned",
        lost: "interrupted_mid_turn",
        quota: "interrupted_mid_turn",
        interrupted: "interrupted_mid_turn",
        terminal: "leftover_resources",
    }
    assert by_id[terminal]["held_terminal_count"] == 2
    assert by_id[quota]["context_tokens"] == 107000
    assert by_id[quota]["context_window"] == 1000000
    assert all("resume" in row["actions"] and "handover" not in row["actions"] for row in rows)


async def test_sparse_stopped_window_advances_even_without_matches(
    db_uri: str,
    progress_env: tuple[httpx.AsyncClient, TaskBoardStore, SessionLivenessStore, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time

    from omnigent.server.task_board import recovery

    monkeypatch.setattr(recovery, "_BATCH", 2)
    client, _, _, _ = progress_env
    for index in range(2):
        _seed_session(db_uri, sid=f"{index + 1:032x}", idle_since=time.time() - 900)
    last = _seed_session(db_uri, sid="f" * 32, state="failed")
    path = "/v1/me/tasks/progress/overview"
    first = (await client.get(path, params={"filter": "stopped"})).json()
    assert first["rows"] == [] and first["has_more"] and first["folded_count"] == 2
    second = (
        await client.get(path, params={"filter": "stopped", "cursor": first["next_cursor"]})
    ).json()
    assert [row["session_id"] for row in second["rows"]] == [last]
    assert not second["has_more"]


async def test_shelved_within_7d_can_restore_reflects_actual_shelving_signal(
    db_uri: str,
    progress_env: tuple[httpx.AsyncClient, TaskBoardStore, SessionLivenessStore, str],
) -> None:
    from omnigent.stores.task_board_attention_store import AttentionStore

    client, store, _liveness_store, project_id = progress_env
    now_dt = datetime.now(UTC)
    now_ts = now_dt.timestamp()
    attention = AttentionStore(db_uri, board=store)

    # 1. Explicitly shelved Ask -> restorable.
    explicit_ask = store.create_ask(
        OWNER, project_key=project_id, title="Ask explicitly shelved", now=now_dt
    )["ask"]
    store.shelve_ask(OWNER, explicit_ask["ask_id"], shelved=True, now=now_dt)

    # 2. Native shelved task -> restorable.
    native_sh = store.native_create(
        OWNER,
        "user:alice",
        {"title": "Native shelved task", "project": project_id, "shelved": True},
    )

    # 3. External feed tasks: one feed-shelved, one board-mark shelved.
    _publish_snapshot(
        store,
        "feed-sh",
        [
            {
                "@type": "Task",
                "uid": "sh-feed-kw",
                "updated": utc_text(now_ts - 60),
                "title": "Feed keyword shelved",
                "keywords": {"shelved": True},
                "omnigent.ai:shelvedAt": utc_text(now_ts - 60),
            },
            {
                "@type": "Task",
                "uid": "sh-board-mark",
                "updated": utc_text(now_ts - 60),
                "title": "Board mark shelved",
                "progress": "needs-action",
            },
            {
                "@type": "Task",
                "uid": "sh-ask-feed-kw",
                "updated": utc_text(now_ts - 60),
                "title": "Linked feed shelved child",
                "keywords": {"shelved": True},
                "omnigent.ai:shelvedAt": utc_text(now_ts - 60),
            },
        ],
        snapshot_id="sh-1",
        updated=now_dt,
    )
    store.assign_source_project(OWNER, "feed-sh", project_id)
    attention.set(OWNER, OWNER, "feed-sh/sh-board-mark", board_mark="shelved")

    # 4. Ask without shelved_at, linked only to feed-keyword shelved item -> not restorable.
    ask_via_feed = store.create_ask(
        OWNER, project_key=project_id, title="Ask shelved only via feed", now=now_dt
    )["ask"]
    store.update_ask_link(
        OWNER,
        ask_via_feed["ask_id"],
        source_id="feed-sh",
        uid="sh-ask-feed-kw",
        action="confirm",
        now=now_dt,
    )

    resp = await client.get(
        "/v1/me/tasks/progress/project",
        params={"project": project_id, "shelved_open": "true"},
    )
    assert resp.status_code == 200
    rows_by_title = {r["title"]: r for r in resp.json()["shelved"]["within_7d"]}

    assert rows_by_title["Ask explicitly shelved"]["ref_id"] == explicit_ask["ask_id"]
    assert rows_by_title["Ask explicitly shelved"]["can_restore"] is True

    assert rows_by_title["Native shelved task"]["ref_id"] == f"native/{native_sh['uid']}"
    assert rows_by_title["Native shelved task"]["can_restore"] is True

    assert rows_by_title["Board mark shelved"]["ref_id"] == "feed-sh/sh-board-mark"
    assert rows_by_title["Board mark shelved"]["can_restore"] is True

    assert rows_by_title["Feed keyword shelved"]["ref_id"] == "feed-sh/sh-feed-kw"
    assert rows_by_title["Feed keyword shelved"]["can_restore"] is False

    assert rows_by_title["Ask shelved only via feed"]["ref_id"] == ask_via_feed["ask_id"]
    assert rows_by_title["Ask shelved only via feed"]["can_restore"] is False
