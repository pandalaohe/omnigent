"""Skill discovery for new-session and existing-session composers."""

from __future__ import annotations

import asyncio
import logging
import secrets
from typing import TYPE_CHECKING

import httpx
from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field

from omnigent.acp_cli_harnesses import is_acp_harness
from omnigent.harness_aliases import canonicalize_harness
from omnigent.host.frames import (
    CAP_MEMORY_IMPORT_SKILL,
    CAP_SKILL_INVENTORY,
    CAP_WORKFLOWS,
    HostSkillsFrame,
    HostSkillsResultFrame,
    encode_host_frame,
)
from omnigent.host.skill_inventory import SkillInstallation
from omnigent.memory_availability import without_memory_tools
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.agent_session_scope import require_session_scope
from omnigent.server.auth import LEVEL_EDIT, RESERVED_USER_LOCAL, AuthProvider
from omnigent.server.feature_flags import Feature, FeatureFlags
from omnigent.server.host_registry import HostConnection, HostRegistry
from omnigent.server.routes._agent_origin import is_agent_connection, require_agent_origin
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
    from omnigent.stores.project_host_binding_store import ProjectHostBindingStore
    from omnigent.stores.project_store import ProjectStore

_logger = logging.getLogger(__name__)
_SKILLS_TIMEOUT_S = 15.0
_AGENT_COMMANDS_TIMEOUT_S = 3.0
_INVENTORY_PROJECT_LIMIT = 64
_UNFILED_WORKSPACES = "unfiled-workspaces"


class SkillsResponse(BaseModel):
    """User-invocable skill metadata discovered on a host."""

    skills: list[SkillSummary]
    # Sources the host could not read; non-empty means ``skills`` is incomplete.
    warnings: list[str] = Field(default_factory=list)
    # Live slash commands advertised dynamically by the session's running agent (ACP).
    agent_commands: list[AgentCommandSummary] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )


class InventoryProject(BaseModel):
    id: str
    name: str


class SkillInventoryResponse(BaseModel):
    """Owner-visible native skill inventory and the project filters it covers."""

    items: list[SkillInstallation]
    projects: list[InventoryProject]
    warnings: list[str]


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
    project_store: ProjectStore | None = None,
    project_binding_store: ProjectHostBindingStore | None = None,
) -> APIRouter:
    """Build the discovery route, mounted under ``/v1``."""
    router = APIRouter()

    async def read_inventory(
        conn: HostConnection,
        paths: dict[str, list[str]],
        projects: list[InventoryProject],
        warnings: list[str],
        *,
        project_id: str | None,
        harness: str | None,
        limit: int | None,
    ) -> SkillInventoryResponse:
        if CAP_SKILL_INVENTORY not in conn.hello.capabilities:
            raise HTTPException(426, detail="Update the host to view its skill inventory")
        result = await request_host_skills(
            host_registry=host_registry,
            host_conn=conn,
            harness="",
            path="",
            inventory_projects=paths,
        )
        if result.status != "ok" or result.inventory is None:
            raise HTTPException(502, detail="Host skill inventory could not be read")
        try:
            items = [SkillInstallation.model_validate(item) for item in result.inventory]
        except ValueError as exc:
            raise HTTPException(502, detail="Host sent an invalid skill inventory") from exc
        if project_id is not None:
            items = [item for item in items if project_id in item.project_ids]
        if harness is not None:
            reader = canonicalize_harness(harness) or harness
            reader = {"agy": "antigravity", "claude-code": "claude"}.get(
                reader.removesuffix("-native"), reader.removesuffix("-native")
            )
            items = [item for item in items if reader in item.readers]
        if limit is not None and len(items) > limit:
            warnings.append(f"Showing the first {limit} matching skills.")
            items = items[:limit]
        return SkillInventoryResponse(
            items=items, projects=projects, warnings=[*warnings, *result.warnings]
        )

    async def owned_inventory_host(user_id: str | None, host_id: str) -> HostConnection:
        host = await asyncio.to_thread(
            resolve_host_owner, user_id=user_id, host_id=host_id, host_store=host_store
        )
        conn = host_registry.get(host_id)
        if conn is None:
            raise host_absent_error(host)
        return conn

    @router.get("/skill-inventory")
    async def get_skill_inventory(
        request: Request,
        host_id: str = Query(min_length=1),
        project_id: str | None = Query(None, min_length=1),
        harness: str | None = Query(None, min_length=1),
        limit: int | None = Query(None, ge=1, le=1500),
    ) -> SkillInventoryResponse:
        """Read an owned host's user skills and known project workspaces."""
        user_id = require_user(request, auth_provider)
        if (
            is_agent_connection(request)
            or getattr(request.state, "auth_purpose", None) == "runner"
        ):
            raise HTTPException(403, detail="Agent inventory requires its source session")
        conn = await owned_inventory_host(user_id, host_id)
        paths, projects, warnings = await asyncio.to_thread(
            inventory_projects,
            project_store,
            project_binding_store,
            conversation_store,
            user_id=user_id,
            host_id=host_id,
            project_id=project_id,
        )
        return await read_inventory(
            conn, paths, projects, warnings, project_id=project_id, harness=harness, limit=limit
        )

    @router.get("/sessions/{session_id}/skill-inventory")
    async def get_session_skill_inventory(
        request: Request,
        session_id: str,
        harness: str | None = Query(None, min_length=1),
        limit: int = Query(50, ge=1, le=200),
    ) -> SkillInventoryResponse:
        user_id = require_user(request, auth_provider)
        source = await asyncio.to_thread(
            require_agent_origin,
            request,
            action="Skill inventory requests",
            owner=user_id or RESERVED_USER_LOCAL,
            auth_provider=auth_provider,
            conversation_store=conversation_store,
            permission_store=permission_store,
            required=True,
            private=True,
        )
        if source != session_id:
            raise HTTPException(403, detail="Skill inventory requires the calling session")
        await require_session_scope(request, session_id, "read")
        session = await asyncio.to_thread(conversation_store.get_conversation, session_id)
        if session is None or session.host_id is None:
            raise HTTPException(409, detail="Session host is not ready")
        conn = await owned_inventory_host(user_id, session.host_id)
        project_key = session.project_id or "session-workspace"
        paths = {project_key: [session.workspace]} if session.workspace else {}
        return await read_inventory(
            conn, paths, [], [], project_id=None, harness=harness, limit=limit
        )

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
            await require_session_scope(request, session_id, "read")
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
            # Framework skills come last, as in resolve_session_skills; the menu lists
            # only those people invoke.
            listed = reserved | {skill.name for skill in skills}
            skills += [
                SkillSummary(name=skill.name, description=skill.description)
                for skill in framework_skills(framework_spec, workflows_enabled=workflows_enabled)
                if skill.user_invocable and skill.name not in listed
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
            out.append(
                AgentCommandSummary(
                    name=name.strip(),
                    description=description if isinstance(description, str) else "",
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
    inventory_projects: dict[str, list[str]] | None = None,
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
                    inventory_projects=inventory_projects,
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


def inventory_projects(
    project_store: ProjectStore | None,
    binding_store: ProjectHostBindingStore | None,
    conversation_store: ConversationStore,
    *,
    user_id: str | None,
    host_id: str,
    project_id: str | None,
) -> tuple[dict[str, list[str]], list[InventoryProject], list[str]]:
    """Only send host paths that this owner registered or opened through a session."""
    owned = project_store.list(user_id=user_id) if project_store is not None else []
    if project_id == _UNFILED_WORKSPACES:
        owned = []
    elif project_id is not None:
        owned = [project for project in owned if project.id == project_id]
        if not owned:
            raise HTTPException(404, detail="Project not found")
    warnings: list[str] = []
    if len(owned) > _INVENTORY_PROJECT_LIMIT:
        warnings.append("Only the first 64 registered projects were scanned.")
        owned = owned[:_INVENTORY_PROJECT_LIMIT]
    recent = conversation_store.list_conversations(
        limit=128,
        host_id=host_id,
        owned_by=user_id,
        project_id=None if project_id == _UNFILED_WORKSPACES else project_id,
        sort_by="updated_at",
        include_search_match=False,
    )
    paths: dict[str, set[str]] = {project.id: set() for project in owned}
    if project_id in (None, _UNFILED_WORKSPACES):
        paths[_UNFILED_WORKSPACES] = set()
    for conversation in recent.data:
        key = conversation.project_id or _UNFILED_WORKSPACES
        if key in paths and conversation.workspace:
            paths[key].add(conversation.workspace)
    if recent.has_more:
        warnings.append("Skill inventory includes workspaces from up to 128 recent sessions.")
    if binding_store is not None:
        for project in owned:
            entered = {
                entry.workspace
                for entry in binding_store.list_entries(project.id)
                if entry.host_id == host_id
            }
            if entered:
                paths[project.id] = entered
    projects = [
        InventoryProject(id=project.id, name=project.name)
        for project in owned
        if paths[project.id]
    ]
    if paths.get(_UNFILED_WORKSPACES):
        projects.append(InventoryProject(id=_UNFILED_WORKSPACES, name="Unfiled workspaces"))
    return {key: sorted(value) for key, value in paths.items() if value}, projects, warnings
