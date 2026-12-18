"""Database tests for SqlAlchemyDiscussionStore across SQLite/PG/MySQL/CRDB."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa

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
    status: DiscussionStatus = DiscussionStatus.RUNNING,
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
        initial_status=status,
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
        seat_sids = [s.session_id for s in store.list_seats(did) if s.session_id]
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

        # Starter delete fence sets delete_fenced_at, waiting until obligations reach OPEN.
        assert store.fence_and_purge_discussion(did, batch_limit=2, now_ms=2100) is False
        fenced_disc = store.get_discussion(did)
        assert fenced_disc is not None and fenced_disc.delete_fenced_at == 2100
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
        for sid in seat_sids:
            if sid != s_b:
                ob_other = store.transition_obligation_draining(
                    sid, discussion_id=did, now_ms=2203
                )
                assert ob_other is not None
                assert store.atomic_open_obligation_if_empty(
                    sid, expected_fence_generation=ob_other.fence_generation, now_ms=2203
                )
        assert store.fence_and_purge_discussion(did, batch_limit=2, now_ms=2204) is True
        assert store.get_discussion(did) is None
        assert store.purge_settled_held_inputs(settled_before_ms=2202, batch_limit=10) == 2
        assert store.list_held_inputs(s_b).items == ()


def test_evidence_number_never_reused_after_writing_reclaim(db_uri: str, tmp_path: Path) -> None:
    """Standards #4 / R2-6: crashed WRITING evidence tombstones E<n>, never reusing E1."""
    from omnigent.db.discussion_models import SqlDiscussionEvidence
    from omnigent.db.utils import get_or_create_engine

    store = _make_store(db_uri, tmp_path)
    did, s_a, _s_b = _create_basic(store)

    engine = get_or_create_engine(db_uri)
    blob1 = f"writing_{_uid()}"
    assert store._artifact_store is not None
    store._artifact_store.put(blob1, b"partial-writing")
    with engine.begin() as conn:
        conn.execute(
            SqlDiscussionEvidence.__table__.insert().values(
                workspace_id=0,
                discussion_id=did,
                ev_num=1,
                starting_session_id=s_a,
                source_session_id=s_a,
                kind="read",
                title=b"stale",
                excerpt=b"sum",
                full_artifact_key=blob1,
                artifact_state=int(ArtifactState.WRITING),
                full_byte_len=15,
                redacted=False,
                source=b"src",
                host=b"tmb",
                by_seat="A",
                round=1,
                source_item_id="item_w1",
                source_response_id="resp_w1",
                created_at=100,
            )
        )
    assert store.list_evidence(did).items == ()
    assert store.reclaim_stale_writing_artifacts(older_than_ms=200, batch_limit=10) == 1
    assert not store._artifact_store.exists(blob1)
    assert store.list_evidence(did).items == ()

    ev2 = store.save_evidence(
        discussion_id=did,
        starting_session_id=s_a,
        source_session_id=s_a,
        kind="read",
        title="Second committed evidence",
        excerpt="clean excerpt",
        full_text_bytes=b"committed full body",
        redacted=False,
        source="/opt/work/omnigent/fork/wt/src.py:1-5",
        host="fn",
        by_seat="A",
        round_num=1,
        source_item_id="item_2",
        source_response_id="resp_2",
        now_ms=300,
    )
    assert ev2.ev_num == 2 and ev2.evidence_id == "E2"
    assert store.read_evidence_full_for_record(ev2) == b"committed full body"


def test_keyset_purge_settled_held_inputs_multi_session_cursor(
    db_uri: str, tmp_path: Path
) -> None:
    """Standards #5: purge_settled_held_inputs paginates cleanly with BINARY(16) keyset_after."""
    store = _make_store(db_uri, tmp_path)
    sids = [_uid(), _uid(), _uid()]
    did = _uid()
    seats = [
        {
            "letter": "A",
            "session_id": sids[0],
            "role": "moderator",
            "origin": "reused",
            "state": "ready",
        },
        {
            "letter": "B",
            "session_id": sids[1],
            "role": "member",
            "origin": "reused",
            "state": "ready",
        },
        {
            "letter": "C",
            "session_id": sids[2],
            "role": "member",
            "origin": "reused",
            "state": "ready",
        },
    ]
    store.create_discussion(
        discussion_id=did,
        starting_session_id=sids[0],
        owner_id="alice",
        question="Q",
        settings=DiscussionSettings(),
        seats=seats,
        now_ms=100,
    )
    gen = store.claim_or_renew_lease(did, owner="coord", ttl_s=60, now_ms=101)
    assert gen is not None
    store.apply_coordinator_transition(
        did,
        expected_lease_generation=gen,
        now_ms=102,
        discussion_updates={"status": DiscussionStatus.ADJOURNED, "adjourned_at": 102},
        ensure_obligations=True,
        release_active_guards=True,
    )
    for idx, sid in enumerate(sids):
        store.enqueue_held_input(
            session_id=sid,
            input_id=f"in_keyset_{idx}",
            discussion_id=did,
            producer_kind=HeldProducerKind.COMPOSER,
            acting_user_id="alice",
            event_type="message",
            payload_bytes=b'{"text":"hello"}',
            producer_context={},
            cancel_generation=None,
            now_ms=200,
        )
        draining = store.transition_obligation_draining(sid, discussion_id=did, now_ms=201)
        assert draining is not None
        att = _uid()
        claimed = store.claim_next_held_input(
            sid, attempt_id=att, expected_fence_generation=draining.fence_generation, now_ms=202
        )
        assert claimed is not None
        assert store.settle_held_input(
            sid,
            seq=claimed.seq,
            attempt_id=att,
            new_state=HeldReplayState.DELIVERED,
            advance_cursor=True,
            now_ms=203,
        )
        assert store.atomic_open_obligation_if_empty(
            sid, expected_fence_generation=draining.fence_generation, now_ms=204
        )

    assert store.purge_settled_held_inputs(settled_before_ms=203, batch_limit=1) == 3
    for sid in sids:
        assert store.list_held_inputs(sid).items == ()


def test_reclaim_stale_writing_artifacts_all_tables(db_uri: str, tmp_path: Path) -> None:
    """R2-6: reclaim stranded WRITING and DELETING rows across held inputs and contributions."""
    from omnigent.db.discussion_models import SqlDiscussionContribution, SqlDiscussionHeldInput
    from omnigent.db.utils import get_or_create_engine

    store = _make_store(db_uri, tmp_path)
    did, s_a, s_b = _create_basic(store)
    assert store._artifact_store is not None
    k_contrib = f"c_{_uid()}"
    k_held = f"h_{_uid()}"
    store._artifact_store.put(k_contrib, b"contrib-blob")
    store._artifact_store.put(k_held, b"held-blob")

    engine = get_or_create_engine(db_uri)
    with engine.begin() as conn:
        conn.execute(
            SqlDiscussionContribution.__table__.insert().values(
                workspace_id=0,
                id=_uid(),
                discussion_id=did,
                starting_session_id=s_a,
                seat_letter="B",
                round=1,
                wake_id=_uid(),
                turn_token=_uid(),
                stance=int(Stance.PROPOSE),
                text_payload=b"stub",
                text_artifact_key=k_contrib,
                artifact_state=int(ArtifactState.WRITING),
                cites_payload=b"[]",
                ops_payload=b"[]",
                tool_call_refs_payload=b"[]",
                created_at=100,
            )
        )
        conn.execute(
            SqlDiscussionHeldInput.__table__.insert().values(
                workspace_id=0,
                session_id=s_b,
                seq=99,
                input_id="in_stale_del",
                discussion_id=did,
                producer_kind=int(HeldProducerKind.COMPOSER),
                acting_user_id="alice",
                event_type="message",
                inline_payload=None,
                payload_artifact_key=k_held,
                artifact_state=int(ArtifactState.DELETING),
                producer_context=b"{}",
                cancel_generation=None,
                replay_state=int(HeldReplayState.DELIVERED),
                replay_attempt_id=None,
                created_at=100,
                settled_at=100,
            )
        )

    reclaimed = store.reclaim_stale_writing_artifacts(older_than_ms=200, batch_limit=10)
    assert reclaimed == 2
    assert not store._artifact_store.exists(k_contrib)
    assert not store._artifact_store.exists(k_held)


def test_reclaim_crash_restart_preserves_tombstone_and_guards_committed(
    db_uri: str, tmp_path: Path
) -> None:
    """RECLAIMING_WRITING keeps crashed ev_num tombstones without hurting COMMITTED."""
    from omnigent.db.discussion_models import SqlDiscussionEvidence
    from omnigent.db.utils import get_or_create_engine

    store = _make_store(db_uri, tmp_path)
    did, s_a, _s_b = _create_basic(store)
    assert store._artifact_store is not None

    ev1 = store.save_evidence(
        discussion_id=did,
        starting_session_id=s_a,
        source_session_id=s_a,
        kind="snippet",
        title="Crashed write",
        excerpt="stub",
        full_text_bytes=b"stale-writing",
        redacted=False,
        source="doc",
        host="tmb",
        by_seat="A",
        round_num=1,
        source_item_id="i1",
        source_response_id="r1",
        now_ms=100,
    )
    ev2 = store.save_evidence(
        discussion_id=did,
        starting_session_id=s_a,
        source_session_id=s_a,
        kind="snippet",
        title="Committed doc",
        excerpt="full",
        full_text_bytes=b"committed-payload",
        redacted=False,
        source="doc",
        host="tmb",
        by_seat="A",
        round_num=1,
        source_item_id="i2",
        source_response_id="r2",
        now_ms=100,
    )

    ev_del = store.save_evidence(
        discussion_id=did,
        starting_session_id=s_a,
        source_session_id=s_a,
        kind="snippet",
        title="Delete me",
        excerpt="old",
        full_text_bytes=b"deleting-row",
        redacted=False,
        source="s",
        host="h",
        by_seat="A",
        round_num=1,
        source_item_id="i_del",
        source_response_id="r_del",
        now_ms=100,
    )
    k_del = ev_del.full_artifact_key
    engine = get_or_create_engine(db_uri)
    with engine.begin() as conn:
        conn.execute(
            sa.update(SqlDiscussionEvidence)
            .where(
                SqlDiscussionEvidence.discussion_id == did,
                SqlDiscussionEvidence.ev_num == ev1.ev_num,
            )
            .values(artifact_state=int(ArtifactState.RECLAIMING_WRITING))
        )
        conn.execute(
            sa.update(SqlDiscussionEvidence)
            .where(
                SqlDiscussionEvidence.discussion_id == did,
                SqlDiscussionEvidence.ev_num == ev_del.ev_num,
            )
            .values(artifact_state=int(ArtifactState.DELETING))
        )

    assert store.reclaim_stale_writing_artifacts(older_than_ms=200, batch_limit=10) == 2
    assert not store._artifact_store.exists(ev1.full_artifact_key)
    assert not store._artifact_store.exists(k_del)
    # Committed row E2 is completely untouched.
    assert store._artifact_store.exists(ev2.full_artifact_key)
    # E1 tombstone stays in DB so subsequent ev_num allocation never reuses E1; ev_del is removed.
    e1_row = store.get_evidence(did, ev1.ev_num)
    assert e1_row is not None and e1_row.artifact_state == ArtifactState.NONE
    assert e1_row.full_byte_len == 0
    assert store.get_evidence(did, ev_del.ev_num) is None


def test_enqueue_held_input_idempotent_across_open_and_purge_index_seek(
    db_uri: str, tmp_path: Path
) -> None:
    """R2-2 & purge O(limit): duplicate enqueue returns existing after OPEN."""
    store = _make_store(db_uri, tmp_path)
    did, s_a, s_b = _create_basic(store)
    gen = store.claim_or_renew_lease(did, owner="coord", ttl_s=60, now_ms=100)
    assert gen is not None
    store.apply_coordinator_transition(
        did,
        expected_lease_generation=gen,
        now_ms=101,
        discussion_updates={"status": DiscussionStatus.ADJOURNED, "adjourned_at": 101},
        ensure_obligations=True,
        release_active_guards=True,
    )

    h1, created1 = store.enqueue_held_input(
        session_id=s_a,
        input_id="dup-key-1",
        discussion_id=did,
        producer_kind=HeldProducerKind.COMPOSER,
        acting_user_id="alice",
        event_type="message",
        payload_bytes=b'{"text":"hi"}',
        producer_context={},
        cancel_generation=None,
        now_ms=102,
    )
    assert created1 is True
    # Drain, settle, and reopen s_a obligation.
    draining = store.transition_obligation_draining(s_a, discussion_id=did, now_ms=103)
    assert draining is not None
    att = _uid()
    claimed = store.claim_next_held_input(
        s_a, attempt_id=att, expected_fence_generation=draining.fence_generation, now_ms=104
    )
    assert claimed is not None
    assert store.settle_held_input(
        s_a,
        seq=claimed.seq,
        attempt_id=att,
        new_state=HeldReplayState.DELIVERED,
        advance_cursor=True,
        now_ms=105,
    )
    assert store.atomic_open_obligation_if_empty(
        s_a, expected_fence_generation=draining.fence_generation, now_ms=106
    )

    # Retrying the duplicate input_id AFTER OPEN succeeds idempotently instead of CONFLICT.
    dup, created_dup = store.enqueue_held_input(
        session_id=s_a,
        input_id="dup-key-1",
        discussion_id=did,
        producer_kind=HeldProducerKind.COMPOSER,
        acting_user_id="alice",
        event_type="message",
        payload_bytes=b'{"text":"hi"}',
        producer_context={},
        cancel_generation=None,
        now_ms=107,
    )
    assert created_dup is False and dup.seq == h1.seq
    with pytest.raises(OmnigentError) as exc_info:
        store.enqueue_held_input(
            session_id=s_a,
            input_id="fresh-key-2",
            discussion_id=did,
            producer_kind=HeldProducerKind.COMPOSER,
            acting_user_id="alice",
            event_type="message",
            payload_bytes=b'{"text":"new"}',
            producer_context={},
            cancel_generation=None,
            now_ms=108,
        )
    assert exc_info.value.code == ErrorCode.CONFLICT

    # s_b has an older settled row while STILL HOLDING; index seek must skip it and purge s_a.
    _, _ = store.enqueue_held_input(
        session_id=s_b,
        input_id="hold-old",
        discussion_id=did,
        producer_kind=HeldProducerKind.PEER,
        acting_user_id="alice",
        event_type="message",
        payload_bytes=b'{"text":"hold"}',
        producer_context={},
        cancel_generation=None,
        now_ms=50,
    )
    ob_b = store.get_release_obligation(s_b)
    assert ob_b is not None
    att_b = _uid()
    dr_b = store.transition_obligation_draining(s_b, discussion_id=did, now_ms=51)
    assert dr_b is not None
    cl_b = store.claim_next_held_input(
        s_b, attempt_id=att_b, expected_fence_generation=dr_b.fence_generation, now_ms=52
    )
    assert cl_b is not None
    assert store.settle_held_input(
        s_b,
        seq=cl_b.seq,
        attempt_id=att_b,
        new_state=HeldReplayState.DELIVERED,
        advance_cursor=False,
        now_ms=53,
    )
    # s_b obligation stays DRAINING (not OPEN), while s_a is OPEN.
    assert store.purge_settled_held_inputs(settled_before_ms=200, batch_limit=1) == 1
    assert store.list_held_inputs(s_a).items == ()
    assert len(store.list_held_inputs(s_b).items) == 1


def test_db_store_ask_card_cas_and_supersede(db_uri: str, tmp_path: Path) -> None:
    """Ask card CAS attach/dismiss/renew/supersede works across workspaces and backends."""
    store = _make_store(db_uri, tmp_path)
    with workspace_scope(1):
        did, s_a, _ = _create_basic(store)
        gen = store.claim_or_renew_lease(did, owner="coord", ttl_s=60, now_ms=1_000)
        assert gen is not None
        asking = store.apply_coordinator_transition(
            did,
            expected_lease_generation=gen,
            now_ms=2_000,
            discussion_updates={"status": DiscussionStatus.ASKING},
            open_ask_hit_limits=["rounds"],
        )
        assert asking is not None and asking.open_ask_id is not None
        ask_id = asking.open_ask_id

        # Initial CAS attach (expected None) succeeds once; competing claim fails.
        attached = store.update_ask_card(
            discussion_id=did,
            ask_id=ask_id,
            card_elicitation_id="elicit_card_1",
            card_expires_at=86_402_000,
            expected_card_elicitation_id=None,
        )
        assert attached is not None
        assert attached.card_elicitation_id == "elicit_card_1"
        assert attached.card_expires_at == 86_402_000

        raced = store.update_ask_card(
            discussion_id=did,
            ask_id=ask_id,
            card_elicitation_id="elicit_card_race",
            card_expires_at=86_403_000,
            expected_card_elicitation_id=None,
        )
        assert raced is None

        # Dismiss keeps card_expires_at while clearing card_elicitation_id.
        dismissed = store.update_ask_card(
            discussion_id=did,
            ask_id=ask_id,
            card_elicitation_id=None,
            card_expires_at=86_402_000,
            expected_card_elicitation_id="elicit_card_1",
        )
        assert dismissed is not None
        assert dismissed.card_elicitation_id is None
        assert dismissed.card_expires_at == 86_402_000

        # Renewal from dismissed (expected None) succeeds with new expiry.
        renewed = store.update_ask_card(
            discussion_id=did,
            ask_id=ask_id,
            card_elicitation_id="elicit_card_2",
            card_expires_at=172_802_000,
            expected_card_elicitation_id=None,
        )
        assert renewed is not None
        assert renewed.card_elicitation_id == "elicit_card_2"

        # Supersede closes the open ask atomically and blocks further card updates.
        closing = store.apply_coordinator_transition(
            did,
            expected_lease_generation=gen,
            now_ms=3_000,
            discussion_updates={"status": DiscussionStatus.CLOSING, "stop_reason": "user_ended"},
            supersede_open_ask=True,
        )
        assert closing is not None and closing.open_ask_id is None
        final_ask = store.get_ask(did, ask_id)
        assert final_ask is not None and final_ask.status.wire == "superseded"
        assert (
            store.update_ask_card(
                discussion_id=did,
                ask_id=ask_id,
                card_elicitation_id="elicit_card_3",
                card_expires_at=200_000_000,
                expected_card_elicitation_id="elicit_card_2",
            )
            is None
        )
        assert store.get_discussion(did) is not None
        assert s_a  # keep fixture session ID referenced cleanly


def test_db_store_batched_starters_and_fence_skips_active(db_uri: str, tmp_path: Path) -> None:
    store = _make_store(db_uri, tmp_path)
    did_active, s_active, _ = _create_basic(store, now_ms=100)
    did_adj, s_adj, s_adj_b = _create_basic(store, now_ms=100)
    gen = store.claim_or_renew_lease(did_adj, owner="coord", ttl_s=30, now_ms=105)
    assert gen is not None
    assert (
        store.apply_coordinator_transition(
            did_adj,
            expected_lease_generation=gen,
            now_ms=106,
            discussion_updates={"status": DiscussionStatus.ADJOURNED, "adjourned_at": 106},
            release_active_guards=True,
        )
        is not None
    )

    assert store.list_active_starters_for_sessions([s_active, s_adj, _uid()]) == [s_active]
    fenced_dids, still_active = store.fence_discussions_for_starters(
        [s_active, s_adj, s_adj_b], now_ms=200
    )
    assert fenced_dids == [did_adj]
    assert still_active == [s_active]
    # Non-adjourned active discussion stays unfenced so lifecycle adjourn can claim its lease.
    active_row = store.get_discussion(did_active)
    assert active_row is not None
    assert active_row.delete_fenced_at is None
    assert store.claim_or_renew_lease(did_active, owner="coord", ttl_s=30, now_ms=201, force=True)
    # Adjourned discussion is fenced and cannot be leased.
    adj_row = store.get_discussion(did_adj)
    assert adj_row is not None
    assert adj_row.delete_fenced_at == 200
    assert (
        store.claim_or_renew_lease(did_adj, owner="coord", ttl_s=30, now_ms=201, force=True)
        is None
    )


@pytest.mark.parametrize("abort", [True, False], ids=["enqueue", "adjourn"])
def test_setup_concurrent_commit(db_uri: str, tmp_path: Path, abort: bool) -> None:
    store = _make_store(db_uri, tmp_path)
    if store._dialect_name != "mysql":
        pytest.skip("Requires two MySQL transactions at REPEATABLE READ")
    did, starter, sid = _create_basic(store, status=DiscussionStatus.SETUP)
    target = "discussion_release_obligations" if abort else "discussions"
    injected = False

    def interleave(conn: sa.Connection, cursor: Any, statement: str, *args: Any) -> None:
        nonlocal injected
        if injected or not statement.lower().startswith(f"update {target} "):
            return
        injected = True
        assert conn.get_isolation_level() == "REPEATABLE READ"
        # The first transaction still owns its connection. Commit a second
        # transaction immediately before the first one's write hits MySQL.
        if abort:
            _, created = store.enqueue_held_input(
                session_id=sid,
                discussion_id=did,
                input_id="during-setup",
                producer_kind=HeldProducerKind.COMPOSER,
                acting_user_id="user_a",
                event_type="message",
                payload_bytes=b"hello",
                producer_context={},
                cancel_generation=0,
                now_ms=1_000_001,
            )
            assert created
        else:
            gen = store.claim_or_renew_lease(did, owner="archive", ttl_s=30, now_ms=1_000_001)
            assert gen is not None
            assert (
                store.apply_coordinator_transition(
                    did,
                    expected_lease_generation=gen,
                    now_ms=1_000_002,
                    discussion_updates={"status": DiscussionStatus.ADJOURNED},
                    release_active_guards=True,
                    ensure_obligations=True,
                )
                is not None
            )

    sa.event.listen(store._engine, "before_cursor_execute", interleave)
    try:
        if abort:
            store.abort_setup_discussion(did, now_ms=1_000_003)
        else:
            promoted = store.promote_setup_to_starting(did, now_ms=1_000_003)
    finally:
        sa.event.remove(store._engine, "before_cursor_execute", interleave)
    assert injected
    if abort:
        obligation = store.get_release_obligation(sid)
        assert obligation is not None and obligation.focus_state == FocusState.DRAINING
    else:
        assert store.list_active_starters_for_sessions([starter]) == []
        disc = store.get_discussion(did)
        assert disc is not None and disc.status == DiscussionStatus.ADJOURNED
        assert promoted is None
