"""Peer-message sweeper — deferred delivery, expiry, and back-notices.

A ``session_peer_messages`` record that could not deliver inline
(``pending`` / ``queued``) waits for this background loop: every tick it
expires overdue records, fails records whose receiver has closed, and
delivers the rest once the receiver's true state goes idle or steerable
(one sender's older undelivered record to the same receiver goes first),
through the
same ``deliver`` callable the inline send route uses
(``routes_peer._deliver``). A definite failure (``offline`` — nothing was
forwarded) reverts for the next tick's retry; an *uncertain* outcome (the
runner may have accepted the input despite a lost or unconfirmable
response) is never retried blindly — the record stays in ``delivering``
until ``_reconcile_stale_delivering`` settles it by searching the
receiver's transcript for the record's ``msg=`` marker. Failed, expired
and refused transitions — including the action route's ``refuse`` — post
a ``[System: ...]`` back-notice to the sender; a delivered record posts
none, since the sender learns of delivery from the reply itself or from
``wait_for_reply_seconds``. Notices are gated the same way: notices
generated while the sender is mid-turn park in an in-memory per-sender
queue and post as one batched message on a later tick when the sender
goes idle or steerable. Each parked line carries the terminal record's
id, and the terminal transition sets that record's ``notice_owed_at``
mark atomically, so a restart replays parked lines the process lost and
a flush claims the mark before posting, so two processes post it once.
A crash, cancel or store failure between a claim and its post (or its
restore) loses that one notice rather than risking a duplicate.

On startup, before the first tick, every ``delivering`` record left behind
by a crash between runner acceptance and its own transition is reconciled
against the receiver's transcript.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import uuid
from collections.abc import Awaitable, Callable
from contextlib import suppress
from typing import Any

from starlette.requests import Request

from omnigent.db.utils import now_epoch
from omnigent.entities import SessionPeerMessage
from omnigent.entities.conversation import Conversation, ErrorData, MessageData
from omnigent.runtime import pending_inputs
from omnigent.sdk_peer_delivery import sdk_attempt, sdk_attempt_reason
from omnigent.server.peer_input import DEFERRED_STARTUP, settle_deferred_input
from omnigent.server.peer_reach import evaluate_peer_send
from omnigent.server.routes._sessions.helpers import _session_status_from_cache
from omnigent.server.routes.sessions.routes_peer import (
    _NATIVE_ATTEMPT_REASON_PREFIX,
    _NATIVE_CLAIMED_REASON_PREFIX,
    _PEER_INBOUND_HOLD,
    _PEER_INBOUND_LABEL,
    _PEER_QUEUE_NEXT_TURN_REASON,
    _PEER_RELEASED_REASON,
    _first_text_block,
    _is_queue_next_turn_reason,
    _native_attempt_id,
    _native_claimed,
    _needs_native_peer_receipt,
    _peer_envelope_msg_id,
    _released_peer_reason,
    effective_owner_id,
    format_peer_back_notice,
    has_older_undelivered,
)
from omnigent.server.schemas import SessionEventInput
from omnigent.stores import ConversationStore
from omnigent.stores.conversation_store import PENDING_INPUT_RESPONSE_ID
from omnigent.stores.peer_message_store import PeerMessageStore
from omnigent.stores.permission_store import PermissionStore
from omnigent.util.session_lifecycle import is_session_closed

_logger = logging.getLogger(__name__)

_DEFAULT_INTERVAL_S = 2.0
_DEFAULT_BATCH_LIMIT = 500
_RECONCILE_GRACE_S = 120

TrueStateFn = Callable[..., Awaitable[tuple[str, bool | None]]]
DeliverFn = Callable[..., Awaitable[tuple[str, str | None]]]


def _is_record_marker(item: Any, record_id: str) -> bool:
    """Whether one transcript search hit is this record's envelope message.

    The search is literal, so a hit may merely quote ``msg=<id>``; only a
    user-role message whose first text block parses to *record_id* with the
    envelope helper settles the record as delivered.
    """
    if getattr(item, "type", None) != "message":
        return False
    data = getattr(item, "data", None)
    if not isinstance(data, MessageData) or data.role != "user":
        return False
    text = _first_text_block(data.content)
    return text is not None and _peer_envelope_msg_id(text) == record_id


def _bound_mirror(item: Any, record: SessionPeerMessage) -> bool:
    """A text match alone may settle legacy status but cannot grant a reply."""
    native_attempt = _native_attempt_id(record.reason)
    if getattr(item, "status", None) == "failed" or not _is_record_marker(item, record.id):
        return False
    if _native_claimed(record.reason):
        assert record.reason is not None
        claim, _, phase = record.reason.removeprefix(_NATIVE_CLAIMED_REASON_PREFIX).partition(":")
        return bool(
            claim
            and item.data.web_stable_id == record.id
            and (
                item.data.peer_claim_attempt == claim
                or (phase == "received" and item.data.peer_claim_attempt == f"waiting:{claim}")
            )
        )
    response = getattr(item, "response_id", None)
    return (
        native_attempt is not None
        and isinstance(response, str)
        and response.startswith(("codex_", "pi-consumed-user-", "agy-consumed-user-"))
        and item.data.web_stable_id == native_attempt
    )


def confirm_late_paste(
    store: PeerMessageStore, session_id: str, peer_id: str, attempt_id: str
) -> None:
    """Join an attempt-bound paste with its mirror even when the mirror arrived first."""
    claim = f"{_NATIVE_CLAIMED_REASON_PREFIX}{attempt_id}"
    record = store.get(peer_id)
    if record is not None and record.reason == claim:
        store.transition(
            peer_id,
            "delivering",
            f"{claim}:received",
            ("delivering",),
            expected_receiver_id=session_id,
            expected_reason=claim,
        )


def settle_from_mirrored_envelope(
    store: PeerMessageStore,
    conversation_store: ConversationStore,
    session_id: str,
    item_id: str,
) -> bool:
    """Settle the ``delivering`` record a committed native mirror names, at once.

    The reconcile grace only guards resends without a marker; this receiver's
    own non-failed envelope row is the receipt. Native-attempt and SDK records
    keep their own receipt rules.

    :returns: Whether the record moved to ``delivered``.
    """
    item = conversation_store.get_item(session_id, item_id)
    data = getattr(item, "data", None)
    if item is None or getattr(item, "status", None) == "failed":
        return False
    if not isinstance(data, MessageData):
        return False
    text = _first_text_block(data.content)
    peer_id = _peer_envelope_msg_id(text) if text is not None else None
    if peer_id is None or not _is_record_marker(item, peer_id):
        return False
    record = store.get(peer_id)
    if record is None or not _legacy_delivering(record, session_id):
        return False
    if _native_claimed(record.reason) and not _bound_mirror(item, record):
        return False
    return store.transition(
        peer_id,
        "delivered",
        None,
        ("delivering",),
        expected_receiver_id=session_id,
        expected_reason=record.reason,
        accepted=_bound_mirror(item, record),
    )


def mark_peer_copy_claimed(
    store: PeerMessageStore, session_id: str, peer_id: str, attempt_id: str
) -> bool:
    """Durably record that one delivery attempt's runner may paste this copy.

    The caller's in-memory claim already pinned the entry, attempt and claim
    id. Only the first attempt to mark the record may paste; a forward the
    sweeper re-sent carries another attempt id and is refused. A record the
    sweeper already reverted, ended or never had takes no mark.

    :returns: Whether the record now carries this attempt's mark.
    """
    mark = f"{_NATIVE_CLAIMED_REASON_PREFIX}{attempt_id}"
    record = store.get(peer_id)
    if not _legacy_delivering(record, session_id):
        return False
    assert record is not None
    if _native_claimed(record.reason):
        return record.reason == mark
    if store.transition(
        peer_id,
        "delivering",
        mark,
        ("delivering",),
        expected_receiver_id=session_id,
        expected_reason=record.reason,
        exclude_reason_prefix=_NATIVE_CLAIMED_REASON_PREFIX,
    ):
        return True
    # An identical same-second rewrite can report no changed row.
    current = store.get(peer_id)
    return current is not None and current.state == "delivering" and current.reason == mark


def _legacy_delivering(record: SessionPeerMessage | None, session_id: str) -> bool:
    """A ``delivering`` record of this receiver without a native or SDK attempt."""
    return (
        record is not None
        and record.receiver_session_id == session_id
        and record.state == "delivering"
        and not (record.reason or "").startswith("deferred:")
        and _native_attempt_id(record.reason) is None
        and sdk_attempt(record.reason) is None
    )


class PeerSweeper:
    """Deliver due peer-message records and post idle-gated back-notices.

    Shaped like :class:`~omnigent.server.managed_sandbox_reaper.ManagedSandboxReaper`
    (``start``/``shutdown`` own one background task; ``_run`` loops on
    ``asyncio.sleep``), except ``start`` also takes the owning FastAPI app —
    delivery and notices post through a synthetic ``Request`` this sweeper
    builds itself (no inbound HTTP request drives a tick).
    """

    def __init__(
        self,
        *,
        peer_store: PeerMessageStore,
        conversation_store: ConversationStore,
        permission_store: PermissionStore | None,
        true_state: TrueStateFn,
        deliver: DeliverFn,
        post_event_impl: Callable[..., Awaitable[Any]],
        interval: float = _DEFAULT_INTERVAL_S,
        clock: Callable[[], int] = now_epoch,
        batch_limit: int = _DEFAULT_BATCH_LIMIT,
        sdk_capable: Callable[[Conversation], bool] = lambda _conv: False,
        enqueue_scheduled_lead_notices: Callable[[int], None] | None = None,
    ) -> None:
        """
        :param peer_store: Durable record store.
        :param conversation_store: Store for fresh sender/receiver reads —
            a due record only carries ids, never a session's live state.
        :param permission_store: Permission store, for owner resolution
            (``None`` in single-user local mode, where every resolution
            passes as ``None``).
        :param true_state: ``routes_peer._true_state`` — the D6/D7
            offline/not_ready/busy/idle gate, reused verbatim so delivery
            readiness and the notice idle-gate agree with the inline route.
        :param deliver: ``routes_peer._deliver`` — the shared envelope +
            post + outcome-mapping step the inline route also calls.
        :param post_event_impl: The raw events-post callable, for back-
            notices (no envelope, no native-ready probe — just a message).
        :param interval: Seconds between ticks.
        :param clock: Epoch-seconds clock, overridable for expiry tests.
        :param batch_limit: Max records per ``list_due`` page.
        """
        self._store = peer_store
        self._conversation_store = conversation_store
        self._permission_store = permission_store
        self._true_state = true_state
        self._deliver = deliver
        self._post_event_impl = post_event_impl
        self._interval = interval
        self._clock = clock
        self._batch_limit = batch_limit
        self._sdk_capable = sdk_capable
        self._enqueue_scheduled_lead_notices = enqueue_scheduled_lead_notices
        self._parked: dict[str, list[tuple[str | None, str]]] = {}
        self._flush_locks: dict[str, asyncio.Lock] = {}
        self._app: Any | None = None
        self._task: asyncio.Task[None] | None = None
        self._next_startup_check = 0

    @staticmethod
    def _dedupe_parked(entries: list[tuple[str | None, str]]) -> list[tuple[str | None, str]]:
        seen: set[str] = set()
        deduped: list[tuple[str | None, str]] = []
        for entry_peer_id, entry_line in entries:
            if entry_peer_id is not None:
                if entry_peer_id in seen:
                    continue
                seen.add(entry_peer_id)
            deduped.append((entry_peer_id, entry_line))
        return deduped

    async def notify_line(
        self,
        sender_session_id: str,
        line: str,
        *,
        app: Any | None = None,
        peer_id: str | None = None,
        flush: bool = True,
    ) -> bool:
        """Accept one line into the sender's parked notice queue.

        ``True`` means the sweeper accepted the line for idle-gated delivery.
        It does not mean a runner has observed the input yet. ``False`` means
        the sender is already gone and a caller may retire its own watch.
        """
        sender = await asyncio.to_thread(
            self._conversation_store.get_conversation, sender_session_id
        )
        if (
            sender is None
            or is_session_closed(sender.labels, sender.title)
            or sender.archived_at is not None
        ):
            # The closed sender can never take the notice: clear a durable
            # mark so a later restart does not replay it forever.
            if peer_id is not None:
                await asyncio.to_thread(self._store.claim_notice, peer_id)
            return False
        parked = self._parked.setdefault(sender.id, [])
        if peer_id is None or not any(existing_id == peer_id for existing_id, _ in parked):
            parked.append((peer_id, line))
        if flush:
            await self._maybe_flush(sender, app if app is not None else self._app)
        return True

    async def start(self, app: Any) -> None:
        """Reconcile crash-orphaned records, replay owed notices, start the loop."""
        if self._task is not None and not self._task.done():
            return
        self._app = app
        await self._reconcile_startup()
        await self._replay_owed_notices()
        self._task = asyncio.create_task(self._run(), name="peer-sweeper")

    async def shutdown(self) -> None:
        """Stop the loop and wait for cancellation to settle."""
        task = self._task
        self._task = None
        if task is None:
            return
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task

    async def notify(
        self,
        record: SessionPeerMessage,
        receiver_title: str | None,
        *,
        app: Any,
        flush: bool = True,
    ) -> None:
        """Park (and maybe flush) a back-notice for a route-driven transition.

        The action route's ``refuse`` calls this directly — it always has
        a live inbound ``request.app`` to pass, so it does not need
        :meth:`start` to have run first.
        """
        await self._notify_for(
            record, record.state, record.reason, receiver_title, app, flush=flush
        )

    async def _run(self) -> None:
        while True:
            try:
                await self._tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                _logger.exception("Peer sweeper tick failed; retrying later")
            await asyncio.sleep(self._interval)

    async def _tick(self) -> None:
        """One sweep: process due records, reconcile stale deliveries, flush notices."""
        assert self._app is not None, "PeerSweeper.start() must run before _tick()"
        now = self._clock()
        if self._enqueue_scheduled_lead_notices is not None:
            try:
                await asyncio.to_thread(self._enqueue_scheduled_lead_notices, now)
            except Exception:
                _logger.exception("Peer sweeper failed to admit scheduled run notices")
        try:
            due = await asyncio.to_thread(
                self._store.list_due, ("pending", "queued", "held"), self._batch_limit
            )
        except Exception:
            _logger.exception("Peer sweeper failed to list due records")
            due = []
        # Creation order keeps the per-pair FIFO rule from skipping newer
        # records on this pass (the store's own order is only a hint).
        due.sort(key=lambda record: (record.created_at, record.id))
        for record in due:
            try:
                await self._process_due(record, now)
            except Exception:
                _logger.exception("Peer sweeper failed to process record %s", record.id)
        await self._reconcile_stale_delivering(now)
        for sender_id in list(self._parked.keys()):
            if not self._parked.get(sender_id):
                continue
            try:
                sender = await asyncio.to_thread(
                    self._conversation_store.get_conversation, sender_id
                )
                if sender is not None:
                    await self._maybe_flush(sender, self._app)
            except Exception:
                _logger.exception("Peer sweeper failed to flush notices for sender %s", sender_id)

    async def _process_due(self, record: SessionPeerMessage, now: int) -> None:
        receiver = await asyncio.to_thread(
            self._conversation_store.get_conversation, record.receiver_session_id
        )
        receiver_title = receiver.title if receiver is not None else None
        if record.expires_at <= now:
            moved = await asyncio.to_thread(
                self._store.transition,
                record.id,
                "expired",
                None,
                (record.state,),
                notice=True,
                expected_receiver_id=record.receiver_session_id,
                expected_reason=record.reason,
            )
            if moved:
                await self._notify_for(record, "expired", None, receiver_title, self._app)
            return
        if (
            receiver is None
            or is_session_closed(receiver.labels, receiver.title)
            or receiver.archived_at is not None
        ):
            moved = await asyncio.to_thread(
                self._store.transition,
                record.id,
                "failed",
                "closed",
                (record.state,),
                notice=True,
                expected_receiver_id=record.receiver_session_id,
                expected_reason=record.reason,
            )
            if moved:
                await self._notify_for(record, "failed", "closed", receiver_title, self._app)
            return
        sender = await asyncio.to_thread(
            self._conversation_store.get_conversation, record.sender_session_id
        )
        refusal: str | None = "closed"
        if sender is not None:
            decision, _ = await asyncio.to_thread(
                evaluate_peer_send,
                sender,
                receiver,
                self._conversation_store,
                self._permission_store,
                getattr(getattr(self._app, "state", None), "user_preferences_store", None),
                self._store,
                now=now,
                in_reply_to=record.in_reply_to,
            )
            refusal = decision.refusal
        if refusal:
            terminal = "refused_by_user" if refusal == "receiver_refuses" else "failed"
            moved = await asyncio.to_thread(
                self._store.transition,
                record.id,
                terminal,
                refusal,
                (record.state,),
                expected_receiver_id=record.receiver_session_id,
                expected_reason=record.reason,
                notice=True,
            )
            if moved:
                await self._notify_for(record, terminal, refusal, receiver_title, self._app)
            return
        if (
            record.state in ("pending", "queued")
            and not _released_peer_reason(record.reason)
            and (receiver.labels or {}).get(_PEER_INBOUND_LABEL) == _PEER_INBOUND_HOLD
        ):
            # The receiver switched to hold after the send queued: hold it
            # like the inline path would have, without a notice. A record
            # the user explicitly released carries the released marker and
            # must deliver despite the still-held receiver policy.
            await asyncio.to_thread(
                self._store.transition,
                record.id,
                "held",
                None,
                (record.state,),
                expected_receiver_id=receiver.id,
                expected_reason=record.reason,
            )
            return
        if record.state == "held":
            # Held records only expire (above) or get released by the
            # action route (held -> pending); the sweeper never delivers
            # one on its own.
            return
        if record.not_before is not None and record.not_before > now:
            # A rate-delayed record waits for its slot; expiry, closed,
            # refusal and owner checks above still ran first.
            return
        if await asyncio.to_thread(
            has_older_undelivered,
            self._store,
            record.sender_session_id,
            record.receiver_session_id,
            record.created_at,
            record.id,
        ):
            # Per-pair FIFO: this sender's earlier undelivered record must
            # reach the receiver first; a later tick delivers this one.
            return
        # Captured before the CAS below: some store implementations hand
        # back the same mutable row on every read, so ``record.state``
        # itself can flip to ``delivering`` as a side effect of that CAS.
        origin_state = record.state
        queue_only = _is_queue_next_turn_reason(record.reason)
        allowed_states = ("idle",) if queue_only else ("idle", "steerable")
        sdk_capable = self._sdk_capable(receiver)
        if sdk_attempt(record.reason) is not None and not sdk_capable:
            # A receipt-controlled attempt must never fall back to legacy delivery.
            return
        attempt_reason = _PEER_RELEASED_REASON if _released_peer_reason(record.reason) else None
        if sdk_capable:
            attempt_reason = sdk_attempt_reason(
                secrets.token_hex(16),
                "wait",
                released=_released_peer_reason(record.reason),
                delivery="queue" if queue_only else None,
            )
        elif _needs_native_peer_receipt(receiver):
            prefix = f"{_PEER_RELEASED_REASON}:" if _released_peer_reason(record.reason) else ""
            attempt_reason = f"{prefix}{_NATIVE_ATTEMPT_REASON_PREFIX}{secrets.token_hex(16)}"
        state, _runner_online = await self._true_state(receiver, receiver=True)
        if state not in allowed_states:
            return
        moved = await asyncio.to_thread(
            self._store.claim_oldest,
            record.id,
            attempt_reason,
            (origin_state,),
            exclude_reason_prefix=_NATIVE_CLAIMED_REASON_PREFIX,
            expected_receiver_id=receiver.id,
            expected_reason=record.reason,
        )
        if not moved:
            # Lost the CAS race — another tick (or the inline route) already
            # claimed this record.
            return
        attempt_reason = attempt_reason or record.reason
        sender = await asyncio.to_thread(
            self._conversation_store.get_conversation, record.sender_session_id
        )
        if sender is None:
            await asyncio.to_thread(
                self._store.transition,
                record.id,
                "failed",
                "closed",
                ("delivering",),
                expected_reason=attempt_reason,
            )
            return
        # Re-check immediately before delivering: the CAS above awaited a
        # store write, during which a turn can start concurrently or a
        # dialog can open. Idle and steerable deliver; anything else
        # abandons this attempt for a later tick (a dialog / approval or a
        # non-steerable harness must not be interrupted mid-turn).
        recheck_state, _recheck_runner_online = await self._true_state(receiver, receiver=True)
        if recheck_state not in allowed_states:
            await self._revert_delivering(
                record,
                origin_state,
                "busy_recheck",
                expected_reason=attempt_reason,
                queue_only=queue_only,
            )
            return
        request = self._synthetic_request(receiver.id, self._app)
        receiver_owner = effective_owner_id(
            receiver, self._conversation_store, self._permission_store
        )
        try:
            sdk_identity = sdk_attempt(attempt_reason)
            deliver_kwargs: dict[str, Any] = {
                "attempt_id": (
                    sdk_identity[0]
                    if sdk_identity is not None
                    else _native_attempt_id(attempt_reason)
                ),
                "expected_reason": attempt_reason,
                "acting_user_id": receiver_owner,
            }
            if queue_only:
                deliver_kwargs["delivery_mode"] = "queue"
            result_state, reason = await self._deliver(
                request,
                sender,
                receiver,
                record.ref,
                record.id,
                record.text,
                **deliver_kwargs,
            )
        except Exception:
            # ``_deliver`` already maps its own expected failures to a
            # reason; anything reaching here is unexpected.
            _logger.exception("Peer sweeper delivery raised for record %s", record.id)
            result_state, reason = "failed", "not_ready"
        if result_state == "failed":
            # A definite failure (offline: nothing was forwarded) is not the
            # sweeper's call to end the record — the sender chose to wait.
            # Revert to the state it came from so the next tick retries;
            # only the closed check above ends a record from here.
            await self._revert_delivering(
                record,
                origin_state,
                reason or "not_ready",
                expected_reason=attempt_reason,
                queue_only=queue_only,
            )
            return
        if result_state == "rejected":
            moved = await asyncio.to_thread(
                self._store.transition,
                record.id,
                "failed",
                reason,
                ("delivering",),
                expected_reason=attempt_reason,
                notice=True,
            )
            if moved:
                await self._notify_for(record, "failed", reason, receiver_title, self._app)
            return
        if result_state == "uncertain":
            # The runner may have accepted the input despite the lost/absent
            # confirmation (a lost native forward) — a blind retry would
            # double-deliver. Leave
            # the record in `delivering`; `_reconcile_stale_delivering`
            # settles it once the grace elapses by searching the receiver's
            # transcript for this record's `msg=` marker.
            _logger.warning(
                "Peer delivery uncertain for record %s (%s); leaving "
                "delivering for reconciliation",
                record.id,
                reason,
            )
            return
        await asyncio.to_thread(
            self._store.transition,
            record.id,
            result_state,
            reason,
            ("delivering",),
            expected_reason=attempt_reason,
            expected_receiver_id=receiver.id,
            accepted=result_state == "delivered" and reason is None,
        )

    async def _revert_delivering(
        self,
        record: SessionPeerMessage,
        origin_state: str,
        reason: str,
        *,
        expected_reason: str | None = None,
        queue_only: bool = False,
    ) -> None:
        """Abandon a claimed ``delivering`` record without a terminal state.

        Reverts to ``origin_state`` (the state the record came from,
        captured before the CAS to ``delivering``) so the next tick
        retries; posts no notice, since nothing terminal happened yet from
        the sender's point of view. A record carrying the user's release
        marker keeps it: the store leaves the reason unchanged when passed
        ``None``, and overwriting it with the revert cause would make the
        next sweep re-hold a message the user explicitly released.
        """
        released = _released_peer_reason(record.reason)
        if queue_only:
            revert_reason = (
                f"{_PEER_RELEASED_REASON}:{_PEER_QUEUE_NEXT_TURN_REASON}"
                if released
                else _PEER_QUEUE_NEXT_TURN_REASON
            )
        elif released:
            revert_reason = _PEER_RELEASED_REASON
        else:
            revert_reason = reason
        await asyncio.to_thread(
            self._store.transition,
            record.id,
            origin_state,
            revert_reason,
            ("delivering",),
            expected_reason=expected_reason,
            exclude_reason_prefix=_NATIVE_CLAIMED_REASON_PREFIX,
        )
        _logger.warning(
            "Peer sweeper reverted delivering record %s to %s (%s)",
            record.id,
            origin_state,
            reason,
        )

    async def _notify_for(
        self,
        record: SessionPeerMessage,
        state: str,
        reason: str | None,
        receiver_title: str | None,
        app: Any,
        *,
        flush: bool = True,
    ) -> None:
        line = format_peer_back_notice(
            peer_id=record.id,
            receiver_session_id=record.receiver_session_id,
            receiver_title=receiver_title,
            state=state,
            reason=reason,
        )
        await self.notify_line(
            record.sender_session_id, line, app=app, peer_id=record.id, flush=flush
        )

    async def _maybe_flush(self, sender: Conversation, app: Any) -> None:
        if not self._parked.get(sender.id):
            return
        lock = self._flush_locks.setdefault(sender.id, asyncio.Lock())
        async with lock:
            # Take the parked entries out of the map before any await, so a
            # concurrent flush attempt (the tick's own pass racing the
            # action route's direct ``notify()``) sees an empty slot and
            # bails at the top instead of posting the same lines twice; a
            # notice that parks while we're mid-flush lands in the fresh
            # list this leaves behind, not the one we're about to post.
            entries = self._parked.get(sender.id)
            if not entries:
                return
            self._parked[sender.id] = []
            claimed: list[str] = []
            # Everything from here through a successful post is wrapped: an
            # exception anywhere in this window (the fresh conversation read
            # in `_true_state`, the owner walk, or the post itself) must not
            # drop the parked lines, so restore is a single `except` rather
            # than only covering the post call.
            try:
                if (
                    is_session_closed(sender.labels, sender.title)
                    or sender.archived_at is not None
                ):
                    # The closed sender can never take these lines; clear the
                    # durable marks so a restart does not replay them forever.
                    for peer_id, _line in entries:
                        if peer_id is not None:
                            claimed.append(peer_id)
                            await asyncio.to_thread(self._store.claim_notice, peer_id)
                    return
                state, _runner_online = await self._true_state(sender)
                if state not in ("idle", "steerable"):
                    self._parked[sender.id] = self._dedupe_parked(
                        entries + self._parked.get(sender.id, [])
                    )
                    return
                # Claim each record's owed mark before posting: a False claim
                # means another process (or an earlier flush) already posted
                # it, so this copy is dropped rather than duplicated.
                remaining: list[tuple[str | None, str]] = []
                for peer_id, line in entries:
                    if peer_id is None:
                        remaining.append((peer_id, line))
                    elif await asyncio.to_thread(self._store.claim_notice, peer_id):
                        claimed.append(peer_id)
                        remaining.append((peer_id, line))
                if not remaining:
                    return
                joined = "\n".join(line for _peer_id, line in remaining)
                request = self._synthetic_request(sender.id, app, runtime_notice=True)
                sender_owner = effective_owner_id(
                    sender, self._conversation_store, self._permission_store
                )
                await self._post_event_impl(
                    request,
                    sender.id,
                    SessionEventInput(
                        type="message",
                        data={"role": "user", "content": [{"type": "input_text", "text": joined}]},
                    ),
                    acting_user_id=sender_owner,
                )
            except asyncio.CancelledError:
                await self._restore_claimed(claimed)
                self._parked[sender.id] = self._dedupe_parked(
                    entries + self._parked.get(sender.id, [])
                )
                raise
            except Exception:
                _logger.exception("Peer sweeper failed to flush notices for sender %s", sender.id)
                # Restore (old lines first) for a later attempt rather than
                # silently dropping the notice.
                await self._restore_claimed(claimed)
                self._parked[sender.id] = self._dedupe_parked(
                    entries + self._parked.get(sender.id, [])
                )

    async def _restore_claimed(self, claimed: list[str]) -> None:
        """Best-effort restore of owed marks whose posts never happened."""
        for peer_id in claimed:
            try:
                await asyncio.to_thread(self._store.set_notice_owed, peer_id, self._clock())
            except Exception:
                _logger.exception(
                    "Peer sweeper failed to restore owed notice for record %s", peer_id
                )

    async def _replay_owed_notices(self) -> None:
        """Re-park durable back-notices left unposted by a previous run."""
        try:
            records = await asyncio.to_thread(self._store.list_notice_owed)
        except Exception:
            _logger.exception("Peer sweeper failed to list owed notices")
            return
        for record in records:
            try:
                receiver = await asyncio.to_thread(
                    self._conversation_store.get_conversation, record.receiver_session_id
                )
                await self._notify_for(
                    record,
                    record.state,
                    record.reason,
                    receiver.title if receiver is not None else None,
                    self._app,
                )
            except Exception:
                _logger.exception(
                    "Peer sweeper failed to replay owed notice for record %s", record.id
                )

    @staticmethod
    def _synthetic_request(session_id: str, app: Any, *, runtime_notice: bool = False) -> Request:
        """Build the one synthetic ``Request`` the events path needs.

        No inbound HTTP request drives a sweeper tick or a route-triggered
        notify past its own handler, so this stands in for it — ``app`` is
        the only piece the events path actually reads off the request.
        """
        return Request(
            {
                "type": "http",
                "method": "POST",
                "path": f"/v1/sessions/{session_id}/events",
                "headers": [],
                "query_string": b"",
                "app": app,
                "scheme": "http",
                "root_path": "",
                "client": None,
                "server": None,
                "state": {"runtime_notice": runtime_notice},
            }
        )

    async def _reconcile_startup(self) -> None:
        """Reconcile ``delivering`` records left behind by a crash, at boot."""
        await self._reconcile_stale_delivering(self._clock())

    async def _reconcile_stale_delivering(self, now: int) -> None:
        """Reconcile ``delivering`` records whose last write is past the grace.

        Called at startup and from every tick. A record younger than
        ``_RECONCILE_GRACE_S`` is left alone — native acceptance precedes
        transcript mirroring, so reconciling it this soon would risk a
        duplicate resend of a delivery that actually succeeded; it ages
        into a later tick's pass once the grace elapses.
        """
        limit = self._batch_limit
        seen: set[str] = set()
        held = 0
        check_startup = now >= self._next_startup_check
        while True:
            try:
                records = await asyncio.to_thread(self._store.list_due, ("delivering",), limit)
            except Exception:
                _logger.exception("Peer sweeper failed to list delivering records")
                return
            for record in records:
                if record.id in seen:
                    continue
                seen.add(record.id)
                if pending_inputs.holds_peer_message(record.receiver_session_id, record.id):
                    # The receiver's runner still holds this copy and delivers it
                    # once the terminal can take it; a resend would paste it twice.
                    held += 1
                    continue
                age_from = (
                    record.updated_at if record.updated_at is not None else record.created_at
                )
                startup = (record.reason or "").startswith(DEFERRED_STARTUP)
                if startup and not check_startup and record.expires_at > now:
                    continue
                if (
                    now - age_from < _RECONCILE_GRACE_S
                    and _native_attempt_id(record.reason) is None
                    and not startup
                ):
                    continue
                try:
                    if startup and await self._recover_cancelled_startup(record):
                        continue
                    await self._reconcile_one(record, now, age_from=age_from)
                except Exception:
                    _logger.exception(
                        "Peer sweeper reconciliation failed for record %s", record.id
                    )
            # Held records never expire, so they must not use up the page.
            if len(records) < limit or limit >= self._batch_limit + held:
                if check_startup:
                    self._next_startup_check = now + _RECONCILE_GRACE_S
                return
            limit = self._batch_limit + held

    async def _recover_cancelled_startup(self, record: SessionPeerMessage) -> bool:
        """Reconcile a missing/failed saved input without ever dispatching its text."""
        assert record.reason is not None
        input_id = record.reason.removeprefix(DEFERRED_STARTUP)
        receiver_id = record.receiver_session_id
        item = await asyncio.to_thread(self._conversation_store.get_item, receiver_id, input_id)
        if item is not None and (
            item.response_id != PENDING_INPUT_RESPONSE_ID or item.status != "failed"
        ):
            return False
        won = await asyncio.to_thread(
            settle_deferred_input,
            self._store,
            self._conversation_store,
            receiver_id,
            record.id,
            input_id,
            record.reason,
        )
        if won:
            receiver = await asyncio.to_thread(
                self._conversation_store.get_conversation, receiver_id
            )
            await self._notify_for(
                record,
                "failed",
                "cancelled",
                receiver.title if receiver is not None else None,
                self._app,
                flush=False,
            )
        # A fence or a competing receipt can own the disposition even after expiry.
        return True

    async def _reconcile_one(
        self, record: SessionPeerMessage, now: int, *, age_from: int | None = None
    ) -> None:
        if (record.reason or "").startswith("deferred:"):
            # A startup or discussion queue owns dispatch until it returns this exact input.
            if record.expires_at <= now:
                await asyncio.to_thread(
                    self._store.transition,
                    record.id,
                    "expired",
                    None,
                    ("delivering",),
                    expected_receiver_id=record.receiver_session_id,
                    expected_reason=record.reason,
                    notice=True,
                )
            return
        sdk = sdk_attempt(record.reason)
        if sdk is not None:
            attempt_id, phase = sdk
            if record.expires_at <= now:
                moved = await asyncio.to_thread(
                    self._store.transition,
                    record.id,
                    "expired",
                    None,
                    ("delivering",),
                    expected_reason=record.reason,
                    notice=True,
                )
                if moved:
                    receiver = await asyncio.to_thread(
                        self._conversation_store.get_conversation, record.receiver_session_id
                    )
                    await self._notify_for(
                        record, "expired", None, receiver.title if receiver else None, self._app
                    )
            elif phase == "wait" and (age_from is None or now - age_from >= _RECONCILE_GRACE_S):
                from omnigent.sdk_peer_delivery import sdk_attempt_delivery

                await asyncio.to_thread(
                    self._store.transition,
                    record.id,
                    "delivering",
                    sdk_attempt_reason(
                        attempt_id,
                        "unknown",
                        released=_released_peer_reason(record.reason),
                        delivery=sdk_attempt_delivery(record.reason),
                    ),
                    ("delivering",),
                    expected_reason=record.reason,
                )
            # An AP-side envelope exists before SDK submission and is not a receipt.
            return
        attempt_id = _native_attempt_id(record.reason)
        native_attempt = attempt_id is not None
        receipt_required = native_attempt or _native_claimed(record.reason)
        limit = 5
        while True:
            matches = await asyncio.to_thread(
                self._conversation_store.search_visible_items_literal,
                record.receiver_session_id,
                f"msg={record.id}",
                limit,
            )
            if any(
                _bound_mirror(match, record)
                if receipt_required
                else _is_record_marker(match, record.id)
                and getattr(match, "status", None) != "failed"
                for match in matches
            ):
                break
            # Page past failed rows and quotes until a short page ends the search.
            if len(matches) < limit:
                matches = []
                break
            limit *= 2
        if matches:
            await asyncio.to_thread(
                self._store.transition,
                record.id,
                "delivered",
                None,
                ("delivering",),
                expected_receiver_id=record.receiver_session_id,
                expected_reason=record.reason,
                accepted=receipt_required,
            )
            return
        if native_attempt:
            assert attempt_id is not None
            refusal_id = uuid.uuid5(
                uuid.NAMESPACE_URL,
                f"codex-native-refusal:{record.receiver_session_id}:{attempt_id}",
            ).hex
            refusal = await asyncio.to_thread(
                self._conversation_store.get_item, record.receiver_session_id, refusal_id
            )
            if (
                refusal is not None
                and refusal.type == "error"
                and isinstance(refusal.data, ErrorData)
            ):
                await asyncio.to_thread(
                    self._store.transition,
                    record.id,
                    "queued",
                    _PEER_RELEASED_REASON
                    if _released_peer_reason(record.reason)
                    else "native_refused",
                    ("delivering",),
                    expected_reason=record.reason,
                )
                return
        if record.expires_at <= now:
            # Past its deadline with no marker: end the record instead of
            # granting another grace window, which would postpone expiry
            # indefinitely across repeated uncertain deliveries.
            moved = await asyncio.to_thread(
                self._store.transition,
                record.id,
                "expired",
                None,
                ("delivering",),
                expected_reason=record.reason if native_attempt else None,
                notice=True,
            )
            if moved:
                receiver = await asyncio.to_thread(
                    self._conversation_store.get_conversation, record.receiver_session_id
                )
                await self._notify_for(
                    record,
                    "expired",
                    None,
                    receiver.title if receiver is not None else None,
                    self._app,
                )
            return
        if native_attempt:
            # The terminal may still accept the queued prompt after the
            # runner reply. Only a native transcript proves acceptance.
            return
        if age_from is not None and now - age_from < _RECONCILE_GRACE_S:
            return
        receiver = await asyncio.to_thread(
            self._conversation_store.get_conversation, record.receiver_session_id
        )
        if (
            receiver is not None
            and _session_status_from_cache(receiver.id, receiver.live_status) == "running"
        ):
            # A prompt queued in a running Claude turn reaches the
            # transcript only at the next tool boundary; reverting now
            # would re-send a copy still on its way. Expiry above still
            # ends the record.
            return
        if _native_claimed(record.reason):
            # The runner may have pasted this copy and Claude may have run it;
            # a resend could run it twice, so it ends here unconfirmed.
            moved = await asyncio.to_thread(
                self._store.transition,
                record.id,
                "failed",
                "delivery_uncertain",
                ("delivering",),
                expected_reason=record.reason,
                notice=True,
            )
            if moved:
                await self._notify_for(
                    record,
                    "failed",
                    "delivery_uncertain",
                    receiver.title if receiver is not None else None,
                    self._app,
                )
            return
        # A claim landing after this record was read keeps it from resending.
        await asyncio.to_thread(
            self._store.transition,
            record.id,
            "pending",
            None,
            ("delivering",),
            exclude_reason_prefix=_NATIVE_CLAIMED_REASON_PREFIX,
        )


__all__ = ["PeerSweeper", "mark_peer_copy_claimed", "settle_from_mirrored_envelope"]
