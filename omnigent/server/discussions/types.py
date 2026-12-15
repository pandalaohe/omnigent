"""Typed domain models, codecs, and constants for multi-session discussions."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from enum import IntEnum
from typing import Any, Generic, Literal, TypeVar

_T = TypeVar("_T")

HIT_LIMIT_ROUNDS = 1
HIT_LIMIT_TIME = 2

ALLOWED_SEAT_SOURCING = frozenset({"reuse", "starter", "fresh_others", "fresh_all"})
ALLOWED_AT_LIMIT = frozenset({"ask", "cut"})
ALLOWED_EVIDENCE_KINDS = frozenset({"search", "file", "check", "other"})
ALLOWED_ANSWER_CHOICES = frozenset(
    {"extend_rounds", "extend_minutes", "extend_both", "custom", "wrap_up"}
)


class DiscussionStatus(IntEnum):
    SETUP = 0
    STARTING = 1
    RUNNING = 2
    PAUSED = 3
    ASKING = 4
    CLOSING = 5
    ADJOURNED = 6

    @property
    def wire(self) -> str:
        return _STATUS_TO_WIRE[self]

    @classmethod
    def from_wire(cls, value: str) -> DiscussionStatus:
        return _WIRE_TO_STATUS[value]


_STATUS_TO_WIRE: dict[DiscussionStatus, str] = {
    DiscussionStatus.SETUP: "setup",
    DiscussionStatus.STARTING: "starting",
    DiscussionStatus.RUNNING: "running",
    DiscussionStatus.PAUSED: "paused",
    DiscussionStatus.ASKING: "asking",
    DiscussionStatus.CLOSING: "closing",
    DiscussionStatus.ADJOURNED: "adjourned",
}
_WIRE_TO_STATUS: dict[str, DiscussionStatus] = {v: k for k, v in _STATUS_TO_WIRE.items()}


class SeatRole(IntEnum):
    MODERATOR = 1
    MEMBER = 2

    @property
    def wire(self) -> str:
        return "moderator" if self is SeatRole.MODERATOR else "member"

    @classmethod
    def from_wire(cls, value: str) -> SeatRole:
        if value == "moderator":
            return cls.MODERATOR
        if value == "member":
            return cls.MEMBER
        raise ValueError(f"Unsupported seat role: {value!r}")


class SeatOrigin(IntEnum):
    REUSED = 1
    CREATED = 2

    @property
    def wire(self) -> str:
        return "reused" if self is SeatOrigin.REUSED else "created"

    @classmethod
    def from_wire(cls, value: str) -> SeatOrigin:
        if value == "reused":
            return cls.REUSED
        if value == "created":
            return cls.CREATED
        raise ValueError(f"Unsupported seat origin: {value!r}")


class SeatState(IntEnum):
    HELD = 1
    JOINING = 2
    READY = 3
    SPEAKING = 4
    DONE = 5
    GAP = 6

    @property
    def wire(self) -> str:
        return _SEAT_STATE_TO_WIRE[self]

    @classmethod
    def from_wire(cls, value: str) -> SeatState:
        return _WIRE_TO_SEAT_STATE[value]


_SEAT_STATE_TO_WIRE: dict[SeatState, str] = {
    SeatState.HELD: "held",
    SeatState.JOINING: "joining",
    SeatState.READY: "ready",
    SeatState.SPEAKING: "speaking",
    SeatState.DONE: "done",
    SeatState.GAP: "gap",
}
_WIRE_TO_SEAT_STATE: dict[str, SeatState] = {v: k for k, v in _SEAT_STATE_TO_WIRE.items()}


class WakeTurnPhase(IntEnum):
    MEMBER = 1
    SYNTHESIS = 2
    CLOSING = 3
    INTERJECT = 4

    @property
    def wire(self) -> str:
        return _WAKE_PHASE_TO_WIRE[self]

    @classmethod
    def from_wire(cls, value: str) -> WakeTurnPhase:
        return _WIRE_TO_WAKE_PHASE[value]


_WAKE_PHASE_TO_WIRE: dict[WakeTurnPhase, str] = {
    WakeTurnPhase.MEMBER: "member",
    WakeTurnPhase.SYNTHESIS: "synthesis",
    WakeTurnPhase.CLOSING: "closing",
    WakeTurnPhase.INTERJECT: "interject",
}
_WIRE_TO_WAKE_PHASE: dict[str, WakeTurnPhase] = {v: k for k, v in _WAKE_PHASE_TO_WIRE.items()}


class WakeState(IntEnum):
    INTENT = 1
    LIVE = 2
    SETTLED = 3
    FENCED = 4
    FAILED = 5

    @property
    def wire(self) -> str:
        return _WAKE_STATE_TO_WIRE[self]

    @classmethod
    def from_wire(cls, value: str) -> WakeState:
        return _WIRE_TO_WAKE_STATE[value]


_WAKE_STATE_TO_WIRE: dict[WakeState, str] = {
    WakeState.INTENT: "intent",
    WakeState.LIVE: "live",
    WakeState.SETTLED: "settled",
    WakeState.FENCED: "fenced",
    WakeState.FAILED: "failed",
}
_WIRE_TO_WAKE_STATE: dict[str, WakeState] = {v: k for k, v in _WAKE_STATE_TO_WIRE.items()}


class Stance(IntEnum):
    PROPOSE = 1
    AGREE = 2
    OBJECT = 3
    CLARIFY = 4
    SYNTHESIS = 5
    INTERJECT_REPLY = 6

    @property
    def wire(self) -> str:
        return _STANCE_TO_WIRE[self]

    @classmethod
    def from_wire(cls, value: str) -> Stance:
        return _WIRE_TO_STANCE[value]


_STANCE_TO_WIRE: dict[Stance, str] = {
    Stance.PROPOSE: "propose",
    Stance.AGREE: "agree",
    Stance.OBJECT: "object",
    Stance.CLARIFY: "clarify",
    Stance.SYNTHESIS: "synthesis",
    Stance.INTERJECT_REPLY: "interject_reply",
}
_WIRE_TO_STANCE: dict[str, Stance] = {v: k for k, v in _STANCE_TO_WIRE.items()}


class ArtifactState(IntEnum):
    NONE = 0
    WRITING = 1
    COMMITTED = 2
    DELETING = 3
    RECLAIMING_WRITING = 4


class HeldProducerKind(IntEnum):
    COMPOSER = 1
    PEER = 2
    RUNTIME_NOTICE = 3
    SCHEDULED_FIRE = 4
    CHILD_NOTICE = 5

    @property
    def wire(self) -> str:
        return _PRODUCER_TO_WIRE[self]

    @classmethod
    def from_wire(cls, value: str) -> HeldProducerKind:
        return _WIRE_TO_PRODUCER[value]


_PRODUCER_TO_WIRE: dict[HeldProducerKind, str] = {
    HeldProducerKind.COMPOSER: "composer",
    HeldProducerKind.PEER: "peer",
    HeldProducerKind.RUNTIME_NOTICE: "runtime_notice",
    HeldProducerKind.SCHEDULED_FIRE: "scheduled_fire",
    HeldProducerKind.CHILD_NOTICE: "child_notice",
}
_WIRE_TO_PRODUCER: dict[str, HeldProducerKind] = {v: k for k, v in _PRODUCER_TO_WIRE.items()}


class HeldReplayState(IntEnum):
    HELD = 1
    DISPATCHING = 2
    DELIVERED = 3
    UNCERTAIN = 4
    FAILED = 5

    @property
    def wire(self) -> str:
        return _REPLAY_TO_WIRE[self]

    @classmethod
    def from_wire(cls, value: str) -> HeldReplayState:
        return _WIRE_TO_REPLAY[value]


_REPLAY_TO_WIRE: dict[HeldReplayState, str] = {
    HeldReplayState.HELD: "held",
    HeldReplayState.DISPATCHING: "dispatching",
    HeldReplayState.DELIVERED: "delivered",
    HeldReplayState.UNCERTAIN: "uncertain",
    HeldReplayState.FAILED: "failed",
}
_WIRE_TO_REPLAY: dict[str, HeldReplayState] = {v: k for k, v in _REPLAY_TO_WIRE.items()}


class FocusState(IntEnum):
    ACTIVE = 1
    DRAINING = 2
    OPEN = 3

    @property
    def wire(self) -> str:
        return _FOCUS_TO_WIRE[self]

    @classmethod
    def from_wire(cls, value: str) -> FocusState:
        return _WIRE_TO_FOCUS[value]


_FOCUS_TO_WIRE: dict[FocusState, str] = {
    FocusState.ACTIVE: "active",
    FocusState.DRAINING: "draining",
    FocusState.OPEN: "open",
}
_WIRE_TO_FOCUS: dict[str, FocusState] = {v: k for k, v in _FOCUS_TO_WIRE.items()}


class DeferredTransition(IntEnum):
    NONE = 0
    ADVANCE_ROUND = 1
    POST_SYNTHESIS = 2
    FALLBACK_SYNTHESIS = 3
    WAKE_REMAINING_MEMBERS = 4

    @property
    def wire(self) -> str:
        return _DEFERRED_TO_WIRE[self]

    @classmethod
    def from_wire(cls, value: str) -> DeferredTransition:
        return _WIRE_TO_DEFERRED[value]


_DEFERRED_TO_WIRE: dict[DeferredTransition, str] = {
    DeferredTransition.NONE: "none",
    DeferredTransition.ADVANCE_ROUND: "advance_round",
    DeferredTransition.POST_SYNTHESIS: "post_synthesis",
    DeferredTransition.FALLBACK_SYNTHESIS: "fallback_synthesis",
    DeferredTransition.WAKE_REMAINING_MEMBERS: "wake_remaining_members",
}
_WIRE_TO_DEFERRED: dict[str, DeferredTransition] = {v: k for k, v in _DEFERRED_TO_WIRE.items()}


class AskStatus(IntEnum):
    OPEN = 1
    ANSWERED = 2
    EXPIRED = 3
    SUPERSEDED = 4

    @property
    def wire(self) -> str:
        return _ASK_STATUS_TO_WIRE[self]


_ASK_STATUS_TO_WIRE: dict[AskStatus, str] = {
    AskStatus.OPEN: "open",
    AskStatus.ANSWERED: "answered",
    AskStatus.EXPIRED: "expired",
    AskStatus.SUPERSEDED: "superseded",
}


def hit_limits_to_mask(limits: set[str] | frozenset[str] | tuple[str, ...]) -> int:
    """Encode ``{\"rounds\", \"time\"}`` subset as a compact integer bitmask."""
    mask = 0
    if "rounds" in limits:
        mask |= HIT_LIMIT_ROUNDS
    if "time" in limits:
        mask |= HIT_LIMIT_TIME
    return mask


def mask_to_hit_limits(mask: int) -> tuple[str, ...]:
    """Decode bitmask into sorted canonical limit names."""
    out: list[str] = []
    if mask & HIT_LIMIT_ROUNDS:
        out.append("rounds")
    if mask & HIT_LIMIT_TIME:
        out.append("time")
    return tuple(out)


def encode_json_bytes(value: Any, *, max_bytes: int, label: str) -> bytes:
    """Serialize *value* as compact UTF-8 JSON bytes within *max_bytes*."""
    raw = json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    if len(raw) > max_bytes:
        raise ValueError(f"{label} exceeds {max_bytes} bytes ({len(raw)} bytes)")
    return raw


def decode_json_bytes(raw: bytes | memoryview | None, default: Any) -> Any:
    """Deserialize UTF-8 JSON bytes or return *default* when None/empty."""
    if raw is None:
        return default
    data = bytes(raw)
    if not data:
        return default
    return json.loads(data.decode("utf-8"))


@dataclass(frozen=True)
class DiscussionSettings:
    """Validated per-discussion settings with settled D1/D6/D8 defaults."""

    seat_sourcing: Literal["reuse", "starter", "fresh_others", "fresh_all"] = "starter"
    max_seats: int = 6
    max_rounds: int = 5
    max_minutes: int = 10
    at_limit: Literal["ask", "cut"] = "ask"
    early_stop_resolved: bool = True
    early_stop_no_change: bool = True
    summary_to_seats: bool = False
    extend_rounds_step: int = 1
    extend_minutes_step: int = 5
    turn_timeout_s: int = 300
    seat_ready_timeout_s: int = 600

    def __post_init__(self) -> None:
        if self.seat_sourcing not in ALLOWED_SEAT_SOURCING:
            raise ValueError(f"Invalid seat_sourcing: {self.seat_sourcing!r}")
        if not 3 <= self.max_seats <= 8:
            raise ValueError("max_seats must be between 3 and 8")
        if not 2 <= self.max_rounds <= 8:
            raise ValueError("max_rounds must be between 2 and 8")
        if not 5 <= self.max_minutes <= 30:
            raise ValueError("max_minutes must be between 5 and 30")
        if self.at_limit not in ALLOWED_AT_LIMIT:
            raise ValueError(f"Invalid at_limit: {self.at_limit!r}")
        if self.extend_rounds_step < 1 or self.extend_minutes_step < 1:
            raise ValueError("Extension steps must be positive integers")
        if self.turn_timeout_s < 1 or self.seat_ready_timeout_s < 1:
            raise ValueError("Timeouts must be positive integers")

    def to_dict(self) -> dict[str, Any]:
        return {
            "seat_sourcing": self.seat_sourcing,
            "max_seats": self.max_seats,
            "max_rounds": self.max_rounds,
            "max_minutes": self.max_minutes,
            "at_limit": self.at_limit,
            "early_stop_resolved": self.early_stop_resolved,
            "early_stop_no_change": self.early_stop_no_change,
            "summary_to_seats": self.summary_to_seats,
            "extend_rounds_step": self.extend_rounds_step,
            "extend_minutes_step": self.extend_minutes_step,
            "turn_timeout_s": self.turn_timeout_s,
            "seat_ready_timeout_s": self.seat_ready_timeout_s,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> DiscussionSettings:
        return cls(
            seat_sourcing=raw.get("seat_sourcing", "starter"),
            max_seats=int(raw.get("max_seats", 6)),
            max_rounds=int(raw.get("max_rounds", 5)),
            max_minutes=int(raw.get("max_minutes", 10)),
            at_limit=raw.get("at_limit", "ask"),
            early_stop_resolved=bool(raw.get("early_stop_resolved", True)),
            early_stop_no_change=bool(raw.get("early_stop_no_change", True)),
            summary_to_seats=bool(raw.get("summary_to_seats", False)),
            extend_rounds_step=int(raw.get("extend_rounds_step", 1)),
            extend_minutes_step=int(raw.get("extend_minutes_step", 5)),
            turn_timeout_s=int(raw.get("turn_timeout_s", 300)),
            seat_ready_timeout_s=int(raw.get("seat_ready_timeout_s", 600)),
        )


@dataclass(frozen=True)
class DiscussionExtension:
    choice: str
    rounds: int
    minutes: int
    at: int
    by: str | None = None


@dataclass(frozen=True)
class DiscussionSummary:
    settled_points: tuple[dict[str, Any], ...] = ()
    contested_points: tuple[dict[str, Any], ...] = ()
    dissent: tuple[dict[str, Any], ...] = ()
    open_objections: tuple[dict[str, Any], ...] = ()
    gaps: tuple[dict[str, Any], ...] = ()
    evidence_ids: tuple[str, ...] = ()
    follow_ups: tuple[dict[str, Any], ...] = ()
    stats: dict[str, Any] = field(default_factory=dict)
    auto_assembled: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "settled_points": list(self.settled_points),
            "contested_points": list(self.contested_points),
            "dissent": list(self.dissent),
            "open_objections": list(self.open_objections),
            "gaps": list(self.gaps),
            "evidence_ids": list(self.evidence_ids),
            "follow_ups": list(self.follow_ups),
            "stats": dict(self.stats),
            "auto_assembled": self.auto_assembled,
        }

    @classmethod
    def from_dict(
        cls, raw: dict[str, Any] | None, *, auto_assembled: bool = False
    ) -> DiscussionSummary | None:
        if raw is None:
            return None
        return cls(
            settled_points=tuple(raw.get("settled_points", ())),
            contested_points=tuple(raw.get("contested_points", ())),
            dissent=tuple(raw.get("dissent", ())),
            open_objections=tuple(raw.get("open_objections", ())),
            gaps=tuple(raw.get("gaps", ())),
            evidence_ids=tuple(raw.get("evidence_ids", ())),
            follow_ups=tuple(raw.get("follow_ups", ())),
            stats=dict(raw.get("stats", {})),
            auto_assembled=bool(raw.get("auto_assembled", auto_assembled)),
        )


@dataclass(frozen=True)
class DiscussionRecord:
    workspace_id: int
    id: str
    starting_session_id: str
    owner_id: str | None
    question: str
    settings: DiscussionSettings
    status: DiscussionStatus
    round: int
    max_rounds: int
    clock_checkpoint_s: int
    clock_elapsed_ms: int
    last_clock_tick_ms: int | None
    max_time_s: int
    extensions: tuple[dict[str, Any], ...]
    hit_limits: tuple[str, ...]
    deferred_transition: DeferredTransition
    pending_owes: dict[str, str]
    decision_version: int
    decision: dict[str, Any]
    consecutive_skipped_syntheses: int
    consecutive_no_change: int
    open_ask_id: str | None
    summary: dict[str, Any] | None
    auto_assembled: bool
    stop_reason: str | None
    lease_owner: str | None
    lease_generation: int
    lease_until: int | None
    delete_fenced_at: int | None
    created_at: int
    updated_at: int
    adjourned_at: int | None


@dataclass(frozen=True)
class DiscussionSeatRecord:
    workspace_id: int
    discussion_id: str
    letter: str
    starting_session_id: str
    session_id: str | None
    role: SeatRole
    origin: SeatOrigin
    state: SeatState
    owes_round: bool
    owes_reason: str | None
    active_wake_id: str | None
    text_only: bool
    focus_required: bool
    created_at: int
    updated_at: int


@dataclass(frozen=True)
class DiscussionWakeRecord:
    workspace_id: int
    wake_id: str
    discussion_id: str
    starting_session_id: str
    seat_letter: str
    session_id: str
    round: int
    turn_phase: WakeTurnPhase
    turn_token: str
    capability_generation: int
    input_id: str
    attempt_no: int
    runner_id: str | None
    response_id: str | None
    turn_id: str | None
    text_only: bool
    state: WakeState
    deadline_at: int
    created_at: int
    updated_at: int


@dataclass(frozen=True)
class DiscussionContributionRecord:
    workspace_id: int
    id: str
    discussion_id: str
    starting_session_id: str
    seat_letter: str
    round: int
    wake_id: str
    turn_token: str
    stance: Stance
    text: str
    text_artifact_key: str | None
    artifact_state: ArtifactState
    cites: tuple[str, ...]
    ops: tuple[dict[str, Any], ...]
    tool_call_refs: tuple[str, ...]
    created_at: int


@dataclass(frozen=True)
class DiscussionEvidenceRecord:
    workspace_id: int
    discussion_id: str
    ev_num: int
    starting_session_id: str
    source_session_id: str
    kind: str
    title: str
    excerpt: str
    full_artifact_key: str
    artifact_state: ArtifactState
    full_byte_len: int
    redacted: bool
    source: str
    host: str
    by_seat: str
    round: int
    source_item_id: str
    source_response_id: str
    created_at: int

    @property
    def evidence_id(self) -> str:
        return f"E{self.ev_num}"


@dataclass(frozen=True)
class DiscussionAskRecord:
    workspace_id: int
    discussion_id: str
    ask_id: str
    starting_session_id: str
    hit_limits: tuple[str, ...]
    status: AskStatus
    card_elicitation_id: str | None
    card_expires_at: int | None
    answer_choice: str | None
    answer_rounds: int | None
    answer_minutes: int | None
    answered_at: int | None
    created_at: int


@dataclass(frozen=True)
class DiscussionHeldInputRecord:
    workspace_id: int
    session_id: str
    seq: int
    input_id: str
    discussion_id: str
    producer_kind: HeldProducerKind
    acting_user_id: str | None
    event_type: str
    inline_payload: bytes | None
    payload_artifact_key: str | None
    artifact_state: ArtifactState
    producer_context: dict[str, Any]
    cancel_generation: int | None
    replay_state: HeldReplayState
    replay_attempt_id: str | None
    created_at: int
    settled_at: int | None


@dataclass(frozen=True)
class DiscussionReleaseObligationRecord:
    workspace_id: int
    session_id: str
    discussion_id: str
    focus_state: FocusState
    fence_generation: int
    join_watermark_seq: int
    drain_cursor_seq: int
    label_sync_needed: bool
    lease_owner: str | None
    lease_until: int | None
    updated_at: int


@dataclass(frozen=True)
class DiscussionLateSubmissionRecord:
    workspace_id: int
    discussion_id: str
    id: str
    starting_session_id: str
    seat_letter: str
    wake_id: str | None
    tool_name: str
    reason: str
    payload: dict[str, Any]
    created_at: int


@dataclass(frozen=True)
class PagedResult(Generic[_T]):
    items: tuple[_T, ...]
    next_cursor: str | None
    has_more: bool
