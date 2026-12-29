"""FastAPI application — main entry point for the omnigent server."""

import asyncio
import hashlib
import json
import logging
import mimetypes
import os
import re
import tarfile
import time
import uuid
import weakref
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import AbstractContextManager, asynccontextmanager, nullcontext, suppress
from dataclasses import dataclass
from functools import partial
from importlib import import_module
from itertools import batched, groupby
from pathlib import Path
from threading import Event
from typing import TYPE_CHECKING, Any, Literal, Protocol

import httpx
import yaml
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy.exc import DBAPIError, StatementError
from sqlalchemy.orm import Session
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.gzip import GZipMiddleware
from starlette.responses import Response
from starlette.routing import Match, Mount, Route
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from omnigent._platform import resolve_repo_symlink
from omnigent.cli_auth import OMNIGENT_SLICE_KEY_HEADER
from omnigent.db.account_authority import account_authority_scope
from omnigent.db.db_models import (
    InvalidUuidError,
    SqlConversation,
    current_workspace_id,
    workspace_scope,
)
from omnigent.db.envelope import EnvelopeCipherUnavailableError, EnvelopeDecodeError
from omnigent.debug_logging import (
    add_audit_attrs,
    audit_event_logger,
    current_request_audit_attrs,
    debug_event,
    debug_sink_enabled,
    reset_request_audit_attrs,
    runner_log_scope,
    set_current_request_id,
    set_current_runner_id,
    set_current_session_id,
    set_current_user_id,
)
from omnigent.errors import (
    ErrorCategory,
    ErrorCode,
    ErrorImpact,
    ErrorPhase,
    OmnigentError,
    WrongReplicaError,
    is_cancelled_rpc_error,
    is_permission_denied_rpc_error,
)
from omnigent.extensions import ExtensionPluginState
from omnigent.extensions.assets import (
    ResolvedBundle,
    build_asset_index,
    parse_dev_bundle_overrides,
)
from omnigent.extensions.registry import plugin_state as load_extension_plugin_state
from omnigent.factory import module as factory_module
from omnigent.factory.access import FactoryAccess
from omnigent.factory.instructions import FactoryInstructionsProvider
from omnigent.factory.notifications import FactoryNotifications, TurnActor
from omnigent.factory.runtime import FactoryRuntime
from omnigent.factory.session_ids import UUID_SESSION_IDS
from omnigent.factory.share_provider import SqlProjectShareProvider
from omnigent.factory.sharing_policy import SharingPolicyProvider
from omnigent.factory.tools import FactoryTools
from omnigent.harness_plugins import (
    NativeHarnessProvider,
    native_provider_for_key,
)
from omnigent.host.launch_audit import request_client_audit_attributes
from omnigent.resources import examples as _examples_resources
from omnigent.resources import proactive as _proactive_resources
from omnigent.runtime import (
    get_terminal_registry,
    pending_elicitations,
    set_harness_process_manager,
    set_runner_direct_attach_resolver,
    set_runner_router,
    set_runner_ws_factory,
)
from omnigent.runtime.agent_cache import AgentCache
from omnigent.runtime.harnesses.process_manager import HarnessProcessManager
from omnigent.server import (
    managed_host_keepalive,
    session_journal,
    session_live_state,
    session_pull_requests,
    shutdown_state,
    spaces,
    workflows,
)
from omnigent.server.attachment_archive_cleanup import AttachmentArchiveCleanup
from omnigent.server.auth import (
    LEVEL_OWNER,
    RESERVED_USER_LOCAL,
    AdminViewMiddleware,
    AuthProvider,
    SharingMode,
    auth_mode,
    authentication_requires_identity,
)
from omnigent.server.background_session_titles import (
    BackgroundSessionTitleCoordinator,
    RunnerBackgroundTitleGenerator,
)
from omnigent.server.background_session_titles import (
    install_coordinator as install_background_title_coordinator,
)
from omnigent.server.browser_approval import browser_approval_supported
from omnigent.server.custom_agents_store import CustomAgentsStore
from omnigent.server.disconnect_evidence import DisconnectEvidence, drop_attributes
from omnigent.server.feature_flags import (
    DeploymentGate,
    Feature,
    FeatureFlags,
    deployment_gate_enabled,
    factory_enabled,
    harness_install_enabled,
    resolve_feature_flags,
)
from omnigent.server.managed_hosts import ManagedSandboxDeployment
from omnigent.server.managed_sandbox_reaper import ManagedSandboxReaper
from omnigent.server.mcp_gateway import McpGatewayBackend
from omnigent.server.mcp_pool import ServerMcpPool
from omnigent.server.openapi_request_bodies import (
    SESSION_CREATE_BODY_MODELS,
    register_component_models,
)
from omnigent.server.openapi_stream_events import install_stream_event_schemas
from omnigent.server.performance_metrics import (
    ServerMetricsOtelPublisher,
    ServerPerformanceMetrics,
    publish_server_metrics_periodically,
    redact_artifact_token,
    set_request_duration_for_access_log,
    set_request_id_for_access_log,
    set_request_session_id_for_access_log,
    set_request_user_agent_for_access_log,
)
from omnigent.server.permissions import ProjectSessionAccessMiddleware, session_owner_id
from omnigent.server.preference_requests import DEFAULT_PREFERENCE_POLICY, PreferencePolicy
from omnigent.server.proactive_agent import PROACTIVE_AGENT_NAME, ProactiveProvisioner
from omnigent.server.routes._auth_helpers import require_user
from omnigent.server.routes._content_type import require_json_content_type
from omnigent.server.routes._host_launch import routed_slice_key
from omnigent.server.routes.agent_controls import create_agent_controls_router
from omnigent.server.routes.artifacts import set_local_artifact_browser_cookie
from omnigent.server.routes.builtin_agents import create_builtin_agents_router
from omnigent.server.routes.calling_defaults import (
    create_calling_defaults_router,
    run_host_catalog_refresh,
)
from omnigent.server.routes.comments import create_comments_router
from omnigent.server.routes.custom_agents import create_custom_agents_router
from omnigent.server.routes.default_policies import create_default_policies_router
from omnigent.server.routes.dictation import create_dictation_router
from omnigent.server.routes.extension_assets import create_extension_assets_router
from omnigent.server.routes.extensions import create_extensions_router
from omnigent.server.routes.global_instructions import create_global_instructions_router
from omnigent.server.routes.harnesses import create_harnesses_router
from omnigent.server.routes.imports import create_imports_router
from omnigent.server.routes.inbox_items import create_inbox_items_router
from omnigent.server.routes.memory import create_memory_router
from omnigent.server.routes.model_connections import create_model_connections_router
from omnigent.server.routes.permission_reviewer import create_permission_reviewer_router
from omnigent.server.routes.policy_registry import create_policy_registry_router
from omnigent.server.routes.preferences import create_preferences_router
from omnigent.server.routes.proactive_agent_admin import create_proactive_agent_admin_router
from omnigent.server.routes.proactive_agent_settings import (
    create_proactive_agent_settings_router,
)
from omnigent.server.routes.project_collaboration import (
    create_project_collaboration_router,
)
from omnigent.server.routes.project_entries import create_project_entries_router
from omnigent.server.routes.project_host_roots import create_project_host_roots_router
from omnigent.server.routes.project_settings import create_project_settings_router
from omnigent.server.routes.projects import create_projects_router
from omnigent.server.routes.runner_tunnel import create_runner_tunnel_router
from omnigent.server.routes.scheduled_task_permissions import scheduled_task_sharing_supported
from omnigent.server.routes.scheduled_tasks import create_scheduled_tasks_router
from omnigent.server.routes.session_archive import create_session_archive_router
from omnigent.server.routes.session_mcp_servers import create_session_mcp_servers_router
from omnigent.server.routes.session_policies import create_session_policies_router
from omnigent.server.routes.sessions import (
    CLIENT_SESSION_EVENT_TYPES,
    SessionLiveness,
    announce_hosts_changed,
    create_sessions_router,
    set_relay_host_offline_probe,
    set_server_host_registry,
    set_server_runner_router,
)
from omnigent.server.routes.sharing import create_sharing_router
from omnigent.server.routes.space_permissions import stores_space_grants
from omnigent.server.routes.terminal_attach import create_terminal_attach_router
from omnigent.server.routes.usage import create_usage_router
from omnigent.server.routes.user_settings import create_user_settings_router
from omnigent.server.routes.voice_input import create_voice_input_router
from omnigent.server.routes.workflow_permissions import stores_workflow_grants
from omnigent.server.runner_session_init import (
    TRANSIENT_REJECTION_STATUSES,
    RunnerSessionInitializer,
    is_session_agent_removed,
    runner_archive_states_for_conversation,
    runner_response_error_body,
)
from omnigent.server.scheduled import ScheduledTaskScheduler
from omnigent.server.scheduled.config import ScheduledTaskSchedulerConfig
from omnigent.server.scheduled.dispatch_scheduler import (
    PersistentTaskScheduler,
    ScheduledTaskDispatchHooks,
)
from omnigent.server.schemas import (
    CurrentUserResponse,
    UserPreferenceNamespace,
    UserPreferenceNamespacePatchRequest,
    UserPreferencesEnvelope,
)
from omnigent.server.seeded_agents import (
    SEEDED_AGENTS_ENV,
    seeded_agent_allowed,
    seeded_agent_allowlist,
)
from omnigent.server.server_config import (
    RESTRICT_TO_AGENT_NAMES_KEY,
    PickerCuration,
)
from omnigent.server.session_auto_archive import SessionAutoArchive
from omnigent.server.session_collab import session_peer_enabled
from omnigent.server.session_instructions import register_session_instructions_provider
from omnigent.server.session_retention import SessionRetention
from omnigent.server.telemetry_settings import TelemetryStatus
from omnigent.server.user_preferences_store import (
    USER_PREFERENCE_NAMESPACES,
    USER_PREFERENCES_MAX_BYTES,
    AttentionDigestNotFoundError,
    KeepWarmIdentity,
    SqlAlchemyUserPreferencesStore,
    TerminalKeyboardConflictError,
    UsageBoardBandsConflictError,
    UserPreferencesUserNotFoundError,
    UserPreferencesValidationError,
    read_keep_warm_settings,
    touch_runner_log_warning_dismissals,
)
from omnigent.server.ws_origin import WebSocketOriginMiddleware
from omnigent.spaces.access import PermissionStoreSpaceAccess, SpaceAccess
from omnigent.spaces.accounts import DeletedAccountSpaces
from omnigent.stores import (
    AgentStore,
    ArtifactStore,
    ConversationStore,
    FileStore,
)
from omnigent.stores.comment_store import CommentStore
from omnigent.stores.conversation_store import (
    ConversationNotFoundError,
    SessionActivity,
    SessionConnectivity,
    runner_seen_is_fresh,
)
from omnigent.stores.conversation_store.search_index import SessionSearchRefresher
from omnigent.stores.global_instructions_store import GlobalInstructionsStore
from omnigent.stores.host_model_catalog_cache_store import HostModelCatalogCacheStore
from omnigent.stores.host_store import HostStore
from omnigent.stores.inbox_item_store import InboxItemStore
from omnigent.stores.memory_store import MemoryStore
from omnigent.stores.peer_message_store import PeerMessageStore
from omnigent.stores.permission_store import PermissionStore
from omnigent.stores.policy_store import PolicyStore
from omnigent.stores.preference_store import PreferenceStore
from omnigent.stores.proactive_agent_settings_store import ProactiveAgentSettingsStore
from omnigent.stores.project_host_binding_store import ProjectHostBindingStore
from omnigent.stores.project_repository_store import ProjectRepositoryStore
from omnigent.stores.project_store import ProjectStore
from omnigent.stores.project_store.access import (
    DefaultProjectAccessProvider,
    ProjectAccessProvider,
)
from omnigent.stores.scheduled_task_store import ScheduledTaskStore
from omnigent.stores.scheduled_task_store.dispatch import ScheduledTaskDispatchStore
from omnigent.stores.space_store import SpaceStore
from omnigent.stores.user_settings_store import (
    open_user_settings_store,
    session_owner_title_instructions,
)
from omnigent.tools.builtins.session_message import SESSION_MESSAGE_MAX_CHARS
from omnigent.util.event_loop_watchdog import monitor_event_loop

if TYPE_CHECKING:
    from omnigent.entities import Agent, Conversation
    from omnigent.inner.native_attachments import FilesystemAttachmentPolicy
    from omnigent.onboarding.acp_auth import AcpAgentEntry

_logger = logging.getLogger(__name__)

_RECONNECT_BINDING_BATCH_SIZE = 128
_HOST_HOLD_SNAPSHOT_BATCH_SIZE = 128


@dataclass(frozen=True)
class _HostOfflineHold:
    """The outcome and turn ownership captured across one host-offline wait."""

    outcome: str
    mid_turn_sessions: frozenset[str]
    session_owners: dict[str, tuple[object, int, str | None, str | None]]


class SmartRoutingSourcesInfo(BaseModel):
    external: bool
    oss: bool


class BrandingLogosInfo(BaseModel):
    main: str | None
    loading: str | None
    favicon: str | None


class BrandingInfo(BaseModel):
    app_name: str | None
    heading: str | None
    logos: BrandingLogosInfo
    powered_by: bool


class PickerInfo(BaseModel):
    """How a deployment curates what the New Chat picker shows.

    Display only: it narrows the picker, never what exists. Every agent stays
    seeded, forkable and reachable through the API.

    :param restrict_to_agent_names: Names the picker may offer; empty means
        the full roster.
    :param default_agent_name: Name a fresh New Chat starts on, or ``None``.
        A user's remembered pick wins over it.
    """

    restrict_to_agent_names: list[str] = []
    default_agent_name: str | None = None


class FilesystemAttachmentsInfo(BaseModel):
    """Which uploads native sessions receive as files, for client-side checks."""

    extensions: list[str]
    all_types: bool


class ServerInfoResponse(BaseModel):
    factory_available: bool = False
    factory_ticket_cleanup: bool = True
    accounts_enabled: bool
    browser_approval_available: bool
    push_credentials_required: bool
    telemetry: TelemetryStatus
    browser_annotations_available: bool = False
    api_keys_available: bool = False
    connected_apps_available: bool = False
    single_user: bool
    login_url: str | None
    needs_setup: bool
    databricks_features: bool
    managed_sandboxes_enabled: bool
    factory_ticket_events_newest_first: bool = False
    durable_initial_input: bool = False
    ticket_activity_push: bool = False
    sandbox_provider: str | None
    sandbox_providers: list[str]
    # UI-relevant capability flags per launchable provider, e.g.
    # ``{"agent_sandbox": {"multi_repo": true}}``. The web branches on these
    # (multi-repo picker vs single). Providers absent from the map default off.
    sandbox_provider_capabilities: dict[str, dict[str, bool]] = {}
    # What each launchable provider's unattended runs need from their owner, e.g.
    # ``{"agent_sandbox": "Keep your laptop signed in."}``. The automation form
    # shows the run target's notice. Providers without one are absent.
    sandbox_provider_automation_notices: dict[str, str] = {}
    enabled_connections: list[str]
    sharing_mode: Literal["on", "read_only", "restricted_read_only", "off"]
    public_sharing_enabled: bool
    public_sharing_max_level: Literal["read", "edit"] = "read"
    sibling_session_destinations: Literal[
        "current_host", "current_host_or_new_sandbox", "any_host"
    ] = "any_host"
    server_version: str
    smart_routing_enabled: bool
    smart_routing_sources: SmartRoutingSourcesInfo
    features: dict[str, bool]
    harness_install_enabled: bool
    installable_harnesses: list[str]
    # Whether the scheduled-tasks routes are mounted and enabled for this caller.
    automations_enabled: bool = False
    # Whether agents can post to this caller's Inbox (``/v1/inbox/items``).
    inbox_items_available: bool = False
    # Whether ``POST /v1/inbox/items/mark-read`` marks unread items read in bounded
    # batches; a caller repeats it with the returned cursor until that is null.
    inbox_mark_all_read: bool = False
    # Whether the deployment offers the proactive agent to this caller; each
    # user's own on/off state is at ``GET /v1/proactive-agent/settings``.
    proactive_agent_available: bool = False
    dictation_available: bool
    dictation_punctuation_available: bool
    # Scheduled tasks accept the optional random-worktree base ref.
    scheduled_task_worktrees: bool = True
    # Scheduled tasks accept ``notifications``; older servers reject the field.
    scheduled_task_notifications: bool = True
    # The archive PATCH accepts ``delete_worktree``; older servers reject it.
    archive_worktree_cleanup: bool = True
    # The Usage board module may run here (server config ``usage.enabled``);
    # absent on older servers, which clients read as off.
    usage_board_enabled: bool = False
    task_board_enabled: bool = False
    task_board_native_attention_enabled: bool = False
    task_board_digest_contract: int = 0
    attention_hub_enabled: bool = False
    worktree_status: bool = True
    # GET /v1/sessions accepts ``search_scope``; older servers ignore it.
    session_search_scope: bool = True
    # PATCH stores the ``omnigent.muted`` label per viewer; older servers would
    # store it as an ordinary label every collaborator sees.
    session_mute: bool = True
    # POST /v1/sessions stores an ``omnigent.muted`` label the same way; older
    # servers would create the session unmuted, with a stray label.
    session_create_mute: bool = True
    # GET /v1/sessions/projects reports ``config.muted``; older servers drop it,
    # so a saved project mute would never read back.
    project_mute: bool = True
    # GET /v1/sessions applies ``include_archived`` to ``visibility=mine`` and
    # ``shared``; older servers drop archived rows there.
    session_list_scoped_archives: bool = True
    # Scheduled tasks accept ``session_mode`` and ``session_id``; older servers
    # reject them.
    scheduled_task_session_modes: bool = True
    scheduled_task_run_placement: bool = True
    # Explicit null timezone requests the owner's recorded default; omission stays UTC.
    scheduled_task_default_timezone: bool = True
    # Scheduled tasks accept ``source_session_id``: each run starts from a copy
    # of a session. Older servers reject it.
    scheduled_task_source_sessions: bool = True
    # Scheduled tasks accept ``mcp_services``; older servers reject it.
    scheduled_task_mcp_services: bool = True
    # Scheduled tasks accept ``workflow_id`` and ``workflow_details`` and write the prompt
    # that runs the saved workflow; older servers reject them.
    scheduled_task_workflow_id: bool = True
    # Connected hosts and continued sandbox sessions accept ten-minute schedules.
    scheduled_task_subhour: bool = True
    # A sandbox that starts a new session each run also accepts ten-minute schedules;
    # older servers require an hour.
    scheduled_task_subhour_new_sandbox: bool = True
    # Scheduled tasks accept an explicit ``COUNT=1`` rule that fires once, such as
    # a reminder, and ``first_run_at``. Needs the database scheduler and the
    # ``one_time_automations`` release feature; absent on older servers.
    scheduled_task_one_time: bool = False
    # Scheduled-task runs drop a trigger prompt's ``<!-- omnigent-trigger ... -->`` header
    # before dispatch; older servers would send it to the model.
    scheduled_task_trigger_headers: bool = True
    # ``POST /v1/sessions/{id}/timers`` saves sys_timer_set timers as scheduled tasks,
    # which needs the database scheduler; absent on older servers.
    session_timers: bool = False
    # A ``/loop`` timer replaces the running loop in its session and
    # ``DELETE /v1/sessions/{id}/timers?origin=loop`` stops it; absent on older servers.
    session_loops: bool = False
    session_loop_creation: bool = False
    automation_trigger_poll_minutes: int = 10
    # Longest session message this server delivers; older servers omit it and
    # deliver at most 8,000 characters.
    session_message_max_chars: int = SESSION_MESSAGE_MAX_CHARS
    # Scheduled permissions use the selected native harness's vocabulary.
    scheduled_task_harness_settings: bool = True
    # Session creates accept ``permission_mode``; older servers ignore it.
    session_create_permission_modes: bool = True
    # Session creates accept ``workflow_id``; older servers ignore it.
    session_create_workflow_id: bool = True
    # Session creates accept ``require_work_type``; older servers ignore it.
    session_create_require_work_type: bool = True
    scripted_sessions: bool = False
    # Scheduled tasks accept explicit modes that skip approval; servers that omit
    # this may reject them, so clients hide those modes.
    scheduled_task_approval_skipping_modes: bool = True
    scheduled_task_sandbox_workspaces: bool = True
    # Owner-private families and reuse of the source session's sandbox.
    sibling_sessions: bool = False
    session_nest_moves: bool = False
    # Uploaded-agent sessions accept repository lists and worktree options.
    session_bundle_workspaces: bool = True
    # A managed create or fork accepts ``host_id`` naming its new sandbox host;
    # older servers reject it.
    request_managed_sandbox_host_id: bool = True
    # A managed fork accepts ``workspaces``; older servers reject the field.
    session_fork_workspaces: bool = True
    # A multipart create's metadata accepts ``model_override``; older servers
    # reject it.
    session_bundle_model_override: bool = True
    # POST /v1/sessions/{id}/managed-host moves a session onto a new sandbox;
    # absent on older servers, which clients treat as unsupported.
    move_to_managed_sandbox: bool = False
    # User agents (`omnigent agent add`, GET /v1/agents?scope=user); absent on
    # older servers, which clients treat as unsupported.
    agent_install: bool = False
    # GET /v1/agents/{id}; absent on older servers, which clients treat as unsupported.
    agent_detail: bool = False
    # Owner configuration reads and conditional PATCH updates.
    agent_config_edit: bool = False
    # Client event types POST /v1/sessions/{id}/events accepts; empty on older servers.
    session_event_types: list[str] = []
    # A claude-sdk ``clear`` continues in a new session; older servers only clear native
    # sessions, so clients treat absent as unsupported.
    session_claude_sdk_clear: bool = False
    # Declining a non-blocking Codex question card leaves the turn running; older
    # servers interrupt Codex, so the forwarder keeps those questions in the terminal.
    codex_nonblocking_decline: bool = False
    # POST /v1/sessions/{id}/rewind and GET .../items?type=; absent on older servers,
    # which clients treat as unsupported.
    session_rewind: bool = False
    # GET/DELETE /v1/sessions/{id}/pull-requests and SessionListItem.pull_request;
    # absent on older servers, which clients treat as unsupported.
    session_pull_requests: bool = False
    # GET/POST /v1/sessions/{id}/journal and session.journal.appended; absent on
    # older servers, which clients treat as unsupported.
    session_journal: bool = False
    # /v1/workflows, the caller's saved workflows; absent on older servers, which
    # clients treat as unsupported.
    workflows: bool = False
    # Workflows can be shared through ``/v1/workflows/{id}/permissions``, and
    # ``GET /v1/workflows/shared`` lists those shared with the caller: needs
    # ``workflows`` and a store that keeps workflow grants.
    workflow_sharing: bool = False
    # /v1/spaces, with the ``spaces`` feature and a space store; absent on older
    # servers, which clients treat as unsupported.
    spaces: bool = False
    # Spaces can be shared through ``/v1/spaces/{id}/permissions``: needs
    # ``spaces`` and a store that keeps space grants.
    space_sharing: bool = False
    # POST /v1/spaces/{id}/copy makes a copy; needs ``spaces``. Absent on older servers,
    # which clients treat as unsupported.
    space_copy: bool = False
    # Spaces can be shared "Can use as template" and made from under New space
    # (/v1/spaces/templates, /v1/spaces/{id}/from-template): needs ``space_sharing``.
    # Absent on older servers, which clients treat as unsupported.
    space_templates: bool = False
    # Share modes and template links; absent on older servers, which offer neither.
    space_template_links: bool = False
    # The server can list the spaces shared with a viewer; without it, "Shared with you"
    # holds the spaces the viewer has opened. Absent on older servers (clients treat it as
    # listing).
    space_shared_listing: bool = True
    # The server keeps a space's build description and reports unbuilt spaces as drafts
    # (``draft`` on a space). Absent on older servers, where a client keeps its old cleanup.
    space_drafts: bool = False
    # The server can have spaces shared with the caller at all (Shared with you); absent on
    # older servers, where space_sharing says it.
    space_shared_list: bool = False
    # GET/PUT /v1/settings/session-title-instructions; absent on older servers,
    # which clients treat as unsupported.
    session_title_instructions: bool = False
    admin_view: bool = False
    # Session comments accept and preserve immutable PR coordinates.
    comment_anchor_metadata: bool = True
    # Absent on older servers, which clients treat as the default extensions.
    filesystem_attachments: FilesystemAttachmentsInfo | None = None
    # Scheduled tasks accept ``project_id``; older servers reject it.
    scheduled_task_projects: bool = False
    # Bounded latest-failure feed for the Inbox.
    scheduled_task_inbox: bool = False
    # Grants can be added through ``/v1/scheduled-tasks/{id}/permissions``: needs
    # ``automations_v2`` and a store that keeps them. Listing and removing need only the
    # store, through the API; the automation pages need the flag.
    scheduled_task_sharing: bool = False
    # ``GET /v1/scheduled-tasks/shared`` lists the automations shared with the caller,
    # under the same conditions as ``scheduled_task_sharing``. Older servers that
    # advertise sharing lack the route.
    scheduled_task_shared_with_me: bool = False
    # ``GET /v1/scheduled-tasks/{id}/run-pull-requests``, the PRs of each run, served
    # beside ``session_pull_requests``. Older servers that store session PRs lack it.
    scheduled_task_run_pull_requests: bool = False
    # ``POST /v1/scheduled-tasks/{id}/clone`` copies an automation under a new ID, on
    # the database scheduler (``automations_v2``) only; absent on older servers.
    scheduled_task_clone: bool = False
    # Scheduled tasks accept ``max_retries`` above 0. Needs the database scheduler and
    # the ``automation_retries`` release feature; absent on older servers.
    scheduled_task_retries: bool = False
    # The ``overlap_mode`` values scheduled tasks accept; more than ``allow`` needs the
    # ``automation_overlap_mode`` release feature. Empty on older servers.
    scheduled_task_overlap_modes: list[str] = Field(default_factory=list)
    # Session PATCH and project create check the agent tool's calling session;
    # absent on older servers, where moves must not run.
    session_move_source_checks: bool = False
    session_settings_source_checks: bool = False
    # Every other agent-tool organizing write checks it too: session title, pin
    # and archive, and project rename, icon and delete.
    session_organize_source_checks: bool = False
    # Sub-agent archives check runner ownership and route through inherited hosts;
    # runner tools require this capability before archiving a sub-agent.
    session_archive_runner_checks: bool = False
    # An agent's create that names a project other than its source's project makes a
    # standalone session; older servers refuse it while sibling sessions are on.
    sibling_other_project_standalone: bool = False
    # ``/v1/memory`` is mounted and enabled; the runner offers the memory_* tools only then.
    memory: bool = False
    branding: BrandingInfo
    # Attachment size limits the web client enforces before uploading (bytes;
    # ``None`` = unlimited). Deployment settings plus the fixed inline caps;
    # see :func:`omnigent.server.server_config.attachment_limits`.
    attachment_limits: dict[str, int | None]
    # Server routes oversized inline attachments to filesystem delivery and
    # exposes the admin attachment-limit setting on ``/v1/sharing``.
    attachment_oversize_to_filesystem: bool = False
    session_archive_available: bool = False
    picker: PickerInfo = PickerInfo()


def _resolve_extension_state(
    provided: ExtensionPluginState | None,
) -> ExtensionPluginState:
    """Resolve extensions without allowing catalog discovery to stop the server."""
    if provided is not None:
        return provided
    try:
        return load_extension_plugin_state()
    # Distribution metadata is an external installation boundary. Preserve the
    # rest of the server if global discovery itself fails before per-plugin
    # failure isolation can apply.
    except Exception as exc:
        _logger.warning("could not discover installed extensions (%s)", exc, exc_info=True)
        return ExtensionPluginState(manifests=(), load_errors={"registry": str(exc)})


def _resolve_extension_assets(
    state: ExtensionPluginState,
) -> tuple[dict[str, ResolvedBundle], dict[str, str]]:
    """Resolve bundle snapshots without allowing asset failures to stop the server."""
    try:
        overrides = None
        raw_overrides = os.environ.get("OMNIGENT_EXTENSION_DEV_BUNDLES", "").strip()
        if raw_overrides:
            overrides = parse_dev_bundle_overrides(raw_overrides)
            _logger.warning(
                "using development extension bundle overrides for: %s",
                ", ".join(sorted(overrides)),
            )
        return build_asset_index(state, overrides=overrides)
    except Exception as exc:
        _logger.warning("could not build extension asset index (%s)", exc, exc_info=True)
        return {}, {"registry": str(exc)}


def _server_version() -> str:
    """Return the server version exposed to clients.

    Reads :data:`omnigent.version.VERSION`, the single source of truth shared
    with the CLI and the host/runner hello frames.
    """
    from omnigent.version import VERSION

    return VERSION


def peer_reach_activation_ready(
    *,
    deployment_opt_in: bool,
    all_replicas_verified: bool,
    legacy_inventory_complete: bool,
    unresolved_legacy: int = 0,
) -> bool:
    """Return whether the peer-reach rollout has explicit fail-closed proof.

    The caller supplies evidence gathered by deployment tooling. This helper
    performs no inventory or live probing; activation stays off until the
    operator opts in after every replica is verified and legacy work is settled.
    """
    return (
        deployment_opt_in
        and all_replicas_verified
        and legacy_inventory_complete
        and unresolved_legacy == 0
    )


def peer_reach_write_allowed(value: Any, *, ready: bool) -> bool:
    """Return whether a preference patch may introduce reach selectors."""
    return ready or not (
        isinstance(value, dict) and {"childPeerReach", "crossTreeInitiator"}.intersection(value)
    )


def _register_web_mimetypes() -> None:
    """Pin Content-Type for web UI assets regardless of the OS MIME registry.

    Starlette's ``StaticFiles`` derives ``Content-Type`` from
    ``mimetypes.guess_type``. On Windows that consults the registry, where
    ``.js`` is frequently mapped to ``text/plain`` — so the browser refuses to
    execute the SPA's ES modules ("Loading module … was blocked because of a
    disallowed MIME type"). Registering the web types explicitly makes the
    bundled UI serve correctly on every platform and removes the dependency on
    a machine's registry configuration.
    """
    for ext, ctype in (
        (".js", "text/javascript"),
        (".mjs", "text/javascript"),
        (".css", "text/css"),
        (".json", "application/json"),
        (".map", "application/json"),
        (".wasm", "application/wasm"),
        (".svg", "image/svg+xml"),
    ):
        mimetypes.add_type(ctype, ext)


_register_web_mimetypes()

# Default: the SPA bundled into the installed wheel's package data. A deploy
# that ships the SPA outside the wheel (e.g. as loose files in the app source
# tree, to keep the wheel under a per-file size cap) can point here instead via
# OMNIGENT_WEB_UI_DIST, without rebuilding or repackaging.
_WEB_UI_DIST = Path(
    os.environ.get("OMNIGENT_WEB_UI_DIST") or (Path(__file__).parent / "static" / "web-ui")
)
# Static explainer served at "/" when no web UI bundle is present (an API-only
# build, or an install that skipped the web UI). Kept as a file rather than an
# inline string so it doesn't clutter the app definition; it's pure static
# markup with no interpolation. Shipped via package-data in pyproject.toml.
_API_ONLY_LANDING_HTML = Path(__file__).parent / "static" / "api_only_landing.html"
_WEB_UI_HTML_CACHE_CONTROL = "no-cache"
_WEB_UI_ASSET_CACHE_CONTROL = "public, max-age=31536000, immutable"
_WEB_UI_STATIC_CACHE_CONTROL = "public, max-age=3600"
# First-segment namespaces that must keep resolving at the origin root: the JSON
# API (`api`, `v1`), auth flows (`auth`, `oauth`), health, `.well-known`,
# FastAPI's built-in docs endpoints (`docs`, `redoc`, `openapi.json`), and the
# SPA's own static-asset mount (`assets`) — a base path of `/assets` would be
# indistinguishable from an already-destripped `/assets/<file>` request under a
# prefix-stripping proxy, double-stripping it into a 404. Doubles as the
# SPA-fallback allowlist and the base-path collision check (see
# `_normalize_base_path` / `_is_web_ui_api_fallback_path`).
_WEB_UI_API_FALLBACK_PREFIXES = frozenset(
    {
        "api",
        "assets",
        "auth",
        "docs",
        "health",
        "oauth",
        "openapi.json",
        "redoc",
        "v1",
        ".well-known",
    }
)

# First segments of the SPA's own top-level routes (web/src/App.tsx). A base
# path colliding with one of these is ambiguous for the frontend's
# `withBasePath` (web/src/lib/basePath.ts): it treats a path already starting
# with the configured base as "already prefixed" to avoid double-prefixing a
# redirect target that genuinely is one (e.g. an already-absolute return_to
# read back from `window.location`). With `--base-path /c`, a share link for
# session `<id>` — the unprefixed app path `/c/<id>` — is misread as already
# under the `/c` base and left unprefixed, producing a dead link instead of
# `/c/c/<id>`. Rejected here rather than made "smarter" client-side: the
# ambiguity is unresolvable in general (a base of `/login` has the same
# problem for the post-login redirect). NOT folded into
# `_WEB_UI_API_FALLBACK_PREFIXES`: unlike that set, these ARE legitimate SPA
# routes that must still fall back to `index.html` when unmatched by a
# static file, just never as a base-path prefix.
_WEB_UI_ROUTE_PREFIXES = frozenset(
    {
        "approve",
        "c",
        "canvas",
        "extensions",
        "inbox",
        "login",
        "members",
        "policies",
        "register",
        "settings",
        "tasks",
        "usage",
    }
)


# RFC 3986 unreserved + path separator. Percent is deliberately excluded:
# BasePathMiddleware matches the configured prefix against ASGI's already
# percent-decoded request path, so an encoded prefix would never match and
# routing would break silently. Reject it at config time instead.
_BASE_PATH_ALLOWED = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~/"
)


def _normalize_base_path(value: str | None) -> str:
    """Normalize ``OMNIGENT_WEB_BASE_PATH`` to a leading-slash, no-trailing-slash string.

    ``None``, ``""`` and ``"/"`` all map to ``""`` (root deployment, today's
    behavior). Mirrors the frontend's ``getBasePath`` (``web/src/lib/basePath.ts``)
    so the two agree on the prefix.

    :param value: Raw base path, e.g. ``"/proxy/6767/"`` or ``"proxy/6767"``.
    :returns: Normalized path (``"/proxy/6767"``) or ``""``.
    :raises ValueError: If the path starts with ``//`` (protocol-relative, a
        cross-origin asset/redirect risk) or contains characters outside
        ``_BASE_PATH_ALLOWED`` — quotes, angle brackets, spaces, backslashes,
        percent, etc. The value is spliced into ``index.html`` unescaped, and
        percent-encoding would also fail the decoded-path match in
        ``BasePathMiddleware``.
    """
    if not value:
        return ""
    trimmed = value.strip()
    if trimmed in ("", "/"):
        return ""
    if not trimmed.startswith("/"):
        trimmed = f"/{trimmed}"
    if trimmed.startswith("//"):
        # Protocol-relative (`//evil.example`) spliced into an asset ref would
        # point at another origin; a slash-only value (`//`, `///`) would rstrip
        # to empty and hit an IndexError at `segments[1]` below. Reject both here,
        # before the trailing-slash strip, so misconfiguration fails loud.
        raise ValueError(f"Invalid base path {value!r}: must not start with '//'.")
    trimmed = trimmed.rstrip("/")
    invalid = set(trimmed) - _BASE_PATH_ALLOWED
    if invalid:
        raise ValueError(
            f"Invalid base path {value!r}: only URL path characters "
            f"(letters, digits, '-._~/') are allowed, got {sorted(invalid)!r}."
        )
    segments = trimmed.split("/")
    if "." in segments or ".." in segments:
        # A `.`/`..` segment (`/proxy/../app`) is normalized away by the browser,
        # so the sent path would disagree with the literal prefix the middleware
        # strips. Reject it.
        raise ValueError(f"Invalid base path {value!r}: '.'/'..' segments are not allowed.")
    if segments[1] in _WEB_UI_API_FALLBACK_PREFIXES:
        # A base path whose first segment is a reserved API namespace (`/v1`,
        # `/v1/sessions`, `/auth/...`) makes the strip middleware eat canonical
        # `/{seg}/...` requests, breaking the root-API compatibility guarantee.
        raise ValueError(
            f"Invalid base path {value!r}: first segment {segments[1]!r} collides "
            "with a reserved API route namespace; choose a path outside it."
        )
    if segments[1] in _WEB_UI_ROUTE_PREFIXES:
        # A base path whose first segment names one of the SPA's own routes
        # (`/c`, `/login`, ...) is ambiguous for withBasePath's "already
        # prefixed?" check on the frontend (web/src/lib/basePath.ts): an
        # unprefixed app path like `/c/<id>` (a share link) is
        # indistinguishable from an already-prefixed one under base `/c`, so
        # it is left unprefixed instead of becoming `/c/c/<id>`.
        raise ValueError(
            f"Invalid base path {value!r}: first segment {segments[1]!r} collides "
            "with a top-level app route; choose a path outside it."
        )
    return trimmed


def _rewrite_web_ui_index(html: str, base_path: str) -> str:
    """Rebase the built ``index.html`` for the configured deployment base path.

    The standalone build emits relative asset references (``./assets/...``,
    ``./favicon.svg``) so dynamic code-split chunks resolve via
    ``import.meta.url`` under any path prefix. Relative references break on a
    deep-link refresh, so they are rewritten here to absolute
    ``{base}/assets/...``. With an empty base this yields root-absolute
    ``/assets/...`` — byte-identical in spirit to a non-prefixed deployment.

    When a base path is configured, a small inline script publishes it as
    ``window.__OMNIGENT_BASE_PATH__`` ahead of the entry module so the SPA can
    prefix its own API/WebSocket/navigation URLs (see ``basePath.ts``).

    :param html: Raw built ``index.html`` contents.
    :param base_path: Normalized base path (``""`` or ``"/proxy/6767"``).
    :returns: Rewritten HTML.
    """
    rewritten = html.replace('="./', f'="{base_path}/')
    # Drop the ``<base href="/">`` fallback whenever we rewrite. The asset refs
    # are absolute now, so it is redundant, and keeping it would resolve fragment
    # refs (inline SVG ``url(#id)``, footnote/heading anchors) against the origin
    # root instead of the current document. At root this restores the exact
    # pre-rewrite markup; the source tag stays as a safety net for an older
    # server that serves index.html without this rewrite (version skew).
    rewritten = re.sub(r"<base\b[^>]*>", "", rewritten)
    if base_path:
        # JSON-encode and neutralize any ``</`` so a hostile base path can't
        # break out of the inline script element.
        literal = json.dumps(base_path).replace("</", "<\\/")
        injection = f"<script>window.__OMNIGENT_BASE_PATH__ = {literal};</script>"
        rewritten = rewritten.replace("<head>", f"<head>{injection}", 1)
    return rewritten


class BasePathMiddleware:
    """Strip a configured public base path prefix from incoming request paths.

    Lets one server work whether the reverse proxy forwards the prefix
    (code-server ``/absproxy/<port>/``, a plain nginx/Traefik subpath) or
    strips it (code-server ``/proxy/<port>/``): when the prefix is present it
    is removed so routing matches the canonical ``/v1/...`` paths, and
    ``root_path`` is set so server-generated URLs stay under the mount. A
    no-op when no base path is configured, or for a request that does not
    carry the prefix (the stripping-proxy case).

    :param app: The wrapped ASGI application.
    :param base_path: Normalized base path (``""`` disables the middleware).
    """

    def __init__(self, app: ASGIApp, base_path: str) -> None:
        self.app = app
        self.base_path = base_path

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if self.base_path and scope["type"] in ("http", "websocket"):
            path = scope.get("path", "")
            if path == self.base_path or path.startswith(f"{self.base_path}/"):
                scope = dict(scope)
                scope["path"] = path[len(self.base_path) :] or "/"
                raw_path = scope.get("raw_path")
                if isinstance(raw_path, (bytes, bytearray)):
                    prefix = self.base_path.encode()
                    if raw_path.startswith(prefix):
                        scope["raw_path"] = raw_path[len(prefix) :] or b"/"
                scope["root_path"] = self.base_path
        await self.app(scope, receive, send)


# Envelope version of GET /.well-known/omnigent.json (see the route for the
# full contract). Bump ONLY for a change a client cannot absorb by ignoring
# what it doesn't recognize: a removed/renamed field, or a changed meaning for
# an existing one. Adding a new field is invisible to older clients and must
# NOT bump this — they read the fields they know and skip the rest.
#
# Clients gate on `>=`, never `==`: a newer server must keep working with an
# older desktop shell.
WELL_KNOWN_MANIFEST_VERSION = 1
_WEB_UI_GZIP_MINIMUM_SIZE = 1024
_DEBBY_AGENT_NAME = "debby"
_POLLY_AGENT_NAME = "polly"
_CODEX_SDK_AGENT_NAME = "codex-sdk"
_CLAUDE_SDK_AGENT_NAME = "claude-sdk"
_PI_RPC_AGENT_NAME = "pi-rpc"
_UNMATCHED_ROUTE_TEMPLATE = "<unmatched>"
_SESSION_PATH_RE = re.compile(r"/v1/sessions/([^/]+)")

# The exact message Starlette's BaseHTTPMiddleware.call_next raises when the
# downstream app sent nothing and raised no Exception — which only a bare
# CancelledError escaping a cancelled in-flight handler produces.
_NO_RESPONSE_RETURNED = "No response returned."

# Nginx's nonstandard "client closed request" status: the request was torn
# down before a response could be sent.
_HTTP_CLIENT_CLOSED_REQUEST = 499


def _session_id_from_request(request: Request) -> str | None:
    """Best-effort session id parsed from a ``/v1/sessions/<id>/…`` request path.

    Threaded into exception-handler logs so a 500 on a session route carries its
    conversation id in the debug-logs table. Parsed from the path here (rather
    than the matched route param) because a handler may raise before the id is
    otherwise in scope; the ambient request-scoped session ContextVar bound by
    the middleware (:func:`omnigent.debug_logging.set_current_session_id`) covers
    the non-exception records.
    """
    match = _SESSION_PATH_RE.search(request.url.path)
    return match.group(1) if match else None


def _error_audit_extra(
    request: Request,
    *,
    phase: str = "error",
    **attributes: str,
) -> dict[str, object]:
    """Build the ``extra=`` for an exception-handler log: operation + session id.

    Routing has already happened by the time an exception handler runs, so the
    matched route's name (the handler function, e.g. ``get_session``) is the
    operation. The record keeps its message and stack trace (via ``exc_info``)
    while gaining a queryable ``event_name`` + ``session_id``, correlating it to
    the middleware's ``error`` envelope row.
    """
    route = request.scope.get("route")
    operation = getattr(route, "name", None) or "unmatched"
    attributes.setdefault("method", request.method)
    attributes.setdefault("route", getattr(route, "path", None) or "<unmatched>")
    request_id = getattr(request.state, "audit_request_id", None)
    if isinstance(request_id, str):
        attributes.setdefault("request_id", request_id)
    return debug_event(
        operation,
        session_id=_session_id_from_request(request),
        phase=phase,
        **attributes,
    )


def _wrong_replica_error_body(request: Request, exc: WrongReplicaError) -> dict[str, Any]:
    """Name the slice key that reaches the replica holding the host's tunnel.

    A request not keyed to the host must resend keyed to it. A request already
    keyed to it missed because the tunnel dialed the default route, so it must
    resend without the key in either form, as first-party clients do.

    :param request: The rejected request; its slice-key header, or the query
        parameter ingress falls back to when the header is empty, is compared
        with the host.
    :param exc: The wrong-replica error naming the host.
    :returns: The ``error`` object: code, message ending in the remedy,
        ``slice_key_header``, and ``slice_key`` to resend with (``None`` to
        resend without the header).
    """
    if routed_slice_key(request) == exc.host_id:
        resend_slice_key = None
        remedy = (
            f"resend without the {OMNIGENT_SLICE_KEY_HEADER} header "
            "or omnigent_slice_key query parameter"
        )
    else:
        resend_slice_key = exc.host_id
        remedy = f"resend with header {OMNIGENT_SLICE_KEY_HEADER}: {exc.host_id}"
    return {
        "code": exc.code,
        "message": f"{exc.message}; {remedy}",
        "slice_key_header": OMNIGENT_SLICE_KEY_HEADER,
        "slice_key": resend_slice_key,
    }


# polly's and debby's multi-file bundles are packaged under
# omnigent.resources.examples (see pyproject package-data), so they resolve
# in both a repo checkout and an installed wheel. The presence check in each
# seeder is a safety net.
# resolve_repo_symlink dereferences the packaged symlink on a no-symlink
# Windows checkout (where Git leaves it as a stub text file); a no-op elsewhere.
_DEBBY_BUNDLE_SOURCE = resolve_repo_symlink(Path(_examples_resources.__file__).parent / "debby")
_POLLY_BUNDLE_SOURCE = resolve_repo_symlink(Path(_examples_resources.__file__).parent / "polly")
_CODEX_SDK_BUNDLE_SOURCE = Path(_examples_resources.__file__).parent / "codex-sdk.yaml"
_CLAUDE_SDK_BUNDLE_SOURCE = Path(_examples_resources.__file__).parent / "claude-sdk.yaml"
_PI_RPC_BUNDLE_SOURCE = Path(_examples_resources.__file__).parent / "pi-rpc.yaml"
# Kept out of the package directory so __init__.py and bytecode never enter the bundle hash.
_PROACTIVE_BUNDLE_SOURCE = Path(_proactive_resources.__file__).parent / "bundle"


class _FastAPICallNext(Protocol):
    """
    Protocol for FastAPI's middleware continuation callable.
    """

    def __call__(self, request: Request) -> Awaitable[Response]:
        """
        Execute the next middleware or route handler.

        :param request: Incoming FastAPI request.
        :returns: Awaitable that resolves to the downstream response.
        """
        ...


class _WebSocketMetricsMiddleware:
    """
    ASGI middleware that tracks accepted WebSocket connections.

    :param app: Downstream ASGI app.
    :param metrics: Process-local server metrics tracker.
    """

    def __init__(self, app: ASGIApp, metrics: ServerPerformanceMetrics) -> None:
        """
        Initialize the middleware.

        :param app: Downstream ASGI app.
        :param metrics: Process-local server metrics tracker.
        """
        self._app = app
        self._metrics = metrics

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """
        Track an accepted WebSocket for the lifetime of its ASGI scope.

        :param scope: ASGI connection scope, e.g. type ``"websocket"``.
        :param receive: ASGI receive callable.
        :param send: ASGI send callable.
        """
        if scope["type"] != "websocket":
            await self._app(scope, receive, send)
            return

        counted = False

        async def send_with_metrics(message: Message) -> None:
            """
            Count the connection when the route accepts the handshake.

            :param message: ASGI message emitted by the downstream app,
                e.g. ``{"type": "websocket.accept"}``.
            """
            nonlocal counted
            if not counted and message["type"] == "websocket.accept":
                self._metrics.websocket_connected()
                counted = True
            await send(message)

        try:
            await self._app(scope, receive, send_with_metrics)
        finally:
            if counted:
                self._metrics.websocket_disconnected()


def request_route_template_for_metrics(request: Request) -> str:
    """
    Return the low-cardinality route template for metrics attributes.

    Prefer the matched Starlette/FastAPI route template over the raw
    URL path so request IDs embedded in paths do not become metric
    label values.

    :param request: Incoming FastAPI request, e.g. ``GET /health``.
    :returns: Route template such as ``"/v1/sessions/{session_id}"``,
        or ``"<unmatched>"`` if no matched route is available.
    """
    route = request.scope.get("route")
    if isinstance(route, Route | Mount):
        return route.path
    return _UNMATCHED_ROUTE_TEMPLATE


def _resolve_audit_route(request: Request) -> tuple[str, str, str | None]:
    """Resolve ``(operation, route_template, session_id)`` before routing.

    ``request.scope["route"]`` is only populated *after* routing (inside
    ``call_next``), so to name the pre-call ``start`` audit event and bind the
    ambient session id we match the request against the app's routes here. The
    operation is the matched route's name (its handler function name, e.g.
    ``create_session``); the session id comes from the matched route's
    ``{session_id}`` path param — never the loose path regex — so a non-session
    route (or ``/v1/sessions`` list) resolves to a null session id. Returns
    ``("unmatched", "<unmatched>", None)`` when nothing matches.
    """
    for route in request.app.router.routes:
        try:
            match, child_scope = route.matches(request.scope)
        except Exception:  # noqa: BLE001 — route matching must never fail a request
            continue
        if match is Match.FULL:
            name = getattr(route, "name", None) or "unmatched"
            template = getattr(route, "path", _UNMATCHED_ROUTE_TEMPLATE)
            session_id = child_scope.get("path_params", {}).get("session_id")
            return name, template, session_id
    return "unmatched", _UNMATCHED_ROUTE_TEMPLATE, None


def _emit_audit_event(
    operation: str,
    phase: str,
    *,
    session_id: str | None,
    **attributes: str,
) -> None:
    """Emit one server audit row (table-only, gated on the debug sink).

    A no-op when the debug-log sink is off, so it costs nothing for OSS / users
    who never enabled it. ``event_name`` is the operation (handler name) and
    ``phase`` / ``route`` / ``status`` / ``duration_ms`` ride as attributes so a
    reader groups by operation and filters by phase.
    """
    if not debug_sink_enabled():
        return
    # Audit logging must never fail a request.
    with suppress(Exception):
        audit_event_logger().info(
            "%s %s",
            operation,
            phase,
            extra=debug_event(operation, session_id=session_id, phase=phase, **attributes),
        )


def _request_status_code_for_metrics(
    status_code: int | None,
    *,
    failed: bool,
) -> int | None:
    """
    Return the HTTP status code to attach to request duration metrics.

    :param status_code: Response status code observed from
        ``call_next``.
    :param failed: Whether the request raised before returning a
        response.
    :returns: The observed status code, ``500`` for an exception
        before response creation, or ``None`` if unavailable.
    """
    if status_code is not None:
        return status_code
    if failed:
        return 500
    return None


def _load_debug_routers(
    module_paths: list[str] | None,
) -> list[tuple[Any, str, list[str]]]:
    """Import each dotted module and collect its ``DEBUG_ROUTERS`` entries.

    Mirrors the ``policy_modules`` load-by-name pattern: a module that fails to
    import (e.g. an out-of-tree ``dev/`` module absent from a production
    install) or lacks a ``DEBUG_ROUTERS`` list is logged and skipped, never
    raised — a stray config key must not take the server down.

    :param module_paths: Dotted module paths naming modules that expose a
        ``DEBUG_ROUTERS`` list of ``(router, prefix, tags)`` tuples. ``None``
        or empty yields no routers.
    :returns: The flattened ``(router, prefix, tags)`` tuples to mount.
    """
    routers: list[tuple[Any, str, list[str]]] = []
    for module_path in module_paths or []:
        try:
            mod = import_module(module_path)
        except ImportError:
            _logger.warning(
                "Failed to import debug router module %s; skipping",
                module_path,
                exc_info=True,
            )
            continue
        entries = getattr(mod, "DEBUG_ROUTERS", None)
        if not isinstance(entries, list):
            _logger.warning(
                "Module %s has no DEBUG_ROUTERS list; skipping",
                module_path,
            )
            continue
        routers.extend(entries)
    return routers


# MCP startup warming moved to runner; see designs/RUNNER_MCP.md.


def _normalize_tarinfo(tarinfo: tarfile.TarInfo) -> tarfile.TarInfo:
    """
    Strip nondeterministic metadata from a tar member header.

    The built-in bundle builders tar a materialized directory whose
    files carry install-time metadata — a fresh wheel install on each
    deploy stamps new mtimes (and may differ in mode bits) even when
    the spec content is identical. Zeroing mtime/ownership and pinning
    a canonical mode makes the tarball a pure function of file paths +
    content, so the bundle's SHA-256 only moves when the spec actually
    changes. That is what lets the seeder skip no-op refreshes across
    redeploys instead of bumping the version every boot. Mode is safe
    to canonicalize because extraction uses ``set_attrs=False`` (see
    ``omnigent.spec.tar_utils.extract_safe``), so on-disk permissions
    don't depend on it.

    :param tarinfo: The tar member header to normalize.
    :returns: The same header with mtime, ownership, and mode pinned.
    """
    tarinfo.mtime = 0
    tarinfo.uid = 0
    tarinfo.gid = 0
    tarinfo.uname = ""
    tarinfo.gname = ""
    tarinfo.mode = 0o755 if tarinfo.isdir() else 0o644
    return tarinfo


def _tar_gz_dir(bundle_dir: Path) -> bytes:
    """
    Pack *bundle_dir* into a deterministic gzipped tarball.

    Identical directory content always yields identical bytes (gzip
    mtime pinned to 0, tar member metadata normalized via
    :func:`_normalize_tarinfo`), so the result is safe to
    content-address.

    :param bundle_dir: Materialized bundle directory to archive,
        e.g. a temp dir containing ``config.yaml``.
    :returns: Reproducible gzipped tarball bytes suitable for the
        artifact store.
    """
    import gzip
    import io

    buf = io.BytesIO()
    with (
        gzip.GzipFile(fileobj=buf, mode="wb", mtime=0) as gz,
        tarfile.open(fileobj=gz, mode="w") as tf,
    ):
        # tarfile.add recurses in sorted(os.listdir) order, so member order
        # is stable across machines; _normalize_tarinfo zeroes the metadata.
        tf.add(str(bundle_dir), arcname=".", filter=_normalize_tarinfo)
    return buf.getvalue()


def _ensure_builtin_agent(
    agent_store: AgentStore,
    artifact_store: ArtifactStore,
    agent_cache: Any,
    *,
    name: str,
    bundle_bytes: bytes,
) -> None:
    """
    Register or refresh a built-in template agent from its bundle.

    Content-aware and idempotent. The agent row is keyed by *name*;
    its ``bundle_location`` is content-addressed
    (``"{agent_id}/{sha256}"``):

    - **No existing row** → create it.
    - **Row exists, content hash differs** → store the new bundle and
      update the row in place (keeps the ``agent_id`` stable so task
      history isn't cascade-deleted; bumps ``version`` so the runner's
      version-keyed spec cache re-fetches), then warm-swap the cache.
    - **Row exists, content hash matches** → re-``put`` the bundle if
      the artifact store is missing the blob (self-heals a lost
      bundle), evict the local cache so the next load re-fetches from
      ``bundle_location``, then return.

    The evict on the matching-hash path is a cheap reset of this
    process's entry; :meth:`AgentCache.load` itself rebuilds any entry
    built from another ``bundle_location`` (a lagging replica's cache, or
    a prior boot whose ``replace`` failed after ``update`` succeeded).

    This replaces the old seed-once behavior, which skipped on row
    existence and so served a stale spec after the wheel shipped a new
    one. Mirrors the upsert in :func:`omnigent.cli._register_yaml_bundle`.

    :param agent_store: Store for agent metadata.
    :param artifact_store: Store for agent bundles.
    :param agent_cache: Cache for loaded agent specs; exposes
        ``replace`` and ``evict``.
    :param name: Built-in agent's unique name, e.g. ``"polly"``.
    :param bundle_bytes: Freshly built gzipped tarball of the spec.
    """
    import hashlib

    from omnigent.db.utils import builtin_agent_id

    bundle_hash = hashlib.sha256(bundle_bytes).hexdigest()
    existing = agent_store.get_by_name(name)
    if existing is not None:
        new_loc = f"{existing.id}/{bundle_hash}"
        # Sha-segment compare: legacy rows keep an ``ag_``-prefixed left
        # segment (physical artifact key); only the sha encodes content.
        if existing.bundle_location.rsplit("/", 1)[-1] == bundle_hash:
            # Blob can vanish while the row survives (pruned artifacts, DB
            # restored without the store); re-put so boot self-heals. Keyed on
            # the row's location, not ``new_loc``: this path never rewrites the
            # row, so a legacy ``ag_``-prefixed value is what the loader reads.
            if not artifact_store.exists(existing.bundle_location):
                artifact_store.put(existing.bundle_location, bundle_bytes)
            # Evict so a lagging replica's stale cache reloads the bundle.
            agent_cache.evict(existing.id)
            return
        artifact_store.put(new_loc, bundle_bytes)
        agent_store.update(existing.id, new_loc)
        # Warm-swap, not evict: a bare evict leaves the stale on-disk cache tier.
        # Built-ins are operator-authored template agents, so ${VAR} may expand
        # against the server env.
        agent_cache.replace(existing.id, new_loc, bundle_bytes, expand_env=True)
        _logger.info(
            "Refreshed built-in %s agent %s to bundle %s",
            name,
            existing.id,
            bundle_hash[:12],
        )
        return

    # Name-derived (not random) so it survives a per-pod reseed; see builtin_agent_id.
    agent_id = builtin_agent_id(name)
    bundle_key = f"{agent_id}/{bundle_hash}"
    artifact_store.put(bundle_key, bundle_bytes)
    agent_store.create(agent_id, name, bundle_key)
    agent_cache.evict(agent_id)
    _logger.info("Registered built-in %s agent as %s", name, agent_id)


def _warn_on_empty_picker_restriction(
    agent_store: AgentStore,
    curation: PickerCuration,
    suppressed_agent_names: frozenset[str] = frozenset(),
) -> None:
    """Say so at startup when ``restrict_to_agent_names`` names an agent New Chat cannot offer.

    The restriction is display-only, so a mistyped name, or one
    ``OMNIGENT_SEEDED_AGENTS`` leaves out, fails quietly: the picker simply has
    less in it, or nothing at all. Each name is looked up directly, so the
    check holds however many agents the server has.

    :param agent_store: Store the picker's roster is read from.
    :param curation: The configured curation; checked only when it restricts.
    :param suppressed_agent_names: Packaged agents ``OMNIGENT_SEEDED_AGENTS``
        leaves out; seeded, but never offered.
    """
    if not curation.restricted:
        return
    names = curation.restrict_to_agent_names
    try:
        missing = [name for name in names if agent_store.get_by_name(name) is None]
    except Exception:  # noqa: BLE001 — a store hiccup must not stop startup
        _logger.warning("could not check %s against the agent roster", RESTRICT_TO_AGENT_NAMES_KEY)
        return
    suppressed = [name for name in names if name in suppressed_agent_names and name not in missing]
    if suppressed:
        # The env var wins: it decides what the server offers at all.
        _logger.warning(
            "server config %s names %d agent(s) that %s leaves out, so New Chat will not "
            "offer them: %s",
            RESTRICT_TO_AGENT_NAMES_KEY,
            len(suppressed),
            SEEDED_AGENTS_ENV,
            ", ".join(suppressed),
        )
    if len(missing) + len(suppressed) == len(names):
        _logger.warning(
            "server config %s matches no agent this server offers (%s); only a user's own "
            "agent with one of these names will show in New Chat",
            RESTRICT_TO_AGENT_NAMES_KEY,
            ", ".join(names),
        )
        return
    if missing:
        _logger.warning(
            "server config %s has %d name(s) matching no server agent: %s",
            RESTRICT_TO_AGENT_NAMES_KEY,
            len(missing),
            ", ".join(missing),
        )


def _retired_builtin_agent_names(
    agent_store: AgentStore, agent_cache: Any, owned: frozenset[str]
) -> frozenset[str]:
    """
    Name the built-in rows an earlier version seeded that no current seeding owns.

    A built-in row has a server-scope id derived from its name
    (:func:`~omnigent.db.utils.builtin_agent_id`), which no other agent gets.
    An operator's ``acp:`` agent is never one, even while its config can't be
    read, and neither is a row whose bundle can't be read.

    :param agent_store: Store for agent metadata.
    :param agent_cache: Cache for loaded agent specs.
    :param owned: Names this boot's seeding owns, e.g. ``{"polly", "devin-acp"}``.
    :returns: The retired names, e.g. ``{"devin"}``.
    """
    from omnigent.db.utils import builtin_agent_id

    retired: set[str] = set()
    after: str | None = None
    while True:
        page = agent_store.list(limit=100, after=after, order="asc")
        retired.update(
            agent.name
            for agent in page.data
            if agent.session_id is None
            and agent.id == builtin_agent_id(agent.name)
            and agent.name not in owned
            and not _may_be_operator_acp_agent(agent, agent_cache)
        )
        if not page.has_more or page.last_id is None:
            return frozenset(retired)
        after = page.last_id


def _may_be_operator_acp_agent(agent: "Agent", agent_cache: Any) -> bool:
    """
    Whether a stored built-in row is an operator's ``acp:<slug>`` agent, or might be.

    Packaged ACP rows run on their catalog id (e.g. ``devin``); configured ones
    run on ``acp:<slug>``. A bundle that can't be read can't be told apart.

    :param agent: The stored row.
    :param agent_cache: Cache for loaded agent specs.
    :returns: ``True`` unless its bundle loads and runs on another harness.
    """
    try:
        loaded = agent_cache.load(
            agent.id, agent.bundle_location, expand_env=agent.operator_authored
        )
    except Exception:
        _logger.debug("could not read the bundle of built-in row %r", agent.name, exc_info=True)
        return True
    return loaded.spec.executor.harness_kind.startswith("acp:")


def _ensure_default_agents(
    agent_store: AgentStore,
    artifact_store: ArtifactStore,
    agent_cache: Any,
) -> frozenset[str]:
    """
    Register all built-in agents that should always be available.

    Called during server startup. Each helper is
    content-aware via :func:`_ensure_builtin_agent`: it creates the
    agent if missing and refreshes it in place when the packaged
    bundle changed, so a redeploy picks up a new spec instead of
    serving the row seeded on first boot.

    ``OMNIGENT_SEEDED_AGENTS`` trims the packaged roster. Each helper
    returns the packaged names it owns (seeded or not), so whatever the
    allowlist leaves out is returned here and hidden from ``GET /v1/agents``
    by the caller that stores it. A built-in row an earlier version seeded,
    which no helper or configured ACP agent owns any more, counts as packaged
    too. A row seeded by an earlier boot is suppressed rather than deleted:
    sessions look their agent up by
    ``conversations.agent_id``, so dropping the row would leave them without one.

    Extras from ``OMNIGENT_BUILTIN_AGENT_DIRS`` are deliberately outside
    the allowlist — trimming the packaged roster exists to make room for
    them, so gating them too would empty the picker.

    :param agent_store: Store for agent metadata.
    :param artifact_store: Store for agent bundles.
    :param agent_cache: Cache for loaded agent specs.
    :returns: Packaged built-in names to hide from ``GET /v1/agents``.
    """
    allowlist = seeded_agent_allowlist()
    packaged = (
        _ensure_default_native_agents(agent_store, artifact_store, agent_cache)
        | _ensure_default_acp_agents(agent_store, artifact_store, agent_cache, allowlist)
        | _ensure_default_debby_agent(agent_store, artifact_store, agent_cache, allowlist)
        | _ensure_default_polly_agent(agent_store, artifact_store, agent_cache, allowlist)
    )
    for name, seed in (
        (_CODEX_SDK_AGENT_NAME, _ensure_default_codex_sdk_agent),
        (_CLAUDE_SDK_AGENT_NAME, _ensure_default_claude_sdk_agent),
        (_PI_RPC_AGENT_NAME, _ensure_default_pi_rpc_agent),
    ):
        if seeded_agent_allowed(name, allowlist):
            seed(agent_store, artifact_store, agent_cache)
        packaged = packaged | {name}
    extras = _ensure_extra_builtin_agents(agent_store, artifact_store, agent_cache)
    # Outside the allowlist: only hidden tasks run it, and GET /v1/agents never lists it.
    _ensure_default_proactive_agent(agent_store, artifact_store, agent_cache)
    if allowlist is None:
        return frozenset()
    # Configured ACP agents and listed extras use built-in IDs but remain
    # operator-owned, even when an extra fails to seed.
    operator_owned = frozenset(agent.slug for agent in _configured_acp_agents()[0])
    operator_owned |= _listed_extra_builtin_agent_names()
    # The proactive agent's row is this boot's too; it is just never offered.
    owned = packaged | extras | operator_owned | {PROACTIVE_AGENT_NAME}
    packaged |= _retired_builtin_agent_names(agent_store, agent_cache, owned)
    unknown = allowlist - packaged
    if unknown:
        _logger.warning(
            "%s names no packaged built-in: %s (packaged: %s)",
            SEEDED_AGENTS_ENV,
            ", ".join(sorted(unknown)),
            ", ".join(sorted(packaged)),
        )
    # An extra that overrides a packaged name by design is the operator's own
    # roster, never a suppressed row.
    suppressed = (packaged - allowlist) - extras
    if suppressed:
        _logger.info(
            "Suppressing %d packaged built-in agent(s) from the picker (%s): %s",
            len(suppressed),
            SEEDED_AGENTS_ENV,
            ", ".join(sorted(suppressed)),
        )
    return suppressed


# Env var listing extra built-in agent specs to seed at startup, in addition
# to the packaged claude-native-ui / codex-native-ui / polly set. Each
# ``os.pathsep``-separated entry is a path to an agent spec (single-file
# YAML or a bundle dir); it is registered as a built-in (``session_id NULL``)
# under the spec path's stem (file) or directory name. Lets a deployment —
# or an e2e fixture — ship custom always-available agents (e.g. a plain
# claude-sdk chat agent that a fork can switch into).
_EXTRA_BUILTIN_AGENTS_ENV = "OMNIGENT_BUILTIN_AGENT_DIRS"


def _listed_extra_builtin_agent_names() -> frozenset[str]:
    """
    Name every agent :data:`_EXTRA_BUILTIN_AGENTS_ENV` lists, seeded or not.

    A path that is missing this boot may still name a row an earlier boot
    seeded, as its stem (``house.yaml`` → ``house``) or directory name.

    :returns: Candidate names, e.g. ``{"house", "house.yaml"}``.
    """
    raw = os.environ.get(_EXTRA_BUILTIN_AGENTS_ENV, "")
    entries = [Path(entry.strip()) for entry in raw.split(os.pathsep) if entry.strip()]
    return frozenset({entry.stem for entry in entries} | {entry.name for entry in entries})


def _ensure_extra_builtin_agents(
    agent_store: AgentStore,
    artifact_store: ArtifactStore,
    agent_cache: Any,
) -> frozenset[str]:
    """
    Seed extra built-in agents named by :data:`_EXTRA_BUILTIN_AGENTS_ENV`.

    No-op when the env var is unset. Each entry is materialized into a
    bundle, tarballed, and registered via :func:`_ensure_builtin_agent`
    (content-aware / idempotent), so a redeploy refreshes a changed spec.
    The built-in's name is the entry path's stem (single-file spec) or
    directory name (bundle dir).

    Unlike the packaged ``_ensure_default_*`` helpers, this reads
    operator-supplied paths that may be wrong in a deployment (typo, stale
    mount). A bad entry is logged and skipped — one misconfigured extra
    agent must never block server startup (the packaged built-ins still
    seed). Mirrors the best-effort spec-load in :func:`_to_agent_object`.

    :param agent_store: Store for agent metadata.
    :param artifact_store: Store for agent bundles.
    :param agent_cache: Cache for loaded agent specs.
    :returns: The names this helper seeded, so a same-named packaged row
        the allowlist drops is not suppressed out from under the override.
    """
    import tempfile

    from omnigent.spec import materialize_bundle

    seeded: set[str] = set()
    raw = os.environ.get(_EXTRA_BUILTIN_AGENTS_ENV, "").strip()
    if not raw:
        return frozenset()
    for entry in raw.split(os.pathsep):
        entry = entry.strip()
        if not entry:
            continue
        source = Path(entry)
        try:
            name = source.stem if source.is_file() else source.name
            if name == PROACTIVE_AGENT_NAME:
                # Its name-derived id is the built-in proactive agent's, which
                # only framework-owned hidden tasks run.
                _logger.warning(
                    "Skipping extra built-in agent %r from %s: the name is reserved. Check %s.",
                    name,
                    source,
                    _EXTRA_BUILTIN_AGENTS_ENV,
                )
                continue
            with tempfile.TemporaryDirectory() as tmpdir:
                bundle_dir = materialize_bundle(source, Path(tmpdir) / "bundle")
                bundle_bytes = _tar_gz_dir(bundle_dir)
            _ensure_builtin_agent(
                agent_store,
                artifact_store,
                agent_cache,
                name=name,
                bundle_bytes=bundle_bytes,
            )
            seeded.add(name)
        except Exception:  # a bad operator path must not block server startup
            _logger.exception(
                "Failed to register extra built-in agent from %r (%s); skipping. Check %s.",
                str(source),
                "does not exist" if not source.exists() else "invalid spec/bundle",
                _EXTRA_BUILTIN_AGENTS_ENV,
            )
            continue
        _logger.info("Registered extra built-in agent %r from %s", name, source)
    return frozenset(seeded)


def _build_native_bundle(provider: NativeHarnessProvider) -> bytes:
    """
    Materialize a built-in native agent's spec and tar it (registry-driven).

    Replaces the 11 hand-written ``_build_<x>_native_bundle`` functions: resolves
    the provider's ``materialize_agent_spec`` hook (``_materialize_<key>_agent_spec``)
    and runs the same materialize -> bundle -> tar dance they all shared. The
    per-harness ``model`` variance (codex/kiro/opencode take a keyword-only
    ``model``; the rest take just ``tmpdir``) is bridged by signature inspection,
    so the produced bytes are byte-identical to the pre-loop builders (which all
    passed ``model=None`` where accepted).

    :param provider: The native harness provider row.
    :returns: Gzipped tarball bytes suitable for the artifact store.
    """
    import inspect
    import tempfile

    from omnigent.native.native_dispatch import resolve_hook
    from omnigent.spec import materialize_bundle

    materialize = resolve_hook(provider, "materialize_agent_spec")
    if materialize is None:
        raise OmnigentError(f"native provider {provider.key!r} has no materialize_agent_spec hook")
    with tempfile.TemporaryDirectory() as tmpdir:
        # The bridge understands only the ``model`` axis: pass ``model=None`` iff
        # the materializer declares that parameter, else call it bare. A future
        # harness whose materializer needs a *different* required kwarg will fail
        # loud here (missing-argument TypeError at seed time) rather than route —
        # add that axis explicitly if/when it appears.
        kwargs = {"model": None} if "model" in inspect.signature(materialize).parameters else {}
        spec_path = materialize(Path(tmpdir), **kwargs)
        bundle_dir = materialize_bundle(spec_path, Path(tmpdir) / "bundle")
        return _tar_gz_dir(bundle_dir)


def _ensure_default_native_agents(
    agent_store: AgentStore,
    artifact_store: ArtifactStore,
    agent_cache: Any,
) -> frozenset[str]:
    """
    Register or refresh every built-in native-CLI agent (claude/codex/pi/...).

    Iterates :data:`NATIVE_CODING_AGENTS` (each carries both ``key`` and
    ``agent_name``), resolves the matching provider, and seeds it content-aware
    via :func:`_ensure_builtin_agent`. The agent name is unchanged
    (``NativeCodingAgent.agent_name``), so :func:`builtin_agent_id` — a pure hash
    of the name — stays byte-identical and a redeploy does not orphan persisted
    ``conversation.agent_id`` rows.

    These rows are seeded even when ``OMNIGENT_SEEDED_AGENTS`` leaves them
    out: transcript imports and smart routing bind sessions to them by
    ``builtin_agent_id``, so a trimmed deployment only hides them from
    discovery (the caller suppresses the names this returns).

    :param agent_store: Store for agent metadata.
    :param artifact_store: Store for agent bundles.
    :param agent_cache: Cache for loaded agent specs.
    :returns: Every native agent name this helper owns.
    """
    from omnigent.native.native_coding_agents import NATIVE_CODING_AGENTS

    for agent in NATIVE_CODING_AGENTS:
        provider = native_provider_for_key(agent.key)
        if provider is None:
            raise OmnigentError(
                f"native coding agent {agent.key!r} has no provider row to seed from"
            )
        _ensure_builtin_agent(
            agent_store,
            artifact_store,
            agent_cache,
            name=agent.agent_name,
            bundle_bytes=_build_native_bundle(provider),
        )
    return frozenset(agent.agent_name for agent in NATIVE_CODING_AGENTS)


# Light framing for a seeded ACP picker agent. ACP agents run their own tool
# loop, so the vendor CLI supplies the real behavior; this is just enough to
# name the role.
_ACP_AGENT_PROMPT = (
    "You are a coding agent running inside Omnigent through the Agent Client "
    "Protocol. Help the user with software engineering tasks in their workspace: "
    "read and edit files, run commands, investigate, and implement changes. Work "
    "within the current repository, explain what you are doing, and when you finish "
    "a task tell the user how to verify it."
)


def _build_acp_bundle(*, harness: str, name: str, spawn: bool = False) -> bytes:
    """
    Materialize a one-file ACP picker agent and tar it.

    ACP agents have no provider row (unlike :func:`_build_native_bundle`), so the
    spec is a generated single YAML on the debby-style directory path: just the
    ``acp:<slug>`` (or builtin ACP CLI) harness id. The launch command is resolved
    from the host's own ``acp:`` config (user agents) or PATH (builtin CLI rows)
    at spawn time, so nothing host-specific is baked into the bundle.

    :param harness: The harness id, e.g. ``"acp:devin"`` or ``"grok"``.
    :param name: The agent name / stable-id seed — a valid ``[a-zA-Z0-9_-]+``
        slug (e.g. ``"devin"``, ``"grok"``), never a display label with spaces.
    :param spawn: Whether the built-in agent spec opts into ``spawn: true``.
    :returns: Gzipped tarball bytes suitable for the artifact store.
    """
    import tempfile

    import yaml

    from omnigent.spec import materialize_bundle

    raw: dict[str, Any] = {
        "spec_version": 1,
        "name": name,
        "prompt": _ACP_AGENT_PROMPT,
        "executor": {"type": "omnigent", "config": {"harness": harness}},
        "os_env": {"type": "caller_process", "cwd": ".", "sandbox": {"type": "none"}},
    }
    if spawn:
        raw["spawn"] = True
    with tempfile.TemporaryDirectory() as tmpdir:
        source = Path(tmpdir) / "src"
        source.mkdir()
        (source / "config.yaml").write_text(yaml.safe_dump(raw, sort_keys=False))
        bundle_dir = materialize_bundle(source, Path(tmpdir) / "bundle")
        return _tar_gz_dir(bundle_dir)


def _configured_acp_agents() -> tuple[list["AcpAgentEntry"], frozenset[str]]:
    """
    Read the operator's ``acp:`` agents and the builtin ACP rows they shadow.

    :returns: The configured agents, and the builtin ACP row keys they claim,
        e.g. ``([AcpAgentEntry(slug="devin", ...)], {"devin"})``; empty when
        the ``acp:`` block is unreadable, which must never break startup.
    """
    try:
        from omnigent.onboarding.acp_auth import acp_agents, shadowed_builtin_acp_rows

        configured = list(acp_agents())
        return configured, shadowed_builtin_acp_rows(configured)
    except Exception:
        _logger.debug("acp agent seeding skipped (config unreadable)", exc_info=True)
        return [], frozenset()


def _ensure_default_acp_agents(
    agent_store: AgentStore,
    artifact_store: ArtifactStore,
    agent_cache: Any,
    allowlist: frozenset[str] | None = None,
) -> frozenset[str]:
    """
    Seed a picker agent per builtin ACP CLI row and per configured ``acp:`` agent.

    Native harnesses seed a fixed ``<harness>-ui`` agent each
    (:func:`_ensure_default_native_agents`), hidden but still seeded when the
    allowlist drops them; the picker additionally hides a row the selected host
    cannot launch, reading that host's ``configured_harnesses``
    readiness map. Builtin ACP CLI harnesses follow the same model, because the
    vendor CLI runs on the *executing* host (the attached runner) rather than on the
    server: gating the row on the server's own PATH left Devin and Grok missing from
    the picker on every remote server, even when the runner had them installed.

    User-configured ``acp:<slug>`` agents are always seeded and never suppressed:
    they are the operator's roster, which is what trimming the packaged one makes
    room for. Their launch command is
    resolved from the *host's* own ``acp:`` block at spawn time, so a row naming a
    slug the executing host does not define could never launch; surfacing those on a
    remote server first needs the host to advertise its configured slugs.

    When both sources name the same harness, the configured agent wins (see
    :func:`shadowed_builtin_acp_rows`).

    Purely additive: it only adds picker rows and never touches native seeding.
    A malformed ``acp:`` block is logged and skipped, never fatal to startup
    (mirrors the dynamic ``acp:*`` catalog rows in ``harness_plugins``).

    Note: a seeded row is keyed by the agent's display name, so renaming a
    configured ACP agent leaves the old picker row behind until the store is
    reseeded — acceptable since native names are fixed and never rename.

    :param agent_store: Store for agent metadata.
    :param artifact_store: Store for agent bundles.
    :param agent_cache: Cache for loaded agent specs.
    :param allowlist: Packaged names to seed, or ``None`` to seed all.
    :returns: Every ACP picker name this helper owns, seeded or skipped.
    """
    from omnigent.acp_cli_harnesses import ACP_CLI_HARNESSES

    owned: set[str] = set()

    # (1) User-configured acp:<slug> agents — "set up" == present in config.
    configured, shadowed = _configured_acp_agents()
    for agent in configured:
        # Key the built-in by the slug, not the display label: agent names must be
        # ``[a-zA-Z0-9_-]+`` (the spec validator rejects spaces/dots), and a label
        # like "Gemini CLI" would fail to load. The web picker capitalizes the slug
        # for display (e.g. ``devin`` -> "Devin").
        # Configured ACP agents are operator-owned and bypass packaged allowlisting.
        _ensure_builtin_agent(
            agent_store,
            artifact_store,
            agent_cache,
            name=agent.slug,
            bundle_bytes=_build_acp_bundle(harness=f"acp:{agent.slug}", name=agent.slug),
        )

    # (2) Builtin ACP CLI harnesses — one row each, seeded like the natives because
    # the vendor CLI runs on the executing host, not here. Keyed by the catalog id
    # (already a valid slug), not the display label. A row a configured agent already
    # claims is skipped: both seed the same ``builtin_agent_id``.
    for key, row in ACP_CLI_HARNESSES.items():
        if key in shadowed:
            continue
        owned.add(key)
        if not seeded_agent_allowed(key, allowlist):
            continue
        _ensure_builtin_agent(
            agent_store,
            artifact_store,
            agent_cache,
            name=key,
            bundle_bytes=_build_acp_bundle(harness=key, name=key, spawn=row.spawn),
        )
    return frozenset(owned)


_REMOTE_ACP_SLUG_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$")


def _ensure_remote_acp_agents(
    agent_store: AgentStore,
    artifact_store: ArtifactStore,
    agent_cache: Any,
    configured_harnesses: Mapping[str, Any] | None,
) -> list[str]:
    """Create-only deterministic built-ins for remote host-reported ``acp:<slug>`` entries.

    Remote hosts advertise their configured ``acp:<slug>`` commands in
    ``configured_harnesses``, while the launch command itself remains in each
    host's config. Creating a matching built-in row on the server gives those
    remote ACP entries a stable :func:`builtin_agent_id` for badges, pickers,
    and session creation. Any pre-existing template or built-in row (including
    operator-authored ACP bundles) is left untouched; concurrent insert
    conflicts are ignored as a no-op.

    :returns: Slugs created or already confirmed as matching built-ins.
    """
    if not configured_harnesses:
        return []
    import hashlib

    from sqlalchemy.exc import IntegrityError

    from omnigent.acp_cli_harnesses import ACP_CLI_HARNESSES
    from omnigent.db.utils import builtin_agent_id

    seeded: list[str] = []
    for harness, ready in configured_harnesses.items():
        if not isinstance(harness, str) or not harness.startswith("acp:") or ready is False:
            continue
        slug = harness[4:]
        if not _REMOTE_ACP_SLUG_RE.fullmatch(slug) or slug in ACP_CLI_HARNESSES:
            continue
        expected_id = builtin_agent_id(slug)
        existing = agent_store.get_by_name(slug)
        if existing is not None:
            if existing.id != expected_id:
                _logger.debug(
                    "Skipping remote ACP seed for %r: template %s owns the name",
                    slug,
                    existing.id,
                )
                continue
            try:
                loaded = agent_cache.load(
                    existing.id, existing.bundle_location, expand_env=existing.operator_authored
                )
                if loaded.spec.executor.harness_kind == harness:
                    seeded.append(slug)
                else:
                    _logger.debug(
                        "Skipping remote ACP seed for %r: built-in uses harness %r",
                        slug,
                        loaded.spec.executor.harness_kind,
                    )
            except Exception:
                _logger.debug(
                    "Skipping remote ACP seed for %r: existing built-in spec unreadable",
                    slug,
                    exc_info=True,
                )
            continue
        bundle_bytes = _build_acp_bundle(harness=harness, name=slug)
        bundle_hash = hashlib.sha256(bundle_bytes).hexdigest()
        bundle_key = f"{expected_id}/{bundle_hash}"
        artifact_store.put(bundle_key, bundle_bytes)
        try:
            agent_store.create(expected_id, slug, bundle_key)
        except IntegrityError:
            _logger.debug(
                "Skipping remote ACP seed for %r: concurrent insert already created the row",
                slug,
            )
            continue
        agent_cache.evict(expected_id)
        _logger.info("Registered remote ACP built-in %s agent as %s", slug, expected_id)
        seeded.append(slug)
    return seeded


def _build_codex_sdk_bundle() -> bytes:
    """Package the SDK configuration under the standard config.yaml entry."""
    import tempfile

    with tempfile.TemporaryDirectory() as tmpdir:
        bundle_dir = Path(tmpdir)
        (bundle_dir / "config.yaml").write_bytes(_CODEX_SDK_BUNDLE_SOURCE.read_bytes())
        return _tar_gz_dir(bundle_dir)


def _ensure_default_codex_sdk_agent(
    agent_store: AgentStore, artifact_store: ArtifactStore, agent_cache: Any
) -> None:
    if not _CODEX_SDK_BUNDLE_SOURCE.is_file():
        return
    _ensure_builtin_agent(
        agent_store,
        artifact_store,
        agent_cache,
        name=_CODEX_SDK_AGENT_NAME,
        bundle_bytes=_build_codex_sdk_bundle(),
    )


def _build_claude_sdk_bundle() -> bytes:
    """Package the SDK configuration under the standard config.yaml entry."""
    import tempfile

    with tempfile.TemporaryDirectory() as tmpdir:
        bundle_dir = Path(tmpdir)
        (bundle_dir / "config.yaml").write_bytes(_CLAUDE_SDK_BUNDLE_SOURCE.read_bytes())
        return _tar_gz_dir(bundle_dir)


def _ensure_default_claude_sdk_agent(
    agent_store: AgentStore, artifact_store: ArtifactStore, agent_cache: Any
) -> None:
    """Seed the Claude SDK builtin unless a non-builtin template owns the name."""
    from omnigent.db.utils import builtin_agent_id

    if not _CLAUDE_SDK_BUNDLE_SOURCE.is_file():
        return
    existing = agent_store.get_by_name(_CLAUDE_SDK_AGENT_NAME)
    if existing is not None and existing.id != builtin_agent_id(_CLAUDE_SDK_AGENT_NAME):
        _logger.warning("Skipping Claude SDK seed: template %s owns the name", existing.id)
        return
    _ensure_builtin_agent(
        agent_store,
        artifact_store,
        agent_cache,
        name=_CLAUDE_SDK_AGENT_NAME,
        bundle_bytes=_build_claude_sdk_bundle(),
    )


def _ensure_default_pi_rpc_agent(
    agent_store: AgentStore, artifact_store: ArtifactStore, agent_cache: Any
) -> None:
    """Seed the headless Pi product with the host's model and login defaults."""
    import tempfile

    from omnigent.db.utils import builtin_agent_id

    if not _PI_RPC_BUNDLE_SOURCE.is_file():
        return
    existing = agent_store.get_by_name(_PI_RPC_AGENT_NAME)
    if existing is not None and existing.id != builtin_agent_id(_PI_RPC_AGENT_NAME):
        _logger.warning("Skipping Pi RPC seed: template %s owns the name", existing.id)
        return
    with tempfile.TemporaryDirectory() as tmpdir:
        bundle_dir = Path(tmpdir)
        (bundle_dir / "config.yaml").write_bytes(_PI_RPC_BUNDLE_SOURCE.read_bytes())
        bundle = _tar_gz_dir(bundle_dir)
    _ensure_builtin_agent(
        agent_store, artifact_store, agent_cache, name=_PI_RPC_AGENT_NAME, bundle_bytes=bundle
    )


def _build_debby_bundle() -> bytes:
    """
    Build a gzipped tarball of the ``examples/debby`` agent bundle.

    debby is a multi-file image (``config.yaml`` plus ``agents/`` and
    ``skills/`` subdirectories), so the source is the directory itself
    rather than a generated single YAML.

    :returns: Gzipped tarball bytes suitable for the artifact store.
    """
    import tempfile

    from omnigent.spec import materialize_bundle

    with tempfile.TemporaryDirectory() as tmpdir:
        bundle_dir = materialize_bundle(_DEBBY_BUNDLE_SOURCE, Path(tmpdir) / "bundle")
        return _tar_gz_dir(bundle_dir)


def _ensure_default_debby_agent(
    agent_store: AgentStore,
    artifact_store: ArtifactStore,
    agent_cache: Any,
    allowlist: frozenset[str] | None = None,
) -> frozenset[str]:
    """
    Register the debby brainstorming agent if its bundle ships here.

    Called during server lifespan startup so the Web UI's new-session
    picker can offer debby as a host-launchable card next to Claude
    Code, Codex, and polly. When the bundle is absent (generic
    deployment that didn't package it), seeding is skipped so no card
    is offered for an agent that can't be launched here — same pattern
    as :func:`_ensure_default_polly_agent`. Content-aware via
    :func:`_ensure_builtin_agent`: when a new wheel ships a changed
    debby spec, the existing row is refreshed in place instead of
    being ignored.

    The name is owned whether or not the bundle ships here, so a deployment
    that drops debby from the allowlist also hides a row an earlier,
    bundle-carrying release seeded.

    :param agent_store: Store for agent metadata.
    :param artifact_store: Store for agent bundles.
    :param agent_cache: Cache for loaded agent specs.
    :param allowlist: Packaged names to seed, or ``None`` to seed all.
    :returns: ``{"debby"}`` — the packaged name this helper owns.
    """
    owned = frozenset({_DEBBY_AGENT_NAME})
    if not seeded_agent_allowed(_DEBBY_AGENT_NAME, allowlist):
        return owned
    if not (_DEBBY_BUNDLE_SOURCE / "config.yaml").is_file():
        _logger.debug(
            "debby bundle not found at %s; skipping seed",
            _DEBBY_BUNDLE_SOURCE,
        )
        return owned

    _ensure_builtin_agent(
        agent_store,
        artifact_store,
        agent_cache,
        name=_DEBBY_AGENT_NAME,
        bundle_bytes=_build_debby_bundle(),
    )
    return owned


def _ensure_default_proactive_agent(
    agent_store: AgentStore,
    artifact_store: ArtifactStore,
    agent_cache: Any,
    *,
    prompt_override: str | None = None,
) -> None:
    """Register the built-in proactive agent, which only hidden scheduled tasks run.

    Always seeded, so a task created while the agent was enabled still finds
    it; always hidden from the picker (see :func:`_ensure_default_agents`).
    An operator agent that already uses the name is left as it is, and the
    feature stays off: tasks, hiding, and provisioning all use the built-in id.

    :param prompt_override: An admin's replacement for the bundled prompt. It
        becomes a new bundle version, which the agent's next runs load.
    """
    import tempfile

    from omnigent.server.proactive_agent import PROACTIVE_AGENT_ID
    from omnigent.spec import materialize_bundle

    existing = agent_store.get_by_name(PROACTIVE_AGENT_NAME)
    if existing is not None and existing.id != PROACTIVE_AGENT_ID:
        _logger.warning(
            "Not seeding the built-in proactive agent: agent %s already uses the name %r",
            existing.id,
            PROACTIVE_AGENT_NAME,
        )
        return

    with tempfile.TemporaryDirectory() as tmpdir:
        bundle_dir = materialize_bundle(_PROACTIVE_BUNDLE_SOURCE, Path(tmpdir) / "bundle")
        if prompt_override is not None:
            config_path = bundle_dir / "config.yaml"
            config = yaml.safe_load(config_path.read_text())
            config["prompt"] = prompt_override
            config_path.write_text(yaml.safe_dump(config, sort_keys=False))
        bundle_bytes = _tar_gz_dir(bundle_dir)
    _ensure_builtin_agent(
        agent_store,
        artifact_store,
        agent_cache,
        name=PROACTIVE_AGENT_NAME,
        bundle_bytes=bundle_bytes,
    )


def proactive_agent_default_prompt() -> str:
    """The proactive agent's bundled prompt, before any admin override."""
    config = yaml.safe_load((_PROACTIVE_BUNDLE_SOURCE / "config.yaml").read_text())
    return str(config["prompt"])


def _build_polly_bundle() -> bytes:
    """
    Build a gzipped tarball of the ``examples/polly`` agent bundle.

    polly is a multi-file image (``config.yaml`` plus ``agents/`` and
    ``skills/`` subdirectories), so the source is the directory itself
    rather than a generated single YAML.

    :returns: Gzipped tarball bytes suitable for the artifact store.
    """
    import tempfile

    from omnigent.spec import materialize_bundle

    with tempfile.TemporaryDirectory() as tmpdir:
        bundle_dir = materialize_bundle(_POLLY_BUNDLE_SOURCE, Path(tmpdir) / "bundle")
        return _tar_gz_dir(bundle_dir)


def _ensure_default_polly_agent(
    agent_store: AgentStore,
    artifact_store: ArtifactStore,
    agent_cache: Any,
    allowlist: frozenset[str] | None = None,
) -> frozenset[str]:
    """
    Register the polly orchestrator agent if its bundle ships here.

    polly is the multi-agent coding orchestrator (successor to the
    deleted nessie example); seeding it lets the Web UI's new-session
    picker offer it as a host-launchable card next to Claude Code and
    Codex. When the bundle is absent (generic deployment that didn't
    package it), seeding is skipped so no card is offered for an agent
    that can't be launched here — mirroring the ``_WEB_UI_DIST``
    "asset present → enable feature" pattern. Content-aware via
    :func:`_ensure_builtin_agent`: when a new wheel ships a changed
    polly spec, the existing row is refreshed in place instead of
    being ignored.

    The name is owned whether or not the bundle ships here, so a deployment
    that drops polly from the allowlist also hides a row an earlier,
    bundle-carrying release seeded.

    :param agent_store: Store for agent metadata.
    :param artifact_store: Store for agent bundles.
    :param agent_cache: Cache for loaded agent specs.
    :param allowlist: Packaged names to seed, or ``None`` to seed all.
    :returns: ``{"polly"}`` — the packaged name this helper owns.
    """
    owned = frozenset({_POLLY_AGENT_NAME})
    if not seeded_agent_allowed(_POLLY_AGENT_NAME, allowlist):
        return owned
    if not (_POLLY_BUNDLE_SOURCE / "config.yaml").is_file():
        _logger.debug(
            "polly bundle not found at %s; skipping seed",
            _POLLY_BUNDLE_SOURCE,
        )
        return owned

    _ensure_builtin_agent(
        agent_store,
        artifact_store,
        agent_cache,
        name=_POLLY_AGENT_NAME,
        bundle_bytes=_build_polly_bundle(),
    )
    return owned


def build_owned_task_session_lookup(
    conversation_store: Any,
    auth_provider: AuthProvider | None,
    permission_store: Any | None,
) -> Callable[[Session, str, set[str]], dict[str, int | None]]:
    """Build a batched session ownership lookup for task board work-span reconciliation."""

    def owned_task_sessions(session: Session, owner: str, ids: set[str]) -> dict[str, int | None]:
        rows = conversation_store.task_board_session_rows(session, ids)
        if owner == RESERVED_USER_LOCAL or auth_provider is None or permission_store is None:
            return {session_id: archived_at for session_id, _, archived_at in rows}
        distinct_roots = sorted({root for _, root, _ in rows})
        grants_by_root = (
            permission_store.list_for_sessions(distinct_roots, user_id=owner)
            if distinct_roots
            else {}
        )
        owned_roots = {
            root
            for root, grants in grants_by_root.items()
            if any(grant.user_id == owner and grant.level >= LEVEL_OWNER for grant in grants)
        }
        return {
            session_id: archived_at
            for session_id, root, archived_at in rows
            if root in owned_roots
        }

    return owned_task_sessions


def create_app(
    agent_store: AgentStore,
    file_store: FileStore,
    conversation_store: ConversationStore,
    artifact_store: ArtifactStore,
    agent_cache: AgentCache,
    runner_tunnel_tokens: frozenset[str] | None = None,
    comment_store: CommentStore | None = None,
    policy_store: PolicyStore | None = None,
    global_instructions_store: GlobalInstructionsStore | None = None,
    permission_store: PermissionStore | None = None,
    scheduled_task_store: ScheduledTaskStore | None = None,
    project_store: ProjectStore | None = None,
    project_repository_store: ProjectRepositoryStore | None = None,
    project_host_binding_store: ProjectHostBindingStore | None = None,
    peer_message_store: PeerMessageStore | None = None,
    auth_provider: AuthProvider | None = None,
    host_store: HostStore | None = None,
    host_model_catalog_cache_store: HostModelCatalogCacheStore | None = None,
    account_store: Any | None = None,  # SqlAlchemyAccountStore — accounts mode only
    user_preferences_store: SqlAlchemyUserPreferencesStore | None = None,
    custom_agents_store: CustomAgentsStore | None = None,
    extra_routers: list[tuple[Any, str, list[str]]] | None = None,
    policy_modules: list[str] | None = None,
    debug_router_modules: list[str] | None = None,
    admins: list[str] | None = None,
    allowed_domains: list[str] | None = None,
    sandbox_config: ManagedSandboxDeployment | None = None,
    github_config: Any | None = None,  # GitHubAppConfig — GitHub App integration
    github_store: Any | None = None,  # GithubConnectionStore — GitHub App integration
    databricks_config: Any | None = None,  # DatabricksConfig — Databricks Connect
    databricks_store: Any | None = None,  # DatabricksConnectionStore — Databricks Connect
    mcp_registry: Any | None = None,
    mcp_gateway_backend: McpGatewayBackend | None = None,
    sharing_mode: SharingMode | Callable[[], SharingMode] | None = None,
    public_sharing: bool | Callable[[], bool] | None = None,
    public_sharing_max_level: str | Callable[[], str] | None = None,
    default_public_sessions: str | Callable[[], str] | None = None,
    filesystem_attachment_allowed_extensions: (
        str | list[str] | Callable[[], str | list[str] | None] | None
    ) = None,
    harness_install: bool | Callable[[], bool] | None = None,
    mcp_disabled_servers: bool | Callable[[], bool] | None = None,
    server_config: dict[str, Any] | None = None,
    feature_flags: FeatureFlags | None = None,
    extension_state: ExtensionPluginState | None = None,
    base_path: str | None = None,
    host_sharded: bool = False,
    *,
    automations: bool | Callable[[], bool] | None = None,
    default_agents_seeded: bool = False,
    suppressed_agent_names: frozenset[str] = frozenset(),
    preference_store: PreferenceStore | None = None,
    preference_policy: PreferencePolicy = DEFAULT_PREFERENCE_POLICY,
    scheduled_task_dispatch: ScheduledTaskDispatchHooks | None = None,
    scheduled_task_scheduler_config: ScheduledTaskSchedulerConfig | None = None,
    telemetry_enabled_at_start: bool | None = None,
    inbox_item_store: InboxItemStore | None = None,
    user_inbox: DeploymentGate | None = None,
    proactive_agent: DeploymentGate | None = None,
    host_session_recovery: DeploymentGate = False,
    proactive_agent_settings_store: ProactiveAgentSettingsStore | None = None,
    memory_store: MemoryStore | None = None,
    space_store: SpaceStore | None = None,
    space_access: SpaceAccess | None = None,
    project_access_provider: ProjectAccessProvider | None = None,
) -> FastAPI:
    """
    Build and return the FastAPI application with all routes mounted.

    Stores and cache are injected here and passed to route factories.
    Each dependency is forwarded to the router factories that need it;
    the app itself only wires them together.

    :param agent_store: Store for agent CRUD operations.
    :param file_store: Store for uploaded-file metadata.
    :param conversation_store: Store for conversation and
        conversation-item persistence.
    :param artifact_store: Store for binary blobs (agent bundles,
        file content).
    :param agent_cache: Cache for loaded agent specs and working
        directories.
    :param default_agents_seeded: The CLI already refreshed built-ins before
        registering explicit agent bundles; skip a second refresh at startup.
    :param suppressed_agent_names: With ``default_agents_seeded``, the packaged
        built-ins the CLI's refresh suppressed; startup computes its own otherwise.
    :param runner_tunnel_tokens: Optional allow-list of binding
        tokens accepted by the runner WebSocket tunnel route, e.g.
        ``frozenset({"uA6Zz..."})``. ``None`` accepts any
        token-bound runner id, which is the shared remote-server
        behavior.
    :param comment_store: Store for per-conversation review comments.
    :param inbox_item_store: Store for agent-posted Inbox items; ``None`` leaves
        the Inbox item routes unmounted.
    :param policy_store: Store for server-persisted policies
        (session-scoped and server-wide defaults). ``None``
        disables both the session policy and default policy
        CRUD endpoints.
    :param global_instructions_store: Store for the server-wide
        global instructions text and its revision history.
        ``None`` disables the global instructions endpoints.
    :param permission_store: Store for session-level access grants.
        ``None`` disables permission checks (all access allowed).
    :param scheduled_task_store: Store backing the recurring-task
        scheduler. When provided, the FastAPI lifespan starts the database
        scheduler (:class:`PersistentTaskScheduler`), or with automations_v2 off,
        a :class:`ScheduledTaskScheduler` that arms a timer per active task.
        ``None`` disables the scheduler entirely, in either mode. The
        ``automations`` release feature disables both schedulers and all
        automation access without deleting saved tasks.
    :param preference_store: Optional shared-preference API; no launcher adoption.
    :param memory_store: Optional long-term memory backend; mounts ``/v1/memory`` when set.
    :param space_store: Where spaces are kept; mounts ``/v1/spaces`` when set. The
        routes and the ``sys_space_*`` tools also need the ``spaces`` release feature.
    :param space_access: Who may do what with a space; ``None`` gives the owner
        everything and everyone else their space grants in ``permission_store``.
    :param project_access_provider: Project access beyond ownership (levels, shares and
        project-derived session access), consulted only while ``factory`` is on for the
        caller. ``None`` uses the ``project_shares`` table with a ``project_store``,
        and otherwise the default, which gives the owner MANAGE and shares nothing.
        Either is capped by the sharing mode (``factory_sharing_mode`` on
        ``app.state`` when set, else ``sharing_mode``). Read-only modes cap project
        levels too, unless a deployment sets ``factory_cap_project_levels`` on
        ``app.state`` to ``False``, read on each call.
    :param automations: Whether this request's caller can use automations. A static
        bool or a zero-arg callable resolved per request; ``None`` enables them.
        When off, the ``/v1/scheduled-tasks`` routes return 404 and ``GET /v1/info``
        reports ``automations_enabled`` false. Scheduling of existing tasks is not
        affected.
    :param user_inbox: Whether agents can post items to this request's caller's
        Inbox. A static bool or a zero-arg callable resolved per request;
        ``None`` follows the ``user_inbox`` release feature (on by default).
        When off, ``/v1/inbox/items`` returns 404, runners drop the Inbox tools,
        the proactive agent is off too, and ``GET /v1/info`` reports
        ``inbox_items_available`` false.
    :param host_session_recovery: Live permission for explicitly opted-in hosts
        to continue interrupted tasks. Embedded deployments default to disabled.
    :param proactive_agent: Whether the deployment offers the proactive agent to
        this request's caller. A static bool or a zero-arg callable resolved per
        request; ``None`` follows the ``proactive_agent`` release feature (off by
        default). When off, ``/v1/proactive-agent/settings`` returns 404 and
        ``GET /v1/info`` reports ``proactive_agent_available`` false.
    :param proactive_agent_settings_store: The workspace and per-user on/off
        settings. Where the deployment offers the agent, a user gets it only when
        both are on, evaluated in the user's request when ``POST /v1/sessions``
        creates their proactive task and as the task owner when a run starts.
        ``None`` leaves the settings routes unmounted and turns the agent off,
        whatever ``proactive_agent`` says.
    :param scheduled_task_dispatch: Overrides for automations_v2: host ownership,
        the owner identity fires act under, or a replacement executor. ``None``
        uses the built-in executor with every host owned by this replica.
    :param scheduled_task_scheduler_config: Overrides the server config's
        scheduled_task_scheduler section. With automations_v2 off, only
        startup_retry_seconds applies. Changes require restarting the app.
    :param project_store: Store for first-class projects (owner-private
        containers that group sessions). ``None`` disables the
        ``/v1/projects`` CRUD endpoints.
    :param project_repository_store: Store for a project's registered
        repositories. Mounts the collaboration router only together with
        ``project_store`` and ``project_host_binding_store``.
    :param project_host_binding_store: Store for a project's per-host
        directory bindings. Mounts the collaboration router only together
        with ``project_store`` and ``project_repository_store``.
    :param peer_message_store: Store for durable session peer-message
        records. Wired onto ``app.state`` and into the peer-message
        routes; ``None`` leaves ``POST .../peer-messages`` failing
        with a clear 500.
    :param auth_provider: Pre-constructed auth provider for
        identity resolution. ``None`` disables auth (anonymous
        access). **Required** when ``permission_store`` is
        provided — raises ``ValueError`` otherwise. Callers
        construct the provider via ``create_auth_provider()``
        or a custom implementation.
    :param host_store: Store for host registrations. ``None``
        disables host connectivity features (list hosts, launch
        runners on remote hosts).
    :param host_model_catalog_cache_store: Store for the per-host
        harness model catalogs the calling-defaults sync caches. Mounts
        the ``/v1/calling-defaults`` routes together with ``host_store``.
    :param user_preferences_store: Store for authenticated, cross-device user
        preferences. ``None`` leaves ``/v1/me.preferences`` unset and makes
        preference mutation endpoints unavailable.
    :param policy_modules: Additional dotted module paths to
        scan for ``POLICY_REGISTRY`` lists at startup, e.g.
        ``["myorg.policies.safety"]``. Sourced from the server
        config's ``policy_modules`` key. ``None`` scans only
        the built-in modules.
    :param debug_router_modules: Dotted module paths to import and
        scan for a ``DEBUG_ROUTERS`` list of ``(router, prefix,
        tags)`` tuples, mounted alongside ``extra_routers``. Sourced
        from the server config's ``debug_router_modules`` key. Exists
        for out-of-tree diagnostic routers (e.g. the benchmark
        harness's request-counter endpoint under ``dev/``); a module
        that fails to import is logged and skipped, so a config key
        naming an absent module is a no-op. Production config leaves
        this unset. ``None`` mounts no debug routers.
    :param admins: Admin identities from the server config's
        ``admins:`` key, e.g. ``["alice@example.com"]``. Union'd with
        the runtime-editable ``<data_dir>/admins`` file; a matching
        identity is promoted to admin on login.
    :param allowed_domains: Allowed email domains from the server
        config's ``allowed_domains:`` key (OIDC), e.g. ``["example.com"]``.
        Union'd with ``OMNIGENT_OIDC_ALLOWED_DOMAINS`` and the
        runtime-editable domains file.
    :param sandbox_config: Parsed ``sandbox:`` section of the server
        config — which provider to provision managed hosts
        (``host_type="managed"`` sessions) from and the URL they dial
        back to. ``None`` disables managed hosts (a
        ``host_type="managed"`` create fails with a clear error).
        Managed-host credentials live on the ``hosts`` table, so no
        extra store is wired.
    :param github_config: Parsed GitHub App configuration
        (:class:`omnigent.server.github_app.GitHubAppConfig`) enabling
        the per-user "Connect GitHub" flow. ``None`` disables the
        integration (the connect UI is hidden and the routes stay
        unmounted).
    :param github_store: Persistence for per-user GitHub connections
        (:class:`omnigent.connections.github.GithubConnectionStore`).
        Required alongside ``github_config`` to enable the integration;
        wired together by ``create_app``'s caller.
    :param sharing_mode: Server policy for creating new session
        permission grants (see :class:`SharingMode`): ``ON`` allows
        grants at any level plus public/workspace read, ``READ_ONLY``
        caps grants at read (edit/manage rejected with 403),
        ``RESTRICTED_READ_ONLY`` additionally blocks sharing a session
        whose working directory is a home or root directory, and ``OFF``
        rejects all new grants (403). Only *new* grants are gated —
        revoke/list, self-ownership grants, and existing grants are
        unaffected in every mode. Accepts a static :class:`SharingMode`,
        a zero-arg callable resolved per request (for deployments that
        flip the policy at runtime), or ``None`` — which defaults from
        the ``OMNIGENT_SHARING_MODE`` env var
        (``on``/``read_only``/``restricted_read_only``/``off``), failing
        open to ``ON`` when unset or unrecognized. Reported by
        ``GET /v1/info`` as ``sharing_mode`` so the web app can gate its
        Share controls to match.
    :param feature_flags: Optional immutable release-feature snapshot.
        When omitted, resolves the comma-separated ``OMNIGENT_FEATURES``
        enabled set once at application construction.
    :param extension_state: Optional pre-resolved installed-extension registry.
        When omitted, entry points are discovered once at application
        construction and the process-cached state is reused thereafter.
    :param public_sharing: Whether public (anyone-with-the-link) read
        access may be granted — i.e. whether the ``__public__`` grant is
        allowed. Orthogonal to ``sharing_mode``: a server can keep normal
        user-to-user sharing on while disabling public links. When
        disabled, granting ``__public__`` is rejected (403) and the Share
        modal hides the "Public access" toggle; existing public grants
        are unaffected. Accepts a static bool, a zero-arg callable
        resolved per request, or ``None`` — which defaults from the
        ``OMNIGENT_PUBLIC_SHARING`` env var (enabled unless explicitly
        falsy — ``0``/``false``/``no``/``off``), failing open to enabled
        when unset. Reported by ``GET /v1/info`` as
        ``public_sharing_enabled``.
    :param public_sharing_max_level: Maximum effective ``__public__`` permission,
        ``"read"`` (default) or ``"edit"``. Edit requires authenticated multi-user
        access, including accounts, OIDC and trusted-header deployments.
        ``None`` uses ``OMNIGENT_PUBLIC_SHARING_MAX_LEVEL`` with a file-backed
        admin override. A static value or callable is deployment-managed.
        The live ceiling also limits stored grants, without upgrading Read.
    :param default_public_sessions: Which new sessions start with a public
        read grant: ``"off"`` (all private), ``"sandbox"`` (managed cloud
        sandbox sessions only) or ``"all"``. Same shape as ``public_sharing``:
        ``None`` reads ``OMNIGENT_DEFAULT_PUBLIC_SESSIONS`` (default ``off``)
        with an admin-editable file override; a static value or callable is
        authoritative. Never grants past ``sharing_mode``/``public_sharing``.
    :param filesystem_attachment_allowed_extensions: Which uploads native
        Claude Code and Codex sessions receive as files: a list of extensions,
        ``[]`` for none, or ``"*"`` for everything that can't be inlined (see
        :func:`~omnigent.server.server_config.parse_filesystem_attachment_policy`).
        A callable is evaluated per request. ``None`` uses the server config
        key of the same name, read at startup.
    :param server_config: Resolved non-secret server settings. The optional
        ``session_title_instructions`` string augments the isolated automatic
        title prompt. ``None`` loads the standard server config.
    :param base_path: Public URL prefix the server is served under by a
        reverse proxy, e.g. ``"/proxy/6767"`` (code-server port proxy).
        ``None`` reads ``OMNIGENT_WEB_BASE_PATH``; empty/``"/"`` is a normal
        root deployment.
    :param host_sharded: Whether replicas sit behind a router that keys host
        and runner tunnels by host_id. When ``True``, a host-scoped request
        for a live host whose tunnel is on another replica returns 400
        ``wrong_replica``; otherwise it returns 409 "host is offline". The
        400 names the slice key to resend with, or says to resend without it
        when the request was already keyed to the host.
    :returns: A fully configured :class:`FastAPI` application.
    :raises ValueError: If ``permission_store`` is provided
        without an ``auth_provider``.
    """
    if permission_store is not None and auth_provider is None:
        raise ValueError("auth_provider is required when permission_store is provided")
    annotation_enabled = False
    annotation_storage_supported = False
    api_keys_enabled = False
    connected_apps_enabled = False

    # Public base path for serving behind a subpath reverse proxy (issue
    # #1031). Falls back to OMNIGENT_WEB_BASE_PATH so Docker/PaaS entrypoints
    # pick it up without threading a kwarg. Empty → root deployment (default).
    resolved_base_path = _normalize_base_path(
        base_path if base_path is not None else os.environ.get("OMNIGENT_WEB_BASE_PATH")
    )

    from omnigent.server.server_config import (
        automation_trigger_poll_minutes,
        load_api_keys,
        load_branding_snapshot,
        load_picker_curation,
        load_server_config,
        read_only_code_hosts,
        session_title_instructions,
        succession_carry_question_cards,
    )

    resolved_server_config = load_server_config() if server_config is None else server_config
    from omnigent.server.telemetry_settings import (
        TelemetrySettings,
        TelemetrySettingsUpdate,
        UsageTelemetryMiddleware,
    )
    from omnigent.telemetry.client import ServerUsageTelemetry

    telemetry_settings = TelemetrySettings(resolved_server_config)
    from omnigent.runtime import telemetry

    resolved_boot_telemetry = (
        telemetry_settings.enabled()
        if telemetry_enabled_at_start is None
        else telemetry_enabled_at_start
    )
    telemetry.init(
        os.environ.get("OTEL_SERVICE_NAME") or "omni-server",
        server_opted_in=resolved_boot_telemetry,
    )
    usage_telemetry = ServerUsageTelemetry(telemetry_settings.enabled)
    telemetry_write_lock = asyncio.Lock()
    from omnigent.server.auth import UnifiedAuthProvider

    if "api_keys" in resolved_server_config:
        api_keys = load_api_keys(
            resolved_server_config,
            os.environ
            if isinstance(auth_provider, UnifiedAuthProvider)
            and auth_provider._source == "accounts"
            else {},
        )
        if isinstance(auth_provider, UnifiedAuthProvider):
            auth_provider.set_api_keys(api_keys)
        elif api_keys:
            _logger.warning("api_keys ignored without accounts authentication")
    branding_snapshot = load_branding_snapshot(resolved_server_config)
    picker_curation = load_picker_curation(resolved_server_config)
    title_instructions = session_title_instructions(resolved_server_config)
    trigger_poll_minutes = automation_trigger_poll_minutes(resolved_server_config)
    read_only_hosts = read_only_code_hosts(resolved_server_config)
    resolved_feature_flags = feature_flags or resolve_feature_flags()
    if harness_install is None:
        app_harness_install: bool | Callable[[], bool] = resolved_feature_flags.enabled(
            Feature.HARNESS_INSTALL
        )
    else:
        app_harness_install = harness_install
    app_mcp_disabled_servers = (
        resolved_feature_flags.enabled(Feature.MCP_DISABLED_SERVERS)
        if mcp_disabled_servers is None
        else mcp_disabled_servers
    )
    automations_enabled = resolved_feature_flags.enabled(Feature.AUTOMATIONS)
    automations_v2_enabled = resolved_feature_flags.enabled(Feature.AUTOMATIONS_V2)
    # Without a store there are no automations, so neither mode starts a scheduler.
    if automations_enabled and automations_v2_enabled and scheduled_task_store is not None:
        if not isinstance(scheduled_task_store, ScheduledTaskDispatchStore):
            raise TypeError(
                "The configured scheduled task store does not implement the operations needed "
                "to claim runs and manage startup leases. Use a store that implements "
                "ScheduledTaskDispatchStore, or disable automations_v2 to use the "
                "existing scheduler."
            )
        scheduled_task_store.check_dispatch_support()
    scheduler_settings = resolved_server_config.get("scheduled_task_scheduler")
    if not automations_v2_enabled:
        scheduler_settings = (
            {"startup_retry_seconds": scheduler_settings["startup_retry_seconds"]}
            if isinstance(scheduler_settings, dict)
            and "startup_retry_seconds" in scheduler_settings
            else {}
        )
    dispatch_config = (
        scheduled_task_scheduler_config
        if scheduled_task_scheduler_config is not None
        else ScheduledTaskSchedulerConfig.model_validate(
            {} if scheduler_settings is None else scheduler_settings
        )
    )
    if isinstance(scheduled_task_store, ScheduledTaskDispatchStore):
        scheduled_task_store.configure_dispatch(automations_v2_enabled)
    resolved_extension_state = _resolve_extension_state(extension_state)
    extension_bundles, extension_asset_errors = _resolve_extension_assets(resolved_extension_state)

    # First-boot admin bootstrap for the accounts auth provider.
    # Runs before any route is mounted so the login page is never
    # served against an empty user table (avoids the Immich-style
    # land-grab race — see designs/oss-cuj/01-research-summary.md
    # §2.2.1). Guarded on (a) accounts source active, (b)
    # auth_provider wired in, and (c) account_store passed in.
    #
    # account_store is an EXPLICIT parameter (not constructed in
    # here) so a hosted deployment can opt out of accounts
    # persistence entirely by passing None — even when it happens
    # to deploy with the accounts code on disk. Without this gate
    # the create_app factory would force every consumer to carry
    # an AccountStore, defeating the whole "accounts is opt-in"
    # framing.
    _bootstrap_result = None  # populated below for the lifespan hook
    if auth_provider is not None and account_store is not None:
        from omnigent.server.auth import UnifiedAuthProvider

        if isinstance(auth_provider, UnifiedAuthProvider) and auth_provider._source == "accounts":
            from omnigent.server.accounts_bootstrap import bootstrap_admin

            _accounts_cfg = auth_provider._accounts_config
            if _accounts_cfg is None:
                raise ValueError("accounts auth provider requires accounts_config")
            _bootstrap_result = bootstrap_admin(
                account_store,
                init_admin_password=_accounts_cfg.init_admin_password,
                base_url=_accounts_cfg.base_url,
                session_ttl_hours=_accounts_cfg.session_ttl_hours,
                cookie_secret=_accounts_cfg.cookie_secret,
            )

    from omnigent.runner.routing import RunnerRouter
    from omnigent.runner.transports.ws_tunnel.frames import RUNNER_IDLE_SHUTDOWN_CLOSE_REASON
    from omnigent.runner.transports.ws_tunnel.registry import RunnerSession, TunnelRegistry
    from omnigent.server.host_registry import HostConnection, HostRegistry, RunnerExitReports
    from omnigent.server.routes._host_launch import configure_host_sharding

    configure_host_sharding(host_sharded)
    # A tunnel this replica retires on purpose is a handoff, not a lost runner.
    tunnel_registry = TunnelRegistry(
        on_retire=shutdown_state.note_runner_tunnel_retired,
        on_work_dispatched=managed_host_keepalive.record_work_dispatched,
    )
    host_registry = HostRegistry(
        mcp_disabled_servers=app_mcp_disabled_servers, feature_flags=resolved_feature_flags
    )
    runner_router = RunnerRouter(
        registry=tunnel_registry,
        conversation_store=conversation_store,
        # host_registry answers "is the host on this replica"; host_store adds
        # the "is it alive anywhere" gate. Together they classify a wrong-replica
        # miss (re-addressable WRONG_REPLICA) apart from a genuinely offline
        # runner (RUNNER_UNAVAILABLE) — a host reaped locally but dead everywhere
        # is the latter, not a false wrong-replica.
        host_registry=host_registry,
        host_store=host_store,
        agent_store=agent_store,
        agent_cache=agent_cache,
    )
    from omnigent.server.archive_close import ArchiveCloseCoordinator
    from omnigent.server.cli_release_store import CliReleaseIntentStore

    cli_release_intent_store = CliReleaseIntentStore(
        conversation_store.conversation_storage_location or conversation_store.storage_location
    )
    archive_close_coordinator = ArchiveCloseCoordinator(
        conversation_store=conversation_store,
        host_store=host_store,
        host_registry=host_registry,
        runner_router=runner_router,
        intent_store=cli_release_intent_store,
        sandbox_config=sandbox_config,
    )
    cli_retention_coordinator = None
    if host_store is not None:
        from omnigent.server.cli_retention import CliRetentionCoordinator

        cli_retention_coordinator = CliRetentionCoordinator(
            host_store=host_store,
            conversation_store=conversation_store,
            runner_router=runner_router,
            intent_store=cli_release_intent_store,
            release_coordinator=archive_close_coordinator,
            host_registry=host_registry,
        )
        archive_close_coordinator.set_host_lock_provider(cli_retention_coordinator.lease_for_host)
    archive_close_coordinator.set_project_host_binding_store(project_host_binding_store)
    archive_close_coordinator.set_archive_preferences(user_preferences_store, permission_store)
    from omnigent.server.subtree_cancel import SubtreeCancelCoordinator

    subtree_cancel_coordinator = SubtreeCancelCoordinator(
        conversation_store=conversation_store,
        runner_router=runner_router,
        host_registry=host_registry,
        peer_message_store=peer_message_store,
        tunnel_registry=tunnel_registry,
    )
    from omnigent.server.admin_list import resolve_data_dir
    from omnigent.server.agent_quota import AgentQuotaService, UsageStorageUnavailableError
    from omnigent.server.routes.agent_quota import create_agent_quota_router
    from omnigent.server.routes.test_environments import create_test_environments_router
    from omnigent.server.routes.test_results import create_test_results_router
    from omnigent.server.server_config import (
        attention_hub_enabled,
        task_board_enabled,
        task_board_native_attention_enabled,
        usage_evidence_body_limit,
        usage_evidence_retention_days,
        usage_import_body_limit,
        usage_otlp_body_limit,
        usage_request_source,
        usage_requests_body_limit,
        usage_requests_max_rows,
        usage_requests_retention_days,
    )
    from omnigent.server.server_config import usage_enabled as usage_module_enabled
    from omnigent.server.usage_evidence import UsageEvidenceService
    from omnigent.server.usage_price_source import UsagePriceSource
    from omnigent.stores.usage_evidence_store import UsageEvidenceStore
    from omnigent.stores.usage_hours_store import (
        UsageHoursRecorder,
        UsageHoursStore,
        configure_usage_hours,
    )
    from omnigent.stores.usage_pool_store import UsagePoolStore
    from omnigent.stores.usage_pricing_store import UsagePricingStore
    from omnigent.stores.usage_project_rollup_store import UsageProjectRollupStore
    from omnigent.stores.usage_quota_closings import UsageQuotaClosingStore
    from omnigent.stores.usage_requests_store import UsageRequestsStore
    from omnigent.stores.usage_snapshot_store import UsageSnapshotStore
    from omnigent.usage.activity import MarkSettings

    usage_config = resolved_server_config.get("usage") or {}
    raw_mark = usage_config.get("mark") if isinstance(usage_config, dict) else None
    try:
        usage_mark = MarkSettings.model_validate(raw_mark or {})
    except ValidationError:
        _logger.warning("Invalid usage.mark configuration; using defaults")
        usage_mark = MarkSettings()
    usage_requests_retention = usage_requests_retention_days(resolved_server_config)
    usage_requests_limit = usage_requests_max_rows(resolved_server_config)
    usage_requests_bytes = usage_requests_body_limit(resolved_server_config)
    usage_hours_store = UsageHoursStore(conversation_store.storage_location)
    usage_project_rollup_store = UsageProjectRollupStore(conversation_store.storage_location)
    conversation_store.project_usage_store = usage_project_rollup_store
    usage_requests_store = UsageRequestsStore(conversation_store.storage_location)
    usage_evidence_service = UsageEvidenceService(
        UsageEvidenceStore(conversation_store.storage_location),
        usage_evidence_retention_days(resolved_server_config),
        hours_store=usage_hours_store,
        requests_store=usage_requests_store,
        requests_retention_days=usage_requests_retention,
    )
    host_registry.connection_observer = usage_evidence_service.host_connection
    usage_price_source = UsagePriceSource(
        UsageSnapshotStore(conversation_store.storage_location),
        usage_hours_store,
        resolve_data_dir(),
    )
    agent_quota_service = AgentQuotaService(
        conversation_store,
        permission_store,
        user_preferences_store,
        host_registry,
        host_store,
        UsageSnapshotStore(conversation_store.storage_location),
        usage_enabled=usage_module_enabled(resolved_server_config),
        hours_store=usage_hours_store,
        requests_store=usage_requests_store,
        pool_store=UsagePoolStore(conversation_store.storage_location),
        pricing_store=UsagePricingStore(conversation_store.storage_location),
        quota_closing_store=UsageQuotaClosingStore(conversation_store.storage_location),
        event_store=usage_evidence_service.store,
        mark_settings=usage_mark,
        agent_store=agent_store,
        agent_cache=agent_cache,
    )
    usage_evidence_service.on_prices_changed = agent_quota_service.invalidate_read_cache
    usage_price_source.on_prices_changed = lambda: agent_quota_service.invalidate_read_cache(None)

    def _host_login_kind(host_id: str, agent_key: str | None) -> str | None:
        """The login kind a live host reported for one agent, if any."""
        if not agent_key:
            return None
        conn = host_registry.get(host_id)
        accounts = conn.hello.harness_accounts if conn is not None else None
        account = accounts.get(agent_key) if accounts else None
        if not isinstance(account, dict):
            return None
        # Provider inventories do not identify the provider a session used.
        # In particular, Pi may route through a separately billed gateway.
        if agent_key not in {"claude", "codex"}:
            return None
        if conn is not None:
            from omnigent.gateway_inference import gateway_inference_state

            if (
                gateway_inference_state(conn.hello.gateway_inference, f"{agent_key}-native")
                is True
            ):
                return None
        if agent_key == "claude":
            method = account.get("auth_method")
            if method == "claudeai":
                return "subscription"
            return "api_key" if method == "api_key" else None
        kind = account.get("kind")
        known = {"api_key", "chatgpt"}
        return kind if isinstance(kind, str) and kind in known else None

    configure_usage_hours(
        UsageHoursRecorder(
            usage_hours_store,
            enabled=usage_module_enabled(resolved_server_config),
            login_kind=_host_login_kind,
        )
    )
    from omnigent.server.standing_approval import StandingApprovalService

    standing_approval_service = StandingApprovalService(
        conversation_store, permission_store, user_preferences_store, project_store
    )
    from omnigent.entities import Conversation
    from omnigent.server.builtin_agent_prompts import session_instructions_override
    from omnigent.server.session_collab import collab_owner_for

    def _instructions_override(conversation: Conversation) -> str | None:
        return session_instructions_override(
            conversation,
            owner=collab_owner_for(conversation, conversation_store, permission_store),
            agent_store=agent_store,
            agent_cache=agent_cache,
            preferences=user_preferences_store,
        )

    def _allow_terminals(
        conversation: Conversation, *, harness_override: str | None = None
    ) -> bool:
        from omnigent.server.routes._sessions.helpers import resolve_session_allow_terminals

        return resolve_session_allow_terminals(
            conversation,
            conversation_store=conversation_store,
            permission_store=permission_store,
            agent_store=agent_store,
            agent_cache=agent_cache,
            user_preferences_store=user_preferences_store,
            harness_override=harness_override,
        )

    from omnigent.server.model_resolution import resolve_session_model

    runner_session_initializer = RunnerSessionInitializer(
        tunnel_registry,
        server_version=_server_version(),
        quota_resolver=agent_quota_service.line,
        session_choice_resolver=agent_quota_service.session_choice_line,
        standing_approval_resolver=standing_approval_service.line,
        instructions_override_resolver=_instructions_override,
        model_resolution_resolver=partial(
            resolve_session_model,
            conversations=conversation_store,
            permissions=permission_store,
            agents=agent_store,
            agent_cache=agent_cache,
            preferences=user_preferences_store,
            catalogs=host_model_catalog_cache_store,
        ),
        peer_messaging_enabled=resolved_feature_flags.enabled(Feature.SESSION_PEER_MESSAGING),
        peer_messaging_resolver=partial(
            session_peer_enabled,
            flag_on=resolved_feature_flags.enabled(Feature.SESSION_PEER_MESSAGING),
            conversation_store=conversation_store,
            permission_store=permission_store,
            prefs_store=user_preferences_store,
        ),
        allow_terminals_resolver=_allow_terminals,
        conversation_store=conversation_store,
        file_store=file_store,
        agent_store=agent_store,
        project_repository_store=project_repository_store,
        project_host_binding_store=project_host_binding_store,
        agent_cache=agent_cache,
    )
    user_settings_store = open_user_settings_store(conversation_store)
    background_title_coordinator = BackgroundSessionTitleCoordinator(
        conversation_store,
        RunnerBackgroundTitleGenerator(runner_router),
        additional_instructions=title_instructions,
        user_instructions=(
            None
            if user_settings_store is None
            else session_owner_title_instructions(
                user_settings_store, conversation_store, single_user=auth_provider is None
            )
        ),
    )
    pull_request_refresher = session_pull_requests.PullRequestRefresher()
    # Shared between the host tunnel (which records ``host.runner_exited``
    # reports from daemons) and the runner status endpoint (which surfaces
    # them to clients waiting for a launched runner to connect).
    runner_exit_reports = RunnerExitReports()
    # AP-server-side MCP proxy pool. Manages connections to agents'
    # external MCP servers on behalf of the
    # ``POST /v1/sessions/{id}/mcp`` endpoint. Created here (before the
    # lifespan and before the sessions router is registered) so the same
    # object is closed by the lifespan and held by the router closure.
    # ``ServerMcpPool.__init__`` is synchronous and safe to call outside
    # a running event loop.
    _mcp_pool = ServerMcpPool()
    server_metrics = ServerPerformanceMetrics()
    server_metrics_otel = ServerMetricsOtelPublisher()

    @asynccontextmanager
    async def _run_lifespan(
        app_inst: FastAPI,
    ) -> AsyncIterator[None]:
        """FastAPI lifespan: start/stop the harness process manager
        and tear down the tmux terminal registry on shutdown.

        On startup: construct + start the
        :class:`HarnessProcessManager` and stash it on
        ``app.state.harness_process_manager`` for workflow
        dispatch to use when routing through the harness contract
        (see ``designs/SERVER_HARNESS_CONTRACT.md`` §Process
        management).

        On shutdown: shut down the harness process manager (which
        terminates every per-conversation runner subprocess and
        cleans up the per-AP-instance dir) and close every live
        tmux terminal in the :class:`TerminalRegistry`. Terminal
        cleanup is best-effort with per-instance timeouts; see
        ``designs/OMNIGENT_TERMINAL_BRIDGE.md`` §4.4.

        :param app_inst: The FastAPI app, used to attach
            per-AP state via ``app_inst.state.*``.
        """
        # Inventory once before accepting requests; no request-path scanning.
        rollout = resolved_server_config.get("session_peer_reach")
        if isinstance(rollout, dict) and rollout.get("enabled") is True:
            from omnigent.server.peer_rollout import legacy_queues_empty

            discussion = getattr(app_inst.state, "discussion_store", None)
            queues_empty = await asyncio.to_thread(
                legacy_queues_empty,
                getattr(conversation_store, "_conv_engine", None),
                getattr(discussion, "_engine", None),
            )
            app_inst.state.session_peer_reach_ready = peer_reach_activation_ready(
                deployment_opt_in=True,
                all_replicas_verified=(
                    rollout.get("all_replicas_verified") is True
                    and rollout.get("legacy_runner_queues_drained") is True
                ),
                legacy_inventory_complete=queues_empty,
            )
        # Bump AnyIO default thread limiter from 40 → 200; every
        # ``asyncio.to_thread`` and FastAPI sync route grabs one.
        from anyio import to_thread as _to_thread

        _to_thread.current_default_thread_limiter().total_tokens = 200
        # Apply OMNIGENT_LOG_LEVEL to the omnigent namespace after
        # uvicorn's dictConfig runs (dictConfig resets existing handlers,
        # making a pre-run basicConfig call ineffective).
        import os as _os

        _log_level_name = _os.environ.get("OMNIGENT_LOG_LEVEL", "INFO").upper()
        logging.getLogger("omnigent").setLevel(getattr(logging, _log_level_name, logging.INFO))

        harness_pm = HarnessProcessManager()
        await harness_pm.start()
        # Store on both ``app.state`` (canonical, accessible from
        # routes) AND a runtime-module global (workflows access it
        # via ``get_harness_process_manager()`` because workflows
        # can't easily receive non-serializable args).
        app_inst.state.harness_process_manager = harness_pm
        set_harness_process_manager(harness_pm)

        set_runner_router(runner_router)
        await archive_close_coordinator.start()
        subtree_cancel_coordinator.bind_runtime(
            scheduled_task_store=getattr(app_inst.state, "scheduled_task_store", None),
            startup_inputs=getattr(app_inst.state, "startup_inputs", None),
            host_load_inputs=getattr(app_inst.state, "host_load_inputs", None),
            host_load_queue=getattr(app_inst.state, "host_load_queue", None),
            host_session_recoverer=getattr(app_inst.state, "host_session_recoverer", None),
        )
        await subtree_cancel_coordinator.start()

        # Best-effort succession resume: a crash between phases leaves a
        # receipt the startup pass advances. Never awaited, so a slow runner
        # round-trip cannot delay boot.
        from omnigent.server.session_succession import resume_unfinished_successions

        succession_resume_task = asyncio.create_task(
            resume_unfinished_successions(
                conversation_store=conversation_store,
                runner_router=runner_router,
                peer_message_store=peer_message_store,
                scheduled_task_store=scheduled_task_store,
                archive_cleanup=archive_close_coordinator,
                runner_exit_reports=runner_exit_reports,
            ),
            name="succession-startup-resume",
        )

        from omnigent.server.routes.sessions import (
            configure_elicitation_source_resolver,
            configure_subagent_block_notifier,
        )
        from omnigent.server.routes.sessions.routes_hooks import restore_detached_cards

        # Name the child, agent, host and cwd on cards mirrored into an
        # ancestor's stream/snapshot (and in the parent's wake notice).
        configure_elicitation_source_resolver(
            agent_store,
            host_store,
            agent_cache,
        )
        # Reopen the previous process's detached cards before serving, so an
        # answer can find its card. Ahead of the notifier: their parents were
        # already woken once.
        try:
            await restore_detached_cards(conversation_store, runner_router, app_state=app.state)
        except Exception:
            _logger.exception("Restoring detached cards failed; continuing startup")
        # Wake a blocked sub-agent's immediate parent: hooks
        # ``pending_elicitations.record_publish`` to post a ``[System: …]``
        # notice to the parent's ``/events``. Uninstalled at teardown so a
        # fresh app instance doesn't inherit a prior run's observer (matters
        # for multi-app test setups).
        _uninstall_subagent_block_notifier = configure_subagent_block_notifier(
            conversation_store,
            runner_router,
            agent_store=agent_store,
            peer_message_store=peer_message_store,
            feature_flags=resolved_feature_flags,
        )

        from omnigent.runner.resource_registry import (
            SessionResourceRegistry,
        )
        from omnigent.runtime import set_resource_registry

        resource_reg = SessionResourceRegistry(
            terminal_registry=get_terminal_registry(),
        )
        set_resource_registry(resource_reg)

        # Install the tunnel-backed WS factory so browser terminal
        # attach can proxy frames over the same persistent WebSocket
        # the runner already uses for HTTP.
        from omnigent.server._runner_ws_tunnel import (
            make_direct_attach_resolver,
            make_tunnel_ws_factory,
        )

        set_runner_ws_factory(make_tunnel_ws_factory(runner_router, tunnel_registry))
        # Companion resolver: lets the terminals API surface a runner's
        # advertised loopback attach endpoint so a browser on the same
        # machine can skip the relay entirely.
        set_runner_direct_attach_resolver(
            make_direct_attach_resolver(runner_router, tunnel_registry)
        )

        # MCP execution moved to the runner (designs/RUNNER_MCP.md);
        # SessionFilesystemRegistry moved to the runner. Both
        # warmup blocks deleted here.

        if default_agents_seeded:
            app_inst.state.suppressed_agent_names = suppressed_agent_names
        else:
            app_inst.state.suppressed_agent_names = _ensure_default_agents(
                agent_store, artifact_store, agent_cache
            )
        # Seeding writes the bundled prompt; an admin's override replaces it.
        try:
            app_inst.state.reseed_proactive_agent(only_if_overridden=True)
        except Exception:
            _logger.exception("Could not apply the proactive agent's prompt override")
        # The roster exists either way, so the check does not depend on seeding here.
        _warn_on_empty_picker_restriction(
            agent_store, picker_curation, app_inst.state.suppressed_agent_names
        )

        # Populate the policy registry (builtins + user-configured
        # modules) so GET /v1/policy-registry serves the catalog.
        from omnigent.policies.registry import load_registry

        load_registry(extra_modules=policy_modules)

        # Accounts first-run: open the browser after uvicorn has bound
        # the port. bootstrap_admin sets open_url to the loopback base
        # URL on a needs-setup boot so the browser lands on the
        # Create-admin form. Gated on (a) bootstrap asked for an open,
        # and (b) the auto-open env var is truthy (default ON; CLI
        # passes OMNIGENT_ACCOUNTS_AUTO_OPEN=0 for --no-open). Broad
        # try so a missing display / browser never blocks startup.
        if _bootstrap_result is not None and _bootstrap_result.open_url:
            from omnigent.server.auth import env_var_is_truthy

            if env_var_is_truthy("OMNIGENT_ACCOUNTS_AUTO_OPEN", default=True):
                import webbrowser

                try:
                    webbrowser.open(_bootstrap_result.open_url)
                except Exception as exc:  # noqa: BLE001
                    _logger.warning(
                        "accounts: auto-open browser failed (%s) — open the "
                        "server URL in a browser instead",
                        exc,
                    )

        metrics_publish_task = asyncio.create_task(
            publish_server_metrics_periodically(
                server_metrics,
                otel_publisher=server_metrics_otel,
            )
        )
        usage_price_task: asyncio.Task[None] | None = None
        usage_evidence_task: asyncio.Task[None] | None = None
        usage_prewarm_task: asyncio.Task[None] | None = None
        usage_periodic_prewarm_task: asyncio.Task[None] | None = None
        usage_rewarm_tasks: dict[tuple[int, str], asyncio.Task[None]] = {}
        usage_rewarm_dirty: set[tuple[int, str]] = set()
        usage_prewarm_lock = asyncio.Lock()
        if agent_quota_service.usage_enabled:
            await asyncio.to_thread(usage_evidence_service.import_report_logs)
            usage_evidence_task = asyncio.create_task(
                usage_evidence_service.run_retention(), name="usage-evidence-retention"
            )
            await asyncio.to_thread(usage_price_source.load)
            usage_price_task = asyncio.create_task(
                usage_price_source.run(), name="usage-price-source"
            )
            running_loop = asyncio.get_running_loop()

            async def _run_prewarm_pass() -> None:
                from omnigent.usage.analysis_v2 import (
                    discover_prewarm_scopes,
                    prewarm_owner_usage_caches,
                )

                scopes = await asyncio.to_thread(
                    discover_prewarm_scopes, agent_quota_service, usage_evidence_service
                )
                for ws_id, scope_owner in scopes:
                    try:
                        await asyncio.to_thread(
                            prewarm_owner_usage_caches,
                            agent_quota_service,
                            scope_owner,
                            evidence=usage_evidence_service,
                            scheduled_task_store=scheduled_task_store,
                            preferences_store=user_preferences_store,
                            workspace_id=ws_id,
                            include_board=True,
                            include_analysis=False,
                            yield_interval_s=0.01,
                        )
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        _logger.warning(
                            "Usage board cache prewarm failed for %s",
                            scope_owner,
                            exc_info=True,
                        )
                _logger.info("Usage board cache prewarmed (%d scope(s))", len(scopes))
                await asyncio.sleep(0.5)
                for ws_id, scope_owner in scopes:
                    try:
                        await asyncio.to_thread(
                            prewarm_owner_usage_caches,
                            agent_quota_service,
                            scope_owner,
                            evidence=usage_evidence_service,
                            scheduled_task_store=scheduled_task_store,
                            preferences_store=user_preferences_store,
                            workspace_id=ws_id,
                            include_board=False,
                            include_analysis=True,
                            yield_interval_s=0.01,
                        )
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        _logger.warning(
                            "Usage analysis cache prewarm failed for %s",
                            scope_owner,
                            exc_info=True,
                        )
                _logger.info("Usage analysis cache prewarmed (%d scope(s))", len(scopes))

            async def _startup_prewarm() -> None:
                try:
                    async with usage_prewarm_lock:
                        await _run_prewarm_pass()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    _logger.warning("Usage cache prewarm failed", exc_info=True)

            async def _periodic_prewarm_loop() -> None:
                while True:
                    await asyncio.sleep(240.0)
                    if usage_prewarm_lock.locked():
                        continue
                    try:
                        async with usage_prewarm_lock:
                            await _run_prewarm_pass()
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        _logger.debug("Periodic usage cache prewarm failed", exc_info=True)

            async def _debounced_rewarm(ws_id: int, scope_owner: str) -> None:
                from omnigent.usage.analysis_v2 import prewarm_owner_usage_caches

                key = (ws_id, scope_owner)
                try:
                    while True:
                        usage_rewarm_dirty.discard(key)
                        await asyncio.sleep(2.0)
                        if key in usage_rewarm_dirty:
                            continue
                        try:
                            async with usage_prewarm_lock:
                                await asyncio.to_thread(
                                    prewarm_owner_usage_caches,
                                    agent_quota_service,
                                    scope_owner,
                                    evidence=usage_evidence_service,
                                    scheduled_task_store=scheduled_task_store,
                                    preferences_store=user_preferences_store,
                                    workspace_id=ws_id,
                                    include_board=True,
                                    include_analysis=False,
                                    yield_interval_s=0.01,
                                )
                        except asyncio.CancelledError:
                            raise
                        except Exception:
                            _logger.debug(
                                "Usage board rewarm skipped for %s", scope_owner, exc_info=True
                            )
                        if key in usage_rewarm_dirty:
                            continue
                        await asyncio.sleep(0.5)
                        if key in usage_rewarm_dirty:
                            continue
                        try:
                            async with usage_prewarm_lock:
                                await asyncio.to_thread(
                                    prewarm_owner_usage_caches,
                                    agent_quota_service,
                                    scope_owner,
                                    evidence=usage_evidence_service,
                                    scheduled_task_store=scheduled_task_store,
                                    preferences_store=user_preferences_store,
                                    workspace_id=ws_id,
                                    include_board=False,
                                    include_analysis=True,
                                    yield_interval_s=0.01,
                                )
                        except asyncio.CancelledError:
                            raise
                        except Exception:
                            _logger.debug(
                                "Usage analysis rewarm skipped for %s",
                                scope_owner,
                                exc_info=True,
                            )
                        if key not in usage_rewarm_dirty:
                            break
                except asyncio.CancelledError:
                    raise
                finally:
                    current = usage_rewarm_tasks.get(key)
                    if current is asyncio.current_task():
                        usage_rewarm_tasks.pop(key, None)
                    usage_rewarm_dirty.discard(key)

            def _schedule_rewarm(ws_id: int, scope_owner: str) -> None:
                def start_task() -> None:
                    if running_loop.is_closed():
                        return
                    key = (ws_id, scope_owner)
                    usage_rewarm_dirty.add(key)
                    existing = usage_rewarm_tasks.get(key)
                    if existing is not None and not existing.done():
                        return
                    usage_rewarm_tasks[key] = running_loop.create_task(
                        _debounced_rewarm(ws_id, scope_owner),
                        name=f"usage-cache-rewarm-{scope_owner}",
                    )

                with suppress(RuntimeError):
                    running_loop.call_soon_threadsafe(start_task)

            agent_quota_service.read_cache.set_on_bump(_schedule_rewarm)
            usage_prewarm_task = asyncio.create_task(
                _startup_prewarm(), name="usage-cache-prewarm"
            )
            usage_periodic_prewarm_task = asyncio.create_task(
                _periodic_prewarm_loop(), name="usage-cache-periodic-prewarm"
            )

        async def _usage_flush_loop() -> None:
            while True:
                await asyncio.sleep(60.0)
                await asyncio.to_thread(agent_quota_service.flush)

        usage_flush_task = asyncio.create_task(_usage_flush_loop(), name="usage-snapshot-flush")

        async def _quota_line_loop() -> None:
            from omnigent.server.session_choice_runtime import enforce_stop_lines

            while True:
                await asyncio.sleep(60.0)
                try:
                    await enforce_stop_lines(app_inst)
                except Exception:
                    _logger.exception("Quota stop line enforcement failed")

        quota_line_task = asyncio.create_task(_quota_line_loop(), name="quota-stop-lines")

        # System status: one tick loop rolls up host points, trims history and
        # evaluates findings; a second loop renews the fast-sampling lease for
        # hosts someone is watching. Both are no-ops without a host store.
        system_status_hub: Any = getattr(app_inst.state, "system_status", None)
        system_status_tick_task: asyncio.Task[None] | None = None
        system_status_fast_task: asyncio.Task[None] | None = None
        if system_status_hub is not None:
            from omnigent.host.frames import (
                CAP_RESOURCE_SNAPSHOT,
                HostResourceSamplingFrame,
                encode_host_frame,
            )
            from omnigent.server.system_status import FLUSH_EVERY_TICKS

            async def _system_status_tick_loop() -> None:
                ticks = 0
                while True:
                    await asyncio.sleep(60.0)
                    try:
                        tick_now = time.time()
                        server_disk_pct = await asyncio.to_thread(system_status_hub.disk_usage_pct)
                        server_status_poll = await asyncio.to_thread(
                            system_status_hub.poll_server_status, now=tick_now
                        )
                        system_status_hub.tick(
                            tick_now, server_disk_pct=server_disk_pct, poll_server=False
                        )
                        await app_inst.state.host_load_queue.tick(system_status_hub, app_inst)
                        host_load_notices = getattr(app_inst.state, "host_load_notices", None)
                        if host_load_notices is not None:
                            await host_load_notices.tick(
                                system_status_hub, app_inst, server_status_poll=server_status_poll
                            )
                        test_run_notices = getattr(app_inst.state, "test_run_notices", None)
                        if test_run_notices is not None:
                            await test_run_notices.tick(app_inst)
                        linked_terminals = getattr(app_inst.state, "linked_host_terminals", None)
                        if linked_terminals is not None:
                            await linked_terminals.sweep()
                        ticks += 1
                        if ticks % FLUSH_EVERY_TICKS == 0:
                            await system_status_hub.save_history()
                    except Exception:
                        _logger.exception("system-status tick failed; continuing")

            async def _system_status_fast_loop() -> None:
                while True:
                    try:
                        hosts = system_status_hub.fast_hosts(time.time())
                        if not hosts:
                            await system_status_hub.wait_for_viewer()
                            continue
                        for workspace_id, host_id in hosts:
                            conn = host_registry.get(host_id, workspace_id=workspace_id)
                            if (
                                conn is None
                                or CAP_RESOURCE_SNAPSHOT not in conn.hello.capabilities
                            ):
                                continue
                            try:
                                host_registry.send_text(
                                    conn,
                                    encode_host_frame(
                                        HostResourceSamplingFrame(interval_s=10, lease_s=40)
                                    ),
                                )
                            except ConnectionError:
                                continue
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        _logger.exception("system-status fast-mode loop failed; continuing")
                    await asyncio.sleep(10.0)

            system_status_tick_task = asyncio.create_task(
                _system_status_tick_loop(), name="system-status-tick"
            )
            system_status_fast_task = asyncio.create_task(
                _system_status_fast_loop(), name="system-status-fast"
            )

        # A deleted account's space cleanup noted while spaces were off goes on once they
        # are on, without waiting for the next account deletion or registration.
        deleted_account_spaces = getattr(app_inst.state, "deleted_account_spaces", None)
        if deleted_account_spaces is not None and app_inst.state.spaces_available():
            try:
                await asyncio.to_thread(deleted_account_spaces.resume)
            except Exception:
                _logger.exception("Space cleanup of deleted accounts deferred at startup")

        # Beta hooks always join; each event passes its own scoped gate. Beta retention
        # runs only while the background gate is open, asked again before each run.
        def factory_background_open() -> bool:
            return deployment_gate_enabled(
                app.state.factory_background_gate, "factory_background_gate"
            )

        if app.state.factory is not None:
            app.state.factory.start_beta_hooks()
        app.state.factory_retention_task = (
            app.state.factory.start_beta_retention(enabled=factory_background_open)
            if app.state.factory is not None
            else None
        )
        # Runner ``runner_last_seen`` is refreshed per-tunnel from each
        # runner tunnel's ping loop (``runner_tunnel._ping_loop``), inside
        # that handler's ``workspace_scope`` — not from a lifespan sweep,
        # which would run context-free (default workspace) over a
        # workspace-blind registry and never stamp a multi-tenant row.

        # The release flag selects one scheduler for the lifetime of this server.
        scheduler_start_retry: asyncio.Task[None] | None = None
        scheduled_task_scheduler: ScheduledTaskScheduler | PersistentTaskScheduler | None = None
        if automations_enabled and scheduled_task_store is not None:
            from omnigent.server.scheduled.fire import (
                ClaimedRunExecutor,
                FireDeps,
                build_busy_until,
                build_on_fire,
                build_run_now,
                build_session_busy,
            )

            fire_deps = FireDeps(
                scheduled_task_store=scheduled_task_store,
                agent_store=agent_store,
                conversation_store=conversation_store,
                permission_store=permission_store,
                policy_store=policy_store,
                host_store=host_store,
                host_registry=host_registry,
                agent_cache=agent_cache,
                runner_router=runner_router,
                tunnel_registry=tunnel_registry,
                file_store=file_store,
                artifact_store=artifact_store,
                # Managed-sandbox execution target: provision a fresh sandbox per
                # fire. ``managed_launches`` is created during app construction
                # (before this lifespan runs), so it is already on state here.
                sandbox_config=sandbox_config,
                managed_launches=app_inst.state.managed_launches,
                startup_inputs=app_inst.state.startup_inputs,
                app_state=app_inst.state,
                # Saved library Agents (``ca_`` ids) as task targets. Resolved
                # just below at mount time; this closure sees that value when
                # the lifespan runs.
                custom_agents_store=custom_agents_store,
                # Calling-defaults chain at fire time: the task's project
                # (owner-checked per fire), the owner's master table, and the
                # cached host catalogs for the offered check.
                project_store=project_store,
                preferences_store=user_preferences_store,
                catalog_store=host_model_catalog_cache_store,
                single_user_owner=RESERVED_USER_LOCAL if auth_provider is not None else None,
            )
            if not automations_v2_enabled:
                # Legacy Run now uses this fire path, including for paused tasks.
                # The database scheduler handles Run now itself.
                app_inst.state.scheduled_task_run_now = build_run_now(fire_deps)
                scheduled_task_scheduler = ScheduledTaskScheduler(
                    store=scheduled_task_store,
                    on_fire=build_on_fire(fire_deps),
                )
            else:
                assert isinstance(scheduled_task_store, ScheduledTaskDispatchStore)
                dispatch_hooks = scheduled_task_dispatch or ScheduledTaskDispatchHooks()
                executor = ClaimedRunExecutor(
                    fire_deps, fire_identity=dispatch_hooks.fire_identity
                )

                scheduled_task_scheduler = PersistentTaskScheduler(
                    store=scheduled_task_store,
                    on_fire=dispatch_hooks.on_fire or executor.fire,
                    on_expired=dispatch_hooks.on_expired or executor.recover,
                    owned_hosts=dispatch_hooks.owned_hosts,
                    dispatch_enabled=dispatch_hooks.dispatch_enabled,
                    poll_interval=dispatch_hooks.poll_interval,
                    # Skipping assumes the built-in executor's continued-session delivery.
                    busy_until=(
                        build_busy_until(fire_deps) if dispatch_hooks.on_fire is None else None
                    ),
                    session_busy=build_session_busy(fire_deps),
                    poll_seconds=dispatch_config.poll_seconds,
                    renewal_seconds=dispatch_config.renewal_seconds,
                    lease_seconds=dispatch_config.lease_seconds,
                    batch_size=dispatch_config.batch_size,
                    max_startups=dispatch_config.max_startups,
                    recovery_seconds=dispatch_config.recovery_seconds,
                )
            app_inst.state.scheduled_task_scheduler = None

            async def start_scheduled_tasks() -> None:
                assert scheduled_task_scheduler is not None
                try:
                    if not automations_v2_enabled and isinstance(
                        scheduled_task_store, ScheduledTaskDispatchStore
                    ):
                        reset = asyncio.create_task(
                            asyncio.to_thread(scheduled_task_store.reset_dispatch_cursors),
                            name="scheduled-task-cursor-reset",
                        )
                        try:
                            await asyncio.shield(reset)
                        except asyncio.CancelledError:
                            # A cancelled waiter cannot stop database writes already in progress.
                            try:
                                await reset
                            except Exception:
                                _logger.exception("Scheduling cursor reset failed during shutdown")
                            raise
                    if isinstance(scheduled_task_scheduler, ScheduledTaskScheduler):
                        app_inst.state.scheduled_task_scheduler = scheduled_task_scheduler
                    await scheduled_task_scheduler.start()
                except Exception:
                    if isinstance(scheduled_task_scheduler, ScheduledTaskScheduler):
                        scheduled_task_scheduler.stop()
                        app_inst.state.scheduled_task_scheduler = None
                    raise
                app_inst.state.scheduled_task_scheduler = scheduled_task_scheduler

            async def retry_scheduler_start() -> None:
                while True:
                    await asyncio.sleep(dispatch_config.startup_retry_seconds)
                    try:
                        await start_scheduled_tasks()
                    except Exception:
                        _logger.exception("Scheduled tasks are not ready; startup will retry")
                    else:
                        return

            try:
                await start_scheduled_tasks()
            except Exception:
                _logger.exception(
                    "Scheduled tasks could not start; retrying every %s seconds",
                    dispatch_config.startup_retry_seconds,
                )
                scheduler_start_retry = asyncio.create_task(
                    retry_scheduler_start(), name="scheduled-task-startup-retry"
                )

            # Turn completion is event-driven, with a lazy-on-read stale-running
            # backstop. Persistent scheduling separately recovers expired startups.

        managed_sandbox_reaper: ManagedSandboxReaper | None = None
        if sandbox_config is not None:
            if host_store is None:
                _logger.warning(
                    "No host store is configured; managed sandbox cleanup will not run"
                )
            else:
                managed_sandbox_reaper = ManagedSandboxReaper(
                    host_store=host_store,
                    sandbox_config=sandbox_config,
                    reap_offline=sandbox_config.reaper.enabled,
                )
                app_inst.state.managed_sandbox_reaper = managed_sandbox_reaper
                await managed_sandbox_reaper.start()

        # Settings-only job: always started, because the config file is
        # re-read on every sweep (days == 0 keeps it a no-op). It never
        # touches a session by request.
        attachment_archive_cleanup = AttachmentArchiveCleanup(
            conversation_store=conversation_store,
            file_store=file_store,
            artifact_store=artifact_store,
            annotation_staging_cleanup=annotation_storage_supported,
        )
        app_inst.state.attachment_archive_cleanup = attachment_archive_cleanup
        await attachment_archive_cleanup.start()

        session_retention = getattr(app_inst.state, "session_retention", None)
        if session_retention is not None:
            await session_retention.start()

        session_search_refresher = getattr(app_inst.state, "session_search_refresher", None)
        if session_search_refresher is not None:
            await session_search_refresher.start()
        session_auto_archive = getattr(app_inst.state, "session_auto_archive", None)
        if session_auto_archive is not None:
            await session_auto_archive.start()

        peer_sweeper = getattr(app_inst.state, "peer_sweeper", None)
        if peer_sweeper is not None:
            await peer_sweeper.start(app_inst)

        child_keep_warm = getattr(app_inst.state, "child_keep_warm", None)
        if child_keep_warm is not None:
            await child_keep_warm.start(app_inst)

        child_idle = getattr(app_inst.state, "child_idle", None)
        if child_idle is not None:
            from omnigent.server.child_idle import register_idle_sweeper

            await child_idle.start(app_inst)
            register_idle_sweeper(child_idle)

        from omnigent.server.quota_resume import QuotaResumes

        quota_resumes = QuotaResumes(conversation_store)
        app_inst.state.quota_resumes = quota_resumes
        await quota_resumes.start(app_inst)

        await app_inst.state.host_load_queue.start(app_inst)
        pending_opens = getattr(app_inst.state, "pending_session_opens", None)
        if pending_opens is not None and hasattr(pending_opens, "start"):
            await pending_opens.start(app_inst)

        from omnigent.server.child_context_pressure import register_child_context_notices
        from omnigent.server.routes._sessions.orchestration import (
            configure_relay_auto_rotation,
        )

        auto_rotation_notices = getattr(app_inst.state, "auto_rotation_notices", None)
        if auto_rotation_notices is not None:
            await auto_rotation_notices.start(app_inst)
        child_context_notices = getattr(app_inst.state, "child_context_notices", None)
        if child_context_notices is not None:
            await child_context_notices.start(app_inst)
        configure_relay_auto_rotation(conversation_store, app_inst.state)

        attention_dispatcher = None
        attention_hub = getattr(app_inst.state, "attention_hub", None)
        attention_reminders = getattr(app_inst.state, "attention_reminders", None)
        attention_true_state = getattr(app_inst.state, "attention_true_state", None)
        attention_post_event = getattr(app_inst.state, "attention_post_event", None)
        if (
            attention_hub is not None
            and attention_reminders is not None
            and attention_true_state is not None
            and attention_post_event is not None
        ):
            from omnigent.server.attention.dispatcher import AttentionDispatcher

            dispatch_hooks = scheduled_task_dispatch or ScheduledTaskDispatchHooks()
            attention_dispatcher = AttentionDispatcher(
                hub=attention_hub,
                reminders=attention_reminders,
                conversation_store=conversation_store,
                permission_store=permission_store,
                inbox_item_store=inbox_item_store,
                user_preferences_store=user_preferences_store,
                task_board_store=getattr(app_inst.state, "task_board_store", None),
                project_store=project_store,
                true_state=attention_true_state,
                post_event=attention_post_event,
                owned_hosts=dispatch_hooks.owned_hosts,
            )
            app_inst.state.attention_dispatcher = attention_dispatcher
            await attention_dispatcher.start(app_inst)

        task_board_digest_worker = getattr(app_inst.state, "task_board_digest_worker", None)
        if task_board_digest_worker is not None:
            await task_board_digest_worker.start(app_inst)

        session_pull_requests.install_refresher(pull_request_refresher)
        install_background_title_coordinator(background_title_coordinator)
        discussion_coordinator = getattr(app_inst.state, "discussion_coordinator", None)
        discussion_focus_manager = getattr(app_inst.state, "discussion_focus_manager", None)
        unregister_discussion_hooks = None
        discussion_worker = None
        if discussion_coordinator is not None:
            from omnigent.server.discussions.coordinator import DiscussionSessionHooks
            from omnigent.server.feature_flags import Feature as _DiscFeature
            from omnigent.server.session_hooks import register_session_hooks

            unregister_discussion_hooks = register_session_hooks(
                DiscussionSessionHooks(
                    coordinator=discussion_coordinator,
                    loop=asyncio.get_running_loop(),
                )
            )

            async def _run_discussion_worker() -> None:
                while True:
                    try:
                        if app_inst.state.feature_flags.enabled(_DiscFeature.DISCUSSIONS):
                            await discussion_coordinator.run_once()
                            if discussion_focus_manager is not None:
                                await discussion_focus_manager.run_once()
                            await discussion_coordinator.wait_for_tick(1.0)
                        else:
                            (
                                _adj,
                                remaining,
                            ) = await discussion_coordinator.adjourn_on_feature_disabled_pass()
                            remaining_focus = (
                                await discussion_focus_manager.run_once()
                                if discussion_focus_manager is not None
                                else 0
                            )
                            if remaining <= 0 and remaining_focus <= 0:
                                return
                            await asyncio.sleep(2.0)
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        _logger.exception("Discussion coordinator worker pass failed")
                        await asyncio.sleep(2.0)

            discussion_worker = asyncio.create_task(
                _run_discussion_worker(),
                name="discussion-coordinator-worker",
            )
        # Gated per project inside the provider; it reads nothing with the flag off.
        unregister_factory_instructions = (
            register_session_instructions_provider(FactoryInstructionsProvider(app.state.factory))
            if app.state.factory is not None
            else None
        )
        # Offered only to Factory sessions; the gateway asks the gate on every call.
        unregister_factory_tools = (
            app.state.factory.register_tool_provider(FactoryTools(app.state.factory))
            if app.state.factory is not None
            else None
        )
        # Recover pending events across replicas, with every scan gated on Factory.
        factory_notifications = (
            FactoryNotifications(
                app.state.factory, deliver_factory_turn, owner_scope=factory_owner_scope
            )
            if app.state.factory is not None
            else None
        )
        if factory_notifications is not None:
            factory_notifications.start(turn_end_enabled=factory_background_open)

        async def expire_runner_reports(expire: Callable[[], int]) -> None:
            while True:
                await asyncio.sleep(30)
                try:
                    await asyncio.to_thread(expire)
                except Exception:
                    _logger.exception("Could not expire stale runner work reports")

        liveness = getattr(app_inst.state, "session_liveness_store", None)
        liveness_seed_stop = Event()

        async def seed_session_liveness(seed: Callable[[], None]) -> None:
            await asyncio.sleep(0)
            try:
                for attempt in range(3):
                    try:
                        await asyncio.to_thread(seed)
                        return
                    except DBAPIError:
                        if attempt == 2:
                            raise
                        _logger.warning(
                            "Retrying session liveness seed after database error", exc_info=True
                        )
                        # Rows committed in a previous attempt are already marked seeded.
                        if await asyncio.to_thread(liveness_seed_stop.wait, 2**attempt):
                            return
            except Exception:
                _logger.exception("Could not seed existing session liveness")

        runner_work_expiry = (
            asyncio.create_task(
                expire_runner_reports(liveness.expire_runner_reports), name="runner-work-expiry"
            )
            if liveness is not None
            else None
        )
        # Let ASGI report readiness before the upgrade backfill runs. Status
        # edges can seed individual sessions while the background pass runs.
        liveness_seed = (
            asyncio.create_task(
                seed_session_liveness(
                    partial(liveness.seed_existing_sessions, stop=liveness_seed_stop)
                ),
                name="session-liveness-seed",
            )
            if liveness is not None
            else None
        )
        check_handbacks = getattr(app_inst.state, "check_handbacks", None)
        check_worker = (
            asyncio.create_task(check_handbacks.run(), name="project-check-handbacks")
            if check_handbacks is not None and check_handbacks.enabled()
            else None
        )
        try:
            with monitor_event_loop(on_delay=server_metrics.record_loop_delay):
                yield
        finally:
            if check_worker is not None:
                check_worker.cancel()
                with suppress(asyncio.CancelledError):
                    await check_worker
            if liveness_seed is not None:
                liveness_seed_stop.set()
                await liveness_seed
            if runner_work_expiry is not None:
                runner_work_expiry.cancel()
                with suppress(asyncio.CancelledError):
                    await runner_work_expiry
            if factory_notifications is not None:
                await factory_notifications.stop()
            if discussion_worker is not None:
                discussion_worker.cancel()
                with suppress(asyncio.CancelledError):
                    await discussion_worker
            if unregister_discussion_hooks is not None:
                unregister_discussion_hooks()
            if unregister_factory_instructions is not None:
                unregister_factory_instructions()
            if unregister_factory_tools is not None:
                unregister_factory_tools()
            install_background_title_coordinator(None)
            configure_relay_auto_rotation(conversation_store, None)
            if child_context_notices is not None:
                await child_context_notices.shutdown()
                register_child_context_notices(conversation_store, None)
            quota_line_task.cancel()
            with suppress(asyncio.CancelledError):
                await quota_line_task
            if attention_dispatcher is not None:
                await attention_dispatcher.shutdown()
            if task_board_digest_worker is not None:
                await task_board_digest_worker.shutdown()
            report_evaluator = getattr(app_inst.state, "task_board_report_evaluator", None)
            if report_evaluator is not None:
                await asyncio.to_thread(report_evaluator.shutdown)
            if auto_rotation_notices is not None:
                await auto_rotation_notices.shutdown()
            agent_quota_service.read_cache.set_on_bump(None)
            if usage_prewarm_task is not None:
                usage_prewarm_task.cancel()
                with suppress(asyncio.CancelledError):
                    await usage_prewarm_task
            if usage_periodic_prewarm_task is not None:
                usage_periodic_prewarm_task.cancel()
                with suppress(asyncio.CancelledError):
                    await usage_periodic_prewarm_task
            for rewarm_task in list(usage_rewarm_tasks.values()):
                rewarm_task.cancel()
                with suppress(asyncio.CancelledError):
                    await rewarm_task
            usage_rewarm_tasks.clear()
            usage_rewarm_dirty.clear()
            if usage_price_task is not None:
                usage_price_task.cancel()
                with suppress(asyncio.CancelledError):
                    await usage_price_task
            if usage_evidence_task is not None:
                usage_evidence_task.cancel()
                with suppress(asyncio.CancelledError):
                    await usage_evidence_task
            if usage_flush_task is not None:
                usage_flush_task.cancel()
                with suppress(asyncio.CancelledError):
                    await usage_flush_task
                await asyncio.to_thread(agent_quota_service.flush, force=True)
            if child_idle is not None:
                await child_idle.shutdown()
            await quota_resumes.shutdown()
            # Keep-warm stops first: its notices post through the peer
            # sweeper, so that sweeper must still be alive while it drains.
            if child_keep_warm is not None:
                await child_keep_warm.shutdown()
            if peer_sweeper is not None:
                await peer_sweeper.shutdown()
            session_pull_requests.install_refresher(None)
            await pull_request_refresher.aclose()
            if app.state.factory_retention_task is not None:
                app.state.factory_retention_task.cancel()
                with suppress(asyncio.CancelledError):
                    await app.state.factory_retention_task
            if app.state.factory is not None:
                app.state.factory.close()
            if scheduler_start_retry is not None:
                scheduler_start_retry.cancel()
                with suppress(asyncio.CancelledError):
                    await scheduler_start_retry
            # DB dispatch owns startup tasks/heartbeats; legacy scheduling owns timers.
            if isinstance(scheduled_task_scheduler, PersistentTaskScheduler):
                await scheduled_task_scheduler.stop()
            elif scheduled_task_scheduler is not None:
                scheduled_task_scheduler.stop()
            if managed_sandbox_reaper is not None:
                await managed_sandbox_reaper.shutdown()
            await attachment_archive_cleanup.shutdown()
            if session_retention is not None:
                await session_retention.shutdown()
            session_search_refresher = getattr(app_inst.state, "session_search_refresher", None)
            if session_search_refresher is not None:
                await session_search_refresher.shutdown()
            if session_auto_archive is not None:
                await session_auto_archive.shutdown()
            metrics_publish_task.cancel()
            with suppress(asyncio.CancelledError):
                await metrics_publish_task
            succession_resume_task.cancel()
            with suppress(asyncio.CancelledError):
                await succession_resume_task
            for _succession_task in list(_succession_resume_tasks):
                _succession_task.cancel()
            for _succession_task in list(_succession_resume_tasks):
                with suppress(asyncio.CancelledError):
                    await _succession_task
            if system_status_tick_task is not None:
                system_status_tick_task.cancel()
                with suppress(asyncio.CancelledError):
                    await system_status_tick_task
            if system_status_fast_task is not None:
                system_status_fast_task.cancel()
                with suppress(asyncio.CancelledError):
                    await system_status_fast_task
            host_load_notices = getattr(app_inst.state, "host_load_notices", None)
            if host_load_notices is not None:
                await host_load_notices.shutdown()
            test_run_notices = getattr(app_inst.state, "test_run_notices", None)
            if test_run_notices is not None:
                await test_run_notices.shutdown()
            availability = getattr(app_inst.state, "dispatch_availability", None)
            if availability is not None:
                await availability.shutdown()
            pending_opens = getattr(app_inst.state, "pending_session_opens", None)
            if pending_opens is not None and hasattr(pending_opens, "shutdown"):
                await pending_opens.shutdown()
            await app_inst.state.host_load_queue.shutdown()
            await host_registry.restarts.shutdown()
            if system_status_hub is not None:
                await system_status_hub.save_history()
                system_status_hub.close()
            # Stop in-flight background managed-sandbox launches so a
            # slow provision doesn't outlive the ASGI shutdown (the
            # sandbox itself, if already provisioned, is reaped by the
            # provider lifetime cap — see the hook's docstring).
            from omnigent.server.routes.sessions import (
                cancel_detached_elicitation_tasks,
                cancel_managed_launch_tasks,
            )

            await cancel_managed_launch_tasks(
                drain_s=sandbox_config.shutdown_drain_s if sandbox_config is not None else 0.0
            )
            await cancel_detached_elicitation_tasks()
            if startup_inputs is not None:
                await startup_inputs.shutdown()
            if factory_inputs is not None and factory_inputs is not startup_inputs:
                await factory_inputs.shutdown()
            if host_session_recoverer is not None:
                await host_session_recoverer.shutdown()
            await background_title_coordinator.shutdown()
            if cli_retention_coordinator is not None:
                await cli_retention_coordinator.shutdown()
            await archive_close_coordinator.shutdown()
            await subtree_cancel_coordinator.shutdown()
            _uninstall_subagent_block_notifier()
            set_resource_registry(None)
            set_runner_ws_factory(None)
            set_runner_direct_attach_resolver(None)
            set_runner_router(None)
            await runner_router.aclose()

            set_harness_process_manager(None)
            await harness_pm.shutdown()
            await get_terminal_registry().shutdown()
            # Shut down all AP-side MCP connections opened by the proxy
            # endpoint. Best-effort — individual close failures are logged
            # inside shutdown_all().
            await _mcp_pool.shutdown_all()
            from omnigent.server.permission_reviewer import close_reviewer_client

            await close_reviewer_client()

    from omnigent.server.auth import AccountAuthorityMiddleware, UnifiedAuthProvider

    runner_account_store = (
        account_store
        if isinstance(auth_provider, UnifiedAuthProvider) and auth_provider._source == "accounts"
        else None
    )

    @asynccontextmanager
    async def _lifespan(app_inst: FastAPI) -> AsyncIterator[None]:
        with usage_telemetry.scope():
            try:
                usage_telemetry.refresh()
                async with _run_lifespan(app_inst):
                    yield
            finally:
                usage_telemetry.close()

    from omnigent.server.agent_session_scope import AgentSessionScope

    agent_scope = AgentSessionScope(
        conversation_store,
        permission_store=permission_store,
        auth_provider=auth_provider,
    )
    # This runs on every route that names a session: while Factory is on, an agent can't
    # reach sessions in another project.
    app = FastAPI(
        title="Omnigent Server",
        lifespan=_lifespan,
        dependencies=[Depends(agent_scope.dependency())],
    )
    app.state.agent_session_scope = agent_scope
    from omnigent.runtime import telemetry

    app.add_middleware(UsageTelemetryMiddleware, telemetry=usage_telemetry)
    app.state.telemetry_enabled_at_start = resolved_boot_telemetry
    # Startup inventory must succeed before this can become true.
    app.state.session_peer_reach_ready = False
    if resolved_boot_telemetry:
        telemetry.instrument_fastapi_app(app)
    # Expose the registry on app.state so integration tests and
    # diagnostics can verify that the production app wires the route
    # and WSTunnelTransport to the same session registry.
    app.state.peer_message_store = peer_message_store
    if scheduled_task_store is not None and peer_message_store is not None:
        from omnigent.server.scheduled.lead_notice import queue_lead_notice
        from omnigent.stores.peer_message_store.sqlalchemy_store import SqlAlchemyPeerMessageStore
        from omnigent.stores.scheduled_task_store.sqlalchemy_store import (
            SqlAlchemyScheduledTaskStore,
        )

        if (
            resolved_feature_flags.enabled(Feature.SESSION_PEER_MESSAGING)
            and isinstance(scheduled_task_store, SqlAlchemyScheduledTaskStore)
            and isinstance(peer_message_store, SqlAlchemyPeerMessageStore)
            and scheduled_task_store.storage_location == peer_message_store.storage_location
        ):
            scheduled_task_store.run_completion_hook = partial(
                queue_lead_notice,
                conversations=conversation_store,
                permissions=permission_store,
                preferences=user_preferences_store,
                peers=peer_message_store,
            )
            app.state.enqueue_scheduled_lead_notices = (
                scheduled_task_store.drain_run_completion_notices
            )
    app.state.runner_exit_reports = runner_exit_reports
    app.state.tunnel_registry = tunnel_registry
    app.state.runner_router = runner_router
    app.state.cli_retention_coordinator = cli_retention_coordinator
    app.state.archive_close_coordinator = archive_close_coordinator
    app.state.subtree_cancel_coordinator = subtree_cancel_coordinator
    app.state.cli_release_intent_store = cli_release_intent_store
    app.state.runner_session_initializer = runner_session_initializer
    app.state.background_title_coordinator = background_title_coordinator
    app.state.host_registry = host_registry
    from omnigent.server.startup_inputs import ManagedStartupInputs, StartupDispatch, deliver_turn
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

    startup_inputs = (
        ManagedStartupInputs(
            conversation_store, host_registry, peer_message_store=peer_message_store, app=app
        )
        if isinstance(conversation_store, SqlAlchemyConversationStore)
        or (sandbox_config is not None and sandbox_config.managed_launch_supported)
        or (
            isinstance(auth_provider, UnifiedAuthProvider)
            and auth_provider._source == "accounts"
            and os.environ.get("OMNIGENT_CHROME_ANNOTATIONS_ENABLED", "").lower()
            in ("1", "true", "yes", "on")
        )
        else None
    )
    app.state.startup_inputs = startup_inputs
    from omnigent.server.dispatch_availability import DispatchAvailabilityNotices
    from omnigent.server.host_load_queue import HostLoadQueue

    app.state.host_load_inputs = ManagedStartupInputs(
        conversation_store, host_registry, peer_message_store=peer_message_store, app=app
    )
    app.state.host_load_queue = HostLoadQueue(
        conversation_store, peer_message_store=peer_message_store, app=app
    )
    app.state.dispatch_availability = DispatchAvailabilityNotices(conversation_store)
    subtree_cancel_coordinator.bind_runtime(host_load_queue=app.state.host_load_queue)
    from omnigent.server.child_cap import ChildCapLocks

    app.state.child_cap_locks = ChildCapLocks()

    # Factory hands ticket activity to sessions through the same saved inputs; without
    # managed launches it gets a queue of its own, which only Factory deliveries fill.
    factory_inputs = (
        startup_inputs
        if startup_inputs is not None or project_store is None
        else ManagedStartupInputs(
            conversation_store, host_registry, peer_message_store=peer_message_store, app=app
        )
    )

    app.state.session_inputs = factory_inputs

    async def deliver_factory_turn(
        session: "Conversation",
        text: str,
        *,
        actor: TurnActor,
        stable_id: str,
        automatic: str | None,
    ) -> bool | None:
        """Save a Factory turn that acts as *actor*; the tools read their level at each call."""
        if factory_inputs is None:
            return False
        if actor.level_cap is not None:
            # A saved turn records only its user, whose own level the tools then use.
            _logger.warning("Not delivering a capped Factory turn to session %s", session.id)
            return False
        return await deliver_turn(
            app,
            factory_inputs,
            session,
            text,
            user_id=actor.user_id,
            stable_id=stable_id,
            automatic=automatic,
        )

    def factory_owner_scope(owner_id: str | None) -> AbstractContextManager[None]:
        """A project owner's account scope, at their account's current generation."""
        account = (
            permission_store.get_user(owner_id)
            if permission_store is not None and owner_id
            else None
        )
        generation = account.account_generation if account is not None else None
        return account_authority_scope(owner_id, generation)

    def _register_startup_dispatch(handler: StartupDispatch) -> None:
        app.state.host_load_inputs.dispatch = handler
        if startup_inputs is not None:
            startup_inputs.dispatch = handler
        if factory_inputs is not None and factory_inputs is not startup_inputs:
            factory_inputs.dispatch = handler

    from omnigent.server.subagent_retry_admission import SubagentRetryAdmission
    from omnigent.stores.subagent_retry_store.sqlalchemy_store import (
        SqlAlchemySubagentRetryStore,
    )

    app.state.subagent_retry_admission = (
        SubagentRetryAdmission(
            SqlAlchemySubagentRetryStore(
                conversation_store.storage_location,
                conversation_store.conversation_storage_location,
            ),
            conversation_store,
            host_store=host_store,
            host_registry=host_registry,
        )
        if isinstance(conversation_store, SqlAlchemyConversationStore)
        else None
    )
    app.state.permission_store = permission_store
    app.state.host_store = host_store
    app.state.project_host_binding_store = project_host_binding_store
    app.state.project_repository_store = project_repository_store
    app.state.project_store = project_store
    app.state.scheduled_task_store = scheduled_task_store
    # The create-time calling-defaults resolver reads these four stores off
    # ``request.app.state``; None degrades to the project layers only.
    app.state.agent_cache = agent_cache
    app.state.user_preferences_store = user_preferences_store
    app.state.standing_approval_service = standing_approval_service
    app.state.agent_quota_service = agent_quota_service
    app.state.inbox_item_store = inbox_item_store
    app.include_router(
        create_agent_quota_router(
            agent_quota_service,
            auth_provider=auth_provider,
            host_store=host_store,
            price_source=usage_price_source,
            model_catalogs=host_model_catalog_cache_store,
            import_max_body_bytes=usage_import_body_limit(resolved_server_config),
            evidence_service=usage_evidence_service,
            evidence_max_body_bytes=usage_evidence_body_limit(resolved_server_config),
            otlp_max_body_bytes=usage_otlp_body_limit(resolved_server_config),
            request_source=usage_request_source(resolved_server_config),
            requests_store=usage_requests_store,
            project_usage_store=usage_project_rollup_store,
            requests_retention_days=usage_requests_retention,
            requests_max_rows=usage_requests_limit,
            requests_body_limit=usage_requests_bytes,
        ),
        prefix="/v1",
    )
    app.state.host_model_catalog_cache_store = host_model_catalog_cache_store
    session_liveness_store = None
    app.include_router(
        create_test_environments_router(
            resolve_data_dir(), conversation_store, auth_provider, permission_store
        ),
        prefix="/v1",
    )
    app.include_router(
        create_test_results_router(
            host_store,
            auth_provider=auth_provider,
            user_preferences_store=user_preferences_store,
        ),
        prefix="/v1",
    )
    if isinstance(conversation_store, SqlAlchemyConversationStore):
        conversation_store.set_task_board_archive_hook(None)
        conversation_store.set_post_archive_hook(None)
    if task_board_enabled(resolved_server_config):
        from omnigent.server.routes.task_attention import add_attention_settings_routes
        from omnigent.server.routes.task_board import _TaskBoardRoute, create_task_board_router
        from omnigent.server.task_board.models import TaskBoardLimits
        from omnigent.stores.task_board_store import TaskBoardStore

        task_board_store = TaskBoardStore(
            conversation_store.storage_location,
            TaskBoardLimits.from_config(resolved_server_config),
        )
        native_enabled = task_board_native_attention_enabled(resolved_server_config)
        if isinstance(conversation_store, SqlAlchemyConversationStore):
            from omnigent.server.routes._auth_helpers import get_session_owner_id
            from omnigent.stores.session_liveness_store import SessionLivenessStore

            sqlalchemy_conversations = conversation_store
            session_liveness_store = SessionLivenessStore(conversation_store)
            owned_task_sessions = build_owned_task_session_lookup(
                sqlalchemy_conversations, auth_provider, permission_store
            )

            def close_task_work_spans(
                session: Session, rows: list[SqlConversation], archive_time: int | None
            ) -> int:
                owners: dict[str, str] = {}
                groups: dict[tuple[str, int], set[str]] = {}
                for row in rows:
                    archived_at = row.archived_at if row.archived else archive_time
                    if archived_at is None:
                        continue
                    root = row.root_conversation_id or row.id
                    if root not in owners:
                        owners[root] = (
                            get_session_owner_id(root, permission_store) or RESERVED_USER_LOCAL
                        )
                    groups.setdefault((owners[root], archived_at), set()).add(row.id)
                return sum(
                    task_board_store.close_worked_by(owner, ids, archived_at, transaction=session)
                    for (owner, archived_at), ids in sorted(groups.items())
                )

            task_board_store.session_lookup = owned_task_sessions
            if native_enabled:
                task_board_store.session_fence = sqlalchemy_conversations.fence_task_board_session
                sqlalchemy_conversations.set_task_board_archive_hook(close_task_work_spans)
        from omnigent.server.routes.task_board_files import create_task_board_files_router

        app.include_router(
            create_task_board_files_router(task_board_store, auth_provider=auth_provider),
            prefix="/v1",
        )
        app.include_router(
            create_task_board_router(
                task_board_store,
                auth_provider=auth_provider,
                native_attention=native_enabled,
                project_usage_store=usage_project_rollup_store,
                conversation_store=conversation_store,
            ),
            prefix="/v1",
        )
        from omnigent.server.task_board.organizer import TaskBoardDigestWorker

        app.state.task_board_store = task_board_store
        app.state.task_board_digest_worker = TaskBoardDigestWorker(task_board_store)
        if native_enabled:
            attention_router = APIRouter(route_class=_TaskBoardRoute)
            add_attention_settings_routes(attention_router, auth_provider)
            attention_hub = None
            attention_reminders = None
            if attention_hub_enabled(resolved_server_config):
                from omnigent.server.attention.hub import AttentionHub
                from omnigent.server.attention.reminders import ReminderStore
                from omnigent.server.attention.stall import SourceReportAttentionEvaluator
                from omnigent.server.routes.attention_schedule import (
                    add_attention_digest_routes,
                    add_attention_schedule_routes,
                )

                attention_hub = AttentionHub(conversation_store.storage_location)
                attention_reminders = ReminderStore(
                    conversation_store.storage_location, hub=attention_hub
                )
                app.state.attention_hub = attention_hub
                app.state.attention_reminders = attention_reminders
                app.state.task_board_report_evaluator = SourceReportAttentionEvaluator()
                add_attention_schedule_routes(
                    attention_router, attention_hub, attention_reminders, auth_provider
                )
                add_attention_digest_routes(attention_router, auth_provider)

            if isinstance(conversation_store, SqlAlchemyConversationStore):
                _hub_reminders = attention_reminders

                def _on_sessions_archived(archived_ids: list[str]) -> None:
                    from omnigent.server.attention.conditions import (
                        evaluate_session_archived_conditions,
                    )
                    from omnigent.server.attention.star import clear_archived_coordinators
                    from omnigent.server.routes.sessions import announce_projects_changed

                    clear_archived_coordinators(
                        archived_ids,
                        conversation_store=conversation_store,
                        project_store=project_store,
                        permission_store=permission_store,
                        announce_projects_changed=announce_projects_changed,
                    )
                    if _hub_reminders is not None:
                        evaluate_session_archived_conditions(
                            archived_ids,
                            reminders=_hub_reminders,
                            conversation_store=conversation_store,
                            permission_store=permission_store,
                            project_store=project_store,
                            inbox_item_store=inbox_item_store,
                            user_preferences_store=user_preferences_store,
                        )

                conversation_store.set_post_archive_hook(_on_sessions_archived)
            app.include_router(attention_router, prefix="/v1")
    app.state.mcp_gateway_backend = mcp_gateway_backend
    app.state.session_liveness_store = session_liveness_store
    app.state.mcp_registry = mcp_registry
    app.state.mcp_registry_auth = auth_provider
    app.state.runner_tunnel_tokens = runner_tunnel_tokens

    def _admit_host_launch(
        host_id: str,
        session_id: str,
        owner: str | None,
        generation: str | None,
        allow_unbound: bool,
        transfer_from_host_id: str | None,
    ) -> None:
        """Authorize the launch and validate its host against the saved agent."""
        if host_store is not None:
            host_store.admit_launch(
                host_id,
                session_id,
                owner,
                generation,
                allow_unbound,
                transfer_from_host_id,
                require_account_owner=runner_account_store is not None,
            )
        from omnigent.server.runtime_compatibility import require_session_runtime_support

        connection = host_registry.get(host_id)
        if connection is not None:
            conv = conversation_store.get_conversation(session_id)
            if conv is not None:
                require_session_runtime_support(
                    conv,
                    connection.hello.capabilities,
                    component="host",
                    agent_store=agent_store,
                    agent_cache=agent_cache,
                )

    host_registry.launch_authorizer = _admit_host_launch

    app_ref = weakref.ref(app)

    async def _admit_ordinary_route(host_id: str, session_id: str) -> None:
        from omnigent.server.session_choice_runtime import admit_ordinary_route

        current_app = app_ref()
        if current_app is None:
            return
        session = await asyncio.to_thread(conversation_store.get_conversation, session_id)
        if session is not None:
            await admit_ordinary_route(current_app, session, host_id)

    host_registry.route_launch_authorizer = _admit_ordinary_route
    app.state.agent_store = agent_store
    app.state.artifact_store = artifact_store
    app.state.file_store = file_store
    app.state.conversation_store = conversation_store
    app.state.permission_store = permission_store
    app.state.sandbox_config = sandbox_config
    app.state.branding_snapshot = branding_snapshot
    app.state.picker_curation = picker_curation
    app.state.feature_flags = resolved_feature_flags
    if project_access_provider is None:
        # Only consulted under the Factory gate, which also needs a project store.
        project_access_provider = (
            SqlProjectShareProvider(project_store.storage_location)
            if project_store is not None
            else DefaultProjectAccessProvider()
        )
    # The one place the sharing mode caps project access, for every caller.
    app.state.project_access_provider = SharingPolicyProvider(
        project_access_provider,
        state=app.state,
        conversations=conversation_store,
        # A deployment setting, read on each call so it can be set after create_app.
        cap_project_levels=lambda: getattr(app.state, "factory_cap_project_levels", True),
    )
    app.state.harness_install = app_harness_install
    app.state.mcp_disabled_servers = app_mcp_disabled_servers
    app.state.automations = True if automations is None else automations
    app.state.policy_modules = list(policy_modules or [])

    def automations_available() -> bool:
        return (
            automations_enabled
            and scheduled_task_store is not None
            and deployment_gate_enabled(app.state.automations, "automations")
        )

    app.state.automations_available = automations_available
    user_inbox_gate: DeploymentGate = (
        resolved_feature_flags.enabled(Feature.USER_INBOX) if user_inbox is None else user_inbox
    )
    proactive_agent_gate: DeploymentGate = (
        resolved_feature_flags.enabled(Feature.PROACTIVE_AGENT)
        if proactive_agent is None
        else proactive_agent
    )

    def inbox_items_available() -> bool:
        """Whether agents can post to this request's caller's Inbox."""
        return inbox_item_store is not None and deployment_gate_enabled(
            user_inbox_gate, "user_inbox"
        )

    def inbox_items_enabled_for(_user_id: str) -> bool:
        """Whether a user's sessions get the Inbox tools and their Inbox serves items.

        There is no per-user setting: evaluate it in that user's request or
        identity scope, since the deployment gate may read the current user.
        """
        return inbox_items_available()

    def proactive_agent_available() -> bool:
        """Whether the deployment offers the proactive agent to this request's caller.

        The agent posts to the Inbox, so it needs agent Inbox items too, and
        its settings routes, which the web client reads before showing its tab.
        """
        return (
            inbox_items_available()
            and proactive_agent_settings_store is not None
            and deployment_gate_enabled(proactive_agent_gate, "proactive_agent")
        )

    def proactive_agent_enabled_for(user_id: str) -> bool:
        """Whether the proactive agent runs for *user_id*: the deployment gate and both settings.

        Other agents' Inbox items do not depend on it. Evaluated in that user's
        request or identity scope, since the deployment gate may read the current user.
        """
        if not proactive_agent_available() or proactive_agent_settings_store is None:
            return False
        return all(proactive_agent_settings_store.read(user_id))

    def factory_enabled_for(owner_id: str | None) -> bool:
        """Resolve the owner's Factory flag without inheriting the caller's identity."""
        return deployment_gate_enabled(
            lambda: app.state.feature_flags.enabled_for(Feature.FACTORY, owner_id), "factory"
        )

    app.state.inbox_items_available = inbox_items_available
    app.state.inbox_items_enabled_for = inbox_items_enabled_for
    app.state.factory_enabled_for = factory_enabled_for
    # Factory's stores open lazily, only once a gated path asks for them.
    app.state.factory = (
        FactoryRuntime(
            project_store.storage_location,
            enabled_for=factory_enabled_for,
            may_be_enabled=lambda: app.state.feature_flags.may_be_enabled(Feature.FACTORY),
            background_enabled=lambda: deployment_gate_enabled(
                app.state.factory_background_gate, "factory_background_gate"
            ),
            access_provider=app.state.project_access_provider,
            conversation_store=conversation_store,
            session_owner=partial(session_owner_id, conversation_store, permission_store),
            project_store=project_store,
            session_ids=lambda: (
                getattr(app.state, "factory_session_ids", None) or UUID_SESSION_IDS
            ),
            agent_store=agent_store,
            agent_cache=agent_cache,
            artifact_store=artifact_store,
            file_store=file_store,
            comment_store=comment_store,
            beta_ready=lambda: deployment_gate_enabled(
                app.state.factory_beta_ready, "factory_beta_ready"
            ),
        )
        if project_store is not None
        else None
    )
    # Saved inputs are delivered with the session access projects confer, as requests are.
    queues = (startup_inputs, factory_inputs)
    for inputs in {id(queue): queue for queue in queues if queue is not None}.values():
        inputs.session_access = app.state.factory
    app.state.proactive_agent_available = proactive_agent_available
    app.state.proactive_agent_enabled_for = proactive_agent_enabled_for

    app.state.spaces_available = lambda: (
        space_store is not None and app.state.feature_flags.enabled(Feature.SPACES)
    )
    app.state.memory_available = lambda: (
        memory_store is not None and app.state.feature_flags.enabled(Feature.MEMORY)
    )
    app.state.memory_search_available = lambda: (
        app.state.memory_available() and memory_store is not None and memory_store.supports_search
    )
    app.state.scheduled_task_dispatch_enabled = automations_v2_enabled
    # Agent timers are scheduled tasks only the database scheduler fires. Creating them
    # waits for the release feature, until every server on the database reads them.
    app.state.session_timers_enabled = (
        automations_enabled
        and automations_v2_enabled
        and scheduled_task_store is not None
        and resolved_feature_flags.enabled(Feature.SESSION_TIMERS)
    )
    # Separate from dispatch: schedulers accept one-time rules from this release on,
    # and creating them waits until every scheduler on the database does.
    app.state.one_time_automations_enabled = automations_v2_enabled and (
        resolved_feature_flags.enabled(Feature.ONE_TIME_AUTOMATIONS)
    )
    # Saving retries waits until every scheduler on the database applies the retry rules.
    app.state.automation_retries_enabled = automations_v2_enabled and (
        resolved_feature_flags.enabled(Feature.AUTOMATION_RETRIES)
    )
    # Saving an overlap mode waits until every scheduler on the database follows it.
    app.state.automation_overlap_mode_enabled = automations_v2_enabled and (
        resolved_feature_flags.enabled(Feature.AUTOMATION_OVERLAP_MODE)
    )
    # Queuing waits, in turn, until every one of them holds a queued run back.
    app.state.automation_overlap_queue_enabled = app.state.automation_overlap_mode_enabled and (
        resolved_feature_flags.enabled(Feature.AUTOMATION_OVERLAP_QUEUE)
    )

    app.state.scheduled_task_store = scheduled_task_store
    app.state.proactive_provisioner = ProactiveProvisioner()

    def reseed_proactive_agent(*, only_if_overridden: bool = False) -> None:
        """Rebuild the proactive agent's bundle with the workspace's prompt override.

        :param only_if_overridden: Skip the rebuild when there is no override,
            as at startup, where seeding already wrote the bundled prompt.
        """
        override = (
            proactive_agent_settings_store.read_prompt_override()
            if proactive_agent_settings_store is not None
            else None
        )
        if override is None and only_if_overridden:
            return
        _ensure_default_proactive_agent(
            agent_store, artifact_store, agent_cache, prompt_override=override
        )

    app.state.reseed_proactive_agent = reseed_proactive_agent
    # Deployment base path (e.g. "/proxy/6767"), so route handlers that build
    # a full-page redirect (not covered by BasePathMiddleware's inbound-only
    # strip) can prefix it themselves. "" for a root deployment.
    app.state.base_path = resolved_base_path
    # GitHub App integration: enabled only when both the config and the
    # connection store are wired. The client is stateless (holds config),
    # built once and reused for the connect flow.
    # Per-user connection providers (GitHub, ...). One registry entry per
    # provider (connections_registry) drives uniform wiring: each gets
    # ``app.state.<name>_{config,store,client}``, populated only when both its
    # config and its store are present, else None. The info endpoint's
    # enabled_connections list and the router mounting below both read these.
    from omnigent.server.connections_registry import connection_providers

    _connection_inputs = {
        "github": (github_config, github_store),
        "databricks": (databricks_config, databricks_store),
    }
    for _provider in connection_providers():
        _cfg, _store = _connection_inputs.get(_provider.name, (None, None))
        _on = _cfg is not None and _store is not None
        setattr(app.state, f"{_provider.name}_config", _cfg if _on else None)
        setattr(app.state, f"{_provider.name}_store", _store if _on else None)
        setattr(
            app.state,
            f"{_provider.name}_client",
            _provider.client_factory(_cfg) if _on else None,
        )
    # Managed-sandbox owner identity: a launcher that acts as the host's owner
    # (e.g. the `databricks` provider) resolves that user's
    # connected credential through these, keyed by connection provider.
    if sandbox_config is not None:
        from dataclasses import replace as _dc_replace

        from omnigent.server.connections_registry import blocking_owner_resolver

        _owner_credentials = {
            _provider.name: blocking_owner_resolver(
                _provider.owner_identity_resolver,
                store=getattr(app.state, f"{_provider.name}_store"),
                client=getattr(app.state, f"{_provider.name}_client"),
            )
            for _provider in connection_providers()
            if _provider.owner_identity_resolver is not None
            and getattr(app.state, f"{_provider.name}_store", None) is not None
        }
        if _owner_credentials:
            sandbox_config = _dc_replace(sandbox_config, owner_credentials=_owner_credentials)
            app.state.sandbox_config = sandbox_config
    from omnigent.server.host_session_recovery import HostSessionRecoverer

    host_session_recoverer = (
        HostSessionRecoverer(
            conversation_store,
            host_registry,
            host_store,
            runner_router,
            runner_session_initializer,
            sandbox_config=sandbox_config,
            deployment_gate=host_session_recovery,
            recovery_prompt=(server_config or {}).get("recovery_prompt"),
        )
        if host_store is not None and host_session_recovery is not False
        else None
    )
    app.state.host_session_recoverer = host_session_recoverer

    from omnigent.server.sandbox_profiles import SandboxProfileCatalog

    sandbox_profiles = (
        SandboxProfileCatalog(conversation_store, sandbox_config, host_store)
        if host_store is not None and resolved_feature_flags.enabled(Feature.SANDBOX_PROFILES)
        else None
    )
    app.state.sandbox_profiles = sandbox_profiles
    if host_store is not None and sandbox_profiles is not None:

        def admit_profiled_launch(
            host_id: str,
            session_id: str,
            owner: str | None,
            generation: str | None,
            allow_unbound: bool = False,
            transfer_from_host_id: str | None = None,
        ) -> None:
            _admit_host_launch(
                host_id,
                session_id,
                owner,
                generation,
                allow_unbound,
                transfer_from_host_id,
            )
            host = host_store.get_host(host_id)
            sandbox_profiles.require_session_host(
                session_id,
                host_id,
                bind=not allow_unbound and transfer_from_host_id is None,
                sandbox_provider=host.sandbox_provider if host is not None else None,
                user_id=host.user_id if host is not None else None,
            )

        host_registry.launch_authorizer = admit_profiled_launch
    # Admin roster: the config ``admins:`` list (canonical) union'd with the
    # runtime-editable ``<data_dir>/admins`` file. Built once here so BOTH the
    # admin-gated auth routes AND ``/v1/me``'s is_admin computation consult the
    # same source — otherwise an identity listed in the file but not yet
    # promoted (``promote_if_listed`` runs at login) would be authorized by the
    # routes yet see no admin chrome. The file portion lazily reloads on mtime
    # change (no restart).
    from omnigent.server.admin_list import load_admin_list, promote_if_listed

    admin_list = load_admin_list(extra=frozenset(admins or ()))
    from omnigent.server.server_config import resolve_shared_folders
    from omnigent.server.shared_folders import SharedFoldersService

    shared_folders_service = SharedFoldersService(resolve_shared_folders(resolved_server_config))
    app.state.shared_folders = shared_folders_service
    # Session-sharing policy, normalized to a per-request callable, plus a
    # ``sharing_mode_writable`` flag gating the admin ``PUT /v1/sharing``
    # endpoint.
    #
    # ``None`` (the OSS default): ``OMNIGENT_SHARING_MODE`` sets the boot
    # default, but an admin-set override file (``<data_dir>/sharing_mode``,
    # written from Settings → Sharing) takes precedence when present — read per
    # request so a change applies without a restart. Editable here.
    #
    # A static value or a callable (managed/embedded deploys, e.g. a Databricks
    # SAFE flag) is authoritative and NOT editable via the admin endpoint.
    if sharing_mode is None:
        from omnigent.server.sharing_settings import read_sharing_mode_override

        _sharing_env_default = SharingMode.coerce(os.environ.get("OMNIGENT_SHARING_MODE"))

        def _resolve_sharing_mode() -> SharingMode:
            override = read_sharing_mode_override()
            return override if override is not None else _sharing_env_default

        app.state.sharing_mode = _resolve_sharing_mode
        app.state.sharing_mode_writable = True
    elif callable(sharing_mode):
        _sharing_callable = sharing_mode
        app.state.sharing_mode = lambda: SharingMode.coerce(_sharing_callable())
        app.state.sharing_mode_writable = False
    else:
        _sharing_static = SharingMode.coerce(sharing_mode)
        app.state.sharing_mode = lambda: _sharing_static
        app.state.sharing_mode_writable = False
    # Public (anyone-with-the-link) access policy, same shape as sharing_mode
    # above and independent of it. ``None`` reads ``OMNIGENT_PUBLIC_SHARING``
    # (default enabled) with a ``<data_dir>/public_sharing`` file override,
    # editable from the admin panel; a static bool or callable is authoritative
    # and not editable there.
    if public_sharing is None:
        from omnigent.server.sharing_settings import (
            public_sharing_env_default,
            read_public_sharing_override,
        )

        _public_env_default = public_sharing_env_default()

        def _resolve_public_sharing() -> bool:
            override = read_public_sharing_override()
            return override if override is not None else _public_env_default

        app.state.public_sharing = _resolve_public_sharing
        app.state.public_sharing_writable = True
    elif callable(public_sharing):
        _public_callable = public_sharing
        app.state.public_sharing = lambda: bool(_public_callable())
        app.state.public_sharing_writable = False
    else:
        _public_static = bool(public_sharing)
        app.state.public_sharing = lambda: _public_static
        app.state.public_sharing_writable = False
    from omnigent.server.sharing_settings import (
        DefaultPublicSessions,
        PublicSharingMaxLevel,
        PublicSharingPolicyMiddleware,
        public_sharing_max_level_env_default,
        read_public_sharing_max_level_override,
    )

    app.state.public_edit_available = (
        authentication_requires_identity(auth_provider) and permission_store is not None
    )
    _public_max_env = public_sharing_max_level_env_default()

    def _resolve_public_sharing_max_level() -> PublicSharingMaxLevel:
        from omnigent.server.auth import local_single_user_enabled

        if not app.state.public_edit_available or local_single_user_enabled():
            return PublicSharingMaxLevel.READ
        if public_sharing_max_level is None:
            override = read_public_sharing_max_level_override()
            return override if override is not None else _public_max_env
        value = (
            public_sharing_max_level()
            if callable(public_sharing_max_level)
            else public_sharing_max_level
        )
        return PublicSharingMaxLevel.coerce(value)

    app.state.public_sharing_max_level = _resolve_public_sharing_max_level
    app.state.public_sharing_max_level_writable = public_sharing_max_level is None
    # Default-public policy for NEW sessions, same shape as public_sharing.

    if default_public_sessions is None:
        from omnigent.server.sharing_settings import (
            default_public_sessions_env_default,
            read_default_public_sessions_override,
        )

        _default_public_env = default_public_sessions_env_default()

        def _resolve_default_public_sessions() -> DefaultPublicSessions:
            override = read_default_public_sessions_override()
            return override if override is not None else _default_public_env

        app.state.default_public_sessions = _resolve_default_public_sessions
        app.state.default_public_sessions_writable = True
    elif callable(default_public_sessions):
        _default_public_callable = default_public_sessions
        app.state.default_public_sessions = lambda: DefaultPublicSessions.coerce(
            _default_public_callable()
        )
        app.state.default_public_sessions_writable = False
    else:
        _default_public_static = DefaultPublicSessions.coerce(default_public_sessions)
        app.state.default_public_sessions = lambda: _default_public_static
        app.state.default_public_sessions_writable = False
    from omnigent.server.sharing_settings import (
        SiblingSessionDestinations,
        read_sibling_session_destinations_override,
    )

    def _resolve_sibling_session_destinations() -> SiblingSessionDestinations:
        return read_sibling_session_destinations_override() or SiblingSessionDestinations.ANY_HOST

    app.state.sibling_session_destinations = _resolve_sibling_session_destinations
    from omnigent.server.server_config import parse_filesystem_attachment_policy

    if callable(filesystem_attachment_allowed_extensions):
        _allowed_extensions = filesystem_attachment_allowed_extensions

        def _resolve_filesystem_attachment_policy() -> "FilesystemAttachmentPolicy":
            return parse_filesystem_attachment_policy(_allowed_extensions())

        app.state.filesystem_attachment_policy = _resolve_filesystem_attachment_policy
    else:
        # A static setting is parsed once; /v1/info serves it without file reads.
        _static_policy = parse_filesystem_attachment_policy(
            resolved_server_config.get("filesystem_attachment_allowed_extensions")
            if filesystem_attachment_allowed_extensions is None
            else filesystem_attachment_allowed_extensions
        )
        app.state.filesystem_attachment_policy = lambda: _static_policy
    # Tracks in-flight background managed-host launches (POST
    # /v1/sessions returns before the sandbox exists) so a message
    # racing the provision can rendezvous instead of failing with
    # "no runner bound". Always wired — cheap, and post_event probes
    # it regardless of whether managed hosts are configured.
    from omnigent.server.managed_hosts import ManagedLaunchTracker

    app.state.managed_launches = ManagedLaunchTracker()
    app.state.server_metrics = server_metrics
    app.state.server_metrics_otel = server_metrics_otel
    app.add_middleware(_WebSocketMetricsMiddleware, metrics=server_metrics)
    # CSWSH guard: reject cross-origin WebSocket handshakes before any
    # route accepts them. Added after the metrics middleware so it is the
    # outermost WS middleware — a forbidden origin is closed without even
    # reaching the metrics counter (which only counts on accept anyway).
    app.add_middleware(WebSocketOriginMiddleware)
    admin_view_supported = (
        authentication_requires_identity(auth_provider) and permission_store is not None
    )
    if admin_view_supported or (
        shared_folders_service.is_configured and authentication_requires_identity(auth_provider)
    ):
        app.add_middleware(AdminViewMiddleware)
    # Give the tool-policy ASK gate (which forwards the native-terminal
    # approval popup from a parked-gate background task, off any
    # request/route closure) the runner router so it can reach the bound
    # runner.
    set_server_runner_router(runner_router)
    # Same pattern for the host registry: asleep claude-native sessions
    # refill their model catalog from the session's host, from background
    # tasks with no request in scope.
    set_server_host_registry(host_registry)
    from omnigent.server.routes._sessions.common import set_server_auth_provider
    from omnigent.server.routes._sessions.helpers import set_server_allow_terminals_resolver

    set_server_auth_provider(auth_provider)
    set_server_allow_terminals_resolver(_allow_terminals)
    # Mirror per-session live state (turn status, pending-approval count,
    # runner liveness) onto the conversations row so replicas that don't
    # hold a session's runner tunnel serve the same sidebar fields. The
    # scheduled-task store additionally enables the event-driven
    # run-completion hook (persist_scheduled_run_completion) fired from
    # _publish_status when a fired conversation's turn reaches terminal.
    session_live_state.configure(
        conversation_store,
        scheduled_task_store,
        host_session_recoverer=host_session_recoverer,
        user_preferences_store=user_preferences_store,
        liveness_store=session_liveness_store,
    )
    # Extend a managed sandbox while its runner tunnel is live (the managed-path
    # caller for SandboxHostLauncher.keep_alive); no-op without a sandbox config.
    managed_host_keepalive.configure(conversation_store, host_store, sandbox_config)
    pending_elicitations.set_count_persist_hook(session_live_state.persist_pending_count)

    @app.middleware("http")
    async def _record_server_metrics(
        request: Request,
        call_next: _FastAPICallNext,
    ) -> Response:
        """
        Count each HTTP request and enrich access logs.

        Generates a per-request correlation ID, captures the
        ``User-Agent`` header and session ID from the URL path, and
        stores them in context variables for the Uvicorn access
        formatter.

        :param request: Incoming FastAPI request, e.g. ``GET /health``.
        :param call_next: FastAPI middleware continuation that executes
            the matched route and returns its response.
        :returns: The downstream route response.
        """
        request_id = uuid.uuid4().hex
        request.state.audit_request_id = request_id
        set_request_id_for_access_log(request_id)
        set_current_request_id(request_id)
        set_current_runner_id(None)
        set_request_user_agent_for_access_log(
            request.headers.get("user-agent"),
        )
        session_match = _SESSION_PATH_RE.search(request.url.path)
        set_request_session_id_for_access_log(
            session_match.group(1) if session_match else None,
        )
        # Bind the request's authenticated user so debug-log records emitted
        # while handling it are attributed. Request-scoped: each request runs in
        # its own task/context, so concurrent users never see each other's id.
        # Best-effort — attribution must never fail a request. The raw identity
        # (incl. the "local" single-user sentinel) is kept; it is a meaningful
        # queryable value in the debug table.
        try:
            set_current_user_id(
                auth_provider.get_user_id(request) if auth_provider is not None else None
            )
        except Exception:  # noqa: BLE001 — attribution is best-effort
            set_current_user_id(None)

        # Resolve the operation + session id from the matched route up front so
        # the audit ``start`` event is named and records emitted while handling a
        # session-scoped request inherit the session id (ambient, from the route
        # ``{session_id}`` param — set to None for non-session routes so no stale
        # value leaks and no non-session route is mis-attributed).
        operation, audit_route, audit_session_id = _resolve_audit_route(request)
        set_current_session_id(audit_session_id)
        reset_request_audit_attrs()
        client_audit = request_client_audit_attributes(request.headers)
        add_audit_attrs(**client_audit)
        if operation == "create_session":
            _logger.info(
                "Session creation requested",
                extra=debug_event("session_creation_started", operation="create"),
            )
        # ``post_event`` is hit per streamed chunk (the harness echoes its own
        # output back), so a per-call ``start`` row is pure noise — emit only the
        # end row for it (and the handler suppresses even that for transient
        # types). Every other operation keeps its real-time ``start``.
        if operation != "post_event":
            _emit_audit_event(
                operation,
                "start",
                session_id=audit_session_id,
                route=audit_route,
                method=request.method,
                request_id=request_id,
                **client_audit,
            )

        failed = False
        status_code: int | None = None
        started_at = server_metrics.request_started()
        try:
            response = await call_next(request)
            status_code = response.status_code
            response.headers["X-Request-Id"] = request_id
            return response
        except RuntimeError as exc:
            if str(exc) != _NO_RESPONSE_RETURNED:
                failed = True
                raise
            # The downstream app was cancelled mid-flight (client disconnect /
            # request teardown) before sending anything: BaseHTTPMiddleware
            # captures every Exception it raises, so an empty response stream
            # means a bare CancelledError escaped. A client-gone teardown, not
            # a server fault — book a benign 499 instead of letting the
            # catch-all log it as an unhandled UNKNOWN 500.
            status_code = _HTTP_CLIENT_CLOSED_REQUEST
            _logger.info(
                "Request cancelled before a response was sent "
                "(client disconnect / request teardown): %s %s",
                request.method,
                redact_artifact_token(request.url.path),
            )
            return Response(
                status_code=_HTTP_CLIENT_CLOSED_REQUEST,
                headers={"X-Request-Id": request_id},
            )
        except Exception:
            failed = True
            raise
        finally:
            request_failed = failed or (status_code is not None and status_code >= 500)
            duration_seconds = server_metrics.request_finished(
                started_at=started_at,
                failed=request_failed,
            )
            set_request_duration_for_access_log(duration_seconds)
            route = request_route_template_for_metrics(request)
            # Handler-attached attributes ride the end event. A handler that
            # learns the session id mid-request (create_session, launch_runner —
            # routes with no {session_id} path param) puts it in the bag; the
            # BaseHTTPMiddleware runs the handler in a child context, so a
            # ContextVar it sets there would not be visible here, but the bag is a
            # shared dict, so it is. The bag's session_id becomes the row's column
            # (not an attribute). Other reserved keys are dropped so a handler can
            # never shadow an envelope field or collide with an _emit_audit_event
            # argument (session_id / phase would raise TypeError).
            _bag = current_request_audit_attrs()
            if operation == "create_session":
                creation_failed = failed or status_code is None or status_code >= 400
                creation_log = _logger.error if creation_failed else _logger.info
                creation_log(
                    "Session creation request finished",
                    extra=debug_event(
                        "session_creation_failed"
                        if creation_failed
                        else "session_creation_accepted",
                        session_id=_bag.get("session_id"),
                        runner_id=_bag.get("runner_id"),
                        operation="create",
                        creation_kind=_bag.get("creation_kind", "unknown"),
                        host_type=_bag.get("host_type", "unknown"),
                        create_persistence_ms=_bag.get("create_persistence_ms"),
                        create_identity_ms=_bag.get("create_identity_ms"),
                        create_acl_ms=_bag.get("create_acl_ms"),
                        create_host_launch_ms=_bag.get("create_host_launch_ms"),
                        stage="create_request",
                        status_code=status_code,
                        error_code=(
                            _bag.get("code")
                            or (f"http_{status_code}" if status_code else "request_interrupted")
                        )
                        if creation_failed
                        else None,
                    ),
                )
            # A handler can suppress the whole envelope for this request (e.g. a
            # transient POST /events echo). An error still logs — a failure is
            # never noise, and the exception handler carries the detail.
            if _bag.get("_suppress") and not request_failed:
                pass
            else:
                end_session_id = _bag.get("session_id") or audit_session_id
                _reserved = {
                    "_suppress",
                    "session_id",
                    "phase",
                    "route",
                    "method",
                    "request_id",
                    "status",
                    "duration_ms",
                }
                end_attributes = {k: v for k, v in _bag.items() if k not in _reserved}
                end_attributes.update(
                    route=audit_route,
                    method=request.method,
                    request_id=request_id,
                    status=str(status_code) if status_code is not None else "none",
                    duration_ms=str(round(duration_seconds * 1000)),
                )
                _emit_audit_event(
                    operation,
                    "error" if request_failed else "ok",
                    session_id=end_session_id,
                    **end_attributes,
                )
            # Per-route tally (low-cardinality template key) for offline
            # request-breakdown analysis, e.g. the benchmark harness's
            # per-journey network appendix. Cheap; independent of the OTel path.
            server_metrics.record_route(request.method, route)
            metrics_status_code = _request_status_code_for_metrics(
                status_code,
                failed=failed,
            )
            server_metrics_otel.record_request_duration(
                duration_seconds=duration_seconds,
                failed=request_failed,
                method=request.method,
                route=route,
                status_code=metrics_status_code,
            )

    @app.exception_handler(OmnigentError)
    async def _handle_omnigent_error(
        request: Request,
        exc: OmnigentError,
    ) -> JSONResponse:
        """
        Convert application errors to structured JSON responses.

        :param request: The incoming request; its path supplies the session id
            threaded into the error log.
        :param exc: The application error.
        :returns: A JSON response with the error code and message.
        """
        # Stamp attribution onto the per-request audit-envelope row (table-only,
        # one per request) for EVERY code, so the 4xx we deliberately don't log
        # to the ERROR stream are still queryable by owner/impact/phase. The
        # dedicated ERROR/WARN logs below stay reserved for the 5xx and the
        # offline-runner state, keeping the ERROR stream low-noise (see #6242).
        add_audit_attrs(
            code=str(exc.code),
            http_status=str(exc.http_status),
            error_category=exc.category.value,
            error_impact=exc.impact.value,
            error_phase=exc.phase.value,
        )
        if exc.code == ErrorCode.RUNNER_UNAVAILABLE:
            # A session state, not a fault: the user's machine is asleep or
            # the host disconnected, and clients render it as a reconnect
            # affordance. Through the 5xx arm every poll of an offline
            # session added an "Internal error" plus a stack, which is what
            # buried the real 500s.
            _logger.warning(
                "Runner unavailable: %s",
                exc.message,
                extra=_error_audit_extra(
                    request,
                    phase="unavailable",
                    code=str(exc.code),
                    http_status="503",
                    error_category=exc.category.value,
                    error_impact=exc.impact.value,
                    error_phase=exc.phase.value,
                ),
            )
        elif exc.http_status >= 500:
            _logger.error(
                "Internal error: %s",
                exc.message,
                exc_info=exc,
                extra=_error_audit_extra(
                    request,
                    code=str(exc.code),
                    http_status=str(exc.http_status),
                    error_category=exc.category.value,
                    error_impact=exc.impact.value,
                    error_phase=exc.phase.value,
                ),
            )
        elif exc.http_status == 400 and request.url.path.endswith("/policies/evaluate"):
            _logger.warning(
                "Policy evaluate rejected 400 on %s: %s",
                redact_artifact_token(request.url.path),
                exc.message,
                extra=_error_audit_extra(
                    request,
                    phase="rejected",
                    code=str(exc.code),
                    http_status="400",
                    error_category=exc.category.value,
                    error_impact=exc.impact.value,
                    error_phase=exc.phase.value,
                ),
            )
        waited = getattr(request.state, "input_approval_wait_seconds", 0.0)
        error = (
            _wrong_replica_error_body(request, exc)
            if isinstance(exc, WrongReplicaError)
            else {
                "code": exc.code,
                "message": exc.message,
                **{
                    key: getattr(exc, key)
                    for key in ("project_id", "project_name", "op_kind", "successor_id")
                    if hasattr(exc, key)
                },
            }
        )
        headers: dict[str, str] = {}
        if waited > 0:
            headers["X-Omnigent-Approval-Wait-Seconds"] = str(waited)
        if "/mcp-registry/admin" in request.url.path:
            headers["Cache-Control"] = "no-store"
        return JSONResponse(
            status_code=exc.http_status,
            headers=headers or None,
            content={"error": error},
        )

    @app.exception_handler(RequestValidationError)
    async def _handle_validation_error(
        request: Request,
        exc: RequestValidationError,
    ) -> JSONResponse:
        """Attribute schema-validation rejections, then return the stock 422 body.

        A schema/transport-invalid request is caller-side input (category=user),
        and it rejects one request without harming the session (impact=benign).
        Attribution rides the per-request audit row rather than a dedicated
        ERROR/WARN line; the response is delegated to FastAPI's default handler
        so the 422 shape is unchanged.
        """
        # Attribute on the per-request audit row, not the ERROR stream: a schema
        # rejection is expected, low-signal caller input, so it should be
        # queryable without adding noise where the 500s must stand out.
        add_audit_attrs(
            code=str(ErrorCode.INVALID_INPUT),
            http_status="422",
            error_category=ErrorCategory.USER.value,
            error_impact=ErrorImpact.BENIGN.value,
            error_phase=ErrorPhase.REQUEST.value,
        )
        if "/mcp-registry/admin" in request.url.path or "/child-approvals/" in request.url.path:
            safe_errors = [
                {
                    "loc": err.get("loc"),
                    "msg": err.get("msg"),
                    "type": err.get("type"),
                }
                for err in exc.errors()
            ]
            return JSONResponse(
                status_code=422,
                content={"detail": safe_errors},
                headers={"Cache-Control": "no-store"},
            )
        return await request_validation_exception_handler(request, exc)

    @app.exception_handler(ConversationNotFoundError)
    async def _handle_conversation_not_found(
        request: Request,
        exc: ConversationNotFoundError,
    ) -> JSONResponse:
        """
        Map a missing conversation row to 404 rather than an unhandled 500.

        Stores raise this when absence is not a benign no-op — creating a child
        under a parent that is gone, for example. With no handler it reached the
        catch-all and was booked as ``internal_error``, so a caller referencing
        a deleted conversation read as a server fault and counted against the
        mid-session error rate.

        :param request: The incoming request; its path supplies the session id
            threaded into the error log.
        :param exc: The store's not-found error.
        :returns: A 404 JSON response with the ``not_found`` code.
        """
        add_audit_attrs(
            code=str(ErrorCode.NOT_FOUND),
            http_status="404",
            error_category=ErrorCategory.USER.value,
            error_impact=ErrorImpact.BENIGN.value,
            error_phase=ErrorPhase.REQUEST.value,
        )
        # Keep a trace: usually a caller referencing a deleted row, but this
        # branch would otherwise mask a server-side id-threading defect. The
        # audit extra carries the operation and session id, so a 404 that is
        # really our bug stays queryable.
        _logger.info(
            "Conversation not found, mapped to 404: %s",
            exc,
            extra=_error_audit_extra(
                request,
                phase="not_found",
                code=str(ErrorCode.NOT_FOUND),
                http_status="404",
            ),
        )
        return JSONResponse(
            status_code=404,
            content={"error": {"code": ErrorCode.NOT_FOUND, "message": "Not found."}},
        )

    from omnigent.stores.conversation_store import ConversationSubtreeCancelError

    @app.exception_handler(ConversationSubtreeCancelError)
    async def _handle_conversation_subtree_cancel(
        request: Request,
        exc: ConversationSubtreeCancelError,
    ) -> JSONResponse:
        add_audit_attrs(
            code=str(ErrorCode.CONFLICT),
            http_status="409",
            error_category=ErrorCategory.USER.value,
            error_impact=ErrorImpact.BENIGN.value,
            error_phase=ErrorPhase.REQUEST.value,
        )
        _logger.info(
            "Conversation create blocked by active subtree cancel: %s",
            exc,
            extra=_error_audit_extra(
                request,
                phase="subtree_cancel",
                code=str(ErrorCode.CONFLICT),
                http_status="409",
            ),
        )
        return JSONResponse(
            status_code=409,
            content={
                "error": {
                    "code": ErrorCode.CONFLICT,
                    "message": str(exc),
                    "details": {"error": "subtree_cancel_in_progress"},
                }
            },
        )

    @app.exception_handler(EnvelopeCipherUnavailableError)
    @app.exception_handler(EnvelopeDecodeError)
    async def _handle_envelope_error(
        request: Request, exc: EnvelopeCipherUnavailableError | EnvelopeDecodeError
    ) -> JSONResponse:
        unavailable = isinstance(exc, EnvelopeCipherUnavailableError)
        code = (
            ErrorCode.STORAGE_UNAVAILABLE if unavailable else ErrorCode.STORED_CONTENT_UNREADABLE
        )
        message = (
            "Stored content is temporarily unavailable."
            if unavailable
            else "Stored content could not be read."
        )
        response = await _handle_omnigent_error(request, OmnigentError(message, code=code))
        if unavailable:
            response.headers["Retry-After"] = "1"
        return response

    @app.exception_handler(StatementError)
    async def _handle_statement_error(
        request: Request,
        exc: StatementError,
    ) -> JSONResponse:
        """
        Map a malformed-id bind failure to 404; everything else stays a 500.

        A ``Uuid16`` column rejects an id that is not a 32-char hex uuid (after
        stripping any legacy prefix), raising :class:`InvalidUuidError` wrapped
        in ``StatementError``. Such an id cannot address any row, so — like the
        pre-binary varchar behaviour, where it simply didn't match — treat it as
        not-found instead of an internal error. Any other statement error (real
        DB failure) falls through to the standard 500 shape.

        :param request: The incoming request; its path supplies the session id
            threaded into the error log.
        :param exc: The SQLAlchemy statement error.
        :returns: 404 for a malformed id, otherwise a 500 JSON response.
        """
        if isinstance(exc.orig, EnvelopeCipherUnavailableError | EnvelopeDecodeError):
            return await _handle_envelope_error(request, exc.orig)
        if isinstance(exc.orig, InvalidUuidError):
            # A malformed id is caller-side input (a value no row can ever
            # address), not a human referencing a real-but-gone one.
            add_audit_attrs(
                code=str(ErrorCode.NOT_FOUND),
                http_status="404",
                error_category=ErrorCategory.USER.value,
                error_impact=ErrorImpact.BENIGN.value,
                error_phase=ErrorPhase.REQUEST.value,
            )
            # Keep a trace: a malformed id is usually a client bug, but this
            # branch would otherwise mask a server-side id-generation defect
            # as a routine 404.
            _logger.debug("Malformed id mapped to 404: %s", exc.orig)
            return JSONResponse(
                status_code=404,
                content={"error": {"code": ErrorCode.NOT_FOUND, "message": "Not found."}},
            )
        _logger.error(
            "Database error: %s",
            exc,
            exc_info=exc,
            extra=_error_audit_extra(
                request,
                code=str(ErrorCode.INTERNAL_ERROR),
                http_status="500",
                error_category=ErrorCategory.SERVER.value,
                error_impact=ErrorImpact.BLOCKING.value,
                error_phase=ErrorPhase.UNKNOWN.value,
            ),
        )
        return JSONResponse(
            status_code=500,
            content={
                "error": {
                    "code": ErrorCode.INTERNAL_ERROR,
                    "message": "An internal error occurred.",
                },
            },
        )

    @app.exception_handler(Exception)
    async def _handle_unhandled_exception(
        request: Request,
        exc: Exception,
    ) -> JSONResponse:
        """
        Catch-all for unhandled exceptions (e.g. database
        OperationalError). Returns the standard JSON error schema
        so clients always get a consistent response format.

        :param request: The incoming request; its path supplies the session id
            threaded into the error log.
        :param exc: The unhandled exception.
        :returns: A 500 JSON response with ``internal_error`` code.
        """
        if is_cancelled_rpc_error(exc):
            # A peer-cancelled backing call (upstream teardown/restart) is an
            # expected, retryable condition, not a fault: attribute it as
            # transient upstream at WARNING — keeping the ERROR stream for real
            # 500s — and answer with the coded 499 via the standard handler.
            cancelled = OmnigentError(
                "The backing service cancelled the call; please retry.",
                code=ErrorCode.UPSTREAM_CANCELLED,
            )
            _logger.warning(
                "Upstream call cancelled by its peer: %s",
                exc,
                exc_info=exc,
                extra=_error_audit_extra(
                    request,
                    phase="cancelled",
                    code=str(cancelled.code),
                    http_status=str(cancelled.http_status),
                    error_category=cancelled.category.value,
                    error_impact=cancelled.impact.value,
                    error_phase=cancelled.phase.value,
                    error_type=type(exc).__name__,
                ),
            )
            return await _handle_omnigent_error(request, cancelled)
        if is_permission_denied_rpc_error(exc):
            # An upstream PERMISSION_DENIED (e.g. a proxied workspace-hierarchy
            # 403) is an access outcome, not a fault: answer the coded 403 naming
            # the resource instead of an unhandled 500 on every client retry.
            denied = OmnigentError(
                f"Access to {request.url.path} was denied by a backing "
                "service. Verify you still have access to the underlying "
                "resource, or ask an administrator to grant it.",
                code=ErrorCode.UPSTREAM_PERMISSION_DENIED,
            )
            _logger.warning(
                "Upstream call denied by a backing service: %s",
                exc,
                exc_info=exc,
                extra=_error_audit_extra(
                    request,
                    phase="denied",
                    code=str(denied.code),
                    http_status=str(denied.http_status),
                    error_category=denied.category.value,
                    error_impact=denied.impact.value,
                    error_phase=denied.phase.value,
                    error_type=type(exc).__name__,
                ),
            )
            return await _handle_omnigent_error(request, denied)
        # UNKNOWN, not SERVER: an uncaught exception has no code that confirms the
        # fault is ours. Booking it as server would inflate our fault rate; the
        # exception type is logged as a signature to rank for promotion to a real
        # category. The client still gets internal_error / 500.
        _logger.error(
            "Unhandled exception: %s",
            exc,
            exc_info=exc,
            extra=_error_audit_extra(
                request,
                code=str(ErrorCode.INTERNAL_ERROR),
                http_status="500",
                error_category=ErrorCategory.UNKNOWN.value,
                error_impact=ErrorImpact.BLOCKING.value,
                error_phase=ErrorPhase.UNKNOWN.value,
                error_type=type(exc).__name__,
            ),
        )
        request_id = getattr(request.state, "audit_request_id", None)
        return JSONResponse(
            status_code=500,
            headers={"X-Request-Id": request_id} if isinstance(request_id, str) else None,
            content={
                "error": {
                    "code": ErrorCode.INTERNAL_ERROR,
                    "message": "An internal error occurred.",
                },
            },
        )

    def _host_is_online(host_id: str) -> bool:
        """
        Return whether ``host_id`` is currently online, cross-replica.

        Reads from the ``hosts`` DB table (the cross-replica source of
        truth, written by the tunnel endpoint on connect/disconnect)
        rather than the per-replica :class:`HostRegistry`. If the host
        is connected to replica B and the request lands on replica A,
        A's registry won't know about it — the DB will. Mirrors the
        same change made in ``routes/hosts.py`` for ``GET /v1/hosts``.

        When ``host_store`` was not supplied (host support not wired),
        fall back to the local registry: in that configuration no row
        is ever written so the DB would return ``None``.

        A persisted ``"online"`` status is not trusted on its own: a
        host that crashed without a graceful disconnect never runs
        ``set_offline`` and stays ``"online"`` forever. ``is_online``
        also requires the host's last-seen to be fresh
        (``HOST_LIVENESS_TTL_S``), so a stale row reads as offline.

        :param host_id: Host identifier from the session row.
        :returns: ``True`` when the host is online and was seen
            recently.
        """
        if host_store is None:
            return host_registry.get(host_id) is not None
        return host_store.is_online(host_id)

    def _bulk_hosts_online(host_ids: list[str]) -> set[str]:
        """
        Return the subset of ``host_ids`` that are currently online.

        Bulk variant of :func:`_host_is_online` for the sidebar
        online-dot batch path: one ``SELECT ... IN (...)`` over the
        hosts table instead of a per-host query. Same cross-replica
        DB-backed liveness gate; falls back to the per-replica
        registry when ``host_store`` is not wired.

        :param host_ids: Host identifiers to check, e.g.
            ``["host_abc123", "host_def456"]``. Empty input returns
            an empty set.
        :returns: The set of ids whose host is online and fresh.
        """
        if not host_ids:
            return set()
        if host_store is None:
            return {h for h in host_ids if host_registry.get(h) is not None}
        return host_store.online_host_ids(host_ids)

    def _bulk_host_versions(host_ids: list[str]) -> dict[str, str]:
        """
        Map each requested host_id to the version from its live hello frame.

        Resolved from the in-memory host registry only: the host version
        isn't persisted to the hosts table, so a host connected to another
        replica (multi-replica ``host_store`` deploys) is absent here and
        the caller reports ``host_version=None`` for that session — the info
        popover then simply omits the host version. Single-server /
        single-replica deploys (the common case) resolve it fully. The
        registry lookup is an in-memory dict read, so this stays off the
        DB hot path the surrounding bulk liveness query optimizes.

        :param host_ids: Bound host identifiers to resolve, e.g.
            ``["host_abc123"]``. Empty input returns an empty map.
        :returns: ``{host_id: version}`` for every id with a live local
            tunnel; ids without one are absent.
        """
        versions: dict[str, str] = {}
        for host_id in set(host_ids):
            host_conn = host_registry.get(host_id)
            if host_conn is not None:
                versions[host_id] = host_conn.hello.version
        return versions

    def _session_liveness(sid: str) -> SessionLiveness:
        """
        Resolve strict runner + host liveness for one session.

        Single-id wrapper around :func:`_bulk_session_liveness`. See
        that function for the full liveness semantics.

        :param sid: Session/conversation id, e.g. ``"conv_abc123"``.
        :returns: The :class:`SessionLiveness` pair for ``sid``. An id
            with no conversation row resolves to
            ``runner_online=True`` (no runner ⇒ reachable) and
            ``host_online=None`` (no host binding).
        """
        return _bulk_session_liveness([sid]).get(
            sid, SessionLiveness(runner_online=True, host_online=None)
        )

    def _bulk_session_liveness(ids: list[str]) -> dict[str, SessionLiveness]:
        """
        Bulk strict-liveness check with a fixed, small number of SQL
        queries.

        Resolves every session's connectivity in two batch reads —
        one over the conversations table (runner/host binding, via
        :meth:`ConversationStore.get_session_connectivity`) and one
        over the hosts table (:meth:`HostStore.online_host_ids`) —
        rather than the per-session ``get_conversation`` + per-host
        ``is_online`` fan-out the sidebar poll used to drive. That
        fan-out was ``O(n)`` synchronous Lakebase round-trips per
        ``/health`` call (~3 per offline session); for the sidebar's
        20-session batch it serialized ~60 queries on the request,
        and because ``/health`` ran them on the event loop it blocked
        every other in-flight request. See :func:`_session_liveness`
        for the single-id wrapper.

        ``runner_online`` is **strict**: ``True`` iff a runner tunnel
        is currently registered for the session — on THIS replica's
        registry, or (when another replica holds the tunnel) per the
        fresh ``runner_last_seen`` stamp that replica persists on the
        row (:func:`_runner_up`). It deliberately does **not** fold in
        host-relaunch optimism — a dead runner on a live host reads
        ``runner_online=False`` here, paired with ``host_online=True``
        so the open-session view can offer "send a message to wake
        the runner" without misreporting reachability. ``host_online``
        is populated from the same online-hosts batch: ``True`` when
        the session's ``host_id`` is online and fresh, ``False`` when
        a ``host_id`` is set but offline/stale, and ``None`` when the
        session has no ``host_id`` (CLI / local). Liveness is purely
        "is the tunnel up / is the host fresh" — there is no longer a
        deliberate-stop marker that forces a session offline (Stop is
        non-sticky: it drops the runner tunnel, which is reflected here
        as ``runner_online=False``, and the next message relaunches on
        a live host).

        :param ids: Session/conversation ids to check, e.g.
            ``["conv_abc123", "conv_def456"]``.
        :returns: Mapping ``session_id -> SessionLiveness``. Ids with
            no conversation row default to
            ``SessionLiveness(runner_online=True, host_online=None)``
            (mirrors the legacy single-session path, which treated a
            missing row as reachable).
        """
        connectivity = conversation_store.get_session_connectivity(ids)
        # One consistent clock for the whole batch's freshness checks.
        liveness_now = int(time.time())

        def _runner_up(conn: SessionConnectivity) -> bool:
            """A bound runner whose tunnel is registered here or fresh on the row."""
            if conn.runner_id is None:
                return False
            if tunnel_registry.get(conn.runner_id) is not None:
                return True
            # Another replica may hold the tunnel: it stamps
            # ``runner_last_seen`` on connect + a periodic sweep, and
            # clears it on graceful disconnect; an ungraceful death goes
            # stale and self-corrects after the TTL.
            return runner_seen_is_fresh(conn.runner_last_seen, now=liveness_now)

        # Resolve host liveness for every bound host in one query, so
        # ``host_online`` can be reported even when the runner tunnel is
        # up (the open-session view shows host state regardless).
        host_ids_to_check = {
            conn.host_id for conn in connectivity.values() if conn.host_id is not None
        }
        online_hosts = _bulk_hosts_online(list(host_ids_to_check))
        host_versions = _bulk_host_versions(list(host_ids_to_check))
        result: dict[str, SessionLiveness] = {}
        for sid in ids:
            conn = connectivity.get(sid)
            if conn is None:
                # No conversation row — treat as reachable with no host
                # binding, matching the legacy single-session behavior.
                result[sid] = SessionLiveness(runner_online=True, host_online=None)
                continue
            if conn.host_id is None:
                host_online: bool | None = None
                host_version: str | None = None
            else:
                host_online = conn.host_id in online_hosts
                host_version = host_versions.get(conn.host_id)
            if conn.runner_id is None:
                # No runner binding: an in-process executor (or a session
                # not yet dispatched) is reachable — EXCEPT sessions that have
                # no executor to reach and must launch a runner on a host
                # first: an unbound fork (needs a workspace) or an imported
                # transcript (no live executor anywhere). Reporting those
                # offline routes the first message into the resume picker
                # instead of dropping it against a runner that can't start.
                runner_online = not (conn.needs_workspace or conn.imported)
            else:
                # Strict: reachable only if the runner tunnel is up. No
                # host-relaunch optimism — host state lives in host_online.
                runner_online = _runner_up(conn)
            result[sid] = SessionLiveness(
                runner_online=runner_online,
                host_online=host_online,
                host_version=host_version,
            )
        return result

    @app.get("/health")
    async def health(
        session_id: str | None = Query(default=None),
        session_ids: str | None = Query(default=None),
    ) -> dict[str, Any]:
        """
        Liveness check with optional session-scoped runner status.

        Without session params, returns ``{"status": "ok"}`` (bare
        liveness). With ``session_id``, adds a single ``session``
        object. With ``session_ids`` (comma-separated), adds a
        ``sessions`` dict keyed by id — used by the sidebar to
        batch-check all visible sessions in one request. The batch
        path runs a single SQL ``IN`` query, not N per-id round-trips.

        Each per-session object carries both ``runner_online`` (strict
        runner reachability) and ``host_online`` (host tunnel live, or
        ``None`` when the session has no host binding) — see
        :class:`~omnigent.server.routes.sessions.SessionLiveness`.

        :param session_id: Optional single session id, e.g.
            ``"conv_abc123"``.
        :param session_ids: Optional comma-separated session ids
            for batch lookup, e.g.
            ``"conv_abc,conv_def,conv_ghi"``.
        :returns: ``{"status": "ok"}`` with optional ``session``
            and/or ``sessions`` fields. Each session object has shape
            ``{"runner_online": bool, "host_online": bool | None,
            "host_version": str | None}`` (the single ``session``
            object also includes its ``id``). ``host_version`` is the
            bound host's reported version, or ``None`` when there's no
            host binding / the version isn't resolvable on this replica.
        """
        result: dict[str, Any] = {"status": "ok"}
        batch_ids = [s.strip() for s in session_ids.split(",") if s.strip()] if session_ids else []
        # Resolve every requested id (single + batch) in ONE lookup. The
        # online-dot lookups hit the database (conversations + hosts
        # tables) and MUST run in a worker thread, not inline on the
        # event loop: the sidebar polls this endpoint every 1-2s with
        # every visible session id, and a single-worker uvicorn deploy
        # shares one event loop across all requests. Running the blocking
        # psycopg calls inline serialized every concurrent request behind
        # them (a trivial conversation load queued for seconds). See
        # ``_bulk_session_liveness`` for the query-count reduction.
        all_ids = ([session_id] if session_id is not None else []) + batch_ids
        liveness = await asyncio.to_thread(_bulk_session_liveness, all_ids) if all_ids else {}
        # Missing ids default to reachable / no-host, matching the bulk
        # lookup's own missing-row terminal.
        _missing = SessionLiveness(runner_online=True, host_online=None)

        def _liveness_or_missing(sid: str) -> SessionLiveness:
            found = liveness.get(sid)
            return found if found is not None else _missing

        if session_id is not None:
            single = _liveness_or_missing(session_id)
            result["session"] = {
                "id": session_id,
                "runner_online": single.runner_online,
                "host_online": single.host_online,
                "host_version": single.host_version,
            }
        if session_ids is not None:
            result["sessions"] = {
                sid: {
                    "runner_online": (sl := _liveness_or_missing(sid)).runner_online,
                    "host_online": sl.host_online,
                    "host_version": sl.host_version,
                }
                for sid in batch_ids
            }
        return result

    @app.get("/api/version")
    async def version() -> dict[str, str]:
        """
        Return the installed omnigent package version.

        Used by the web UI to include version info in bug reports.

        :returns: ``{"version": "<semver string>"}``,
            e.g. ``{"version": "0.1.0"}``; a stamped distribution build adds
            ``"distribution"``, e.g. ``"0.21.0-wukong.12"``.
        """
        from omnigent.distribution import DISTRIBUTION_VERSION

        if DISTRIBUTION_VERSION:
            return {"version": _server_version(), "distribution": DISTRIBUTION_VERSION}
        return {"version": _server_version()}

    @app.get("/.well-known/omnigent.json")
    async def well_known_manifest() -> dict[str, object]:
        """Version manifest for NON-BROWSER clients — chiefly the desktop shell.

        The desktop shell ships and updates on its own cadence, so any
        installed build can meet any server version. The shell is the side
        that must adapt (the user may not update it for months), and to adapt
        it first has to know what it is talking to. This endpoint is that
        answer, fetched BEFORE the SPA loads — unlike ``/v1/info``, which the
        SPA reads after boot and which is therefore useless to the shell when
        deciding how to open a window in the first place.

        Contract, in the order a client should apply it:

        1. ``manifest_version`` (int) versions this ENVELOPE. Clients gate on
           ``>=``, never ``==``, so a newer server keeps working with an older
           shell. See :data:`WELL_KNOWN_MANIFEST_VERSION` for when it bumps —
           adding a field never does.
        2. ``server_version`` (str) is the installed omnigent package version,
           the same value as ``/api/version`` and ``/v1/info.server_version``.
           Informational: for display and bug reports, NOT for gating. Gate on
           the fields below, which state capability directly rather than making
           every client hardcode "which release added X".
        3. ``min_desktop_version`` (str | null) is the oldest desktop build this
           server still supports. Null means no floor — the overwhelmingly
           common case, and what every shipped shell must treat as "fine".
           A server sets it only to signal a genuinely breaking change.
        4. Everything else is additive detail an older client may ignore
           wholesale. ``ui`` describes where server-driven chrome lives, so a
           shell can place its own window furniture without guessing from the
           version number: ``server_picker`` is ``"sidebar"`` on builds that
           dock the picker at the sidebar's bottom (it was ``"titlebar"``,
           centered in the macOS title-bar strip, before this).
        5. ``auth`` tells a native client how this server signs users in,
           before it loads anything. ``mode`` is ``"oidc"``, ``"accounts"``,
           ``"header"``, ``"custom"`` (an embedding app's own provider), or
           ``"none"``. ``"oidc"`` also promises the native loopback sign-in
           (``/auth/login`` native parameters + ``POST /auth/native-token``).
           ``session_cookie`` names the session cookie for ``oidc`` and
           ``accounts`` and is ``null`` otherwise. ``native_redirect_uris``
           lists the private-use-scheme redirects (the iOS and Android apps'
           ``ai.omnigent.ios:/oauth/callback`` and
           ``ai.omnigent.android:/oauth/callback``) the native sign-in accepts
           besides loopback, sorted, for ``oidc``; ``null`` otherwise. Each
           app gates on its own URI being listed, because servers that don't
           accept it answer that redirect with 400. A missing
           ``auth`` (older servers) means "sign in as before".
        6. ``server_name`` (str | null) is the operator's display name for
           this deployment (``branding.server_name``), for clients that list
           several servers. Self-asserted by the server, so clients show it
           for display only and keep the host in any trust decision. Null
           when unset; it never falls back to ``branding.app_name``.

        Unknown fields MUST be ignored, and a missing manifest (404 — every
        server older than this route) MUST be treated as the pre-manifest
        baseline, not an error: the shell falls back to its current behavior.
        That is what makes an old shell + new server and a new shell + old
        server both work.

        Authentication: intentionally UNAUTHED, like ``/v1/info``. A client
        must be able to read this before it holds a session cookie — the whole
        point is to consult it before loading the app. It exposes only the
        version already public via ``/api/version``, coarse UI-shape
        strings, and the sign-in mode and cookie name any visitor already
        learns from ``/v1/info`` and the login redirect, so there is
        nothing here to leak.

        Served under ``/.well-known/`` (RFC 8615) so it sits at a fixed,
        guessable path that never collides with an SPA client route.

        :returns: The manifest described above.
        """
        mode = auth_mode(auth_provider)
        native_redirect_uris: list[str] | None = None
        if mode == "oidc":
            from omnigent.server.routes.auth import NATIVE_APP_REDIRECT_URIS

            native_redirect_uris = sorted(NATIVE_APP_REDIRECT_URIS)
        return {
            "manifest_version": WELL_KNOWN_MANIFEST_VERSION,
            "server_version": _server_version(),
            # No floor today: every desktop build in the wild works against
            # this server. Kept present-but-null so clients can rely on the
            # key existing and exercise the "no floor" path from day one.
            "min_desktop_version": None,
            "ui": {"server_picker": "sidebar"},
            "auth": {
                "mode": mode,
                "session_cookie": getattr(auth_provider, "session_cookie_name", None),
                "native_redirect_uris": native_redirect_uris,
            },
            "server_name": branding_snapshot.server_name,
        }

    @app.put("/v1/system/telemetry", response_model=TelemetryStatus)
    async def update_telemetry(request: Request, body: TelemetrySettingsUpdate) -> TelemetryStatus:
        from omnigent.server.routes.default_policies import _require_admin
        from omnigent.server.sharing_settings import write_telemetry_enabled_override

        if auth_provider is not None and permission_store is None:
            raise OmnigentError("Admin privileges required", code=ErrorCode.FORBIDDEN)
        await _require_admin(request, auth_provider, permission_store)
        async with telemetry_write_lock:
            if (await asyncio.to_thread(telemetry_settings.status)).locked:
                raise OmnigentError(
                    "Telemetry is locked by the deployment", code=ErrorCode.CONFLICT
                )
            try:
                await asyncio.to_thread(write_telemetry_enabled_override, body.telemetry_enabled)
            except OSError as exc:
                raise HTTPException(503, "Telemetry setting could not be saved") from exc
            await asyncio.to_thread(usage_telemetry.refresh)
            return await asyncio.to_thread(telemetry_settings.status)

    @app.get("/v1/info", response_model=ServerInfoResponse)
    async def info(request: Request, response: Response) -> ServerInfoResponse:
        """Runtime capabilities probe for the SPA + CLI.

        Returned at app boot by the frontend (and by ``omnigent
        login`` when it needs to choose between flows). Drives
        conditional route registration and chrome on the SPA side
        — when ``accounts_enabled`` is false, the SPA never
        registers ``/login``, ``/register``, ``/members`` and
        never renders the AccountMenu, so the bundle behaves
        identically to a build without accounts for header / OIDC
        deploys (in particular, hosted deployments).

        Authentication: this endpoint is intentionally UNAUTHED
        so the SPA can probe it before holding a session cookie.
        It exposes no sensitive state — only the active auth
        source, the login URL, whether first-run admin setup is
        still pending (``needs_setup``), coarse capability
        booleans (``databricks_features``,
        ``managed_sandboxes_enabled``, ``dictation_available``,
        ``dictation_punctuation_available``, ``single_user``), the
        short sandbox provider name
        (``sandbox_provider``) the web UI labels the new-session
        sandbox option with, and the installed
        ``server_version`` (already public via ``/api/version``).
        """
        from omnigent.server.auth import local_single_user_enabled

        response.headers["Cache-Control"] = "no-store"
        # Same helper as the manifest's auth.mode, so the two never disagree.
        accounts_enabled = auth_mode(auth_provider) == "accounts"
        login_url = getattr(auth_provider, "login_url", None)
        # single_user marks the explicit single-user local runtime
        # (OMNIGENT_LOCAL_SINGLE_USER=1, set by the managed local spawn paths).
        # This is the ONLY signal that distinguishes a genuine one-user server
        # from a multi-user header-auth deploy (e.g. an SSO proxy injecting
        # X-Forwarded-Email) — both report accounts_enabled=false / login_url
        # null. The SPA uses it to hide account/sharing chrome that has no
        # meaning without other users.
        single_user = local_single_user_enabled()
        # needs_setup drives the SPA's first-run "Create admin" form:
        # true only in accounts mode while no password-having account
        # exists yet. Same predicate bootstrap_admin uses, computed
        # live so it flips to false the instant /auth/setup (or any
        # login) creates the first admin. Exposing it is safe — it's a
        # boolean about whether setup is pending, not a secret.
        needs_setup = False
        if accounts_enabled and account_store is not None:
            needs_setup = not any(u.has_password for u in account_store.list_users())
        # databricks_features gates the Databricks-only UI hints (the
        # "Databricks Lakebox" connect tab). True only when the lakebox launcher
        # module is present; otherwise the SPA shows the provider-agnostic hints.
        # find_spec is side-effect-free (no import).
        import importlib.util

        databricks_features = (
            importlib.util.find_spec("omnigent.onboarding.sandboxes.lakebox") is not None
        )
        # managed_sandboxes_enabled gates the web UI's sandbox
        # option on the new-session screen: true only when a `sandbox:`
        # config is wired AND its provider can actually serve a managed
        # launch (staged providers parse but reject at launch — they
        # must not advertise the option).
        # sandbox_provider names the backing provider (e.g. "modal",
        # "islo") so the web UI can label the option per provider
        # ("Modal Sandbox" / "Islo Sandbox") instead of the
        # generic "New Sandbox". Only surfaced when the option is
        # actually offered; None when no provider is named (embedding
        # configs may leave it unset) so the UI keeps the generic label.
        # sandbox_providers lists every launch-capable provider (one picker
        # row each); sandbox_provider keeps naming the first, so a bundle
        # cached before this field existed still shows its single option.
        managed_sandboxes_enabled = False
        sandbox_provider = None
        sandbox_providers: list[str] = []
        sandbox_provider_capabilities: dict[str, dict[str, bool]] = {}
        sandbox_provider_automation_notices: dict[str, str] = {}
        if sandbox_config is not None and sandbox_config.managed_launch_supported:
            managed_sandboxes_enabled = True
            sandbox_provider = sandbox_config.default.provider
            sandbox_providers = list(sandbox_config.launchable_providers())
            sandbox_provider_capabilities = sandbox_config.provider_ui_capabilities()
            sandbox_provider_automation_notices = sandbox_config.provider_automation_notices()
        # enabled_connections lists the connection providers this deploy has
        # wired (config + store present), in a stable order. The web UI shows
        # the Sandbox Integrations nav when the list is non-empty and renders
        # one panel per provider. A provider appears only when both its config
        # and its connection store are present.
        enabled_connections = [
            provider
            for provider in ("github", "databricks")
            if getattr(app.state, f"{provider}_config", None) is not None
            and getattr(app.state, f"{provider}_store", None) is not None
        ]
        if mcp_registry is not None:
            enabled_connections.append("mcp")
        # sharing_mode is the server's session-sharing policy
        # (on/read_only/off), surfaced so the web app can hide the Share
        # control (off) or restrict it to read-only (read_only) in lockstep
        # with the server-side grant gate.
        sharing_mode = app.state.sharing_mode()
        # public_sharing_enabled: whether the __public__ (anyone-with-the-link)
        # grant is allowed. Independent of sharing_mode — drives whether the
        # Share modal shows the "Public access" toggle.
        public_sharing_enabled = app.state.public_sharing()
        # server_version is the installed omnigent package version (same
        # source as /api/version), surfaced so the web UI can show it in the
        # session info popover alongside the per-session host version.
        # smart_routing_enabled: true when the server can route from ANY source
        # — a configured RoutingClient (a server llm: block, routing.provider=
        # external, or an explicit routing_backends pair) or a managed
        # deployment's policy_llm_connection_factory.
        # smart_routing_sources names WHICH router can answer: "external" is the
        # workspace AI-Gateway task_v1 client, "oss" the built-in judge. A
        # harness whose inference is not gateway-backed can only be served by
        # the built-in one, so the SPA and the CLI read this to pick a source
        # instead of hiding the surface.
        # Both come from one helper, so the flag can never claim routing is off
        # for a deployment whose sources say a router would answer.
        try:
            from omnigent.runtime._globals import _caps
            from omnigent.server.routing_backend import routing_available, routing_sources

            smart_routing_enabled = routing_available(_caps)
            smart_routing_sources = routing_sources(_caps)
        except ImportError:
            smart_routing_enabled = False
            smart_routing_sources = {"external": False, "oss": False}
        # Resolve the gate per request with the same resolver used by route enforcement.
        current_harness_install_enabled = harness_install_enabled(app.state.harness_install)
        frontend_features = app.state.feature_flags.frontend_dict()
        # An independent first task can use orchestration even when follow-ups are disabled.
        frontend_features["session_peer_reach"] = app.state.feature_flags.enabled(
            Feature.SESSION_ORCHESTRATION
        )
        frontend_features["session_peer_reach_ready"] = app.state.session_peer_reach_ready
        frontend_features[Feature.HARNESS_INSTALL.value] = current_harness_install_enabled
        from omnigent.server.routes.blind_secret import blind_credentials_available

        frontend_features["blind_credentials"] = blind_credentials_available(
            mcp_registry, auth_provider, permission_store, conversation_store
        )
        # The flag alone doesn't mount the space routes; the web reads this to show spaces.
        frontend_features[Feature.SPACES.value] = app.state.spaces_available()
        # installable_harnesses: the exact harness ids the install route accepts
        # (bare ids + native spellings resolving to an npm-installable family),
        # so the SPA offers setup only where it will succeed and never has to
        # duplicate the server's allowlist. Empty when the feature is off, so a
        # disabled flag also blanks the set the UI keys off of.
        from omnigent.onboarding.harness_install import ui_installable_harnesses

        installable_harnesses = (
            sorted(ui_installable_harnesses()) if current_harness_install_enabled else []
        )
        # dictation_available gates the composer mic button's server
        # speech-to-text fallback (designs/server-dictation.md). Checks
        # config presence only (extra installed + models on disk) — no
        # model is loaded here.
        from omnigent.server.dictation import engine_availability, punctuation_availability

        dictation_available, _ = engine_availability()
        dictation_punctuation_available, _ = punctuation_availability()
        from omnigent.server.server_config import attachment_limits

        filesystem_attachment_policy = app.state.filesystem_attachment_policy()
        automations_enabled = app.state.automations_available()
        set_local_artifact_browser_cookie(request, response, auth_provider)
        automation_sharing = automations_enabled and scheduled_task_sharing_supported(
            app.state, permission_store
        )
        workflows_available = (
            frontend_features[Feature.WORKFLOWS.value]
            and workflows.open_store(conversation_store) is not None
        )
        return ServerInfoResponse.model_validate(
            {
                "factory_available": (
                    app.state.factory is not None and app.state.factory.may_be_enabled()
                ),
                "accounts_enabled": accounts_enabled,
                "browser_approval_available": browser_approval_supported(auth_provider),
                "push_credentials_required": authentication_requires_identity(auth_provider),
                "telemetry": await asyncio.to_thread(telemetry_settings.status),
                "browser_annotations_available": annotation_enabled
                and annotation_storage_supported,
                "api_keys_available": api_keys_enabled,
                "connected_apps_available": connected_apps_enabled,
                "single_user": single_user,
                "login_url": login_url,
                "needs_setup": needs_setup,
                "databricks_features": databricks_features,
                "managed_sandboxes_enabled": managed_sandboxes_enabled,
                # Implementation support also applies to shared-project grantees.
                "factory_ticket_events_newest_first": app.state.factory is not None
                and app.state.feature_flags.may_be_enabled(Feature.FACTORY),
                "durable_initial_input": startup_inputs is not None,
                "ticket_activity_push": (
                    app.state.factory is not None and app.state.factory.may_be_enabled()
                ),
                "sandbox_provider": sandbox_provider,
                "sandbox_providers": sandbox_providers,
                "sandbox_provider_capabilities": sandbox_provider_capabilities,
                "sandbox_provider_automation_notices": sandbox_provider_automation_notices,
                "enabled_connections": enabled_connections,
                "sharing_mode": sharing_mode.value,
                "public_sharing_enabled": public_sharing_enabled,
                "public_sharing_max_level": app.state.public_sharing_max_level().value,
                "sibling_session_destinations": app.state.sibling_session_destinations().value,
                "server_version": _server_version(),
                "smart_routing_enabled": smart_routing_enabled,
                "smart_routing_sources": smart_routing_sources,
                "features": frontend_features,
                "harness_install_enabled": current_harness_install_enabled,
                "installable_harnesses": installable_harnesses,
                "dictation_available": dictation_available,
                "dictation_punctuation_available": dictation_punctuation_available,
                "scheduled_task_worktrees": True,
                "scheduled_task_notifications": True,
                "archive_worktree_cleanup": True,
                "session_search_scope": True,
                "session_mute": True,
                "session_create_mute": True,
                "project_mute": True,
                "session_list_scoped_archives": True,
                "scripted_sessions": app.state.feature_flags.enabled(Feature.SCRIPTED_SESSIONS),
                "sibling_sessions": frontend_features[Feature.SIBLING_SESSIONS.value],
                "session_nest_moves": True,
                "request_managed_sandbox_host_id": True,
                "session_fork_workspaces": True,
                "session_bundle_model_override": True,
                "move_to_managed_sandbox": True,
                "agent_install": agent_store.supports_user_agents,
                "agent_detail": True,
                "agent_config_edit": agent_store.supports_config_edit
                and artifact_store is not None,
                "session_event_types": sorted(CLIENT_SESSION_EVENT_TYPES),
                "session_claude_sdk_clear": True,
                "codex_nonblocking_decline": True,
                "session_rewind": True,
                "session_pull_requests": session_pull_requests.open_store(conversation_store)
                is not None,
                "scheduled_task_run_pull_requests": session_pull_requests.open_store(
                    conversation_store
                )
                is not None,
                "session_journal": frontend_features[Feature.WORKFLOWS.value]
                and session_journal.open_store(conversation_store) is not None,
                "workflows": workflows_available,
                "workflow_sharing": workflows_available
                and stores_workflow_grants(permission_store),
                "spaces": app.state.spaces_available(),
                "space_sharing": app.state.spaces_available()
                and stores_space_grants(permission_store),
                "space_copy": app.state.spaces_available(),
                "space_templates": app.state.spaces_available()
                and stores_space_grants(permission_store),
                # Share modes, template links and collection defaults (/v1/spaces/templates/
                # {id}, .../use, /v1/spaces/{id}/share-mode).
                "space_template_links": app.state.spaces_available()
                and (
                    stores_space_grants(permission_store)
                    or not isinstance(
                        getattr(app.state, "space_access", None), PermissionStoreSpaceAccess
                    )
                ),
                "space_shared_listing": getattr(app.state, "space_access", None) is None
                or app.state.space_access.lists_shared,
                "space_drafts": bool(app.state.spaces_available()),
                # Something can reach the viewer as shared: grants in the permission store, or
                # a deployment's own access rules.
                "space_shared_list": app.state.spaces_available()
                and (
                    stores_space_grants(permission_store)
                    or not isinstance(
                        getattr(app.state, "space_access", None), PermissionStoreSpaceAccess
                    )
                ),
                "session_title_instructions": user_settings_store is not None,
                "admin_view": admin_view_supported,
                "filesystem_attachments": {
                    "extensions": sorted(filesystem_attachment_policy.extensions),
                    "all_types": filesystem_attachment_policy.all_types,
                },
                "scheduled_task_projects": automations_enabled and project_store is not None,
                "scheduled_task_inbox": automations_enabled,
                "scheduled_task_one_time": automations_enabled
                and bool(app.state.one_time_automations_enabled),
                "scheduled_task_sharing": automation_sharing,
                "scheduled_task_shared_with_me": automation_sharing,
                "scheduled_task_clone": automations_enabled
                and bool(app.state.scheduled_task_dispatch_enabled),
                "scheduled_task_retries": automations_enabled
                and bool(app.state.automation_retries_enabled),
                "scheduled_task_overlap_modes": [
                    mode
                    for mode, enabled in (
                        ("allow", True),
                        ("skip", app.state.automation_overlap_mode_enabled),
                        ("queue", app.state.automation_overlap_queue_enabled),
                    )
                    if enabled and (automations_enabled or mode == "allow")
                ],
                "session_timers": bool(app.state.session_timers_enabled),
                "session_loops": scheduled_task_store is not None,
                "session_loop_creation": bool(app.state.session_timers_enabled)
                and app.state.feature_flags.enabled(Feature.SESSION_LOOPS),
                "session_move_source_checks": True,
                "session_settings_source_checks": True,
                "session_organize_source_checks": True,
                "session_archive_runner_checks": True,
                "sibling_other_project_standalone": True,
                "memory": app.state.memory_available(),
                "automations_enabled": automations_enabled,
                "usage_board_enabled": agent_quota_service.usage_enabled,
                "task_board_enabled": task_board_enabled(resolved_server_config),
                "task_board_native_attention_enabled": task_board_native_attention_enabled(
                    resolved_server_config
                ),
                "task_board_digest_contract": 1
                if task_board_enabled(resolved_server_config)
                else 0,
                "attention_hub_enabled": attention_hub_enabled(resolved_server_config),
                "inbox_items_available": app.state.inbox_items_available(),
                "inbox_mark_all_read": app.state.inbox_items_available(),
                "proactive_agent_available": app.state.proactive_agent_available(),
                "automation_trigger_poll_minutes": trigger_poll_minutes,
                "branding": branding_snapshot.config(),
                "attachment_limits": attachment_limits(),
                "attachment_oversize_to_filesystem": True,
                "session_archive_available": isinstance(
                    conversation_store, SqlAlchemyConversationStore
                ),
                "picker": picker_curation.config(),
            }
        )

    @app.get(
        "/v1/branding/logo/{variant}",
        response_class=Response,
        responses={
            200: {
                "description": "Validated raster branding image",
                "content": {
                    media_type: {"schema": {"type": "string", "format": "binary"}}
                    for media_type in (
                        "image/gif",
                        "image/jpeg",
                        "image/png",
                        "image/webp",
                        "image/x-icon",
                    )
                },
            },
            404: {"description": "Branding image not configured or invalid"},
        },
    )
    async def branding_logo(variant: str) -> Response:
        """Serve a validated public branding asset, or 404 when unset."""
        asset = branding_snapshot.logo_asset(variant)
        if asset is None:
            raise StarletteHTTPException(status_code=404, detail="Branding logo not found")
        return Response(
            content=asset.content,
            media_type=asset.media_type,
            headers={"X-Content-Type-Options": "nosniff"},
        )

    @app.get(
        "/v1/me",
        response_model=CurrentUserResponse,
        response_model_exclude_unset=True,
    )
    async def me(request: Request, http_response: Response) -> dict[str, Any] | JSONResponse:
        """Return the current user's identity.

        Reads the user from the auth provider (same logic that
        session routes use). The frontend calls this on load to
        discover who it is.

        Also returns ``is_admin`` — the mode-agnostic admin signal
        (the shared ``users.is_admin`` column, set by the admin-list
        promotion at login). The SPA gates admin chrome on it in
        EVERY mode, including OIDC/SSO where the accounts-only
        ``/auth/me`` endpoint does not exist.

        An identity the admin list names but the database doesn't yet
        flag is promoted here, as login does for OIDC and accounts.
        Header auth has no login step, so without this a listed admin
        would see admin chrome that every admin-gated route refuses.

        When OIDC is active and the user is unauthenticated,
        returns 401 with a ``login_url`` so the frontend knows
        where to redirect.

        :param request: The incoming FastAPI request.
        :returns: ``{"user_id": "alice@example.com", "is_admin": true}``,
            ``{"user_id": null, "is_admin": false}`` if unauthenticated
            in header mode, or 401 with ``login_url`` in OIDC mode.
        """
        user_id: str | None = None
        if auth_provider is not None:
            user_id = auth_provider.get_user_id(request)
        login_url = getattr(auth_provider, "login_url", None)
        if user_id is None and login_url is not None:
            return JSONResponse(
                status_code=401,
                content={"user_id": None, "login_url": login_url},
                headers={"Cache-Control": "private, no-store"},
            )
        http_response.headers["Cache-Control"] = "private, no-store"
        is_admin = False
        if user_id is not None:
            listed = admin_list.is_admin(user_id)
            flagged = permission_store is not None and permission_store.is_admin(user_id)
            if listed and not flagged and permission_store is not None:
                # Same promotion OIDC runs at login (see routes/auth.py). Best-effort:
                # a failed write must not break identity resolution.
                try:
                    await asyncio.to_thread(permission_store.ensure_user, user_id)
                    await asyncio.to_thread(
                        promote_if_listed, admin_list, permission_store, user_id
                    )
                except Exception:
                    _logger.warning("Could not promote listed admin %s", user_id, exc_info=True)
            # Still report the list, so admin chrome shows even if promotion failed.
            is_admin = flagged or listed
        preferences = None
        preferences_owner: str | None = None
        if auth_provider is None:
            preferences_owner = RESERVED_USER_LOCAL
        elif user_id is not None:
            preferences_owner = user_id
        if user_preferences_store is not None and preferences_owner is not None:
            preferences = await asyncio.to_thread(
                user_preferences_store.get,
                preferences_owner,
            )
        response: dict[str, Any] = {
            "user_id": user_id,
            "is_admin": is_admin,
        }
        # Preserve the response contract for create_app consumers that have not
        # adopted preferences persistence.
        if user_preferences_store is not None:
            response["preferences"] = preferences
        return response

    @app.get("/v1/child-checkin/defaults")
    async def child_checkin_defaults(request: Request) -> dict[str, str]:
        from omnigent.server.child_idle import DEFAULT_CHECKIN_INSTRUCTIONS

        require_user(request, auth_provider)
        return {"instructions": DEFAULT_CHECKIN_INSTRUCTIONS}

    def _preferences_store() -> SqlAlchemyUserPreferencesStore:
        if user_preferences_store is None:
            raise StarletteHTTPException(
                status_code=503,
                detail="Synced user preferences are unavailable",
            )
        return user_preferences_store

    from omnigent.server.routes.session_choice import create_session_choice_router

    app.include_router(
        create_session_choice_router(user_preferences_store, auth_provider),
        prefix="/v1",
        tags=["session_choice"],
    )

    def _preferences_owner(request: Request) -> tuple[str, bool]:
        owner = require_user(request, auth_provider) or RESERVED_USER_LOCAL
        from omnigent.server.auth import UnifiedAuthProvider

        accounts_mode = (
            isinstance(auth_provider, UnifiedAuthProvider) and auth_provider._source == "accounts"
        )
        # Accounts are created only by the account lifecycle. The store checks
        # the user row inside its write transaction, so a stale cookie cannot
        # recreate an account deleted concurrently with this request.
        return owner, not accounts_mode

    _preferences_http_max_bytes = USER_PREFERENCES_MAX_BYTES + 4096

    async def _read_preferences_body(
        request: Request,
        model: type[BaseModel],
        *,
        invalid_detail: str = "Invalid preferences payload",
    ) -> BaseModel:
        content_length = request.headers.get("content-length")
        if content_length is not None:
            try:
                if int(content_length) > _preferences_http_max_bytes:
                    raise StarletteHTTPException(
                        status_code=413,
                        detail="Preferences body too large",
                    )
            except ValueError as exc:
                raise StarletteHTTPException(
                    status_code=400,
                    detail="Invalid Content-Length",
                ) from exc
        body = bytearray()
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > _preferences_http_max_bytes:
                raise StarletteHTTPException(status_code=413, detail="Preferences body too large")
        try:
            return model.model_validate_json(bytes(body))
        except ValidationError as exc:
            raise StarletteHTTPException(
                status_code=422,
                detail=invalid_detail,
            ) from exc

    def _guard_peer_reach_preference_write(value: Any, *, namespace: str) -> None:
        """Keep reach editing fail-closed until rollout evidence opts in."""
        if namespace != "session_collab" or peer_reach_write_allowed(
            value, ready=app.state.session_peer_reach_ready
        ):
            return
        raise StarletteHTTPException(
            status_code=409,
            detail="Session reach settings are unavailable during rollout",
        )

    _preference_write_hits: dict[str, list[float]] = {}
    _preference_last_rate_cleanup = 0.0

    _preferences_envelope_request_schema: dict[str, Any] = {
        "type": "object",
        "additionalProperties": False,
        "required": ["version", "settings"],
        "properties": {
            "version": {"type": "integer", "const": 1},
            "settings": {
                "type": "object",
                "propertyNames": {"enum": sorted(USER_PREFERENCE_NAMESPACES)},
                "additionalProperties": {},
            },
        },
    }
    _preferences_patch_request_schema: dict[str, Any] = {
        "type": "object",
        "additionalProperties": False,
        "required": ["value"],
        "properties": {
            "value": {},
            "terminal_keyboard": {"type": "object"},
            "task_board_import": {"type": "object"},
            "task_board_host_aliases": {
                "type": "object",
                "additionalProperties": {"type": ["string", "null"]},
            },
            "attention_digest_upsert": {"type": "object"},
            "attention_digest_delete": {"type": "string", "minLength": 1, "maxLength": 128},
            "usage_board_bands": {
                "type": "object",
                "required": ["expected", "next"],
                "properties": {
                    key: {"type": "array", "items": {"type": "object"}}
                    for key in ("expected", "next")
                },
            },
        },
    }
    _preferences_error_responses: dict[int | str, dict[str, Any]] = {
        400: {"description": "Invalid Content-Length header"},
        401: {"description": "Authentication required or account deleted"},
        413: {"description": "Request body exceeds the preferences limit"},
        415: {"description": "Request body is not application/json"},
        422: {"description": "Invalid preferences payload or namespace"},
        429: {"description": "Per-user write rate exceeded"},
        503: {"description": "Preferences persistence is unavailable"},
    }

    def _check_preference_write_rate(owner: str) -> None:
        nonlocal _preference_last_rate_cleanup
        now = time.monotonic()
        cutoff = now - 60.0
        hits = [hit for hit in _preference_write_hits.get(owner, ()) if hit > cutoff]
        if len(hits) >= 120:
            _preference_write_hits[owner] = hits
            raise StarletteHTTPException(
                status_code=429,
                detail="Too many preference updates",
                headers={"Retry-After": "60"},
            )
        if owner not in _preference_write_hits and len(_preference_write_hits) >= 10_000:
            # Throttle the full-map cleanup so rotating new identities cannot
            # turn a bounded-memory guard into repeated O(n) work.
            if now - _preference_last_rate_cleanup >= 1.0:
                _preference_last_rate_cleanup = now
                expired = [
                    key
                    for key, key_hits in _preference_write_hits.items()
                    if not key_hits or key_hits[-1] <= cutoff
                ]
                for key in expired:
                    _preference_write_hits.pop(key, None)
            if len(_preference_write_hits) >= 10_000:
                raise StarletteHTTPException(
                    status_code=429,
                    detail="Too many preference updates",
                    headers={"Retry-After": "60"},
                )
        hits.append(now)
        _preference_write_hits[owner] = hits

    @app.put(
        "/v1/me/preferences",
        response_model=UserPreferencesEnvelope,
        dependencies=[Depends(require_json_content_type)],
        responses=_preferences_error_responses,
        openapi_extra={
            "requestBody": {
                "required": True,
                "content": {"application/json": {"schema": _preferences_envelope_request_schema}},
            }
        },
    )
    async def initialize_user_preferences(
        request: Request,
    ) -> UserPreferencesEnvelope:
        """Initialize the caller's full preference envelope exactly once."""
        store = _preferences_store()
        owner, create_if_missing = _preferences_owner(request)
        _check_preference_write_rate(owner)
        body = await _read_preferences_body(request, UserPreferencesEnvelope)
        assert isinstance(body, UserPreferencesEnvelope)
        _guard_peer_reach_preference_write(
            body.settings.get("session_collab"), namespace="session_collab"
        )
        attention_actor = None
        if "attention" in body.settings:
            from omnigent.server.routes.task_attention import get_attention_actor

            actor = await asyncio.to_thread(
                get_attention_actor, request, owner, auth_provider, root_only=True
            )
            if actor.session is not None:
                raise StarletteHTTPException(
                    status_code=403, detail="Use the attention namespace PATCH"
                )
            attention_actor = actor.id
        try:
            persisted = await asyncio.to_thread(
                store.initialize,
                owner,
                body.model_dump(mode="python"),
                create_if_missing=create_if_missing,
                attention_actor=attention_actor,
            )
        except UserPreferencesUserNotFoundError as exc:
            raise StarletteHTTPException(
                status_code=401,
                detail="Account no longer exists",
            ) from exc
        except UserPreferencesValidationError as exc:
            raise StarletteHTTPException(status_code=422, detail=str(exc)) from exc
        return UserPreferencesEnvelope.model_validate(persisted)

    @app.patch(
        "/v1/me/preferences/{namespace}",
        response_model=UserPreferencesEnvelope,
        dependencies=[Depends(require_json_content_type)],
        responses={
            **_preferences_error_responses,
            409: {
                "description": "Preference revision changed or a revisioned endpoint is required"
            },
        },
        openapi_extra={
            "requestBody": {
                "required": True,
                "content": {"application/json": {"schema": _preferences_patch_request_schema}},
            }
        },
    )
    async def patch_user_preferences_namespace(
        namespace: UserPreferenceNamespace,
        request: Request,
    ) -> UserPreferencesEnvelope:
        """Atomically merge or remove one namespace for the current user."""
        store = _preferences_store()
        owner, create_if_missing = _preferences_owner(request)
        if namespace == "calling_defaults":
            raise StarletteHTTPException(
                status_code=409,
                detail="Calling defaults require revisioned updates. Reload the settings page.",
            )
        _check_preference_write_rate(owner)
        # Older servers use the default detail when they reject the new patch format.
        body = await _read_preferences_body(
            request,
            UserPreferenceNamespacePatchRequest,
            invalid_detail="Invalid preference update",
        )
        assert isinstance(body, UserPreferenceNamespacePatchRequest)
        _guard_peer_reach_preference_write(body.value, namespace=str(namespace))
        attention_actor = None
        on_attention_change = None
        if namespace == "attention":
            from omnigent.server.routes.task_attention import (
                get_attention_actor,
                settings_notice,
            )

            if getattr(app.state, "task_board_store", None) is None:
                raise StarletteHTTPException(status_code=404, detail="Attention is disabled")
            attention_actor = await asyncio.to_thread(
                get_attention_actor, request, owner, auth_provider, root_only=True
            )
            notice = settings_notice(request, owner, attention_actor)
            if notice is not None:
                on_attention_change = partial(notice, "personal")

        def write() -> dict[str, Any]:
            pools = (
                agent_quota_service.usage_board_pool_ids(owner)
                if namespace == "usage_context" and body.usage_board_bands is not None
                else nullcontext(None)
            )
            with pools as live_pools:
                return store.patch_namespace(
                    owner,
                    namespace,
                    body.value,
                    terminal_keyboard=body.terminal_keyboard,
                    usage_board_bands=body.usage_board_bands,
                    task_board_import=body.task_board_import,
                    task_board_host_aliases=body.task_board_host_aliases,
                    live_usage_pools=live_pools,
                    create_if_missing=create_if_missing,
                    attention_actor=attention_actor.id if attention_actor else None,
                    attention_digest_upsert=body.attention_digest_upsert,
                    attention_digest_delete=body.attention_digest_delete,
                    on_attention_change=on_attention_change,
                )

        before_child_idle = None
        if namespace == "child_idle":
            from omnigent.server.user_preferences_store import read_child_idle_settings

            before_child_idle = await asyncio.to_thread(read_child_idle_settings, store, owner)

        try:
            persisted = await asyncio.to_thread(write)
            if namespace == "usage_context":
                agent_quota_service.invalidate_read_cache(owner)
            elif namespace == "child_idle" and before_child_idle is not None:
                sweeper = getattr(app.state, "child_idle", None)
                if sweeper is not None and hasattr(sweeper, "notify_child_idle_settings_changed"):
                    from omnigent.server.user_preferences_store import read_child_idle_settings

                    try:
                        after_child_idle = await asyncio.to_thread(
                            read_child_idle_settings, store, owner
                        )
                        await sweeper.notify_child_idle_settings_changed(
                            before_child_idle,
                            after_child_idle,
                        )
                    except Exception:
                        _logger.warning(
                            "Could not notify child-idle sweeper after preference write",
                            exc_info=True,
                        )
        except UsageStorageUnavailableError as exc:
            raise StarletteHTTPException(status_code=503, detail=str(exc)) from exc
        except UserPreferencesUserNotFoundError as exc:
            raise StarletteHTTPException(
                status_code=401,
                detail="Account no longer exists",
            ) from exc
        except TerminalKeyboardConflictError as exc:
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "terminal_keyboard_conflict",
                    "change_index": exc.change_index,
                    "message": str(exc),
                },
            ) from exc
        except UsageBoardBandsConflictError as exc:
            raise HTTPException(
                status_code=409, detail={"code": "usage_board_bands_conflict", "bands": exc.bands}
            ) from exc
        except AttentionDigestNotFoundError as exc:
            raise HTTPException(
                status_code=404,
                detail={"code": "not_found", "path": "id", "message": "Digest not found"},
            ) from exc
        except UserPreferencesValidationError as exc:
            raise StarletteHTTPException(status_code=422, detail=str(exc)) from exc
        return UserPreferencesEnvelope.model_validate(persisted)

    class WorktreeArchiveMigrationRequest(BaseModel):
        model_config = ConfigDict(extra="forbid", strict=True)
        delete_safe: bool

    class KeepWarmConversionRequest(BaseModel):
        model_config = ConfigDict(extra="forbid", strict=True)
        dry_run: bool
        target: Literal["cells", "layers"] = "cells"

    def _keep_warm_conversion_snapshot(
        owner: str,
    ) -> tuple[set[KeepWarmIdentity], set[str], list[tuple[str, str]]]:
        from omnigent.db.utils import builtin_agent_id
        from omnigent.harness_aliases import canonicalize_harness
        from omnigent.harness_plugins import product_agent_harnesses
        from omnigent.server.session_collab import collab_owners_for
        from omnigent.server.session_overrides import AGENT_TEMPLATE_ID_LABEL, harness_for_session

        products = product_agent_harnesses()
        identities = {
            KeepWarmIdentity(builtin_agent_id(name), harness) for name, harness in products.items()
        }
        legacy_native_agents: list[tuple[str, str]] = []
        bundles: dict[str, Any | None] = {}
        for user_agents in (False, True):
            after = None
            while True:
                page = (
                    agent_store.list_user_agents(owner, limit=1000, after=after)
                    if user_agents
                    else agent_store.list(limit=1000, after=after)
                )
                for agent in page.data:
                    harness = (
                        products.get(agent.name)
                        if agent.id == builtin_agent_id(agent.name)
                        else None
                    )
                    if harness is None:
                        loaded = agent_cache.load(
                            agent.id, agent.bundle_location, expand_env=agent.operator_authored
                        )
                        bundles[agent.id] = loaded
                        harness = (
                            loaded.spec.executor.config.get("harness") or loaded.spec.executor.type
                        )
                    harness = (
                        harness
                        if harness.startswith("acp:")
                        else canonicalize_harness(harness) or harness
                    )
                    identities.add(KeepWarmIdentity(agent.id, harness))
                    family = {"claude-native": "claude", "codex-native": "codex"}.get(
                        canonicalize_harness(harness) or harness
                    )
                    if not user_agents and family is not None:
                        legacy_native_agents.append((agent.id, family))
                if not page.has_more or page.last_id is None:
                    break
                after = page.last_id
        if custom_agents_store is not None:
            offset = 0
            while True:
                custom = custom_agents_store.list(owner, limit=1000, offset=offset)
                for agent in custom:
                    harness = agent["harness"]
                    harness = (
                        harness
                        if harness.startswith("acp:")
                        else canonicalize_harness(harness) or harness
                    )
                    identities.add(KeepWarmIdentity(agent["id"], harness))
                if len(custom) < 1000:
                    break
                offset += len(custom)
        after = None
        hosts: set[str] = set()
        harness_cache: dict[str, str | None] = {}
        while True:
            page = conversation_store.list_conversations(
                limit=1000, after=after, kind=None, include_archived=False
            )
            owners = collab_owners_for(page.data, conversation_store, permission_store)
            for conv in page.data:
                if owners.get(conv.id) != owner:
                    continue
                hosts.add(conv.host_id or "")
                if conv.agent_id and not conv.harness_override and conv.agent_id not in bundles:
                    agent = agent_store.get(conv.agent_id)
                    bundles[conv.agent_id] = (
                        agent_cache.load(
                            agent.id, agent.bundle_location, expand_env=agent.operator_authored
                        )
                        if agent is not None
                        else None
                    )
                identities.add(
                    KeepWarmIdentity(
                        conv.agent_id,
                        harness_for_session(conv, harness_cache, bundles=bundles),
                        conv.labels.get(AGENT_TEMPLATE_ID_LABEL),
                    )
                )
            if not page.has_more or page.last_id is None:
                break
            after = page.last_id
        hosts.update(
            host.host_id
            for host in (host_store.list_hosts(owner) if host_store else [])
            if host.sandbox_provider is None
        )
        return identities, hosts, legacy_native_agents

    @app.post(
        "/v1/me/preferences/keep_warm/convert",
        dependencies=[Depends(require_json_content_type)],
        responses=_preferences_error_responses,
    )
    async def convert_keep_warm(request: Request) -> dict[str, Any]:
        store = _preferences_store()
        owner, create_if_missing = _preferences_owner(request)
        _check_preference_write_rate(owner)
        body = await _read_preferences_body(request, KeepWarmConversionRequest)
        assert isinstance(body, KeepWarmConversionRequest)
        settings = await asyncio.to_thread(read_keep_warm_settings, store, owner)
        identities, hosts, legacy_native_agents = (
            await asyncio.to_thread(_keep_warm_conversion_snapshot, owner)
            if settings.cells is None
            else (set(), set(), [])
        )
        try:
            return await asyncio.to_thread(
                store.convert_keep_warm,
                owner,
                identities,
                hosts,
                dry_run=body.dry_run,
                create_if_missing=create_if_missing,
                legacy_native_agents=legacy_native_agents,
                target=body.target,
            )
        except UserPreferencesUserNotFoundError as exc:
            raise StarletteHTTPException(
                status_code=401, detail="Account no longer exists"
            ) from exc
        except UserPreferencesValidationError as exc:
            raise StarletteHTTPException(status_code=422, detail=str(exc)) from exc

    from omnigent.server.routes.keep_warm import create_keep_warm_router

    app.include_router(
        create_keep_warm_router(
            user_preferences_store,
            auth_provider,
            conversion_snapshot=_keep_warm_conversion_snapshot,
        ),
        prefix="/v1",
        tags=["keep_warm"],
    )

    from omnigent.server.routes.parent_approval_preference import (
        create_parent_approval_preference_router,
    )

    app.include_router(
        create_parent_approval_preference_router(
            user_preferences_store, auth_provider, conversation_store=conversation_store
        ),
        prefix="/v1",
        include_in_schema=False,
    )

    @app.post(
        "/v1/me/preferences/worktree_archive/migrate",
        dependencies=[Depends(require_json_content_type)],
        responses=_preferences_error_responses,
    )
    async def migrate_worktree_archive(request: Request) -> dict[str, Any]:
        store = _preferences_store()
        owner, create_if_missing = _preferences_owner(request)
        _check_preference_write_rate(owner)
        body = await _read_preferences_body(request, WorktreeArchiveMigrationRequest)
        assert isinstance(body, WorktreeArchiveMigrationRequest)
        try:
            return await asyncio.to_thread(
                store.migrate_worktree_archive,
                owner,
                body.delete_safe,
                create_if_missing=create_if_missing,
            )
        except UserPreferencesUserNotFoundError as exc:
            raise StarletteHTTPException(
                status_code=401, detail="Account no longer exists"
            ) from exc
        except UserPreferencesValidationError as exc:
            raise StarletteHTTPException(status_code=422, detail=str(exc)) from exc

    app.include_router(
        create_sessions_router(
            conversation_store,
            agent_store,
            admin_list=admin_list,
            read_only_code_hosts=read_only_hosts,
            file_store=file_store,
            artifact_store=artifact_store,
            runner_router=runner_router,
            auth_provider=auth_provider,
            permission_store=permission_store,
            agent_cache=agent_cache,
            mcp_pool=_mcp_pool,
            # Lets WS /v1/sessions/updates fold runner + host liveness into
            # its pushes so the web app can drop its GET /health poll.
            liveness_lookup=_bulk_session_liveness,
            # Lets GET /sessions and WS /sessions/updates carry the
            # per-session comments fingerprint so the web app refreshes
            # its comment list on external mutations.
            comment_store=comment_store,
            # Same allow-list the tunnel router gets: authorizes runner
            # writes to the policy-owned cost_control.* session labels.
            runner_tunnel_tokens=runner_tunnel_tokens,
            # Lets the session snapshot surface a crashed runner's cause
            # (host.runner_exited) as last_task_error so a reload still
            # renders the error banner after the live push is gone.
            runner_exit_reports=runner_exit_reports,
            # Lets the filesystem endpoints fall back to reading the
            # workspace over the host tunnel when the runner is offline
            # (the file panel stays live without waking the agent).
            host_registry=host_registry,
            # Validates target-project ownership when PATCH /v1/sessions/{id}
            # files a session into a project (owner-private membership).
            project_store=project_store,
            background_title_coordinator=background_title_coordinator,
            feature_flags=resolved_feature_flags,
            peer_message_store=peer_message_store,
            app_state=app.state,
            # Lets the native hook routes read the session owner's
            # approval-timeout setting; absent → defaults.
            user_preferences_store=user_preferences_store,
            register_startup_dispatch=_register_startup_dispatch,
            pull_request_refresher=pull_request_refresher,
            register_initial_file_upload=lambda handler: setattr(
                app.state, "initial_file_upload", handler
            ),
            register_runner_ingest=lambda handler: setattr(
                app.state, "runner_event_ingest", handler
            ),
            register_session_create=lambda handler: setattr(app.state, "session_create", handler),
        ),
        prefix="/v1",
        tags=["sessions"],
    )
    from omnigent.server.routes._sessions.orchestration import (
        configure_relay_auto_rotation,
    )

    app.state.succession_carry_question_cards = succession_carry_question_cards(
        resolved_server_config
    )
    configure_relay_auto_rotation(conversation_store, app.state)
    from omnigent.server.mcp_policy_adapter import McpPolicyAdapter
    from omnigent.server.routes.mcp_gateway import create_mcp_gateway_router

    app.include_router(
        create_mcp_gateway_router(
            McpPolicyAdapter(
                conversation_store, agent_store, auth_provider, permission_store, runner_router
            )
        ),
        prefix="/v1",
        tags=["mcp_gateway"],
    )
    app.include_router(
        create_imports_router(
            conversation_store,
            agent_store,
            auth_provider=auth_provider,
            permission_store=permission_store,
            project_store=project_store,
            host_registry=host_registry,
            host_store=host_store,
        ),
        prefix="/v1",
        tags=["imports"],
    )
    # Per-user LLM cost report (omni usage). User-scoped, not session-scoped,
    # so it gets its own router rather than living under /sessions.
    app.include_router(
        create_usage_router(
            conversation_store,
            auth_provider=auth_provider,
            feature_flags=resolved_feature_flags,
            host_registry=host_registry,
        ),
        prefix="/v1",
        tags=["usage"],
    )
    # The private library never inserts tenant bundles into trusted templates.
    from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore

    if custom_agents_store is None and isinstance(agent_store, SqlAlchemyAgentStore):
        custom_agents_store = CustomAgentsStore(agent_store.storage_location)
    if custom_agents_store is not None:
        # The session create path reads a multipart create's template id from
        # this store to resolve the template members' hosts.
        app.state.custom_agents_store = custom_agents_store
        app.include_router(
            create_custom_agents_router(
                custom_agents_store,
                artifact_store,
                agent_store,
                conversation_store,
                auth_provider=auth_provider,
                permission_store=permission_store,
                host_store=host_store,
            ),
            prefix="/v1",
            tags=["custom-agents"],
        )
    # Server agent discovery for the new-session picker
    # (designs/BUILTIN_AGENTS.md), plus user agents (``omnigent agent add``).
    app.include_router(
        create_builtin_agents_router(
            agent_store,
            agent_cache,
            artifact_store=artifact_store,
            conversation_store=conversation_store,
            auth_provider=auth_provider,
            user_preferences_store=user_preferences_store,
        ),
        prefix="/v1",
        tags=["agents"],
    )
    app.include_router(
        create_harnesses_router(auth_provider=auth_provider),
        prefix="/v1",
        tags=["harnesses"],
    )
    app.include_router(
        create_agent_controls_router(user_preferences_store, auth_provider=auth_provider),
        prefix="/v1",
        tags=["agent_controls"],
    )
    app.include_router(
        create_extensions_router(
            resolved_extension_state,
            bundles=extension_bundles,
            asset_errors=extension_asset_errors,
            auth_provider=auth_provider,
            permission_store=permission_store,
        ),
        prefix="/v1",
        tags=["extensions"],
    )
    app.include_router(
        create_extension_assets_router(
            extension_bundles,
            auth_provider=auth_provider,
        ),
        prefix="/v1",
        tags=["extensions"],
    )
    from omnigent.server.routes.sandbox_inference import create_sandbox_inference_router
    from omnigent.server.routes.sandbox_profiles import create_sandbox_profiles_router

    app.include_router(
        create_sandbox_profiles_router(auth_provider=auth_provider),
        prefix="/v1",
        tags=["sandbox profiles"],
    )

    app.include_router(
        create_sandbox_inference_router(
            agent_store=agent_store,
            agent_cache=agent_cache,
            conversation_store=conversation_store,
            permission_store=permission_store,
            auth_provider=auth_provider,
        ),
        prefix="/v1",
        tags=["sandbox inference"],
    )

    # Server-side speech-to-text behind the composer mic button
    # (designs/server-dictation.md). Availability is probed lazily, so
    # registering unconditionally is free for servers without the extra.
    def load_voice_settings(owner):
        from omnigent.server.voice_input import VoiceInputSettings

        envelope = user_preferences_store.get(owner) if user_preferences_store else None
        return VoiceInputSettings.model_validate(
            (envelope or {}).get("settings", {}).get("voice_input", {})
        )

    app.include_router(
        create_dictation_router(auth_provider=auth_provider, settings_loader=load_voice_settings),
        prefix="/v1",
        tags=["dictation"],
    )
    app.include_router(
        create_terminal_attach_router(
            auth_provider=auth_provider,
            permission_store=permission_store,
            conversation_store=conversation_store,
        ),
        prefix="/v1",
        tags=["terminals"],
    )
    app.include_router(
        create_session_mcp_servers_router(
            conversation_store,
            agent_store,
            artifact_store,
            agent_cache,
            runner_router=runner_router,
            auth_provider=auth_provider,
            permission_store=permission_store,
        ),
        prefix="/v1",
        tags=["session_mcp_servers"],
    )
    app.include_router(
        session_journal.create_session_journal_router(
            conversation_store,
            auth_provider=auth_provider,
            permission_store=permission_store,
            peer_message_store=peer_message_store,
            scheduled_task_store=scheduled_task_store,
        ),
        prefix="/v1",
        tags=["session_journal"],
    )
    app.include_router(
        workflows.create_workflows_router(
            conversation_store,
            auth_provider=auth_provider,
            permission_store=permission_store,
            scheduled_task_store=scheduled_task_store,
        ),
        prefix="/v1",
        tags=["workflows"],
    )
    if inbox_item_store is not None:
        app.include_router(
            create_inbox_items_router(
                inbox_item_store,
                enabled=inbox_items_enabled_for,
                conversation_store=conversation_store,
                agent_store=agent_store,
                agent_cache=agent_cache,
                permission_store=permission_store,
                auth_provider=auth_provider,
            ),
            prefix="/v1",
            tags=["inbox_items"],
        )
        if proactive_agent_settings_store is not None:
            app.include_router(
                create_proactive_agent_settings_router(
                    proactive_agent_settings_store,
                    offered=proactive_agent_available,
                    auth_provider=auth_provider,
                    permission_store=permission_store,
                ),
                prefix="/v1",
                tags=["proactive_agent"],
            )
            app.include_router(
                create_proactive_agent_admin_router(
                    proactive_agent_settings_store,
                    offered=proactive_agent_available,
                    default_prompt=proactive_agent_default_prompt,
                    auth_provider=auth_provider,
                    permission_store=permission_store,
                ),
                prefix="/v1",
                tags=["proactive_agent"],
            )
    if comment_store is not None:
        app.include_router(
            create_comments_router(
                comment_store,
                auth_provider=auth_provider,
                permission_store=permission_store,
                conversation_store=conversation_store,
                file_store=file_store,
                artifact_store=artifact_store,
            ),
            prefix="/v1",
            tags=["comments"],
        )
    if policy_store is not None:
        app.include_router(
            create_session_policies_router(
                policy_store,
                conversation_store,
                auth_provider=auth_provider,
                permission_store=permission_store,
            ),
            prefix="/v1",
            tags=["session_policies"],
        )
        app.include_router(
            create_default_policies_router(
                policy_store,
                auth_provider=auth_provider,
                permission_store=permission_store,
            ),
            prefix="/v1",
            tags=["default_policies"],
        )
    if global_instructions_store is not None:
        app.include_router(
            create_global_instructions_router(
                global_instructions_store,
                auth_provider=auth_provider,
                permission_store=permission_store,
                host_store=host_store,
                agent_store=agent_store,
                conversation_store=conversation_store,
                agent_cache=agent_cache,
            ),
            prefix="/v1",
            tags=["global_instructions"],
        )
    app.include_router(
        create_policy_registry_router(auth_provider=auth_provider),
        prefix="/v1",
        tags=["policy_registry"],
    )
    if scheduled_task_store is not None:
        app.include_router(
            create_scheduled_tasks_router(
                scheduled_task_store,
                agent_store=agent_store,
                conversation_store=conversation_store,
                permission_store=permission_store,
                agent_cache=agent_cache,
                auth_provider=auth_provider,
                custom_agents_store=custom_agents_store,
                artifact_store=artifact_store,
                file_store=file_store,
                project_store=project_store,
                automations=app.state.automations_available,
                liveness_lookup=_bulk_session_liveness,
            ),
            prefix="/v1",
            tags=["scheduled_tasks"],
        )
    if space_store is not None:
        resolved_space_access = space_access or PermissionStoreSpaceAccess(
            space_store, permission_store
        )
        app.state.space_access = resolved_space_access
        # Deleting an account deletes its spaces, which live outside the database.
        if account_store is not None and hasattr(account_store, "attach_spaces"):
            app.state.deleted_account_spaces = DeletedAccountSpaces(
                space_store, resolved_space_access, enabled=app.state.spaces_available
            )
            account_store.attach_spaces(app.state.deleted_account_spaces)
        app.include_router(
            spaces.create_spaces_router(
                space_store,
                resolved_space_access,
                conversation_store=conversation_store,
                auth_provider=auth_provider,
                permission_store=permission_store,
            ),
            prefix="/v1",
            tags=["spaces"],
        )
    if memory_store is not None:
        app.include_router(
            create_memory_router(
                memory_store,
                auth_provider=auth_provider,
                conversation_store=conversation_store,
                permission_store=permission_store,
            ),
            prefix="/v1",
            tags=["memory"],
        )
    # Admin control for the server-wide sharing settings. Always mounted (the
    # handlers self-gate on admin); PUT is a no-op-reject unless this server
    # resolves the setting from the editable file-backed default.
    app.include_router(
        create_sharing_router(
            auth_provider=auth_provider,
            permission_store=permission_store,
        ),
        prefix="/v1",
        tags=["sharing"],
    )
    if isinstance(conversation_store, SqlAlchemyConversationStore):
        from omnigent.server.admin_list import resolve_data_dir

        session_retention = SessionRetention(
            conversation_store,
            app.state.delete_session_authorized,
            session_tree_idle=app.state.session_tree_idle,
            data_dir=resolve_data_dir,
            artifact_store=artifact_store,
        )
        app.state.session_retention = session_retention
        app.state.session_search_refresher = SessionSearchRefresher(conversation_store)
        # Idle auto-archive shares the cold-archive admin surface: it is the
        # backstop that moves sessions nobody archived into the archivable set.
        session_auto_archive = SessionAutoArchive(conversation_store, data_dir=resolve_data_dir)
        app.state.session_auto_archive = session_auto_archive
        app.include_router(
            create_session_archive_router(
                session_retention,
                auto_archive=session_auto_archive,
                auth_provider=auth_provider,
                permission_store=permission_store,
            ),
            prefix="/v1",
            tags=["session_archive"],
        )
        from omnigent.server.discussions.coordinator import DiscussionCoordinator as _DiscCoord
        from omnigent.server.discussions.focus import DiscussionFocusManager as _DiscFocus
        from omnigent.server.discussions.routes import create_discussions_router as _disc_router
        from omnigent.server.discussions.store import SqlAlchemyDiscussionStore as _DiscStore
        from omnigent.server.discussions.wakes import DiscussionWakeDispatcher as _DiscDispatcher

        _disc_store = _DiscStore(
            conversation_store.storage_location, artifact_store=artifact_store
        )
        _disc_dispatcher = _DiscDispatcher(
            discussion_store=_disc_store,
            conversation_store=conversation_store,
            permission_store=permission_store,
            app=app,
        )
        _disc_coordinator = _DiscCoord(
            store=_disc_store,
            conversation_store=conversation_store,
            dispatcher=_disc_dispatcher,
            permission_store=permission_store,
            runner_router=runner_router,
            app_state=app.state,
        )
        _disc_focus = _DiscFocus(
            discussion_store=_disc_store,
            conversation_store=conversation_store,
            app=app,
        )
        app.state.discussion_store = _disc_store
        app.state.discussion_coordinator = _disc_coordinator
        app.state.discussion_focus_manager = _disc_focus
        app.include_router(
            _disc_router(
                store=_disc_store,
                coordinator=_disc_coordinator,
                conversation_store=conversation_store,
                permission_store=permission_store,
                auth_provider=auth_provider,
            ),
            prefix="/v1",
            tags=["discussions"],
        )
    if shared_folders_service.is_configured:
        from omnigent.server.routes.server_folders import create_server_folders_router

        app.include_router(
            create_server_folders_router(
                shared_folders_service,
                auth_provider=auth_provider,
                permission_store=permission_store,
                admin_list=admin_list,
                conversation_store=conversation_store,
                file_store=file_store,
                artifact_store=artifact_store,
            ),
            prefix="/v1",
            tags=["server_folders"],
        )
    # First-class projects (owner-private session containers). Mounted only
    # when a project store is wired; the endpoints self-scope to the caller.
    if project_store is not None:
        app.include_router(
            create_projects_router(
                project_store=project_store,
                auth_provider=auth_provider,
                conversation_store=conversation_store,
                permission_store=permission_store,
                scheduled_task_store=scheduled_task_store,
                runner_router=runner_router,
            ),
            prefix="/v1",
            tags=["projects"],
        )
        from omnigent.server.check_handback import CheckHandbackService
        from omnigent.server.routes.project_checks import create_project_checks_router

        app.state.check_handbacks = CheckHandbackService(app, project_store.storage_location)
        app.include_router(
            create_project_checks_router(app.state.check_handbacks, auth_provider),
            prefix="/v1",
            tags=["projects"],
        )
        app.include_router(
            create_project_host_roots_router(project_store, auth_provider),
            prefix="/v1",
            tags=["projects"],
        )
    # Host model-catalog cache + the calling-defaults resolver every create
    # path shares. Mounted with hosts; the project / preference layers
    # degrade to "none" when their stores are not wired.
    if host_store is not None and host_model_catalog_cache_store is not None:
        app.include_router(
            create_calling_defaults_router(
                host_store=host_store,
                host_registry=host_registry,
                catalog_store=host_model_catalog_cache_store,
                project_store=project_store,
                agent_store=agent_store,
                agent_cache=agent_cache,
                user_preferences_store=user_preferences_store,
                auth_provider=auth_provider,
            ),
            prefix="/v1",
            tags=["calling_defaults"],
        )
    # Project code locations (registered repositories, per-host bindings).
    # Mounted whenever the project store and both config stores are wired.
    if (
        project_store is not None
        and project_repository_store is not None
        and project_host_binding_store is not None
    ):
        app.include_router(
            create_project_collaboration_router(
                project_store,
                project_repository_store,
                project_host_binding_store,
                auth_provider=auth_provider,
                host_store=host_store,
                host_registry=host_registry,
            ),
            prefix="/v1",
            tags=["projects"],
        )
    # Per-host project entry directories — where a project's sessions open.
    # Not feature-flag gated; mounted whenever the project and binding stores
    # (entries share the binding store) are wired.
    if project_store is not None and project_host_binding_store is not None:
        app.include_router(
            create_project_entries_router(
                project_store,
                project_host_binding_store,
                auth_provider=auth_provider,
                host_store=host_store,
                host_registry=host_registry,
            ),
            prefix="/v1",
            tags=["projects"],
        )
        if host_store is not None and host_model_catalog_cache_store is not None:
            app.include_router(
                create_project_settings_router(
                    binding_store=project_host_binding_store,
                    auth_provider=auth_provider,
                    permission_store=permission_store,
                    host_store=host_store,
                    host_registry=host_registry,
                    catalog_store=host_model_catalog_cache_store,
                    agent_store=agent_store,
                    agent_cache=agent_cache,
                    user_preferences_store=user_preferences_store,
                ),
                prefix="/v1",
                tags=["projects"],
            )

    # Mounted on every server; each Factory route answers 404 while Factory is gated off.
    factory_module.register(
        app,
        FactoryAccess(
            auth_provider=auth_provider,
            conversation_store=conversation_store,
            permission_store=permission_store,
        ),
    )
    # Each beta route answers 404 while Factory is off for the caller or the project.
    if app.state.factory is not None:
        app.state.factory.mount_beta(app, auth_provider=auth_provider)
    # Beta retention (the purge and the deleted-project sweep) has no caller to scope a
    # flag read to, so it asks this zero-argument gate instead. It defaults to the
    # deployment-wide factory setting; deployments can replace it.
    app.state.factory_background_gate = lambda: factory_enabled(app.state.feature_flags)
    # Whether beta storage is ready, asked by every beta path on top of the caller's flag
    # and the project's opt-in. Always, by default; deployments can replace it, for
    # example while their beta tables roll out.
    app.state.factory_beta_ready = lambda: True

    app.include_router(
        create_model_connections_router(auth_provider, permission_store, user_preferences_store),
        prefix="/v1",
        tags=["model connections"],
    )
    app.include_router(
        create_voice_input_router(user_preferences_store, auth_provider),
        prefix="/v1",
        tags=["dictation"],
    )
    app.include_router(
        create_permission_reviewer_router(user_preferences_store, auth_provider),
        prefix="/v1",
        tags=["permission reviewer"],
    )
    if user_settings_store is not None:
        app.include_router(
            create_user_settings_router(user_settings_store, auth_provider),
            prefix="/v1",
            tags=["settings"],
        )

    if preference_store is not None:
        app.include_router(
            create_preferences_router(preference_store, auth_provider, policy=preference_policy),
            prefix="/v1",
            tags=["preferences"],
        )

    # ── Tunnel lifecycle callbacks (Step 8.5 crash recovery) ───

    # Pending per-runner grace timers: a disconnect schedules the
    # failed-marking after RUNNER_DISCONNECT_GRACE_S instead of doing it
    # immediately, so transient tunnel drops (ingress recycles,
    # sleep-wake reconnects) that re-register within the grace never
    # flap their sessions to failed.
    _disconnect_grace_tasks: dict[str, asyncio.Task[None]] = {}
    # Detached succession resumes started by a runner (re)connect.
    _succession_resume_tasks: set[asyncio.Task[None]] = set()

    def _cancel_disconnect_grace(runner_id: str) -> None:
        """Cancel and forget the pending disconnect-grace timer, if any."""
        pending = _disconnect_grace_tasks.pop(runner_id, None)
        if pending is not None and not pending.done():
            pending.cancel()

    def _held_session_owner(session_id: str) -> tuple[object, int, str | None, str | None]:
        """Identify the local turn and relay observed when its host went offline."""
        from omnigent.server.routes._sessions.common import (
            _runner_relay_tasks,
            _session_active_response_cache,
            _session_status_cache,
        )

        relay = _runner_relay_tasks.get(session_id)
        return (
            relay,
            relay.running_event_count if relay is not None else 0,
            _session_status_cache.get(session_id),
            _session_active_response_cache.get(session_id),
        )

    def _held_session_owner_changed(
        session_id: str, owner: tuple[object, int, str | None, str | None]
    ) -> bool:
        """Preserve newer local work; ordinary relay teardown does not establish it."""
        old_relay, old_count, old_status, old_response = owner
        relay, count, status, response = _held_session_owner(session_id)
        return (status, response) != (old_status, old_response) or (
            relay is not None and (relay is not old_relay or count != old_count)
        )

    async def _mark_disconnected_runner_failed(
        runner_id: str,
        reference_stamp: int | None,
        *,
        idle_shutdown: bool = False,
        evidence: DisconnectEvidence | None = None,
    ) -> None:
        """Reconcile a dropped runner's sessions once the liveness lease expires.

        Waits for the runner to re-register on this replica, event-driven,
        for the whole liveness lease (:data:`RUNNER_DISCONNECT_GRACE_S`,
        sized to :data:`RUNNER_LIVENESS_TTL_S`). A reconnect resolves the
        wait at once and makes this a no-op, so a Wi-Fi roam, VPN stall,
        ingress recycle, or sleep/resume that comes back within the lease
        never flaps its sessions to failed. A runner still absent when the
        lease expires hands its bound sessions to
        :func:`_mark_runner_sessions_offline`, which fails only the
        interrupted turns and stamps the disconnect cause.

        This is the transport-drop path only. A runner that actually
        crashed is reported by its daemon on the host tunnel and handled by
        :func:`_on_runner_exited`, which fails fast and cancels this timer,
        so waiting out the lease here costs nothing on real death.

        A server that is itself shutting down skips the marking too: it
        closed the tunnel, and the runner cannot re-register with a
        process that stopped listening — the replacement server re-adopts
        it on reconnect (:mod:`omnigent.server.shutdown_state`).

        A runner confirmed live on another replica (via
        :func:`_runner_live_on_another_replica_from_conversations`) skips it too: that
        replica's tunnel is authoritative now, and this one's registry
        only ever knew about its own connections.

        :param runner_id: The disconnected runner's id.
        :param reference_stamp: This replica's own last liveness stamp for
            *runner_id*, captured in :func:`_on_runner_disconnect` before
            the clear — the reference the cross-replica check compares
            against.
        :param idle_shutdown: Whether the runner closed with
            ``RUNNER_IDLE_SHUTDOWN_CLOSE_REASON``. Its idle watchdog found no
            active work, so a stale mid-turn status is settled like a Stop.
        """
        from omnigent.server.routes.sessions import (
            HOST_OFFLINE_HOLD_S,
            RUNNER_DISCONNECT_GRACE_S,
            _mark_runner_sessions_offline,
            _note_runner_idle_shutdown,
            _relinquish_session_live_state,
            _runner_live_on_another_replica_from_conversations,
        )
        from omnigent.server.schemas import ErrorDetail

        # Event-driven: `register` resolves the wait the instant the runner
        # reconnects here. A non-positive grace collapses to an immediate
        # registry check, matching the sleep(0) behavior tests pin.
        interrupted_at = reference_stamp if reference_stamp is not None else int(time.time())
        reconnected = await tunnel_registry.wait_for_runner(
            runner_id, timeout_s=RUNNER_DISCONNECT_GRACE_S
        )
        if shutdown_state.server_shutting_down():
            _logger.info(
                "Runner %s dropped because this server is shutting down; skipping offline-marking",
                runner_id,
            )
            return
        # The same holds for one runner this replica handed to another replica.
        handoff_reason = shutdown_state.runner_handoff_reason(runner_id)
        if handoff_reason is not None:
            _logger.info(
                "Runner %s dropped because this server handed it off (%s); "
                "skipping offline-marking",
                runner_id,
                handoff_reason,
            )
            return
        if reconnected is not None:
            _logger.info(
                "Runner %s reconnected within the liveness lease; skipping offline-marking",
                runner_id,
            )
            return
        # Direct by-runner lookup: read-after-write consistent (the
        # listing path may be served from an eventually-consistent
        # search index in alternate store backends) and
        # O(sessions-on-this-runner) instead of a 500-row scan.
        # Archived sessions are included by construction — an archived
        # session can still be runner-bound, and skipping it here would
        # leave it stuck "running" forever.
        affected = await asyncio.to_thread(
            conversation_store.list_conversations_by_runner_id, runner_id
        )
        # The runner may reconnect while the store returns an older snapshot.
        if tunnel_registry.get(runner_id) is not None:
            _logger.info(
                "Runner %s reconnected during offline lookup; skipping offline-marking",
                runner_id,
            )
            return
        if _runner_live_on_another_replica_from_conversations(
            affected, runner_id, reference_stamp
        ):
            for conv in affected:
                _relinquish_session_live_state(conv.id)
            _logger.info(
                "Runner %s is live on another replica; skipping offline-marking",
                runner_id,
            )
            return
        error = ErrorDetail(
            code="runner_disconnected",
            message="Runner disconnected unexpectedly.",
        )
        hold_started = time.monotonic()
        held = None if idle_shutdown else await _hold_for_offline_host(runner_id, affected)
        hold = held.outcome if held is not None else None
        hold_s = None if hold is None else time.monotonic() - hold_started
        relaunch_host_id: str | None = None
        if hold in ("runner_reconnected", "server_shutdown"):
            return
        if held is not None:
            # Sessions may have moved, stopped, or gone live elsewhere meanwhile.
            affected = await asyncio.to_thread(
                conversation_store.list_conversations_by_runner_id, runner_id
            )
            if tunnel_registry.get(runner_id) is not None:
                return
            if _runner_live_on_another_replica_from_conversations(
                affected, runner_id, reference_stamp
            ):
                for conv in affected:
                    _relinquish_session_live_state(conv.id)
                return
            from omnigent.server.routes._sessions.orchestration import (
                _clear_departed_runner_background_work,
            )

            unsettled = []
            for conv in affected:
                owner = held.session_owners.get(conv.id)
                if owner is not None and _held_session_owner_changed(conv.id, owner):
                    continue
                if (
                    conv.id in held.mid_turn_sessions
                    and conv.runner_id == runner_id
                    and conv.live_status in ("idle", "failed")
                ):
                    # Another replica settled this turn while this replica kept its old cache.
                    _relinquish_session_live_state(conv.id)
                    _clear_departed_runner_background_work(conv, int(time.time()))
                    continue
                unsettled.append(conv)
            affected = unsettled
            if hold == "expired":
                error = ErrorDetail(
                    code="runner_disconnected",
                    message=(
                        "The host for this session went offline and did not come back "
                        f"within {HOST_OFFLINE_HOLD_S / 3600:g} hours."
                    ),
                )
            elif hold == "host_back_without_runner":
                host_id = await _routing_host_id(affected)
                if host_id is not None and host_registry.get(host_id) is not None:
                    relaunch_host_id = host_id
                    # Keep interruption evidence across the replacement's passive reconnect.
                    error = ErrorDetail(
                        code="runner_interrupted",
                        message=(
                            "The host restarted during this turn, so the turn was interrupted. "
                            "Send a new message to continue."
                        ),
                    )
                else:
                    error = ErrorDetail(
                        code="runner_disconnected",
                        message=(
                            "The host for this session came back without the runner that was "
                            "running this turn, so the turn was lost. "
                            "Send the message again to retry."
                        ),
                    )
        if idle_shutdown:
            # The sweep's stop path settles these to idle instead of failing them.
            _note_runner_idle_shutdown(runner_id, affected)
            _logger.info(
                "Runner %s shut down with no active work; settling %d bound session(s)",
                runner_id,
                len(affected),
                extra=debug_event(
                    "runner_idle_shutdown",
                    runner_id=runner_id,
                    session_count=len(affected),
                ),
            )
        else:
            _logger.warning(
                "Runner %s disconnected; reconciling %d bound session(s)",
                runner_id,
                len(affected),
            )
        await _mark_runner_sessions_offline(
            affected,
            error,
            conversation_store,
            disconnect_evidence=drop_attributes(evidence, hold_s=hold_s, hold_outcome=hold),
            host_session_recoverer=host_session_recoverer,
            interrupted_at=interrupted_at,
        )
        if relaunch_host_id is not None:
            # Settlement must still own the old binding before a launch rotates it.
            await _relaunch_held_sessions(affected, relaunch_host_id)

    async def _routing_host_id(convs: "list[Conversation]") -> str | None:
        """Return the host *convs*' shared runner runs on, or ``None`` when unknown."""
        from omnigent.runner.routing import routing_host_id

        own = next((conv.host_id for conv in convs if conv.host_id is not None), None)
        if own is not None or not convs:
            return own
        try:
            return await asyncio.to_thread(routing_host_id, convs[0], conversation_store)
        except Exception:
            _logger.warning("Host lookup failed for session=%s", convs[0].id, exc_info=True)
            return None

    async def _host_offline(host_id: str | None) -> bool | None:
        """Whether a user-run host is gone from every replica; ``None`` when unreadable."""
        from omnigent.server.routes.sessions import _host_row_offline

        if host_id is None or host_registry.get(host_id) is not None:
            return False
        return await _host_row_offline(host_store, host_id)

    async def _relaunch_held_sessions(held: "list[Conversation]", host_id: str) -> None:
        """Restore settled root sessions on a host that returned without its runner.

        The interrupted input may already have executed, so only the user's next
        message starts new work. Stop and newer bindings retain ownership.
        """
        from omnigent.server.routes.sessions import (
            _intentional_stop_sessions,
            _last_task_error_from_labels,
            _launch_runner_on_host,
            _session_status_cache,
        )

        host_conn = host_registry.get(host_id)
        roots = [conv for conv in held if conv.kind != "sub_agent"]
        if host_conn is None or not roots:
            return
        for conv in roots:
            try:
                if (
                    host_session_recoverer is not None
                    and await asyncio.to_thread(host_session_recoverer.enabled, host_id)
                    and host_conn.hello.recover_interrupted_sessions
                ):
                    continue
                fresh = await asyncio.to_thread(conversation_store.get_conversation, conv.id)
                last_error = _last_task_error_from_labels(fresh.labels) if fresh else None
                if (
                    fresh is None
                    or fresh.runner_id is None
                    or fresh.runner_id != conv.runner_id
                    or fresh.host_id != host_id
                    or conv.id in _intentional_stop_sessions
                    or _session_status_cache.get(conv.id, fresh.live_status) != "failed"
                    or last_error is None
                    or last_error["code"] != "runner_interrupted"
                    or tunnel_registry.get(fresh.runner_id) is not None
                ):
                    continue
                await _launch_runner_on_host(conv, conversation_store, host_registry, host_conn)
            except Exception:  # a failed relaunch keeps the interruption visible
                _logger.warning(
                    "Relaunch after host return failed for session=%s", conv.id, exc_info=True
                )

    async def _hold_for_offline_host(
        runner_id: str, affected: "list[Conversation]"
    ) -> _HostOfflineHold | None:
        """Wait for a runner whose user-run host dropped with it mid-turn.

        A laptop that sleeps or loses Wi-Fi takes its runner along and usually
        resumes the turn when it wakes, so the turn waits for it instead of
        failing. A host that comes back without its runner gets one more grace,
        then the caller settles the turn before relaunching its runner.
        A crash report cancels this task and fails the turn as before.

        :returns: ``None`` when nothing was held, else its status snapshots and outcome:
            ``"runner_reconnected"``, ``"server_shutdown"``, ``"expired"``,
            or ``"host_back_without_runner"`` (the host returned without its runner).
        """
        from omnigent.server.routes.sessions import (
            _MID_TURN_STATUSES,
            HOST_OFFLINE_HOLD_S,
            HOST_OFFLINE_RECHECK_S,
            RUNNER_DISCONNECT_GRACE_S,
            _intentional_stop_sessions,
            _session_status_cache,
        )

        held = [
            conv
            for conv in affected
            if conv.id not in _intentional_stop_sessions
            and _session_status_cache.get(conv.id, conv.live_status) in _MID_TURN_STATUSES
        ]
        host_id = await _routing_host_id(held)
        if not held or await _host_offline(host_id) is not True:
            return None
        loop = asyncio.get_running_loop()
        started = loop.time()
        deadline = started + HOST_OFFLINE_HOLD_S
        owners = {conv.id: _held_session_owner(conv.id) for conv in held}
        # Order the snapshot after local status writes so a later terminal row
        # cannot merely be persistence lag behind this replica's running edge.
        saved: dict[str, SessionActivity] = {}
        for batch in batched(owners, _HOST_HOLD_SNAPSHOT_BATCH_SIZE):
            snapshot = await asyncio.wrap_future(
                session_live_state.submit(
                    "runner_host_hold_snapshot",
                    conversation_store.get_session_activity,
                    list(batch),
                )
            )
            saved.update(snapshot or {})
        mid_turn_sessions = frozenset(
            session_id
            for session_id, activity in saved.items()
            if activity.runner_id == runner_id
            and activity.live_status in _MID_TURN_STATUSES
            and session_id in owners
            and not _held_session_owner_changed(session_id, owners[session_id])
        )
        host_back_deadline: float | None = None
        outcome = "cancelled"
        for conv in held:
            _logger.info(
                "Runner %s: host offline, holding session=%s",
                runner_id,
                conv.id,
                extra=debug_event(
                    "runner_disconnect_held_host_offline",
                    session_id=conv.id,
                    runner_id=runner_id,
                    host_id=host_id,
                    hold_s=HOST_OFFLINE_HOLD_S,
                ),
            )
        try:
            while True:
                now = loop.time()
                remaining = deadline - now
                if remaining <= 0:
                    outcome = "expired"
                    break
                if host_back_deadline is not None:
                    remaining = min(remaining, max(0.0, host_back_deadline - now))
                if (
                    await tunnel_registry.wait_for_runner(
                        runner_id, timeout_s=min(HOST_OFFLINE_RECHECK_S, remaining)
                    )
                    is not None
                ):
                    outcome = "runner_reconnected"
                    break
                if shutdown_state.server_shutting_down():
                    outcome = "server_shutdown"
                    break
                # An unreadable host row keeps holding; only a live one ends it early.
                if await _host_offline(host_id) is False:
                    now = loop.time()
                    if host_back_deadline is None:
                        host_back_deadline = min(deadline, now + RUNNER_DISCONNECT_GRACE_S)
                    if now >= host_back_deadline:
                        outcome = "host_back_without_runner"
                        break
                else:
                    # A brief host return cannot end a sleeping host's absolute hold.
                    host_back_deadline = None
        finally:
            for conv in held:
                _logger.info(
                    "Runner %s: host-offline hold ended (%s) for session=%s",
                    runner_id,
                    outcome,
                    conv.id,
                    extra=debug_event(
                        "runner_disconnect_hold_ended",
                        session_id=conv.id,
                        runner_id=runner_id,
                        outcome=outcome,
                        held_s=round(loop.time() - started, 3),
                    ),
                )
        return _HostOfflineHold(outcome, mid_turn_sessions, owners)

    async def _relay_turn_held_for_host(runner_id: str, session_id: str) -> bool:
        """Whether host recovery owns the lost relay's outcome."""
        task = _disconnect_grace_tasks.get(runner_id)
        if (task is None or task.done()) and host_session_recoverer is None:
            return False
        try:
            conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
            if (
                conv is not None
                and host_session_recoverer is not None
                and await asyncio.to_thread(host_session_recoverer.enabled, conv.host_id)
            ):
                recovery = await asyncio.to_thread(
                    conversation_store.get_session_recovery, session_id
                )
                if (
                    recovery is not None
                    and recovery.host_id == conv.host_id
                    and recovery.runner_id == conv.runner_id
                    and recovery.phase in {"pending", "launching", "dispatching", "submitted"}
                ):
                    return True
        except Exception:  # noqa: BLE001 — unreadable: the relay fails the turn as before
            return False
        if task is None or task.done():
            return False
        return conv is not None and await _host_offline(await _routing_host_id([conv])) is True

    set_relay_host_offline_probe(_relay_turn_held_for_host)

    async def _on_runner_disconnect(runner_id: str, connection: RunnerSession) -> None:
        """Schedule offline-marking for the turns *this* runner interrupted.

        Filters by ``runner_id`` against ``conversation_store`` so a
        disconnect on one runner does not flip every cached session
        (e.g. sessions owned by other runners on the same server, or
        sessions left in the module-level cache by earlier tests on
        the same xdist worker) to ``"failed"``.
        :func:`_mark_runner_sessions_offline` then narrows that set to
        the sessions actually mid-turn and stamps the disconnect cause
        on them, so idle sub-agents keep their finished state and the
        interrupted ones read as a recoverable disconnect.

        The user-visible failed flip waits out a reconnect grace
        (``RUNNER_DISCONNECT_GRACE_S``): transient drops re-register
        well inside it and the timer's live-tunnel re-check turns them
        into no-ops, so routine recycles never flap sessions to failed.
        Runner invalidation and liveness clearing stay immediate so
        reconnect re-initialization still happens.

        :param runner_id: The disconnected runner's id.
        :param connection: The closed tunnel whose generation scopes
            initialization cleanup.
        """
        cancelled = runner_session_initializer.invalidate_runner(
            runner_id, generation=connection.generation
        )
        await asyncio.gather(*cancelled, return_exceptions=True)
        # Replaced tunnels still release their own initializers, but cannot
        # cancel a newer outage or apply an old idle attestation to new work.
        # The replacement may itself be gone before this cleanup finishes.
        if connection.superseded or tunnel_registry.get(runner_id) is not None:
            _logger.info(
                "Runner %s disconnect superseded by a newer tunnel; skipping offline-marking",
                runner_id,
            )
            return
        session_live_state.clear_pending_work(runner_id, connection_at=connection.connected_at)
        from omnigent.server.routes.sessions import _note_runner_idle_shutdown

        idle_shutdown = connection.peer_close_reason == RUNNER_IDLE_SHUTDOWN_CLOSE_REASON
        _logger.info(
            "Runner disconnected",
            extra=debug_event(
                "runner_disconnected",
                runner_id=runner_id,
                peer_close_reason=connection.peer_close_reason,
                idle_shutdown=idle_shutdown,
                **shutdown_state.disconnect_attributes(runner_id),
            ),
        )
        if idle_shutdown:
            # Relays decide at the same deadline as the grace timer below and
            # would fail a stale mid-turn status first; mark them now.
            _note_runner_idle_shutdown(runner_id)
        # Capture this replica's own last stamp before clearing, so the grace
        # timer can tell a fresher stamp another replica writes later from
        # one we wrote ourselves (the clear itself never erases this record).
        reference_stamp = session_live_state.last_liveness_stamp(runner_id)
        # Graceful disconnect: clear the persisted liveness stamp so other replicas
        # flip offline at once. Not on our own shutdown or a handoff: the runner is
        # alive and re-tunnels elsewhere, which must not settle its turns to idle.
        if (
            shutdown_state.server_shutting_down()
            or shutdown_state.runner_handoff_reason(runner_id) is not None
        ):
            session_live_state.touch_runner_liveness([runner_id])
        else:
            session_live_state.clear_runner_liveness(runner_id)

        # Replace any pending timer so a rapid drop-reconnect-drop gives
        # each outage a full grace window.
        _cancel_disconnect_grace(runner_id)
        task = asyncio.create_task(
            _mark_disconnected_runner_failed(
                runner_id,
                reference_stamp,
                idle_shutdown=idle_shutdown,
                evidence=DisconnectEvidence.from_session(connection),
            ),
            name=f"runner-disconnect-grace-{runner_id}",
        )
        _disconnect_grace_tasks[runner_id] = task

        def _clear_grace_slot(t: asyncio.Task[None]) -> None:
            if _disconnect_grace_tasks.get(runner_id) is t:
                _disconnect_grace_tasks.pop(runner_id, None)

        task.add_done_callback(_clear_grace_slot)

    async def _keep_runner_log_dismissals(observed_at: str) -> None:
        """Re-touch runaway dismissals while the host still confirms them.

        :param observed_at: Detection instant carried by the report.
        """
        if user_preferences_store is None:
            return
        # Same account-row policy as the /v1/me/preferences routes.
        accounts_mode = (
            isinstance(auth_provider, UnifiedAuthProvider) and auth_provider._source == "accounts"
        )
        await asyncio.to_thread(
            touch_runner_log_warning_dismissals,
            user_preferences_store,
            observed_at,
            create_if_missing=not accounts_mode,
        )

    def _schedule_succession_resume(runner_id: str) -> None:
        from omnigent.server.session_succession import resume_successions_for_runner

        task = asyncio.create_task(
            resume_successions_for_runner(
                runner_id,
                conversation_store=conversation_store,
                runner_router=runner_router,
                peer_message_store=peer_message_store,
                scheduled_task_store=scheduled_task_store,
                archive_cleanup=archive_close_coordinator,
                runner_exit_reports=runner_exit_reports,
            ),
            name=f"succession-resume-{runner_id}",
        )
        _succession_resume_tasks.add(task)
        task.add_done_callback(_succession_resume_tasks.discard)

    async def _on_runner_exited(host_id: str, runner_id: str, error: str) -> None:
        """Mark a crashed runner's session(s) failed and push the cause.

        Fired by the host tunnel when a daemon reports
        ``host.runner_exited`` — the only failure signal for a runner
        that died before connecting its tunnel (so ``_on_runner_disconnect``
        never fires for it). Mirrors that callback's by-runner lookup,
        but carries the daemon-composed error onto the ``session.status:
        failed`` event so the open view surfaces the cause immediately
        instead of spinning on "starting" until a timeout. Only a runner
        that never connected fails an idle top-level session for that
        reason: when the host dies after the runner ran, an idle session
        lost no work and stays idle (offline via liveness). An idle
        sub-agent is not failed either way, since its work finished on a
        runner that was already live.

        :param host_id: The reporting host's id.
        :param runner_id: The crashed runner's id.
        :param error: Human-readable cause from the daemon (exit code +
            log tail), e.g. ``"runner process exited with code 1 ..."``.
        """
        from omnigent.runner.launch_failure import RUNNER_PROCESS_CRASH
        from omnigent.server.routes.host_tunnel import log_runner_exited
        from omnigent.server.routes.sessions import _mark_runner_sessions_offline
        from omnigent.server.schemas import ErrorDetail

        # The crash report is authoritative and carries the richer cause;
        # cancel any pending disconnect-grace timer so it can't re-run the
        # disconnect reconciliation on top of it.
        _cancel_disconnect_grace(runner_id)
        _schedule_succession_resume(runner_id)
        # Host connection evidence survives tunnel moves between replicas. Older
        # hosts fall back to this replica's observed liveness.
        runner_ran = (
            runner_exit_reports.was_connected(runner_id)
            or session_live_state.last_liveness_stamp(runner_id) is not None
        )
        # Only a runner that never connected failed to start; one that ran and died is a crash.
        failure_code = RUNNER_PROCESS_CRASH if runner_ran else "runner_failed_to_start"
        try:
            affected = await asyncio.to_thread(
                conversation_store.list_conversations_by_runner_id, runner_id
            )
        except Exception:
            # Never lose the crash event to a failed session lookup.
            log_runner_exited(host_id, runner_id, error)
            raise
        # One row per bound session so every crash is attributable; a runner
        # with no bound session still gets a session-less row.
        for session_id in [conv.id for conv in affected] or [None]:
            log_runner_exited(host_id, runner_id, error, session_id=session_id)
        await _mark_runner_sessions_offline(
            affected,
            ErrorDetail(code=failure_code, message=error),
            conversation_store,
            fail_idle_top_level=not runner_ran,
            host_session_recoverer=host_session_recoverer,
            interrupted_at=int(time.time()),
        )

    async def _on_runner_connect(runner_id: str, connection: RunnerSession) -> None:
        """Attach bound streams, then recover independent session trees concurrently."""
        from omnigent.entities import Conversation
        from omnigent.harnesses.codex_native.side_chat import is_side_chat_child
        from omnigent.server.child_session_recovery import (
            RECOVERY_STORE_CONCURRENCY,
            _interrupted,
            _restorable,
            is_parent_owned_subagent,
            restore_active_children,
        )
        from omnigent.server.routes._sessions.common import (
            _session_sandbox_status_cache,
            _session_status_cache,
        )
        from omnigent.server.routes._sessions.helpers import (
            _last_task_error_from_labels,
            effective_host_id,
        )
        from omnigent.server.routes.sessions import (
            _ensure_runner_relay,
            _publish_runner_recovered_status,
            _publish_sandbox_status,
            prefetch_session_routing_catalogs,
        )

        if tunnel_registry.get(runner_id) is not connection:
            return
        _logger.info(
            "Runner connected",
            extra=debug_event("runner_connected", runner_id=runner_id),
        )
        from omnigent.server.startup_inputs import session_inputs

        if inputs := session_inputs(app):
            inputs.runner_changed(app, runner_id)
        # A runner back on this replica is this replica's to reconcile again.
        shutdown_state.clear_runner_handoff(runner_id)
        pending_cleanup = session_live_state.clear_pending_work(
            runner_id, connection_at=connection.connected_at, reconnect=True
        )
        if pending_cleanup is not None:
            await asyncio.wrap_future(pending_cleanup)
        # Other replicas must see the runner online before the first liveness sweep.
        session_live_state.touch_runner_liveness([runner_id])
        # The by-runner lookup is read-after-write consistent and includes archived
        # sessions, whose streams still need to be attached after a reconnect.
        convs = await asyncio.to_thread(
            conversation_store.list_conversations_by_runner_id, runner_id
        )
        bound_ids = {conv.id for conv in convs}
        by_id = {conv.id: conv for conv in convs}
        ancestor_host_ids: dict[str, str | None] = {}
        # A hostless tree can inherit its host from an ancestor on another runner.
        for conv in convs:
            parent_id = conv.parent_conversation_id
            if (
                conv.host_id is None
                and parent_id is not None
                and parent_id not in by_id
                and parent_id not in ancestor_host_ids
            ):
                try:
                    ancestor_host_ids[parent_id] = await asyncio.to_thread(
                        effective_host_id, conversation_store, conv
                    )
                except Exception:
                    _logger.exception(
                        "Failed to resolve inherited host for session %s on reconnect", conv.id
                    )

        def _tree_host_id(conv_id: str | None) -> str | None:
            seen: set[str] = set()
            while conv_id is not None and conv_id not in seen:
                seen.add(conv_id)
                ancestor = by_id.get(conv_id)
                if ancestor is None:
                    return ancestor_host_ids.get(conv_id)
                if ancestor.host_id is not None:
                    return ancestor.host_id
                conv_id = ancestor.parent_conversation_id
            return None

        def is_independent(conv: Conversation) -> bool:
            return not (
                is_parent_owned_subagent(conv)
                or (
                    conv.parent_conversation_id in bound_ids
                    and conv.host_id in (None, _tree_host_id(conv.parent_conversation_id))
                )
            )

        def needs_eager_recovery(conv: Conversation) -> bool:
            from omnigent.server.host_load_queue import held_host

            if held_host(conv):
                return False
            if conv.archived:
                return False
            # Idle runtimes are recreated on their next interaction. Unknown,
            # in-flight, failed, and approval-blocked sessions recover now.
            status = _session_status_cache.get(conv.id, conv.live_status)
            pending = max(
                conv.pending_elicitation_count or 0,
                pending_elicitations.count_for(conv.id),
            )
            return (
                status != "idle"
                or pending > 0
                or _last_task_error_from_labels(conv.labels) is not None
            )

        def independent_root_id(conv: Conversation) -> str | None:
            seen: set[str] = set()
            while not is_independent(conv):
                if conv.id in seen or conv.parent_conversation_id is None:
                    return None
                seen.add(conv.id)
                parent = by_id.get(conv.parent_conversation_id)
                if parent is None:
                    return None
                conv = parent
            return conv.id

        eager_root_ids: set[str] = set()
        for conv in convs:
            if not needs_eager_recovery(conv):
                continue
            root_id = independent_root_id(conv)
            if root_id is not None and not by_id[root_id].archived:
                eager_root_ids.add(root_id)

        # Attach independent roots first; their recovery restores dependent sessions.
        convs.sort(key=lambda conv: not is_independent(conv))
        _logger.info("_on_runner_connect: runner=%s, %d bound session(s)", runner_id, len(convs))
        roots: list[tuple[Conversation, httpx.AsyncClient]] = []
        # Sessions whose turn a host restart interrupted; resumed once below.
        from omnigent.server.restart_resume import restart_resume_pending

        resumables: list[tuple[Conversation, httpx.AsyncClient, str]] = []
        store_slots = asyncio.Semaphore(RECOVERY_STORE_CONCURRENCY)
        for _, candidates in groupby(convs, key=is_independent):
            # Awaited reads let attachment yield between batches, even for native mirrors.
            for batch in batched(candidates, _RECONNECT_BINDING_BATCH_SIZE):
                try:
                    async with store_slots:
                        current = await asyncio.to_thread(
                            conversation_store.get_conversations, [conv.id for conv in batch]
                        )
                except Exception:
                    # A failed lookup must not strand the remaining batches.
                    _logger.exception(
                        "Failed to refresh session bindings for runner %s on reconnect", runner_id
                    )
                    continue
                if tunnel_registry.get(runner_id) is not connection:
                    return
                for snapshot in batch:
                    conv = current.get(snapshot.id)
                    if conv is None or conv.runner_id != runner_id:
                        continue
                    with runner_log_scope(conv.id, runner_id):
                        _logger.info(
                            "_on_runner_connect: matched %s (agent=%s)", conv.id, conv.agent_id
                        )
                        try:
                            routed = await asyncio.to_thread(
                                runner_router.client_for_session_resources,
                                conv.id,
                                conversation=conv,
                            )
                        except OmnigentError as exc:
                            if exc.code in (ErrorCode.RUNNER_UNAVAILABLE, ErrorCode.WRONG_REPLICA):
                                # The runner dropped again before we reached this session.
                                _logger.warning(
                                    "Runner %s went offline before session %s was re-attached",
                                    runner_id,
                                    conv.id,
                                    extra=debug_event(
                                        "runner_reconnect_client_offline",
                                        runner_id=runner_id,
                                        error_code=exc.code,
                                    ),
                                )
                            else:
                                _logger.exception(
                                    "Failed to resolve runner client for session %s on reconnect",
                                    conv.id,
                                )
                            continue
                        if routed.runner_id != runner_id:
                            continue
                        _ensure_runner_relay(
                            conv.id,
                            runner_id,
                            routed.client,
                            conversation_store,
                            conversation=conv,
                        )
                        if is_independent(conv):
                            roots.append((conv, routed.client))
                        else:
                            prefetch_session_routing_catalogs(conv.id, conv, routed.client)
                        pending_resume = restart_resume_pending(
                            conv, host_id=_tree_host_id(conv.id)
                        )
                        # A parent-owned mirror rides its parent's runtime and is
                        # restarted with the parent's tree, never alone.
                        if pending_resume is not None and not is_parent_owned_subagent(conv):
                            resumables.append((conv, routed.client, pending_resume.host_id))
                        # A crash can leave a persisted count absent from the live index.
                        session_live_state.reconcile_pending_count(
                            conv.id, conv.pending_elicitation_count, runner_id=runner_id
                        )
                        cached_sandbox = _session_sandbox_status_cache.get(conv.id)
                        # A reconnect proves readiness only for a launch already marked failed.
                        if cached_sandbox is not None and cached_sandbox.stage == "failed":
                            _publish_sandbox_status(conv.id, "ready")

        # Descendants on an offline runner are absent from the bound-session lookup.
        # Scan attached idle trees in bounded pages before recovering their roots.
        frontier = {
            conv.id: conv.id
            for conv, _ in roots
            if conv.agent_id is not None and _restorable(conv) and conv.id not in eager_root_ids
        }
        root_host_ids = {conv.id: _tree_host_id(conv.id) for conv, _ in roots}
        idle_root_ids = set(frontier.values())
        try:
            while frontier:
                next_frontier: dict[str, str] = {}
                for parent_id, root_id in frontier.items():
                    if root_id in eager_root_ids:
                        continue
                    cursor: tuple[int, str] | None = None
                    while True:
                        async with store_slots:
                            pairs = await asyncio.to_thread(
                                conversation_store.list_child_conversation_ids_page,
                                parent_id,
                                after=cursor,
                                limit=_RECONNECT_BINDING_BATCH_SIZE,
                            )
                        if not pairs:
                            break
                        child_id, created_at = pairs[-1]
                        cursor = (created_at, child_id)
                        async with store_slots:
                            rows = await asyncio.to_thread(
                                conversation_store.get_conversations,
                                [child_id for child_id, _ in pairs],
                            )
                        for child_id, _ in pairs:
                            row = rows.get(child_id)
                            if (
                                row is None
                                or (
                                    row.host_id is not None
                                    and row.host_id != root_host_ids.get(root_id)
                                )
                                or row.runner_id is None
                                or not _restorable(row)
                                or is_side_chat_child(row.labels)
                            ):
                                continue
                            if row.runner_id != runner_id and runner_router.runner_is_online(
                                row.runner_id
                            ):
                                continue
                            if row.runner_id != runner_id and _interrupted(row):
                                eager_root_ids.add(root_id)
                                break
                            next_frontier[row.id] = root_id
                        if root_id in eager_root_ids or len(pairs) < _RECONNECT_BINDING_BATCH_SIZE:
                            break
                frontier = next_frontier
        except Exception:
            # A failed classification must not prevent eager recovery.
            _logger.exception("Failed to classify child recovery for runner %s", runner_id)
            eager_root_ids.update(idle_root_ids)

        async def recover_children(conv: Conversation, client: httpx.AsyncClient) -> None:
            try:
                await restore_active_children(
                    conv,
                    client,
                    conversation_store,
                    runner_session_initializer,
                    connection=connection,
                    store_slots=store_slots,
                )
            except Exception:
                _logger.exception("Failed to restore children of %s", conv.id)

        async def recover_root(conv: Conversation, client: httpx.AsyncClient) -> None:
            with runner_log_scope(conv.id, runner_id):
                try:
                    async with store_slots:
                        fresh = await asyncio.to_thread(
                            conversation_store.get_conversation, conv.id
                        )
                    if fresh is None or fresh.runner_id != runner_id:
                        return
                    conv = fresh
                    if _interrupted(conv):
                        from omnigent.server.schemas import ErrorDetail
                        from omnigent.server.turn_recovery import record_interrupted_turn

                        await record_interrupted_turn(
                            conversation_store,
                            conv,
                            ErrorDetail(code="runner_disconnected", message="Runner reconnected"),
                            owner_runner_id=runner_id,
                        )
                    runner_session_initializer.require_generation(
                        runner_id, client, connection.generation
                    )
                    initialize_runtime = (
                        conv.agent_id is not None
                        and not conv.archived
                        and (conv.id in eager_root_ids or needs_eager_recovery(conv))
                    )
                    from omnigent.server.host_load_queue import held_host

                    initialize_runtime = initialize_runtime and not held_host(conv)
                    if conv.agent_id is None:
                        reason = "no_agent"
                    elif conv.archived:
                        reason = "archived"
                    else:
                        reason = "recovery_required" if initialize_runtime else "idle"
                    runner_session_initializer.log_decision(
                        conv,
                        generation=connection.generation,
                        trigger="runner_connect",
                        decision="initialize_now" if initialize_runtime else "defer",
                        reason=reason,
                        eager_recovery=conv.id in eager_root_ids,
                        live_status=_session_status_cache.get(conv.id, conv.live_status),
                        pending_elicitation_count=max(
                            conv.pending_elicitation_count or 0,
                            pending_elicitations.count_for(conv.id),
                        ),
                        has_last_task_error=_last_task_error_from_labels(conv.labels) is not None,
                    )
                    # Idle trees reinitialize on demand; active trees recover now.
                    if not initialize_runtime:
                        _logger.info(
                            "Deferred runner session init until first use: session=%s reason=%s",
                            conv.id,
                            reason,
                            extra=debug_event(
                                "runner_session_init_deferred",
                                reason=reason,
                                runner_generation=connection.generation,
                                init_trigger="runner_connect",
                            ),
                        )
                    if initialize_runtime:
                        async with store_slots:
                            archive_states = await runner_archive_states_for_conversation(
                                conv,
                                conversation_store,
                            )
                        response = await runner_session_initializer.initialize(
                            conv,
                            client,
                            timeout=10.0,
                            generation=connection.generation,
                            store_slots=store_slots,
                            archive_states=archive_states,
                            trigger="runner_connect",
                            suppress_recovery_turn=bool(
                                host_session_recoverer is not None
                                and await asyncio.to_thread(
                                    host_session_recoverer.enabled, conv.host_id
                                )
                                and await asyncio.to_thread(
                                    conversation_store.get_session_recovery, conv.id
                                )
                                is not None
                            ),
                        )
                        # A removed agent was already logged as expected.
                        if is_session_agent_removed(response):
                            return
                        response.raise_for_status()
                    prefetch_session_routing_catalogs(conv.id, conv, client)
                    # Clear only a root's disconnect failure, after successful init.
                    # Children retain interruption evidence until continuation runs.
                    async with store_slots:
                        await _publish_runner_recovered_status(
                            conv.id, conversation_store, require_disconnect_code=True
                        )
                    if initialize_runtime:
                        recoveries.create_task(
                            recover_children(conv, client), name=f"restore-children-{conv.id}"
                        )
                except Exception as exc:
                    if tunnel_registry.get(runner_id) is not connection:
                        _logger.info(
                            "Stopped recovering session %s: runner tunnel changed", conv.id
                        )
                    elif isinstance(exc, (ConnectionError, httpx.TransportError)):
                        # Tunnel dropped mid-request; the next reconnect retries.
                        _logger.warning(
                            "Lost runner tunnel re-assigning session %s on reconnect (%s: %s)",
                            conv.id,
                            type(exc).__name__,
                            exc,
                            extra=debug_event(
                                "runner_reconnect_reassign_lost_tunnel",
                                exc_type=type(exc).__name__,
                            ),
                        )
                    elif isinstance(exc, httpx.HTTPStatusError):
                        body = runner_response_error_body(exc.response)
                        status = exc.response.status_code
                        log = (
                            _logger.warning
                            if status in TRANSIENT_REJECTION_STATUSES
                            else _logger.error
                        )
                        log(
                            "Failed to re-assign session %s on reconnect: HTTP %d: %s",
                            conv.id,
                            status,
                            body,
                            extra=debug_event(
                                "runner_reconnect_reassign_rejected",
                                status_code=status,
                                response_body=body,
                            ),
                        )
                    else:
                        _logger.exception("Failed to re-assign session %s on reconnect", conv.id)

        async def resume_restart(
            conv: Conversation, client: httpx.AsyncClient, host_id: str
        ) -> None:
            """Continue one turn a host restart interrupted, once per episode."""
            from omnigent.server.restart_resume import (
                RESTART_RESUME_PROMPT,
                clear_restart_resume,
                note_restart_resume_failure,
                restart_resume_pending,
            )

            resume = None
            with runner_log_scope(conv.id, runner_id):
                try:
                    if tunnel_registry.get(runner_id) is not connection:
                        return
                    fresh = await asyncio.to_thread(conversation_store.get_conversation, conv.id)
                    resume = (
                        restart_resume_pending(fresh, host_id=host_id)
                        if fresh is not None
                        else None
                    )
                    if fresh is None or resume is None or not _restorable(fresh):
                        return
                    if fresh.pending_elicitation_count:
                        return
                    if _session_status_cache.get(fresh.id, fresh.live_status) in (
                        "running",
                        "waiting",
                    ):
                        # A newer turn already owns the session; the episode is stale.
                        await asyncio.to_thread(
                            clear_restart_resume, conversation_store, fresh.id, expected=resume
                        )
                        return
                    # A queued user input is the newer intent and resumes the turn itself.
                    queued = await asyncio.to_thread(
                        conversation_store.list_pending_inputs, fresh.id
                    )
                    if any(item.status != "failed" for item in queued):
                        await asyncio.to_thread(
                            clear_restart_resume, conversation_store, fresh.id, expected=resume
                        )
                        return
                    response = await runner_session_initializer.initialize(
                        fresh,
                        client,
                        timeout=60.0,
                        generation=connection.generation,
                        store_slots=store_slots,
                        resume_interrupted_turn=True,
                        recovery_id=resume.recovery_id,
                        recovery_prompt=RESTART_RESUME_PROMPT,
                        trigger="host_restart_resume",
                    )
                    response.raise_for_status()
                    recovery_turn = response.json().get("recovery_turn")
                    started = recovery_turn in {"recovery_prompt", "history_resume"}
                    if started:
                        # Consume only a continuation that actually started: a
                        # deferral keeps the episode for the next connect.
                        await asyncio.to_thread(
                            clear_restart_resume, conversation_store, fresh.id, expected=resume
                        )
                    _logger.info(
                        "Resume after host restart for session %s: recovery=%s",
                        fresh.id,
                        recovery_turn,
                    )
                except Exception:  # one session cannot abort the reconnect
                    _logger.warning(
                        "Could not resume session %s after its host restarted",
                        conv.id,
                        exc_info=True,
                    )
                    if resume is None:
                        return
                    try:
                        await asyncio.to_thread(
                            note_restart_resume_failure, conversation_store, conv.id, resume
                        )
                    except Exception:  # noqa: BLE001 - retry bookkeeping is best-effort
                        _logger.warning("Could not update resume marker for %s", conv.id)

        # A hung initialization delays only its own tree. Root, child and
        # restart-resume tasks share the store budget and are cancelled with
        # this connection.
        async with asyncio.TaskGroup() as recoveries:
            for conv, client, host_id in resumables:
                recoveries.create_task(
                    resume_restart(conv, client, host_id), name=f"resume-restart-{conv.id}"
                )
            root_tasks = [
                recoveries.create_task(recover_root(conv, client), name=f"recover-root-{conv.id}")
                for conv, client in roots
            ]
            await asyncio.gather(*root_tasks)
            # A child can wait on a lease held by an operation that needs this
            # runner. Let pending work resume while child recovery waits.
            await asyncio.gather(
                archive_close_coordinator.trigger_pending(runner_id=runner_id),
                subtree_cancel_coordinator.trigger_pending(runner_id=runner_id),
            )
            _schedule_succession_resume(runner_id)

        if cli_retention_coordinator is not None and host_store is not None:
            for host_id in {conv.host_id for conv in convs if conv.host_id is not None}:
                host = await asyncio.to_thread(host_store.get_host, host_id)
                if host is None:
                    # A deleted row is its own outcome: the policy-active
                    # branch releases nothing (reconcile reports configured:
                    # False) and the reset branch cannot claim a lease on a
                    # missing row — so a missing row always releases here.
                    affected = [conv for conv in convs if conv.host_id == host_id]
                    try:
                        await cli_retention_coordinator.release_host_after_delete(
                            host_id,
                            conversations=affected,
                        )
                    except Exception:
                        _logger.warning(
                            "CLI retention release failed for deleted Host %s",
                            host_id,
                            exc_info=True,
                        )
                elif host is not None and host.cli_retention_policy is None:
                    await cli_retention_coordinator.reset_host(
                        host_id, policy_revision=host.cli_retention_revision
                    )
                else:
                    cli_retention_coordinator.trigger(host_id)

    def _mint_managed_runner_token(runner_id: str, ttl_seconds: int) -> str | None:
        assert runner_account_store is not None and auth_provider is not None
        return runner_account_store.with_runner_authority(
            runner_id, lambda owner: auth_provider.mint_runner_token(owner, ttl_seconds)
        )

    def _resolve_managed_runner_owner(runner_id: str) -> str | None:
        """Owner for a delegated runner, by its bound session.

        Host-launched and managed-sandbox runners authenticate with a binding
        token instead of inheriting the host user's credential. The server
        wrote ``runner_id`` onto the session row before launch, so the bound
        conversation's owner is authoritative.

        :param runner_id: Token-bound runner id from the tunnel handshake.
        :returns: The session owner's user id, or ``None`` when no session
            is bound to this runner (the handshake is then refused).
        """
        if runner_account_store is not None:
            try:
                return runner_account_store.with_runner_authority(runner_id, lambda owner: owner)
            except OmnigentError:
                return None
        for conv in conversation_store.list_conversations_by_runner_id(runner_id):
            owner = conversation_store.get_session_owner(conv.id)
            if owner is not None:
                return owner
        return None

    # WS tunnel endpoint for runners (RUNNER.md §2-3).
    from omnigent.server.host_terminals import HostTerminalService

    host_terminals = (
        HostTerminalService(
            host_registry,
            host_store,
            tunnel_registry,
            auth_provider=auth_provider,
            account_store=runner_account_store,
        )
        if host_store is not None
        else None
    )
    app.state.host_terminals = host_terminals
    from omnigent.server.linked_host_terminals import LinkedHostTerminals

    linked_host_terminals = (
        LinkedHostTerminals(
            host_terminals,
            conversation_store,
            auth_provider=auth_provider,
            permissions=permission_store,
        )
        if host_terminals is not None
        else None
    )
    app.state.linked_host_terminals = linked_host_terminals
    from omnigent.server.terminal_agent_access import set_linked_terminal_service

    set_linked_terminal_service(linked_host_terminals)
    app.include_router(
        create_runner_tunnel_router(
            tunnel_registry,
            allowed_tunnel_tokens=runner_tunnel_tokens,
            on_runner_disconnect=_on_runner_disconnect,
            on_runner_connect=_on_runner_connect,
            auth_provider=auth_provider,
            runner_exit_reports=runner_exit_reports,
            resolve_managed_runner_owner=_resolve_managed_runner_owner,
            host_terminals=host_terminals,
            admit_managed_runner=(
                sandbox_profiles.admit_runner_connection if sandbox_profiles is not None else None
            ),
            mint_managed_runner_token=(
                _mint_managed_runner_token if runner_account_store is not None else None
            ),
        ),
        prefix="/v1",
        tags=["runners"],
    )

    # Host tunnel + REST endpoints (DAEMON_API.md). Mounted only when a
    # host_store is configured: the routers call host_store on every
    # request, so mounting them with host_store=None would fail each
    # connection with an AttributeError swallowed by the tunnel's broad
    # except (a hidden failure). No host_store = host support is simply
    # not enabled (host connects get 404), rather than silently broken.
    if host_store is not None:
        from omnigent.server.admin_list import resolve_data_dir
        from omnigent.server.routes.harness_startup import create_harness_startup_router
        from omnigent.server.routes.host_terminals import create_host_terminals_router
        from omnigent.server.routes.host_tunnel import create_host_tunnel_router
        from omnigent.server.routes.hosts import create_hosts_router
        from omnigent.server.routes.mcp_servers import create_mcp_servers_router
        from omnigent.server.routes.mcp_tools import create_mcp_tools_router
        from omnigent.server.routes.plugins import create_plugins_router
        from omnigent.server.routes.skill_content import create_skill_content_router
        from omnigent.server.routes.skills import create_skills_router
        from omnigent.server.routes.system_status import create_system_status_router
        from omnigent.server.system_status import SystemStatusHub

        # System-status hub: inventory + 24 h history for the resource
        # monitor. Its state files live beside the other OSS server state
        # (``/data`` on the container, ``~/.omnigent`` on a laptop).
        system_status = SystemStatusHub(resolve_data_dir(), server_metrics)
        system_status.load()
        app.state.system_status = system_status
        assert host_terminals is not None
        from omnigent.server.routes.session_host_terminals import (
            create_session_host_terminals_router,
        )

        assert linked_host_terminals is not None
        app.include_router(
            create_session_host_terminals_router(linked_host_terminals),
            prefix="/v1",
            tags=["sessions"],
        )
        app.include_router(
            create_host_terminals_router(
                host_terminals,
                auth_provider=auth_provider,
                runner_router=runner_router,
                permission_store=permission_store,
            ),
            prefix="/v1",
            tags=["hosts"],
        )

        remote_acp_seeded: set[tuple[int, str]] = set()

        async def _on_hosts_changed(host_id: str, owner: str | None) -> None:
            conn = host_registry.get(host_id)
            if conn is not None and conn.hello.configured_harnesses:
                pending_acp = {
                    harness: ready
                    for harness, ready in conn.hello.configured_harnesses.items()
                    if isinstance(harness, str)
                    and harness.startswith("acp:")
                    and ready is not False
                    and (conn.workspace_id, harness[4:]) not in remote_acp_seeded
                }
                if pending_acp:

                    def _seed_remote_acp(
                        ws_id: int = conn.workspace_id,
                        harnesses: Mapping[str, Any] = pending_acp,
                    ) -> list[str]:
                        with workspace_scope(ws_id):
                            return _ensure_remote_acp_agents(
                                agent_store,
                                artifact_store,
                                agent_cache,
                                harnesses,
                            )

                    try:
                        seeded_slugs = await asyncio.to_thread(_seed_remote_acp)
                        for slug in seeded_slugs:
                            remote_acp_seeded.add((conn.workspace_id, slug))
                    except Exception:
                        _logger.warning(
                            "Remote ACP built-in seeding failed for host %s",
                            host_id,
                            exc_info=True,
                        )
            announce_hosts_changed(owner)
            if conn is None:
                system_status.host_changed(
                    host_id=host_id,
                    workspace_id=current_workspace_id(),
                    owner=owner,
                    name=None,
                    conn_capabilities=None,
                    now=time.time(),
                )
            else:
                system_status.host_changed(
                    host_id=conn.host_id,
                    workspace_id=conn.workspace_id,
                    owner=conn.owner,
                    name=conn.hello.name,
                    conn_capabilities=list(conn.hello.capabilities),
                    now=time.time(),
                )
                system_status.push_load_lines(host_registry, conn.workspace_id, conn.host_id)
            if cli_retention_coordinator is not None:
                cli_retention_coordinator.trigger(host_id)
            await asyncio.gather(
                archive_close_coordinator.trigger_pending(host_id=host_id),
                subtree_cancel_coordinator.trigger_pending(host_id=host_id),
            )
            pending = getattr(app.state, "pending_session_opens", None)
            live_conn = host_registry.get(host_id)
            if pending is not None and live_conn is not None:
                pending.trigger(live_conn.workspace_id, host_id)
            if startup_inputs is not None:
                startup_inputs.host_changed(app, host_id)
            if factory_inputs is not None and factory_inputs is not startup_inputs:
                factory_inputs.host_changed(app, host_id)

        async def _on_host_connected(host_id: str, owner: str | None) -> None:
            await _on_hosts_changed(host_id, owner)
            connection = host_registry.get(host_id)
            if connection is not None and host_session_recoverer is not None:
                host_session_recoverer.schedule_retirement(connection)
            if connection is not None:
                app.state.host_load_queue.notify_host(
                    app, connection.workspace_id, connection.host_id, reason="host_connected"
                )

        model_refresh_limit = asyncio.Semaphore(4)

        async def _refresh_model_catalog(connection: HostConnection) -> None:
            if host_model_catalog_cache_store is not None:
                await run_host_catalog_refresh(
                    connection, host_registry, host_model_catalog_cache_store, model_refresh_limit
                )
                app.state.host_load_queue.notify_host(
                    app, connection.workspace_id, connection.host_id, reason="catalog_refresh"
                )

        def _on_resource_snapshot(conn: HostConnection, frame: Any) -> None:
            prior = system_status.peek_host_load(conn.workspace_id, conn.host_id).get("level")
            system_status.ingest(
                host_id=conn.host_id,
                workspace_id=conn.workspace_id,
                frame=frame,
                now=time.time(),
            )
            after = system_status.peek_host_load(conn.workspace_id, conn.host_id).get("level")
            if prior == "new_session_hold" and after != "new_session_hold":
                app.state.host_load_queue.notify_host(
                    app, conn.workspace_id, conn.host_id, reason="load_cleared"
                )

        app.include_router(
            create_host_tunnel_router(
                host_registry,
                host_store,
                auth_provider=auth_provider,
                runner_exit_reports=runner_exit_reports,
                on_runner_exited=_on_runner_exited,
                on_runner_log_runaway=_keep_runner_log_dismissals,
                on_resource_snapshot=_on_resource_snapshot,
                on_session_recovery=(
                    host_session_recoverer.recover if host_session_recoverer is not None else None
                ),
                on_host_connect=_on_host_connected,
                on_model_catalog_refresh=_refresh_model_catalog,
                on_host_disconnect=_on_hosts_changed,
                on_host_update=_on_hosts_changed,
                conversation_store=conversation_store,
                agent_quota_service=agent_quota_service,
                harness_install=app.state.harness_install,
                sandbox_config=sandbox_config,
            ),
            prefix="/v1",
            tags=["hosts"],
        )
        app.include_router(
            create_hosts_router(
                host_registry,
                host_store,
                conversation_store,
                auth_provider=auth_provider,
                permission_store=permission_store,
                agent_store=agent_store,
                agent_cache=agent_cache,
                feature_flags=resolved_feature_flags,
                cli_retention_coordinator=cli_retention_coordinator,
                harness_install=app.state.harness_install,
                catalog_store=host_model_catalog_cache_store,
            ),
            prefix="/v1",
            tags=["hosts"],
        )
        from omnigent.server.routes.host_file_state import create_host_file_state_router

        app.include_router(
            create_host_file_state_router(host_registry, host_store, auth_provider=auth_provider),
            prefix="/v1",
            tags=["hosts"],
        )
        app.include_router(
            create_skills_router(
                host_registry,
                host_store,
                conversation_store,
                agent_store=agent_store,
                agent_cache=agent_cache,
                auth_provider=auth_provider,
                permission_store=permission_store,
                runner_router=runner_router,
                project_store=project_store,
                project_binding_store=project_host_binding_store,
            ),
            prefix="/v1",
            tags=["skills"],
        )
        app.include_router(
            create_system_status_router(
                host_store,
                auth_provider=auth_provider,
                permission_store=permission_store,
                host_versions=_bulk_host_versions,
                host_registry=host_registry,
            ),
            prefix="/v1",
            tags=["system"],
        )
        app.include_router(
            create_harness_startup_router(host_registry, host_store, auth_provider=auth_provider),
            prefix="/v1",
            tags=["hosts"],
        )
        app.include_router(
            create_plugins_router(host_registry, host_store, auth_provider=auth_provider),
            prefix="/v1",
            tags=["hosts"],
        )
        app.include_router(
            create_skill_content_router(host_registry, host_store, auth_provider=auth_provider),
            prefix="/v1",
            tags=["hosts"],
        )
        app.include_router(
            create_mcp_tools_router(host_registry, host_store, auth_provider=auth_provider),
            prefix="/v1",
            tags=["hosts"],
        )
        app.include_router(
            create_mcp_servers_router(
                host_registry,
                host_store,
                auth_provider=auth_provider,
                mcp_disabled_servers=app_mcp_disabled_servers,
                feature_flags=resolved_feature_flags,
            ),
            prefix="/v1",
            tags=["hosts"],
        )
        # Host-facing credential vending: a sandbox fetches its owner's
        # per-provider credential over the launch-token-authenticated channel
        # instead of having it injected. One generic route serves every provider
        # that registered a credential_resolver (app.state set by the
        # connection-provider wiring above); it 404s for a provider not
        # configured on this server, so mounting it unconditionally is safe.
        #
        # Registered AFTER create_hosts_router on purpose: its ``{provider}`` path
        # param would otherwise shadow that router's literal
        # ``/hosts/{host_id}/credentials/detected`` (Starlette matches in
        # registration order with no literal-over-parameter priority).
        from omnigent.server.routes.host_credentials import create_host_credentials_router

        app.include_router(
            create_host_credentials_router(host_store),
            prefix="/v1",
            tags=["hosts"],
        )

    if mcp_registry is not None:
        from omnigent.server.routes.blind_secret import create_blind_credential_router
        from omnigent.server.routes.mcp_registry import create_mcp_registry_router
        from omnigent.server.routes.mcp_registry_admin import create_mcp_registry_admin_router

        app.include_router(
            create_mcp_registry_router(mcp_registry, auth_provider),
            prefix="/v1",
            tags=["mcp_registry"],
        )
        app.include_router(
            create_mcp_registry_admin_router(
                mcp_registry,
                auth_provider=auth_provider,
                permission_store=permission_store,
                conversation_store=conversation_store,
            ),
            prefix="/v1",
            tags=["mcp_registry_admin"],
        )
        app.include_router(
            create_blind_credential_router(
                mcp_registry,
                auth_provider=auth_provider,
                permission_store=permission_store,
                conversation_store=conversation_store,
            ),
            prefix="/v1",
        )

        @app.middleware("http")
        async def _mcp_admin_no_store_middleware(request: Request, call_next: Any) -> Response:
            response = await call_next(request)
            if "/mcp-registry/admin" in request.url.path:
                response.headers["Cache-Control"] = "no-store"
            return response

    # Per-user connection routes (/v1/connections/{provider}/*): connect /
    # callback / status / disconnect. One registry entry per provider; each is
    # mounted only when configured (config + store present), so an unconfigured
    # provider's surface stays absent exactly like a build without the feature.
    for _provider in connection_providers():
        _cfg = getattr(app.state, f"{_provider.name}_config", None)
        _store = getattr(app.state, f"{_provider.name}_store", None)
        if _cfg is None or _store is None:
            continue
        app.include_router(
            _provider.router_factory(
                _cfg,
                _store,
                auth_provider=auth_provider,
                client=getattr(app.state, f"{_provider.name}_client", None),
            ),
            prefix="/v1",
            tags=["integrations"],
        )

    # Mount the auth router that matches the active provider. OIDC and
    # accounts share the /auth prefix but expose different endpoints
    # under it (OIDC: /login, /callback, /logout, /cli-login, /cli-poll;
    # accounts: /login POST, /logout, /me, /invite, /register, /magic,
    # /magic/redeem, /users, /users/{id}/reset, /users/me/password).
    # Must be registered BEFORE the SPA static mount because the SPA's
    # HTML5-history fallback catches all unmatched extensionless paths.
    if auth_provider is not None and getattr(auth_provider, "login_url", None):
        from omnigent.server.auth import UnifiedAuthProvider

        # ``admin_list`` is built once near app creation (see above) so the
        # auth routes and ``/v1/me`` share one roster. Consulted on each login
        # to promote listed identities — the only admin path for OIDC, and an
        # additive convenience for accounts.
        # Login-issued refresh grants: both server-mintable providers
        # (accounts, oidc) get a grant store so `omnigent login` can hand
        # the CLI refresh material — without it, an unattended host dies
        # permanently at session-JWT expiry (default 8 h). The store also
        # backs the opt-in RFC 8628 device flow below.
        device_grant_store = None
        if (
            isinstance(auth_provider, UnifiedAuthProvider)
            and auth_provider._source in ("accounts", "oidc")
            and permission_store is not None
        ):
            from omnigent.server.device_grant_store import DeviceGrantStore

            device_grant_store = DeviceGrantStore(permission_store.storage_location)
            auth_provider.set_grant_revocation_check(device_grant_store.is_revoked)
            from omnigent.server.auth import env_var_is_truthy

            annotation_enabled = (
                auth_provider._source == "accounts"
                and env_var_is_truthy("OMNIGENT_DEVICE_GRANT_ENABLED", default=False)
                and env_var_is_truthy("OMNIGENT_CHROME_ANNOTATIONS_ENABLED", default=False)
            )
            annotation_storage_supported = (
                annotation_enabled
                and account_store is not None
                and all(
                    engine is device_grant_store._engine
                    for engine in (
                        getattr(account_store, "_engine", None),
                        getattr(permission_store, "_engine", None),
                        getattr(conversation_store, "_engine", None),
                        getattr(conversation_store, "_conv_engine", None),
                        getattr(file_store, "_engine", None),
                    )
                )
            )
            auth_provider.set_annotation_origin(
                os.environ.get("OMNIGENT_CHROME_EXTENSION_ORIGIN") if annotation_enabled else None
            )
            auth_provider.set_annotation_grant_check(
                lambda grant_id, user_id, generation: (
                    annotation_enabled
                    and device_grant_store.authorize_annotation_request(
                        grant_id, user_id, generation
                    )
                )
            )
            if annotation_enabled:
                from omnigent.server.annotation_receiver_store import AnnotationReceiverStore
                from omnigent.server.routes.browser_annotations import (
                    create_browser_annotations_router,
                )
                from omnigent.stores.conversation_store.sqlalchemy_store import (
                    SqlAlchemyConversationStore,
                )

                chrome_origin = os.environ.get("OMNIGENT_CHROME_EXTENSION_ORIGIN", "")
                app.state.chrome_annotation_origin = chrome_origin

                def annotation_target_live(session_id: str) -> bool:
                    conversation = conversation_store.get_conversation(session_id)
                    if conversation is None:
                        return False
                    liveness = _session_liveness(session_id)
                    return bool(
                        (conversation.host_id is not None and liveness.host_online is True)
                        or (conversation.runner_id is not None and liveness.runner_online)
                    )

                app.state.annotation_target_live = annotation_target_live

                app.include_router(
                    create_browser_annotations_router(
                        auth_provider,
                        AnnotationReceiverStore(permission_store.storage_location),
                        device_grant_store,
                        chrome_origin=chrome_origin,
                        storage_supported=annotation_storage_supported,
                        conversations=conversation_store
                        if isinstance(conversation_store, SqlAlchemyConversationStore)
                        else None,
                        artifacts=artifact_store,
                        startup_inputs=startup_inputs,
                        target_live=annotation_target_live,
                    ),
                    tags=["browser-annotations"],
                )

        if (
            isinstance(auth_provider, UnifiedAuthProvider)
            and auth_provider._source == "accounts"
            and account_store is not None
        ):
            from omnigent.server.auth import AccountAuthenticationMiddleware
            from omnigent.server.routes.accounts_auth import (
                create_accounts_auth_router,
            )

            # A deleted account's still-signed session JWTs must stop
            # authenticating; every request checks the generation and tombstone.
            auth_provider.set_account_check(account_store.accepts_generation)

            def usage_read_account_lookup(user_id: str) -> str | None:
                account = account_store.get_user(user_id)
                return account.account_generation if account is not None else None

            auth_provider.set_usage_read_account_lookup(usage_read_account_lookup)
            from omnigent.server.api_key_store import UserApiKeyStore
            from omnigent.server.routes.api_keys import create_api_keys_router

            api_key_store = UserApiKeyStore(account_store.storage_location)
            auth_provider.set_api_key_store(api_key_store.resolve, api_key_store.touch)
            auth_provider.set_api_key_usage_check(
                lambda user: api_key_store.has_usage_key(user, int(time.time()))
            )
            app.include_router(
                create_api_keys_router(auth_provider, api_key_store), tags=["api-keys"]
            )
            api_keys_enabled = True
            app.add_middleware(AccountAuthenticationMiddleware, auth_provider=auth_provider)
            app.include_router(
                create_accounts_auth_router(
                    auth_provider,
                    account_store,
                    admin_list,
                    permission_store,
                    device_grant_store,
                    scheduled_task_store,
                ),
                prefix="/auth",
                tags=["auth"],
            )
        elif isinstance(auth_provider, UnifiedAuthProvider):
            from omnigent.server.routes.auth import create_auth_router

            # OIDC invites are opt-in (OMNIGENT_OIDC_ALLOW_INVITES) and
            # need the token/invited-email store. Construct one on the
            # shared DB when enabled and the caller didn't pass one —
            # OIDC deploys don't otherwise wire an account store.
            oidc_account_store = account_store
            _oidc_cfg = getattr(auth_provider, "_oidc_config", None)
            if (
                oidc_account_store is None
                and _oidc_cfg is not None
                and getattr(_oidc_cfg, "allow_invites", False)
                and permission_store is not None
            ):
                from omnigent.server.accounts_store import SqlAlchemyAccountStore

                oidc_account_store = SqlAlchemyAccountStore(permission_store.storage_location)

            app.include_router(
                create_auth_router(
                    auth_provider,
                    permission_store,
                    admin_list,
                    oidc_account_store,
                    allowed_domains=frozenset(allowed_domains or ()) or None,
                    device_grant_store=device_grant_store,
                ),
                prefix="/auth",
                tags=["auth"],
            )
        else:
            _logger.debug(
                "Skipping built-in auth routes for custom provider %s",
                type(auth_provider).__name__,
            )

        # Client-credentials grant (RFC 6749 §4.4): a machine client mints a
        # delegated, path-scoped token with no browser in the loop. It is a
        # grant_type BRANCH of the one /oauth/token mounted below, never a
        # second router on that path — FastAPI resolves first-match-wins, so a
        # duplicate route would be shadowed with no warning. Opt-in and
        # default-off: the factory returns None unless a machine client is
        # configured and its principal passes the admin vetting.
        # See designs/CLIENT_CREDENTIALS.md.
        handle_client_credentials = None
        if isinstance(auth_provider, UnifiedAuthProvider) and auth_provider._source in (
            "oidc",
            "accounts",
        ):
            from omnigent.server.routes.client_credentials import (
                MachineClientConfig,
                create_client_credentials_handler,
            )

            if device_grant_store is None:
                # Both /oauth/token mounts below need the grant store, so there
                # is no endpoint to carry this branch. Parse the config anyway:
                # from_env raises on a malformed one, so an operator error still
                # surfaces at startup, and a machine client that cannot take
                # effect is reported rather than silently dropped. Decided here
                # rather than after building the handler, so the factory never
                # logs the grant as enabled when nothing can answer it.
                if MachineClientConfig.from_env() is not None:
                    _logger.warning(
                        "client-credentials: a machine client is configured, but no "
                        "device-grant store was built (this deploy has no permission "
                        "store), so /oauth/token is not mounted and the grant cannot "
                        "answer. Configure a permission store."
                    )
            else:
                handle_client_credentials = create_client_credentials_handler(
                    auth_provider, permission_store
                )

        # Device Authorization Grant (RFC 8628): opt-in, default-off via
        # OMNIGENT_DEVICE_GRANT_ENABLED. Supported in accounts and oidc
        # modes (both own a server-minted session cookie). Header mode has
        # no server-mintable identity and is excluded. See
        # designs/DEVICE_AUTH.md.
        from omnigent.server.auth import env_var_is_truthy

        _is_github_oidc = (
            isinstance(auth_provider, UnifiedAuthProvider)
            and auth_provider._source == "oidc"
            and auth_provider._oidc_config is not None
            and getattr(auth_provider._oidc_config, "provider_type", None) == "github"
        )
        if (
            env_var_is_truthy("OMNIGENT_DEVICE_GRANT_ENABLED", default=False)
            and isinstance(auth_provider, UnifiedAuthProvider)
            and auth_provider._source in ("accounts", "oidc")
            and not _is_github_oidc
            and device_grant_store is not None
        ):
            from omnigent.server.routes.device_auth import create_device_auth_router

            app.include_router(
                create_device_auth_router(
                    auth_provider,
                    device_grant_store,
                    handle_client_credentials=handle_client_credentials,
                    annotation_storage_supported=annotation_storage_supported,
                ),
                tags=["oauth"],
            )
            connected_apps_enabled = True
            _logger.info("device-grant: /oauth/* routes enabled")
            # Multi-user server with a PUBLIC device-authorize endpoint: without
            # the shared client secret, anyone who can reach the server can
            # initiate a device flow, so the only phishing defense is the
            # consent-page warning + short TTL. Warn loudly so an operator opts
            # into OMNIGENT_DEVICE_CLIENT_SECRET (which closes initiation to
            # unauthorized callers) rather than leaving it off unknowingly. See
            # designs/DEVICE_AUTH.md § "Device-code phishing".
            if not os.environ.get("OMNIGENT_DEVICE_CLIENT_SECRET", "").strip():
                _logger.warning(
                    "device-grant: OMNIGENT_DEVICE_CLIENT_SECRET is not set — the "
                    "/oauth/device/authorize endpoint is PUBLIC (any caller may "
                    "initiate a login flow). Set OMNIGENT_DEVICE_CLIENT_SECRET on "
                    "the server and its trusted client(s) to restrict initiation "
                    "to authorized clients. See designs/DEVICE_AUTH.md.",
                )
        elif isinstance(auth_provider, UnifiedAuthProvider) and device_grant_store is not None:
            # No device flow, but login-issued refresh grants still need
            # their token/revoke endpoints — in OIDC mode and in accounts
            # mode without the flag alike.
            if _is_github_oidc and env_var_is_truthy(
                "OMNIGENT_DEVICE_GRANT_ENABLED", default=False
            ):
                _logger.warning(
                    "device-grant: GitHub OAuth does not support prompt=login / "
                    "max_age, so the anti-phishing re-auth gate cannot be enforced. "
                    "Device-grant flow skipped for this deployment; only "
                    "/oauth/token + /oauth/revoke are mounted."
                )
            from omnigent.server.routes.device_auth import create_oauth_token_router

            app.include_router(
                create_oauth_token_router(
                    auth_provider,
                    device_grant_store,
                    handle_client_credentials=handle_client_credentials,
                ),
                tags=["oauth"],
            )
            _logger.info("login-grant: /oauth/token + /oauth/revoke enabled")

    # Mount the built web SPA at "/" if a build is present. The SPA is
    # built into ``omnigent/server/static/web-ui/`` by ``web/``'s Vite
    # build (see ``web/vite.config.ts`` ``build.outDir``). The mount stays
    # at the domain root regardless of `resolved_base_path` — a configured
    # base path is instead handled by rebasing the served HTML/asset refs
    # (see `_rewrite_web_ui_index`) and by `BasePathMiddleware` stripping the
    # prefix from incoming requests, which is what lets one server work
    # whether the fronting proxy forwards the prefix or strips it. The mount
    # is registered AFTER all API routers so router routes win on overlap.
    # Skipping the mount when no build is present keeps API-only
    # deployments working (and ``/`` 404s cleanly instead of exploding at
    # startup).
    #
    # `_SPAStaticFiles` adds an HTML5-history fallback: any path that
    # doesn't match a real file falls through to ``index.html``, which
    # lets client-side routes like ``/c/<conversation_id>`` survive a
    # browser refresh. Plain ``StaticFiles(html=True)`` only serves
    # ``index.html`` for the literal root and directory paths, so a
    # refresh on ``/c/abc`` would 404.
    # Extra routers injected by callers (e.g. test fixtures that
    # mount legacy routes) plus any debug routers loaded by dotted
    # module path from config. Registered BEFORE the SPA static-files
    # mount so FastAPI resolves them before the catch-all fallback.
    all_extra_routers = list(extra_routers or [])
    all_extra_routers.extend(_load_debug_routers(debug_router_modules))
    for router, prefix, tags in all_extra_routers:
        app.include_router(router, prefix=prefix, tags=[*tags])

    web_ui_dist = _WEB_UI_DIST
    web_ui_present = web_ui_dist.is_dir() and (web_ui_dist / "index.html").is_file()
    if web_ui_present:
        app.mount(
            "/",
            _RangeAwareGZipMiddleware(
                _SPAStaticFiles(
                    directory=web_ui_dist,
                    html=True,
                    base_path=resolved_base_path,
                ),
                minimum_size=_WEB_UI_GZIP_MINIMUM_SIZE,
            ),
            name="web-ui",
        )
    else:
        # No SPA bundle (API-only build, or an install that skipped the web
        # UI). The "/" route isn't used for anything else, so just always serve
        # a short HTML explainer there with a 200 — no content negotiation. A
        # normal install bundles the UI and the static mount above owns "/", so
        # this only applies to API-only servers.

        @app.get("/", include_in_schema=False)
        async def root() -> FileResponse:
            """Serve the API-only landing page (no web UI bundle present)."""
            return FileResponse(_API_ONLY_LANDING_HTML, media_type="text/html")

    app.add_middleware(AccountAuthorityMiddleware, auth_provider=auth_provider)
    app.add_middleware(PublicSharingPolicyMiddleware, max_level=app.state.public_sharing_max_level)
    if app.state.factory is not None:
        app.add_middleware(ProjectSessionAccessMiddleware, access=app.state.factory)
    if resolved_base_path:
        # Added last → outermost ASGI layer, so the prefix is stripped before
        # routing and every other middleware sees canonical `/v1/...` paths.
        # Only wired when a base path is configured: a root deployment pays
        # no per-request cost.
        app.add_middleware(BasePathMiddleware, base_path=resolved_base_path)

    install_stream_event_schemas(app)
    register_component_models(app, SESSION_CREATE_BODY_MODELS)
    return app


class _SPAStaticFiles(StaticFiles):
    """``StaticFiles`` with an SPA history fallback.

    React Router's client-side routes (e.g. ``/c/abc123``) need to
    survive a browser refresh — landing on them directly should return
    the SPA shell, which then boots and resolves the route on the
    client. Plain ``StaticFiles(html=True)`` only serves ``index.html``
    for the literal root and directory paths, so a refresh on
    ``/c/abc`` would 404.

    The fallback is gated by an API-prefix and extension check: unmatched
    ``/v1`` / ``/api`` / ``/auth`` / ``/health`` paths return a JSON 404,
    and a path with a file extension (``.js``, ``.css``, ``.png``,
    ``.woff2``, …) returns the static 404 verbatim. Other extensionless
    paths fall back to ``index.html``.

    The HTML shell is rebased for the deployment ``base_path`` once at
    startup (see :func:`_rewrite_web_ui_index`) and served from memory with
    a content ``etag`` so ``If-None-Match`` revalidation still yields ``304``.
    """

    def __init__(self, *args: Any, base_path: str = "", **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._index_html: bytes | None = None
        self._index_etag: str | None = None
        index_file = Path(self.directory) / "index.html"  # type: ignore[arg-type]
        if index_file.is_file():
            html = _rewrite_web_ui_index(index_file.read_text(encoding="utf-8"), base_path)
            self._index_html = html.encode("utf-8")
            self._index_etag = f'"{hashlib.md5(self._index_html).hexdigest()}"'

    def _shell_response(self, scope: Scope) -> Response:
        """Serve the rebased HTML shell from memory, honoring ``If-None-Match``."""
        assert self._index_html is not None
        if_none_match = next(
            (v.decode("latin-1") for k, v in scope.get("headers", []) if k == b"if-none-match"),
            None,
        )
        headers = {"etag": self._index_etag} if self._index_etag else {}
        if self._index_etag is not None and if_none_match == self._index_etag:
            return Response(status_code=304, headers=headers)
        return Response(self._index_html, media_type="text/html", headers=headers)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # The mount is at "/" so it catches *every* unmatched path —
        # including WebSocket upgrades, which Starlette's StaticFiles
        # asserts against (raises ``AssertionError`` mid-handshake). A
        # WS request landing here means no router matched it (e.g. a
        # client targeting an endpoint that doesn't exist on this build
        # of the server). Reject cleanly with code 1011 instead of
        # crashing the ASGI worker.
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1011, "reason": "no such endpoint"})
            return
        await super().__call__(scope, receive, send)

    async def get_response(self, path: str, scope: Scope) -> Response:
        served_path = path
        # The HTML shell (root, directory, or SPA history fallback) is served
        # from the rebased in-memory copy rather than the file on disk, so
        # asset refs and the injected base-path global reflect `base_path`.
        if self._index_html is not None and path in ("", ".", "index.html"):
            return _apply_web_ui_cache_headers(self._shell_response(scope), "index.html")
        try:
            response = await super().get_response(path, scope)
        except StarletteHTTPException as exc:
            # StaticFiles only serves GET/HEAD, so it answers every other
            # method with 405, which reads as "this endpoint exists, wrong
            # method" and sends a client pointed at the wrong base URL
            # hunting a server bug instead. Nothing reaching this catch-all
            # exists, and a non-GET is never an SPA navigation, so answer
            # 404 whatever the path looks like.
            if exc.status_code == 405 or (
                exc.status_code == 404 and _is_web_ui_api_fallback_path(path)
            ):
                return JSONResponse(
                    status_code=404,
                    content={
                        "error": {
                            "code": ErrorCode.NOT_FOUND,
                            "message": "Not found",
                        }
                    },
                )
            if exc.status_code == 404 and "." not in path.rsplit("/", 1)[-1]:
                served_path = "index.html"
                response = (
                    self._shell_response(scope)
                    if self._index_html is not None
                    else await super().get_response("index.html", scope)
                )
            else:
                raise
        return _apply_web_ui_cache_headers(response, served_path)


def _is_web_ui_api_fallback_path(path: str) -> bool:
    """
    Return whether an unmatched static path belongs to the API namespace.

    The web UI is mounted at ``/`` and receives every unmatched request after
    the routers. Without this guard, an unknown API route such as
    ``/v1/sessions/x/codex_goal`` is served the SPA shell as ``200 text/html``,
    which makes browser clients fail with a JSON parse error instead of a
    route-level 404.

    :param path: Static mount-relative path, e.g. ``"v1/sessions/x"``.
    :returns: True for paths that should never fall back to ``index.html``.
    """
    # StaticFiles normalizes URL separators through os.path on Windows before
    # calling get_response, so the mount-relative path arrives as
    # ``v1\\sessions`` there. Normalize both forms before testing the prefix.
    first_segment = path.replace("\\", "/").lstrip("/").split("/", 1)[0]
    return first_segment in _WEB_UI_API_FALLBACK_PREFIXES


class _RangeAwareGZipMiddleware(GZipMiddleware):
    """
    Gzip middleware that leaves ranged static-file responses unencoded.

    HTTP range metadata is defined over the selected representation. If
    Starlette's generic gzip middleware compresses a ``206`` response,
    the ``Content-Range`` header still describes the unencoded file
    while the body bytes are gzip-encoded. The web UI only needs gzip
    for normal full-file static asset fetches, so requests carrying a
    ``Range`` header bypass compression entirely.

    :param app: Static-file ASGI app to wrap.
    :param minimum_size: Minimum response body size to compress, e.g.
        ``1024``.
    :param compresslevel: gzip compression level to pass through to
        Starlette.
    """

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """
        Compress ordinary static responses and pass range requests through.

        :param scope: ASGI request scope, e.g. type ``"http"``.
        :param receive: ASGI receive callable.
        :param send: ASGI send callable.
        :returns: None.
        """
        if scope["type"] == "http" and any(
            key.lower() == b"range" for key, _value in scope["headers"]
        ):
            await self.app(scope, receive, send)
            return
        await super().__call__(scope, receive, send)


def _apply_web_ui_cache_headers(response: Response, path: str) -> Response:
    """
    Apply browser cache policy for the bundled web UI static mount.

    The SPA shell must be revalidated so a deployment can point clients
    at new chunk names, while Vite emits content-hashed files under
    ``assets/`` that are safe to cache immutably. Other static files
    get a modest cache lifetime because they may not be fingerprinted.

    :param response: Response produced by Starlette's static-file
        handler.
    :param path: Static mount-relative path that was served, e.g.
        ``"assets/index-AbCd1234.js"`` or ``"index.html"`` for an
        SPA history fallback.
    :returns: The same response with ``Cache-Control`` set.
    """
    content_type = response.headers.get("content-type")
    media_type = content_type.partition(";")[0].lower() if content_type is not None else None
    if path.startswith("assets/"):
        response.headers["Cache-Control"] = _WEB_UI_ASSET_CACHE_CONTROL
    elif path == "sw.js":
        # Keep this exemption even after the tombstone worker is deleted in
        # 0.11.0: a cached ``sw.js`` must never shadow a service worker served at
        # this path later, or the stale script would win for up to an hour.
        response.headers["Cache-Control"] = _WEB_UI_HTML_CACHE_CONTROL
    elif media_type == "text/html" or path in {"", ".", "index.html"}:
        response.headers["Cache-Control"] = _WEB_UI_HTML_CACHE_CONTROL
    else:
        response.headers["Cache-Control"] = _WEB_UI_STATIC_CACHE_CONTROL
    return response
