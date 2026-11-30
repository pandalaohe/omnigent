"""Subtree cancel HTTP route: ``POST /v1/sessions/{session_id}/subtree-cancel``."""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER
from omnigent.server.auth import AuthProvider
from omnigent.server.permissions import LEVEL_OWNER
from omnigent.server.routes._auth_helpers import (
    get_user_id as _get_user_id,
)
from omnigent.server.routes._auth_helpers import (
    require_access as _require_access,
)
from omnigent.server.routes.sessions.routes_peer import _runner_authorized_for_sender
from omnigent.server.session_collab import AGENT_SESSION_HEADER
from omnigent.server.subtree_cancel import SubtreeCancelCoordinator
from omnigent.stores import ConversationStore, PermissionStore


def _is_strict_ancestor(
    conversation_store: ConversationStore,
    *,
    ancestor_id: str,
    target_id: str,
) -> bool:
    """Return whether *ancestor_id* is a strict ancestor of *target_id*."""
    if ancestor_id == target_id:
        return False
    seen: set[str] = {target_id}
    current = conversation_store.get_conversation(target_id)
    if current is None:
        return False
    parent_id = current.parent_conversation_id
    while parent_id is not None and len(seen) < 256:
        if parent_id == ancestor_id:
            return True
        if parent_id in seen:
            return False
        seen.add(parent_id)
        parent = conversation_store.get_conversation(parent_id)
        if parent is None:
            return False
        parent_id = parent.parent_conversation_id
    return False


def register_subtree_cancel_routes(
    router: APIRouter,
    *,
    conversation_store: ConversationStore,
    runner_router: Any,
    auth_provider: AuthProvider | None,
    permission_store: PermissionStore | None,
    runner_tunnel_tokens: frozenset[str] | None = None,
) -> None:
    """Mount ``POST /sessions/{session_id}/subtree-cancel`` on the sessions router."""

    @router.post(
        "/sessions/{session_id}/subtree-cancel",
        include_in_schema=False,
        response_model=None,
    )
    async def post_subtree_cancel(
        request: Request,
        session_id: str,
    ) -> JSONResponse:
        user_id = _get_user_id(request, auth_provider)
        await _require_access(
            user_id,
            session_id,
            LEVEL_OWNER,
            permission_store,
            conversation_store,
        )
        if (
            RUNNER_TUNNEL_TOKEN_HEADER in request.headers
            or AGENT_SESSION_HEADER in request.headers
        ):
            caller_id = request.headers.get(AGENT_SESSION_HEADER)
            if not caller_id:
                raise OmnigentError(
                    "Subtree cancel from a runner requires the calling session identity",
                    code=ErrorCode.INVALID_INPUT,
                )
            caller = await asyncio.to_thread(conversation_store.get_conversation, caller_id)
            if caller is None:
                raise OmnigentError("Session not found", code=ErrorCode.NOT_FOUND)
            if not _runner_authorized_for_sender(request, caller, runner_tunnel_tokens):
                raise OmnigentError(
                    "Runner tunnel token is not bound to the calling session's runner",
                    code=ErrorCode.FORBIDDEN,
                )
            is_ancestor = await asyncio.to_thread(
                _is_strict_ancestor,
                conversation_store,
                ancestor_id=caller_id,
                target_id=session_id,
            )
            if not is_ancestor:
                raise OmnigentError(
                    "Only an ancestor session may cancel a descendant subtree",
                    code=ErrorCode.FORBIDDEN,
                )

        coordinator: SubtreeCancelCoordinator | None = getattr(
            request.app.state, "subtree_cancel_coordinator", None
        )
        if coordinator is None:
            coordinator = SubtreeCancelCoordinator(
                conversation_store=conversation_store,
                runner_router=runner_router,
                host_registry=getattr(request.app.state, "host_registry", None),
                peer_message_store=getattr(request.app.state, "peer_message_store", None),
                scheduled_task_store=getattr(request.app.state, "scheduled_task_store", None),
                subagent_retry_admission=getattr(
                    request.app.state, "subagent_retry_admission", None
                ),
                startup_inputs=getattr(request.app.state, "startup_inputs", None),
                host_load_inputs=getattr(request.app.state, "host_load_inputs", None),
                host_session_recoverer=getattr(request.app.state, "host_session_recoverer", None),
                tunnel_registry=getattr(request.app.state, "tunnel_registry", None),
            )
            request.app.state.subtree_cancel_coordinator = coordinator

        result = await coordinator.request_cancel(session_id, requested_by=user_id)
        status_code = 202 if result.get("state") == "active" else 200
        return JSONResponse(status_code=status_code, content=result)
