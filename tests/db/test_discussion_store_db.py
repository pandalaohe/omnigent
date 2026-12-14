"""Database tests for SqlAlchemyDiscussionStore across SQLite/PG/MySQL/CRDB."""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest

from omnigent.db.db_models import workspace_scope
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.discussions import (
    ArtifactState,
    DiscussionSettings,
    DiscussionStatus,
    FocusState,
    HeldProducerKind,
    HeldReplayState,
    SqlAlchemyDiscussionStore,
    Stance,
    WakeState,
    WakeTurnPhase,
)
from omnigent.stores.artifact_store.local import LocalArtifactStore


def _uid() -> str:
    return uuid.uuid4().hex


def _make_store(db_uri: str, tmp_path: Path) -> SqlAlchemyDiscussionStore:
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    return SqlAlchemyDiscussionStore(db_uri, artifact_store=artifacts)


def _create_basic(
    store: SqlAlchemyDiscussionStore,
    *,
    starter_id: str | None = None,
    seat_b_id: str | None = None,
    now_ms: int = 1_000_000,
) -> tuple[str, str, str]:
    did = _uid()
    s_a = starter_id or _uid()
    s_b = seat_b_id or _uid()
    s_c = _uid()
    store.create_discussion(
        discussion_id=did,
        starting_session_id=s_a,
        owner_id="user_a",
        question="Compare approaches",
        settings=DiscussionSettings(),
        seats=[
            {
                "letter": "A",
                "session_id": s_a,
                "role": "moderator",
                "origin": "reused",
                "state": "ready",
                "owes_round": False,
                "focus_required": True,
            },
            {
                "letter": "B",
                "session_id": s_b,
                "role": "member",
                "origin": "reused",
                "state": "ready",
                "owes_round": True,
                "focus_required": True,
            },
            {
                "letter": "C",
                "session_id": s_c,
                "role": "member",
                "origin": "created",
                "state": "ready",
                "owes_round": True,
                "focus_required": True,
            },
        ],
        now_ms=now_ms,
        initial_status=DiscussionStatus.RUNNING,
    )
    return did, s_a, s_b


def test_db_store_workspace_isolation_and_guards(db_uri: str, tmp_path: Path) -> None:
    store = _make_store(db_uri, tmp_path)
    shared_starter = _uid()
    shared_seat = _uid()

    with workspace_scope(1):
        did_1, _, _ = _create_basic(store, starter_id=shared_starter, seat_b_id=shared_seat)
        with pytest.raises(OmnigentError) as dup_starter:
            _create_basic(store, starter_id=shared_starter)
        assert dup_starter.value.code == ErrorCode.CONFLICT
        with pytest.raises(OmnigentError) as dup_seat:
            _create_basic(store, seat_b_id=shared_seat)
        assert dup_seat.value.code == ErrorCode.CONFLICT

    # Same UUIDs in workspace 2 are isolated and succeed cleanly.
    with workspace_scope(2):
        did_2, _, _ = _create_basic(store, starter_id=shared_starter, seat_b_id=shared_seat)
        assert store.get_discussion(did_1) is None
        assert store.get_discussion(did_2) is not None

    with workspace_scope(1):
        assert store.get_discussion(did_2) is None
        assert store.get_active_discussion_by_starter(shared_starter) is not None


def test_db_store_lease_cas_wakes_and_contributions(db_uri: str, tmp_path: Path) -> None:
    store = _make_store(db_uri, tmp_path)
    with workspace_scope(1):
        did, s_a, s_b = _create_basic(store)
        gen1 = store.claim_or_renew_lease(did, owner="worker-1", ttl_s=60, now_ms=10_000)
        assert gen1 == 1
        # Competing owner cannot steal before lease expiry.
        assert store.claim_or_renew_lease(did, owner="worker-2", ttl_s=60, now_ms=20_000) is None
        # Once expired, worker-2 increments generation and displaces worker-1.
        gen2 = store.claim_or_renew_lease(did, owner="worker-2", ttl_s=60, now_ms=80_000)
        assert gen2 == 2
        assert (
            store.apply_coordinator_transition(
                did,
                expected_lease_generation=gen1,
                now_ms=80_001,
                discussion_updates={"round": 99},
            )
            is None
        )

        wake = store.create_wake_intent(
            discussion_id=did,
            starting_session_id=s_a,
            seat_letter="B",
            session_id=s_b,
            round_num=1,
            turn_phase=WakeTurnPhase.MEMBER,
            attempt_no=1,
            input_id=f"{did}:r1:B:a1",
            text_only=False,
            deadline_at=380_000,
            now_ms=80_002,
            expected_lease_generation=gen2,
        )
        assert wake is not None
        assert wake.state == WakeState.INTENT
        # Idempotent by input_id.
        wake_dup = store.create_wake_intent(
            discussion_id=did,
            starting_session_id=s_a,
            seat_letter="B",
            session_id=s_b,
            round_num=1,
            turn_phase=WakeTurnPhase.MEMBER,
            attempt_no=1,
            input_id=f"{did}:r1:B:a1",
            text_only=False,
            deadline_at=380_000,
            now_ms=80_003,
            expected_lease_generation=gen2,
        )
        assert wake_dup is not None and wake_dup.wake_id == wake.wake_id

        live = store.bind_wake_live(
            wake.wake_id,
            runner_id="runner-1",
            response_id="resp-1",
            turn_id="turn-1",
            now_ms=80_010,
        )
        assert live is not None and live.state == WakeState.LIVE
        assert store.get_live_wake_for_session(s_b) is not None

        contrib = store.record_contribution(
            discussion_id=did,
            starting_session_id=s_a,
            seat_letter="B",
            round_num=1,
            wake_id=wake.wake_id,
            turn_token=wake.turn_token,
            stance=Stance.PROPOSE,
            text="Oversize contribution " + ("x" * 9_000),
            cites=("E1",),
            ops=(),
            tool_call_refs=("E1",),
            now_ms=80_020,
        )
        assert contrib.artifact_state == ArtifactState.COMMITTED
        assert len(contrib.text) > 9_000

        # Settled wake cannot accept a second contribution.
        with pytest.raises(OmnigentError) as dup_contrib:
            store.record_contribution(
                discussion_id=did,
                starting_session_id=s_a,
                seat_letter="B",
                round_num=1,
                wake_id=wake.wake_id,
                turn_token=wake.turn_token,
                stance=Stance.PROPOSE,
                text="second",
                cites=(),
                ops=(),
                tool_call_refs=(),
                now_ms=80_030,
            )
        assert dup_contrib.value.code == ErrorCode.CONFLICT


def test_db_store_evidence_pagination_and_late_bound(db_uri: str, tmp_path: Path) -> None:
    store = _make_store(db_uri, tmp_path)
    with workspace_scope(3):
        did, s_a, s_b = _create_basic(store)
        large_bytes = b"L" * 64_000
        ev1 = store.save_evidence(
            discussion_id=did,
            starting_session_id=s_a,
            source_session_id=s_b,
            kind="search",
            title="search hit",
            excerpt="short excerpt",
            full_text_bytes=large_bytes,
            redacted=True,
            source="grep",
            host="build-box",
            by_seat="B",
            round_num=1,
            source_item_id="item_1",
            source_response_id="resp_1",
            now_ms=1000,
        )
        ev2 = store.save_evidence(
            discussion_id=did,
            starting_session_id=s_a,
            source_session_id=s_a,
            kind="check",
            title="check hit",
            excerpt="check excerpt",
            full_text_bytes=b"ok",
            redacted=False,
            source="pytest",
            host="tmb",
            by_seat="A",
            round_num=1,
            source_item_id="item_2",
            source_response_id="resp_2",
            now_ms=1001,
        )
        assert ev1.evidence_id == "E1"
        assert ev2.evidence_id == "E2"
        assert store.read_evidence_full(did, 1) == large_bytes

        p1 = store.list_evidence(did, limit=1)
        assert len(p1.items) == 1 and p1.items[0].ev_num == 1 and p1.has_more
        p2 = store.list_evidence(did, limit=1, after=p1.next_cursor)
        assert len(p2.items) == 1 and p2.items[0].ev_num == 2 and not p2.has_more

        # Bounded late provenance caps at 50 rows.
        for idx in range(55):
            store.record_late_submission(
                discussion_id=did,
                starting_session_id=s_a,
                seat_letter="B",
                wake_id=None,
                tool_name="sys_discussion_contribute",
                reason="stale_turn",
                payload={"idx": idx},
                now_ms=2000 + idx,
            )
        all_late = store.list_late_submissions(did, limit=100)
        assert len(all_late.items) == 50
        assert all_late.items[0].payload["idx"] == 5


def test_db_store_release_obligations_held_inputs_and_delete_fence(
    db_uri: str, tmp_path: Path
) -> None:
    store = _make_store(db_uri, tmp_path)
    with workspace_scope(5):
        did, _s_a, s_b = _create_basic(store, now_ms=1_000)
        ob = store.get_release_obligation(s_b)
        assert ob is not None and ob.focus_state == FocusState.ACTIVE

        r1, created1 = store.enqueue_held_input(
            session_id=s_b,
            discussion_id=did,
            input_id="in-1",
            producer_kind=HeldProducerKind.COMPOSER,
            acting_user_id="user_a",
            event_type="message",
            payload_bytes=b"hello",
            producer_context={"source": "web"},
            cancel_generation=0,
            now_ms=1001,
        )
        r2, created2 = store.enqueue_held_input(
            session_id=s_b,
            discussion_id=did,
            input_id="in-2",
            producer_kind=HeldProducerKind.PEER,
            acting_user_id="user_a",
            event_type="message",
            payload_bytes=b"Z" * 5000,
            producer_context={"trusted_peer": True},
            cancel_generation=0,
            now_ms=1002,
        )
        assert created1 and created2 and r1.seq == 1 and r2.seq == 2
        assert r2.artifact_state == ArtifactState.COMMITTED
        assert store.read_held_payload(r2) == b"Z" * 5000

        # Idempotent enqueue by input_id.
        r1_dup, created_dup = store.enqueue_held_input(
            session_id=s_b,
            discussion_id=did,
            input_id="in-1",
            producer_kind=HeldProducerKind.COMPOSER,
            acting_user_id="user_a",
            event_type="message",
            payload_bytes=b"hello",
            producer_context={},
            cancel_generation=0,
            now_ms=1003,
        )
        assert not created_dup and r1_dup.seq == 1

        # Cross-workspace sweep sees the active obligation and returns workspace_id.
        swept = store.sweep_release_obligations_all_workspaces(
            focus_states=(FocusState.ACTIVE,), limit=200
        )
        assert (5, s_b) in swept.items

        # Strict head-of-line blocking: claim seq 1, cannot claim seq 2 until seq 1 settles.
        draining = store.transition_obligation_draining(s_b, discussion_id=did, now_ms=2000)
        assert draining is not None and draining.focus_state == FocusState.DRAINING
        attempt1 = _uid()
        claimed1 = store.claim_next_held_input(
            s_b,
            attempt_id=attempt1,
            expected_fence_generation=draining.fence_generation,
            now_ms=2001,
        )
        assert claimed1 is not None and claimed1.seq == 1
        assert (
            store.claim_next_held_input(
                s_b,
                attempt_id=_uid(),
                expected_fence_generation=draining.fence_generation,
                now_ms=2002,
            )
            is None
        )
        # Cannot open while rows remain incomplete.
        assert not store.atomic_open_obligation_if_empty(
            s_b, expected_fence_generation=draining.fence_generation, now_ms=2003
        )

        # Starter delete fence removes discussion rows, but NEVER drops held inputs while draining!
        store.fence_and_purge_discussion(did, batch_limit=2, now_ms=2100)
        assert store.get_discussion(did) is None
        assert store.list_held_inputs(s_b).items

        # Now settle both held inputs in order and open focus atomically.
        assert store.settle_held_input(
            s_b,
            seq=1,
            attempt_id=attempt1,
            new_state=HeldReplayState.DELIVERED,
            advance_cursor=True,
            now_ms=2200,
        )
        attempt2 = _uid()
        claimed2 = store.claim_next_held_input(
            s_b,
            attempt_id=attempt2,
            expected_fence_generation=draining.fence_generation,
            now_ms=2201,
        )
        assert claimed2 is not None and claimed2.seq == 2
        assert store.settle_held_input(
            s_b,
            seq=2,
            attempt_id=attempt2,
            new_state=HeldReplayState.DELIVERED,
            advance_cursor=True,
            now_ms=2202,
        )
        assert store.atomic_open_obligation_if_empty(
            s_b, expected_fence_generation=draining.fence_generation, now_ms=2203
        )
        assert not store.has_unresolved_focus(s_b)
        assert store.purge_settled_held_inputs(settled_before_ms=2202, batch_limit=10) == 2
        assert store.list_held_inputs(s_b).items == ()
