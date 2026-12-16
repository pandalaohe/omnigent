"""Store tests for S1 Ask, Offer, Feed visibility/replay/deletion, and concurrent dedupe."""

from __future__ import annotations

import json
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session

from omnigent.db.db_models import (
    SqlTaskBoardAcceptanceOffer,
    SqlTaskBoardAsk,
    SqlTaskBoardAskLink,
    SqlTaskBoardOrganizerQueue,
    current_workspace_id,
)
from omnigent.db.utils import get_or_create_engine
from omnigent.server.task_board.models import ReportError, TaskBoardLimits, parse_report, utc_text
from omnigent.stores.task_board_snapshots import digest
from omnigent.stores.task_board_store import TaskBoardStore

OWNER = "alice@example.test"
NOW = datetime(2026, 12, 15, 8, 0, 0, tzinfo=UTC)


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


@pytest.fixture
def store(db_uri: str) -> TaskBoardStore:
    return TaskBoardStore(db_uri)


def _publish_snapshot(
    store: TaskBoardStore,
    owner: str,
    source_id: str,
    tasks: list[dict[str, Any]],
    *,
    snapshot_id: str,
    base_id: str | None = None,
    sequence: int = 1,
    updated: datetime = NOW,
    removed: tuple[str, ...] = (),
    auto_accept_days: int = 0,
    source_generation: str | None = None,
    all_tasks: list[dict[str, Any]] | None = None,
    between_append_and_publish: Callable[[], None] | None = None,
) -> str:
    stamp = utc_text(updated.timestamp())
    metadata: dict[str, Any] = {
        "@type": "Group",
        "uid": "feed-group",
        "updated": stamp,
        "sequence": sequence,
        "omnigent.ai:sourceDisplay": {"version": 1, "asOf": stamp, "timeZone": "UTC"},
    }
    doc_items = all_tasks if all_tasks is not None else tasks
    document = {
        "group": metadata,
        "tasks": sorted(doc_items, key=lambda item: item["uid"]),
        "removedUids": sorted(removed),
    }
    header: dict[str, Any] = {
        "id": snapshot_id,
        "baseId": base_id,
        "chunkCount": 1,
        "expectedTaskCount": len(doc_items) - len(removed),
        "contentHash": digest(document),
        "coverageFrom": "2026-12-15",
        "coverageTo": "2026-12-15",
    }
    if source_generation is not None:
        header["sourceGeneration"] = source_generation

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

    receipt = store.write(owner, source_id, _op("begin", []), now=updated)
    generation = receipt.snapshot["sourceGeneration"]
    append_extra: dict[str, Any] = {"chunkIndex": 0, "sourceGeneration": generation}
    if removed:
        append_extra["removedUids"] = list(removed)
    store.write(
        owner,
        source_id,
        _op("append", tasks, **append_extra),
        now=updated,
    )
    if between_append_and_publish is not None:
        between_append_and_publish()
    store.write(
        owner,
        source_id,
        _op("publish", [], sourceGeneration=generation),
        now=updated,
        auto_accept_days=auto_accept_days,
    )
    return generation


def test_t6_staging_visibility_replay_immutability_and_delete(
    store: TaskBoardStore, db_uri: str
) -> None:
    """Staging/shadow defers Asks & Offers; finalized offers resist replay & source delete."""
    engine = get_or_create_engine(db_uri)
    doc_tasks = [
        _task(
            "u-1",
            **{
                "omnigent.ai:ask": {
                    "id": "ext-ask-1",
                    "title": "Build progress digest",
                    "quote": "Please build the digest view",
                    "originSessionId": "11111111111111111111111111111111",
                    "originMessageId": "msg-100",
                },
                "omnigent.ai:acceptance": {
                    "offerId": "ext-offer-1",
                    "state": "pending",
                    "offeredAt": utc_text(NOW.timestamp()),
                    "deliverySummary": "Digest table ready",
                },
            },
        )
    ]
    stamp1 = utc_text(NOW.timestamp())
    meta1: dict[str, Any] = {
        "@type": "Group",
        "uid": "feed-group",
        "updated": stamp1,
        "sequence": 1,
        "omnigent.ai:sourceDisplay": {"version": 1, "asOf": stamp1, "timeZone": "UTC"},
    }
    header1: dict[str, Any] = {
        "id": "snap-1",
        "baseId": None,
        "chunkCount": 1,
        "expectedTaskCount": 1,
        "contentHash": digest(
            {
                "group": meta1,
                "tasks": sorted(doc_tasks, key=lambda item: item["uid"]),
                "removedUids": [],
            }
        ),
        "coverageFrom": "2026-12-15",
        "coverageTo": "2026-12-15",
    }
    begin1 = deepcopy(meta1)
    begin1["entries"] = []
    begin1["omnigent.ai:sourceDisplay"]["snapshot"] = {**header1, "operation": "begin"}
    receipt = store.write(OWNER, "src-a", _parse(begin1), now=NOW)
    gen1 = receipt.snapshot["sourceGeneration"]
    append1 = deepcopy(meta1)
    append1["entries"] = doc_tasks
    append1["omnigent.ai:sourceDisplay"]["snapshot"] = {
        **header1,
        "operation": "append",
        "chunkIndex": 0,
        "sourceGeneration": gen1,
    }
    store.write(OWNER, "src-a", _parse(append1), now=NOW)

    with Session(engine) as session:
        assert session.scalars(select_asks(OWNER)).all() == []
        assert session.scalars(select_offers(OWNER)).all() == []

    pub1 = deepcopy(meta1)
    pub1["entries"] = []
    pub1["omnigent.ai:sourceDisplay"]["snapshot"] = {
        **header1,
        "operation": "publish",
        "sourceGeneration": gen1,
    }
    store.write(
        OWNER,
        "src-a",
        _parse(pub1),
        now=NOW,
        auto_accept_days=3,
    )

    with Session(engine) as session:
        asks = session.scalars(select_asks(OWNER)).all()
        assert len(asks) == 1
        ask_id = asks[0].ask_id
        offer = session.get(SqlTaskBoardAcceptanceOffer, (0, OWNER, "src-a", "ext-offer-1"))
        assert offer is not None
        assert offer.state == "pending"
        assert offer.expires_at == pytest.approx(NOW.timestamp() + 3 * 86400.0)
        # Mark offer finalized (accepted) to verify replay immutability.
        offer.state = "accepted"
        offer.decided_at = NOW.timestamp() + 60.0
        queue = session.get(SqlTaskBoardOrganizerQueue, (0, OWNER, "src:src-a"))
        assert queue is not None
        queue.processed_rev = queue.dirty_rev
        initial_processed_rev = queue.processed_rev
        session.commit()

    # Heartbeat-only update (workedBy[].to changed) with identical Ask & finalized Offer.
    t2 = NOW + timedelta(minutes=5)
    heartbeat_task = _task(
        "u-1",
        updated=t2,
        sequence=1,
        **{
            "omnigent.ai:workedBy": [
                {
                    "session": "11111111111111111111111111111111",
                    "from": utc_text(NOW.timestamp()),
                    "to": utc_text(t2.timestamp()),
                }
            ],
            **{k: v for k, v in doc_tasks[0].items() if k.startswith("omnigent.ai:")},
        },
    )
    gen2 = _publish_snapshot(
        store,
        OWNER,
        "src-a",
        [heartbeat_task],
        snapshot_id="snap-2",
        base_id="snap-1",
        sequence=2,
        updated=t2,
        source_generation=gen1,
    )
    with Session(engine) as session:
        offer = session.get(SqlTaskBoardAcceptanceOffer, (0, OWNER, "src-a", "ext-offer-1"))
        assert offer is not None
        assert offer.state == "accepted"
        queue = session.get(SqlTaskBoardOrganizerQueue, (0, OWNER, "src:src-a"))
        assert queue is not None
        assert queue.dirty_rev == initial_processed_rev

    # User split ("reject") must resist subsequent feed replay.
    store.update_ask_link(OWNER, ask_id, source_id="src-a", uid="u-1", action="reject", now=t2)
    t3 = t2 + timedelta(minutes=5)
    replay_task = _task(
        "u-1",
        updated=t3,
        sequence=2,
        title="Updated title",
        **{k: v for k, v in doc_tasks[0].items() if k.startswith("omnigent.ai:")},
    )
    gen3 = _publish_snapshot(
        store,
        OWNER,
        "src-a",
        [replay_task],
        snapshot_id="snap-3",
        base_id="snap-2",
        sequence=3,
        updated=t3,
        source_generation=gen2,
    )
    with Session(engine) as session:
        link = session.get(SqlTaskBoardAskLink, (0, OWNER, ask_id, "src-a", "u-1"))
        assert link is not None
        assert link.link_state == "rejected"
        assert link.user_locked is True
        assert link.confirmed_item_key is None
        queue = session.get(SqlTaskBoardOrganizerQueue, (0, OWNER, "src:src-a"))
        assert queue is not None
        assert queue.dirty_rev > initial_processed_rev

    # Add second pending offer before conflicting replay test, then check source deletion.
    t4 = t3 + timedelta(minutes=5)
    offer2_task = _task(
        "u-3",
        updated=t4,
        **{
            "omnigent.ai:ask": {"id": "ext-ask-1", "title": "Build progress digest"},
            "omnigent.ai:acceptance": {
                "offerId": "ext-offer-pending",
                "state": "pending",
                "offeredAt": utc_text(t4.timestamp()),
            },
        },
    )
    gen4 = _publish_snapshot(
        store,
        OWNER,
        "src-a",
        [offer2_task],
        snapshot_id="snap-4",
        base_id="snap-3",
        sequence=4,
        updated=t4,
        source_generation=gen3,
        all_tasks=[replay_task, offer2_task],
    )

    # Conflicting offerId claiming a different Ask fails 422.
    t5 = t4 + timedelta(minutes=5)
    bad_task = _task(
        "u-2",
        updated=t5,
        **{
            "omnigent.ai:ask": {"id": "ext-ask-2", "title": "Another Ask"},
            "omnigent.ai:acceptance": {
                "offerId": "ext-offer-1",
                "state": "pending",
                "offeredAt": utc_text(t5.timestamp()),
            },
        },
    )
    with pytest.raises(ReportError) as exc_info:
        _publish_snapshot(
            store,
            OWNER,
            "src-a",
            [bad_task],
            snapshot_id="snap-bad",
            base_id="snap-4",
            sequence=5,
            updated=t5,
            source_generation=gen4,
            all_tasks=[replay_task, offer2_task, bad_task],
        )
    assert exc_info.value.status == 422

    assert store.delete_source(OWNER, "src-a") is True

    with Session(engine) as session:
        acc_offer = session.get(SqlTaskBoardAcceptanceOffer, (0, OWNER, "src-a", "ext-offer-1"))
        pen_offer = session.get(
            SqlTaskBoardAcceptanceOffer, (0, OWNER, "src-a", "ext-offer-pending")
        )
        assert acc_offer is not None and acc_offer.state == "accepted"
        assert pen_offer is not None and pen_offer.state == "withdrawn"
        assert session.scalars(select_links(OWNER)).all() == []


def test_t6_shadow_source_defers_until_unshadowed(store: TaskBoardStore, db_uri: str) -> None:
    engine = get_or_create_engine(db_uri)
    sh_task = _task(
        "sh-1",
        **{
            "omnigent.ai:ask": {"id": "shadow-ask", "title": "Shadow ask"},
            "omnigent.ai:acceptance": {
                "offerId": "shadow-offer",
                "state": "pending",
                "offeredAt": utc_text(NOW.timestamp()),
            },
        },
    )
    payload = _group(sh_task, **{"omnigent.ai:shadow": True})
    store.write(OWNER, "src-sh", _parse(payload), now=NOW)
    with Session(engine) as session:
        assert session.scalars(select_asks(OWNER, project_key="src:src-sh")).all() == []
        assert session.scalars(select_offers(OWNER, source_id="src-sh")).all() == []

    t2 = NOW + timedelta(minutes=2)
    store.write(
        OWNER,
        "src-sh",
        _parse(_group(sh_task, updated=t2, **{"omnigent.ai:shadow": False})),
        now=t2,
    )
    with Session(engine) as session:
        assert len(session.scalars(select_asks(OWNER, project_key="src:src-sh")).all()) == 1
        assert len(session.scalars(select_offers(OWNER, source_id="src-sh")).all()) == 1


def test_t7_concurrent_ask_dedupe_and_single_confirmed_link(
    store: TaskBoardStore, db_uri: str
) -> None:
    """Concurrent Ask captures dedupe to 1 Ask; concurrent confirm leaves <= 1 confirmed Ask."""
    item = store.native_create(OWNER, "user:alice", {"title": "Shared item"})
    uid = item["uid"]

    def capture(_idx: int) -> str:
        res = store.create_ask(
            OWNER,
            project_key="proj-concurrent",
            title="Concurrent capture",
            origin_session_id="22222222222222222222222222222222",
            origin_message_id="msg-race",
        )
        return res["ask"]["ask_id"]

    with ThreadPoolExecutor(max_workers=4) as pool:
        captured_ids = list(pool.map(capture, range(8)))
    assert len(set(captured_ids)) == 1

    ask_a = store.create_ask(OWNER, project_key="proj-concurrent", title="Ask A")["ask"]["ask_id"]
    ask_b = store.create_ask(OWNER, project_key="proj-concurrent", title="Ask B")["ask"]["ask_id"]

    def confirm_target(target_ask: str) -> None:
        store.update_ask_link(OWNER, target_ask, source_id="native", uid=uid, action="confirm")

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(confirm_target, [ask_a, ask_b, ask_a, ask_b]))

    engine = get_or_create_engine(db_uri)
    with Session(engine) as session:
        confirmed = session.scalars(
            sa.select(SqlTaskBoardAskLink).where(
                SqlTaskBoardAskLink.workspace_id == current_workspace_id(),
                SqlTaskBoardAskLink.owner_id == OWNER,
                SqlTaskBoardAskLink.confirmed_item_key == f"native/{uid}",
            )
        ).all()
        assert len(confirmed) == 1
        assert confirmed[0].link_state == "confirmed"


def test_native_close_offer_all_legacy_confirm_and_reopen_fork(
    store: TaskBoardStore, db_uri: str
) -> None:
    """Verify legacy first-Ask confirmation, native close offer (0 days -> None), and reopen."""
    engine = get_or_create_engine(db_uri)
    legacy_1 = store.native_create(OWNER, "user:alice", {"title": "Legacy one", "project": "p1"})
    legacy_2 = store.native_create(OWNER, "user:alice", {"title": "Legacy two", "project": "p1"})

    grouped = store.confirm_ask_group(
        OWNER,
        project_key="p1",
        title="Grouped legacy ask",
        item_refs=[("native", legacy_1["uid"]), ("native", legacy_2["uid"])],
        ask_id=None,
        now=NOW,
    )
    ask_id = grouped["ask_id"]
    assert len(grouped["links"]) == 2
    assert all(link["link_state"] == "confirmed" for link in grouped["links"])

    closed = store.native_close(
        OWNER,
        "session:33333333333333333333333333333333",
        legacy_1["uid"],
        "done",
        offer_acceptance=True,
        delivery_summary="Delivered both legacy tasks",
        delivery_ref="commit:abc123",
        auto_accept_days=0,
    )
    offer = closed["acceptance_offer"]
    assert offer["ask_id"] == ask_id
    assert offer["state"] == "pending"
    assert offer["expires_at"] is None

    # Mark accepted and reopen -> forks a follow-up Ask preserving original Ask.
    with Session(engine) as session:
        row = session.get(SqlTaskBoardAcceptanceOffer, (0, OWNER, "native", offer["offer_id"]))
        assert row is not None
        row.state = "accepted"
        row.decided_at = NOW.timestamp()
        session.commit()

    reopened = store.reopen_ask(OWNER, ask_id, title="Follow-up work", now=NOW)
    assert reopened["followup_created"] is True
    assert reopened["ask"]["ask_id"] != ask_id
    assert reopened["ask"]["reopened_from_ask_id"] == ask_id


def test_feed_ask_adopts_existing_native_ask_by_origin_dedupe(
    store: TaskBoardStore, db_uri: str
) -> None:
    native_ask = store.create_ask(
        OWNER,
        project_key="src-adopt",
        title="Native capture",
        origin_session_id="44444444444444444444444444444444",
        origin_message_id="msg-shared",
        now=NOW,
    )["ask"]
    feed_task = _task(
        "f-1",
        **{
            "omnigent.ai:ask": {
                "id": "feed-ext-id",
                "title": "Native capture updated",
                "originSessionId": "44444444444444444444444444444444",
                "originMessageId": "msg-shared",
            }
        },
    )
    store.write(OWNER, "src-adopt", _parse(_group(feed_task)), now=NOW)
    fetched = store.get_ask(OWNER, native_ask["ask_id"])
    assert fetched is not None
    assert fetched["title"] == "Native capture updated"
    assert [link["ref"] for link in fetched["links"]] == ["src-adopt/f-1"]


def test_gone_return_does_not_revive_withdrawn_offer_and_heartbeat_preserves_shared_ask(
    store: TaskBoardStore, db_uri: str
) -> None:
    """Finding 4: gone returns preserve withdrawn offers; heartbeats preserve newer Ask titles."""
    engine = get_or_create_engine(db_uri)
    t1 = NOW
    item_ret = _task(
        "u-ret",
        updated=t1,
        sequence=0,
        **{
            "omnigent.ai:acceptance": {
                "offerId": "o-ret",
                "state": "pending",
                "offeredAt": utc_text(t1.timestamp()),
            }
        },
    )
    store.write(
        OWNER, "src-ret", _parse(_group(item_ret, **{"omnigent.ai:complete": "all"})), now=t1
    )
    with Session(engine) as session:
        offer = session.get(SqlTaskBoardAcceptanceOffer, (0, OWNER, "src-ret", "o-ret"))
        assert offer is not None and offer.state == "pending"
        queue = session.get(SqlTaskBoardOrganizerQueue, (0, OWNER, "src:src-ret"))
        assert queue is not None
        rev_after_create = queue.dirty_rev

    # Mark item gone via complete report omitting u-ret -> offer is withdrawn.
    t2 = t1 + timedelta(minutes=2)
    store.write(
        OWNER,
        "src-ret",
        _parse(_group(updated=t2, **{"omnigent.ai:complete": "all"})),
        now=t2,
    )
    with Session(engine) as session:
        offer = session.get(SqlTaskBoardAcceptanceOffer, (0, OWNER, "src-ret", "o-ret"))
        assert offer is not None and offer.state == "withdrawn"
        queue = session.get(SqlTaskBoardOrganizerQueue, (0, OWNER, "src:src-ret"))
        assert queue is not None
        rev_after_gone = queue.dirty_rev
        assert rev_after_gone > rev_after_create

    # Return at equal version -> item becomes visible & dirty_rev bumps, offer stays withdrawn.
    t3 = t2 + timedelta(minutes=2)
    store.write(
        OWNER,
        "src-ret",
        _parse(_group(item_ret, updated=t3, **{"omnigent.ai:complete": "all"})),
        now=t3,
    )
    with Session(engine) as session:
        offer = session.get(SqlTaskBoardAcceptanceOffer, (0, OWNER, "src-ret", "o-ret"))
        assert offer is not None and offer.state == "withdrawn"
        queue = session.get(SqlTaskBoardOrganizerQueue, (0, OWNER, "src:src-ret"))
        assert queue is not None
        assert queue.dirty_rev > rev_after_gone
        rev_after_return = queue.dirty_rev

    # Newer non-acceptance version carrying identical acceptance payload -> stays withdrawn.
    t4 = t3 + timedelta(minutes=2)
    item_ret_v2 = _task(
        "u-ret",
        updated=t4,
        sequence=1,
        title="Task u-ret renamed",
        **{"omnigent.ai:acceptance": item_ret["omnigent.ai:acceptance"]},
    )
    store.write(
        OWNER,
        "src-ret",
        _parse(_group(item_ret_v2, updated=t4, **{"omnigent.ai:complete": "all"})),
        now=t4,
    )
    with Session(engine) as session:
        offer = session.get(SqlTaskBoardAcceptanceOffer, (0, OWNER, "src-ret", "o-ret"))
        assert offer is not None and offer.state == "withdrawn"
        queue = session.get(SqlTaskBoardOrganizerQueue, (0, OWNER, "src:src-ret"))
        assert queue is not None
        assert queue.dirty_rev > rev_after_return

    # Changed acceptance payload in a newer version creates the new pending offer cleanly.
    t5 = t4 + timedelta(minutes=2)
    item_ret_v3 = _task(
        "u-ret",
        updated=t5,
        sequence=2,
        title="Task u-ret renamed",
        **{
            "omnigent.ai:acceptance": {
                "offerId": "o-ret-2",
                "state": "pending",
                "offeredAt": utc_text(t5.timestamp()),
            }
        },
    )
    store.write(
        OWNER,
        "src-ret",
        _parse(_group(item_ret_v3, updated=t5, **{"omnigent.ai:complete": "all"})),
        now=t5,
    )
    with Session(engine) as session:
        old_offer = session.get(SqlTaskBoardAcceptanceOffer, (0, OWNER, "src-ret", "o-ret"))
        new_offer = session.get(SqlTaskBoardAcceptanceOffer, (0, OWNER, "src-ret", "o-ret-2"))
        assert old_offer is not None and old_offer.state == "withdrawn"
        assert new_offer is not None and new_offer.state == "pending"

    # 4b: Task A keeps old Ask title, Task B updates it; heartbeat on A keeps new title.
    ask_old = {"id": "ext-shared", "title": "Old Title"}
    ask_new = {"id": "ext-shared", "title": "New Title"}
    task_a = _task("a-1", updated=t1, sequence=0, **{"omnigent.ai:ask": ask_old})
    task_b = _task("b-1", updated=t2, sequence=0, **{"omnigent.ai:ask": ask_new})
    store.write(OWNER, "src-hb", _parse(_group(task_a, task_b, updated=t2)), now=t2)
    with Session(engine) as session:
        asks = session.scalars(select_asks(OWNER, project_key="src:src-hb")).all()
        assert len(asks) == 1
        shared_ask_id = asks[0].ask_id
        assert asks[0].title == "New Title"
        rev_before_hb = asks[0].evidence_rev
        queue = session.get(SqlTaskBoardOrganizerQueue, (0, OWNER, "src:src-hb"))
        assert queue is not None
        qrev_before_hb = queue.dirty_rev

    heartbeat_a = _task(
        "a-1",
        updated=t3,
        sequence=1,
        **{
            "omnigent.ai:workedBy": [
                {
                    "session": "11111111111111111111111111111111",
                    "from": utc_text(t1.timestamp()),
                    "to": utc_text(t3.timestamp()),
                }
            ],
            "omnigent.ai:ask": ask_old,
        },
    )
    store.write(OWNER, "src-hb", _parse(_group(heartbeat_a, updated=t3)), now=t3)
    with Session(engine) as session:
        ask_after = session.get(SqlTaskBoardAsk, (0, OWNER, shared_ask_id))
        assert ask_after is not None
        assert ask_after.title == "New Title"
        assert ask_after.evidence_rev == rev_before_hb
        queue_after = session.get(SqlTaskBoardOrganizerQueue, (0, OWNER, "src:src-hb"))
        assert queue_after is not None
        assert queue_after.dirty_rev == qrev_before_hb


def test_native_close_offer_idempotent_on_retry_and_reopen_supersedes(
    store: TaskBoardStore, db_uri: str
) -> None:
    """Finding 5: repeated native close returns the same Offer ID; reopen+reclose supersedes."""
    engine = get_or_create_engine(db_uri)
    ask = store.create_ask(OWNER, project_key="p-idem", title="Idempotent close Ask", now=NOW)[
        "ask"
    ]
    linked = store.native_create(
        OWNER,
        "user:alice",
        {"title": "Linked task", "project": "p-idem", "ask_id": ask["ask_id"]},
    )
    unlinked = store.native_create(
        OWNER, "user:alice", {"title": "Unlinked task", "project": "p-idem"}
    )

    first = store.native_close(
        OWNER,
        "session:11111111111111111111111111111111",
        linked["uid"],
        "done",
        offer_acceptance=True,
        delivery_summary="First delivery",
        auto_accept_days=3,
    )
    first_offer = first["acceptance_offer"]
    retry = store.native_close(
        OWNER,
        "session:11111111111111111111111111111111",
        linked["uid"],
        "done",
        offer_acceptance=True,
        delivery_summary="Retry delivery",
        auto_accept_days=7,
    )
    assert retry["acceptance_offer"]["offer_id"] == first_offer["offer_id"]
    assert retry["acceptance_offer"]["expires_at"] == pytest.approx(first_offer["expires_at"])

    # Unlinked task retries also stay single-offer idempotent.
    u1 = store.native_close(
        OWNER,
        "user:alice",
        unlinked["uid"],
        "done",
        offer_acceptance=True,
        delivery_summary="Unlinked delivery",
        auto_accept_days=3,
    )
    u2 = store.native_close(
        OWNER,
        "user:alice",
        unlinked["uid"],
        "done",
        offer_acceptance=True,
        delivery_summary="Unlinked retry",
        auto_accept_days=5,
    )
    assert u2["acceptance_offer"]["offer_id"] == u1["acceptance_offer"]["offer_id"]

    # Post-close comments and title edits advance row.sequence but preserve close offer identity.
    store.native_comment(OWNER, "user:alice", linked["uid"], "Post-close note")
    store.native_patch(OWNER, "user:alice", linked["uid"], {"title": "Linked task edited"})
    retry_after_comment = store.native_close(
        OWNER,
        "session:11111111111111111111111111111111",
        linked["uid"],
        "done",
        offer_acceptance=True,
        delivery_summary="Retry after comment",
        auto_accept_days=7,
    )
    assert retry_after_comment["acceptance_offer"]["offer_id"] == first_offer["offer_id"]
    assert retry_after_comment["acceptance_offer"]["expires_at"] == pytest.approx(
        first_offer["expires_at"]
    )

    store.native_comment(OWNER, "user:alice", unlinked["uid"], "Unlinked post-close note")
    u3 = store.native_close(
        OWNER,
        "user:alice",
        unlinked["uid"],
        "done",
        offer_acceptance=True,
        delivery_summary="Unlinked retry after comment",
        auto_accept_days=5,
    )
    assert u3["acceptance_offer"]["offer_id"] == u1["acceptance_offer"]["offer_id"]

    with Session(engine) as session:
        unlinked_offers = session.scalars(
            sa.select(SqlTaskBoardAcceptanceOffer).where(
                SqlTaskBoardAcceptanceOffer.workspace_id == current_workspace_id(),
                SqlTaskBoardAcceptanceOffer.owner_id == OWNER,
                SqlTaskBoardAcceptanceOffer.uid == unlinked["uid"],
            )
        ).all()
        assert len(unlinked_offers) == 1
        linked_first = session.get(
            SqlTaskBoardAcceptanceOffer, (0, OWNER, "native", first_offer["offer_id"])
        )
        assert linked_first is not None and linked_first.state == "pending"

    # Reserved close-offer prefix cannot be forged manually.
    with pytest.raises(ReportError) as forged_exc:
        store.create_acceptance_offer(
            OWNER,
            ask_id=ask["ask_id"],
            uid=linked["uid"],
            offer_id="native-close:forged",
            now=NOW,
        )
    assert forged_exc.value.status == 422

    # Reopening and closing again advances transition -> creates fresh offer and supersedes old.
    store.native_reopen(OWNER, "user:alice", linked["uid"])
    second = store.native_close(
        OWNER,
        "session:11111111111111111111111111111111",
        linked["uid"],
        "done",
        offer_acceptance=True,
        delivery_summary="Second delivery",
        auto_accept_days=3,
    )
    second_offer = second["acceptance_offer"]
    assert second_offer["offer_id"] != first_offer["offer_id"]
    with Session(engine) as session:
        prev_row = session.get(
            SqlTaskBoardAcceptanceOffer, (0, OWNER, "native", first_offer["offer_id"])
        )
        next_row = session.get(
            SqlTaskBoardAcceptanceOffer, (0, OWNER, "native", second_offer["offer_id"])
        )
        assert prev_row is not None and prev_row.state == "withdrawn"
        assert next_row is not None and next_row.state == "pending"


def test_staging_reassignment_preserves_gone_return_flags_and_withdrawn_offer(
    store: TaskBoardStore, db_uri: str
) -> None:
    """R2-1: reassigning source during staging preserves item delta flags and marks both dirty."""
    engine = get_or_create_engine(db_uri)
    t1 = NOW
    t2 = t1 + timedelta(minutes=2)
    t3 = t2 + timedelta(minutes=2)
    task_stag = _task(
        "u-stag",
        updated=t1,
        sequence=0,
        **{
            "omnigent.ai:acceptance": {
                "offerId": "o-stag",
                "state": "pending",
                "offeredAt": utc_text(t1.timestamp()),
            }
        },
    )
    gen1 = _publish_snapshot(
        store, OWNER, "src-stag", [task_stag], snapshot_id="s-1", sequence=1, updated=t1
    )
    gen2 = _publish_snapshot(
        store,
        OWNER,
        "src-stag",
        [],
        snapshot_id="s-2",
        base_id="s-1",
        sequence=2,
        updated=t2,
        removed=("u-stag",),
        source_generation=gen1,
        all_tasks=[task_stag],
    )
    with Session(engine) as session:
        offer = session.get(SqlTaskBoardAcceptanceOffer, (0, OWNER, "src-stag", "o-stag"))
        assert offer is not None and offer.state == "withdrawn"
        old_q = session.get(SqlTaskBoardOrganizerQueue, (0, OWNER, "src:src-stag"))
        assert old_q is not None
        rev_old_before = old_q.dirty_rev

    new_project_id = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
    _publish_snapshot(
        store,
        OWNER,
        "src-stag",
        [task_stag],
        snapshot_id="s-3",
        base_id="s-2",
        sequence=3,
        updated=t3,
        source_generation=gen2,
        between_append_and_publish=lambda: store.assign_source_project(
            OWNER, "src-stag", new_project_id
        ),
    )
    with Session(engine) as session:
        offer = session.get(SqlTaskBoardAcceptanceOffer, (0, OWNER, "src-stag", "o-stag"))
        assert offer is not None
        assert offer.state == "withdrawn"
        assert offer.project_key == new_project_id
        old_q = session.get(SqlTaskBoardOrganizerQueue, (0, OWNER, "src:src-stag"))
        new_q = session.get(SqlTaskBoardOrganizerQueue, (0, OWNER, new_project_id))
        assert old_q is not None and old_q.dirty_rev > rev_old_before
        assert new_q is not None and new_q.dirty_rev >= 1


def test_feed_withdrawal_succeeds_after_user_regroups_task_to_another_ask(
    store: TaskBoardStore, db_uri: str
) -> None:
    """R2-2: feed offer withdrawal succeeds when user moved the task onto a different Ask."""
    engine = get_or_create_engine(db_uri)
    t1 = NOW
    t2 = t1 + timedelta(minutes=2)
    task_reg = _task(
        "u-reg",
        updated=t1,
        sequence=0,
        **{
            "omnigent.ai:ask": {"id": "ext-orig", "title": "Original Feed Ask"},
            "omnigent.ai:acceptance": {
                "offerId": "o-reg",
                "state": "pending",
                "offeredAt": utc_text(t1.timestamp()),
            },
        },
    )
    store.write(OWNER, "src-reg", _parse(_group(task_reg, updated=t1)), now=t1)
    orig_asks = store.get_ask
    with Session(engine) as session:
        asks = session.scalars(select_asks(OWNER, project_key="src:src-reg")).all()
        assert len(asks) == 1
        ask_orig_id = asks[0].ask_id
        ask_orig_rev = asks[0].evidence_rev

    ask_b = store.create_ask(OWNER, project_key="src:src-reg", title="Regrouped Ask", now=t1)[
        "ask"
    ]["ask_id"]
    store.update_ask_link(OWNER, ask_b, source_id="src-reg", uid="u-reg", action="confirm", now=t1)

    withdrawn_reg = _task(
        "u-reg",
        updated=t2,
        sequence=1,
        **{
            "omnigent.ai:ask": {"id": "ext-orig", "title": "Original Feed Ask"},
            "omnigent.ai:acceptance": {
                "offerId": "o-reg",
                "state": "withdrawn",
                "offeredAt": utc_text(t1.timestamp()),
            },
        },
    )
    store.write(OWNER, "src-reg", _parse(_group(withdrawn_reg, updated=t2)), now=t2)
    with Session(engine) as session:
        offer = session.get(SqlTaskBoardAcceptanceOffer, (0, OWNER, "src-reg", "o-reg"))
        assert offer is not None and offer.state == "withdrawn"
        assert offer.ask_id == ask_orig_id
        ask_orig_after = session.get(SqlTaskBoardAsk, (0, OWNER, ask_orig_id))
        assert ask_orig_after is not None
        assert ask_orig_after.title == "Original Feed Ask"
        assert ask_orig_after.evidence_rev == ask_orig_rev + 1
        orig_link = session.get(SqlTaskBoardAskLink, (0, OWNER, ask_orig_id, "src-reg", "u-reg"))
        assert orig_link is not None
        assert orig_link.link_state == "rejected"
        assert orig_link.confirmed_item_key is None

    fetched_b = orig_asks(OWNER, ask_b)
    assert fetched_b is not None
    assert [link["ref"] for link in fetched_b["links"]] == ["src-reg/u-reg"]
    assert fetched_b["links"][0]["user_locked"] is True


def select_asks(
    owner: str, *, project_key: str | None = None
) -> sa.Select[tuple[SqlTaskBoardAsk]]:
    stmt = sa.select(SqlTaskBoardAsk).where(
        SqlTaskBoardAsk.workspace_id == current_workspace_id(),
        SqlTaskBoardAsk.owner_id == owner,
    )
    if project_key is not None:
        stmt = stmt.where(SqlTaskBoardAsk.project_key == project_key)
    return stmt


def select_offers(
    owner: str, *, source_id: str | None = None
) -> sa.Select[tuple[SqlTaskBoardAcceptanceOffer]]:
    stmt = sa.select(SqlTaskBoardAcceptanceOffer).where(
        SqlTaskBoardAcceptanceOffer.workspace_id == current_workspace_id(),
        SqlTaskBoardAcceptanceOffer.owner_id == owner,
    )
    if source_id is not None:
        stmt = stmt.where(SqlTaskBoardAcceptanceOffer.source_id == source_id)
    return stmt


def select_links(owner: str) -> sa.Select[tuple[SqlTaskBoardAskLink]]:
    return sa.select(SqlTaskBoardAskLink).where(
        SqlTaskBoardAskLink.workspace_id == current_workspace_id(),
        SqlTaskBoardAskLink.owner_id == owner,
    )
