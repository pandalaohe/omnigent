"""Peer messaging between sessions (``POST /v1/sessions/{id}/peer-messages``).

One agent-owned verb: a session whose runner holds the sender's tunnel
binding may send a chat-style message to another session the same user
owns. The route validates ownership, receiver policy, loop guards and the
receiver's true state (closed / liveness / readiness / busy), then either
delivers inline through the events path or stores a durable
``session_peer_messages`` record (``pending`` / ``queued`` / ``held``) for
the T3 sweeper, which owns deferred delivery and sender back-notices.

Provenance rides in the message text: native harnesses see injected text
only, so one envelope format string here is the single stating site the
web parser pins against.
"""

from __future__ import annotations

import asyncio
import logging
import math
import re
import secrets
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, NamedTuple, Protocol

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.exc import IntegrityError

from omnigent.db.compression import encode
from omnigent.db.utils import now_epoch
from omnigent.entities import SessionPeerMessage
from omnigent.entities.conversation import (
    Conversation,
    FunctionCallData,
    FunctionCallOutputData,
    MessageData,
)
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.native.native_coding_agents import public_agent_name
from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER, token_bound_runner_id
from omnigent.runner.routing import RunnerRouter
from omnigent.runtime import pending_elicitations
from omnigent.sdk_peer_delivery import (
    CLAUDE_SDK_PEER_CAPABILITY,
    PI_RPC_PEER_CAPABILITY,
    SDK_PEER_CAPABILITY,
    SDKPeerInput,
    sdk_attempt,
    sdk_attempt_reason,
)
from omnigent.server.auth import LEVEL_EDIT, LEVEL_READ
from omnigent.server.child_reply_wait import (
    REPLY_WAIT_SECONDS_HEADER,
    note_reply_wait_poll,
    parse_reply_wait_seconds,
)
from omnigent.server.child_session_recovery import is_parent_owned_subagent
from omnigent.server.feature_flags import Feature, FeatureFlags, resolve_feature_flags
from omnigent.server.peer_reach import evaluate_peer_send
from omnigent.server.routes._auth_helpers import (
    get_session_owner_id,
)
from omnigent.server.routes._auth_helpers import (
    get_user_id as _get_user_id,
)
from omnigent.server.routes._auth_helpers import (
    require_access_and_level as _require_access_and_level,
)
from omnigent.server.routes._errors import session_not_found as _session_not_found
from omnigent.server.routes._sessions.helpers import (
    Placement,
    SessionLiveness,
    _effective_placement,
    _forward_session_change_to_runner,
    _get_runner_client,
    _inherited_placement,
    _resolve_harness,
    _session_status_from_cache,
)
from omnigent.server.routes._sessions.orchestration import (
    _MID_TURN_STATUSES,
    SteerRefusedError,
    _ensure_native_terminal_ready,
    _is_native_terminal_session,
    _native_terminal_runtime,
)
from omnigent.server.schemas import SessionEventInput
from omnigent.stores import AgentStore, ConversationStore
from omnigent.stores.conversation_store import (
    PROJECT_LABEL_KEY,
    SIDE_CHAT_LABEL_KEY,
    SUCCEEDED_BY_LABEL_KEY,
)
from omnigent.stores.peer_message_store import PeerMessageStore
from omnigent.stores.permission_store import PermissionStore
from omnigent.tools.builtins.session_message import SESSION_MESSAGE_MAX_CHARS
from omnigent.util.session_lifecycle import is_session_closed, title_without_closed_marker

if TYPE_CHECKING:
    from omnigent.server.user_preferences_store import CollabSettings

_logger = logging.getLogger(__name__)

PEER_PAIR_LIMIT = 6
PEER_PAIR_WINDOW_S = 60
PEER_SENDER_LIMIT = 60
PEER_SENDER_WINDOW_S = 600
PEER_DUP_WINDOW = 60
PEER_RELAY_DEPTH_LIMIT = 30
PEER_INPUT_LOOKBACK_ITEMS = 1000
PEER_QUEUE_LIFETIME = 24 * 3600
PEER_HOLD_LIFETIME = 24 * 3600

# Record states in which a peer message has not reached the receiver yet:
# an identical resend is still a duplicate while the earlier copy sits here.
_PEER_UNDELIVERED_STATES = ("pending", "queued", "held", "delivering")

_STEERABLE_NATIVE_HARNESSES = frozenset(
    {"claude-native", "codex-native", "pi-native", "antigravity-native"}
)

# A dispatched child runs its own terminal turn, so a peer message reaches it;
# native mirrors and SDK children without a result key remain refused.
_PEER_REACHABLE_NATIVE_HARNESSES = frozenset(
    {"claude-native", "codex-native", "pi-native", "antigravity-native"}
)

_PEER_INBOUND_LABEL = "peer_inbound"
_PEER_INBOUND_HOLD = "hold"
_PEER_INBOUND_REFUSE = "refuse"
# Marker on a record the user released from hold: the sweeper must not
# re-hold it while the receiver's inbound policy is still ``hold``.
_PEER_RELEASED_REASON = "released"
# Marker on a record sent with explicit ``delivery="queue"``: the sweeper
# must wait until the receiver is ``idle`` and never steer into a running turn.
_PEER_QUEUE_NEXT_TURN_REASON = "queue_next_turn"
# These diagnostics are also stored in session_peer_messages.reason (64 characters).
_STRICT_INIT_FAILURE_REASONS = {
    "The recovered runner did not finish session initialization.": "init_failed: The recovered runner did not finish initialization.",
    "The runner did not accept this session's saved inference configuration": "init_failed: The runner did not accept saved inference settings.",
}
_PEER_NON_STEERABLE_SLASH_COMMANDS = frozenset(
    {"/clear", "/new", "/compact", "/login", "/logout", "/side"}
)
_NATIVE_ATTEMPT_REASON_PREFIX = "native_attempt:"
# A Claude runner claimed (may have pasted) this copy under the suffixed
# delivery attempt; it is never resent.
_NATIVE_CLAIMED_REASON_PREFIX = "native_claimed:"


def _is_queue_next_turn_reason(reason: str | None) -> bool:
    """Whether *reason* marks a record that must wait for an idle turn."""
    if not reason:
        return False
    from omnigent.sdk_peer_delivery import sdk_attempt_delivery

    if sdk_attempt_delivery(reason) == "queue":
        return True
    return (
        reason == _PEER_QUEUE_NEXT_TURN_REASON
        or reason == f"{_PEER_RELEASED_REASON}:{_PEER_QUEUE_NEXT_TURN_REASON}"
        or reason.startswith(f"{_PEER_QUEUE_NEXT_TURN_REASON}:")
    )


def _is_non_steerable_peer_slash(text: str) -> bool:
    stripped = text.strip()
    if not stripped.startswith("/"):
        return False
    return stripped.split(None, 1)[0].lower() in _PEER_NON_STEERABLE_SLASH_COMMANDS


def _native_claimed(reason: str | None) -> bool:
    """Whether a peer record carries a Claude runner's paste claim."""
    return reason is not None and reason.startswith(_NATIVE_CLAIMED_REASON_PREFIX)


def _native_attempt_id(reason: str | None) -> str | None:
    if reason is None:
        return None
    raw = reason.removeprefix(f"{_PEER_RELEASED_REASON}:")
    if raw.startswith(_NATIVE_ATTEMPT_REASON_PREFIX):
        return raw.removeprefix(_NATIVE_ATTEMPT_REASON_PREFIX)
    return None


def _released_peer_reason(reason: str | None) -> bool:
    return reason in (
        _PEER_RELEASED_REASON,
        f"{_PEER_RELEASED_REASON}:{_PEER_QUEUE_NEXT_TURN_REASON}",
    ) or bool(
        reason
        and reason.startswith(f"{_PEER_RELEASED_REASON}:")
        and (_native_attempt_id(reason) is not None or sdk_attempt(reason) is not None)
    )


_OWNER_CHAIN_MAX_HOPS = 32
# A succession chain is at most a few rotations deep; the bound only stops a
# cyclic map from looping forever.
_SUCCESSOR_MAX_HOPS = 8

_WS_COLLAPSE_RE = re.compile(r"\s+")

# The current envelope header: ``msg=`` sits right after the sender id, so
# the record id is captured unambiguously. The whole header and the blank
# separator must match, or a truncated prefix could pass as an envelope.
# Stored transcripts still carry the older envelopes, matched by the legacy
# pattern (DOTALL: a correlation id may contain newlines).
_PEER_ENVELOPE_HEADER_RE = re.compile(
    r"\A\[Peer message from session (?P<sender>[0-9a-f]{32}) msg=(?P<msg>[0-9a-f]{32}) "
    r'"(?P<title>[^"]*)" \((?P<origin>.*?)\) ref=(?P<ref>.*?)\]\n\n',
    re.DOTALL,
)
_LEGACY_PEER_ENVELOPE_HEADER_RE = re.compile(
    r'\A\[Peer message from session [0-9a-f]{32} "[^"]*" \(.*?\) ref=.*? '
    r"msg=([0-9a-f]{32}) — sent by another Omnigent session",
    re.DOTALL,
)


def _peer_envelope_msg_id(text: str) -> str | None:
    """Return the record id an envelope header carries, current or legacy."""
    match = _PEER_ENVELOPE_HEADER_RE.match(text)
    if match is not None:
        return match.group("msg")
    match = _LEGACY_PEER_ENVELOPE_HEADER_RE.match(text)
    return match.group(1) if match is not None else None


PostEventImpl = Callable[..., Any]


def format_peer_envelope(
    *,
    sender_session_id: str,
    sender_title: str | None,
    sender_agent_name: str | None,
    sender_project_id: str | None,
    ref: str,
    peer_id: str,
    text: str,
) -> str:
    """Render the provenance envelope for one peer message.

    :param sender_session_id: The sending session's id.
    :param sender_title: The sender's stored title, closed marker stripped.
    :param sender_agent_name: The sender's public agent display name.
    :param sender_project_id: The sender's project id, or ``None``.
    :param ref: Correlation id or record id; a reply carries it back.
    :param peer_id: This delivery's own record id (``msg=``) — what restart
        reconciliation searches for, distinct from ``ref`` which threads a
        whole reply chain.
    :param text: The sender's message text.
    :returns: The envelope text delivered as receiver user input.
    """
    title = title_without_closed_marker(sender_title) or sender_session_id
    title = title.replace('"', "'")
    agent = sender_agent_name or "session"
    origin = f"{agent} · {sender_project_id}" if sender_project_id else agent
    return (
        f"[Peer message from session {sender_session_id} msg={peer_id} "
        f'"{title}" ({origin}) ref={ref}]\n\n{text}'
    )


def _first_text_block(content: list[dict[str, Any]]) -> str | None:
    """Return the first text block's text, or ``None`` when there is none."""
    for block in content:
        if block.get("type") in ("input_text", "output_text", "text"):
            text = block.get("text")
            if isinstance(text, str):
                return text
    return None


def latest_input_depth(
    conversation_store: ConversationStore,
    peer_store: PeerMessageStore,
    session_id: str,
    *,
    max_items: int = PEER_INPUT_LOOKBACK_ITEMS,
) -> int:
    """Return the relay depth of a session's latest human input trigger.

    Walks the session's items newest first, bounded to *max_items*, and
    classifies the newest user-visible input: a plain user message or an
    AskUserQuestion answer is human (0); a delivered peer envelope carries
    its record's relay depth. Everything else — assistant items, reasoning,
    other tool calls and results, ``[System:`` notices, meta items — is
    transparent, as is an envelope whose record is missing, addressed to
    another session, or no longer delivering/delivered.

    :param conversation_store: Store holding the session's items.
    :param peer_store: Store holding peer records for envelope lookup.
    :param session_id: The sending session whose input is inspected.
    :param max_items: Lookback bound, newest first.
    :returns: The latest input's relay depth; 0 when it was human or no
        input was found, and 0 on any lookup error (never drop a send over
        a depth read).
    """
    try:
        pending_outputs: set[str] = set()
        decided: int | None = None
        after: str | None = None
        seen = 0
        while seen < max_items:
            page = conversation_store.list_items(session_id, limit=100, order="desc", after=after)
            if not page.data:
                break
            for item in page.data:
                data = item.data
                if isinstance(data, FunctionCallData) and data.call_id in pending_outputs:
                    if data.name == "AskUserQuestion":
                        # The answer is newer than the message that set
                        # ``decided``: the human spoke after it.
                        return 0
                    pending_outputs.discard(data.call_id)
                    if decided is not None and not pending_outputs:
                        return decided
                    continue
                if decided is not None:
                    # Only the outputs pending at decision time still matter.
                    continue
                if isinstance(data, FunctionCallOutputData) and data.is_error is not True:
                    pending_outputs.add(data.call_id)
                    continue
                if (
                    item.type == "message"
                    and isinstance(data, MessageData)
                    and data.role == "user"
                    and not data.is_meta
                ):
                    text = _first_text_block(data.content)
                    if text is not None and text.startswith("[System:"):
                        continue
                    if text is not None and text.startswith("[Peer message from session "):
                        msg_id = _peer_envelope_msg_id(text)
                        if msg_id is None:
                            continue
                        record = peer_store.get(msg_id)
                        if (
                            record is None
                            or record.receiver_session_id != session_id
                            or record.state not in ("delivering", "delivered")
                        ):
                            continue
                        value = record.relay_depth
                    else:
                        value = 0
                    if not pending_outputs:
                        return value
                    decided = value
            after = page.last_id
            seen += len(page.data)
        return decided if decided is not None else 0
    except Exception:
        _logger.warning("Peer relay depth lookup failed", exc_info=True)
        return 0


def has_older_undelivered(
    peer_message_store: PeerMessageStore,
    sender_id: str,
    receiver_id: str,
    before_created_at: int | None = None,
    exclude_id: str | None = None,
) -> bool:
    """Whether *sender_id* holds an older undelivered record to *receiver_id*.

    Per-pair FIFO for steering: the inline send route and the sweeper both
    defer a newer record while an earlier ``pending`` / ``queued`` /
    ``delivering`` one from the same sender is still on its way to the same
    receiver. In-flight ``delivering`` records block too, so an uncertain
    record holds this pair's newer messages (they stay durable as
    ``queued``) until reconciliation settles it. Existing records use their
    durable pair sequence; legacy test doubles fall back to timestamps.
    *exclude_id* skips the record under judgment. The
    sender-scoped lookup asks for the two oldest matching records, so the
    true oldest is found no matter how many newer same-pair records exist.

    :param peer_message_store: Durable record store.
    :param sender_id: The sending session.
    :param receiver_id: The receiving session.
    :param before_created_at: Only records created before this epoch second
        count as older, or ``None`` for no ordering bound.
    :param exclude_id: A record id to ignore, or ``None``.
    :returns: ``True`` when an older undelivered record exists.
    """
    target = peer_message_store.get(exclude_id) if exclude_id is not None else None
    records = peer_message_store.list_for_session(
        receiver_id,
        ("pending", "queued", "delivering"),
        2,
        sender_session_id=sender_id,
        oldest_first=True,
    )
    for record in records:
        if record.id == exclude_id:
            continue
        if target is not None and target.pair_sequence is not None:
            if record.pair_sequence is None or record.pair_sequence < target.pair_sequence:
                return True
            continue
        if before_created_at is not None and record.created_at >= before_created_at:
            continue
        return True
    return False


def _has_blocking_elicitation(conv: Conversation, events: list[dict[str, Any]]) -> bool:
    """Whether a pending elicitation owns the receiver's input.

    Async cards (``params.async_kind`` in question / approval) never block
    the turn. A persisted ``pending_elicitation_count`` above the local
    index size means an elicitation this replica cannot classify (recorded
    elsewhere), so treat it as blocking.
    """
    for event in events:
        params = event.get("params")
        if not isinstance(params, dict) or params.get("async_kind") not in (
            "question",
            "approval",
        ):
            return True
    persisted = conv.pending_elicitation_count or 0
    return persisted > len(events)


def _is_steerable_harness(conv: Conversation) -> bool:
    """Whether a native receiver's harness may take steered peer input."""
    try:
        harness = _native_terminal_runtime(conv)[2]
    except OmnigentError:
        return False
    return harness in _STEERABLE_NATIVE_HARNESSES


def _needs_native_peer_receipt(conv: Conversation) -> bool:
    try:
        return _native_terminal_runtime(conv)[2] in {
            "codex-native",
            "pi-native",
            "antigravity-native",
        }
    except OmnigentError:
        return False


def _peer_reachable_child(conv: Conversation) -> bool:
    """Whether a child session may receive peer messages.

    A dispatched Claude Code / Codex / Pi / Antigravity child runs its own terminal
    turn on the envelope. Native mirrors route input through their parent's runtime, and
    SDK / other harnesses have no result key, so both stay refused. A read
    error refuses rather than admitting an unreachable child.

    :param conv: The receiver row.
    :returns: ``True`` when the child is a reachable native terminal session.
    """
    try:
        if conv.kind != "sub_agent" or is_parent_owned_subagent(conv):
            return False
        return _native_terminal_runtime(conv)[2] in _PEER_REACHABLE_NATIVE_HARNESSES
    except Exception:
        return False


def peer_thread_origin_is_receiver(
    peer_store: PeerMessageStore, record: SessionPeerMessage
) -> bool:
    """Whether the thread *record* belongs to was started by its receiver.

    The thread key is the record's explicit ``correlation_id``; else the ref
    of the receiver→sender record linked to this record by ``reply_peer_id``
    (the first confirmed answer, found by an
    exact lookup on that id); else the record opens its own thread and the
    answer is ``False``. The origin is the earliest record in either
    direction whose ``ref`` or ``id`` equals the key, found with an exact
    unbounded lookup. When only one direction matches, that direction is the
    origin. On a ``created_at`` tie the receiver's record wins.

    :param peer_store: Durable record store.
    :param record: The record whose thread is classified.
    :returns: ``True`` when the origin record was sent by
        ``record.receiver_session_id``.
    """
    receiver_id = record.receiver_session_id
    sender_id = record.sender_session_id
    key = record.correlation_id
    if not key:
        linked = peer_store.find_replied_by(record.id)
        if (
            linked is None
            or linked.sender_session_id != receiver_id
            or linked.receiver_session_id != sender_id
        ):
            return False
        key = linked.ref

    c_first = peer_store.find_sent(receiver_id, sender_id, key, 0, oldest=True)
    if c_first is None:
        return False
    s_first = peer_store.find_sent(sender_id, receiver_id, key, 0, oldest=True)
    if s_first is None:
        return True
    return c_first.created_at <= s_first.created_at


@dataclass(frozen=True)
class PeerLimits:
    """Admission budgets for one sender owner.

    Defaults are the module constants; the send route resolves the sender
    owner's stored settings into an instance per send.
    """

    pair_count: int
    pair_window_s: float
    sender_count: int
    sender_window_s: float
    dup_window_s: float

    @classmethod
    def from_settings(cls, settings: CollabSettings) -> PeerLimits:
        """Project the owner's stored pair / sender / duplicate budgets."""
        return cls(
            pair_count=settings.pair_rate_count,
            pair_window_s=settings.pair_rate_window_s,
            sender_count=settings.sender_rate_count,
            sender_window_s=settings.sender_rate_window_s,
            dup_window_s=settings.duplicate_window_s,
        )


DEFAULT_PEER_LIMITS = PeerLimits(
    pair_count=PEER_PAIR_LIMIT,
    pair_window_s=PEER_PAIR_WINDOW_S,
    sender_count=PEER_SENDER_LIMIT,
    sender_window_s=PEER_SENDER_WINDOW_S,
    dup_window_s=PEER_DUP_WINDOW,
)


class _PeerAdmission:
    """Process-local loop guards for peer sends.

    One asyncio lock per sender serializes admission; the duplicate check
    plus the slot reservation happen atomically under that lock BEFORE any
    await on stores or the runner, so two identical concurrent sends admit
    exactly once. Admission never refuses: a send past the owner's configured
    pair / sender budget takes a future slot, and the route stores
    ``not_before`` from it. A later failed send removes its own slot by
    value so a pair backlog never leaves a phantom entry behind.

    The lock only serializes coroutines running on the same event loop.
    Concurrent ASGI requests on different loops (or threads) still race;
    the duplicate reservation is best-effort there, same as the sibling
    process-local guards elsewhere in the server.
    """

    def __init__(self) -> None:
        self._locks: dict[str, asyncio.Lock] = {}
        self._pair_sends: dict[tuple[str, str], list[float]] = {}
        self._sender_sends: dict[str, list[float]] = {}
        self._pair_texts: dict[tuple[str, str, str, str], tuple[float, str | None]] = {}

    def _lock_for(self, sender_id: str) -> asyncio.Lock:
        """Return the admission lock for one sender (event-loop-local)."""
        lock = self._locks.get(sender_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[sender_id] = lock
        return lock

    @staticmethod
    def normalize_text(text: str) -> str:
        """Collapse whitespace for duplicate comparison."""
        return _WS_COLLAPSE_RE.sub(" ", text).strip()

    @staticmethod
    def _text_key(
        sender_id: str,
        receiver_id: str,
        correlation_id: str | None,
        text: str,
    ) -> tuple[str, str, str, str]:
        """Return the duplicate-ledger key for one send.

        Two sends are duplicate candidates only on the same thread: same
        sender, receiver, correlation id and normalized text.
        """
        return (
            sender_id,
            receiver_id,
            correlation_id or "",
            _PeerAdmission.normalize_text(text),
        )

    def pending_peer_id(
        self,
        sender_id: str,
        receiver_id: str,
        correlation_id: str | None,
        text: str,
    ) -> str | None:
        """Return the record id bound to this send's ledger entry, if any.

        The route reads the record off-thread and passes the resulting
        ``earlier_undelivered`` bool to :meth:`reserve`, so this stays a
        sync, in-memory lookup under the sender's admission lock.
        """
        entry = self._pair_texts.get(self._text_key(sender_id, receiver_id, correlation_id, text))
        return entry[1] if entry is not None else None

    def note_record(
        self,
        sender_id: str,
        receiver_id: str,
        correlation_id: str | None,
        text: str,
        peer_id: str,
    ) -> None:
        """Bind the record a send created to its ledger entry.

        A no-op when the key is gone (a failed send already released it),
        so the ledger only ever tracks records that may still deliver.
        """
        key = self._text_key(sender_id, receiver_id, correlation_id, text)
        entry = self._pair_texts.get(key)
        if entry is None:
            return
        self._pair_texts[key] = (entry[0], peer_id)

    def reserve(
        self,
        sender_id: str,
        receiver_id: str,
        text: str,
        *,
        correlation_id: str | None = None,
        limits: PeerLimits = DEFAULT_PEER_LIMITS,
        now: float | None = None,
        earlier_undelivered: bool = False,
    ) -> tuple[str | None, float, float | None]:
        """Admit one send and return its verdict, delay, and slot.

        Duplicate detection runs first, so an identical retry drops instead
        of consuming budget: inside ``dup_window_s`` of the earlier send, or
        — after that window — while the earlier send's record is still
        undelivered (the caller resolved that fact off-thread and passes it
        as *earlier_undelivered*). Same text on a different correlation id
        is a different send. Otherwise the send is always admitted: the slot
        is the earliest time at or after now (and at or after the pair's
        last slot, FIFO per receiver) at which neither window would hold
        more than its limit. The pair ledger is per receiver, so a backlog
        to one receiver never delays sends to another. Ledgers prune against
        the caller's current windows, so a changed limit applies from the
        next send.

        :param sender_id: The sending session.
        :param receiver_id: The receiving session.
        :param text: Raw message text.
        :param correlation_id: The send's thread id, or ``None``.
        :param limits: The sender owner's admission budgets.
        :param now: Monotonic clock override for tests.
        :param earlier_undelivered: Whether the ledger entry's record is
            still undelivered (only consulted after the time window).
        :returns: ``("dropped:duplicate", 0.0, None)`` for a duplicate,
            else ``(None, delay_seconds, slot)``.
        """
        moment = time.monotonic() if now is None else now
        pair = (sender_id, receiver_id)
        normalized = self.normalize_text(text)
        text_key = (sender_id, receiver_id, correlation_id or "", normalized)
        entry = self._pair_texts.get(text_key)
        if entry is not None:
            seen_at, peer_id = entry
            if moment - seen_at < limits.dup_window_s:
                return "dropped:duplicate", 0.0, None
            if peer_id is not None and earlier_undelivered:
                return "dropped:duplicate", 0.0, None
        pair_sends = [
            t for t in self._pair_sends.get(pair, []) if t > moment - limits.pair_window_s
        ]
        sender_sends = [
            t for t in self._sender_sends.get(sender_id, []) if t > moment - limits.sender_window_s
        ]
        slot = max(moment, pair_sends[-1]) if pair_sends else moment
        if len(pair_sends) >= limits.pair_count:
            slot = max(slot, pair_sends[-limits.pair_count] + limits.pair_window_s)
        if len(sender_sends) >= limits.sender_count:
            slot = max(slot, sender_sends[-limits.sender_count] + limits.sender_window_s)
        pair_sends.append(slot)
        sender_sends.append(slot)
        sender_sends.sort()
        self._pair_sends[pair] = pair_sends
        self._sender_sends[sender_id] = sender_sends
        self._pair_texts[text_key] = (moment, None)
        return None, slot - moment, slot

    def release(
        self,
        sender_id: str,
        receiver_id: str,
        text: str,
        *,
        correlation_id: str | None = None,
        verdict: str | None = None,
        slot: float | None = None,
    ) -> None:
        """Release this request's reservation after a terminal outcome.

        A duplicate verdict never held a reservation; a delivered or
        uncertain send keeps its slot and text hash so an identical retry
        inside the window still drops (an uncertain forward may have
        landed). A failed send removes its own slot by value from both
        ledgers plus the text hash.
        """
        if verdict is not None and verdict in ("dropped:duplicate", "delivered", "uncertain"):
            return
        if slot is not None:
            pair_window = self._pair_sends.get((sender_id, receiver_id))
            if pair_window and slot in pair_window:
                pair_window.remove(slot)
            sender_window = self._sender_sends.get(sender_id)
            if sender_window and slot in sender_window:
                sender_window.remove(slot)
        self._pair_texts.pop(
            (sender_id, receiver_id, correlation_id or "", self.normalize_text(text)),
            None,
        )


_PEER_ADMISSION = _PeerAdmission()

# "Not given" sentinel for the shared ``_deliver`` helper's acting-user
# override — the inline send route omits it (its ambient request already
# carries the sender's own auth); the sweeper always passes one.
_ACTING_USER_ID_NOT_GIVEN: Any = object()


class PeerSend(Protocol):
    """Internal peer delivery callable returned by route registration."""

    async def __call__(
        self,
        *,
        sender: Conversation,
        receiver_id: str,
        text: str,
        correlation_id: str | None,
        in_reply_to: str | None = None,
        wait_seconds: int = 0,
        delivery: Literal["queue", "steer"] | None = None,
        peer_id: str | None = None,
        deferred_until: int | None = None,
        require_init_success: bool = False,
        request: Request | None = None,
        acting_user_id: Any = _ACTING_USER_ID_NOT_GIVEN,
    ) -> dict[str, Any]: ...


class PeerRoutes(NamedTuple):
    send: PeerSend
    true_state: Callable[[Conversation], Awaitable[tuple[str, bool | None]]]


def format_peer_back_notice(
    *,
    peer_id: str,
    receiver_session_id: str,
    receiver_title: str | None,
    state: str,
    reason: str | None,
) -> str:
    """Render one back-notice line for a sweeper/action-route transition.

    Several notices to the same sender, generated while it is mid-turn,
    batch into one message (newline-joined lines in this exact format).

    :param peer_id: The record's id.
    :param receiver_session_id: The receiving session's id.
    :param receiver_title: The receiver's stored title, or ``None``/empty
        to fall back to its id.
    :param state: The transition's terminal state (``delivered`` /
        ``failed`` / ``expired`` / ``refused_by_user``).
    :param reason: The disposition reason; rendered only when truthy.
    :returns: One ``[System: ...]`` line.
    """
    title = title_without_closed_marker(receiver_title) or receiver_session_id
    title = title.replace('"', "'")
    suffix = f" ({reason})" if reason else ""
    return (
        f"[System: peer message {peer_id} to session {receiver_session_id} "
        f'"{title}" {state}{suffix}]'
    )


# MySQL session_peer_messages.text is BLOB (65,535 bytes compressed).
PEER_MESSAGE_MAX_STORED_BYTES = 65_535


def validate_peer_message_storage(value: str) -> str:
    """Reject messages whose compressed frame exceeds MySQL BLOB capacity."""
    if len(value.encode("utf-8")) > PEER_MESSAGE_MAX_STORED_BYTES - 64:
        encoded = encode(value)
        if encoded is not None and len(encoded) > PEER_MESSAGE_MAX_STORED_BYTES:
            raise ValueError("message exceeds the 64 KiB compressed storage limit")
    return value


class _PeerDeliveryRequest(BaseModel):
    sender_session_id: str = Field(min_length=1)
    text: str = Field(min_length=1, max_length=SESSION_MESSAGE_MAX_CHARS)
    correlation_id: str | None = Field(default=None, min_length=1, max_length=64)
    in_reply_to: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")
    wait_seconds: int = Field(default=0, ge=0)
    delivery: Literal["queue", "steer"] | None = None

    @field_validator("text")
    @classmethod
    def _fits_storage(cls, value: str) -> str:
        return validate_peer_message_storage(value)


class PeerSendRequest(_PeerDeliveryRequest):
    """Body of ``POST /sessions/{receiver_id}/peer-messages``."""

    text: str = Field(min_length=1, max_length=SESSION_MESSAGE_MAX_CHARS)


class PeerActionRequest(BaseModel):
    """Body of ``POST /sessions/{id}/peer-messages/{peer_id}/action``."""

    action: str = Field(pattern="^(release|refuse)$")


def _tunnel_token(request: Request) -> str:
    """Return the request's runner tunnel token, or ``""`` when absent."""
    return (request.headers.get(RUNNER_TUNNEL_TOKEN_HEADER) or "").strip()


def _runner_authorized_for_sender(
    request: Request,
    sender: Conversation,
    runner_tunnel_tokens: frozenset[str] | None,
) -> bool:
    """Check the tunnel token proves the sender's runner.

    :param request: The incoming request carrying the tunnel header.
    :param sender: The claimed sender session.
    :param runner_tunnel_tokens: Server allow-list, or ``None``.
    :returns: ``True`` when the token is allow-listed or bound to the
        sender's runner id.
    """
    token = _tunnel_token(request)
    if not token:
        return False
    if runner_tunnel_tokens is not None and token in runner_tunnel_tokens:
        return True
    try:
        bound = token_bound_runner_id(token)
    except RuntimeError:
        return False
    return isinstance(sender.runner_id, str) and bound == sender.runner_id


def _top_level_ancestor(
    conv: Conversation,
    conversation_store: ConversationStore,
) -> Conversation:
    """Walk ``parent_conversation_id`` to the top-level ancestor.

    :param conv: The starting session row.
    :param conversation_store: Store used for the parent walk.
    :returns: The top-level session (or *conv* itself when top-level).
    """
    current = conv
    for _ in range(_OWNER_CHAIN_MAX_HOPS):
        parent_id = current.parent_conversation_id
        if parent_id is None:
            return current
        parent = conversation_store.get_conversation(parent_id)
        if parent is None:
            return current
        current = parent
    return current


def resolve_succeeded_by(
    conversation_store: ConversationStore,
    session_id: str,
) -> str:
    """Follow ``omnigent.succeeded_by`` links to the final successor.

    At most ``_SUCCESSOR_MAX_HOPS`` links are followed. A cycle is refused:
    the original id is returned so callers behave as today, and the cycle is
    logged. A missing session or an absent label ends the walk.

    :param conversation_store: Store used for the session reads.
    :param session_id: The addressed session.
    :returns: The final successor id, or *session_id* on no/looping chain.
    """
    current = session_id
    seen = {session_id}
    for _ in range(_SUCCESSOR_MAX_HOPS):
        conv = conversation_store.get_conversation(current)
        if conv is None:
            return current
        successor = (conv.labels or {}).get(SUCCEEDED_BY_LABEL_KEY)
        if not successor:
            return current
        if successor in seen:
            _logger.warning(
                "Session succession loop at %s -> %s; not redirecting",
                current,
                successor,
                extra={"session_id": session_id},
            )
            return session_id
        seen.add(successor)
        current = successor
    return current


def effective_owner_id(
    conv: Conversation,
    conversation_store: ConversationStore,
    permission_store: PermissionStore | None,
) -> str | None:
    """Return the effective (top-level) owner of a session.

    :param conv: The session row.
    :param conversation_store: Store used for the parent walk.
    :param permission_store: Permission store, or ``None``.
    :returns: The top-level owner's user id, or ``None`` when the
        permission store is absent or no owner grant exists.
    """
    if permission_store is None:
        return None
    top = _top_level_ancestor(conv, conversation_store)
    return get_session_owner_id(top.id, permission_store)


def _public_peer_reason(record: SessionPeerMessage) -> str | None:
    if record.reason == "unconfirmed":
        return None
    if (record.reason or "").startswith("deferred:"):
        return "pending_input"
    sdk = sdk_attempt(record.reason)
    if sdk is not None:
        return (
            "sdk_delivery_unknown"
            if sdk[1] == "unknown"
            else "awaiting_sdk_receipt"
            if record.state == "delivering"
            else None
        )
    if _native_attempt_id(record.reason) is not None or _native_claimed(record.reason):
        return "awaiting_native_receipt" if record.state == "delivering" else None
    if _is_queue_next_turn_reason(record.reason):
        if record.reason and record.reason.startswith(f"{_PEER_QUEUE_NEXT_TURN_REASON}:"):
            return record.reason.removeprefix(f"{_PEER_QUEUE_NEXT_TURN_REASON}:") or None
        return None
    return record.reason


def _record_to_dict(record: SessionPeerMessage) -> dict[str, Any]:
    """Render a peer-message record for the API."""
    return {
        "peer_id": record.id,
        "sender_session_id": record.sender_session_id,
        "receiver_session_id": record.receiver_session_id,
        "correlation_id": record.correlation_id,
        "ref": record.ref,
        "text": record.text,
        "state": record.state,
        "reason": _public_peer_reason(record),
        "reply_peer_id": record.reply_peer_id,
        "in_reply_to": record.in_reply_to,
        "accepted_at": record.accepted_at,
        "replied_at": record.replied_at,
        "created_at": record.created_at,
        "updated_at": record.updated_at,
        "expires_at": record.expires_at,
    }


def _sender_agent_name(sender: Conversation, agent_store: AgentStore | None) -> str | None:
    if agent_store is None or not sender.agent_id:
        return None
    try:
        agent = agent_store.get(sender.agent_id)
    except Exception:
        return None
    return public_agent_name(agent.name) if agent is not None else None


def _sender_project_id(sender: Conversation) -> str | None:
    return sender.project_id or (sender.labels or {}).get(PROJECT_LABEL_KEY)


def register_peer_routes(
    router: APIRouter,
    *,
    post_event_impl: PostEventImpl,
    conversation_store: ConversationStore,
    permission_store: PermissionStore | None = None,
    auth_provider: Any | None = None,
    liveness_lookup: Callable[[list[str]], dict[str, SessionLiveness]] | None = None,
    runner_tunnel_tokens: frozenset[str] | None = None,
    feature_flags: FeatureFlags | None = None,
    peer_message_store: PeerMessageStore | None = None,
    runner_router: RunnerRouter | None = None,
    agent_store: AgentStore | None = None,
    host_registry: Any | None = None,
    app_state: Any | None = None,
) -> PeerRoutes:
    """Register the peer-messaging routes on the sessions router.

    :param router: The sessions router to register on.
    :param post_event_impl: The ``_post_event_impl`` closure for inline
        delivery as a receiver user message.
    :param conversation_store: Store for session reads.
    :param permission_store: Permission store, or ``None`` in single-user
        local mode.
    :param auth_provider: Auth provider for user identity extraction.
    :param liveness_lookup: Bulk session-liveness lookup.
    :param runner_tunnel_tokens: Server tunnel-token allow-list.
    :param feature_flags: Resolved feature snapshot.
    :param peer_message_store: Durable record store.
    :param runner_router: Router resolving the receiver's runner client.
    :param agent_store: Store for the sender's public agent name.
    :param host_registry: Live host registry — the keep-warm sweeper's host
        capability gate.
    :param app_state: The owning FastAPI app's ``.state``, or ``None``.
        When the flag is on and a store is configured, the constructed
        :class:`~omnigent.server.peer_sweeper.PeerSweeper` is stashed on
        ``app_state.peer_sweeper`` for the lifespan to start/stop; ``None``
        input skips the stash (routers built for focused tests without a
        host app), and a disabled/unconfigured setup stashes ``None``.
        The keep-warm sweeper is constructed and stashed unconditionally.
    """
    flags = feature_flags if feature_flags is not None else resolve_feature_flags()

    def _receiver_summary(
        receiver: Conversation,
        *,
        runner_online: bool | None,
    ) -> dict[str, Any]:
        agent_name = None
        if agent_store is not None and receiver.agent_id:
            try:
                agent = agent_store.get(receiver.agent_id)
            except Exception:
                agent = None
            agent_name = public_agent_name(agent.name) if agent is not None else None
        return {
            "id": receiver.id,
            "title": title_without_closed_marker(receiver.title),
            "agent_name": agent_name,
            "status": _session_status_from_cache(receiver.id, receiver.live_status),
            "runner_online": runner_online,
        }

    def _liveness(receiver_id: str) -> SessionLiveness | None:
        if liveness_lookup is None:
            return None
        try:
            return liveness_lookup([receiver_id]).get(receiver_id)
        except Exception:
            _logger.warning("Peer liveness lookup failed", exc_info=True)
            return None

    def _new_record_id(correlation_id: str | None) -> str:
        del correlation_id
        return secrets.token_hex(16)

    def _sdk_capable(conv: Conversation) -> bool:
        if not flags.enabled(Feature.SDK_PEER_STEERING) or runner_router is None:
            return False
        try:
            harness = _resolve_harness(conv, agent_store=agent_store)
        except Exception:
            return False
        if harness not in ("codex", "claude-sdk", "pi"):
            return False
        has_capability = getattr(runner_router, "runner_has_capability", None)
        if has_capability is None or not has_capability(conv.runner_id, SDK_PEER_CAPABILITY):
            return False
        if harness == "pi":
            return has_capability(conv.runner_id, PI_RPC_PEER_CAPABILITY)
        return harness != "claude-sdk" or has_capability(
            conv.runner_id, CLAUDE_SDK_PEER_CAPABILITY
        )

    async def _true_state(
        conv: Conversation, *, receiver: bool = False
    ) -> tuple[str, bool | None]:
        """Return a session's true state and runner_online (D6/D7 table).

        ``state`` is one of ``offline`` / ``not_ready`` / ``busy`` /
        ``steerable`` / ``idle``. A native session gets one readiness probe
        per call; an SDK session is always ready. Shared by the send route
        (receiver) and the sweeper (receiver readiness, sender notice
        idle-gate) so both apply the exact same gate.

        ``receiver=True`` is passed at the receiver call sites: a peer
        message is never steered into a child's running turn, so a busy
        child reads ``busy`` instead of ``steerable`` and the send queues.

        A dead runner on a live host is *relaunchable*, not offline: the
        events path relaunches it and initializes the terminal itself, so
        this skips the native readiness probe (nothing to probe yet) and
        reports busy/idle from the cached status alone. The returned
        ``runner_online`` always stays the strict signal — only the
        offline/relaunchable classification folds in ``host_online``.

        ``steerable`` is ``busy`` narrowed to when a message may enter a
        running turn without interrupting it: a native receiver whose
        readiness probe passed, whose harness is in
        ``_STEERABLE_NATIVE_HARNESSES``, and whose input no dialog or
        approval owns. A blocking pending elicitation keeps ``busy`` —
        steering past it would answer on the user's behalf.

        Busy is re-read once more after any await above: a turn can start
        concurrently while this coroutine is probing readiness.
        """
        launches = getattr(app_state, "managed_launches", None)
        if conv.runner_id is None and launches is not None and launches.get(conv.id) is not None:
            # Keep durable peer admission asynchronous while provisioning;
            # ordinary events would wait for the launch to finish.
            return "not_ready", False
        liveness = _liveness(conv.id)
        runner_online = liveness.runner_online if liveness is not None else None
        host_online = liveness.host_online if liveness is not None else None
        busy = _session_status_from_cache(conv.id, conv.live_status) in _MID_TURN_STATUSES
        relaunchable = runner_online is False and host_online is True
        if runner_online is False and not relaunchable:
            return "offline", runner_online
        native = False
        terminal_ready: bool | None = None
        if not relaunchable:
            native = await asyncio.to_thread(_is_native_terminal_session, conv)
            if native:
                runner_client = await _get_runner_client(conv.id, runner_router, conversation=conv)
                if runner_client is None:
                    # The liveness stamp can outlive an ungraceful runner death
                    # for up to RUNNER_LIVENESS_TTL_S; a runner no replica can
                    # route to is dead for delivery, and the events path
                    # relaunches it — so reclassify instead of probing.
                    runner_online = False
                    relaunchable = host_online is True
                    if not relaunchable:
                        return "offline", runner_online
                else:
                    try:
                        # No runner_router: a tunnel-drop wait (30 s) would outlast the runner's
                        # 30 s send budget; not_ready defers to the sweeper, and delivery itself
                        # retries via _dispatch_session_event_to_runner_impl.
                        outcome = await _ensure_native_terminal_ready(
                            runner_client,
                            conv.id,
                            conv,
                            persist_resource_event=False,
                        )
                    except Exception:
                        _logger.warning(
                            "Peer native ensure probe raised",
                            exc_info=True,
                            extra={"session_id": conv.id},
                        )
                        terminal_ready = False
                    else:
                        terminal_ready = outcome.error is None
        if native and terminal_ready is False:
            return "not_ready", runner_online
        row = conv
        if not busy:
            fresh = await asyncio.to_thread(conversation_store.get_conversation, conv.id)
            if fresh is not None:
                busy = (
                    _session_status_from_cache(fresh.id, fresh.live_status) in _MID_TURN_STATUSES
                )
                if busy:
                    # Read the count off the row this busy verdict came from.
                    row = fresh
        if busy:
            if not (receiver and conv.parent_conversation_id is not None) and (
                (native and terminal_ready and _is_steerable_harness(conv)) or _sdk_capable(conv)
            ):
                if not _has_blocking_elicitation(row, pending_elicitations.snapshot_for(conv.id)):
                    return "steerable", runner_online
            return "busy", runner_online
        return "idle", runner_online

    async def _deliver(
        request: Request,
        sender: Conversation,
        receiver: Conversation,
        ref: str,
        peer_id: str,
        text: str,
        *,
        attempt_id: str | None = None,
        expected_reason: str | None = None,
        acting_user_id: Any = _ACTING_USER_ID_NOT_GIVEN,
        require_init_success: bool = False,
        delivery_mode: Literal["queue", "steer"] | None = None,
    ) -> tuple[str, str | None]:
        """Deliver one peer message via the events path.

        Readiness is the caller's job (``_true_state``); this only builds
        the envelope, posts it, and maps the outcome — the steps the
        inline send route and the sweeper both need once they've decided
        to deliver. Shared so inline and deferred delivery are one path.

        A native forward can lose its response after the runner accepted
        the input, so an uncertain result must not be retried blindly.
        An explicit ``forwarded: false`` is definitive rejection.

        :param peer_id: This delivery's own record id, threaded into the
            envelope's ``msg=`` field for restart reconciliation.
        :param expected_reason: The sweeper's reason marker, when it set one.
        :returns: The delivery disposition and its reason, if any.
        """
        envelope = format_peer_envelope(
            sender_session_id=sender.id,
            sender_title=sender.title,
            sender_agent_name=_sender_agent_name(sender, agent_store),
            sender_project_id=_sender_project_id(sender),
            ref=ref,
            peer_id=peer_id,
            text=text,
        )
        deliver_impl = post_event_impl
        kwargs: dict[str, Any] = {"trusted_peer": True}
        if acting_user_id is not _ACTING_USER_ID_NOT_GIVEN:
            kwargs["acting_user_id"] = acting_user_id
        if require_init_success:
            kwargs["require_init_success"] = True
        native_receiver = await asyncio.to_thread(_is_native_terminal_session, receiver)
        record = (
            await asyncio.to_thread(peer_message_store.get, peer_id)
            if peer_message_store is not None
            else None
        )
        if (
            record is None
            or record.state != "delivering"
            or record.receiver_session_id != receiver.id
            or record.sender_session_id != sender.id
            or _native_claimed(record.reason)
            or record.reason != expected_reason
        ):
            # An earlier copy may have been claimed during the readiness or
            # terminal lookup. Leave its record to the receipt and reconciliation.
            return "uncertain", "not_ready"
        current_sender = await asyncio.to_thread(conversation_store.get_conversation, sender.id)
        current_receiver = await asyncio.to_thread(
            conversation_store.get_conversation, receiver.id
        )
        if (
            current_sender is None
            or current_receiver is None
            or current_receiver.archived
            or is_session_closed(current_receiver.labels, current_receiver.title)
        ):
            return "rejected", "closed"
        check, _ = await asyncio.to_thread(
            evaluate_peer_send,
            current_sender,
            current_receiver,
            conversation_store,
            permission_store,
            getattr(app_state, "user_preferences_store", None),
            peer_message_store,
            now=now_epoch(),
            in_reply_to=record.in_reply_to,
        )
        if check.refusal:
            return "rejected", f"authorization_refused:{check.refusal}"
        sdk_delivery = bool(sdk_attempt(record.reason))
        try:
            delivery = await deliver_impl(
                request,
                receiver.id,
                SessionEventInput(
                    type="message",
                    data={
                        "role": "user",
                        "content": [{"type": "input_text", "text": envelope}],
                        "peer_message_id": peer_id,
                        **(
                            {
                                "peer_delivery": SDKPeerInput(
                                    peer_id, attempt_id, envelope
                                ).metadata()
                            }
                            if sdk_delivery and attempt_id is not None
                            else {}
                        ),
                        "stable_id": attempt_id or peer_id,
                        **({"delivery_mode": delivery_mode} if delivery_mode is not None else {}),
                    },
                ),
                **kwargs,
            )
        except SteerRefusedError as exc:
            if exc.status_code == 502:
                return "uncertain", exc.reason
            return "rejected", f"steer_refused:{exc.reason}"
        except OmnigentError as exc:
            if exc.code == ErrorCode.QUOTA_STOPPED:
                return "rejected", exc.message
            init_failure = _STRICT_INIT_FAILURE_REASONS.get(exc.message)
            if require_init_success and init_failure is not None:
                return "rejected", init_failure
            if exc.code == ErrorCode.RUNNER_UNAVAILABLE:
                return "failed", "offline"
            if exc.code in {ErrorCode.FORBIDDEN, ErrorCode.UNAUTHORIZED, ErrorCode.INVALID_INPUT}:
                return "rejected", f"authorization_refused:{exc.message}"
            _logger.warning(
                "Peer delivery uncertain: %s",
                exc.message,
                extra={"session_id": receiver.id},
            )
            return "uncertain", "not_ready"
        except HTTPException as exc:
            _logger.warning(
                "Peer delivery raised HTTP %s",
                exc.status_code,
                extra={"session_id": receiver.id},
            )
            return "uncertain", "not_ready"
        if isinstance(delivery, dict) and delivery.get("denied") is True:
            return "rejected", f"policy_denied:{delivery.get('reason') or 'Denied'}"
        if isinstance(delivery, dict) and delivery.get("delivery_outcome") == "held_discussion":
            return "uncertain", "held_discussion"
        if isinstance(delivery, dict) and delivery.get("startup_held"):
            return "uncertain", "pending_input"
        if isinstance(delivery, dict) and delivery.get("forwarded") is False:
            return "rejected", "not_forwarded"
        if (
            native_receiver
            and isinstance(delivery, dict)
            and delivery.get("item_id") is not None
            and delivery.get("pending_id") is None
        ):
            # Only the native terminal-start failure branch produces this
            # shape (the ensure outcome errored and the message was
            # persisted as a failure item): nothing was forwarded, so this
            # is a definite failure and the record must not linger in
            # ``delivering`` where reconciliation could mark it delivered
            # from that persisted envelope.
            return "failed", "not_ready"
        if sdk_delivery:
            return "uncertain", "awaiting_sdk_receipt"
        if native_receiver and (
            _needs_native_peer_receipt(receiver)
            or (isinstance(delivery, dict) and delivery.get("native_receipt_pending") is True)
        ):
            # The events POST only confirms that the runner has the message
            # (a claim-capable Claude runner answers before it pastes). The
            # native terminal accepts it later; the durable record settles
            # from the terminal-originated transcript mirror.
            return "uncertain", "awaiting_native_receipt"
        from omnigent.server.peer_input import confirmed_dispatch

        if not native_receiver and isinstance(delivery, dict) and confirmed_dispatch(delivery):
            return "delivered", None
        # Legacy queued acknowledgements retain their disposition, but cannot prove a reply.
        return "delivered", "unconfirmed"

    @router.post(
        "/sessions/{receiver_id}/peer-messages",
        include_in_schema=False,
        status_code=200,
        response_model=None,
    )
    async def send_peer_message(
        request: Request,
        receiver_id: str,
        body: PeerSendRequest,
    ) -> dict[str, Any]:
        """Send a chat-style message from one session to another."""
        if not flags.enabled(Feature.SESSION_PEER_MESSAGING):
            return {
                "disposition": "refused",
                "reason": "feature_disabled",
                "peer_id": None,
                "ref": body.correlation_id or "",
                "receiver": {"id": receiver_id},
            }
        if peer_message_store is None:
            raise OmnigentError(
                "Peer messaging is not configured on this server",
                code=ErrorCode.INTERNAL_ERROR,
            )
        sender = await asyncio.to_thread(
            conversation_store.get_conversation, body.sender_session_id
        )
        if sender is None:
            raise OmnigentError(
                f"Unknown sender session {body.sender_session_id!r}",
                code=ErrorCode.UNAUTHORIZED,
            )
        if not _runner_authorized_for_sender(request, sender, runner_tunnel_tokens):
            raise OmnigentError(
                "Runner tunnel token is not bound to the sender session's runner",
                code=ErrorCode.UNAUTHORIZED,
            )
        user_id = _get_user_id(request, auth_provider)
        receiver = await asyncio.to_thread(conversation_store.get_conversation, receiver_id)
        if receiver is None:
            raise _session_not_found()
        if permission_store is not None:
            sender_owner = await asyncio.to_thread(
                effective_owner_id, sender, conversation_store, permission_store
            )
            receiver_owner = await asyncio.to_thread(
                effective_owner_id, receiver, conversation_store, permission_store
            )
            if sender_owner is None or receiver_owner is None or sender_owner != receiver_owner:
                # No receiver summary: ownership isn't established yet, so the
                # sender must not learn the receiver's title/agent/status.
                return {
                    "disposition": "refused",
                    "reason": "not_same_owner",
                    "peer_id": None,
                    "ref": body.correlation_id or "",
                }
            await _require_access_and_level(
                user_id, receiver_id, LEVEL_EDIT, permission_store, conversation_store
            )
        return await peer_send(
            sender=sender,
            receiver_id=receiver_id,
            text=body.text,
            correlation_id=body.correlation_id,
            in_reply_to=body.in_reply_to,
            wait_seconds=body.wait_seconds,
            delivery=body.delivery,
            request=request,
        )

    async def peer_send(
        *,
        sender: Conversation,
        receiver_id: str,
        text: str,
        correlation_id: str | None,
        in_reply_to: str | None = None,
        wait_seconds: int = 0,
        delivery: Literal["queue", "steer"] | None = None,
        peer_id: str | None = None,
        deferred_until: int | None = None,
        require_init_success: bool = False,
        request: Request | None = None,
        acting_user_id: Any = _ACTING_USER_ID_NOT_GIVEN,
    ) -> dict[str, Any]:
        """Run the S1 policy chain and delivery for one peer message."""
        if request is None:
            from omnigent.server.peer_sweeper import PeerSweeper

            request = PeerSweeper._synthetic_request(receiver_id, app_state)
        body = _PeerDeliveryRequest(
            sender_session_id=sender.id,
            text=text,
            correlation_id=correlation_id,
            in_reply_to=in_reply_to,
            wait_seconds=wait_seconds,
            delivery=delivery,
        )
        async with _PEER_ADMISSION._lock_for(sender.id):
            from omnigent.server.session_collab import require_session_action_allowed

            addressed = await asyncio.to_thread(conversation_store.get_conversation, receiver_id)
            if addressed is not None and addressed.archived:
                await asyncio.to_thread(
                    require_session_action_allowed,
                    sender,
                    conversation_store,
                    permission_store,
                    getattr(app_state, "user_preferences_store", None),
                    action="send",
                    target=addressed,
                )
            target_id = await asyncio.to_thread(
                resolve_succeeded_by, conversation_store, receiver_id
            )
            try:
                result = await _send_peer_message_locked(
                    request,
                    sender,
                    target_id,
                    body,
                    peer_id=peer_id,
                    deferred_until=deferred_until,
                    require_init_success=require_init_success,
                    acting_user_id=acting_user_id,
                )
            except IntegrityError:
                if peer_id is None or peer_message_store is None:
                    raise
                existing = await asyncio.to_thread(peer_message_store.get, peer_id)
                if existing is None:
                    raise
                result = {
                    "disposition": "existing",
                    "peer_id": existing.id,
                    "ref": existing.ref,
                    "state": existing.state,
                    "reason": _public_peer_reason(existing),
                }
            if target_id != receiver_id:
                result["redirected_to"] = target_id
            return result

    async def _send_peer_message_locked(
        request: Request,
        sender: Conversation,
        receiver_id: str,
        body: _PeerDeliveryRequest,
        *,
        peer_id: str | None,
        deferred_until: int | None,
        require_init_success: bool,
        acting_user_id: Any,
    ) -> dict[str, Any]:
        """Run the send policy chain under the sender lock."""
        sender_id = sender.id
        if not flags.enabled(Feature.SESSION_PEER_MESSAGING):
            return {
                "disposition": "refused",
                "reason": "feature_disabled",
                "peer_id": None,
                "ref": body.correlation_id or "",
                "receiver": {"id": receiver_id},
            }
        if peer_message_store is None:
            raise OmnigentError(
                "Peer messaging is not configured on this server",
                code=ErrorCode.INTERNAL_ERROR,
            )
        if peer_id is not None:
            existing = await asyncio.to_thread(peer_message_store.get, peer_id)
            if existing is not None:
                return {
                    "disposition": "existing",
                    "peer_id": existing.id,
                    "ref": existing.ref,
                    "state": existing.state,
                    "reason": _public_peer_reason(existing),
                }
        receiver = await asyncio.to_thread(conversation_store.get_conversation, receiver_id)
        if receiver is None:
            raise _session_not_found()
        decision, cfg = await asyncio.to_thread(
            evaluate_peer_send,
            sender,
            receiver,
            conversation_store,
            permission_store,
            getattr(app_state, "user_preferences_store", None),
            peer_message_store,
            now=now_epoch(),
            correlation_id=body.correlation_id,
            in_reply_to=body.in_reply_to,
        )
        if decision.refusal:
            return {
                "disposition": "refused",
                "reason": decision.refusal,
                "peer_id": None,
                "ref": body.correlation_id or "",
            }
        assert cfg is not None
        if body.in_reply_to and body.correlation_id is None:
            body.correlation_id = body.in_reply_to
        if cfg.session_restrictions == "all" and receiver.archived:
            from omnigent.server.session_collab import ARCHIVED_SESSION_DISABLED_MESSAGE

            raise OmnigentError(ARCHIVED_SESSION_DISABLED_MESSAGE, code=ErrorCode.FORBIDDEN)
        # A pending record never outlives the owner's undelivered-message
        # lifetime: an explicit wait_seconds is capped by it.
        effective_wait = min(body.wait_seconds, cfg.undelivered_ttl_s)
        sdk_pi_child = (
            receiver.kind == "sub_agent"
            and not is_parent_owned_subagent(receiver)
            and _sdk_capable(receiver)
            and _resolve_harness(receiver, agent_store=agent_store) == "pi"
        )
        if receiver.parent_conversation_id is not None and not (
            sdk_pi_child or await asyncio.to_thread(_peer_reachable_child, receiver)
        ):
            return {
                "disposition": "refused",
                "reason": "is_subagent",
                "peer_id": None,
                "ref": body.correlation_id or "",
                "receiver": _receiver_summary(receiver, runner_online=None),
            }
        if SIDE_CHAT_LABEL_KEY in (receiver.labels or {}):
            return {
                "disposition": "refused",
                "reason": "side_chat",
                "peer_id": None,
                "ref": body.correlation_id or "",
                "receiver": _receiver_summary(receiver, runner_online=None),
            }
        earlier_peer_id = _PEER_ADMISSION.pending_peer_id(
            sender_id, receiver_id, body.correlation_id, body.text
        )
        earlier_undelivered = False
        if earlier_peer_id is not None:
            earlier = await asyncio.to_thread(peer_message_store.get, earlier_peer_id)
            earlier_undelivered = earlier is not None and earlier.state in _PEER_UNDELIVERED_STATES
        verdict, delay, slot = _PEER_ADMISSION.reserve(
            sender_id,
            receiver_id,
            body.text,
            correlation_id=body.correlation_id,
            limits=PeerLimits.from_settings(cfg),
            earlier_undelivered=earlier_undelivered,
        )
        if verdict is not None:
            disposition, _, reason = verdict.partition(":")
            return {
                "disposition": disposition,
                "reason": reason or None,
                "peer_id": None,
                "ref": body.correlation_id or "",
                "receiver": _receiver_summary(receiver, runner_online=None),
            }
        admitted = slot is not None
        # The whole wall-clock deadline is rounded up: now_epoch() truncates,
        # so rounding only the delay could land the record before its slot.
        not_before = math.ceil(time.time() + delay) if delay > 0 else None
        terminal_verdict: str | None = None
        uncertain = False
        record: SessionPeerMessage | None = None
        runner_online: bool | None = None

        async def _create_peer_record(payload: SessionPeerMessage) -> SessionPeerMessage:
            # Narrowed once at function entry; a nested closure loses it.
            assert peer_message_store is not None
            payload.in_reply_to = decision.origin_id
            created = await asyncio.to_thread(peer_message_store.create, payload)
            _PEER_ADMISSION.note_record(
                sender_id, receiver_id, body.correlation_id, body.text, created.id
            )
            return created

        async def _queued_response_for_record(
            queued: SessionPeerMessage, runner_online: bool | None
        ) -> dict[str, Any]:
            reply_to = decision.origin_id
            queued_response: dict[str, Any] = {
                "disposition": "queued",
                "reason": _public_peer_reason(queued),
                "peer_id": queued.id,
                "ref": queued.ref,
                "receiver": _receiver_summary(receiver, runner_online=runner_online),
            }
            if reply_to is not None:
                queued_response["reply_to"] = reply_to
            return queued_response

        async def _queued_response(
            ref: str,
            now: int,
            runner_online: bool | None,
            depth: int,
            *,
            reason: str | None = None,
        ) -> dict[str, Any]:
            # Narrowed once at function entry (the flag-off/store-absent
            # checks above already returned/raised); a nested closure loses
            # the outer narrowing, so pyright needs this restated.
            assert peer_message_store is not None
            queued = await _create_peer_record(
                SessionPeerMessage(
                    id=peer_id or _new_record_id(body.correlation_id),
                    sender_session_id=sender_id,
                    receiver_session_id=receiver_id,
                    ref=ref,
                    text=body.text,
                    state="queued",
                    correlation_id=body.correlation_id,
                    reason=reason,
                    relay_depth=depth,
                    created_at=now,
                    expires_at=deferred_until or now + cfg.undelivered_ttl_s,
                ),
            )
            return await _queued_response_for_record(queued, runner_online)

        def _steer_busy_reason() -> str:
            if receiver.parent_conversation_id is not None:
                return "peer_steer_disallowed_for_child"
            if _has_blocking_elicitation(receiver, pending_elicitations.snapshot_for(receiver.id)):
                return "awaiting_approval"
            return "harness_unsupported"

        def _refused_steer_response(reason: str) -> dict[str, Any]:
            nonlocal terminal_verdict
            terminal_verdict = f"failed:{reason}"
            return {
                "disposition": "refused",
                "reason": reason,
                "peer_id": None,
                "ref": body.correlation_id or "",
                "receiver": _receiver_summary(receiver, runner_online=runner_online),
            }

        try:
            now = now_epoch()
            ref = body.correlation_id or secrets.token_hex(16)
            depth = (
                await asyncio.to_thread(
                    latest_input_depth, conversation_store, peer_message_store, sender_id
                )
                + 1
            )
            liveness = _liveness(receiver_id)
            runner_online = liveness.runner_online if liveness is not None else None
            # Closed wins over hold/offline/busy (design Data flow order:
            # duplicate → closed → relay hold → inbound hold →
            # offline/not_ready → rate delay → busy).
            if (
                is_session_closed(receiver.labels, receiver.title)
                or receiver.archived_at is not None
            ):
                if body.delivery == "steer":
                    return _refused_steer_response("closed")
                terminal_verdict = "failed:closed"
            if (
                terminal_verdict is None
                and body.delivery == "steer"
                and _is_non_steerable_peer_slash(body.text)
            ):
                return _refused_steer_response("slash_command_not_steerable")
            if terminal_verdict is None and depth > cfg.relay_depth_max:
                if body.delivery == "steer":
                    return _refused_steer_response("relay_limit")
                record = await _create_peer_record(
                    SessionPeerMessage(
                        id=peer_id or _new_record_id(body.correlation_id),
                        sender_session_id=sender_id,
                        receiver_session_id=receiver_id,
                        ref=ref,
                        text=body.text,
                        state="held",
                        correlation_id=body.correlation_id,
                        reason=(
                            f"{_PEER_QUEUE_NEXT_TURN_REASON}:relay_limit"
                            if body.delivery == "queue"
                            else "relay_limit"
                        ),
                        relay_depth=depth,
                        created_at=now,
                        expires_at=deferred_until or now + cfg.undelivered_ttl_s,
                    ),
                )
                reply_to = decision.origin_id
                response: dict[str, Any] = {
                    "disposition": "held",
                    "reason": "relay_limit",
                    "peer_id": record.id,
                    "ref": record.ref,
                    "receiver": _receiver_summary(receiver, runner_online=runner_online),
                }
                if reply_to is not None:
                    response["reply_to"] = reply_to
                return response
            if (
                terminal_verdict is None
                and body.delivery == "steer"
                and (
                    disc_store := getattr(app_state, "discussion_store", None)
                    or getattr(
                        getattr(getattr(request, "app", None), "state", None),
                        "discussion_store",
                        None,
                    )
                )
                is not None
                and await asyncio.to_thread(disc_store.has_unresolved_focus, receiver_id)
            ):
                return _refused_steer_response("session_in_discussion")
            if (
                terminal_verdict is None
                and (receiver.labels or {}).get(_PEER_INBOUND_LABEL) == _PEER_INBOUND_HOLD
            ):
                if body.delivery == "steer":
                    return _refused_steer_response("receiver_holds")
                record = await _create_peer_record(
                    SessionPeerMessage(
                        id=peer_id or _new_record_id(body.correlation_id),
                        sender_session_id=sender_id,
                        receiver_session_id=receiver_id,
                        ref=ref,
                        text=body.text,
                        state="held",
                        correlation_id=body.correlation_id,
                        reason=_PEER_QUEUE_NEXT_TURN_REASON if body.delivery == "queue" else None,
                        relay_depth=depth,
                        created_at=now,
                        expires_at=deferred_until or now + cfg.undelivered_ttl_s,
                    ),
                )
                reply_to = decision.origin_id
                response: dict[str, Any] = {
                    "disposition": "held",
                    "reason": None,
                    "peer_id": record.id,
                    "ref": record.ref,
                    "receiver": _receiver_summary(receiver, runner_online=runner_online),
                }
                if reply_to is not None:
                    response["reply_to"] = reply_to
                return response
            if terminal_verdict is None:
                receiver_state, runner_online = await _true_state(receiver, receiver=True)
                if receiver_state in ("offline", "not_ready"):
                    reason = receiver_state
                    if body.delivery == "steer":
                        return _refused_steer_response(reason)
                    if effective_wait == 0 and deferred_until is None:
                        terminal_verdict = f"failed:{reason}"
                    else:
                        pending_expiry = deferred_until or now + effective_wait
                        if delay > 0:
                            pending_expiry += math.ceil(delay)
                        record = await _create_peer_record(
                            SessionPeerMessage(
                                id=peer_id or _new_record_id(body.correlation_id),
                                sender_session_id=sender_id,
                                receiver_session_id=receiver_id,
                                ref=ref,
                                text=body.text,
                                state="pending",
                                correlation_id=body.correlation_id,
                                reason=(
                                    _PEER_QUEUE_NEXT_TURN_REASON
                                    if body.delivery == "queue"
                                    else reason
                                ),
                                relay_depth=depth,
                                not_before=not_before,
                                created_at=now,
                                expires_at=pending_expiry,
                            ),
                        )
                        reply_to = decision.origin_id
                        response = {
                            "disposition": "pending",
                            "reason": reason,
                            "peer_id": record.id,
                            "ref": record.ref,
                            "receiver": _receiver_summary(receiver, runner_online=runner_online),
                        }
                        if reply_to is not None:
                            response["reply_to"] = reply_to
                        return response
                if terminal_verdict is None and delay > 0:
                    if body.delivery == "steer":
                        return _refused_steer_response("rate_limited")
                    record = await _create_peer_record(
                        SessionPeerMessage(
                            id=peer_id or _new_record_id(body.correlation_id),
                            sender_session_id=sender_id,
                            receiver_session_id=receiver_id,
                            ref=ref,
                            text=body.text,
                            state="queued",
                            correlation_id=body.correlation_id,
                            reason=(
                                _PEER_QUEUE_NEXT_TURN_REASON
                                if body.delivery == "queue"
                                else "rate_delay"
                            ),
                            relay_depth=depth,
                            not_before=not_before,
                            created_at=now,
                            expires_at=deferred_until or now + cfg.undelivered_ttl_s,
                        ),
                    )
                    return await _queued_response_for_record(record, runner_online)
                if terminal_verdict is None and body.delivery == "steer":
                    if receiver_state == "idle":
                        return _refused_steer_response("no_active_turn")
                    if receiver_state == "busy":
                        return _refused_steer_response(_steer_busy_reason())
                    if receiver_state == "steerable" and await asyncio.to_thread(
                        has_older_undelivered,
                        peer_message_store,
                        sender_id,
                        receiver_id,
                    ):
                        return _refused_steer_response("older_messages_queued")
                if terminal_verdict is None and receiver_state == "busy":
                    return await _queued_response(
                        ref,
                        now,
                        runner_online,
                        depth,
                        reason=_PEER_QUEUE_NEXT_TURN_REASON if body.delivery == "queue" else None,
                    )
                if terminal_verdict is None and receiver_state == "steerable":
                    if body.delivery == "queue":
                        return await _queued_response(
                            ref,
                            now,
                            runner_online,
                            depth,
                            reason=_PEER_QUEUE_NEXT_TURN_REASON,
                        )
                    # A steerable receiver may take this message at its next
                    # tool boundary, but this sender's older undelivered
                    # record must not be overtaken (per-pair FIFO).
                    if await asyncio.to_thread(
                        has_older_undelivered,
                        peer_message_store,
                        sender_id,
                        receiver_id,
                    ):
                        return await _queued_response(ref, now, runner_online, depth)
            if terminal_verdict is not None:
                return _terminal_response(
                    terminal_verdict, record, body.correlation_id, receiver, runner_online
                )
            assert record is None
            delivering = await _create_peer_record(
                SessionPeerMessage(
                    id=peer_id or _new_record_id(body.correlation_id),
                    sender_session_id=sender_id,
                    receiver_session_id=receiver_id,
                    ref=ref,
                    text=body.text,
                    state="queued",
                    reason=(
                        sdk_attempt_reason(secrets.token_hex(16), "wait", delivery=body.delivery)
                        if _sdk_capable(receiver)
                        else f"{_NATIVE_ATTEMPT_REASON_PREFIX}{secrets.token_hex(16)}"
                        if _needs_native_peer_receipt(receiver)
                        else None
                    ),
                    correlation_id=body.correlation_id,
                    relay_depth=depth,
                    created_at=now,
                    expires_at=deferred_until or now + cfg.undelivered_ttl_s,
                ),
            )
            record = delivering
            attempt_reason = record.reason
            if not await asyncio.to_thread(
                peer_message_store.claim_oldest,
                record.id,
                attempt_reason,
                ("queued",),
                expected_receiver_id=receiver_id,
                expected_reason=attempt_reason,
            ):
                if body.delivery == "steer":
                    await asyncio.to_thread(
                        peer_message_store.transition,
                        record.id,
                        "failed",
                        "older_messages_queued",
                        ("queued",),
                        expected_receiver_id=receiver_id,
                        expected_reason=attempt_reason,
                    )
                    return _refused_steer_response("older_messages_queued")
                if body.delivery == "queue":
                    await asyncio.to_thread(
                        peer_message_store.transition,
                        record.id,
                        "queued",
                        _PEER_QUEUE_NEXT_TURN_REASON,
                        ("queued",),
                        expected_receiver_id=receiver_id,
                        expected_reason=attempt_reason,
                    )
                return await _queued_response_for_record(record, runner_online)
            record.state = "delivering"
            # Re-check right before delivering: the readiness probe above and
            # this record's own creation each awaited a store write, during
            # which a turn can start concurrently. Busy queues this same
            # record instead of delivering into it (no second record): a
            # dialog or approval owns the input, and a non-steerable harness
            # must not be interrupted mid-turn; a busy claude-native receiver
            # with a genuinely running turn reads back steerable and is
            # steered to its next tool boundary.
            recheck_state, _recheck_runner_online = await _true_state(receiver, receiver=True)
            if body.delivery == "steer" and recheck_state != "steerable":
                recheck_reason = (
                    "no_active_turn"
                    if recheck_state == "idle"
                    else (_steer_busy_reason() if recheck_state == "busy" else recheck_state)
                )
                await asyncio.to_thread(
                    peer_message_store.transition,
                    record.id,
                    "failed",
                    recheck_reason,
                    ("delivering",),
                    exclude_reason_prefix=_NATIVE_CLAIMED_REASON_PREFIX,
                )
                return _refused_steer_response(recheck_reason)
            if recheck_state == "busy" or (
                body.delivery == "queue" and recheck_state == "steerable"
            ):
                # A copy a runner claimed meanwhile keeps delivering for its retry and mirror.
                await asyncio.to_thread(
                    peer_message_store.transition,
                    record.id,
                    "queued",
                    _PEER_QUEUE_NEXT_TURN_REASON if body.delivery == "queue" else None,
                    ("delivering",),
                    exclude_reason_prefix=_NATIVE_CLAIMED_REASON_PREFIX,
                )
                return await _queued_response_for_record(record, runner_online)
            sdk_identity = sdk_attempt(record.reason)
            result_state, reason = await _deliver(
                request,
                sender,
                receiver,
                record.ref,
                record.id,
                body.text,
                attempt_id=(
                    sdk_identity[0]
                    if sdk_identity is not None
                    else _native_attempt_id(record.reason)
                ),
                acting_user_id=acting_user_id,
                expected_reason=attempt_reason,
                require_init_success=require_init_success,
                delivery_mode=body.delivery,
            )
            if (
                body.delivery == "steer"
                and result_state == "rejected"
                and isinstance(reason, str)
                and reason.startswith("steer_refused:")
            ):
                refusal_reason = reason.removeprefix("steer_refused:")
                await asyncio.to_thread(
                    peer_message_store.transition,
                    record.id,
                    "failed",
                    refusal_reason,
                    ("delivering",),
                )
                return _refused_steer_response(refusal_reason)
            if result_state == "uncertain":
                uncertain = True
                try:
                    settled = await asyncio.to_thread(peer_message_store.get, record.id)
                except Exception:
                    # Only a confirmed settlement upgrades the result; keep it trackable.
                    _logger.warning("Peer record re-read failed for %s", record.id, exc_info=True)
                    settled = None
                if settled is not None and settled.state == "delivered":
                    # The receiver's mirror settled this record before the reply was read.
                    uncertain = False
                    result_state, reason = "delivered", None
                else:
                    # The runner may have accepted the input despite a lost or
                    # unconfirmable response. Leave the record in ``delivering``
                    # (no transition) so the sweeper settles it by the msg=
                    # marker after its grace, exactly as for a swept send; an
                    # identical immediate retry still drops as a duplicate
                    # because ``release`` keeps an uncertain send's reservation.
                    response = await _queued_response_for_record(record, runner_online)
                    response["reason"] = "uncertain"
                    return response
            if (
                sdk_identity is not None
                and result_state in ("failed", "rejected")
                and not (reason or "").startswith(
                    ("policy_denied:", "authorization_refused:", "init_failed:")
                )
            ):
                if body.delivery == "steer":
                    await asyncio.to_thread(
                        peer_message_store.transition,
                        record.id,
                        "failed",
                        "no_active_turn",
                        ("delivering",),
                        expected_reason=attempt_reason,
                    )
                    return _refused_steer_response("no_active_turn")
                await asyncio.to_thread(
                    peer_message_store.transition,
                    record.id,
                    "queued",
                    sdk_attempt_reason(sdk_identity[0], "refused", delivery=body.delivery),
                    ("delivering",),
                    expected_reason=attempt_reason,
                )
                fresh = await asyncio.to_thread(peer_message_store.get, record.id)
                return await _queued_response_for_record(fresh or record, runner_online)
            stored_state = "failed" if result_state == "rejected" else result_state
            await asyncio.to_thread(
                peer_message_store.transition,
                record.id,
                stored_state,
                reason,
                ("delivering",),
                expected_receiver_id=receiver_id,
                expected_reason=attempt_reason,
                accepted=stored_state == "delivered" and reason is None,
            )
            if stored_state == "failed":
                terminal_verdict = f"failed:{reason}"
                return _terminal_response(
                    terminal_verdict, record, body.correlation_id, receiver, runner_online
                )
            reply_to = decision.origin_id
            response = {
                "disposition": "delivered",
                "reason": None,
                "peer_id": record.id,
                "ref": record.ref,
                "receiver": _receiver_summary(receiver, runner_online=runner_online),
            }
            if reply_to is not None:
                response["reply_to"] = reply_to
            return response
        finally:
            if admitted:
                outcome = terminal_verdict
                if uncertain:
                    outcome = "uncertain"
                elif outcome is not None and outcome.startswith("failed:"):
                    outcome = "failed"
                elif outcome is None:
                    outcome = "delivered"
                _PEER_ADMISSION.release(
                    sender_id,
                    receiver_id,
                    body.text,
                    correlation_id=body.correlation_id,
                    verdict=outcome,
                    slot=slot,
                )
            admitted = False

    def _terminal_response(
        terminal_verdict: str,
        record: SessionPeerMessage | None,
        correlation_id: str | None,
        receiver: Conversation,
        runner_online: bool | None,
    ) -> dict[str, Any]:
        disposition, _, reason = terminal_verdict.partition(":")
        return {
            "disposition": disposition,
            "reason": reason or None,
            "peer_id": record.id if record is not None else None,
            "ref": record.ref if record is not None else correlation_id or "",
            "receiver": _receiver_summary(receiver, runner_online=runner_online),
        }

    @router.get(
        "/peer-messages/{peer_id}",
        include_in_schema=False,
        response_model=None,
    )
    async def get_peer_message(
        request: Request, peer_id: str, wait_for_reply: bool = False
    ) -> dict[str, Any]:
        """Return one peer-message record with its disposition."""
        if not flags.enabled(Feature.SESSION_PEER_MESSAGING):
            raise OmnigentError("Peer message not found", code=ErrorCode.NOT_FOUND)
        if peer_message_store is None:
            raise OmnigentError(
                "Peer messaging is not configured on this server",
                code=ErrorCode.INTERNAL_ERROR,
            )
        record = await asyncio.to_thread(peer_message_store.get, peer_id)
        if record is None:
            raise OmnigentError("Peer message not found", code=ErrorCode.NOT_FOUND)
        sender = await asyncio.to_thread(
            conversation_store.get_conversation, record.sender_session_id
        )

        async def response(*, runner: bool = False) -> dict[str, Any]:
            result = _record_to_dict(record)
            if not wait_for_reply:
                return result
            from omnigent.server.peer_reach import visible_reply

            result["reply_peer_id"] = result["replied_at"] = None
            if record.reply_peer_id and sender is not None:
                answer = await asyncio.to_thread(
                    visible_reply,
                    record,
                    conversation_store,
                    permission_store,
                    getattr(app_state, "user_preferences_store", None),
                    peer_message_store,
                    now_epoch(),
                )
                if answer is not None and runner:
                    # A former sender's runner cannot read its successor's messages.
                    if answer.receiver_session_id != sender.id:
                        return result
                elif answer is not None and permission_store is not None:
                    for endpoint in (answer.sender_session_id, answer.receiver_session_id):
                        try:
                            await _require_access_and_level(
                                user_id, endpoint, LEVEL_READ, permission_store, conversation_store
                            )
                        except OmnigentError:
                            return result
                if answer is not None:
                    result.update(
                        reply_peer_id=answer.id,
                        replied_at=record.replied_at,
                        confirmed_reply={"peer_id": answer.id, "text": answer.text},
                    )
            return result

        if sender is not None and _runner_authorized_for_sender(
            request, sender, runner_tunnel_tokens
        ):
            remaining = parse_reply_wait_seconds(request.headers.get(REPLY_WAIT_SECONDS_HEADER))
            if remaining is not None and sender.parent_conversation_id:
                try:
                    note_reply_wait_poll(
                        record,
                        sender,
                        remaining,
                        first_poll=request.headers.get("X-Omnigent-Reply-Wait-Start") == "1",
                    )
                except Exception:
                    _logger.warning(
                        "Peer reply-wait display update failed",
                        exc_info=True,
                        extra={"session_id": sender.id, "peer_id": peer_id},
                    )
            return await response(runner=True)
        user_id = _get_user_id(request, auth_provider)
        if permission_store is None:
            return await response()
        if sender is None:
            raise OmnigentError("Peer message not found", code=ErrorCode.NOT_FOUND)
        try:
            await _require_access_and_level(
                user_id,
                record.receiver_session_id,
                LEVEL_READ,
                permission_store,
                conversation_store,
            )
        except OmnigentError as receiver_exc:
            try:
                await _require_access_and_level(
                    user_id,
                    record.sender_session_id,
                    LEVEL_READ,
                    permission_store,
                    conversation_store,
                )
            except OmnigentError:
                pass
            else:
                return await response()
            if receiver_exc.code in (ErrorCode.UNAUTHORIZED, ErrorCode.FORBIDDEN):
                raise receiver_exc
            raise OmnigentError(
                "Peer message not found", code=ErrorCode.NOT_FOUND
            ) from receiver_exc
        return await response()

    @router.get(
        "/sessions/{session_id}/peer-messages",
        include_in_schema=False,
        response_model=None,
    )
    async def list_peer_messages(
        request: Request,
        session_id: str,
        state: str | None = Query(default=None),
    ) -> dict[str, Any]:
        """List records addressed to one session (the held panel source)."""
        if not flags.enabled(Feature.SESSION_PEER_MESSAGING):
            raise _session_not_found()
        if peer_message_store is None:
            raise OmnigentError(
                "Peer messaging is not configured on this server",
                code=ErrorCode.INTERNAL_ERROR,
            )
        user_id = _get_user_id(request, auth_provider)
        conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
        if conv is None:
            raise _session_not_found()
        await _require_access_and_level(
            user_id, session_id, LEVEL_READ, permission_store, conversation_store
        )
        states: tuple[str, ...] | None = None
        if state is not None:
            states = tuple(part.strip() for part in state.split(",") if part.strip())
        records = await asyncio.to_thread(
            peer_message_store.list_for_session, session_id, states, 50
        )
        return {"data": [_record_to_dict(record) for record in records]}

    @router.post(
        "/sessions/{session_id}/peer-messages/{peer_id}/action",
        include_in_schema=False,
        status_code=200,
        response_model=None,
    )
    async def peer_message_action(
        request: Request,
        session_id: str,
        peer_id: str,
        body: PeerActionRequest,
    ) -> dict[str, Any]:
        """Release (held → pending) or refuse a held/pending/queued record.

        Release tags the record with ``reason == "released"``; the sweeper
        reads that marker so a hold policy never re-holds an explicit
        user release.
        """
        if not flags.enabled(Feature.SESSION_PEER_MESSAGING):
            raise _session_not_found()
        if peer_message_store is None:
            raise OmnigentError(
                "Peer messaging is not configured on this server",
                code=ErrorCode.INTERNAL_ERROR,
            )
        user_id = _get_user_id(request, auth_provider)
        conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
        if conv is None:
            raise _session_not_found()
        await _require_access_and_level(
            user_id, session_id, LEVEL_EDIT, permission_store, conversation_store
        )
        record = await asyncio.to_thread(peer_message_store.get, peer_id)
        if record is None or record.receiver_session_id != session_id:
            raise OmnigentError("Peer message not found", code=ErrorCode.NOT_FOUND)
        if body.action == "release":
            release_reason = (
                f"{_PEER_RELEASED_REASON}:{_PEER_QUEUE_NEXT_TURN_REASON}"
                if _is_queue_next_turn_reason(record.reason)
                else _PEER_RELEASED_REASON
            )
            moved = await asyncio.to_thread(
                peer_message_store.transition,
                peer_id,
                "pending",
                release_reason,
                ("held",),
                expected_receiver_id=session_id,
                expected_reason=record.reason,
                relay_depth=0,
                exclude_reason_prefix=_NATIVE_CLAIMED_REASON_PREFIX,
            )
            if not moved and _native_claimed(record.reason):
                # A runner may already have pasted this copy; releasing it would resend it.
                raise OmnigentError(
                    f"Peer message {peer_id!r} may already have reached its receiver",
                    code=ErrorCode.CONFLICT,
                )
            if not moved:
                raise OmnigentError(
                    f"Peer message {peer_id!r} is {record.state}, not held",
                    code=ErrorCode.CONFLICT,
                )
            updated = await asyncio.to_thread(peer_message_store.get, peer_id)
            assert updated is not None
            return _record_to_dict(updated)
        moved = await asyncio.to_thread(
            peer_message_store.transition,
            peer_id,
            "refused_by_user",
            None,
            ("held", "pending", "queued"),
            expected_receiver_id=session_id,
            expected_reason=record.reason,
            notice=True,
        )
        if not moved:
            current = await asyncio.to_thread(peer_message_store.get, peer_id)
            state = current.state if current is not None else record.state
            raise OmnigentError(
                f"Peer message {peer_id!r} is {state}, not actionable",
                code=ErrorCode.CONFLICT,
            )
        updated = await asyncio.to_thread(peer_message_store.get, peer_id)
        assert updated is not None
        if sweeper is not None:
            # Best-effort: the refuse itself already succeeded (CAS above),
            # so a back-notice failure never turns a successful action into
            # a 500 — same fail-open the sweeper's own tick applies.
            try:
                await sweeper.notify(updated, conv.title, app=request.app)
            except Exception:
                _logger.warning(
                    "Peer refuse back-notice failed",
                    exc_info=True,
                    extra={"session_id": session_id, "peer_id": peer_id},
                )
        return _record_to_dict(updated)

    sweeper: Any | None = None
    if flags.enabled(Feature.SESSION_PEER_MESSAGING) and peer_message_store is not None:
        from omnigent.server.peer_sweeper import PeerSweeper

        sweeper = PeerSweeper(
            peer_store=peer_message_store,
            conversation_store=conversation_store,
            permission_store=permission_store,
            true_state=_true_state,
            deliver=_deliver,
            sdk_capable=_sdk_capable,
            post_event_impl=post_event_impl,
            enqueue_scheduled_lead_notices=getattr(
                app_state, "enqueue_scheduled_lead_notices", None
            ),
        )

    from omnigent.server.child_keep_warm import ChildKeepWarmSweeper

    async def _forward_keep_warm_control(session_id: str, event: dict[str, Any]) -> bool:
        result = await _forward_session_change_to_runner(
            session_id, runner_router, event, timeout_s=5.0
        )
        return result is not None and 200 <= result.status_code < 300

    def _keep_warm_host_ok(conv: Conversation) -> bool:
        # Only the EFFECTIVE host counts: children inherit their placement
        # from ancestors, so a child with no host_id of its own can still be
        # hosted. A session no row placed runs on the local in-process
        # runner and counts as supported; a hosted session needs a live host
        # advertising keep_warm_v1. Placement resolution fails closed.
        try:
            inherited = (
                _inherited_placement(conversation_store, conv.parent_conversation_id)
                if conv.parent_conversation_id is not None
                else Placement(None, None, None)
            )
            host_id = _effective_placement(conv, inherited).host_id
        except Exception:
            _logger.warning("Keep-warm host placement resolution failed", exc_info=True)
            return False
        if not host_id:
            return True
        host_store = getattr(app_state, "host_store", None) if app_state is not None else None
        if host_store is None or host_registry is None:
            return False
        try:
            online = host_store.is_online(host_id)
        except Exception:
            _logger.warning("Keep-warm host liveness read failed", exc_info=True)
            return False
        return bool(online) and host_registry.host_supports_keep_warm(host_id)

    # The keep-warm sweeper runs whether or not peer messaging is on; without
    # the peer sweeper its notices to the parent are simply dropped (the
    # label state still settles).
    child_keep_warm = ChildKeepWarmSweeper(
        conversation_store=conversation_store,
        permission_store=permission_store,
        liveness_lookup=liveness_lookup,
        forward_control=_forward_keep_warm_control,
        host_ok=_keep_warm_host_ok,
        notify_line=sweeper.notify_line if sweeper is not None else None,
    )

    from omnigent.server.child_idle import (
        CHILD_IDLE_BATCH_LABEL,
        ChildIdleSweeper,
        NoticeOutcome,
        batch_claim_valid,
        has_pending_card,
        transient_child_error,
    )

    def _owns_idle_parent(conv: Conversation) -> bool:
        return bool(
            runner_router is not None
            and conv.runner_id is not None
            and runner_router.runner_is_online(conv.runner_id)
        )

    def _parent_has_blocking_card(conv: Conversation) -> bool:
        try:
            events = pending_elicitations.snapshot_for(conv.id)
        except Exception:  # fail closed when the card index is unreadable
            return True
        return _has_blocking_elicitation(conv, events)

    async def _idle_notice_eligible(parent: Conversation | None, claim: str) -> bool:
        return bool(
            parent is not None
            and not parent.archived
            and parent.cancel_fenced_generation is None
            and not is_session_closed(parent.labels, parent.title)
            and parent.live_status == "idle"
            and _session_status_from_cache(parent.id, parent.live_status) == "idle"
            and _owns_idle_parent(parent)
            and await asyncio.to_thread(child_idle._live_parent, parent) is not None
            and not _parent_has_blocking_card(parent)
            and batch_claim_valid(parent, claim, int(time.time()))
        )

    async def _ready_idle_notice(
        parent_id: str, claim: str
    ) -> tuple[Conversation, str | None] | None:
        parent = await asyncio.to_thread(conversation_store.get_conversation, parent_id)
        if parent is None or not await _idle_notice_eligible(parent, claim):
            return None
        state, _online = await _true_state(parent)
        fresh = await asyncio.to_thread(conversation_store.get_conversation, parent_id)
        if (
            state != "idle"
            or fresh is None
            or fresh.runner_id != parent.runner_id
            or fresh.archive_revision != parent.archive_revision
            or not await _idle_notice_eligible(fresh, claim)
        ):
            return None
        acting_user = await asyncio.to_thread(
            effective_owner_id, fresh, conversation_store, permission_store
        )
        return fresh, acting_user

    async def _deliver_idle_notice(
        parent_id: str, text: str, acting_user: str | None
    ) -> NoticeOutcome:
        from omnigent.server.peer_sweeper import PeerSweeper

        try:
            result = await post_event_impl(
                PeerSweeper._synthetic_request(parent_id, child_idle._app, runtime_notice=True),
                parent_id,
                SessionEventInput(
                    type="message",
                    data={"role": "user", "content": [{"type": "input_text", "text": text}]},
                ),
                acting_user_id=acting_user,
            )
        except Exception:
            _logger.warning("Idle-child notice acceptance uncertain", exc_info=True)
            return "uncertain"
        if isinstance(result, dict) and result.get("delivery_outcome") == "held_discussion":
            return "accepted"
        if isinstance(result, dict) and result.get("forwarded") is False:
            return "rejected"
        if isinstance(result, dict) and result.get("forwarded") is True:
            return "accepted"
        return "uncertain"

    async def _post_idle_notice(parent_id: str, text: str, claim: str) -> NoticeOutcome:
        ready = await _ready_idle_notice(parent_id, claim)
        if ready is None:
            return "deferred"
        _fresh, acting_user = ready
        return await _deliver_idle_notice(parent_id, text, acting_user)

    async def _post_idle_checkin(
        parent_id: str,
        render_text: Callable[[str | None], Awaitable[str | None]],
        claim: str,
    ) -> NoticeOutcome:
        from omnigent.server.session_collab import collab_owner_for
        from omnigent.server.user_preferences_store import read_child_idle_settings

        ready = await _ready_idle_notice(parent_id, claim)
        if ready is None:
            return "deferred"
        fresh, acting_user = ready
        # Render protected server summaries only against the freshly resolved owner.
        text = await render_text(acting_user)
        if text is None:
            return "deferred"
        # A blocking card or settings update can land while rendering: re-check before delivering.
        try:
            post_render = await asyncio.to_thread(conversation_store.get_conversation, parent_id)
            eligible = (
                post_render is not None
                and post_render.runner_id == fresh.runner_id
                and post_render.archive_revision == fresh.archive_revision
                and await _idle_notice_eligible(post_render, claim)
            )
            if post_render is not None and eligible:
                state_obj = getattr(getattr(child_idle, "_app", None), "state", None)
                prefs_store = getattr(state_obj, "user_preferences_store", None)
                if prefs_store is not None:
                    owner = acting_user or await asyncio.to_thread(
                        collab_owner_for, post_render, conversation_store, permission_store
                    )
                    fresh_settings = await asyncio.to_thread(
                        read_child_idle_settings, prefs_store, owner
                    )
                    freeze_any = fresh_settings.freeze_default.enabled or any(
                        row.enabled for row in fresh_settings.agents.values()
                    )
                    if not fresh_settings.enabled and (
                        not freeze_any or '"wait_' in text or '"due_minutes_ago"' in text
                    ):
                        eligible = False
        except Exception:
            _logger.warning("Post-render idle-child check failed; deferring", exc_info=True)
            return "deferred"
        if not eligible:
            return "deferred"
        return await _deliver_idle_notice(parent_id, text, acting_user)

    async def _resume_frozen_child(child: Conversation, claim: str) -> NoticeOutcome:
        from omnigent.server.peer_sweeper import PeerSweeper
        from omnigent.server.session_collab import collab_owner_for
        from omnigent.server.session_overrides import AGENT_TEMPLATE_ID_LABEL
        from omnigent.server.user_preferences_store import read_child_idle_settings

        fresh = await asyncio.to_thread(conversation_store.get_conversation, child.id)
        parent = (
            await asyncio.to_thread(
                conversation_store.get_conversation, child.parent_conversation_id
            )
            if child.parent_conversation_id
            else None
        )
        live = await asyncio.to_thread(_liveness, child.id)
        lineage_parent = await asyncio.to_thread(child_idle._parent, fresh) if fresh else None
        owner = await asyncio.to_thread(
            collab_owner_for, child, conversation_store, permission_store
        )
        settings = await asyncio.to_thread(
            read_child_idle_settings,
            getattr(child_idle._app.state, "user_preferences_store", None),
            owner,
        )
        row = (
            await asyncio.to_thread(child_idle._freeze_for, fresh, settings, {})
            if fresh is not None
            else None
        )
        if (
            fresh is None
            or parent is None
            or lineage_parent is None
            or row is None
            or not row.enabled
            or not row.resume_once
            or not batch_claim_valid(parent, claim, int(time.time()))
            or not _owns_idle_parent(parent)
            or fresh.archived
            or fresh.cancel_fenced_generation is not None
            or parent.cancel_fenced_generation is not None
            or fresh.cancel_generation != child.cancel_generation
            or is_session_closed(fresh.labels, fresh.title)
            or fresh.parent_conversation_id != child.parent_conversation_id
            or fresh.runner_id != child.runner_id
            or fresh.agent_id != child.agent_id
            or fresh.harness_override != child.harness_override
            or fresh.labels.get(AGENT_TEMPLATE_ID_LABEL)
            != child.labels.get(AGENT_TEMPLATE_ID_LABEL)
            or fresh.archive_revision != child.archive_revision
            or fresh.labels.get("omnigent.running_since")
            != child.labels.get("omnigent.running_since")
            or fresh.live_status not in ("idle", "failed")
            or _session_status_from_cache(fresh.id, fresh.live_status) not in ("idle", "failed")
            or has_pending_card(fresh)
            or not transient_child_error(fresh)
            or live is None
            or live.runner_online is not True
        ):
            return "deferred"
        try:
            result = await post_event_impl(
                PeerSweeper._synthetic_request(child.id, child_idle._app, runtime_notice=True),
                child.id,
                SessionEventInput(
                    type="message",
                    data={
                        "role": "user",
                        "content": [
                            {
                                "type": "input_text",
                                "text": (
                                    "[System: child check-in] Resume the work interrupted "
                                    "by the temporary service error."
                                ),
                            }
                        ],
                    },
                ),
                acting_user_id=effective_owner_id(fresh, conversation_store, permission_store),
            )
        except Exception:
            _logger.warning("Child resume acceptance uncertain", exc_info=True)
            return "uncertain"
        return (
            "rejected"
            if isinstance(result, dict) and result.get("forwarded") is False
            else "accepted"
        )

    async def _wake_wait_owner(owner: Conversation, text: str, attempt_id: str) -> NoticeOutcome:
        from omnigent.server.owner_wake import (
            begin_wait_send,
            owner_wake_stable_id,
            release_rejected_wait_send,
        )
        from omnigent.server.peer_sweeper import PeerSweeper
        from omnigent.server.session_succession import scheduled_send_lock

        async with scheduled_send_lock(owner.id):
            fresh = await asyncio.to_thread(conversation_store.get_conversation, owner.id)
            if (
                fresh is None
                or fresh.archived
                or is_session_closed(fresh.labels, fresh.title)
                or SUCCEEDED_BY_LABEL_KEY in fresh.labels
                or fresh.cancel_fenced_generation is not None
                or fresh.cancel_generation != owner.cancel_generation
            ):
                return "rejected"
            if not _owns_idle_parent(fresh):
                return "deferred"
            state, online = await _true_state(fresh, receiver=True)
            if online is False or state != "idle":
                return "deferred"
            acting_user = await asyncio.to_thread(
                effective_owner_id, fresh, conversation_store, permission_store
            )
            request = PeerSweeper._synthetic_request(
                fresh.id, child_idle._app, runtime_notice=True
            )
            request.state.notice_target = (fresh.id, fresh.runner_id)
            if not await asyncio.to_thread(begin_wait_send, conversation_store, fresh, attempt_id):
                return "uncertain"
            sid = owner_wake_stable_id(attempt_id)
            try:
                result = await post_event_impl(
                    request,
                    fresh.id,
                    SessionEventInput(
                        type="message",
                        data={
                            "role": "user",
                            "content": [{"type": "input_text", "text": text}],
                            "stable_id": sid,
                            "_cancel_generation": owner.cancel_generation,
                        },
                    ),
                    acting_user_id=acting_user,
                )
            except Exception:
                _logger.warning("Owner wait wake acceptance uncertain", exc_info=True)
                return "uncertain"
            if isinstance(result, dict):
                if result.get("reason") == "notice_target_changed":
                    if result.get("queued") is not False or result.get("forwarded") is True:
                        return "uncertain"
                    after = await asyncio.to_thread(conversation_store.get_conversation, fresh.id)
                    if (
                        after is not None
                        and after.cancel_fenced_generation is None
                        and after.cancel_generation == owner.cancel_generation
                    ):
                        destination = await asyncio.to_thread(
                            resolve_succeeded_by, conversation_store, fresh.id
                        )
                        await asyncio.to_thread(
                            release_rejected_wait_send,
                            conversation_store,
                            destination,
                            sid,
                            fresh.id,
                        )
                    if (
                        after is None
                        or after.archived
                        or is_session_closed(after.labels, after.title)
                        or SUCCEEDED_BY_LABEL_KEY in after.labels
                        or after.cancel_fenced_generation is not None
                        or after.cancel_generation != owner.cancel_generation
                    ):
                        return "rejected"
                    return "deferred"
                if (
                    result.get("forwarded") is False
                    or result.get("denied") is True
                    or result.get("reason") == "subtree_cancelled"
                    or (result.get("queued") is False and "forwarded" not in result)
                ):
                    return "rejected"
                if result.get("forwarded") is True or result.get("queued") is True:
                    return "accepted"
            return "uncertain"

    async def _post_digest(
        parent_id: str, text: str, claim: str, delivery_id: str
    ) -> NoticeOutcome:
        from omnigent.server.owner_wake import digest_stable_id
        from omnigent.server.peer_sweeper import PeerSweeper

        ready = await _ready_idle_notice(parent_id, claim)
        if ready is None:
            return "deferred"
        _fresh, acting_user = ready
        try:
            result = await post_event_impl(
                PeerSweeper._synthetic_request(parent_id, child_idle._app, runtime_notice=True),
                parent_id,
                SessionEventInput(
                    type="message",
                    data={
                        "role": "user",
                        "content": [{"type": "input_text", "text": text}],
                        "stable_id": digest_stable_id(delivery_id),
                    },
                ),
                acting_user_id=acting_user,
            )
        except Exception:
            _logger.warning("Digest delivery acceptance uncertain", exc_info=True)
            return "uncertain"
        if isinstance(result, dict) and result.get("delivery_outcome") == "held_discussion":
            return "accepted"
        if isinstance(result, dict) and result.get("forwarded") is False:
            return "rejected"
        if isinstance(result, dict) and result.get("forwarded") is True:
            return "accepted"
        return "uncertain"

    async def _owner_ready(owner: Conversation) -> bool:
        state, _online = await _true_state(owner, receiver=True)
        return state == "idle"

    child_idle = ChildIdleSweeper(
        conversation_store=conversation_store,
        permission_store=permission_store,
        owns_parent=_owns_idle_parent,
        post_notice=_post_idle_notice,
        post_checkin=_post_idle_checkin,
        wake_wait_owner=_wake_wait_owner,
        post_digest=_post_digest,
        owner_ready=_owner_ready,
        liveness_lookup=liveness_lookup,
        host_registry=host_registry,
        resume_child=_resume_frozen_child,
    )
    if app_state is not None:
        from omnigent.server.auth import effective_admin
        from omnigent.server.auto_rotation_notices import AutoRotationNotices
        from omnigent.server.child_context_pressure import (
            ChildContextNotices,
            register_child_context_notices,
        )
        from omnigent.server.host_load_notices import HostLoadNotices
        from omnigent.server.test_run_notices import TestRunNotices

        app_state.auto_rotation_notices = AutoRotationNotices(
            conversation_store=conversation_store,
            permission_store=permission_store,
            prefs_store=getattr(app_state, "user_preferences_store", None),
            runner_router=runner_router,
            owner_for=lambda conv: effective_owner_id(conv, conversation_store, permission_store),
            owns_parent=_owns_idle_parent,
            true_state=_true_state,
            post_event=post_event_impl,
        )
        child_context_notices = ChildContextNotices(
            conversation_store=conversation_store,
            owner_for=lambda conv: effective_owner_id(conv, conversation_store, permission_store),
            post_event=post_event_impl,
            owns=_owns_idle_parent,
        )
        app_state.child_context_notices = child_context_notices
        register_child_context_notices(conversation_store, child_context_notices)
        app_state.host_load_notices = HostLoadNotices(
            conversation_store=conversation_store,
            owner_for=lambda conv: effective_owner_id(conv, conversation_store, permission_store),
            owns_parent=_owns_idle_parent,
            true_state=_true_state,
            post_event=post_event_impl,
            is_admin_owner=(
                None
                if permission_store is None
                else lambda owner: (
                    owner is not None and effective_admin(permission_store.is_admin(owner))
                )
            ),
        )

        test_run_notices: TestRunNotices | None = None

        async def _test_run_parent_fallback(child: Conversation, text: str) -> NoticeOutcome:
            if not child.parent_conversation_id:
                return "rejected"
            parent_id = child.parent_conversation_id
            on_idle = (
                test_run_notices.schedule_idle_retry if test_run_notices is not None else None
            )
            parent = await asyncio.to_thread(conversation_store.get_conversation, parent_id)
            if parent is None or await asyncio.to_thread(child_idle._live_parent, parent) is None:
                child_idle.watch_session_idle(parent_id, on_idle=on_idle)
                return "deferred"
            claim = await asyncio.to_thread(child_idle._claim_batch, parent_id)
            if claim is None:
                child_idle.watch_session_idle(parent_id, on_idle=on_idle)
                return "deferred"
            try:
                ready = await _ready_idle_notice(parent_id, claim)
                if ready is None:
                    child_idle.watch_session_idle(parent_id, on_idle=on_idle)
                    return "deferred"
                _fresh, acting_user = ready
                return await _deliver_idle_notice(parent_id, text, acting_user)
            finally:
                await asyncio.to_thread(
                    conversation_store.compare_and_set_label,
                    parent_id,
                    CHILD_IDLE_BATCH_LABEL,
                    claim,
                    None,
                )

        test_run_notices = TestRunNotices(
            conversation_store=conversation_store,
            prefs_store=getattr(app_state, "user_preferences_store", None),
            owner_for=lambda conv: effective_owner_id(conv, conversation_store, permission_store),
            owns_parent=_owns_idle_parent,
            true_state=_true_state,
            post_event=post_event_impl,
            parent_fallback=_test_run_parent_fallback,
            on_matching_wait=child_idle.nudge_wait,
        )
        app_state.test_run_notices = test_run_notices
        app_state.peer_sweeper = sweeper
        app_state.child_keep_warm = child_keep_warm
        app_state.child_idle = child_idle
        app_state.attention_true_state = _true_state
        app_state.attention_post_event = post_event_impl
    return PeerRoutes(peer_send, _true_state)


__all__ = [
    "PEER_DUP_WINDOW",
    "PEER_HOLD_LIFETIME",
    "PEER_INPUT_LOOKBACK_ITEMS",
    "PEER_PAIR_LIMIT",
    "PEER_PAIR_WINDOW_S",
    "PEER_QUEUE_LIFETIME",
    "PEER_RELAY_DEPTH_LIMIT",
    "PEER_SENDER_LIMIT",
    "PEER_SENDER_WINDOW_S",
    "PeerRoutes",
    "PeerSend",
    "PostEventImpl",
    "effective_owner_id",
    "format_peer_back_notice",
    "format_peer_envelope",
    "register_peer_routes",
    "resolve_succeeded_by",
]
