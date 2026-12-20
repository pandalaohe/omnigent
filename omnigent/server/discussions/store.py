"""Workspace-scoped SQLAlchemy store for bounded multi-session discussions."""

from __future__ import annotations

import base64
import json
import time
import uuid
from collections.abc import Iterable, Sequence
from typing import Any

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from omnigent.db.db_models import current_workspace_id
from omnigent.db.discussion_models import (
    DISCUSSION_CONTRIBUTION_CITES_MAX_BYTES,
    DISCUSSION_CONTRIBUTION_OPS_MAX_BYTES,
    DISCUSSION_CONTRIBUTION_TEXT_MAX_BYTES,
    DISCUSSION_CONTRIBUTION_TOOL_REFS_MAX_BYTES,
    DISCUSSION_DECISION_MAX_BYTES,
    DISCUSSION_EVIDENCE_HOST_MAX_BYTES,
    DISCUSSION_EVIDENCE_SOURCE_MAX_BYTES,
    DISCUSSION_EVIDENCE_TITLE_MAX_BYTES,
    DISCUSSION_EXTENSIONS_MAX_BYTES,
    DISCUSSION_HELD_INLINE_MAX_BYTES,
    DISCUSSION_HELD_PRODUCER_CTX_MAX_BYTES,
    DISCUSSION_LATE_PAYLOAD_MAX_BYTES,
    DISCUSSION_OWES_MAX_BYTES,
    DISCUSSION_QUESTION_MAX_BYTES,
    DISCUSSION_SETTINGS_MAX_BYTES,
    DISCUSSION_SUMMARY_MAX_BYTES,
    SqlDiscussion,
    SqlDiscussionActiveSeat,
    SqlDiscussionActiveStarter,
    SqlDiscussionAsk,
    SqlDiscussionContribution,
    SqlDiscussionEvidence,
    SqlDiscussionHeldInput,
    SqlDiscussionLateSubmission,
    SqlDiscussionReleaseObligation,
    SqlDiscussionSeat,
    SqlDiscussionWake,
)
from omnigent.db.keyset import keyset_after
from omnigent.db.utils import (
    get_or_create_engine,
    make_named_managed_session_maker,
    run_write_transaction,
)
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.discussions.types import (
    ArtifactState,
    AskStatus,
    DeferredTransition,
    DiscussionAskRecord,
    DiscussionContributionRecord,
    DiscussionEvidenceRecord,
    DiscussionHeldInputRecord,
    DiscussionLateSubmissionRecord,
    DiscussionRecord,
    DiscussionReleaseObligationRecord,
    DiscussionSeatRecord,
    DiscussionSettings,
    DiscussionStatus,
    DiscussionWakeRecord,
    FocusState,
    HeldProducerKind,
    HeldReplayState,
    PagedResult,
    SeatOrigin,
    SeatRole,
    SeatState,
    Stance,
    WakeState,
    WakeTurnPhase,
    decode_json_bytes,
    encode_json_bytes,
    hit_limits_to_mask,
    mask_to_hit_limits,
)
from omnigent.stores.artifact_store import ArtifactStore
from omnigent.util.uuid import uuid_to_bytes

_MAX_LATE_SUBMISSIONS_PER_DISCUSSION = 50
_DEFAULT_BATCH_LIMIT = 200
_INCOMPLETE_REPLAY_STATES = (
    int(HeldReplayState.HELD),
    int(HeldReplayState.DISPATCHING),
    int(HeldReplayState.UNCERTAIN),
)


def _norm_uuid(value: str) -> str:
    return uuid_to_bytes(value).hex()


def _encode_cursor(parts: Sequence[Any]) -> str:
    raw = json.dumps(list(parts), separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii")


def _decode_cursor(cursor: str | None) -> tuple[Any, ...] | None:
    if not cursor:
        return None
    try:
        raw = base64.urlsafe_b64decode(cursor.encode("ascii"))
        loaded = json.loads(raw.decode("utf-8"))
        if not isinstance(loaded, list):
            return None
        return tuple(loaded)
    except Exception as exc:
        raise OmnigentError("Invalid pagination cursor", code=ErrorCode.INVALID_INPUT) from exc


def _encode_utf8_capped(text: str, max_bytes: int, label: str) -> bytes:
    raw = text.encode("utf-8")
    if len(raw) > max_bytes:
        raise ValueError(f"{label} exceeds {max_bytes} bytes ({len(raw)} bytes)")
    return raw


def _decode_utf8(raw: bytes | memoryview | None) -> str:
    if raw is None:
        return ""
    return bytes(raw).decode("utf-8")


def _row_to_discussion(row: SqlDiscussion) -> DiscussionRecord:
    return DiscussionRecord(
        workspace_id=int(row.workspace_id),
        id=str(row.id),
        starting_session_id=str(row.starting_session_id),
        owner_id=row.owner_id,
        question=_decode_utf8(row.question),
        settings=DiscussionSettings.from_dict(decode_json_bytes(row.settings_payload, {})),
        status=DiscussionStatus(int(row.status)),
        round=int(row.round),
        max_rounds=int(row.max_rounds),
        clock_checkpoint_s=int(row.clock_checkpoint_s),
        clock_elapsed_ms=int(row.clock_elapsed_ms),
        last_clock_tick_ms=row.last_clock_tick_ms,
        max_time_s=int(row.max_time_s),
        extensions=tuple(decode_json_bytes(row.extensions_payload, [])),
        hit_limits=mask_to_hit_limits(int(row.hit_limits_mask)),
        deferred_transition=DeferredTransition(int(row.deferred_transition)),
        pending_owes=dict(decode_json_bytes(row.pending_owes_payload, {})),
        decision_version=int(row.decision_version),
        decision=dict(
            decode_json_bytes(row.decision_payload, {"version": 0, "points": [], "objections": []})
        ),
        consecutive_skipped_syntheses=int(row.consecutive_skipped_syntheses),
        consecutive_no_change=int(row.consecutive_no_change),
        open_ask_id=row.open_ask_id,
        summary=decode_json_bytes(row.summary_payload, None),
        auto_assembled=bool(row.auto_assembled),
        stop_reason=row.stop_reason,
        lease_owner=row.lease_owner,
        lease_generation=int(row.lease_generation),
        lease_until=row.lease_until,
        delete_fenced_at=row.delete_fenced_at,
        created_at=int(row.created_at),
        updated_at=int(row.updated_at),
        adjourned_at=row.adjourned_at,
    )


def _row_to_seat(row: SqlDiscussionSeat) -> DiscussionSeatRecord:
    return DiscussionSeatRecord(
        workspace_id=int(row.workspace_id),
        discussion_id=str(row.discussion_id),
        letter=str(row.letter),
        starting_session_id=str(row.starting_session_id),
        session_id=row.session_id,
        role=SeatRole(int(row.role)),
        origin=SeatOrigin(int(row.origin)),
        state=SeatState(int(row.state)),
        owes_round=bool(row.owes_round),
        owes_reason=row.owes_reason,
        active_wake_id=row.active_wake_id,
        text_only=bool(row.text_only),
        focus_required=bool(row.focus_required),
        created_at=int(row.created_at),
        updated_at=int(row.updated_at),
    )


def _row_to_wake(row: SqlDiscussionWake) -> DiscussionWakeRecord:
    return DiscussionWakeRecord(
        workspace_id=int(row.workspace_id),
        wake_id=str(row.wake_id),
        discussion_id=str(row.discussion_id),
        starting_session_id=str(row.starting_session_id),
        seat_letter=str(row.seat_letter),
        session_id=str(row.session_id),
        round=int(row.round),
        turn_phase=WakeTurnPhase(int(row.turn_phase)),
        turn_token=str(row.turn_token),
        capability_generation=int(row.capability_generation),
        input_id=str(row.input_id),
        attempt_no=int(row.attempt_no),
        runner_id=row.runner_id,
        response_id=row.response_id,
        turn_id=row.turn_id,
        text_only=bool(row.text_only),
        state=WakeState(int(row.state)),
        deadline_at=int(row.deadline_at),
        created_at=int(row.created_at),
        updated_at=int(row.updated_at),
    )


def _row_to_contribution(
    row: SqlDiscussionContribution, *, artifact_store: ArtifactStore | None
) -> DiscussionContributionRecord:
    if row.text_artifact_key is not None and artifact_store is not None:
        if row.artifact_state == int(ArtifactState.COMMITTED):
            text = artifact_store.get(row.text_artifact_key).decode("utf-8")
        else:
            text = _decode_utf8(row.text_payload)
    else:
        text = _decode_utf8(row.text_payload)
    return DiscussionContributionRecord(
        workspace_id=int(row.workspace_id),
        id=str(row.id),
        discussion_id=str(row.discussion_id),
        starting_session_id=str(row.starting_session_id),
        seat_letter=str(row.seat_letter),
        round=int(row.round),
        wake_id=str(row.wake_id),
        turn_token=str(row.turn_token),
        stance=Stance(int(row.stance)),
        text=text,
        text_artifact_key=row.text_artifact_key,
        artifact_state=ArtifactState(int(row.artifact_state)),
        cites=tuple(decode_json_bytes(row.cites_payload, [])),
        ops=tuple(decode_json_bytes(row.ops_payload, [])),
        tool_call_refs=tuple(decode_json_bytes(row.tool_call_refs_payload, [])),
        created_at=int(row.created_at),
    )


def _row_to_evidence(row: SqlDiscussionEvidence) -> DiscussionEvidenceRecord:
    return DiscussionEvidenceRecord(
        workspace_id=int(row.workspace_id),
        discussion_id=str(row.discussion_id),
        ev_num=int(row.ev_num),
        starting_session_id=str(row.starting_session_id),
        source_session_id=str(row.source_session_id),
        kind=str(row.kind),
        title=_decode_utf8(row.title),
        excerpt=_decode_utf8(row.excerpt),
        full_artifact_key=str(row.full_artifact_key),
        artifact_state=ArtifactState(int(row.artifact_state)),
        full_byte_len=int(row.full_byte_len),
        redacted=bool(row.redacted),
        source=_decode_utf8(row.source),
        host=_decode_utf8(row.host),
        by_seat=str(row.by_seat),
        round=int(row.round),
        source_item_id=str(row.source_item_id),
        source_response_id=str(row.source_response_id),
        created_at=int(row.created_at),
    )


def _row_to_ask(row: SqlDiscussionAsk) -> DiscussionAskRecord:
    return DiscussionAskRecord(
        workspace_id=int(row.workspace_id),
        discussion_id=str(row.discussion_id),
        ask_id=str(row.ask_id),
        starting_session_id=str(row.starting_session_id),
        hit_limits=mask_to_hit_limits(int(row.hit_limits_mask)),
        status=AskStatus(int(row.status)),
        card_elicitation_id=row.card_elicitation_id,
        card_expires_at=row.card_expires_at,
        answer_choice=row.answer_choice,
        answer_rounds=row.answer_rounds,
        answer_minutes=row.answer_minutes,
        answered_at=row.answered_at,
        created_at=int(row.created_at),
    )


def _row_to_held_input(row: SqlDiscussionHeldInput) -> DiscussionHeldInputRecord:
    return DiscussionHeldInputRecord(
        workspace_id=int(row.workspace_id),
        session_id=str(row.session_id),
        seq=int(row.seq),
        input_id=str(row.input_id),
        discussion_id=str(row.discussion_id),
        producer_kind=HeldProducerKind(int(row.producer_kind)),
        acting_user_id=row.acting_user_id,
        event_type=str(row.event_type),
        inline_payload=None if row.inline_payload is None else bytes(row.inline_payload),
        payload_artifact_key=row.payload_artifact_key,
        artifact_state=ArtifactState(int(row.artifact_state)),
        producer_context=dict(decode_json_bytes(row.producer_context, {})),
        cancel_generation=row.cancel_generation,
        replay_state=HeldReplayState(int(row.replay_state)),
        replay_attempt_id=row.replay_attempt_id,
        created_at=int(row.created_at),
        settled_at=row.settled_at,
    )


def _row_to_obligation(row: SqlDiscussionReleaseObligation) -> DiscussionReleaseObligationRecord:
    return DiscussionReleaseObligationRecord(
        workspace_id=int(row.workspace_id),
        session_id=str(row.session_id),
        discussion_id=str(row.discussion_id),
        focus_state=FocusState(int(row.focus_state)),
        fence_generation=int(row.fence_generation),
        join_watermark_seq=int(row.join_watermark_seq),
        drain_cursor_seq=int(row.drain_cursor_seq),
        label_sync_needed=bool(row.label_sync_needed),
        lease_owner=row.lease_owner,
        lease_until=row.lease_until,
        updated_at=int(row.updated_at),
    )


def _row_to_late(row: SqlDiscussionLateSubmission) -> DiscussionLateSubmissionRecord:
    return DiscussionLateSubmissionRecord(
        workspace_id=int(row.workspace_id),
        discussion_id=str(row.discussion_id),
        id=str(row.id),
        starting_session_id=str(row.starting_session_id),
        seat_letter=str(row.seat_letter),
        wake_id=row.wake_id,
        tool_name=str(row.tool_name),
        reason=str(row.reason),
        payload=dict(decode_json_bytes(row.payload, {})),
        created_at=int(row.created_at),
    )


class SqlAlchemyDiscussionStore:
    """Durable workspace-scoped persistence for discussions, wakes, evidence, and fences."""

    def __init__(
        self,
        storage_location: str,
        *,
        artifact_store: ArtifactStore | None = None,
    ) -> None:
        self._engine = get_or_create_engine(storage_location)
        self._dialect_name = self._engine.dialect.name
        self._session = make_named_managed_session_maker(
            self._engine,
            query_name_prefix="omnigent.discussion_store",
        )
        self._artifact_store = artifact_store

    def _require_artifact_store(self) -> ArtifactStore:
        if self._artifact_store is None:
            raise OmnigentError(
                "ArtifactStore is required for discussion payloads",
                code=ErrorCode.INTERNAL_ERROR,
            )
        return self._artifact_store

    # ── Discussion creation & reads ───────────────────────────────────────

    def create_discussion(
        self,
        *,
        discussion_id: str,
        starting_session_id: str,
        owner_id: str | None,
        question: str,
        settings: DiscussionSettings,
        seats: Sequence[dict[str, Any]],
        now_ms: int,
        initial_status: DiscussionStatus = DiscussionStatus.STARTING,
    ) -> tuple[DiscussionRecord, tuple[DiscussionSeatRecord, ...]]:
        """Create a discussion, its seats, active guards, and focus obligations atomically."""
        ws = current_workspace_id()
        norm_did = _norm_uuid(discussion_id)
        norm_starter = _norm_uuid(starting_session_id)
        q_bytes = _encode_utf8_capped(question, DISCUSSION_QUESTION_MAX_BYTES, "question")
        settings_bytes = encode_json_bytes(
            settings.to_dict(), max_bytes=DISCUSSION_SETTINGS_MAX_BYTES, label="settings"
        )
        empty_json = b"[]"
        empty_obj = b"{}"
        init_decision = encode_json_bytes(
            {"version": 0, "points": [], "objections": []},
            max_bytes=DISCUSSION_DECISION_MAX_BYTES,
            label="decision",
        )

        def write(session: Session) -> tuple[DiscussionRecord, tuple[DiscussionSeatRecord, ...]]:
            session.add(
                SqlDiscussionActiveStarter(
                    workspace_id=ws,
                    starting_session_id=norm_starter,
                    discussion_id=norm_did,
                    created_at=now_ms,
                )
            )
            seen_seat_sessions: set[str] = set()
            seat_rows: list[SqlDiscussionSeat] = []
            for spec in seats:
                raw_sid = spec.get("session_id")
                norm_sid = _norm_uuid(str(raw_sid)) if raw_sid is not None else None
                focus_required = bool(spec.get("focus_required", True))
                if norm_sid is not None:
                    if norm_sid in seen_seat_sessions:
                        raise OmnigentError(
                            "Duplicate seat session in discussion",
                            code=ErrorCode.CONFLICT,
                        )
                    seen_seat_sessions.add(norm_sid)
                    session.add(
                        SqlDiscussionActiveSeat(
                            workspace_id=ws,
                            session_id=norm_sid,
                            discussion_id=norm_did,
                            created_at=now_ms,
                        )
                    )
                    if focus_required:
                        existing_ob = session.get(SqlDiscussionReleaseObligation, (ws, norm_sid))
                        if existing_ob is not None:
                            if existing_ob.focus_state != int(FocusState.OPEN):
                                raise OmnigentError(
                                    "Seat session still has an unfinished release obligation",
                                    code=ErrorCode.CONFLICT,
                                )
                            existing_ob.discussion_id = norm_did
                            existing_ob.focus_state = int(FocusState.ACTIVE)
                            existing_ob.fence_generation = int(existing_ob.fence_generation) + 1
                            existing_ob.join_watermark_seq = int(spec.get("join_watermark_seq", 0))
                            existing_ob.label_sync_needed = True
                            existing_ob.lease_owner = None
                            existing_ob.lease_until = None
                            existing_ob.updated_at = now_ms
                        else:
                            session.add(
                                SqlDiscussionReleaseObligation(
                                    workspace_id=ws,
                                    session_id=norm_sid,
                                    discussion_id=norm_did,
                                    focus_state=int(FocusState.ACTIVE),
                                    fence_generation=1,
                                    join_watermark_seq=int(spec.get("join_watermark_seq", 0)),
                                    drain_cursor_seq=0,
                                    label_sync_needed=True,
                                    lease_owner=None,
                                    lease_until=None,
                                    updated_at=now_ms,
                                )
                            )
                seat_row = SqlDiscussionSeat(
                    workspace_id=ws,
                    discussion_id=norm_did,
                    letter=str(spec["letter"]),
                    starting_session_id=norm_starter,
                    session_id=norm_sid,
                    role=int(SeatRole.from_wire(str(spec["role"]))),
                    origin=int(SeatOrigin.from_wire(str(spec["origin"]))),
                    state=int(SeatState.from_wire(str(spec["state"]))),
                    owes_round=bool(spec.get("owes_round", False)),
                    owes_reason=spec.get("owes_reason"),
                    active_wake_id=None,
                    text_only=bool(spec.get("text_only", False)),
                    focus_required=focus_required,
                    created_at=now_ms,
                    updated_at=now_ms,
                )
                session.add(seat_row)
                seat_rows.append(seat_row)

            disc_row = SqlDiscussion(
                workspace_id=ws,
                id=norm_did,
                starting_session_id=norm_starter,
                owner_id=owner_id,
                question=q_bytes,
                settings_payload=settings_bytes,
                status=int(initial_status),
                round=0,
                max_rounds=settings.max_rounds,
                clock_checkpoint_s=0,
                clock_elapsed_ms=0,
                last_clock_tick_ms=None,
                max_time_s=settings.max_minutes * 60,
                extensions_payload=empty_json,
                hit_limits_mask=0,
                deferred_transition=int(DeferredTransition.NONE),
                pending_owes_payload=empty_obj,
                decision_version=0,
                decision_payload=init_decision,
                consecutive_skipped_syntheses=0,
                consecutive_no_change=0,
                open_ask_id=None,
                summary_payload=None,
                auto_assembled=False,
                stop_reason=None,
                lease_owner=None,
                lease_generation=0,
                lease_until=None,
                delete_fenced_at=None,
                created_at=now_ms,
                updated_at=now_ms,
                adjourned_at=None,
            )
            session.add(disc_row)
            session.flush()
            return _row_to_discussion(disc_row), tuple(_row_to_seat(s) for s in seat_rows)

        try:
            return run_write_transaction(self._session, "create_discussion", write)
        except IntegrityError as exc:
            raise OmnigentError(
                "Starting session or seat session is already in an active discussion",
                code=ErrorCode.CONFLICT,
            ) from exc

    def get_discussion(self, discussion_id: str) -> DiscussionRecord | None:
        ws = current_workspace_id()
        norm_did = _norm_uuid(discussion_id)
        with self._session("get_discussion") as session:
            row = session.get(SqlDiscussion, (ws, norm_did))
            return None if row is None else _row_to_discussion(row)

    def get_active_discussion_by_starter(
        self, starting_session_id: str
    ) -> DiscussionRecord | None:
        ws = current_workspace_id()
        norm_sid = _norm_uuid(starting_session_id)
        with self._session("get_active_discussion_by_starter") as session:
            guard = session.get(SqlDiscussionActiveStarter, (ws, norm_sid))
            if guard is None:
                return None
            row = session.get(SqlDiscussion, (ws, guard.discussion_id))
            return None if row is None else _row_to_discussion(row)

    def get_active_discussion_by_seat_session(self, session_id: str) -> DiscussionRecord | None:
        ws = current_workspace_id()
        norm_sid = _norm_uuid(session_id)
        with self._session("get_active_discussion_by_seat_session") as session:
            guard = session.get(SqlDiscussionActiveSeat, (ws, norm_sid))
            if guard is None:
                return None
            row = session.get(SqlDiscussion, (ws, guard.discussion_id))
            return None if row is None else _row_to_discussion(row)

    def bind_setup_seats(
        self,
        discussion_id: str,
        *,
        seat_bindings: Sequence[tuple[str, str, SeatState]],
        now_ms: int,
        promote: bool = True,
    ) -> tuple[DiscussionRecord, tuple[DiscussionSeatRecord, ...]]:
        """Bind new seats in ``SETUP`` and optionally promote the discussion to ``STARTING``."""
        ws = current_workspace_id()
        norm_did = _norm_uuid(discussion_id)

        def write(session: Session) -> tuple[DiscussionRecord, tuple[DiscussionSeatRecord, ...]]:
            disc = session.get(SqlDiscussion, (ws, norm_did))
            if disc is None or disc.delete_fenced_at is not None:
                raise OmnigentError("Discussion not found", code=ErrorCode.NOT_FOUND)
            if int(disc.status) != int(DiscussionStatus.SETUP):
                raise OmnigentError("Discussion is no longer in setup", code=ErrorCode.CONFLICT)
            for letter, raw_sid, seat_state in seat_bindings:
                norm_sid = _norm_uuid(raw_sid)
                session.add(
                    SqlDiscussionActiveSeat(
                        workspace_id=ws,
                        session_id=norm_sid,
                        discussion_id=norm_did,
                        created_at=now_ms,
                    )
                )
                session.execute(
                    update(SqlDiscussionSeat)
                    .where(
                        SqlDiscussionSeat.workspace_id == ws,
                        SqlDiscussionSeat.discussion_id == norm_did,
                        SqlDiscussionSeat.letter == letter,
                    )
                    .values(
                        session_id=norm_sid,
                        state=int(seat_state),
                        updated_at=now_ms,
                    )
                )
            if promote:
                disc.status = int(DiscussionStatus.STARTING)
            disc.updated_at = now_ms
            session.flush()
            seats = session.scalars(
                select(SqlDiscussionSeat)
                .where(
                    SqlDiscussionSeat.workspace_id == ws,
                    SqlDiscussionSeat.discussion_id == norm_did,
                )
                .order_by(SqlDiscussionSeat.letter.asc())
            ).all()
            return _row_to_discussion(disc), tuple(_row_to_seat(s) for s in seats)

        try:
            return run_write_transaction(self._session, "bind_setup_seats", write)
        except IntegrityError as exc:
            raise OmnigentError(
                "Seat session is already in an active discussion", code=ErrorCode.CONFLICT
            ) from exc

    def promote_setup_to_starting(
        self,
        discussion_id: str,
        *,
        now_ms: int,
        seat_updates: Sequence[tuple[str, dict[str, Any]]] = (),
    ) -> tuple[DiscussionRecord, tuple[DiscussionSeatRecord, ...]] | None:
        """Apply post-barrier seat updates and atomically promote ``SETUP`` to ``STARTING``."""
        ws = current_workspace_id()
        norm_did = _norm_uuid(discussion_id)

        def write(
            session: Session,
        ) -> tuple[DiscussionRecord, tuple[DiscussionSeatRecord, ...]] | None:
            # Win against archive or expiry before changing any seat.
            promoted = session.execute(
                update(SqlDiscussion)
                .where(
                    SqlDiscussion.workspace_id == ws,
                    SqlDiscussion.id == norm_did,
                    SqlDiscussion.status == int(DiscussionStatus.SETUP),
                    SqlDiscussion.delete_fenced_at.is_(None),
                )
                .values(status=int(DiscussionStatus.STARTING), updated_at=now_ms)
            )
            if getattr(promoted, "rowcount", 0) != 1:
                return None
            disc = session.get(SqlDiscussion, (ws, norm_did))
            assert disc is not None
            _apply_seat_updates_in_tx(session, ws, norm_did, seat_updates, now_ms=now_ms)
            seats = session.scalars(
                select(SqlDiscussionSeat)
                .where(
                    SqlDiscussionSeat.workspace_id == ws,
                    SqlDiscussionSeat.discussion_id == norm_did,
                )
                .order_by(SqlDiscussionSeat.letter.asc())
            ).all()
            return _row_to_discussion(disc), tuple(_row_to_seat(s) for s in seats)

        return run_write_transaction(self._session, "promote_setup_to_starting", write)

    def expired_reused_setups(
        self, *, created_before_ms: int, limit: int
    ) -> list[tuple[int, str]]:
        """Find abandoned post-barrier setups without claiming a live creator's lease."""
        created_seat = select(SqlDiscussionSeat.letter).where(
            SqlDiscussionSeat.workspace_id == SqlDiscussion.workspace_id,
            SqlDiscussionSeat.discussion_id == SqlDiscussion.id,
            SqlDiscussionSeat.origin == int(SeatOrigin.CREATED),
        )
        with self._session("expired_reused_setups") as session:
            rows = session.execute(
                select(SqlDiscussion.workspace_id, SqlDiscussion.id)
                .where(
                    SqlDiscussion.status == int(DiscussionStatus.SETUP),
                    SqlDiscussion.created_at <= created_before_ms,
                    ~created_seat.exists(),
                )
                .limit(limit)
            )
            return [(int(ws), str(did)) for ws, did in rows]

    def abort_setup_discussion(
        self, discussion_id: str, *, now_ms: int | None = None
    ) -> list[tuple[str, int]]:
        """Roll back an uncommitted ``SETUP`` discussion and drain active focus obligations."""
        ws = current_workspace_id()
        norm_did = _norm_uuid(discussion_id)
        eff_now = int(time.time() * 1000) if now_ms is None else now_ms

        def write(session: Session) -> list[tuple[str, int]]:
            # Claim rollback in this transaction. A concurrent promotion or
            # adjournment that won the race keeps its guards and obligations.
            removed = session.execute(
                delete(SqlDiscussion).where(
                    SqlDiscussion.workspace_id == ws,
                    SqlDiscussion.id == norm_did,
                    SqlDiscussion.status == int(DiscussionStatus.SETUP),
                )
            )
            if getattr(removed, "rowcount", 0) != 1:
                return []
            # Lock ACTIVE obligations first so concurrent held-input enqueue cannot interleave.
            # Transition obligations with incomplete held rows to DRAINING (never OPEN) so those
            # messages are replayed; obligations with zero held rows open immediately so callers
            # can retry setup cleanly while label_sync_needed still clears the focus label.
            active_rows = session.execute(
                select(
                    SqlDiscussionReleaseObligation.session_id,
                    SqlDiscussionReleaseObligation.fence_generation,
                ).where(
                    SqlDiscussionReleaseObligation.workspace_id == ws,
                    SqlDiscussionReleaseObligation.discussion_id == norm_did,
                    SqlDiscussionReleaseObligation.focus_state == int(FocusState.ACTIVE),
                )
            ).all()
            affected: list[tuple[str, int]] = []
            for raw_sid, raw_gen in active_rows:
                sid = str(raw_sid)
                next_gen = int(raw_gen) + 1
                lock_res = session.execute(
                    update(SqlDiscussionReleaseObligation)
                    .where(
                        SqlDiscussionReleaseObligation.workspace_id == ws,
                        SqlDiscussionReleaseObligation.session_id == sid,
                        SqlDiscussionReleaseObligation.discussion_id == norm_did,
                        SqlDiscussionReleaseObligation.focus_state == int(FocusState.ACTIVE),
                    )
                    .values(
                        fence_generation=next_gen,
                        label_sync_needed=True,
                        lease_owner=None,
                        lease_until=None,
                        updated_at=eff_now,
                    )
                )
                if (getattr(lock_res, "rowcount", 0) or 0) != 1:
                    continue
                remaining = session.scalar(
                    select(SqlDiscussionHeldInput.seq)
                    .where(
                        SqlDiscussionHeldInput.workspace_id == ws,
                        SqlDiscussionHeldInput.session_id == sid,
                        SqlDiscussionHeldInput.replay_state.in_(_INCOMPLETE_REPLAY_STATES),
                    )
                    # MySQL repeatable-read snapshots predate the obligation
                    # lock. A current read sees the enqueue that just committed.
                    .with_for_update()
                    .limit(1)
                )
                next_state = (
                    int(FocusState.DRAINING) if remaining is not None else int(FocusState.OPEN)
                )
                session.execute(
                    update(SqlDiscussionReleaseObligation)
                    .where(
                        SqlDiscussionReleaseObligation.workspace_id == ws,
                        SqlDiscussionReleaseObligation.session_id == sid,
                        SqlDiscussionReleaseObligation.fence_generation == next_gen,
                    )
                    .values(focus_state=next_state)
                )
                affected.append((sid, next_gen))
            session.execute(
                delete(SqlDiscussionActiveSeat).where(
                    SqlDiscussionActiveSeat.workspace_id == ws,
                    SqlDiscussionActiveSeat.discussion_id == norm_did,
                )
            )
            session.execute(
                delete(SqlDiscussionActiveStarter).where(
                    SqlDiscussionActiveStarter.workspace_id == ws,
                    SqlDiscussionActiveStarter.discussion_id == norm_did,
                )
            )
            session.execute(
                delete(SqlDiscussionSeat).where(
                    SqlDiscussionSeat.workspace_id == ws,
                    SqlDiscussionSeat.discussion_id == norm_did,
                )
            )
            return affected

        return run_write_transaction(self._session, "abort_setup_discussion", write)

    def list_active_starters_for_sessions(self, starting_session_ids: Sequence[str]) -> list[str]:
        """Return starter session ids from *starting_session_ids* with an active discussion."""
        ws = current_workspace_id()
        norm_ids = list(dict.fromkeys(_norm_uuid(sid) for sid in starting_session_ids if sid))
        if not norm_ids:
            return []
        found: list[str] = []
        with self._session("list_active_starters_for_sessions") as session:
            for idx in range(0, len(norm_ids), 500):
                chunk = norm_ids[idx : idx + 500]
                rows = session.scalars(
                    select(SqlDiscussionActiveStarter.starting_session_id).where(
                        SqlDiscussionActiveStarter.workspace_id == ws,
                        SqlDiscussionActiveStarter.starting_session_id.in_(chunk),
                    )
                ).all()
                found.extend(str(sid) for sid in rows)
        return found

    def fence_discussions_for_starters(
        self, starting_session_ids: Sequence[str], *, now_ms: int
    ) -> tuple[list[str], list[str]]:
        """Atomically fence discussions owned by *starting_session_ids* in bounded batches.

        :returns: ``(fenced_discussion_ids, still_active_starter_ids)`` so callers can
            adjourn any discussion that slipped in concurrently before fencing.
        """
        ws = current_workspace_id()
        norm_ids = list(dict.fromkeys(_norm_uuid(sid) for sid in starting_session_ids if sid))
        if not norm_ids:
            return [], []

        def write(session: Session) -> tuple[list[str], list[str]]:
            fenced_dids: list[str] = []
            still_active: list[str] = []
            for idx in range(0, len(norm_ids), 500):
                chunk = norm_ids[idx : idx + 500]
                rows = session.execute(
                    select(
                        SqlDiscussion.id,
                        SqlDiscussion.starting_session_id,
                        SqlDiscussion.status,
                    ).where(
                        SqlDiscussion.workspace_id == ws,
                        SqlDiscussion.starting_session_id.in_(chunk),
                    )
                ).all()
                adjourned_dids = [
                    str(row[0]) for row in rows if int(row[2]) == int(DiscussionStatus.ADJOURNED)
                ]
                if adjourned_dids:
                    session.execute(
                        update(SqlDiscussion)
                        .where(
                            SqlDiscussion.workspace_id == ws,
                            SqlDiscussion.id.in_(adjourned_dids),
                        )
                        .values(
                            delete_fenced_at=func.coalesce(SqlDiscussion.delete_fenced_at, now_ms),
                            updated_at=now_ms,
                        )
                    )
                    fenced_dids.extend(adjourned_dids)
                for did_val, starter_id, status_val in rows:
                    if int(status_val) != int(DiscussionStatus.ADJOURNED):
                        still_active.append(str(starter_id))
                    # Adjourned rows now carry delete_fenced_at; non-adjourned rows wait
                    # until the caller adjourns them atomically with fence_delete=True.
                    del did_val
            return fenced_dids, list(dict.fromkeys(still_active))

        return run_write_transaction(self._session, "fence_discussions_for_starters", write)

    def list_seats(self, discussion_id: str) -> tuple[DiscussionSeatRecord, ...]:
        ws = current_workspace_id()
        norm_did = _norm_uuid(discussion_id)
        with self._session("list_seats") as session:
            rows = session.scalars(
                select(SqlDiscussionSeat)
                .where(
                    SqlDiscussionSeat.workspace_id == ws,
                    SqlDiscussionSeat.discussion_id == norm_did,
                )
                .order_by(SqlDiscussionSeat.letter.asc())
            ).all()
            return tuple(_row_to_seat(r) for r in rows)

    def list_discussions_for_starter(
        self,
        starting_session_id: str,
        *,
        limit: int = 50,
        after: str | None = None,
    ) -> PagedResult[DiscussionRecord]:
        ws = current_workspace_id()
        norm_sid = _norm_uuid(starting_session_id)
        decoded = _decode_cursor(after)
        capped = max(1, min(limit, _DEFAULT_BATCH_LIMIT))
        with self._session("list_discussions_for_starter") as session:
            stmt = select(SqlDiscussion).where(
                SqlDiscussion.workspace_id == ws,
                SqlDiscussion.starting_session_id == norm_sid,
                SqlDiscussion.delete_fenced_at.is_(None),
            )
            if decoded is not None:
                stmt = stmt.where(
                    keyset_after(
                        self._dialect_name,
                        (SqlDiscussion.created_at, SqlDiscussion.id),
                        (int(decoded[0]), _norm_uuid(str(decoded[1]))),
                    )
                )
            rows = list(
                session.scalars(
                    stmt.order_by(SqlDiscussion.created_at.asc(), SqlDiscussion.id.asc()).limit(
                        capped + 1
                    )
                ).all()
            )
        has_more = len(rows) > capped
        page = rows[:capped]
        next_cur = (
            _encode_cursor((page[-1].created_at, page[-1].id)) if has_more and page else None
        )
        return PagedResult(
            items=tuple(_row_to_discussion(r) for r in page),
            next_cursor=next_cur,
            has_more=has_more,
        )

    # ── Coordinator lease & CAS transitions ───────────────────────────────

    def claim_or_renew_lease(
        self,
        discussion_id: str,
        *,
        owner: str,
        ttl_s: int,
        now_ms: int,
        force: bool = False,
    ) -> int | None:
        ws = current_workspace_id()
        norm_did = _norm_uuid(discussion_id)
        lease_until = now_ms + ttl_s * 1000

        def write(session: Session) -> int | None:
            row = session.get(SqlDiscussion, (ws, norm_did))
            if row is None or row.delete_fenced_at is not None:
                return None
            if (
                not force
                and row.lease_owner not in (None, owner)
                and (row.lease_until is not None and row.lease_until > now_ms)
            ):
                return None
            next_gen = int(row.lease_generation) + 1
            where_clauses = [
                SqlDiscussion.workspace_id == ws,
                SqlDiscussion.id == norm_did,
                SqlDiscussion.lease_generation == row.lease_generation,
                SqlDiscussion.delete_fenced_at.is_(None),
            ]
            if not force:
                where_clauses.append(
                    or_(
                        SqlDiscussion.lease_owner.is_(None),
                        SqlDiscussion.lease_owner == owner,
                        SqlDiscussion.lease_until.is_(None),
                        SqlDiscussion.lease_until <= now_ms,
                    )
                )
            res = session.execute(
                update(SqlDiscussion)
                .where(*where_clauses)
                .values(
                    lease_owner=owner,
                    lease_generation=next_gen,
                    lease_until=lease_until,
                    updated_at=now_ms,
                )
            )
            if (getattr(res, "rowcount", 0) or 0) != 1:
                return None
            return next_gen

        return run_write_transaction(self._session, "claim_or_renew_lease", write)

    def apply_coordinator_transition(
        self,
        discussion_id: str,
        *,
        expected_lease_generation: int,
        now_ms: int,
        discussion_updates: dict[str, Any] | None = None,
        seat_updates: Sequence[tuple[str, dict[str, Any]]] = (),
        release_active_guards: bool = False,
        ensure_obligations: bool = False,
        open_ask_hit_limits: Sequence[str] | None = None,
        supersede_open_ask: bool = False,
    ) -> DiscussionRecord | None:
        """Apply state/seat updates (and optional ask opening) atomically under CAS."""
        ws = current_workspace_id()
        norm_did = _norm_uuid(discussion_id)
        encoded_updates = _encode_discussion_updates(discussion_updates or {}, now_ms=now_ms)
        ask_id = uuid.uuid4().hex if open_ask_hit_limits is not None else None
        if ask_id is not None:
            encoded_updates["open_ask_id"] = ask_id
        elif supersede_open_ask:
            encoded_updates["open_ask_id"] = None

        def write(session: Session) -> DiscussionRecord | None:
            disc_before = session.get(SqlDiscussion, (ws, norm_did))
            if (
                disc_before is None
                or disc_before.delete_fenced_at is not None
                or int(disc_before.lease_generation) != expected_lease_generation
            ):
                return None

            res = session.execute(
                update(SqlDiscussion)
                .where(
                    SqlDiscussion.workspace_id == ws,
                    SqlDiscussion.id == norm_did,
                    SqlDiscussion.lease_generation == expected_lease_generation,
                    SqlDiscussion.delete_fenced_at.is_(None),
                )
                .values(**encoded_updates)
            )
            if (getattr(res, "rowcount", 0) or 0) != 1:
                return None

            if ask_id is not None and open_ask_hit_limits is not None:
                session.execute(
                    update(SqlDiscussionAsk)
                    .where(
                        SqlDiscussionAsk.workspace_id == ws,
                        SqlDiscussionAsk.discussion_id == norm_did,
                        SqlDiscussionAsk.status == int(AskStatus.OPEN),
                    )
                    .values(status=int(AskStatus.SUPERSEDED))
                )
                session.add(
                    SqlDiscussionAsk(
                        workspace_id=ws,
                        discussion_id=norm_did,
                        ask_id=ask_id,
                        starting_session_id=disc_before.starting_session_id,
                        hit_limits_mask=hit_limits_to_mask(tuple(open_ask_hit_limits)),
                        status=int(AskStatus.OPEN),
                        card_elicitation_id=None,
                        card_expires_at=None,
                        answer_choice=None,
                        answer_rounds=None,
                        answer_minutes=None,
                        answered_at=None,
                        created_at=now_ms,
                    )
                )
            elif supersede_open_ask:
                session.execute(
                    update(SqlDiscussionAsk)
                    .where(
                        SqlDiscussionAsk.workspace_id == ws,
                        SqlDiscussionAsk.discussion_id == norm_did,
                        SqlDiscussionAsk.status == int(AskStatus.OPEN),
                    )
                    .values(status=int(AskStatus.SUPERSEDED))
                )

            _apply_seat_updates_in_tx(session, ws, norm_did, seat_updates, now_ms=now_ms)

            if ensure_obligations:
                _ensure_obligations_in_tx(session, ws, norm_did, now_ms=now_ms)

            if release_active_guards:
                session.execute(
                    delete(SqlDiscussionActiveStarter).where(
                        SqlDiscussionActiveStarter.workspace_id == ws,
                        SqlDiscussionActiveStarter.discussion_id == norm_did,
                    )
                )
                session.execute(
                    delete(SqlDiscussionActiveSeat).where(
                        SqlDiscussionActiveSeat.workspace_id == ws,
                        SqlDiscussionActiveSeat.discussion_id == norm_did,
                    )
                )

            row = session.get(SqlDiscussion, (ws, norm_did))
            return None if row is None else _row_to_discussion(row)

        return run_write_transaction(self._session, "apply_coordinator_transition", write)

    # ── Durable wakes & turn fence ────────────────────────────────────────

    def create_wake_intent(
        self,
        *,
        discussion_id: str,
        starting_session_id: str,
        seat_letter: str,
        session_id: str,
        round_num: int,
        turn_phase: WakeTurnPhase,
        attempt_no: int,
        input_id: str,
        text_only: bool,
        deadline_at: int,
        now_ms: int,
        expected_lease_generation: int,
        capability_generation: int = 1,
    ) -> DiscussionWakeRecord | None:
        """Persist a wake intent BEFORE dispatch under CAS on ``lease_generation``."""
        ws = current_workspace_id()
        norm_did = _norm_uuid(discussion_id)
        norm_starter = _norm_uuid(starting_session_id)
        norm_sid = _norm_uuid(session_id)
        wake_id = uuid.uuid4().hex
        turn_token = uuid.uuid4().hex

        def write(session: Session) -> DiscussionWakeRecord | None:
            existing = session.scalar(
                select(SqlDiscussionWake).where(
                    SqlDiscussionWake.workspace_id == ws,
                    SqlDiscussionWake.input_id == input_id,
                )
            )
            if existing is not None:
                return _row_to_wake(existing)

            disc = session.get(SqlDiscussion, (ws, norm_did))
            if (
                disc is None
                or disc.delete_fenced_at is not None
                or int(disc.lease_generation) != expected_lease_generation
            ):
                return None

            wake_row = SqlDiscussionWake(
                workspace_id=ws,
                wake_id=wake_id,
                discussion_id=norm_did,
                starting_session_id=norm_starter,
                seat_letter=seat_letter,
                session_id=norm_sid,
                round=round_num,
                turn_phase=int(turn_phase),
                turn_token=turn_token,
                capability_generation=capability_generation,
                input_id=input_id,
                attempt_no=attempt_no,
                runner_id=None,
                response_id=None,
                turn_id=None,
                text_only=text_only,
                state=int(WakeState.INTENT),
                deadline_at=deadline_at,
                created_at=now_ms,
                updated_at=now_ms,
            )
            session.add(wake_row)
            session.execute(
                update(SqlDiscussionSeat)
                .where(
                    SqlDiscussionSeat.workspace_id == ws,
                    SqlDiscussionSeat.discussion_id == norm_did,
                    SqlDiscussionSeat.letter == seat_letter,
                )
                .values(active_wake_id=wake_id, updated_at=now_ms)
            )
            session.flush()
            return _row_to_wake(wake_row)

        return run_write_transaction(self._session, "create_wake_intent", write)

    def bind_wake_live(
        self,
        wake_id: str,
        *,
        runner_id: str | None,
        response_id: str | None,
        turn_id: str | None,
        now_ms: int,
        expected_lease_generation: int | None = None,
    ) -> DiscussionWakeRecord | None:
        ws = current_workspace_id()
        norm_wid = _norm_uuid(wake_id)

        def write(session: Session) -> DiscussionWakeRecord | None:
            row = session.get(SqlDiscussionWake, (ws, norm_wid))
            if row is None or int(row.state) != int(WakeState.INTENT):
                return None
            if expected_lease_generation is not None:
                disc = session.get(SqlDiscussion, (ws, row.discussion_id))
                if (
                    disc is None
                    or disc.delete_fenced_at is not None
                    or int(disc.lease_generation) != expected_lease_generation
                ):
                    return None
            row.state = int(WakeState.LIVE)
            row.runner_id = runner_id
            row.response_id = response_id
            row.turn_id = turn_id
            row.updated_at = now_ms
            session.execute(
                update(SqlDiscussionSeat)
                .where(
                    SqlDiscussionSeat.workspace_id == ws,
                    SqlDiscussionSeat.discussion_id == row.discussion_id,
                    SqlDiscussionSeat.letter == row.seat_letter,
                    SqlDiscussionSeat.active_wake_id == norm_wid,
                )
                .values(state=int(SeatState.SPEAKING), updated_at=now_ms)
            )
            session.flush()
            return _row_to_wake(row)

        return run_write_transaction(self._session, "bind_wake_live", write)

    def update_wake_turn_identity(
        self,
        wake_id: str,
        *,
        runner_id: str | None = None,
        response_id: str | None = None,
        turn_id: str | None = None,
        now_ms: int,
    ) -> DiscussionWakeRecord | None:
        ws = current_workspace_id()
        norm_wid = _norm_uuid(wake_id)

        def write(session: Session) -> DiscussionWakeRecord | None:
            row = session.get(SqlDiscussionWake, (ws, norm_wid))
            if row is None or int(row.state) not in (
                int(WakeState.INTENT),
                int(WakeState.LIVE),
            ):
                return None
            if runner_id is not None:
                row.runner_id = runner_id
            if response_id is not None:
                row.response_id = response_id
            if turn_id is not None:
                row.turn_id = turn_id
            row.updated_at = now_ms
            session.flush()
            return _row_to_wake(row)

        return run_write_transaction(self._session, "update_wake_turn_identity", write)

    def settle_wake(
        self,
        wake_id: str,
        *,
        target_state: WakeState,
        seat_state: SeatState | None,
        owes_round: bool | None,
        now_ms: int,
        expected_states: tuple[WakeState, ...] = (WakeState.INTENT, WakeState.LIVE),
    ) -> bool:
        ws = current_workspace_id()
        norm_wid = _norm_uuid(wake_id)
        allowed = tuple(int(s) for s in expected_states)

        def write(session: Session) -> bool:
            row = session.get(SqlDiscussionWake, (ws, norm_wid))
            if row is None or int(row.state) not in allowed:
                return False
            row.state = int(target_state)
            row.updated_at = now_ms
            seat_values: dict[str, Any] = {"active_wake_id": None, "updated_at": now_ms}
            if seat_state is not None:
                seat_values["state"] = int(seat_state)
            if owes_round is not None:
                seat_values["owes_round"] = owes_round
            session.execute(
                update(SqlDiscussionSeat)
                .where(
                    SqlDiscussionSeat.workspace_id == ws,
                    SqlDiscussionSeat.discussion_id == row.discussion_id,
                    SqlDiscussionSeat.letter == row.seat_letter,
                    SqlDiscussionSeat.active_wake_id == norm_wid,
                )
                .values(**seat_values)
            )
            return True

        return run_write_transaction(self._session, "settle_wake", write)

    def get_wake(self, wake_id: str) -> DiscussionWakeRecord | None:
        ws = current_workspace_id()
        norm_wid = _norm_uuid(wake_id)
        with self._session("get_wake") as session:
            row = session.get(SqlDiscussionWake, (ws, norm_wid))
            return None if row is None else _row_to_wake(row)

    def get_wake_by_input_id(self, input_id: str) -> DiscussionWakeRecord | None:
        ws = current_workspace_id()
        with self._session("get_wake_by_input_id") as session:
            row = session.scalar(
                select(SqlDiscussionWake).where(
                    SqlDiscussionWake.workspace_id == ws,
                    SqlDiscussionWake.input_id == input_id,
                )
            )
            return None if row is None else _row_to_wake(row)

    def get_live_wake_for_session(self, session_id: str) -> DiscussionWakeRecord | None:
        ws = current_workspace_id()
        norm_sid = _norm_uuid(session_id)
        with self._session("get_live_wake_for_session") as session:
            row = session.scalar(
                select(SqlDiscussionWake)
                .where(
                    SqlDiscussionWake.workspace_id == ws,
                    SqlDiscussionWake.session_id == norm_sid,
                    SqlDiscussionWake.state == int(WakeState.LIVE),
                )
                .order_by(SqlDiscussionWake.wake_id.asc())
                .limit(1)
            )
            return None if row is None else _row_to_wake(row)

    def list_wakes(
        self,
        discussion_id: str,
        *,
        limit: int = 50,
        after: str | None = None,
    ) -> PagedResult[DiscussionWakeRecord]:
        ws = current_workspace_id()
        norm_did = _norm_uuid(discussion_id)
        decoded = _decode_cursor(after)
        capped = max(1, min(limit, _DEFAULT_BATCH_LIMIT))
        with self._session("list_wakes") as session:
            stmt = select(SqlDiscussionWake).where(
                SqlDiscussionWake.workspace_id == ws,
                SqlDiscussionWake.discussion_id == norm_did,
            )
            if decoded is not None:
                stmt = stmt.where(
                    keyset_after(
                        self._dialect_name,
                        (SqlDiscussionWake.created_at, SqlDiscussionWake.wake_id),
                        (int(decoded[0]), _norm_uuid(str(decoded[1]))),
                    )
                )
            rows = list(
                session.scalars(
                    stmt.order_by(
                        SqlDiscussionWake.created_at.asc(), SqlDiscussionWake.wake_id.asc()
                    ).limit(capped + 1)
                ).all()
            )
        has_more = len(rows) > capped
        page = rows[:capped]
        next_cur = (
            _encode_cursor((page[-1].created_at, page[-1].wake_id)) if has_more and page else None
        )
        return PagedResult(
            items=tuple(_row_to_wake(r) for r in page),
            next_cursor=next_cur,
            has_more=has_more,
        )

    def list_wakes_for_scope(
        self,
        discussion_id: str,
        *,
        round_num: int | None = None,
        turn_phase: WakeTurnPhase | None = None,
        seat_letter: str | None = None,
        states: Sequence[WakeState] | None = None,
        limit: int = _DEFAULT_BATCH_LIMIT,
    ) -> list[DiscussionWakeRecord]:
        """Return bounded wakes filtered by round/phase/seat/state without 200-history cutoff."""
        ws = current_workspace_id()
        norm_did = _norm_uuid(discussion_id)
        capped = max(1, min(limit, _DEFAULT_BATCH_LIMIT))
        with self._session("list_wakes_for_scope") as session:
            stmt = select(SqlDiscussionWake).where(
                SqlDiscussionWake.workspace_id == ws,
                SqlDiscussionWake.discussion_id == norm_did,
            )
            if round_num is not None:
                stmt = stmt.where(SqlDiscussionWake.round == round_num)
            if turn_phase is not None:
                stmt = stmt.where(SqlDiscussionWake.turn_phase == int(turn_phase))
            if seat_letter is not None:
                stmt = stmt.where(SqlDiscussionWake.seat_letter == seat_letter)
            if states:
                stmt = stmt.where(SqlDiscussionWake.state.in_([int(s) for s in states]))
            rows = list(
                session.scalars(
                    stmt.order_by(
                        SqlDiscussionWake.created_at.asc(), SqlDiscussionWake.wake_id.asc()
                    ).limit(capped)
                ).all()
            )
            return [_row_to_wake(r) for r in rows]

    def next_wake_attempt_no(
        self,
        discussion_id: str,
        *,
        seat_letter: str,
        round_num: int,
        turn_phase: WakeTurnPhase,
    ) -> int:
        ws = current_workspace_id()
        norm_did = _norm_uuid(discussion_id)
        with self._session("next_wake_attempt_no") as session:
            max_att = session.scalar(
                select(func.max(SqlDiscussionWake.attempt_no)).where(
                    SqlDiscussionWake.workspace_id == ws,
                    SqlDiscussionWake.discussion_id == norm_did,
                    SqlDiscussionWake.seat_letter == seat_letter,
                    SqlDiscussionWake.round == round_num,
                    SqlDiscussionWake.turn_phase == int(turn_phase),
                )
            )
            return int(max_att or 0) + 1

    # ── Evidence & ArtifactStore two-phase lifecycle ──────────────────────

    def save_evidence(
        self,
        *,
        discussion_id: str,
        starting_session_id: str,
        source_session_id: str,
        kind: str,
        title: str,
        excerpt: str,
        full_text_bytes: bytes,
        redacted: bool,
        source: str,
        host: str,
        by_seat: str,
        round_num: int,
        source_item_id: str,
        source_response_id: str,
        now_ms: int,
    ) -> DiscussionEvidenceRecord:
        """Persist evidence metadata (WRITING), write ArtifactStore blob, then commit."""
        store = self._require_artifact_store()
        ws = current_workspace_id()
        norm_did = _norm_uuid(discussion_id)
        norm_starter = _norm_uuid(starting_session_id)
        norm_src = _norm_uuid(source_session_id)

        title_b = _encode_utf8_capped(title, DISCUSSION_EVIDENCE_TITLE_MAX_BYTES, "evidence.title")
        excerpt_b = _encode_utf8_capped(excerpt, 2_400, "evidence.excerpt")
        source_b = _encode_utf8_capped(
            source, DISCUSSION_EVIDENCE_SOURCE_MAX_BYTES, "evidence.source"
        )
        host_b = _encode_utf8_capped(host, DISCUSSION_EVIDENCE_HOST_MAX_BYTES, "evidence.host")

        def reserve(session: Session) -> DiscussionEvidenceRecord:
            disc = session.get(SqlDiscussion, (ws, norm_did))
            if disc is None or disc.delete_fenced_at is not None:
                raise OmnigentError("Discussion is fenced or missing", code=ErrorCode.NOT_FOUND)
            max_ev = session.scalar(
                select(func.max(SqlDiscussionEvidence.ev_num)).where(
                    SqlDiscussionEvidence.workspace_id == ws,
                    SqlDiscussionEvidence.discussion_id == norm_did,
                )
            )
            ev_num = int(max_ev or 0) + 1
            key = f"discussions/{ws}/{norm_did}/evidence/{uuid.uuid4().hex}"
            row = SqlDiscussionEvidence(
                workspace_id=ws,
                discussion_id=norm_did,
                ev_num=ev_num,
                starting_session_id=norm_starter,
                source_session_id=norm_src,
                kind=kind,
                title=title_b,
                excerpt=excerpt_b,
                full_artifact_key=key,
                artifact_state=int(ArtifactState.WRITING),
                full_byte_len=len(full_text_bytes),
                redacted=redacted,
                source=source_b,
                host=host_b,
                by_seat=by_seat,
                round=round_num,
                source_item_id=source_item_id,
                source_response_id=source_response_id,
                created_at=now_ms,
            )
            session.add(row)
            session.flush()
            return _row_to_evidence(row)

        reserved = run_write_transaction(self._session, "reserve_evidence", reserve)
        store.put(reserved.full_artifact_key, full_text_bytes)

        def commit(session: Session) -> DiscussionEvidenceRecord | None:
            res = session.execute(
                update(SqlDiscussionEvidence)
                .where(
                    SqlDiscussionEvidence.workspace_id == ws,
                    SqlDiscussionEvidence.discussion_id == norm_did,
                    SqlDiscussionEvidence.ev_num == reserved.ev_num,
                    SqlDiscussionEvidence.artifact_state == int(ArtifactState.WRITING),
                )
                .values(artifact_state=int(ArtifactState.COMMITTED))
            )
            if (getattr(res, "rowcount", 0) or 0) != 1:
                return None
            row = session.get(SqlDiscussionEvidence, (ws, norm_did, reserved.ev_num))
            return None if row is None else _row_to_evidence(row)

        committed = run_write_transaction(self._session, "commit_evidence", commit)
        if committed is None:
            store.delete(reserved.full_artifact_key)
            raise OmnigentError(
                "Discussion fenced while committing evidence", code=ErrorCode.CONFLICT
            )
        return committed

    def get_evidence(self, discussion_id: str, ev_num: int) -> DiscussionEvidenceRecord | None:
        ws = current_workspace_id()
        norm_did = _norm_uuid(discussion_id)
        with self._session("get_evidence") as session:
            row = session.get(SqlDiscussionEvidence, (ws, norm_did, ev_num))
            return None if row is None else _row_to_evidence(row)

    def read_evidence_full(self, discussion_id: str, ev_num: int) -> bytes:
        record = self.get_evidence(discussion_id, ev_num)
        if record is None:
            raise OmnigentError("Evidence full text unavailable", code=ErrorCode.NOT_FOUND)
        return self.read_evidence_full_for_record(record)

    def read_evidence_full_for_record(self, record: DiscussionEvidenceRecord) -> bytes:
        """Read ArtifactStore bytes for the already-authorized *record* without re-querying."""
        if record.artifact_state != ArtifactState.COMMITTED:
            raise OmnigentError("Evidence full text unavailable", code=ErrorCode.NOT_FOUND)
        return self._require_artifact_store().get(record.full_artifact_key)

    def list_evidence(
        self,
        discussion_id: str,
        *,
        limit: int = 50,
        after: str | None = None,
    ) -> PagedResult[DiscussionEvidenceRecord]:
        ws = current_workspace_id()
        norm_did = _norm_uuid(discussion_id)
        decoded = _decode_cursor(after)
        capped = max(1, min(limit, _DEFAULT_BATCH_LIMIT))
        with self._session("list_evidence") as session:
            stmt = select(SqlDiscussionEvidence).where(
                SqlDiscussionEvidence.workspace_id == ws,
                SqlDiscussionEvidence.discussion_id == norm_did,
                SqlDiscussionEvidence.artifact_state == int(ArtifactState.COMMITTED),
            )
            if decoded is not None:
                stmt = stmt.where(
                    keyset_after(
                        self._dialect_name,
                        (SqlDiscussionEvidence.ev_num,),
                        (int(decoded[0]),),
                    )
                )
            rows = list(
                session.scalars(
                    stmt.order_by(SqlDiscussionEvidence.ev_num.asc()).limit(capped + 1)
                ).all()
            )
        has_more = len(rows) > capped
        page = rows[:capped]
        next_cur = _encode_cursor((page[-1].ev_num,)) if has_more and page else None
        return PagedResult(
            items=tuple(_row_to_evidence(r) for r in page),
            next_cursor=next_cur,
            has_more=has_more,
        )

    # ── Contributions & late submissions ──────────────────────────────────

    def record_contribution(
        self,
        *,
        discussion_id: str,
        starting_session_id: str,
        seat_letter: str,
        round_num: int,
        wake_id: str,
        turn_token: str,
        stance: Stance,
        text: str,
        cites: Sequence[str],
        ops: Sequence[dict[str, Any]],
        tool_call_refs: Sequence[str],
        now_ms: int,
        seat_next_state: SeatState = SeatState.DONE,
        discussion_updates: dict[str, Any] | None = None,
    ) -> DiscussionContributionRecord:
        """Persist a contribution atomically against its live wake, offloading >8KB text."""
        ws = current_workspace_id()
        norm_did = _norm_uuid(discussion_id)
        norm_starter = _norm_uuid(starting_session_id)
        norm_wid = _norm_uuid(wake_id)
        norm_tok = _norm_uuid(turn_token)
        contrib_id = uuid.uuid4().hex

        raw_text_bytes = text.encode("utf-8")
        needs_artifact = len(raw_text_bytes) > DISCUSSION_CONTRIBUTION_TEXT_MAX_BYTES
        artifact_key = (
            f"discussions/{ws}/{norm_did}/contributions/{contrib_id}" if needs_artifact else None
        )
        inline_bytes = (
            raw_text_bytes[:DISCUSSION_CONTRIBUTION_TEXT_MAX_BYTES]
            if needs_artifact
            else raw_text_bytes
        )
        cites_b = encode_json_bytes(
            list(cites), max_bytes=DISCUSSION_CONTRIBUTION_CITES_MAX_BYTES, label="cites"
        )
        ops_b = encode_json_bytes(
            list(ops), max_bytes=DISCUSSION_CONTRIBUTION_OPS_MAX_BYTES, label="ops"
        )
        refs_b = encode_json_bytes(
            list(tool_call_refs),
            max_bytes=DISCUSSION_CONTRIBUTION_TOOL_REFS_MAX_BYTES,
            label="tool_call_refs",
        )
        if needs_artifact:
            store = self._require_artifact_store()
        else:
            store = self._artifact_store

        encoded_disc_updates = (
            _encode_discussion_updates(discussion_updates, now_ms=now_ms)
            if discussion_updates
            else None
        )

        def write(session: Session) -> DiscussionContributionRecord:
            disc = session.get(SqlDiscussion, (ws, norm_did))
            if disc is None or disc.delete_fenced_at is not None:
                raise OmnigentError("Discussion not found", code=ErrorCode.NOT_FOUND)
            wake = session.get(SqlDiscussionWake, (ws, norm_wid))
            if (
                wake is None
                or wake.discussion_id != norm_did
                or wake.turn_token != norm_tok
                or int(wake.state) != int(WakeState.LIVE)
            ):
                raise OmnigentError("Wake is not live or token mismatch", code=ErrorCode.CONFLICT)

            row = SqlDiscussionContribution(
                workspace_id=ws,
                id=contrib_id,
                discussion_id=norm_did,
                starting_session_id=norm_starter,
                seat_letter=seat_letter,
                round=round_num,
                wake_id=norm_wid,
                turn_token=norm_tok,
                stance=int(stance),
                text_payload=inline_bytes,
                text_artifact_key=artifact_key,
                artifact_state=int(
                    ArtifactState.WRITING if needs_artifact else ArtifactState.NONE
                ),
                cites_payload=cites_b,
                ops_payload=ops_b,
                tool_call_refs_payload=refs_b,
                created_at=now_ms,
            )
            session.add(row)
            wake.state = int(WakeState.SETTLED)
            wake.updated_at = now_ms
            session.execute(
                update(SqlDiscussionSeat)
                .where(
                    SqlDiscussionSeat.workspace_id == ws,
                    SqlDiscussionSeat.discussion_id == norm_did,
                    SqlDiscussionSeat.letter == seat_letter,
                )
                .values(
                    state=int(seat_next_state),
                    owes_round=False,
                    active_wake_id=None,
                    updated_at=now_ms,
                )
            )
            if encoded_disc_updates is not None:
                session.execute(
                    update(SqlDiscussion)
                    .where(SqlDiscussion.workspace_id == ws, SqlDiscussion.id == norm_did)
                    .values(**encoded_disc_updates)
                )
            session.flush()
            return _row_to_contribution(row, artifact_store=None)

        try:
            saved = run_write_transaction(self._session, "record_contribution", write)
        except IntegrityError as exc:
            raise OmnigentError(
                "Duplicate contribution for wake", code=ErrorCode.CONFLICT
            ) from exc

        if needs_artifact and artifact_key is not None and store is not None:
            store.put(artifact_key, raw_text_bytes)

            def commit_text_blob(session: Session) -> bool:
                res = session.execute(
                    update(SqlDiscussionContribution)
                    .where(
                        SqlDiscussionContribution.workspace_id == ws,
                        SqlDiscussionContribution.id == contrib_id,
                        SqlDiscussionContribution.artifact_state == int(ArtifactState.WRITING),
                    )
                    .values(artifact_state=int(ArtifactState.COMMITTED))
                )
                return (getattr(res, "rowcount", 0) or 0) == 1

            if not run_write_transaction(
                self._session, "commit_contribution_artifact", commit_text_blob
            ):
                store.delete(artifact_key)
                raise OmnigentError(
                    "Contribution fenced during artifact commit", code=ErrorCode.CONFLICT
                )
            return DiscussionContributionRecord(
                workspace_id=saved.workspace_id,
                id=saved.id,
                discussion_id=saved.discussion_id,
                starting_session_id=saved.starting_session_id,
                seat_letter=saved.seat_letter,
                round=saved.round,
                wake_id=saved.wake_id,
                turn_token=saved.turn_token,
                stance=saved.stance,
                text=text,
                text_artifact_key=saved.text_artifact_key,
                artifact_state=ArtifactState.COMMITTED,
                cites=saved.cites,
                ops=saved.ops,
                tool_call_refs=saved.tool_call_refs,
                created_at=saved.created_at,
            )
        return saved

    def list_contributions(
        self,
        discussion_id: str,
        *,
        limit: int = 50,
        after: str | None = None,
    ) -> PagedResult[DiscussionContributionRecord]:
        ws = current_workspace_id()
        norm_did = _norm_uuid(discussion_id)
        decoded = _decode_cursor(after)
        capped = max(1, min(limit, _DEFAULT_BATCH_LIMIT))
        with self._session("list_contributions") as session:
            stmt = select(SqlDiscussionContribution).where(
                SqlDiscussionContribution.workspace_id == ws,
                SqlDiscussionContribution.discussion_id == norm_did,
            )
            if decoded is not None:
                stmt = stmt.where(
                    keyset_after(
                        self._dialect_name,
                        (SqlDiscussionContribution.created_at, SqlDiscussionContribution.id),
                        (int(decoded[0]), _norm_uuid(str(decoded[1]))),
                    )
                )
            rows = list(
                session.scalars(
                    stmt.order_by(
                        SqlDiscussionContribution.created_at.asc(),
                        SqlDiscussionContribution.id.asc(),
                    ).limit(capped + 1)
                ).all()
            )
        has_more = len(rows) > capped
        page = rows[:capped]
        next_cur = (
            _encode_cursor((page[-1].created_at, page[-1].id)) if has_more and page else None
        )
        return PagedResult(
            items=tuple(
                _row_to_contribution(r, artifact_store=self._artifact_store) for r in page
            ),
            next_cursor=next_cur,
            has_more=has_more,
        )

    def record_late_submission(
        self,
        *,
        discussion_id: str,
        starting_session_id: str,
        seat_letter: str,
        wake_id: str | None,
        tool_name: str,
        reason: str,
        payload: dict[str, Any],
        now_ms: int,
    ) -> bool:
        """Record bounded late-submission provenance outside immutable contributions."""
        ws = current_workspace_id()
        norm_did = _norm_uuid(discussion_id)
        norm_starter = _norm_uuid(starting_session_id)
        norm_wid = _norm_uuid(wake_id) if wake_id is not None else None
        payload_b = encode_json_bytes(
            payload, max_bytes=DISCUSSION_LATE_PAYLOAD_MAX_BYTES, label="late_payload"
        )
        entry_id = uuid.uuid4().hex

        def write(session: Session) -> bool:
            disc = session.get(SqlDiscussion, (ws, norm_did))
            if disc is None or disc.delete_fenced_at is not None:
                return False
            count = session.scalar(
                select(func.count())
                .select_from(SqlDiscussionLateSubmission)
                .where(
                    SqlDiscussionLateSubmission.workspace_id == ws,
                    SqlDiscussionLateSubmission.discussion_id == norm_did,
                )
            )
            if int(count or 0) >= _MAX_LATE_SUBMISSIONS_PER_DISCUSSION:
                oldest_ids = list(
                    session.scalars(
                        select(SqlDiscussionLateSubmission.id)
                        .where(
                            SqlDiscussionLateSubmission.workspace_id == ws,
                            SqlDiscussionLateSubmission.discussion_id == norm_did,
                        )
                        .order_by(
                            SqlDiscussionLateSubmission.created_at.asc(),
                            SqlDiscussionLateSubmission.id.asc(),
                        )
                        .limit(int(count or 0) - _MAX_LATE_SUBMISSIONS_PER_DISCUSSION + 1)
                    ).all()
                )
                if oldest_ids:
                    session.execute(
                        delete(SqlDiscussionLateSubmission).where(
                            SqlDiscussionLateSubmission.workspace_id == ws,
                            SqlDiscussionLateSubmission.discussion_id == norm_did,
                            SqlDiscussionLateSubmission.id.in_(oldest_ids),
                        )
                    )
            session.add(
                SqlDiscussionLateSubmission(
                    workspace_id=ws,
                    discussion_id=norm_did,
                    id=entry_id,
                    starting_session_id=norm_starter,
                    seat_letter=seat_letter[:8],
                    wake_id=norm_wid,
                    tool_name=tool_name[:64],
                    reason=reason[:128],
                    payload=payload_b,
                    created_at=now_ms,
                )
            )
            return True

        return run_write_transaction(self._session, "record_late_submission", write)

    def list_late_submissions(
        self,
        discussion_id: str,
        *,
        limit: int = 50,
        after: str | None = None,
    ) -> PagedResult[DiscussionLateSubmissionRecord]:
        ws = current_workspace_id()
        norm_did = _norm_uuid(discussion_id)
        decoded = _decode_cursor(after)
        capped = max(1, min(limit, _DEFAULT_BATCH_LIMIT))
        with self._session("list_late_submissions") as session:
            stmt = select(SqlDiscussionLateSubmission).where(
                SqlDiscussionLateSubmission.workspace_id == ws,
                SqlDiscussionLateSubmission.discussion_id == norm_did,
            )
            if decoded is not None:
                stmt = stmt.where(
                    keyset_after(
                        self._dialect_name,
                        (
                            SqlDiscussionLateSubmission.created_at,
                            SqlDiscussionLateSubmission.id,
                        ),
                        (int(decoded[0]), _norm_uuid(str(decoded[1]))),
                    )
                )
            rows = list(
                session.scalars(
                    stmt.order_by(
                        SqlDiscussionLateSubmission.created_at.asc(),
                        SqlDiscussionLateSubmission.id.asc(),
                    ).limit(capped + 1)
                ).all()
            )
        has_more = len(rows) > capped
        page = rows[:capped]
        next_cur = (
            _encode_cursor((page[-1].created_at, page[-1].id)) if has_more and page else None
        )
        return PagedResult(
            items=tuple(_row_to_late(r) for r in page),
            next_cursor=next_cur,
            has_more=has_more,
        )

    # ── Asks ──────────────────────────────────────────────────────────────

    def open_ask(
        self,
        *,
        discussion_id: str,
        starting_session_id: str,
        hit_limits: Iterable[str],
        now_ms: int,
        card_elicitation_id: str | None = None,
        card_expires_at: int | None = None,
    ) -> DiscussionAskRecord:
        ws = current_workspace_id()
        norm_did = _norm_uuid(discussion_id)
        norm_starter = _norm_uuid(starting_session_id)
        ask_id = uuid.uuid4().hex
        mask = hit_limits_to_mask(tuple(hit_limits))

        def write(session: Session) -> DiscussionAskRecord:
            session.execute(
                update(SqlDiscussionAsk)
                .where(
                    SqlDiscussionAsk.workspace_id == ws,
                    SqlDiscussionAsk.discussion_id == norm_did,
                    SqlDiscussionAsk.status == int(AskStatus.OPEN),
                )
                .values(status=int(AskStatus.SUPERSEDED))
            )
            row = SqlDiscussionAsk(
                workspace_id=ws,
                discussion_id=norm_did,
                ask_id=ask_id,
                starting_session_id=norm_starter,
                hit_limits_mask=mask,
                status=int(AskStatus.OPEN),
                card_elicitation_id=card_elicitation_id,
                card_expires_at=card_expires_at,
                answer_choice=None,
                answer_rounds=None,
                answer_minutes=None,
                answered_at=None,
                created_at=now_ms,
            )
            session.add(row)
            session.execute(
                update(SqlDiscussion)
                .where(SqlDiscussion.workspace_id == ws, SqlDiscussion.id == norm_did)
                .values(open_ask_id=ask_id, updated_at=now_ms)
            )
            session.flush()
            return _row_to_ask(row)

        return run_write_transaction(self._session, "open_ask", write)

    def get_ask(self, discussion_id: str, ask_id: str) -> DiscussionAskRecord | None:
        ws = current_workspace_id()
        norm_did = _norm_uuid(discussion_id)
        norm_aid = _norm_uuid(ask_id)
        with self._session("get_ask") as session:
            row = session.get(SqlDiscussionAsk, (ws, norm_did, norm_aid))
            return None if row is None else _row_to_ask(row)

    _UNSET_CARD = object()

    def update_ask_card(
        self,
        *,
        discussion_id: str,
        ask_id: str,
        card_elicitation_id: str | None,
        card_expires_at: int | None,
        expected_card_elicitation_id: Any = _UNSET_CARD,
    ) -> DiscussionAskRecord | None:
        """Attach, renew, or clear the detached card pointer on an open ask via CAS."""
        ws = current_workspace_id()
        norm_did = _norm_uuid(discussion_id)
        norm_aid = _norm_uuid(ask_id)
        unset = self._UNSET_CARD

        def write(session: Session) -> DiscussionAskRecord | None:
            predicates = [
                SqlDiscussionAsk.workspace_id == ws,
                SqlDiscussionAsk.discussion_id == norm_did,
                SqlDiscussionAsk.ask_id == norm_aid,
                SqlDiscussionAsk.status == int(AskStatus.OPEN),
            ]
            if expected_card_elicitation_id is not unset:
                if expected_card_elicitation_id is None:
                    predicates.append(SqlDiscussionAsk.card_elicitation_id.is_(None))
                else:
                    predicates.append(
                        SqlDiscussionAsk.card_elicitation_id == expected_card_elicitation_id
                    )
            res = session.execute(
                update(SqlDiscussionAsk)
                .where(*predicates)
                .values(
                    card_elicitation_id=card_elicitation_id,
                    card_expires_at=card_expires_at,
                )
            )
            if (getattr(res, "rowcount", 0) or 0) != 1:
                return None
            row = session.get(SqlDiscussionAsk, (ws, norm_did, norm_aid))
            return None if row is None else _row_to_ask(row)

        return run_write_transaction(self._session, "update_ask_card", write)

    def record_ask_answer(
        self,
        *,
        discussion_id: str,
        ask_id: str,
        choice: str,
        rounds: int,
        minutes: int,
        now_ms: int,
        discussion_updates: dict[str, Any],
    ) -> tuple[DiscussionAskRecord, DiscussionRecord] | None:
        """Claim an open ask answer once (`status=OPEN -> ANSWERED`) and update discussion."""
        ws = current_workspace_id()
        norm_did = _norm_uuid(discussion_id)
        norm_aid = _norm_uuid(ask_id)
        encoded_updates = _encode_discussion_updates(discussion_updates, now_ms=now_ms)

        def write(session: Session) -> tuple[DiscussionAskRecord, DiscussionRecord] | None:
            res = session.execute(
                update(SqlDiscussionAsk)
                .where(
                    SqlDiscussionAsk.workspace_id == ws,
                    SqlDiscussionAsk.discussion_id == norm_did,
                    SqlDiscussionAsk.ask_id == norm_aid,
                    SqlDiscussionAsk.status == int(AskStatus.OPEN),
                )
                .values(
                    status=int(AskStatus.ANSWERED),
                    answer_choice=choice,
                    answer_rounds=rounds,
                    answer_minutes=minutes,
                    answered_at=now_ms,
                )
            )
            if (getattr(res, "rowcount", 0) or 0) != 1:
                return None
            session.execute(
                update(SqlDiscussion)
                .where(SqlDiscussion.workspace_id == ws, SqlDiscussion.id == norm_did)
                .values(**encoded_updates)
            )
            ask_row = session.get(SqlDiscussionAsk, (ws, norm_did, norm_aid))
            disc_row = session.get(SqlDiscussion, (ws, norm_did))
            if ask_row is None or disc_row is None:
                return None
            return _row_to_ask(ask_row), _row_to_discussion(disc_row)

        return run_write_transaction(self._session, "record_ask_answer", write)

    # ── Focus release obligations & held inputs ───────────────────────────

    def get_release_obligation(self, session_id: str) -> DiscussionReleaseObligationRecord | None:
        ws = current_workspace_id()
        norm_sid = _norm_uuid(session_id)
        with self._session("get_release_obligation") as session:
            row = session.get(SqlDiscussionReleaseObligation, (ws, norm_sid))
            return None if row is None else _row_to_obligation(row)

    def has_unresolved_focus(self, session_id: str) -> bool:
        ws = current_workspace_id()
        norm_sid = _norm_uuid(session_id)
        with self._session("has_unresolved_focus") as session:
            found = session.scalar(
                select(SqlDiscussionReleaseObligation.session_id).where(
                    SqlDiscussionReleaseObligation.workspace_id == ws,
                    SqlDiscussionReleaseObligation.session_id == norm_sid,
                    SqlDiscussionReleaseObligation.focus_state != int(FocusState.OPEN),
                )
            )
            return found is not None

    def list_unresolved_obligations_for_discussions(
        self, discussion_ids: Sequence[str]
    ) -> list[DiscussionReleaseObligationRecord]:
        if not discussion_ids:
            return []
        ws = current_workspace_id()
        norm_dids = [_norm_uuid(did) for did in discussion_ids]
        with self._session("list_unresolved_obligations_for_discussions") as session:
            rows = session.scalars(
                select(SqlDiscussionReleaseObligation).where(
                    SqlDiscussionReleaseObligation.workspace_id == ws,
                    SqlDiscussionReleaseObligation.discussion_id.in_(norm_dids),
                    SqlDiscussionReleaseObligation.focus_state != int(FocusState.OPEN),
                )
            ).all()
            return [_row_to_obligation(r) for r in rows]

    def ensure_release_obligations_for_discussion(
        self, discussion_id: str, *, now_ms: int
    ) -> list[DiscussionReleaseObligationRecord]:
        ws = current_workspace_id()
        norm_did = _norm_uuid(discussion_id)

        def write(session: Session) -> list[DiscussionReleaseObligationRecord]:
            return _ensure_obligations_in_tx(session, ws, norm_did, now_ms=now_ms)

        return run_write_transaction(self._session, "ensure_release_obligations", write)

    def transition_obligation_draining(
        self, session_id: str, *, discussion_id: str | None = None, now_ms: int
    ) -> DiscussionReleaseObligationRecord | None:
        ws = current_workspace_id()
        norm_sid = _norm_uuid(session_id)
        norm_did = _norm_uuid(discussion_id) if discussion_id is not None else None

        def write(session: Session) -> DiscussionReleaseObligationRecord | None:
            row = session.get(SqlDiscussionReleaseObligation, (ws, norm_sid))
            if row is None:
                return None
            if norm_did is not None and row.discussion_id != norm_did:
                return None
            if int(row.focus_state) == int(FocusState.ACTIVE):
                row.focus_state = int(FocusState.DRAINING)
                row.fence_generation = int(row.fence_generation) + 1
                row.label_sync_needed = True
                row.updated_at = now_ms
            session.flush()
            return _row_to_obligation(row)

        return run_write_transaction(self._session, "transition_obligation_draining", write)

    def atomic_open_obligation_if_empty(
        self,
        session_id: str,
        *,
        expected_fence_generation: int,
        now_ms: int,
    ) -> bool:
        """Open focus ONLY from ``DRAINING`` and ONLY if zero incomplete held inputs exist."""
        ws = current_workspace_id()
        norm_sid = _norm_uuid(session_id)

        def write(session: Session) -> bool:
            # Acquire row lock on SqlDiscussionReleaseObligation FIRST so concurrent enqueue
            # cannot interleave between the remaining-row check and the OPEN transition.
            lock_res = session.execute(
                update(SqlDiscussionReleaseObligation)
                .where(
                    SqlDiscussionReleaseObligation.workspace_id == ws,
                    SqlDiscussionReleaseObligation.session_id == norm_sid,
                    SqlDiscussionReleaseObligation.fence_generation == expected_fence_generation,
                    SqlDiscussionReleaseObligation.focus_state == int(FocusState.DRAINING),
                )
                .values(updated_at=now_ms)
            )
            if (getattr(lock_res, "rowcount", 0) or 0) != 1:
                return False
            remaining = session.scalar(
                select(SqlDiscussionHeldInput.seq)
                .where(
                    SqlDiscussionHeldInput.workspace_id == ws,
                    SqlDiscussionHeldInput.session_id == norm_sid,
                    SqlDiscussionHeldInput.replay_state.in_(_INCOMPLETE_REPLAY_STATES),
                )
                .limit(1)
            )
            if remaining is not None:
                return False
            res = session.execute(
                update(SqlDiscussionReleaseObligation)
                .where(
                    SqlDiscussionReleaseObligation.workspace_id == ws,
                    SqlDiscussionReleaseObligation.session_id == norm_sid,
                    SqlDiscussionReleaseObligation.fence_generation == expected_fence_generation,
                    SqlDiscussionReleaseObligation.focus_state == int(FocusState.DRAINING),
                )
                .values(
                    focus_state=int(FocusState.OPEN),
                    label_sync_needed=True,
                    lease_owner=None,
                    lease_until=None,
                    updated_at=now_ms,
                )
            )
            return (getattr(res, "rowcount", 0) or 0) == 1

        return run_write_transaction(self._session, "atomic_open_obligation_if_empty", write)

    def mark_obligation_label_synced(
        self, session_id: str, *, fence_generation: int, now_ms: int
    ) -> bool:
        ws = current_workspace_id()
        norm_sid = _norm_uuid(session_id)

        def write(session: Session) -> bool:
            res = session.execute(
                update(SqlDiscussionReleaseObligation)
                .where(
                    SqlDiscussionReleaseObligation.workspace_id == ws,
                    SqlDiscussionReleaseObligation.session_id == norm_sid,
                    SqlDiscussionReleaseObligation.fence_generation == fence_generation,
                )
                .values(label_sync_needed=False, updated_at=now_ms)
            )
            return (getattr(res, "rowcount", 0) or 0) == 1

        return run_write_transaction(self._session, "mark_obligation_label_synced", write)

    def enqueue_held_input(
        self,
        *,
        session_id: str,
        discussion_id: str,
        input_id: str,
        producer_kind: HeldProducerKind,
        acting_user_id: str | None,
        event_type: str,
        payload_bytes: bytes,
        producer_context: dict[str, Any],
        cancel_generation: int | None,
        now_ms: int,
    ) -> tuple[DiscussionHeldInputRecord, bool]:
        """Enqueue a held input atomically with monotonic ``seq`` (>4KB uses ArtifactStore)."""
        ws = current_workspace_id()
        norm_sid = _norm_uuid(session_id)
        norm_did = _norm_uuid(discussion_id)
        oversize = len(payload_bytes) > DISCUSSION_HELD_INLINE_MAX_BYTES
        artifact_key = f"discussions/{ws}/{norm_sid}/held/{input_id}" if oversize else None
        store = self._require_artifact_store() if oversize else None
        ctx_bytes = encode_json_bytes(
            producer_context,
            max_bytes=DISCUSSION_HELD_PRODUCER_CTX_MAX_BYTES,
            label="producer_context",
        )

        def write(session: Session) -> tuple[DiscussionHeldInputRecord, bool]:
            # Lock the obligation row first (even if already OPEN) so duplicate checks
            # serialize cleanly across concurrent HOLDING -> DRAINING -> OPEN transitions.
            session.execute(
                update(SqlDiscussionReleaseObligation)
                .where(
                    SqlDiscussionReleaseObligation.workspace_id == ws,
                    SqlDiscussionReleaseObligation.session_id == norm_sid,
                )
                .values(updated_at=now_ms)
            )
            existing = session.scalar(
                select(SqlDiscussionHeldInput).where(
                    SqlDiscussionHeldInput.workspace_id == ws,
                    SqlDiscussionHeldInput.session_id == norm_sid,
                    SqlDiscussionHeldInput.input_id == input_id,
                )
            )
            if existing is not None:
                return _row_to_held_input(existing), False

            ob = session.get(SqlDiscussionReleaseObligation, (ws, norm_sid))
            if ob is None or int(ob.focus_state) == int(FocusState.OPEN):
                raise OmnigentError("Session is not under focus fence", code=ErrorCode.CONFLICT)

            max_seq = session.scalar(
                select(func.max(SqlDiscussionHeldInput.seq)).where(
                    SqlDiscussionHeldInput.workspace_id == ws,
                    SqlDiscussionHeldInput.session_id == norm_sid,
                )
            )
            next_seq = max(int(max_seq or 0), int(ob.drain_cursor_seq or 0)) + 1
            row = SqlDiscussionHeldInput(
                workspace_id=ws,
                session_id=norm_sid,
                seq=next_seq,
                input_id=input_id,
                discussion_id=norm_did,
                producer_kind=int(producer_kind),
                acting_user_id=acting_user_id,
                event_type=event_type[:64],
                inline_payload=None if oversize else payload_bytes,
                payload_artifact_key=artifact_key,
                artifact_state=int(ArtifactState.WRITING if oversize else ArtifactState.NONE),
                producer_context=ctx_bytes,
                cancel_generation=cancel_generation,
                replay_state=int(HeldReplayState.HELD),
                replay_attempt_id=None,
                created_at=now_ms,
                settled_at=None,
            )
            session.add(row)
            session.flush()
            return _row_to_held_input(row), True

        record, created = run_write_transaction(self._session, "enqueue_held_input", write)
        if created and oversize and artifact_key is not None and store is not None:
            store.put(artifact_key, payload_bytes)

            def commit_held(session: Session) -> bool:
                res = session.execute(
                    update(SqlDiscussionHeldInput)
                    .where(
                        SqlDiscussionHeldInput.workspace_id == ws,
                        SqlDiscussionHeldInput.session_id == norm_sid,
                        SqlDiscussionHeldInput.seq == record.seq,
                        SqlDiscussionHeldInput.artifact_state == int(ArtifactState.WRITING),
                    )
                    .values(artifact_state=int(ArtifactState.COMMITTED))
                )
                return (getattr(res, "rowcount", 0) or 0) == 1

            if not run_write_transaction(self._session, "commit_held_artifact", commit_held):
                store.delete(artifact_key)
                raise OmnigentError(
                    "Held payload deleted before commit completed", code=ErrorCode.CONFLICT
                )
            record = DiscussionHeldInputRecord(
                workspace_id=record.workspace_id,
                session_id=record.session_id,
                seq=record.seq,
                input_id=record.input_id,
                discussion_id=record.discussion_id,
                producer_kind=record.producer_kind,
                acting_user_id=record.acting_user_id,
                event_type=record.event_type,
                inline_payload=record.inline_payload,
                payload_artifact_key=record.payload_artifact_key,
                artifact_state=ArtifactState.COMMITTED,
                producer_context=record.producer_context,
                cancel_generation=record.cancel_generation,
                replay_state=record.replay_state,
                replay_attempt_id=record.replay_attempt_id,
                created_at=record.created_at,
                settled_at=record.settled_at,
            )
        return record, created

    def read_held_payload(self, record: DiscussionHeldInputRecord) -> bytes:
        if record.inline_payload is not None:
            return record.inline_payload
        if record.payload_artifact_key is None or record.artifact_state != ArtifactState.COMMITTED:
            raise OmnigentError("Held payload artifact unavailable", code=ErrorCode.NOT_FOUND)
        return self._require_artifact_store().get(record.payload_artifact_key)

    def claim_next_held_input(
        self,
        session_id: str,
        *,
        attempt_id: str,
        expected_fence_generation: int,
        now_ms: int,
    ) -> DiscussionHeldInputRecord | None:
        """Head-of-line claim: returns lowest incomplete row ONLY if ``HELD`` and payload ready."""
        ws = current_workspace_id()
        norm_sid = _norm_uuid(session_id)
        norm_attempt = _norm_uuid(attempt_id)

        def write(session: Session) -> DiscussionHeldInputRecord | None:
            lock_res = session.execute(
                update(SqlDiscussionReleaseObligation)
                .where(
                    SqlDiscussionReleaseObligation.workspace_id == ws,
                    SqlDiscussionReleaseObligation.session_id == norm_sid,
                    SqlDiscussionReleaseObligation.focus_state == int(FocusState.DRAINING),
                    SqlDiscussionReleaseObligation.fence_generation == expected_fence_generation,
                )
                .values(updated_at=now_ms)
            )
            if (getattr(lock_res, "rowcount", 0) or 0) != 1:
                return None
            oldest = session.scalar(
                select(SqlDiscussionHeldInput)
                .where(
                    SqlDiscussionHeldInput.workspace_id == ws,
                    SqlDiscussionHeldInput.session_id == norm_sid,
                    SqlDiscussionHeldInput.replay_state.in_(_INCOMPLETE_REPLAY_STATES),
                )
                .order_by(SqlDiscussionHeldInput.seq.asc())
                .limit(1)
            )
            if oldest is None or int(oldest.replay_state) != int(HeldReplayState.HELD):
                return None
            # Oversize held inputs stay unclaimable while ArtifactState.WRITING.
            if oldest.inline_payload is None and int(oldest.artifact_state) != int(
                ArtifactState.COMMITTED
            ):
                return None
            claim_res = session.execute(
                update(SqlDiscussionHeldInput)
                .where(
                    SqlDiscussionHeldInput.workspace_id == ws,
                    SqlDiscussionHeldInput.session_id == norm_sid,
                    SqlDiscussionHeldInput.seq == oldest.seq,
                    SqlDiscussionHeldInput.replay_state == int(HeldReplayState.HELD),
                )
                .values(
                    replay_state=int(HeldReplayState.DISPATCHING),
                    replay_attempt_id=norm_attempt,
                )
            )
            if (getattr(claim_res, "rowcount", 0) or 0) != 1:
                return None
            claimed_row = session.get(SqlDiscussionHeldInput, (ws, norm_sid, oldest.seq))
            return None if claimed_row is None else _row_to_held_input(claimed_row)

        return run_write_transaction(self._session, "claim_next_held_input", write)

    def peek_oldest_incomplete_held_input(
        self, session_id: str
    ) -> DiscussionHeldInputRecord | None:
        ws = current_workspace_id()
        norm_sid = _norm_uuid(session_id)
        with self._session("peek_oldest_incomplete_held_input") as session:
            row = session.scalar(
                select(SqlDiscussionHeldInput)
                .where(
                    SqlDiscussionHeldInput.workspace_id == ws,
                    SqlDiscussionHeldInput.session_id == norm_sid,
                    SqlDiscussionHeldInput.replay_state.in_(_INCOMPLETE_REPLAY_STATES),
                )
                .order_by(SqlDiscussionHeldInput.seq.asc())
                .limit(1)
            )
            return None if row is None else _row_to_held_input(row)

    def settle_held_input(
        self,
        session_id: str,
        *,
        seq: int,
        attempt_id: str,
        new_state: HeldReplayState,
        advance_cursor: bool,
        now_ms: int,
        expected_fence_generation: int | None = None,
    ) -> bool:
        ws = current_workspace_id()
        norm_sid = _norm_uuid(session_id)
        norm_attempt = _norm_uuid(attempt_id)

        def write(session: Session) -> bool:
            ob_conds = [
                SqlDiscussionReleaseObligation.workspace_id == ws,
                SqlDiscussionReleaseObligation.session_id == norm_sid,
                SqlDiscussionReleaseObligation.focus_state == int(FocusState.DRAINING),
            ]
            if expected_fence_generation is not None:
                ob_conds.append(
                    SqlDiscussionReleaseObligation.fence_generation == expected_fence_generation
                )
            ob_res = session.execute(
                update(SqlDiscussionReleaseObligation).where(*ob_conds).values(updated_at=now_ms)
            )
            if (getattr(ob_res, "rowcount", 0) or 0) != 1:
                return False
            settled_at = (
                now_ms
                if new_state in (HeldReplayState.DELIVERED, HeldReplayState.FAILED)
                else None
            )
            res = session.execute(
                update(SqlDiscussionHeldInput)
                .where(
                    SqlDiscussionHeldInput.workspace_id == ws,
                    SqlDiscussionHeldInput.session_id == norm_sid,
                    SqlDiscussionHeldInput.seq == seq,
                    SqlDiscussionHeldInput.replay_attempt_id == norm_attempt,
                    SqlDiscussionHeldInput.replay_state.in_(
                        (int(HeldReplayState.DISPATCHING), int(HeldReplayState.UNCERTAIN))
                    ),
                )
                .values(replay_state=int(new_state), settled_at=settled_at)
            )
            if (getattr(res, "rowcount", 0) or 0) != 1:
                return False
            if advance_cursor and new_state in (HeldReplayState.DELIVERED, HeldReplayState.FAILED):
                session.execute(
                    update(SqlDiscussionReleaseObligation)
                    .where(
                        SqlDiscussionReleaseObligation.workspace_id == ws,
                        SqlDiscussionReleaseObligation.session_id == norm_sid,
                        SqlDiscussionReleaseObligation.drain_cursor_seq < seq,
                    )
                    .values(drain_cursor_seq=seq, updated_at=now_ms)
                )
            return True

        return run_write_transaction(self._session, "settle_held_input", write)

    def list_held_inputs(
        self,
        session_id: str,
        *,
        limit: int = 50,
        after: str | None = None,
    ) -> PagedResult[DiscussionHeldInputRecord]:
        ws = current_workspace_id()
        norm_sid = _norm_uuid(session_id)
        decoded = _decode_cursor(after)
        capped = max(1, min(limit, _DEFAULT_BATCH_LIMIT))
        with self._session("list_held_inputs") as session:
            stmt = select(SqlDiscussionHeldInput).where(
                SqlDiscussionHeldInput.workspace_id == ws,
                SqlDiscussionHeldInput.session_id == norm_sid,
            )
            if decoded is not None:
                stmt = stmt.where(
                    keyset_after(
                        self._dialect_name,
                        (SqlDiscussionHeldInput.seq,),
                        (int(decoded[0]),),
                    )
                )
            rows = list(
                session.scalars(
                    stmt.order_by(SqlDiscussionHeldInput.seq.asc()).limit(capped + 1)
                ).all()
            )
        has_more = len(rows) > capped
        page = rows[:capped]
        next_cur = _encode_cursor((page[-1].seq,)) if has_more and page else None
        return PagedResult(
            items=tuple(_row_to_held_input(r) for r in page),
            next_cursor=next_cur,
            has_more=has_more,
        )

    # ── Cross-workspace sweeps, retention purge & delete fence ────────────

    def sweep_discussions_all_workspaces(
        self,
        *,
        statuses: Sequence[DiscussionStatus],
        limit: int = _DEFAULT_BATCH_LIMIT,
        after: str | None = None,
    ) -> PagedResult[tuple[int, str]]:
        """Cursor-paginated sweep across all workspaces using ``ix_discussions_sweep``."""
        status_codes = tuple(sorted(int(s) for s in statuses))
        decoded = _decode_cursor(after)
        capped = max(1, min(limit, _DEFAULT_BATCH_LIMIT))
        with self._session("sweep_discussions_all_workspaces") as session:
            stmt = select(
                SqlDiscussion.status,
                SqlDiscussion.workspace_id,
                SqlDiscussion.id,
            ).where(SqlDiscussion.status.in_(status_codes))
            if decoded is not None:
                stmt = stmt.where(
                    keyset_after(
                        self._dialect_name,
                        (SqlDiscussion.status, SqlDiscussion.workspace_id, SqlDiscussion.id),
                        (int(decoded[0]), int(decoded[1]), _norm_uuid(str(decoded[2]))),
                    )
                )
            rows = list(
                session.execute(
                    stmt.order_by(
                        SqlDiscussion.status.asc(),
                        SqlDiscussion.workspace_id.asc(),
                        SqlDiscussion.id.asc(),
                    ).limit(capped + 1)
                ).all()
            )
        has_more = len(rows) > capped
        page = rows[:capped]
        next_cur = (
            _encode_cursor((int(page[-1][0]), int(page[-1][1]), str(page[-1][2])))
            if has_more and page
            else None
        )
        return PagedResult(
            items=tuple((int(r[1]), str(r[2])) for r in page),
            next_cursor=next_cur,
            has_more=has_more,
        )

    def sweep_release_obligations_all_workspaces(
        self,
        *,
        focus_states: Sequence[FocusState],
        limit: int = _DEFAULT_BATCH_LIMIT,
        after: str | None = None,
    ) -> PagedResult[tuple[int, str]]:
        """Cursor-paginated cross-workspace sweep over release obligations."""
        state_codes = tuple(sorted(int(s) for s in focus_states))
        decoded = _decode_cursor(after)
        capped = max(1, min(limit, _DEFAULT_BATCH_LIMIT))
        with self._session("sweep_release_obligations_all_workspaces") as session:
            stmt = select(
                SqlDiscussionReleaseObligation.focus_state,
                SqlDiscussionReleaseObligation.workspace_id,
                SqlDiscussionReleaseObligation.session_id,
            ).where(SqlDiscussionReleaseObligation.focus_state.in_(state_codes))
            if decoded is not None:
                stmt = stmt.where(
                    keyset_after(
                        self._dialect_name,
                        (
                            SqlDiscussionReleaseObligation.focus_state,
                            SqlDiscussionReleaseObligation.workspace_id,
                            SqlDiscussionReleaseObligation.session_id,
                        ),
                        (int(decoded[0]), int(decoded[1]), _norm_uuid(str(decoded[2]))),
                    )
                )
            rows = list(
                session.execute(
                    stmt.order_by(
                        SqlDiscussionReleaseObligation.focus_state.asc(),
                        SqlDiscussionReleaseObligation.workspace_id.asc(),
                        SqlDiscussionReleaseObligation.session_id.asc(),
                    ).limit(capped + 1)
                ).all()
            )
        has_more = len(rows) > capped
        page = rows[:capped]
        next_cur = (
            _encode_cursor((int(page[-1][0]), int(page[-1][1]), str(page[-1][2])))
            if has_more and page
            else None
        )
        return PagedResult(
            items=tuple((int(r[1]), str(r[2])) for r in page),
            next_cursor=next_cur,
            has_more=has_more,
        )

    def fence_and_purge_discussion(
        self,
        discussion_id: str,
        *,
        batch_limit: int = _DEFAULT_BATCH_LIMIT,
        now_ms: int,
    ) -> bool:
        """Set ``delete_fenced_at``, wait for release & writers, then clean blobs & rows."""
        ws = current_workspace_id()
        norm_did = _norm_uuid(discussion_id)
        capped = max(1, min(batch_limit, _DEFAULT_BATCH_LIMIT))

        def fence_and_check_ready(session: Session) -> tuple[bool, bool]:
            res = session.execute(
                update(SqlDiscussion)
                .where(
                    SqlDiscussion.workspace_id == ws,
                    SqlDiscussion.id == norm_did,
                )
                .values(
                    delete_fenced_at=func.coalesce(SqlDiscussion.delete_fenced_at, now_ms),
                    updated_at=now_ms,
                )
            )
            if (getattr(res, "rowcount", 0) or 0) != 1:
                return False, False
            unresolved_ob = session.scalar(
                select(SqlDiscussionReleaseObligation.session_id)
                .where(
                    SqlDiscussionReleaseObligation.workspace_id == ws,
                    SqlDiscussionReleaseObligation.discussion_id == norm_did,
                    SqlDiscussionReleaseObligation.focus_state != int(FocusState.OPEN),
                )
                .limit(1)
            )
            writing_ev = session.scalar(
                select(SqlDiscussionEvidence.ev_num)
                .where(
                    SqlDiscussionEvidence.workspace_id == ws,
                    SqlDiscussionEvidence.discussion_id == norm_did,
                    SqlDiscussionEvidence.artifact_state == int(ArtifactState.WRITING),
                )
                .limit(1)
            )
            writing_contrib = session.scalar(
                select(SqlDiscussionContribution.id)
                .where(
                    SqlDiscussionContribution.workspace_id == ws,
                    SqlDiscussionContribution.discussion_id == norm_did,
                    SqlDiscussionContribution.artifact_state == int(ArtifactState.WRITING),
                )
                .limit(1)
            )
            if unresolved_ob is not None or writing_ev is not None or writing_contrib is not None:
                return True, False
            session.execute(
                delete(SqlDiscussionActiveStarter).where(
                    SqlDiscussionActiveStarter.workspace_id == ws,
                    SqlDiscussionActiveStarter.discussion_id == norm_did,
                )
            )
            session.execute(
                delete(SqlDiscussionActiveSeat).where(
                    SqlDiscussionActiveSeat.workspace_id == ws,
                    SqlDiscussionActiveSeat.discussion_id == norm_did,
                )
            )
            return True, True

        exists, ready_to_purge = run_write_transaction(
            self._session, "fence_discussion_delete", fence_and_check_ready
        )
        if not exists or not ready_to_purge:
            return False

        # Clean evidence rows + ArtifactStore blobs in bounded batches.
        while True:
            ev_keys = self._mark_and_collect_evidence_keys_for_delete(ws, norm_did, capped)
            if not ev_keys:
                break
            if self._artifact_store is not None:
                for _ev_num, key in ev_keys:
                    self._artifact_store.delete(key)
            self._delete_evidence_batch(ws, norm_did, [ev for ev, _ in ev_keys])

        # Clean contribution artifact blobs + rows in bounded batches.
        while True:
            contrib_batch = self._mark_and_collect_contrib_for_delete(ws, norm_did, capped)
            if not contrib_batch:
                break
            if self._artifact_store is not None:
                for _cid, key in contrib_batch:
                    if key is not None:
                        self._artifact_store.delete(key)
            self._delete_contrib_batch(ws, [cid for cid, _ in contrib_batch])

        # Clean remaining child tables in bounded batches; note discussion_held_inputs
        # are NEVER touched by discussion delete while their session obligation != OPEN.
        for model, key_col in (
            (SqlDiscussionWake, SqlDiscussionWake.wake_id),
            (SqlDiscussionAsk, SqlDiscussionAsk.ask_id),
            (SqlDiscussionLateSubmission, SqlDiscussionLateSubmission.id),
            (SqlDiscussionSeat, SqlDiscussionSeat.letter),
        ):
            while self._delete_discussion_child_batch(ws, norm_did, model, key_col, capped) > 0:
                pass

        def delete_parent(session: Session) -> bool:
            res = session.execute(
                delete(SqlDiscussion).where(
                    SqlDiscussion.workspace_id == ws,
                    SqlDiscussion.id == norm_did,
                )
            )
            return (getattr(res, "rowcount", 0) or 0) == 1

        run_write_transaction(self._session, "delete_discussion_row", delete_parent)
        return True

    def purge_settled_held_inputs(
        self,
        *,
        settled_before_ms: int,
        batch_limit: int = _DEFAULT_BATCH_LIMIT,
    ) -> int:
        """Delete settled held inputs past TTL via bounded index seeks on purge index."""
        ws = current_workspace_id()
        capped = max(1, min(batch_limit, _DEFAULT_BATCH_LIMIT))
        settled_states = (int(HeldReplayState.DELIVERED), int(HeldReplayState.FAILED))
        total_deleted = 0

        for state_code in settled_states:
            cursor: tuple[int, str, int] | None = None
            while True:

                def mark_candidates(
                    session: Session,
                    st_code: int = state_code,
                    after: tuple[int, str, int] | None = cursor,
                ) -> tuple[list[tuple[str, int, str | None]], tuple[int, str, int] | None, bool]:
                    stmt = select(
                        SqlDiscussionHeldInput.settled_at,
                        SqlDiscussionHeldInput.session_id,
                        SqlDiscussionHeldInput.seq,
                        SqlDiscussionHeldInput.payload_artifact_key,
                    ).where(
                        SqlDiscussionHeldInput.workspace_id == ws,
                        SqlDiscussionHeldInput.replay_state == st_code,
                        SqlDiscussionHeldInput.settled_at.is_not(None),
                        SqlDiscussionHeldInput.settled_at <= settled_before_ms,
                    )
                    if after is not None:
                        stmt = stmt.where(
                            keyset_after(
                                self._dialect_name,
                                (
                                    SqlDiscussionHeldInput.settled_at,
                                    SqlDiscussionHeldInput.session_id,
                                    SqlDiscussionHeldInput.seq,
                                ),
                                (after[0], _norm_uuid(after[1]), after[2]),
                            )
                        )
                    rows = list(
                        session.execute(
                            stmt.order_by(
                                SqlDiscussionHeldInput.settled_at.asc(),
                                SqlDiscussionHeldInput.session_id.asc(),
                                SqlDiscussionHeldInput.seq.asc(),
                            ).limit(capped + 1)
                        ).all()
                    )
                    has_more = len(rows) > capped
                    page = rows[:capped]
                    if not page:
                        return [], None, False
                    last_row = page[-1]
                    next_cursor = (int(last_row[0]), str(last_row[1]), int(last_row[2]))

                    open_sids: set[str] = set()
                    for sid in sorted({str(r[1]) for r in page}):
                        ob = session.get(
                            SqlDiscussionReleaseObligation,
                            (ws, sid),
                            with_for_update=True,
                        )
                        if ob is None or int(ob.focus_state) == int(FocusState.OPEN):
                            open_sids.add(sid)

                    selected: list[tuple[str, int, str | None]] = []
                    for _sat, sid, seq, key in page:
                        sid_s = str(sid)
                        if sid_s not in open_sids:
                            continue
                        seq_i = int(seq)
                        if key is not None:
                            session.execute(
                                update(SqlDiscussionHeldInput)
                                .where(
                                    SqlDiscussionHeldInput.workspace_id == ws,
                                    SqlDiscussionHeldInput.session_id == sid_s,
                                    SqlDiscussionHeldInput.seq == seq_i,
                                    SqlDiscussionHeldInput.artifact_state
                                    != int(ArtifactState.WRITING),
                                )
                                .values(artifact_state=int(ArtifactState.DELETING))
                            )
                        selected.append((sid_s, seq_i, key))
                    return selected, next_cursor, has_more

                candidates, next_cursor, has_more = run_write_transaction(
                    self._session, "mark_purge_held_inputs", mark_candidates
                )
                if candidates:
                    if self._artifact_store is not None:
                        for _sid, _seq, key in candidates:
                            if key is not None:
                                self._artifact_store.delete(key)

                    def delete_rows(
                        session: Session,
                        st_code: int = state_code,
                        rows_to_delete: list[tuple[str, int, str | None]] = candidates,
                    ) -> int:
                        open_sids: set[str] = set()
                        for sid in sorted({r[0] for r in rows_to_delete}):
                            ob = session.get(
                                SqlDiscussionReleaseObligation,
                                (ws, sid),
                                with_for_update=True,
                            )
                            if ob is None or int(ob.focus_state) == int(FocusState.OPEN):
                                open_sids.add(sid)
                        deleted = 0
                        for sid, seq, _key in rows_to_delete:
                            if sid not in open_sids:
                                continue
                            res = session.execute(
                                delete(SqlDiscussionHeldInput).where(
                                    SqlDiscussionHeldInput.workspace_id == ws,
                                    SqlDiscussionHeldInput.session_id == sid,
                                    SqlDiscussionHeldInput.seq == seq,
                                    SqlDiscussionHeldInput.replay_state == st_code,
                                )
                            )
                            deleted += getattr(res, "rowcount", 0) or 0
                        return deleted

                    total_deleted += run_write_transaction(
                        self._session, "purge_held_inputs", delete_rows
                    )
                if not has_more or next_cursor is None:
                    break
                cursor = next_cursor
        return total_deleted

    def reclaim_stale_writing_artifacts(
        self,
        *,
        older_than_ms: int,
        batch_limit: int = _DEFAULT_BATCH_LIMIT,
    ) -> int:
        """Reclaim crashed WRITING and stranded DELETING artifacts across all three tables."""
        ws = current_workspace_id()
        capped = max(1, min(batch_limit, _DEFAULT_BATCH_LIMIT))
        reclaimed = 0

        # 1. Evidence: tombstones keep ev_num non-reused across crashes; resume DELETING.
        def mark_ev(
            session: Session,
        ) -> tuple[list[tuple[str, int, str]], list[tuple[str, int, str]]]:
            writing = [
                (str(r[0]), int(r[1]), str(r[2]))
                for r in session.execute(
                    select(
                        SqlDiscussionEvidence.discussion_id,
                        SqlDiscussionEvidence.ev_num,
                        SqlDiscussionEvidence.full_artifact_key,
                    )
                    .where(
                        SqlDiscussionEvidence.workspace_id == ws,
                        SqlDiscussionEvidence.artifact_state == int(ArtifactState.WRITING),
                        SqlDiscussionEvidence.created_at <= older_than_ms,
                    )
                    .order_by(
                        SqlDiscussionEvidence.discussion_id.asc(),
                        SqlDiscussionEvidence.ev_num.asc(),
                    )
                    .limit(capped)
                ).all()
            ]
            marked: dict[tuple[str, int], str] = {}
            for did, ev_num, key in writing:
                res = session.execute(
                    update(SqlDiscussionEvidence)
                    .where(
                        SqlDiscussionEvidence.workspace_id == ws,
                        SqlDiscussionEvidence.discussion_id == did,
                        SqlDiscussionEvidence.ev_num == ev_num,
                        SqlDiscussionEvidence.artifact_state == int(ArtifactState.WRITING),
                    )
                    .values(artifact_state=int(ArtifactState.RECLAIMING_WRITING))
                )
                if (getattr(res, "rowcount", 0) or 0) == 1:
                    marked[(did, ev_num)] = key
            for r in session.execute(
                select(
                    SqlDiscussionEvidence.discussion_id,
                    SqlDiscussionEvidence.ev_num,
                    SqlDiscussionEvidence.full_artifact_key,
                )
                .where(
                    SqlDiscussionEvidence.workspace_id == ws,
                    SqlDiscussionEvidence.artifact_state == int(ArtifactState.RECLAIMING_WRITING),
                )
                .order_by(
                    SqlDiscussionEvidence.discussion_id.asc(),
                    SqlDiscussionEvidence.ev_num.asc(),
                )
                .limit(capped)
            ).all():
                marked.setdefault((str(r[0]), int(r[1])), str(r[2]))
            reclaiming = [(did, ev_num, key) for (did, ev_num), key in marked.items()]
            deleting = [
                (str(r[0]), int(r[1]), str(r[2]))
                for r in session.execute(
                    select(
                        SqlDiscussionEvidence.discussion_id,
                        SqlDiscussionEvidence.ev_num,
                        SqlDiscussionEvidence.full_artifact_key,
                    )
                    .where(
                        SqlDiscussionEvidence.workspace_id == ws,
                        SqlDiscussionEvidence.artifact_state == int(ArtifactState.DELETING),
                    )
                    .order_by(
                        SqlDiscussionEvidence.discussion_id.asc(),
                        SqlDiscussionEvidence.ev_num.asc(),
                    )
                    .limit(capped)
                ).all()
            ]
            return reclaiming, deleting

        ev_reclaiming, ev_deleting = run_write_transaction(
            self._session, "mark_stale_writing_evidence", mark_ev
        )
        if self._artifact_store is not None:
            for _did, _ev, key in ev_reclaiming + ev_deleting:
                self._artifact_store.delete(key)

        if ev_reclaiming or ev_deleting:

            def finish_ev(session: Session) -> int:
                cnt = 0
                for did, ev_num, _ in ev_reclaiming:
                    # Keep tombstoned row (NONE) so MAX(ev_num) never reuses E<n>.
                    res = session.execute(
                        update(SqlDiscussionEvidence)
                        .where(
                            SqlDiscussionEvidence.workspace_id == ws,
                            SqlDiscussionEvidence.discussion_id == did,
                            SqlDiscussionEvidence.ev_num == ev_num,
                            SqlDiscussionEvidence.artifact_state
                            == int(ArtifactState.RECLAIMING_WRITING),
                        )
                        .values(
                            artifact_state=int(ArtifactState.NONE),
                            excerpt=b"",
                            full_byte_len=0,
                        )
                    )
                    cnt += getattr(res, "rowcount", 0) or 0
                for did, ev_num, _ in ev_deleting:
                    res = session.execute(
                        delete(SqlDiscussionEvidence).where(
                            SqlDiscussionEvidence.workspace_id == ws,
                            SqlDiscussionEvidence.discussion_id == did,
                            SqlDiscussionEvidence.ev_num == ev_num,
                            SqlDiscussionEvidence.artifact_state == int(ArtifactState.DELETING),
                        )
                    )
                    cnt += getattr(res, "rowcount", 0) or 0
                return cnt

            reclaimed += run_write_transaction(
                self._session, "reclaim_stale_writing_evidence", finish_ev
            )

        # 2. Held inputs: mark crashed WRITING as FAILED + tombstoned, resume stranded DELETING.
        def mark_held(
            session: Session,
        ) -> tuple[list[tuple[str, int, str | None]], list[tuple[str, int, str | None]]]:
            writing = [
                (str(r[0]), int(r[1]), r[2])
                for r in session.execute(
                    select(
                        SqlDiscussionHeldInput.session_id,
                        SqlDiscussionHeldInput.seq,
                        SqlDiscussionHeldInput.payload_artifact_key,
                    )
                    .where(
                        SqlDiscussionHeldInput.workspace_id == ws,
                        SqlDiscussionHeldInput.artifact_state == int(ArtifactState.WRITING),
                        SqlDiscussionHeldInput.created_at <= older_than_ms,
                    )
                    .limit(capped)
                ).all()
            ]
            marked: dict[tuple[str, int], str | None] = {}
            for sid, seq, key in writing:
                res = session.execute(
                    update(SqlDiscussionHeldInput)
                    .where(
                        SqlDiscussionHeldInput.workspace_id == ws,
                        SqlDiscussionHeldInput.session_id == sid,
                        SqlDiscussionHeldInput.seq == seq,
                        SqlDiscussionHeldInput.artifact_state == int(ArtifactState.WRITING),
                    )
                    .values(artifact_state=int(ArtifactState.RECLAIMING_WRITING))
                )
                if (getattr(res, "rowcount", 0) or 0) == 1:
                    marked[(sid, seq)] = key
            for r in session.execute(
                select(
                    SqlDiscussionHeldInput.session_id,
                    SqlDiscussionHeldInput.seq,
                    SqlDiscussionHeldInput.payload_artifact_key,
                )
                .where(
                    SqlDiscussionHeldInput.workspace_id == ws,
                    SqlDiscussionHeldInput.artifact_state == int(ArtifactState.RECLAIMING_WRITING),
                )
                .limit(capped)
            ).all():
                marked.setdefault((str(r[0]), int(r[1])), r[2])
            reclaiming = [(sid, seq, key) for (sid, seq), key in marked.items()]
            deleting = [
                (str(r[0]), int(r[1]), r[2])
                for r in session.execute(
                    select(
                        SqlDiscussionHeldInput.session_id,
                        SqlDiscussionHeldInput.seq,
                        SqlDiscussionHeldInput.payload_artifact_key,
                    )
                    .where(
                        SqlDiscussionHeldInput.workspace_id == ws,
                        SqlDiscussionHeldInput.artifact_state == int(ArtifactState.DELETING),
                    )
                    .limit(capped)
                ).all()
            ]
            return reclaiming, deleting

        h_reclaiming, h_deleting = run_write_transaction(
            self._session, "mark_stale_held_artifacts", mark_held
        )
        if self._artifact_store is not None:
            for _sid, _seq, key in h_reclaiming + h_deleting:
                if key is not None:
                    self._artifact_store.delete(key)
        if h_reclaiming or h_deleting:

            def finish_held(session: Session) -> int:
                cnt = 0
                for sid, seq, _ in h_reclaiming:
                    res = session.execute(
                        update(SqlDiscussionHeldInput)
                        .where(
                            SqlDiscussionHeldInput.workspace_id == ws,
                            SqlDiscussionHeldInput.session_id == sid,
                            SqlDiscussionHeldInput.seq == seq,
                            SqlDiscussionHeldInput.artifact_state
                            == int(ArtifactState.RECLAIMING_WRITING),
                        )
                        .values(
                            artifact_state=int(ArtifactState.NONE),
                            payload_artifact_key=None,
                            replay_state=int(HeldReplayState.FAILED),
                            settled_at=older_than_ms,
                        )
                    )
                    cnt += getattr(res, "rowcount", 0) or 0
                for sid, seq, _ in h_deleting:
                    res = session.execute(
                        delete(SqlDiscussionHeldInput).where(
                            SqlDiscussionHeldInput.workspace_id == ws,
                            SqlDiscussionHeldInput.session_id == sid,
                            SqlDiscussionHeldInput.seq == seq,
                            SqlDiscussionHeldInput.artifact_state == int(ArtifactState.DELETING),
                        )
                    )
                    cnt += getattr(res, "rowcount", 0) or 0
                return cnt

            reclaimed += run_write_transaction(
                self._session, "reclaim_stale_held_artifacts", finish_held
            )

        # 3. Contributions: reclaim crashed WRITING blobs (keep inline text) and finish DELETING.
        def mark_contrib(
            session: Session,
        ) -> tuple[list[tuple[str, str | None]], list[tuple[str, str | None]]]:
            writing = [
                (str(r[0]), r[1])
                for r in session.execute(
                    select(
                        SqlDiscussionContribution.id,
                        SqlDiscussionContribution.text_artifact_key,
                    )
                    .where(
                        SqlDiscussionContribution.workspace_id == ws,
                        SqlDiscussionContribution.artifact_state == int(ArtifactState.WRITING),
                        SqlDiscussionContribution.created_at <= older_than_ms,
                    )
                    .limit(capped)
                ).all()
            ]
            marked: dict[str, str | None] = {}
            for cid, key in writing:
                res = session.execute(
                    update(SqlDiscussionContribution)
                    .where(
                        SqlDiscussionContribution.workspace_id == ws,
                        SqlDiscussionContribution.id == cid,
                        SqlDiscussionContribution.artifact_state == int(ArtifactState.WRITING),
                    )
                    .values(artifact_state=int(ArtifactState.RECLAIMING_WRITING))
                )
                if (getattr(res, "rowcount", 0) or 0) == 1:
                    marked[cid] = key
            for r in session.execute(
                select(
                    SqlDiscussionContribution.id,
                    SqlDiscussionContribution.text_artifact_key,
                )
                .where(
                    SqlDiscussionContribution.workspace_id == ws,
                    SqlDiscussionContribution.artifact_state
                    == int(ArtifactState.RECLAIMING_WRITING),
                )
                .limit(capped)
            ).all():
                marked.setdefault(str(r[0]), r[1])
            reclaiming = list(marked.items())
            deleting = [
                (str(r[0]), r[1])
                for r in session.execute(
                    select(
                        SqlDiscussionContribution.id,
                        SqlDiscussionContribution.text_artifact_key,
                    )
                    .where(
                        SqlDiscussionContribution.workspace_id == ws,
                        SqlDiscussionContribution.artifact_state == int(ArtifactState.DELETING),
                    )
                    .limit(capped)
                ).all()
            ]
            return reclaiming, deleting

        c_reclaiming, c_deleting = run_write_transaction(
            self._session, "mark_stale_contrib_artifacts", mark_contrib
        )
        if self._artifact_store is not None:
            for _cid, key in c_reclaiming + c_deleting:
                if key is not None:
                    self._artifact_store.delete(key)
        if c_reclaiming or c_deleting:

            def finish_contrib(session: Session) -> int:
                cnt = 0
                for cid, _ in c_reclaiming:
                    res = session.execute(
                        update(SqlDiscussionContribution)
                        .where(
                            SqlDiscussionContribution.workspace_id == ws,
                            SqlDiscussionContribution.id == cid,
                            SqlDiscussionContribution.artifact_state
                            == int(ArtifactState.RECLAIMING_WRITING),
                        )
                        .values(
                            artifact_state=int(ArtifactState.NONE),
                            text_artifact_key=None,
                        )
                    )
                    cnt += getattr(res, "rowcount", 0) or 0
                for cid, _ in c_deleting:
                    res = session.execute(
                        delete(SqlDiscussionContribution).where(
                            SqlDiscussionContribution.workspace_id == ws,
                            SqlDiscussionContribution.id == cid,
                            SqlDiscussionContribution.artifact_state
                            == int(ArtifactState.DELETING),
                        )
                    )
                    cnt += getattr(res, "rowcount", 0) or 0
                return cnt

            reclaimed += run_write_transaction(
                self._session, "reclaim_stale_contrib_artifacts", finish_contrib
            )

        return reclaimed

    def _mark_and_collect_evidence_keys_for_delete(
        self, ws: int, norm_did: str, limit: int
    ) -> list[tuple[int, str]]:
        def write(session: Session) -> list[tuple[int, str]]:
            rows = session.execute(
                select(SqlDiscussionEvidence.ev_num, SqlDiscussionEvidence.full_artifact_key)
                .where(
                    SqlDiscussionEvidence.workspace_id == ws,
                    SqlDiscussionEvidence.discussion_id == norm_did,
                )
                .order_by(SqlDiscussionEvidence.ev_num.asc())
                .limit(limit)
            ).all()
            out = [(int(r[0]), str(r[1])) for r in rows]
            if out:
                session.execute(
                    update(SqlDiscussionEvidence)
                    .where(
                        SqlDiscussionEvidence.workspace_id == ws,
                        SqlDiscussionEvidence.discussion_id == norm_did,
                        SqlDiscussionEvidence.ev_num.in_([ev for ev, _ in out]),
                    )
                    .values(artifact_state=int(ArtifactState.DELETING))
                )
            return out

        return run_write_transaction(self._session, "mark_evidence_deleting", write)

    def _delete_evidence_batch(self, ws: int, norm_did: str, ev_nums: list[int]) -> None:
        def write(session: Session) -> None:
            session.execute(
                delete(SqlDiscussionEvidence).where(
                    SqlDiscussionEvidence.workspace_id == ws,
                    SqlDiscussionEvidence.discussion_id == norm_did,
                    SqlDiscussionEvidence.ev_num.in_(ev_nums),
                )
            )

        run_write_transaction(self._session, "delete_evidence_batch", write)

    def _mark_and_collect_contrib_for_delete(
        self, ws: int, norm_did: str, limit: int
    ) -> list[tuple[str, str | None]]:
        def write(session: Session) -> list[tuple[str, str | None]]:
            rows = session.execute(
                select(
                    SqlDiscussionContribution.id,
                    SqlDiscussionContribution.text_artifact_key,
                )
                .where(
                    SqlDiscussionContribution.workspace_id == ws,
                    SqlDiscussionContribution.discussion_id == norm_did,
                )
                .order_by(SqlDiscussionContribution.id.asc())
                .limit(limit)
            ).all()
            out = [(str(r[0]), r[1]) for r in rows]
            artifact_ids = [cid for cid, key in out if key is not None]
            if artifact_ids:
                session.execute(
                    update(SqlDiscussionContribution)
                    .where(
                        SqlDiscussionContribution.workspace_id == ws,
                        SqlDiscussionContribution.id.in_(artifact_ids),
                    )
                    .values(artifact_state=int(ArtifactState.DELETING))
                )
            return out

        return run_write_transaction(self._session, "mark_contrib_deleting", write)

    def _delete_contrib_batch(self, ws: int, contrib_ids: list[str]) -> None:
        def write(session: Session) -> None:
            session.execute(
                delete(SqlDiscussionContribution).where(
                    SqlDiscussionContribution.workspace_id == ws,
                    SqlDiscussionContribution.id.in_(contrib_ids),
                )
            )

        run_write_transaction(self._session, "delete_contrib_batch", write)

    def _delete_discussion_child_batch(
        self, ws: int, norm_did: str, model: Any, key_col: Any, limit: int
    ) -> int:
        def write(session: Session) -> int:
            keys = list(
                session.scalars(
                    select(key_col)
                    .where(
                        model.workspace_id == ws,
                        model.discussion_id == norm_did,
                    )
                    .order_by(key_col.asc())
                    .limit(limit)
                ).all()
            )
            if not keys:
                return 0
            res = session.execute(
                delete(model).where(
                    model.workspace_id == ws,
                    model.discussion_id == norm_did,
                    key_col.in_(keys),
                )
            )
            return getattr(res, "rowcount", 0) or 0

        return run_write_transaction(self._session, f"delete_{model.__tablename__}_batch", write)


def _ensure_obligations_in_tx(
    session: Session, ws: int, norm_did: str, *, now_ms: int
) -> list[DiscussionReleaseObligationRecord]:
    seats = session.scalars(
        select(SqlDiscussionSeat).where(
            SqlDiscussionSeat.workspace_id == ws,
            SqlDiscussionSeat.discussion_id == norm_did,
        )
    ).all()
    out: list[DiscussionReleaseObligationRecord] = []
    for seat in seats:
        if not seat.focus_required or seat.session_id is None:
            continue
        ob = session.get(SqlDiscussionReleaseObligation, (ws, seat.session_id))
        if ob is None:
            ob = SqlDiscussionReleaseObligation(
                workspace_id=ws,
                session_id=seat.session_id,
                discussion_id=norm_did,
                focus_state=int(FocusState.ACTIVE),
                fence_generation=1,
                join_watermark_seq=0,
                drain_cursor_seq=0,
                label_sync_needed=True,
                lease_owner=None,
                lease_until=None,
                updated_at=now_ms,
            )
            session.add(ob)
            session.flush()
        elif int(ob.focus_state) == int(FocusState.OPEN):
            ob.discussion_id = norm_did
            ob.focus_state = int(FocusState.ACTIVE)
            ob.fence_generation = int(ob.fence_generation) + 1
            ob.label_sync_needed = True
            ob.lease_owner = None
            ob.lease_until = None
            ob.updated_at = now_ms
            session.flush()
        out.append(_row_to_obligation(ob))
    return out


def _apply_seat_updates_in_tx(
    session: Session,
    ws: int,
    norm_did: str,
    seat_updates: Sequence[tuple[str, dict[str, Any]]],
    *,
    now_ms: int,
) -> None:
    for letter, fields in seat_updates:
        seat_vals = dict(fields)
        seat_vals.setdefault("updated_at", now_ms)
        if "state" in seat_vals and isinstance(seat_vals["state"], SeatState):
            seat_vals["state"] = int(seat_vals["state"])
        session.execute(
            update(SqlDiscussionSeat)
            .where(
                SqlDiscussionSeat.workspace_id == ws,
                SqlDiscussionSeat.discussion_id == norm_did,
                SqlDiscussionSeat.letter == letter,
            )
            .values(**seat_vals)
        )


def _encode_discussion_updates(raw: dict[str, Any], *, now_ms: int) -> dict[str, Any]:
    encoded: dict[str, Any] = {"updated_at": now_ms}
    for key, value in raw.items():
        if key == "status":
            encoded["status"] = int(value)
        elif key == "deferred_transition":
            encoded["deferred_transition"] = int(value)
        elif key == "hit_limits":
            encoded["hit_limits_mask"] = hit_limits_to_mask(value)
        elif key == "pending_owes":
            encoded["pending_owes_payload"] = encode_json_bytes(
                value, max_bytes=DISCUSSION_OWES_MAX_BYTES, label="pending_owes"
            )
        elif key == "decision":
            encoded["decision_payload"] = encode_json_bytes(
                value, max_bytes=DISCUSSION_DECISION_MAX_BYTES, label="decision"
            )
        elif key == "extensions":
            encoded["extensions_payload"] = encode_json_bytes(
                value, max_bytes=DISCUSSION_EXTENSIONS_MAX_BYTES, label="extensions"
            )
        elif key == "summary":
            encoded["summary_payload"] = (
                None
                if value is None
                else encode_json_bytes(
                    value, max_bytes=DISCUSSION_SUMMARY_MAX_BYTES, label="summary"
                )
            )
        elif key == "open_ask_id":
            encoded["open_ask_id"] = None if value is None else _norm_uuid(str(value))
        else:
            encoded[key] = value
    return encoded
