"""Resolve the instruction route once for session initialization and preview."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass

from sqlalchemy.exc import StatementError

from omnigent.entities import Conversation
from omnigent.errors import OmnigentError
from omnigent.harness_aliases import canonicalize_harness
from omnigent.runtime import get_agent_cache, get_agent_store, get_global_instructions_store
from omnigent.runtime.instruction_layers import (
    agent_key_for_harness,
    compose_role,
    compose_route,
    compose_session_text,
    select_role_layers,
)
from omnigent.spec import AgentSpec
from omnigent.stores.global_instructions_store import GlobalInstructionsStore


@dataclass(frozen=True)
class InstructionRoute:
    """A session's own host, coding-agent product and resolved capabilities."""

    host_id: str | None
    agent_key: str | None
    harness: str | None
    spec: AgentSpec | None

    @property
    def spawn(self) -> bool:
        return bool(self.spec is not None and self.spec.spawn)

    def may_create_children(self, has_parent: bool) -> bool:
        """Match create-tool advertisement and the server's child-create refusal."""
        return self.spawn and not has_parent


def _session_spec(conversation: Conversation) -> AgentSpec | None:
    if conversation.agent_id is None:
        return None
    try:
        agent = get_agent_store().get(conversation.agent_id)
        if agent is None:
            return None
        spec = (
            get_agent_cache()
            .load(agent.id, agent.bundle_location, expand_env=agent.operator_authored)
            .spec
        )
        if conversation.sub_agent_name:
            from omnigent.runtime.workflow import _find_spec_by_name

            return _find_spec_by_name(spec, conversation.sub_agent_name) or spec
        return spec
    except (
        KeyError,
        AttributeError,
        ValueError,
        ImportError,
        OSError,
        RuntimeError,
        StatementError,
        OmnigentError,
    ):
        return None


async def resolve_instruction_route(conversation: Conversation) -> InstructionRoute:
    """Honor the session override and existing bundle/sub-agent harness resolver."""
    from omnigent.server.routes._sessions.helpers import _resolve_harness_async

    harness = (
        conversation.harness_override
        if conversation.harness_override and conversation.harness_override.startswith("acp:")
        else canonicalize_harness(conversation.harness_override)
        if conversation.harness_override
        else await _resolve_harness_async(conversation)
    )
    spec = await asyncio.to_thread(_session_spec, conversation)
    if harness == "acp" and not conversation.harness_override and spec is not None:
        declared = spec.executor.config.get("harness")
        if isinstance(declared, str) and declared.startswith("acp:"):
            harness = declared
    return InstructionRoute(conversation.host_id, agent_key_for_harness(harness), harness, spec)


def route_session_text(
    store: GlobalInstructionsStore,
    route: InstructionRoute,
    *,
    has_parent: bool,
    quota_line: str = "",
    quota_resolver: Callable[[], str] | None = None,
    choice_line: str = "",
) -> str | None:
    """Compose user layers and the exclusive role without changing the runner envelope."""
    role = "child" if has_parent else "parent" if route.spawn else None
    if not route.may_create_children(has_parent):
        choice_line = ""
    layers = store.latest_layers(route.host_id, route.agent_key, role=role)
    text = compose_route(layers).text
    role_text = (
        compose_role(select_role_layers(layers, role, route.host_id, route.agent_key))
        if role
        else ""
    )
    if choice_line:
        quota_line = ""
    elif role == "parent" and role_text.strip() and quota_resolver is not None:
        quota_line = quota_resolver()
    result = compose_session_text(
        text,
        has_parent=has_parent,
        spawn=route.spawn,
        parent_text=role_text if role == "parent" else "",
        child_text=role_text if role == "child" else "",
        quota_line=quota_line,
    )
    return "\n\n".join(part for part in (result, choice_line) if part) or None


async def session_instructions_text(
    conversation: Conversation,
    *,
    quota_resolver: Callable[[Conversation], str] | None = None,
    standing_approval_resolver: Callable[[Conversation], str] | None = None,
    session_choice_resolver: Callable[[Conversation], str] | None = None,
) -> str | None:
    """Return the newly initialized session's route text, or no injection if disabled."""
    store = get_global_instructions_store()
    text = None
    route = (
        await resolve_instruction_route(conversation)
        if store is not None or session_choice_resolver
        else None
    )
    choice_line = (
        await asyncio.to_thread(session_choice_resolver, conversation)
        if route
        and route.may_create_children(conversation.parent_conversation_id is not None)
        and session_choice_resolver
        else ""
    )
    if store is not None:
        assert route is not None
        text = await asyncio.to_thread(
            route_session_text,
            store,
            route,
            has_parent=conversation.parent_conversation_id is not None,
            quota_resolver=(lambda: quota_resolver(conversation)) if quota_resolver else None,
            choice_line=choice_line,
        )
    elif choice_line:
        text = choice_line
    pass_line = (
        await asyncio.to_thread(standing_approval_resolver, conversation)
        if standing_approval_resolver is not None
        else ""
    )
    return (
        compose_session_text(
            "\n\n".join(part for part in (text, pass_line) if part),
            has_parent=False,
            spawn=False,
            session_text=conversation.session_prompt or "",
        )
        or None
    )
