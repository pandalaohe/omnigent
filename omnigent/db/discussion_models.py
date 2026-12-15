"""SQLAlchemy ORM models for bounded multi-session discussions (``OmnigentBase``).

All 11 tables live on :class:`~omnigent.db.db_models.OmnigentBase` so physical
split-DB deployments (where :class:`ConversationBase` sits on a separate
database) keep all discussion coordination, release obligations, and held-input
fencing atomic inside one operational database. Relationships are application-
owned (no SQL foreign keys, no SQL ``DEFAULT``, no ``JSON``/``TEXT``/``BLOB``
columns, no descending indexes; every binary column is length-bounded under
the 16,383-byte OLTP ceiling).
"""

from __future__ import annotations

from sqlalchemy import BigInteger, Boolean, Index, Integer, SmallInteger, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from omnigent.db.bounded_binary import BoundedBinary
from omnigent.db.db_models import (
    OmnigentBase,
    Uuid16,
    current_workspace_id,
    sqlite_value_checks,
)

# Byte / char caps enforced both at the ORM / SQLite CHECK layer and MySQL DDL.
DISCUSSION_QUESTION_MAX_BYTES = 8_192
DISCUSSION_SETTINGS_MAX_BYTES = 2_048
DISCUSSION_EXTENSIONS_MAX_BYTES = 2_048
DISCUSSION_OWES_MAX_BYTES = 2_048
DISCUSSION_DECISION_MAX_BYTES = 8_192
DISCUSSION_SUMMARY_MAX_BYTES = 8_192

DISCUSSION_CONTRIBUTION_TEXT_MAX_BYTES = 8_192
DISCUSSION_CONTRIBUTION_CITES_MAX_BYTES = 2_048
DISCUSSION_CONTRIBUTION_OPS_MAX_BYTES = 4_096
DISCUSSION_CONTRIBUTION_TOOL_REFS_MAX_BYTES = 2_048

DISCUSSION_EVIDENCE_TITLE_MAX_BYTES = 256
DISCUSSION_EVIDENCE_EXCERPT_MAX_BYTES = 2_400
DISCUSSION_EVIDENCE_SOURCE_MAX_BYTES = 128
DISCUSSION_EVIDENCE_HOST_MAX_BYTES = 128

DISCUSSION_HELD_INLINE_MAX_BYTES = 4_096
DISCUSSION_HELD_PRODUCER_CTX_MAX_BYTES = 2_048

DISCUSSION_LATE_PAYLOAD_MAX_BYTES = 1_024


class SqlDiscussion(OmnigentBase):
    """One bounded multi-session discussion owned by a starting session."""

    __tablename__ = "discussions"

    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, nullable=False, default=current_workspace_id
    )
    id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    starting_session_id: Mapped[str] = mapped_column(Uuid16(), nullable=False)
    owner_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    question: Mapped[bytes] = mapped_column(
        BoundedBinary(DISCUSSION_QUESTION_MAX_BYTES), nullable=False
    )
    settings_payload: Mapped[bytes] = mapped_column(
        BoundedBinary(DISCUSSION_SETTINGS_MAX_BYTES), nullable=False
    )
    status: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    round: Mapped[int] = mapped_column(Integer, nullable=False)
    max_rounds: Mapped[int] = mapped_column(Integer, nullable=False)
    clock_checkpoint_s: Mapped[int] = mapped_column(Integer, nullable=False)
    clock_elapsed_ms: Mapped[int] = mapped_column(BigInteger, nullable=False)
    last_clock_tick_ms: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    max_time_s: Mapped[int] = mapped_column(Integer, nullable=False)
    extensions_payload: Mapped[bytes] = mapped_column(
        BoundedBinary(DISCUSSION_EXTENSIONS_MAX_BYTES), nullable=False
    )
    hit_limits_mask: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    deferred_transition: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    pending_owes_payload: Mapped[bytes] = mapped_column(
        BoundedBinary(DISCUSSION_OWES_MAX_BYTES), nullable=False
    )
    decision_version: Mapped[int] = mapped_column(Integer, nullable=False)
    decision_payload: Mapped[bytes] = mapped_column(
        BoundedBinary(DISCUSSION_DECISION_MAX_BYTES), nullable=False
    )
    consecutive_skipped_syntheses: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    consecutive_no_change: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    open_ask_id: Mapped[str | None] = mapped_column(Uuid16(), nullable=True)
    summary_payload: Mapped[bytes | None] = mapped_column(
        BoundedBinary(DISCUSSION_SUMMARY_MAX_BYTES), nullable=True
    )
    auto_assembled: Mapped[bool] = mapped_column(Boolean, nullable=False)
    stop_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    lease_owner: Mapped[str | None] = mapped_column(String(128), nullable=True)
    lease_generation: Mapped[int] = mapped_column(BigInteger, nullable=False)
    lease_until: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    delete_fenced_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    updated_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    adjourned_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    __table_args__ = (
        *sqlite_value_checks(
            "discussions",
            text_chars={"owner_id": 128, "stop_reason": 64, "lease_owner": 128},
            binary_bytes={
                "question": DISCUSSION_QUESTION_MAX_BYTES,
                "settings_payload": DISCUSSION_SETTINGS_MAX_BYTES,
                "extensions_payload": DISCUSSION_EXTENSIONS_MAX_BYTES,
                "pending_owes_payload": DISCUSSION_OWES_MAX_BYTES,
                "decision_payload": DISCUSSION_DECISION_MAX_BYTES,
                "summary_payload": DISCUSSION_SUMMARY_MAX_BYTES,
            },
            uuids=("id", "starting_session_id", "open_ask_id"),
            integers=(
                "workspace_id",
                "status",
                "round",
                "max_rounds",
                "clock_checkpoint_s",
                "clock_elapsed_ms",
                "last_clock_tick_ms",
                "max_time_s",
                "hit_limits_mask",
                "deferred_transition",
                "decision_version",
                "consecutive_skipped_syntheses",
                "consecutive_no_change",
                "lease_generation",
                "lease_until",
                "delete_fenced_at",
                "created_at",
                "updated_at",
                "adjourned_at",
            ),
        ),
        Index(
            "ix_discussions_starter_created",
            "workspace_id",
            "starting_session_id",
            "created_at",
            "id",
        ),
        Index(
            "ix_discussions_sweep",
            "status",
            "workspace_id",
            "id",
        ),
    )


class SqlDiscussionSeat(OmnigentBase):
    """One seat (moderator or member) participating in a discussion."""

    __tablename__ = "discussion_seats"

    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, nullable=False, default=current_workspace_id
    )
    discussion_id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    letter: Mapped[str] = mapped_column(String(8), primary_key=True)
    starting_session_id: Mapped[str] = mapped_column(Uuid16(), nullable=False)
    session_id: Mapped[str | None] = mapped_column(Uuid16(), nullable=True)
    role: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    origin: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    state: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    owes_round: Mapped[bool] = mapped_column(Boolean, nullable=False)
    owes_reason: Mapped[str | None] = mapped_column(String(256), nullable=True)
    active_wake_id: Mapped[str | None] = mapped_column(Uuid16(), nullable=True)
    text_only: Mapped[bool] = mapped_column(Boolean, nullable=False)
    focus_required: Mapped[bool] = mapped_column(Boolean, nullable=False)
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    updated_at: Mapped[int] = mapped_column(BigInteger, nullable=False)

    __table_args__ = (
        *sqlite_value_checks(
            "discussion_seats",
            text_chars={"letter": 8, "owes_reason": 256},
            uuids=("discussion_id", "starting_session_id", "session_id", "active_wake_id"),
            integers=("workspace_id", "role", "origin", "state", "created_at", "updated_at"),
        ),
        Index(
            "ix_discussion_seats_starter",
            "workspace_id",
            "starting_session_id",
            "discussion_id",
            "letter",
        ),
        Index(
            "ix_discussion_seats_session",
            "workspace_id",
            "session_id",
            "discussion_id",
            "letter",
        ),
    )


class SqlDiscussionWake(OmnigentBase):
    """Durable wake / turn fence binding coordinator dispatch to runner turns."""

    __tablename__ = "discussion_wakes"

    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, nullable=False, default=current_workspace_id
    )
    wake_id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    discussion_id: Mapped[str] = mapped_column(Uuid16(), nullable=False)
    starting_session_id: Mapped[str] = mapped_column(Uuid16(), nullable=False)
    seat_letter: Mapped[str] = mapped_column(String(8), nullable=False)
    session_id: Mapped[str] = mapped_column(Uuid16(), nullable=False)
    round: Mapped[int] = mapped_column(Integer, nullable=False)
    turn_phase: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    turn_token: Mapped[str] = mapped_column(Uuid16(), nullable=False)
    capability_generation: Mapped[int] = mapped_column(BigInteger, nullable=False)
    input_id: Mapped[str] = mapped_column(String(128), nullable=False)
    attempt_no: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    runner_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    response_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    turn_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    text_only: Mapped[bool] = mapped_column(Boolean, nullable=False)
    state: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    deadline_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    updated_at: Mapped[int] = mapped_column(BigInteger, nullable=False)

    __table_args__ = (
        *sqlite_value_checks(
            "discussion_wakes",
            text_chars={
                "seat_letter": 8,
                "input_id": 128,
                "runner_id": 128,
                "response_id": 128,
                "turn_id": 128,
            },
            uuids=("wake_id", "discussion_id", "starting_session_id", "session_id", "turn_token"),
            integers=(
                "workspace_id",
                "round",
                "turn_phase",
                "capability_generation",
                "attempt_no",
                "state",
                "deadline_at",
                "created_at",
                "updated_at",
            ),
        ),
        UniqueConstraint("workspace_id", "input_id", name="uq_discussion_wakes_input"),
        Index(
            "ix_discussion_wakes_discussion",
            "workspace_id",
            "discussion_id",
            "created_at",
            "wake_id",
        ),
        Index(
            "ix_discussion_wakes_session_state",
            "workspace_id",
            "session_id",
            "state",
            "wake_id",
        ),
        Index(
            "ix_discussion_wakes_starter",
            "workspace_id",
            "starting_session_id",
            "wake_id",
        ),
    )


class SqlDiscussionContribution(OmnigentBase):
    """Accepted seat contribution (stores E<n> citation IDs only, never private excerpts)."""

    __tablename__ = "discussion_contributions"

    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, nullable=False, default=current_workspace_id
    )
    id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    discussion_id: Mapped[str] = mapped_column(Uuid16(), nullable=False)
    starting_session_id: Mapped[str] = mapped_column(Uuid16(), nullable=False)
    seat_letter: Mapped[str] = mapped_column(String(8), nullable=False)
    round: Mapped[int] = mapped_column(Integer, nullable=False)
    wake_id: Mapped[str] = mapped_column(Uuid16(), nullable=False)
    turn_token: Mapped[str] = mapped_column(Uuid16(), nullable=False)
    stance: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    text_payload: Mapped[bytes] = mapped_column(
        BoundedBinary(DISCUSSION_CONTRIBUTION_TEXT_MAX_BYTES), nullable=False
    )
    text_artifact_key: Mapped[str | None] = mapped_column(String(256), nullable=True)
    artifact_state: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    cites_payload: Mapped[bytes] = mapped_column(
        BoundedBinary(DISCUSSION_CONTRIBUTION_CITES_MAX_BYTES), nullable=False
    )
    ops_payload: Mapped[bytes] = mapped_column(
        BoundedBinary(DISCUSSION_CONTRIBUTION_OPS_MAX_BYTES), nullable=False
    )
    tool_call_refs_payload: Mapped[bytes] = mapped_column(
        BoundedBinary(DISCUSSION_CONTRIBUTION_TOOL_REFS_MAX_BYTES), nullable=False
    )
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)

    __table_args__ = (
        *sqlite_value_checks(
            "discussion_contributions",
            text_chars={"seat_letter": 8, "text_artifact_key": 256},
            binary_bytes={
                "text_payload": DISCUSSION_CONTRIBUTION_TEXT_MAX_BYTES,
                "cites_payload": DISCUSSION_CONTRIBUTION_CITES_MAX_BYTES,
                "ops_payload": DISCUSSION_CONTRIBUTION_OPS_MAX_BYTES,
                "tool_call_refs_payload": DISCUSSION_CONTRIBUTION_TOOL_REFS_MAX_BYTES,
            },
            uuids=("id", "discussion_id", "starting_session_id", "wake_id", "turn_token"),
            integers=("workspace_id", "round", "stance", "artifact_state", "created_at"),
        ),
        UniqueConstraint("workspace_id", "wake_id", name="uq_discussion_contributions_wake"),
        Index(
            "ix_discussion_contributions_list",
            "workspace_id",
            "discussion_id",
            "created_at",
            "id",
        ),
        Index(
            "ix_discussion_contributions_starter",
            "workspace_id",
            "starting_session_id",
            "id",
        ),
    )


class SqlDiscussionEvidence(OmnigentBase):
    """Server-derived, redacted evidence pointing to ArtifactStore full text."""

    __tablename__ = "discussion_evidence"

    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, nullable=False, default=current_workspace_id
    )
    discussion_id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    ev_num: Mapped[int] = mapped_column(Integer, primary_key=True)
    starting_session_id: Mapped[str] = mapped_column(Uuid16(), nullable=False)
    source_session_id: Mapped[str] = mapped_column(Uuid16(), nullable=False)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    title: Mapped[bytes] = mapped_column(
        BoundedBinary(DISCUSSION_EVIDENCE_TITLE_MAX_BYTES), nullable=False
    )
    excerpt: Mapped[bytes] = mapped_column(
        BoundedBinary(DISCUSSION_EVIDENCE_EXCERPT_MAX_BYTES), nullable=False
    )
    full_artifact_key: Mapped[str] = mapped_column(String(256), nullable=False)
    artifact_state: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    full_byte_len: Mapped[int] = mapped_column(Integer, nullable=False)
    redacted: Mapped[bool] = mapped_column(Boolean, nullable=False)
    source: Mapped[bytes] = mapped_column(
        BoundedBinary(DISCUSSION_EVIDENCE_SOURCE_MAX_BYTES), nullable=False
    )
    host: Mapped[bytes] = mapped_column(
        BoundedBinary(DISCUSSION_EVIDENCE_HOST_MAX_BYTES), nullable=False
    )
    by_seat: Mapped[str] = mapped_column(String(8), nullable=False)
    round: Mapped[int] = mapped_column(Integer, nullable=False)
    source_item_id: Mapped[str] = mapped_column(String(128), nullable=False)
    source_response_id: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)

    __table_args__ = (
        *sqlite_value_checks(
            "discussion_evidence",
            text_chars={
                "kind": 32,
                "full_artifact_key": 256,
                "by_seat": 8,
                "source_item_id": 128,
                "source_response_id": 128,
            },
            binary_bytes={
                "title": DISCUSSION_EVIDENCE_TITLE_MAX_BYTES,
                "excerpt": DISCUSSION_EVIDENCE_EXCERPT_MAX_BYTES,
                "source": DISCUSSION_EVIDENCE_SOURCE_MAX_BYTES,
                "host": DISCUSSION_EVIDENCE_HOST_MAX_BYTES,
            },
            uuids=("discussion_id", "starting_session_id", "source_session_id"),
            integers=(
                "workspace_id",
                "ev_num",
                "artifact_state",
                "full_byte_len",
                "round",
                "created_at",
            ),
        ),
        Index(
            "ix_discussion_evidence_starter",
            "workspace_id",
            "starting_session_id",
            "discussion_id",
            "ev_num",
        ),
        Index(
            "ix_discussion_evidence_artifact_state",
            "workspace_id",
            "artifact_state",
            "discussion_id",
            "ev_num",
        ),
    )


class SqlDiscussionAsk(OmnigentBase):
    """Limit-reached extension ask record paired with S4 detached cards."""

    __tablename__ = "discussion_asks"

    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, nullable=False, default=current_workspace_id
    )
    discussion_id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    ask_id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    starting_session_id: Mapped[str] = mapped_column(Uuid16(), nullable=False)
    hit_limits_mask: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    status: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    card_elicitation_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    card_expires_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    answer_choice: Mapped[str | None] = mapped_column(String(64), nullable=True)
    answer_rounds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    answer_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    answered_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)

    __table_args__ = (
        *sqlite_value_checks(
            "discussion_asks",
            text_chars={"card_elicitation_id": 128, "answer_choice": 64},
            uuids=("discussion_id", "ask_id", "starting_session_id"),
            integers=(
                "workspace_id",
                "hit_limits_mask",
                "status",
                "card_expires_at",
                "answer_rounds",
                "answer_minutes",
                "answered_at",
                "created_at",
            ),
        ),
        Index(
            "ix_discussion_asks_starter",
            "workspace_id",
            "starting_session_id",
            "discussion_id",
            "ask_id",
        ),
        Index(
            "ix_discussion_asks_list",
            "workspace_id",
            "discussion_id",
            "created_at",
            "ask_id",
        ),
    )


class SqlDiscussionHeldInput(OmnigentBase):
    """Durable ordered backlog of non-discussion inputs held during focus mode."""

    __tablename__ = "discussion_held_inputs"

    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, nullable=False, default=current_workspace_id
    )
    session_id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    seq: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    input_id: Mapped[str] = mapped_column(String(128), nullable=False)
    discussion_id: Mapped[str] = mapped_column(Uuid16(), nullable=False)
    producer_kind: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    acting_user_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    inline_payload: Mapped[bytes | None] = mapped_column(
        BoundedBinary(DISCUSSION_HELD_INLINE_MAX_BYTES), nullable=True
    )
    payload_artifact_key: Mapped[str | None] = mapped_column(String(256), nullable=True)
    artifact_state: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    producer_context: Mapped[bytes] = mapped_column(
        BoundedBinary(DISCUSSION_HELD_PRODUCER_CTX_MAX_BYTES), nullable=False
    )
    cancel_generation: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    replay_state: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    replay_attempt_id: Mapped[str | None] = mapped_column(Uuid16(), nullable=True)
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    settled_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    __table_args__ = (
        *sqlite_value_checks(
            "discussion_held_inputs",
            text_chars={
                "input_id": 128,
                "acting_user_id": 128,
                "event_type": 64,
                "payload_artifact_key": 256,
            },
            binary_bytes={
                "inline_payload": DISCUSSION_HELD_INLINE_MAX_BYTES,
                "producer_context": DISCUSSION_HELD_PRODUCER_CTX_MAX_BYTES,
            },
            uuids=("session_id", "discussion_id", "replay_attempt_id"),
            integers=(
                "workspace_id",
                "seq",
                "producer_kind",
                "artifact_state",
                "cancel_generation",
                "replay_state",
                "created_at",
                "settled_at",
            ),
        ),
        UniqueConstraint(
            "workspace_id", "session_id", "input_id", name="uq_discussion_held_inputs_id"
        ),
        Index(
            "ix_discussion_held_inputs_purge",
            "workspace_id",
            "replay_state",
            "settled_at",
            "session_id",
            "seq",
        ),
    )


class SqlDiscussionReleaseObligation(OmnigentBase):
    """Sole authoritative per-session focus/release fence (split-DB safe)."""

    __tablename__ = "discussion_release_obligations"

    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, nullable=False, default=current_workspace_id
    )
    session_id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    discussion_id: Mapped[str] = mapped_column(Uuid16(), nullable=False)
    focus_state: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    fence_generation: Mapped[int] = mapped_column(BigInteger, nullable=False)
    join_watermark_seq: Mapped[int] = mapped_column(BigInteger, nullable=False)
    drain_cursor_seq: Mapped[int] = mapped_column(BigInteger, nullable=False)
    label_sync_needed: Mapped[bool] = mapped_column(Boolean, nullable=False)
    lease_owner: Mapped[str | None] = mapped_column(String(128), nullable=True)
    lease_until: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    updated_at: Mapped[int] = mapped_column(BigInteger, nullable=False)

    __table_args__ = (
        *sqlite_value_checks(
            "discussion_release_obligations",
            text_chars={"lease_owner": 128},
            uuids=("session_id", "discussion_id"),
            integers=(
                "workspace_id",
                "focus_state",
                "fence_generation",
                "join_watermark_seq",
                "drain_cursor_seq",
                "lease_until",
                "updated_at",
            ),
        ),
        Index(
            "ix_discussion_release_obligations_sweep",
            "focus_state",
            "workspace_id",
            "session_id",
        ),
        Index(
            "ix_discussion_release_obligations_discussion",
            "workspace_id",
            "discussion_id",
            "session_id",
        ),
    )


class SqlDiscussionActiveStarter(OmnigentBase):
    """Guard table enforcing at most one live discussion per starting session."""

    __tablename__ = "discussion_active_starters"

    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, nullable=False, default=current_workspace_id
    )
    starting_session_id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    discussion_id: Mapped[str] = mapped_column(Uuid16(), nullable=False)
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)

    __table_args__ = (
        *sqlite_value_checks(
            "discussion_active_starters",
            uuids=("starting_session_id", "discussion_id"),
            integers=("workspace_id", "created_at"),
        ),
    )


class SqlDiscussionActiveSeat(OmnigentBase):
    """Guard table enforcing at most one live discussion per participating seat session."""

    __tablename__ = "discussion_active_seats"

    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, nullable=False, default=current_workspace_id
    )
    session_id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    discussion_id: Mapped[str] = mapped_column(Uuid16(), nullable=False)
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)

    __table_args__ = (
        *sqlite_value_checks(
            "discussion_active_seats",
            uuids=("session_id", "discussion_id"),
            integers=("workspace_id", "created_at"),
        ),
        Index(
            "ix_discussion_active_seats_discussion",
            "workspace_id",
            "discussion_id",
            "session_id",
        ),
    )


class SqlDiscussionLateSubmission(OmnigentBase):
    """Bounded provenance for refused stale/late/duplicate discussion submissions."""

    __tablename__ = "discussion_late_submissions"

    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, nullable=False, default=current_workspace_id
    )
    discussion_id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    starting_session_id: Mapped[str] = mapped_column(Uuid16(), nullable=False)
    seat_letter: Mapped[str] = mapped_column(String(8), nullable=False)
    wake_id: Mapped[str | None] = mapped_column(Uuid16(), nullable=True)
    tool_name: Mapped[str] = mapped_column(String(64), nullable=False)
    reason: Mapped[str] = mapped_column(String(128), nullable=False)
    payload: Mapped[bytes] = mapped_column(
        BoundedBinary(DISCUSSION_LATE_PAYLOAD_MAX_BYTES), nullable=False
    )
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)

    __table_args__ = (
        *sqlite_value_checks(
            "discussion_late_submissions",
            text_chars={"seat_letter": 8, "tool_name": 64, "reason": 128},
            binary_bytes={"payload": DISCUSSION_LATE_PAYLOAD_MAX_BYTES},
            uuids=("discussion_id", "id", "starting_session_id", "wake_id"),
            integers=("workspace_id", "created_at"),
        ),
        Index(
            "ix_discussion_late_submissions_list",
            "workspace_id",
            "discussion_id",
            "created_at",
            "id",
        ),
        Index(
            "ix_discussion_late_submissions_starter",
            "workspace_id",
            "starting_session_id",
            "discussion_id",
            "id",
        ),
    )
