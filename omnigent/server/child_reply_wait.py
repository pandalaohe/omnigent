"""Display-only child status while a session is blocked on a peer reply.

The runner's existing peer-reply poll marks its GET with the remaining blocking
budget. ``get_peer_message`` records a short, fenced lease for the sender so a
child summary can report ``parent`` / ``peer`` / ``pending`` / ``waiting``
without guessing from message text or ordinary sends. This state never feeds
delivery, wakeups, timing, or permissions.
"""

from __future__ import annotations

import asyncio
import itertools
import logging
import math
import threading
import time
from dataclasses import dataclass, replace
from typing import Literal

import cachetools

from omnigent.db.workspace_cache import WorkspaceScopedCache
from omnigent.entities.conversation import Conversation
from omnigent.entities.peer_message import SessionPeerMessage
from omnigent.server.session_live_state import RUNNING_SINCE_LABEL_KEY
from omnigent.stores.conversation_store import SUCCEEDED_BY_LABEL_KEY

_logger = logging.getLogger(__name__)

REPLY_WAIT_SECONDS_HEADER = "X-Omnigent-Reply-Wait-Seconds"
REPLY_WAIT_TTL_S = 5.0
REPLY_WAIT_PENDING_TTL_S = 2.0
REPLY_WAIT_MAX_S = 600.0

_TERMINAL_RECORD_STATES = {"failed", "expired", "refused_by_user"}


@dataclass(frozen=True)
class _Fence:
    root_id: str
    parent_id: str | None
    runner_id: str | None
    cancel_generation: int
    archive_revision: int
    running_since: str | None


@dataclass(frozen=True)
class _Lease:
    receiver: str
    fence: _Fence
    expires_at: float
    pending: bool = False


_LOCK = threading.Lock()
_wait_entries: WorkspaceScopedCache[str, dict[str, _Lease]] = WorkspaceScopedCache(
    lambda: cachetools.LRUCache(maxsize=4096)
)
# An observation may lapse while a request is in flight. Keep the original
# turn binding beyond the longest poll budget, never attach a retry to a new turn.
_bindings: WorkspaceScopedCache[str, tuple[_Fence, float] | None] = WorkspaceScopedCache(
    lambda: cachetools.TTLCache(maxsize=8192, ttl=REPLY_WAIT_MAX_S + 30)
)
_wait_timers: WorkspaceScopedCache[str, tuple[int, asyncio.TimerHandle]] = WorkspaceScopedCache()
_timer_tokens = itertools.count(1)


def parse_reply_wait_seconds(value: object) -> float | None:
    """Parse a bounded positive remaining-budget header, or return ``None``."""
    if not isinstance(value, str):
        return None
    try:
        seconds = float(value.strip())
    except ValueError:
        return None
    if not math.isfinite(seconds) or seconds <= 0:
        return None
    return min(seconds, REPLY_WAIT_MAX_S)


def _current_live_status(conv: Conversation) -> str | None:
    from omnigent.server.routes._sessions.common import _session_status_cache

    return _session_status_cache.get(conv.id, conv.live_status)


def _running_since(conv: Conversation) -> str | None:
    value = (conv.labels or {}).get(RUNNING_SINCE_LABEL_KEY)
    return value if isinstance(value, str) else None


def _fence_for(conv: Conversation) -> _Fence:
    return _Fence(
        root_id=conv.root_conversation_id,
        parent_id=conv.parent_conversation_id,
        runner_id=conv.runner_id,
        cancel_generation=conv.cancel_generation,
        archive_revision=conv.archive_revision,
        running_since=_running_since(conv),
    )


def _active_turn(conv: Conversation, live_status: str | None) -> bool:
    labels = conv.labels or {}
    return (
        live_status in ("running", "waiting")
        and not conv.archived
        and conv.cancel_fenced_generation is None
        and not labels.get(SUCCEEDED_BY_LABEL_KEY)
    )


def _replace(sender_id: str, entries: dict[str, _Lease]) -> None:
    """Replace the sender's bounded snapshot and schedule its first expiry under lock."""
    old = _wait_timers.pop(sender_id, None)
    if old:
        old[1].cancel()
    if not entries:
        _wait_entries.pop(sender_id, None)
        return
    _wait_entries[sender_id] = entries
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    delay = min(entry.expires_at for entry in entries.values()) - time.monotonic()
    token = next(_timer_tokens)
    handle = loop.call_later(max(0, delay), _on_wait_timer, sender_id, token)
    _wait_timers[sender_id] = (token, handle)


def _notify_parent(sender_id: str) -> None:
    try:
        from omnigent.server.routes._sessions.helpers import _publish_child_status_to_parent

        _publish_child_status_to_parent(sender_id, None)
    except Exception:
        _logger.warning(
            "Child reply-wait display refresh failed",
            exc_info=True,
            extra={"session_id": sender_id},
        )


def _on_wait_timer(sender_id: str, token: int) -> None:
    with _LOCK:
        slot = _wait_timers.get(sender_id)
        if slot is None or slot[0] != token:
            return
        entries = _wait_entries.get(sender_id, {})
        now = time.monotonic()
        kept = {key: item for key, item in entries.items() if item.expires_at > now}
        _replace(sender_id, kept)
    if len(kept) != len(entries):
        _notify_parent(sender_id)


def note_reply_wait_poll(
    record: SessionPeerMessage,
    sender: Conversation,
    remaining_seconds: float,
    *,
    first_poll: bool = True,
) -> None:
    """Observe a blocking GET. Never look up another conversation on the poll path."""
    if record.sender_session_id != sender.id:
        return
    now = time.monotonic()
    fence = _fence_for(sender)
    valid = _active_turn(sender, _current_live_status(sender))
    deadline = now + min(REPLY_WAIT_TTL_S, remaining_seconds)
    if record.expires_at:
        deadline = min(deadline, now + record.expires_at - time.time())
    with _LOCK:
        old = _wait_entries.get(sender.id, {})
        entries = {
            key: item
            for key, item in old.items()
            if valid and item.fence == fence and item.expires_at > now
        }
        previous = entries.pop(record.id, None)
        if first_poll and record.id not in _bindings:
            _bindings[record.id] = (fence, now + remaining_seconds)
        binding = _bindings.get(record.id)
        if binding:
            deadline = min(deadline, binding[1])
        terminal = record.state in _TERMINAL_RECORD_STATES or record.replied_at is not None
        if not valid or not binding or binding[0] != fence or deadline <= now or terminal:
            _bindings[record.id] = None
            if (
                valid
                and previous
                and record.replied_at is not None
                and record.reply_peer_id
                and record.state not in _TERMINAL_RECORD_STATES
            ):
                entries[record.id] = (
                    previous
                    if previous.pending
                    else replace(
                        previous,
                        pending=True,
                        expires_at=min(deadline, now + REPLY_WAIT_PENDING_TTL_S),
                    )
                )
        elif deadline > now and len(entries) < 8:
            entries[record.id] = _Lease(record.receiver_session_id, fence, deadline)
        _replace(sender.id, entries)
    if old.keys() != entries.keys() or (
        record.id in entries and previous and entries[record.id].pending != previous.pending
    ):
        _notify_parent(sender.id)


def reply_target(conv: Conversation) -> str | None:
    """Private lookup used only for a batch filtered by the viewer's visibility."""
    leases = _current(conv)
    blocking = [item for item in leases if not item.pending]
    return blocking[0].receiver if len(blocking) == 1 else None


def _current(conv: Conversation) -> list[_Lease]:
    if not _active_turn(conv, _current_live_status(conv)):
        return []
    with _LOCK:
        entries = _wait_entries.get(conv.id, {})
    now = time.monotonic()
    fence = _fence_for(conv)
    return [item for item in entries.values() if item.expires_at > now and item.fence == fence]


def reply_wait_for(
    conv: Conversation,
    visible: dict[str, Conversation] | None = None,
) -> Literal["peer", "parent", "pending", "waiting"] | None:
    leases = _current(conv)
    if not leases:
        return None
    blocking = [item for item in leases if not item.pending]
    if not blocking:
        return "pending"
    if len(blocking) != 1:
        return "waiting"
    receiver = blocking[0].receiver
    if receiver == conv.parent_conversation_id:
        return "parent"
    target = visible.get(receiver) if visible else None
    if (
        target
        and not target.archived
        and target.id != conv.id
        and not target.labels.get(SUCCEEDED_BY_LABEL_KEY)
        and conv.parent_conversation_id
        and target.parent_conversation_id == conv.parent_conversation_id
        and target.root_conversation_id == conv.root_conversation_id
    ):
        return "peer"
    return "waiting"
