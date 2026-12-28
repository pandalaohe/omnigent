"""Server-owned identity for deferred session input and its final delivery decision."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from omnigent.db.utils import now_epoch
from omnigent.entities.conversation import PeerInputOrigin
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.sdk_peer_delivery import SDKPeerInput, sdk_attempt
from omnigent.server.feature_flags import Feature
from omnigent.server.peer_reach import evaluate_peer_send
from omnigent.util.session_lifecycle import is_session_closed

if TYPE_CHECKING:
    from omnigent.stores.conversation_store import ConversationStore
    from omnigent.stores.peer_message_store import PeerMessageStore
    from omnigent.stores.permission_store import PermissionStore


def confirmed_dispatch(response: dict[str, Any]) -> bool:
    """Require the runner's positive outcome, including for replayed ordinary messages."""
    return (
        response.get("forwarded") is True
        # "started" only schedules a background turn, which may still be cancelled.
        and response.get("delivery_outcome") == "steered"
        and not any(
            response.get(key)
            for key in ("pending_id", "held", "denied", "startup_held", "native_receipt_pending")
        )
        and response.get("reason") != "subtree_cancelled"
    )


def require_first_task_reach(
    sender_id: str, user_id: str, state: Any, conversations: ConversationStore
) -> None:
    """An orchestrated create always targets an independent top-level session."""
    from omnigent.server.peer_reach import Endpoint, can_initiate, resolve_endpoint
    from omnigent.server.user_preferences_store import read_collab_settings

    sender = conversations.get_conversation(sender_id)
    source = resolve_endpoint(sender, conversations) if sender is not None else None
    if source is None:
        raise OmnigentError("unknown_relationship", code=ErrorCode.FORBIDDEN)
    if not source.ancestors:
        return
    settings = read_collab_settings(
        getattr(state, "user_preferences_store", None), user_id, strict=True
    )
    if (
        not settings.enabled
        or settings.reach is None
        or not can_initiate(source, Endpoint("", (), None), settings.reach)
    ):
        raise OmnigentError("outside_message_reach", code=ErrorCode.FORBIDDEN)


def require_input_reach(
    origin: PeerInputOrigin,
    session_id: str,
    state: Any,
    conversations: ConversationStore,
    permissions: PermissionStore | None,
    peers: PeerMessageStore | None,
) -> None:
    """Recheck scope at execution, keeping each transport's admission checks separate."""
    sender = conversations.get_conversation(origin.source_id)
    receiver = conversations.get_conversation(session_id)
    now = now_epoch()
    if (
        sender is None
        or receiver is None
        or receiver.archived
        or is_session_closed(receiver.labels, receiver.title)
    ):
        raise OmnigentError("Session unavailable", code=ErrorCode.FORBIDDEN)
    record = None
    if origin.peer_id:
        record = peers.get(origin.peer_id) if peers is not None else None
        if (
            record is None
            or record.state != "delivering"
            or record.receiver_session_id != session_id
            or record.sender_session_id != origin.source_id
            or record.expires_at <= now
            or record.reason != origin.attempt_reason
            or not state.feature_flags.enabled(Feature.SESSION_PEER_MESSAGING)
        ):
            raise OmnigentError("Peer attempt unavailable", code=ErrorCode.FORBIDDEN)
    elif origin.orchestration_user:
        from omnigent.server.session_orchestration import require_owned_session
        from omnigent.server.sharing_settings import peer_session_messaging_enabled

        if permissions is None or not state.feature_flags.enabled(Feature.SESSION_ORCHESTRATION):
            raise OmnigentError("Session orchestration is disabled", code=ErrorCode.FORBIDDEN)
        if not origin.first_task and not peer_session_messaging_enabled(state.feature_flags):
            raise OmnigentError("Messaging other sessions is disabled", code=ErrorCode.FORBIDDEN)
        require_owned_session(
            origin.source_id, origin.orchestration_user, conversations, permissions, private=True
        )
        require_owned_session(session_id, origin.orchestration_user, conversations, permissions)
    decision, settings = evaluate_peer_send(
        sender,
        receiver,
        conversations,
        permissions,
        getattr(state, "user_preferences_store", None),
        peers,
        now=now,
        in_reply_to=record.in_reply_to if record else None,
        ordinary=record is None,
    )
    if decision.refusal:
        raise OmnigentError(decision.refusal, code=ErrorCode.FORBIDDEN)
    if settings is not None and receiver.labels.get("peer_inbound") == "hold":
        from omnigent.server.routes.sessions.routes_peer import _released_peer_reason

        if record is not None and _released_peer_reason(record.reason):
            return
        if record is not None and peers is not None:
            peers.transition(
                record.id,
                "held",
                None,
                ("delivering",),
                expected_receiver_id=session_id,
                expected_reason=record.reason,
            )
        raise OmnigentError("receiver_holds", code=ErrorCode.FORBIDDEN)


def legacy_discussion_input(
    peers: PeerMessageStore | None, session_id: str, peer_id: str, held_id: str
) -> bool:
    """Drain a pre-upgrade hold under its old contract without making it a receipt."""
    record = peers.get(peer_id) if peers is not None else None
    return bool(
        record is not None
        and record.receiver_session_id == session_id
        and record.state == "delivered"
        and record.accepted_at is None
        and record.reason == f"held_discussion:{held_id}"
    )


def bind_peer_input(
    peers: PeerMessageStore | None, session_id: str, peer_id: str
) -> PeerInputOrigin:
    """Only the trusted internal peer route can stamp a durable input."""
    record = peers.get(peer_id) if peers is not None else None
    if record is None or record.receiver_session_id != session_id or record.state != "delivering":
        raise OmnigentError("Peer attempt unavailable", code=ErrorCode.FORBIDDEN)
    return PeerInputOrigin(
        source_id=record.sender_session_id,
        peer_id=peer_id,
        attempt_reason=record.reason,
    )


def defer_input(
    peers: PeerMessageStore | None, session_id: str, origin: PeerInputOrigin | None, input_id: str
) -> None:
    """Leave dispatch to the queue that just committed this input, never to both consumers."""
    if origin is None or not origin.peer_id or peers is None:
        return
    peers.transition(
        origin.peer_id,
        "delivering",
        f"deferred:{input_id}",
        ("delivering",),
        expected_receiver_id=session_id,
        expected_reason=origin.attempt_reason,
    )


def resume_input(
    peers: PeerMessageStore | None,
    session_id: str,
    origin: PeerInputOrigin,
    input_id: str,
    data: dict[str, Any],
) -> None:
    """Restore SDK metadata only from the accepted server-side pending input."""
    if not origin.peer_id:
        return
    if peers is None:
        raise OmnigentError("Peer store unavailable", code=ErrorCode.FORBIDDEN)
    record = peers.get(origin.peer_id)
    if (
        record is None
        or record.state != "delivering"
        or record.receiver_session_id != session_id
        or record.sender_session_id != origin.source_id
    ):
        raise OmnigentError("Peer input unavailable", code=ErrorCode.FORBIDDEN)
    if record.reason == f"deferred:{input_id}":
        restored_reason = origin.attempt_reason or f"input:{input_id}"
        if not peers.transition(
            origin.peer_id,
            "delivering",
            restored_reason,
            ("delivering",),
            expected_receiver_id=session_id,
            expected_reason=record.reason,
        ):
            raise OmnigentError("Peer input already claimed", code=ErrorCode.CONFLICT)
        origin.attempt_reason = restored_reason
    elif origin.attempt_reason is None and record.reason == f"input:{input_id}":
        # The queue retained its original stamp across a restart after the CAS.
        origin.attempt_reason = record.reason
    elif record.reason != origin.attempt_reason:
        raise OmnigentError("Peer attempt changed", code=ErrorCode.FORBIDDEN)
    data["peer_message_id"] = origin.peer_id
    attempt = sdk_attempt(origin.attempt_reason)
    from omnigent.server.routes.sessions.routes_peer import _native_attempt_id

    data["stable_id"] = (
        attempt[0] if attempt else _native_attempt_id(origin.attempt_reason) or origin.peer_id
    )
    if attempt is not None:
        data["peer_delivery"] = SDKPeerInput(origin.peer_id, attempt[0], "").metadata()


def settle_input(
    peers: PeerMessageStore | None,
    session_id: str,
    origin: PeerInputOrigin | None,
    *,
    refusal: str | None = None,
) -> None:
    """Settle only synchronous confirmations and definitive pre-dispatch refusals."""
    if peers is None or origin is None or not origin.peer_id:
        return
    if refusal is None and sdk_attempt(origin.attempt_reason) is not None:
        return
    peers.transition(
        origin.peer_id,
        "failed" if refusal else "delivered",
        refusal,
        ("delivering",),
        expected_receiver_id=session_id,
        expected_reason=origin.attempt_reason,
        accepted=refusal is None,
        notice=refusal is not None,
    )
