"""Durable child startup holds, released on the host-connection server replica.

This queue supports a single server replica; it does not relay launches across replicas.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import random
import time
from collections import OrderedDict
from collections.abc import Iterable
from contextvars import ContextVar
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

import httpx

from omnigent.db.db_models import current_workspace_id, workspace_scope
from omnigent.entities import Conversation, ConversationItem
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.host.load_level import FACTORY_LINES
from omnigent.inner._subprocess_lifecycle import await_joined
from omnigent.server.dispatch_backoff import backoff_with_jitter
from omnigent.server.peer_input import settle_cancelled_peer_inputs
from omnigent.stores.conversation_store import (
    ARCHIVED_AT_LABEL_KEY,
    ConversationStore,
    LabelGroupChange,
)
from omnigent.util.session_lifecycle import is_session_closed

if TYPE_CHECKING:
    from omnigent.stores.peer_message_store import PeerMessageStore

LABEL = "omnigent.startup.host_load"
CANCELLED_LABEL = "omnigent.startup.cancelled"
INITIAL_INPUT_ID_LABEL = "omnigent.initial_input_id"
# Ids per get_conversations call, the store's usual IN-list batch.
_ROW_BATCH = 500
_WAKE_COALESCE_S = 0.15
_BATCH_LIMIT = 4
_MAX_LAUNCH_ATTEMPTS = 4096
_ACTIVE_RELEASE_GRACE_S = 60.0
_release_session: ContextVar[str | None] = ContextVar("host_load_release", default=None)
_logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class HostLoadHold:
    host_id: str
    at: float


def _release_blocked(conv: Conversation) -> bool:
    return (
        conv.archived
        or conv.cancel_fenced_generation is not None
        or ARCHIVED_AT_LABEL_KEY in conv.labels
        or CANCELLED_LABEL in conv.labels
        or is_session_closed(conv.labels, conv.title)
    )


def _active_hold_markers(conv: Conversation) -> tuple[str, ...]:
    """Return active startup-hold label values across host-load and choice slots."""
    from omnigent.server.session_choice import SLOT_LABEL

    markers: list[str] = []
    for key in (LABEL, SLOT_LABEL):
        value = conv.labels.get(key, "")
        parts = value.split("@")
        if len(parts) >= 2 and parts[0] in {"queued", "releasing"}:
            markers.append(value)
    return tuple(markers)


def _initial_start_is_held(conv: Conversation) -> bool:
    """Return whether ``omnigent.initial_message`` still records a queued/pending start."""
    raw_initial = conv.labels.get("omnigent.initial_message")
    if not isinstance(raw_initial, str):
        return False
    with contextlib.suppress(ValueError):
        initial_state = json.loads(raw_initial)
        return isinstance(initial_state, dict) and initial_state.get("status") in {
            "queued",
            "pending",
        }
    return False


_NON_CONTINUATION_EVENT_FLAGS = (
    "runtime_notice",
    "_runtime_notice",
    "_approval_notice",
    "_pending_approval_notice",
    "confirm_delivery",
    "workflow_answer",
    "is_meta",
)


def _is_user_continuation_event(body: Any) -> bool:
    """Return whether *body* is an ordinary user message eligible for continuation."""
    if body is None or getattr(body, "type", None) != "message":
        return False
    data = getattr(body, "data", None)
    if not isinstance(data, dict) or data.get("role", "user") != "user":
        return False
    return not any(data.get(flag) for flag in _NON_CONTINUATION_EVENT_FLAGS)


@dataclass(frozen=True)
class ReleasingContinuationContext:
    """Verified same-session binding carried across ``releasing@`` continuation."""

    session_id: str
    runner_id: str


def releasing_continuation_allowed(
    conv: Conversation,
    *,
    body: Any = None,
    is_user_continuation: bool | None = None,
) -> bool:
    """Allow continuation only on a bound ``releasing@`` session whose first input cleared."""
    markers = _active_hold_markers(conv)
    if not markers or not all(marker.startswith("releasing@") for marker in markers):
        return False
    if conv.runner_id is None or _initial_start_is_held(conv):
        return False
    if is_user_continuation is not None:
        return bool(is_user_continuation)
    return _is_user_continuation_event(body)


def releasing_continuation_context_matches(
    conv: Conversation,
    context: ReleasingContinuationContext | None,
) -> bool:
    """Return whether *context* matches *conv*'s live session and eligible ``releasing@`` state."""
    return (
        isinstance(context, ReleasingContinuationContext)
        and bool(context.session_id)
        and bool(context.runner_id)
        and conv.id == context.session_id
        and conv.runner_id == context.runner_id
        and releasing_continuation_allowed(conv, is_user_continuation=True)
    )


def active_hold_label(conv: Conversation) -> str | None:
    """Return the active startup-hold label key (``LABEL`` or ``SLOT_LABEL``), if any."""
    parts = conv.labels.get(LABEL, "").split("@")
    if len(parts) >= 2 and parts[0] in {"queued", "releasing"}:
        return LABEL
    from omnigent.server.session_choice import SLOT_LABEL

    parts = conv.labels.get(SLOT_LABEL, "").split("@")
    if len(parts) >= 2 and parts[0] in {"queued", "releasing"}:
        return SLOT_LABEL
    return None


def held_host(conv: Conversation) -> str | None:
    """Read only the two server-owned hold states."""
    key = active_hold_label(conv)
    if key is None:
        return None
    return conv.labels[key].split("@")[1]


def start_allowed(conv: Conversation) -> bool:
    return held_host(conv) is None or _release_session.get() == conv.id


def promote_initial_message_sent(
    conversations: ConversationStore,
    session_id: str,
    *,
    submitted_input_id: str | None = None,
    was_initial_pending: bool | None = None,
) -> None:
    """Promote ``omnigent.initial_message`` to ``sent`` after confirmed submission."""
    current = conversations.get_conversation(session_id)
    if current is None:
        return
    tracked_id = current.labels.get(INITIAL_INPUT_ID_LABEL)
    raw = current.labels.get("omnigent.initial_message")
    if tracked_id is not None:
        if submitted_input_id is not None:
            if submitted_input_id != tracked_id:
                return
        else:
            if was_initial_pending is False:
                return
            if any(
                item.id == tracked_id and item.status in ("in_progress", "failed")
                for item in conversations.list_pending_inputs(session_id)
            ):
                return
        if raw is None:
            conversations.insert_label_if_absent(
                session_id,
                "omnigent.initial_message",
                json.dumps({"status": "sent"}),
            )
            return
        try:
            outcome = json.loads(raw)
        except ValueError:
            return
        if not isinstance(outcome, dict):
            return
        status = outcome.get("status")
        if status == "queued" and outcome.get("reason") not in {"host_load", "pool_full"}:
            return
        if status not in ("pending", "queued"):
            return
        conversations.compare_and_set_label(
            session_id,
            "omnigent.initial_message",
            raw,
            json.dumps({"status": "sent"}),
        )
        return
    if not raw:
        return
    with contextlib.suppress(ValueError):
        outcome = json.loads(raw)
        if (
            isinstance(outcome, dict)
            and outcome.get("status") == "queued"
            and outcome.get("reason") in {"host_load", "pool_full"}
            and not any(
                item.status == "failed" for item in conversations.list_pending_inputs(session_id)
            )
        ):
            conversations.compare_and_set_label(
                session_id,
                "omnigent.initial_message",
                raw,
                json.dumps({"status": "sent"}),
            )


def _initial_input_is_pending(
    conversations: ConversationStore, session_id: str, tracked_id: str
) -> bool:
    return any(
        item.id == tracked_id and item.status == "in_progress"
        for item in conversations.list_pending_inputs(session_id)
    )


def require_start_allowed(
    conv: Conversation,
    *,
    runner_client_available: bool = False,
    releasing_continuation: bool | ReleasingContinuationContext = False,
) -> None:
    """Reject starts held by load, except an admitted user continuation during release."""
    if start_allowed(conv):
        return
    if runner_client_available:
        if isinstance(releasing_continuation, ReleasingContinuationContext):
            if releasing_continuation_context_matches(conv, releasing_continuation):
                return
        elif releasing_continuation is True and releasing_continuation_allowed(
            conv, is_user_continuation=True
        ):
            return
    raise OmnigentError(
        "This session is queued until its host's load drops below the new-session line.",
        code=ErrorCode.CONFLICT,
    )


def presentation(conv: Conversation, *, retry_at: float | None = None) -> dict[str, Any] | None:
    key = active_hold_label(conv)
    if key is None:
        return None
    host = held_host(conv)
    if not host:
        return None
    from omnigent.server.session_choice import SLOT_LABEL
    from omnigent.server.session_choice_runtime import choice_record

    host_marker = conv.labels.get(LABEL, "")
    slot_marker = conv.labels.get(SLOT_LABEL, "")
    is_releasing = host_marker.startswith("releasing@") or slot_marker.startswith("releasing@")
    extra: dict[str, Any] = {}
    if is_releasing:
        release_attempt = "|".join(
            m for m in (host_marker, slot_marker) if m.startswith("releasing@")
        )
        if release_attempt:
            extra["release_attempt"] = release_attempt
        persisted_until: float | None = None
        if host_marker.startswith("releasing@"):
            with contextlib.suppress(ValueError):
                ts = float(host_marker.rsplit("@", 1)[-1])
                if math.isfinite(ts):
                    persisted_until = ts + 600.0
        elif slot_marker.startswith("releasing@"):
            with contextlib.suppress(ValueError):
                ts = float(slot_marker.rsplit("@", 1)[-1])
                if math.isfinite(ts):
                    persisted_until = ts + 120.0
        deadlines = [v for v in (persisted_until, retry_at) if v is not None and math.isfinite(v)]
        if deadlines:
            extra["retry_at"] = max(deadlines)
    if key == SLOT_LABEL or slot_marker.startswith(("queued@", "releasing@")):
        record = choice_record(conv) or {}
        return {
            "reason": "releasing" if is_releasing else "pool_full",
            "host_id": host,
            "pool": record.get("pool"),
            "state": "releasing" if is_releasing else "queued",
            "cancellable": not is_releasing,
            "since": conv.created_at,
            **extra,
        }
    return {
        "reason": "releasing" if is_releasing else "host_load",
        "host_id": host,
        "state": "releasing" if is_releasing else "queued",
        "cancellable": not is_releasing,
        "since": conv.created_at,
        **extra,
    }


async def decide_hold(
    request: Any,
    parent_id: str | None,
    host_id: str | None,
    store: ConversationStore,
    *,
    discussion_seat: bool = False,
) -> HostLoadHold | None:
    if parent_id is None or (
        not discussion_seat
        and request.headers.get("x-omnigent-create-origin", "").strip().lower() != "agent"
    ):
        return None
    hub = getattr(request.app.state, "system_status", None)
    if hub is None or not hub.queue_enabled(current_workspace_id()):
        return None
    if host_id is None:
        from omnigent.server.routes._sessions.helpers import _inherited_placement

        host_id = (await asyncio.to_thread(_inherited_placement, store, parent_id)).host_id
    if host_id and hub.host_load(current_workspace_id(), host_id)["level"] == "new_session_hold":
        return HostLoadHold(host_id, time.time())
    return None


def host_load_summary(hub: Any, host_id: str | None, *, read_only: bool = False) -> dict[str, Any]:
    """Build the API ``host_load`` summary dictionary for *host_id*."""
    if hub is None:
        load: dict[str, Any] = {
            "level": "unknown",
            "load_per_core": None,
            "lines": {"heavy": FACTORY_LINES.heavy, "new_session": FACTORY_LINES.new_session},
        }
    elif read_only and hasattr(hub, "peek_host_load"):
        load = hub.peek_host_load(current_workspace_id(), host_id or "")
    else:
        load = hub.host_load(current_workspace_id(), host_id or "")
    return {
        "host_id": host_id,
        **{key: load[key] for key in ("load_per_core", "level", "lines")},
    }


def create_presentation(request: Any, response: Any, host_id: str | None) -> None:
    if request.headers.get("x-omnigent-create-origin", "").strip().lower() != "agent":
        return
    hub = getattr(request.app.state, "system_status", None)
    load = host_load_summary(hub, host_id)
    response.host_load = load
    if response.labels.get(LABEL):
        response.startup = {
            "status": "queued",
            "reason": "host_load",
            "host_id": host_id,
            "load_per_core": load["load_per_core"],
            "line": load["lines"]["new_session"],
        }
    from omnigent.server.session_choice import SLOT_LABEL

    if response.labels.get(SLOT_LABEL, "").startswith("queued@"):
        response.startup = {
            "status": "queued",
            "reason": "pool_full",
            "pool": (response.session_choice or {}).get("pool"),
            "clears_at": (response.session_choice or {}).get("clears_at"),
        }


class HostLoadQueue:
    def __init__(
        self,
        conversations: ConversationStore,
        *,
        peer_message_store: PeerMessageStore | None = None,
        app: Any = None,
    ) -> None:
        self.conversations = conversations
        self.peer_message_store = peer_message_store
        self._app: Any = app
        self._tasks: dict[tuple[int, str], asyncio.Task[None]] = {}
        self._scanning_hosts: set[tuple[int, str]] = set()
        self._timers: dict[tuple[int, str], tuple[float, asyncio.Task[None]]] = {}
        self._active_releases: dict[tuple[int, str], asyncio.Task[None]] = {}
        self._active_release_deadlines: dict[tuple[int, str], float] = {}
        self._wake_tasks: dict[tuple[int, str], asyncio.Task[None]] = {}
        self._continuation_tasks: dict[tuple[int, str], asyncio.Task[None]] = {}
        self._owner_wake_tasks: set[asyncio.Task[None]] = set()
        self._launch_attempts: OrderedDict[str, int] = OrderedDict()

    def _bump_launch_attempt(self, session_id: str) -> int:
        attempt = self._launch_attempts.get(session_id, 0) + 1
        self._launch_attempts[session_id] = attempt
        self._launch_attempts.move_to_end(session_id)
        while len(self._launch_attempts) > _MAX_LAUNCH_ATTEMPTS:
            self._launch_attempts.popitem(last=False)
        return attempt

    async def start(self, app: Any) -> None:
        """Rebuild releasing backoff timers and revalidate held rows on startup."""
        self._app = app
        try:
            workspace_ids = await asyncio.to_thread(self.conversations.list_active_workspace_ids)
        except Exception:
            _logger.exception("HostLoadQueue startup workspace scan failed")
            return
        registry = getattr(app.state, "host_registry", None)
        now = time.time()
        for ws in workspace_ids:
            with workspace_scope(ws):
                rows = await asyncio.to_thread(self._rows)
            online_hosts: set[str] = set()
            for conv in rows:
                host = held_host(conv)
                if not host:
                    continue
                marker = conv.labels.get(LABEL) or conv.labels.get(
                    "omnigent.startup.session_choice", ""
                )
                if marker.startswith("releasing@"):
                    backoff = 120.0 if LABEL not in conv.labels else 600.0
                    released_at = now
                    with contextlib.suppress(ValueError):
                        released_at = float(marker.rsplit("@", 1)[-1])
                    target_at = max(released_at + backoff, now) + random.uniform(0.0, 5.0)
                    self.schedule_release(app, conv.id, host, release_at=target_at, workspace=ws)
                elif registry is not None and registry.get(host, workspace_id=ws) is not None:
                    online_hosts.add(host)
            for host in online_hosts:
                self.notify_host(app, ws, host, reason="startup")

    def notify_host(self, app: Any, workspace: int, host_id: str, *, reason: str) -> None:
        """Coalesce and schedule one wake pass for concurrency-held children on *host_id*."""
        key = (workspace, host_id)
        existing = self._wake_tasks.get(key)
        if existing is not None and not existing.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        _ = reason

        async def _debounced() -> None:
            try:
                await asyncio.sleep(_WAKE_COALESCE_S)
                hub = getattr(app.state, "system_status", None)
                if hub is not None:
                    await self.tick_host(hub, app, workspace, host_id)
            except asyncio.CancelledError:
                raise
            except Exception:
                _logger.exception("Coalesced host wake failed for %s", host_id)

        task = loop.create_task(_debounced(), name="host-load-wake")
        self._wake_tasks[key] = task

        def _cleanup(done: asyncio.Task[None]) -> None:
            if self._wake_tasks.get(key) is done:
                self._wake_tasks.pop(key, None)

        task.add_done_callback(_cleanup)

    def notify_owner_pool(
        self,
        app: Any,
        workspace: int,
        owner: str,
        *,
        host_id: str | None = None,
        pools: Iterable[str] | None = None,
        reason: str,
    ) -> None:
        """Schedule targeted host wakes for held rows belonging to one owner/pool scope."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        affected_pools = frozenset(p for p in (pools or ()) if isinstance(p, str) and p)
        match_all = reason == "settings_saved"

        async def _dispatch() -> None:
            from omnigent.server.session_choice_runtime import choice_record
            from omnigent.server.session_collab import collab_owner_for

            permissions = getattr(app.state, "permission_store", None)
            hosts: set[str] = set()
            with workspace_scope(workspace):
                rows = await asyncio.to_thread(self._rows)
                for conv in rows:
                    row_host = held_host(conv)
                    if not row_host:
                        continue
                    if host_id is not None and row_host != host_id:
                        continue
                    row_owner = await asyncio.to_thread(
                        collab_owner_for, conv, self.conversations, permissions
                    )
                    if row_owner != owner:
                        continue
                    if not match_all and affected_pools:
                        record = choice_record(conv) or {}
                        pool = record.get("pool")
                        if isinstance(pool, str) and pool not in affected_pools:
                            continue
                    hosts.add(row_host)
            for target_host in hosts:
                self.notify_host(app, workspace, target_host, reason=reason)

        task = loop.create_task(_dispatch(), name="host-load-owner-wake")
        self._owner_wake_tasks.add(task)
        task.add_done_callback(self._owner_wake_tasks.discard)

    def _schedule_continuation(self, app: Any, workspace: int, host: str) -> None:
        key = (workspace, host)
        existing = self._continuation_tasks.get(key)
        if existing is not None and not existing.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        delay = random.uniform(0.5, 2.0)

        async def _continue() -> None:
            try:
                await asyncio.sleep(delay)
                hub = getattr(app.state, "system_status", None)
                if hub is not None:
                    await self.tick_host(hub, app, workspace, host)
            except asyncio.CancelledError:
                raise
            except Exception:
                _logger.exception("Host-load continuation wake failed for %s", host)

        task = loop.create_task(_continue(), name="host-load-continue")
        self._continuation_tasks[key] = task

        def _cleanup(done: asyncio.Task[None]) -> None:
            if self._continuation_tasks.get(key) is done:
                self._continuation_tasks.pop(key, None)

        task.add_done_callback(_cleanup)

    @staticmethod
    def _held_clears_at(conv: Conversation) -> float | None:
        from omnigent.server.session_choice import SLOT_LABEL
        from omnigent.server.session_choice_runtime import choice_record

        if not conv.labels.get(SLOT_LABEL, "").startswith(("queued@", "releasing@")):
            return None
        record = choice_record(conv) or {}
        reason = str(record.get("reason") or "")
        if reason == "busy" or reason.startswith("busy."):
            return None
        clears_at = record.get("clears_at")
        if (
            isinstance(clears_at, (int, float))
            and not isinstance(clears_at, bool)
            and math.isfinite(clears_at)
        ):
            return float(clears_at)
        return None

    def _cancel_timer(self, workspace: int, session_id: str) -> None:
        entry = self._timers.pop((workspace, session_id), None)
        if entry is None:
            return
        task = entry[1]
        if task is not asyncio.current_task() and not task.done():
            task.cancel()

    def scheduled_release_at(
        self, session_id: str, *, workspace: int | None = None
    ) -> float | None:
        """Return the scheduled retry or bounded active-release handoff deadline."""
        ws = current_workspace_id() if workspace is None else workspace
        key = (ws, session_id)
        entry = self._timers.get(key)
        if entry is not None and not entry[1].done():
            return entry[0]
        active = self._active_releases.get(key)
        if active is not None and not active.done():
            return self._active_release_deadlines.get(key)
        return None

    def cancel_session(self, session_id: str, *, workspace: int | None = None) -> None:
        """Cancel any pending release timer for *session_id* (e.g. on archive or cancel)."""
        ws = current_workspace_id() if workspace is None else workspace
        self._cancel_timer(ws, session_id)

    def schedule_release(
        self,
        app: Any,
        session_id: str,
        host: str,
        *,
        release_at: float,
        workspace: int | None = None,
    ) -> None:
        """Schedule a wake-up to re-evaluate and release a held session at *release_at*."""
        if (
            not isinstance(release_at, (int, float))
            or isinstance(release_at, bool)
            or not math.isfinite(release_at)
        ):
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        ws = current_workspace_id() if workspace is None else workspace
        target_at = float(release_at)
        key = (ws, session_id)
        active = self._active_releases.get(key)
        if active is not None and not active.done() and active is not asyncio.current_task():
            return
        existing = self._timers.get(key)
        if existing is not None and not existing[1].done():
            if abs(existing[0] - target_at) < 1e-6:
                return
            if existing[1] is not asyncio.current_task():
                existing[1].cancel()
        task = loop.create_task(
            self._wait_and_release(app, ws, session_id, host, target_at),
            name="host-load-release-timer",
        )
        self._timers[key] = (target_at, task)

        def _clear_timer(_done: asyncio.Task[None]) -> None:
            current = self._timers.get(key)
            if current is not None and current[1] is task:
                self._timers.pop(key, None)

        task.add_done_callback(_clear_timer)

    def schedule_for_conversation(
        self,
        app: Any,
        conv: Conversation,
        *,
        workspace: int | None = None,
    ) -> None:
        """Arm a release timer when *conv* carries a time-bounded ``clears_at`` hold."""
        host = held_host(conv)
        if not host:
            return
        clears_at = self._held_clears_at(conv)
        if clears_at is None:
            return
        self.schedule_release(app, conv.id, host, release_at=clears_at, workspace=workspace)

    async def _wait_and_release(
        self,
        app: Any,
        workspace: int,
        session_id: str,
        host: str,
        release_at: float,
    ) -> None:
        task = asyncio.current_task()
        key = (workspace, session_id)
        try:
            while (remaining := release_at - time.time()) > 0:
                await asyncio.sleep(min(remaining, 3600.0))
            if task is not None:
                current = self._timers.get(key)
                if current is not None and current[1] is task:
                    self._timers.pop(key, None)
                active = self._active_releases.get(key)
                if active is not None and not active.done() and active is not task:
                    return
                self._active_releases[key] = task
                self._active_release_deadlines[key] = time.time() + _ACTIVE_RELEASE_GRACE_S
            with workspace_scope(workspace):
                registry = getattr(app.state, "host_registry", None)
                conn = registry.get(host, workspace_id=workspace) if registry is not None else None
                if conn is None:
                    return
                hub = getattr(app.state, "system_status", None)
                if (
                    hub is not None
                    and hub.queue_enabled(workspace)
                    and hub.host_load(workspace, host)["level"] == "new_session_hold"
                ):
                    return
                await self.release(app, session_id, host, _scheduled_at=release_at)
        except asyncio.CancelledError:
            raise
        except Exception:
            _logger.exception("Scheduled hold release failed for session %s", session_id)
        finally:
            if task is not None:
                current = self._timers.get(key)
                if current is not None and current[1] is task:
                    self._timers.pop(key, None)
                if self._active_releases.get(key) is task:
                    self._active_releases.pop(key, None)
                    self._active_release_deadlines.pop(key, None)

    def _rows(self) -> list[Conversation]:
        """Held sub-agents, archived included, found by their hold labels, not a full scan."""
        from omnigent.server.session_choice import SLOT_LABEL

        ids = sorted(
            {
                conversation_id
                for key in (LABEL, SLOT_LABEL)
                for conversation_id, marker in self.conversations.list_label_values(key).items()
                if marker.startswith(("queued@", "releasing@"))
            }
        )
        rows = [
            conv
            for start in range(0, len(ids), _ROW_BATCH)
            for conv in self.conversations.get_conversations(
                ids[start : start + _ROW_BATCH]
            ).values()
            if conv.parent_conversation_id is not None and held_host(conv)
        ]
        return sorted(rows, key=lambda conv: (conv.created_at, conv.id))

    async def tick_host(self, hub: Any, app: Any, workspace: int, host: str) -> None:
        key = (workspace, host)
        existing = self._tasks.get(key)
        if key in self._scanning_hosts or (existing is not None and not existing.done()):
            return
        self._scanning_hosts.add(key)
        try:
            with workspace_scope(workspace):
                rows = [
                    conv for conv in await asyncio.to_thread(self._rows) if held_host(conv) == host
                ]
            hub.set_queued_children(workspace, host, len(rows))
            conn = app.state.host_registry.get(host, workspace_id=workspace)
            if conn is None:
                return
            # Disabling new holds drains existing work even if the level remains high.
            if (
                hub.queue_enabled(workspace)
                and hub.host_load(workspace, host)["level"] == "new_session_hold"
            ):
                return
            task = asyncio.create_task(
                self._release_host(app, workspace, host, rows, conn), name="host-load-release"
            )
            self._tasks[key] = task

            def _clear_host_task(done: asyncio.Task[None]) -> None:
                if self._tasks.get(key) is done:
                    self._tasks.pop(key, None)

            task.add_done_callback(_clear_host_task)
        finally:
            self._scanning_hosts.discard(key)

    async def tick(self, hub: Any, app: Any) -> None:
        for workspace, host in hub.host_load_keys():
            await self.tick_host(hub, app, workspace, host)

    async def _release_host(
        self, app: Any, workspace: int, host: str, rows: list[Conversation], conn: Any
    ) -> None:
        with workspace_scope(workspace):
            released = 0
            for index, snapshot in enumerate(rows):
                if app.state.host_registry.get(host, workspace_id=workspace) is not conn:
                    return
                if released >= _BATCH_LIMIT:
                    if index < len(rows):
                        hub = getattr(app.state, "system_status", None)
                        if hub is None or not (
                            hub.queue_enabled(workspace)
                            and hub.host_load(workspace, host)["level"] == "new_session_hold"
                        ):
                            self._schedule_continuation(app, workspace, host)
                    break
                try:
                    released += await self.release(app, snapshot.id, host)
                except Exception:
                    _logger.exception(
                        "Unable to release host-load hold for session %s", snapshot.id
                    )

    async def _start(self, app: Any, conv: Conversation, host: str, was_queued: bool) -> None:
        from omnigent.server.routes._sessions.helpers import _inherited_placement
        from omnigent.server.routes.sessions import (
            _get_runner_client,
            _launch_runner_on_host,
            _wait_for_runner_client,
        )

        client = await _get_runner_client(conv.id, app.state.runner_router, conversation=conv)
        assert conv.parent_conversation_id is not None
        inherited = await asyncio.to_thread(
            _inherited_placement, self.conversations, conv.parent_conversation_id
        )
        if client is None and (
            conv.runner_id is None or (was_queued and inherited.host_id != host)
        ):
            conn = app.state.host_registry.get(host)
            attempt = await _launch_runner_on_host(
                conv, self.conversations, app.state.host_registry, conn
            )
            if attempt.error or attempt.error_code:
                raise OmnigentError(
                    attempt.error or attempt.error_code or "Host launch failed",
                    code=ErrorCode.RUNNER_UNAVAILABLE,
                )
            refreshed = await asyncio.to_thread(self.conversations.get_conversation, conv.id)
            if refreshed is None:
                raise OmnigentError("Queued session no longer exists", code=ErrorCode.NOT_FOUND)
            conv = refreshed
        if client is None:
            client = await _wait_for_runner_client(
                conv.id,
                app.state.runner_router,
                app.state.tunnel_registry,
                runner_id=conv.runner_id,
                timeout_s=10.0,
            )
        if client is None:
            raise TimeoutError("Host-load release is waiting for its runner connection")
        response = await app.state.runner_session_initializer.initialize(
            conv, client, timeout=10.0, suppress_recovery_turn=True
        )
        response.raise_for_status()

    async def cancel_hold(
        self, session_id: str, *, workspace: int | None = None, app: Any = None
    ) -> dict[str, Any]:
        """Atomically cancel a ``queued@`` startup hold without clobbering ``releasing@``."""
        from omnigent.server.session_choice import SLOT_LABEL

        ws = current_workspace_id() if workspace is None else workspace
        outcome: dict[str, Any] = {"cancelled": False, "state": "none"}

        def _mutate(labels: dict[str, str]) -> LabelGroupChange:
            nonlocal outcome
            host_marker = labels.get(LABEL, "")
            slot_marker = labels.get(SLOT_LABEL, "")
            if host_marker.startswith("releasing@") or slot_marker.startswith("releasing@"):
                outcome = {"cancelled": False, "state": "releasing"}
                return LabelGroupChange({}, set())
            deletes: set[str] = set()
            if host_marker.startswith("queued@"):
                deletes.add(LABEL)
            if slot_marker.startswith("queued@"):
                deletes.add(SLOT_LABEL)
            if not deletes:
                if CANCELLED_LABEL in labels:
                    state = "cancelled"
                else:
                    state = "admitted" if slot_marker.startswith("admitted@") else "none"
                outcome = {"cancelled": False, "state": state}
                return LabelGroupChange({}, set())
            upserts = {CANCELLED_LABEL: "cancelled"}
            raw_initial = labels.get("omnigent.initial_message")
            if raw_initial is None:
                upserts["omnigent.initial_message"] = json.dumps({"status": "cancelled"})
            else:
                with contextlib.suppress(ValueError):
                    parsed = json.loads(raw_initial)
                    if isinstance(parsed, dict) and parsed.get("status") in ("queued", "pending"):
                        upserts["omnigent.initial_message"] = json.dumps({"status": "cancelled"})
            outcome = {"cancelled": True, "state": "cancelled"}
            return LabelGroupChange(upserts, deletes, cancel_pending_inputs=True)

        deleted: list[ConversationItem] = []
        mutate_kwargs: dict[str, Any] = (
            {"cancelled_pending_out": deleted} if self.peer_message_store is not None else {}
        )
        with workspace_scope(ws):
            await asyncio.to_thread(
                self.conversations.mutate_label_group,
                session_id,
                "omnigent.",
                _mutate,
                **mutate_kwargs,
            )
            if outcome["cancelled"]:
                self._cancel_timer(ws, session_id)
                self._launch_attempts.pop(session_id, None)
                if deleted:
                    await settle_cancelled_peer_inputs(
                        self.peer_message_store,
                        self.conversations,
                        session_id,
                        deleted,
                        app=app if app is not None else self._app,
                    )
        return outcome

    async def _abort_hold(
        self,
        app: Any,
        workspace: int,
        session_id: str,
        *,
        expected_labels: dict[str, str],
        cancel_reason: str,
        parent_id: str | None,
        notice_line: str | None,
    ) -> bool:
        from omnigent.server.session_choice import SLOT_LABEL

        cancelled = False

        def _mutate(labels: dict[str, str]) -> LabelGroupChange:
            nonlocal cancelled
            # A transaction retry must discard the previous attempt's decision.
            cancelled = False
            for key, expected in expected_labels.items():
                if labels.get(key) != expected:
                    return LabelGroupChange({}, set())
            deletes = {k for k in (LABEL, SLOT_LABEL) if k in expected_labels}
            if not deletes:
                return LabelGroupChange({}, set())
            upserts = {CANCELLED_LABEL: cancel_reason}
            raw_initial = labels.get("omnigent.initial_message")
            if raw_initial is None:
                upserts["omnigent.initial_message"] = json.dumps(
                    {"status": "cancelled", "reason": cancel_reason}
                )
            else:
                with contextlib.suppress(ValueError):
                    parsed = json.loads(raw_initial)
                    if isinstance(parsed, dict) and parsed.get("status") in ("queued", "pending"):
                        upserts["omnigent.initial_message"] = json.dumps(
                            {"status": "cancelled", "reason": cancel_reason}
                        )
            cancelled = True
            return LabelGroupChange(upserts, deletes, cancel_pending_inputs=True)

        deleted: list[ConversationItem] = []
        mutate_kwargs: dict[str, Any] = (
            {"cancelled_pending_out": deleted} if self.peer_message_store is not None else {}
        )
        await asyncio.to_thread(
            self.conversations.mutate_label_group,
            session_id,
            "omnigent.",
            _mutate,
            **mutate_kwargs,
        )
        if not cancelled:
            return False
        self._cancel_timer(workspace, session_id)
        self._launch_attempts.pop(session_id, None)
        if deleted:
            await settle_cancelled_peer_inputs(
                self.peer_message_store,
                self.conversations,
                session_id,
                deleted,
                app=app,
            )
        if parent_id and notice_line:
            sweeper = getattr(app.state, "peer_sweeper", None)
            if sweeper is not None:
                try:
                    await sweeper.notify_line(parent_id, notice_line, app=app, flush=False)
                except Exception:
                    _logger.warning(
                        "Hold-abort parent notice failed for session %s",
                        parent_id,
                        exc_info=True,
                    )
        return True

    async def release(
        self,
        app: Any,
        session_id: str,
        host: str,
        *,
        _scheduled_at: float | None = None,
    ) -> bool:
        workspace = current_workspace_id()
        key = (workspace, session_id)
        task = asyncio.current_task()
        registered_here = False
        admission_lock = contextlib.AsyncExitStack()
        if task is not None:
            active = self._active_releases.get(key)
            if active is not None and not active.done() and active is not task:
                return False
            if active is not task:
                self._active_releases[key] = task
                self._active_release_deadlines[key] = time.time() + _ACTIVE_RELEASE_GRACE_S
                registered_here = True
        try:
            conv = await asyncio.to_thread(self.conversations.get_conversation, session_id)
            if conv is None or held_host(conv) != host:
                return False
            parent_id = conv.parent_conversation_id
            from omnigent.server.session_choice import SLOT_LABEL
            from omnigent.server.session_choice_runtime import (
                _UNSET_REBIND,
                ChoiceReleasePlan,
                capture_release_retry_deadline,
                choice_record,
                commit_release_reservation,
                plan_release_choice,
                release_choice_retry_at,
                route_release_deadline,
                state_for,
            )

            host_marker = conv.labels.get(LABEL)
            slot_marker = conv.labels.get(SLOT_LABEL)
            queue_label = LABEL if host_marker is not None else SLOT_LABEL
            marker = conv.labels[queue_label]
            inputs = app.state.host_load_inputs
            parent_dead = False
            if conv.parent_conversation_id is not None:
                parent = await asyncio.to_thread(
                    self.conversations.get_conversation, conv.parent_conversation_id
                )
                parent_dead = (
                    parent is None
                    or parent.archived
                    or parent.cancel_fenced_generation is not None
                    or is_session_closed(parent.labels, parent.title)
                )
            if parent_dead or _release_blocked(conv):
                expected = {
                    k: v
                    for k, v in ((LABEL, host_marker), (SLOT_LABEL, slot_marker))
                    if v is not None and v.startswith(("queued@", "releasing@"))
                }
                self._cancel_timer(workspace, session_id)
                self._launch_attempts.pop(session_id, None)
                await inputs.cancel(session_id, app=app)

                def _clear_closed(labels: dict[str, str]) -> LabelGroupChange:
                    deletes = {k for k, exp in expected.items() if labels.get(k) == exp}
                    return LabelGroupChange({}, deletes)

                await asyncio.to_thread(
                    self.conversations.mutate_label_group, session_id, "omnigent.", _clear_closed
                )
                return False
            was_queued = marker.startswith("queued@")
            now = time.time()
            backoff = 120 if queue_label == SLOT_LABEL else 600
            if not was_queued:
                with contextlib.suppress(ValueError):
                    released_at = float(marker.rsplit("@", 1)[-1])
                    if now - released_at < backoff:
                        next_at = released_at + backoff
                        if _scheduled_at is None or next_at > _scheduled_at:
                            self.schedule_release(
                                app, session_id, host, release_at=next_at, workspace=workspace
                            )
                        return False

            async def abort_release(plan: ChoiceReleasePlan) -> None:
                expected = {
                    k: v
                    for k, v in ((LABEL, host_marker), (SLOT_LABEL, slot_marker))
                    if v is not None and v.startswith(("queued@", "releasing@"))
                }
                reason = plan.fault_reason or plan.action
                availability = getattr(app.state, "dispatch_availability", None)
                if plan.action == "abort_outage":
                    notice = (
                        f"[System: queued start cancelled] Queued child session "
                        f"{session_id} was cancelled instead of waiting because its "
                        f"pool/route hit {reason}. No prompt was retained; you will "
                        "be notified when dispatch is available again."
                    )
                else:
                    notice = (
                        f"[System: queued start cancelled] Queued child session "
                        f"{session_id} was cancelled because it is no longer eligible "
                        f"({reason})."
                    )
                await admission_lock.aclose()
                cancelled = await self._abort_hold(
                    app,
                    workspace,
                    session_id,
                    expected_labels=expected,
                    cancel_reason=reason,
                    parent_id=parent_id,
                    notice_line=notice,
                )
                if (
                    cancelled
                    and plan.action == "abort_outage"
                    and availability is not None
                    and parent_id is not None
                    and plan.owner is not None
                ):
                    availability.record_dispatch_blocked(
                        app,
                        workspace,
                        plan.owner,
                        parent_id,
                        host,
                        work_type=plan.work_type,
                        pools=plan.affected_pools,
                        routes=plan.affected_routes,
                        clears_at=plan.clears_at,
                    )

            plan = None
            if slot_marker is not None and slot_marker.startswith(("queued@", "releasing@")):
                from omnigent.server.session_collab import collab_owner_for

                owner = await asyncio.to_thread(
                    collab_owner_for,
                    conv,
                    self.conversations,
                    getattr(app.state, "permission_store", None),
                )
                # Reserve the slot before another child can count the same capacity.
                await admission_lock.enter_async_context(
                    app.state.child_cap_locks.hold(f"owner:{owner}")
                )
                with capture_release_retry_deadline() as captured_retry:
                    plan = await plan_release_choice(app, conv, host, locked_owner=owner)
                if plan.action == "wait":
                    next_at = plan.retry_at
                    if next_at is None:
                        next_at = max(captured_retry, default=None)
                    if next_at is None:
                        next_at = await asyncio.to_thread(
                            release_choice_retry_at, app, conv, host, now=now
                        )
                    if (
                        next_at is not None
                        and next_at > now
                        and (_scheduled_at is None or next_at > _scheduled_at)
                    ):
                        self.schedule_release(
                            app, session_id, host, release_at=next_at, workspace=workspace
                        )
                    return False
                if plan.action in ("abort_outage", "abort_denied"):
                    await abort_release(plan)
                    return False
            self._cancel_timer(workspace, session_id)
            current = await asyncio.to_thread(self.conversations.get_conversation, session_id)
            if current is None:
                return False
            expected_host = (
                host_marker
                if host_marker is not None and host_marker.startswith(("queued@", "releasing@"))
                else None
            )
            expected_slot = slot_marker if plan is not None else None
            if expected_host is None and expected_slot is None:
                return False
            update_kwargs: dict[str, Any] = {}
            if plan is not None and (
                plan.update_model_override is not _UNSET_REBIND
                or plan.update_reasoning_effort is not _UNSET_REBIND
            ):
                from omnigent.server.session_choice_runtime import (
                    _has_non_pending_items,
                    _pending_input_conflicts_rebind,
                )

                if (
                    current.runner_id is not None
                    or await asyncio.to_thread(
                        _has_non_pending_items, self.conversations, session_id
                    )
                    or await asyncio.to_thread(
                        _pending_input_conflicts_rebind, self.conversations, session_id
                    )
                ):
                    return False
                if plan.update_model_override is not _UNSET_REBIND:
                    if plan.update_model_override is None:
                        update_kwargs["_unset_model_override"] = True
                    else:
                        update_kwargs["model_override"] = plan.update_model_override
                if plan.update_reasoning_effort is not _UNSET_REBIND:
                    if plan.update_reasoning_effort is None:
                        update_kwargs["_unset_reasoning_effort"] = True
                    else:
                        update_kwargs["reasoning_effort"] = plan.update_reasoning_effort
            next_host_value = f"releasing@{host}@{now}" if expected_host is not None else None
            next_slot_value = (
                plan.next_slot_value
                if plan is not None and plan.next_slot_value is not None
                else (f"releasing@{host}@{now}" if expected_slot is not None else None)
            )
            releasing = next_slot_value or next_host_value or f"releasing@{host}@{now}"
            upserts: dict[str, str] = {}
            if next_host_value is not None:
                upserts[LABEL] = next_host_value
            if next_slot_value is not None:
                upserts[SLOT_LABEL] = next_slot_value
            if plan is not None:
                upserts.update(plan.payload_labels)
            reservation = await commit_release_reservation(
                self.conversations,
                session_id,
                expected={LABEL: host_marker, SLOT_LABEL: slot_marker},
                upserts=upserts,
                plan=plan,
            )
            if reservation == "blocked" and plan is not None and plan.owner is not None:
                await abort_release(
                    replace(
                        plan,
                        action="abort_outage",
                        fault_reason="route_hold",
                        clears_at=route_release_deadline(
                            state_for(app), plan.owner, plan.affected_routes, time.time()
                        ),
                    )
                )
            if reservation != "admitted":
                return False
            await admission_lock.aclose()
            token = _release_session.set(session_id)
            async with inputs.session_barrier(session_id):
                try:
                    if update_kwargs:
                        await asyncio.to_thread(
                            self.conversations.update_conversation, session_id, **update_kwargs
                        )
                    refreshed = await asyncio.to_thread(
                        self.conversations.get_conversation, session_id
                    )
                    if refreshed is not None:
                        conv = refreshed
                    tracked_input_id = current.labels.get(INITIAL_INPUT_ID_LABEL)
                    tracked_was_pending = (
                        await asyncio.to_thread(
                            _initial_input_is_pending,
                            self.conversations,
                            session_id,
                            tracked_input_id,
                        )
                        if tracked_input_id is not None
                        else None
                    )
                    already_started = False
                    runner_router = getattr(app.state, "runner_router", None)
                    if not was_queued and conv.runner_id is not None and runner_router is not None:
                        from omnigent.server.routes.sessions import _get_runner_client

                        existing_client = await _get_runner_client(
                            conv.id, runner_router, conversation=conv
                        )
                        pending_now = await asyncio.to_thread(
                            self.conversations.list_pending_inputs, session_id
                        )
                        if existing_client is not None and not pending_now:
                            already_started = True
                    if not already_started:
                        await self._start(app, conv, host, was_queued)
                    live = await asyncio.to_thread(self.conversations.get_conversation, session_id)
                    if live is None or _release_blocked(live):
                        return False
                    delivered = await inputs.deliver_session(app, session_id)
                    pool = (
                        plan.pool
                        if plan is not None and plan.pool
                        else (choice_record(conv) or {}).get("pool")
                    )

                    async def _finalize_and_admit() -> bool:
                        from omnigent.server.session_choice_runtime import admit_held_choice
                        from omnigent.server.session_collab import collab_owner_for

                        owner = None
                        if choice_record(live) is not None:
                            owner = await asyncio.to_thread(
                                collab_owner_for,
                                live,
                                self.conversations,
                                getattr(app.state, "permission_store", None),
                            )
                        admitted_at: float | None = None

                        def _finalize_labels(labels: dict[str, str]) -> LabelGroupChange:
                            nonlocal admitted_at
                            # A transaction retry must forget an earlier, rolled-back match.
                            admitted_at = None
                            if (
                                (
                                    next_host_value is not None
                                    and labels.get(LABEL) != next_host_value
                                )
                                or (
                                    next_slot_value is not None
                                    and labels.get(SLOT_LABEL) != next_slot_value
                                )
                                or ARCHIVED_AT_LABEL_KEY in labels
                                or CANCELLED_LABEL in labels
                                or is_session_closed(labels, live.title)
                            ):
                                return LabelGroupChange({}, set())
                            admitted_at = time.time()
                            return LabelGroupChange(
                                {SLOT_LABEL: f"admitted@{host}@{pool}@{admitted_at}"}
                                if next_slot_value
                                else {},
                                {LABEL} if next_host_value else set(),
                                require_unfenced=True,
                            )

                        lock = (
                            app.state.child_cap_locks.hold(f"owner:{owner}")
                            if owner is not None
                            else contextlib.nullcontext()
                        )
                        async with lock:
                            prior = (
                                state_for(app).cooldowns_for(owner, time.time())
                                if owner is not None
                                else None
                            )
                            saved = await asyncio.to_thread(
                                self.conversations.mutate_label_group,
                                session_id,
                                "omnigent.",
                                _finalize_labels,
                            )
                            if (
                                admitted_at is None
                                or (next_host_value and LABEL in saved)
                                or (
                                    next_slot_value
                                    and saved.get(SLOT_LABEL)
                                    != f"admitted@{host}@{pool}@{admitted_at}"
                                )
                            ):
                                return False
                            admitted = await asyncio.to_thread(
                                self.conversations.get_conversation, session_id
                            )
                            if admitted is None or _release_blocked(admitted):
                                return False
                            if owner is not None:
                                try:
                                    await admit_held_choice(
                                        app, admitted, host, owner, admitted_at, plan, prior
                                    )
                                except Exception:
                                    _logger.exception(
                                        "Could not apply choice to released session %s", session_id
                                    )
                        # An input can land under the releasing marker after the first
                        # drain. Once the marker is gone, a retry cannot drain it.
                        self._launch_attempts.pop(session_id, None)
                        total = delivered
                        if (
                            not task
                            or not task.cancelling()
                            or await asyncio.to_thread(
                                self.conversations.list_pending_inputs, session_id
                            )
                        ):
                            total += await inputs.deliver_session(app, session_id)
                        if total > 0:
                            await asyncio.to_thread(
                                promote_initial_message_sent,
                                self.conversations,
                                session_id,
                                was_initial_pending=tracked_was_pending,
                            )
                        if next_host_value is not None and next_slot_value is None:
                            disc_coord = getattr(app.state, "discussion_coordinator", None)
                            if disc_coord is not None:
                                disc_coord.notify()
                        return True

                    if not await await_joined(_finalize_and_admit()):
                        return False
                except (
                    TimeoutError,
                    httpx.TimeoutException,
                    httpx.TransportError,
                    ConnectionError,
                ):
                    _logger.warning(
                        "Host-load release outcome uncertain for session %s",
                        session_id,
                        exc_info=True,
                    )
                    attempt = self._bump_launch_attempt(session_id)
                    jitter = backoff_with_jitter(attempt, base_s=5.0, cap_s=60.0)
                    released_at = now
                    with contextlib.suppress(ValueError):
                        released_at = float(releasing.rsplit("@", 1)[-1])
                    self.schedule_release(
                        app,
                        session_id,
                        host,
                        release_at=max(released_at, now) + backoff + jitter,
                        workspace=workspace,
                    )
                except Exception:
                    pool = (
                        plan.pool
                        if plan is not None and plan.pool
                        else (choice_record(conv) or {}).get("pool")
                    )

                    def _revert_both(labels: dict[str, str]) -> LabelGroupChange:
                        upserts: dict[str, str] = {}
                        if next_host_value is not None and labels.get(LABEL) == next_host_value:
                            upserts[LABEL] = f"queued@{host}"
                        if (
                            next_slot_value is not None
                            and labels.get(SLOT_LABEL) == next_slot_value
                        ):
                            upserts[SLOT_LABEL] = f"queued@{host}@{pool}"
                        return LabelGroupChange(upserts, set())

                    await asyncio.to_thread(
                        self.conversations.mutate_label_group,
                        session_id,
                        "omnigent.",
                        _revert_both,
                    )
                    _logger.warning(
                        "Host-load release failed for session %s; will retry",
                        session_id,
                        exc_info=True,
                    )
                finally:
                    _release_session.reset(token)
            return True
        finally:
            await admission_lock.aclose()
            if registered_here and task is not None and self._active_releases.get(key) is task:
                self._active_releases.pop(key, None)
                self._active_release_deadlines.pop(key, None)

    async def shutdown(self) -> None:
        tasks = list(
            {
                *self._tasks.values(),
                *(entry[1] for entry in self._timers.values()),
                *self._active_releases.values(),
                *self._wake_tasks.values(),
                *self._continuation_tasks.values(),
                *self._owner_wake_tasks,
            }
        )
        self._tasks.clear()
        self._timers.clear()
        self._active_releases.clear()
        self._active_release_deadlines.clear()
        self._wake_tasks.clear()
        self._continuation_tasks.clear()
        self._owner_wake_tasks.clear()
        self._launch_attempts.clear()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
