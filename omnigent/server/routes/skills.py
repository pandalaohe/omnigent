"""Skill discovery for new-session and existing-session composers."""

from __future__ import annotations

import asyncio
import logging
import secrets
from typing import TYPE_CHECKING, Any

import httpx
from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field, SerializerFunctionWrapHandler, model_serializer

from omnigent.acp_cli_harnesses import is_acp_harness
from omnigent.harness_aliases import canonicalize_harness
from omnigent.host.frames import (
    CAP_MEMORY_IMPORT_SKILL,
    CAP_WORKFLOWS,
    HostSkillsFrame,
    HostSkillsResultFrame,
    encode_host_frame,
)
from omnigent.memory_availability import without_memory_tools
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.auth import LEVEL_EDIT, AuthProvider
from omnigent.server.feature_flags import Feature, FeatureFlags
from omnigent.server.host_registry import HostConnection, HostRegistry
from omnigent.server.routes._auth_helpers import require_access_and_level, require_user
from omnigent.server.routes._host_launch import host_absent_error, resolve_host_owner
from omnigent.server.routes._session_create_validation import validate_session_agent
from omnigent.server.schemas import AgentCommandSummary, SkillSummary
from omnigent.spec.skill_sources import framework_skills
from omnigent.spec.types import AgentSpec
from omnigent.stores import AgentStore, ConversationStore
from omnigent.stores.host_store import HostStore
from omnigent.stores.permission_store import PermissionStore

if TYPE_CHECKING:
    from omnigent.runner.routing import RunnerRouter

_logger = logging.getLogger(__name__)
_SKILLS_TIMEOUT_S = 15.0
_AGENT_COMMANDS_TIMEOUT_S = 3.0


class SkillsResponse(BaseModel):
    """User-invocable skill metadata discovered on a host."""

    skills: list[SkillSummary]
    # Sources the host could not read; non-empty means ``skills`` is incomplete.
    warnings: list[str] = Field(default_factory=list)
    # Live slash commands advertised dynamically by the session's running agent (ACP).
    agent_commands: list[AgentCommandSummary] | None = None

    @model_serializer(mode="wrap")
    def _serialize(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        data = handler(self)
        if self.agent_commands is None:
            data.pop("agent_commands", None)
        return data


def create_skills_router(
    host_registry: HostRegistry,
    host_store: HostStore,
    conversation_store: ConversationStore,
    *,
    agent_store: AgentStore | None = None,
    agent_cache: AgentCache | None = None,
    auth_provider: AuthProvider | None = None,
    permission_store: PermissionStore | None = None,
    runner_router: RunnerRouter | None = None,
) -> APIRouter:
    """Build the discovery route, mounted under ``/v1``."""
    router = APIRouter()

    @router.get("/skills")
    async def get_skills(
        request: Request,
        session_id: str | None = Query(None, min_length=1),
        host_id: str | None = Query(None, min_length=1),
        harness: str | None = Query(None, min_length=1),
        path: str | None = Query(None, min_length=1),
        agent_id: str | None = Query(None, min_length=1),
        allow_pending: bool = Query(False),
    ) -> SkillsResponse:
        """Discover skills using a session or an explicit host, harness, and directory.

        ``session_id`` requires session edit access and uses the saved host,
        workspace, and agent bundle, including its filters and sub-agent scope.
        Otherwise, supply ``host_id``, ``harness``, and ``path``; host ownership
        is required. Optional ``agent_id`` applies the selected agent's filter
        and bundled skills, with the same access check as session creation.
        The two forms cannot be combined.
        ``allow_pending`` opts into a short host wait and retryable pending errors.
        ``warnings`` names sources the host
        could not read, so an incomplete catalog is distinguishable from an
        empty one.
        """
        user_id = require_user(request, auth_provider)
        agent_version = sub_agent_name = None
        spec: AgentSpec | None = None
        host = None
        conv = None
        if session_id is not None:
            if any(value is not None for value in (host_id, harness, path, agent_id)):
                raise HTTPException(
                    status_code=422,
                    detail="Provide session_id alone, or host_id, harness, and path",
                )
            access = await require_access_and_level(
                user_id, session_id, LEVEL_EDIT, permission_store, conversation_store
            )
            conv = access.conversation
            if conv is None:
                conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
            if conv is None:
                raise HTTPException(status_code=404, detail="session not found")
            if conv.host_id is None or not conv.workspace:
                raise HTTPException(status_code=409, detail="session host is not ready")
            host_id, path, harness = conv.host_id, conv.workspace, "session"
            agent = (
                await asyncio.to_thread(agent_store.get, conv.agent_id)
                if agent_store is not None and conv.agent_id is not None
                else None
            )
            if agent is None:
                raise HTTPException(status_code=404, detail="session agent not found")
            agent_id, agent_version, sub_agent_name = (
                agent.id,
                str(agent.version),
                conv.sub_agent_name,
            )
        else:
            if host_id is None or harness is None or path is None:
                raise HTTPException(
                    status_code=422, detail="Provide session_id or host_id, harness, and path"
                )
            host = await asyncio.to_thread(
                resolve_host_owner, user_id=user_id, host_id=host_id, host_store=host_store
            )
            harness = canonicalize_harness(harness) or harness
            if agent_id is not None:
                if agent_store is None or agent_cache is None:
                    raise HTTPException(
                        status_code=503, detail="agent discovery is not configured"
                    )
                agent = await validate_session_agent(
                    user_id=user_id,
                    agent_id=agent_id,
                    agent_store=agent_store,
                    permission_store=permission_store,
                    conversation_store=conversation_store,
                )
                loaded = await asyncio.to_thread(
                    agent_cache.load,
                    agent.id,
                    agent.bundle_location,
                    expand_env=agent.operator_authored,
                )
                spec, agent_version = loaded.spec, str(agent.version)

        conn = host_registry.get(host_id)
        if conn is None:
            if host is None:
                host = await asyncio.to_thread(host_store.get_host, host_id)
            if host is not None:
                raise host_absent_error(host)
            raise HTTPException(status_code=503, detail="session host is offline")
        workflows_enabled = CAP_WORKFLOWS in conn.hello.capabilities and getattr(
            request.app.state, "feature_flags", FeatureFlags()
        ).enabled(Feature.WORKFLOWS)
        result = await request_host_skills(
            host_registry=host_registry,
            host_conn=conn,
            harness=harness,
            path=path,
            session_id=session_id,
            agent_id=agent_id,
            agent_version=agent_version,
            sub_agent_name=sub_agent_name,
            skills_filter=spec.skills_filter if spec is not None else "all",
            allow_pending=allow_pending,
            workflows_enabled=workflows_enabled,
        )
        if result.status != "ok":
            raise HTTPException(
                status_code={"invalid_path": 400, "not_directory": 404}.get(
                    result.error_code or "", 502
                ),
                detail=result.error or "host skill discovery failed",
            )
        if session_id is not None and result.session_id != session_id:
            raise HTTPException(
                status_code=502, detail="update the host to discover session skills"
            )
        if spec is not None and result.agent_id != agent_id:
            raise HTTPException(status_code=502, detail="update the host to discover agent skills")
        skills = [SkillSummary.model_validate(skill) for skill in result.skills]
        if spec is not None:
            # Hidden bundled skills also reserve their names against host collisions.
            reserved = {skill.name for skill in spec.skills}
            skills = [
                SkillSummary(
                    name=skill.name, description=skill.description, display_name=skill.display_name
                )
                for skill in spec.skills
                if skill.user_invocable
            ] + [skill for skill in skills if skill.name not in reserved]
            # The stored spec doesn't know whether this server has memory; the runner's
            # copy turns the memory group off the same way. An older host's runner
            # has no memory skill to load, so it is listed only for hosts that ship it.
            memory_available = getattr(request.app.state, "memory_available", None)
            framework_spec = (
                spec
                if memory_available is not None
                and memory_available()
                and CAP_MEMORY_IMPORT_SKILL in conn.hello.capabilities
                else without_memory_tools(spec)
            )
            # Framework skills come last, as in resolve_session_skills.
            listed = reserved | {skill.name for skill in skills}
            skills += [
                SkillSummary(name=skill.name, description=skill.description)
                for skill in framework_skills(framework_spec, workflows_enabled=workflows_enabled)
                if skill.name not in listed
            ]
        agent_commands: list[AgentCommandSummary] = []
        if session_id is not None and conv is not None and runner_router is not None:
            agent_commands = await _fetch_acp_agent_commands(
                session_id=session_id,
                conv=conv,
                runner_router=runner_router,
                agent_store=agent_store,
                agent_cache=agent_cache,
            )
        return SkillsResponse(
            skills=skills,
            warnings=result.warnings,
            agent_commands=agent_commands or None,
        )

    return router


async def _fetch_acp_agent_commands(
    *,
    session_id: str,
    conv: object,
    runner_router: RunnerRouter,
    agent_store: AgentStore | None,
    agent_cache: AgentCache | None,
) -> list[AgentCommandSummary]:
    """Fetch live ACP ``available_commands_update`` entries from the bound runner."""
    from omnigent.server.routes._sessions.helpers import _get_runner_client, _resolve_harness

    session_harness = canonicalize_harness(
        await asyncio.to_thread(
            _resolve_harness,
            conv,  # type: ignore[arg-type]
            agent_store=agent_store,
            agent_cache=agent_cache,
        )
    )
    if not is_acp_harness(session_harness):
        return []
    try:
        client = await _get_runner_client(
            session_id,
            runner_router,
            conversation=conv,  # type: ignore[arg-type]
        )
        if client is None:
            return []
        response = await client.get(
            f"/v1/sessions/{session_id}/available-commands",
            timeout=_AGENT_COMMANDS_TIMEOUT_S,
        )
        if response.status_code != 200:
            return []
        raw_commands = response.json().get("commands", [])
        if not isinstance(raw_commands, list):
            return []
        out: list[AgentCommandSummary] = []
        for entry in raw_commands:
            if not isinstance(entry, dict):
                continue
            name = entry.get("name")
            if not isinstance(name, str) or not name.strip():
                continue
            description = entry.get("description")
            input_hint = entry.get("input_hint")
            out.append(
                AgentCommandSummary(
                    name=name.strip(),
                    description=description if isinstance(description, str) else "",
                    input_hint=(
                        input_hint if isinstance(input_hint, str) and input_hint.strip() else None
                    ),
                )
            )
        return out
    except (httpx.HTTPError, ValueError, RuntimeError):
        _logger.debug(
            "ACP available-commands lookup skipped for session=%s",
            session_id,
            exc_info=True,
        )
        return []


async def request_host_skills(
    *,
    host_registry: HostRegistry,
    host_conn: HostConnection,
    harness: str,
    path: str,
    session_id: str | None = None,
    agent_id: str | None = None,
    agent_version: str | None = None,
    sub_agent_name: str | None = None,
    skills_filter: str | list[str] = "all",
    allow_pending: bool = False,
    workflows_enabled: bool = False,
) -> HostSkillsResultFrame:
    """Request skill metadata over the host tunnel, with bounded waiting and cleanup."""
    request_id = secrets.token_hex(8)
    future: asyncio.Future[HostSkillsResultFrame] = asyncio.get_running_loop().create_future()
    host_conn.pending_skills[request_id] = future
    try:
        host_registry.send_text(
            host_conn,
            encode_host_frame(
                HostSkillsFrame(
                    request_id=request_id,
                    harness=harness,
                    path=path,
                    session_id=session_id,
                    agent_id=agent_id,
                    agent_version=agent_version,
                    sub_agent_name=sub_agent_name,
                    skills_filter=skills_filter,
                    allow_pending=allow_pending,
                    workflows_enabled=workflows_enabled,
                )
            ),
        )
        return await asyncio.wait_for(future, timeout=_SKILLS_TIMEOUT_S)
    except ConnectionError as exc:
        raise HTTPException(
            status_code=502,
            detail=f"host '{host_conn.host_id}' connection lost",
        ) from exc
    except TimeoutError as exc:
        raise HTTPException(
            status_code=504,
            detail=(
                f"host '{host_conn.host_id}' did not discover skills "
                f"within {_SKILLS_TIMEOUT_S:.0f}s"
            ),
        ) from exc
    finally:
        host_conn.pending_skills.pop(request_id, None)
