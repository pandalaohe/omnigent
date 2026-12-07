"""Store tests for AttentionHub and ReminderStore across SQLite, PG, MySQL, and CockroachDB."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest

from omnigent.db.db_models import SqlTaskBoardAttentionEvent, current_workspace_id
from omnigent.db.utils import get_or_create_engine, make_named_managed_session_maker
from omnigent.server.attention.hub import (
    MAX_DELIVERY_ATTEMPTS,
    RETRY_BACKOFF_SECONDS,
    AttentionHub,
    in_quiet_hours,
    next_quiet_end,
    window_slot,
)
from omnigent.server.attention.reminders import (
    MAX_ACTIVE_REMINDERS_PER_OWNER,
    ReminderStore,
    validate_when,
)
from omnigent.server.task_board.models import ReportError
from omnigent.server.task_board.settings import PersonalAttentionSettings, QuietHours


def _utc(hour: int, minute: int, second: int = 0, day: int = 10) -> float:
    return datetime(2026, 6, day, hour, minute, second, tzinfo=UTC).timestamp()


def test_window_slot_alignment() -> None:
    assert window_slot(_utc(9, 0), 30) == _utc(9, 0)
    assert window_slot(_utc(9, 5), 30) == _utc(9, 30)
    assert window_slot(_utc(9, 20), 30) == _utc(9, 30)
    assert window_slot(_utc(9, 25), 30) == _utc(9, 30)
    assert window_slot(_utc(9, 30), 30) == _utc(9, 30)
    assert window_slot(_utc(9, 50), 30) == _utc(10, 0)


def test_quiet_hours_overnight_and_same_day() -> None:
    overnight = PersonalAttentionSettings(
        timezone="UTC",
        quiet_hours=QuietHours(enabled=True, start="22:00", end="08:00"),
    )
    assert in_quiet_hours(_utc(22, 0), overnight) is True
    assert in_quiet_hours(_utc(23, 30), overnight) is True
    assert in_quiet_hours(_utc(3, 0, day=11), overnight) is True
    assert in_quiet_hours(_utc(8, 0, day=11), overnight) is False
    assert next_quiet_end(_utc(23, 30), overnight) == _utc(8, 0, day=11)
    assert next_quiet_end(_utc(3, 0, day=11), overnight) == _utc(8, 0, day=11)

    midday = PersonalAttentionSettings(
        timezone="UTC",
        quiet_hours=QuietHours(enabled=True, start="12:00", end="13:30"),
    )
    assert in_quiet_hours(_utc(12, 15), midday) is True
    assert in_quiet_hours(_utc(13, 30), midday) is False
    assert next_quiet_end(_utc(12, 15), midday) == _utc(13, 30)


def test_enqueue_dedupe_and_star_list_in_place_replace(db_uri: str) -> None:
    hub = AttentionHub(db_uri)
    now = _utc(9, 5)
    d1 = hub.enqueue(
        "alice",
        "session:s1",
        "reminder",
        "Check logs",
        due_at=now,
        dedupe_key="reminder:r1:1",
        now=now,
    )
    d2 = hub.enqueue(
        "alice",
        "session:s1",
        "reminder",
        "Check logs duplicate",
        due_at=now + 60,
        dedupe_key="reminder:r1:1",
        now=now + 60,
    )
    assert d1.id == d2.id
    assert d2.text == "Check logs"

    sl1 = hub.enqueue(
        "alice",
        "session:s1",
        "star_list",
        "Starred A",
        due_at=now,
        mode="ride_along",
        dedupe_key="star_list:s1",
        now=now,
    )
    sl2 = hub.enqueue(
        "alice",
        "session:s1",
        "star_list",
        "Starred A, B",
        due_at=now + 30,
        mode="ride_along",
        dedupe_key="star_list:s1",
        now=now + 30,
    )
    assert sl2.id == sl1.id
    assert sl2.text == "Starred A, B"

    claimed = hub.claim_ride_along("s1", "replica-1", now=now + 40)
    assert len(claimed) == 1
    assert claimed[0].lease_token is not None
    assert hub.finalize([claimed[0].id], claimed[0].lease_token, True, now=now + 41) == 1

    # After delivery, a newer star_list replaces cleanly with the same dedupe_key.
    sl3 = hub.enqueue(
        "alice",
        "session:s1",
        "star_list",
        "Starred C",
        due_at=now + 120,
        mode="ride_along",
        dedupe_key="star_list:s1",
        now=now + 120,
    )
    assert sl3.id != sl1.id
    assert sl3.state == "pending"
    assert sl3.text == "Starred C"


def test_batch_caps_count_distinct_batches_and_ignore_wall_clock_jitter(db_uri: str) -> None:
    hub = AttentionHub(db_uri)
    settings = PersonalAttentionSettings(
        timezone="UTC", window_minutes=30, wake_cap_hour=2, wake_cap_day=20
    )

    # Batch 1 at slot 09:00 delivered at 09:00:05 (wall-clock jitter).
    b1 = hub.enqueue("alice", "session:s1", "reminder", "m0", due_at=_utc(9, 0), now=_utc(8, 55))
    tok1, claimed1 = hub.claim_group(0, [b1.id], lease_owner="r1", now=_utc(9, 0, 5))
    assert len(claimed1) == 1
    assert hub.finalize([b1.id], tok1, True, batch_id="batch-0900", now=_utc(9, 0, 5)) == 1

    # Batch 2 at slot 09:30 with 3 merged deliveries sharing one batch_id -> counts as 1.
    items = [
        hub.enqueue("alice", "session:s1", "reminder", f"m{i}", due_at=_utc(9, m), now=_utc(9, m))
        for i, m in enumerate((5, 20, 25), start=1)
    ]
    assert all(item.window_at == _utc(9, 30) for item in items)
    tok2, claimed2 = hub.claim_group(0, [x.id for x in items], lease_owner="r1", now=_utc(9, 30))
    assert len(claimed2) == 3
    assert (
        hub.finalize([x.id for x in items], tok2, True, batch_id="batch-0930", now=_utc(9, 30, 3))
        == 3
    )

    # Slot 09:30 now has 2 batches in (08:30, 09:30] -> full.
    assert hub.caps_ok("alice", "session:s1", _utc(9, 30), settings) is False
    # Slot 10:00 checks (09:00, 10:00]: only 09:30 matches; passes despite 09:00:05 jitter.
    assert hub.caps_ok("alice", "session:s1", _utc(10, 0), settings) is True

    # A decision wake at 09:45 counts against the cap, so 10:00 has 2 -> defers to 10:30.
    dec = hub.enqueue(
        "alice",
        "session:s1",
        "reminder",
        "urgent",
        due_at=_utc(9, 45),
        urgency="decision",
        now=_utc(9, 45),
    )
    tok3, claimed3 = hub.claim_group(0, [dec.id], lease_owner="r1", now=_utc(9, 45))
    assert len(claimed3) == 1
    assert hub.finalize([dec.id], tok3, True, batch_id="batch-0945", now=_utc(9, 45)) == 1

    assert hub.caps_ok("alice", "session:s1", _utc(10, 0), settings) is False
    assert hub.next_eligible_slot(
        "alice", "session:s1", _utc(10, 0), _utc(9, 50), settings
    ) == _utc(10, 30)


def test_daily_cap_defers_to_next_local_day(db_uri: str) -> None:
    hub = AttentionHub(db_uri)
    settings = PersonalAttentionSettings(
        timezone="Asia/Shanghai", window_minutes=30, wake_cap_hour=10, wake_cap_day=2
    )
    for idx, hour in enumerate((1, 2)):
        d = hub.enqueue("alice", "session:s1", "reminder", f"d{idx}", due_at=_utc(hour, 0))
        tok, _ = hub.claim_group(0, [d.id], lease_owner="r1", now=_utc(hour, 0))
        hub.finalize([d.id], tok, True, batch_id=f"day-{idx}", now=_utc(hour, 0))

    assert hub.caps_ok("alice", "session:s1", _utc(3, 0), settings) is False
    next_slot = hub.next_eligible_slot("alice", "session:s1", _utc(3, 0), _utc(3, 0), settings)
    # 2026-06-11 00:00 Asia/Shanghai == 2026-06-10 16:00 UTC.
    assert next_slot == _utc(16, 0, day=10)


def test_lease_cas_and_retry_backoff_and_expiry(db_uri: str) -> None:
    hub = AttentionHub(db_uri)
    t0 = _utc(10, 0)
    d = hub.enqueue("alice", "session:s1", "reminder", "retry me", due_at=t0, now=t0)

    tok1, claimed1 = hub.claim_group(0, [d.id], lease_owner="r1", lease_seconds=60, now=t0)
    assert len(claimed1) == 1
    # Replica 2 cannot claim while lease is live.
    _, claimed2 = hub.claim_group(0, [d.id], lease_owner="r2", lease_seconds=60, now=t0 + 30)
    assert claimed2 == []

    # After lease expiry, replica 2 reclaims; replica 1's stale token cannot overwrite.
    tok2, claimed2 = hub.claim_group(0, [d.id], lease_owner="r2", lease_seconds=60, now=t0 + 61)
    assert len(claimed2) == 1
    assert hub.finalize([d.id], tok1, True, now=t0 + 62) == 0
    assert hub.release([d.id], tok1, now=t0 + 62) == 0

    # 4 failures apply 1, 5, 15, 60 min backoff; 5th transitions to failed.
    now = t0 + 65
    token = tok2
    for attempt_idx, expected_backoff in enumerate(RETRY_BACKOFF_SECONDS, start=1):
        assert hub.finalize([d.id], token, False, now=now) == 1
        row = hub.get_delivery("alice", d.id)
        assert row is not None
        assert row.state == "pending"
        assert row.attempts == attempt_idx
        assert row.next_attempt_at == now + expected_backoff
        now = row.next_attempt_at
        token, claimed = hub.claim_group(0, [d.id], lease_owner="r2", now=now)
        assert len(claimed) == 1

    assert hub.finalize([d.id], token, False, now=now) == 1
    failed = hub.get_delivery("alice", d.id)
    assert failed is not None
    assert failed.state == "failed"
    assert failed.attempts == MAX_DELIVERY_ATTEMPTS

    # Expiry: overdue non-decision wake and ride-along expire at 24h;
    # decision wake and future-scheduled wakes do not.
    base = _utc(12, 0)
    w_norm = hub.enqueue("alice", "session:s1", "reminder", "norm", due_at=base, now=base)
    w_future = hub.enqueue(
        "alice", "session:s1", "reminder", "future", due_at=base + 48 * 3600, now=base
    )
    w_dec = hub.enqueue(
        "alice", "session:s1", "reminder", "dec", due_at=base, urgency="decision", now=base
    )
    ra = hub.enqueue(
        "alice", "session:s1", "star_list", "ra", due_at=base, mode="ride_along", now=base
    )
    assert hub.expire_stale(base + 24 * 3600) == 2
    assert hub.get_delivery("alice", w_norm.id).state == "expired"  # type: ignore[union-attr]
    assert hub.get_delivery("alice", ra.id).state == "expired"  # type: ignore[union-attr]
    assert hub.get_delivery("alice", w_future.id).state == "pending"  # type: ignore[union-attr]
    assert hub.get_delivery("alice", w_dec.id).state == "pending"  # type: ignore[union-attr]


def test_reminders_five_when_forms_cap_and_cas_advance(db_uri: str) -> None:
    hub = AttentionHub(db_uri)
    store = ReminderStore(db_uri, hub=hub)
    now = _utc(9, 0)

    # 1. One-time {at}
    r_at = store.create(
        "alice", "user:alice", target="user", text="once", when={"at": now + 300}, now=now
    )
    assert r_at.next_due_at == now + 300
    assert r_at.condition_kind is None

    # 2. Interval {every_minutes >= 30}
    with pytest.raises(ReportError):
        validate_when({"every_minutes": 29}, now=now)
    r_int = store.create(
        "alice", "user:alice", target="user", text="every 30m", when={"every_minutes": 30}, now=now
    )
    assert r_int.next_due_at == now + 1800

    # 3. Calendar {rrule, timezone}
    r_cal = store.create(
        "alice",
        "user:alice",
        target="user",
        text="daily 10am",
        when={"rrule": "FREQ=DAILY;BYHOUR=10;BYMINUTE=0", "timezone": "UTC"},
        now=now,
    )
    assert r_cal.next_due_at == _utc(10, 0)

    # 4. Condition {condition}
    r_cond = store.create(
        "alice",
        "user:alice",
        target="user",
        text="on close",
        when={"condition": {"kind": "item_closed", "ref": "native/n-1"}},
        now=now,
    )
    assert r_cond.condition_kind == "item_closed"
    assert r_cond.condition_ref == "native/n-1"
    assert r_cond.next_due_at is None

    # 5. Condition + interval {condition, every_minutes}
    idle_sid = "11111111111111111111111111111111"
    r_ci = store.create(
        "alice",
        "user:alice",
        target="user",
        text="idle check",
        when={
            "condition": {"kind": "session_idle", "session": idle_sid, "minutes": 15},
            "every_minutes": 30,
        },
        now=now,
    )
    assert r_ci.condition_kind == "session_idle"
    assert r_ci.condition_ref == f"session:{idle_sid}"
    assert r_ci.next_due_at == now + 1800

    # Plain due-reminder listing skips condition-bearing reminders (evaluated by slice C2).
    due_ids = {r.id for r in store.list_due_reminders(now + 2000)}
    assert {r_at.id, r_int.id} <= due_ids
    assert r_ci.id not in due_ids

    # CAS advance produces exactly one delivery per occurrence.
    d_first = store.advance_and_enqueue(r_at, now=now + 300)
    d_second = store.advance_and_enqueue(r_at, now=now + 300)
    assert d_first is not None
    assert d_second is None
    updated_at = store.get("alice", r_at.id)
    assert updated_at is not None and updated_at.active is False

    # Cancel deactivates reminder and cancels pending deliveries linked to it.
    d_int = store.advance_and_enqueue(r_int, now=now + 1800)
    assert d_int is not None
    store.cancel("alice", r_int.id, now=now + 1810)
    assert hub.get_delivery("alice", d_int.id).state == "cancelled"  # type: ignore[union-attr]

    # Active reminder cap (200 per owner).
    for idx in range(MAX_ACTIVE_REMINDERS_PER_OWNER):
        store.create(
            "cap-owner",
            "user:cap",
            target="user",
            text=f"r-{idx}",
            when={"at": now + 600},
            now=now,
        )
    with pytest.raises(ReportError) as exc_info:
        store.create(
            "cap-owner",
            "user:cap",
            target="user",
            text="overflow",
            when={"at": now + 600},
            now=now,
        )
    assert exc_info.value.status == 409


def test_housekeeping_prunes_old_deliveries_reminders_and_attention_events(db_uri: str) -> None:
    hub = AttentionHub(db_uri)
    reminders = ReminderStore(db_uri, hub=hub)
    now = _utc(12, 0)
    old_31d = now - 31 * 86400
    old_370d = now - 370 * 86400

    # Old terminal delivery + fresh terminal delivery.
    d_old = hub.enqueue("alice", "user", "reminder", "old", due_at=old_31d, now=old_31d)
    tok, _ = hub.claim_group(0, [d_old.id], lease_owner="r1", now=old_31d)
    hub.finalize([d_old.id], tok, True, now=old_31d)

    d_new = hub.enqueue("alice", "user", "reminder", "new", due_at=now, now=now)
    tok2, _ = hub.claim_group(0, [d_new.id], lease_owner="r1", now=now)
    hub.finalize([d_new.id], tok2, True, now=now)

    # Old inactive reminder + fresh inactive reminder.
    r_old = reminders.create(
        "alice", "user:alice", target="user", text="old", when={"at": old_31d}, now=old_31d
    )
    reminders.cancel("alice", r_old.id, now=old_31d)
    r_new = reminders.create(
        "alice", "user:alice", target="user", text="new", when={"at": now}, now=now
    )
    reminders.cancel("alice", r_new.id, now=now)

    # Attention events: 1 older than 365 days + 505 recent -> keep 500 newest.
    engine = get_or_create_engine(db_uri)
    maker = make_named_managed_session_maker(engine, query_name_prefix="test_attention_events")
    with maker("seed_attention_events") as session:
        session.add(
            SqlTaskBoardAttentionEvent(
                workspace_id=current_workspace_id(),
                owner_id="alice",
                ref="native/n-1",
                event_id="ev-ancient",
                time=old_370d,
                actor="user:alice",
                kind="star",
                payload={"star": 1},
            )
        )
        for idx in range(505):
            session.add(
                SqlTaskBoardAttentionEvent(
                    workspace_id=current_workspace_id(),
                    owner_id="alice",
                    ref="native/n-1",
                    event_id=f"ev-{idx:04d}-{uuid.uuid4().hex[:6]}",
                    time=now - 1000 + idx,
                    actor="user:alice",
                    kind="pin",
                    payload={"idx": idx},
                )
            )

    counts = hub.prune_housekeeping(now)
    assert counts["deliveries_pruned"] == 1
    assert counts["reminders_pruned"] == 1
    assert counts["events_pruned"] == 6  # 1 ancient + 5 over the 500/ref cap

    assert hub.get_delivery("alice", d_old.id) is None
    assert hub.get_delivery("alice", d_new.id) is not None
    assert reminders.get("alice", r_old.id) is None
    assert reminders.get("alice", r_new.id) is not None


def test_one_shot_cancel_cancels_already_enqueued_pending_delivery(db_uri: str) -> None:
    hub = AttentionHub(db_uri)
    reminders = ReminderStore(db_uri, hub=hub)
    t_due = _utc(10, 5)
    rem = reminders.create(
        "alice",
        "user:alice",
        target="user",
        text="one-shot reminder",
        when={"at": t_due},
        now=_utc(9, 0),
    )
    created = reminders.advance_and_enqueue(rem, now=t_due, window_minutes=30)
    assert created is not None
    # One-shot is already inactive after advancing, while its delivery is still pending.
    after_fire = reminders.get("alice", rem.id)
    assert after_fire is not None and after_fire.active is False
    pending = hub.get_delivery("alice", created.id)
    assert pending is not None and pending.state == "pending"

    reminders.cancel("alice", rem.id, now=t_due + 10)
    cancelled = hub.get_delivery("alice", created.id)
    assert cancelled is not None and cancelled.state == "cancelled"


def test_concurrent_reminder_create_respects_200_active_cap(db_uri: str) -> None:
    from concurrent.futures import ThreadPoolExecutor

    from omnigent.server.attention.reminders import MAX_ACTIVE_REMINDERS_PER_OWNER

    hub = AttentionHub(db_uri)
    reminders = ReminderStore(db_uri, hub=hub)
    now = _utc(10, 0)
    for idx in range(MAX_ACTIVE_REMINDERS_PER_OWNER - 1):
        reminders.create(
            "caprace",
            "user:caprace",
            target="user",
            text=f"existing-{idx}",
            when={"at": now + 3600 + idx},
            now=now,
        )

    def _try_create(idx: int) -> str:
        try:
            reminders.create(
                "caprace",
                "user:caprace",
                target="user",
                text=f"race-{idx}",
                when={"at": now + 7200 + idx},
                now=now,
            )
            return "ok"
        except ReportError as exc:
            assert exc.status == 409
            return "limit"

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(_try_create, range(4)))

    assert results.count("ok") == 1
    assert results.count("limit") == 3
    assert len(reminders.list("caprace")) == MAX_ACTIVE_REMINDERS_PER_OWNER


def test_expired_pending_and_reclaimable_leases_cannot_be_claimed(db_uri: str) -> None:
    hub = AttentionHub(db_uri)
    t0 = _utc(8, 0)
    t_stale = t0 + 25 * 3600

    d_pending = hub.enqueue("alice", "user", "reminder", "stale pending", due_at=t0, now=t0)
    d_leased = hub.enqueue("alice", "user", "reminder", "stale leased", due_at=t0, now=t0)
    d_decision = hub.enqueue(
        "alice", "user", "star", "stale decision", due_at=t0, urgency="decision", now=t0
    )
    # Lease d_leased with an expiry before t_stale.
    hub.claim_group(0, [d_leased.id], lease_owner="r1", lease_seconds=60, now=t0 + 1800)

    # Normal rows past 24h are excluded from candidates and claims; decision stays claimable.
    due_ids = {d.id for d in hub.list_due_wake_candidates(t_stale)}
    assert d_pending.id not in due_ids
    assert d_leased.id not in due_ids
    assert d_decision.id in due_ids

    _, claimed = hub.claim_group(
        0, [d_pending.id, d_leased.id, d_decision.id], lease_owner="r2", now=t_stale
    )
    assert [d.id for d in claimed] == [d_decision.id]

    expired = hub.expire_stale(t_stale)
    assert expired == 2
    d1 = hub.get_delivery("alice", d_pending.id)
    d2 = hub.get_delivery("alice", d_leased.id)
    assert d1 is not None and d1.state == "expired"
    assert d2 is not None and d2.state == "expired" and d2.lease_token is None


def test_split_user_inbox_batches_preserves_all_20_reminders_under_12kb(db_uri: str) -> None:
    from omnigent.server.attention.hub import MAX_USER_INBOX_BODY_BYTES, split_user_inbox_batches

    hub = AttentionHub(db_uri)
    now = _utc(10, 0)
    deliveries = [
        hub.enqueue(
            "alice",
            "user",
            "reminder",
            f"item-{idx:02d}-" + ("x" * 900),
            due_at=now + idx,
            now=now,
        )
        for idx in range(20)
    ]
    chunks = split_user_inbox_batches(deliveries)
    assert len(chunks) >= 2
    seen_ids: set[str] = set()
    combined_bodies = []
    for chunk_items, _title, body in chunks:
        assert len(body.encode("utf-8")) <= MAX_USER_INBOX_BODY_BYTES
        seen_ids.update(item.id for item in chunk_items)
        combined_bodies.append(body)
    assert seen_ids == {d.id for d in deliveries}
    joined = "\n".join(combined_bodies)
    for idx in range(20):
        assert f"item-{idx:02d}-" in joined


def test_paged_due_scans_advance_past_unowned_backlog(db_uri: str) -> None:
    hub = AttentionHub(db_uri)
    reminders = ReminderStore(db_uri, hub=hub)
    now = _utc(10, 0)
    for idx in range(5):
        reminders.create(
            "alice",
            "user:alice",
            target="user",
            text=f"r-{idx}",
            when={"at": now - 100 + idx},
            now=now - 200,
        )
        hub.enqueue("alice", "user", "reminder", f"d-{idx}", due_at=now - 100 + idx, now=now - 200)

    r_page1 = reminders.list_due_reminders(now, limit=2)
    assert len(r_page1) == 2
    assert r_page1[-1].next_due_at is not None
    r_page2 = reminders.list_due_reminders(
        now, limit=2, after=(r_page1[-1].next_due_at, r_page1[-1].id)
    )
    assert len(r_page2) == 2
    assert r_page2[-1].next_due_at is not None
    r_page3 = reminders.list_due_reminders(
        now, limit=2, after=(r_page2[-1].next_due_at, r_page2[-1].id)
    )
    assert len(r_page3) == 1
    assert len({r.id for r in r_page1 + r_page2 + r_page3}) == 5

    d_page1 = hub.list_due_wake_candidates(now, limit=2)
    assert len(d_page1) == 2
    d_page2 = hub.list_due_wake_candidates(
        now, limit=2, after=(d_page1[-1].window_at, d_page1[-1].created_at, d_page1[-1].id)
    )
    assert len(d_page2) == 2
    d_page3 = hub.list_due_wake_candidates(
        now, limit=2, after=(d_page2[-1].window_at, d_page2[-1].created_at, d_page2[-1].id)
    )
    assert len(d_page3) == 1
    assert len({d.id for d in d_page1 + d_page2 + d_page3}) == 5


def test_prepare_dispatch_and_user_inbox_chunk_exclude_cancelled_rows(db_uri: str) -> None:
    from omnigent.stores.inbox_item_store.sqlalchemy_store import SqlAlchemyInboxItemStore

    hub = AttentionHub(db_uri)
    reminders = ReminderStore(db_uri, hub=hub)
    inbox = SqlAlchemyInboxItemStore(db_uri)
    now = _utc(10, 0)

    # 1. prepare_dispatch returns only still-leased rows (never a cancelled row).
    r_keep = reminders.create(
        "alice", "user:alice", target="session:s1", text="keep-wake", when={"at": now}, now=now
    )
    r_drop = reminders.create(
        "alice", "user:alice", target="session:s1", text="drop-wake", when={"at": now}, now=now
    )
    d_keep = hub.enqueue(
        "alice", "session:s1", "reminder", "keep-wake", reminder_id=r_keep.id, due_at=now, now=now
    )
    d_drop = hub.enqueue(
        "alice", "session:s1", "reminder", "drop-wake", reminder_id=r_drop.id, due_at=now, now=now
    )
    token, claimed = hub.claim_group(0, [d_keep.id, d_drop.id], lease_owner="r1", now=now + 1800)
    assert len(claimed) == 2
    reminders.cancel("alice", r_drop.id, now=now + 1801)
    prepared = hub.prepare_dispatch(
        [d_keep.id, d_drop.id], token, uuid.uuid4().hex, lease_seconds=120, now=now + 1802
    )
    assert [d.id for d in prepared] == [d_keep.id]

    # 2. finalize_user_inbox_chunk rebuilds body from only still-owned rows.
    r_u_keep = reminders.create(
        "alice", "user:alice", target="user", text="keep-inbox", when={"at": now}, now=now
    )
    r_u_drop = reminders.create(
        "alice", "user:alice", target="user", text="drop-inbox", when={"at": now}, now=now
    )
    u_keep = hub.enqueue(
        "alice", "user", "reminder", "keep-inbox", reminder_id=r_u_keep.id, due_at=now, now=now
    )
    u_drop = hub.enqueue(
        "alice", "user", "reminder", "drop-inbox", reminder_id=r_u_drop.id, due_at=now, now=now
    )
    u_tok, u_claimed = hub.claim_group(0, [u_keep.id, u_drop.id], lease_owner="r1", now=now + 1800)
    assert len(u_claimed) == 2
    reminders.cancel("alice", r_u_drop.id, now=now + 1801)
    changed = hub.finalize_user_inbox_chunk(
        [u_keep.id, u_drop.id],
        u_tok,
        batch_id=uuid.uuid4().hex,
        inbox_item_store=inbox,
        owner_id="alice",
        now=now + 1802,
    )
    assert changed == 1
    items, _ = inbox.list_for_user("alice", limit=10)
    assert len(items) == 1
    assert "keep-inbox" in items[0].body_md
    assert "drop-inbox" not in items[0].body_md


def test_concurrent_create_reactivate_and_dead_target_deactivation_no_deadlock(
    db_uri: str,
) -> None:
    from concurrent.futures import ThreadPoolExecutor

    from omnigent.stores.inbox_item_store.sqlalchemy_store import SqlAlchemyInboxItemStore

    hub = AttentionHub(db_uri)
    reminders = ReminderStore(db_uri, hub=hub)
    inbox = SqlAlchemyInboxItemStore(db_uri)
    now = _utc(10, 0)

    dead_rems = [
        reminders.create(
            "lockorder",
            "user:lockorder",
            target=f"session:dead-{idx}",
            text=f"dead-{idx}",
            when={"at": now + 3600 + idx},
            now=now,
        )
        for idx in range(4)
    ]
    inactive_rem = reminders.create(
        "lockorder",
        "user:lockorder",
        target="user",
        text="to-reactivate",
        when={"at": now + 7200},
        now=now,
    )
    reminders.cancel("lockorder", inactive_rem.id, now=now + 1)

    def _run_op(idx: int) -> None:
        if idx < 4:
            rem = dead_rems[idx]
            reminders.deactivate_dead_target(
                rem.workspace_id,
                rem.id,
                rem.target,
                now=now + 10,
                inbox_item_store=inbox,
                inbox_owner_id="lockorder",
                inbox_title="Dead target",
                inbox_body_md=f"Closed {rem.id}",
                inbox_dedupe_key=f"dead-lock:{rem.id}",
            )
        elif idx == 4:
            reminders.update("lockorder", inactive_rem.id, active=True, now=now + 10)
        else:
            reminders.create(
                "lockorder",
                "user:lockorder",
                target="user",
                text=f"new-{idx}",
                when={"at": now + 9000 + idx},
                now=now + 10,
            )

    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(_run_op, range(8)))

    for rem in dead_rems:
        assert inbox.get_by_dedupe_key("lockorder", f"dead-lock:{rem.id}") is not None
    reactivated = reminders.get("lockorder", inactive_rem.id)
    assert reactivated is not None and reactivated.active is True
