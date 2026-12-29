"""Resolve MCP policy attribution without changing credential ownership."""

import asyncio
import re
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from fastapi import Request

from omnigent.db.workspace_cache import WorkspaceScopedCache
from omnigent.entities import Conversation
from omnigent.entities.conversation import MessageData
from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER, token_bound_runner_id
from omnigent.server.routes._sessions.common import _TURN_ACTOR_LABEL
from omnigent.server.routes._sessions.helpers import _build_actor
from omnigent.stores import ConversationStore


def runner_authorized(request: Request, conversation: Conversation) -> bool:
    """Whether the caller is the session's own runner, or one the server authorized."""
    token = (request.headers.get(RUNNER_TUNNEL_TOKEN_HEADER) or "").strip()
    allowed = getattr(request.app.state, "runner_tunnel_tokens", None)
    return bool(token) and (
        token_bound_runner_id(token) == conversation.runner_id
        or (allowed is not None and token in allowed)
    )


# A runner callback only belongs to the policy-approved call while the server
# is awaiting that dispatch. Another replica has no such record and refuses it.
_admin_dispatches: WorkspaceScopedCache[
    tuple[str, str, str, str, str], tuple[str, dict[str, Any]]
] = WorkspaceScopedCache()


@contextmanager
def admin_dispatch(
    session_id: str,
    runner_id: str | None,
    operation: str | None,
    opener: str | None,
    actor: str | None,
    name: str,
    args: dict[str, Any],
) -> Iterator[None]:
    """Bind the management callback to the policy decision and runner execution."""
    if not (operation and runner_id and opener and actor):
        yield
        return
    key = (session_id, runner_id, operation, opener, actor)
    entry = (name, args)
    if _admin_dispatches.setdefault(key, entry) is not entry:
        raise RuntimeError("Duplicate MCP management dispatch")
    try:
        yield
    finally:
        _admin_dispatches.pop(key, None)


async def matches_admin_dispatch(request: Request, conv: Conversation, actor: str) -> bool:
    """Never accept an old input id or another tool as authorization for a REST call."""
    entry = _admin_dispatches.get(
        (
            conv.id,
            conv.runner_id or "",
            request.headers.get("X-Omnigent-MCP-Operation", ""),
            request.headers.get("X-Omnigent-MCP-Input", ""),
            actor,
        )
    )
    if entry is None:
        return False
    tool, args = entry
    route = request.scope["route"].name
    if tool == "sys_mcp_service_list":
        return route == "list_admin_services" or (
            route == "list_env_names" and bool(args.get("include_env_names"))
        )
    if tool == "sys_mcp_service_test":
        body = dict(args)
        if "service_id" in body:
            body["id"] = body.pop("service_id")
        return route == "test_draft_service" and await request.json() == body
    if request.path_params.get("service_id") != str(args.get("service_id", "")).strip():
        return False
    if tool == "sys_mcp_service_get":
        return route == "get_admin_service"
    if tool == "sys_mcp_service_delete":
        return route == "delete_admin_service"
    if tool != "sys_mcp_service_upsert":
        return False
    if args.get("takeover_file") is True:
        return route == "takeover_file_service"
    body = {k: v for k, v in args.items() if k not in {"service_id", "takeover_file"}}
    if not {"tools", "tool_mode", "revision"}.intersection(body):
        body.update(tool_mode="automatic", if_absent=True)
    return route == "upsert_admin_service" and await request.json() == body


async def mcp_admin_actor(
    request: Request, conversation: Conversation | None, store: ConversationStore
) -> str | None:
    """Resolve a bound runner's opening user input independently of the queued actor label."""
    binding = request.headers.get(RUNNER_TUNNEL_TOKEN_HEADER, "").strip()
    generation, _, item_id = request.headers.get("X-Omnigent-MCP-Input", "").partition(":")
    if (
        not conversation
        or conversation.archived
        or not binding
        or token_bound_runner_id(binding) != conversation.runner_id
        or generation != str(conversation.cancel_generation)
        or not re.fullmatch(r"[0-9a-f]{32}", item_id)
    ):
        return None
    item = await asyncio.to_thread(store.get_item, conversation.id, item_id)
    if item and isinstance(item.data, MessageData) and item.data.role == "user":
        return item.created_by
    return None


def mcp_policy_actor(
    request: Request, conversation: Conversation, caller: str | None
) -> dict[str, str] | None:
    """Use the recorded turn actor only for a server-authorized runner."""
    if runner_authorized(request, conversation):
        return _build_actor(conversation.labels.get(_TURN_ACTOR_LABEL) or caller)
    return _build_actor(caller)
