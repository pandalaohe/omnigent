"""Relationship limits for peer messages, independent of the transport's access checks."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, cast

from omnigent.stores.conversation_store import SUCCEEDED_BY_LABEL_KEY, SUCCEEDS_LABEL_KEY

if TYPE_CHECKING:
    from collections.abc import Callable

    from omnigent.entities import Conversation, SessionPeerMessage
    from omnigent.server.user_preferences_store import (
        CollabSettings,
        SqlAlchemyUserPreferencesStore,
    )
    from omnigent.stores.conversation_store import ConversationStore
    from omnigent.stores.peer_message_store import PeerMessageStore
    from omnigent.stores.permission_store import PermissionStore

ChildReach = Literal["none", "tree", "project", "owner"]
CrossTreeInitiator = Literal["none", "parent", "child", "both"]


@dataclass(frozen=True, slots=True)
class PeerReach:
    """An absent legacy field preserves the existing scope for enabled accounts."""

    children: ChildReach = "owner"
    cross_tree: CrossTreeInitiator = "both"

    @classmethod
    def parse(cls, values: dict[str, object]) -> PeerReach:
        """Reject bad fields independently of legacy defaults and the master switch."""
        children = values.get("childPeerReach", "owner")
        direction = values.get("crossTreeInitiator", "both")
        if not isinstance(children, str) or children not in ("none", "tree", "project", "owner"):
            raise ValueError("Invalid childPeerReach")
        if not isinstance(direction, str) or direction not in ("none", "parent", "child", "both"):
            raise ValueError("Invalid crossTreeInitiator")
        return cls(cast("ChildReach", children), cast("CrossTreeInitiator", direction))


@dataclass(frozen=True, slots=True)
class Endpoint:
    """One live session and its inherited project and management chain."""

    id: str
    ancestors: tuple[str, ...]
    project: str | None

    @property
    def root(self) -> str:
        return self.ancestors[-1] if self.ancestors else self.id


def resolve_endpoint(session: Conversation, store: ConversationStore) -> Endpoint | None:
    """Resolve the actual root with the same bounded walk used for owner checks."""
    ancestors: list[str] = []
    current = session
    while current.parent_conversation_id is not None:
        parent_id = current.parent_conversation_id
        if parent_id == session.id or parent_id in ancestors or len(ancestors) >= 32:
            return None
        parent = store.get_conversation(parent_id)
        if parent is None:
            return None
        ancestors.append(parent_id)
        current = parent
    return Endpoint(session.id, tuple(ancestors), session.project_id or current.project_id)


def can_initiate(sender: Endpoint, receiver: Endpoint, reach: PeerReach) -> bool:
    """Apply only the relationship limit. Ordinary authorization is still mandatory."""
    if sender.id in receiver.ancestors or receiver.id in sender.ancestors:
        return True
    if sender.ancestors and receiver.ancestors:
        if reach.children == "tree":
            return sender.root == receiver.root
        if reach.children == "project":
            return bool(sender.project) and sender.project == receiver.project
        return reach.children == "owner"
    if not sender.ancestors and not receiver.ancestors:
        return True
    direction = "child" if sender.ancestors else "parent"
    return reach.cross_tree in ("both", direction)


def confirmed_delivery(record: SessionPeerMessage) -> bool:
    """Exclude discussion and startup handoffs and unresolved receiver attempts."""
    return record.state == "delivered" and record.accepted_at is not None


def _verified_ids(
    session_id: str, store: ConversationStore, same_owner: Callable[[Conversation], bool] | None
) -> tuple[str, ...]:
    """Only reciprocal, committed successor links can carry a prior conversation."""
    chain = [session_id]
    if same_owner is None:
        return (session_id,)
    for _ in range(8):
        current = store.get_conversation(chain[-1])
        if current is None:
            break
        prior_id = current.labels.get(SUCCEEDS_LABEL_KEY)
        if not prior_id:
            break
        if prior_id in chain:
            return (session_id,)
        prior = store.get_conversation(prior_id)
        if (
            prior is None
            or prior.labels.get(SUCCEEDED_BY_LABEL_KEY) != current.id
            or not same_owner(prior)
        ):
            break
        receipt = store.get_succession(prior_id, current.id)
        if receipt is None or receipt.phase not in {
            "released",
            "cards_closed",
            "archived",
            "done",
        }:
            break
        chain.append(prior_id)
    return tuple(chain)


@dataclass(frozen=True, slots=True)
class ReachDecision:
    """A refused message never has an origin link."""

    refusal: str | None = None
    origin_id: str | None = None


def check_peer_reach(
    sender: Conversation,
    receiver: Conversation,
    store: ConversationStore,
    reach: PeerReach,
    *,
    peers: PeerMessageStore | None,
    now: int,
    lifetime: int,
    correlation_id: str | None = None,
    in_reply_to: str | None = None,
    refuses_inbound: bool = False,
    same_owner: Callable[[Conversation], bool] | None = None,
    endpoints: tuple[Endpoint, Endpoint] | None = None,
) -> ReachDecision:
    """Decide a single already-authorized send or recheck a deferred one."""
    source, target = endpoints or (
        resolve_endpoint(sender, store),
        resolve_endpoint(receiver, store),
    )
    if source is None or target is None:
        return ReachDecision("unknown_relationship")

    allowed = can_initiate(source, target, reach)
    if (
        peers is not None
        and (in_reply_to or correlation_id)
        and can_initiate(target, source, reach)
    ):
        senders = _verified_ids(receiver.id, store, same_owner)
        receivers = _verified_ids(sender.id, store, same_owner)
        key = in_reply_to or correlation_id
        assert key is not None
        candidate = (
            peers.get(key)
            if len(key) == 32 and all(c in "0123456789abcdef" for c in key)
            else None
        )
        if candidate is None and in_reply_to is None:
            matches = peers.find_origins(senders, receivers, key, now - lifetime)
            if len(matches) == 1:
                candidate = matches[0]
        if (
            candidate is not None
            and candidate.sender_session_id in senders
            and candidate.receiver_session_id in receivers
            and candidate.in_reply_to is None
            and (not correlation_id or correlation_id in (candidate.id, candidate.ref))
            and now - lifetime <= candidate.created_at <= now < candidate.expires_at
            and confirmed_delivery(candidate)
        ):
            return ReachDecision(origin_id=candidate.id)
    if in_reply_to is not None:
        return ReachDecision("invalid_reply")
    if refuses_inbound:
        return ReachDecision("receiver_refuses")
    if not allowed:
        return ReachDecision("outside_message_reach")
    return ReachDecision()


def evaluate_peer_send(
    sender: Conversation,
    receiver: Conversation,
    conversations: ConversationStore,
    permissions: PermissionStore | None,
    preferences: SqlAlchemyUserPreferencesStore | None,
    peers: PeerMessageStore | None,
    *,
    now: int,
    correlation_id: str | None = None,
    in_reply_to: str | None = None,
    ordinary: bool = False,
) -> tuple[ReachDecision, CollabSettings | None]:
    """Read authoritative settings once, after checking both effective owners."""
    from sqlalchemy.exc import SQLAlchemyError

    from omnigent.server.auth import RESERVED_USER_LOCAL
    from omnigent.server.routes.sessions.routes_peer import effective_owner_id
    from omnigent.server.user_preferences_store import (
        UserPreferencesValidationError,
        read_collab_settings,
    )

    if receiver.labels.get(SUCCEEDED_BY_LABEL_KEY):
        return ReachDecision("recipient_changed"), None
    source = resolve_endpoint(sender, conversations)
    target = resolve_endpoint(receiver, conversations)
    if source is None or target is None:
        return ReachDecision("unknown_relationship"), None
    if ordinary and (
        sender.id in target.ancestors
        or receiver.id in source.ancestors
        or not (source.ancestors or target.ancestors)
    ):
        # This route retains its existing edit and management permissions.
        return ReachDecision(), None

    owner = RESERVED_USER_LOCAL
    if permissions is not None:
        sender_owner = effective_owner_id(sender, conversations, permissions)
        if not sender_owner or sender_owner != effective_owner_id(
            receiver, conversations, permissions
        ):
            return ReachDecision("not_same_owner"), None
        owner = sender_owner
    try:
        settings = read_collab_settings(preferences, owner, strict=True)
    except (UserPreferencesValidationError, SQLAlchemyError):
        return ReachDecision("policy_unavailable"), None
    if not settings.enabled:
        return ReachDecision("collab_disabled"), settings
    if settings.reach is None:
        return ReachDecision("policy_unavailable"), settings
    decision = check_peer_reach(
        sender,
        receiver,
        conversations,
        settings.reach,
        peers=peers,
        now=now,
        lifetime=settings.undelivered_ttl_s,
        correlation_id=correlation_id,
        in_reply_to=in_reply_to,
        refuses_inbound=receiver.labels.get("peer_inbound") == "refuse",
        same_owner=lambda prior: (
            permissions is None or effective_owner_id(prior, conversations, permissions) == owner
        ),
        endpoints=(source, target),
    )
    return decision, settings


def visible_reply(
    original: SessionPeerMessage,
    conversations: ConversationStore,
    permissions: PermissionStore | None,
    preferences: SqlAlchemyUserPreferencesStore | None,
    peers: PeerMessageStore,
    now: int,
) -> SessionPeerMessage | None:
    """Only disclose a confirmed answer on a still-authorized conversation."""
    from omnigent.util.session_lifecycle import is_session_closed

    if not original.reply_peer_id or not confirmed_delivery(original):
        return None
    answer = peers.get(original.reply_peer_id)
    if answer is None or answer.in_reply_to != original.id or not confirmed_delivery(answer):
        return None
    sender = conversations.get_conversation(answer.sender_session_id)
    receiver = conversations.get_conversation(answer.receiver_session_id)
    if (
        sender is None
        or receiver is None
        or any(
            endpoint.archived or is_session_closed(endpoint.labels, endpoint.title)
            for endpoint in (sender, receiver)
        )
    ):
        return None
    decision, _ = evaluate_peer_send(
        sender,
        receiver,
        conversations,
        permissions,
        preferences,
        peers,
        now=now,
        in_reply_to=original.id,
    )
    return answer if decision.origin_id == original.id else None
