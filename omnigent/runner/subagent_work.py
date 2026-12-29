"""Runner-local registry for asynchronous sub-agent dispatches.

Tracks each ``sys_session_send`` dispatch from launch to terminal status,
delivers terminal results to the parent session inbox, wakes the parent,
recovers undrained results after a runner restart, and records the
child→parent mapping used to mirror child status onto the parent stream.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import math
import os
import re
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping
from typing import TYPE_CHECKING, Any, Literal

import httpx
from fastapi.responses import JSONResponse

from omnigent._wrapper_labels import WRAPPER_LABEL_KEY
from omnigent.debug_logging import runner_primary_session_id
from omnigent.entities.subagent_terminal import (
    EMPTY_SUBAGENT_RESULT_ITEM,
    RESULT_IDENTITY_LABEL_PREFIX,
    TERMINAL_IDENTITY_LABEL_PREFIX,
    TerminalEnvelope,
)
from omnigent.entities.subagent_terminal import (
    SUBAGENT_DISPATCH_ID_LABEL_KEY as SUBAGENT_DISPATCH_ID_LABEL_KEY,
)
from omnigent.entities.subagent_terminal import (
    SUBAGENT_RESULT_ITEM_LABEL_KEY as SUBAGENT_RESULT_ITEM_LABEL_KEY,
)
from omnigent.inner.executor import NativeTurnAcceptance
from omnigent.native.native_coding_agents import native_coding_agent_for_harness
from omnigent.runner.launch_failure import RUNNER_PROCESS_CRASH
from omnigent.runner.policy_proxy import _ASK_GATE_DELIVERY_TIMEOUT
from omnigent.util.json_types import JsonObject as _JsonObject

if TYPE_CHECKING:
    from omnigent.runner.native.interrupt import MarkSubagentTerminalAndWake

_logger = logging.getLogger("omnigent.runner.app")

_SUBAGENT_TERMINAL_STATUSES = frozenset({"completed", "failed", "cancelled", "stopped", "killed"})

# Origin of a codex-native child thread. ``delegated`` is a thread Codex spawn
# tooling created for work the parent asked for; ``unknown`` is anything the
# child's labels cannot prove — a ``/side`` side chat the user is reading, or a
# thread whose spawn label is missing. Only ``delegated`` may wake a Codex
# parent, so an unresolved origin keeps the thread silent (fail-closed).
CODEX_NATIVE_ORIGIN_DELEGATED = "delegated"
CODEX_NATIVE_ORIGIN_UNKNOWN = "unknown"


# Bound how long a sub-agent dispatch can wait for a start acknowledgment.
# A timeout reports uncertain launch status, not proof that the process is dead.
_SUBAGENT_LAUNCH_TIMEOUT_S_ENV = "OMNIGENT_SUBAGENT_LAUNCH_TIMEOUT_S"
_DEFAULT_SUBAGENT_LAUNCH_TIMEOUT_S = 300.0
# Interval for the background sweep in the runner entrypoint.
SUBAGENT_LAUNCH_REAP_INTERVAL_S = 30.0


def resolve_subagent_launch_timeout_s() -> float:
    """
    Resolve the sub-agent launch liveness budget in seconds.

    Values ``<= 0`` disable the reaper. A non-numeric override is rejected
    with a warning and falls back to the default.

    :returns: The budget in seconds, e.g. ``300.0``.
    """
    raw = os.environ.get(_SUBAGENT_LAUNCH_TIMEOUT_S_ENV, "").strip()
    if not raw:
        return _DEFAULT_SUBAGENT_LAUNCH_TIMEOUT_S
    try:
        value = float(raw)
    except ValueError:
        value = None
    # Non-finite values (nan/inf) would silently disable reaping without the
    # explicit ``<= 0`` "disabled" intent — reject them like non-numeric input.
    if value is None or not math.isfinite(value):
        _logger.warning(
            "Invalid %s=%r; using default %ss",
            _SUBAGENT_LAUNCH_TIMEOUT_S_ENV,
            raw,
            _DEFAULT_SUBAGENT_LAUNCH_TIMEOUT_S,
        )
        return _DEFAULT_SUBAGENT_LAUNCH_TIMEOUT_S
    return value


_SUBAGENT_DELIVERY_DELIVERED = "delivered"
_SUBAGENT_DELIVERY_ALREADY_DELIVERED = "already_delivered"
_SUBAGENT_DELIVERY_UNTRACKED = "untracked"
_SUBAGENT_DELIVERY_MISSING_WORK_ENTRY = "missing_work_entry"
_SUBAGENT_DELIVERY_MISSING_PARENT_INBOX = "missing_parent_inbox"
# A result whose own text marks it routine (``[quiet]``): recorded as delivered
# with its key stored, but no inbox entry or wake is raised for it.
_SUBAGENT_DELIVERY_QUIET = "quiet"
# A codex-native helper result already consumed by ``collabAgentToolCall`` inside
# an active parent turn: recorded as delivered without a duplicate inbox entry or wake.
_SUBAGENT_DELIVERY_CONSUMED = "parent_turn_consumed"
# A delayed terminal op (an interrupt's grace-timer cancel) whose originating
# dispatch has since been replaced by a newer send on the reused child session.
# Dropped without touching the newer dispatch so an old timer never cancels it.
_SUBAGENT_DELIVERY_SUPERSEDED_DISPATCH = "superseded_dispatch"
# Runner-owned labels on a child session that make sub-agent result delivery
# durable across a runner restart. The dispatch id is stamped when a turn is
# sent to the child; the delivered id is the receipt the parent's
# ``sys_read_inbox`` drain writes once it has consumed that turn's result.
SUBAGENT_DELIVERED_ID_LABEL_KEY = "omnigent.subagent.delivered_id"
SUBAGENT_TERMINAL_STATUS_LABEL_KEY = "omnigent.subagent.terminal_status"
# The create-dispatched turn's identity, stored as "<dispatch_id>:<input_id>".
SUBAGENT_FIRST_INPUT_LABEL_KEY = "omnigent.subagent.first_input"
SUBAGENT_ACTIVITY_UNVERIFIED_LABEL_KEY = "omnigent.subagent.activity_unverified"
SUBAGENT_LAST_TASK_ERROR_LABEL_KEYS: tuple[str, ...] = (
    "omnigent.last_task_error_code",
    "omnigent.last_task_error_message",
    "omnigent.last_task_error_agent_name",
    "omnigent.last_task_error_title",
    "omnigent.last_task_error_cause",
    "omnigent.last_task_error_remediation",
    "omnigent.last_task_error_item_id",
    "omnigent.last_task_error_runner_id",
)
# Per-turn terminal and failure labels cleared when stamping a new child
# dispatch so a prior completed, failed, or quarantined turn cannot persist
# into the new turn before its running edge arrives.
SUBAGENT_DISPATCH_RESET_LABELS: dict[str, str] = {
    SUBAGENT_TERMINAL_STATUS_LABEL_KEY: "",
    SUBAGENT_ACTIVITY_UNVERIFIED_LABEL_KEY: "",
    **dict.fromkeys(SUBAGENT_LAST_TASK_ERROR_LABEL_KEYS, ""),
}


# Bounded retry budget for the sub-agent wake POST. The wake is the sole
# delivery signal for the last child of a fan-out, and Omnigent routinely
# returns a transient 503 RUNNER_UNAVAILABLE while the parent's runner tunnel
# is reconnecting, so a single attempt can strand the parent silently.
_WAKE_POST_MAX_ATTEMPTS = 3
_WAKE_POST_RETRY_BASE_DELAY_S = 0.5
_WAKE_POST_RETRY_MAX_DELAY_S = 4.0


# 4xx statuses that are transient and worth retrying (mirrors the forwarder's
# classification): everything else in 4xx is a permanent client-side rejection.
_WAKE_POST_TRANSIENT_4XX = frozenset({408, 409, 425, 429})


@dataclasses.dataclass(frozen=True)
class SubagentLaunchProbe:
    """Observed server status and optional startup-hold release metadata."""

    status: str | None
    release_attempt: str | None = None
    retry_at: float | None = None


SubagentChildStatusValue = str | SubagentLaunchProbe | None


@dataclasses.dataclass
class _SubagentWorkEntry:
    """
    Runner-local state for one asynchronous ``sys_session_send`` dispatch.

    :param parent_session_id: Parent session id that invoked
        ``sys_session_send``, e.g. ``"conv_parent123"``.
    :param child_session_id: Child session id used as the work handle,
        e.g. ``"conv_child456"``.
    :param work_id: Unique id for this dispatch to the child session,
        e.g. ``"subagent_a1b2c3"``.
    :param agent: Sub-agent name from the parent spec, e.g.
        ``"researcher"``.
    :param title: Caller-provided child instance title, e.g. ``"auth"``.
    :param wrapper_label: Optional terminal wrapper label from the
        child session, e.g. ``"codex-native-ui"`` for codex-native
        native sub-agents.
    :param created_by: Human actor that dispatched this child turn, if
        known from the parent turn context.
    :param status: Current work status, e.g. ``"launching"`` or
        ``"running"``.
    :param output: Terminal child output or error text. ``None``
        while the work is still running.
    :param created_at: Unix timestamp when the dispatch was registered.
    :param completed_at: Unix timestamp when the dispatch reached a
        terminal status, or ``None`` while running.
    :param delivered: Whether the terminal payload has been pushed to
        the parent's inbox.
    :param cancellation_confirmed: Whether a native terminal edge confirmed
        an abort, rather than an interrupt merely being requested.
    :param remote: Whether the child runs on another host (cross-host
        member). Its ``running``/terminal status edges are emitted on the
        child's own runner and never reach this one.
    :param host_id: Host running the child when ``remote``, e.g.
        ``"host_a1b2c3"``; ``None`` for a same-host child.
    :param placement_label: Where the child runs, as ``"<host> · <cwd>"``,
        e.g. ``"fn · ~/projects/app"``; ``None`` when unknown.
    :param delivered_result_key: Server item id of the last assistant message
        whose result was delivered from this entry, or ``None`` when no key
        was readable. A terminal edge carrying the same key is a duplicate;
        a different key is the child's next turn.
    :param registered_by: The surface that registered the entry, e.g.
        ``"sys_session_create"`` or ``"sys_session_send"``. ``None`` for a
        recovery/forwarder-registered entry (a codex-internal thread).
    :param native_origin: Provenance of a codex-native child thread, from
        :func:`codex_native_origin_from_labels`; see
        :data:`CODEX_NATIVE_ORIGIN_UNKNOWN`.
    :param started_monotonic: Runner-local monotonic instant this dispatch
        was registered, used by the remote-member liveness interval.
    :param last_remote_check_monotonic: Runner-local monotonic instant of the
        last remote-member liveness check, or ``None`` until first checked.
    :param corrected_status: The provisional status this terminal report
        overturned, e.g. ``"cancelled"`` when a confirmed completion
        corrected an optimistic cancellation. ``None`` for a direct report.
    :param launch_timed_out: Whether launch confirmation exceeded its budget.
        The child remains tracked until a real start or terminal edge arrives.
    :param recovered: Whether recovery rebuilt this entry for a turn the
        parent did not dispatch. Such an entry never reads as a parent
        dispatch, so a peer turn it is parented to is still kept as a copy.
    :param child_start_reported: Whether the child itself reported a
        running/waiting edge for this dispatch, or the dispatch joined a turn
        already in flight.
    :param child_start_response_id: Identity of a reported native start; ``None``
        preserves unidentified or restart-recovered start evidence.
    :param awaiting_child_start_since: Unix timestamp when runner delivery
        finalization first recorded a validated native receipt, or ``None``
        when no turn-start report is awaited.
    """

    parent_session_id: str
    child_session_id: str
    work_id: str
    agent: str
    title: str
    wrapper_label: str | None = None
    created_by: str | None = None
    status: str = "launching"
    output: str | None = None
    created_at: float = dataclasses.field(default_factory=time.time)
    completed_at: float | None = None
    delivered: bool = False
    cancellation_confirmed: bool = False
    remote: bool = False
    host_id: str | None = None
    placement_label: str | None = None
    delivered_result_key: str | None = None
    prior_result_key: str | None = None
    recovery_result: tuple[str, str | None, str | None] | None = None
    empty_result_stamp: asyncio.Task[bool] | None = None
    recovery_turn_started: bool = False
    registered_by: str | None = None
    native_origin: str = CODEX_NATIVE_ORIGIN_UNKNOWN
    started_monotonic: float = dataclasses.field(default_factory=time.monotonic)
    last_remote_check_monotonic: float | None = None
    corrected_status: str | None = None
    launch_timed_out: bool = False
    recovered: bool = False
    parent_turn_consumed: bool = False
    terminal: TerminalEnvelope | None = None
    child_start_reported: bool = False
    child_start_response_id: str | None = None
    awaiting_child_start_since: float | None = None
    native_acceptance: NativeTurnAcceptance | None = None
    dispatch_generation: int = 0
    disposed_reason: str | None = None
    post_in_flight: bool = False
    startup_hold_observed_at: float | None = None
    releasing_observed_at: float | None = None
    releasing_attempt: str | None = None
    releasing_retry_at: float | None = None


@dataclasses.dataclass(frozen=True)
class _SubagentDeliveryAck:
    """
    Result of attempting to deliver a terminal sub-agent payload.

    :param entry: Work entry whose delivery was attempted, or ``None``
        when the child session is not tracked in the work registry.
    :param delivered: Whether the payload is confirmed delivered to the
        parent inbox. True for both first delivery and already-delivered
        duplicate terminal reports.
    :param delivered_now: Whether this attempt pushed a new payload into
        the parent inbox.
    :param reason: Machine-readable outcome, e.g. ``"delivered"`` or
        ``"missing_parent_inbox"``.
    """

    entry: _SubagentWorkEntry | None
    delivered: bool
    delivered_now: bool
    reason: str


@dataclasses.dataclass(eq=False)
class _ChildAcceptanceRequest:
    """Identity evidence retained only while one delivery stream can still finalize."""

    child_session_id: str
    parent_session_id: str | None
    settled_response_ids: set[str] = dataclasses.field(default_factory=set)
    started_response_ids: set[str] = dataclasses.field(default_factory=set)
    unidentified_settlement: bool = False
    unidentified_settlement_work_ids: set[str | None] = dataclasses.field(default_factory=set)
    finished: bool = False


@dataclasses.dataclass
class _AcceptedChildTurn:
    acceptance: NativeTurnAcceptance
    accepted_at: float
    start_reported: bool = False


_subagent_work_by_child: dict[str, _SubagentWorkEntry] = {}
_subagent_work_by_parent: dict[str, set[str]] = {}
# Old session id → its successor, seen by this runner. A work entry registered
# from a parent snapshot read before the server moved the children is rewritten
# through this map, closing the read-before-move race.
_succeeded_parents: dict[str, str] = {}
# Successor session id → inbox items held until the server posts the opening
# message and calls ``/succession/release``. Completions for a held successor
# land here instead of its live inbox and never wake it.
_held_successions: dict[str, list[_JsonObject]] = {}
# Drained children's last delivered result keys. A later terminal edge whose
# result key matches is a duplicate; a different key is the child's next turn.
_drained_delivered_subagent_results: dict[str, str | None] = {}
_seen_subagent_terminal_ids: dict[str, set[tuple[str, str, str]]] = {}
# Per-child origin (``_SubagentWorkEntry.registered_by``) kept after the entry
# is drained, so a recovery-rebuilt entry still knows the child was dispatched
# by an Omnigent tool and a Codex parent is woken for its later turns.
_subagent_work_origins: dict[str, str] = {}
# Parent owning each child's retained state (drained result key or origin)
# after its entry is gone. A drain removes the child from
# ``_subagent_work_by_parent``, so parent cleanup finds the remaining
# per-child entries through this owner map.
_subagent_retained_state_parents: dict[str, str] = {}

# Turn evidence survives dispatch draining or replacement until the matching settlement.
# Applying acceptance evidence does not consume the unresolved turn's original timestamp.
_children_reporting_start: dict[str, str | None] = {}
_children_accepted_turns: dict[str, _AcceptedChildTurn] = {}
# Pending request evidence survives settlement until delivery finalization or deletion.
_pending_child_acceptances: dict[str, set[_ChildAcceptanceRequest]] = {}
# Drained optimistic cancellations stay available to correct under the same dispatch.
_provisional_cancelled_subagent_work: dict[str, _SubagentWorkEntry] = {}
# Parents whose restart-recovery scan completed in this process, plus a
# per-parent lock so an init racing a sys_read_inbox drain cannot run two
# scans that both pass the registry check and queue one result twice.
_subagent_recovery_done: set[str] = set()
_subagent_recovery_locks: dict[str, asyncio.Lock] = {}

# Peer-turn copies: a settled child turn that answered a peer message from a
# session other than its parent. Kept on the parent's runner as silent copies —
# never a sub-agent result and never a wake — that a later inbox drain renders.
# In-memory only: unread copies vanish on a restart (the parent's own undrained
# result survives through the result-item label).
_peer_copies: dict[str, list[_JsonObject]] = {}
# Copies dropped by the cap since the last pop, per parent.
_peer_copy_dropped: dict[str, int] = {}
# (child, result key) -> status of copies already popped, per parent, bounded so
# a correction after a read is recognised without unbounded memory.
_peer_copy_seen: dict[str, dict[tuple[str, str], str]] = {}

_PEER_COPY_MAX_UNREAD = 20
_PEER_COPY_SEEN_MAX = 100
_PEER_COPY_OUTPUT_MAX_CHARS = 600

# Per-(parent, agent_type) monotonic ordinal counter for structured
# sub-agent names (e.g. "researcher-1", "researcher-2").
_subagent_ordinal_counters: dict[tuple[str, str], int] = {}


def next_subagent_ordinal(parent_session_id: str, agent_type: str) -> int:
    """Return the next ordinal for a (parent, agent_type) pair and bump the counter."""
    key = (parent_session_id, agent_type)
    ordinal = _subagent_ordinal_counters.get(key, 0) + 1
    _subagent_ordinal_counters[key] = ordinal
    return ordinal


def recover_subagent_ordinals(
    parent_session_id: str,
    agent_type: str,
    existing_children: list[dict[str, object]],
) -> None:
    """Set the ordinal high-water mark from existing children after a runner restart."""
    import re

    key = (parent_session_id, agent_type)
    if key in _subagent_ordinal_counters:
        return
    pattern = re.compile(rf"^{re.escape(agent_type)}-(\d+)$")
    max_ordinal = 0
    for child in existing_children:
        session_name = child.get("session_name")
        if isinstance(session_name, str):
            m = pattern.match(session_name)
            if m:
                max_ordinal = max(max_ordinal, int(m.group(1)))
    _subagent_ordinal_counters[key] = max_ordinal


def new_subagent_work_id() -> str:
    """
    Mint the id of one sub-agent dispatch, e.g. ``"subagent_a1b2c3d4e5f6"``.

    :returns: A fresh dispatch id.
    """
    return f"subagent_{uuid.uuid4().hex[:12]}"


# Per-child locks serializing the classify+register step of an in-flight
# sub-agent send (see ``tool_dispatch._send_to_in_flight_child``), so two
# concurrent sends to one child can't install divergent work entries. Co-located
# with the work registries so it is torn down alongside them — otherwise a
# long-lived runner would accumulate one lock per steered child forever.
_in_flight_send_locks: dict[str, asyncio.Lock] = {}


def in_flight_send_lock(child_session_id: str) -> asyncio.Lock:
    """
    Return (creating on first use) the per-child in-flight-send lock.

    :param child_session_id: Child session id, e.g. ``"conv_child456"``.
    :returns: The lock guarding that child's in-flight-send bookkeeping.
    """
    lock = _in_flight_send_locks.get(child_session_id)
    if lock is None:
        lock = asyncio.Lock()
        _in_flight_send_locks[child_session_id] = lock
    return lock


# A succession chain is at most a few rotations deep; the bound only stops a
# cyclic map from looping forever.
_SUCCESSOR_MAX_HOPS = 8


def _resolve_succeeded_parent(parent_session_id: str) -> str:
    """Follow the succession chain from a stale parent to its live successor."""
    seen = {parent_session_id}
    for _ in range(_SUCCESSOR_MAX_HOPS):
        successor = _succeeded_parents.get(parent_session_id)
        if successor is None or successor in seen:
            break
        parent_session_id = successor
        seen.add(successor)
    return parent_session_id


# Runner-supplied hooks for cancel-generation stamping and disposal.
_turn_stamp_provider: Callable[[str], int] | None = None
_cancel_generation_provider: Callable[[str], int] | None = None


def set_cancel_generation_providers(
    *,
    turn_stamp: Callable[[str], int] | None,
    known_generation: Callable[[str], int] | None,
) -> None:
    """Bind the runner's turn-stamp and known-cancel-generation readers."""
    global _turn_stamp_provider, _cancel_generation_provider
    _turn_stamp_provider = turn_stamp
    _cancel_generation_provider = known_generation


def dispose_subagent_work_before_generation(
    parent_session_id: str, generation: int
) -> list[_SubagentWorkEntry]:
    """Mark every work entry for *parent_session_id* older than *generation* disposed."""
    disposed: list[_SubagentWorkEntry] = []
    for child_id in list(_subagent_work_by_parent.get(parent_session_id, ())):
        entry = _subagent_work_by_child.get(child_id)
        if entry is None or entry.dispatch_generation >= generation:
            continue
        entry.delivered = True
        entry.disposed_reason = "subtree_cancelled"
        disposed.append(entry)
    for child_id, provisional in list(_provisional_cancelled_subagent_work.items()):
        if (
            provisional.parent_session_id == parent_session_id
            and provisional.dispatch_generation < generation
        ):
            _provisional_cancelled_subagent_work.pop(child_id, None)
    return disposed


def register_subagent_work(
    *,
    parent_session_id: str,
    child_session_id: str,
    agent: str,
    title: str,
    wrapper_label: str | None = None,
    created_by: str | None = None,
    work_id: str | None = None,
    remote: bool = False,
    host_id: str | None = None,
    placement_label: str | None = None,
    registered_by: str | None = None,
    native_origin: str | None = None,
    flow_neutral: bool = False,
    recovered: bool = False,
    prior_result_key: str | None = None,
    dispatch_generation: int | None = None,
) -> _SubagentWorkEntry:
    """
    Register one running sub-agent dispatch.

    Re-registering the same child replaces the prior entry so a
    repeated send to an existing child represents the latest turn.

    :param parent_session_id: Parent session id, e.g.
        ``"conv_parent123"``.
    :param child_session_id: Child session id, e.g.
        ``"conv_child456"``.
    :param agent: Sub-agent name, e.g. ``"researcher"``.
    :param title: Sub-agent instance title, e.g. ``"auth"``.
    :param wrapper_label: Optional child ``omnigent.wrapper``
        label, e.g. ``"claude-code-native-ui"``.
    :param created_by: Human actor that dispatched this child turn, if
        known from the parent turn context.
    :param work_id: Dispatch id already stamped on the child session,
        e.g. ``"subagent_a1b2c3d4e5f6"``; ``None`` mints a new one.
    :param remote: Whether the child runs on another host; see
        :attr:`_SubagentWorkEntry.remote`.
    :param host_id: Host running the child when ``remote``, e.g.
        ``"host_a1b2c3"``; see :attr:`_SubagentWorkEntry.host_id`.
    :param placement_label: Where the child runs, as ``"<host> · <cwd>"``;
        see :attr:`_SubagentWorkEntry.placement_label`.
    :param registered_by: The surface that registered the entry, e.g.
        ``"sys_session_create"`` or ``"sys_session_send"``; see
        :attr:`_SubagentWorkEntry.registered_by`.
    :param native_origin: A codex-native child's provenance, from
        :func:`codex_native_origin_from_labels`; see
        :attr:`_SubagentWorkEntry.native_origin`. An unknown value keeps an
        origin a previous entry already proved, so a later re-registration
        never downgrades it.
    :param flow_neutral: When ``True``, a fresh entry does not join the
        parent's running flow. Recovery registers turns the parent did not
        dispatch this way, so an undispatched result is held only when the
        child already belonged to the flow.
    :param recovered: When ``True``, the entry is rebuilt for a turn the
        parent did not dispatch; see :attr:`_SubagentWorkEntry.recovered`.
    :param prior_result_key: Last result present before this dispatch's message
        was posted. Its delayed terminal edge cannot complete this dispatch.
    :returns: The registered work entry.
    """
    parent_session_id = _resolve_succeeded_parent(parent_session_id)
    prior = _subagent_work_by_child.get(child_session_id)
    if prior is not None:
        children = _subagent_work_by_parent.get(prior.parent_session_id)
        if children is not None:
            children.discard(child_session_id)
            if not children:
                _subagent_work_by_parent.pop(prior.parent_session_id, None)
    # The last delivered result key survives a re-dispatch: it is what makes
    # a delayed or retried terminal edge for the prior turn a duplicate
    # instead of a cancellation of the new one (D9).
    previous_result_key = (
        prior.delivered_result_key
        if prior is not None and prior.delivered
        else _drained_delivered_subagent_results.get(child_session_id)
    )

    # A re-registration that carries no provable origin keeps the one an
    # earlier registration (or a late label read) already established.
    resolved_native_origin = (
        native_origin
        if native_origin not in (None, CODEX_NATIVE_ORIGIN_UNKNOWN)
        else (prior.native_origin if prior is not None else CODEX_NATIVE_ORIGIN_UNKNOWN)
    )
    resolved_dispatch_generation = (
        dispatch_generation
        if dispatch_generation is not None
        else (_turn_stamp_provider(parent_session_id) if _turn_stamp_provider is not None else 0)
    )
    known_parent_gen = (
        _cancel_generation_provider(parent_session_id)
        if _cancel_generation_provider is not None
        else 0
    )
    born_disposed = resolved_dispatch_generation < known_parent_gen
    entry = _SubagentWorkEntry(
        parent_session_id=parent_session_id,
        child_session_id=child_session_id,
        work_id=work_id or new_subagent_work_id(),
        agent=agent,
        title=title,
        wrapper_label=wrapper_label,
        created_by=created_by,
        remote=remote,
        host_id=host_id,
        placement_label=placement_label,
        delivered_result_key=previous_result_key,
        prior_result_key=prior_result_key,
        registered_by=registered_by,
        native_origin=resolved_native_origin,
        recovered=recovered,
        dispatch_generation=resolved_dispatch_generation,
        delivered=born_disposed,
        disposed_reason="subtree_cancelled" if born_disposed else None,
    )
    _drained_delivered_subagent_results.pop(child_session_id, None)
    if registered_by is not None:
        # The origin outlives the entry: recovery re-registers a drained child
        # without it and must still know an Omnigent tool dispatched it.
        _subagent_work_origins[child_session_id] = registered_by
    if child_session_id in _subagent_work_origins:
        _subagent_retained_state_parents[child_session_id] = parent_session_id
    else:
        _subagent_retained_state_parents.pop(child_session_id, None)
    _provisional_cancelled_subagent_work.pop(child_session_id, None)
    _subagent_work_by_child[child_session_id] = entry
    _subagent_work_by_parent.setdefault(parent_session_id, set()).add(child_session_id)
    if not flow_neutral:
        from omnigent.runner.flows import note_child_dispatch

        note_child_dispatch(parent_session_id, child_session_id)
    return entry


def get_subagent_work(child_session_id: str) -> _SubagentWorkEntry | None:
    """
    Return registered sub-agent work by child session id.

    :param child_session_id: Child session id, e.g. ``"conv_child456"``.
    :returns: The work entry, or ``None`` if the child is not tracked.
    """
    return _subagent_work_by_child.get(child_session_id)


def record_peer_copy(
    parent_session_id: str,
    child_session_id: str,
    key: str,
    payload: _JsonObject,
) -> None:
    """
    Record or amend one silent peer-turn copy for a parent.

    Copies are keyed by ``(child, key)`` where ``key`` is the peer turn's result
    item id. An unread copy with the same key is amended in place to the new
    status/output; a replay with an unchanged status is a no-op; a copy already
    popped whose status has since changed is appended again as a correction. At
    most :data:`_PEER_COPY_MAX_UNREAD` unread copies are kept per parent, the
    oldest dropped first and counted for the next drain.

    :param parent_session_id: The parent session that receives the copy.
    :param child_session_id: The child that answered the peer, e.g.
        ``"conv_child456"``.
    :param key: The peer turn's result item id.
    :param payload: The fully built copy payload.
    :returns: None.
    """
    parent_session_id = _resolve_succeeded_parent(parent_session_id)
    identity = (child_session_id, key)
    status = payload.get("status")
    copies = _peer_copies.setdefault(parent_session_id, [])
    for existing in copies:
        if (existing.get("child_session_id"), existing.get("result_item_id")) == identity:
            if existing.get("status") == status:
                return
            existing["status"] = status
            existing["output"] = payload.get("output")
            return
    seen = _peer_copy_seen.get(parent_session_id)
    if seen is not None and identity in seen:
        if seen[identity] == status:
            return
        payload = {**payload, "correction": True}
    copies.append(payload)
    if len(copies) > _PEER_COPY_MAX_UNREAD:
        copies.pop(0)
        _peer_copy_dropped[parent_session_id] = _peer_copy_dropped.get(parent_session_id, 0) + 1


def pop_peer_copies(parent_session_id: str) -> tuple[list[_JsonObject], int]:
    """
    Drain a parent's unread peer copies oldest first.

    Pops the copies and the count dropped by the cap since the previous pop,
    remembering each popped copy's status (bounded) so a later status change is
    recorded as a correction.

    :param parent_session_id: The parent session, e.g. ``"conv_parent123"``.
    :returns: ``(copies, dropped)`` — the unread copies oldest first and the
        number of copies dropped by the cap since the last pop.
    """
    copies = _peer_copies.pop(parent_session_id, [])
    dropped = _peer_copy_dropped.pop(parent_session_id, 0)
    if copies:
        seen = _peer_copy_seen.setdefault(parent_session_id, {})
        for copy in copies:
            child_id = copy.get("child_session_id")
            result_key = copy.get("result_item_id")
            copy_status = copy.get("status")
            if not isinstance(child_id, str) or not isinstance(result_key, str):
                continue
            identity = (child_id, result_key)
            seen.pop(identity, None)
            seen[identity] = copy_status if isinstance(copy_status, str) else ""
        while len(seen) > _PEER_COPY_SEEN_MAX:
            seen.pop(next(iter(seen)))
    return copies, dropped


def move_peer_copies(old_parent_id: str, new_parent_id: str) -> None:
    """
    Move a retired parent's peer-copy state onto its successor.

    A successor may already hold copies. The retired parent's copies are older,
    so identities keep their earliest position with the successor's newer
    payload. The cap drops from the front and drop counts add. Successor seen
    identities keep their newer status and move last before trimming.

    :param old_parent_id: The retired parent session, e.g. ``"conv_old123"``.
    :param new_parent_id: Its successor, e.g. ``"conv_new456"``.
    :returns: None.
    """
    old_copies = _peer_copies.pop(old_parent_id, None)
    if old_copies:
        combined = list(
            {
                (copy.get("child_session_id"), copy.get("result_item_id")): copy
                for copy in old_copies + _peer_copies.get(new_parent_id, [])
            }.values()
        )
        overflow = len(combined) - _PEER_COPY_MAX_UNREAD
        if overflow > 0:
            combined = combined[overflow:]
            _peer_copy_dropped[new_parent_id] = _peer_copy_dropped.get(new_parent_id, 0) + overflow
        _peer_copies[new_parent_id] = combined
    old_dropped = _peer_copy_dropped.pop(old_parent_id, None)
    if old_dropped:
        _peer_copy_dropped[new_parent_id] = _peer_copy_dropped.get(new_parent_id, 0) + old_dropped
    old_seen = _peer_copy_seen.pop(old_parent_id, None)
    if old_seen:
        merged = old_seen
        for identity, status in _peer_copy_seen.get(new_parent_id, {}).items():
            merged.pop(identity, None)
            merged[identity] = status
        while len(merged) > _PEER_COPY_SEEN_MAX:
            merged.pop(next(iter(merged)))
        _peer_copy_seen[new_parent_id] = merged


def clear_peer_copies(session_id: str) -> None:
    """
    Drop a deleted session's peer-copy state.

    :param session_id: Session id being deleted, e.g. ``"conv_parent123"``.
    :returns: None.
    """
    _peer_copies.pop(session_id, None)
    _peer_copy_dropped.pop(session_id, None)
    _peer_copy_seen.pop(session_id, None)


def mark_subagent_work_started(child_session_id: str) -> _SubagentWorkEntry | None:
    """
    Promote a sub-agent dispatch from launch bookkeeping to real execution.

    ``sys_session_send`` creates the child session and registers work before
    the child harness has proven it started. The first child
    ``session.status:running`` / ``waiting`` edge is that proof.

    :param child_session_id: Child session id, e.g. ``"conv_child456"``.
    :returns: The updated work entry, or ``None`` if the child is untracked.
    """
    entry = _subagent_work_by_child.get(child_session_id)
    if entry is None:
        return None
    if entry.recovery_result is not None:
        entry.recovery_turn_started = True
    entry.parent_turn_consumed = False
    if entry.status in {"launching", "launch_unconfirmed", "waiting"}:
        entry.status = "running"
        entry.launch_timed_out = False
    return entry


def begin_subagent_child_acceptance(child_session_id: str) -> _ChildAcceptanceRequest:
    """Retain native status identities until this delivery stream's finalizer exits."""
    entry = get_subagent_work(child_session_id)
    meta = _child_session_parents.get(child_session_id)
    request = _ChildAcceptanceRequest(
        child_session_id=child_session_id,
        parent_session_id=entry.parent_session_id
        if entry is not None
        else meta.parent_id
        if meta
        else None,
    )
    _pending_child_acceptances.setdefault(child_session_id, set()).add(request)
    return request


def finish_subagent_child_acceptance(request: _ChildAcceptanceRequest) -> None:
    """Release a delivery request and every settled identity retained for it."""
    requests = _pending_child_acceptances.get(request.child_session_id)
    if requests is not None:
        requests.discard(request)
        if not requests:
            _pending_child_acceptances.pop(request.child_session_id, None)
    request.finished = True
    request.settled_response_ids.clear()
    request.started_response_ids.clear()
    request.unidentified_settlement = False
    request.unidentified_settlement_work_ids.clear()


def note_subagent_child_start_reported(
    child_session_id: str, *, response_id: str | None = None
) -> None:
    """Record real native start evidence, retaining its existing response identity."""
    if not response_id or not response_id.startswith("codex_") or response_id == "codex_":
        response_id = None
    _children_reporting_start[child_session_id] = response_id
    for request in _pending_child_acceptances.get(child_session_id, ()):
        if response_id is not None:
            request.started_response_ids.add(response_id)
    accepted = _children_accepted_turns.get(child_session_id)
    if accepted is not None and (
        response_id is None or accepted.acceptance.response_id == response_id
    ):
        accepted.start_reported = True
    entry = _subagent_work_by_child.get(child_session_id)
    if entry is not None and (
        response_id is None
        or entry.native_acceptance is None
        or entry.native_acceptance.response_id == response_id
    ):
        if entry.child_start_reported and entry.child_start_response_id != response_id:
            entry.child_start_response_id = None
        else:
            entry.child_start_response_id = response_id
        entry.child_start_reported = True
        entry.awaiting_child_start_since = None


def note_subagent_child_turn_settled(
    child_session_id: str, *, response_id: str | None = None
) -> None:
    """Settle only matching evidence; stale receipts live no longer than pending requests."""
    if not response_id or not response_id.startswith("codex_") or response_id == "codex_":
        response_id = None
    entry = _subagent_work_by_child.get(child_session_id)
    for request in _pending_child_acceptances.get(child_session_id, ()):
        if response_id is None:
            request.unidentified_settlement = True
            request.unidentified_settlement_work_ids.add(entry.work_id if entry else None)
        else:
            request.settled_response_ids.add(response_id)
            request.started_response_ids.discard(response_id)
    if response_id is None or _children_reporting_start.get(child_session_id) == response_id:
        _children_reporting_start.pop(child_session_id, None)
    accepted = _children_accepted_turns.get(child_session_id)
    if response_id is None or (
        accepted is not None and accepted.acceptance.response_id == response_id
    ):
        _children_accepted_turns.pop(child_session_id, None)
    if (
        entry is not None
        and response_id is not None
        and entry.child_start_response_id == response_id
    ):
        entry.child_start_reported = False
        entry.child_start_response_id = None
    if entry is not None and (
        response_id is None
        or (
            entry.native_acceptance is not None
            and entry.native_acceptance.response_id == response_id
        )
    ):
        entry.awaiting_child_start_since = None
        entry.native_acceptance = None


def apply_child_start_evidence(entry: _SubagentWorkEntry) -> None:
    """Apply retained acceptance/start evidence to one newly registered dispatch."""
    child_id = entry.child_session_id
    accepted = _children_accepted_turns.get(child_id)
    reported = child_id in _children_reporting_start and (
        accepted is None
        or _children_reporting_start[child_id] is None
        or _children_reporting_start[child_id] == accepted.acceptance.response_id
    )
    if accepted is not None:
        entry.native_acceptance = accepted.acceptance
        entry.child_start_reported = accepted.start_reported or reported
        if entry.child_start_reported:
            entry.child_start_response_id = (
                _children_reporting_start[child_id] if reported else None
            )
        entry.awaiting_child_start_since = (
            None if entry.child_start_reported else accepted.accepted_at
        )
    elif reported:
        entry.child_start_reported = True
        entry.child_start_response_id = _children_reporting_start[child_id]
        entry.awaiting_child_start_since = None


def arm_subagent_child_start_timeout(
    child_session_id: str,
    *,
    acceptance: NativeTurnAcceptance | None = None,
    request: _ChildAcceptanceRequest | None = None,
    now: float | None = None,
) -> None:
    """Bound an authoritative accepted native turn, never a settled or unidentified receipt.

    The clock starts when runner delivery finalization records a validated receipt.
    Repeated receipts for the same unresolved turn retain its first recorded time.
    Missing identity cannot arm a deadline or erase unresolved evidence. The generic
    response ID remains the request-ownership guard, independently of native identity.
    """
    if (
        request is None
        or request.finished
        or request not in _pending_child_acceptances.get(child_session_id, ())
    ):
        return
    entry = _subagent_work_by_child.get(child_session_id)
    # An unidentified edge settles the tracked work, not an identified replacement.
    # Without a tracked work boundary, retain the conservative exemption.
    if request.unidentified_settlement and (
        entry is None
        or None in request.unidentified_settlement_work_ids
        or entry.work_id in request.unidentified_settlement_work_ids
    ):
        _children_accepted_turns.pop(child_session_id, None)
        if entry is not None:
            entry.awaiting_child_start_since = None
            entry.native_acceptance = None
        return
    if (
        acceptance is None
        or acceptance.session_id != child_session_id
        or not acceptance.thread_id
        or not acceptance.response_id.startswith("codex_")
        or acceptance.response_id == "codex_"
    ):
        return
    if acceptance.response_id in request.settled_response_ids:
        return
    reported = acceptance.response_id in request.started_response_ids or (
        child_session_id in _children_reporting_start
        and _children_reporting_start[child_session_id] in (None, acceptance.response_id)
    )
    stamp = time.time() if now is None else now
    accepted = _children_accepted_turns.get(child_session_id)
    if accepted is not None and accepted.acceptance == acceptance:
        accepted.start_reported |= reported
    else:
        accepted = _AcceptedChildTurn(acceptance, stamp, reported)
        _children_accepted_turns[child_session_id] = accepted
    if entry is None or entry.status != "running":
        return
    if entry.child_start_reported:
        if entry.child_start_response_id in (None, acceptance.response_id):
            accepted.start_reported = True
            return
        entry.child_start_reported = False
        entry.child_start_response_id = None
    if accepted.start_reported:
        entry.child_start_reported = True
        entry.child_start_response_id = (
            acceptance.response_id
            if _children_reporting_start.get(child_session_id) == acceptance.response_id
            else None
        )
        entry.awaiting_child_start_since = None
    else:
        entry.awaiting_child_start_since = accepted.accepted_at
    entry.native_acceptance = acceptance


def unregister_subagent_work(
    child_session_id: str,
    *,
    work_id: str | None = None,
    remember_drained_delivery: bool = False,
) -> None:
    """
    Remove sub-agent work tracking for a child session.

    Used when the child-message POST fails before a handle has been
    returned to the LLM.

    :param child_session_id: Child session id, e.g. ``"conv_child456"``.
    :param work_id: Optional dispatch id guard. When provided, the
        current registry entry is removed only if it still belongs to
        that dispatch.
    :param remember_drained_delivery: Whether to retain a delivered entry's
        result key, or the prior drained key carried by a recovered non-terminal
        placeholder, so replayed results remain acknowledged as drained.
    :returns: None.
    """
    entry = _subagent_work_by_child.get(child_session_id)
    if entry is None:
        return
    if work_id is not None and entry.work_id != work_id:
        return
    if remember_drained_delivery and (
        entry.delivered
        or (
            entry.recovered
            and entry.status not in _SUBAGENT_TERMINAL_STATUSES
            and entry.delivered_result_key is not None
        )
    ):
        _drained_delivered_subagent_results[child_session_id] = entry.delivered_result_key
        _subagent_retained_state_parents[child_session_id] = entry.parent_session_id
        if entry.status == "cancelled" and not entry.cancellation_confirmed:
            # Keep an optimistic cancellation so a surviving child's confirmed
            # completion can still correct this drained record.
            _provisional_cancelled_subagent_work[child_session_id] = entry
        else:
            _provisional_cancelled_subagent_work.pop(child_session_id, None)
    if not remember_drained_delivery:
        _seen_subagent_terminal_ids.pop(child_session_id, None)
    _subagent_work_by_child.pop(child_session_id, None)
    lock = _in_flight_send_locks.get(child_session_id)
    if lock is not None and not lock.locked():
        _in_flight_send_locks.pop(child_session_id, None)
    children = _subagent_work_by_parent.get(entry.parent_session_id)
    if children is None:
        return
    children.discard(child_session_id)
    if not children:
        _subagent_work_by_parent.pop(entry.parent_session_id, None)


def unregister_subagent_work_for_session(session_id: str) -> None:
    """
    Remove sub-agent work associated with a deleted session.

    A deleted session can be either the child work handle itself or
    the parent that owns several child handles. Both indexes are
    cleaned so runner-local state cannot outlive the session tree.

    :param session_id: Session id being deleted, e.g.
        ``"conv_parent123"`` or ``"conv_child456"``.
    :returns: None.
    """
    unregister_subagent_work(session_id)
    _seen_subagent_terminal_ids.pop(session_id, None)
    _drained_delivered_subagent_results.pop(session_id, None)
    _subagent_work_origins.pop(session_id, None)
    _subagent_retained_state_parents.pop(session_id, None)
    children_to_forget = {session_id} | _subagent_work_by_parent.get(session_id, set())
    children_to_forget.update(
        child_id
        for child_id, meta in _child_session_parents.items()
        if meta.parent_id == session_id
    )
    children_to_forget.update(
        child_id
        for child_id, requests in _pending_child_acceptances.items()
        if any(request.parent_session_id == session_id for request in requests)
    )
    for child_id in children_to_forget:
        for request in list(_pending_child_acceptances.get(child_id, ())):
            finish_subagent_child_acceptance(request)
        note_subagent_child_turn_settled(child_id)
    _provisional_cancelled_subagent_work.pop(session_id, None)
    _in_flight_send_locks.pop(session_id, None)
    for child_id in list(_subagent_work_by_parent.get(session_id, set())):
        _seen_subagent_terminal_ids.pop(child_id, None)
        _subagent_work_by_child.pop(child_id, None)
        if child_id not in _provisional_cancelled_subagent_work:
            _drained_delivered_subagent_results.pop(child_id, None)
        _provisional_cancelled_subagent_work.pop(child_id, None)
        _subagent_work_origins.pop(child_id, None)
        _subagent_retained_state_parents.pop(child_id, None)
        _in_flight_send_locks.pop(child_id, None)
    # A drained child left the parent index above, so its retained state is
    # found through the owner map instead.
    for child_id, parent_id in list(_subagent_retained_state_parents.items()):
        if parent_id != session_id:
            continue
        _seen_subagent_terminal_ids.pop(child_id, None)
        if child_id not in _provisional_cancelled_subagent_work:
            _drained_delivered_subagent_results.pop(child_id, None)
        _provisional_cancelled_subagent_work.pop(child_id, None)
        _subagent_work_origins.pop(child_id, None)
        _subagent_retained_state_parents.pop(child_id, None)
        _in_flight_send_locks.pop(child_id, None)
    # Drained optimistic cancellations are retained keyed by child id, outside the
    # parent-child index, so clear this parent's retained records too: a late
    # completion then acknowledges as delivered instead of re-registering work.
    for child_id, provisional in list(_provisional_cancelled_subagent_work.items()):
        if provisional.parent_session_id == session_id:
            _provisional_cancelled_subagent_work.pop(child_id, None)
    _subagent_work_by_parent.pop(session_id, None)
    clear_peer_copies(session_id)


def list_subagent_work(parent_session_id: str) -> list[_SubagentWorkEntry]:
    """
    List sub-agent work registered by a parent session.

    :param parent_session_id: Parent session id, e.g.
        ``"conv_parent123"``.
    :returns: Work entries ordered by creation time.
    """
    child_ids = _subagent_work_by_parent.get(parent_session_id, set())
    entries = [
        entry
        for child_id in child_ids
        if (entry := _subagent_work_by_child.get(child_id)) is not None
    ]
    return sorted(entries, key=lambda entry: entry.created_at)


def list_active_codex_native_work(parent_session_id: str) -> list[_SubagentWorkEntry]:
    """Active work sharing this parent's native Codex backend."""
    return [
        entry
        for entry in list_subagent_work(parent_session_id)
        if entry.status in {"launching", "launch_unconfirmed", "running", "waiting"}
        and is_codex_native_subagent_wrapper(entry.wrapper_label)
    ]


# Harness whose sub-agents live as threads inside the parent's own app-server.
_CODEX_NATIVE_HARNESS = "codex-native"


def is_codex_native_subagent_wrapper(wrapper_label: str | None) -> bool:
    """
    Whether a child's wrapper label marks it a codex-native sub-agent.

    Covers both a codex-spawned sub-agent and a ``/side`` side chat: each is a
    thread inside the parent's own app-server, so codex consumes its result in
    the thread tree and the parent is never waiting on the Omnigent inbox for it.

    :param wrapper_label: The child's ``omnigent.wrapper`` label, or ``None``.
    :returns: ``True`` when the child is a codex-native sub-agent.
    """
    if wrapper_label is None:
        return False
    agent = native_coding_agent_for_harness(_CODEX_NATIVE_HARNESS)
    return agent is not None and wrapper_label == agent.subagent_wrapper_label


# Label the Codex forwarder stamps from the spawn item that registered a
# child thread (``collabAgentToolCall`` or ``subAgentActivity``): that item's
# id, sent as ``tool_call_id`` on ``external_codex_subagent_start``. A
# ``/side`` side chat is registered with a displayed nickname only, so the
# label's presence is the evidence that Codex delegated work.
CODEX_NATIVE_TOOL_CALL_ID_LABEL_KEY = "omnigent.codex_native.collab_tool_call_id"


def codex_native_origin_from_labels(labels: object) -> str:
    """
    Derive a codex-native child's origin from its session labels.

    Only the spawn item's id is conclusive: the forwarder writes it on the
    registration POST that creates the child row, before the runner can see the
    child's id, and it is absent for a user ``/side`` fork. Nickname and role
    labels are deliberately not used — a forked side chat can inherit thread
    metadata, so they cannot prove a delegation and leave the origin unknown.

    :param labels: A child session's labels as the server returns them, e.g.
        ``{"omnigent.codex_native.collab_tool_call_id": "call_7f"}``; ``None``
        or a non-mapping is treated as unlabelled.
    :returns: ``"delegated"`` when the labels prove a Codex spawn, otherwise
        ``"unknown"``.
    """
    if not isinstance(labels, Mapping):
        return CODEX_NATIVE_ORIGIN_UNKNOWN
    tool_call_id = labels.get(CODEX_NATIVE_TOOL_CALL_ID_LABEL_KEY)
    if isinstance(tool_call_id, str) and tool_call_id:
        return CODEX_NATIVE_ORIGIN_DELEGATED
    return CODEX_NATIVE_ORIGIN_UNKNOWN


def entry_owes_parent_wake(entry: _SubagentWorkEntry, parent_harness: str | None) -> bool:
    """
    Whether a child's terminal result owes its parent an inbox wake.

    This is the only wake-ownership policy: the wake path and the stranded-wake
    rescue both call it, so neither can hold a divergent filter. A Codex
    internal thread (a ``/side`` side chat, or one Codex spawned) is normally
    consumed inside the parent's own app-server, so waking the parent would
    inject a notice into a chat the user is reading; an entry an Omnigent tool
    registered still wakes it (D12).

    A Codex thread whose labels prove a delegated job is the one internal case
    that owes a wake: the parent asked for that work and waits on its result,
    like an Omnigent dispatch. A side chat, and any child whose origin the
    labels cannot prove, keeps the pre-existing suppression.

    :param entry: Candidate work entry, e.g. one registered by recovery.
    :param parent_harness: The parent's resolved harness, e.g.
        ``"codex-native"``, or ``None`` when its spec is not cached yet.
    :returns: ``True`` when the entry owes the parent a wake.
    """
    if entry.disposed_reason is not None:
        return False
    codex_internal = is_codex_native_subagent_wrapper(entry.wrapper_label) or (
        parent_harness == _CODEX_NATIVE_HARNESS
    )
    if not codex_internal or entry.registered_by is not None:
        return True
    if entry.parent_turn_consumed:
        return False
    # A native wrapper already proves the child belongs to a Codex app-server,
    # so an unresolved parent harness stays admitted; a parent recorded as a
    # different harness keeps its thread suppressed, as before.
    return (
        is_codex_native_subagent_wrapper(entry.wrapper_label)
        and entry.native_origin == CODEX_NATIVE_ORIGIN_DELEGATED
        and parent_harness in (None, _CODEX_NATIVE_HARNESS)
    )


def latest_wake_eligible_subagent_work(
    entries: list[_SubagentWorkEntry],
    parent_harness: str | None = None,
) -> _SubagentWorkEntry | None:
    """
    The most recently completed entry that still owes the parent an inbox wake.

    Stranded-wake recovery nudges an idle parent to drain its inbox, so it must
    skip threads that owe no wake: a suppressed thread completing after an
    independent child would otherwise shadow the child's stranded wake, which
    the ownership guard then drops. Eligibility is :func:`entry_owes_parent_wake`
    and nothing else, so a delegated Codex job the wake path admits is not
    filtered out here.

    :param entries: Candidate work entries for one parent.
    :param parent_harness: The parent's resolved harness, e.g.
        ``"codex-native"``; see :func:`entry_owes_parent_wake`.
    :returns: The latest wake-eligible entry, or ``None`` when no entry owes one.
    """
    eligible = [entry for entry in entries if entry_owes_parent_wake(entry, parent_harness)]
    if not eligible:
        return None
    return max(
        eligible,
        key=lambda entry: entry.completed_at if entry.completed_at is not None else 0.0,
    )


def wrapper_label_from_labels(labels: object) -> str | None:
    """
    Return a child's ``omnigent.wrapper`` label from its session labels.

    :param labels: Session labels as the server returns them, e.g.
        ``{"omnigent.wrapper": "codex-native-ui"}``.
    :returns: The wrapper label, or ``None`` when absent or not a string.
    """
    if not isinstance(labels, Mapping):
        return None
    wrapper = labels.get(WRAPPER_LABEL_KEY)
    return wrapper if isinstance(wrapper, str) and wrapper else None


def undelivered_subagent_dispatch_id(labels: Mapping[str, object]) -> str | None:
    """
    Return the dispatch id of a child turn whose result the parent never drained.

    :param labels: Child session labels, e.g.
        ``{"omnigent.subagent.dispatch_id": "subagent_a1b2c3d4e5f6"}``.
    :returns: The dispatch id when the delivered-id receipt is missing or
        names an earlier turn; ``None`` for a drained turn, or for a child
        created before dispatch ids were stamped.
    """
    dispatch_id = labels.get(SUBAGENT_DISPATCH_ID_LABEL_KEY)
    if not isinstance(dispatch_id, str) or not dispatch_id:
        return None
    if labels.get(SUBAGENT_DELIVERED_ID_LABEL_KEY) == dispatch_id:
        return None
    return dispatch_id


def _stamped_result_item_id(
    labels: Mapping[str, object], dispatch_id: str
) -> tuple[str, str] | None:
    """
    Return the original dispatch outcome pinned for restart recovery.

    The label reads ``"<work_id>:<status>:<item_id>"`` and only applies to the
    undelivered dispatch. Malformed labels and non-terminal statuses are inert.

    :param labels: Child session labels, e.g.
        ``{"omnigent.subagent.result_item": "subagent_a1b2:cancelled:item_c3d4"}``.
    :param dispatch_id: The undelivered dispatch id, e.g. ``"subagent_a1b2"``.
    :returns: The pinned ``(status, item_id)``, or ``None`` for an inert label.
    """
    raw = labels.get(SUBAGENT_RESULT_ITEM_LABEL_KEY)
    if not isinstance(raw, str):
        return None
    parts = raw.split(":", 2)
    if len(parts) != 3:
        return None
    work_id, status, item_id = parts
    if (
        work_id != dispatch_id
        or status not in _SUBAGENT_TERMINAL_STATUSES
        or not item_id
        or ":" in item_id
        or (item_id == EMPTY_SUBAGENT_RESULT_ITEM and status != "completed")
    ):
        return None
    return status, item_id


class _SubagentRecoveryReadError(Exception):
    """A sessions API read needed by restart recovery returned a non-200."""


async def _get_recovery_page(
    server_client: httpx.AsyncClient, path: str, params: dict[str, str]
) -> Any:
    """
    Read one page of a sessions API listing for restart recovery.

    :param server_client: HTTP client connected to the Omnigent server.
    :param path: Sessions API path, e.g. ``"/v1/sessions/conv_p/child_sessions"``.
    :param params: Query parameters, e.g. ``{"limit": "1000"}``.
    :returns: The decoded JSON page.
    :raises _SubagentRecoveryReadError: When the server returns a non-200.
    """
    response = await server_client.get(path, params=params, timeout=10.0)
    if response.status_code != 200:
        raise _SubagentRecoveryReadError(f"{path} returned {response.status_code}")
    return response.json()


async def _list_child_sessions(
    server_client: httpx.AsyncClient, parent_id: str
) -> list[_JsonObject]:
    """
    Return every child-session summary of a parent, following pagination.

    :param server_client: HTTP client connected to the Omnigent server.
    :param parent_id: Parent session id, e.g. ``"conv_parent123"``.
    :returns: Child summaries as returned by the sessions API.
    :raises _SubagentRecoveryReadError: When a page read fails.
    """
    children: list[_JsonObject] = []
    params: dict[str, str] = {"limit": "1000"}
    while True:
        page = await _get_recovery_page(
            server_client, f"/v1/sessions/{parent_id}/child_sessions", params
        )
        children.extend(page.get("data", []))
        if not page.get("has_more") or not page.get("last_id"):
            return children
        params["after"] = page["last_id"]


async def _fetch_latest_assistant_item(
    server_client: httpx.AsyncClient, session_id: str, *, response_id: str | None = None
) -> tuple[str | None, str] | None:
    """Return the latest turn's newest assistant item, if it has one."""
    item = await _fetch_latest_turn_result(server_client, session_id, response_id=response_id)
    if item is None:
        return None
    item_id, output = item
    return (item_id, output) if output is not None else None


async def _fetch_latest_turn_result(
    server_client: httpx.AsyncClient, session_id: str, *, response_id: str | None = None
) -> tuple[str | None, str | None] | None:
    """Read the latest turn's assistant item or an observed turn boundary.

    Reading newest first stops at the first non-meta user message or tool item:
    crossing that boundary would reuse an assistant answer from an older turn.

    Return ``(id, text)`` for an assistant item, ``(None, None)`` at a turn
    boundary without an assistant item, or ``None`` when no turn was found.
    """
    params: dict[str, str] = {"limit": "100", "order": "desc"}
    while True:
        page = await _get_recovery_page(server_client, f"/v1/sessions/{session_id}/items", params)
        for item in page.get("data", []):
            if response_id is not None and item.get("response_id") != response_id:
                continue
            item_type = item.get("type")
            if item_type == "message" and item.get("is_meta") is True:
                continue
            if item_type == "message":
                if item.get("role") == "assistant":
                    raw_id = item.get("id")
                    item_id = raw_id if isinstance(raw_id, str) and raw_id else None
                    return item_id, "\n".join(
                        block["text"]
                        for block in item.get("content", [])
                        if block.get("type") in {"output_text", "text"} and block.get("text")
                    )
                if item.get("role") == "user" and response_id is None:
                    return None, None
                continue
            if item_type in {"function_call", "function_call_output"} and response_id is None:
                return None, None
        if not page.get("has_more") or not page.get("last_id"):
            return None
        params["after"] = page["last_id"]


async def _fetch_item_text_by_id(
    server_client: httpx.AsyncClient, session_id: str, item_id: str
) -> str | None:
    """
    Return an assistant result or persisted sub-agent error by *item_id*.

    Reads the bounded item window around the anchor instead of paging the whole
    transcript. A 404, a 400 stale cursor, or a non-assistant item reads as
    ``None`` so recovery skips only that child instead of using a newer item.

    :param server_client: HTTP client connected to the Omnigent server.
    :param session_id: Session to read, e.g. ``"conv_child456"``.
    :param item_id: The server item id to find, e.g. ``"item_c3d4"``.
    :returns: The joined text blocks of the item, or ``None`` when it is not
        found or carries no assistant text.
    :raises _SubagentRecoveryReadError: When a window read returns a non-200
        other than 404 or 400 with error code ``stale_cursor``.
    """
    response = await server_client.get(
        f"/v1/sessions/{session_id}/items/window",
        params={"anchor_id": item_id, "before": "1", "after": "1"},
        timeout=10.0,
    )
    if response.status_code == 404:
        return None
    if response.status_code == 400:
        try:
            body = response.json()
        except ValueError:
            body = None
        error = body.get("error") if isinstance(body, dict) else None
        if isinstance(error, dict) and error.get("code") == "stale_cursor":
            return None
    if response.status_code != 200:
        raise _SubagentRecoveryReadError(
            f"/v1/sessions/{session_id}/items/window returned {response.status_code}"
        )
    for item in response.json().get("data", []):
        if item.get("id") != item_id:
            continue
        if item.get("type") == "error" and item.get("code") == "subagent_result":
            message = item.get("message")
            return message if isinstance(message, str) else None
        if item.get("type") != "message" or item.get("role") != "assistant":
            return None
        return "\n".join(
            block["text"]
            for block in item.get("content", [])
            if block.get("type") in {"output_text", "text"} and block.get("text")
        )
    return None


async def _recover_subagent_results_from_server(
    *,
    server_client: httpx.AsyncClient,
    parent_id: str,
    schedule_wake: Callable[[_SubagentWorkEntry], None],
) -> None:
    """
    Re-queue terminal child results whose delivery receipt is missing.

    A child turn is stamped with a dispatch id when it is sent, and the
    parent's ``sys_read_inbox`` drain writes that id back as the delivered
    id. A terminal child whose two ids differ was never drained, so its
    result is rebuilt from the child transcript and queued again under the
    same dispatch id, letting the eventual drain close the loop. A peer-copy
    label pins the parent's terminal status and result item across later turns.

    :param server_client: HTTP client connected to the Omnigent server.
    :param parent_id: Parent session whose inbox was recreated, e.g.
        ``"conv_parent123"``.
    :param schedule_wake: Callback that posts the parent wake notice.
    :raises _SubagentRecoveryReadError: When a server read returns a
        non-200; the caller retries on the next drain.
    """
    for child in await _list_child_sessions(server_client, parent_id):
        child_id = child.get("id")
        status = child.get("current_task_status")
        if not isinstance(child_id, str) or not isinstance(status, str):
            continue
        error = child.get("last_task_error")
        interrupted = status == "in_progress" or (
            status == "failed"
            and isinstance(error, dict)
            and error.get("code")
            in {"runner_disconnected", "runner_failed_to_start", RUNNER_PROCESS_CRASH}
        )
        if status not in _SUBAGENT_TERMINAL_STATUSES and not interrupted:
            continue
        existing = get_subagent_work(child_id)
        if (existing is not None and existing.status != "waiting") or (
            child_id in _drained_delivered_subagent_results
        ):
            continue
        labels = child.get("labels")
        label_map = labels if isinstance(labels, dict) else {}
        dispatch_id = undelivered_subagent_dispatch_id(label_map)
        if dispatch_id is None or (existing is not None and existing.work_id != dispatch_id):
            continue
        output: str | None = None
        result_key: str | None = None
        recover_status = status
        # A pin preserves the parent's outcome across later peer turns.
        # A missing item skips only this child instead of using a newer answer.
        stamped_result = _stamped_result_item_id(label_map, dispatch_id)
        if stamped_result is not None:
            recover_status, stamped_id = stamped_result
            if stamped_id == EMPTY_SUBAGENT_RESULT_ITEM:
                output = ""
            else:
                output = await _fetch_item_text_by_id(server_client, child_id, stamped_id)
                if output is None:
                    _logger.warning(
                        "Recovery result-item label names a missing item for child=%s "
                        "dispatch=%s item=%s; skipping.",
                        child_id,
                        dispatch_id,
                        stamped_id,
                    )
                    continue
                result_key = stamped_id
            interrupted = False
        elif status == "failed":
            error = child.get("last_task_error")
            message = error.get("message") if isinstance(error, dict) else None
            output = message if isinstance(message, str) else None
        elif not interrupted:
            terminal_reported = bool(
                label_map.get(SUBAGENT_TERMINAL_STATUS_LABEL_KEY) == "completed"
                and label_map.get(TERMINAL_IDENTITY_LABEL_PREFIX + "turn_id")
            )
            first_input = label_map.get(SUBAGENT_FIRST_INPUT_LABEL_KEY)
            if status == "completed" and isinstance(first_input, str):
                first_dispatch, _, input_id = first_input.partition(":")
                if first_dispatch == dispatch_id and not (
                    terminal_reported
                    and label_map.get(TERMINAL_IDENTITY_LABEL_PREFIX + "input_id") == input_id
                ):
                    # A saved opening prompt can coexist with startup idle.
                    # Only its own terminal report or a matching result pin
                    # proves this first dispatch finished.
                    continue
            turn = await _fetch_latest_turn_result(server_client, child_id)
            if turn is not None:
                result_key, output = turn
            elif status == "completed" and not terminal_reported:
                # The child summary also maps startup idle to "completed".
                # A dispatch can be stamped before its opening input is sent.
                continue
            if output is None and status == "stopped":
                output = "Sub-agent stopped before producing a reliable final result."
            elif output is None and status == "killed":
                output = "Sub-agent was killed before producing a reliable final result."
        # A forwarded completion or newer dispatch may arrive during the history read.
        if (
            get_subagent_work(child_id) is not existing
            or (existing is not None and existing.status != "waiting")
            or child_id in _drained_delivered_subagent_results
        ):
            continue
        entry = existing or register_subagent_work(
            parent_session_id=parent_id,
            child_session_id=child_id,
            agent=str(child.get("tool") or child.get("agent_name") or "sub-agent"),
            title=str(child.get("session_name") or ""),
            wrapper_label=wrapper_label_from_labels(label_map),
            work_id=dispatch_id,
            # Only an Omnigent dispatch stamps a dispatch id, so the rebuilt
            # entry may wake a Codex parent even after a restart wiped the
            # origin map.
            registered_by=_subagent_work_origins.get(child_id) or "recovery",
            native_origin=codex_native_origin_from_labels(label_map),
            recovered=True,
        )
        if interrupted:
            # This dispatch already existed; a local launch timeout cannot judge it.
            entry.status = "waiting"
            entry.child_start_reported = True
            continue
        ack = mark_subagent_work_terminal(
            child_id,
            status=recover_status,
            output=output,
            result_key=result_key,
            terminal=TerminalEnvelope.from_labels(
                child_id,
                parent_id=parent_id,
                status=recover_status,
                labels=label_map,
                error=error if isinstance(error, dict) and stamped_result is None else None,
                prefix=RESULT_IDENTITY_LABEL_PREFIX
                if stamped_result is not None
                else TERMINAL_IDENTITY_LABEL_PREFIX,
            ),
        )
        if ack.delivered_now:
            schedule_wake(entry)


def _is_quiet_output(output: str | None) -> bool:
    """Whether a result's last non-empty line is exactly ``[quiet]`` (D9)."""
    if output is None:
        return False
    for line in reversed(output.splitlines()):
        stripped = line.strip()
        if stripped:
            return stripped == "[quiet]"
    return False


def mark_subagent_work_terminal(
    child_session_id: str,
    *,
    status: str,
    output: str | None,
    result_key: str | None = None,
    only_if_work_id: str | None = None,
    terminal: TerminalEnvelope | None = None,
    confirmed_completion: bool = False,
    confirmed_cancellation: bool = False,
) -> _SubagentDeliveryAck:
    """
    Mark a sub-agent dispatch terminal and notify the parent inbox.

    Delivery is keyed on the result, not the child: a terminal edge whose
    ``result_key`` (the last assistant item's server id) matches the last
    delivered one is a duplicate, while a different key is the child's next
    turn and is delivered — even after the parent drained the prior result.
    A missing key falls back to the old child-level dedup. Distinguishing a
    confirmed completion from a bare quiescence idle is the caller's job (the
    events route only reports ``completed`` for a confirmed turn-end or a
    legacy harness).

    :param child_session_id: Child session id, e.g. ``"conv_child456"``.
    :param status: Terminal status: ``"completed"``, ``"failed"``,
        ``"cancelled"``, ``"stopped"``, or ``"killed"``.
    :param output: Child output or error text. ``None`` means the
        completion had no assistant text to deliver.
        If an earlier terminal report could not be delivered, a later
        report for the same child replaces the undelivered status and
        output before retrying parent inbox delivery.
    :param result_key: Server item id of this result's last assistant
        message, or ``None`` when no key was readable.
    :param only_if_work_id: When set, apply this report only if the current
        entry is still that dispatch. A delayed op (an interrupt's grace-timer
        cancel) bound to the dispatch it was raised for is dropped when a newer
        send has replaced the entry, so an old timer never cancels new work.
    :param confirmed_completion: Whether this ``completed`` report is a
        confirmed turn-end (not a bare quiescence idle). A confirmed
        completion corrects an optimistic cancellation that was already
        delivered or drained for the same dispatch, so a child that survived
        an interrupt still reaches the parent with its real result.
    :param confirmed_cancellation: Whether this ``cancelled`` report is a
        confirmed kill. It marks the dispatch's cancellation final (including
        a delivered or drained provisional entry) so a late survivor
        completion can no longer correct it.
    :returns: Delivery acknowledgement for this terminal report.
    :raises ValueError: If ``status`` is not terminal.
    """
    # A confirmed completion is the only edge that corrects an optimistic
    # cancellation: a surviving child that genuinely fails keeps the cancelled
    # outcome, and a confirmed kill makes the abort final.
    corrects_cancellation = confirmed_completion and status == "completed"
    confirms_cancellation = confirmed_cancellation and status == "cancelled"
    if status not in _SUBAGENT_TERMINAL_STATUSES:
        raise ValueError(
            f"sub-agent terminal status must be one of "
            f"{sorted(_SUBAGENT_TERMINAL_STATUSES)}; got {status!r}"
        )
    entry = _subagent_work_by_child.get(child_session_id)
    if terminal is not None and terminal.child_id != child_session_id:
        raise ValueError("terminal identity belongs to another child")
    identity_key = terminal.identity_key if terminal is not None else None
    if identity_key is not None and identity_key in _seen_subagent_terminal_ids.get(
        child_session_id, set()
    ):
        return _SubagentDeliveryAck(
            entry=entry,
            delivered=True,
            delivered_now=False,
            reason=_SUBAGENT_DELIVERY_ALREADY_DELIVERED,
        )
    if entry is None:
        provisional = _provisional_cancelled_subagent_work.get(child_session_id)
        # Only act on a retained record that belongs to the reporting dispatch,
        # matching the dispatch-binding guard on the live-entry path below.
        if provisional is not None and (
            only_if_work_id is None or provisional.work_id == only_if_work_id
        ):
            if confirms_cancellation:
                # A confirmed kill finalizes the abort; the drained-delivery tombstone
                # alone blocks a late survivor correction, so drop the retained entry.
                _provisional_cancelled_subagent_work.pop(child_session_id, None)
            elif corrects_cancellation:
                return _deliver_corrected_completion(provisional, output, result_key)
        if child_session_id in _drained_delivered_subagent_results:
            drained_key = _drained_delivered_subagent_results[child_session_id]
            if result_key is None or result_key == drained_key:
                return _SubagentDeliveryAck(
                    entry=None,
                    delivered=True,
                    delivered_now=False,
                    reason=_SUBAGENT_DELIVERY_ALREADY_DELIVERED,
                )
            # A new result whose entry is gone should have been reopened by
            # ``_ensure_subagent_work_entry``; arriving here means the caller
            # skipped it, so report it as untracked rather than swallowing it.
            return _SubagentDeliveryAck(
                entry=None,
                delivered=False,
                delivered_now=False,
                reason=_SUBAGENT_DELIVERY_UNTRACKED,
            )
        return _SubagentDeliveryAck(
            entry=None,
            delivered=False,
            delivered_now=False,
            reason=_SUBAGENT_DELIVERY_UNTRACKED,
        )
    if only_if_work_id is not None and entry.work_id != only_if_work_id:
        # A delayed op raised for an earlier dispatch: a newer send replaced the
        # entry on this reused child session. Drop it untouched so an old
        # interrupt's grace timer can never cancel the new dispatch.
        return _SubagentDeliveryAck(
            entry=entry,
            delivered=False,
            delivered_now=False,
            reason=_SUBAGENT_DELIVERY_SUPERSEDED_DISPATCH,
        )
    if entry.disposed_reason is not None or (
        _cancel_generation_provider is not None
        and entry.dispatch_generation < _cancel_generation_provider(entry.parent_session_id)
    ):
        entry.status = status
        entry.output = output
        entry.completed_at = time.time()
        entry.delivered = True
        if entry.disposed_reason is None:
            entry.disposed_reason = "subtree_cancelled"
        return _SubagentDeliveryAck(
            entry=entry,
            delivered=True,
            delivered_now=False,
            reason=entry.disposed_reason,
        )
    if (
        entry.launch_timed_out
        and status == "cancelled"
        and only_if_work_id is not None
        and not confirms_cancellation
    ):
        return _SubagentDeliveryAck(
            entry=entry, delivered=True, delivered_now=False, reason="launch_unconfirmed"
        )
    new_terminal_identity = identity_key is not None and (
        entry.terminal is None or entry.terminal.identity_key != identity_key
    )
    if terminal is None:
        terminal = TerminalEnvelope.from_data(
            child_session_id,
            parent_id=entry.parent_session_id,
            status=status,
            error={"message": output} if status == "failed" and output else None,
        )
    entry.terminal = terminal.model_copy(update={"parent_id": entry.parent_session_id})
    if identity_key is None and result_key is not None and result_key == entry.prior_result_key:
        # A user-started turn may have ended without delivering to the parent.
        # Acknowledge its late edge without settling the parent's newer work.
        return _SubagentDeliveryAck(
            entry=None,
            delivered=True,
            delivered_now=False,
            reason=_SUBAGENT_DELIVERY_ALREADY_DELIVERED,
        )
    # A retried or delayed terminal edge for an already-delivered result:
    # its key was stored at delivery, so a repeat never re-opens the turn
    # (and never terminates a newer turn the child has since started). A
    # failure report for that same result still escalates below: the key
    # names the turn, and a completed record for it may be the watcher's
    # quiescence edge that the real failure must replace.
    same_key = (
        identity_key is None
        and result_key is not None
        and entry.delivered_result_key == result_key
    )
    failure_escalates = (
        same_key and status in {"failed", "stopped", "killed"} and entry.status == "completed"
    )
    if same_key and not failure_escalates:
        return _SubagentDeliveryAck(
            entry=entry,
            delivered=True,
            delivered_now=False,
            reason=_SUBAGENT_DELIVERY_ALREADY_DELIVERED,
        )
    if (
        entry.status == "cancelled"
        and entry.delivered
        and not confirms_cancellation
        and identity_key is None
        and result_key is None
        and (entry.cancellation_confirmed or not corrects_cancellation)
    ):
        return _SubagentDeliveryAck(
            entry=entry,
            delivered=True,
            delivered_now=False,
            reason=_SUBAGENT_DELIVERY_ALREADY_DELIVERED,
        )
    if entry.status in _SUBAGENT_TERMINAL_STATUSES:
        if confirms_cancellation and entry.status == "cancelled":
            # A confirmed kill makes the delivered optimistic cancellation
            # final; a late survivor completion can no longer correct it.
            entry.cancellation_confirmed = True
            if entry.delivered and not new_terminal_identity and result_key is None:
                return _SubagentDeliveryAck(
                    entry=entry,
                    delivered=True,
                    delivered_now=False,
                    reason=_SUBAGENT_DELIVERY_ALREADY_DELIVERED,
                )
        if (
            corrects_cancellation
            and entry.status == "cancelled"
            and not entry.cancellation_confirmed
            and entry.delivered
        ):
            # The child survived an optimistic cancellation and finished; its
            # confirmed completion corrects the already-delivered record.
            return _deliver_corrected_completion(entry, output, result_key)
        # ``failed`` outranks ``completed``: a quiescence-derived ``completed``
        # (the watcher's ``idle`` edge) can be recorded — and delivered — before
        # the turn's real ``failed`` edge lands. The failure must replace it and
        # be re-delivered, or the parent is left believing the turn succeeded
        # and the error text is silently dropped. A parent may act on the false
        # success before the re-delivery arrives — that window is inherent to
        # the edge race; re-delivery is the mitigation, not a prevention.
        if status in {"failed", "stopped", "killed"} and entry.status == "completed":
            entry.status = status
            entry.output = output
            entry.completed_at = time.time()
            entry.delivered = False
            return _deliver_subagent_completion(entry, result_key)
        # A child-reported terminal state supersedes the reaper's provisional failure.
        if entry.launch_timed_out and status in ("completed", "failed"):
            entry.status = status
            entry.output = output
            entry.completed_at = time.time()
            entry.delivered = False
            entry.launch_timed_out = False
            return _deliver_subagent_completion(entry, result_key)
        if status == entry.status and output and output != entry.output:
            entry.output = output
            entry.completed_at = time.time()
            entry.delivered = False
            return _deliver_subagent_completion(entry, result_key)
        if entry.delivered:
            # A new key (checked above) on a delivered terminal entry is the
            # child's next turn: reopen and deliver (D9).
            if result_key is not None or new_terminal_identity:
                entry.status = status
                entry.output = output
                entry.completed_at = time.time()
                entry.delivered = False
                return _deliver_subagent_completion(entry, result_key)
            return _SubagentDeliveryAck(
                entry=entry,
                delivered=True,
                delivered_now=False,
                reason=_SUBAGENT_DELIVERY_ALREADY_DELIVERED,
            )
        # Only undelivered entries reach here. A late "cancelled" must not
        # downgrade a recorded "completed"/"failed", a trailing "completed" must
        # not launder a "failed", and only a confirmed kill outranks a completion.
        keep_recorded = (
            (status == "cancelled" and entry.status != "cancelled")
            or (status == "completed" and entry.status in {"failed", "stopped", "killed"})
            or (
                status == "completed"
                and entry.status == "cancelled"
                and entry.cancellation_confirmed
            )
        )
        if not keep_recorded:
            entry.status = status
            entry.output = output
            entry.completed_at = time.time()
        return _deliver_subagent_completion(entry, result_key)
    entry.launch_timed_out = False
    entry.status = status
    entry.output = output
    entry.completed_at = time.time()
    if confirms_cancellation:
        entry.cancellation_confirmed = True
    return _deliver_subagent_completion(entry, result_key)


def _deliver_corrected_completion(
    cancelled_entry: _SubagentWorkEntry, output: str | None, result_key: str | None = None
) -> _SubagentDeliveryAck:
    """
    Overturn an optimistic cancellation with the child's confirmed completion.

    Re-registers the dispatch under its original ``work_id`` (clearing the
    drained-delivery and provisional-cancel tombstones) and delivers the real
    result, noting the cancellation it superseded so the parent-readable line
    can explain the correction.

    :param cancelled_entry: The provisional-cancelled entry being corrected.
    :param output: The surviving child's confirmed completion output.
    :returns: Delivery acknowledgement for the corrected completion.
    """
    entry = register_subagent_work(
        parent_session_id=cancelled_entry.parent_session_id,
        child_session_id=cancelled_entry.child_session_id,
        agent=cancelled_entry.agent,
        title=cancelled_entry.title,
        wrapper_label=cancelled_entry.wrapper_label,
        created_by=cancelled_entry.created_by,
        work_id=cancelled_entry.work_id,
        remote=cancelled_entry.remote,
        host_id=cancelled_entry.host_id,
        placement_label=cancelled_entry.placement_label,
        registered_by=cancelled_entry.registered_by,
        native_origin=cancelled_entry.native_origin,
        dispatch_generation=cancelled_entry.dispatch_generation,
    )
    entry.status = "completed"
    entry.output = output
    entry.completed_at = time.time()
    entry.corrected_status = cancelled_entry.status
    if entry.disposed_reason is not None:
        return _SubagentDeliveryAck(
            entry=entry,
            delivered=True,
            delivered_now=False,
            reason=entry.disposed_reason,
        )
    return _deliver_subagent_completion(entry, result_key)


def _deliver_subagent_completion(
    entry: _SubagentWorkEntry, result_key: str | None = None
) -> _SubagentDeliveryAck:
    """
    Push a terminal sub-agent payload into the parent session inbox.

    A quiet result — output whose last non-empty line is ``[quiet]`` — is
    recorded as delivered (key stored) without an inbox entry or wake: the
    child marked its own turn as routine.

    :param entry: Terminal sub-agent work entry to deliver.
    :param result_key: The result's identity, stored on delivery.
    :returns: Delivery acknowledgement describing whether the payload is
        confirmed in the parent inbox.
    """
    if entry.disposed_reason is not None:
        return _SubagentDeliveryAck(
            entry=entry,
            delivered=True,
            delivered_now=False,
            reason=entry.disposed_reason,
        )
    if entry.delivered:
        return _SubagentDeliveryAck(
            entry=entry,
            delivered=True,
            delivered_now=False,
            reason=_SUBAGENT_DELIVERY_ALREADY_DELIVERED,
        )
    if _is_quiet_output(entry.output):
        entry.delivered = True
        entry.delivered_result_key = result_key
        _remember_terminal_identity(entry)
        return _SubagentDeliveryAck(
            entry=entry,
            delivered=True,
            delivered_now=False,
            reason=_SUBAGENT_DELIVERY_QUIET,
        )
    if entry.parent_turn_consumed and entry.registered_by is None:
        entry.delivered = True
        entry.delivered_result_key = result_key
        return _SubagentDeliveryAck(
            entry=entry,
            delivered=True,
            delivered_now=False,
            reason=_SUBAGENT_DELIVERY_CONSUMED,
        )
    output = entry.output
    if output is None:
        # Only a completion needs the explicit no-output marker; a cancelled
        # dispatch legitimately has nothing to report.
        output = (
            "[System: sub-agent completed with no output]" if entry.status == "completed" else ""
        )
    payload: _JsonObject = {
        "type": "sub_agent",
        "work_id": entry.work_id,
        "task_id": entry.child_session_id,
        "handle_id": entry.child_session_id,
        "conversation_id": entry.child_session_id,
        "tool_name": entry.agent,
        "agent": entry.agent,
        "title": entry.title,
        "status": entry.status,
        "output": output,
        "placement_label": entry.placement_label,
        "dispatch_generation": entry.dispatch_generation,
    }
    if entry.terminal is not None:
        payload["terminal"] = entry.terminal.model_dump(mode="json")
        if entry.terminal.identity_diagnostic is not None:
            payload["identity_diagnostic"] = entry.terminal.identity_diagnostic
    if entry.corrected_status is not None:
        payload["corrected_status"] = entry.corrected_status
    held = _held_successions.get(entry.parent_session_id)
    if held is not None:
        # A successor still waiting for its opening message must not be woken
        # by a child result; the held buffer drains on release.
        held.append(payload)
        entry.delivered = True
        entry.delivered_result_key = result_key
        _remember_terminal_identity(entry)
        return _SubagentDeliveryAck(
            entry=entry,
            delivered=True,
            delivered_now=False,
            reason=_SUBAGENT_DELIVERY_DELIVERED,
        )
    inbox = _session_inboxes_ref.get(entry.parent_session_id)
    if inbox is None:
        _logger.warning(
            "Sub-agent work completed but parent inbox is missing; parent=%s child=%s",
            entry.parent_session_id,
            entry.child_session_id,
        )
        return _SubagentDeliveryAck(
            entry=entry,
            delivered=False,
            delivered_now=False,
            reason=_SUBAGENT_DELIVERY_MISSING_PARENT_INBOX,
        )
    inbox.put_nowait(payload)
    entry.delivered = True
    entry.delivered_result_key = result_key
    _remember_terminal_identity(entry)
    return _SubagentDeliveryAck(
        entry=entry,
        delivered=True,
        delivered_now=True,
        reason=_SUBAGENT_DELIVERY_DELIVERED,
    )


def _remember_terminal_identity(entry: _SubagentWorkEntry) -> None:
    key = entry.terminal.identity_key if entry.terminal is not None else None
    if key is not None:
        _seen_subagent_terminal_ids.setdefault(entry.child_session_id, set()).add(key)
        _subagent_retained_state_parents[entry.child_session_id] = entry.parent_session_id


def report_subagent_launch_unconfirmed(child_session_id: str) -> _SubagentDeliveryAck:
    """Enqueue a launch observation without consuming the child's eventual result."""
    entry = get_subagent_work(child_session_id)
    inbox = _session_inboxes_ref.get(entry.parent_session_id) if entry is not None else None
    if entry is None or inbox is None:
        return _SubagentDeliveryAck(entry, False, False, "missing_parent_inbox")
    inbox.put_nowait(
        {
            "type": "sub_agent",
            "task_id": entry.child_session_id,
            "handle_id": entry.child_session_id,
            "conversation_id": entry.child_session_id,
            "work_id": entry.work_id,
            "agent": entry.agent,
            "title": entry.title,
            "status": "launch_unconfirmed",
            "output": (
                "Launch is unconfirmed. "
                + (
                    "Codex accepted the input but reported no turn start. "
                    if entry.awaiting_child_start_since is not None
                    else ""
                )
                + "Keep checking this child; do not create a replacement."
            ),
        }
    )
    return _SubagentDeliveryAck(entry, True, True, "launch_unconfirmed")


def _pending_launch_age(entry: _SubagentWorkEntry, now: float) -> float | None:
    if entry.awaiting_child_start_since is not None and entry.status in {
        "running",
        "launch_unconfirmed",
    }:
        return now - entry.awaiting_child_start_since
    if entry.status in {"launching", "launch_unconfirmed"}:
        baseline = max(
            t
            for t in (
                entry.created_at,
                entry.startup_hold_observed_at,
                entry.releasing_observed_at,
            )
            if t is not None
        )
        return now - baseline
    return None


def reap_stalled_subagent_launches(
    *,
    now: float | None = None,
    timeout_s: float | None = None,
    mark_terminal: MarkSubagentTerminalAndWake | None = None,
    child_statuses: Mapping[str, SubagentChildStatusValue] | None = None,
) -> list[_SubagentWorkEntry]:
    """Report missing launch proof without declaring the child dead.

    Unknown children remain tracked and are checked on subsequent sweeps.
    Real terminal statuses are left to normal result delivery.
    A validated native receipt starts a separate deadline for the observed turn-start edge.
    """
    budget = resolve_subagent_launch_timeout_s() if timeout_s is None else timeout_s
    if budget <= 0:
        return []
    current = time.time() if now is None else now
    reaped: list[_SubagentWorkEntry] = []
    for entry in list(_subagent_work_by_child.values()):
        waited = _pending_launch_age(entry, current)
        if waited is None:
            continue
        has_fresh_releasing_probe = (
            entry.awaiting_child_start_since is None
            and entry.releasing_observed_at is not None
            and child_statuses is not None
            and entry.child_session_id in child_statuses
        )
        if waited < budget and not has_fresh_releasing_probe:
            continue
        raw_status = child_statuses.get(entry.child_session_id) if child_statuses else None
        if isinstance(raw_status, SubagentLaunchProbe):
            status = raw_status.status
            release_attempt = raw_status.release_attempt
            retry_at = raw_status.retry_at
        else:
            status = raw_status
            release_attempt = None
            retry_at = None
        if (
            status in {"running", "in_progress", "waiting"}
            and entry.awaiting_child_start_since is None
        ):
            entry.releasing_observed_at = None
            entry.releasing_attempt = None
            entry.releasing_retry_at = None
            mark_subagent_work_started(entry.child_session_id)
            continue
        if status in _SUBAGENT_TERMINAL_STATUSES:
            continue
        if entry.awaiting_child_start_since is None:
            if status == "queued":
                entry.startup_hold_observed_at = current
                entry.releasing_observed_at = None
                entry.releasing_attempt = None
                entry.releasing_retry_at = None
                continue
            if status == "releasing":
                attempt_changed = entry.releasing_observed_at is None or (
                    release_attempt is not None and release_attempt != entry.releasing_attempt
                )
                finite_retry = (
                    retry_at if retry_at is not None and math.isfinite(retry_at) else None
                )
                if attempt_changed:
                    entry.releasing_observed_at = current
                    entry.releasing_attempt = release_attempt
                    entry.releasing_retry_at = finite_retry
                    continue
                if finite_retry is not None:
                    entry.releasing_retry_at = finite_retry
                assert entry.releasing_observed_at is not None
                effective_deadline = max(
                    entry.releasing_observed_at + budget,
                    entry.releasing_retry_at if entry.releasing_retry_at is not None else 0.0,
                )
                if current < effective_deadline:
                    continue
            elif status is None and entry.releasing_observed_at is not None:
                effective_deadline = max(
                    entry.releasing_observed_at + budget,
                    entry.releasing_retry_at if entry.releasing_retry_at is not None else 0.0,
                )
                if current < effective_deadline:
                    continue
            elif entry.releasing_observed_at is not None:
                entry.startup_hold_observed_at = max(
                    entry.startup_hold_observed_at or 0.0, entry.releasing_observed_at
                )
                entry.releasing_observed_at = None
                entry.releasing_attempt = None
                entry.releasing_retry_at = None
                if waited < budget:
                    continue
        if waited < budget:
            continue
        if entry.launch_timed_out:
            continue
        _logger.warning(
            "Sub-agent launch unconfirmed after %.0fs: parent=%s child=%s",
            waited,
            entry.parent_session_id,
            entry.child_session_id,
        )
        entry.launch_timed_out = True
        entry.status = "launch_unconfirmed"
        if mark_terminal is None:
            report_subagent_launch_unconfirmed(entry.child_session_id)
        else:
            mark_terminal(entry.child_session_id, status="launch_unconfirmed", output=None)
        reaped.append(entry)
    return reaped


def _clear_matching_accepted_turn(entry: _SubagentWorkEntry) -> None:
    """Drop retained native acceptance only when it matches *entry*'s own turn identity."""
    child_id = entry.child_session_id
    accepted = _children_accepted_turns.get(child_id)
    if accepted is None:
        return
    if (
        entry.native_acceptance is not None and accepted.acceptance == entry.native_acceptance
    ) or (
        entry.native_acceptance is None
        and entry.awaiting_child_start_since is not None
        and accepted.accepted_at == entry.awaiting_child_start_since
    ):
        _children_accepted_turns.pop(child_id, None)


def set_subagent_post_in_flight(child_session_id: str, work_id: str, in_flight: bool) -> None:
    """Mark whether *work_id*'s initial message POST is currently awaiting a response."""
    entry = _subagent_work_by_child.get(child_session_id)
    if entry is not None and entry.work_id == work_id:
        entry.post_in_flight = in_flight


def retire_expired_unconfirmed_launch(child_session_id: str, *, work_id: str) -> None:
    """Remove an expired launch entry after server retirement has completed."""
    entry = _subagent_work_by_child.get(child_session_id)
    if entry is None or entry.work_id != work_id:
        return
    _clear_matching_accepted_turn(entry)
    unregister_subagent_work(child_session_id, work_id=work_id)


def resolve_pending_launch_before_send(
    child_session_id: str,
    *,
    server_in_flight: bool,
    server_not_in_flight: bool,
    now: float | None = None,
) -> tuple[_SubagentWorkEntry | None, str | None]:
    """Reconcile a pending ``launching``/``launch_unconfirmed`` record before sending.

    Returns ``(blocking_entry, expired_work_id)``. While an expired entry's
    initial message POST is still active, or server status is missing/pending,
    it stays blocking. Once the server confirms the child is no longer in flight
    after :func:`resolve_subagent_launch_timeout_s` (or ``launch_timed_out`` is
    set), returns ``(None, entry.work_id)`` while keeping the local entry in
    place until server retirement or replacement completes, preventing concurrent
    recovery from rebuilding the stale dispatch ID.
    """
    entry = get_subagent_work(child_session_id)
    if entry is None or entry.status not in {"launching", "launch_unconfirmed"}:
        return entry, None
    if entry.post_in_flight:
        return entry, None
    budget = resolve_subagent_launch_timeout_s()
    current = time.time() if now is None else now
    age = _pending_launch_age(entry, current)
    expired = entry.launch_timed_out or (budget > 0 and age is not None and age >= budget)
    if server_in_flight:
        if expired and entry.awaiting_child_start_since is None:
            started = mark_subagent_work_started(child_session_id)
            return started or entry, None
        return entry, None
    if not server_not_in_flight or not expired:
        return entry, None
    _logger.warning(
        "Expiring wedged %s launch record for child=%s work_id=%s (age=%s, budget=%.0fs)",
        entry.status,
        child_session_id,
        entry.work_id,
        f"{age:.0f}s" if age is not None else "unknown",
        budget,
        extra={"session_id": child_session_id},
    )
    return None, entry.work_id


async def run_subagent_launch_reaper(
    *,
    interval_s: float = SUBAGENT_LAUNCH_REAP_INTERVAL_S,
    mark_terminal: MarkSubagentTerminalAndWake | None = None,
    child_status: Callable[[str], Awaitable[SubagentChildStatusValue]] | None = None,
    reconcile_pending: Callable[[], Awaitable[None]] | None = None,
    check_remote_members: Callable[[], Awaitable[None]] | None = None,
) -> None:
    """
    Periodically report stalled sub-agent dispatches via :func:`reap_stalled_subagent_launches`.

    Runs until cancelled; started by the runner entrypoint alongside the
    process manager. Sweep errors are logged and never end the loop.

    :param interval_s: Seconds between sweeps, e.g. ``30.0``.
    :param mark_terminal: Terminal-delivery callback forwarded to each sweep;
        the entrypoint passes the app's wake-scheduling seam so a launch
        observation wakes the parent.
    :param reconcile_pending: Refresh recovered work awaiting remote completion.
    :param child_status: Read a child's current server status before timing it out.
    :param check_remote_members: Slow liveness check for remote members that
        ended without reporting a result.
    :returns: None.
    """
    while True:
        await asyncio.sleep(interval_s)
        try:
            now = time.time()
            budget = resolve_subagent_launch_timeout_s()
            statuses: dict[str, SubagentChildStatusValue] = {}
            if child_status is not None and budget > 0:
                for entry in list(_subagent_work_by_child.values()):
                    waited = _pending_launch_age(entry, now)
                    if waited is not None and (
                        waited >= budget
                        or (
                            entry.awaiting_child_start_since is None
                            and entry.releasing_observed_at is not None
                        )
                    ):
                        try:
                            statuses[entry.child_session_id] = await child_status(
                                entry.child_session_id
                            )
                        except Exception:
                            _logger.warning(
                                "sub-agent launch status probe failed for child=%s",
                                entry.child_session_id,
                                exc_info=True,
                            )
                            statuses[entry.child_session_id] = SubagentLaunchProbe(status=None)
            reap_stalled_subagent_launches(
                now=now, timeout_s=budget, mark_terminal=mark_terminal, child_statuses=statuses
            )
            if reconcile_pending is not None:
                await reconcile_pending()
            if check_remote_members is not None:
                await check_remote_members()
        except Exception:
            _logger.warning("sub-agent launch reaper sweep failed", exc_info=True)


async def _wake_retry_sleep(seconds: float) -> None:
    """
    Sleep between sub-agent wake-POST retries.

    Indirection point so tests can stub the backoff without clobbering the
    process-wide ``asyncio.sleep`` (the ``no-global-asyncio-patch`` lint
    hook bans patching the module singleton).

    :param seconds: Seconds to wait before the next retry, e.g. ``0.5``.
    :returns: None.
    """
    await asyncio.sleep(seconds)


def _wake_post_is_retryable(exc: httpx.HTTPError) -> bool:
    """
    Return whether a failed wake POST should be retried.

    Transport-level failures (connect/read errors, timeouts) are always
    retryable. A non-2xx response surfaces as :class:`httpx.HTTPStatusError`:
    5xx statuses are transient (notably the 503 ``RUNNER_UNAVAILABLE`` that
    Omnigent returns while the parent's runner tunnel is reconnecting), as
    are a few 4xx codes; every other 4xx is a permanent client-side rejection
    that retrying cannot fix.

    :param exc: HTTP error raised by the wake POST or ``raise_for_status``,
        e.g. an ``httpx.HTTPStatusError`` wrapping a 503 response.
    :returns: ``True`` if a bounded retry is worthwhile, else ``False``.
    """
    if not isinstance(exc, httpx.HTTPStatusError):
        # Transport failure — the POST may never have reached Omnigent.
        return True
    status_code = exc.response.status_code
    if status_code >= 500:
        return True
    return status_code in _WAKE_POST_TRANSIENT_4XX


async def _deliver_subagent_wake_post_outcome(
    server_client: httpx.AsyncClient,
    parent_id: str,
    notice: str,
    *,
    created_by: str | None = None,
    workflow_answer_id: str | None = None,
    wake_generation: int | None = None,
    wake_meta: dict[str, Any] | None = None,
) -> Literal["delivered", "batched", "failed"]:
    """POST a sub-agent wake notice, distinguishing server-batched digests from direct delivery."""
    attribution_created_by = created_by
    message: dict[str, Any] = {
        "role": "user",
        "content": [{"type": "input_text", "text": notice}],
        "runtime_notice": True,
    }
    if wake_generation is not None:
        message["wake_generation"] = wake_generation
    if wake_meta is not None:
        message["subagent_wake_meta"] = wake_meta
    if workflow_answer_id is not None:
        from omnigent.entities.workflow_questions import workflow_answer_input_id

        message.update(
            workflow_answer=workflow_answer_id,
            stable_id=workflow_answer_input_id(workflow_answer_id),
        )
    for attempt in range(1, _WAKE_POST_MAX_ATTEMPTS + 1):
        try:
            resp = await server_client.post(
                f"/v1/sessions/{parent_id}/events",
                json={
                    "type": "message",
                    "data": message,
                    **(
                        {"created_by": attribution_created_by}
                        if attribution_created_by is not None
                        else {}
                    ),
                },
                timeout=_ASK_GATE_DELIVERY_TIMEOUT,
            )
            resp.raise_for_status()
            if workflow_answer_id is not None:
                try:
                    receipt = resp.json()
                except ValueError:
                    return "failed"
                if isinstance(receipt, dict) and receipt.get("reason") == "subtree_cancelled":
                    return "delivered"
                ok = (
                    isinstance(receipt, dict)
                    and receipt.get("denied") is not True
                    and receipt.get("forwarded") is not False
                    and (receipt.get("forwarded") is True or receipt.get("queued") is True)
                )
                return "delivered" if ok else "failed"
            try:
                receipt = resp.json()
            except ValueError:
                return "delivered"
            if isinstance(receipt, dict) and receipt.get("batched") is True:
                return "batched"
            return "delivered"
        except (TimeoutError, httpx.HTTPError) as exc:
            if (
                attribution_created_by is not None
                and isinstance(exc, httpx.HTTPStatusError)
                and exc.response.status_code == 403
            ):
                _logger.debug(
                    "Sub-agent wake POST attribution rejected for parent=%s; "
                    "retrying without actor",
                    parent_id,
                    extra={"session_id": runner_primary_session_id()},
                )
                attribution_created_by = None
                continue
            last_attempt = attempt >= _WAKE_POST_MAX_ATTEMPTS
            retryable = isinstance(exc, asyncio.TimeoutError) or _wake_post_is_retryable(exc)
            _logger.debug(
                "Sub-agent wake POST attempt %d/%d for parent=%s failed (retryable=%s): %r",
                attempt,
                _WAKE_POST_MAX_ATTEMPTS,
                parent_id,
                retryable,
                exc,
                extra={"session_id": runner_primary_session_id()},
            )
            if last_attempt or not retryable:
                return "failed"
            delay_s = min(
                _WAKE_POST_RETRY_BASE_DELAY_S * (2 ** (attempt - 1)),
                _WAKE_POST_RETRY_MAX_DELAY_S,
            )
            await _wake_retry_sleep(delay_s)
    return "failed"


async def _deliver_subagent_wake_post(
    server_client: httpx.AsyncClient,
    parent_id: str,
    notice: str,
    *,
    created_by: str | None = None,
    workflow_answer_id: str | None = None,
    wake_generation: int | None = None,
    wake_meta: dict[str, Any] | None = None,
) -> bool:
    """POST a sub-agent wake notice with bounded retry on transient failure."""
    outcome = await _deliver_subagent_wake_post_outcome(
        server_client,
        parent_id,
        notice,
        created_by=created_by,
        workflow_answer_id=workflow_answer_id,
        wake_generation=wake_generation,
        wake_meta=wake_meta,
    )
    return outcome in ("delivered", "batched")


def _subagent_delivery_not_confirmed_response(
    ack: _SubagentDeliveryAck,
    *,
    is_runner_known_subagent: bool,
) -> JSONResponse | None:
    """
    Build a 503 response when a known sub-agent result was not delivered.

    Top-level sessions also post terminal status but have no parent inbox, so
    an untracked status remains a no-op unless the runner knows this session
    was created as a sub-agent. For known sub-agents, Omnigent must not receive a
    2xx acknowledgement unless the terminal payload is confirmed in the
    parent's inbox — except a tracked entry whose parent is itself a
    sub-agent, which ``post_session_events`` acknowledges before calling here;
    the entry is retained and delivered only if this runner ever creates that
    parent's inbox.

    :param ack: Delivery acknowledgement returned by
        ``mark_subagent_work_terminal``.
    :param is_runner_known_subagent: Whether runner session state identifies
        the status sender as a sub-agent child.
    :returns: A 503 JSON response when delivery is not confirmed, or ``None``
        when the status can be acknowledged.
    """
    if ack.delivered or ack.reason == "superseded":
        return None
    if ack.reason == _SUBAGENT_DELIVERY_SUPERSEDED_DISPATCH:
        # A delayed op intentionally dropped because a newer send replaced the
        # dispatch: acknowledge so the forwarder does not retry, and never touch
        # the newer dispatch. Not a delivery failure.
        return None
    if ack.entry is None and not is_runner_known_subagent:
        return None
    reason = _SUBAGENT_DELIVERY_MISSING_WORK_ENTRY if ack.entry is None else ack.reason
    detail_by_reason = {
        _SUBAGENT_DELIVERY_MISSING_WORK_ENTRY: (
            "Sub-agent terminal status arrived, but the runner has no "
            "tracked work entry to deliver to the parent inbox."
        ),
        _SUBAGENT_DELIVERY_MISSING_PARENT_INBOX: (
            "Sub-agent terminal status arrived, but the parent inbox is missing on this runner."
        ),
    }
    detail = detail_by_reason.get(reason, "Sub-agent terminal delivery is pending reconciliation.")
    return JSONResponse(
        status_code=503,
        content={
            "error": "subagent_delivery_not_confirmed",
            "reason": reason,
            "detail": detail,
        },
    )


_FAILURE_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")


def _sanitize_failure_output(text: str) -> str:
    """Strip ANSI CSI/OSC sequences and C0 control bytes dropped by terminal paste."""
    stripped = _FAILURE_ANSI_ESCAPE_RE.sub("", text).replace("\r\n", "\n").replace("\r", "\n")
    return "".join(ch for ch in stripped if ord(ch) >= 0x20 or ch in "\n\t")


def _format_subagent_wake_notice(
    *,
    agent: str,
    title: str,
    status: str,
    pending: int,
    placement_label: str | None = None,
    output: str | None = None,
) -> str:
    """
    Build the framework notice that wakes a parent after a child finishes.

    :param agent: Sub-agent name from the parent spec, e.g. ``"researcher"``.
    :param title: Child instance title supplied at dispatch, e.g. ``"auth"``.
    :param status: Terminal child status, e.g. ``"completed"``, ``"failed"``,
        or ``"cancelled"``.
    :param pending: Number of undrained items in the parent inbox, e.g. ``3``.
    :param placement_label: Where the child ran, e.g. ``"fn · ~/projects/app"``;
        appended in brackets after the identity when known.
    :param output: Failure detail to include when the child failed.
    :returns: A ``[System: ...]`` notice string, e.g. ``"[System: sub-agent
        researcher/auth finished (completed) — 1 result waiting in inbox. Call
        sys_read_inbox to collect.]"``.
    """
    noun = "result" if pending == 1 else "results"
    identity = f"{agent}/{title}"
    if placement_label:
        identity = f"{identity} [{placement_label}]"
    outcome = "launch unconfirmed" if status == "launch_unconfirmed" else f"finished ({status})"
    notice = (
        f"[System: sub-agent {identity} {outcome} — "
        f"{pending} {noun} waiting in inbox. Call sys_read_inbox to collect.]"
    )
    if status == "failed" and output:
        cleaned_output = _sanitize_failure_output(output)
        if cleaned_output:
            notice = f"{notice}\nFailure: {cleaned_output}"
    return notice


def _format_async_result_wake_notice(
    *, handle_id: str, tool_name: str, status: str, pending: int
) -> str:
    """
    Build the framework notice that wakes a session after a background task finishes.

    :param handle_id: The ``sys_call_async`` handle, e.g. ``"handle_0123456789ab"``.
    :param tool_name: The dispatched tool, e.g. ``"sys_os_shell"``.
    :param status: Terminal task status, e.g. ``"completed"`` or ``"failed"``.
    :param pending: Number of undrained items in the session inbox, e.g. ``1``.
    :returns: A ``[System: ...]`` notice string, e.g. ``"[System: background task
        handle_0123456789ab (sys_os_shell) finished (completed) — 1 result waiting
        in inbox. Call sys_read_inbox to collect.]"``.
    """
    noun = "result" if pending == 1 else "results"
    return (
        f"[System: background task {handle_id} ({tool_name}) finished ({status}) — "
        f"{pending} {noun} waiting in inbox. Call sys_read_inbox to collect.]"
    )


# Max length of a child message preview mirrored to the parent stream.
# Matches the server-side ``_latest_message_preview`` truncation so the
# live runner-pushed preview and the snapshot preview look the same.
_CHILD_PREVIEW_MAX_CHARS = 150


@dataclasses.dataclass
class _ChildParentMeta:
    """Fan-out metadata for one child sub-agent session.

    Lets the runner mirror a child's status/preview deltas onto the
    PARENT's SSE stream — the child's own relay isn't running when only
    the parent is viewed, and the runner runs the child turn (affinity).

    :param parent_id: Parent session id whose stream receives the deltas.
    :param title: Child title ``"{tool}:{session_name}"`` — carried in
        status deltas so even a cold update has a display name.
    :param tool: Sub-agent type, e.g. ``"researcher"``.
    :param session_name: Sub-agent instance name, e.g. ``"auth"``.
    :param last_busy: Last busy value fanned out, used to coalesce
        duplicate status deltas. ``None`` until first publish.
    :param last_task_status: Last child-rail task status fanned out, e.g.
        ``"completed"``. Tracked separately so ``idle`` → ``failed`` emits
        even though both states are non-busy.
    :param last_error: Last child failure detail fanned out, used to emit a
        new parent update when only the error changes, and to clear stale
        errors on a later running/waiting edge.
    """

    parent_id: str
    title: str
    tool: str
    session_name: str
    last_busy: bool | None = None
    last_task_status: str | None = None
    last_error: tuple[str, str] | None = None


# child_session_id -> :class:`_ChildParentMeta`. Populated at spawn (see
# tool_dispatch._execute_subagent_tool), dropped when the child ends.
_child_session_parents: dict[str, _ChildParentMeta] = {}


def register_child_session(
    child_session_id: str,
    *,
    parent_session_id: str,
    title: str,
    tool: str,
    session_name: str,
) -> None:
    """
    Record a child→parent mapping for SSE status/preview fan-out.

    :param child_session_id: Child session id, e.g. ``"conv_child123"``.
    :param parent_session_id: Parent session id whose stream should
        receive the child's deltas, e.g. ``"conv_parent987"``.
    :param title: Child title, ``"{tool}:{session_name}"``.
    :param tool: Sub-agent type, e.g. ``"researcher"``.
    :param session_name: Sub-agent instance name, e.g. ``"auth"``.
    """
    _child_session_parents[child_session_id] = _ChildParentMeta(
        parent_id=parent_session_id,
        title=title,
        tool=tool,
        session_name=session_name,
    )


def unregister_child_session(child_session_id: str) -> None:
    """
    Drop a child→parent mapping when the child session ends.

    :param child_session_id: Child session id to forget.
    """
    _child_session_parents.pop(child_session_id, None)


def _session_status_to_task_status(status: object) -> str | None:
    """
    Map a ``session.status`` value to a child summary ``current_task_status``.

    The two vocabularies differ (session status vs. task status); this
    keeps the child rail's status text roughly in sync as ``busy`` flips.

    :param status: A ``session.status`` value, e.g. ``"running"``.
    :returns: ``"launching"`` / ``"in_progress"`` / ``"completed"`` /
        ``"failed"`` / ``"cancelled"`` / ``"stopped"`` / ``"killed"``, or
        ``None`` for an unrecognized status (caller omits the field).
    """
    if status == "launching":
        return "launching"
    if status in ("running", "waiting"):
        return "in_progress"
    if status == "idle":
        return "completed"
    if status in ("failed", "cancelled"):
        return str(status)
    if status in ("completed", "stopped", "killed"):
        return status
    return None


def _truncate_child_preview(text: str) -> str:
    """
    Truncate a child message preview to the cap with an ellipsis.

    Matches the server-side ``_latest_message_preview`` truncation so the
    live runner-pushed preview and the snapshot preview look the same.

    :param text: The child's latest assistant reply text.
    :returns: ``text`` truncated to :data:`_CHILD_PREVIEW_MAX_CHARS` with
        a trailing ellipsis when longer, else ``text`` unchanged.
    """
    if len(text) > _CHILD_PREVIEW_MAX_CHARS:
        return text[:_CHILD_PREVIEW_MAX_CHARS].rstrip() + "…"
    return text


# Module-level ref to _session_inboxes. Populated inside create_runner_app;
# used by the sub-agent work registry to deliver completions to the parent.
_session_inboxes_ref: dict[str, asyncio.Queue[_JsonObject]] = {}
