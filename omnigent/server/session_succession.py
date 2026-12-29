"""Server side of session succession: the durable phase engine.

One receipt (``session_successions`` row) records a top-level session
handing its live children to a successor. The store move
(``reassign_live_children``) writes the receipt at phase ``moved`` in the
same transaction that reparents the children; this module runs every later
phase and commits each one before the next starts, so a crash leaves a
receipt a resume trigger can pick up:

``moved → rekeyed → opened → released → cards_closed → archived → done``

Resumers are serialized per receipt with an in-process lock; a runner that
is not ready yet keeps the receipt at ``moved`` and gets a bounded in-process
retry on top of the runner-connect and startup triggers.
Archived successors and offline successor runners park at their current
phase until a later external trigger; repeated scans do not log failures.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections.abc import Iterator
from contextlib import AsyncExitStack
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4
from weakref import WeakValueDictionary

import httpx
from sqlalchemy.exc import IntegrityError

from omnigent.db.db_models import LABEL_VALUE_MAX_LEN
from omnigent.db.utils import generate_task_id, now_epoch
from omnigent.db.workspace_cache import WorkspaceScopedCache
from omnigent.entities import Conversation, ErrorData, MessageData, NewConversationItem
from omnigent.entities.session_resources import terminal_resource_id
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.mcp_selection import MCP_SELECTION_PREFIX
from omnigent.native._native_session_labels import replacement_session_labels
from omnigent.native.native_terminal import url_component
from omnigent.runner.routing import RunnerRouter
from omnigent.runtime import pending_elicitations, session_stream
from omnigent.server.auth import RESERVED_USER_LOCAL
from omnigent.server.child_approvals import can_announce_offer, card_lock
from omnigent.server.child_cap import CHILD_CAP_LABEL_KEY
from omnigent.server.handover_notes import handover_stable_id
from omnigent.server.host_registry import RunnerExitReports
from omnigent.server.routes._sessions.common import (
    _LAST_TASK_ERROR_CODE_LABEL_KEY,
    _LAST_TASK_ERROR_MESSAGE_LABEL_KEY,
)
from omnigent.server.routes._sessions.helpers import (
    _get_runner_client,
    _message_text,
    _publish_and_persist_resource_event,
    _publish_child_status_to_parent,
    _publish_elicitation_request_to_ancestors,
    _publish_elicitation_resolved,
    _publish_external_conversation_item,
    _publish_session_superseded,
    _session_status_from_cache,
    _signal_harness_elicitation_resolved_by_id,
)
from omnigent.server.routes._sessions.orchestration import (
    _answer_history_id,
    _get_relay_auto_rotation_app_state,
    _post_system_message,
)
from omnigent.server.runner_session_init import runner_archive_states_for_conversation
from omnigent.server.schemas import SessionCreatedEvent
from omnigent.stores.conversation_store import (
    _INSTANCE_SCOPED_LABEL_KEYS,
    EXTRACTIVE_HANDOVER_REQUESTED_LABEL_KEY,
    HANDOVER_ITEM_LABEL_KEY,
    QUOTA_STOPPED_AT_LABEL_KEY,
    ROTATE_REQUESTED_LABEL_KEY,
    ROTATION_SUCCESSOR_LABEL_KEY,
    RUN_INTERRUPTED_AT_LABEL_KEY,
    SUCCEEDED_BY_LABEL_KEY,
    SUCCEEDS_LABEL_KEY,
    ConversationLabelConditionFailed,
    ConversationStore,
    DetachedCard,
    LabelGroupChange,
    SessionSuccession,
)
from omnigent.stores.file_store import FileStore
from omnigent.stores.peer_message_store import PeerMessageStore
from omnigent.stores.scheduled_task_store import ScheduledTaskStore

_logger = logging.getLogger(__name__)

# States in which a peer message has not reached its receiver yet. A record
# being delivered inline (``delivering``) or already delivered stays with the
# receiver it reached — only records that can still be routed move.
_PEER_UNDELIVERED_STATES: tuple[str, ...] = ("pending", "queued", "held")

# Bounded in-process retry for a stalled phase (successor runner not ready,
# runner unreachable, wake not delivered); runner-connect and startup
# triggers remain after it gives up.
_RETRY_BACKOFFS_S: tuple[float, ...] = (2.0, 4.0, 8.0, 16.0, 30.0)

_scheduled_send_locks: WorkspaceScopedCache[str, asyncio.Lock] = WorkspaceScopedCache(
    WeakValueDictionary
)

# One resumer lock per receipt; a phase is never run concurrently in-process.
# custom-lint: disable-next=workspace-scoped-cache -- keyed by server-generated uuid4 receipt id
_resumer_locks: dict[str, asyncio.Lock] = {}
# custom-lint: disable-next=workspace-scoped-cache -- keyed by server-generated uuid4 receipt id
_retry_attempts: dict[str, int] = {}
# custom-lint: disable-next=workspace-scoped-cache -- keyed by server-generated uuid4 receipt id
_retry_tasks: dict[str, asyncio.Task[None]] = {}


def scheduled_send_lock(session_id: str) -> asyncio.Lock:
    """Order continued sends and succession moves on this server process."""
    return _scheduled_send_locks.setdefault(session_id, asyncio.Lock())


def copy_succession_file(file_store: FileStore, file_id: str, old_id: str, new_id: str) -> str:
    """Give the successor a session-scoped reference to an attachment from the source."""
    source = file_store.get(file_id, session_id=old_id)
    if source is None:
        raise OmnigentError(
            "Attachment not found in the previous session", code=ErrorCode.NOT_FOUND
        )
    new_file_id = hashlib.sha256(f"succession-file:{file_id}:{new_id}".encode()).hexdigest()[:32]
    if file_store.get(new_file_id, session_id=new_id) is None:
        try:
            file_store.create(
                filename=source.filename,
                bytes=source.bytes,
                content_type=source.content_type,
                session_id=new_id,
                file_id=new_file_id,
                blob_key=source.blob_key or source.id,
                source_metadata=source.source_metadata,
            )
        except IntegrityError:
            if file_store.get(new_file_id, session_id=new_id) is None:
                raise
    return new_file_id


async def commit_succession_move(
    store: ConversationStore,
    old_id: str,
    new_id: str,
    receipt_id: str,
    *,
    reverse_of: bool,
    allow_empty: bool,
    extractive_handover: bool = False,
    require_stopped: bool = False,
) -> None:
    async def move() -> None:
        async with AsyncExitStack() as locks:
            # An undo can also change the target's forward link.
            for session_id in sorted({old_id, new_id}):
                await locks.enter_async_context(scheduled_send_lock(session_id))
            await asyncio.to_thread(
                store.reassign_live_children,
                old_id,
                new_id,
                receipt_id,
                reverse_of=reverse_of,
                allow_empty=allow_empty,
                extractive_handover=extractive_handover,
                require_stopped=require_stopped,
            )

    # Cancelling the HTTP waiter cannot stop a move already running in a thread.
    await asyncio.shield(move())


_CLAUDE_TERMINAL = terminal_resource_id("claude", "main")
_CLAUDE_TRANSFER_RECORD = "omnigent.auto_rotation_state.claude_transfer_confirmation"
_CLAUDE_TRANSFER_RESULT = f"{_CLAUDE_TRANSFER_RECORD}.result."
_claude_transfer_locks: WorkspaceScopedCache[str, asyncio.Lock] = WorkspaceScopedCache(
    WeakValueDictionary
)
_claude_transfer_retries: WorkspaceScopedCache[str, asyncio.Task[None]] = WorkspaceScopedCache(
    dict
)


@dataclass(frozen=True)
class _ClaudeTransferRecord:
    target: str
    runner_id: str
    instance: str

    @classmethod
    def read(cls, source: Conversation) -> _ClaudeTransferRecord | None:
        raw = source.labels.get(_CLAUDE_TRANSFER_RECORD)
        if raw is None:
            return None
        return cls(*json.loads(raw))

    def encode(self) -> str:
        return json.dumps([self.target, self.runner_id, self.instance], separators=(",", ":"))


def _claude_transfer_result(source: Conversation, target: str) -> dict[str, Any] | None:
    parts = sorted(
        (int(key.removeprefix(_CLAUDE_TRANSFER_RESULT)), part)
        for key, part in source.labels.items()
        if key.startswith(_CLAUDE_TRANSFER_RESULT)
    )
    if not parts:
        return None
    saved_target, terminal = json.loads("".join(part for _, part in parts))
    return terminal if saved_target == target else None


async def _save_claude_transfer_result(
    store: ConversationStore, old_id: str, new_id: str, terminal: dict[str, Any]
) -> None:
    encoded = json.dumps([new_id, terminal], separators=(",", ":"))
    updates = {
        f"{_CLAUDE_TRANSFER_RESULT}{i // LABEL_VALUE_MAX_LEN}": encoded[
            i : i + LABEL_VALUE_MAX_LEN
        ]
        for i in range(0, len(encoded), LABEL_VALUE_MAX_LEN)
    }
    await asyncio.to_thread(
        store.mutate_label_group,
        old_id,
        _CLAUDE_TRANSFER_RESULT,
        lambda labels: LabelGroupChange(upserts=updates, deletes=set(labels) - updates.keys()),
    )


def committed_claude_transfer(source: Conversation) -> bool:
    """Identify this receipt path without affecting input to an uncommitted source."""
    successor = source.labels.get(SUCCEEDED_BY_LABEL_KEY)
    return bool(successor and _claude_transfer_result(source, successor))


def is_requested_claude_transfer(
    old: Conversation, new: Conversation, terminal_id: str = _CLAUDE_TERMINAL
) -> bool:
    if terminal_id != _CLAUDE_TERMINAL or new.labels.get(SUCCEEDS_LABEL_KEY) != old.id:
        return False
    successor = old.labels.get(SUCCEEDED_BY_LABEL_KEY)
    if successor is not None:
        return successor == new.id and committed_claude_transfer(old)
    requested_revision = old.labels.get(ROTATE_REQUESTED_LABEL_KEY)
    if requested_revision != str(old.archive_revision):
        return False
    try:
        prepared = json.loads(old.labels.get(ROTATION_SUCCESSOR_LABEL_KEY, "null"))
    except ValueError:
        return False
    return (
        isinstance(prepared, dict)
        and prepared.get("id") == new.id
        and str(prepared.get("revision")) == requested_revision
    )


def released_claude_answer_target(store: ConversationStore, session_id: str) -> str | None:
    """Keep saved answers behind the opening once a requested transfer commits."""
    from omnigent.server.routes.sessions.routes_peer import _SUCCESSOR_MAX_HOPS

    for hop in range(_SUCCESSOR_MAX_HOPS + 1):
        source = store.get_conversation(session_id)
        if source is None:
            return None
        successor = source.labels.get(SUCCEEDED_BY_LABEL_KEY)
        if not successor or (hop == 0 and not committed_claude_transfer(source)):
            return session_id
        receipt = store.get_succession(session_id, successor)
        if receipt is None or receipt.phase not in {
            "released",
            "cards_closed",
            "archived",
            "done",
        }:
            return None
        session_id = successor
    return None


def _terminal_path(session_id: str) -> str:
    return f"/v1/sessions/{url_component(session_id)}/resources/terminals/{_CLAUDE_TERMINAL}"


def _terminal_instance(payload: dict[str, Any]) -> str | None:
    metadata = payload.get("metadata")
    if isinstance(metadata, dict) and metadata.get("running") is True:
        instance = metadata.get("instance_id")
        if isinstance(instance, str) and instance:
            return instance
    return None


async def _live_terminal(client: httpx.AsyncClient, session_id: str) -> dict[str, Any]:
    async with asyncio.timeout(10.0):
        response = await client.get(_terminal_path(session_id), timeout=10.0)
    if response.status_code == 404:
        return {}
    response.raise_for_status()
    return response.json()


async def _move_claude_instance(
    client: httpx.AsyncClient, old_id: str, new_id: str, instance: str
) -> tuple[int, dict[str, Any]]:
    try:
        async with asyncio.timeout(30.0):
            response = await client.post(
                f"{_terminal_path(old_id)}/transfer",
                json={"target_session_id": new_id, "expected_instance_id": instance},
                timeout=30.0,
            )
    except (httpx.HTTPError, ConnectionError, TimeoutError):
        payload = await _live_terminal(client, new_id)
        if _terminal_instance(payload) != instance:
            raise
        return 200, payload
    if response.is_error:
        payload = await _live_terminal(client, new_id)
        if _terminal_instance(payload) == instance:
            return 200, payload
        if response.status_code in (404, 409):
            return response.status_code, response.json()
        raise ConnectionError("Runner did not settle the Claude terminal transfer")
    payload = response.json()
    if _terminal_instance(payload) != instance:
        raise ConnectionError("Runner did not confirm the prepared Claude terminal instance")
    return 200, payload


def _claude_runner_exited(reports: RunnerExitReports | None, runner_id: str) -> bool:
    return reports is not None and reports.get(runner_id) is not None


async def transfer_requested_claude_terminal(
    old_id: str,
    new_id: str,
    *,
    conversation_store: ConversationStore,
    runner_router: RunnerRouter | None,
    peer_message_store: PeerMessageStore | None,
    scheduled_task_store: ScheduledTaskStore | None,
    archive_cleanup: Any,
    runner_exit_reports: RunnerExitReports | None = None,
    recovery: _ClaudeTransferRecord | None = None,
    expected_instance_id: str | None = None,
) -> tuple[int, dict[str, Any]]:
    """Commit only a move confirmed for the recorded terminal instance."""
    store = conversation_store
    dependencies = {
        "conversation_store": store,
        "runner_router": runner_router,
        "peer_message_store": peer_message_store,
        "scheduled_task_store": scheduled_task_store,
        "archive_cleanup": archive_cleanup,
    }
    conflict: dict[str, Any] = {
        "error": {"message": "The terminal handover could not be confirmed"}
    }

    def drive(receipt: SessionSuccession) -> None:
        existing = _retry_tasks.get(receipt.id)
        if receipt.phase in {"done", "void"} or (existing is not None and not existing.done()):
            return
        if _retry_attempts.get(receipt.id, 0) >= len(_RETRY_BACKOFFS_S):
            _retry_attempts.pop(receipt.id, None)
        _schedule_retry(receipt.id, **dependencies)

    async def reconcile(record: _ClaudeTransferRecord) -> None:
        for delay in _RETRY_BACKOFFS_S:
            await asyncio.sleep(delay)
            try:
                await transfer_requested_claude_terminal(
                    old_id,
                    new_id,
                    **dependencies,
                    runner_exit_reports=runner_exit_reports,
                    recovery=record,
                )
            except (httpx.HTTPError, ConnectionError, TimeoutError):
                continue
            except Exception:
                _logger.exception("Could not resume Claude transfer for %s", old_id)
                continue
            return

    def schedule_recovery(record: _ClaudeTransferRecord) -> None:
        existing = _claude_transfer_retries.get(old_id)
        if existing is not None and not existing.done():
            return
        task = asyncio.create_task(reconcile(record), name=f"claude-transfer-retry:{old_id}")
        _claude_transfer_retries[old_id] = task

        def forget(done: asyncio.Task[None]) -> None:
            if _claude_transfer_retries.get(old_id) is done:
                _claude_transfer_retries.pop(old_id, None)

        task.add_done_callback(forget)

    async def clear_record(record: _ClaudeTransferRecord) -> None:
        await asyncio.to_thread(
            store.compare_and_set_label, old_id, _CLAUDE_TRANSFER_RECORD, record.encode(), None
        )

    async def finish(
        receipt: SessionSuccession, record: _ClaudeTransferRecord, payload: dict[str, Any]
    ) -> None:
        drive(receipt)
        for session_id, action, resource in (
            (old_id, "deleted", None),
            (new_id, "created", payload),
        ):
            stable_id = hashlib.sha256(
                f"claude-transfer:{receipt.id}:{action}".encode()
            ).hexdigest()[:32]
            _publish_and_persist_resource_event(
                session_id,
                f"session.resource.{action}",
                _CLAUDE_TERMINAL,
                "terminal",
                store,
                resource,
                stable_id=stable_id,
            )
        await clear_record(record)

    async with _claude_transfer_locks.setdefault(old_id, asyncio.Lock()):
        old, new = await asyncio.gather(
            asyncio.to_thread(store.get_conversation, old_id),
            asyncio.to_thread(store.get_conversation, new_id),
        )
        if old is None:
            return 409, conflict
        record = _ClaudeTransferRecord.read(old)
        payload = _claude_transfer_result(old, new_id)
        try:
            if old.labels.get(SUCCEEDED_BY_LABEL_KEY) == new_id and payload is not None:
                if (
                    expected_instance_id is not None
                    and _terminal_instance(payload) != expected_instance_id
                ):
                    return 409, conflict
                receipt = await asyncio.to_thread(store.get_succession, old_id, new_id)
                if receipt is None:
                    raise RuntimeError("Confirmed Claude transfer has no succession receipt")
                if record is not None and record.target == new_id:
                    await finish(receipt, record, payload)
                else:
                    drive(receipt)
                return 200, payload
            if recovery is not None and record != recovery:
                return 409, conflict
            if (
                expected_instance_id is not None
                and record is not None
                and record.target == new_id
                and record.instance != expected_instance_id
            ):
                return 409, conflict
            if record is not None and (
                record.target != new_id or _terminal_instance(payload or {}) != record.instance
            ):
                exited = _claude_runner_exited(runner_exit_reports, record.runner_id)
                rebound = (
                    old.runner_id is not None
                    and old.runner_id != record.runner_id
                    and new is not None
                    and new.runner_id == old.runner_id
                )
                if exited or rebound:
                    await clear_record(record)
                    record = None
                    if recovery is not None or not rebound:
                        return 409, conflict
            if new is None or new.archived or not is_requested_claude_transfer(old, new):
                return 409, conflict
            if record is not None and record.target != new_id:
                record = None
            if record is None or _terminal_instance(payload or {}) != record.instance:
                runner_id = record.runner_id if record is not None else old.runner_id
                can_move = not old.archived and runner_id == old.runner_id == new.runner_id
                if runner_id is None or (record is None and not can_move):
                    return 409, conflict
                client = await _get_runner_client(
                    old_id, runner_router, conversation=replace(old, runner_id=runner_id)
                )
                if client is None:
                    raise ConnectionError("The original Claude transfer runner is not connected")
                if record is None:
                    instance = _terminal_instance(await _live_terminal(client, old_id))
                    if instance is None:
                        return 404, {}
                    if expected_instance_id is not None and instance != expected_instance_id:
                        return 409, conflict
                    record = _ClaudeTransferRecord(new_id, runner_id, instance)
                    await asyncio.to_thread(
                        store.set_labels,
                        old_id,
                        {
                            _CLAUDE_TRANSFER_RECORD: record.encode(),
                        },
                    )
                payload = await _live_terminal(client, new_id)
                if _terminal_instance(payload) != record.instance:
                    if recovery is not None or not can_move:
                        raise ConnectionError(
                            "Runner has not confirmed the Claude terminal transfer"
                        )
                    status, payload = await _move_claude_instance(
                        client, old_id, new_id, record.instance
                    )
                    if status != 200:
                        await clear_record(record)
                        return status, payload
                await _save_claude_transfer_result(store, old_id, new_id, payload)
            assert record is not None and payload is not None
            current_old, current_new = await asyncio.gather(
                asyncio.to_thread(store.get_conversation, old_id),
                asyncio.to_thread(store.get_conversation, new_id),
            )
            if (
                current_old is None
                or current_new is None
                or current_new.archived
                or not is_requested_claude_transfer(current_old, current_new)
            ):
                return 409, conflict
            # A prepared successor already opts into retiring an empty source.
            receipt_id = uuid4().hex
            await commit_succession_move(
                store, old_id, new_id, receipt_id, reverse_of=False, allow_empty=True
            )
            receipt = await asyncio.to_thread(store.get_succession, old_id, new_id)
            if receipt is None:
                raise RuntimeError("Confirmed Claude transfer has no succession receipt")
            await finish(receipt, record, payload)
            return 200, payload
        except Exception:
            if record is not None:
                schedule_recovery(record)
            raise


async def _recover_claude_transfers(
    store: ConversationStore,
    runner_router: RunnerRouter | None,
    peer_message_store: PeerMessageStore | None,
    scheduled_task_store: ScheduledTaskStore | None,
    archive_cleanup: Any,
    runner_id: str | None = None,
    runner_exit_reports: RunnerExitReports | None = None,
) -> None:
    records = await asyncio.to_thread(store.list_label_values, _CLAUDE_TRANSFER_RECORD)
    for old_id, raw in records.items():
        try:
            record = _ClaudeTransferRecord(*json.loads(raw))
            if runner_id is not None and runner_id != record.runner_id:
                continue
            await transfer_requested_claude_terminal(
                old_id,
                record.target,
                conversation_store=store,
                runner_router=runner_router,
                peer_message_store=peer_message_store,
                scheduled_task_store=scheduled_task_store,
                archive_cleanup=archive_cleanup,
                runner_exit_reports=runner_exit_reports,
                recovery=record,
            )
        except (ConnectionError, httpx.HTTPError, TimeoutError):
            continue
        except Exception:
            _logger.exception("Could not reconcile Claude transfer for %s", old_id)


class _SuccessionParked(RuntimeError):
    """A lifecycle prerequisite needs an external change before resuming."""


class _OpeningSuperseded(Exception):
    """A different resumer has already prepared a newer snapshot."""


@dataclass
class _RunnerGroup:
    """One runner's client plus the succession sessions it holds."""

    client: httpx.AsyncClient | None
    child_only: bool = False
    session_ids: list[str] = field(default_factory=list)


async def advance_succession(
    receipt_id: str,
    *,
    conversation_store: ConversationStore,
    runner_router: RunnerRouter | None,
    peer_message_store: PeerMessageStore | None,
    scheduled_task_store: ScheduledTaskStore | None = None,
    archive_cleanup: Any = None,
) -> SessionSuccession:
    """
    Run one receipt through every phase it can reach, then stop.

    Each phase commits its result with a phase compare-and-set before the
    next starts. A phase that stops early (runner not ready, transport
    failure) leaves the receipt where it was and records the error; the next
    trigger resumes there. Archived or offline successors park without an
    in-process retry. The returned receipt is the freshest row read.

    :param receipt_id: Receipt row id, e.g. ``"3f2a...hex"``.
    :param conversation_store: Store owning the receipt and conversations.
    :param runner_router: Router resolving each session's runner client.
    :param peer_message_store: Durable peer-message store, or ``None`` when
        peer messaging is off.
    :param scheduled_task_store: Store for continuing automations, when configured.
    :returns: The receipt at its resting phase.
    :raises OmnigentError: When the receipt no longer exists.
    """
    lock = _lock_for(receipt_id)
    async with lock:
        while True:
            receipt = await asyncio.to_thread(conversation_store.get_succession_by_id, receipt_id)
            if receipt is None:
                raise OmnigentError(
                    f"succession receipt {receipt_id!r} does not exist",
                    code=ErrorCode.NOT_FOUND,
                )
            phase = receipt.phase
            try:
                if phase == "void":
                    return receipt
                receipt = await _retire_stale(receipt, conversation_store)
                if receipt.phase == "void":
                    return receipt
                if phase == "done":
                    return await _replay_deferred(
                        receipt,
                        conversation_store=conversation_store,
                        runner_router=runner_router,
                        peer_message_store=peer_message_store,
                        archive_cleanup=archive_cleanup,
                    )
                if phase in {"moved", "rekeyed", "opened"}:
                    successor = await asyncio.to_thread(
                        conversation_store.get_conversation, receipt.new_id
                    )
                    if successor is not None and successor.archived:
                        raise _SuccessionParked(f"successor {receipt.new_id!r} is archived")
                if phase == "moved":
                    receipt = await _phase_rekey(
                        receipt,
                        conversation_store=conversation_store,
                        runner_router=runner_router,
                        peer_message_store=peer_message_store,
                        scheduled_task_store=scheduled_task_store,
                        archive_cleanup=archive_cleanup,
                    )
                elif phase == "rekeyed":
                    receipt = await _phase_open(
                        receipt,
                        conversation_store=conversation_store,
                        runner_router=runner_router,
                        peer_message_store=peer_message_store,
                        scheduled_task_store=scheduled_task_store,
                    )
                elif phase == "opened":
                    receipt = await _phase_release(
                        receipt,
                        conversation_store=conversation_store,
                        runner_router=runner_router,
                    )
                elif phase == "released":
                    receipt = await _phase_close_questions(
                        receipt,
                        conversation_store=conversation_store,
                        runner_router=runner_router,
                    )
                elif phase == "cards_closed":
                    receipt = await _phase_archive(
                        receipt,
                        conversation_store=conversation_store,
                        scheduled_task_store=scheduled_task_store,
                        archive_cleanup=archive_cleanup,
                    )
                elif phase == "archived":
                    receipt = await _phase_publish_done(
                        receipt,
                        conversation_store=conversation_store,
                    )
                else:
                    return receipt
            except asyncio.CancelledError:
                raise
            except _OpeningSuperseded:
                return await _read(conversation_store, receipt.id) or receipt
            except _SuccessionParked as exc:
                if phase == "rekeyed" and receipt.questions is None:
                    receipt = await _advance(
                        receipt,
                        phase,
                        conversation_store=conversation_store,
                        questions=_open_questions(receipt.old_id),
                        error=receipt.error,
                    )
                if receipt.error == f"{type(exc).__name__}: {exc}"[:4000]:
                    return receipt
                _logger.info(
                    "Succession %s parked in phase %s: %s",
                    receipt.id,
                    phase,
                    exc,
                    extra={"session_id": receipt.old_id},
                )
                return await _record_phase_error(receipt, exc, conversation_store)
            except Exception as exc:
                # The failure is stored on the receipt; the next trigger resumes there.
                _logger.exception(
                    "Succession %s failed in phase %s",
                    receipt.id,
                    phase,
                    extra={"session_id": receipt.old_id},
                )
                _schedule_retry(
                    receipt.id,
                    conversation_store=conversation_store,
                    runner_router=runner_router,
                    peer_message_store=peer_message_store,
                    scheduled_task_store=scheduled_task_store,
                    archive_cleanup=archive_cleanup,
                )
                return await _record_phase_error(receipt, exc, conversation_store)
            if receipt.phase == phase:
                return receipt
            _retry_attempts.pop(receipt.id, None)


async def resume_unfinished_successions(
    *,
    conversation_store: ConversationStore,
    runner_router: RunnerRouter | None,
    peer_message_store: PeerMessageStore | None,
    scheduled_task_store: ScheduledTaskStore | None = None,
    archive_cleanup: Any = None,
    runner_exit_reports: RunnerExitReports | None = None,
) -> None:
    """
    Advance every unfinished receipt past ``planned``; never raises.

    The server-startup trigger: receipts already in a phase that changed
    state resume, while a receipt still at ``planned`` had nothing committed
    and is abandoned.

    :param conversation_store: Store owning the receipts.
    :param runner_router: Router resolving each session's runner client.
    :param peer_message_store: Durable peer-message store, or ``None``.
    """
    try:
        await _recover_claude_transfers(
            conversation_store,
            runner_router,
            peer_message_store,
            scheduled_task_store,
            archive_cleanup,
            runner_exit_reports=runner_exit_reports,
        )
        receipts = await _resumable_receipts(conversation_store)
    except Exception:
        # A failed startup scan must not break boot.
        _logger.exception("Succession startup scan failed")
        return
    for receipt in receipts:
        if receipt.phase == "planned":
            continue
        await _resume_one(
            receipt.id,
            conversation_store=conversation_store,
            runner_router=runner_router,
            peer_message_store=peer_message_store,
            scheduled_task_store=scheduled_task_store,
            archive_cleanup=archive_cleanup,
        )


async def resume_successions_for_runner(
    runner_id: str,
    *,
    conversation_store: ConversationStore,
    runner_router: RunnerRouter | None,
    peer_message_store: PeerMessageStore | None,
    scheduled_task_store: ScheduledTaskStore | None = None,
    archive_cleanup: Any = None,
    runner_exit_reports: RunnerExitReports | None = None,
) -> None:
    """
    Resume unfinished receipts whose successor is bound to a runner; never raises.

    The runner-connect trigger: a successor whose runner just came online is
    exactly the case the ``moved`` readiness gate waits for.

    :param runner_id: The runner that just connected.
    :param conversation_store: Store owning the receipts.
    :param runner_router: Router resolving each session's runner client.
    :param peer_message_store: Durable peer-message store, or ``None``.
    """
    try:
        await _recover_claude_transfers(
            conversation_store,
            runner_router,
            peer_message_store,
            scheduled_task_store,
            archive_cleanup,
            runner_id=runner_id,
            runner_exit_reports=runner_exit_reports,
        )
        if _claude_runner_exited(runner_exit_reports, runner_id):
            return  # A process-exit wake only reconciles outstanding transfer records.
        receipts = await _resumable_receipts(conversation_store)
    except Exception:
        # A failed scan must not break the connect hook.
        _logger.exception("Succession scan failed for runner %s", runner_id)
        return
    for receipt in receipts:
        if receipt.phase == "planned":
            continue
        try:
            successor = await asyncio.to_thread(
                conversation_store.get_conversation, receipt.new_id
            )
        except Exception:
            # One unreadable receipt must not stop the rest.
            _logger.exception("Succession resume could not read successor %s", receipt.new_id)
            continue
        deferred_ids = {entry["runner_id"] for entry in receipt.deferred_runners or []}
        if (
            successor is None or successor.runner_id != runner_id
        ) and runner_id not in deferred_ids:
            continue
        await _resume_one(
            receipt.id,
            conversation_store=conversation_store,
            runner_router=runner_router,
            peer_message_store=peer_message_store,
            scheduled_task_store=scheduled_task_store,
            archive_cleanup=archive_cleanup,
        )


async def _resumable_receipts(store: ConversationStore) -> list[SessionSuccession]:
    unfinished = await asyncio.to_thread(store.list_unfinished_successions)
    deferred = await asyncio.to_thread(store.list_deferred_successions)
    return list({receipt.id: receipt for receipt in [*unfinished, *deferred]}.values())


async def _retire_stale(receipt: SessionSuccession, store: ConversationStore) -> SessionSuccession:
    old = await asyncio.to_thread(store.get_conversation, receipt.old_id)
    successor_id = old.labels.get(SUCCEEDED_BY_LABEL_KEY) if old is not None else None
    if successor_id == receipt.new_id:
        return receipt
    return await _advance(
        receipt,
        "void",
        conversation_store=store,
        deferred_runners=None,
        error=f"old session succeeded_by is {successor_id!r}, expected {receipt.new_id!r}",
    )


async def _resume_one(
    receipt_id: str,
    *,
    conversation_store: ConversationStore,
    runner_router: RunnerRouter | None,
    peer_message_store: PeerMessageStore | None,
    scheduled_task_store: ScheduledTaskStore | None = None,
    archive_cleanup: Any = None,
) -> None:
    """Resume one receipt, logging instead of raising."""
    try:
        await advance_succession(
            receipt_id,
            conversation_store=conversation_store,
            runner_router=runner_router,
            peer_message_store=peer_message_store,
            scheduled_task_store=scheduled_task_store,
            archive_cleanup=archive_cleanup,
        )
    except Exception:
        # Triggers are best-effort by contract.
        _logger.exception("Succession resume failed for receipt %s", receipt_id)


def _lock_for(receipt_id: str) -> asyncio.Lock:
    """Return the in-process resumer lock for one receipt."""
    lock = _resumer_locks.get(receipt_id)
    if lock is None:
        lock = asyncio.Lock()
        _resumer_locks[receipt_id] = lock
    return lock


async def _record_phase_error(
    receipt: SessionSuccession,
    exc: Exception,
    conversation_store: ConversationStore,
) -> SessionSuccession:
    """Store the failure on the receipt without changing its phase."""
    message = f"{type(exc).__name__}: {exc}"[:4000]
    await asyncio.to_thread(
        conversation_store.update_succession,
        receipt.id,
        expected_phase=receipt.phase,
        phase=receipt.phase,
        error=message,
    )
    return await _read(conversation_store, receipt.id) or receipt


async def _read(
    conversation_store: ConversationStore,
    receipt_id: str,
) -> SessionSuccession | None:
    """Re-read a receipt after a write."""
    return await asyncio.to_thread(conversation_store.get_succession_by_id, receipt_id)


async def _advance(
    receipt: SessionSuccession,
    phase: str,
    *,
    conversation_store: ConversationStore,
    **fields: Any,
) -> SessionSuccession:
    """Compare-and-set the receipt to ``phase`` and return the fresh row."""
    fields.setdefault("error", None)
    if receipt.phase == "rekeyed" and phase in {"rekeyed", "opened"}:
        fields["expected_snapshot"] = receipt
    updated = await asyncio.to_thread(
        conversation_store.update_succession,
        receipt.id,
        expected_phase=receipt.phase,
        phase=phase,
        **fields,
    )
    current = await _read(conversation_store, receipt.id)
    if current is None:
        raise OmnigentError("Succession receipt no longer exists.", code=ErrorCode.NOT_FOUND)
    if not updated and current.phase == "rekeyed" and "opening" in fields:
        # The winning resumer owns this send. A stale preparer must not forward its copy.
        raise _OpeningSuperseded
    return current


def _opening_id(receipt: SessionSuccession) -> str:
    return hashlib.sha256(f"succession-wake:{receipt.id}".encode()).hexdigest()[:32]


async def _phase_rekey(
    receipt: SessionSuccession,
    *,
    conversation_store: ConversationStore,
    runner_router: RunnerRouter | None,
    peer_message_store: PeerMessageStore | None,
    scheduled_task_store: ScheduledTaskStore | None,
    archive_cleanup: Any,
) -> SessionSuccession:
    """``moved → rekeyed``: hand each holder of moved state to the successor."""
    groups = await _runner_groups(receipt, conversation_store, runner_router)
    # Every runner gets the full moved set: the successor's runner also holds
    # work entries for children hosted on the other runners and must rewrite
    # them all, while each runner applies only the archive states it owns.
    archive_states = await _archive_states(receipt.moved_ids, conversation_store)
    dropped: list[dict[str, Any]] = list(receipt.dropped or [])
    deferred = {entry["runner_id"]: entry for entry in receipt.deferred_runners or []}
    for runner_id, group in groups.items():
        if group.child_only and group.client is None:
            deferred[runner_id] = {"runner_id": runner_id, "session_ids": group.session_ids}
            receipt = await _advance(
                receipt,
                "moved",
                conversation_store=conversation_store,
                deferred_runners=list(deferred.values()),
            )
            continue
        if group.client is None:
            raise RuntimeError(f"runner {runner_id!r} offline during re-key")
        try:
            response = await group.client.post(
                f"/v1/sessions/{receipt.old_id}/succession",
                json={
                    "target_session_id": receipt.new_id,
                    "moved_ids": receipt.moved_ids,
                    "archive_states": archive_states,
                    "opening_id": _opening_id(receipt)
                    if receipt.new_id in group.session_ids
                    else None,
                },
                timeout=30.0,
            )
        except (httpx.HTTPError, ConnectionError) as exc:
            if group.child_only:
                deferred[runner_id] = {"runner_id": runner_id, "session_ids": group.session_ids}
                receipt = await _advance(
                    receipt,
                    "moved",
                    conversation_store=conversation_store,
                    deferred_runners=list(deferred.values()),
                )
                continue
            raise RuntimeError(f"runner unreachable during re-key: {exc}") from exc
        if response.status_code == 409:
            deferred.pop(runner_id, None)
            receipt = await _advance(
                receipt,
                "moved",
                conversation_store=conversation_store,
                deferred_runners=list(deferred.values()) or None,
            )
            _schedule_retry(
                receipt.id,
                conversation_store=conversation_store,
                runner_router=runner_router,
                peer_message_store=peer_message_store,
                scheduled_task_store=scheduled_task_store,
                archive_cleanup=archive_cleanup,
            )
            _logger.info(
                "Succession %s: successor not ready; retrying later",
                receipt.id,
                extra={"session_id": receipt.old_id},
            )
            return receipt
        if response.status_code >= 500 and group.child_only:
            deferred[runner_id] = {"runner_id": runner_id, "session_ids": group.session_ids}
            receipt = await _advance(
                receipt,
                "moved",
                conversation_store=conversation_store,
                deferred_runners=list(deferred.values()),
            )
            continue
        if response.status_code >= 400:
            raise RuntimeError(
                f"runner refused re-key ({response.status_code}): {response.text[:300]}"
            )
        try:
            body = response.json()
        except ValueError:
            body = {}
        for item in body.get("dropped") or []:
            if isinstance(item, dict):
                dropped.append(item)
        dropped.extend(_moved_timers(body))
        deferred.pop(runner_id, None)
        # A later runner's failure must not lose what an earlier runner
        # already cancelled: a retry calls that runner again, which has
        # nothing left to drop. Persist each report on the same phase.
        receipt = await _advance(
            receipt,
            "moved",
            conversation_store=conversation_store,
            dropped=dropped,
        )
    return await _advance(
        receipt,
        "rekeyed",
        conversation_store=conversation_store,
        dropped=dropped,
        deferred_runners=list(deferred.values()) or None,
    )


async def _phase_open(
    receipt: SessionSuccession,
    *,
    conversation_store: ConversationStore,
    runner_router: RunnerRouter | None,
    peer_message_store: PeerMessageStore | None,
    scheduled_task_store: ScheduledTaskStore | None,
) -> SessionSuccession:
    """``rekeyed → opened``: snapshot questions, retarget peers and tasks, post the opening."""
    successor = await asyncio.to_thread(conversation_store.get_conversation, receipt.new_id)
    if successor is not None and successor.runner_id is not None:
        client = await _get_runner_client(receipt.new_id, runner_router, conversation=successor)
        if client is None:
            raise _SuccessionParked(f"successor {receipt.new_id!r} runner is offline")
    old_conversation = await asyncio.to_thread(conversation_store.get_conversation, receipt.old_id)
    if old_conversation is None:
        raise RuntimeError(f"session {receipt.old_id!r} vanished during succession")
    if "text" in (receipt.opening or {}):
        return await _deliver_opening(receipt, conversation_store, runner_router)

    questions = (
        receipt.questions if receipt.questions is not None else _open_questions(receipt.old_id)
    )
    opening = receipt.opening or {}
    if "carry_question_cards" not in opening or receipt.questions is None:
        fresh = await asyncio.to_thread(conversation_store.get_succession_by_id, receipt.id)
        if fresh is not None:
            if fresh.phase != "rekeyed":
                return fresh
            receipt = fresh
            opening = receipt.opening or {}
            if receipt.questions is not None:
                questions = receipt.questions
        if "carry_question_cards" not in opening or receipt.questions is None:
            app_state = _get_relay_auto_rotation_app_state(conversation_store)
            carry_flag = opening.get(
                "carry_question_cards",
                getattr(app_state, "succession_carry_question_cards", True),
            )
            opening = {
                **opening,
                "carry_question_cards": carry_flag,
            }
            # Pin the setting before writing the opening notice or touching either
            # card. A failed wake can be retried after the deployment config changes.
            receipt = await _advance(
                receipt,
                "rekeyed",
                conversation_store=conversation_store,
                questions=questions,
                opening=opening,
            )
    if receipt.phase != "rekeyed":
        return receipt
    if "text" in (receipt.opening or {}):
        # This caller entered without a frozen opening. The preparer that just
        # won the write owns the forward, including if we saw it on readback.
        raise _OpeningSuperseded

    # A different server may have committed the answer just before the move
    # and still be saving the detached row. The conversation row fence makes
    # this immutable from rekey onwards, even when that server is offline.
    if questions:

        def unanswered_questions() -> list[dict[str, Any]]:
            return [
                question
                for question in questions
                if conversation_store.get_item(
                    receipt.old_id,
                    _answer_history_id(
                        receipt.old_id, question["elicitation_id"], question["params"]
                    ),
                )
                is None
            ]

        questions = await asyncio.to_thread(unanswered_questions)
    carry_questions = bool((receipt.opening or {}).get("carry_question_cards", True))
    saved_answers = set()
    if questions and (carry_questions or committed_claude_transfer(old_conversation)):
        saved_answers = {
            card.elicitation_id
            for card in await asyncio.to_thread(conversation_store.list_detached_cards)
            if card.session_id == receipt.old_id and card.state in {"answered", "settled"}
        }
    opening_questions = [
        q
        for q in questions
        if q["elicitation_id"] not in saved_answers
        and (
            not carry_questions
            or pending_elicitations.resolution_for(receipt.old_id, q["elicitation_id"]) is None
        )
    ]

    dropped: list[dict[str, Any]] = list(receipt.dropped or [])
    if successor is not None:
        configuration_keys = replacement_session_labels(old_conversation.labels).keys() | {
            key for key in old_conversation.labels if key.startswith(MCP_SELECTION_PREFIX)
        }
        runtime_keys = (_INSTANCE_SCOPED_LABEL_KEYS - {CHILD_CAP_LABEL_KEY}) | {
            "omnigent.pi.bridge_id",
            "omnigent.pi_native.bridge_id",
            "omnigent.keep_warm",
            "omnigent.keep_warm_stats",
            "omnigent.pi_cache",
            "omnigent.last_cache",
            "omnigent.running_since",
            "omnigent.last_real_turn_settled",
        }
        for key in sorted(configuration_keys - successor.labels.keys() - runtime_keys):
            item = {"kind": "configuration label", "id": key}
            if item not in dropped:
                dropped.append(item)
    if peer_message_store is not None:
        retargeted = await asyncio.to_thread(
            peer_message_store.retarget_receiver,
            receipt.old_id,
            receipt.new_id,
            _PEER_UNDELIVERED_STATES,
        )
        if retargeted:
            _logger.info(
                "Succession %s: re-targeted %d peer message(s) to %s",
                receipt.id,
                len(retargeted),
                receipt.new_id,
                extra={"session_id": receipt.old_id},
            )
    if scheduled_task_store is not None:
        receipt = await asyncio.to_thread(
            _capture_scheduled_task_moves, receipt, conversation_store, scheduled_task_store
        )
        if receipt.phase != "rekeyed":
            return receipt
        if "text" in (receipt.opening or {}):
            raise _OpeningSuperseded

    if old_conversation.labels.get(
        EXTRACTIVE_HANDOVER_REQUESTED_LABEL_KEY
    ) == receipt.id and not old_conversation.labels.get(HANDOVER_ITEM_LABEL_KEY):
        await ensure_extractive_handover_item(conversation_store, old_conversation)
        refreshed_old = await asyncio.to_thread(
            conversation_store.get_conversation, receipt.old_id
        )
        if refreshed_old is not None:
            old_conversation = refreshed_old

    handover = await _handover_text(conversation_store, old_conversation)
    children = await _direct_children(receipt, conversation_store)
    child_offers = await asyncio.to_thread(
        _pending_child_approval_offers, receipt, old_conversation, conversation_store
    )
    child_states: dict[str, str] = {}
    for child in children:
        client = (
            await _get_runner_client(child.id, runner_router, conversation=child)
            if child.runner_id is not None
            else None
        )
        from omnigent.server.host_load_queue import presentation as _startup_hold_presentation

        live_status = (
            _session_status_from_cache(child.id, child.live_status) if client is not None else None
        )
        hold = _startup_hold_presentation(child)
        if hold is not None and live_status not in {"running", "waiting"}:
            reason = hold.get("reason") or hold.get("state") or "queued"
            pool = hold.get("pool")
            detail = f"{reason}, pool={pool}" if isinstance(pool, str) and pool else str(reason)
            child_states[child.id] = f"queued ({detail}) — wait for startup; do not resend"
        elif live_status is not None:
            child_states[child.id] = live_status
        else:
            child_states[child.id] = "runner offline — send a message to restart it"
    from omnigent.server.succession_journal import carry_plan

    plan_text, unanswered = await carry_plan(conversation_store, receipt)
    opening = receipt.opening or {}
    carry_questions = bool(opening.get("carry_question_cards", carry_questions))
    carried: list[dict[str, Any]] = opening.get("carried", [])
    text = _opening_text(
        old_id=receipt.old_id,
        handover=handover,
        children=children,
        child_states=child_states,
        questions=opening_questions,
        carry_questions=carry_questions,
        child_offers=child_offers,
        dropped=dropped,
        carried=carried,
        new_id=receipt.new_id,
        created_at=receipt.created_at,
    )
    if plan_text:
        text += "\n\n" + plan_text.rstrip()
    payload: dict[str, Any] = {
        **opening,
        "carry_question_cards": carry_questions,
        "text": text,
        "waking": bool(handover or opening_questions or child_offers or plan_text),
        "child_approval_offers": child_offers,
    }

    if unanswered:
        payload["unanswered_waits"] = unanswered
    # Save the entire opening before the first send. A retry must not
    # rebuild a different body under the same delivery identity.
    receipt = await _advance(
        receipt,
        "rekeyed",
        conversation_store=conversation_store,
        questions=questions,
        opening=payload,
        dropped=dropped,
    )
    if receipt.phase != "rekeyed":
        return receipt
    return await _deliver_opening(receipt, conversation_store, runner_router)


async def _deliver_opening(
    receipt: SessionSuccession,
    conversation_store: ConversationStore,
    runner_router: RunnerRouter | None,
) -> SessionSuccession:
    payload = receipt.opening
    assert payload is not None
    text = payload["text"]
    notice = NewConversationItem(
        type="error",
        response_id=generate_task_id(),
        data=ErrorData(
            source="harness",
            code="session_succession",
            message=text,
            level="info",
        ),
        stable_id=hashlib.sha256(f"succession:{receipt.id}".encode()).hexdigest()[:32],
    )
    persisted = await asyncio.to_thread(
        conversation_store.append,
        receipt.new_id,
        [notice],
    )
    opening_item_id = persisted[0].id if persisted else None
    if persisted and not persisted[0].deduplicated:
        _publish_external_conversation_item(receipt.new_id, persisted[0])
    if payload["waking"]:
        # The display notice may trim whitespace. Only the frozen payload
        # names the original input when the opened phase write was lost.
        delivered = await _post_system_message(
            receipt.new_id,
            text,
            pending_notice_id=_opening_id(receipt),
            conversation_store=conversation_store,
            runner_router=runner_router,
        )
        if not delivered:
            # Keep the old cards until the opening reaches the successor.
            raise RuntimeError(f"opening wake not delivered to {receipt.new_id!r}")
    return await _advance(
        receipt,
        "opened",
        conversation_store=conversation_store,
        opening_item_id=opening_item_id,
    )


async def _phase_release(
    receipt: SessionSuccession,
    *,
    conversation_store: ConversationStore,
    runner_router: RunnerRouter | None,
) -> SessionSuccession:
    """``opened → released``: drain each runner's held buffer into the successor."""
    groups = await _runner_groups(receipt, conversation_store, runner_router)
    deferred = {entry["runner_id"]: entry for entry in receipt.deferred_runners or []}
    for runner_id, group in groups.items():
        if runner_id in deferred:
            continue
        holds_successor = receipt.new_id in group.session_ids
        if group.client is None:
            if group.child_only:
                deferred[runner_id] = {"runner_id": runner_id, "session_ids": group.session_ids}
                continue
            raise RuntimeError(f"runner {runner_id!r} offline at release")
        try:
            response = await group.client.post(
                f"/v1/sessions/{receipt.new_id}/succession/release",
                timeout=30.0,
            )
        except (httpx.HTTPError, ConnectionError) as exc:
            if group.child_only:
                deferred[runner_id] = {"runner_id": runner_id, "session_ids": group.session_ids}
                continue
            if holds_successor:
                raise RuntimeError(f"runner unreachable at release: {exc}") from exc
            _logger.warning(
                "Succession %s: best-effort release failed on a moved child's runner",
                receipt.id,
                exc_info=True,
            )
            continue
        if response.status_code >= 400:
            if group.child_only and response.status_code >= 500:
                deferred[runner_id] = {"runner_id": runner_id, "session_ids": group.session_ids}
                continue
            if holds_successor:
                raise RuntimeError(
                    f"runner refused release ({response.status_code}): {response.text[:300]}"
                )
            _logger.warning(
                "Succession %s: best-effort release returned %d on a moved child's runner",
                receipt.id,
                response.status_code,
            )
    return await _advance(
        receipt,
        "released",
        conversation_store=conversation_store,
        deferred_runners=list(deferred.values()) or None,
    )


async def _phase_close_questions(
    receipt: SessionSuccession,
    *,
    conversation_store: ConversationStore,
    runner_router: RunnerRouter | None,
) -> SessionSuccession:
    receipt = await _transfer_questions(
        receipt, conversation_store=conversation_store, runner_router=runner_router
    )
    from omnigent.server.succession_journal import reconcile_opening

    late = await asyncio.to_thread(reconcile_opening, conversation_store, receipt)
    for text, notice_id in late:
        if not await _post_system_message(
            receipt.new_id,
            text,
            pending_notice_id=notice_id,
            conversation_store=conversation_store,
            runner_router=runner_router,
        ):
            raise RuntimeError("Could not deliver responses received during handover")
    return await _advance(receipt, "cards_closed", conversation_store=conversation_store)


async def _transfer_questions(
    receipt: SessionSuccession,
    *,
    conversation_store: ConversationStore,
    runner_router: RunnerRouter | None,
) -> SessionSuccession:
    """Move each outstanding question's ownership under the verdict lock."""
    from omnigent.server.routes.sessions.routes_hooks import (
        _DETACHED_CARD_TTL_S,
        _park_detached_card,
        detached_question_interaction_id,
    )

    questions = list(receipt.questions or [])
    if not (receipt.opening or {}).get("carry_question_cards"):
        # Old receipts without a setting already told the successor to re-ask.
        for question in questions:
            elicitation_id = question.get("elicitation_id")
            if isinstance(elicitation_id, str) and elicitation_id:
                async with card_lock(receipt.old_id, elicitation_id):
                    _signal_harness_elicitation_resolved_by_id(receipt.old_id, elicitation_id)
                    _publish_elicitation_resolved(receipt.old_id, elicitation_id)
        return receipt
    if not questions:
        return receipt
    cards = {
        card.elicitation_id: card
        for card in await asyncio.to_thread(conversation_store.list_detached_cards)
        if card.session_id in (receipt.old_id, receipt.new_id)
    }
    app_state = _get_relay_auto_rotation_app_state(conversation_store)
    for index, question in enumerate(questions):
        elicitation_id = question.get("elicitation_id")
        params = question.get("params")
        if (
            not isinstance(elicitation_id, str)
            or not elicitation_id
            or not isinstance(params, dict)
        ):
            continue
        successor_id = (
            "elicit_"
            + hashlib.sha256(
                f"succession-question:{receipt.id}:{elicitation_id}".encode()
            ).hexdigest()[:32]
        )
        async with card_lock(receipt.old_id, elicitation_id):
            source = cards.get(elicitation_id)
            target = cards.get(successor_id)
            if question.get("carried_to") != successor_id:
                resolution = pending_elicitations.resolution_for(receipt.old_id, elicitation_id)
                if resolution is not None or (
                    source is not None
                    and (source.state != "pending" or source.expires_at <= now_epoch())
                ):
                    if target is not None and target.state == "pending":
                        await asyncio.to_thread(
                            conversation_store.delete_detached_card, successor_id
                        )
                    if (
                        source is not None
                        and pending_elicitations.lookup(
                            elicitation_id, conversation_id=receipt.old_id
                        )
                        is not None
                    ):
                        _signal_harness_elicitation_resolved_by_id(receipt.old_id, elicitation_id)
                        _publish_elicitation_resolved(
                            receipt.old_id,
                            elicitation_id,
                            action=(source.verdict or {}).get("action"),
                            reason="unanswered",
                        )
                    continue
                if target is None:
                    interaction_id = (
                        detached_question_interaction_id(source)
                        if source is not None
                        else elicitation_id
                    )
                    ask = params.get("ask_user_question")
                    entries = ask.get("questions", []) if isinstance(ask, dict) else []
                    payload = (
                        dict(source.payload)
                        if source is not None
                        else {
                            "questions": entries,
                            "qid": "q" + interaction_id.removeprefix("elicit_")[:6],
                        }
                    )
                    payload["succession_receipt_id"] = receipt.id
                    target = DetachedCard(
                        elicitation_id=successor_id,
                        session_id=receipt.new_id,
                        kind="question",
                        state="pending",
                        mirror=False,
                        params={**params, "interaction_id": interaction_id},
                        payload=payload,
                        grant_key=None,
                        verdict=None,
                        delivery_text=None,
                        created_at=source.created_at if source is not None else now_epoch(),
                        expires_at=(
                            source.expires_at
                            if source is not None
                            else now_epoch() + int(_DETACHED_CARD_TTL_S)
                        ),
                    )
                    await asyncio.to_thread(conversation_store.add_detached_card, target)
                # Write the durable destination before publishing. A retry
                # after the destination was settled must never reopen it.
                questions[index] = {**question, "carried_to": successor_id}
                receipt = await _advance(
                    receipt, "released", conversation_store=conversation_store, questions=questions
                )
            if source is not None and source.state == "pending":
                await asyncio.to_thread(conversation_store.delete_detached_card, elicitation_id)
            resolution = pending_elicitations.resolution_for(receipt.old_id, elicitation_id)
            if resolution is None or resolution.get("reason") != "carried":
                _signal_harness_elicitation_resolved_by_id(receipt.old_id, elicitation_id)
                _publish_elicitation_resolved(receipt.old_id, elicitation_id, reason="carried")
        if (
            target is not None
            and target.state == "pending"
            and target.expires_at > now_epoch()
            and pending_elicitations.lookup(successor_id, conversation_id=receipt.new_id) is None
        ):
            published = asyncio.Event()
            _park_detached_card(
                target,
                timeout_s=target.expires_at - now_epoch(),
                conversation_store=conversation_store,
                runner_router=runner_router,
                wake_app_state=app_state,
                published=published,
            )
            await asyncio.wait_for(published.wait(), timeout=2)
            if (
                pending_elicitations.lookup(successor_id, conversation_id=receipt.new_id) is None
                and pending_elicitations.resolution_for(receipt.new_id, successor_id) is None
            ):
                raise RuntimeError(f"carried question did not open in {receipt.new_id!r}")
    return receipt


def _retarget_scheduled_tasks(
    receipt: SessionSuccession,
    conversation_store: ConversationStore,
    scheduled_task_store: ScheduledTaskStore,
    *,
    capture: bool = False,
) -> list[dict[str, Any]] | None:
    from omnigent.server.routes.sessions.routes_peer import resolve_succeeded_by

    # Split databases and receipts created before atomic rebinding can lag the AP move.
    target_id = resolve_succeeded_by(conversation_store, receipt.old_id)
    if target_id == receipt.old_id:
        return []
    old_owner = conversation_store.get_session_owner_authority(receipt.old_id, owner_only=True)
    new_owner = conversation_store.get_session_owner_authority(target_id, owner_only=True)
    if old_owner != new_owner:
        return []
    user_id = old_owner.user_id if old_owner is not None else None
    user_id = None if user_id == RESERVED_USER_LOCAL else user_id
    generation = old_owner.generation if old_owner is not None else None
    if capture:
        return scheduled_task_store.capture_continued_task_moves(
            receipt.id, receipt.old_id, target_id, user_id=user_id, generation=generation
        )
    return scheduled_task_store.retarget_continued_sessions(
        receipt.old_id, target_id, user_id=user_id, generation=generation
    )


def _capture_scheduled_task_moves(
    receipt: SessionSuccession,
    conversation_store: ConversationStore,
    scheduled_task_store: ScheduledTaskStore,
) -> SessionSuccession:
    opening = receipt.opening or {}
    if opening.get("tasks_captured"):
        # Recovery may have stopped after saving the AP receipt but before cleanup.
        scheduled_task_store.acknowledge_continued_task_moves(receipt.id)
        return receipt
    moved = _retarget_scheduled_tasks(
        receipt, conversation_store, scheduled_task_store, capture=True
    )
    if moved is not None:
        conversation_store.update_succession(
            receipt.id,
            expected_phase="rekeyed",
            expected_snapshot=receipt,
            opening={
                **opening,
                "tasks_captured": True,
                "carried": [*opening.get("carried", []), *moved],
            },
        )
    current = conversation_store.get_succession_by_id(receipt.id) or receipt
    if (current.opening or {}).get("tasks_captured"):
        scheduled_task_store.acknowledge_continued_task_moves(receipt.id)
    return current


async def _phase_archive(
    receipt: SessionSuccession,
    *,
    conversation_store: ConversationStore,
    scheduled_task_store: ScheduledTaskStore | None = None,
    archive_cleanup: Any = None,
) -> SessionSuccession:
    """``cards_closed → archived``: archive the old session without runner teardown."""
    old_conversation = await asyncio.to_thread(conversation_store.get_conversation, receipt.old_id)
    if old_conversation is not None and not old_conversation.archived:
        if scheduled_task_store is not None:
            # Catch receipts that reached this phase before an upgrade.
            await asyncio.to_thread(
                _retarget_scheduled_tasks, receipt, conversation_store, scheduled_task_store
            )
        cleanup = archive_cleanup is not None and await archive_cleanup.should_cleanup_on_archive(
            old_conversation
        )
        await asyncio.to_thread(
            conversation_store.update_conversation,
            receipt.old_id,
            archived=True,
            close_cli_on_archive=False,
            delete_worktree=cleanup,
        )
        # The normal archive route's only stream publish; for a top-level old
        # session it publishes nothing, and so does this.
        _publish_child_status_to_parent(receipt.old_id, None)
    current = await asyncio.to_thread(conversation_store.get_conversation, receipt.old_id)
    from omnigent.stores.conversation_store import ARCHIVE_DELETE_WORKTREE_LABEL_KEY

    if (
        archive_cleanup is not None
        and current is not None
        and current.archived
        and current.labels.get(ARCHIVE_DELETE_WORKTREE_LABEL_KEY) == str(current.archive_revision)
    ):
        await archive_cleanup.cleanup_archived_without_close(current.id, current.archive_revision)
    return await _advance(receipt, "archived", conversation_store=conversation_store)


async def _phase_publish_done(
    receipt: SessionSuccession,
    *,
    conversation_store: ConversationStore,
) -> SessionSuccession:
    """``archived → done``: let viewers follow the rotation and move the children."""
    for child_id in receipt.direct_ids:
        child = await asyncio.to_thread(conversation_store.get_conversation, child_id)
        if child is None:
            continue
        # Only the session.created SSE per moved child;
        # the child was relocated, not created, so no delegated transcript
        # item or creation debug row.
        session_stream.publish(
            receipt.new_id,
            SessionCreatedEvent(
                type="session.created",
                conversation_id=receipt.new_id,
                child_session_id=child.id,
                agent_id=child.agent_id,
                parent_session_id=receipt.new_id,
            ).model_dump(),
        )
        _publish_child_status_to_parent(child.id, None)
    completed = await _advance(receipt, "done", conversation_store=conversation_store)
    # A viewer can request lineage as soon as it receives the live hint.
    if completed.phase == "done":
        await asyncio.to_thread(_mirror_moved_child_approvals, receipt, conversation_store)
        _publish_session_superseded(receipt.old_id, receipt.new_id)
    return completed


async def _runner_groups(
    receipt: SessionSuccession,
    conversation_store: ConversationStore,
    runner_router: RunnerRouter | None,
) -> dict[str, _RunnerGroup]:
    """
    Group the successor and every moved session by their runner.

    Sessions without runners and archived moved sessions have no active
    state to re-key. Only runners whose live bindings are all moved sessions
    can be deferred; a successor's offline runner parks the rotation.

    :param receipt: The succession receipt.
    :param conversation_store: Store holding the conversation rows.
    :param runner_router: Router resolving each session's runner client.
    :returns: ``{runner_id: _RunnerGroup}``.
    :raises _SuccessionParked: When the successor's bound runner has no client.
    :raises RuntimeError: When a moved session's bound runner has no client.
    """
    conversations: list[Conversation] = []
    successor = await asyncio.to_thread(conversation_store.get_conversation, receipt.new_id)
    if successor is not None:
        conversations.append(successor)
    for moved_id in receipt.moved_ids:
        conversation = await asyncio.to_thread(conversation_store.get_conversation, moved_id)
        if conversation is not None and not conversation.archived:
            conversations.append(conversation)

    groups: dict[str, _RunnerGroup] = {}
    for conversation in conversations:
        if conversation.runner_id is None:
            continue
        group = groups.get(conversation.runner_id)
        if group is not None:
            group.session_ids.append(conversation.id)
            continue
        client = await _get_runner_client(
            conversation.id,
            runner_router,
            conversation=conversation,
        )
        bound = await asyncio.to_thread(
            conversation_store.list_conversations_by_runner_id, conversation.runner_id
        )
        child_only = conversation.runner_id != (
            successor.runner_id if successor else None
        ) and all(row.id in receipt.moved_ids for row in bound if not row.archived)
        if client is None and not child_only:
            message = (
                f"runner {conversation.runner_id!r} is offline for session {conversation.id!r}"
            )
            if conversation.id == receipt.new_id:
                raise _SuccessionParked(message)
            raise RuntimeError(message)
        groups[conversation.runner_id] = _RunnerGroup(
            client=client,
            child_only=child_only,
            session_ids=[conversation.id],
        )
    return groups


async def _archive_states(
    session_ids: list[str],
    store: ConversationStore,
) -> dict[str, list[dict[str, Any]]]:
    archive_states: dict[str, list[dict[str, Any]]] = {}
    for session_id in session_ids:
        conversation = await asyncio.to_thread(store.get_conversation, session_id)
        if conversation is not None:
            states = await runner_archive_states_for_conversation(conversation, store)
            archive_states[session_id] = [state.model_dump(mode="json") for state in states]
    return archive_states


async def _replay_deferred(
    receipt: SessionSuccession,
    *,
    conversation_store: ConversationStore,
    runner_router: RunnerRouter | None,
    peer_message_store: PeerMessageStore | None,
    archive_cleanup: Any,
) -> SessionSuccession:
    """Finish child-runner work without delaying the successor's opening."""
    for entry in list(receipt.deferred_runners or []):
        receipt = await _read(conversation_store, receipt.id) or receipt
        if receipt.phase == "void":
            return receipt
        receipt = await _retire_stale(receipt, conversation_store)
        if receipt.phase == "void":
            return receipt
        runner_id = entry["runner_id"]
        conversations = []
        for session_id in entry["session_ids"]:
            row = await asyncio.to_thread(conversation_store.get_conversation, session_id)
            if row is not None and row.runner_id == runner_id:
                conversations.append(row)
        remaining = [
            item for item in receipt.deferred_runners or [] if item["runner_id"] != runner_id
        ]
        if not conversations:
            receipt = await _advance(
                receipt,
                receipt.phase,
                conversation_store=conversation_store,
                deferred_runners=remaining or None,
            )
            continue
        client = await _get_runner_client(
            conversations[0].id, runner_router, conversation=conversations[0]
        )
        if client is None:
            continue
        session_ids = [row.id for row in conversations]
        try:
            response = await client.post(
                f"/v1/sessions/{receipt.old_id}/succession",
                json={
                    "target_session_id": receipt.new_id,
                    "moved_ids": session_ids,
                    "archive_states": await _archive_states(session_ids, conversation_store),
                },
                timeout=30.0,
            )
            if response.status_code >= 400:
                raise RuntimeError(f"deferred runner re-key returned {response.status_code}")
            try:
                body = response.json()
            except ValueError:
                body = {}
            dropped = list(receipt.dropped or [])
            for item in [*(body.get("dropped") or []), *_moved_timers(body)]:
                if isinstance(item, dict) and item not in dropped:
                    dropped.append(item)
            receipt = await _advance(
                receipt, receipt.phase, conversation_store=conversation_store, dropped=dropped
            )
            # Revalidate after the network call: an undo must not release old work.
            receipt = await _retire_stale(receipt, conversation_store)
            if receipt.phase == "void":
                return receipt
            response = await client.post(
                f"/v1/sessions/{receipt.new_id}/succession/release", timeout=30.0
            )
            if response.status_code >= 400:
                raise RuntimeError(f"deferred runner release returned {response.status_code}")
        except (httpx.HTTPError, ConnectionError, RuntimeError):
            _schedule_retry(
                receipt.id,
                conversation_store=conversation_store,
                runner_router=runner_router,
                peer_message_store=peer_message_store,
                archive_cleanup=archive_cleanup,
            )
            continue
        receipt = await _advance(
            receipt,
            receipt.phase,
            conversation_store=conversation_store,
            deferred_runners=remaining or None,
        )
    return receipt


async def _direct_children(
    receipt: SessionSuccession,
    conversation_store: ConversationStore,
) -> list[Conversation]:
    """Return the moved direct children, in receipt order."""
    children: list[Conversation] = []
    for child_id in receipt.direct_ids:
        child = await asyncio.to_thread(conversation_store.get_conversation, child_id)
        if child is not None:
            children.append(child)
    return children


def _open_questions(session_id: str) -> list[dict[str, Any]]:
    """
    Return the session's outstanding async question cards.

    Only cards whose params carry ``async_kind == "question"`` are carried:
    ordinary approval cards are tied to a running turn, while async questions
    can be opened directly on the successor.

    :param session_id: Session whose live elicitation index to snapshot.
    :returns: The stored ``response.elicitation_request`` events.
    """
    questions: list[dict[str, Any]] = []
    for event in pending_elicitations.snapshot_for(session_id):
        params = event.get("params")
        if (
            not isinstance(params, dict)
            or params.get("async_kind") != "question"
            or params.get("target_session_id") not in (None, session_id)
        ):
            continue
        elicitation_id = event.get("elicitation_id")
        if not isinstance(elicitation_id, str) or not elicitation_id:
            continue
        questions.append(event)
    return questions


def question_was_carried(
    store: ConversationStore, source: Conversation, elicitation_id: str
) -> bool:
    """Read the durable close reason for an old question after a restart."""
    successor_id = source.labels.get(SUCCEEDED_BY_LABEL_KEY)
    receipt = store.get_succession(source.id, successor_id) if successor_id else None
    return (
        receipt is not None
        and receipt.phase != "void"
        and any(
            question.get("elicitation_id") == elicitation_id and question.get("carried_to")
            for question in receipt.questions or []
        )
    )


def _moved_child_approvals(receipt: SessionSuccession) -> Iterator[tuple[str, dict[str, Any]]]:
    from omnigent.server.routes._codex_elicitation import is_session_private_question

    for child_id in receipt.moved_ids:
        for event in pending_elicitations.snapshot_for(child_id):
            params = event.get("params")
            if (
                isinstance(params, dict)
                and params.get("target_session_id") in (None, child_id)
                and not is_session_private_question(params)
            ):
                yield child_id, event


def _mirror_moved_child_approvals(receipt: SessionSuccession, store: ConversationStore) -> None:
    for child_id, event in _moved_child_approvals(receipt):
        _publish_elicitation_request_to_ancestors(store, child_id, event)


def _pending_child_approval_offers(
    receipt: SessionSuccession, old: Conversation, store: ConversationStore
) -> list[dict[str, str]]:
    offers: list[dict[str, str]] = []
    for child_id, event in _moved_child_approvals(receipt):
        triage = event["params"].get("triage")
        if not isinstance(triage, dict) or not isinstance(triage.get("offer_id"), str):
            continue
        mode, state = triage.get("mode"), triage.get("state")
        if (
            isinstance(mode, str)
            and (mode, state) in {("answer", "offered"), ("note_only", "unanswered")}
            and can_announce_offer(old, child_id, event, store)
        ):
            offers.append(
                {
                    "child_session_id": child_id,
                    "elicitation_id": event["elicitation_id"],
                    "mode": mode,
                }
            )
    return offers


async def _handover_text(
    conversation_store: ConversationStore,
    old_conversation: Conversation,
) -> str | None:
    """
    Read the handover item named by ``omnigent.handover_item``, if any.

    :param conversation_store: Store holding the old session's items.
    :param old_conversation: The retired session.
    :returns: The item's text, or ``None`` when unlabelled or missing.
    """
    item_id = old_conversation.labels.get(HANDOVER_ITEM_LABEL_KEY)
    if not item_id:
        return None
    page = await asyncio.to_thread(
        conversation_store.list_items,
        old_conversation.id,
        limit=200,
        order="desc",
        type="message",
    )
    for item in page.data:
        if item.id != item_id:
            continue
        if isinstance(item.data, MessageData):
            return _message_text(item.data.content)
        return None
    return None


def _truncate_digest_piece(text: str, limit: int) -> str:
    """Trim whitespace and collapse a single snippet within *limit* characters."""
    cleaned = " ".join(text.split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: max(0, limit - 3)].rstrip() + "..."


def build_extractive_handover_digest(
    conversation_store: ConversationStore,
    old_conversation: Conversation,
    *,
    max_messages: int = 5,
    max_chars_per_message: int = 400,
    max_total_chars: int = 2500,
) -> str:
    """Build a deterministic zero-LLM summary from session metadata and recent messages."""
    labels = old_conversation.labels or {}
    lines: list[str] = ["Automatic session summary (no explicit note recorded):"]
    if old_conversation.title:
        lines.append(f"- Title: {_truncate_digest_piece(old_conversation.title, 160)}")
    workspace_path = old_conversation.worktree or old_conversation.workspace
    if workspace_path:
        branch_part = (
            f" (branch: {old_conversation.git_branch})" if old_conversation.git_branch else ""
        )
        lines.append(f"- Workspace: {workspace_path}{branch_part}")
    if old_conversation.live_status:
        lines.append(f"- Last status: {old_conversation.live_status}")
    err_code = labels.get(_LAST_TASK_ERROR_CODE_LABEL_KEY)
    err_msg = labels.get(_LAST_TASK_ERROR_MESSAGE_LABEL_KEY)
    if err_code or err_msg:
        detail = ": ".join(part for part in (err_code, err_msg) if part)
        lines.append(f"- Last error: {_truncate_digest_piece(detail, max_chars_per_message)}")
    if labels.get(RUN_INTERRUPTED_AT_LABEL_KEY):
        lines.append("- Note: previous run was interrupted by a disconnect.")
    if labels.get(QUOTA_STOPPED_AT_LABEL_KEY):
        lines.append("- Note: previous run was stopped at a quota limit.")

    unfinished_todos = [
        todo
        for todo in (old_conversation.session_todos or [])
        if isinstance(todo, dict)
        and todo.get("status") != "completed"
        and isinstance(todo.get("content"), str)
        and todo["content"].strip()
    ][:5]
    if unfinished_todos:
        lines.append("- Open plan items:")
        for todo in unfinished_todos:
            status = todo.get("status") or "pending"
            content = _truncate_digest_piece(str(todo["content"]), 160)
            lines.append(f"  - [{status}] {content}")

    page = conversation_store.list_items(
        old_conversation.id,
        limit=40,
        order="desc",
        type="message",
    )
    excerpts: list[str] = []
    for item in page.data:
        if len(excerpts) >= max_messages:
            break
        data = item.data
        if (
            not isinstance(data, MessageData)
            or data.is_meta
            or data.is_handover_note
            or data.agent == "system"
        ):
            continue
        raw_text = (_message_text(data.content) or "").strip()
        if not raw_text:
            continue
        speaker = "User" if data.role == "user" else "Assistant"
        excerpts.append(f"- {speaker}: {_truncate_digest_piece(raw_text, max_chars_per_message)}")
    if excerpts:
        lines.append("- Recent messages (oldest to newest):")
        lines.extend(reversed(excerpts))

    result_lines: list[str] = []
    total = 0
    for line in lines:
        cost = len(line) + (1 if result_lines else 0)
        if total + cost <= max_total_chars:
            result_lines.append(line)
            total += cost
        else:
            remaining = max_total_chars - total - (1 if result_lines else 0)
            if remaining >= 24:
                result_lines.append(_truncate_digest_piece(line, remaining))
            break
    return "\n".join(result_lines) if result_lines else lines[0]


async def ensure_extractive_handover_item(
    conversation_store: ConversationStore,
    old_conversation: Conversation,
) -> str | None:
    """Persist a deterministic summary message and set ``omnigent.handover_item`` atomically."""
    fresh = await asyncio.to_thread(conversation_store.get_conversation, old_conversation.id)
    target = fresh or old_conversation
    if (target.labels or {}).get(HANDOVER_ITEM_LABEL_KEY):
        return None
    digest = await asyncio.to_thread(
        build_extractive_handover_digest,
        conversation_store,
        target,
    )
    item = NewConversationItem(
        type="message",
        response_id=generate_task_id(),
        data=MessageData(
            role="assistant",
            agent="system",
            is_handover_note=True,
            content=[{"type": "output_text", "text": digest}],
        ),
        stable_id=handover_stable_id(old_conversation.id, f"extractive:{digest}"),
    )
    try:
        persisted = await asyncio.to_thread(
            conversation_store.append,
            old_conversation.id,
            [item],
            claim_absent_label=HANDOVER_ITEM_LABEL_KEY,
        )
    except ConversationLabelConditionFailed:
        return None
    summary_item = persisted[0]
    if not summary_item.deduplicated:
        _publish_external_conversation_item(old_conversation.id, summary_item)
    return summary_item.id


def _question_text(question: dict[str, Any]) -> str:
    """Project one stored question event to its human-readable text."""
    params = question.get("params")
    if isinstance(params, dict):
        ask = params.get("ask_user_question")
        if isinstance(ask, dict):
            entries = ask.get("questions")
            if isinstance(entries, list):
                texts = [
                    entry.get("question")
                    for entry in entries
                    if isinstance(entry, dict)
                    and isinstance(entry.get("question"), str)
                    and entry["question"]
                ]
                if texts:
                    return "; ".join(texts)
        message = params.get("message")
        if isinstance(message, str) and message:
            return message
    elicitation_id = question.get("elicitation_id")
    return elicitation_id if isinstance(elicitation_id, str) and elicitation_id else "question"


def _moved_timers(body: dict[str, Any]) -> list[dict[str, Any]]:
    """Return the runner's moved timers, marked to keep them apart from dropped work."""
    return [
        {**item, "moved": True}
        for item in body.get("moved_timers") or []
        if isinstance(item, dict)
    ]


def _moved_timer_text(item: dict[str, Any]) -> str:
    """Render one moved timer: id, cadence, next firing and note."""
    detail = f"- timer {item.get('id', '')}".rstrip()
    parts: list[str] = []
    seconds = item.get("seconds")
    if isinstance(seconds, int | float) and item.get("repeat") is True:
        parts.append(f"every {seconds:g}s")
    due_at = item.get("due_at")
    if isinstance(due_at, int | float):
        parts.append(
            "next " + datetime.fromtimestamp(due_at, UTC).strftime("%Y-%m-%d %H:%M:%S UTC")
        )
    if parts:
        detail += ": " + ", ".join(parts)
    note = item.get("note")
    if isinstance(note, str) and note:
        detail += f"; note: {note!r}"
    return detail


def _carried_item_text(item: dict[str, Any]) -> str:
    kind = "scheduled task" if item["kind"] == "automation" else item["kind"]
    details = [f"{kind} {item['id']}: {item['name']!r}"]
    if item.get("rrule"):
        details.append(f"{item['rrule']} ({item['timezone']})")
    if (due_at := item.get("due_at")) is not None:
        try:
            due = datetime.fromtimestamp(due_at, UTC).strftime("%Y-%m-%d %H:%M:%S UTC")
        except (OverflowError, OSError, ValueError):
            due = f"Unix timestamp {due_at}"
        details.append(f"due {due}")
    if item.get("uncertain"):
        details.append("delivery uncertain")
    details.append(f"target /c/{item['target']}")
    return "- " + "; ".join(details)


def _opening_text(
    *,
    old_id: str,
    new_id: str,
    handover: str | None,
    children: list[Conversation],
    child_states: dict[str, str],
    questions: list[dict[str, Any]],
    carry_questions: bool,
    child_offers: list[dict[str, str]],
    dropped: list[dict[str, Any]],
    carried: list[dict[str, Any]],
    created_at: int | None = None,
) -> str:
    """Render the successor's opening message (mechanism, plain English)."""
    sections: list[str] = []
    if handover:
        sections.append(handover)
    if created_at is not None and now_epoch() - created_at > 600:
        rotated_at = datetime.fromtimestamp(created_at, UTC).strftime("%Y-%m-%d %H:%M:%S UTC")
        sections.append(f"Delivered late: rotation at {rotated_at}.")
    sections.append(f"Previous session: /c/{old_id}")
    if children:
        lines = []
        lines.append("Children now under this session:")
        for child in children:
            lines.append(f"- {child.id}: {child.title or child.id} ({child_states[child.id]})")
        sections.append("\n".join(lines))
    if questions:
        lines = []
        lines.append(
            "Questions already open here. Their answers will arrive as usual:"
            if carry_questions
            else "Questions the previous session had open (closed there — ask again):"
        )
        for question in questions:
            lines.append(f"- {_question_text(question)}")
        sections.append("\n".join(lines))
    if child_offers:
        lines = ["Pending child approval offers. Use the original child and elicitation IDs:"]
        for offer in child_offers:
            lines.append(
                f"- {offer['child_session_id']} {offer['elicitation_id']} ({offer['mode']})"
            )
        sections.append("\n".join(lines))
    moved_timers = [item for item in dropped if item.get("moved") is True]
    if moved_timers:
        lines = ["Timers moved to this session (same schedule; they fire here):"]
        lines.extend(f"{_moved_timer_text(item)}; target /c/{new_id}" for item in moved_timers)
        sections.append("\n".join(lines))
    if carried:
        lines = ["Saved work moved to this session:"]
        lines.extend(_carried_item_text(item) for item in carried)
        sections.append("\n".join(lines))
    stopped = [item for item in dropped if item.get("moved") is not True]
    if stopped:
        lines = []
        lines.append("Stopped and not carried over:")
        for item in stopped:
            kind = item.get("kind", "item")
            item_id = item.get("id", "")
            label = item.get("label")
            detail = f"- {kind} {item_id}".rstrip()
            if isinstance(label, str) and label:
                detail += f": {label}"
            lines.append(detail)
        sections.append("\n".join(lines))
    return "\n\n".join(sections)


def _schedule_retry(
    receipt_id: str,
    *,
    conversation_store: ConversationStore,
    runner_router: RunnerRouter | None,
    peer_message_store: PeerMessageStore | None,
    scheduled_task_store: ScheduledTaskStore | None = None,
    archive_cleanup: Any = None,
) -> None:
    """Retry a stalled receipt in-process, within a bounded schedule."""
    attempt = _retry_attempts.get(receipt_id, 0)
    if attempt >= len(_RETRY_BACKOFFS_S):
        _retry_attempts.pop(receipt_id, None)
        return
    existing = _retry_tasks.get(receipt_id)
    if existing is not None and not existing.done():
        _retry_attempts[receipt_id] = attempt + 1
        return
    _retry_attempts[receipt_id] = attempt + 1
    delay = _RETRY_BACKOFFS_S[attempt]

    task: asyncio.Task[None] | None = None

    async def _retry() -> None:
        await asyncio.sleep(delay)
        # A failure inside ``_resume_one`` calls ``_schedule_retry`` again,
        # which would find this still-running task and only bump the counter.
        # Dropping the entry first lets it schedule the next bounded attempt.
        if task is not None and _retry_tasks.get(receipt_id) is task:
            _retry_tasks.pop(receipt_id, None)
        await _resume_one(
            receipt_id,
            conversation_store=conversation_store,
            runner_router=runner_router,
            peer_message_store=peer_message_store,
            scheduled_task_store=scheduled_task_store,
            archive_cleanup=archive_cleanup,
        )

    task = asyncio.create_task(_retry(), name=f"succession-retry:{receipt_id}")
    _retry_tasks[receipt_id] = task

    def _clear(done: asyncio.Task[None]) -> None:
        if _retry_tasks.get(receipt_id) is done:
            _retry_tasks.pop(receipt_id, None)

    task.add_done_callback(_clear)
