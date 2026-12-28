"""Session journal API: what a session's agent plans and records.

A session's journal is append-only. Its agent writes plans, step statuses and
notes through its ``sys_journal_*`` tools, which the session's runner sends
here. Entries are attributed to the automation run the session serves, named
by its :data:`~omnigent.stores.conversation_store.SCHEDULED_TASK_RUN_LABEL_KEY`
label. A plan can name the saved workflow it starts a run of; statuses and
notes written while it is current carry that workflow too. People follow a
journal's plan in the session's Tasks tab.

Routes, under ``/v1``:

* ``GET /sessions/{session_id}/journal`` returns one page, with the automation
  runs its entries name (read access).
* ``POST /sessions/{session_id}/journal`` appends an entry. Only the session's
  runner writes: the source header names the session, and a shared server
  verifies its bound runner's tunnel token (edit access).
* ``POST /sessions/{session_id}/journal/input-requests`` asks the user about a
  task for ``sys_workflow_request_input``: it marks the task ``needs_input`` and
  raises an elicitation whose answer the runner waits for. Runner-only, like
  the append.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Path, Query, Request, Response

from omnigent.entities import Conversation, MessageData, work_blocks
from omnigent.entities.session_journal import (
    JOURNAL_PAGE_MAX,
    InvalidJournalEntryError,
    JournalAppend,
    JournalEntry,
    JournalEntryTooLargeError,
    JournalFullError,
    StepNotReadyError,
    is_cleared_plan,
    normalize_content,
    normalize_description,
    normalize_dispatch,
    normalize_dispatch_result,
    normalize_linked_sessions,
    normalize_session_id,
    normalize_status,
    normalize_step_id,
)
from omnigent.entities.workflow import InvalidWorkflowError, Workflow
from omnigent.entities.workflow_questions import (
    normalize_questions,
    question_form,
    status_text,
    workflow_elicitation_id,
)
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.runner.identity import (
    ORCHESTRATION_SOURCE_HEADER,
    RUNNER_TUNNEL_TOKEN_HEADER,
    token_bound_runner_id,
)
from omnigent.runtime import session_stream
from omnigent.server.agent_session_scope import agent_scope_enabled, require_session_scope
from omnigent.server.auth import LEVEL_EDIT, LEVEL_READ, RESERVED_USER_LOCAL, AuthProvider
from omnigent.server.journal_markers import (
    record_journal_checkpoint,
    record_plan_marker,
    record_status_marker,
)
from omnigent.server.json_labels import decode_json_labels, encode_json_labels
from omnigent.server.permissions import check_session_access
from omnigent.server.routes._agent_origin import is_agent_connection
from omnigent.server.routes._auth_helpers import (
    get_user_id,
    is_session_owner,
    require_access_and_level,
    require_user,
)
from omnigent.server.routes._errors import session_not_found
from omnigent.server.routes.workflow_permissions import readable_workflow
from omnigent.server.schemas import (
    DroppedPlanStep,
    ElicitationRequestEvent,
    ElicitationRequestParams,
    JournalEntryKind,
    LinkedSessionSummary,
    SessionJournalAppendRequest,
    SessionJournalAppendResponse,
    SessionJournalAuthor,
    SessionJournalDispatchRequest,
    SessionJournalDispatchResultRequest,
    SessionJournalEntry,
    SessionJournalInputRequest,
    SessionJournalInputRequested,
    SessionJournalPage,
    SessionTodosEvent,
    StepWaitSummary,
)
from omnigent.server.session_provenance import session_provenance
from omnigent.server.work_blocks import WorkAccess, public_plan
from omnigent.server.work_blocks import page as work_page
from omnigent.server.workflow_telemetry import log_journal_entry
from omnigent.server.workflows import open_store as open_workflow_store
from omnigent.server.workflows import require_workflows
from omnigent.stores import ConversationStore
from omnigent.stores.conversation_store import (
    SCHEDULED_TASK_RUN_LABEL_KEY,
    SUCCEEDED_BY_LABEL_KEY,
    SUCCEEDS_LABEL_KEY,
    LabelGroupChange,
)
from omnigent.stores.peer_message_store import PeerMessageStore
from omnigent.stores.permission_store import PermissionStore
from omnigent.stores.scheduled_task_store import ScheduledTaskStore
from omnigent.stores.session_journal_store import JournalSessionNotFoundError, SessionJournalStore
from omnigent.stores.succession_journal import mark_notified, receipts_for_page
from omnigent.util.uuid import InvalidUuidError, parse_uuid, uuid_to_bytes

_logger = logging.getLogger(__name__)

# Kinds only Omnigent writes; a plan copied from a user-drawn workflow is Omnigent's too.
_OMNIGENT_KINDS = frozenset({"dispatch", "dispatch_result", "plan_status"})

# custom-lint: disable-next=workspace-scoped-cache -- keyed by database URL; queries scope rows
_stores: dict[str, SessionJournalStore] = {}
_stores_lock = threading.Lock()


def cached_database_urls() -> set[str]:
    """Return a snapshot of cached database URLs for test cleanup."""
    with _stores_lock:
        return set(_stores)


def clear_store_cache(
    database_uri: str, *, predicate: Callable[[object], bool] | None = None
) -> None:
    """Forget the matching store, optionally checking it before removing it."""
    with _stores_lock:
        store = _stores.get(database_uri)
        if predicate is None or (store is not None and predicate(store)):
            _stores.pop(database_uri, None)


class WorkflowNotFoundError(OmnigentError):
    """No saved workflow with this ID that the caller owns or that is shared with them.

    :param workflow_id: The ID asked for, e.g. ``"0123456789abcdef0123456789abcdef"``.
    """

    def __init__(self, workflow_id: str) -> None:
        super().__init__(
            f"workflow_not_found: no saved workflow {workflow_id!r}",
            code=ErrorCode.INVALID_INPUT,
        )
        self.workflow_id = workflow_id


def open_store(conversation_store: object) -> SessionJournalStore | None:
    """Return the journal store beside the session metadata, or ``None`` without SQL.

    :param conversation_store: The server's conversation store; journals live in
        the database at its ``storage_location``.
    """
    location = getattr(conversation_store, "storage_location", None)
    if not isinstance(location, str) or not location:
        return None
    with _stores_lock:
        store = _stores.get(location)
        if store is None:
            try:
                store = SessionJournalStore(location)
            except Exception:
                _logger.warning("Session journal storage is unavailable", exc_info=True)
                return None
            _stores[location] = store
        return store


def titled_for_workflow_run(
    conversation_store: ConversationStore, conversation_id: str, title: str | None
) -> bool:
    """Whether *title* is the name of the saved workflow the session's first run follows.

    :param title: The session's title, e.g. ``"Release"``.
    """
    store = open_store(conversation_store)
    if store is None or title is None:
        return False
    run = store.first_workflow_runs([conversation_id]).get(conversation_id)
    return run is not None and run.content.get("name") == title


def _require_store(conversation_store: ConversationStore) -> SessionJournalStore:
    store = open_store(conversation_store)
    if store is None:
        raise OmnigentError(
            "Session journals are not available on this server", code=ErrorCode.NOT_FOUND
        )
    return store


@contextmanager
def _journal_errors() -> Iterator[None]:
    try:
        yield
    except JournalSessionNotFoundError as exc:
        raise session_not_found() from exc
    except JournalEntryTooLargeError as exc:
        raise OmnigentError(f"entry_too_large: {exc}", code=ErrorCode.INVALID_INPUT) from exc
    except StepNotReadyError as exc:
        raise OmnigentError(f"step_not_ready: {exc}", code=ErrorCode.CONFLICT) from exc
    except JournalFullError as exc:
        raise OmnigentError(f"journal_full: {exc}", code=ErrorCode.CONFLICT) from exc
    except work_blocks.WorkConflict as exc:
        raise OmnigentError(f"work_conflict: {exc}", code=ErrorCode.CONFLICT) from exc
    except InvalidJournalEntryError as exc:
        raise OmnigentError(f"invalid_entry: {exc}", code=ErrorCode.INVALID_INPUT) from exc


async def require_current_workflow_run(
    conversations: ConversationStore, conversation_id: str, plan_id: str | None
) -> None:
    """Reject run controls from a page that still displays an older invocation."""
    if plan_id is None:
        return

    def is_current() -> bool:
        journal = open_store(conversations)
        conversation = conversations.get_conversation(conversation_id)
        return (
            journal is not None
            and conversation is not None
            and not conversation.archived
            and journal.is_current_run(
                conversation_id,
                plan_id,
                conversation.labels.get(SCHEDULED_TASK_RUN_LABEL_KEY),
            )
        )

    if not await asyncio.to_thread(is_current):
        raise OmnigentError(
            "This run is no longer current. Refresh the runs and try again.",
            code=ErrorCode.CONFLICT,
        )


def _same_session(left: str, right: str) -> bool:
    try:
        return uuid_to_bytes(left.strip()) == uuid_to_bytes(right)
    except InvalidUuidError:
        return False


def _require_attended_session(conversations: ConversationStore, session: Conversation) -> None:
    """Follow automation provenance through sub-agents and independently created workers."""
    provenance = session_provenance(conversations, session)
    if provenance.execution_source != "interactive":
        reason = (
            "This session is part of an automation."
            if provenance.execution_source == "automation"
            else "Could not establish that this session is interactive."
        )
        raise OmnigentError(
            f"unattended_input_not_allowed: {reason} "
            "No one can answer questions or approve requests. Do not ask for input or "
            "write needs_input. Choose an option within the user's authorization and "
            "record the decision, or mark the step failed with the blocker. Continue "
            "independent work.",
            code=ErrorCode.CONFLICT,
        )


def entry_to_response(entry: JournalEntry) -> SessionJournalEntry:
    """Serialize an entry; its author is derived from its kind and a plan's source."""
    omnigent = entry.kind in _OMNIGENT_KINDS or (
        entry.kind == "plan" and entry.content.get("source") == "workflow"
    )
    return SessionJournalEntry(
        id=entry.id,
        position=entry.position,
        created_at=entry.created_at,
        scheduled_task_run_id=entry.scheduled_task_run_id,
        step=entry.step,
        author=SessionJournalAuthor(type="omnigent" if omnigent else "agent"),
        kind=entry.kind,  # type: ignore[arg-type]
        content=public_plan(entry),
        workflow_id=entry.workflow_id,
    )


async def load_workflow_for_run(
    conversation_store: ConversationStore,
    workflow_id: str,
    *,
    user_id: str | None,
    permission_store: PermissionStore | None,
) -> Workflow:
    """Load and validate a saved plan the caller can run before creating its session.

    :param permission_store: Lets someone a workflow is shared with run it; ``None``
        allows only the owner's.
    :raises WorkflowNotFoundError: If the caller can't read such a workflow.
    :raises OmnigentError: If it is a draft or its steps can't start a plan.
    """
    workflow = await _load_workflow(
        conversation_store, workflow_id, user_id=user_id, permission_store=permission_store
    )
    store = _require_store(conversation_store)
    with _journal_errors():
        await asyncio.to_thread(
            store.validate_initial_plan,
            {"name": workflow.name, "steps": workflow.steps, "source": "workflow"},
        )
    return workflow


def _check_proposed_description(conversation_store: ConversationStore, description: str) -> None:
    """Refuse a proposed description its workflow couldn't store, so Save plan can save it.

    Text the journal itself refuses, such as a lone surrogate, is left for it to report.
    """
    try:
        text = normalize_description(description)
    except InvalidJournalEntryError:
        return
    workflows = open_workflow_store(conversation_store)
    if workflows is None:
        return
    try:
        workflows.check_description(text)
    except InvalidWorkflowError as exc:
        raise OmnigentError(f"invalid_entry: {exc}", code=ErrorCode.INVALID_INPUT) from exc


async def _load_workflow(
    conversation_store: ConversationStore,
    workflow_id: str,
    *,
    user_id: str | None,
    permission_store: PermissionStore | None,
) -> Workflow:
    """Look up a workflow with saved steps that the caller owns or that is shared with them."""
    workflows = open_workflow_store(conversation_store)
    workflow = None
    try:
        uuid_to_bytes(workflow_id)
    except InvalidUuidError:
        pass
    else:
        if workflows is not None:
            found = await asyncio.to_thread(
                readable_workflow,
                workflows,
                workflow_id,
                user_id,
                permission_store=permission_store,
            )
            workflow = found[0] if found is not None else None
    if workflow is None:
        raise WorkflowNotFoundError(workflow_id)
    if not workflow.steps:
        raise OmnigentError(
            "workflow_is_draft: save a plan before running this workflow",
            code=ErrorCode.INVALID_INPUT,
        )

    return workflow


async def initialize_workflow_plan(
    conversation_store: ConversationStore,
    session: Conversation,
    workflow: Workflow,
    *,
    user_id: str | None,
) -> None:
    """Snapshot a saved plan before the session can receive its first input."""
    store = _require_store(conversation_store)
    with _journal_errors():
        appended = await asyncio.to_thread(
            store.append,
            session.id,
            "plan",
            {"name": workflow.name, "steps": workflow.steps, "source": "workflow"},
            idempotency_key="workflow:initial-plan",
            workflow_id=workflow.id,
            scheduled_task_run_id=_run_id(session),
        )
    await _observe_entry(conversation_store, store, session, appended, user_id=user_id)


def _run_id(session: Conversation) -> str | None:
    value = session.labels.get(SCHEDULED_TASK_RUN_LABEL_KEY)
    if not value:
        return None
    try:
        return uuid_to_bytes(value).hex()
    except InvalidUuidError:
        _logger.warning("Session %s names an invalid automation run", session.id)
        return None


async def _observe_entry(
    conversation_store: ConversationStore,
    store: SessionJournalStore,
    session: Conversation,
    appended: JournalAppend,
    *,
    user_id: str | None,
) -> None:
    session_id, entry = session.id, appended.entry
    # Every attempt writes its marker: a retry after a failed first marker
    # adds it, and the marker's stable ID keeps it to one.
    if entry.kind not in ("status", "plan"):
        await record_journal_checkpoint(conversation_store, session_id, entry)
        return
    try:
        page = await asyncio.to_thread(
            store.list_entries, session_id, kind="plan", order="desc", after=entry.id, limit=1
        )
        earlier_plan = page.entries[0] if page.entries else None
        if appended.created and appended.cleared_todos:
            session_stream.publish(
                session_id,
                SessionTodosEvent(
                    type="session.todos",
                    conversation_id=session_id,
                    todos=[],
                ).model_dump(),
            )
        if appended.created:
            await asyncio.to_thread(
                log_journal_entry,
                conversation_store,
                session,
                entry,
                earlier_plan,
                user_id=user_id,
            )
        if entry.kind == "status":
            await record_status_marker(conversation_store, session_id, entry, earlier_plan)
        else:
            await record_plan_marker(conversation_store, session_id, entry, earlier_plan)
    except Exception:  # markers are display metadata; the write already succeeded
        _logger.warning("Could not mark %s in the chat of %s", entry.id, session_id, exc_info=True)


def _referenced_session_ids(entries: Sequence[JournalEntry]) -> list[str]:
    """Collect unique referenced session IDs in *entries*, preserving appearance order."""
    ordered: dict[str, None] = {}
    for entry in entries:
        if entry.kind == "dispatch":
            wait_kind = entry.content.get("wait_kind")
            if wait_kind == "peer_message":
                sid = entry.content.get("receiver_session_id")
            elif wait_kind in (None, "session"):
                sid = entry.content.get("session_id")
            else:
                sid = None
            if isinstance(sid, str) and sid:
                ordered.setdefault(sid, None)
        elif entry.kind == "status":
            links = entry.content.get("linked_sessions")
            if isinstance(links, list):
                for sid in links:
                    if isinstance(sid, str) and sid:
                        ordered.setdefault(sid, None)
    return list(ordered)


def _resolve_readable_linked_sessions(
    conversation_store: ConversationStore,
    permission_store: PermissionStore | None,
    user_id: str | None,
    entries: Sequence[JournalEntry],
) -> tuple[dict[str, LinkedSessionSummary], set[str] | None]:
    """Resolve readable live/archived summaries and authorized IDs for *entries*."""
    ids = _referenced_session_ids(entries)
    if not ids:
        return {}, set() if permission_store is not None else None
    from omnigent.server.routes._sessions.helpers import linked_session_summary_from_conversation

    hydrated: dict[str, LinkedSessionSummary] = {}
    readable_ids: set[str] | None = set() if permission_store is not None else None
    for target_id in ids:
        canonical = parse_uuid(target_id)
        if canonical is None:
            continue
        try:
            if permission_store is not None:
                if not check_session_access(
                    user_id, canonical, LEVEL_READ, permission_store, conversation_store
                ):
                    continue
                if readable_ids is not None:
                    readable_ids.add(target_id)
            conv = conversation_store.get_conversation(canonical)
        except (InvalidUuidError, ValueError):
            continue
        except OmnigentError as exc:
            if exc.code in {ErrorCode.NOT_FOUND, ErrorCode.INVALID_INPUT, ErrorCode.FORBIDDEN}:
                continue
            raise
        if conv is None:
            continue
        hydrated[target_id] = linked_session_summary_from_conversation(
            conv, conv_store=conversation_store
        )
    return hydrated, readable_ids


async def _filter_linked_sessions_by_scope(
    request: Request,
    entries: Sequence[JournalEntry],
    hydrated: dict[str, LinkedSessionSummary],
    readable_ids: set[str] | None,
) -> tuple[dict[str, LinkedSessionSummary], set[str] | None]:
    """Enforce agent project scope across hydrated summaries and entry references."""
    if not agent_scope_enabled(request):
        return hydrated, readable_ids
    candidates = (
        set(readable_ids) if readable_ids is not None else set(_referenced_session_ids(entries))
    )
    scoped_readable: set[str] = set()
    for target_id in candidates:
        canonical = parse_uuid(target_id)
        if canonical is None:
            hydrated.pop(target_id, None)
            continue
        try:
            await require_session_scope(request, canonical, "read")
        except OmnigentError as exc:
            if exc.code in {ErrorCode.NOT_FOUND, ErrorCode.FORBIDDEN, ErrorCode.INVALID_INPUT}:
                hydrated.pop(target_id, None)
                continue
            raise
        scoped_readable.add(target_id)
    return hydrated, scoped_readable


def _hydrate_linked_sessions(
    conversation_store: ConversationStore,
    permission_store: PermissionStore | None,
    user_id: str | None,
    entries: Sequence[JournalEntry],
) -> dict[str, LinkedSessionSummary]:
    """Resolve readable live/archived summaries for sessions named in *entries*."""
    hydrated, _ = _resolve_readable_linked_sessions(
        conversation_store, permission_store, user_id, entries
    )
    return hydrated


def _redact_unreadable_links(
    responses: list[SessionJournalEntry],
    readable_ids: set[str] | None,
) -> list[SessionJournalEntry]:
    """Strip linked session IDs a viewer lacks read access to, preserving ``[]`` clears."""
    if readable_ids is None:
        return responses
    for response in responses:
        if response.kind == "dispatch":
            if response.content.get("wait_kind") == "peer_message":
                rid = response.content.get("receiver_session_id")
                if isinstance(rid, str) and rid not in readable_ids:
                    response.content = {"wait_kind": "peer_message", "redacted": True}
            else:
                sid = response.content.get("session_id")
                if isinstance(sid, str) and sid not in readable_ids:
                    response.content = {"redacted": True}
        elif response.kind == "status":
            links = response.content.get("linked_sessions")
            if isinstance(links, list) and links:
                filtered = [sid for sid in links if isinstance(sid, str) and sid in readable_ids]
                dropped = len(links) - len(filtered)
                if dropped > 0:
                    response.content = {
                        **response.content,
                        "linked_sessions": filtered,
                        "redacted_links": dropped,
                    }
    return responses


def _entries_to_responses(
    store: SessionJournalStore,
    entries: Sequence[JournalEntry],
    readable_ids: set[str] | None = None,
) -> list[SessionJournalEntry]:
    """Include authoritative legacy graph context even when the page omits replans."""
    responses = _redact_unreadable_links(
        [entry_to_response(entry) for entry in entries], readable_ids
    )
    latest = max(
        (entry for entry in entries if entry.kind == "plan"),
        key=lambda entry: entry.position,
        default=None,
    )
    if latest is not None:
        (revision,) = store.plan_graph_revisions([latest])
        for response in responses:
            if response.id == latest.id:
                response.content = {**response.content, "graph_revision": revision}
    return responses


_NON_DURABLE_TIMER_GRACE_S = 30
_ACTIVE_PEER_STATES = frozenset({"pending", "queued", "held", "delivering", "delivered"})
_TERMINAL_PEER_STATES = frozenset({"failed", "expired", "refused_by_user"})
TIMER_WAITS_LABEL_KEY = "omnigent.timer_waits"


def _timer_wait_label_deletes(current: dict[str, str], encoded: dict[str, str]) -> set[str]:
    prefix = f"{TIMER_WAITS_LABEL_KEY}."
    return {
        key
        for key in current
        if (key == TIMER_WAITS_LABEL_KEY or key.startswith(prefix)) and key not in encoded
    }


def _update_timer_wait_label(
    conversation_store: ConversationStore,
    session_id: str,
    timer_id: str,
    *,
    step: str,
    fire_at: int,
    now: int,
    idempotency_key: str | None = None,
) -> None:
    """Refresh one repeating non-durable timer deadline in place, pruning expired entries."""
    key_hash = (
        hashlib.sha256(idempotency_key.encode("utf-8")).hexdigest()[:16]
        if idempotency_key is not None
        else None
    )

    def change(current: dict[str, str]) -> LabelGroupChange:
        raw = decode_json_labels(current, TIMER_WAITS_LABEL_KEY)
        waits: dict[str, dict[str, Any]] = {}
        if isinstance(raw, dict):
            for key, value in raw.items():
                if (
                    isinstance(key, str)
                    and isinstance(value, dict)
                    and type(value.get("fire_at")) is int
                    and value["fire_at"] + _NON_DURABLE_TIMER_GRACE_S >= now
                    and isinstance(value.get("step"), str)
                ):
                    saved_keys = value.get("keys")
                    copied_keys = (
                        {
                            rk: rv
                            for rk, rv in saved_keys.items()
                            if isinstance(rk, str) and isinstance(rv, list) and len(rv) == 2
                        }
                        if isinstance(saved_keys, dict)
                        else {}
                    )
                    waits[key] = {
                        "step": value["step"],
                        "fire_at": value["fire_at"],
                        **({"keys": copied_keys} if copied_keys else {}),
                    }
        prev = waits.get(timer_id)
        prev_keys: dict[str, list[Any]] = dict(prev.get("keys", {})) if prev is not None else {}
        if key_hash is not None and key_hash in prev_keys:
            if prev_keys[key_hash] != [step, fire_at]:
                raise InvalidJournalEntryError(
                    "idempotency_key was already used for a different dispatch entry"
                )
            return LabelGroupChange({}, set())
        effective_fire_at = (
            max(prev["fire_at"], fire_at)
            if prev is not None and prev.get("step") == step and type(prev.get("fire_at")) is int
            else fire_at
        )
        if key_hash is not None:
            prev_keys.pop(key_hash, None)
            prev_keys[key_hash] = [step, fire_at]
            while len(prev_keys) > 8:
                prev_keys.pop(next(iter(prev_keys)))
        waits[timer_id] = {
            "step": step,
            "fire_at": effective_fire_at,
            **({"keys": prev_keys} if prev_keys else {}),
        }
        encoded = encode_json_labels(TIMER_WAITS_LABEL_KEY, waits)
        return LabelGroupChange(
            upserts=encoded, deletes=_timer_wait_label_deletes(current, encoded)
        )

    conversation_store.mutate_label_group(session_id, TIMER_WAITS_LABEL_KEY, change)


def _delete_timer_wait_label(
    conversation_store: ConversationStore,
    session_id: str,
    timer_id: str,
) -> None:
    """Remove a settled non-durable repeating timer deadline if present."""

    def change(current: dict[str, str]) -> LabelGroupChange:
        raw = decode_json_labels(current, TIMER_WAITS_LABEL_KEY)
        if not isinstance(raw, dict) or timer_id not in raw:
            return LabelGroupChange({}, set())
        remaining = {key: value for key, value in raw.items() if key != timer_id}
        encoded = encode_json_labels(TIMER_WAITS_LABEL_KEY, remaining) if remaining else {}
        return LabelGroupChange(
            upserts=encoded, deletes=_timer_wait_label_deletes(current, encoded)
        )

    conversation_store.mutate_label_group(session_id, TIMER_WAITS_LABEL_KEY, change)


def project_current_run_step_waits(
    journal_store: SessionJournalStore,
    conversation_store: ConversationStore,
    peer_message_store: PeerMessageStore | None,
    scheduled_task_store: ScheduledTaskStore | None,
    session_id: str,
    now: int,
    *,
    readable_session_ids: set[str] | None = None,
    wait_entries: Sequence[JournalEntry] | None = None,
) -> dict[str, list[StepWaitSummary]]:
    """Compute active and terminal wait summaries across all current-run dispatches."""
    entries = (
        list(wait_entries)
        if wait_entries is not None
        else journal_store.current_run_wait_entries(session_id)
    )
    if not entries:
        return {}
    settled_timers: set[tuple[str, str]] = set()
    latest: dict[tuple[str, str, str], JournalEntry] = {}
    for entry in entries:
        if not entry.step:
            continue
        wait_kind = entry.content.get("wait_kind")
        if entry.kind == "dispatch_result":
            if wait_kind == "timer":
                timer_id = entry.content.get("timer_id")
                if isinstance(timer_id, str) and timer_id:
                    settled_timers.add((entry.step, timer_id))
            continue
        if entry.kind != "dispatch" or wait_kind not in ("user_card", "timer", "peer_message"):
            continue
        if wait_kind == "user_card":
            wait_id = entry.content.get("elicitation_id")
        elif wait_kind == "timer":
            wait_id = entry.content.get("timer_id")
        else:
            wait_id = entry.content.get("peer_id")
        if isinstance(wait_id, str) and wait_id:
            wait_key = (entry.step, wait_kind, wait_id)
            latest.pop(wait_key, None)
            latest[wait_key] = entry
    if not latest:
        return {}

    has_cards = any(kind == "user_card" for _, kind, _ in latest)
    has_repeating_nondurable = any(
        kind == "timer"
        and entry.content.get("durable") is not True
        and entry.content.get("repeat") is True
        for (_, kind, _), entry in latest.items()
    )
    durable_timer_ids = [
        wait_id
        for (_, kind, wait_id), entry in latest.items()
        if kind == "timer" and entry.content.get("durable") is True
    ]
    peer_ids = [wait_id for _, kind, wait_id in latest if kind == "peer_message"]

    cards_by_id = (
        {
            card.elicitation_id: card
            for card in conversation_store.list_detached_cards_for_session(session_id)
        }
        if has_cards
        else {}
    )
    timer_wait_labels: Mapping[str, Any] = {}
    if has_repeating_nondurable:
        conv = conversation_store.get_conversation(session_id)
        if conv is not None:
            decoded = decode_json_labels(conv.labels, TIMER_WAITS_LABEL_KEY)
            if isinstance(decoded, dict):
                timer_wait_labels = decoded
    tasks_by_id = (
        scheduled_task_store.get_many(durable_timer_ids)
        if scheduled_task_store is not None and durable_timer_ids
        else {}
    )
    peers_by_id = (
        peer_message_store.get_many(peer_ids)
        if peer_message_store is not None and peer_ids
        else {}
    )

    projected: dict[str, list[StepWaitSummary]] = {}
    for (step, wait_kind, wait_id), entry in latest.items():
        if wait_kind == "user_card":
            card = cards_by_id.get(wait_id)
            active = bool(
                card is not None
                and card.session_id == session_id
                and card.state == "pending"
                and card.expires_at > now
            )
            raw_qid = entry.content.get("qid")
            summary = StepWaitSummary(
                kind="user_card",
                id=wait_id,
                active=active,
                elicitation_id=wait_id,
                qid=raw_qid if isinstance(raw_qid, str) and raw_qid else None,
                position=entry.position,
            )
        elif wait_kind == "timer":
            raw_fire = entry.content.get("fire_at")
            fallback_fire = (
                raw_fire if isinstance(raw_fire, int) and not isinstance(raw_fire, bool) else None
            )
            is_durable = entry.content.get("durable") is True
            if is_durable:
                task = tasks_by_id.get(wait_id)
                active = bool(
                    task is not None
                    and task.kind == "timer"
                    and task.session_id == session_id
                    and task.state == "active"
                )
                fire_at = (
                    task.next_run_at
                    if active and task is not None and task.next_run_at is not None
                    else fallback_fire
                )
            else:
                fire_at = fallback_fire
                if entry.content.get("repeat") is True:
                    label_entry = timer_wait_labels.get(wait_id)
                    if (
                        isinstance(label_entry, dict)
                        and label_entry.get("step") == step
                        and type(label_entry.get("fire_at")) is int
                    ):
                        label_fire = label_entry["fire_at"]
                        fire_at = label_fire if fire_at is None else max(fire_at, label_fire)
                active = bool(
                    (step, wait_id) not in settled_timers
                    and fire_at is not None
                    and now <= fire_at + _NON_DURABLE_TIMER_GRACE_S
                )
            summary = StepWaitSummary(
                kind="timer",
                id=wait_id,
                active=active,
                fire_at=fire_at,
                durable=is_durable,
                position=entry.position,
            )
        else:
            raw_receiver = entry.content.get("receiver_session_id")
            receiver_id = raw_receiver if isinstance(raw_receiver, str) and raw_receiver else None
            peer_session_id = (
                None
                if receiver_id is None
                or (readable_session_ids is not None and receiver_id not in readable_session_ids)
                else receiver_id
            )
            msg = peers_by_id.get(wait_id)
            if msg is not None and msg.sender_session_id != session_id:
                msg = None
            active = False
            terminal_state: str | None = None
            if msg is not None and msg.replied_at is None:
                if msg.state in _ACTIVE_PEER_STATES:
                    active = True
                elif msg.state in _TERMINAL_PEER_STATES:
                    terminal_state = msg.state
            summary = StepWaitSummary(
                kind="peer_message",
                id=wait_id,
                active=active,
                peer_session_id=peer_session_id,
                terminal_state=terminal_state,
                position=entry.position,
            )
        projected.setdefault(step, []).append(summary)
    return projected


async def append_user_card_dispatch(
    conversation_store: ConversationStore,
    session: Conversation,
    *,
    step: str,
    elicitation_id: str,
    qid: str,
    user_id: str | None,
) -> JournalEntry:
    """Append an Omnigent-authored ``user_card`` dispatch entry for an async question."""
    store = _require_store(conversation_store)
    appended = await asyncio.to_thread(
        lambda: store.append(
            session.id,
            "dispatch",
            {"wait_kind": "user_card", "elicitation_id": elicitation_id, "qid": qid},
            idempotency_key=f"dispatch:card:{elicitation_id}",
            step=step,
            scheduled_task_run_id=_run_id(session),
        )
    )
    await _observe_entry(conversation_store, store, session, appended, user_id=user_id)
    if appended.created:
        session_stream.publish(
            session.id,
            {
                "type": "session.journal.appended",
                "conversation_id": session.id,
                "entry": entry_to_response(appended.entry).model_dump(),
            },
        )
    return appended.entry


async def settle_cancelled_timer_wait(
    conversation_store: ConversationStore,
    session: Conversation,
    timer_id: str,
    *,
    user_id: str | None,
) -> None:
    """Append ``dispatch_result`` for every current-run step attached to a cancelled timer."""
    store = open_store(conversation_store)
    if store is None:
        return
    entries = await asyncio.to_thread(store.current_run_wait_entries, session.id)
    steps = list(
        dict.fromkeys(
            entry.step
            for entry in entries
            if entry.kind == "dispatch"
            and entry.content.get("wait_kind") == "timer"
            and entry.content.get("timer_id") == timer_id
            and entry.step
        )
    )
    for step in steps:
        key_hash = hashlib.sha256(f"{timer_id}:{step}".encode()).hexdigest()[:32]
        appended = await asyncio.to_thread(
            store.append,
            session.id,
            "dispatch_result",
            {"wait_kind": "timer", "timer_id": timer_id, "outcome": "cancelled"},
            idempotency_key=f"dr:timer:{key_hash}:cancelled",
            step=step,
            scheduled_task_run_id=_run_id(session),
        )
        await _observe_entry(conversation_store, store, session, appended, user_id=user_id)
        if appended.created:
            session_stream.publish(
                session.id,
                {
                    "type": "session.journal.appended",
                    "conversation_id": session.id,
                    "entry": entry_to_response(appended.entry).model_dump(),
                },
            )


def create_session_journal_router(
    conversation_store: ConversationStore,
    *,
    auth_provider: AuthProvider | None = None,
    permission_store: PermissionStore | None = None,
    peer_message_store: PeerMessageStore | None = None,
    scheduled_task_store: ScheduledTaskStore | None = None,
) -> APIRouter:
    """Build the session journal router, mounted under ``/v1``.

    :param conversation_store: The server's conversation store. Journals are
        stored in its database; without a SQL backend every route answers 404.
    :param auth_provider: Identifies the caller; ``None`` in single-user mode.
    :param permission_store: Session grants; ``None`` disables enforcement.
    :param peer_message_store: Optional store for peer reply wait hydration.
    :param scheduled_task_store: Optional store for durable timer wait hydration.
    """
    router = APIRouter(dependencies=[Depends(require_workflows)])

    def _store() -> SessionJournalStore:
        return _require_store(conversation_store)

    def _peer_store(request: Request) -> PeerMessageStore | None:
        return peer_message_store or getattr(request.app.state, "peer_message_store", None)

    def _task_store(request: Request) -> ScheduledTaskStore | None:
        return scheduled_task_store or getattr(request.app.state, "scheduled_task_store", None)

    async def _session(request: Request, session_id: str, level: int) -> Conversation:
        user_id = get_user_id(request, auth_provider)
        access = await require_access_and_level(
            user_id, session_id, level, permission_store, conversation_store
        )
        conversation = access.conversation or await asyncio.to_thread(
            conversation_store.get_conversation, session_id
        )
        if conversation is None:
            raise session_not_found()
        return conversation

    def _work_access(request: Request, session: Conversation) -> WorkAccess:
        return WorkAccess(
            request,
            get_user_id(request, auth_provider),
            session,
            conversation_store,
            permission_store,
        )

    @router.get("/sessions/{session_id}/journal/work-blocks", include_in_schema=False)
    async def list_work_blocks(
        request: Request,
        session_id: str,
        response: Response,
        block_id: str | None = None,
        after: str | None = Query(None, max_length=100),
        limit: int = Query(20, ge=1, le=100),
    ) -> dict[str, Any]:
        session = await _session(request, session_id, LEVEL_READ)
        response.headers["Cache-Control"] = "no-store"
        plan = await asyncio.to_thread(_store().current_plan, session.id)
        if plan is None or is_cleared_plan(plan.content):
            return {"revision": None, "items": [], "reset_required": bool(after)}
        access = _work_access(request, session)
        with _journal_errors():
            items, ungrouped = await access.project(plan, block_id, _store())
        return work_page(
            plan,
            items,
            ungrouped=ungrouped,
            user_id=access.user_id,
            block_id=block_id,
            after=after,
            limit=limit,
        )

    @router.get("/sessions/{session_id}/journal", response_model=SessionJournalPage)
    async def list_session_journal(
        request: Request,
        session_id: str,
        limit: int = Query(100, ge=1, le=JOURNAL_PAGE_MAX),
        after: str | None = None,
        before: str | None = None,
        order: Literal["asc", "desc"] = "asc",
        kind: JournalEntryKind | None = None,
        step: str | None = None,
    ) -> SessionJournalPage:
        """One page of the session's journal by position; requires read access.

        ``after`` continues in the sort order and ``before`` goes against it,
        both taking entry IDs, as for conversation items.
        """
        session = await _session(request, session_id, LEVEL_READ)
        store = _store()
        try:
            page = await asyncio.to_thread(
                store.list_entries,
                session.id,
                limit=limit,
                order=order,
                after=after,
                before=before,
                kind=kind,
                step=step,
            )
        except ValueError as exc:
            raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from exc
        user_id = get_user_id(request, auth_provider)
        wait_entries = await asyncio.to_thread(store.current_run_wait_entries, session.id)
        hydration_entries = [*page.entries, *wait_entries] if wait_entries else page.entries
        linked_sessions, readable_ids = await asyncio.to_thread(
            _resolve_readable_linked_sessions,
            conversation_store,
            permission_store,
            user_id,
            hydration_entries,
        )
        linked_sessions, readable_ids = await _filter_linked_sessions_by_scope(
            request,
            hydration_entries,
            linked_sessions,
            readable_ids,
        )
        step_waits = await asyncio.to_thread(
            project_current_run_step_waits,
            store,
            conversation_store,
            _peer_store(request),
            _task_store(request),
            session.id,
            int(time.time()),
            readable_session_ids=readable_ids,
            wait_entries=wait_entries,
        )
        data = await asyncio.to_thread(_entries_to_responses, store, page.entries, readable_ids)
        inherited = [row for row in data if row.kind == "status" and "carried_from" in row.content]
        if inherited:
            from omnigent.server.succession_journal import verified_succession

            receipt = await asyncio.to_thread(verified_succession, conversation_store, session.id)
            pending = await asyncio.to_thread(
                receipts_for_page, store, session.id, [row.id for row in inherited]
            )
            owner = await asyncio.to_thread(
                is_session_owner,
                user_id,
                session,
                auth_provider=auth_provider,
                permission_store=permission_store,
            )
            for row in inherited:
                source = row.content["carried_from"]
                if source["successor"] != session.id:
                    row.content.pop("carried_from")
                    row.content.pop("pending_receipt", None)
                    row.content.pop("user_action", None)
                    continue
                if row.id in pending:
                    row.content["pending_receipt"] = pending[row.id]
                if not owner:
                    row.content.pop("carried_from")
                    row.content.pop("user_action", None)
                elif (
                    receipt is not None
                    and receipt.id == source["succession_id"]
                    and not session.archived
                    and not session.labels.get(SUCCEEDED_BY_LABEL_KEY)
                    and session.labels.get(SUCCEEDS_LABEL_KEY) == source["predecessor"]
                    and row.content.get("user_action") == "manual_receipt"
                    and not is_agent_connection(request)
                ):
                    if not row.content.get("pending_receipt"):
                        row.content["response_owner"] = "successor"
                    elif pending.get(row.id, {}).get("notification_pending"):
                        row.content["retry_notification"] = True
        if session.labels.get(SUCCEEDED_BY_LABEL_KEY):
            for row in data:
                if row.kind == "status" and row.content.get("status") == "needs_input":
                    row.content.pop("user_action", None)
        return SessionJournalPage(
            data=data,
            first_id=data[0].id if data else None,
            last_id=data[-1].id if data else None,
            has_more=page.has_more,
            linked_sessions=linked_sessions,
            step_waits=step_waits,
        )

    @router.post(
        "/sessions/{session_id}/journal/handled/{wait_id}",
        status_code=204,
        include_in_schema=False,
    )
    async def report_inherited_wait(
        request: Request, session_id: str, wait_id: str, step: str, plan_id: str
    ) -> Response:
        from omnigent.server.routes.device_auth import _require_browser_origin
        from omnigent.server.session_succession import _post_system_message, scheduled_send_lock
        from omnigent.server.succession_journal import handle_report

        _require_browser_origin(request)
        user_id = require_user(request, auth_provider)
        session = await _session(request, session_id, LEVEL_EDIT)
        if is_agent_connection(request) or not await asyncio.to_thread(
            is_session_owner,
            user_id,
            session,
            auth_provider=auth_provider,
            permission_store=permission_store,
        ):
            raise OmnigentError(
                "Only the session owner may report a wait.", code=ErrorCode.FORBIDDEN
            )
        if parse_uuid(wait_id) != wait_id or parse_uuid(plan_id) != plan_id:
            raise OmnigentError("Invalid wait or plan.", code=ErrorCode.INVALID_INPUT)
        async with scheduled_send_lock(session.id):
            await asyncio.to_thread(_require_attended_session, conversation_store, session)
            await require_current_workflow_run(conversation_store, session.id, plan_id)
            with _journal_errors():
                receipt_id = await asyncio.to_thread(
                    handle_report, conversation_store, _store(), session.id, plan_id, step, wait_id
                )
            if receipt_id is not None:
                delivered = await _post_system_message(
                    session.id,
                    f"Step {step} was reported handled. Verify the evidence once if still current "
                    f"and record the result with recheck_of={wait_id}. "
                    "This grants no authority or consent.",
                    pending_notice_id=receipt_id,
                    conversation_store=conversation_store,
                    runner_router=getattr(request.app.state, "runner_router", None),
                )
                if not delivered:
                    raise OmnigentError(
                        "The receipt was saved. Retry notification.",
                        code=ErrorCode.RUNNER_UNAVAILABLE,
                    )
                await asyncio.to_thread(
                    mark_notified, _store(), session.id, step, wait_id, receipt_id
                )
        return Response(status_code=204)

    @router.get(
        "/sessions/{session_id}/journal/current-run/{plan_id}",
        status_code=204,
        include_in_schema=False,
    )
    async def check_current_run(
        request: Request, session_id: str, plan_id: Annotated[str, Path(pattern=r"^[0-9a-f]{32}$")]
    ) -> Response:
        session = await _session(request, session_id, LEVEL_EDIT)
        await require_current_workflow_run(conversation_store, session.id, plan_id)
        return Response(status_code=204)

    async def _agent_session(request: Request, session_id: str) -> Conversation:
        """The session, when the call comes from its own runner."""
        session = await _session(request, session_id, LEVEL_EDIT)
        source = request.headers.get(ORCHESTRATION_SOURCE_HEADER)
        if session.labels.get(SUCCEEDED_BY_LABEL_KEY):
            raise OmnigentError("The previous session is read-only.", code=ErrorCode.CONFLICT)
        if source is None or not _same_session(source, session.id):
            raise OmnigentError(
                "Only the session's own agent writes its journal", code=ErrorCode.FORBIDDEN
            )
        user_id = get_user_id(request, auth_provider)
        if permission_store is not None and user_id not in (None, RESERVED_USER_LOCAL):
            # Local single-user runners may use stable IDs unrelated to tunnel tokens.
            token = (request.headers.get(RUNNER_TUNNEL_TOKEN_HEADER) or "").strip()
            if (
                not token
                or not session.runner_id
                or token_bound_runner_id(token) != session.runner_id
            ):
                raise OmnigentError(
                    "Only the session's bound runner writes its journal", code=ErrorCode.FORBIDDEN
                )
        return session

    async def _append(
        session: Conversation,
        kind: str,
        content: dict[str, Any],
        *,
        idempotency_key: str,
        step: str | None,
        user_id: str | None,
        workflow_id: str | None = None,
        start_run: bool = True,
        require_plan_id: str | None = None,
        work_ops: list[work_blocks.Operation] | None = None,
        result_plan_id: str | None = None,
    ) -> JournalAppend:
        store = _store()
        if kind == "status" and content.get("status") == "needs_input":
            await asyncio.to_thread(_require_attended_session, conversation_store, session)
        with _journal_errors():
            if kind == "status" and content.get("message_id") is not None:
                # Only a persisted, visible message of this session can be a wait anchor.
                content = normalize_content(kind, content)
                anchor = content["message_id"]
                item = None
                if (
                    isinstance(anchor, str)
                    and len(anchor) == 32
                    and all(c in "0123456789abcdef" for c in anchor)
                ):
                    item = await asyncio.to_thread(conversation_store.get_item, session.id, anchor)
                if item is None or not isinstance(item.data, MessageData) or item.data.is_meta:
                    raise InvalidJournalEntryError(
                        "message_id must identify a visible message in this session"
                    )

            appended = await asyncio.to_thread(
                lambda: store.append(
                    session.id,
                    kind,
                    content,
                    idempotency_key=idempotency_key,
                    step=step,
                    scheduled_task_run_id=_run_id(session),
                    workflow_id=workflow_id,
                    start_run=start_run,
                    require_plan_id=require_plan_id,
                    work_ops=work_ops,
                    result_plan_id=result_plan_id,
                )
            )
        await _observe_entry(conversation_store, store, session, appended, user_id=user_id)
        return appended

    @router.post(
        "/sessions/{session_id}/journal",
        response_model=SessionJournalAppendResponse,
        response_model_exclude_unset=True,
    )
    async def append_session_journal_entry(
        request: Request, session_id: str, body: SessionJournalAppendRequest
    ) -> SessionJournalAppendResponse:
        """Append an entry written by the session's agent; only its runner calls this."""
        session = await _agent_session(request, session_id)
        work_ops = None
        base_id = None
        result_plan_id = None
        if body.kind == "status" and "result_plan_id" in body.content:
            result_plan_id = body.content.pop("result_plan_id")
            if not isinstance(result_plan_id, str) or parse_uuid(result_plan_id) != result_plan_id:
                raise OmnigentError("invalid result plan", code=ErrorCode.INVALID_INPUT)
        if body.kind == "plan":
            if "work_ops" in body.content:
                base_id = body.content.get("require_plan_id")
                if (
                    set(body.content) != {"require_plan_id", "work_ops"}
                    or not isinstance(base_id, str)
                    or parse_uuid(base_id) != base_id
                    or body.workflow_id is not None
                ):
                    raise OmnigentError("invalid work edit", code=ErrorCode.INVALID_INPUT)
                with _journal_errors():
                    work_ops = work_blocks.parse_ops(body.content["work_ops"])
                await _work_access(request, session).check_update(work_ops)
            elif "clear" in body.content:
                if body.content != {"clear": True}:
                    raise OmnigentError(
                        "invalid_entry: clearing a plan takes only clear=true",
                        code=ErrorCode.INVALID_INPUT,
                    )
                if body.workflow_id is not None:
                    raise OmnigentError(
                        "invalid_entry: a cleared plan cannot name a workflow",
                        code=ErrorCode.INVALID_INPUT,
                    )
            elif set(body.content) - {"description"} != {"name", "steps"}:
                # Only the server can attribute a plan to a saved workflow snapshot.
                raise OmnigentError(
                    "invalid_entry: a plan's content has name and steps, "
                    "and optionally description",
                    code=ErrorCode.INVALID_INPUT,
                )
        if body.kind == "status" and body.content.get("linked_sessions") is not None:
            with _journal_errors():
                links = normalize_linked_sessions(body.content["linked_sessions"])
            for sid in links:
                if _same_session(sid, session.id):
                    raise OmnigentError(
                        "invalid_entry: linked_sessions cannot reference the current session",
                        code=ErrorCode.INVALID_INPUT,
                    )
                await require_session_scope(request, sid, "read")
            body.content["linked_sessions"] = links
        description = body.content.get("description") if body.kind == "plan" else None
        if isinstance(description, str) and description.strip():
            await asyncio.to_thread(_check_proposed_description, conversation_store, description)
        if body.workflow_id is not None:
            await _require_workflow(request, body.kind, body.workflow_id)
        appended = await _append(
            session,
            body.kind,
            {} if work_ops is not None else body.content,
            idempotency_key=body.idempotency_key,
            step=body.step,
            user_id=get_user_id(request, auth_provider),
            workflow_id=body.workflow_id,
            start_run=body.start_run,
            require_plan_id=base_id,
            work_ops=work_ops,
            result_plan_id=result_plan_id,
        )
        base = (await asyncio.to_thread(_entries_to_responses, _store(), [appended.entry]))[0]
        extra: dict[str, Any] = (
            {
                "dropped_unfinished_steps": [
                    DroppedPlanStep(id=s.id, name=s.name, status=s.status)
                    for s in appended.dropped_unfinished_steps
                ]
            }
            if appended.dropped_unfinished_steps
            else {}
        )
        return SessionJournalAppendResponse(**base.model_dump(), **extra)

    @router.post("/sessions/{session_id}/journal/dispatches", response_model=SessionJournalEntry)
    async def append_session_journal_dispatch(
        request: Request, session_id: str, body: SessionJournalDispatchRequest
    ) -> SessionJournalEntry:
        """Append an Omnigent-authored dispatch or wait attachment for a plan step."""
        session = await _agent_session(request, session_id)
        wait_kind = body.wait_kind or "session"
        with _journal_errors():
            step = normalize_step_id(body.step)
            if wait_kind == "session":
                if (
                    body.session_id is None
                    or body.timer_id is not None
                    or body.fire_at is not None
                    or body.repeat is not None
                    or body.durable is not None
                    or body.peer_id is not None
                    or body.receiver_session_id is not None
                ):
                    raise InvalidJournalEntryError(
                        "a session dispatch requires session_id and no wait-specific fields"
                    )
                target_id = normalize_session_id(body.session_id)
                if _same_session(target_id, session.id):
                    raise OmnigentError(
                        "invalid_entry: linked_sessions cannot reference the current session",
                        code=ErrorCode.INVALID_INPUT,
                    )
                content = normalize_dispatch({"session_id": target_id})
                auth_target_id: str | None = target_id
            elif wait_kind == "timer":
                if (
                    body.session_id is not None
                    or body.peer_id is not None
                    or body.receiver_session_id is not None
                ):
                    raise InvalidJournalEntryError(
                        "a timer dispatch takes only timer_id, fire_at, repeat, and durable"
                    )
                content = normalize_dispatch(
                    {
                        "wait_kind": "timer",
                        "timer_id": body.timer_id,
                        "fire_at": body.fire_at,
                        "repeat": body.repeat,
                        "durable": body.durable,
                    }
                )
                auth_target_id = None
            else:
                if (
                    body.session_id is not None
                    or body.timer_id is not None
                    or body.fire_at is not None
                    or body.repeat is not None
                    or body.durable is not None
                ):
                    raise InvalidJournalEntryError(
                        "a peer_message dispatch takes only peer_id and receiver_session_id"
                    )
                content = normalize_dispatch(
                    {
                        "wait_kind": "peer_message",
                        "peer_id": body.peer_id,
                        "receiver_session_id": body.receiver_session_id,
                    }
                )
                receiver_id = content["receiver_session_id"]
                if _same_session(receiver_id, session.id):
                    raise OmnigentError(
                        "invalid_entry: linked_sessions cannot reference the current session",
                        code=ErrorCode.INVALID_INPUT,
                    )
                peer_store = _peer_store(request)
                if peer_store is None:
                    raise OmnigentError(
                        "invalid_entry: peer message store is unavailable",
                        code=ErrorCode.INVALID_INPUT,
                    )
                msg = await asyncio.to_thread(peer_store.get, content["peer_id"])
                if (
                    msg is None
                    or msg.sender_session_id != session.id
                    or msg.receiver_session_id != receiver_id
                ):
                    raise OmnigentError(
                        "invalid_entry: peer_id does not belong to this sender and receiver",
                        code=ErrorCode.INVALID_INPUT,
                    )
                auth_target_id = receiver_id
        if auth_target_id is not None:
            await _session(request, auth_target_id, LEVEL_READ)
            await require_session_scope(request, auth_target_id, "read")
        if (
            wait_kind == "timer"
            and content.get("durable") is False
            and content.get("repeat") is True
        ):
            store = _store()
            existing_by_key = (
                await asyncio.to_thread(
                    store.entry_for_idempotency_key, session.id, body.idempotency_key
                )
                if body.idempotency_key is not None
                else None
            )
            if existing_by_key is None:
                current_waits = await asyncio.to_thread(store.current_run_wait_entries, session.id)
                settled_ids = {
                    (item.step, item.content.get("timer_id"))
                    for item in current_waits
                    if item.kind == "dispatch_result" and item.content.get("wait_kind") == "timer"
                }
                existing_timer = next(
                    (
                        item
                        for item in reversed(current_waits)
                        if item.kind == "dispatch"
                        and item.step == step
                        and item.content.get("wait_kind") == "timer"
                        and item.content.get("timer_id") == content["timer_id"]
                        and item.content.get("durable") is False
                        and item.content.get("repeat") is True
                        and (item.step, content["timer_id"]) not in settled_ids
                    ),
                    None,
                )
                if existing_timer is not None:
                    with _journal_errors():
                        await asyncio.to_thread(
                            _update_timer_wait_label,
                            conversation_store,
                            session.id,
                            content["timer_id"],
                            step=step,
                            fire_at=content["fire_at"],
                            now=int(time.time()),
                            idempotency_key=body.idempotency_key,
                        )
                    return entry_to_response(existing_timer)
                # Runner ticks only refresh a live attachment. After a clear, settlement
                # or input change, the same step id can refer to unrelated work.
                if body.idempotency_key.startswith(f"dispatch:timer:{content['timer_id']}:tick:"):
                    raise OmnigentError(
                        "timer is no longer attached to this step", code=ErrorCode.INVALID_INPUT
                    )
        entry = (
            await _append(
                session,
                "dispatch",
                content,
                idempotency_key=body.idempotency_key,
                step=step,
                user_id=get_user_id(request, auth_provider),
            )
        ).entry
        returned_target = (
            entry.content.get("receiver_session_id")
            if entry.content.get("wait_kind") == "peer_message"
            else entry.content.get("session_id")
        )
        if (
            isinstance(returned_target, str)
            and returned_target
            and returned_target != auth_target_id
        ):
            await _session(request, returned_target, LEVEL_READ)
            await require_session_scope(request, returned_target, "read")
        return entry_to_response(entry)

    @router.post(
        "/sessions/{session_id}/journal/dispatch-results", response_model=SessionJournalEntry
    )
    async def append_session_journal_dispatch_result(
        request: Request, session_id: str, body: SessionJournalDispatchResultRequest
    ) -> SessionJournalEntry:
        """Record settlement of a non-durable runner timer wait."""
        session = await _agent_session(request, session_id)
        with _journal_errors():
            step = normalize_step_id(body.step)
            content = normalize_dispatch_result(
                {
                    "wait_kind": body.wait_kind,
                    "timer_id": body.timer_id,
                    "outcome": body.outcome,
                }
            )
        entry = (
            await _append(
                session,
                "dispatch_result",
                content,
                idempotency_key=body.idempotency_key,
                step=step,
                user_id=get_user_id(request, auth_provider),
            )
        ).entry
        try:
            await asyncio.to_thread(
                _delete_timer_wait_label, conversation_store, session.id, content["timer_id"]
            )
        except Exception:
            _logger.warning(
                "Could not prune timer wait label %s in %s",
                content["timer_id"],
                session.id,
                exc_info=True,
            )
        return entry_to_response(entry)

    async def _require_workflow(request: Request, kind: str, workflow_id: str) -> None:
        """Refuse a workflow on anything but a plan, or one the caller can't run."""
        if kind != "plan":
            raise OmnigentError(
                "invalid_entry: only a plan names a workflow", code=ErrorCode.INVALID_INPUT
            )
        await _load_workflow(
            conversation_store,
            workflow_id,
            user_id=get_user_id(request, auth_provider),
            permission_store=permission_store,
        )

    @router.post(
        "/sessions/{session_id}/journal/input-requests",
        response_model=SessionJournalInputRequested,
    )
    async def request_session_journal_input(
        request: Request, session_id: str, body: SessionJournalInputRequest
    ) -> SessionJournalInputRequested:
        """Mark a task waiting for the user and ask them; only the session's runner calls this.

        The task gets a ``needs_input`` status naming the first question, and the
        questions go out as an elicitation with the web's question form. A retry
        with the same idempotency key reuses the status and the elicitation ID.
        """
        session = await _agent_session(request, session_id)
        try:
            step = normalize_step_id(body.step)
            questions = normalize_questions(body.questions)
        except InvalidJournalEntryError as exc:
            raise OmnigentError(f"invalid_input: {exc}", code=ErrorCode.INVALID_INPUT) from exc
        plan = await asyncio.to_thread(_store().current_plan, session.id)
        task = next(
            (item for item in (plan.content["steps"] if plan else []) if item["id"] == step),
            None,
        )
        if plan is None or is_cleared_plan(plan.content) or task is None:
            raise OmnigentError(
                "invalid_input: the session has no plan; write one first"
                if plan is None or is_cleared_plan(plan.content)
                else f"invalid_input: step {step!r} isn't in the current plan",
                code=ErrorCode.INVALID_INPUT,
            )
        appended = await _append(
            session,
            "status",
            normalize_status("needs_input", text=status_text(questions)),
            idempotency_key=body.idempotency_key,
            step=step,
            user_id=get_user_id(request, auth_provider),
            require_plan_id=plan.id,
        )
        entry = appended.entry
        if not appended.created:
            # Older answer IDs included mutable question options. Check the
            # durable wait before republishing a retried request after restart.
            from omnigent.server.succession_journal import accepted_receipts

            if await asyncio.to_thread(accepted_receipts, conversation_store, session.id, [entry]):
                raise OmnigentError(
                    "This workflow form was already answered.", code=ErrorCode.CONFLICT
                )
        # Re-check before publishing the prompt so a clear landing right after the
        # append never surfaces an orphaned question in the chat or Inbox.
        current = await asyncio.to_thread(_store().current_plan, session.id)
        if current is None or is_cleared_plan(current.content) or current.id != plan.id:
            raise OmnigentError(
                "invalid_entry: the session has no plan; write one first"
                if current is None or is_cleared_plan(current.content)
                else "invalid_entry: the current plan changed before input was requested",
                code=ErrorCode.INVALID_INPUT,
            )
        elicitation_id = workflow_elicitation_id(session.id, body.idempotency_key)
        event = ElicitationRequestEvent(
            type="response.elicitation_request",
            elicitation_id=elicitation_id,
            params=ElicitationRequestParams(
                mode="form",
                message=f"Waiting for you on {task['name']}",
                phase="workflow_request_input",
                ask_user_question=question_form(questions),
                journal_step=step,
                journal_entry_id=entry.id,
            ),
        ).model_dump()
        # Through the session stream, so the pending index puts it in the Inbox.
        session_stream.publish(session.id, event)
        from omnigent.server.routes._sessions.helpers import (
            _publish_elicitation_request_to_ancestors,
        )

        await asyncio.to_thread(
            _publish_elicitation_request_to_ancestors, conversation_store, session.id, event
        )
        return SessionJournalInputRequested(
            entry=entry_to_response(entry), elicitation_id=elicitation_id
        )

    return router
