"""Session delivery adapter for failed-check handbacks.

The delivery service owns admission and durable delivery receipts; this module
validates task-owned access, checks the live workspace HEAD over the host
read RPC, then creates or reuses the target session and hands off one stable
input. A warm-only runner transport keeps an unconsented cold original cold.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import re
import urllib.parse
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any, Literal

import httpx
from fastapi import HTTPException

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.runner.session_runtime_lifecycle import CHECK_HANDBACK_WARM_SUFFIX
from omnigent.server.auth import LEVEL_OWNER, RESERVED_USER_LOCAL
from omnigent.util.uuid import normalize_uuid

DeliveryStatus = Literal["queued", "delivered", "held", "retry", "unconfirmed"]
DeliverTarget = Literal["original", "new_session", "child"]


@dataclass(frozen=True)
class DeliveryOutcome:
    """What the delivery adapter proved (or could not prove) about one handoff."""

    status: DeliveryStatus
    reason: str | None
    session_id: str | None = None


@dataclass(frozen=True)
class _Prepared:
    app: Any
    state: Any
    owner: str | None
    project_id: str
    original: Any
    host_id: str
    location: str
    delivery_id: str
    target: DeliverTarget
    parent: Any | None
    expected_head: str
    text: str
    allow_cold: bool
    conversation_store: Any
    permission_store: Any
    startup_inputs: Any


@dataclass(frozen=True)
class _Head:
    head_sha: str | None = None
    outcome: DeliveryOutcome | None = None


_WARM_HEADER = {"X-Omnigent-Check-Handback": "1"}
_logger = logging.getLogger(__name__)


def _outcome(
    status: DeliveryStatus, reason: str | None = None, session_id: str | None = None
) -> DeliveryOutcome:
    return DeliveryOutcome(status=status, reason=reason, session_id=session_id)


async def _invoke(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    if inspect.iscoroutinefunction(fn):
        return await fn(*args, **kwargs)
    value = await asyncio.to_thread(fn, *args, **kwargs)
    if inspect.isawaitable(value):
        return await value
    return value


def _normalize(value: Any) -> Any:
    if isinstance(value, str) and value:
        return normalize_uuid(value) or value
    return value


def _response_json(response: Any) -> Mapping[str, Any]:
    try:
        value = response.json()
    except ValueError:
        return {}
    return value if isinstance(value, Mapping) else {}


def _is_delivery_uuid(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = normalize_uuid(value)
    return normalized if normalized and re.fullmatch(r"[0-9a-f]{32}", normalized) else None


async def _project_is_private(state: Any, project: Any) -> bool:
    provider = state.project_access_provider
    grants = await asyncio.to_thread(provider.grants, project, after=None, limit=1)
    return not grants.items


async def _private_session_reason(
    store: Any,
    permission_store: Any,
    original: Any,
    *,
    project_id: str,
    owner: str | None,
) -> str | None:
    """Verify the original session and its root are owner-private and accessible."""
    from omnigent.stores.conversation_store import (
        SIDE_CHAT_LABEL_KEY,
        SIDE_CHAT_SOURCE_LABEL_KEY,
    )
    from omnigent.util.session_lifecycle import is_session_closed

    if getattr(original, "project_id", None) != project_id:
        return "original_unavailable"
    if getattr(original, "archived", False) or is_session_closed(
        getattr(original, "labels", None), getattr(original, "title", None)
    ):
        return "original_unavailable"

    current = original
    root = original
    seen: set[str] = set()
    while True:
        cid = getattr(current, "id", None)
        if not isinstance(cid, str) or cid in seen:
            return "original_unavailable"
        seen.add(cid)
        labels = getattr(current, "labels", None) or {}
        parent_id = getattr(current, "parent_conversation_id", None)
        if parent_id:
            next_conv = await _invoke(store.get_conversation, parent_id)
            if next_conv is None:
                return "original_unavailable"
            current = next_conv
            continue
        if (
            isinstance(labels, Mapping)
            and labels.get(SIDE_CHAT_LABEL_KEY) == "1"
            and labels.get(SIDE_CHAT_SOURCE_LABEL_KEY)
        ):
            source = await _invoke(store.get_conversation, labels[SIDE_CHAT_SOURCE_LABEL_KEY])
            if source is None:
                return "original_unavailable"
            current = source
            continue
        root = current
        break

    if getattr(root, "project_id", None) != project_id:
        return "original_unavailable"
    if getattr(root, "archived", False) or is_session_closed(
        getattr(root, "labels", None), getattr(root, "title", None)
    ):
        return "original_unavailable"
    for visited_id in seen:
        if visited_id == getattr(root, "id", None):
            continue
        visited = await _invoke(store.get_conversation, visited_id)
        if visited is not None and (
            getattr(visited, "archived", False)
            or is_session_closed(getattr(visited, "labels", None), getattr(visited, "title", None))
        ):
            return "original_unavailable"

    if permission_store is None:
        return None
    owner_key = owner if owner is not None else RESERVED_USER_LOCAL
    grants, more = await asyncio.to_thread(
        permission_store.list_direct_for_session, root.id, limit=2
    )
    if more is not None or len(grants or []) != 1:
        return "original_shared"
    grant = grants[0]
    if getattr(grant, "user_id", None) != owner_key:
        return "original_shared"
    if getattr(grant, "level", None) != LEVEL_OWNER:
        return "original_shared"
    return None


async def _session_get(store: Any, session_id: str) -> Any | None:
    return await asyncio.to_thread(store.get_conversation, session_id)


async def _prepare(
    app: Any,
    *,
    owner: str | None,
    project_id: str,
    original_session_id: str,
    target: DeliverTarget,
    parent_session_id: str | None,
    expected_head: str,
    text: str,
    delivery_id: str,
    allow_cold: bool,
) -> tuple[_Prepared | None, DeliveryOutcome | None]:
    state = app.state
    norm_delivery = _is_delivery_uuid(delivery_id)
    if norm_delivery is None:
        return None, _outcome("held", "invalid_delivery_id")
    if target not in {"original", "new_session", "child"}:
        return None, _outcome("held", "invalid_target")
    if not isinstance(text, str) or not text.strip():
        return None, _outcome("held", "invalid_text")
    if not isinstance(project_id, str) or not project_id:
        return None, _outcome("held", "invalid_project")
    if not isinstance(expected_head, str) or not re.fullmatch(
        r"[0-9a-f]{40}|[0-9a-f]{64}", expected_head
    ):
        return None, _outcome("held", "invalid_expected_head")
    if not isinstance(owner, str) and owner is not None:
        return None, _outcome("held", "invalid_owner")
    if target == "child":
        if not isinstance(parent_session_id, str) or not parent_session_id:
            return None, _outcome("held", "invalid_parent")
    elif parent_session_id is not None:
        return None, _outcome("held", "invalid_parent")

    conversation_store = getattr(state, "conversation_store", None)
    project_store = getattr(state, "project_store", None)
    permission_store = getattr(state, "permission_store", None)
    if conversation_store is None or project_store is None:
        return None, _outcome("held", "runtime_unavailable")

    project = await asyncio.to_thread(project_store.get, project_id, user_id=owner)
    if project is None or getattr(project, "archived_at", None) is not None:
        return None, _outcome("held", "project_unavailable")
    if not await _project_is_private(state, project):
        return None, _outcome("held", "project_shared")

    original_id = _normalize(original_session_id)
    original = await _session_get(conversation_store, original_id)
    if original is None:
        return None, _outcome("held", "original_unavailable")
    if getattr(original, "project_id", None) != project_id:
        return None, _outcome("held", "original_unavailable")
    access_reason = await _private_session_reason(
        conversation_store,
        permission_store,
        original,
        project_id=project_id,
        owner=owner,
    )
    if access_reason is not None:
        return None, _outcome("held", access_reason)

    parent: Any | None = None
    if target == "child":
        parent_id = _normalize(parent_session_id)
        parent = await _session_get(conversation_store, parent_id)
        if parent is None or getattr(parent, "project_id", None) != project_id:
            return None, _outcome("held", "parent_unavailable")
        parent_reason = await _private_session_reason(
            conversation_store,
            permission_store,
            parent,
            project_id=project_id,
            owner=owner,
        )
        if parent_reason is not None:
            return None, _outcome("held", "parent_forbidden")
        from omnigent.server.scheduled.lead_session import lead_is_eligible

        eligible = await asyncio.to_thread(
            lead_is_eligible,
            parent,
            permission_store,
            owner=owner or RESERVED_USER_LOCAL,
            project_id=project_id,
        )
        if not eligible:
            return None, _outcome("held", "parent_ineligible")

    host_id, location = await _actual_host_location(conversation_store, original)
    if not host_id or not location:
        return None, _outcome("held", "workspace_unavailable")
    if getattr(original, "agent_id", None) is None:
        return None, _outcome("held", "original_agent_missing")

    head = await _live_head_check(state, owner=owner, host_id=host_id, workspace=location)
    if head.outcome is not None:
        return None, head.outcome
    if head.head_sha is None:
        return None, _outcome("held", "workspace_unavailable")
    if head.head_sha != expected_head.lower():
        return None, _outcome("held", "head_mismatch")

    from omnigent.server.startup_inputs import session_inputs

    startup = session_inputs(app)
    prepared = _Prepared(
        app=app,
        state=state,
        owner=owner,
        project_id=project_id,
        original=original,
        host_id=host_id,
        location=location,
        delivery_id=norm_delivery,
        target=target,
        parent=parent,
        expected_head=expected_head.lower(),
        text=text,
        allow_cold=allow_cold,
        conversation_store=conversation_store,
        permission_store=permission_store,
        startup_inputs=startup,
    )
    return prepared, None


async def _actual_host_location(store: Any, original: Any) -> tuple[str | None, str | None]:
    from omnigent.runner.routing import routing_host_session

    routed = await asyncio.to_thread(routing_host_session, original, store)
    if routed is None or not routed.host_id:
        return None, None
    location = original.worktree or original.workspace or routed.workspace
    if not location or not (
        location.startswith(("/", "\\\\")) or re.match(r"^[A-Za-z]:[\\/]", location)
    ):
        return None, None
    return routed.host_id, location


async def _live_head_check(
    state: Any, *, owner: str | None, host_id: str, workspace: str
) -> _Head:
    from connectrpc.code import Code
    from connectrpc.errors import ConnectError

    from omnigent.api.workspace.v1alpha1 import workspace_pb2
    from omnigent.host.frames import CAP_WORKSPACE_API
    from omnigent.server.workspace_api import HostTarget, HostWorkspaceService

    registry = state.host_registry
    conn = registry.get(host_id)
    if conn is None:
        return _Head(outcome=_outcome("retry", "host_unavailable"))
    if CAP_WORKSPACE_API not in conn.hello.capabilities:
        return _Head(outcome=_outcome("held", "host_rpc_unsupported"))
    host_store = getattr(state, "host_store", None)
    if host_store is not None:
        row = await asyncio.to_thread(host_store.get_host, host_id)
        if row is None or (owner is not None and row.user_id != owner):
            return _Head(outcome=_outcome("held", "host_forbidden"))

    service = HostWorkspaceService(HostTarget(registry, conn, workspace), content_search=False)
    try:
        response = await service.repository_context(
            workspace_pb2.ResolveRepositoryContextRequest()
        )
    except ConnectError as exc:
        if exc.code in {Code.UNIMPLEMENTED, Code.INVALID_ARGUMENT}:
            return _Head(outcome=_outcome("held", "host_rpc_unsupported"))
        if exc.code == Code.PERMISSION_DENIED:
            return _Head(outcome=_outcome("held", "host_forbidden"))
        if exc.code == Code.NOT_FOUND:
            return _Head(outcome=_outcome("held", "workspace_unavailable"))
        return _Head(outcome=_outcome("retry", "head_unavailable"))

    if response.problem:
        problem = response.problem
        if problem == workspace_pb2.REPOSITORY_CONTEXT_PROBLEM_TIMEOUT:
            return _Head(outcome=_outcome("retry", "head_unavailable"))
        if problem in (
            workspace_pb2.REPOSITORY_CONTEXT_PROBLEM_REPOSITORY_CHANGING,
            workspace_pb2.REPOSITORY_CONTEXT_PROBLEM_GIT_FAILED,
        ):
            return _Head(outcome=_outcome("retry", "workspace_changing"))
        return _Head(outcome=_outcome("held", "workspace_unavailable"))
    if not response.head_sha:
        return _Head(outcome=_outcome("held", "workspace_unavailable"))
    return _Head(head_sha=response.head_sha.lower())


async def deliver_check_handback(
    app: Any,
    *,
    owner: str | None,
    project_id: str,
    original_session_id: str,
    target: DeliverTarget,
    parent_session_id: str | None,
    expected_head: str,
    text: str,
    delivery_id: str,
    allow_cold: bool,
    admit: Callable[[], Awaitable[bool]],
) -> DeliveryOutcome:
    """Validate, admit, and deliver one failed-check handback."""
    prepared, refusal = await _prepare(
        app,
        owner=owner,
        project_id=project_id,
        original_session_id=original_session_id,
        target=target,
        parent_session_id=parent_session_id,
        expected_head=expected_head,
        text=text,
        delivery_id=delivery_id,
        allow_cold=allow_cold,
    )
    if refusal is not None:
        return refusal
    assert prepared is not None

    if prepared.target == "original":
        return await _deliver_original(prepared, admit)
    return await _deliver_new_session(prepared, admit)


async def recover_check_handback(
    app: Any, delivery_id: str, original_session_id: str, target: DeliverTarget
) -> DeliveryOutcome:
    """After admission, reconcile the stable input without sending it again."""
    from omnigent.stores.conversation_store import PENDING_INPUT_RESPONSE_ID

    session_id = original_session_id if target == "original" else delivery_id
    item = await _get_item(app.state.conversation_store, session_id, delivery_id)
    if item is None or item.status in ("failed", "incomplete"):
        return _outcome("unconfirmed", "delivery_unconfirmed", session_id if item else None)
    if item.response_id == PENDING_INPUT_RESPONSE_ID:
        return _outcome("queued", None, session_id)
    return _outcome("delivered", None, session_id)


async def _acquire_admission(
    prepared: _Prepared,
    admit: Callable[[], Awaitable[bool]],
) -> DeliveryOutcome | None:
    original = await _session_get(prepared.conversation_store, prepared.original.id)
    if original is None or original.archived:
        return _outcome("held", "original_unavailable")
    if original.runner_id != prepared.original.runner_id or await _actual_host_location(
        prepared.conversation_store, original
    ) != (prepared.host_id, prepared.location):
        return _outcome("retry", "workspace_changing")
    head = await _live_head_check(
        prepared.state, owner=prepared.owner, host_id=prepared.host_id, workspace=prepared.location
    )
    if head.outcome is not None:
        return head.outcome
    if head.head_sha != prepared.expected_head:
        return _outcome("held", "head_mismatch")
    try:
        allowed = await admit()
    except Exception:
        _logger.exception("Unable to check final admission for a project check delivery")
        return _outcome("retry", "admission_unavailable")
    if not allowed:
        return _outcome("held", "admission_denied")
    return None


async def _deliver_original(
    prepared: _Prepared, admit: Callable[[], Awaitable[bool]]
) -> DeliveryOutcome:
    original_id = prepared.original.id
    client = await _no_create_runner_client(prepared.state, prepared.original)
    warm_state = "cold"
    if client is not None:
        probe = await _warm_request(
            client,
            method="GET",
            session_id=original_id,
            delivery_id=prepared.delivery_id,
            text=None,
        )
        warm_state = probe

    if warm_state == "busy":
        return _outcome("retry", "busy")
    if warm_state == "unsupported" and not prepared.allow_cold:
        return _outcome("held", "warm_only_unsupported")
    if warm_state == "cold" and not prepared.allow_cold:
        return _outcome("held", "cold_original")
    if warm_state == "ready":
        denied = await _acquire_admission(prepared, admit)
        if denied is not None:
            return denied
        assert client is not None
        result = await _warm_request(
            client,
            method="POST",
            session_id=original_id,
            delivery_id=prepared.delivery_id,
            text=prepared.text,
        )
        if result == "accepted":
            return _outcome("delivered", None, original_id)
        if result == "busy":
            return _outcome("retry", "busy")
        if result == "unsupported":
            if not prepared.allow_cold:
                return _outcome("held", "warm_only_unsupported")
            return await _deliver_original_cold(prepared)
        if result == "cold":
            if not prepared.allow_cold:
                return _outcome("held", "cold_original")
            return await _deliver_original_cold(prepared)
        if result == "retry":
            return _outcome("retry", "runner_unavailable")
        if result == "unconfirmed":
            return _outcome("unconfirmed", "delivery_unconfirmed", original_id)
        return _outcome("held", "warm_route_refused")

    # Cold fallback requires consent and admission on this attempt.
    denied = await _acquire_admission(prepared, admit)
    if denied is not None:
        return denied
    return await _deliver_original_cold(prepared)


async def _no_create_runner_client(state: Any, original: Any) -> Any | None:
    seam = getattr(state, "check_handback_runner_client", None)
    if callable(seam):
        return await _invoke(seam, original.id, original)

    from omnigent.server.routes._sessions.helpers import _get_runner_client

    return await _get_runner_client(
        original.id, getattr(state, "runner_router", None), conversation=original
    )


def _warm_url(session_id: str) -> str:
    quoted = urllib.parse.quote(session_id, safe="")
    return f"/v1/sessions/{quoted}{CHECK_HANDBACK_WARM_SUFFIX}"


async def _warm_request(
    client: Any,
    *,
    method: str,
    session_id: str,
    delivery_id: str,
    text: str | None,
) -> str:
    url = _warm_url(session_id)
    try:
        if method == "GET":
            response = await client.get(url, headers=_WARM_HEADER, timeout=5.0)
        else:
            response = await client.post(
                url,
                headers=_WARM_HEADER,
                json={
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": text or ""}],
                    "stable_id": delivery_id,
                    "input_id": delivery_id,
                    "turn_id": f"turn_{delivery_id}",
                },
                timeout=15.0,
            )
    except (httpx.HTTPError, OSError) as exc:
        if method == "GET":
            return "cold"
        return _classify_warm_exception(exc)

    status_code = int(getattr(response, "status_code", 0) or 0)
    payload = _response_json(response)
    error = payload.get("error") if isinstance(payload, Mapping) else None
    if method == "GET":
        if status_code == 200:
            if payload.get("status") == "ready":
                return "ready"
            if payload.get("status") == "busy" or payload.get("reason") == "busy":
                return "busy"
            return "cold"
        if status_code == 409:
            if error == "busy" or payload.get("reason") == "busy":
                return "busy"
            return "cold"
        if status_code in {404, 405, 501}:
            return "unsupported"
        return "cold"

    if 200 <= status_code < 300:
        return "accepted" if payload.get("delivery_outcome") == "started" else "unconfirmed"
    if status_code == 409:
        if error == "busy":
            return "busy"
        if error == "cold":
            return "cold"
        return "retry"
    if status_code in {404, 405, 501}:
        return "unsupported"
    if status_code == 429:
        return "retry"
    if 400 <= status_code < 500:
        return "refused"
    return "unconfirmed"


def _classify_warm_exception(exc: httpx.HTTPError | OSError) -> str:
    if isinstance(
        exc,
        (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout, httpx.UnsupportedProtocol),
    ):
        return "retry"
    return "unconfirmed"


async def _deliver_original_cold(prepared: _Prepared) -> DeliveryOutcome:
    session_id = prepared.original.id
    startup = prepared.startup_inputs
    saved, state = await _saved_input(prepared, session_id=session_id, first=False)
    if state == "unconfirmed":
        return _outcome("unconfirmed", "input_unconfirmed", session_id)
    if state == "refused":
        return _outcome("held", "input_refused", session_id)
    if state == "failed" and saved is not None:
        await _reset_failed_input(prepared.conversation_store, session_id, saved.id)
        return _outcome("retry", "not_dispatched", session_id)
    if state != "ready" or saved is None or startup is None:
        return _outcome("retry", "input_queue_unavailable", session_id)

    result = await startup.deliver_saved(prepared.app, session_id, saved)
    if result == "submitted":
        return _outcome("delivered", None, session_id)
    if result == "unconfirmed":
        return _outcome("unconfirmed", "delivery_unconfirmed", session_id)
    await _reset_failed_input(prepared.conversation_store, session_id, saved.id)
    return _outcome("retry", "not_dispatched", session_id)


async def _get_item(store: Any, session_id: str, item_id: str) -> Any | None:
    return await asyncio.to_thread(store.get_item, session_id, item_id)


async def _reset_failed_input(store: Any, session_id: str, item_id: str) -> None:
    await asyncio.to_thread(
        store.transition_pending_input,
        session_id,
        item_id,
        expected="failed",
        status="in_progress",
    )


async def _saved_input(
    prepared: _Prepared, *, session_id: str, first: bool
) -> tuple[Any | None, str]:
    """Find or persist the one stable input for *session_id*."""
    from starlette.datastructures import Headers

    from omnigent.server.schemas import SessionEventInput
    from omnigent.stores.conversation_store import PENDING_INPUT_RESPONSE_ID

    store = prepared.conversation_store
    delivery_id = prepared.delivery_id
    existing = await _get_item(store, session_id, delivery_id)
    if existing is not None:
        status = getattr(existing, "status", None)
        response_id = getattr(existing, "response_id", None)
        if status == "failed":
            if response_id == PENDING_INPUT_RESPONSE_ID:
                await _reset_failed_input(store, session_id, delivery_id)
                refreshed = await _get_item(store, session_id, delivery_id)
                if refreshed is not None and getattr(refreshed, "status", None) == "in_progress":
                    return refreshed, "ready"
                return refreshed, "failed"
            return existing, "unconfirmed"
        if status == "incomplete" or response_id != PENDING_INPUT_RESPONSE_ID:
            return existing, "unconfirmed"
        return existing, "ready"

    startup = prepared.startup_inputs
    if startup is None:
        return None, "unavailable"
    event = SessionEventInput(
        type="message",
        data={
            "role": "user",
            "stable_id": delivery_id,
            "content": [{"type": "input_text", "text": prepared.text}],
        },
    )
    try:
        saved = await _invoke(
            startup.enqueue,
            session_id,
            event,
            user_id=prepared.owner,
            headers=Headers(),
            first=first,
            stable_id=delivery_id,
        )
    except OmnigentError as exc:
        if exc.code == ErrorCode.CONFLICT:
            saved = await _get_item(store, session_id, delivery_id)
            if saved is not None:
                status = getattr(saved, "status", None)
                if (
                    status == "incomplete"
                    or getattr(saved, "response_id", None) != PENDING_INPUT_RESPONSE_ID
                ):
                    return saved, "unconfirmed"
                if status == "failed":
                    return saved, "failed"
                return saved, "ready"
        elif exc.code in {ErrorCode.INVALID_INPUT, ErrorCode.FORBIDDEN, ErrorCode.NOT_FOUND}:
            return None, "refused"
        return None, "retry"
    if saved is None:
        return None, "retry"
    status = getattr(saved, "status", None)
    response_id = getattr(saved, "response_id", None)
    if status == "failed":
        return saved, "failed"
    if status == "incomplete" or response_id != PENDING_INPUT_RESPONSE_ID:
        return saved, "unconfirmed"
    return saved, "ready"


async def _deliver_new_session(
    prepared: _Prepared, admit: Callable[[], Awaitable[bool]]
) -> DeliveryOutcome:
    existing = await _session_get(prepared.conversation_store, prepared.delivery_id)
    if existing is not None:
        binding_error = _binding_error(prepared, existing)
        if binding_error is not None:
            return _outcome("held", binding_error)
        denied = await _acquire_admission(prepared, admit)
        if denied is not None:
            return denied
        return await _persist_new_delivery(prepared, existing.id)

    # Admission is the last step before the irreversible create.
    denied = await _acquire_admission(prepared, admit)
    if denied is not None:
        return denied
    return await _create_and_persist(prepared)


def _binding_error(prepared: _Prepared, existing: Any) -> str | None:
    if getattr(existing, "project_id", None) != prepared.project_id:
        return "session_binding_mismatch"
    if getattr(existing, "archived", False):
        return "session_binding_mismatch"
    if getattr(existing, "agent_id", None) != getattr(prepared.original, "agent_id", None):
        return "session_binding_mismatch"
    if getattr(existing, "host_id", None) != prepared.host_id:
        return "session_binding_mismatch"
    stored_location = getattr(existing, "worktree", None) or getattr(existing, "workspace", None)
    if not isinstance(stored_location, str) or not _same_location(
        stored_location, prepared.location
    ):
        return "session_binding_mismatch"
    if prepared.target == "child":
        parent = prepared.parent
        if parent is None or getattr(existing, "parent_conversation_id", None) != parent.id:
            return "session_binding_mismatch"
        root_id = getattr(existing, "root_conversation_id", None)
        if root_id is not None and root_id != parent.id:
            return "session_binding_mismatch"
        kind = getattr(existing, "kind", None)
        if kind is not None and kind != "sub_agent":
            return "session_binding_mismatch"
    else:
        if getattr(existing, "parent_conversation_id", None) is not None:
            return "session_binding_mismatch"
        if getattr(existing, "kind", None) not in (None, "default"):
            return "session_binding_mismatch"
    from omnigent.stores.conversation_store import CREATED_BY_SESSION_LABEL_KEY

    labels = getattr(existing, "labels", None) or {}
    if labels.get(CREATED_BY_SESSION_LABEL_KEY) != prepared.original.id:
        return "session_binding_mismatch"
    return None


def _same_location(first: str, second: str) -> bool:
    if first == second:
        return True
    from omnigent.server.project_placement import same_canonical_path

    return same_canonical_path(first, second)


def _extract_session_id(response: Any) -> str | None:
    if isinstance(response, Mapping):
        value = response.get("id")
        return value if isinstance(value, str) else None
    value = getattr(response, "id", None)
    return value if isinstance(value, str) else None


def _build_create_request(app: Any) -> Any:
    from starlette.requests import Request

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/v1/sessions",
        "raw_path": b"/v1/sessions",
        "root_path": "",
        "query_string": b"",
        "headers": [],
        "client": ("127.0.0.1", 0),
        "server": ("127.0.0.1", 80),
        "app": app,
    }
    return Request(scope)


def _build_create_body(prepared: _Prepared) -> Any:
    from omnigent.server.schemas import ProjectSessionCreateRequest

    parent_id = (
        prepared.parent.id if prepared.target == "child" and prepared.parent is not None else None
    )
    return ProjectSessionCreateRequest(
        agent_id=prepared.original.agent_id,
        project_id=prepared.project_id,
        host_id=prepared.host_id,
        host_type="external",
        workspace=prepared.location,
        parent_session_id=parent_id,
    )


async def _create_and_persist(prepared: _Prepared) -> DeliveryOutcome:
    state = prepared.state
    creator = getattr(state, "check_handback_create_session", None) or getattr(
        state, "session_create", None
    )
    if not callable(creator):
        return _outcome("held", "session_create_unavailable")
    request = _build_create_request(prepared.app)
    body = _build_create_body(prepared)
    try:
        response = await _invoke(
            creator,
            request,
            prepared.owner,
            body,
            conversation_id=prepared.delivery_id,
            created_by_session_id=prepared.original.id,
            created_by_project_id=prepared.project_id,
            suppress_default_public=True,
        )
        created_id = _extract_session_id(response) or prepared.delivery_id
    except OmnigentError as exc:
        created = await _session_get(prepared.conversation_store, prepared.delivery_id)
        if created is not None:
            binding_error = _binding_error(prepared, created)
            if binding_error is not None:
                return _outcome("held", binding_error)
            created_id = created.id
        else:
            if exc.code in {ErrorCode.FORBIDDEN, ErrorCode.NOT_FOUND, ErrorCode.INVALID_INPUT}:
                return _outcome("held", "session_create_refused")
            return _outcome("retry", "session_create_failed")
    except HTTPException as exc:
        status_code = exc.status_code
        detail = exc.detail
        code = detail.get("code") if isinstance(detail, Mapping) else None
        if status_code == 409 and code == "child_cap":
            return _outcome("held", "child_cap")
        created = await _session_get(prepared.conversation_store, prepared.delivery_id)
        if created is not None:
            binding_error = _binding_error(prepared, created)
            if binding_error is not None:
                return _outcome("held", binding_error)
            created_id = created.id
        elif status_code in {400, 401, 403, 404, 422}:
            return _outcome("held", "session_create_refused")
        elif status_code == 409:
            return _outcome("retry", "session_create_conflict")
        elif status_code == 429:
            return _outcome("retry", "session_create_rate_limited")
        else:
            return _outcome("retry", "session_create_failed")

    if created_id != prepared.delivery_id:
        return _outcome("held", "session_binding_mismatch")
    return await _persist_new_delivery(prepared, created_id)


async def _persist_new_delivery(prepared: _Prepared, session_id: str) -> DeliveryOutcome:
    session = await _session_get(prepared.conversation_store, session_id)
    if session is None:
        return _outcome("retry", "session_unavailable")
    if binding_error := _binding_error(prepared, session):
        return _outcome("held", binding_error)
    if access_reason := await _private_session_reason(
        prepared.conversation_store,
        prepared.permission_store,
        session,
        project_id=prepared.project_id,
        owner=prepared.owner,
    ):
        return _outcome("held", access_reason)
    startup = prepared.startup_inputs
    saved, state = await _saved_input(prepared, session_id=session_id, first=True)
    if state == "refused":
        return _outcome("held", "input_refused", session_id)
    if state == "failed":
        return _outcome("retry", "not_dispatched", session_id)
    if state == "unconfirmed":
        return _outcome("unconfirmed", "input_unconfirmed", session_id)
    if state != "ready" or saved is None:
        return _outcome("retry", "input_queue_unavailable", session_id)
    if startup is not None:
        try:
            await startup.deliver_pending(prepared.app, session_id)
        except Exception:
            _logger.exception("Unable to wake the input queue for a check handback")
    return _outcome("queued", None, session_id)
