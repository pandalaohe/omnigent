"""Server-owned identity for deferred session input and its final delivery decision."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any

from omnigent.db.utils import now_epoch
from omnigent.entities.conversation import ConversationItem, PeerInputOrigin
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.sdk_peer_delivery import SDKPeerInput, sdk_attempt
from omnigent.server.feature_flags import Feature
from omnigent.server.peer_reach import evaluate_peer_send
from omnigent.stores.conversation_store import PENDING_INPUT_RESPONSE_ID
from omnigent.util.session_lifecycle import is_session_closed

if TYPE_CHECKING:
    from omnigent.stores.conversation_store import ConversationStore
    from omnigent.stores.peer_message_store import PeerMessageStore
    from omnigent.stores.permission_store import PermissionStore

_logger = logging.getLogger(__name__)

# Only startup owns a conversation item. A discussion's held ID is also a UUID.
DEFERRED_STARTUP = "deferred:startup:"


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
    peers: PeerMessageStore | None,
    session_id: str,
    origin: PeerInputOrigin | None,
    input_id: str,
    *,
    startup: bool = False,
) -> bool:
    """Leave dispatch to the queue that just committed this input, never to both consumers."""
    if origin is None or not origin.peer_id or peers is None:
        return False
    return peers.transition(
        origin.peer_id,
        "delivering",
        f"{DEFERRED_STARTUP}{input_id}" if startup else f"deferred:{input_id}",
        ("delivering",),
        expected_receiver_id=session_id,
        expected_reason=origin.attempt_reason,
    )


def settle_deferred_input(
    peers: PeerMessageStore,
    conversations: ConversationStore,
    session_id: str,
    peer_id: str,
    input_id: str,
    expected_reason: str,
) -> bool:
    """Only the subtree coordinator may decide who receives a fenced cancellation."""
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
    from omnigent.stores.peer_message_store.sqlalchemy_store import SqlAlchemyPeerMessageStore

    if isinstance(peers, SqlAlchemyPeerMessageStore) and isinstance(
        conversations, SqlAlchemyConversationStore
    ):
        return peers.cancel_deferred_input(
            conversations, session_id, peer_id, input_id, expected_reason
        )
    receiver = conversations.get_conversation(session_id)
    if receiver is not None and receiver.cancel_fenced_generation is not None:
        return False
    item = conversations.get_item(session_id, input_id)
    if item is not None and (
        item.response_id != PENDING_INPUT_RESPONSE_ID or item.status != "failed"
    ):
        return False
    return peers.transition(
        peer_id,
        "failed",
        "cancelled",
        ("delivering",),
        expected_receiver_id=session_id,
        expected_reason=expected_reason,
        notice=True,
    )


async def _settle_and_notify_deferred(
    peers: PeerMessageStore,
    conversations: ConversationStore,
    session_id: str,
    input_id: str,
    origin: PeerInputOrigin,
    *,
    app: Any = None,
    receiver_title: str | None = None,
    title_loaded: bool = False,
) -> tuple[bool, str | None, bool]:
    """Commit the terminal peer transition off-loop, then notify best-effort."""
    if not origin.peer_id:
        return False, receiver_title, title_loaded
    try:
        record = await asyncio.to_thread(peers.get, origin.peer_id)
        if (
            record is None
            or record.sender_session_id != origin.source_id
            or record.receiver_session_id != session_id
            or record.state != "delivering"
            or record.reason is None
            or record.reason not in (f"deferred:{input_id}", f"{DEFERRED_STARTUP}{input_id}")
        ):
            return False, receiver_title, title_loaded
        expected_reason: str = record.reason
        won = await asyncio.to_thread(
            settle_deferred_input,
            peers,
            conversations,
            session_id,
            origin.peer_id,
            input_id,
            expected_reason,
        )
    except Exception:
        _logger.exception("Failed to settle deferred input %s in %s", input_id, session_id)
        return False, receiver_title, title_loaded
    if not won:
        return False, receiver_title, title_loaded
    sweeper = getattr(getattr(app, "state", None), "peer_sweeper", None)
    if sweeper is not None:
        try:
            updated = await asyncio.to_thread(peers.get, origin.peer_id)
            if updated is not None:
                if not title_loaded:
                    receiver = await asyncio.to_thread(conversations.get_conversation, session_id)
                    receiver_title = receiver.title if receiver is not None else None
                    title_loaded = True
                await sweeper.notify(updated, receiver_title, app=app, flush=False)
        except Exception:
            _logger.warning(
                "Deferred-peer cancel notice failed for session %s peer %s",
                session_id,
                origin.peer_id,
                exc_info=True,
            )
    return True, receiver_title, title_loaded


async def settle_cancelled_peer_inputs(
    peers: PeerMessageStore | None,
    conversations: ConversationStore,
    session_id: str,
    items: Iterable[ConversationItem],
    *,
    app: Any = None,
) -> int:
    """Settle deferred peer records for cancelled pending items once and notify best-effort."""
    if peers is None:
        return 0
    targets: list[tuple[str, PeerInputOrigin]] = []
    for item in items:
        options = getattr(item.data, "startup_options", None)
        origin = options.restored_peer_origin() if options is not None else None
        if origin is not None and origin.peer_id:
            targets.append((item.id, origin))
    if not targets:
        return 0
    settled = 0
    receiver_title: str | None = None
    title_loaded = False
    for input_id, origin in targets:
        won, receiver_title, title_loaded = await _settle_and_notify_deferred(
            peers,
            conversations,
            session_id,
            input_id,
            origin,
            app=app,
            receiver_title=receiver_title,
            title_loaded=title_loaded,
        )
        if won:
            settled += 1
    return settled


async def defer_pending_input(
    peers: PeerMessageStore | None,
    conversations: ConversationStore,
    session_id: str,
    origin: PeerInputOrigin | None,
    saved: ConversationItem,
    *,
    app: Any = None,
) -> bool:
    """Defer a peer record onto *saved*, settling it if *saved* was cancelled mid-handoff."""
    deferred = await asyncio.to_thread(
        defer_input, peers, session_id, origin, saved.id, startup=True
    )
    if deferred and peers is not None and origin is not None and origin.peer_id:
        current = await asyncio.to_thread(conversations.get_item, session_id, saved.id)
        if current is None or (
            current.response_id == PENDING_INPUT_RESPONSE_ID and current.status == "failed"
        ):
            await _settle_and_notify_deferred(
                peers, conversations, session_id, saved.id, origin, app=app
            )
    return deferred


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
    if record.reason in (f"deferred:{input_id}", f"{DEFERRED_STARTUP}{input_id}"):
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
