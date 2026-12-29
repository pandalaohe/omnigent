"""Accept startup messages into conversation history and recover them on the host's replica."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import re
import time
import weakref
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal
from uuid import NAMESPACE_URL, uuid4, uuid5

from starlette.datastructures import Headers

from omnigent.db.db_models import current_workspace_id
from omnigent.entities.conversation import (
    Conversation,
    ConversationItem,
    ErrorData,
    MessageData,
    NewConversationItem,
    PeerInputOrigin,
    SlashCommandData,
    StartupInputOptions,
)
from omnigent.errors import ErrorCode, OmnigentError, StaleCursorError
from omnigent.inner._subprocess_lifecycle import to_thread_joined
from omnigent.runtime import pending_inputs
from omnigent.server.annotation_batch import AnnotationFailure
from omnigent.server.host_registry import HostConnection, HostRegistry
from omnigent.server.peer_input import settle_cancelled_peer_inputs
from omnigent.server.permissions import ProjectSessionAccess, project_session_access_scope
from omnigent.server.quota_resume import AUTOMATIC as QUOTA_RESUME_AUTOMATIC
from omnigent.server.scheduled.telemetry import (
    current_fire_stage,
    current_scheduled_run,
    log_delivery,
    log_prompt_sent,
    scheduled_run_scope,
    start_fire_stage,
)
from omnigent.server.schemas import SessionEventInput, SessionStartupInput
from omnigent.stores.conversation_store import (
    PENDING_INPUT_RESPONSE_ID,
    STARTUP_LABEL,
    ConversationNotFoundError,
    ConversationStore,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.host_store import host_is_live

if TYPE_CHECKING:
    from omnigent.stores.peer_message_store import PeerMessageStore

_logger = logging.getLogger(__name__)
# Terminal startup state of a launch withdrawn before it ran (a refused or
# superseded move). Nothing queues behind it, and an input admitted just before
# it was set settles itself when it sees it.
STARTUP_WITHDRAWN = "withdrawn"
# The move claim a startup was withdrawn or failed under. A move settles while
# it still holds the session, so a message held for it can be saved after; this
# tells that message the startup is settled, while a later move's claim, held
# before that move marks its own startup pending, isn't taken for it.
STARTUP_SETTLED_BY_LABEL = "omnigent.startup.settled_by"
STARTUP_WITHDRAWN_MOVE_PREFIX = "omnigent.startup.withdrawn_move."
_WITHDRAWN_INPUT_NOTE = (
    "The message wasn't sent: the sandbox launch it was waiting for was withdrawn. Send it again."
)
_FAILED_INPUT_NOTE = (
    "The message could not be delivered: the sandbox it was waiting for failed to launch."
)
# How long a submitted native input waits for its transcript echo before it stops
# holding back the messages behind it. The CLI can take a message without ever
# recording it (e.g. a slash command Claude Code answers only in its TUI), and then
# no echo comes. Matches the in-memory pending-input TTL.
_RECEIPT_TIMEOUT_S = 600.0
_UNCONFIRMED_INPUT_NOTE = (
    "The agent never confirmed it received this message. Check the terminal; "
    "if the agent didn't act on it, send it again."
)
# How many transcript items on each side of an undelivered input its snapshot names.
# Not every item renders, so clients place the message next to the nearest one they show.
_NEIGHBOR_ITEM_LIMIT = 20


def _settled_startup(conv: Conversation) -> str | None:
    """
    The terminal state a message saved now must settle with, if any.

    A withdrawn startup, or one a move failed, unless a later move has taken the
    session since. A create's failed launch is left to its own handling.
    """
    from omnigent.server.managed_hosts import is_move_claim

    state = conv.labels.get(STARTUP_LABEL)
    settled_by = conv.labels.get(STARTUP_SETTLED_BY_LABEL)
    if state == STARTUP_WITHDRAWN or (state == "failed" and settled_by is not None):
        if not is_move_claim(conv.runner_id) or conv.runner_id == settled_by:
            return state
    return None


def saved_startup_options(item: ConversationItem) -> StartupInputOptions | None:
    """Read the options that replay honors for a saved startup input."""
    return (
        item.data.startup_options
        if isinstance(item.data, (MessageData, SlashCommandData))
        else None
    )


def automatic_kind(item: ConversationItem) -> str | None:
    """What sent a saved input nobody typed, e.g. ``"ticket_update"``, or ``None``."""
    options = saved_startup_options(item)
    return options.automatic if options is not None else None


def initial_input_id(session_id: str) -> str:
    """Stable identity for a create request's first input."""
    return uuid5(NAMESPACE_URL, f"initial-input:{session_id}").hex


def _managed_move_attempt(runner_id: str | None) -> str | None:
    from omnigent.server.managed_hosts import is_move_claim

    if runner_id is None or not is_move_claim(runner_id):
        return None
    return hashlib.sha256(runner_id.encode()).hexdigest()


def withdrawn_move_input(conv: Conversation, item: ConversationItem) -> bool:
    options = getattr(item.data, "startup_options", None)
    attempt = options.managed_move_attempt if options is not None else None
    return attempt is not None and STARTUP_WITHDRAWN_MOVE_PREFIX + attempt in conv.labels


def input_content(item: ConversationItem) -> list[dict[str, Any]]:
    """Render a saved message or skill invocation as a pending bubble."""
    data = item.data.model_dump()
    if item.type == "slash_command":
        return [
            {"type": "input_text", "text": f"/{data['name']} {data.get('arguments', '')}".strip()}
        ]
    return data.get("content", [])


async def restore_pending_inputs(
    store: ConversationStore, session_id: str, *, annotation_only: bool = False
) -> list[list[dict[str, Any]]]:
    """Restore receipt matching and the text of still-unresolved expired sends."""
    if annotation_only and not isinstance(store, SqlAlchemyConversationStore):
        return []
    expired = []
    for item in await asyncio.to_thread(store.list_pending_inputs, session_id):
        if annotation_only and (
            not isinstance(store, SqlAlchemyConversationStore)
            or await asyncio.to_thread(store.annotation_receipt_for_item, session_id, item.id)
            is None
        ):
            continue
        options = (
            item.data.startup_options
            if isinstance(item.data, (MessageData, SlashCommandData))
            else None
        )
        if (
            item.status == "failed"
            and options is not None
            and options.receipt_deadline is not None
        ):
            expired.append(input_content(item))
        if (
            item.status == "incomplete"
            and pending_inputs.pending_id_for_stable_id(session_id, item.id) is None
        ):
            pending_id = pending_inputs.record(
                session_id,
                input_content(item),
                stable_id=item.id,
                created_by=item.created_by,
                origin=item.data.origin if isinstance(item.data, MessageData) else None,
                background_titles_enabled=bool(options and options.background_titles_enabled),
                notice_item=bool(options and options.notice_item),
            )
            conv = await asyncio.to_thread(store.get_conversation, session_id)
            if conv is not None and conv.labels.get(STARTUP_LABEL) == "cancelled":
                pending_inputs.mark_interrupted(session_id, [pending_id])
    return expired


@dataclass
class StartupInputContext:
    """The accepted sender's identity, independent of the browser's lifetime."""

    app: Any
    headers: Headers
    user_id: str | None
    input_id: str
    submitted: bool = False
    forward_started: bool = False
    forward_rejected: bool = False
    recovery_id: str | None = None
    recovery_deadline: float | None = None
    receipt_deadline: float | None = None
    # Notice provenance the event route accepted with the saved input.
    runtime_notice: bool = False
    notice_item: bool = False
    notice_turn: bool = False
    quota_resume: bool = False
    peer_producer: bool = False
    peer_origin: PeerInputOrigin | None = None

    async def is_disconnected(self) -> bool:
        return False

    async def claim(
        self, store: ConversationStore, session_id: str, *, wait_for_receipt: bool = False
    ) -> bool:
        # A submitted native input is never replayed without its transcript receipt.
        live = await asyncio.to_thread(store.get_conversation, session_id)
        if live is None or live.archived:
            return False
        expected_labels = None
        quota_label = None
        if self.quota_resume:
            from omnigent.server.quota_resume import LABEL, reserve_input

            quota_label = await reserve_input(self.app, store, live, self.input_id, self.user_id)
            if quota_label is None:
                return False
            expected_labels = {LABEL: quota_label}
        if self.recovery_id is not None:
            from omnigent.server.host_load_queue import LABEL as LOAD_LABEL
            from omnigent.server.routes._sessions.common import _RUNNER_FORWARD_TIMEOUT
            from omnigent.server.session_choice import SLOT_LABEL
            from omnigent.server.turn_recovery import (
                RECOVERY_DEADLINE_LABEL,
                RECOVERY_INPUT_LABEL,
                recovery_allowed,
            )

            if live.labels.get(
                RECOVERY_INPUT_LABEL
            ) != self.recovery_id or not await recovery_allowed(store, live):
                return False
            expected_labels = {
                RECOVERY_INPUT_LABEL: self.recovery_id,
                LOAD_LABEL: live.labels.get(LOAD_LABEL),
                SLOT_LABEL: live.labels.get(SLOT_LABEL),
            }
            self.recovery_deadline = time.time() + _RUNNER_FORWARD_TIMEOUT.read
            await asyncio.to_thread(
                store.set_labels,
                session_id,
                {RECOVERY_DEADLINE_LABEL: str(self.recovery_deadline)},
            )
        start_fire_stage("input_claim", session_id=session_id)
        if wait_for_receipt and self.recovery_id is None:
            self.receipt_deadline = time.time() + _RECEIPT_TIMEOUT_S
        self.submitted = await to_thread_joined(
            store.transition_pending_input,
            session_id,
            self.input_id,
            expected="in_progress",
            status="incomplete",
            receipt_deadline=self.receipt_deadline,
            expected_labels=expected_labels,
        )
        if self.submitted:
            if quota_label is not None:
                from omnigent.server.quota_resume import QuotaCut, clear_active

                cut = QuotaCut.read(quota_label)
                assert cut is not None
                await clear_active(store, session_id, cut)
            start_fire_stage("prompt_send", session_id=session_id)
        return self.submitted


StartupDispatch = Callable[
    [StartupInputContext, str, SessionEventInput],
    Coroutine[Any, Any, dict[str, bool | str | None]],
]


_services: weakref.WeakSet[ManagedStartupInputs] = weakref.WeakSet()


def wake_startup_worker(host_id: str) -> None:
    """Prompt a running host worker to look for the next saved input now."""
    key = (current_workspace_id(), host_id)
    for service in list(_services):
        entry = service._workers.get(key)
        if entry is not None and not entry[1].done():
            entry[2].set()


def wake_session_drain(session_id: str) -> bool:
    """Prompt a running per-session drain to look for the next saved input now."""
    key = (current_workspace_id(), session_id)
    woke = False
    for service in list(_services):
        drain = service._drains.get(key)
        if drain is not None and not drain[0].done():
            drain[1].set()
            woke = True
    return woke


def session_inputs(app: Any) -> ManagedStartupInputs | None:
    """The queue for existing sessions, including deployments without managed launches."""
    return getattr(app.state, "session_inputs", None) or getattr(app.state, "startup_inputs", None)


async def deliver_turn(
    app: Any,
    inputs: ManagedStartupInputs,
    conv: Conversation,
    text: str,
    *,
    user_id: str | None,
    stable_id: str,
    automatic: str | None = None,
) -> bool | None:
    """Save *text* as the session's next user turn and start delivering it.

    Nothing is saved unless this server can deliver it now. A retry with the same
    *stable_id*, 32 lowercase hex characters, finds the turn saved before rather than
    adding another.

    :returns: Whether the turn will be delivered, or ``None`` to retry on its owning replica.
    """
    event = SessionEventInput(
        type="message",
        data={
            "role": "user",
            "stable_id": stable_id,
            "content": [{"type": "input_text", "text": text}],
        },
    )
    disc_store = getattr(app.state, "discussion_store", None)
    if disc_store is not None:
        from omnigent.server.discussions.focus import hold_direct_dispatch_if_focused
        from omnigent.server.discussions.types import HeldProducerKind

        held = await asyncio.to_thread(
            hold_direct_dispatch_if_focused,
            discussion_store=disc_store,
            session_id=conv.id,
            body=event,
            producer_kind=HeldProducerKind.RUNTIME_NOTICE,
            acting_user_id=user_id,
            input_id=stable_id,
            cancel_generation=conv.cancel_generation,
        )
        if held is not None:
            return True
    if not inputs.drains_here(app, conv):
        if conv.archived or conv.agent_id is None:
            return False
        saved = await asyncio.to_thread(inputs.conversations.get_item, conv.id, stable_id)
        if saved is not None and saved.response_id != PENDING_INPUT_RESPONSE_ID:
            return True
        return None
    try:
        await inputs.enqueue(
            conv.id, event, user_id=user_id, headers=Headers(), first=False, automatic=automatic
        )
    except OmnigentError as exc:
        # The id names a turn saved by an earlier try, before its text changed.
        if exc.code != ErrorCode.CONFLICT:
            raise
    return True if await inputs.deliver_pending(app, conv.id) else None


class ManagedStartupInputs:
    """Recover pending conversation items on the replica connected to their host."""

    def __init__(
        self,
        conversations: ConversationStore,
        hosts: HostRegistry,
        *,
        peer_message_store: PeerMessageStore | None = None,
        app: Any = None,
    ) -> None:
        self.conversations = conversations
        self.hosts = hosts
        self.peer_message_store = peer_message_store
        self._app: Any = app
        _services.add(self)
        self.dispatch: StartupDispatch | None = None
        self.on_saved: Callable[[str, str], Awaitable[None]] | None = None
        self.cancel_attempt: Callable[[str], Awaitable[bool]] | None = None
        self._workers: dict[
            tuple[int, str], tuple[HostConnection, asyncio.Task[None], asyncio.Event]
        ] = {}
        self._runner_workers: dict[tuple[int, str], tuple[Any, asyncio.Task[None]]] = {}
        self._deliveries: dict[tuple[int, str], asyncio.Task[Any]] = {}
        self._receipt_watches: dict[tuple[int, str, str], asyncio.Task[None]] = {}
        # Sessions without a managed host, each drained by its own task while it has inputs.
        self._drains: dict[tuple[int, str], tuple[asyncio.Task[None], asyncio.Event]] = {}
        #: The session access the server's projects confer. Saved inputs are delivered
        #: with it, as requests are, since their senders may be projects' members.
        self.session_access: ProjectSessionAccess | None = None
        self._session_barriers: weakref.WeakValueDictionary[tuple[int, str], asyncio.Lock] = (
            weakref.WeakValueDictionary()
        )

    def session_barrier(self, session_id: str) -> asyncio.Lock:
        """Fence normal sends behind release's final drain on this server replica."""
        key = (current_workspace_id(), session_id)
        lock = self._session_barriers.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._session_barriers[key] = lock
        return lock

    async def dispatch_annotation(
        self,
        app: Any,
        session_id: str,
        item_id: str,
        user_id: str,
        grant_id: str,
        generation: str,
        batch_id: str,
        *,
        target_live: Callable[[str], bool],
        explicit_retry: bool = False,
    ) -> None:
        """Enter the existing saved-input dispatch after the durable pre-forward CAS."""
        if not isinstance(self.conversations, SqlAlchemyConversationStore):
            return
        live = await asyncio.to_thread(target_live, session_id)
        try:
            started = await asyncio.to_thread(
                self.conversations.begin_annotation_dispatch,
                user_id,
                grant_id,
                generation,
                batch_id,
                target_live=live,
                explicit_retry=explicit_retry,
            )
        except AnnotationFailure:
            # Admission already committed. A later revoke/archive cannot erase it.
            return
        if started is None:
            return
        if explicit_retry:
            # A native runner may have marked the prior queue entry rejected
            # after accepting the POST. Re-record it with fresh delivery state.
            pending_inputs.resolve(session_id, pending_inputs.make_pending_id(session_id, item_id))
        item = await asyncio.to_thread(self.conversations.get_item, session_id, item_id)
        if item is not None:
            outcome = await self._deliver(app, session_id, item, annotation=True)
            if outcome == "not_dispatched":
                await asyncio.to_thread(
                    self.conversations.defer_unsubmitted_annotation, session_id, item_id
                )
        else:
            await asyncio.to_thread(
                self.conversations.defer_unsubmitted_annotation, session_id, item_id
            )

    async def enqueue(
        self,
        session_id: str,
        event: SessionEventInput,
        *,
        user_id: str | None,
        headers: Headers,
        first: bool = True,
        while_label: str | tuple[str, str] | None = None,
        require_uncancelled_hold: bool = False,
        held_runner_id: str | None = None,
        automatic: str | None = None,
        runtime_notice: bool = False,
        notice_markers: bool = False,
        stable_id: str | None = None,
        peer_origin: PeerInputOrigin | None = None,
    ) -> ConversationItem:
        """Save *event* as the session's next input, to be delivered in order.

        :param automatic: What sends an input nobody typed, e.g. ``"ticket_update"``.
            Set it only when what the input says is kept elsewhere: such an input that
            can't be delivered is dropped quietly instead of shown as undelivered.
        :param runtime_notice: The server's own notice; it leaves turn recovery alone.
        :param notice_markers: The event route validated *event*'s notice markers, so
            its replay keeps them.
        :param stable_id: A caller-supplied 32-hex stable identity for this input,
            overriding the first-input or event-carried identity when provided.
        :param require_uncancelled_hold: Fence inline create inputs against a
            cancelled startup hold, including writes that race the cancellation.
        """
        from omnigent.server.background_session_titles import background_session_titles_enabled
        from omnigent.server.host_load_queue import CANCELLED_LABEL
        from omnigent.server.routes._sessions.helpers import (
            _build_new_item,
            _stable_id_reuse_is_exact_retry,
        )
        from omnigent.server.subtree_cancel import (
            parse_cancel_generation_stamp,
            subtree_cancel_admission,
        )
        from omnigent.server.turn_recovery import cancel_turn_recovery

        try:
            SessionStartupInput.model_validate(event.model_dump())
        except ValueError as exc:
            raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from exc
        current = await asyncio.to_thread(self.conversations.get_conversation, session_id)
        cancel_generation = parse_cancel_generation_stamp(event.data)
        if current is not None:
            admitted_gen = subtree_cancel_admission(current)
            if cancel_generation is not None and cancel_generation < admitted_gen:
                raise OmnigentError(
                    "Input predates a subtree cancellation.", code=ErrorCode.CONFLICT
                )
            if cancel_generation is None:
                cancel_generation = admitted_gen
            if not first and held_runner_id is None:
                held_runner_id = current.runner_id
        if not runtime_notice:
            await cancel_turn_recovery(self.conversations, session_id)
        raw_id = event.data.get("stable_id")
        if stable_id is not None:
            if not isinstance(stable_id, str) or re.fullmatch(r"[0-9a-f]{32}", stable_id) is None:
                raise OmnigentError(
                    "stable_id must be 32 lowercase hex characters",
                    code=ErrorCode.INVALID_INPUT,
                )
            input_id = stable_id
        else:
            input_id = (
                initial_input_id(session_id)
                if first
                else (
                    raw_id
                    if isinstance(raw_id, str) and re.fullmatch(r"[0-9a-f]{32}", raw_id)
                    else uuid4().hex
                )
            )
        if event.type == "slash_command":
            event = event.model_copy(
                update={"data": {"agent": "pending", "arguments": "", **event.data}}
            )
        item = _build_new_item(event, PENDING_INPUT_RESPONSE_ID, created_by=user_id).model_copy(
            update={"stable_id": input_id, "status": "in_progress"}
        )
        item.data = item.data.model_copy(
            update={
                "startup_options": StartupInputOptions(
                    producer=(
                        "peer"
                        if peer_origin is not None
                        else "system"
                        if automatic or runtime_notice or current_scheduled_run()
                        else "human"
                    ),
                    peer_origin=peer_origin.model_dump() if peer_origin is not None else None,
                    model_override=event.model_override,
                    tools=event.tools,
                    background_titles_enabled=background_session_titles_enabled(headers),
                    managed_move_attempt=_managed_move_attempt(held_runner_id),
                    scheduled_run=current_scheduled_run(),
                    cancel_generation=cancel_generation,
                    automatic=automatic,
                    runtime_notice=runtime_notice,
                    notice_item=notice_markers and event.data.get("runtime_notice") is True,
                    notice_turn=notice_markers and event.data.get("_runtime_notice") is True,
                )
            }
        )
        # Joined, so a create undone after a cancellation deletes this input too.
        if require_uncancelled_hold:
            if while_label is not None:
                raise ValueError("Held create input has a separate cancellation condition")
            saved = await to_thread_joined(
                self.conversations.append, session_id, [item], while_label=(CANCELLED_LABEL, None)
            )
        elif while_label is not None:
            saved = await to_thread_joined(
                self.conversations.append, session_id, [item], while_label=while_label
            )
        else:
            saved = await to_thread_joined(self.conversations.append, session_id, [item])
        if saved[0].deduplicated:
            # A retry refers to the persisted input, even if the host move changed afterward.
            saved_options = getattr(saved[0].data, "startup_options", None)
            if isinstance(item.data, (MessageData, SlashCommandData)):
                options = item.data.startup_options
                if options is not None:
                    options.managed_move_attempt = (
                        saved_options.managed_move_attempt if saved_options is not None else None
                    )
                    # It also keeps the notice provenance it was accepted with.
                    for name in ("runtime_notice", "notice_item", "notice_turn"):
                        setattr(options, name, getattr(saved_options, name, False))
            if not _stable_id_reuse_is_exact_retry(saved[0], item):
                raise OmnigentError(
                    "This input id already belongs to a different message", code=ErrorCode.CONFLICT
                )

        async def mark_saved(status: str) -> None:
            labels_to_set = {STARTUP_LABEL: status}
            if not require_uncancelled_hold:
                await to_thread_joined(self.conversations.set_labels, session_id, labels_to_set)
                return
            from omnigent.stores.conversation_store import LabelGroupChange

            def guarded_update(labels: dict[str, str]) -> LabelGroupChange:
                if CANCELLED_LABEL in labels or (not first and STARTUP_LABEL in labels):
                    return LabelGroupChange({}, set())
                return LabelGroupChange(labels_to_set, set())

            await to_thread_joined(
                self.conversations.mutate_label_group, session_id, "omnigent.", guarded_update
            )

        if first:
            await mark_saved("pending")
        else:
            conv = await asyncio.to_thread(self.conversations.get_conversation, session_id)
            settled = None
            if conv is not None:
                settled = (
                    STARTUP_WITHDRAWN
                    if withdrawn_move_input(conv, saved[0])
                    else _settled_startup(conv)
                )
            if settled is not None:
                # Settled after this was admitted, possibly after the settlement
                # failed what it saw: settle this input the same way.
                if await asyncio.to_thread(
                    self.conversations.transition_pending_input,
                    session_id,
                    saved[0].id,
                    expected="in_progress",
                    status="failed",
                ):
                    withdrawn = settled == STARTUP_WITHDRAWN
                    await self._report_failure(
                        session_id,
                        "launch_withdrawn" if withdrawn else "launch_failed",
                        _WITHDRAWN_INPUT_NOTE if withdrawn else _FAILED_INPUT_NOTE,
                        publish_status=False,
                    )
            elif conv is not None and STARTUP_LABEL not in conv.labels:
                # The startup finished as this was saved; keep later messages behind it.
                await mark_saved("ready")
        if self.on_saved is not None:
            await self.on_saved(session_id, saved[0].id)
        return saved[0]

    async def record_launch_failure(
        self,
        session_id: str,
        reason: str | Callable[[], Awaitable[str]],
        *,
        move_claim: str | None = None,
    ) -> str:
        """
        Mark a failed launch on the session, for replicas without its tracker.

        No sandbox is left to deliver the saved inputs, so they are failed and
        the transcript says why. A deferred reason is resolved only after queued
        inputs are failed, so diagnostic I/O cannot race their delivery. Returns
        the resolved reason for callers recording the same failure elsewhere.

        :param move_claim: The claim of the move whose launch failed, which it
            still holds, or ``None`` for a create's launch.
        """
        undelivered = False
        failed_items: list[ConversationItem] = []
        labels = {STARTUP_LABEL: "failed"}
        if move_claim is not None:
            labels[STARTUP_SETTLED_BY_LABEL] = move_claim
        if await asyncio.to_thread(self.conversations.get_conversation, session_id) is not None:
            with contextlib.suppress(ConversationNotFoundError):
                await asyncio.to_thread(self.conversations.set_labels, session_id, labels)
            annotation_store = (
                self.conversations
                if isinstance(self.conversations, SqlAlchemyConversationStore)
                else None
            )
            for item in await asyncio.to_thread(
                self.conversations.list_pending_inputs, session_id
            ):
                if (
                    annotation_store is not None
                    and await asyncio.to_thread(
                        annotation_store.annotation_receipt_for_item, session_id, item.id
                    )
                    is not None
                ):
                    await asyncio.to_thread(
                        annotation_store.defer_annotation_input, session_id, item.id
                    )
                    continue
                if item.status == "in_progress":
                    if await asyncio.to_thread(
                        self.conversations.transition_pending_input,
                        session_id,
                        item.id,
                        expected="in_progress",
                        status="failed",
                    ):
                        undelivered = True
                        failed_items.append(item)
        if failed_items:
            await settle_cancelled_peer_inputs(
                self.peer_message_store,
                self.conversations,
                session_id,
                failed_items,
                app=self._app,
            )
        reason = await reason() if callable(reason) else reason
        if undelivered:
            await self._report_failure(
                session_id,
                "launch_failed",
                f"The message could not be delivered: {reason[:1000]}",
            )
        return reason

    async def release_held_inputs(
        self,
        session_id: str,
        message: str,
        *,
        move_claim: str | None,
        superseded: bool = False,
    ) -> None:
        """
        Settle a startup whose launch won't happen, without failing the session.

        The session keeps running where it is (its old host, or one that took
        it before the sandbox was ready). Messages held for the sandbox were
        never sent: they are failed with *message* so the user can send them
        again. The startup becomes :data:`STARTUP_WITHDRAWN` first, so later
        messages reach that host and one admitted meanwhile settles itself.

        :param session_id: The session the launch was for.
        :param message: Transcript note for the held messages, e.g. why they
            weren't sent.
        :param move_claim: The claim of the move whose launch this was, or
            ``None`` for a create's launch.
        :param superseded: A successor owns the startup label. Only settle inputs
            recorded under the losing move's claim.
        """
        attempt = _managed_move_attempt(move_claim)
        labels = {STARTUP_WITHDRAWN_MOVE_PREFIX + attempt: "true"} if attempt is not None else {}
        if not superseded:
            labels[STARTUP_LABEL] = STARTUP_WITHDRAWN
            if move_claim is not None:
                labels[STARTUP_SETTLED_BY_LABEL] = move_claim
        if labels:
            with contextlib.suppress(ConversationNotFoundError):
                await asyncio.to_thread(self.conversations.set_labels, session_id, labels)
        undelivered = False
        failed_items: list[ConversationItem] = []
        for item in await asyncio.to_thread(self.conversations.list_pending_inputs, session_id):
            if superseded:
                options = getattr(item.data, "startup_options", None)
                if attempt is None or options is None or options.managed_move_attempt != attempt:
                    continue
            if (
                isinstance(self.conversations, SqlAlchemyConversationStore)
                and await asyncio.to_thread(
                    self.conversations.annotation_receipt_for_item, session_id, item.id
                )
                is not None
            ):
                await asyncio.to_thread(
                    self.conversations.defer_annotation_input, session_id, item.id
                )
            elif item.status == "in_progress":
                if await asyncio.to_thread(
                    self.conversations.transition_pending_input,
                    session_id,
                    item.id,
                    expected="in_progress",
                    status="failed",
                ):
                    undelivered = True
                    failed_items.append(item)
        if failed_items:
            await settle_cancelled_peer_inputs(
                self.peer_message_store,
                self.conversations,
                session_id,
                failed_items,
                app=self._app,
            )
        if undelivered:
            await self._report_failure(
                session_id, "launch_withdrawn", message, publish_status=False
            )

    async def accepts(self, conv: Conversation, app: Any) -> bool:
        """Whether a new message must wait behind the session's startup."""
        from omnigent.server.managed_hosts import is_move_claim

        if is_move_claim(conv.runner_id):
            # A move onto a new sandbox holds the session from its claim until
            # the sandbox's runner replaces it: hold the message for the sandbox,
            # on any replica. A move that gives up settles what it held, then
            # releases the claim.
            return True
        state = conv.labels.get(STARTUP_LABEL)
        if state not in ("pending", "ready"):
            return False
        # A failed launch can't deliver anything; the message path reports why.
        # The tracker knows on the launching replica, the label everywhere.
        tracker = getattr(app.state, "managed_launches", None)
        launch = tracker.get(conv.id) if tracker is not None else None
        if launch is not None and launch.error is not None:
            return False
        if await self.has_undelivered(conv.id):
            return True
        if state != "pending":
            return False
        # Nothing is saved yet: hold the message only while the launch can
        # still deliver it. A bound host that is gone needs the message path's
        # relaunch instead.
        if launch is not None or conv.host_id is None:
            return True
        host_store = getattr(app.state, "host_store", None)
        host = (
            await asyncio.to_thread(host_store.get_host, conv.host_id)
            if host_store is not None
            else None
        )
        return host is not None and host_is_live(host)

    async def has_undelivered(self, session_id: str) -> bool:
        """Whether a saved input is still to be delivered (or confirmed) here."""
        return any(
            item.status in ("in_progress", "incomplete")
            for item in await asyncio.to_thread(self.conversations.list_pending_inputs, session_id)
        )

    async def snapshot(self, session_id: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """
        Render the session's saved inputs for its snapshot.

        :param session_id: Session/conversation identifier.
        :returns: ``(queued, failed)``, each a list of
            ``{"pending_id", "content", "created_by"?, "origin"?}`` in submission order.
            ``failed`` holds inputs no launch or delivery could hand over, so
            clients can show them as undelivered instead of dropping them.
            Each also carries ``preceding_item_ids`` and ``following_item_ids``,
            the transcript items saved just before it (newest first) and just
            after it (oldest first), so clients show it where it was sent.
        """
        conv = await asyncio.to_thread(self.conversations.get_conversation, session_id)
        if conv is None:
            return [], []
        queued: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        for item in await asyncio.to_thread(self.conversations.list_pending_inputs, session_id):
            if conv.labels.get(STARTUP_LABEL) == "cancelled" and item.status == "incomplete":
                continue
            entry = {
                "pending_id": pending_inputs.make_pending_id(session_id, item.id),
                "content": input_content(item),
                **({"created_by": item.created_by} if item.created_by else {}),
            }
            if isinstance(item.data, MessageData) and item.data.origin is not None:
                entry["origin"] = item.data.origin
            if item.status != "failed":
                queued.append(entry)
                continue
            neighbors = await asyncio.to_thread(self._neighbor_item_ids, session_id, item.id)
            if neighbors is not None:
                preceding, following = neighbors
                failed.append(
                    {**entry, "preceding_item_ids": preceding, "following_item_ids": following}
                )
        return queued, failed

    def _neighbor_item_ids(
        self, session_id: str, item_id: str
    ) -> tuple[list[str], list[str]] | None:
        """The ids of the items saved just before and after an input, or None once it is gone."""
        try:
            preceding = self.conversations.list_items(
                session_id, limit=_NEIGHBOR_ITEM_LIMIT, after=item_id, order="desc"
            )
            following = self.conversations.list_items(
                session_id, limit=_NEIGHBOR_ITEM_LIMIT, after=item_id, order="asc"
            )
        except StaleCursorError:
            return None
        return [item.id for item in preceding.data], [item.id for item in following.data]

    def host_changed(self, app: Any, host_id: str) -> None:
        self._app = app
        key = (current_workspace_id(), host_id)
        connection = self.hosts.get(host_id)
        existing = self._workers.get(key)
        if existing is not None:
            previous, worker, wake = existing
            if connection is previous and not worker.done():
                wake.set()
                return
            worker.cancel()
        if connection is None:
            return
        wake = asyncio.Event()

        async def serve() -> None:
            after = None
            idle_delay = 0.25
            scan_busy = False
            while self.hosts.get(host_id) is connection:
                try:
                    ids = await asyncio.to_thread(
                        self.conversations.list_host_conversation_ids, host_id, after=after
                    )
                    # The host index includes archived sessions. Screen the page in bulk,
                    # then recheck the current host and labels before acting on a live row.
                    try:
                        activity = await asyncio.to_thread(
                            self.conversations.get_session_activity, ids
                        )
                    except (AttributeError, ValueError):
                        # A malformed usage record must not strand the page's saved inputs.
                        activity = {}
                    for session_id in ids:
                        if self.hosts.get(host_id) is not connection:
                            return
                        if session_id in activity and activity[session_id].archived:
                            continue
                        try:
                            scan_busy |= await self._recover_session(app, session_id, connection)
                        except json.JSONDecodeError:
                            _logger.warning(
                                "Skipping malformed startup data for session %s", session_id
                            )
                    after = ids[-1] if len(ids) == 32 else None
                except Exception:
                    _logger.exception("Unable to recover startup messages on host %s", host_id)
                    after = None
                if after is None:
                    # Back off once per idle scan, including hosts with multiple pages.
                    idle_delay = 0.25 if scan_busy else min(idle_delay * 2, 30.0)
                    scan_busy = False
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(
                        wake.wait(), timeout=0.25 if after is not None else idle_delay
                    )
                    # An input may have arrived on a page we already scanned.
                    if after is not None:
                        scan_busy = True
                wake.clear()

        task = asyncio.create_task(serve(), name=f"startup-inputs-{host_id}")
        self._workers[key] = (connection, task, wake)

        def remove_worker(done: asyncio.Task[None]) -> None:
            if self._workers.get(key, (None, None, None))[1] is done:
                self._workers.pop(key, None)

        task.add_done_callback(remove_worker)

    def runner_changed(self, app: Any, runner_id: str) -> None:
        """Recover saved turns in bounded pages while this replica owns the runner tunnel."""
        key = (current_workspace_id(), runner_id)
        tunnels = app.state.tunnel_registry
        connection = tunnels.get(runner_id)
        existing = self._runner_workers.get(key)
        if existing is not None:
            if existing[0] is connection and not existing[1].done():
                return
            existing[1].cancel()
        if connection is None:
            return

        async def serve() -> None:
            after = None
            idle_delay = 0.25
            scan_busy = False
            while tunnels.get(runner_id) is connection:
                try:
                    conversations = await asyncio.to_thread(
                        self.conversations.list_conversations_by_runner_id,
                        runner_id,
                        limit=32,
                        after=after,
                    )
                    for conv in conversations:
                        if tunnels.get(runner_id) is not connection:
                            return
                        if not self.drains_here(app, conv):
                            continue
                        await restore_pending_inputs(self.conversations, conv.id)
                        if await self.has_undelivered(conv.id):
                            scan_busy |= await self.deliver_pending(app, conv.id, conv)
                    after = conversations[-1].id if len(conversations) == 32 else None
                except Exception:
                    _logger.exception("Unable to recover saved inputs on runner %s", runner_id)
                    after = None
                if after is None:
                    # Full pages alone must not reset the backoff for an idle runner.
                    idle_delay = 0.25 if scan_busy else min(idle_delay * 2, 30.0)
                    scan_busy = False
                await asyncio.sleep(0.25 if after is not None else idle_delay)

        task = asyncio.create_task(serve(), name=f"runner-inputs-{runner_id}")
        self._runner_workers[key] = (connection, task)

        def remove_worker(done: asyncio.Task[None]) -> None:
            if self._runner_workers.get(key, (None, None))[1] is done:
                self._runner_workers.pop(key, None)

        task.add_done_callback(remove_worker)

    def drains_here(self, app: Any, conv: Conversation) -> bool:
        """Whether this server can deliver *conv*'s saved inputs now: it holds the tunnel
        of the session's managed host, or else of its runner."""
        if conv.archived or conv.agent_id is None:
            return False
        if conv.host_id is not None:
            connection = self.hosts.get(conv.host_id)
            if connection is not None and connection.registered_with_managed_token:
                return True
        tunnels = getattr(app.state, "tunnel_registry", None)
        return (
            conv.runner_id is not None
            and tunnels is not None
            and bool(tunnels.get(conv.runner_id))
        )

    async def deliver_pending(
        self, app: Any, session_id: str, conv: Conversation | None = None
    ) -> bool:
        """Start delivering the session's saved inputs, in order; whether it started.

        A managed host's worker delivers its sessions' inputs; any other session the
        server can reach gets a task that delivers them until none are left. Inputs a
        server can't deliver stay saved.

        :param conv: The session, when the caller has just read it.
        """
        self._app = app
        key = (current_workspace_id(), session_id)
        if (drain := self._drains.get(key)) is not None and not drain[0].done():
            drain[1].set()
            return True
        if conv is None:
            conv = await asyncio.to_thread(self.conversations.get_conversation, session_id)
        if conv is None:
            return False
        if conv.host_id is not None:
            connection = self.hosts.get(conv.host_id)
            if connection is None or connection.registered_with_managed_token:
                # This also retires the worker of a host that went away.
                self.host_changed(app, conv.host_id)
                if connection is not None:
                    return not conv.archived
        if not self.drains_here(app, conv):
            return False
        wake = asyncio.Event()
        task = asyncio.create_task(
            self._drain(app, key, wake), name=f"session-inputs-{session_id}"
        )
        self._drains[key] = (task, wake)

        def remove_drain(done: asyncio.Task[None]) -> None:
            if self._drains.get(key, (None, None))[0] is done:
                self._drains.pop(key, None)

        task.add_done_callback(remove_drain)
        return True

    async def _drain_head(self, session_id: str, items: list[Any]) -> Any:
        """The next input to drain, past annotations that wait for an explicit retry."""
        for item in items:
            if item.status == "failed":
                continue
            if isinstance(self.conversations, SqlAlchemyConversationStore):
                receipt = await asyncio.to_thread(
                    self.conversations.annotation_receipt_for_item, session_id, item.id
                )
                if (
                    receipt is not None
                    and receipt["dispatch_phase"] == "ready"
                    and receipt["retry_required"]
                ):
                    continue
            return item
        return None

    async def _route_annotation_head(
        self, app: Any, session_id: str, head: Any, *, recover_dispatching: bool = True
    ) -> bool:
        """Send an annotation input through its receipt; ``True`` when *head* is one.

        :param recover_dispatching: Mark a ``dispatching`` receipt with no local
            delivery uncertain. Only a host recovery may; a polling drain can see the
            batch route's dispatch before its delivery registers.
        """
        if not isinstance(self.conversations, SqlAlchemyConversationStore):
            return False
        annotation_store = self.conversations
        receipt = await asyncio.to_thread(
            annotation_store.annotation_receipt_for_item, session_id, head.id
        )
        if receipt is None:
            return False
        key = (current_workspace_id(), session_id)
        if (
            receipt["dispatch_phase"] == "dispatching"
            and recover_dispatching
            and key not in self._deliveries
        ):
            await asyncio.to_thread(
                annotation_store.mark_annotation_uncertain, session_id, head.id
            )
        elif (
            receipt["dispatch_phase"] == "ready"
            and not receipt["retry_required"]
            and isinstance(receipt["generation"], str)
            and head.status == "in_progress"
            and key not in self._deliveries
        ):
            task = asyncio.create_task(
                self.dispatch_annotation(
                    app,
                    session_id,
                    head.id,
                    str(receipt["user_id"]),
                    str(receipt["grant_id"]),
                    receipt["generation"],
                    str(receipt["batch_id"]),
                    target_live=app.state.annotation_target_live,
                ),
                name=f"annotation-input-{session_id}",
            )
            self._deliveries[key] = task

            def clear_annotation_delivery(done: asyncio.Task[None]) -> None:
                if self._deliveries.get(key) is done:
                    self._deliveries.pop(key, None)

            task.add_done_callback(clear_annotation_delivery)
        return True

    async def _drain(self, app: Any, key: tuple[int, str], wake: asyncio.Event) -> None:
        session_id = key[1]
        task = asyncio.current_task()
        assert task is not None
        delay = 0.25
        try:
            while True:
                wake.clear()
                try:
                    conv = await asyncio.to_thread(self.conversations.get_conversation, session_id)
                    if conv is None or not self.drains_here(app, conv):
                        return
                    items = await asyncio.to_thread(
                        self.conversations.list_pending_inputs, session_id
                    )
                    if conv.labels.get(STARTUP_LABEL) == "cancelled":
                        interrupted = [item for item in items if item.status == "incomplete"]
                        if interrupted:
                            for item in interrupted:
                                self._watch_receipt(session_id, item.id)
                            with contextlib.suppress(TimeoutError):
                                await asyncio.wait_for(wake.wait(), timeout=0.25)
                            continue
                        await self._finish(session_id)
                    head = await self._drain_head(session_id, items)
                    if head is None and any(item.status != "failed" for item in items):
                        # Only annotations waiting for an explicit retry are left.
                        delay = min(delay * 2, 5.0)
                    elif head is None:
                        await self._finish(session_id)
                        # Stay registered so shutdown can join this task. An input
                        # saved after the last read wakes it for another pass.
                        if not await self.has_undelivered(session_id) and not wake.is_set():
                            return
                        continue
                    elif await self._route_annotation_head(
                        app, session_id, head, recover_dispatching=False
                    ):
                        # An annotation goes through its receipt, never a plain delivery.
                        delay = min(delay * 2, 5.0)
                    elif head.status == "in_progress" and key not in self._deliveries:
                        await self._deliver(app, session_id, head)
                        delay = 0.25
                    else:
                        # Submitted and waiting for its receipt, or being delivered.
                        if head.status == "incomplete":
                            self._watch_receipt(session_id, head.id)
                        delay = min(delay * 2, 5.0)
                except Exception:
                    _logger.exception("Unable to deliver saved inputs for session %s", session_id)
                    delay = 5.0
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(wake.wait(), timeout=delay)
        finally:
            if self._drains.get(key, (None, None))[1] is wake:
                self._drains.pop(key, None)

    async def _recover_session(
        self, app: Any, session_id: str, connection: HostConnection
    ) -> bool:
        """Advance one session's startup here; return whether work is in flight."""
        conv = await asyncio.to_thread(self.conversations.get_conversation, session_id)
        if conv is None or conv.archived or conv.host_id != connection.host_id:
            return False
        from omnigent.server.managed_hosts import is_move_claim, move_claim_is_live

        if is_move_claim(conv.runner_id):
            # A move holds the session until its sandbox's runner replaces the
            # claim or the claim is handed over to this replica: nothing to deliver
            # or finish yet, and soon a runner to start.
            return move_claim_is_live(conv.runner_id)
        from omnigent.server.host_load_queue import held_host

        if held_host(conv):
            return False
        from omnigent.server.turn_recovery import (
            RECOVERY_INPUT_LABEL,
            ensure_turn_recovery_input,
            reconcile_turn_recovery,
        )

        if RECOVERY_INPUT_LABEL in conv.labels:
            await reconcile_turn_recovery(self.conversations, conv)
            await ensure_turn_recovery_input(self.conversations, conv)
            conv = await asyncio.to_thread(self.conversations.get_conversation, session_id)
            if conv is None:
                return False
        state = conv.labels.get(STARTUP_LABEL)
        if state == "failed":
            return False
        items = await asyncio.to_thread(self.conversations.list_pending_inputs, session_id)
        for item in items:
            options = item.data.startup_options if isinstance(item.data, MessageData) else None
            if (
                options is not None
                and options.recovery_id is not None
                and options.recovery_id != conv.labels.get(RECOVERY_INPUT_LABEL)
            ):
                await asyncio.to_thread(
                    self.conversations.transition_pending_input,
                    session_id,
                    item.id,
                    expected="in_progress",
                    status=None,
                )
        items = await asyncio.to_thread(self.conversations.list_pending_inputs, session_id)
        if state == "cancelled":
            interrupted = [item for item in items if item.status == "incomplete"]
            if interrupted:
                for item in interrupted:
                    self._watch_receipt(session_id, item.id)
                return False
            await self._finish(session_id)
        # A refused input waits for an explicit retry without holding back the
        # ones behind it. One submitted to a native harness and awaiting its
        # transcript receipt still does: it may already have run.
        head = next((item for item in items if item.status != "failed"), None)
        if head is not None and await self._route_annotation_head(app, session_id, head):
            return False
        if head is not None and head.status == "incomplete":
            if await self._recover_receipt(conv, head):
                return True
        if head is not None:
            # Delivered even without the label: a message saved while the label
            # was being cleared still belongs to this session's startup.
            key = (current_workspace_id(), session_id)
            if head.status == "in_progress" and key not in self._deliveries:
                task = asyncio.create_task(
                    self._deliver(app, session_id, head), name=f"startup-input-{session_id}"
                )
                self._deliveries[key] = task
            elif head.status == "incomplete":
                self._watch_receipt(session_id, head.id)
            return head.status == "in_progress"
        if state == "pending" and conv.runner_id is None:
            # Recovery on an ordinary host only drains saved inputs.
            if not connection.registered_with_managed_token:
                return False
            # The launch bound this host on a replica without its tunnel, so it
            # could not start the runner; start it here.
            from omnigent.server.routes.sessions import _launch_runner_on_host

            attempt = await _launch_runner_on_host(
                conv, self.conversations, self.hosts, connection
            )
            if attempt.error or attempt.error_code:
                reason = attempt.error or attempt.error_code or "the host refused the launch"
                await self._report_failure(
                    session_id,
                    f"launch_{attempt.runner_id}",
                    f"The agent could not start on the sandbox: {reason[:1000]}",
                )
            return True
        if state is not None and not items:
            # A runner is bound and nothing is left to deliver.
            await self._finish(session_id)
        return False

    async def _finish(self, session_id: str) -> None:
        """Clear a drained session's startup state so later reads skip it."""
        await to_thread_joined(self.conversations.settle_pending_inputs, session_id)

    async def _deliver(
        self,
        app: Any,
        session_id: str,
        item: ConversationItem,
        *,
        annotation: bool = False,
    ) -> Literal["submitted", "not_dispatched", "unconfirmed"]:
        options = (
            item.data.startup_options
            if isinstance(item.data, (MessageData, SlashCommandData))
            else None
        )
        projects = (
            project_session_access_scope(self.session_access)
            if self.session_access is not None
            else contextlib.nullcontext()
        )
        with (
            projects,
            scheduled_run_scope(options.scheduled_run if options else None, session_id=session_id),
        ):
            start_fire_stage("input_validation", session_id=session_id)
            return await self._deliver_scoped(app, session_id, item, annotation=annotation)

    async def _transition_and_settle_pending_input(
        self,
        session_id: str,
        item: ConversationItem,
        *,
        status: str | None,
        app: Any = None,
    ) -> bool:
        """Transition one pending input and settle its deferred peer record if it won."""
        if not await asyncio.to_thread(
            self.conversations.transition_pending_input,
            session_id,
            item.id,
            expected="in_progress",
            status=status,
        ):
            return False
        await settle_cancelled_peer_inputs(
            self.peer_message_store,
            self.conversations,
            session_id,
            [item],
            app=app if app is not None else self._app,
        )
        return True

    async def _deliver_scoped(
        self,
        app: Any,
        session_id: str,
        item: ConversationItem,
        *,
        annotation: bool = False,
    ) -> Literal["submitted", "not_dispatched", "unconfirmed"]:
        if self.dispatch is None:
            return "not_dispatched"
        self._app = app
        key = (current_workspace_id(), session_id)
        task = asyncio.current_task()
        assert task is not None
        if key in self._deliveries and self._deliveries[key] is not task:
            return "not_dispatched" if annotation else "unconfirmed"
        self._deliveries[key] = task
        context: StartupInputContext | None = None
        sent = False
        dispatch_id = uuid4().hex
        try:
            conv = await asyncio.to_thread(self.conversations.get_conversation, session_id)
            current = await asyncio.to_thread(self.conversations.get_item, session_id, item.id)
            from omnigent.server.host_load_queue import start_allowed

            if (
                conv is None
                or conv.archived
                or not start_allowed(conv)
                or conv.labels.get(STARTUP_LABEL) == "cancelled"
                or current is None
                or current.response_id != PENDING_INPUT_RESPONSE_ID
                or current.status != "in_progress"
            ):
                return "not_dispatched"
            if withdrawn_move_input(conv, current):
                await self._transition_and_settle_pending_input(
                    session_id, current, status="failed", app=app
                )
                return "not_dispatched"
            options = saved_startup_options(item)
            context = StartupInputContext(
                app,
                Headers(
                    {
                        "x-omnigent-background-session-titles": "on"
                        if options and options.background_titles_enabled
                        else "off",
                    }
                ),
                item.created_by,
                item.id,
                recovery_id=options.recovery_id if options else None,
                runtime_notice=bool(options and options.runtime_notice),
                peer_producer=bool(options and options.producer == "peer"),
                peer_origin=options.restored_peer_origin() if options else None,
                notice_item=bool(options and options.notice_item),
                notice_turn=bool(options and options.notice_turn),
                quota_resume=bool(options and options.automatic == QUOTA_RESUME_AUTOMATIC),
            )
            event_data: dict[str, Any] = {
                **item.data.model_dump(
                    exclude=set() if options and options.recovery_id else {"startup_options"}
                ),
                "stable_id": item.id,
            }
            if options is not None and options.cancel_generation is not None:
                event_data["_cancel_generation"] = options.cancel_generation
            event = SessionEventInput(
                type=item.type,
                data=event_data,
                model_override=options.model_override if options else None,
                tools=options.tools if options else None,
            )
            live = await asyncio.to_thread(self.conversations.get_conversation, session_id)
            if live is None or live.archived or live.cancel_fenced_generation is not None:
                return "not_dispatched"
            if (
                options is not None
                and options.cancel_generation is not None
                and options.cancel_generation < live.cancel_generation
            ):
                await self._transition_and_settle_pending_input(
                    session_id, item, status=None, app=app
                )
                pending_inputs.mark_interrupted(
                    session_id, [pending_inputs.make_pending_id(session_id, item.id)]
                )
                return "not_dispatched"
            log_delivery(
                "scheduled_run_prompt_dispatch_started",
                session_id=session_id,
                input_id=item.id,
                dispatch_id=dispatch_id,
            )
            response = await self.dispatch(context, session_id, event)
            if response.get("delivery_outcome") == "held_discussion":
                # Single-owner handoff to discussion_held_inputs: clear the pending startup row.
                await asyncio.to_thread(
                    self.conversations.transition_pending_input,
                    session_id,
                    item.id,
                    expected="in_progress",
                    status=None,
                )
                pending_inputs.mark_interrupted(
                    session_id, [pending_inputs.make_pending_id(session_id, item.id)]
                )
                await asyncio.to_thread(
                    self.conversations.replace_label_if,
                    session_id,
                    STARTUP_LABEL,
                    expected=conv.labels.get(STARTUP_LABEL),
                    value="ready",
                )
                return "submitted"
            if response.get("denied"):
                if annotation:
                    return "not_dispatched"
                raise ValueError(str(response.get("reason", "Input denied by policy")))
            if context.submitted:
                if context.recovery_id is not None:
                    from omnigent.server.turn_recovery import reconcile_turn_recovery

                    current = await asyncio.to_thread(
                        self.conversations.get_conversation, session_id
                    )
                    if current is not None:
                        await reconcile_turn_recovery(self.conversations, current)
                sent = True
                log_prompt_sent(session_id, input_id=item.id, dispatch_id=dispatch_id)
                start_fire_stage("post_delivery", session_id=session_id)
                if not response.get("pending_id") and not response.get("item_id"):
                    # Native overlays such as /btw have no transcript echo.
                    from omnigent.server.routes.sessions import (
                        _build_new_item,
                        _publish_input_consumed,
                    )

                    receipt = _build_new_item(
                        event, "startup_command", created_by=item.created_by
                    ).model_copy(update={"stable_id": item.id, "replaces_pending_id": item.id})
                    [saved] = await asyncio.to_thread(
                        self.conversations.append, session_id, [receipt]
                    )
                    _publish_input_consumed(
                        session_id,
                        saved,
                        cleared_pending_id=pending_inputs.make_pending_id(session_id, item.id),
                    )
                elif pending_id := response.get("pending_id"):
                    self._watch_receipt(
                        session_id,
                        item.id,
                        str(pending_id),
                        deadline=context.receipt_deadline,
                    )
                # A Stop committed during delivery must remain cancelled.
                await asyncio.to_thread(
                    self.conversations.replace_label_if,
                    session_id,
                    STARTUP_LABEL,
                    expected=conv.labels.get(STARTUP_LABEL),
                    value="ready",
                )
                from omnigent.server.host_load_queue import promote_initial_message_sent

                await asyncio.to_thread(
                    promote_initial_message_sent,
                    self.conversations,
                    session_id,
                    submitted_input_id=item.id,
                )
            return "submitted" if context.submitted else "not_dispatched"
        except asyncio.CancelledError:
            log_delivery(
                "scheduled_run_prompt_dispatch_interrupted",
                session_id=session_id,
                failure_stage=current_fire_stage(),
                input_id=item.id,
                dispatch_id=dispatch_id,
                outcome="sent"
                if sent
                else "uncertain"
                if context and context.submitted
                else "not_sent",
            )
            raise
        except Exception as exc:
            if await self._waits_out_session_move(session_id, exc):
                return "not_dispatched"
            log_delivery(
                "scheduled_run_stage_failed",
                session_id=session_id,
                input_id=item.id,
                failure_stage="post_delivery" if sent else current_fire_stage(),
                dispatch_id=dispatch_id,
                outcome="sent"
                if sent
                else "uncertain"
                if context and context.submitted
                else "not_sent",
                exception_type=type(exc).__name__,
            )
            _logger.exception("Unable to deliver saved message for session %s", session_id)
            from omnigent.errors import ErrorCode, OmnigentError

            if isinstance(exc, OmnigentError) and exc.code == ErrorCode.QUOTA_STOPPED:
                await self._transition_and_settle_pending_input(
                    session_id, item, status="failed", app=app
                )
                await self._report_failure(session_id, item.id, exc.message)
                return "not_dispatched"
            if (context is None or not context.submitted) and automatic_kind(item):
                # Nobody typed it and what it said is kept elsewhere, so it's dropped.
                await self._transition_and_settle_pending_input(
                    session_id, item, status=None, app=app
                )
                return "not_dispatched"
            if context is not None and context.recovery_id is not None:
                return "unconfirmed" if context.submitted else "not_dispatched"
            if annotation:
                if context is None or not context.forward_started or context.forward_rejected:
                    return "not_dispatched"
                if isinstance(self.conversations, SqlAlchemyConversationStore):
                    await asyncio.to_thread(
                        self.conversations.mark_annotation_uncertain, session_id, item.id
                    )
                return "unconfirmed"
            if context is None or not context.submitted:
                await self._transition_and_settle_pending_input(
                    session_id, item, status="failed", app=app
                )
            uncertain = bool(context and context.submitted)
            await self._report_failure(
                session_id,
                item.id,
                (
                    "Delivery could not be confirmed, so later messages wait behind it. "
                    "Check the terminal; if the agent never got it, press Stop, which "
                    "also clears the waiting messages, then send them again. "
                    if uncertain
                    else "The message is saved but could not be delivered. "
                )
                + str(exc)[:1000],
            )
            return "unconfirmed" if uncertain else "not_dispatched"
        finally:
            self._deliveries.pop(key, None)

    async def deliver_saved(
        self, app: Any, session_id: str, item: ConversationItem
    ) -> Literal["submitted", "not_dispatched", "unconfirmed"]:
        """Deliver one already-persisted input through the normal dispatch."""
        return await self._deliver(app, session_id, item)

    async def deliver_session(self, app: Any, session_id: str) -> int:
        """Drain saved inputs in order, including hostless children on a parent runner."""
        delivered = 0
        while True:
            items = await asyncio.to_thread(self.conversations.list_pending_inputs, session_id)
            head = next((item for item in items if item.status != "failed"), None)
            if head is None:
                return delivered
            if head.status != "in_progress":
                conv = await asyncio.to_thread(self.conversations.get_conversation, session_id)
                if conv is not None and await self._recover_receipt(conv, head):
                    continue
                raise TimeoutError("Saved input is still waiting for its runtime receipt")
            outcome = await self._deliver(app, session_id, head)
            if outcome != "submitted":
                raise RuntimeError(f"Saved input delivery was {outcome}")
            delivered += 1
            current = await asyncio.to_thread(self.conversations.get_item, session_id, head.id)
            if current is not None and current.status == "incomplete":
                raise TimeoutError("Saved input is still waiting for its runtime receipt")

    async def _waits_out_session_move(self, session_id: str, exc: Exception) -> bool:
        """Whether *exc* refused delivery only while ``/clear`` moves the session.

        The input stays queued; the host worker delivers it once the move
        ends, as after any other transient wait.
        """
        from omnigent.server.routes._sessions.orchestration import _session_is_moving

        if not (
            isinstance(exc, OmnigentError)
            and exc.code == ErrorCode.CONFLICT
            and _session_is_moving(session_id)
        ):
            return False
        _logger.info("Saved message for session %s waits for /clear to finish", session_id)
        return True

    async def _recover_receipt(self, conv: Conversation, item: ConversationItem) -> bool:
        """Settle an overdue native receipt, including after a server restart."""
        options = (
            item.data.startup_options
            if isinstance(item.data, (MessageData, SlashCommandData))
            else None
        )
        if options is not None and options.recovery_id is not None:
            return False
        deadline = options.receipt_deadline if options is not None else None
        if deadline is None:
            # Old rows have no claim timestamp. Give them a full grace period
            # once, starting when the live native session is next reconciled.
            from omnigent.server.routes.sessions import _is_native_terminal_session

            if await asyncio.to_thread(_is_native_terminal_session, conv):
                await asyncio.to_thread(
                    self.conversations.transition_pending_input,
                    conv.id,
                    item.id,
                    expected="incomplete",
                    status="incomplete",
                    receipt_deadline=time.time() + _RECEIPT_TIMEOUT_S,
                    expected_receipt_deadline="unset",
                )
            return False
        return deadline <= time.time() and await self._settle_unconfirmed(
            conv.id, item.id, expected_deadline=deadline
        )

    def _watch_receipt(
        self,
        session_id: str,
        item_id: str,
        pending_id: str | None = None,
        *,
        deadline: float | None = None,
    ) -> None:
        """Arm one receipt deadline for a fresh or recovered submission, without replaying it."""
        key = (current_workspace_id(), session_id, item_id)
        if key in self._receipt_watches:
            return
        pending_id = (
            pending_id
            or pending_inputs.pending_id_for_stable_id(session_id, item_id)
            or pending_inputs.make_pending_id(session_id, item_id)
        )
        watch = asyncio.create_task(
            self._expire_unconfirmed(session_id, item_id, pending_id, deadline=deadline),
            name=f"startup-input-receipt-{session_id}",
        )
        self._receipt_watches[key] = watch
        watch.add_done_callback(lambda _done: self._receipt_watches.pop(key, None))

    async def _expire_unconfirmed(
        self,
        session_id: str,
        item_id: str,
        pending_id: str,
        *,
        deadline: float | None = None,
    ) -> None:
        """Fail a submitted input whose transcript echo never came, freeing the ones behind it."""
        delay = max(0.0, deadline - time.time()) if deadline is not None else _RECEIPT_TIMEOUT_S
        await asyncio.sleep(delay)
        await self._settle_unconfirmed(
            session_id,
            item_id,
            pending_id,
            expected_deadline=deadline,
        )

    async def _settle_unconfirmed(
        self,
        session_id: str,
        item_id: str,
        pending_id: str | None = None,
        *,
        expected_deadline: float | None = None,
    ) -> bool:
        """Fail a submitted input whose transcript echo never came, freeing the ones behind it."""
        conv = await asyncio.to_thread(self.conversations.get_conversation, session_id)
        if conv is None:
            return False
        if expected_deadline is not None and (
            conv.archived or conv.labels.get(STARTUP_LABEL) == "cancelled"
        ):
            return False
        cancelled = conv.labels.get(STARTUP_LABEL) == "cancelled"
        transition_kwargs: dict[str, Any] = {
            "expected": "incomplete",
            "status": None if cancelled else "failed",
        }
        if expected_deadline is not None:
            transition_kwargs["expected_labels"] = {STARTUP_LABEL: conv.labels.get(STARTUP_LABEL)}
            transition_kwargs["expected_receipt_deadline"] = expected_deadline
        # The echo replaces the row, so only an input still awaiting it changes here.
        if not await asyncio.to_thread(
            self.conversations.transition_pending_input,
            session_id,
            item_id,
            **transition_kwargs,
        ):
            # Delivery can mark the session ready between our read and expiry.
            # Retry only that advance, keeping the original claim's deadline.
            if expected_deadline is None or conv.labels.get(STARTUP_LABEL) != "pending":
                return False
            conv = await asyncio.to_thread(self.conversations.get_conversation, session_id)
            if conv is None or conv.archived or conv.labels.get(STARTUP_LABEL) != "ready":
                return False
            transition_kwargs["expected_labels"] = {STARTUP_LABEL: "ready"}
            if not await asyncio.to_thread(
                self.conversations.transition_pending_input,
                session_id,
                item_id,
                **transition_kwargs,
            ):
                return False
        # Its queued bubble now renders from the failed row instead.
        resolved_pending_id = (
            pending_id
            or pending_inputs.pending_id_for_stable_id(session_id, item_id)
            or pending_inputs.make_pending_id(session_id, item_id)
        )
        pending_inputs.resolve(session_id, resolved_pending_id)
        if not cancelled:
            await self._report_failure(
                session_id, f"unconfirmed_{item_id}", _UNCONFIRMED_INPUT_NOTE, publish_status=False
            )
        if not wake_session_drain(session_id) and conv.host_id is not None:
            wake_startup_worker(conv.host_id)
        return True

    async def retry(self, session_id: str) -> bool:
        changed = False
        for item in await asyncio.to_thread(self.conversations.list_pending_inputs, session_id):
            if item.status == "failed":
                changed |= await asyncio.to_thread(
                    self.conversations.transition_pending_input,
                    session_id,
                    item.id,
                    expected="failed",
                    status="in_progress",
                )
        return changed

    async def cancel(
        self,
        session_id: str,
        *,
        settle_peer_records: bool = True,
        app: Any = None,
    ) -> bool:
        """Cancel saved inputs; return whether startup was cancelled before dispatch."""
        from omnigent.server.turn_recovery import cancel_turn_recovery

        await cancel_turn_recovery(self.conversations, session_id)
        fenced_before_dispatch = (
            await self.cancel_attempt(session_id) if self.cancel_attempt is not None else False
        )
        items = await asyncio.to_thread(self.conversations.list_pending_inputs, session_id)
        conv = await asyncio.to_thread(self.conversations.get_conversation, session_id)
        if not items and (conv is None or conv.labels.get(STARTUP_LABEL) != "pending"):
            return fenced_before_dispatch
        cancelled_before_dispatch = (
            conv is not None and conv.labels.get(STARTUP_LABEL) == "pending"
        )
        key = (current_workspace_id(), session_id)
        deleted: list[ConversationItem] = []
        settle_kwargs: dict[str, Any] = (
            {"cancelled_out": deleted}
            if settle_peer_records and self.peer_message_store is not None
            else {}
        )
        interrupted = await to_thread_joined(
            self.conversations.settle_pending_inputs,
            session_id,
            cancel=True,
            **settle_kwargs,
        )
        task = self._deliveries.get(key)
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        for item_id in interrupted:
            pending_inputs.mark_interrupted(
                session_id, [pending_inputs.make_pending_id(session_id, item_id)]
            )
            self._watch_receipt(session_id, item_id)
        from omnigent.server.host_load_queue import INITIAL_INPUT_ID_LABEL

        tracked_id = conv.labels.get(INITIAL_INPUT_ID_LABEL) if conv is not None else None
        raw_initial = conv.labels.get("omnigent.initial_message") if conv is not None else None
        if (
            tracked_id is not None
            and raw_initial is not None
            and any(item.id == tracked_id for item in items)
        ):
            with contextlib.suppress(ValueError):
                parsed = json.loads(raw_initial)
                if isinstance(parsed, dict) and parsed.get("status") in {"pending", "queued"}:
                    await asyncio.to_thread(
                        self.conversations.compare_and_set_label,
                        session_id,
                        "omnigent.initial_message",
                        raw_initial,
                        json.dumps({"status": "cancelled"}),
                    )
        if (drain := self._drains.get(key)) is not None and not drain[0].done():
            drain[1].set()
        if deleted:
            await settle_cancelled_peer_inputs(
                self.peer_message_store,
                self.conversations,
                session_id,
                deleted,
                app=app if app is not None else self._app,
            )
        return cancelled_before_dispatch and not await asyncio.to_thread(
            self.conversations.list_pending_inputs, session_id
        )

    async def _report_failure(
        self, session_id: str, failure_id: str, message: str, *, publish_status: bool = True
    ) -> None:
        """Record a startup failure in the transcript and, by default, the session's status."""
        from omnigent.server.routes.sessions import _publish_sandbox_status, _publish_status

        if await asyncio.to_thread(self.conversations.get_conversation, session_id) is None:
            return

        await asyncio.to_thread(
            self.conversations.append,
            session_id,
            [
                NewConversationItem(
                    type="error",
                    response_id=f"startup_{failure_id}",
                    stable_id=uuid5(
                        NAMESPACE_URL, f"startup-failure:{session_id}:{failure_id}"
                    ).hex,
                    data=ErrorData(
                        source="execution", code="startup_input_failed", message=message
                    ),
                )
            ],
        )
        if publish_status:
            _publish_sandbox_status(session_id, "failed", message)
            _publish_status(session_id, "failed", failure_origin="startup_input_failed")

    async def shutdown(self) -> None:
        tasks = [
            *(task for _, task, _ in self._workers.values()),
            *(task for _, task in self._runner_workers.values()),
            *(task for task, _ in self._drains.values()),
            *self._deliveries.values(),
            *self._receipt_watches.values(),
        ]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._workers.clear()
        self._runner_workers.clear()
        self._drains.clear()
