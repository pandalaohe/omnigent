"""Focus mode admission fence, direct-dispatch holds, and strict head-of-line release drain."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import time
import uuid
import weakref
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import httpx
from fastapi import HTTPException, Request
from sqlalchemy import or_, select, update
from sqlalchemy.orm import Session

from omnigent.db.db_models import current_workspace_id, workspace_scope
from omnigent.db.discussion_models import (
    DISCUSSION_HELD_PRODUCER_CTX_MAX_BYTES,
    SqlDiscussionHeldInput,
    SqlDiscussionReleaseObligation,
)
from omnigent.db.utils import run_write_transaction
from omnigent.entities import (
    Conversation,
    ErrorData,
    NewConversationItem,
)
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.process_logging import redact_log_text
from omnigent.runtime import pending_inputs
from omnigent.scheduled_context import (
    current_scheduled_run,
    parse_scheduled_run,
    scheduled_run_scope,
)
from omnigent.server.discussions.store import (
    _DEFAULT_BATCH_LIMIT,
    _INCOMPLETE_REPLAY_STATES,
    SqlAlchemyDiscussionStore,
    _norm_uuid,
    _row_to_held_input,
    _row_to_obligation,
    encode_json_bytes,
)
from omnigent.server.discussions.types import (
    ArtifactState,
    DiscussionHeldInputRecord,
    DiscussionReleaseObligationRecord,
    DiscussionStatus,
    DiscussionWakeRecord,
    FocusState,
    HeldProducerKind,
    HeldReplayState,
    SeatState,
    WakeState,
)
from omnigent.server.host_load_queue import start_allowed
from omnigent.server.managed_hosts import is_move_claim
from omnigent.server.schemas import SessionEventInput
from omnigent.server.startup_inputs import StartupInputContext, session_inputs
from omnigent.stores.conversation_store import PENDING_INPUT_RESPONSE_ID, ConversationStore
from omnigent.util.session_lifecycle import is_session_closed

_logger = logging.getLogger(__name__)

DISCUSSION_FOCUS_LABEL = "omnigent.discussion_focus"
HELD_DISCUSSION_OUTCOME = "held_discussion"

_DEFAULT_LEASE_TTL_S = 60
_DEFAULT_RECONCILE_GRACE_MS = 15_000
_STALE_LABEL_RESCAN_MS = 300_000
_WRITING_ARTIFACT_TIMEOUT_MS = 30_000
_HEX32_RE = re.compile(r"^[0-9a-f]{32}$")
_SAFE_REASON_CODE_RE = re.compile(r"^[a-z0-9_.:-]{1,64}$")
_SAFE_POLICY_REASON_RE = re.compile(r"^[a-z0-9_.-]{1,48}$")

_SUBAGENT_WAKE_PREFIX = "[System: sub-agent"
_SUBAGENT_START_EVENT_TYPES = frozenset(
    {
        "external_subagent_start",
        "external_acp_subagent_start",
        "external_codex_subagent_start",
        "external_antigravity_subagent_start",
        "external_devin_subagent_start",
    }
)
_EXEMPT_EVENT_TYPES = frozenset(
    {
        "approval",
        "mcp_elicitation",
        "function_call_output",
        "compaction",
        "subagent.status",
        "sdk_peer_receipt",
        "stop_session",
    }
)
_REFUSED_CONTROL_TYPES = frozenset(
    {
        "compact",
        "clear",
        "retry_session",
    }
)


def _now_ms() -> int:
    return int(time.time() * 1000)


def make_held_discussion_response(held_id: str) -> dict[str, Any]:
    """Return the shared durable-held outcome across ingress and direct-dispatch paths."""
    return {
        "queued": True,
        "held": "discussion",
        "delivery_outcome": HELD_DISCUSSION_OUTCOME,
        "held_id": held_id,
    }


def _desired_focus_label(ob: DiscussionReleaseObligationRecord) -> str | None:
    if ob.focus_state == FocusState.ACTIVE:
        return f"active@{ob.discussion_id}@{ob.fence_generation}"
    if ob.focus_state == FocusState.DRAINING:
        return f"releasing@{ob.discussion_id}@{ob.fence_generation}"
    return None


def _extract_user_text(data: Mapping[str, Any]) -> str:
    content = data.get("content")
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for block in content:
        if isinstance(block, dict) and isinstance(block.get("text"), str):
            parts.append(block["text"])
    return "\n".join(parts)


async def has_prefocus_barriers(
    conv: Conversation,
    *,
    app: Any | None = None,
    conversation_store: ConversationStore | None = None,
) -> bool:
    """Return True while *conv* has pre-focus startup, host-load, move, or active-turn work."""
    del conversation_store
    if is_move_claim(conv.runner_id) or not start_allowed(conv):
        return True
    if getattr(conv, "live_status", None) in ("running", "waiting"):
        return True
    if app is None:
        return False
    startup = session_inputs(app)
    if startup is not None and (
        await startup.accepts(conv, app) or await startup.has_undelivered(conv.id)
    ):
        return True
    host_load_inputs = getattr(app.state, "host_load_inputs", None)
    if host_load_inputs is not None and await host_load_inputs.has_undelivered(conv.id):
        return True
    return False


async def initial_reused_seat_state(
    conv: Conversation,
    *,
    app: Any | None = None,
    conversation_store: ConversationStore | None = None,
) -> str:
    """Return ``'joining'`` if pre-focus work must drain first, else ``'ready'``."""
    return (
        "joining"
        if await has_prefocus_barriers(conv, app=app, conversation_store=conversation_store)
        else "ready"
    )


async def is_seat_prefocus_settled(
    session_id: str,
    *,
    conversation_store: ConversationStore,
    app: Any | None = None,
) -> bool:
    """Return True when a ``JOINING`` reused seat has drained pre-focus work and may start."""
    conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
    if conv is None or conv.archived:
        return False
    return not await has_prefocus_barriers(conv, app=app, conversation_store=conversation_store)


@dataclass(frozen=True)
class FocusIngressDecision:
    """Classification of an inbound event against a session's active focus fence."""

    action: str
    bound_wake: DiscussionWakeRecord | None = None
    obligation: DiscussionReleaseObligationRecord | None = None


def _validate_discussion_wake_marker(
    discussion_store: SqlAlchemyDiscussionStore,
    session_id: str,
    raw_marker: Any,
) -> DiscussionWakeRecord | None:
    if not isinstance(raw_marker, Mapping):
        return None
    wake_id = raw_marker.get("wake_id")
    discussion_id = raw_marker.get("discussion_id")
    turn_token = raw_marker.get("turn_token")
    if (
        not isinstance(wake_id, str)
        or not isinstance(discussion_id, str)
        or not isinstance(turn_token, str)
    ):
        return None
    wake = discussion_store.get_wake(wake_id)
    if wake is None:
        return None
    if (
        wake.discussion_id != discussion_id
        or wake.session_id != session_id
        or wake.turn_token != turn_token
        or wake.state not in (WakeState.INTENT, WakeState.LIVE)
    ):
        return None
    return wake


def compute_join_watermark(conversation_store: ConversationStore, session_id: str) -> int:
    """Return the exclusive transcript boundary (``position + 1``) at focus join time."""
    candidate_ids: list[str] = []
    recent = conversation_store.list_items(session_id, limit=1, order="desc")
    if recent.data:
        candidate_ids.append(recent.data[0].id)
    pending = conversation_store.list_pending_inputs(session_id)
    if pending:
        candidate_ids.append(pending[-1].id)
    boundaries = [
        boundary
        for item_id in candidate_ids
        if (boundary := conversation_store.transcript_boundary_after_item(session_id, item_id))
        is not None
    ]
    return max(boundaries, default=0)


def _validate_release_marker(
    discussion_store: SqlAlchemyDiscussionStore,
    session_id: str,
    raw_marker: Any,
) -> bool:
    if not isinstance(raw_marker, Mapping):
        return False
    fence_generation = raw_marker.get("fence_generation")
    held_seq = raw_marker.get("held_seq")
    attempt_id = raw_marker.get("attempt_id")
    worker_id = raw_marker.get("worker_id")
    if (
        raw_marker.get("session_id") != session_id
        or type(fence_generation) is not int
        or type(held_seq) is not int
        or not isinstance(attempt_id, str)
        or not _HEX32_RE.fullmatch(attempt_id)
        or not isinstance(worker_id, str)
        or not worker_id
    ):
        return False
    ob = discussion_store.get_release_obligation(session_id)
    if (
        ob is None
        or ob.focus_state != FocusState.DRAINING
        or ob.fence_generation != fence_generation
        or ob.lease_owner != worker_id
        or (ob.lease_until is not None and ob.lease_until <= _now_ms())
    ):
        return False
    head = discussion_store.peek_oldest_incomplete_held_input(session_id)
    return (
        head is not None
        and head.seq == held_seq
        and head.replay_state == HeldReplayState.DISPATCHING
        and head.replay_attempt_id == attempt_id
    )


def assert_release_fence_valid(
    discussion_store: SqlAlchemyDiscussionStore,
    session_id: str,
    raw_marker: Any,
) -> None:
    """Raise ``CONFLICT`` unless *raw_marker* still owns the session's active drain lease."""
    if not _validate_release_marker(discussion_store, session_id, raw_marker):
        raise OmnigentError("Stale discussion release attempt", code=ErrorCode.CONFLICT)


async def check_wake_admission_readiness(
    app: Any,
    conversation_store: ConversationStore,
    discussion_store: SqlAlchemyDiscussionStore,
    *,
    session_id: str,
    bound_wake: DiscussionWakeRecord,
) -> tuple[str, Conversation | None]:
    """Re-verify fresh conversation, wake/seat binding, and host/startup barriers at ingress."""
    fresh_conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
    if fresh_conv is None or fresh_conv.archived:
        return "wake_superseded", fresh_conv
    fresh_wake = await asyncio.to_thread(discussion_store.get_wake, bound_wake.wake_id)
    seats = await asyncio.to_thread(discussion_store.list_seats, bound_wake.discussion_id)
    seat = next((s for s in seats if s.letter == bound_wake.seat_letter), None)
    if (
        fresh_wake is None
        or fresh_wake.state not in (WakeState.INTENT, WakeState.LIVE)
        or seat is None
        or seat.session_id != session_id
        or seat.active_wake_id != fresh_wake.wake_id
        or seat.state not in (SeatState.READY, SeatState.SPEAKING)
    ):
        return "wake_superseded", fresh_conv
    if is_move_claim(fresh_conv.runner_id) or not start_allowed(fresh_conv):
        return "seat_not_ready", fresh_conv
    startup = session_inputs(app)
    if startup is not None and (
        await startup.accepts(fresh_conv, app) or await startup.has_undelivered(fresh_conv.id)
    ):
        return "seat_not_ready", fresh_conv
    host_load_inputs = getattr(app.state, "host_load_inputs", None)
    if host_load_inputs is not None and await host_load_inputs.has_undelivered(fresh_conv.id):
        return "seat_not_ready", fresh_conv
    return "ready", fresh_conv


def bump_join_watermark_post_start(
    discussion_store: SqlAlchemyDiscussionStore,
    conversation_store: ConversationStore,
    *,
    session_id: str,
    discussion_id: str,
) -> int:
    """Advance ``join_watermark_seq`` if pre-focus pending inputs raced ``start_discussion``."""
    pending = conversation_store.list_pending_inputs(session_id)
    boundaries = [
        b
        for p in pending
        if (b := conversation_store.transcript_boundary_after_item(session_id, p.id)) is not None
    ]
    if not boundaries:
        return 0
    pending_wm = max(boundaries)
    ws = current_workspace_id()
    norm_sid = _norm_uuid(session_id)
    norm_did = _norm_uuid(discussion_id)
    now_ms = _now_ms()

    def write(session: Session) -> int:
        ob = session.get(SqlDiscussionReleaseObligation, (ws, norm_sid))
        if (
            ob is None
            or ob.discussion_id != norm_did
            or int(ob.focus_state) == int(FocusState.OPEN)
            or int(ob.join_watermark_seq) >= pending_wm
        ):
            return 0 if ob is None else int(ob.join_watermark_seq)
        ob.join_watermark_seq = pending_wm
        ob.updated_at = now_ms
        return pending_wm

    return run_write_transaction(discussion_store._session, "bump_join_watermark", write)


def get_held_input_by_id(
    discussion_store: SqlAlchemyDiscussionStore,
    session_id: str,
    input_id: str,
) -> DiscussionHeldInputRecord | None:
    """Fetch a held input record by ``(session_id, input_id)`` in the current workspace."""
    ws = current_workspace_id()
    norm_sid = _norm_uuid(session_id)
    with discussion_store._session("get_held_input_by_id") as session:
        row = session.scalar(
            select(SqlDiscussionHeldInput).where(
                SqlDiscussionHeldInput.workspace_id == ws,
                SqlDiscussionHeldInput.session_id == norm_sid,
                SqlDiscussionHeldInput.input_id == input_id,
            )
        )
        return None if row is None else _row_to_held_input(row)


def _is_verified_prefocus_startup_context(
    request: Any,
    session_id: str,
    conversation_store: ConversationStore,
    obligation: DiscussionReleaseObligationRecord,
) -> bool:
    if not isinstance(request, StartupInputContext):
        return False
    target_item_id = request.recovery_id or request.input_id
    if not isinstance(target_item_id, str) or not target_item_id:
        return False
    boundary = conversation_store.transcript_boundary_after_item(session_id, target_item_id)
    if boundary is None or boundary > obligation.join_watermark_seq:
        return False
    item = conversation_store.get_item(session_id, target_item_id)
    return (
        item is not None
        and item.response_id == PENDING_INPUT_RESPONSE_ID
        and item.status in ("in_progress", "incomplete")
    )


def evaluate_focus_ingress(
    *,
    discussion_store: SqlAlchemyDiscussionStore,
    conversation_store: ConversationStore,
    request: Any,
    session_id: str,
    body: SessionEventInput,
) -> FocusIngressDecision:
    """Classify an event arriving at ``_post_event_core`` by purpose against the focus fence."""
    wake_marker = getattr(getattr(request, "state", None), "discussion_wake", None)
    if isinstance(request, Request) and wake_marker is not None:
        validated_wake = _validate_discussion_wake_marker(
            discussion_store, session_id, wake_marker
        )
        if validated_wake is not None:
            return FocusIngressDecision(action="exempt_wake", bound_wake=validated_wake)

    release_marker = getattr(getattr(request, "state", None), "discussion_release", None)
    if isinstance(request, Request) and release_marker is not None:
        if _validate_release_marker(discussion_store, session_id, release_marker):
            return FocusIngressDecision(action="exempt_release")
        raise OmnigentError("Stale discussion release attempt", code=ErrorCode.CONFLICT)

    ob = discussion_store.get_release_obligation(session_id)
    if ob is None or ob.focus_state == FocusState.OPEN:
        return FocusIngressDecision(action="not_focused")

    if _is_verified_prefocus_startup_context(request, session_id, conversation_store, ob):
        return FocusIngressDecision(action="exempt_startup", obligation=ob)

    if body.type in _EXEMPT_EVENT_TYPES:
        return FocusIngressDecision(action="exempt_other", obligation=ob)

    if body.type == "function_call" and body.data.get("evaluate_policy"):
        return FocusIngressDecision(action="exempt_other", obligation=ob)

    if body.type == "message" and body.data.get("role") == "assistant":
        return FocusIngressDecision(action="exempt_other", obligation=ob)

    if body.type == "message" and body.data.get("workflow_answer") is True:
        return FocusIngressDecision(action="exempt_other", obligation=ob)

    if body.type.startswith("external_") and body.type not in _SUBAGENT_START_EVENT_TYPES:
        return FocusIngressDecision(action="exempt_other", obligation=ob)

    if body.type == "interrupt":
        live_wake = discussion_store.get_live_wake_for_session(session_id)
        if live_wake is None:
            raise OmnigentError(
                "Session is in a discussion without an active discussion turn to interrupt.",
                code=ErrorCode.CONFLICT,
            )
        for field_name, wake_attr in (
            ("expected_wake_id", live_wake.wake_id),
            ("expected_turn_id", live_wake.turn_id),
            ("expected_input_id", live_wake.input_id),
            ("expected_response_id", live_wake.response_id),
        ):
            supplied = body.data.get(field_name)
            if supplied is not None and supplied != wake_attr:
                raise OmnigentError(
                    f"Interrupt {field_name} does not match the active discussion turn.",
                    code=ErrorCode.CONFLICT,
                )
        return FocusIngressDecision(
            action="exempt_bound_interrupt",
            bound_wake=live_wake,
            obligation=ob,
        )

    if body.type in _REFUSED_CONTROL_TYPES or body.type in _SUBAGENT_START_EVENT_TYPES:
        raise OmnigentError(
            f"{body.type!r} is not allowed while this session is in a discussion.",
            code=ErrorCode.CONFLICT,
        )

    if body.type == "message" and body.data.get("delivery_mode") == "steer":
        from omnigent.server.routes._sessions.orchestration import SteerRefusedError

        raise SteerRefusedError(
            "session_in_discussion",
            "Session is in a discussion and cannot be steered.",
        )

    if (
        body.type == "message" and body.data.get("role", "user") == "user"
    ) or body.type == "slash_command":
        return FocusIngressDecision(action="hold", obligation=ob)

    return FocusIngressDecision(action="exempt_other", obligation=ob)


def _derive_input_id(body: SessionEventInput) -> str:
    raw_stable = body.data.get("stable_id")
    if isinstance(raw_stable, str) and _HEX32_RE.fullmatch(raw_stable):
        return raw_stable
    peer_id = body.data.get("peer_message_id")
    if isinstance(peer_id, str) and peer_id:
        return uuid.uuid5(uuid.NAMESPACE_URL, f"omnigent:held_peer:{peer_id}").hex
    return uuid.uuid4().hex


def _comparable_held_body(raw_bytes: bytes) -> dict[str, Any] | None:
    try:
        loaded = json.loads(raw_bytes.decode("utf-8"))
    except (ValueError, TypeError, UnicodeDecodeError):
        return None
    if not isinstance(loaded, dict):
        return None
    data = dict(loaded.get("data") or {})
    data.pop("stable_id", None)
    data.pop("runtime_notice", None)
    data.pop("_cancel_generation", None)
    return {
        "type": loaded.get("type"),
        "data": data,
        "model_override": loaded.get("model_override"),
        "tools": loaded.get("tools"),
        "workflow_run_id": loaded.get("workflow_run_id"),
    }


def _held_retry_matches(
    discussion_store: SqlAlchemyDiscussionStore,
    existing: DiscussionHeldInputRecord,
    *,
    discussion_id: str,
    acting_user_id: str | None,
    event_type: str,
    payload_bytes: bytes,
) -> bool:
    if existing.acting_user_id != acting_user_id:
        raise OmnigentError(
            "stable_id already names another author's held input in this session",
            code=ErrorCode.CONFLICT,
        )
    if existing.inline_payload is None and existing.artifact_state == ArtifactState.WRITING:
        raise OmnigentError(
            "Held input upload is still in progress; retry shortly.",
            code=ErrorCode.CONFLICT,
        )
    if existing.discussion_id != discussion_id:
        return False
    if existing.replay_state == HeldReplayState.FAILED:
        return False
    if existing.event_type != event_type:
        return False
    if existing.inline_payload is None and existing.artifact_state != ArtifactState.COMMITTED:
        return False
    try:
        existing_bytes = discussion_store.read_held_payload(existing)
    except OmnigentError:
        return False
    return _comparable_held_body(existing_bytes) == _comparable_held_body(payload_bytes)


def _classify_held_producer(
    body: SessionEventInput,
    *,
    request: Any | None = None,
    trusted_peer: bool = False,
    explicit_kind: HeldProducerKind | None = None,
) -> HeldProducerKind:
    if explicit_kind is not None:
        return explicit_kind
    if trusted_peer or body.data.get("peer_message_id"):
        return HeldProducerKind.PEER
    user_text = _extract_user_text(body.data)
    if user_text.startswith(_SUBAGENT_WAKE_PREFIX):
        return HeldProducerKind.CHILD_NOTICE
    is_server_notice = bool(
        request is not None
        and (
            getattr(getattr(request, "state", None), "runtime_notice", False)
            or body.data.get("_runtime_notice") is True
            or body.data.get("runtime_notice") is True
        )
    )
    if (
        is_server_notice
        or body.data.get("_runtime_notice") is True
        or body.data.get("runtime_notice") is True
    ):
        return HeldProducerKind.RUNTIME_NOTICE
    return HeldProducerKind.COMPOSER


def _serialize_held_body(body: SessionEventInput, *, input_id: str) -> bytes:
    """Serialize *body* losslessly after stripping SDK peer attempt metadata and ``created_by``."""
    payload = body.model_dump(mode="json")
    data = dict(payload.get("data") or {})
    # #6: SDK peer handoff strips peer_delivery / sdk_peer_delivery so replay persists normally.
    data.pop("peer_delivery", None)
    data.pop("sdk_peer_delivery", None)
    data["stable_id"] = input_id
    payload["data"] = data
    # Replay supplies acting_user_id directly; body.created_by would require a runner header.
    payload["created_by"] = None
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _build_producer_context(
    body: SessionEventInput,
    *,
    request: Any | None = None,
    trusted_peer: bool = False,
    correlation_id: str | None = None,
    scheduled_run_override: Any | None = None,
    created_by: str | None = None,
) -> dict[str, Any]:
    ctx: dict[str, Any] = {}
    origin = getattr(request, "peer_origin", None) or getattr(
        getattr(request, "state", None), "peer_origin", None
    )
    if origin is not None:
        ctx["peer_origin"] = origin.model_dump()
    if trusted_peer or body.data.get("peer_message_id"):
        ctx["trusted_peer"] = True
    peer_id = body.data.get("peer_message_id")
    if isinstance(peer_id, str) and peer_id:
        ctx["peer_message_id"] = peer_id
    is_runtime_notice = bool(
        getattr(getattr(request, "state", None), "runtime_notice", False)
        or body.data.get("runtime_notice") is True
        or body.data.get("_runtime_notice") is True
    )
    if is_runtime_notice:
        ctx["runtime_notice"] = True
    if body.data.get("_runtime_notice") is True:
        ctx["notice_turn"] = True
    sched = (
        scheduled_run_override if scheduled_run_override is not None else current_scheduled_run()
    )
    if sched is not None:
        if hasattr(sched, "model_dump"):
            ctx["scheduled_run"] = sched.model_dump()
        elif isinstance(sched, dict):
            ctx["scheduled_run"] = dict(sched)
    if correlation_id:
        ctx["correlation_id"] = correlation_id
    if created_by:
        ctx["created_by"] = created_by
    if request is not None and hasattr(request, "headers"):
        bg_title = request.headers.get("x-omnigent-background-session-titles")
        if isinstance(bg_title, str) and bg_title:
            ctx["headers"] = {"x-omnigent-background-session-titles": bg_title}
    return ctx


def hold_event_for_discussion(
    *,
    discussion_store: SqlAlchemyDiscussionStore,
    session_id: str,
    obligation: DiscussionReleaseObligationRecord,
    body: SessionEventInput,
    acting_user_id: str | None,
    request: Any | None = None,
    trusted_peer: bool = False,
    explicit_kind: HeldProducerKind | None = None,
    input_id: str | None = None,
    cancel_generation: int | None = None,
    correlation_id: str | None = None,
    scheduled_run_override: Any | None = None,
    created_by: str | None = None,
    now_ms: int | None = None,
) -> dict[str, Any] | None:
    """Enqueue *body* under *session_id*'s focus fence or return ``None`` if just opened."""
    resolved_input_id = input_id or _derive_input_id(body)
    producer_kind = _classify_held_producer(
        body,
        request=request,
        trusted_peer=trusted_peer,
        explicit_kind=explicit_kind,
    )
    payload_bytes = _serialize_held_body(body, input_id=resolved_input_id)
    producer_context = _build_producer_context(
        body,
        request=request,
        trusted_peer=trusted_peer,
        correlation_id=correlation_id,
        scheduled_run_override=scheduled_run_override,
        created_by=created_by,
    )
    if "peer_origin" in producer_context:
        producer_kind = HeldProducerKind.PEER
    raw_cancel = body.data.get("_cancel_generation")
    effective_cancel = (
        cancel_generation
        if cancel_generation is not None
        else (raw_cancel if type(raw_cancel) is int else None)
    )
    try:
        record, created = discussion_store.enqueue_held_input(
            session_id=session_id,
            discussion_id=obligation.discussion_id,
            input_id=resolved_input_id,
            producer_kind=producer_kind,
            acting_user_id=acting_user_id,
            event_type=body.type,
            payload_bytes=payload_bytes,
            producer_context=producer_context,
            cancel_generation=effective_cancel,
            now_ms=now_ms if now_ms is not None else _now_ms(),
        )
        if not created and not _held_retry_matches(
            discussion_store,
            record,
            discussion_id=obligation.discussion_id,
            acting_user_id=acting_user_id,
            event_type=body.type,
            payload_bytes=payload_bytes,
        ):
            fresh_id = uuid.uuid4().hex
            fresh_payload = _serialize_held_body(body, input_id=fresh_id)
            record, _ = discussion_store.enqueue_held_input(
                session_id=session_id,
                discussion_id=obligation.discussion_id,
                input_id=fresh_id,
                producer_kind=producer_kind,
                acting_user_id=acting_user_id,
                event_type=body.type,
                payload_bytes=fresh_payload,
                producer_context=producer_context,
                cancel_generation=effective_cancel,
                now_ms=now_ms if now_ms is not None else _now_ms(),
            )
    except OmnigentError as exc:
        if exc.code == ErrorCode.CONFLICT and not discussion_store.has_unresolved_focus(
            session_id
        ):
            # Fence raced to OPEN between initial check and row lock; caller proceeds normally.
            return None
        raise
    return make_held_discussion_response(record.input_id)


def hold_direct_dispatch_if_focused(
    *,
    discussion_store: SqlAlchemyDiscussionStore | None,
    session_id: str,
    body: SessionEventInput,
    producer_kind: HeldProducerKind,
    acting_user_id: str | None,
    input_id: str | None = None,
    cancel_generation: int | None = None,
    correlation_id: str | None = None,
    scheduled_run_override: Any | None = None,
    headers: Mapping[str, str] | None = None,
    now_ms: int | None = None,
) -> dict[str, Any] | None:
    """Hold a direct-dispatch producer event if *session_id* has an unresolved focus fence."""
    if discussion_store is None:
        return None
    ob = discussion_store.get_release_obligation(session_id)
    if ob is None or ob.focus_state == FocusState.OPEN:
        return None
    fake_req = None
    if headers:
        fake_req = type("_HeaderHolder", (), {"headers": headers, "state": None})()
    return hold_event_for_discussion(
        discussion_store=discussion_store,
        session_id=session_id,
        obligation=ob,
        body=body,
        acting_user_id=acting_user_id,
        request=fake_req,
        trusted_peer=False,
        explicit_kind=producer_kind,
        input_id=input_id,
        cancel_generation=cancel_generation,
        correlation_id=correlation_id,
        scheduled_run_override=scheduled_run_override,
        now_ms=now_ms,
    )


def scheduled_input_id(run_id: str | None, session_id: str, task_id: str) -> str:
    """Derive a deterministic 32-hex ``stable_id`` for a scheduled dispatch."""
    key = f"omnigent:held_sched:{run_id or task_id}:{session_id}"
    return uuid.uuid5(uuid.NAMESPACE_URL, key).hex


def _fail_notice_id(session_id: str, input_id: str) -> str:
    return uuid.uuid5(uuid.NAMESPACE_URL, f"omnigent:held_fail_notice:{session_id}:{input_id}").hex


def slash_receipt_id(session_id: str, input_id: str) -> str:
    """Return the deterministic receipt item id confirming runner acceptance of a slash input."""
    return uuid.uuid5(uuid.NAMESPACE_URL, f"omnigent:slash_receipt:{session_id}:{input_id}").hex


def _safe_public_reason(reason: str) -> str:
    cleaned = reason.strip().lower()
    if _SAFE_REASON_CODE_RE.fullmatch(cleaned):
        return cleaned
    return "delivery_failed"


def _safe_policy_reason_code(raw: Any) -> str:
    if isinstance(raw, str):
        cleaned = raw.strip().lower()
        if _SAFE_POLICY_REASON_RE.fullmatch(cleaned):
            return cleaned
    return "policy_denied"


def _synthetic_release_request(
    session_id: str,
    app: Any,
    *,
    ob: DiscussionReleaseObligationRecord,
    held: DiscussionHeldInputRecord,
    worker_id: str,
    attempt_id: str | None = None,
) -> Request:
    ctx = held.producer_context
    runtime_notice = bool(ctx.get("runtime_notice"))
    raw_headers: list[tuple[bytes, bytes]] = []
    ctx_headers = ctx.get("headers")
    if isinstance(ctx_headers, Mapping):
        for k, v in ctx_headers.items():
            if isinstance(k, str) and isinstance(v, str):
                raw_headers.append((k.lower().encode("latin-1"), v.encode("latin-1")))
    req = Request(
        {
            "type": "http",
            "method": "POST",
            "path": f"/v1/sessions/{session_id}/events",
            "headers": raw_headers,
            "query_string": b"",
            "app": app,
            "scheme": "http",
            "root_path": "",
            "client": None,
            "server": None,
            "state": {"runtime_notice": runtime_notice},
        }
    )
    req.state.peer_producer = held.producer_kind == HeldProducerKind.PEER
    if "peer_origin" in ctx:
        from omnigent.entities.conversation import PeerInputOrigin

        req.state.peer_origin = PeerInputOrigin.model_validate(ctx["peer_origin"])
    req.state.discussion_release = {
        "session_id": session_id,
        "fence_generation": ob.fence_generation,
        "held_seq": held.seq,
        "attempt_id": attempt_id or held.replay_attempt_id,
        "worker_id": worker_id,
        "input_id": held.input_id,
    }
    return req


def _reconstruct_held_event(
    store: SqlAlchemyDiscussionStore,
    held: DiscussionHeldInputRecord,
) -> SessionEventInput:
    raw = store.read_held_payload(held)
    loaded = json.loads(raw.decode("utf-8"))
    data = dict(loaded.get("data") or {})
    data["stable_id"] = held.input_id
    if held.cancel_generation is not None and "_cancel_generation" not in data:
        data["_cancel_generation"] = held.cancel_generation
    if held.producer_context.get("notice_turn") is True:
        data["_runtime_notice"] = True
    if held.producer_context.get("runtime_notice") is True:
        data["runtime_notice"] = True
    peer_id = held.producer_context.get("peer_message_id")
    if isinstance(peer_id, str) and peer_id and "peer_message_id" not in data:
        data["peer_message_id"] = peer_id
    return SessionEventInput(
        type=str(loaded.get("type") or held.event_type),
        data=data,
        model_override=loaded.get("model_override"),
        tools=loaded.get("tools"),
        created_by=None,
        workflow_run_id=loaded.get("workflow_run_id"),
    )


def _quoted_resend_preview(
    store: SqlAlchemyDiscussionStore, held: DiscussionHeldInputRecord
) -> str:
    try:
        raw = store.read_held_payload(held)
        loaded = json.loads(raw.decode("utf-8"))
        data = loaded.get("data") or {}
        text = _extract_user_text(data)
        if not text and isinstance(data.get("command"), str):
            text = str(data.get("command") or "")
        snippet = redact_log_text(" ".join(text.split()))[:160]
        return json.dumps(snippet, ensure_ascii=False)
    except (OmnigentError, OSError, ValueError, TypeError, UnicodeDecodeError):
        return json.dumps(f"[{held.event_type}]", ensure_ascii=False)


class DiscussionFocusManager:
    """Owns focus label projection, strict head-of-line release drain, and flag-off recovery."""

    def __init__(
        self,
        *,
        discussion_store: SqlAlchemyDiscussionStore,
        conversation_store: ConversationStore,
        app: Any | None = None,
        post_event_fn: Callable[..., Awaitable[dict[str, Any]]] | None = None,
        reconcile_fn: (
            Callable[[str, DiscussionHeldInputRecord], Awaitable[str | None]] | None
        ) = None,
        worker_id: str | None = None,
        clock_ms: Callable[[], int] | None = None,
        reconcile_grace_ms: int = _DEFAULT_RECONCILE_GRACE_MS,
        lease_ttl_s: int = _DEFAULT_LEASE_TTL_S,
    ) -> None:
        self._store = discussion_store
        self._conversations = conversation_store
        self._app = app
        self._post_event_fn = post_event_fn
        self._reconcile_fn = reconcile_fn
        self._worker_id = worker_id or f"focus_{uuid.uuid4().hex[:12]}"
        self._clock_ms = clock_ms or _now_ms
        self._reconcile_grace_ms = reconcile_grace_ms
        self._lease_ttl_s = lease_ttl_s
        self._barriers: weakref.WeakValueDictionary[tuple[int, str], asyncio.Lock] = (
            weakref.WeakValueDictionary()
        )
        self._pending_label_repairs: set[tuple[int, str]] = set()
        self._dirty_sessions: set[tuple[int, str]] = set()
        self._stale_label_sweep_done = False
        self._last_stale_label_sweep_ms = 0
        self._dirty_rescan_due = False

    def notify_active_change(
        self,
        *,
        workspace_id: int | None = None,
        session_ids: Sequence[str] = (),
    ) -> None:
        """Schedule changed sessions (or a bounded active sweep when unspecified)."""
        if session_ids:
            ws = current_workspace_id() if workspace_id is None else workspace_id
            for sid in session_ids:
                self._dirty_sessions.add((ws, sid))
        else:
            self._dirty_rescan_due = True

    def session_barrier(self, session_id: str) -> asyncio.Lock:
        """Return the in-replica lock serializing drain work for ``(workspace_id, session_id)``."""
        key = (current_workspace_id(), session_id)
        lock = self._barriers.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._barriers[key] = lock
        return lock

    def _effective_post_event(self) -> Callable[..., Awaitable[dict[str, Any]]] | None:
        if self._post_event_fn is not None:
            return self._post_event_fn
        if self._app is not None:
            fn = getattr(self._app.state, "discussion_post_event_impl", None)
            if fn is not None:
                return fn
        return None

    async def run_once(self, *, batch_limit: int = _DEFAULT_BATCH_LIMIT) -> int:
        """Sweep draining/dirty obligations across workspaces; return remaining count."""
        for ws_id, sid in list(self._pending_label_repairs):
            with workspace_scope(ws_id):
                if await self.reconcile_label(sid, force=True):
                    self._pending_label_repairs.discard((ws_id, sid))

        now = self._clock_ms()
        seen_workspaces: set[int] = {current_workspace_id()}

        dirty_batch = list(self._dirty_sessions)
        self._dirty_sessions.clear()
        for ws_id, sid in dirty_batch:
            seen_workspaces.add(ws_id)
            with workspace_scope(ws_id):
                await self.drain_session(sid)

        dirty_labels = await asyncio.to_thread(
            self._sweep_label_sync_needed_all_workspaces, limit=batch_limit
        )
        for ws_id, sid in dirty_labels:
            seen_workspaces.add(ws_id)
            with workspace_scope(ws_id):
                await self.reconcile_label(sid)

        periodic_recovery = (
            not self._stale_label_sweep_done
            or (now - self._last_stale_label_sweep_ms) >= _STALE_LABEL_RESCAN_MS
        )
        include_active = self._dirty_rescan_due or periodic_recovery
        sweep_states = (
            (FocusState.ACTIVE, FocusState.DRAINING) if include_active else (FocusState.DRAINING,)
        )

        cursor: str | None = None
        draining_workspaces: set[int] = set()
        while True:
            page = await asyncio.to_thread(
                self._store.sweep_release_obligations_all_workspaces,
                focus_states=sweep_states,
                limit=batch_limit,
                after=cursor,
            )
            for ws_id, sid in page.items:
                seen_workspaces.add(ws_id)
                draining_workspaces.add(ws_id)
                with workspace_scope(ws_id):
                    await self.drain_session(sid)
            if not page.has_more:
                break
            cursor = page.next_cursor

        if self._dirty_rescan_due:
            self._dirty_rescan_due = False

        if self._store._artifact_store is not None:
            for ws_id in sorted(draining_workspaces):
                with workspace_scope(ws_id):
                    await asyncio.to_thread(
                        self._reclaim_deleting_held_artifacts_sync, limit=batch_limit
                    )

        if periodic_recovery:
            try:
                active_ws = await asyncio.to_thread(self._conversations.list_active_workspace_ids)
                seen_workspaces.update(active_ws)
            except (OmnigentError, OSError, RuntimeError, ValueError):
                pass
            for ws_id in sorted(seen_workspaces):
                with workspace_scope(ws_id):
                    if self._store._artifact_store is not None:
                        await asyncio.to_thread(
                            self._reclaim_deleting_held_artifacts_sync, limit=batch_limit
                        )
                    skip_sids = {sid for w, sid in self._pending_label_repairs if w == ws_id}
                    failed_sids = await asyncio.to_thread(
                        self._reconcile_stale_open_labels_sync,
                        skip_session_ids=skip_sids,
                    )
                    for sid in failed_sids:
                        self._pending_label_repairs.add((ws_id, sid))
            self._stale_label_sweep_done = True
            self._last_stale_label_sweep_ms = now

        rem = await asyncio.to_thread(
            self._store.sweep_release_obligations_all_workspaces,
            focus_states=(FocusState.DRAINING,),
            limit=1,
        )
        return len(rem.items) + len(self._pending_label_repairs) + len(self._dirty_sessions)

    def _sweep_label_sync_needed_all_workspaces(self, *, limit: int) -> list[tuple[int, str]]:
        capped = max(1, min(limit, _DEFAULT_BATCH_LIMIT))
        with self._store._session("sweep_label_sync_needed") as session:
            rows = session.execute(
                select(
                    SqlDiscussionReleaseObligation.workspace_id,
                    SqlDiscussionReleaseObligation.session_id,
                )
                .where(SqlDiscussionReleaseObligation.label_sync_needed.is_(True))
                .limit(capped)
            ).all()
            return [(int(r[0]), str(r[1])) for r in rows]

    def _reclaim_deleting_held_artifacts_sync(self, *, limit: int) -> int:
        store = self._store._artifact_store
        if store is None:
            return 0
        ws = current_workspace_id()
        capped = max(1, min(limit, _DEFAULT_BATCH_LIMIT))
        with self._store._session("find_deleting_held_artifacts") as session:
            rows = session.execute(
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
        deleting = [(str(r[0]), int(r[1]), r[2]) for r in rows]
        if not deleting:
            return 0
        reclaimed: list[tuple[str, int]] = []
        for sid, seq, key in deleting:
            if key is None:
                reclaimed.append((sid, seq))
                continue
            try:
                store.delete(key)
            except FileNotFoundError:
                reclaimed.append((sid, seq))
            except OmnigentError as exc:
                if exc.code == ErrorCode.NOT_FOUND:
                    reclaimed.append((sid, seq))
                else:
                    _logger.warning(
                        "Failed to delete held payload artifact %s for session=%s seq=%s",
                        key,
                        sid,
                        seq,
                        exc_info=True,
                    )
            except (OSError, RuntimeError, ValueError):
                _logger.warning(
                    "Failed to delete held payload artifact %s for session=%s seq=%s",
                    key,
                    sid,
                    seq,
                    exc_info=True,
                )
            else:
                reclaimed.append((sid, seq))
        if not reclaimed:
            return 0

        def finish(session: Session) -> int:
            cnt = 0
            for sid, seq in reclaimed:
                res = session.execute(
                    update(SqlDiscussionHeldInput)
                    .where(
                        SqlDiscussionHeldInput.workspace_id == ws,
                        SqlDiscussionHeldInput.session_id == sid,
                        SqlDiscussionHeldInput.seq == seq,
                        SqlDiscussionHeldInput.artifact_state == int(ArtifactState.DELETING),
                    )
                    .values(
                        artifact_state=int(ArtifactState.NONE),
                        payload_artifact_key=None,
                    )
                )
                cnt += getattr(res, "rowcount", 0) or 0
            return cnt

        return run_write_transaction(self._store._session, "clear_deleting_held_artifacts", finish)

    def _reconcile_stale_open_labels_sync(
        self, *, skip_session_ids: set[str] | None = None
    ) -> list[str]:
        """Clear residual ``omnigent.discussion_focus`` labels whose obligation is OPEN."""
        try:
            labelled = self._conversations.list_label_values(DISCUSSION_FOCUS_LABEL)
        except (OmnigentError, OSError, RuntimeError, ValueError):
            return []
        now = self._clock_ms()
        failed_sids: list[str] = []
        for sid in list(labelled):
            if skip_session_ids and sid in skip_session_ids:
                continue
            ob = self._store.get_release_obligation(sid)
            if ob is None or ob.focus_state == FocusState.OPEN:
                try:
                    self._conversations.delete_label(sid, DISCUSSION_FOCUS_LABEL)
                    synced = True
                    if ob is not None and ob.label_sync_needed:
                        synced = self._store.mark_obligation_label_synced(
                            sid, fence_generation=ob.fence_generation, now_ms=now
                        )
                    latest = self._store.get_release_obligation(sid)
                    if not synced or (
                        latest is not None
                        and (
                            latest.focus_state != FocusState.OPEN
                            or (ob is not None and latest.fence_generation != ob.fence_generation)
                        )
                    ):
                        failed_sids.append(sid)
                except (OmnigentError, OSError, RuntimeError, ValueError, TypeError) as exc:
                    _logger.warning(
                        "Failed to clear stale focus projection label on session=%s err=%s",
                        sid,
                        type(exc).__name__,
                    )
                    failed_sids.append(sid)
        return failed_sids

    async def reconcile_label(self, session_id: str, *, force: bool = False) -> bool:
        """Project ``omnigent.discussion_focus`` from authoritative obligation state."""
        force_repair = force
        for _ in range(3):
            ob = await asyncio.to_thread(self._store.get_release_obligation, session_id)
            if ob is None:
                if force_repair:
                    try:
                        await asyncio.to_thread(
                            self._conversations.delete_label,
                            session_id,
                            DISCUSSION_FOCUS_LABEL,
                        )
                    except (OmnigentError, OSError, RuntimeError, ValueError, TypeError) as exc:
                        _logger.warning(
                            "Focus label delete repair failed for session=%s err=%s",
                            session_id,
                            type(exc).__name__,
                        )
                        self._pending_label_repairs.add((current_workspace_id(), session_id))
                        return False
                self._pending_label_repairs.discard((current_workspace_id(), session_id))
                return True
            if not ob.label_sync_needed and not force_repair:
                return True
            desired = _desired_focus_label(ob)
            try:
                if desired is None:
                    await asyncio.to_thread(
                        self._conversations.delete_label,
                        session_id,
                        DISCUSSION_FOCUS_LABEL,
                    )
                else:
                    await asyncio.to_thread(
                        self._conversations.set_labels,
                        session_id,
                        {DISCUSSION_FOCUS_LABEL: desired},
                    )
            except (OmnigentError, OSError, RuntimeError, ValueError, TypeError) as exc:
                _logger.warning(
                    "Focus label projection update failed for session=%s err=%s (will retry)",
                    session_id,
                    type(exc).__name__,
                )
                self._pending_label_repairs.add((current_workspace_id(), session_id))
                return False
            now = self._clock_ms()
            synced = await asyncio.to_thread(
                self._store.mark_obligation_label_synced,
                session_id,
                fence_generation=ob.fence_generation,
                now_ms=now,
            )
            if synced:
                self._pending_label_repairs.discard((current_workspace_id(), session_id))
                return True
            # Generation raced after our write; repair current generation even if its flag cleared.
            force_repair = True
        self._pending_label_repairs.add((current_workspace_id(), session_id))
        return False

    async def drain_session(self, session_id: str) -> FocusState | None:
        """Advance focus release for *session_id* under lease + ``session_barrier``."""
        async with self.session_barrier(session_id):
            now = self._clock_ms()
            pre_ob = await asyncio.to_thread(self._store.get_release_obligation, session_id)
            if pre_ob is None:
                return None
            if pre_ob.focus_state == FocusState.OPEN:
                if pre_ob.label_sync_needed:
                    await self.reconcile_label(session_id)
                return FocusState.OPEN
            if pre_ob.focus_state == FocusState.ACTIVE:
                disc = await asyncio.to_thread(self._store.get_discussion, pre_ob.discussion_id)
                should_drain = (
                    disc is None
                    or disc.delete_fenced_at is not None
                    or disc.status == DiscussionStatus.ADJOURNED
                )
                if not should_drain:
                    if pre_ob.label_sync_needed:
                        await self.reconcile_label(session_id)
                    return FocusState.ACTIVE

            ob = await asyncio.to_thread(
                self._claim_release_lease,
                session_id,
                now_ms=now,
            )
            if ob is None:
                return None

            if ob.focus_state == FocusState.OPEN:
                await self.reconcile_label(session_id)
                return FocusState.OPEN

            if ob.focus_state == FocusState.ACTIVE:
                disc = await asyncio.to_thread(self._store.get_discussion, ob.discussion_id)
                should_drain = (
                    disc is None
                    or disc.delete_fenced_at is not None
                    or disc.status == DiscussionStatus.ADJOURNED
                )
                if not should_drain:
                    await self.reconcile_label(session_id)
                    return FocusState.ACTIVE
                moved = await asyncio.to_thread(
                    self._store.transition_obligation_draining,
                    session_id,
                    discussion_id=ob.discussion_id,
                    now_ms=now,
                )
                if moved is None:
                    return None
                ob = moved

            await self.reconcile_label(session_id)

            while ob.focus_state == FocusState.DRAINING:
                now = self._clock_ms()
                ob = await asyncio.to_thread(self._claim_release_lease, session_id, now_ms=now)
                if ob is None or ob.focus_state != FocusState.DRAINING:
                    break

                oldest = await asyncio.to_thread(
                    self._store.peek_oldest_incomplete_held_input, session_id
                )
                if oldest is None:
                    opened = await asyncio.to_thread(
                        self._store.atomic_open_obligation_if_empty,
                        session_id,
                        expected_fence_generation=ob.fence_generation,
                        now_ms=now,
                    )
                    if opened:
                        await self.reconcile_label(session_id)
                        return FocusState.OPEN
                    continue

                if oldest.replay_state in (
                    HeldReplayState.DISPATCHING,
                    HeldReplayState.UNCERTAIN,
                ):
                    settled_outcome = await self._reconcile_head_row(ob, oldest, now_ms=now)
                    if settled_outcome == "still_uncertain":
                        # Strict head-of-line blocking: never advance past an unresolved head row.
                        return FocusState.DRAINING
                    continue

                # oldest.replay_state == HELD
                post_fn = self._effective_post_event()
                if post_fn is None:
                    return FocusState.DRAINING

                attempt_id = uuid.uuid4().hex
                claimed = await asyncio.to_thread(
                    self._claim_next_held_with_lease,
                    session_id,
                    attempt_id=attempt_id,
                    expected_fence_generation=ob.fence_generation,
                    now_ms=now,
                )
                if claimed is None:
                    repeeked = await asyncio.to_thread(
                        self._store.peek_oldest_incomplete_held_input, session_id
                    )
                    if (
                        repeeked is not None
                        and repeeked.seq == oldest.seq
                        and repeeked.replay_state == HeldReplayState.HELD
                    ):
                        is_stale_unclaimable = (
                            repeeked.inline_payload is None
                            and repeeked.artifact_state != ArtifactState.COMMITTED
                            and (
                                repeeked.artifact_state != ArtifactState.WRITING
                                or (now - repeeked.created_at) >= _WRITING_ARTIFACT_TIMEOUT_MS
                            )
                        )
                        if is_stale_unclaimable:
                            stale_claim = await asyncio.to_thread(
                                self._claim_stale_writing_held_with_lease,
                                session_id,
                                seq=repeeked.seq,
                                attempt_id=attempt_id,
                                expected_fence_generation=ob.fence_generation,
                                now_ms=now,
                            )
                            if stale_claim is not None:
                                await asyncio.to_thread(
                                    self._delete_held_artifact_blob,
                                    stale_claim.payload_artifact_key,
                                )
                                if not await self._mark_failed_with_notice(
                                    ob,
                                    stale_claim,
                                    attempt_id=attempt_id,
                                    reason="payload_unavailable:incomplete_upload",
                                    now_ms=now,
                                    clear_artifact=True,
                                ):
                                    return FocusState.DRAINING
                                continue
                        return FocusState.DRAINING
                    continue

                if not await self._dispatch_claimed_row(
                    ob, claimed, attempt_id=attempt_id, post_fn=post_fn
                ):
                    return FocusState.DRAINING

            latest = await asyncio.to_thread(self._store.get_release_obligation, session_id)
            return None if latest is None else latest.focus_state

    async def _dispatch_claimed_row(
        self,
        ob: DiscussionReleaseObligationRecord,
        claimed: DiscussionHeldInputRecord,
        *,
        attempt_id: str,
        post_fn: Callable[..., Awaitable[dict[str, Any]]],
    ) -> bool:
        session_id = ob.session_id
        now = self._clock_ms()
        try:
            event_body = await asyncio.to_thread(_reconstruct_held_event, self._store, claimed)
        except (OmnigentError, OSError, ValueError, TypeError, UnicodeDecodeError) as exc:
            _logger.warning(
                "Held input reconstruction failed for session=%s seq=%s err=%s",
                session_id,
                claimed.seq,
                type(exc).__name__,
            )
            return await self._mark_failed_with_notice(
                ob,
                claimed,
                attempt_id=attempt_id,
                reason=f"payload_unavailable:{type(exc).__name__}",
                now_ms=now,
            )

        req = _synthetic_release_request(
            session_id,
            self._app,
            ob=ob,
            held=claimed,
            worker_id=self._worker_id,
            attempt_id=attempt_id,
        )
        trusted_peer = bool(claimed.producer_context.get("trusted_peer"))
        sched_run = parse_scheduled_run(claimed.producer_context.get("scheduled_run"))

        try:
            with scheduled_run_scope(sched_run, session_id=session_id):
                result = await post_fn(
                    req,
                    session_id,
                    event_body,
                    acting_user_id=claimed.acting_user_id,
                    trusted_peer=trusted_peer,
                )
        except OmnigentError as exc:
            if exc.code == ErrorCode.WRONG_REPLICA:
                await asyncio.to_thread(
                    self._revert_held_to_held,
                    session_id,
                    seq=claimed.seq,
                    attempt_id=attempt_id,
                    expected_fence_generation=ob.fence_generation,
                    now_ms=self._clock_ms(),
                )
                await asyncio.to_thread(
                    self._relinquish_release_lease,
                    session_id,
                    now_ms=self._clock_ms(),
                )
                return False
            if exc.code in {
                ErrorCode.INVALID_INPUT,
                ErrorCode.FORBIDDEN,
                ErrorCode.UNAUTHORIZED,
                ErrorCode.NOT_FOUND,
                ErrorCode.CONFLICT,
                ErrorCode.QUOTA_STOPPED,
            }:
                if exc.code == ErrorCode.CONFLICT and not await asyncio.to_thread(
                    self._holds_active_lease,
                    session_id,
                    ob.fence_generation,
                    self._clock_ms(),
                ):
                    return False
                return await self._mark_failed_with_notice(
                    ob,
                    claimed,
                    attempt_id=attempt_id,
                    reason=f"error:{_safe_policy_reason_code(exc.code)}",
                    now_ms=self._clock_ms(),
                )
            return await self._handle_ambiguous_dispatch_error(
                ob, claimed, attempt_id=attempt_id, exc=exc
            )
        except HTTPException as exc:
            if 400 <= exc.status_code < 500:
                return await self._mark_failed_with_notice(
                    ob,
                    claimed,
                    attempt_id=attempt_id,
                    reason=f"http_{exc.status_code}",
                    now_ms=self._clock_ms(),
                )
            return await self._handle_ambiguous_dispatch_error(
                ob, claimed, attempt_id=attempt_id, exc=exc
            )
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            return await self._handle_ambiguous_dispatch_error(
                ob, claimed, attempt_id=attempt_id, exc=exc, pre_send_connect=True
            )
        except (httpx.HTTPError, ConnectionError, TimeoutError, OSError, RuntimeError) as exc:
            return await self._handle_ambiguous_dispatch_error(
                ob, claimed, attempt_id=attempt_id, exc=exc
            )

        now = self._clock_ms()
        if isinstance(result, dict):
            if result.get("reason") == "subtree_cancelled":
                await asyncio.to_thread(
                    self._settle_held_with_lease,
                    session_id,
                    seq=claimed.seq,
                    attempt_id=attempt_id,
                    new_state=HeldReplayState.DELIVERED,
                    advance_cursor=True,
                    now_ms=now,
                    expected_fence_generation=ob.fence_generation,
                )
                return True
            if result.get("denied") is True:
                safe_policy = _safe_policy_reason_code(result.get("reason"))
                return await self._mark_failed_with_notice(
                    ob,
                    claimed,
                    attempt_id=attempt_id,
                    reason=f"denied:{safe_policy}",
                    now_ms=now,
                )
            if result.get("forwarded") is True or isinstance(result.get("pending_id"), str):
                await asyncio.to_thread(
                    self._settle_held_with_lease,
                    session_id,
                    seq=claimed.seq,
                    attempt_id=attempt_id,
                    new_state=HeldReplayState.DELIVERED,
                    advance_cursor=True,
                    now_ms=now,
                    expected_fence_generation=ob.fence_generation,
                )
                return True
            if result.get("delivery_outcome") == HELD_DISCUSSION_OUTCOME:
                await asyncio.to_thread(
                    self._revert_held_to_held,
                    session_id,
                    seq=claimed.seq,
                    attempt_id=attempt_id,
                    expected_fence_generation=ob.fence_generation,
                    now_ms=now,
                )
                return False
            if result.get("forwarded") is False:
                return await self._mark_failed_with_notice(
                    ob,
                    claimed,
                    attempt_id=attempt_id,
                    reason="not_forwarded",
                    now_ms=now,
                )

        await asyncio.to_thread(
            self._settle_held_with_lease,
            session_id,
            seq=claimed.seq,
            attempt_id=attempt_id,
            new_state=HeldReplayState.UNCERTAIN,
            advance_cursor=False,
            now_ms=now,
            expected_fence_generation=ob.fence_generation,
        )
        return True

    async def _handle_ambiguous_dispatch_error(
        self,
        ob: DiscussionReleaseObligationRecord,
        claimed: DiscussionHeldInputRecord,
        *,
        attempt_id: str,
        exc: Exception,
        pre_send_connect: bool = False,
    ) -> bool:
        now = self._clock_ms()
        session_id = ob.session_id
        _logger.warning(
            "Held input replay encountered transport/runtime error for session=%s seq=%s err=%s",
            session_id,
            claimed.seq,
            type(exc).__name__,
        )
        if pre_send_connect or (
            isinstance(exc, OmnigentError) and exc.code == ErrorCode.RUNNER_UNAVAILABLE
        ):
            # If no pre-forward persist_input row exists, the runner was never reached;
            # reverting to HELD is safe.
            persisted = await asyncio.to_thread(
                self._conversations.get_item, session_id, claimed.input_id
            )
            if persisted is None:
                await asyncio.to_thread(
                    self._revert_held_to_held,
                    session_id,
                    seq=claimed.seq,
                    attempt_id=attempt_id,
                    expected_fence_generation=ob.fence_generation,
                    now_ms=now,
                )
                return False
        await asyncio.to_thread(
            self._settle_held_with_lease,
            session_id,
            seq=claimed.seq,
            attempt_id=attempt_id,
            new_state=HeldReplayState.UNCERTAIN,
            advance_cursor=False,
            now_ms=now,
            expected_fence_generation=ob.fence_generation,
        )
        return True

    async def _reconcile_head_row(
        self,
        ob: DiscussionReleaseObligationRecord,
        head: DiscussionHeldInputRecord,
        *,
        now_ms: int,
    ) -> str:
        """Reconcile a stale ``DISPATCHING`` or ``UNCERTAIN`` head row via correlated receipts."""
        session_id = ob.session_id
        pending_notice = head.producer_context.get("pending_fail_notice")
        if isinstance(pending_notice, Mapping):
            pending_attempt = (
                str(pending_notice["attempt_id"])
                if isinstance(pending_notice.get("attempt_id"), str)
                else head.replay_attempt_id
            )
            pending_reason = _safe_public_reason(
                str(pending_notice.get("reason") or "delivery_failed")
            )
            pending_preview = (
                str(pending_notice["preview"])
                if isinstance(pending_notice.get("preview"), str)
                else None
            )
            ok = await self._deliver_fail_notice_and_settle(
                ob,
                head,
                attempt_id=pending_attempt,
                safe_reason=pending_reason,
                preview=pending_preview,
                now_ms=now_ms,
            )
            return "failed" if ok else "still_uncertain"

        attempt_id = head.replay_attempt_id
        verdict = await self._check_correlated_receipts(session_id, head, now_ms=now_ms)
        if verdict == "delivered":
            await asyncio.to_thread(
                self._settle_held_with_lease,
                session_id,
                seq=head.seq,
                attempt_id=attempt_id,
                new_state=HeldReplayState.DELIVERED,
                advance_cursor=True,
                now_ms=now_ms,
                expected_fence_generation=ob.fence_generation,
            )
            return "delivered"
        if verdict == "failed":
            ok = await self._mark_failed_with_notice(
                ob,
                head,
                attempt_id=attempt_id,
                reason="reconcile_failed",
                now_ms=now_ms,
            )
            return "failed" if ok else "still_uncertain"
        if verdict == "held":
            await asyncio.to_thread(
                self._revert_held_to_held,
                session_id,
                seq=head.seq,
                attempt_id=attempt_id,
                expected_fence_generation=ob.fence_generation,
                now_ms=now_ms,
            )
            return "held"
        return "still_uncertain"

    async def _check_correlated_receipts(
        self,
        session_id: str,
        head: DiscussionHeldInputRecord,
        *,
        now_ms: int,
    ) -> str | None:
        """Classify a ``DISPATCHING``/``UNCERTAIN`` row without trusting raw ``persist_input``."""
        del now_ms
        if self._reconcile_fn is not None:
            custom = await self._reconcile_fn(session_id, head)
            if custom in ("delivered", "failed", "held"):
                return custom

        conv = await asyncio.to_thread(self._conversations.get_conversation, session_id)
        if conv is None or conv.archived or is_session_closed(conv.labels, conv.title):
            return "failed"

        # 1. Server native pending_inputs queue: require positive acceptance/claim.
        pending_id = pending_inputs.pending_id_for_stable_id(session_id, head.input_id)
        if pending_id is not None:
            if pending_inputs.runner_input_is_claimed(session_id, pending_id):
                return "delivered"
            attrs = pending_inputs.delivery_attributes_for(session_id, pending_id)
            stage = attrs.get("last_delivery_stage")
            cause_class = attrs.get("cause_class")
            if stage in {
                "forward_accepted",
                "native_turn_started",
                "native_turn_accepted",
                "native_turn_completed",
                "native_turn_failed",
                "native_turn_incomplete",
            }:
                return "delivered"
            if cause_class in {"rejected_before_handoff", "rejected_by_native"} or stage == (
                "rejected_before_handoff"
            ):
                return "failed"

        # 2. SubagentRetryAdmission durable input journal (target-checked execution proof).
        admission = (
            getattr(self._app.state, "subagent_retry_admission", None) if self._app else None
        )
        if admission is not None:
            entry = await asyncio.to_thread(admission.journal.get_input, head.input_id)
            if entry is not None and entry.target_id == session_id:
                if entry.state == "accepted":
                    return "delivered"
                if entry.state in ("closed", "rejected"):
                    return "failed"

        # 3. Correlated slash acceptance receipt (persisted on runner 2xx or SSE start/complete).
        slash_receipt = await asyncio.to_thread(
            self._conversations.get_item, session_id, slash_receipt_id(session_id, head.input_id)
        )
        if slash_receipt is not None:
            return "delivered"

        # 4. Correlated conversation items: startup pending item or completed assistant turn.
        # NEVER treat a raw pre-forward persist_input user row alone as delivered!
        persisted = await asyncio.to_thread(
            self._conversations.get_item, session_id, head.input_id
        )
        if persisted is not None:
            if persisted.response_id == PENDING_INPUT_RESPONSE_ID:
                if persisted.status in ("in_progress", "incomplete"):
                    return "delivered"
                if persisted.status == "failed":
                    return "failed"
            elif persisted.response_id:
                turn_items = await asyncio.to_thread(
                    self._conversations.list_items,
                    session_id,
                    response_id=persisted.response_id,
                    limit=10,
                )
                for item in turn_items.data:
                    if item.id == persisted.id:
                        continue
                    if item.type in ("function_call", "reasoning") or (
                        item.type == "message" and getattr(item.data, "role", None) == "assistant"
                    ):
                        return "delivered"

        # 5. Native uncertain error item OR fail notice (check BEFORE DISPATCHING retry).
        from omnigent.server.routes._sessions.orchestration import _runner_input_error_id

        raw_pending_id = pending_inputs.make_pending_id(session_id, head.input_id)
        err_id = _runner_input_error_id(session_id, raw_pending_id, None, True)
        err_item = await asyncio.to_thread(self._conversations.get_item, session_id, err_id)
        if (
            err_item is not None
            and isinstance(err_item.data, ErrorData)
            and err_item.data.code == "native_input_delivery_uncertain"
        ):
            # Preserve ambiguity: do not retry and do not falsely mark failed.
            return None

        notice_item = await asyncio.to_thread(
            self._conversations.get_item, session_id, _fail_notice_id(session_id, head.input_id)
        )
        if notice_item is not None:
            return "failed"

        if (
            head.replay_state == HeldReplayState.DISPATCHING
            and pending_id is None
            and persisted is None
        ):
            # Stale DISPATCHING lease with zero durable/uncertainty receipts: retryable.
            return "held"

        return None

    async def _mark_failed_with_notice(
        self,
        ob: DiscussionReleaseObligationRecord,
        row: DiscussionHeldInputRecord,
        *,
        attempt_id: str | None,
        reason: str,
        now_ms: int,
        clear_artifact: bool = False,
    ) -> bool:
        safe_reason = _safe_public_reason(reason)
        preview = await asyncio.to_thread(_quoted_resend_preview, self._store, row)
        recorded = await asyncio.to_thread(
            self._record_failure_intent_with_lease,
            ob.session_id,
            seq=row.seq,
            attempt_id=attempt_id,
            safe_reason=safe_reason,
            preview=preview,
            expected_fence_generation=ob.fence_generation,
            now_ms=now_ms,
            clear_artifact=clear_artifact,
        )
        if not recorded:
            return False
        return await self._deliver_fail_notice_and_settle(
            ob,
            row,
            attempt_id=attempt_id,
            safe_reason=safe_reason,
            preview=preview,
            now_ms=now_ms,
        )

    async def _deliver_fail_notice_and_settle(
        self,
        ob: DiscussionReleaseObligationRecord,
        row: DiscussionHeldInputRecord,
        *,
        attempt_id: str | None,
        safe_reason: str,
        preview: str | None,
        now_ms: int,
    ) -> bool:
        if preview is None:
            preview = await asyncio.to_thread(_quoted_resend_preview, self._store, row)
        safe_id = row.input_id if _HEX32_RE.fullmatch(row.input_id) else "invalid_id"
        notice_text = (
            f"A message held during discussion focus (input_id={safe_id}) "
            f"could not be delivered after adjourn ({safe_reason}). "
            f"Quoted original text: {preview}. Please resend if still needed."
        )
        notice_item = NewConversationItem(
            type="error",
            response_id=f"turn_{uuid.uuid4().hex}",
            stable_id=_fail_notice_id(ob.session_id, row.input_id),
            data=ErrorData(
                source="execution",
                code="discussion_held_replay_failed",
                message=notice_text,
                level="info",
            ),
        )
        try:
            persisted = await asyncio.to_thread(
                self._conversations.append, ob.session_id, [notice_item]
            )
            if persisted and not persisted[0].deduplicated:
                from omnigent.server.routes._sessions.helpers import (
                    _publish_external_conversation_item,
                )

                _publish_external_conversation_item(ob.session_id, persisted[0])
        except (OmnigentError, OSError, RuntimeError, ValueError, TypeError) as exc:
            _logger.warning(
                "Could not append held-replay failure notice to session=%s err=%s",
                ob.session_id,
                type(exc).__name__,
            )
            return False

        return await asyncio.to_thread(
            self._settle_held_with_lease,
            ob.session_id,
            seq=row.seq,
            attempt_id=attempt_id,
            new_state=HeldReplayState.FAILED,
            advance_cursor=True,
            now_ms=now_ms,
            expected_fence_generation=ob.fence_generation,
            clear_fail_intent=True,
        )

    def _delete_held_artifact_blob(self, key: str | None) -> None:
        store = self._store._artifact_store
        if store is None or not key:
            return
        with contextlib.suppress(OmnigentError, OSError, RuntimeError, ValueError):
            store.delete(key)

    def _holds_active_lease(
        self, session_id: str, expected_fence_generation: int, now_ms: int
    ) -> bool:
        ob = self._store.get_release_obligation(session_id)
        return (
            ob is not None
            and ob.focus_state == FocusState.DRAINING
            and ob.fence_generation == expected_fence_generation
            and ob.lease_owner == self._worker_id
            and (ob.lease_until is None or ob.lease_until > now_ms)
        )

    def _record_failure_intent_with_lease(
        self,
        session_id: str,
        *,
        seq: int,
        attempt_id: str | None,
        safe_reason: str,
        preview: str,
        expected_fence_generation: int,
        now_ms: int,
        clear_artifact: bool = False,
    ) -> bool:
        ws = current_workspace_id()
        norm_sid = _norm_uuid(session_id)
        norm_attempt = _norm_uuid(attempt_id) if attempt_id is not None else None
        owner = self._worker_id

        def write(session: Session) -> bool:
            ob_res = session.execute(
                update(SqlDiscussionReleaseObligation)
                .where(
                    SqlDiscussionReleaseObligation.workspace_id == ws,
                    SqlDiscussionReleaseObligation.session_id == norm_sid,
                    SqlDiscussionReleaseObligation.focus_state == int(FocusState.DRAINING),
                    SqlDiscussionReleaseObligation.fence_generation == expected_fence_generation,
                    SqlDiscussionReleaseObligation.lease_owner == owner,
                    or_(
                        SqlDiscussionReleaseObligation.lease_until.is_(None),
                        SqlDiscussionReleaseObligation.lease_until > now_ms,
                    ),
                )
                .values(updated_at=now_ms)
            )
            if (getattr(ob_res, "rowcount", 0) or 0) != 1:
                return False
            row = session.get(SqlDiscussionHeldInput, (ws, norm_sid, seq))
            if row is None or int(row.replay_state) not in (
                int(HeldReplayState.DISPATCHING),
                int(HeldReplayState.UNCERTAIN),
            ):
                return False
            if norm_attempt is not None and row.replay_attempt_id != norm_attempt:
                return False
            rec = _row_to_held_input(row)
            ctx = dict(rec.producer_context)
            ctx.pop("scheduled_run", None)
            ctx.pop("headers", None)
            intent: dict[str, Any] = {
                "reason": safe_reason,
                "attempt_id": attempt_id,
                "preview": preview,
            }
            ctx["pending_fail_notice"] = intent
            try:
                ctx_bytes = encode_json_bytes(
                    ctx,
                    max_bytes=DISCUSSION_HELD_PRODUCER_CTX_MAX_BYTES,
                    label="producer_context",
                )
            except ValueError:
                intent.pop("preview", None)
                ctx_bytes = encode_json_bytes(
                    {"pending_fail_notice": intent},
                    max_bytes=DISCUSSION_HELD_PRODUCER_CTX_MAX_BYTES,
                    label="producer_context",
                )
            values: dict[str, Any] = {
                "replay_state": int(HeldReplayState.UNCERTAIN),
                "producer_context": ctx_bytes,
            }
            if clear_artifact:
                values["artifact_state"] = int(ArtifactState.NONE)
                values["payload_artifact_key"] = None
            conds = [
                SqlDiscussionHeldInput.workspace_id == ws,
                SqlDiscussionHeldInput.session_id == norm_sid,
                SqlDiscussionHeldInput.seq == seq,
                SqlDiscussionHeldInput.replay_state.in_(
                    (int(HeldReplayState.DISPATCHING), int(HeldReplayState.UNCERTAIN))
                ),
            ]
            if norm_attempt is not None:
                conds.append(SqlDiscussionHeldInput.replay_attempt_id == norm_attempt)
            res = session.execute(update(SqlDiscussionHeldInput).where(*conds).values(**values))
            return (getattr(res, "rowcount", 0) or 0) == 1

        return run_write_transaction(
            self._store._session, "record_failure_intent_with_lease", write
        )

    # ── Lease-checked store operations (no store.py merge conflicts) ──────

    def _claim_release_lease(
        self, session_id: str, *, now_ms: int
    ) -> DiscussionReleaseObligationRecord | None:
        ws = current_workspace_id()
        norm_sid = _norm_uuid(session_id)
        lease_until = now_ms + self._lease_ttl_s * 1000
        owner = self._worker_id

        def write(session: Session) -> DiscussionReleaseObligationRecord | None:
            res = session.execute(
                update(SqlDiscussionReleaseObligation)
                .where(
                    SqlDiscussionReleaseObligation.workspace_id == ws,
                    SqlDiscussionReleaseObligation.session_id == norm_sid,
                    or_(
                        SqlDiscussionReleaseObligation.lease_owner.is_(None),
                        SqlDiscussionReleaseObligation.lease_owner == owner,
                        SqlDiscussionReleaseObligation.lease_until.is_(None),
                        SqlDiscussionReleaseObligation.lease_until <= now_ms,
                    ),
                )
                .values(lease_owner=owner, lease_until=lease_until, updated_at=now_ms)
            )
            if (getattr(res, "rowcount", 0) or 0) != 1:
                return None
            refreshed = session.get(SqlDiscussionReleaseObligation, (ws, norm_sid))
            return None if refreshed is None else _row_to_obligation(refreshed)

        return run_write_transaction(self._store._session, "claim_release_lease", write)

    def _relinquish_release_lease(self, session_id: str, *, now_ms: int) -> bool:
        ws = current_workspace_id()
        norm_sid = _norm_uuid(session_id)
        owner = self._worker_id

        def write(session: Session) -> bool:
            res = session.execute(
                update(SqlDiscussionReleaseObligation)
                .where(
                    SqlDiscussionReleaseObligation.workspace_id == ws,
                    SqlDiscussionReleaseObligation.session_id == norm_sid,
                    SqlDiscussionReleaseObligation.lease_owner == owner,
                )
                .values(lease_owner=None, lease_until=None, updated_at=now_ms)
            )
            return (getattr(res, "rowcount", 0) or 0) == 1

        return run_write_transaction(self._store._session, "relinquish_release_lease", write)

    def _claim_stale_writing_held_with_lease(
        self,
        session_id: str,
        *,
        seq: int,
        attempt_id: str,
        expected_fence_generation: int,
        now_ms: int,
    ) -> DiscussionHeldInputRecord | None:
        ws = current_workspace_id()
        norm_sid = _norm_uuid(session_id)
        norm_attempt = _norm_uuid(attempt_id)
        owner = self._worker_id

        def write(session: Session) -> DiscussionHeldInputRecord | None:
            lock_res = session.execute(
                update(SqlDiscussionReleaseObligation)
                .where(
                    SqlDiscussionReleaseObligation.workspace_id == ws,
                    SqlDiscussionReleaseObligation.session_id == norm_sid,
                    SqlDiscussionReleaseObligation.focus_state == int(FocusState.DRAINING),
                    SqlDiscussionReleaseObligation.fence_generation == expected_fence_generation,
                    SqlDiscussionReleaseObligation.lease_owner == owner,
                    or_(
                        SqlDiscussionReleaseObligation.lease_until.is_(None),
                        SqlDiscussionReleaseObligation.lease_until > now_ms,
                    ),
                )
                .values(updated_at=now_ms)
            )
            if (getattr(lock_res, "rowcount", 0) or 0) != 1:
                return None
            claim_res = session.execute(
                update(SqlDiscussionHeldInput)
                .where(
                    SqlDiscussionHeldInput.workspace_id == ws,
                    SqlDiscussionHeldInput.session_id == norm_sid,
                    SqlDiscussionHeldInput.seq == seq,
                    SqlDiscussionHeldInput.replay_state == int(HeldReplayState.HELD),
                    SqlDiscussionHeldInput.inline_payload.is_(None),
                    SqlDiscussionHeldInput.artifact_state != int(ArtifactState.COMMITTED),
                )
                .values(
                    replay_state=int(HeldReplayState.DISPATCHING),
                    replay_attempt_id=norm_attempt,
                    artifact_state=int(ArtifactState.RECLAIMING_WRITING),
                )
            )
            if (getattr(claim_res, "rowcount", 0) or 0) != 1:
                return None
            row = session.get(SqlDiscussionHeldInput, (ws, norm_sid, seq))
            return None if row is None else _row_to_held_input(row)

        return run_write_transaction(self._store._session, "claim_stale_writing_held", write)

    def _claim_next_held_with_lease(
        self,
        session_id: str,
        *,
        attempt_id: str,
        expected_fence_generation: int,
        now_ms: int,
    ) -> DiscussionHeldInputRecord | None:
        ws = current_workspace_id()
        norm_sid = _norm_uuid(session_id)
        norm_attempt = _norm_uuid(attempt_id)
        owner = self._worker_id

        def write(session: Session) -> DiscussionHeldInputRecord | None:
            lock_res = session.execute(
                update(SqlDiscussionReleaseObligation)
                .where(
                    SqlDiscussionReleaseObligation.workspace_id == ws,
                    SqlDiscussionReleaseObligation.session_id == norm_sid,
                    SqlDiscussionReleaseObligation.focus_state == int(FocusState.DRAINING),
                    SqlDiscussionReleaseObligation.fence_generation == expected_fence_generation,
                    SqlDiscussionReleaseObligation.lease_owner == owner,
                    or_(
                        SqlDiscussionReleaseObligation.lease_until.is_(None),
                        SqlDiscussionReleaseObligation.lease_until > now_ms,
                    ),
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
            row = session.get(SqlDiscussionHeldInput, (ws, norm_sid, oldest.seq))
            return None if row is None else _row_to_held_input(row)

        return run_write_transaction(self._store._session, "claim_next_held_with_lease", write)

    def _settle_held_with_lease(
        self,
        session_id: str,
        *,
        seq: int,
        attempt_id: str | None,
        new_state: HeldReplayState,
        advance_cursor: bool,
        now_ms: int,
        expected_fence_generation: int,
        clear_fail_intent: bool = False,
    ) -> bool:
        ws = current_workspace_id()
        norm_sid = _norm_uuid(session_id)
        norm_attempt = _norm_uuid(attempt_id) if attempt_id is not None else None
        owner = self._worker_id

        def write(session: Session) -> bool:
            ob_res = session.execute(
                update(SqlDiscussionReleaseObligation)
                .where(
                    SqlDiscussionReleaseObligation.workspace_id == ws,
                    SqlDiscussionReleaseObligation.session_id == norm_sid,
                    SqlDiscussionReleaseObligation.focus_state == int(FocusState.DRAINING),
                    SqlDiscussionReleaseObligation.fence_generation == expected_fence_generation,
                    SqlDiscussionReleaseObligation.lease_owner == owner,
                    or_(
                        SqlDiscussionReleaseObligation.lease_until.is_(None),
                        SqlDiscussionReleaseObligation.lease_until > now_ms,
                    ),
                )
                .values(updated_at=now_ms)
            )
            if (getattr(ob_res, "rowcount", 0) or 0) != 1:
                return False
            conds = [
                SqlDiscussionHeldInput.workspace_id == ws,
                SqlDiscussionHeldInput.session_id == norm_sid,
                SqlDiscussionHeldInput.seq == seq,
                SqlDiscussionHeldInput.replay_state.in_(
                    (int(HeldReplayState.DISPATCHING), int(HeldReplayState.UNCERTAIN))
                ),
            ]
            if norm_attempt is not None:
                conds.append(SqlDiscussionHeldInput.replay_attempt_id == norm_attempt)
            settled_at = (
                now_ms
                if new_state in (HeldReplayState.DELIVERED, HeldReplayState.FAILED)
                else None
            )
            values: dict[str, Any] = {
                "replay_state": int(new_state),
                "settled_at": settled_at,
            }
            if clear_fail_intent:
                existing = session.get(SqlDiscussionHeldInput, (ws, norm_sid, seq))
                if existing is not None:
                    ctx = dict(_row_to_held_input(existing).producer_context)
                    if "pending_fail_notice" in ctx:
                        ctx.pop("pending_fail_notice", None)
                        values["producer_context"] = encode_json_bytes(
                            ctx,
                            max_bytes=DISCUSSION_HELD_PRODUCER_CTX_MAX_BYTES,
                            label="producer_context",
                        )
            res = session.execute(update(SqlDiscussionHeldInput).where(*conds).values(**values))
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

        return run_write_transaction(self._store._session, "settle_held_with_lease", write)

    def _revert_held_to_held(
        self,
        session_id: str,
        *,
        seq: int,
        attempt_id: str | None,
        expected_fence_generation: int,
        now_ms: int,
    ) -> bool:
        ws = current_workspace_id()
        norm_sid = _norm_uuid(session_id)
        norm_attempt = _norm_uuid(attempt_id) if attempt_id is not None else None
        owner = self._worker_id

        def write(session: Session) -> bool:
            ob_res = session.execute(
                update(SqlDiscussionReleaseObligation)
                .where(
                    SqlDiscussionReleaseObligation.workspace_id == ws,
                    SqlDiscussionReleaseObligation.session_id == norm_sid,
                    SqlDiscussionReleaseObligation.focus_state == int(FocusState.DRAINING),
                    SqlDiscussionReleaseObligation.fence_generation == expected_fence_generation,
                    SqlDiscussionReleaseObligation.lease_owner == owner,
                    or_(
                        SqlDiscussionReleaseObligation.lease_until.is_(None),
                        SqlDiscussionReleaseObligation.lease_until > now_ms,
                    ),
                )
                .values(updated_at=now_ms)
            )
            if (getattr(ob_res, "rowcount", 0) or 0) != 1:
                return False
            conds = [
                SqlDiscussionHeldInput.workspace_id == ws,
                SqlDiscussionHeldInput.session_id == norm_sid,
                SqlDiscussionHeldInput.seq == seq,
                SqlDiscussionHeldInput.replay_state.in_(
                    (int(HeldReplayState.DISPATCHING), int(HeldReplayState.UNCERTAIN))
                ),
            ]
            if norm_attempt is not None:
                conds.append(SqlDiscussionHeldInput.replay_attempt_id == norm_attempt)
            res = session.execute(
                update(SqlDiscussionHeldInput)
                .where(*conds)
                .values(replay_state=int(HeldReplayState.HELD), replay_attempt_id=None)
            )
            return (getattr(res, "rowcount", 0) or 0) == 1

        return run_write_transaction(self._store._session, "revert_held_to_held", write)


__all__ = [
    "DISCUSSION_FOCUS_LABEL",
    "HELD_DISCUSSION_OUTCOME",
    "DiscussionFocusManager",
    "FocusIngressDecision",
    "assert_release_fence_valid",
    "bump_join_watermark_post_start",
    "check_wake_admission_readiness",
    "compute_join_watermark",
    "evaluate_focus_ingress",
    "get_held_input_by_id",
    "has_prefocus_barriers",
    "hold_direct_dispatch_if_focused",
    "hold_event_for_discussion",
    "initial_reused_seat_state",
    "is_seat_prefocus_settled",
    "make_held_discussion_response",
    "scheduled_input_id",
    "slash_receipt_id",
]
