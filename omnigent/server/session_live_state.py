"""Best-effort persistence of per-session live state to the conversations table.

The sidebar's live fields — ``runner_online``, turn ``status``, the
pending-approval count, the background-shell flag, and the parked reason —
were historically served from in-memory caches
that exist only on the server replica holding a session's runner tunnel
(the tunnel registry, the SSE-relay status cache, and the
pending-elicitations index). Under host_id replica sharding a session
list / ``WS /v1/sessions/updates`` request can land on any replica, so
those fields must also live somewhere every replica can read: the
``conversations`` row (regional DB).

This module is the single write chokepoint. The in-memory caches remain
the synchronous source on the tunnel-holding replica; every cache write
also enqueues a row write here. Writes are:

- **best-effort** — a failed write logs and is dropped; live state is
  display state, and the next transition rewrites it. A dropped write
  also evicts its dedupe entry, so the next *identical* publish is not
  swallowed and gets a fresh attempt (see :func:`_submit`).
- **ordered** — a single-worker executor serializes writes, so a
  ``running`` → ``idle`` pair can never apply out of order.
- **off the event loop** — the store is synchronous SQLAlchemy; callers
  (the SSE relay, the tunnel handlers, the pub-sub hot path) only pay a
  dict check and a queue put. The write runs in a copy of the caller's
  ``contextvars`` (see :func:`_submit`) so the per-request
  ``workspace_scope`` — which every store query filters on — reaches the
  worker thread; a bare executor would run at the default workspace and
  every ``WHERE workspace_id == …`` would match no rows on a multi-tenant
  replica.
- **deduplicated** — re-publishing an unchanged status / count is a
  no-op, so chatty relays don't turn into row churn.

No-op until :func:`configure` wires a store (the server app does this at
startup); the runner process and unit tests that never configure it are
unaffected.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import logging
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from omnigent.db.db_models import LABEL_VALUE_MAX_LEN
from omnigent.db.enum_codecs import SESSION_LIVE_STATUS
from omnigent.db.workspace_cache import WorkspaceScopedCache
from omnigent.entities.conversation import MessageData
from omnigent.runtime import pending_elicitations
from omnigent.server.auth import RESERVED_USER_LOCAL
from omnigent.server.scheduled.schedule import next_scheduled_time
from omnigent.server.session_reply_state import (
    REPLY_STATE_FINAL_SOURCE_LABEL,
    REPLY_STATE_GENERATION_LABEL,
    REPLY_STATE_KEYS,
    REPLY_STATE_LABEL,
    REPLY_STATE_PENDING_LABEL,
    REPLY_STATE_RESPONSE_LABEL,
    REPLY_STATE_TURN_LABEL,
    classify_reply_state,
    reply_generation,
)
from omnigent.session_liveness import RunnerLivenessEdge
from omnigent.stores.conversation_store import (
    QUOTA_STOPPED_AT_LABEL_KEY,
    SCHEDULED_TASK_ACTIVITY_LABEL_KEY,
    SCHEDULED_TASK_RUN_LABEL_KEY,
    SIDE_CHAT_LABEL_KEY,
    LabelGroupChange,
)
from omnigent.stores.session_liveness_store import (
    clear_user_terminals_label,
    sync_user_terminals_label,
)
from omnigent.util.uuid import uuid_to_bytes

if TYPE_CHECKING:
    from omnigent.entities import Conversation, ConversationItem
    from omnigent.server.host_session_recovery import HostSessionRecoverer
    from omnigent.server.user_preferences_store import SqlAlchemyUserPreferencesStore
    from omnigent.stores import ConversationStore
    from omnigent.stores.host_store import HostStore
    from omnigent.stores.scheduled_task_store import ScheduledTaskStore
    from omnigent.stores.session_liveness_store import SessionLivenessStore

_logger = logging.getLogger(__name__)

# Statuses the live-status codec can encode. Derived from the codec's own
# map so the two never drift. ``SessionStatusEvent.status`` additionally
# permits ``"launching"`` (runner-local sub-agent bookkeeping that never
# rides as an external ``session.status`` today), which the codec can't
# encode — see ``persist_live_status``.
_KNOWN_LIVE_STATUSES: frozenset[str] = frozenset(SESSION_LIVE_STATUS)

_store: ConversationStore | None = None
_host_session_recoverer: HostSessionRecoverer | None = None
# Scheduled-task store for the event-driven run-completion hook. Wired
# alongside ``_store`` by :func:`configure`; ``None`` disables the hook (the
# runner process and unit tests that never configure it are unaffected).
_scheduled_task_store: ScheduledTaskStore | None = None
_preferences_store: SqlAlchemyUserPreferencesStore | None = None
# Single worker => writes apply in submission order (see module docstring).
_executor: ThreadPoolExecutor | None = None
# Reply classification may read preferences and transcript rows. Keep that work
# off the worker that updates status, parked reasons and scheduled-run completion.
_reply_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="session-reply-state")
_bookkeeping_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="session-bookkeeping")
# Last status seen per session, for dedupe — the value whose write was
# enqueued, or (for an unencodable status) the value whose warning was
# already logged, so repeats of either are suppressed. Unbounded like the
# in-memory caches these writes mirror; entries live for the process.
_last_status: WorkspaceScopedCache[str, str] = WorkspaceScopedCache()
# Last count persisted per session, for dedupe.
_last_pending: WorkspaceScopedCache[str, tuple[int, int, bool, bool]] = WorkspaceScopedCache()
# Children read before lowering a stored pending count; a full page leaves it as is.
_PENDING_COUNT_REPAIR_CHILD_LIMIT = 128
# Sessions one repair may examine, counting the same-runner children it corrects.
_PENDING_COUNT_REPAIR_SESSION_BUDGET = 32
# Last parked reason persisted per session (``""`` = not parked), for dedupe.
_last_blocked_on: WorkspaceScopedCache[str, str] = WorkspaceScopedCache()
# Handoffs to another replica per session. A write queued before a handoff sees
# the count change and is skipped, so it cannot overwrite the new owner's value.
_handoffs: WorkspaceScopedCache[str, int] = WorkspaceScopedCache()
# Only active children are indexed; run pages never enumerate a parent's history.
_active_child_parents: WorkspaceScopedCache[str, str] = WorkspaceScopedCache()
_active_child_counts: WorkspaceScopedCache[str, int] = WorkspaceScopedCache()
_child_activity_lock = threading.Lock()
# This process's own last touch_runner_liveness() stamp per runner id.
# Never erased by clear_runner_liveness — only configure() resets it.
# custom-lint: disable-next=workspace-scoped-cache -- keyed by globally-unique runner_id
_last_liveness_stamp: dict[str, int] = {}

# Conversation-label key carrying the epoch-seconds start of a session's
# current running period. Defined here so this module and the routes package
# share one string without this module importing the routes package.
RUNNING_SINCE_LABEL_KEY: str = "omnigent.running_since"
# Last completed real turn. Unlike conversation.updated_at, metadata edits and
# keep-warm pings cannot move this clock.
LAST_REAL_TURN_SETTLED_LABEL_KEY: str = "omnigent.last_real_turn_settled"
LAST_FAILURE_AT_LABEL_KEY: str = "omnigent.last_task_error_at"


@dataclass(frozen=True, slots=True)
class PendingWork:
    async_calls: int
    sub_agents: int
    queued_inputs: int
    next_timer_at: float | None
    user_terminals: int = 0

    @property
    def busy(self) -> bool:
        return bool(self.async_calls or self.sub_agents or self.queued_inputs)


_liveness_store: SessionLivenessStore | None = None
_shell_counts: WorkspaceScopedCache[str, int] = WorkspaceScopedCache()
_last_user_terminals: WorkspaceScopedCache[str, tuple[str, float, int]] = WorkspaceScopedCache()
_failed_user_terminal_sync: WorkspaceScopedCache[str, tuple[str, float, int]] = (
    WorkspaceScopedCache()
)
_pending_work_lock = threading.Lock()
_pending_work: WorkspaceScopedCache[str, dict[str, tuple[int, int, PendingWork, float]]] = (
    WorkspaceScopedCache()
)


def _refresh_liveness(session_id: str, propagate: bool = True) -> None:
    store = _liveness_store
    if store is not None:
        store.refresh(session_id, propagate=propagate)


def _refresh_liveness_prompt(session_id: str) -> None:
    store = _liveness_store
    if store is not None:
        inbox, parent_wait = pending_elicitations.own_liveness_for(session_id)
        store.refresh(
            session_id, prompt="inbox" if inbox else "parent_wait" if parent_wait else "none"
        )


def liveness_enabled() -> bool:
    return _liveness_store is not None


def online_liveness_hosts(host_store: HostStore | None = None) -> set[str]:
    if host_store is not None:
        return host_store.workspace_online_host_ids()
    from omnigent.server.routes._sessions.common import get_server_host_registry

    registry = get_server_host_registry()
    return set(registry.online_host_ids()) if registry is not None else set()


def note_liveness_edge(session_id: str, *, propagate: bool = True) -> None:
    if _liveness_store is not None:
        submit("session_liveness", _refresh_liveness, session_id, propagate)


def note_reminder_liveness(target: str) -> None:
    if _liveness_store is None or not target.startswith("session:"):
        return
    try:
        session_id = uuid_to_bytes(target.removeprefix("session:")).hex()
    except ValueError:
        return
    note_liveness_edge(session_id)


def note_shell_count(session_id: str, count: int) -> None:
    store = _liveness_store
    if store is None or _shell_counts.get(session_id) == count:
        return
    _shell_counts[session_id] = count

    def write() -> None:
        store.refresh(session_id, shells=count)

    def evict() -> None:
        if _shell_counts.get(session_id) == count:
            _shell_counts.pop(session_id, None)

    _submit_while_owned(session_id, "session_liveness_shells", write, on_failure=evict)


def pending_work_for(session_id: str, runner_id: str | None) -> PendingWork | None:
    if runner_id is None:
        return None
    with _pending_work_lock:
        report = _pending_work.get(runner_id, {}).get(session_id)
    return report[2] if report is not None and report[1] == handoff_count(session_id) else None


def report_pending_work(
    session_id: str,
    runner_id: str,
    *,
    reported_at: int,
    handoffs: int,
    work: PendingWork,
    connection_at: float = 0.0,
) -> Future[Any]:
    store = _store

    def record() -> None:
        if store is None or store.get_runner_ids([session_id]).get(session_id) != runner_id:
            raise ValueError("the session runner changed")
        liveness_store = _liveness_store
        if liveness_store is None:
            return
        with _pending_work_lock:
            existing = _pending_work.get(runner_id, {}).get(session_id)
            if existing is not None:
                existing_rep, _, _, existing_conn = existing
                if existing_conn > connection_at or (
                    existing_conn == connection_at and existing_rep >= reported_at
                ):
                    return
            retrying_label_sync = _failed_user_terminal_sync.get(session_id) == (
                runner_id,
                connection_at,
                reported_at,
            )
        refreshed = (
            liveness_store.pending_report_matches(
                session_id, runner_id, connection_at, reported_at
            )
            if retrying_label_sync
            else False
        )
        if not refreshed:
            refreshed = liveness_store.refresh(
                session_id,
                runner_edge=RunnerLivenessEdge(
                    runner_id,
                    reported_at,
                    work.busy,
                    work.next_timer_at,
                    connection_at=connection_at,
                    has_user_terminals=work.user_terminals > 0,
                ),
            )
        if refreshed:
            term_state = (runner_id, connection_at, work.user_terminals)
            if _last_user_terminals.get(session_id) != term_state:
                try:
                    sync_user_terminals_label(
                        store,
                        session_id,
                        runner_id=runner_id,
                        connection_at=connection_at,
                        reported_at=reported_at,
                        user_terminals=work.user_terminals,
                    )
                except Exception:
                    with _pending_work_lock:
                        _failed_user_terminal_sync[session_id] = (
                            runner_id,
                            connection_at,
                            reported_at,
                        )
                    raise
                _last_user_terminals[session_id] = term_state
            with _pending_work_lock:
                _failed_user_terminal_sync.pop(session_id, None)
                _pending_work.setdefault(runner_id, {})[session_id] = (
                    reported_at,
                    handoffs,
                    work,
                    connection_at,
                )

    return _submit_while_owned(session_id, "pending_work", record, handoffs=handoffs)


def forget_user_terminals(session_id: str) -> None:
    """Clear in-process user-terminal tracking after an explicit server-side reset."""
    _last_user_terminals.pop(session_id, None)
    with _pending_work_lock:
        _failed_user_terminal_sync.pop(session_id, None)


def clear_pending_work(
    runner_id: str, *, connection_at: float = 0.0, reconnect: bool = False
) -> Future[Any] | None:
    store = _liveness_store
    if store is None:
        return None

    def clear() -> None:
        with _pending_work_lock:
            by_session = _pending_work.get(runner_id) or {}
            cleared_sessions: dict[str, tuple[int, int, PendingWork, float]] = {}
            kept_sessions: dict[str, tuple[int, int, PendingWork, float]] = {}
            for sid, entry in by_session.items():
                entry_conn_at = entry[3]
                matches_fence = (
                    entry_conn_at < connection_at if reconnect else entry_conn_at <= connection_at
                )
                if matches_fence:
                    cleared_sessions[sid] = entry
                else:
                    kept_sessions[sid] = entry
            if kept_sessions:
                _pending_work[runner_id] = kept_sessions
            else:
                _pending_work.pop(runner_id, None)
        db_cleared_ids = set(
            store.clear_runner_reports(runner_id, connection_at, reconnect=reconnect)
        )
        for sid in db_cleared_ids:
            prev_entry = _last_user_terminals.get(sid)
            if prev_entry is not None and prev_entry[0] == runner_id:
                prev_match = (
                    prev_entry[1] < connection_at if reconnect else prev_entry[1] <= connection_at
                )
                if prev_match:
                    _last_user_terminals.pop(sid, None)
            with _pending_work_lock:
                failed = _failed_user_terminal_sync.get(sid)
                if failed is not None and failed[0] == runner_id:
                    failed_match = (
                        failed[1] < connection_at if reconnect else failed[1] <= connection_at
                    )
                    if failed_match:
                        _failed_user_terminal_sync.pop(sid, None)
        candidate_ids: set[str] = set()
        for sid, (_, _, pending, _) in cleared_sessions.items():
            if sid in db_cleared_ids:
                continue
            prev_entry = _last_user_terminals.get(sid)
            if pending.user_terminals > 0 or (
                prev_entry is not None and prev_entry[0] == runner_id and prev_entry[2] > 0
            ):
                candidate_ids.add(sid)
        if candidate_ids and _store is not None:
            runner_map = _store.get_runner_ids(sorted(candidate_ids))
            for sid in sorted(candidate_ids):
                if runner_map.get(sid) != runner_id:
                    continue
                try:
                    clear_user_terminals_label(
                        _store,
                        sid,
                        runner_id=runner_id,
                        connection_at=connection_at,
                        reconnect=reconnect,
                    )
                except Exception:
                    _logger.warning(
                        "Failed to clear open user terminals label for runner %s session %s",
                        runner_id,
                        sid,
                        exc_info=True,
                    )
                    _last_user_terminals.pop(sid, None)
                else:
                    prev_entry = _last_user_terminals.get(sid)
                    if prev_entry is not None and prev_entry[0] == runner_id:
                        _last_user_terminals.pop(sid, None)
                    with _pending_work_lock:
                        _failed_user_terminal_sync.pop(sid, None)

    return submit("pending_work_clear", clear)


def configure(
    store: ConversationStore | None,
    scheduled_task_store: ScheduledTaskStore | None = None,
    *,
    host_session_recoverer: HostSessionRecoverer | None = None,
    user_preferences_store: SqlAlchemyUserPreferencesStore | None = None,
    liveness_store: SessionLivenessStore | None = None,
) -> None:
    """
    Wire (or clear) the stores live-state writes go to.

    :param store: The server's conversation store, or ``None`` to
        disable persistence (tests / non-server processes).
    :param scheduled_task_store: The server's scheduled-task store, enabling
        the event-driven run-completion hook
        (:func:`persist_scheduled_run_completion`); ``None`` disables it.
    :param host_session_recoverer: Configured recovery integration; ``None`` keeps
        recovery lifecycle writes disabled.
    :param user_preferences_store: Owner preferences for reply-state classification.
    """
    global \
        _store, \
        _scheduled_task_store, \
        _host_session_recoverer, \
        _preferences_store, \
        _liveness_store
    _store = store
    _host_session_recoverer = host_session_recoverer
    _scheduled_task_store = scheduled_task_store
    _preferences_store = user_preferences_store
    _liveness_store = liveness_store
    _shell_counts.clear()
    _last_user_terminals.clear()
    with _pending_work_lock:
        _failed_user_terminal_sync.clear()
        _pending_work.clear()
    _last_status.clear()
    _last_pending.clear()
    _last_blocked_on.clear()
    _handoffs.clear()
    _last_liveness_stamp.clear()
    with _child_activity_lock:
        _active_child_parents.clear()
        _active_child_counts.clear()


def record_recovery_turn(
    store: ConversationStore,
    session_id: str,
    runner_id: str | None,
    response_id: str | None,
    *,
    finished: bool,
) -> None:
    """Persist lifecycle fences only for an explicitly configured recovery integration."""
    if _host_session_recoverer is not None and _host_session_recoverer.store is store:
        from omnigent.server.routes.sessions import _is_native_terminal_session

        conv = store.get_conversation(session_id)
        # Native response frames acknowledge delivery; external status owns the turn.
        if conv is not None and _is_native_terminal_session(conv):
            return
        _host_session_recoverer.record_turn(session_id, runner_id, response_id, finished=finished)


def _remove_active_child(session_id: str) -> None:
    """Caller holds the activity lock."""
    parent_id = _active_child_parents.pop(session_id, None)
    if parent_id is not None:
        remaining = _active_child_counts[parent_id] - 1
        if remaining:
            _active_child_counts[parent_id] = remaining
        else:
            _active_child_counts.pop(parent_id, None)


def record_child_status(
    session_id: str, parent_id: str | None, status: str | None, *, handoffs: int
) -> None:
    """Maintain this replica's live-child rollup from ordered status events."""
    with _child_activity_lock:
        if handoff_count(session_id) != handoffs:
            return
        _remove_active_child(session_id)
        if parent_id is not None and status in ("running", "waiting"):
            _active_child_parents[session_id] = parent_id
            _active_child_counts[parent_id] = _active_child_counts.get(parent_id, 0) + 1


def has_active_child(parent_id: str) -> bool:
    """Whether this replica observes a running or waiting direct child."""
    with _child_activity_lock:
        return _active_child_counts.get(parent_id, 0) > 0


def conversation_store() -> ConversationStore | None:
    """
    Return the conversation store wired by :func:`configure`.

    :returns: The server's conversation store, or ``None`` when live-state
        persistence is disabled (tests / non-server processes).
    """
    return _store


def submit(description: str, fn, *args, on_failure=None) -> Future[Any]:  # type: ignore[no-untyped-def]
    """
    Run one store-backed task on the ordered background worker.

    The task runs inside a snapshot of the *caller's* ``contextvars``
    (``copy_context().run``). The store filters every query on
    ``current_workspace_id()``, a ``ContextVar`` the multi-tenant request
    middleware binds per request via ``workspace_scope``; a bare
    ``ThreadPoolExecutor.submit`` would run the write at the default
    workspace (0), so on a multi-tenant replica every
    ``UPDATE ... WHERE workspace_id == …`` would match no rows and the
    whole cross-replica mirror would silently no-op. Copying the context
    is the same thing ``asyncio.to_thread`` (used on the read path) does.

    :param description: Log label on failure, e.g. ``"live_status"``.
    :param fn: The store method to call.
    :param args: Arguments for *fn*.
    :param on_failure: Optional zero-arg callback run (on the worker
        thread) when the write raises. Used to evict a dedupe entry so a
        dropped write's value can be re-attempted by the next identical
        publish instead of being swallowed.
    :returns: Future containing the result, or ``None`` after a logged write failure.
    """
    global _executor
    if _executor is None:
        _executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="session-live-state")

    ctx = contextvars.copy_context()

    def _run() -> Any:
        try:
            return fn(*args)
        except Exception:  # best-effort display state
            with contextlib.suppress(Exception):
                _logger.warning(
                    "session live-state write failed (%s): session=%s status=%s",
                    description,
                    *(args if description == "live_status" else (None, None)),
                    exc_info=True,
                )
            if on_failure is not None:
                on_failure()

    return _executor.submit(ctx.run, _run)


def persist_live_status(
    session_id: str, status: str, *, check_real_turn_settle: bool = False
) -> None:
    """
    Persist a relay-observed turn status transition.

    Called wherever ``_session_status_cache`` is written. Deduplicated:
    only an actual transition reaches the database.

    :param session_id: Session/conversation identifier.
    :param status: One of ``idle`` / ``running`` / ``waiting`` / ``failed``.
    :param check_real_turn_settle: An observed turn-end edge may record a
        settle stamp when the durable status was running or waiting.
    """
    if _store is None:
        return
    if status not in ("running", "waiting"):
        record_child_status(session_id, None, status, handoffs=handoff_count(session_id))
    if status not in _KNOWN_LIVE_STATUSES:
        # ``SessionStatusEvent.status`` permits values the live-status codec
        # can't encode (``"launching"``), and the relay forwards raw event
        # statuses. Drop unknown values here rather than at the store: the
        # encode would raise, and the best-effort ``_evict`` on that failure
        # would clear the dedupe entry, so every republish would re-attempt
        # and re-log. Warn once (this transition is deduped away) and skip.
        if _last_status.get(session_id) != status:
            _logger.warning(
                "session live-state: skipping unencodable status %r for %s",
                status,
                session_id,
            )
        _last_status[session_id] = status
        return
    if _last_status.get(session_id) == status:
        return
    _last_status[session_id] = status

    def _evict() -> None:
        # A dropped write must not leave the dedupe cache asserting this
        # value reached the DB — otherwise a later identical publish is
        # swallowed and the row stays stale until a *different* status
        # arrives. Evict only if we still own the entry (a newer publish
        # may have overwritten it, and its write is the live one).
        if _last_status.get(session_id) == status:
            _last_status.pop(session_id, None)

    store = _store
    stamp_settle = status == "idle" and check_real_turn_settle
    transition_at = int(time.time()) if status == "failed" or stamp_settle else None

    # Takes the ids as arguments so a failed write logs its session and status.
    def _write(session_id: str, status: str) -> None:
        if status == "failed":
            try:
                previous = store.get_conversation(session_id)
                if previous is not None and previous.live_status != "failed":
                    store.set_labels(session_id, {LAST_FAILURE_AT_LABEL_KEY: str(transition_at)})
            except Exception:
                _logger.warning(
                    "Failed to stamp session failure for %s", session_id, exc_info=True
                )
        elif status in ("running", "waiting"):
            try:
                previous = store.get_conversation(session_id)
                if previous is not None and previous.labels.get(QUOTA_STOPPED_AT_LABEL_KEY):
                    store.set_labels(session_id, {QUOTA_STOPPED_AT_LABEL_KEY: ""})
            except Exception:
                _logger.warning(
                    "Failed to clear quota-stopped marker for %s", session_id, exc_info=True
                )
        elif transition_at is not None:
            previous = store.get_conversation(session_id)
            if previous is not None and previous.live_status in ("running", "waiting"):
                store.set_labels(
                    session_id, {LAST_REAL_TURN_SETTLED_LABEL_KEY: str(transition_at)}
                )
        store.set_session_live_status(session_id, status)
        _refresh_liveness(session_id)

    submit("live_status", _write, session_id, status, on_failure=_evict)


def persist_running_since(
    session_id: str,
    started_at: int,
    *,
    previous_known: bool,
    on_resolved: Callable[[int], None],
) -> None:
    """
    Persist the start of a session's current running period.

    Called from the status chokepoint on the edge into running/waiting. The
    label is the restart fallback for ``SessionResponse.running_since``: the
    in-memory cache on the tunnel-holding replica is authoritative while the
    process lives, and a replica that lacks it reads the label back.

    Runs on the same ordered best-effort worker as :func:`persist_live_status`
    (inside a copy of the caller's ``contextvars``, so the workspace-scoped
    store write lands in the right workspace). When *previous_known* is
    ``False`` (server restart, or a probe on a freshly bound session) the
    worker first reads the row: a stamp already carried over on a
    still-running/waiting conversation is kept — the turn continued across the
    restart — otherwise *started_at* is written. Either way ``on_resolved``
    receives the kept or written stamp so the caller can refresh its
    in-memory cache.

    :param session_id: Session/conversation identifier.
    :param started_at: Epoch seconds the running period began.
    :param previous_known: Whether the caller already knew the previous
        status; it then owns the in-memory stamp itself.
    :param on_resolved: Called on the worker thread with the kept or written
        stamp. Only used when *previous_known* is ``False``.
    """
    if _store is None:
        return

    store = _store

    def _write() -> None:
        if not previous_known:
            conv = store.get_conversation(session_id)
            if conv is not None and conv.live_status in ("running", "waiting"):
                label = conv.labels.get(RUNNING_SINCE_LABEL_KEY)
                if isinstance(label, str) and label.isdigit():
                    on_resolved(int(label))
                    return
        store.set_labels(session_id, {RUNNING_SINCE_LABEL_KEY: str(started_at)})
        if not previous_known:
            on_resolved(started_at)

    submit("running_since", _write)


def handoff_count(session_id: str) -> int:
    """
    Return how often this replica has handed *session_id* to another one.

    :param session_id: Session/conversation identifier, e.g. ``"conv_abc123"``.
    :returns: The count, compared later to tell whether a handoff happened since.
    """
    return _handoffs.get(session_id, 0)


def _submit_while_owned(
    session_id: str,
    description: str,
    fn: Callable[..., object],
    *args: object,
    on_failure: Callable[[], None] | None = None,
    handoffs: int | None = None,
) -> Future[Any]:
    """
    Queue a write that is skipped if *session_id* is handed off before it runs.

    :param handoffs: :func:`handoff_count` when the write's request began; a
        handoff since then also skips it. ``None`` uses the count at queue time.
    :returns: Future of ``True`` once the write ran, or of ``None`` when it was
        skipped or failed.
    """
    if handoffs is None:
        handoffs = _handoffs.get(session_id, 0)

    def _write() -> bool | None:
        if _handoffs.get(session_id, 0) != handoffs:
            return None
        fn(*args)
        return True

    return submit(description, _write, on_failure=on_failure)


def forget_live_status(session_id: str) -> None:
    """Drop this process's dedupe state and queued writes for a session handed off."""
    with _child_activity_lock:
        _handoffs[session_id] = _handoffs.get(session_id, 0) + 1
        _remove_active_child(session_id)
    _last_status.pop(session_id, None)
    _last_pending.pop(session_id, None)
    _last_blocked_on.pop(session_id, None)
    _shell_counts.pop(session_id, None)
    _last_user_terminals.pop(session_id, None)
    with _pending_work_lock:
        _failed_user_terminal_sync.pop(session_id, None)


def reply_state_session_eligible(conv: Conversation) -> bool:
    """Only open top-level sessions can carry a reply state."""
    return (
        conv.parent_conversation_id is None
        and conv.side_chat_parent_id is None
        and conv.labels.get(SIDE_CHAT_LABEL_KEY) != "1"
        and conv.kind != "sub_agent"
        and not conv.archived
    )


def _has_scheduled_wake(store: ScheduledTaskStore, session_id: str, now: int) -> bool:
    due_by = now + 24 * 60 * 60
    for task in store.list_session_wakes(session_id, reminder_due_by=due_by):
        if task.kind == "timer" or task.next_run_at is not None:
            return True
        due = next_scheduled_time(task, now - 1)
        if due is not None and due <= due_by:
            return True
    return False


def submit_reply_work(fn: Callable[[], None]) -> Future[None]:
    """Run ordered reply work outside the shared live-state writer."""
    context = contextvars.copy_context()

    def run() -> None:
        try:
            fn()
        except Exception:
            _logger.warning("session reply-state update failed", exc_info=True)

    return _reply_executor.submit(context.run, run)


def submit_bookkeeping(description: str, fn: Callable[..., object], *args: object) -> Future[Any]:
    """Run best-effort bookkeeping off the live-state writer so it never delays a status write.

    :param description: Log label on failure, e.g. ``"project_active_time"``.
    :param fn: The callable to run inside a copy of the caller's ``contextvars``.
    :param args: Arguments for *fn*.
    :returns: Future of *fn*'s result, or of ``None`` after a logged failure.
    """
    context = contextvars.copy_context()

    def run() -> Any:
        try:
            return fn(*args)
        except Exception:
            _logger.warning("session bookkeeping failed (%s)", description, exc_info=True)
            return None

    return _bookkeeping_executor.submit(context.run, run)


def _reply_message(
    store: ConversationStore,
    session_id: str,
    response_id: str | None,
    *,
    final: bool,
    source_id: str | None,
) -> ConversationItem | None:
    if source_id is not None:
        item = store.find_idempotent_item(session_id, f"external:{source_id}")
        items = [item] if item is not None else []
    else:
        items = store.list_items(
            session_id, limit=8, order="desc", type="message", response_id=response_id
        ).data
    for item in items:
        data = item.data
        if not isinstance(data, MessageData) or data.is_meta or data.runtime_notice:
            continue
        if response_id is not None and item.response_id != response_id:
            continue
        if data.role == "user":
            break
        if data.interrupted:
            continue
        if (
            source_id is not None
            or data.phase == "final_answer"
            or (not final and data.phase is None)
        ):
            return item
    return None


def persist_reply_state(
    session_id: str,
    *,
    completed: bool = False,
    mirrored: bool = False,
    response_id: str | None = None,
    turn_id: str | None = None,
    output: str | None = None,
    final_source_id: str | None = None,
    await_final: bool = False,
    background_task_count: int = 0,
    blocked_on: str | None = None,
    confirmed_idle: bool = False,
    confirm_completion: Callable[[Conversation], bool] | None = None,
) -> Future[None] | None:
    """Check opt-in before queuing work. Call off the event loop."""
    store, preferences, scheduled_tasks = _store, _preferences_store, _scheduled_task_store
    if store is None or preferences is None or (not completed and not response_id):
        return None
    if response_id and len(response_id) > LABEL_VALUE_MAX_LEN:
        return None
    try:
        owner = store.get_session_owner(session_id, owner_only=True) or RESERVED_USER_LOCAL
        if not preferences.reply_tier_enabled(owner):
            return None
    except Exception:
        _logger.warning("Could not read reply-state preference", exc_info=True)
        return None
    handoffs = handoff_count(session_id)

    def write() -> None:
        from omnigent.server.routes._sessions.common import _GOAL_STATE_LABEL_KEY
        from omnigent.server.routes._sessions.helpers import _message_text

        if handoff_count(session_id) != handoffs or not preferences.reply_tier_enabled(owner):
            return
        labels = store.get_conversation_labels(session_id, keys=tuple(REPLY_STATE_KEYS))
        prior_generation = reply_generation(labels)
        text = output
        current_response = response_id
        source = final_source_id
        pending = labels.get(REPLY_STATE_PENDING_LABEL)
        if mirrored:
            if current_response != labels.get(REPLY_STATE_RESPONSE_LABEL) or not pending:
                if current_response is not None and current_response != labels.get(
                    REPLY_STATE_RESPONSE_LABEL
                ):
                    # Native starts can precede their first durable transcript item.
                    apply_start(current_response)
                return
            source = labels.get(REPLY_STATE_FINAL_SOURCE_LABEL)

        message = None
        if current_response is None:
            message = _reply_message(store, session_id, None, final=await_final, source_id=source)
            if message is None:
                return
            current_response = message.response_id
        if not completed and not mirrored:
            apply_start(current_response)
            return

        position = position_for(current_response)
        if position is None or position < prior_generation:
            return
        conv = store.get_conversation(session_id)
        if conv is None or not reply_state_session_eligible(conv):
            return
        if confirm_completion is not None and not confirm_completion(conv):
            return

        updates = turn_labels(current_response, position)
        identity = (pending if mirrored else turn_id) or current_response
        if len(identity) > LABEL_VALUE_MAX_LEN:
            return

        if (
            (not confirmed_idle and not mirrored and conv.live_status != "idle")
            or conv.background_work_running
            or (blocked_on if confirmed_idle or mirrored else conv.blocked_on)
            or conv.labels.get(_GOAL_STATE_LABEL_KEY) == "active"
            or background_task_count
            or has_active_child(session_id)
            or store.has_active_direct_child(session_id)
            or pending_elicitations.count_for(session_id)
            or conv.pending_elicitation_count
            or (
                scheduled_tasks is not None
                and _has_scheduled_wake(scheduled_tasks, session_id, int(time.time()))
            )
        ):
            # Keep the generation even when a wake signal suppresses the reply.
            commit(position, updates, start=False)
            return

        if text is None:
            if message is None:
                message = _reply_message(
                    store,
                    session_id,
                    current_response,
                    final=await_final or mirrored,
                    source_id=source,
                )
            if message is not None and isinstance(message.data, MessageData):
                text = _message_text(message.data.content)
        if text is None and (mirrored or not await_final):
            return
        if text is not None:
            updates[REPLY_STATE_LABEL] = classify_reply_state(text)
            updates[REPLY_STATE_TURN_LABEL] = identity
        else:
            updates[REPLY_STATE_PENDING_LABEL] = identity
            if source is not None:
                updates[REPLY_STATE_FINAL_SOURCE_LABEL] = source
        if commit(position, updates, start=False) and text is None:
            # Close the window where the final item lands between our read and commit.
            item = _reply_message(
                store, session_id, current_response, final=True, source_id=source
            )
            if item is not None and isinstance(item.data, MessageData):
                final_text = _message_text(item.data.content)
                if final_text is not None:
                    updates = turn_labels(current_response, position) | {
                        REPLY_STATE_LABEL: classify_reply_state(final_text),
                        REPLY_STATE_TURN_LABEL: identity,
                    }
                    commit(position, updates, start=False)

    def position_for(response: str) -> int | None:
        return store.response_start_position(session_id, response)

    def turn_labels(response: str, position: int) -> dict[str, str]:
        return {
            REPLY_STATE_GENERATION_LABEL: f"position:{position}",
            REPLY_STATE_RESPONSE_LABEL: response,
        }

    def apply_start(response: str) -> None:
        position = position_for(response)
        if position is None:
            return
        conv = store.get_conversation(session_id)
        if conv is not None and reply_state_session_eligible(conv):
            commit(position, turn_labels(response, position), start=True)

    def commit(position: int, updates: dict[str, str], *, start: bool) -> bool:
        if handoff_count(session_id) != handoffs:
            return False

        def change(current: dict[str, str]) -> LabelGroupChange:
            previous = reply_generation(current)
            if position < previous or (start and position == previous):
                return LabelGroupChange({}, set())
            if position == previous:
                if mirrored and not current.get(REPLY_STATE_PENDING_LABEL):
                    return LabelGroupChange({}, set())
                if current.get(REPLY_STATE_TURN_LABEL):
                    return LabelGroupChange({}, set())
                if REPLY_STATE_PENDING_LABEL in updates and current.get(REPLY_STATE_PENDING_LABEL):
                    return LabelGroupChange({}, set())
            return LabelGroupChange(updates, set(REPLY_STATE_KEYS) - updates.keys())

        labels = store.mutate_label_group(session_id, REPLY_STATE_LABEL, change)
        return all(labels.get(key) == value for key, value in updates.items())

    return submit_reply_work(write)


def observe_reply_transcript(session_id: str, item: ConversationItem) -> None:
    """Advance or reconcile a turn only after its message reaches durable history."""
    if isinstance(item.data, MessageData) and not (
        item.data.is_meta or item.data.runtime_notice or item.data.interrupted
    ):
        persist_reply_state(
            session_id, response_id=item.response_id, mirrored=item.data.role == "assistant"
        )


def persist_scheduled_run_completion(
    conversation_id: str,
    run_status: str,
    *,
    turn_completed: bool = False,
    error_code: str | None = None,
    error: str | None = None,
) -> None:
    """Transition a scheduled-task run to terminal when its turn ends.

    The event-driven completion mechanism: called from ``_publish_status``
    wherever a session reaches a durable terminal edge (``idle`` = the turn
    completed, ``failed`` = it errored/disconnected). Most conversations are
    not scheduled-task fires, so the reverse lookup returns ``None`` and this
    is a cheap no-op; only a fired conversation with a still-``running`` run
    gets transitioned.

    Runs on the SAME ordered single-worker executor as
    :func:`persist_live_status`, inside a copy of the caller's ``contextvars``
    (see :func:`_submit`). This is load-bearing: the store filters every query
    on ``current_workspace_id()``, and the reverse lookup + ``update_run`` must
    resolve to the fired run's workspace — the relay call site's
    ``workspace_scope`` reaches the worker thread exactly as it does for the
    ``live_status`` mirror. A bare executor would run at workspace 0 and match
    no rows on a multi-tenant replica.

    A confirmed turn completion can precede transcript mirroring. Other idle
    edges require agent activity: Claude Code also reports idle while starting,
    before it has read the run's prompt.

    Idempotent by construction: ``update_run`` is conditional on
    ``WHERE status = running``, so a run already terminal (a fire-time
    ``skipped``/``failed``, or the startup/lazy backstop) is never clobbered
    and a terminal edge seen twice transitions at most once. Best-effort like
    the other writes here — a failure logs and is dropped; the backstop
    (startup sweep / lazy-on-read) is the durability guarantee for the rare
    dropped-write or restart-in-flight case.

    :param conversation_id: The fired conversation whose turn just ended.
    :param run_status: Terminal run status to set — ``"succeeded"`` (turn
        completed) or ``"failed"`` (turn errored/cancelled/disconnected).
    :param turn_completed: The harness confirmed the turn ended, even if its
        transcript has not reached the server yet.
    :param error_code: Short failure classification when ``run_status`` is
        ``"failed"`` (e.g. the conversation's ``last_task_error_code``).
    :param error: Optional human-readable failure detail for ``"failed"``.
    """
    store = _scheduled_task_store
    if store is None:
        return

    def _transition() -> None:
        run = store.get_running_run_by_conversation(conversation_id)
        if run is None:
            # Not a scheduled fire, or its run is already terminal — nothing to
            # do. This is the common case (interactive sessions).
            return
        if (
            run_status == "succeeded"
            and not turn_completed
            and not _agent_worked_on_run(conversation_id, run.id)
        ):
            # The agent hasn't started on the run's prompt, so this idle isn't its end.
            return
        store.update_run(
            run.id,
            status=run_status,
            finished_at=int(time.time()),
            error=error,
            error_code=error_code,
        )

    submit("scheduled_run_completion", _transition)


def _agent_worked_on_run(conversation_id: str, run_id: str) -> bool:
    """Read durable activity evidence that bookkeeping cannot push out of a page."""
    conversations = _store
    if conversations is None:
        return True
    conversation = conversations.get_conversation(conversation_id)
    if conversation is None:
        return False
    # Runs launched before run labels existed retain their idle-completion behavior.
    return (
        SCHEDULED_TASK_RUN_LABEL_KEY not in conversation.labels
        or conversation.labels.get(SCHEDULED_TASK_ACTIVITY_LABEL_KEY) == run_id
    )


def persist_pending_count(conversation_id: str, count: int) -> None:
    """
    Persist an outstanding-elicitation count change.

    Wired as :func:`omnigent.runtime.pending_elicitations`'s persist
    hook; runs on the pub-sub hot path, so it must stay cheap.

    :param conversation_id: Session/conversation identifier.
    :param count: Outstanding elicitations, ``>= 0``.
    """
    from omnigent.runtime.pending_elicitations import display_count

    inbox, parent_wait = pending_elicitations.own_liveness_for(conversation_id)
    signature = (count, display_count(conversation_id, count), inbox, parent_wait)
    if _store is None or _last_pending.get(conversation_id) == signature:
        return
    _last_pending[conversation_id] = signature

    def _evict() -> None:
        # See persist_live_status._evict: keep the dedupe cache honest so a
        # dropped count write can be re-attempted by the next publish.
        if _last_pending.get(conversation_id) == signature:
            _last_pending.pop(conversation_id, None)

    store = _store

    def write() -> None:
        store.set_pending_elicitation_count(conversation_id, count)
        _refresh_liveness_prompt(conversation_id)

    submit("pending_count", write, on_failure=_evict)


def reconcile_pending_count(
    conversation_id: str, stored_count: int | None, *, runner_id: str | None = None
) -> Future[Any] | None:
    """
    Repair a stored pending count that disagrees with this replica's index.

    Call only on the replica holding the session's runner, where the
    session's own prompts park. The repair runs on the ordered writer, so a
    count change made while it reads queues its own write behind the repair,
    and it writes nothing once the session is handed to another replica.
    Raising the stored count is always safe. Lowering it is safe only when no
    child counts a prompt: whichever replica records a child's prompt also
    mirrors it into this count, and that replica may be another one. A child
    on the same runner parks its prompts here too, so its own count is
    repaired first, within a bounded budget.

    :param conversation_id: Session/conversation identifier.
    :param stored_count: The session's stored count as the caller read it,
        or ``None`` when never reported.
    :param runner_id: The session's runner, which this replica holds.
        ``None`` takes every child's stored count as reported.
    :returns: Future of ``True`` once the repair ran, of ``None`` when it was
        skipped or failed; ``None`` without a store.
    """
    store = _store
    if store is None:
        return None
    handoffs = _handoffs.get(conversation_id, 0)
    repair = _PendingCountRepair(store, runner_id)
    return _submit_while_owned(
        conversation_id,
        "pending_count_repair",
        repair.repair,
        conversation_id,
        stored_count or 0,
        lambda: _handoffs.get(conversation_id, 0) == handoffs,
        handoffs=handoffs,
    )


class _PendingCountRepair:
    """One repair of a session's stored pending count and its same-runner children."""

    def __init__(self, store: ConversationStore, runner_id: str | None) -> None:
        """
        :param store: Store holding the session and its children.
        :param runner_id: The runner this replica holds for the session, or ``None``.
        """
        self._store = store
        self._runner_id = runner_id
        self._budget = _PENDING_COUNT_REPAIR_SESSION_BUDGET

    def repair(self, conversation_id: str, stored: int, owned: Callable[[], bool]) -> int:
        """
        Repair one stored count on the writer thread.

        :param conversation_id: Session whose stored count to repair.
        :param stored: Its stored count as last read.
        :param owned: Whether this replica still owns the session, checked
            before every write.
        :returns: The count the row holds after the repair.
        """
        self._budget -= 1
        live = pending_elicitations.count_for(conversation_id)
        if live == stored or (
            live < stored
            and self._children_may_count_prompts(conversation_id, owned, correct=True)
        ):
            return stored
        # Read again: a prompt published during the child reads is counted now.
        count = pending_elicitations.count_for(conversation_id)
        if not self._write(conversation_id, count, owned):
            return stored
        if count >= stored:
            return count
        # A child prompt published elsewhere after the check wrote the child's
        # count before its mirror into this row, so a second look finds it.
        try:
            restore = self._children_may_count_prompts(conversation_id, owned, correct=False)
        except Exception:
            _logger.warning(
                "pending-count repair could not confirm children; restoring the count",
                exc_info=True,
            )
            restore = True
        if not restore:
            return count
        restored = max(stored, pending_elicitations.count_for(conversation_id))
        return restored if self._write(conversation_id, restored, owned) else count

    def _write(self, conversation_id: str, count: int, owned: Callable[[], bool]) -> bool:
        """Store *count* unless the session has been handed off; report whether it did."""
        if not owned():
            return False
        self._store.set_pending_elicitation_count(conversation_id, count)
        _refresh_liveness_prompt(conversation_id)
        # This replica's last write no longer describes the row, so the next
        # count change must reach the store even when it repeats that value.
        _last_pending.pop(conversation_id, None)
        return True

    def _child_owned(
        self, child_id: str, handoffs: int, parent_owned: Callable[[], bool]
    ) -> Callable[[], bool]:
        """
        Build the ownership check for a same-runner child being repaired.

        :param child_id: The child session.
        :param handoffs: The child's handoff count from before its activity was read.
        :param parent_owned: The ownership check of the session being repaired.
        :returns: A check that this replica still owns the child.
        """

        def owned() -> bool:
            if not parent_owned() or _handoffs.get(child_id, 0) != handoffs:
                return False
            # A rebind to another runner can land before this replica notices it.
            activity = self._store.get_session_activity([child_id]).get(child_id)
            return activity is not None and activity.runner_id == self._runner_id

        return owned

    def _children_may_count_prompts(
        self, conversation_id: str, owned: Callable[[], bool], *, correct: bool
    ) -> bool:
        """
        Report whether a child of the session may count an outstanding prompt.

        :param conversation_id: Parent session identifier.
        :param owned: The parent's ownership check, which every child write also passes.
        :param correct: Repair the stored counts of same-runner children first.
        :returns: ``True`` when a child's stored count or this replica's index
            counts a prompt, or when there are too many children to tell.
        """
        children = self._store.list_child_conversation_ids_page(
            conversation_id, limit=_PENDING_COUNT_REPAIR_CHILD_LIMIT
        )
        if len(children) >= _PENDING_COUNT_REPAIR_CHILD_LIMIT:
            return True
        child_ids = [child_id for child_id, _ in children]
        if any(pending_elicitations.counts_for(child_ids).values()):
            return True
        # Taken before the activity read, so a handoff during it fences the child.
        child_handoffs = {child_id: _handoffs.get(child_id, 0) for child_id in child_ids}
        for child_id, activity in self._store.get_session_activity(child_ids).items():
            child_stored = activity.pending_elicitation_count or 0
            if child_stored == 0:
                continue
            # A child on another runner may hold a genuine prompt elsewhere.
            if (
                not correct
                or self._runner_id is None
                or activity.runner_id != self._runner_id
                or self._budget <= 0
                or self.repair(
                    child_id,
                    child_stored,
                    self._child_owned(child_id, child_handoffs.get(child_id, 0), owned),
                )
                > 0
            ):
                return True
        return False


def persist_background_work_running(
    session_id: str,
    running: bool,
    *,
    runner_id: str | None = None,
    handoffs: int | None = None,
    reported_at: int | None = None,
) -> Future[Any] | None:
    """
    Persist whether a session's background shells outlive its ended turn.

    The stored row is what every replica's session list reads, so each report
    is written; the store keeps the newest by *reported_at*.

    :param session_id: Session/conversation identifier.
    :param running: ``True`` while a background shell outlives the turn.
    :param runner_id: The reporting runner, when known; the write applies only
        while the session is still bound to it.
    :param handoffs: :func:`handoff_count` when the report arrived; the write is
        skipped if the session was handed to another replica since.
    :param reported_at: When the runner decided *running*, in its epoch
        nanoseconds; an older report than the stored one is not written.
    :returns: Future of ``True`` once the write ran, of ``None`` when it was
        skipped or failed; ``None`` without a store.
    """
    if _store is None:
        return None
    store = _store

    def write() -> None:
        store.set_background_work_running(
            session_id, running, runner_id=runner_id, reported_at=reported_at
        )
        _refresh_liveness(session_id)

    return _submit_while_owned(
        session_id,
        "background_work_running",
        write,
        handoffs=handoffs,
    )


def clear_background_work_running(session_id: str, runner_id: str, *, unseen_since: int) -> None:
    """
    Clear a session's background flag while it is still bound to a departed runner.

    The write applies only while the session is bound to *runner_id* and that
    runner has not been seen since *unseen_since*, so neither a replacement
    runner's report nor one from the same runner reconnecting is erased.

    :param session_id: Session/conversation identifier.
    :param runner_id: The departed runner, e.g. ``"runner_abc123"``.
    :param unseen_since: Epoch seconds the runner must not have been seen since.
    """
    if _store is None:
        return
    store = _store

    def write() -> None:
        store.set_background_work_running(
            session_id, False, runner_id=runner_id, unseen_since=unseen_since
        )
        _refresh_liveness(session_id)

    _submit_while_owned(
        session_id,
        "background_work_running",
        write,
    )


def persist_blocked_on(session_id: str, blocked_on: str | None) -> None:
    """
    Persist why a running session's agent is parked on a terminal prompt.

    Called wherever ``_session_blocked_on_cache`` is written, which is every
    published status edge. Deduplicated: only a change reaches the database.

    :param session_id: Session/conversation identifier.
    :param blocked_on: The reason, e.g. ``"permission prompt"``, or ``None``
        when the session is not parked.
    """
    value = blocked_on or ""
    if _store is None or _last_blocked_on.get(session_id) == value:
        return
    _last_blocked_on[session_id] = value

    def _evict() -> None:
        # See persist_live_status._evict: a dropped write must not leave the
        # dedupe cache asserting this value reached the database.
        if _last_blocked_on.get(session_id) == value:
            _last_blocked_on.pop(session_id, None)

    _submit_while_owned(
        session_id,
        "blocked_on",
        _store.set_blocked_on,
        session_id,
        value or None,
        on_failure=_evict,
    )


def touch_runner_liveness(runner_ids: list[str]) -> None:
    """
    Stamp ``runner_last_seen`` (now) for sessions bound to live runners.

    Called on the tunnel-holding replica: once on runner-tunnel connect,
    then every ping interval from that tunnel's own ping loop
    (``runner_tunnel._ping_loop``). Re-stamping from the per-connection
    ping loop — rather than a central lifespan sweep over the whole
    registry — keeps the write inside the tunnel handler's
    ``workspace_scope``, so the row's ``workspace_id`` filter resolves to
    the owning workspace on a multi-tenant replica. It mirrors how the
    host tunnel refreshes ``host_store.heartbeat`` from its ping loop.

    Also records the stamp in :func:`last_liveness_stamp`, so a later
    disconnect on this same replica can tell its own writes apart from a
    fresher one another replica made after the runner re-tunnelled there.

    :param runner_ids: Runner ids with a live tunnel. Empty = no-op.
    """
    if _store is None or not runner_ids:
        return
    now = int(time.time())
    for runner_id in runner_ids:
        _last_liveness_stamp[runner_id] = now
    submit("runner_liveness", _store.touch_runner_liveness, list(runner_ids), now)


async def stamp_runner_liveness(runner_id: str) -> None:
    """
    Stamp ``runner_last_seen`` now and wait for the write to land.

    Called before a reconnecting runner's tunnel is registered. The background
    stamp can queue behind other writes, and in that gap another replica may
    settle the runner's running sessions as orphaned. A failed write is logged
    and the connection proceeds, as with the background stamp.

    :param runner_id: The reconnecting runner's id, e.g. ``"runner_abc123"``.
    """
    if _store is None:
        return
    now = int(time.time())
    _last_liveness_stamp[runner_id] = now
    try:
        await asyncio.to_thread(_store.touch_runner_liveness, [runner_id], now)
    except Exception:  # best-effort, like the background stamp
        _logger.warning("liveness stamp failed for %s", runner_id, exc_info=True)


def last_liveness_stamp(runner_id: str) -> int | None:
    """
    Return the last ``runner_last_seen`` value THIS process itself stamped.

    Lets a disconnect handler distinguish a stamp another replica wrote
    after the runner re-tunnelled there from one this replica wrote
    itself, without racing the best-effort write's own executor.

    :param runner_id: Runner id to look up.
    :returns: The epoch-second value from this process's most recent
        :func:`touch_runner_liveness` call naming *runner_id*, or
        ``None`` if it never stamped one.
    """
    return _last_liveness_stamp.get(runner_id)


def clear_runner_liveness(runner_id: str) -> None:
    """
    Clear ``runner_last_seen`` for a gracefully-disconnected runner.

    Flips the sidebar offline immediately instead of waiting out the
    freshness TTL. An ungraceful death (host / replica crash) never
    reaches this — the TTL self-corrects it. Passes this process's own
    last stamp as ``not_after``, so the clear can never erase a fresher
    stamp another replica already wrote for a runner that re-tunnelled
    there before this disconnect was processed.

    :param runner_id: The disconnected runner's id.
    """
    if _store is None:
        return
    submit(
        "runner_liveness_clear",
        _store.clear_runner_liveness,
        runner_id,
        last_liveness_stamp(runner_id),
    )
