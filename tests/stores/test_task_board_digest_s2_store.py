"""Multi-backend store tests for S2 acceptance, lease fencing, backlog drain, and liveness."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from omnigent.db.db_models import (
    SqlConversation,
    SqlConversationMetadata,
    SqlSessionPermission,
    SqlTaskBoardAcceptanceOffer,
    SqlTaskBoardAsk,
    SqlTaskBoardAskLink,
    SqlTaskBoardItem,
    SqlTaskBoardOrganizerQueue,
    current_workspace_id,
)
from omnigent.db.utils import get_or_create_engine
from omnigent.server.auth import LEVEL_OWNER
from omnigent.server.task_board.models import ReportError, TaskBoardLimits, parse_report, utc_text
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.session_liveness_store import SessionLivenessStore
from omnigent.stores.task_board_digest_ops import confirmed_item_key
from omnigent.stores.task_board_store import TaskBoardStore

OWNER = "alice@example.test"
NOW = datetime(2026, 12, 15, 8, 0, 0, tzinfo=UTC)


@pytest.fixture
def store(db_uri: str) -> TaskBoardStore:
    return TaskBoardStore(db_uri)


def _feed_group(*tasks: dict[str, Any], updated: datetime = NOW, shadow: bool = False) -> Any:
    payload: dict[str, Any] = {
        "@type": "Group",
        "uid": "g-s2",
        "updated": utc_text(updated.timestamp()),
        "entries": list(tasks),
    }
    if shadow:
        payload["omnigent.ai:shadow"] = True
    return parse_report(
        json.dumps(payload).encode(),
        "application/jscalendar+json",
        TaskBoardLimits(),
    )


def test_undo_requires_expected_rev_and_preserves_preexisting_closed_ask(
    store: TaskBoardStore,
    db_uri: str,
) -> None:
    ask = store.create_ask(OWNER, project_key="p1", title="Missing rev check", now=NOW)["ask"]
    offer = store.create_acceptance_offer(
        OWNER,
        source_id="native",
        ask_id=ask["ask_id"],
        project_key="p1",
        auto_accept_days=3,
        now=NOW,
    )
    accepted = store.respond_acceptance_offer(
        OWNER,
        offer["offer_id"],
        decision="accept",
        tz_offset_minutes=0,
        now=NOW + timedelta(seconds=5),
    )
    assert accepted["applied"] is True

    with pytest.raises(ReportError, match="expected_rev"):
        store.undo_acceptance_offer(OWNER, offer["offer_id"], now=NOW + timedelta(seconds=8))

    stale = store.undo_acceptance_offer(
        OWNER,
        offer["offer_id"],
        expected_rev=0,
        now=NOW + timedelta(seconds=9),
    )
    assert stale["applied"] is False
    assert stale["conflict"] is True
    assert stale["reason"] == "state_changed"

    # Offer accepted on an already-closed Ask must not reopen Ask when undone.
    ask_pre = store.create_ask(OWNER, project_key="p1", title="Already closed ask", now=NOW)["ask"]
    pre_closed_ts = (NOW - timedelta(minutes=5)).timestamp()
    engine = get_or_create_engine(db_uri)
    with Session(engine) as db, db.begin():
        row_pre = db.get(SqlTaskBoardAsk, (0, OWNER, ask_pre["ask_id"]))
        assert row_pre is not None
        row_pre.closed_at = pre_closed_ts

    offer_pre = store.create_acceptance_offer(
        OWNER,
        source_id="native",
        ask_id=ask_pre["ask_id"],
        project_key="p1",
        auto_accept_days=3,
        now=NOW,
    )
    acc_pre = store.respond_acceptance_offer(
        OWNER,
        offer_pre["offer_id"],
        decision="accept",
        tz_offset_minutes=0,
        now=NOW + timedelta(seconds=10),
    )
    assert acc_pre["applied"] is True
    with Session(engine) as db:
        offer_row = db.get(
            SqlTaskBoardAcceptanceOffer, (0, OWNER, "native", offer_pre["offer_id"])
        )
        assert offer_row is not None
        assert offer_row.ask_closed_by_offer is False

    undone_pre = store.undo_acceptance_offer(
        OWNER,
        offer_pre["offer_id"],
        expected_rev=acc_pre["offer"]["responded_rev"],
        now=NOW + timedelta(seconds=15),
    )
    assert undone_pre["applied"] is True
    assert undone_pre["offer"]["state"] == "pending"
    ask_after = store.get_ask(OWNER, ask_pre["ask_id"])
    assert ask_after is not None
    assert ask_after["closed_at"] == utc_text(pre_closed_ts)


def test_organizer_unlinked_backlog_keyset_cursor_drains_across_batches(
    store: TaskBoardStore,
    db_uri: str,
) -> None:
    ask = store.create_ask(OWNER, project_key="p1", title="Backlog anchor", now=NOW)["ask"]
    engine = get_or_create_engine(db_uri)

    # Create 35 unlinked items; item #29 gets a 255-char non-ASCII UID so JSON cursor > 384 bytes.
    long_uid = "u-" + ("中" * 100) + ("x" * 153)
    assert len(long_uid) == 255
    created_uids: list[str] = []
    for idx in range(35):
        uid = long_uid if idx == 29 else f"u-back-{idx:02d}"
        store.write(
            OWNER,
            f"src-{'a' * 56}",
            _feed_group(
                *[
                    {
                        "@type": "Task",
                        "uid": seen_uid,
                        "updated": utc_text((NOW + timedelta(seconds=j)).timestamp()),
                        "title": f"Backlog task {j:02d}",
                    }
                    for j, seen_uid in enumerate([*created_uids, uid])
                ],
                updated=NOW + timedelta(seconds=idx),
            ),
            now=NOW + timedelta(seconds=idx),
        )
        created_uids.append(uid)
    source_id = f"src-{'a' * 56}"
    store.assign_source_project(OWNER, source_id, "p1")
    with Session(engine) as db, db.begin():
        for idx, uid in enumerate(created_uids):
            item_row = db.get(SqlTaskBoardItem, (0, OWNER, source_id, uid))
            assert item_row is not None
            item_row.changed_at = (NOW + timedelta(seconds=idx)).timestamp()

    # Batch 1 drains 30 items, saves >384B item_cursor cleanly, and reschedules +5s.
    lease_1 = store.claim_organizer_lease(OWNER, "p1", force=True, now=NOW + timedelta(seconds=41))
    assert lease_1 is not None
    in_1 = store.read_organizer_inputs(OWNER, "p1", max_items=30, now=NOW + timedelta(seconds=41))
    assert len(in_1["unlinked_items"]) == 30
    assert in_1["remaining_unlinked"] == 1
    assert in_1["remaining_backlog"] >= 1
    cursor_1 = in_1["next_item_cursor"]
    assert isinstance(cursor_1, str) and len(cursor_1.encode("utf-8")) > 384

    res_1 = store.commit_organizer_result(
        OWNER,
        "p1",
        lease_id=lease_1["lease_id"],
        base_dirty_rev=lease_1["base_dirty_rev"],
        next_due_at=(NOW + timedelta(hours=6)).timestamp(),
        summary_updates=[{"ask_id": ask["ask_id"], "summary_text": "Part 1"}],
        remaining_backlog=in_1["remaining_backlog"],
        item_cursor=cursor_1,
        now=NOW + timedelta(seconds=42),
    )
    assert res_1["committed"] is True
    assert res_1["processed_rev"] < res_1["dirty_rev"]

    # Batch 2 claims non-forced once continuation timer elapses (+5s) and drains items 30..34.
    assert store.claim_organizer_lease(OWNER, "p1", now=NOW + timedelta(seconds=43)) is None
    lease_2 = store.claim_organizer_lease(OWNER, "p1", now=NOW + timedelta(seconds=48))
    assert lease_2 is not None
    in_2 = store.read_organizer_inputs(OWNER, "p1", max_items=30, now=NOW + timedelta(seconds=48))
    assert len(in_2["unlinked_items"]) == 5
    assert in_2["remaining_unlinked"] == 0
    uids_1 = {item["uid"] for item in in_1["unlinked_items"]}
    uids_2 = {item["uid"] for item in in_2["unlinked_items"]}
    assert uids_1.isdisjoint(uids_2)
    assert uids_1 | uids_2 == set(created_uids)

    res_2 = store.commit_organizer_result(
        OWNER,
        "p1",
        lease_id=lease_2["lease_id"],
        base_dirty_rev=lease_2["base_dirty_rev"],
        next_due_at=(NOW + timedelta(hours=6)).timestamp(),
        remaining_backlog=0,
        item_cursor=in_2["next_item_cursor"],
        now=NOW + timedelta(seconds=49),
    )
    assert res_2["committed"] is True
    assert res_2["processed_rev"] == res_2["dirty_rev"]

    # Batch 3 sees 0 unlinked items behind cursor; adding item #36 yields ONLY item #36.
    in_3 = store.read_organizer_inputs(OWNER, "p1", max_items=30, now=NOW + timedelta(seconds=50))
    assert in_3["unlinked_items"] == []

    uid_36 = "u-back-35"
    entries_36 = [
        {
            "@type": "Task",
            "uid": seen_uid,
            "updated": utc_text((NOW + timedelta(seconds=j)).timestamp()),
            "title": f"Backlog task {j:02d}",
        }
        for j, seen_uid in enumerate(created_uids)
    ]
    entries_36.append(
        {
            "@type": "Task",
            "uid": uid_36,
            "updated": utc_text((NOW + timedelta(seconds=60)).timestamp()),
            "title": "Backlog task 35",
        }
    )
    store.write(
        OWNER,
        source_id,
        _feed_group(*entries_36, updated=NOW + timedelta(seconds=60)),
        now=NOW + timedelta(seconds=60),
    )
    in_4 = store.read_organizer_inputs(OWNER, "p1", max_items=30, now=NOW + timedelta(seconds=61))
    assert [item["uid"] for item in in_4["unlinked_items"]] == [uid_36]


def test_organizer_commit_rejects_expired_lease_and_filters_invalid_candidate_refs(
    store: TaskBoardStore,
    db_uri: str,
) -> None:
    ask = store.create_ask(OWNER, project_key="p1", title="Real Ask", now=NOW)["ask"]
    item_ok = store.native_create(OWNER, "user:alice", {"title": "Valid item", "project": "p1"})
    item_gone = store.native_create(OWNER, "user:alice", {"title": "Gone item", "project": "p1"})
    item_other = store.native_create(
        OWNER, "user:alice", {"title": "Other project item", "project": "p2"}
    )

    engine = get_or_create_engine(db_uri)
    with Session(engine) as db, db.begin():
        gone_row = db.get(SqlTaskBoardItem, (0, OWNER, "native", item_gone["uid"]))
        assert gone_row is not None
        gone_row.gone_at = NOW.timestamp()

    store.write(
        OWNER,
        "shadow-src",
        _feed_group(
            {
                "@type": "Task",
                "uid": "shadow-u",
                "updated": utc_text(NOW.timestamp()),
                "title": "Shadow hidden item",
            },
            shadow=True,
        ),
        now=NOW,
    )
    store.assign_source_project(OWNER, "shadow-src", "p1")

    # Expired lease (lease_until == NOW + 180) is rejected cleanly before mutating any Ask.
    lease_exp = store.claim_organizer_lease(OWNER, "p1", force=True, now=NOW)
    assert lease_exp is not None
    expired = store.commit_organizer_result(
        OWNER,
        "p1",
        lease_id=lease_exp["lease_id"],
        base_dirty_rev=lease_exp["base_dirty_rev"],
        next_due_at=(NOW + timedelta(hours=6)).timestamp(),
        summary_updates=[{"ask_id": ask["ask_id"], "summary_text": "Should not commit"}],
        now=NOW + timedelta(seconds=200),
    )
    assert expired["committed"] is False
    assert expired["reason"] == "lease_expired"
    ask_before = store.get_ask(OWNER, ask["ask_id"])
    assert ask_before is not None and ask_before["summary_text"] is None

    # Fresh lease filters out missing, gone, cross-project, and shadow-source references.
    lease_ok = store.claim_organizer_lease(
        OWNER, "p1", force=True, now=NOW + timedelta(seconds=210)
    )
    assert lease_ok is not None
    res = store.commit_organizer_result(
        OWNER,
        "p1",
        lease_id=lease_ok["lease_id"],
        base_dirty_rev=lease_ok["base_dirty_rev"],
        next_due_at=(NOW + timedelta(hours=6)).timestamp(),
        candidate_links=[
            {
                "ask_id": ask["ask_id"],
                "source_id": "native",
                "uid": item_ok["uid"],
                "reason": "valid",
            },
            {
                "ask_id": ask["ask_id"],
                "source_id": "native",
                "uid": "missing-uid",
                "reason": "invented",
            },
            {
                "ask_id": ask["ask_id"],
                "source_id": "native",
                "uid": item_gone["uid"],
                "reason": "gone",
            },
            {
                "ask_id": ask["ask_id"],
                "source_id": "native",
                "uid": item_other["uid"],
                "reason": "wrong project",
            },
            {
                "ask_id": ask["ask_id"],
                "source_id": "shadow-src",
                "uid": "shadow-u",
                "reason": "shadow hidden",
            },
        ],
        candidate_groups=[
            {
                "title": "Bogus invalid cluster",
                "item_refs": [
                    {"source_id": "native", "uid": "missing-uid"},
                    {"source_id": "shadow-src", "uid": "shadow-u"},
                ],
                "reason": "invalid refs",
            }
        ],
        now=NOW + timedelta(seconds=215),
    )
    assert res["committed"] is True
    assert res["applied_links"] == 1
    assert res["applied_groups"] == 0
    with Session(engine) as db:
        links = list(
            db.scalars(
                select(SqlTaskBoardAskLink).where(
                    SqlTaskBoardAskLink.workspace_id == 0,
                    SqlTaskBoardAskLink.owner_id == OWNER,
                    SqlTaskBoardAskLink.link_state == "suggested",
                )
            )
        )
        assert [(row.ask_id, row.source_id, row.uid) for row in links] == [
            (ask["ask_id"], "native", item_ok["uid"])
        ]


def test_unlink_resets_item_cursor_and_empty_summaries_keep_backlog(
    store: TaskBoardStore,
    db_uri: str,
) -> None:
    ask_a = store.create_ask(OWNER, project_key="p1", title="Ask A", now=NOW)["ask"]
    item_past = store.native_create(OWNER, "user:alice", {"title": "Past item", "project": "p1"})
    item_later = store.native_create(OWNER, "user:alice", {"title": "Later item", "project": "p1"})
    engine = get_or_create_engine(db_uri)
    with Session(engine) as db, db.begin():
        r_past = db.get(SqlTaskBoardItem, (0, OWNER, "native", item_past["uid"]))
        r_later = db.get(SqlTaskBoardItem, (0, OWNER, "native", item_later["uid"]))
        assert r_past is not None and r_later is not None
        r_past.changed_at = NOW.timestamp()
        r_later.changed_at = (NOW + timedelta(seconds=10)).timestamp()

    store.update_ask_link(
        OWNER,
        ask_a["ask_id"],
        source_id="native",
        uid=item_past["uid"],
        action="confirm",
        now=NOW + timedelta(seconds=15),
    )

    lease_1 = store.claim_organizer_lease(OWNER, "p1", force=True, now=NOW + timedelta(seconds=20))
    assert lease_1 is not None
    in_1 = store.read_organizer_inputs(OWNER, "p1", max_items=30, now=NOW + timedelta(seconds=20))
    assert [it["uid"] for it in in_1["unlinked_items"]] == [item_later["uid"]]
    res_1 = store.commit_organizer_result(
        OWNER,
        "p1",
        lease_id=lease_1["lease_id"],
        base_dirty_rev=lease_1["base_dirty_rev"],
        next_due_at=(NOW + timedelta(hours=6)).timestamp(),
        summary_updates=[{"ask_id": ask_a["ask_id"], "summary_text": "Done"}],
        remaining_backlog=0,
        item_cursor=in_1["next_item_cursor"],
        now=NOW + timedelta(seconds=25),
    )
    assert res_1["committed"] is True

    # Item cursor is now at item_later (changed_at == NOW+10s); no unlinked items before unlink.
    assert (
        store.read_organizer_inputs(OWNER, "p1", max_items=30, now=NOW + timedelta(seconds=26))[
            "unlinked_items"
        ]
        == []
    )

    # Unlinking item_past must reset item_cursor so item_past becomes eligible immediately.
    store.update_ask_link(
        OWNER,
        ask_a["ask_id"],
        source_id="native",
        uid=item_past["uid"],
        action="unlink",
        now=NOW + timedelta(seconds=30),
    )
    in_2 = store.read_organizer_inputs(OWNER, "p1", max_items=30, now=NOW + timedelta(seconds=31))
    assert [it["uid"] for it in in_2["unlinked_items"]] == [item_past["uid"], item_later["uid"]]

    # Valid model output with ask_summaries: [] must keep dirty Ask queued.
    store.create_ask(OWNER, project_key="p2", title="Needs summary", now=NOW)["ask"]
    lease_2 = store.claim_organizer_lease(OWNER, "p2", force=True, now=NOW + timedelta(seconds=5))
    assert lease_2 is not None
    res_2 = store.commit_organizer_result(
        OWNER,
        "p2",
        lease_id=lease_2["lease_id"],
        base_dirty_rev=lease_2["base_dirty_rev"],
        next_due_at=(NOW + timedelta(hours=6)).timestamp(),
        summary_updates=[],
        remaining_backlog=0,
        now=NOW + timedelta(seconds=10),
    )
    assert res_2["committed"] is True
    assert res_2["remaining_backlog"] >= 1
    assert res_2["processed_rev"] < res_2["dirty_rev"]
    assert store.claim_organizer_lease(OWNER, "p2", now=NOW + timedelta(seconds=60)) is None
    assert store.claim_organizer_lease(OWNER, "p2", now=NOW + timedelta(seconds=315)) is not None


def test_expired_lease_rejected_on_error_and_whitespace_ids_not_stripped(
    store: TaskBoardStore,
    db_uri: str,
) -> None:
    ask = store.create_ask(OWNER, project_key="p1", title="Whitespace guard", now=NOW)["ask"]
    store.write(
        OWNER,
        "feed-id",
        _feed_group(
            {
                "@type": "Task",
                "uid": "job",
                "updated": utc_text(NOW.timestamp()),
                "title": "Exact job",
            },
            {
                "@type": "Task",
                "uid": "job-other",
                "updated": utc_text(NOW.timestamp()),
                "title": "Other job",
            },
        ),
        now=NOW,
    )
    store.assign_source_project(OWNER, "feed-id", "p1")

    lease_exp = store.claim_organizer_lease(OWNER, "p1", force=True, now=NOW)
    assert lease_exp is not None
    err_ts = NOW + timedelta(seconds=200)
    res_err = store.commit_organizer_result(
        OWNER,
        "p1",
        lease_id=lease_exp["lease_id"],
        base_dirty_rev=lease_exp["base_dirty_rev"],
        next_due_at=(NOW + timedelta(hours=6)).timestamp(),
        error="timeout",
        now=err_ts,
    )
    assert res_err["committed"] is False
    assert res_err["reason"] == "lease_expired"
    engine = get_or_create_engine(db_uri)
    with Session(engine) as db:
        q = db.get(SqlTaskBoardOrganizerQueue, (0, OWNER, "p1"))
        assert q is not None
        assert q.last_error is None
        assert q.next_due_at == pytest.approx((err_ts + timedelta(seconds=5)).timestamp())

    lease_ok = store.claim_organizer_lease(
        OWNER, "p1", force=True, now=NOW + timedelta(seconds=210)
    )
    assert lease_ok is not None
    res_ws = store.commit_organizer_result(
        OWNER,
        "p1",
        lease_id=lease_ok["lease_id"],
        base_dirty_rev=lease_ok["base_dirty_rev"],
        next_due_at=(NOW + timedelta(hours=6)).timestamp(),
        candidate_links=[
            {
                "ask_id": ask["ask_id"],
                "source_id": "feed-id",
                "uid": "job ",
                "reason": "trailing space",
            }
        ],
        candidate_groups=[
            {
                "title": "Space cluster",
                "items": [
                    {"source_id": "feed-id", "uid": "job "},
                    {"source_id": "feed-id", "uid": "job-other"},
                ],
                "reason": "trailing space group",
            }
        ],
        now=NOW + timedelta(seconds=215),
    )
    assert res_ws["committed"] is True
    assert res_ws["applied_links"] == 0
    assert res_ws["applied_groups"] == 0


def test_undo_restores_ask_prior_shelved_at_without_clobbering_newer_shelf(
    store: TaskBoardStore,
) -> None:
    ask1 = store.create_ask(OWNER, project_key="p1", title="Shelved before accept", now=NOW)["ask"]
    t_sh = NOW + timedelta(minutes=1)
    store.shelve_ask(OWNER, ask1["ask_id"], shelved=True, now=t_sh)
    off1 = store.create_acceptance_offer(
        OWNER,
        source_id="native",
        ask_id=ask1["ask_id"],
        project_key="p1",
        auto_accept_days=3,
        now=NOW + timedelta(minutes=1),
    )
    acc1 = store.respond_acceptance_offer(
        OWNER,
        off1["offer_id"],
        decision="accept",
        tz_offset_minutes=0,
        now=NOW + timedelta(minutes=2),
    )
    assert acc1["applied"] is True
    mid1 = store.get_ask(OWNER, ask1["ask_id"])
    assert mid1 is not None and mid1["closed_at"] is not None and mid1["shelved_at"] is None

    undone1 = store.undo_acceptance_offer(
        OWNER,
        off1["offer_id"],
        expected_rev=acc1["offer"]["responded_rev"],
        now=NOW + timedelta(minutes=2, seconds=10),
    )
    assert undone1["applied"] is True
    after1 = store.get_ask(OWNER, ask1["ask_id"])
    assert after1 is not None
    assert after1["closed_at"] is None
    assert after1["shelved_at"] == utc_text(t_sh.timestamp())

    # If user explicitly re-shelves after acceptance, undo must keep the newer shelved_at.
    ask2 = store.create_ask(OWNER, project_key="p1", title="Reshelved after accept", now=NOW)[
        "ask"
    ]
    store.shelve_ask(OWNER, ask2["ask_id"], shelved=True, now=t_sh)
    off2 = store.create_acceptance_offer(
        OWNER,
        source_id="native",
        ask_id=ask2["ask_id"],
        project_key="p1",
        auto_accept_days=3,
        now=NOW + timedelta(minutes=1),
    )
    acc2 = store.respond_acceptance_offer(
        OWNER,
        off2["offer_id"],
        decision="accept",
        tz_offset_minutes=0,
        now=NOW + timedelta(minutes=2),
    )
    t_new = NOW + timedelta(minutes=2, seconds=5)
    store.shelve_ask(OWNER, ask2["ask_id"], shelved=True, now=t_new)
    undone2 = store.undo_acceptance_offer(
        OWNER,
        off2["offer_id"],
        expected_rev=acc2["offer"]["responded_rev"],
        now=NOW + timedelta(minutes=2, seconds=15),
    )
    assert undone2["applied"] is True
    after2 = store.get_ask(OWNER, ask2["ask_id"])
    assert after2 is not None
    assert after2["closed_at"] is None
    assert after2["shelved_at"] == utc_text(t_new.timestamp())


def test_auto_accept_sweep_and_respond_conflict_race(store: TaskBoardStore) -> None:
    ask_exp = store.create_ask(OWNER, project_key="p1", title="Expires in 3d", now=NOW)["ask"]
    ask_inf = store.create_ask(OWNER, project_key="p1", title="No auto accept", now=NOW)["ask"]

    offer_3d = store.create_acceptance_offer(
        OWNER,
        source_id="native",
        ask_id=ask_exp["ask_id"],
        project_key="p1",
        delivery_summary="Ready for check",
        auto_accept_days=3,
        now=NOW,
    )
    offer_inf = store.create_acceptance_offer(
        OWNER,
        source_id="native",
        ask_id=ask_inf["ask_id"],
        project_key="p1",
        delivery_summary="Hold forever",
        auto_accept_days=0,
        now=NOW,
    )
    assert offer_3d["expires_at"] is not None
    assert offer_inf["expires_at"] is None

    # Before 3 days: nothing settled.
    assert store.settle_expired_offers_for_workspace(now=NOW + timedelta(days=2)) == 0

    # After 3 days: responder racing against expired deadline hits auto_accepted conflict.
    race_time = NOW + timedelta(days=3, seconds=15)
    raced = store.respond_acceptance_offer(
        OWNER,
        offer_3d["offer_id"],
        decision="accept",
        tz_offset_minutes=480,
        now=race_time,
    )
    assert raced["applied"] is False
    assert raced["conflict"] is True
    assert raced["reason"] == "expired"
    assert raced["offer"]["state"] == "auto_accepted"
    assert raced["offer"]["daily_notice_date"] == "2026-12-18"

    # Ask was closed cleanly when auto-accepted.
    ask_after = store.get_ask(OWNER, ask_exp["ask_id"])
    assert ask_after is not None and ask_after["closed_at"] is not None

    # Infinite offer (auto_accept_days == 0) remains pending even 30 days later.
    assert store.settle_expired_offers_for_workspace(now=NOW + timedelta(days=30)) == 0
    inf_after = store.get_ask(OWNER, ask_inf["ask_id"])
    assert inf_after is not None
    assert inf_after["offers"][0]["state"] == "pending"


def test_reject_requires_feedback_and_undo_cleanup(store: TaskBoardStore, db_uri: str) -> None:
    ask = store.create_ask(
        OWNER,
        project_key="p1",
        title="Original ask",
        quote="Original quote",
        now=NOW,
    )["ask"]
    offer = store.create_acceptance_offer(
        OWNER,
        source_id="native",
        ask_id=ask["ask_id"],
        project_key="p1",
        delivery_summary="Submitted patch",
        auto_accept_days=3,
        now=NOW,
    )

    with pytest.raises(ReportError, match="feedback"):
        store.respond_acceptance_offer(
            OWNER,
            offer["offer_id"],
            decision="reject",
            feedback="   ",
            now=NOW + timedelta(minutes=1),
        )

    rejected = store.respond_acceptance_offer(
        OWNER,
        offer["offer_id"],
        decision="reject",
        feedback="Missing mobile width fix",
        now=NOW + timedelta(minutes=1),
    )
    assert rejected["applied"] is True
    assert rejected["offer"]["state"] == "rejected"
    followup = rejected["followup_ask"]
    assert followup is not None
    assert followup["reopened_from_ask_id"] == ask["ask_id"]

    # Undo within 30s cleans up the unused follow-up Ask and restores pending state.
    undone = store.undo_acceptance_offer(
        OWNER,
        offer["offer_id"],
        expected_rev=rejected["offer"]["responded_rev"],
        now=NOW + timedelta(minutes=1, seconds=10),
    )
    assert undone["applied"] is True
    assert undone["offer"]["state"] == "pending"
    assert store.get_ask(OWNER, followup["ask_id"]) is None

    # Reject again, attach a real task to the follow-up Ask -> undo is blocked as followup_in_use.
    rejected_2 = store.respond_acceptance_offer(
        OWNER,
        offer["offer_id"],
        decision="reject",
        feedback="Second reject",
        now=NOW + timedelta(minutes=2),
    )
    followup_2_id = rejected_2["followup_ask"]["ask_id"]
    item = store.native_create(OWNER, "user:alice", {"title": "Follow-up fix", "project": "p1"})
    store.update_ask_link(
        OWNER,
        followup_2_id,
        source_id="native",
        uid=item["uid"],
        action="confirm",
        now=NOW + timedelta(minutes=2, seconds=5),
    )
    blocked = store.undo_acceptance_offer(
        OWNER,
        offer["offer_id"],
        expected_rev=rejected_2["offer"]["responded_rev"],
        now=NOW + timedelta(minutes=2, seconds=15),
    )
    assert blocked["applied"] is False
    assert blocked["conflict"] is True
    assert blocked["reason"] == "followup_in_use"

    # Accept a second offer, verify undo works up to 30s and expires after 31s.
    ask2 = store.create_ask(OWNER, project_key="p1", title="Accept undo check", now=NOW)["ask"]
    offer2 = store.create_acceptance_offer(
        OWNER,
        source_id="native",
        ask_id=ask2["ask_id"],
        project_key="p1",
        auto_accept_days=3,
        now=NOW,
    )
    accepted_2 = store.respond_acceptance_offer(
        OWNER,
        offer2["offer_id"],
        decision="accept",
        tz_offset_minutes=0,
        now=NOW + timedelta(minutes=3),
    )
    assert store.get_ask(OWNER, ask2["ask_id"])["closed_at"] is not None  # type: ignore[index]

    expired_undo = store.undo_acceptance_offer(
        OWNER,
        offer2["offer_id"],
        expected_rev=accepted_2["offer"]["responded_rev"],
        now=NOW + timedelta(minutes=3, seconds=31),
    )
    assert expired_undo["applied"] is False
    assert expired_undo["reason"] == "undo_expired"

    undone_acc = store.undo_acceptance_offer(
        OWNER,
        offer2["offer_id"],
        expected_rev=accepted_2["offer"]["responded_rev"],
        now=NOW + timedelta(minutes=3, seconds=20),
    )
    assert undone_acc["applied"] is True
    assert undone_acc["offer"]["daily_notice_date"] is None
    assert store.get_ask(OWNER, ask2["ask_id"])["closed_at"] is None  # type: ignore[index]

    # Verify DB persisted state directly.
    with Session(get_or_create_engine(db_uri)) as db:
        row = db.get(SqlTaskBoardAcceptanceOffer, (0, OWNER, "native", offer2["offer_id"]))
        assert row is not None and row.state == "pending" and row.daily_notice_date is None


def test_confirmed_item_key_format_and_suggested_groups(
    store: TaskBoardStore, db_uri: str
) -> None:
    ask_confirmed = store.create_ask(OWNER, project_key="p1", title="Target ask", now=NOW)["ask"]
    t_confirmed = store.native_create(
        OWNER, "user:alice", {"title": "Already bound", "project": "p1"}
    )
    t_rejected = store.native_create(
        OWNER, "user:alice", {"title": "Rejected match", "project": "p1"}
    )
    t_legacy_1 = store.native_create(OWNER, "user:alice", {"title": "Legacy one", "project": "p1"})
    t_legacy_2 = store.native_create(OWNER, "user:alice", {"title": "Legacy two", "project": "p1"})

    store.update_ask_link(
        OWNER,
        ask_confirmed["ask_id"],
        source_id="native",
        uid=t_confirmed["uid"],
        action="confirm",
        now=NOW,
    )
    store.update_ask_link(
        OWNER,
        ask_confirmed["ask_id"],
        source_id="native",
        uid=t_rejected["uid"],
        action="reject",
        now=NOW,
    )

    lease = store.claim_organizer_lease(OWNER, "p1", force=True, now=NOW)
    assert lease is not None
    # Organizer tries to overwrite confirmed item and rejected link, AND proposes cand_* cluster.
    res = store.commit_organizer_result(
        OWNER,
        "p1",
        lease_id=lease["lease_id"],
        base_dirty_rev=lease["base_dirty_rev"],
        next_due_at=(NOW + timedelta(hours=6)).timestamp(),
        candidate_links=[
            {
                "ask_id": ask_confirmed["ask_id"],
                "source_id": "native",
                "uid": t_confirmed["uid"],
                "reason": "should skip",
            },
            {
                "ask_id": ask_confirmed["ask_id"],
                "source_id": "native",
                "uid": t_rejected["uid"],
                "reason": "should skip rejected",
            },
        ],
        candidate_groups=[
            {
                "title": "Legacy cluster",
                "reason": "Share common component",
                "confidence": 0.9,
                "items": [
                    {"source_id": "native", "uid": t_legacy_1["uid"]},
                    {"source_id": "native", "uid": t_legacy_2["uid"]},
                    {"source_id": "native", "uid": t_confirmed["uid"]},
                ],
            }
        ],
        now=NOW,
    )
    assert res["committed"] is True
    assert res["applied_groups"] == 1
    assert res["applied_links"] == 2  # t_confirmed excluded cleanly via slash item_key

    engine = get_or_create_engine(db_uri)
    with Session(engine) as db:
        confirmed_link = db.get(
            SqlTaskBoardAskLink, (0, OWNER, ask_confirmed["ask_id"], "native", t_confirmed["uid"])
        )
        assert confirmed_link is not None
        assert confirmed_link.link_state == "confirmed"
        assert confirmed_link.confirmed_item_key == confirmed_item_key(
            "native", t_confirmed["uid"]
        )

        cand_asks = list(
            db.scalars(
                select(SqlTaskBoardAsk).where(
                    SqlTaskBoardAsk.workspace_id == current_workspace_id(),
                    SqlTaskBoardAsk.owner_id == OWNER,
                    SqlTaskBoardAsk.ask_id.like("cand_%"),
                )
            )
        )
        assert len(cand_asks) == 1
        cand_id = cand_asks[0].ask_id
        cand_links = list(
            db.scalars(
                select(SqlTaskBoardAskLink).where(
                    SqlTaskBoardAskLink.workspace_id == 0,
                    SqlTaskBoardAskLink.owner_id == OWNER,
                    SqlTaskBoardAskLink.ask_id == cand_id,
                )
            )
        )
        assert all(ln.link_state == "suggested" for ln in cand_links)
        assert len(cand_links) == 2

    # User confirms the legacy group -> binds links cleanly and prunes empty cand_* row.
    grouped = store.confirm_ask_group(
        OWNER,
        project_key="p1",
        title="Confirmed legacy ask",
        item_refs=[("native", t_legacy_1["uid"]), ("native", t_legacy_2["uid"])],
        now=NOW + timedelta(seconds=10),
    )
    assert grouped["ask_id"].startswith("ask_")
    with Session(engine) as db:
        remaining_cands = list(
            db.scalars(
                select(SqlTaskBoardAsk).where(
                    SqlTaskBoardAsk.workspace_id == 0,
                    SqlTaskBoardAsk.owner_id == OWNER,
                    SqlTaskBoardAsk.ask_id.like("cand_%"),
                )
            )
        )
        assert remaining_cands == []


def test_lease_fencing_and_25_dirty_asks_backlog_drain(store: TaskBoardStore, db_uri: str) -> None:
    ask_ids: list[str] = []
    for idx in range(25):
        created = store.create_ask(
            OWNER,
            project_key="p1",
            title=f"Dirty Ask {idx:02d}",
            now=NOW + timedelta(seconds=idx),
        )["ask"]
        ask_ids.append(created["ask_id"])

    lease_1 = store.claim_organizer_lease(OWNER, "p1", now=NOW + timedelta(seconds=30))
    assert lease_1 is not None
    # Contending claim fails while active lease holds.
    assert store.claim_organizer_lease(OWNER, "p1", now=NOW + timedelta(seconds=31)) is None

    inputs_1 = store.read_organizer_inputs(OWNER, "p1", now=NOW + timedelta(seconds=30))
    assert len(inputs_1["dirty_asks"]) == 20
    assert inputs_1["total_dirty_asks"] == 25
    assert inputs_1["remaining_dirty_asks"] == 5
    assert inputs_1["remaining_backlog"] == 5

    # Wrong lease_id cannot commit.
    stale = store.commit_organizer_result(
        OWNER,
        "p1",
        lease_id="lease_wrong",
        base_dirty_rev=lease_1["base_dirty_rev"],
        next_due_at=(NOW + timedelta(hours=6)).timestamp(),
        now=NOW + timedelta(seconds=32),
    )
    assert stale["committed"] is False
    assert stale["reason"] == "lease_lost"

    # Batch 1 drains 20 summaries -> processed_rev MUST NOT advance while backlog remains.
    summaries_1 = [
        {
            "ask_id": a["ask_id"],
            "summary_text": f"Summary for {a['ask_id']}",
            "expected_evidence_rev": a["evidence_rev"],
        }
        for a in inputs_1["dirty_asks"]
    ]
    res_1 = store.commit_organizer_result(
        OWNER,
        "p1",
        lease_id=lease_1["lease_id"],
        base_dirty_rev=lease_1["base_dirty_rev"],
        next_due_at=(NOW + timedelta(hours=6)).timestamp(),
        summary_updates=summaries_1,
        remaining_backlog=inputs_1["remaining_backlog"],
        now=NOW + timedelta(seconds=35),
    )
    assert res_1["committed"] is True
    assert res_1["updated_asks"] == 20
    assert res_1["processed_rev"] < res_1["dirty_rev"]
    assert res_1["remaining_backlog"] == 5

    with Session(get_or_create_engine(db_uri)) as db:
        q = db.get(SqlTaskBoardOrganizerQueue, (0, OWNER, "p1"))
        assert q is not None and q.next_due_at == pytest.approx(
            (NOW + timedelta(seconds=40)).timestamp()
        )

    # Batch 2 runs at +5s, drains remaining 5, and advances processed_rev cleanly.
    lease_2 = store.claim_organizer_lease(OWNER, "p1", now=NOW + timedelta(seconds=40))
    assert lease_2 is not None
    inputs_2 = store.read_organizer_inputs(OWNER, "p1", now=NOW + timedelta(seconds=40))
    assert len(inputs_2["dirty_asks"]) == 5
    assert inputs_2["remaining_backlog"] == 0

    summaries_2 = [
        {
            "ask_id": a["ask_id"],
            "summary_text": f"Summary for {a['ask_id']}",
            "expected_evidence_rev": a["evidence_rev"],
        }
        for a in inputs_2["dirty_asks"]
    ]
    res_2 = store.commit_organizer_result(
        OWNER,
        "p1",
        lease_id=lease_2["lease_id"],
        base_dirty_rev=lease_2["base_dirty_rev"],
        next_due_at=(NOW + timedelta(hours=6)).timestamp(),
        summary_updates=summaries_2,
        remaining_backlog=0,
        now=NOW + timedelta(seconds=42),
    )
    assert res_2["committed"] is True
    assert res_2["updated_asks"] == 5
    assert res_2["processed_rev"] == res_2["dirty_rev"]

    # Non-forced claim respects next_due_at = NOW + 6h; abort lease release clears lease safely.
    assert store.claim_organizer_lease(OWNER, "p1", now=NOW + timedelta(seconds=51)) is None
    store.create_ask(OWNER, project_key="p1", title="Extra ask", now=NOW + timedelta(seconds=50))
    lease_3 = store.claim_organizer_lease(OWNER, "p1", now=NOW + timedelta(hours=6, seconds=1))
    assert lease_3 is not None
    assert store.release_organizer_lease(
        OWNER, "p1", lease_id=lease_3["lease_id"], now=NOW + timedelta(hours=6, seconds=2)
    )
    assert (
        store.claim_organizer_lease(OWNER, "p1", now=NOW + timedelta(hours=6, seconds=3))
        is not None
    )


def test_active_children_for_parents_excludes_timer_and_settling(db_uri: str) -> None:
    conv_store = SqlAlchemyConversationStore(db_uri)
    liveness_store = SessionLivenessStore(conv_store)
    parent_run = uuid4().hex
    child_run = uuid4().hex
    parent_timer = uuid4().hex
    child_timer = uuid4().hex
    parent_settle = uuid4().hex
    child_settle = uuid4().hex

    engine = get_or_create_engine(db_uri)
    now_s = int(NOW.timestamp())
    with Session(engine) as db, db.begin():
        for sid, parent in (
            (parent_run, None),
            (child_run, parent_run),
            (parent_timer, None),
            (child_timer, parent_timer),
            (parent_settle, None),
            (child_settle, parent_settle),
        ):
            root = parent or sid
            db.add(
                SqlConversation(
                    id=sid,
                    root_conversation_id=root,
                    parent_conversation_id=parent,
                    agent_id=uuid4().hex,
                    created_at=now_s - 500,
                    updated_at=now_s - 10,
                )
            )
            state = "running" if sid == child_run else "idle"
            idle_since = None if state == "running" else float(now_s - 10)
            wake_at = float(now_s + 600) if sid == child_timer else None
            db.add(
                SqlConversationMetadata(
                    id=sid,
                    host_id=None,
                    workspace=None,
                    liveness_state=state,
                    liveness_owner_id=OWNER,
                    liveness_root_id=root,
                    liveness_archived=False,
                    liveness_last_activity=now_s - 10,
                    idle_since=idle_since,
                    next_wake_at=wake_at,
                )
            )
            if parent is None:
                db.add(
                    SqlSessionPermission(
                        conversation_id=root,
                        user_id=OWNER,
                        level=LEVEL_OWNER,
                    )
                )

    active = liveness_store.active_children_for_parents(
        OWNER,
        (parent_run, parent_timer, parent_settle),
        online_hosts=(),
        now=float(now_s),
    )
    assert active == {parent_run}
