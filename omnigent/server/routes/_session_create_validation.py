"""Shared validation for creating session-like conversations.

The interactive session route and scheduled tasks both persist values that
eventually cross runner or host boundaries. Keep the security-sensitive checks
in one place so scheduled task create/update/fire cannot drift from
``POST /v1/sessions``.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Collection, Mapping
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Literal

from fastapi import HTTPException
from pydantic import ValidationError

from omnigent.calling_defaults import (
    CallingResolution,
    catalog_default_model,
    check_calling_defaults,
    default_agent_for_host,
    load_master,
    resolve_calling,
)
from omnigent.entities.conversation import Conversation
from omnigent.entities.project import Project
from omnigent.errors import ErrorCode, OmnigentError, WrongReplicaError
from omnigent.models.model_override import validate_model_override
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.auth import LEVEL_EDIT, RESERVED_USER_LOCAL, local_single_user_enabled
from omnigent.server.feature_flags import FeatureFlags
from omnigent.server.proactive_agent import reject_proactive_agent_id
from omnigent.server.project_placement import (
    checkout_on_host,
    default_host,
    host_roots,
    load_bindings,
    load_eligible_host_ids,
    load_entries,
    root_on_host,
)
from omnigent.server.routes._auth_helpers import require_access
from omnigent.session_default_modes import SPEED_TIER_LABEL_KEY, mode_values, valid_mode
from omnigent.stores import AgentStore, ConversationStore, PermissionStore
from omnigent.stores.host_model_catalog_cache_store import HostModelCatalogCacheStore
from omnigent.stores.host_store import HostStore, host_is_live
from omnigent.stores.project_host_binding_store import ProjectHostBindingStore
from omnigent.stores.project_store import ProjectStore
from omnigent.util.reasoning_effort import (
    CODEX_PERSISTENT_EFFORT,
    EFFORT_VALUES,
    EffortSource,
    codex_model_supports_effort,
    missing_effort_error_message,
    resolve_model_effort_support,
    validate_effort,
)

if TYPE_CHECKING:
    from starlette.requests import Request

    from omnigent.entities import Conversation
    from omnigent.factory.runtime import FactoryRuntime
    from omnigent.permission_tiers import PermissionTier

_logger = logging.getLogger(__name__)

#: Request fields the calling-defaults chain may fill; presence (even a
#: JSON ``null``) always wins over a default.
_CALLING_FIELDS = frozenset({"agent_id", "harness_override", "model_override", "reasoning_effort"})
_UNSET = object()


def session_acp_harness(
    conversation: Conversation, agent_store: AgentStore | None, agent_cache: AgentCache | None
) -> str | None:
    """Keep the configured ACP namespace when selecting a host-owned catalog."""
    from omnigent.acp_cli_harnesses import is_acp_harness
    from omnigent.server.routes._sessions.helpers import _resolve_harness_impl

    harness = _resolve_harness_impl(
        conversation, agent_store=agent_store, agent_cache=agent_cache, preserve_acp_namespace=True
    )
    return harness if is_acp_harness(harness) else None


async def cached_acp_permission_options(
    request: Request | None, host_id: str | None, harness: str | None
) -> list[dict[str, str]]:
    """Read only the selected host's advertisement; an older host offers no modes."""
    from omnigent.acp_cli_harnesses import is_acp_harness

    if not is_acp_harness(harness) or not host_id:
        return []
    state = getattr(getattr(request, "app", None), "state", None)
    store = getattr(state, "host_model_catalog_cache_store", None)
    if store is None:
        return []
    records = await asyncio.to_thread(store.list, [host_id])
    return next(
        (row.get("permission_options", []) for row in records if row["harness"] == harness), []
    )


async def session_creation_source_tier(
    request: Request, source: Conversation, *, require_ready: bool
) -> PermissionTier | None:
    """Resolve the creator's tier before applying defaults to a delegated child."""
    from omnigent.sdk_permission_modes import ACP_SESSION_MODE_LABEL_KEY
    from omnigent.server.permission_tiers import is_acp_permission_harness, source_permission_tier
    from omnigent.server.routes._sessions.helpers import _resolve_harness, effective_host_id
    from omnigent.server.session_collab import collab_owner_for

    state = request.app.state
    harness = await asyncio.to_thread(
        _resolve_harness,
        source,
        agent_store=getattr(state, "agent_store", None),
        agent_cache=getattr(state, "agent_cache", None),
        preserve_acp_namespace=True,
    )
    tier = source_permission_tier(
        harness, source.labels, source.terminal_launch_args or [], require_ready=require_ready
    )
    if tier is not None or not require_ready or not is_acp_permission_harness(harness):
        return tier

    mode = source.labels.get(ACP_SESSION_MODE_LABEL_KEY)
    read_only_modes = ("plan", "read-only")
    if mode in read_only_modes:
        return "plan"
    host_id = await asyncio.to_thread(effective_host_id, state.conversation_store, source)
    options = await cached_acp_permission_options(request, host_id, harness)
    if mode is None:
        owner = await asyncio.to_thread(
            collab_owner_for,
            source,
            state.conversation_store,
            getattr(state, "permission_store", None),
        )
        project_store = getattr(state, "project_store", None)
        project = (
            await asyncio.to_thread(project_store.get, source.project_id, user_id=owner)
            if project_store is not None and source.project_id is not None
            else None
        )
        master = await load_master(owner, getattr(state, "user_preferences_store", None))
        # Honor an operator's read-only ceiling even when the catalog lacks a mode for it.
        options = [
            *options,
            *({"value": value, "concept": "read-only"} for value in read_only_modes),
        ]
        mode = resolve_calling(
            explicit={"agent_id": source.agent_id, "harness_override": harness},
            explicit_fields={"agent_id", "harness_override"},
            project_config=project.config if project is not None else None,
            master=master,
            host_id=host_id,
            agent_harness=lambda _: harness,
            permission_options=lambda *_: options,
        ).permission
    if mode in read_only_modes:
        return "plan"
    concept = next(
        (option.get("concept") for option in options if option.get("value") == mode), None
    )
    if concept == "read-only":
        return "plan"
    if concept == "manual":
        return "ask"
    if concept == "edit-automatic":
        return "accept-edits"
    return None


def require_acp_permission_mode(
    value: str, options: list[dict[str, str]], harness: str, host_id: str | None
) -> None:
    if value not in {row["value"] for row in options}:
        raise OmnigentError(
            f"{harness} has not reported mode {value} on {host_id or 'this host'}. "
            "Press Sync models on Settings › Agents.",
            code=ErrorCode.INVALID_INPUT,
        )


@dataclass(frozen=True)
class ProjectCreateResolution:
    """Project-aware request values after defaulting.

    :param entry: The project's entry on the resolved host, or ``None``
        (no entry, no host, or the sandbox host).
    :param checkout: The repository a worktree would source from on the
        resolved host, or ``None``.
    :param worktree_entry: Where a worktree this create cuts is placed —
        the request's project's entry on the resolved host, or for a child
        that names no project, its parent project's.
    :param worktree_checkout: Where a worktree this create cuts is sourced —
        the request's project's checkout on the resolved host, or for a
        child that names no project, its parent project's.
    :param project_identity_active_session_id: The identity's active session when it
        was read, for binding the new session only if no other start bound one since.
    """

    body: Any
    project_id: str | None = None
    speed: str | None = None
    permission: str | None = None
    effort_source: Literal["project_host", "master", "master_native"] | None = None
    entry: str | None = None
    checkout: str | None = None
    worktree_entry: str | None = None
    worktree_checkout: str | None = None
    project_identity_id: str | None = None
    project_identity_active_session_id: str | None = None


class IdentitySessionTaken(OmnigentError):
    """Another start of the same identity bound its session first.

    :param winner_id: The session now working as the identity.
    """

    def __init__(self, winner_id: str) -> None:
        super().__init__(
            f"Another start of this identity won; its session is {winner_id}",
            code=ErrorCode.CONFLICT,
        )
        self.winner_id = winner_id


def agent_default_model(
    agent_id: str, *, agent_store: AgentStore | None, agent_cache: AgentCache | None
) -> str | None:
    """Read the configured model a launch would inherit from its agent."""
    from omnigent.server.routes._sessions.helpers import _resolve_llm_model

    probe = Conversation(
        id="", created_at=0, updated_at=0, root_conversation_id="", agent_id=agent_id
    )
    return _resolve_llm_model(
        probe, agent_store=agent_store, agent_cache=agent_cache, include_executor=True
    )


async def resolve_create_calling(
    *,
    request: Request | None,
    user_id: str | None,
    project: Project | None,
    host_id: str | None,
    explicit: dict[str, Any],
    explicit_fields: set[str],
    path_label: str,
    parent_session_id: str | None = None,
    warnings: list[str] | None = None,
    apply_model_map: bool = True,
    routing_requested: bool = False,
    apply_project_modes: bool = True,
    host_from_parent: bool = False,
) -> CallingResolution:
    """Resolve one create's agent / model / effort from a request's stores.

    The route-facing wrapper over :func:`resolve_create_calling_stores`; it
    reads the stores wired on ``request.app.state`` and keeps every create
    route on one call shape. Non-request callers (the assignment
    coordinator) call the core directly with explicit stores.

    :param request: The create request whose ``app.state`` carries the
        stores; ``None`` degrades to the project layers only.
    :param user_id: Owner of the master table and the host.
    :param project: Project whose per-host set applies, or ``None``.
    :param host_id: Host the caller will place the session on, or ``None``.
    :param explicit: Request values keyed ``agent_id`` / ``harness_override``
        / ``model_override`` / ``reasoning_effort``.
    :param explicit_fields: The subset of those keys the request supplied.
    :param path_label: The create path named in the library-agent refusal,
        e.g. ``"session_create"``.
    :param parent_session_id: The caller's parent session, named when a child
        has no project and no default agent.
    :returns: The resolved calling triple.
    :raises OmnigentError: ``INVALID_INPUT`` for any refused default.
    """
    state = getattr(getattr(request, "app", None), "state", None)
    return await resolve_create_calling_stores(
        user_id=user_id,
        project=project,
        host_id=host_id,
        explicit=explicit,
        explicit_fields=explicit_fields,
        path_label=path_label,
        parent_session_id=parent_session_id,
        host_store=getattr(state, "host_store", None),
        agent_store=getattr(state, "agent_store", None),
        agent_cache=getattr(state, "agent_cache", None),
        preferences_store=getattr(state, "user_preferences_store", None),
        catalog_store=getattr(state, "host_model_catalog_cache_store", None),
        permission_store=getattr(state, "permission_store", None),
        conversation_store=getattr(state, "conversation_store", None),
        warnings=warnings,
        apply_model_map=apply_model_map,
        routing_requested=routing_requested,
        apply_project_modes=apply_project_modes,
        host_from_parent=host_from_parent,
    )


async def resolve_create_calling_stores(
    *,
    user_id: str | None,
    project: Project | None,
    host_id: str | None,
    explicit: dict[str, Any],
    explicit_fields: set[str],
    path_label: str,
    parent_session_id: str | None = None,
    host_store: HostStore | None = None,
    agent_store: AgentStore | None = None,
    agent_cache: AgentCache | None = None,
    preferences_store: Any | None = None,
    catalog_store: HostModelCatalogCacheStore | None = None,
    permission_store: PermissionStore | None = None,
    conversation_store: ConversationStore | None = None,
    warnings: list[str] | None = None,
    apply_model_map: bool = True,
    routing_requested: bool = False,
    apply_project_modes: bool = True,
    host_from_parent: bool = False,
) -> CallingResolution:
    """Resolve one create's agent / model / effort through the shared chain.

    Runs the pure :func:`omnigent.calling_defaults.resolve_calling` with the
    given stores, then applies the create-time K5 refusals: no resolved
    agent when the request omitted one, a default that names a saved joint
    (``ca_``) agent, a default agent whose harness the host reports as not
    launchable, and a default-sourced model / effort the cached catalog does
    not offer. Explicit request values keep today's validation only.

    :param user_id: Owner of the master table and the host.
    :param project: Project whose per-host set applies, or ``None``.
    :param host_id: Host the caller will place the session on, or ``None``.
    :param explicit: Request values keyed ``agent_id`` / ``harness_override``
        / ``model_override`` / ``reasoning_effort``.
    :param explicit_fields: The subset of those keys the request supplied.
    :param path_label: The create path named in the library-agent refusal,
        e.g. ``"session_create"``.
    :param parent_session_id: The caller's parent session, named when a child
        has no project and no default agent.
    :param host_store: Host registrations for the readiness check, or
        ``None`` when unknown.
    :param agent_store: Agent store resolving an id to its harness.
    :param agent_cache: Cache loading the agent's parsed spec.
    :param preferences_store: Preferences store holding the owner's master
        table, or ``None``.
    :param catalog_store: Cached host model catalogs for the offered check,
        or ``None``.
    :param host_from_parent: Whether *host_id* is the parent session's host
        rather than one the request named. A caller who may not read that host
        gets no catalog and no readiness, instead of a refusal: a session's
        read grant does not carry its host's telemetry.
    :returns: The resolved calling triple.
    :raises OmnigentError: ``INVALID_INPUT`` for any refused default.
    """
    from omnigent.server.library_agent_launch import is_library_agent_id
    from omnigent.server.routes._host_launch import resolve_host_owner
    from omnigent.server.routes._sessions.orchestration import _create_resolved_harness

    host = None
    if host_id is not None and host_store is not None:
        try:
            host = await asyncio.to_thread(
                resolve_host_owner, user_id=user_id, host_id=host_id, host_store=host_store
            )
        except HTTPException as exc:
            # A host this caller cannot read is unknown to this resolution: no
            # catalog and no readiness, so nothing of its owner's leaks into the
            # create. Only the parent-derived host degrades; a host the request
            # itself names stays a refusal, since the create is reaching for it.
            if exc.status_code != 404 and not (host_from_parent and exc.status_code == 403):
                raise

    def get_agent(agent_id: str) -> Any | None:
        # Agent lookups only enrich the resolution (harness, display name);
        # a store fault degrades to the project layers rather than failing a
        # placement that could still launch.
        if agent_store is None:
            return None
        try:
            return agent_store.get(agent_id)
        except Exception:
            _logger.warning("Agent lookup failed for %s", agent_id, exc_info=True)
            return None

    def agent_harness(effective_agent_id: str) -> str | None:
        # A saved library Agent has no ``agents`` row; the id would not even
        # bind against the UUID-typed lookup.
        if is_library_agent_id(effective_agent_id):
            return None
        agent = get_agent(effective_agent_id)
        if agent is None:
            return None
        return _create_resolved_harness(agent, None, agent_cache)

    master = await load_master(user_id, preferences_store, warnings=warnings)
    controls_doc: dict[str, Any] | None = None
    if preferences_store is not None:
        raw_controls_doc, controls_unreadable = await asyncio.to_thread(
            preferences_store.read_agent_controls, user_id or RESERVED_USER_LOCAL
        )
        controls_doc = None if controls_unreadable else raw_controls_doc
    records = (
        await asyncio.to_thread(catalog_store.list, [host_id])
        if host_id and catalog_store and (host is not None or host_store is None)
        else []
    )
    offline = host is not None and not host_is_live(host)
    records_by_harness = {
        row["harness"]: ({**row, "stale": True} if offline else row) for row in records
    }
    from omnigent.server.model_resolution import ResolutionContext, read_provider_groups

    model_context = ResolutionContext(
        host_id or "",
        records_by_harness,
        await asyncio.to_thread(
            read_provider_groups, preferences_store, user_id or RESERVED_USER_LOCAL
        ),
        controls=controls_doc if apply_model_map else None,
    )
    pinned_model = (
        explicit.get("model_override") is not None and explicit.get("harness_override") != "auto"
    )
    resolution = await asyncio.to_thread(
        resolve_calling,
        explicit=explicit,
        explicit_fields=explicit_fields,
        project_config=project.config if project is not None else None,
        master=master,
        host_id=host_id,
        agent_harness=agent_harness,
        model_resolver=model_context.resolve if not routing_requested or pinned_model else None,
        agent_controls=controls_doc,
        apply_project_modes=apply_project_modes,
        permission_options=lambda host_id, harness: next(
            (
                row.get("permission_options", [])
                for row in records
                if row["host_id"] == host_id and row["harness"] == harness
            ),
            [],
        ),
    )

    if resolution.agent_id is None and "agent_id" not in explicit_fields:
        host_label = host.name if host is not None and host.name else host_id or "unknown"
        if project is not None:
            raise OmnigentError(
                f"Project '{project.name}' has no default agent on host '{host_label}'. "
                "Pass agent_id, or set it in Project settings › Hosts.",
                code=ErrorCode.INVALID_INPUT,
            )
        if parent_session_id is not None:
            raise OmnigentError(
                "agent_id is required: the parent session has no project, so there is no "
                "host default agent. Pass agent_id, or file the parent session in a project.",
                code=ErrorCode.INVALID_INPUT,
            )
        raise OmnigentError("agent_id is required", code=ErrorCode.INVALID_INPUT)

    agent = None
    if resolution.agent_id is not None and not is_library_agent_id(resolution.agent_id):
        agent = await asyncio.to_thread(get_agent, resolution.agent_id)
    if (
        not routing_requested
        and resolution.model is None
        and resolution.agent_id is not None
        and agent is not None
        and agent_cache is not None
        and await can_read_agent_defaults(agent, user_id, permission_store, conversation_store)
    ):
        agent_default = await asyncio.to_thread(
            agent_default_model,
            resolution.agent_id,
            agent_store=agent_store,
            agent_cache=agent_cache,
        )
        if agent_default:
            resolution = model_context.apply_default(resolution, agent_default)
    if model_context.notes:
        resolution = replace(
            resolution, notes=tuple(note.payload() for note in model_context.notes)
        )
    if warnings is not None:
        warnings.extend(model_context.warnings())
    catalog = records_by_harness.get(resolution.harness or "")
    problems = check_calling_defaults(
        resolution=resolution,
        host_id=host_id or "",
        host_name=host.name if host is not None and host.name else None,
        configured_harnesses=host.configured_harnesses if host is not None else None,
        catalog=None if routing_requested else catalog,
        agent_name=getattr(agent, "name", None),
        project_name=project.name if project is not None else None,
        path_label=path_label,
    )
    if problems:
        raise OmnigentError(problems[0]["message"], code=ErrorCode.INVALID_INPUT)
    return replace(resolution, catalog_default=catalog_default_model(catalog))


def server_sandbox_providers(request: Any) -> tuple[str, ...]:
    """The sandbox providers this server can launch, to check a saved provider against.

    :param request: The create request, whose app carries ``sandbox_config``.
    :returns: Launchable provider names; empty when managed sandboxes are off.
    """
    sandbox_config = getattr(request.app.state, "sandbox_config", None)
    return sandbox_config.launchable_providers() if sandbox_config is not None else ()


async def resolve_project_session_create(
    *,
    body: Any,
    user_id: str | None,
    project_store: ProjectStore | None,
    binding_store: ProjectHostBindingStore | None = None,
    feature_flags: FeatureFlags | None = None,  # noqa: ARG001 — bindings are no longer flag-gated
    host_store: HostStore | None = None,
    fill_host: bool = False,
    request: Request | None = None,
    apply_calling_defaults: bool = False,
    apply_project_calling_defaults: bool = True,
    apply_project_modes: bool = True,
    apply_project_placement_defaults: bool | None = None,
    parent_project: Project | None = None,
    calling_project: Project | None = None,
    parent_host_id: str | None = None,
    calling_path_label: str = "POST /v1/sessions",
    warnings: list[str] | None = None,
    launchable_sandbox_providers: Collection[str] = (),
    apply_model_map: bool = True,
    pre_resolved_project: Project | Any | None = _UNSET,
    factory: FactoryRuntime | None = None,
    source_session_id: str | None = None,
    from_agent: bool = False,
) -> ProjectCreateResolution:
    """Apply opt-in project defaults before any create-side validation.

    Field presence, rather than value, controls defaulting.  Consequently an
    explicit JSON ``null`` remains explicit and is never replaced by a project
    hint.  Unknown and foreign projects deliberately share one 404 response.

    With *apply_calling_defaults* the host resolves first (the per-host
    default agent needs it) and agent / model / effort come from
    :func:`resolve_create_calling`; only omitted fields are filled. A child
    with no ``project_id`` uses *parent_project* for the chain and
    *parent_host_id* as its host when the request names none.
    Independent worker filing can skip the project layers of this chain.
    A saved sandbox provider is inherited only when it is in
    ``launchable_sandbox_providers``; an unconfigured one is ignored.

    With *factory* given and Factory on for the project owner, a requested
    ``project_identity_id`` layers that identity's overrides between the request
    and the project's defaults. Elsewhere the field is ignored, as before.
    *source_session_id* (the verified agent session a server route starts an
    identity's session for) and *from_agent* (whether a runner sent the request)
    decide which identities it may start.
    """
    fields_set = set(body.model_fields_set)
    project_id = getattr(body, "project_id", None)
    explicit_fields = fields_set & _CALLING_FIELDS
    project: Project | None = None
    if "project_id" in fields_set and project_id is not None:
        if pre_resolved_project is not _UNSET:
            project = pre_resolved_project
        else:
            if project_store is None:
                raise OmnigentError(
                    "Project not found",
                    code=ErrorCode.NOT_FOUND,
                )
            project = await asyncio.to_thread(project_store.get, project_id, user_id=user_id)
        if project is None:
            raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
        if project.archived_at is not None:
            from omnigent.errors import ProjectArchivedError

            raise ProjectArchivedError(project.id, project.name)

    if parent_project is not None and parent_project.archived_at is not None:
        parent_project = None
    if calling_project is not None and calling_project.archived_at is not None:
        calling_project = None

    placement_defaults = (
        apply_project_calling_defaults
        if apply_project_placement_defaults is None
        else apply_project_placement_defaults
    )
    updates: dict[str, Any] = {}
    bindings: Any = []
    entries: Any = []
    identity_id = getattr(body, "project_identity_id", None)
    identity_updates: dict[str, Any] = {}
    identity_active: str | None = None
    # Scope-derived filing must not opt into saved project launch/placement defaults.
    if project is not None and "project_id" in fields_set:
        config = {} if getattr(body, "sibling_source_id", None) else project.config
        managed_target = (
            placement_defaults
            and getattr(body, "host_type", None) == "managed"
            and getattr(body, "parent_session_id", None) is None
        )
        if (
            identity_id is not None
            and factory is not None
            and factory.enabled_for(project.user_id)
        ):
            if getattr(body, "parent_session_id", None) is not None:
                raise OmnigentError(
                    "An identity session cannot have a parent session",
                    code=ErrorCode.INVALID_INPUT,
                )
            start = await asyncio.to_thread(
                factory.identity_session_fields,
                project,
                identity_id,
                explicit=fields_set,
                source_session_id=source_session_id,
                from_agent=from_agent,
                managed=managed_target,
            )
            identity_id, identity_updates = start.identity_id, start.fields
            identity_active = start.active_session_id
            from omnigent.factory.role_launch import require_role_launch_flags

            require_role_launch_flags(project.config.get("terminal_launch_args"))
            require_role_launch_flags(getattr(body, "terminal_launch_args", None))
            updates.update(identity_updates)
        else:
            identity_id = None
        repository = _saved_managed_repository(config) if managed_target else None
        if repository is not None and not {"workspace", "workspaces"} & fields_set:
            updates["workspaces"] = [repository]
        saved_provider = config.get("sandbox_provider")
        if (
            managed_target
            and "sandbox_provider" not in fields_set
            and "sandbox_provider" not in updates
            and isinstance(saved_provider, str)
            and saved_provider in launchable_sandbox_providers
        ):
            updates["sandbox_provider"] = saved_provider
        # The legacy agent_id fill moved into the calling chain below; config
        # keeps supplying git, whose semantics have no chain.
        if (
            repository is None
            and "git" not in fields_set
            and "git" not in updates
            and "git" in config
            and "git" in body.__class__.model_fields
        ):
            updates["git"] = config["git"]
        bindings = await load_bindings(binding_store, project.id)
        entries = await load_entries(binding_store, project.id)
        if (
            fill_host
            and "host_id" not in fields_set
            and "host_id" not in updates
            and "workspace" not in fields_set
            and "workspace" not in updates
            and body.parent_session_id is None
            and "host_type" not in fields_set
        ):
            roots = host_roots(project, bindings, entries=entries)
            eligible = await load_eligible_host_ids(
                host_store, user_id, (root.host_id for root in roots)
            )
            chosen = default_host(project, roots, eligible_host_ids=eligible)
            if chosen.reason == "ambiguous":
                names = ", ".join(
                    root.host_id for root in roots if eligible is None or root.host_id in eligible
                )
                raise OmnigentError(
                    f"Project '{project.name}' has a directory on several hosts "
                    f"({names}). Pass host_id.",
                    code=ErrorCode.INVALID_INPUT,
                )
            if chosen.host_id is not None:
                updates["host_id"] = chosen.host_id
        if "workspace" not in fields_set and "workspace" not in updates:
            host_id = updates.get("host_id", body.host_id)
            if host_id is not None:
                root = root_on_host(project, bindings, host_id, entries=entries)
                if root is None:
                    raise OmnigentError(
                        f"Project '{project.name}' has no directory on host '{host_id}'. "
                        "Pass workspace, or set this host's directory in the project settings.",
                        code=ErrorCode.INVALID_INPUT,
                    )
                updates["workspace"] = root.workspace
            elif (
                repository is None
                and "workspace" in config
                and "workspace" in body.__class__.model_fields
            ):
                updates["workspace"] = config["workspace"]
        named_host_id = updates.get("host_id", getattr(body, "host_id", None))
        calling_host_id = named_host_id or parent_host_id
        has_host_default_agent = (
            apply_calling_defaults
            and apply_project_calling_defaults
            and default_agent_for_host(config, calling_host_id) is not None
        )
        # Validate non-string legacy config.agent_id only when it is the fallback.
        if (
            "agent_id" not in fields_set
            and "agent_id" not in updates
            and "agent_id" in config
            and config["agent_id"] is not None
            and "agent_id" in body.__class__.model_fields
            and not has_host_default_agent
            and (not isinstance(config["agent_id"], str) or not apply_calling_defaults)
        ):
            updates["agent_id"] = config["agent_id"]
    else:
        identity_id = None

    if "agent_id" in updates and not isinstance(updates["agent_id"], str):
        try:
            body.__class__.model_validate({**body.model_dump(), **updates})
        except ValidationError as exc:
            first = exc.errors(include_context=False)[0]
            field = ".".join(str(part) for part in first.get("loc", ())) or "configuration"
            raise OmnigentError(
                f"Invalid project config field {field!r}: {first['msg']}",
                code=ErrorCode.INVALID_INPUT,
            ) from exc

    speed = permission = None
    effort_source = None
    if apply_calling_defaults:
        resolved_calling_project = (
            project
            if project is not None
            else (parent_project if parent_project is not None else calling_project)
        )
        named_host_id = updates.get("host_id", getattr(body, "host_id", None))
        calling_host_id = named_host_id or parent_host_id
        explicit = body.model_dump()
        explicit.update(identity_updates)
        calling_explicit_fields = set(explicit_fields) | (set(identity_updates) & _CALLING_FIELDS)
        labels = getattr(body, "labels", None)
        if isinstance(labels, dict) and SPEED_TIER_LABEL_KEY in labels:
            explicit["speed"] = labels[SPEED_TIER_LABEL_KEY]
            calling_explicit_fields.add("speed")
        # The router owns the model and effort when it is explicitly enabled.
        routing_requested = (
            getattr(body, "cost_control_mode_override", None) == "on"
            or getattr(body, "harness_override", None) == "auto"
        )
        resolution = await resolve_create_calling(
            request=request,
            user_id=user_id,
            project=resolved_calling_project if apply_project_calling_defaults else None,
            host_id=calling_host_id,
            explicit=explicit,
            explicit_fields=calling_explicit_fields,
            path_label=calling_path_label,
            parent_session_id=getattr(body, "parent_session_id", None),
            warnings=warnings,
            apply_model_map=apply_model_map,
            routing_requested=routing_requested,
            apply_project_modes=apply_project_modes,
            host_from_parent=named_host_id is None and parent_host_id is not None,
        )
        if (
            "agent_id" not in fields_set
            and "agent_id" not in updates
            and resolution.agent_id is not None
        ):
            updates["agent_id"] = resolution.agent_id
        if not routing_requested:
            speed, permission = resolution.speed, resolution.permission
            if "model_override" not in updates and resolution.model is not None:
                updates["model_override"] = resolution.model
            if (
                "reasoning_effort" not in fields_set
                and "reasoning_effort" not in updates
                and resolution.effort is not None
            ):
                updates["reasoning_effort"] = resolution.effort
                source = resolution.sources["effort"]
                if source in ("project_host", "master", "master_native"):
                    effort_source = source
            if resolution.notes and "labels" in body.__class__.model_fields:
                from omnigent.server.model_resolution import resolution_labels

                updates["labels"] = {
                    **(getattr(body, "labels", None) or {}),
                    **(updates.get("labels") or {}),
                    **resolution_labels(resolution.notes),
                }
    elif project_id is None:
        if (
            getattr(body, "agent_id", None) is None
            and "agent_id" not in updates
            and "agent_id" in body.__class__.model_fields
        ):
            raise OmnigentError("agent_id is required", code=ErrorCode.INVALID_INPUT)
        return ProjectCreateResolution(body=body)
    elif "project_id" not in fields_set:
        if (
            getattr(body, "agent_id", None) is None
            and "agent_id" not in updates
            and "agent_id" in body.__class__.model_fields
        ):
            raise OmnigentError("agent_id is required", code=ErrorCode.INVALID_INPUT)
        return ProjectCreateResolution(body=body, project_id=project_id)
    resolved_data = body.model_dump()
    resolved_data.update(updates)
    # Re-validate project hints because config is intentionally stored as
    # opaque JSON and may not match the session-create field types.
    try:
        resolved = body.__class__.model_validate(resolved_data)
    except ValidationError as exc:
        first = exc.errors(include_context=False)[0]
        field = ".".join(str(part) for part in first.get("loc", ())) or "configuration"
        raise OmnigentError(
            f"Invalid project config field {field!r}: {first['msg']}",
            code=ErrorCode.INVALID_INPUT,
        ) from exc

    if getattr(resolved, "agent_id", None) is None and "agent_id" in body.__class__.model_fields:
        raise OmnigentError("agent_id is required", code=ErrorCode.INVALID_INPUT)
    if "agent_id" in updates:
        # The request's own agent_id was checked by its route; a project's saved
        # agent is the caller's to edit, so it must not name the hidden agent either.
        reject_proactive_agent_id(resolved.agent_id)
    if getattr(resolved, "git", None) is not None and getattr(resolved, "host_id", None) is None:
        raise OmnigentError(
            "git worktree creation requires host_id",
            code=ErrorCode.INVALID_INPUT,
        )

    # The entry and checkout on the resolved host, whether the workspace came
    # from the project or the caller sent it explicitly; worktree placement and
    # sourcing need both.
    entry: str | None = None
    checkout: str | None = None
    resolved_host_id = getattr(resolved, "host_id", None)
    if resolved_host_id is not None and resolved_host_id != "__sandbox__":
        entry = next((row.workspace for row in entries if row.host_id == resolved_host_id), None)
        checkout = checkout_on_host(bindings, entries, resolved_host_id)

    # Worktree placement and sourcing follow the request's project; a child
    # that named no project inherits its parent project's instead, so its
    # worktree still lands under the project's entry.
    worktree_entry, worktree_checkout = entry, checkout
    if (
        project is None
        and parent_project is not None
        and resolved_host_id is not None
        and resolved_host_id != "__sandbox__"
    ):
        p_bindings = await load_bindings(binding_store, parent_project.id)
        p_entries = await load_entries(binding_store, parent_project.id)
        worktree_entry = next(
            (row.workspace for row in p_entries if row.host_id == resolved_host_id), None
        )
        worktree_checkout = checkout_on_host(p_bindings, p_entries, resolved_host_id)

    return ProjectCreateResolution(
        body=resolved,
        speed=speed,
        permission=permission,
        effort_source=effort_source,
        project_id=project_id,
        entry=entry,
        checkout=checkout,
        worktree_entry=worktree_entry,
        worktree_checkout=worktree_checkout,
        project_identity_id=identity_id,
        project_identity_active_session_id=identity_active,
    )


# Claude Code's ``--permission-mode`` launch vocabulary — every value the CLI
# accepts at start, not just the shift+tab-switchable subset. ``dontAsk`` and
# ``bypassPermissions`` are launch-only (rejected on a running-session PATCH),
# but a scheduled task launches a fresh session each fire, so all of them are
# valid here. Mirrors the frontend's ``CLAUDE_NATIVE_PERMISSION_MODES``.
CLAUDE_NATIVE_LAUNCH_PERMISSION_MODES: frozenset[str] = mode_values(
    "claude-native", "permission", "create"
)


# Only claude-native accepts the ``--permission-mode`` launch arg; SDK harnesses
# carry matching permission modes as labels. Other native CLIs (codex / cursor /
# …) use different flags, so injecting ``--permission-mode`` there would be an
# unknown flag that breaks the launch.
async def validate_permission_mode_agent_support(
    *,
    permission_mode: str | None,
    agent: Any,
    agent_cache: AgentCache | None,
) -> None:
    """Reject a ``permission_mode`` unsupported by the agent's harness.

    Mirrors the web dialog's capability gate on the server so the REST endpoint
    and agent tools enforce the same rule the UI does: ``claude-native`` and
    ``claude-sdk`` agents use the Claude launch vocabulary, while ``codex`` SDK
    agents use approval presets. Without this, a task on a codex / cursor agent
    could persist a mode that would be an unknown ``--permission-mode`` flag on
    that native CLI; a mismatched SDK mode would have no valid label semantics.

    This is an early, friendly 4xx at persist time. A ``None`` mode is always
    allowed (nothing to gate). When the harness cannot be resolved (no bundle /
    cache / a load error), this is a no-op rather than a rejection: the value has
    already passed the vocabulary allowlist, and the fire path's launch-arg
    derivation is itself harness-gated fail-safe (it injects ``--permission-mode``
    ONLY for a confirmed ``claude-native`` agent, omitting it otherwise), so a
    non-Claude mode can never actually reach the launch args regardless. SDK
    labels are stamped only for a confirmed harness and matching vocabulary.
    """
    if permission_mode is None or agent is None:
        return
    if agent_cache is None or getattr(agent, "bundle_location", None) is None:
        return
    from omnigent.harness_aliases import canonicalize_harness

    try:
        loaded = await asyncio.to_thread(agent_cache.load, agent.id, agent.bundle_location)
        executor = getattr(loaded.spec, "executor", None)
        raw_harness = None
        if executor is not None:
            raw_harness = executor.config.get("harness") or executor.type
        harness = canonicalize_harness(raw_harness) or raw_harness
    except Exception:
        # A spec that won't load fails elsewhere (workspace validation / fire);
        # don't turn an unrelated load error into a permission_mode rejection.
        _logger.exception("Failed to load agent spec for permission_mode gating")
        return
    if harness is None:
        return
    validate_permission_mode_harness_support(permission_mode=permission_mode, harness=harness)


def validate_permission_mode_harness_support(
    *,
    permission_mode: str | None,
    harness: str | None,
) -> None:
    """Reject a ``permission_mode`` its resolved *harness* does not support.

    Split from :func:`validate_permission_mode_agent_support` so a caller that
    already holds the parsed spec — the scheduled validation of a saved library
    Agent's bundle — runs the same gate without a second agent-cache load.
    """
    if permission_mode is None or harness is None:
        return
    if not valid_mode(permission_mode, harness, "permission", "create"):
        raise OmnigentError(
            f"permission_mode {permission_mode!r} is not supported for {harness!r} agents",
            code=ErrorCode.INVALID_INPUT,
        )


def validate_session_permission_mode(permission_mode: str | None) -> str | None:
    """Validate a persisted per-task permission mode shared by schedules.

    A scheduled task fires a fresh native session each run, so the whole launch
    vocabulary is allowed (including the launch-only ``dontAsk`` /
    ``bypassPermissions``). For Claude native, the value reaches the native CLI
    as the ``--permission-mode`` argv element the fire path derives; Claude SDK
    uses the same vocabulary in a session label, and Codex SDK accepts its own
    approval presets. Reject anything outside these known sets before a row
    persists it; the resolved harness is checked separately.
    """
    if permission_mode is None:
        return None
    from omnigent.harness_plugins import harness_capabilities

    allowed = frozenset().union(
        *(mode_values(harness, "permission", "create") for harness in harness_capabilities())
    ) | {"default"}  # Legacy Codex SDK scheduled value.
    if permission_mode not in allowed:
        raise OmnigentError(
            f"invalid permission_mode: {permission_mode!r} (expected one of {sorted(allowed)})",
            code=ErrorCode.INVALID_INPUT,
        )
    return permission_mode


async def authorize_role_continuation(
    request: Any,
    body: Any,
    *,
    user_id: str | None,
    conversation_store: ConversationStore,
    permission_store: PermissionStore | None,
) -> Conversation | None:
    """Resolve a copied native snapshot against its owned, stored predecessor."""
    from omnigent.factory.role_launch import (
        ROLE_CONTINUATION_SOURCE_LABEL_KEY,
        role_requires_approval,
    )
    from omnigent.runner.identity import (
        ORCHESTRATION_SOURCE_HEADER,
        RUNNER_TUNNEL_TOKEN_HEADER,
        token_bound_runner_id,
    )
    from omnigent.server.session_orchestration import require_owned_session
    from omnigent.stores.conversation_store import (
        CREATED_BY_SESSION_LABEL_KEY,
        PROJECT_IDENTITY_LABEL_KEY,
        PROJECT_IDENTITY_PENDING_LABEL_KEY,
        ROLE_APPROVAL_REQUIRED_LABEL_KEY,
    )
    from omnigent.util.reasoning_effort import EFFORT_SOURCE_LABEL_KEY

    source_id = body.labels.pop(ROLE_CONTINUATION_SOURCE_LABEL_KEY, None)
    if source_id is None:
        return None
    if permission_store is not None and user_id is not None:
        source = await asyncio.to_thread(
            require_owned_session, source_id, user_id, conversation_store, permission_store
        )
    else:
        source = await asyncio.to_thread(conversation_store.get_conversation, source_id)
    if source is None or not role_requires_approval(source.labels):
        raise OmnigentError("Role continuation source is unavailable", code=ErrorCode.NOT_FOUND)
    token = request.headers.get(RUNNER_TUNNEL_TOKEN_HEADER)
    if ORCHESTRATION_SOURCE_HEADER in request.headers or (
        token is not None
        and (not source.runner_id or token_bound_runner_id(token) != source.runner_id)
    ):
        raise OmnigentError(
            "Role continuation requires its bound runner", code=ErrorCode.FORBIDDEN
        )
    # The legacy native create has only these fields; placement is transferred later.
    if body.model_fields_set - {"agent_id", "labels", "title", "project_id", "workspace", "git"}:
        raise OmnigentError(
            "Role continuation cannot change launch settings", code=ErrorCode.INVALID_INPUT
        )
    if (
        body.agent_id != source.agent_id
        or body.project_id not in (None, source.project_id)
        or body.workspace is not None
        or body.git is not None
        or PROJECT_IDENTITY_PENDING_LABEL_KEY in source.labels
    ):
        raise OmnigentError(
            "Role continuation must retain its source", code=ErrorCode.INVALID_INPUT
        )
    for key in (
        PROJECT_IDENTITY_LABEL_KEY,
        PROJECT_IDENTITY_PENDING_LABEL_KEY,
        ROLE_APPROVAL_REQUIRED_LABEL_KEY,
        CREATED_BY_SESSION_LABEL_KEY,
        EFFORT_SOURCE_LABEL_KEY,
    ):
        if key in body.labels:
            if body.labels[key] != source.labels.get(key):
                raise OmnigentError(
                    "Role continuation labels do not match its source",
                    code=ErrorCode.INVALID_INPUT,
                )
            del body.labels[key]
    return source


def _saved_managed_repository(config: dict[str, Any]) -> str | None:
    """The project's saved repository as a managed workspace, or ``None``.

    A malformed saved value is ignored rather than failing the create, since
    config is opaque client JSON.

    :param config: The project's opaque config object.
    :returns: ``url`` or ``url#branch``, e.g. ``"https://git.example.com/team/app.git#main"``.
    """
    from omnigent.server.managed_hosts import parse_project_repository

    if "repository" not in config:
        return None
    try:
        parsed = parse_project_repository(config["repository"])
    except ValueError:
        return None
    return parsed.url if parsed.branch is None else f"{parsed.url}#{parsed.branch}"


def validate_session_model_metadata(
    *,
    model_override: str | None,
    reasoning_effort: str | None,
    harness: str | None = None,
    allow_codex_persistent: bool = False,
) -> tuple[str | None, str | None]:
    """Validate persisted model metadata shared by sessions and schedules."""
    # The persisted override reaches native CLIs as a ``--model`` argv element
    # at terminal launch, so reject shell-/flag-shaped values before any
    # session row or scheduled task row persists it.
    validated_model: str | None = None
    if model_override is not None:
        try:
            validated_model = validate_model_override(model_override)
        except ValueError as exc:
            raise OmnigentError(
                f"invalid model_override: {exc}",
                code=ErrorCode.INVALID_INPUT,
            ) from exc

    # Persisted effort reaches native CLIs as a ``--effort`` argv element at
    # terminal launch (and SDK harnesses via the spawn env). Validate against
    # the shared vocabulary before any row persists it; provider-specific
    # support is enforced downstream at launch, mirroring the multipart
    # metadata create path.
    validated_effort: str | None = None
    if reasoning_effort is not None:
        from omnigent.acp_cli_harnesses import is_acp_harness
        from omnigent.harness_aliases import canonicalize_harness

        canonical_harness = canonicalize_harness(harness) if harness is not None else None
        is_acp = is_acp_harness(harness)
        if is_acp:
            allowed: Collection[str] | None = None
        elif allow_codex_persistent and (canonical_harness or harness) == "codex-native":
            allowed = EFFORT_VALUES | {CODEX_PERSISTENT_EFFORT}
        else:
            allowed = EFFORT_VALUES
        try:
            validated_effort = validate_effort(
                reasoning_effort,
                "session metadata",
                allowed,
            )
            if validated_effort == CODEX_PERSISTENT_EFFORT and not (
                allow_codex_persistent and (canonical_harness or harness) == "codex-native"
            ):
                raise ValueError(
                    "Effort 'persistent' is only supported for codex-native sessions "
                    "on models whose Codex catalog lists it"
                )
        except ValueError as exc:
            raise OmnigentError(
                f"invalid reasoning_effort: {exc}",
                code=ErrorCode.INVALID_INPUT,
            ) from exc
    return validated_model, validated_effort


async def load_codex_native_catalog_rows(
    *,
    request: Request | None = None,
    host_id: str | None = None,
    session_id: str | None = None,
    catalog_store: HostModelCatalogCacheStore | None = None,
) -> list[dict[str, Any]]:
    """Return loaded Codex model catalog rows for a session or host, if cached/live."""
    from omnigent.server.routes._sessions.common import (
        _model_options_cache,
        _pushed_model_options_cache,
    )
    from omnigent.server.routes._sessions.helpers import (
        _host_model_options_via_registry,
        _model_options_from_wire,
    )

    if session_id:
        for cache in (_model_options_cache, _pushed_model_options_cache):
            cached = cache.get(session_id)
            if cached:
                return [row for row in cached if isinstance(row, dict)]
    store = catalog_store
    if store is None and request is not None:
        store = getattr(getattr(request, "app", None), "state", None)
        store = getattr(store, "host_model_catalog_cache_store", None)
    if store is not None and host_id:
        records = await asyncio.to_thread(store.list, [host_id])
        raw_rows = next(
            (
                record.get("models")
                for record in records
                if record.get("harness") == "codex-native"
            ),
            None,
        )
        if isinstance(raw_rows, list) and raw_rows:
            return _model_options_from_wire(raw_rows)
    if host_id:
        fallback = await _host_model_options_via_registry(host_id, "codex-native")
        if fallback:
            return [row for row in fallback if isinstance(row, dict)]
    return []


def preserve_acp_harness(
    selected_harness: str | None,
    *,
    harness_override: str | None = None,
    spec: Any | None = None,
) -> str | None:
    """Return *selected_harness*, preserving any ``acp:<slug>`` namespace."""
    if isinstance(harness_override, str) and harness_override.startswith("acp:"):
        return harness_override
    executor = getattr(spec, "executor", None)
    if executor is not None:
        cfg = getattr(executor, "config", None)
        raw = cfg.get("harness") if isinstance(cfg, Mapping) else None
        if isinstance(raw, str) and raw.startswith("acp:"):
            return raw
        exec_type = getattr(executor, "type", None)
        if isinstance(exec_type, str) and exec_type.startswith("acp:"):
            return exec_type
    return selected_harness


async def load_effort_catalog(
    *,
    catalog_store: HostModelCatalogCacheStore | None,
    host_id: str | None,
    harness: str | None,
) -> list[dict[str, Any]] | None:
    """Return cached host catalog model entries matching *harness*, if available."""
    if catalog_store is None or not host_id or not harness:
        return None
    from omnigent.harness_aliases import canonicalize_harness

    target = harness.strip()
    target_lower = target.lower()
    target_stripped = target_lower[4:] if target_lower.startswith("acp:") else target_lower
    canonical = canonicalize_harness(target)
    records = await asyncio.to_thread(catalog_store.list, [host_id])
    for row in records:
        row_harness = row.get("harness")
        if not isinstance(row_harness, str) or not row_harness.strip():
            continue
        row_lower = row_harness.strip().lower()
        row_stripped = row_lower[4:] if row_lower.startswith("acp:") else row_lower
        if (
            row_lower == target_lower
            or row_stripped == target_stripped
            or (
                not target_lower.startswith("acp:")
                and not row_lower.startswith("acp:")
                and canonical is not None
                and canonicalize_harness(row_harness) == canonical
            )
        ):
            models = row.get("models")
            if isinstance(models, list):
                return [item for item in models if isinstance(item, dict)]
    return None


def require_session_effort(
    *,
    agent_label: str | None,
    harness: str | None,
    model: str | None,
    reasoning_effort: str | None,
    effort_source: EffortSource | None,
    catalog_models: object = None,
    enforce: bool,
    allow_codex_persistent: bool = False,
) -> tuple[str | None, EffortSource | None]:
    """Validate or record session reasoning effort & source for a launch target."""
    if reasoning_effort is not None:
        return reasoning_effort, effort_source or "explicit"
    support = resolve_model_effort_support(
        harness,
        model,
        catalog_models=catalog_models,
        allow_codex_persistent=allow_codex_persistent,
    )
    if not support.requires_effort:
        return None, support.source_when_omitted
    if enforce:
        raise OmnigentError(
            missing_effort_error_message(
                agent=agent_label,
                harness=harness,
                model=model,
                supported_efforts=support.supported_efforts,
            ),
            code=ErrorCode.INVALID_INPUT,
        )
    return None, None


async def validate_codex_persistent_effort(
    *,
    effort: str | None,
    harness: str | None,
    model: str | None,
    host_id: str | None = None,
    session_id: str | None = None,
    agent_default_model: str | None = None,
    request: Request | None = None,
    catalog_store: HostModelCatalogCacheStore | None = None,
    catalog_rows: list[dict[str, Any]] | None = None,
) -> None:
    """Enforce that ``persistent`` is used only on codex-native with catalog support."""
    if effort != CODEX_PERSISTENT_EFFORT:
        return
    from omnigent.harness_aliases import canonicalize_harness

    canonical_harness = canonicalize_harness(harness) if harness is not None else None
    if (canonical_harness or harness) != "codex-native":
        raise OmnigentError(
            "reasoning_effort 'persistent' is only supported for codex-native sessions "
            "on models whose Codex catalog lists it",
            code=ErrorCode.INVALID_INPUT,
        )
    rows = catalog_rows
    if rows is None:
        rows = await load_codex_native_catalog_rows(
            request=request,
            host_id=host_id,
            session_id=session_id,
            catalog_store=catalog_store,
        )
    if not rows:
        raise OmnigentError(
            "Cannot validate reasoning_effort 'persistent': the host's Codex model catalog "
            "is not loaded yet. Sync models first.",
            code=ErrorCode.INVALID_INPUT,
        )
    effective_model = model if model is not None else agent_default_model
    if not codex_model_supports_effort(effective_model, rows, CODEX_PERSISTENT_EFFORT):
        target = (
            f"Model {effective_model!r}"
            if effective_model is not None
            else "The default Codex model"
        )
        raise OmnigentError(
            f"{target} does not support reasoning_effort 'persistent' in the Codex catalog",
            code=ErrorCode.INVALID_INPUT,
        )


def require_user_agent_visible(agent: Any, user_id: str | None) -> None:
    """404 a user agent no session uses (an install, or one whose sessions were
    deleted) for anyone but its owner.

    Mirrors the ``GET /v1/agents?scope=user`` owner filter, so an agent id
    guessed or copied from another user cannot be bound either; an unowned one
    binds for no one. Server agents pass through, and so do agents a session
    uses: those are authorized against that session instead.
    """
    # Single-user schedules store the local owner as None; installs stamp "local".
    if user_id is None and local_single_user_enabled():
        user_id = RESERVED_USER_LOCAL
    if not agent.operator_authored and agent.session_id is None and agent.created_by != user_id:
        raise OmnigentError(f"Agent not found: {agent.id!r}", code=ErrorCode.NOT_FOUND)


async def validate_session_agent(
    *,
    user_id: str | None,
    agent_id: str,
    agent_store: AgentStore,
    permission_store: PermissionStore | None,
    conversation_store: ConversationStore,
) -> Any:
    """Load a bindable agent and authorize session-scoped agent access."""
    agent = await asyncio.to_thread(agent_store.get, agent_id)
    if agent is None:
        raise OmnigentError(
            f"Agent not found: {agent_id!r}",
            code=ErrorCode.NOT_FOUND,
        )
    await _require_agent_launch_access(agent, user_id, permission_store, conversation_store)
    return agent


async def can_read_agent_defaults(
    agent: Any,
    user_id: str | None,
    permission_store: PermissionStore | None,
    conversation_store: ConversationStore | None,
) -> bool:
    """Preview a bundle's model only when the caller may launch that agent."""
    try:
        await _require_agent_launch_access(agent, user_id, permission_store, conversation_store)
    except OmnigentError as exc:
        if exc.code in {ErrorCode.NOT_FOUND, ErrorCode.FORBIDDEN, ErrorCode.UNAUTHORIZED}:
            return False
        raise
    return True


async def _require_agent_launch_access(
    agent: Any,
    user_id: str | None,
    permission_store: PermissionStore | None,
    conversation_store: ConversationStore | None,
) -> None:
    require_user_agent_visible(agent, user_id)

    # Binding a session-scoped agent into a new session shares its mutable agent
    # row, so the caller needs EDIT on the owning session. READ would let a
    # read-only collaborator run, and then change, another user's private agent.
    if agent.session_id is not None:
        # Single-user servers persist the local owner as NULL (scheduled tasks
        # store user_id=None), but session grants are keyed by the "local"
        # sentinel — the same identity POST /v1/sessions checks. Resolve None to
        # it here so a session-scoped agent authorizes, instead of tripping the
        # require_access unauthenticated guard. Multi-user servers leave None as
        # None, which still correctly 401s.
        access_user = user_id
        if access_user is None and local_single_user_enabled():
            access_user = RESERVED_USER_LOCAL
        if agent.created_by is not None and agent.created_by == access_user:
            return  # Its owner can always use it.
        if conversation_store is None:
            raise OmnigentError("Agent not found", code=ErrorCode.NOT_FOUND)
        try:
            await require_access(
                access_user,
                agent.session_id,
                LEVEL_EDIT,
                permission_store,
                conversation_store,
            )
        except OmnigentError as denied:
            if denied.code not in (ErrorCode.FORBIDDEN, ErrorCode.NOT_FOUND):
                raise
            # Forks of the owner's sessions share the row, so the lookup above
            # may pick one of several roots; EDIT on any of them is enough.
            if not await _can_edit_another_root(
                agent, access_user, permission_store, conversation_store
            ):
                raise


# ponytail: checks the first 50 roots using the agent; a caller who can edit only a
# later one is refused (forking that session still works).
_SHARED_AGENT_ROOT_SCAN = 50


async def _can_edit_another_root(
    agent: Any,
    user_id: str | None,
    permission_store: PermissionStore | None,
    conversation_store: ConversationStore,
) -> bool:
    """Whether *user_id* has EDIT on a session other than ``agent.session_id`` using it."""
    roots = await asyncio.to_thread(
        conversation_store.list_session_roots_for_agent, agent.id, _SHARED_AGENT_ROOT_SCAN
    )
    for root in roots:
        if root == agent.session_id:
            continue
        try:
            await require_access(user_id, root, LEVEL_EDIT, permission_store, conversation_store)
        except OmnigentError:
            continue
        return True
    return False


def _require_absolute_host_workspace(workspace: str | None) -> str:
    """
    Enforce the shape checks shared by every host-workspace validation.

    :param workspace: Caller-supplied workspace, or ``None``.
    :returns: The workspace, guaranteed present and absolute.
    :raises OmnigentError: ``INVALID_INPUT`` when the workspace is
        missing or not an absolute path.
    """
    if workspace is None:
        raise OmnigentError(
            "workspace required when host_id is set",
            code=ErrorCode.INVALID_INPUT,
        )
    from omnigent.server.routes._workspace_validation import _is_windows_absolute_path

    if not workspace.startswith("/") and not _is_windows_absolute_path(workspace):
        raise OmnigentError(
            "workspace must be an absolute path starting with /",
            code=ErrorCode.INVALID_INPUT,
        )
    return workspace


async def _authorize_host_for_workspace(
    *,
    user_id: str | None,
    host_id: str,
    host_store: Any | None,
    host_registry: Any,
) -> str | None:
    """
    Authorize host ownership and classify a wrong-replica landing.

    Ownership runs FIRST — before any agent-spec load or the
    ``host.stat`` round-trip the caller performs next. A non-owner must
    be rejected (403/404 via the shared ``resolve_host_owner``) before
    we touch the host or even read the agent bundle (cross-user host
    probe).

    :param user_id: Authenticated caller, or ``None`` when auth is off.
    :param host_id: Target host id.
    :param host_store: Persistent host registrations; ``None`` skips
        the ownership check (minimal test wirings).
    :param host_registry: Live host tunnels on this replica.
    :returns: The host's display name for error messages, or ``None``.
    :raises WrongReplicaError: When the host is live but its tunnel is on
        another replica.
    """
    from omnigent.server.routes._host_launch import resolve_host_owner

    if host_store is None:
        return None
    host = await asyncio.to_thread(
        resolve_host_owner,
        user_id=user_id,
        host_id=host_id,
        host_store=host_store,
    )
    # Wrong-replica classification, same as the /v1/hosts/* endpoints and
    # RunnerRouter: validate_workspace does a local host_registry miss
    # → "host is offline" (invalid_input), which the client can't recover
    # from. If the host is live per the store but its tunnel isn't on this
    # replica, the create landed on the wrong replica — surface WRONG_REPLICA
    # naming the slice key that re-addresses it. A genuinely offline host
    # falls through to the invalid_input case. Both are 400; the distinct
    # code, not the status, is what tells the client to re-address rather
    # than give up. Safe to raise here: workspace validation runs BEFORE
    # create_conversation, so no orphan row is left.
    if host_registry is not None and host_registry.get(host_id) is None and host_is_live(host):
        raise WrongReplicaError(
            f"host {host.name or host_id!r} is on another replica", host_id=host_id
        )
    return host.name


async def _canonical_workspace_or_invalid_input(
    *,
    host_registry: Any,
    host_id: str,
    workspace: str,
    spec_cwd: str | None,
    host_name: str | None,
) -> str:
    """Run the seven-step validation, mapping failures to ``INVALID_INPUT``."""
    from omnigent.server.routes._workspace_validation import (
        WorkspaceValidationError,
        validate_workspace,
    )

    try:
        return await validate_workspace(
            host_registry=host_registry,
            host_id=host_id,
            workspace=workspace,
            spec_cwd=spec_cwd,
            host_name_for_errors=host_name,
        )
    except WorkspaceValidationError as exc:
        raise OmnigentError(
            exc.message,
            code=ErrorCode.INVALID_INPUT,
        ) from exc


async def validate_existing_host_workspace(
    *,
    user_id: str | None,
    host_id: str,
    workspace: str | None,
    agent: Any,
    agent_cache: AgentCache | None,
    host_store: Any | None,
    host_registry: Any | None,
) -> str:
    """Validate a connected-host workspace against the agent's os_env boundary."""
    workspace = _require_absolute_host_workspace(workspace)
    if agent_cache is None:
        # Should never happen in production — the route factory always wires
        # an agent cache. Fail loud rather than silently skipping validation,
        # which would let bad workspaces through.
        raise OmnigentError(
            "workspace validation requires an agent cache",
            code=ErrorCode.INTERNAL_ERROR,
        )
    if host_registry is None:
        raise OmnigentError(
            "host registry is not configured on this server",
            code=ErrorCode.INTERNAL_ERROR,
        )

    host_name = await _authorize_host_for_workspace(
        user_id=user_id,
        host_id=host_id,
        host_store=host_store,
        host_registry=host_registry,
    )

    # Read the agent's os_env.cwd — None when the spec has no os_env block
    # (headless agents). Headless agents have no filesystem access at all but
    # still get launched on hosts for sessions that don't need it; treat their
    # cwd as relative-equivalent so the boundary is unrestricted.
    spec_cwd: str | None = None
    if agent.bundle_location is not None:
        try:
            loaded = await asyncio.to_thread(
                agent_cache.load,
                agent.id,
                agent.bundle_location,
                expand_env=agent.operator_authored,
            )
            os_env = getattr(loaded.spec, "os_env", None)
            spec_cwd = getattr(os_env, "cwd", None) if os_env is not None else None
        except Exception as exc:
            _logger.exception("Failed to load agent spec for workspace validation")
            raise OmnigentError(
                f"failed to load agent spec: {exc}",
                code=ErrorCode.INTERNAL_ERROR,
            ) from exc

    return await _canonical_workspace_or_invalid_input(
        host_registry=host_registry,
        host_id=host_id,
        workspace=workspace,
        spec_cwd=spec_cwd,
        host_name=host_name,
    )


async def validate_uploaded_bundle_host_workspace(
    *,
    user_id: str | None,
    host_id: str,
    workspace: str | None,
    spec_cwd: str | None,
    host_store: Any | None,
    host_registry: Any | None,
) -> str:
    """
    Validate a connected-host workspace for a bundle-upload create.

    The multipart ``POST /v1/sessions`` form carries the agent spec in
    the request itself, so — unlike
    :func:`validate_existing_host_workspace` — there is no registered
    agent row or cache entry to load the boundary from; the caller
    passes the freshly parsed spec's ``os_env.cwd`` directly. Shares
    every other check (shape, ownership-before-host-contact,
    wrong-replica classification, the seven-step host validation) so
    the two create forms cannot drift.

    :param user_id: Authenticated caller, or ``None`` when auth is off.
    :param host_id: Caller-supplied external host id.
    :param workspace: Caller-supplied absolute path on the host.
    :param spec_cwd: ``os_env.cwd`` from the uploaded bundle's spec,
        or ``None`` when the spec has no os_env block.
    :param host_store: Persistent host registrations.
    :param host_registry: Live host tunnels on this replica.
    :returns: The canonical workspace path to persist on the session
        row.
    :raises OmnigentError: On any validation failure; ``INTERNAL_ERROR``
        when the server has no host registry.
    """
    workspace = _require_absolute_host_workspace(workspace)
    if host_registry is None:
        raise OmnigentError(
            "host registry is not configured on this server",
            code=ErrorCode.INTERNAL_ERROR,
        )
    host_name = await _authorize_host_for_workspace(
        user_id=user_id,
        host_id=host_id,
        host_store=host_store,
        host_registry=host_registry,
    )
    return await _canonical_workspace_or_invalid_input(
        host_registry=host_registry,
        host_id=host_id,
        workspace=workspace,
        spec_cwd=spec_cwd,
        host_name=host_name,
    )
