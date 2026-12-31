"""Core session routes: create, list, get, update, fork."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import dataclasses
import json
import math
import re
import secrets
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Mapping, Sequence
from contextlib import asynccontextmanager
from functools import partial
from itertools import batched
from typing import TYPE_CHECKING, Annotated, Any, Literal, cast

import httpx
from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    HTTPException,
    Query,
    Request,
    WebSocket,
    WebSocketDisconnect,
    WebSocketException,
    status,
)
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field, StrictInt, ValidationError
from starlette.datastructures import UploadFile as StarletteUploadFile
from starlette.requests import HTTPConnection

from omnigent._wrapper_labels import (
    ANTIGRAVITY_NATIVE_SUBAGENT_WRAPPER_VALUE,
    ANTIGRAVITY_NATIVE_WRAPPER_VALUE,
)
from omnigent.calling_defaults import load_master
from omnigent.child_checkin import CHECKIN_LABEL_PREFIX
from omnigent.codex_approval_modes import (
    CODEX_NATIVE_PERMISSION_VALUES,
    codex_permission_application_receipt,
    codex_permission_observation_from_payload,
    decode_codex_permission_observation,
)
from omnigent.db.db_models import current_workspace_id
from omnigent.db.utils import (
    generate_agent_id,
    generate_conversation_id,
    generate_file_id,
    rollback_shared_reads,
    shared_read_scope,
)
from omnigent.db.workspace_cache import WorkspaceScopedCache
from omnigent.debug_logging import (
    add_audit_attrs,
    debug_event,
    set_current_runner_id,
    set_current_user_id,
)
from omnigent.entities import (
    Agent,
    CommentsFingerprint,
    Conversation,
    ConversationItem,
    PagedList,
    ScheduledTask,
    StoredFile,
    synthesize_conversation_title,
)
from omnigent.entities.conversation import MessageData, PeerInputOrigin
from omnigent.entities.permission import SessionPermission
from omnigent.errors import (
    ErrorCategory,
    ErrorCode,
    ErrorImpact,
    ErrorPhase,
    OmnigentError,
    WrongReplicaError,
)
from omnigent.harnesses.antigravity_native.bridge import (
    AGY_DEFAULT_PERMISSION_TIER,
    AGY_PERMISSION_TIER_LABEL_KEY,
    AGY_SWITCH_STEP_TIMEOUT_S,
    resolve_agy_permission_tier,
)
from omnigent.harnesses.antigravity_native.launch import AGY_RUNNER_INIT_TIMEOUT_S
from omnigent.harnesses.codex_native.side_chat import EFFORT_RESET_LABEL, is_side_chat_child
from omnigent.harnesses.codex_native.timeouts import (
    SETTINGS_FORWARD_TIMEOUT_SECONDS as _CODEX_SETTINGS_FORWARD_TIMEOUT_S,
)
from omnigent.inner._subprocess_lifecycle import (
    await_cleanup_task,
    await_joined,
    to_thread_joined,
)
from omnigent.member_snapshot import MEMBER_LABEL_PREFIX, launched_from_library_agent
from omnigent.models.model_metadata import concrete_reported_model
from omnigent.models.model_override import validate_model_override
from omnigent.native._native_supersession import supersession_notice_text
from omnigent.native.native_coding_agents import native_coding_agent_for_wrapper_label
from omnigent.native.permission_modes import APPROVAL_SKIPPING_PERMISSION_MODES
from omnigent.runner.identity import (
    ORCHESTRATION_SOURCE_HEADER,
    RUNNER_TUNNEL_TOKEN_HEADER,
)
from omnigent.runner.routing import RunnerRouter, routing_host_id, routing_host_session
from omnigent.runner.session_init_protocol import build_runner_session_init_payload
from omnigent.runtime import (
    get_runner_client,
    pending_elicitations,
    user_session_stream,
)
from omnigent.runtime.agent_cache import AgentCache
from omnigent.runtime.policies.approval import _ELICITATION_MODE
from omnigent.sdk_permission_modes import (
    ACP_SESSION_ID_LABEL_KEY,
    ACP_SESSION_MODE_LABEL_KEY,
    ACP_SESSION_MODE_SELECTION_LABEL_KEY,
    CLAUDE_SDK_PERMISSION_MODE_LABEL_KEY,
    CODEX_SDK_APPROVAL_MODE_LABEL_KEY,
    CODEX_SDK_APPROVAL_MODES,
)
from omnigent.server import session_live_state, sound_alerts
from omnigent.server import session_pull_requests as server_prs
from omnigent.server._elicitation_registry import (
    _harness_elicitation_owners,
    _harness_elicitation_registry,
    _harness_parked_elicitations,
    _harness_pre_resolved_elicitations,
    _ParkedHarnessElicitation,
    _PreResolvedHarnessElicitation,
)
from omnigent.server.agent_session_scope import (
    agent_scope_enabled,
    require_session_scope,
    scope_session_create,
)
from omnigent.server.auth import (
    LEVEL_EDIT,
    LEVEL_MANAGE,
    LEVEL_OWNER,
    LEVEL_READ,
    RESERVED_USER_LOCAL,
    AuthProvider,
)
from omnigent.server.auto_rotation import AUTO_ROTATION_LABEL_KEYS, auto_rotation_for
from omnigent.server.background_session_titles import (
    BackgroundSessionTitleCoordinator,
    BackgroundTitleRequest,
)
from omnigent.server.bundles import agent_needs_own_copy, copy_agent_bundle, validate_agent_bundle
from omnigent.server.child_cap import (
    CHILD_CAP_LABEL_KEY,
    ChildCapLocks,
    child_cap_for,
    complete_child_write,
)
from omnigent.server.child_checkin import (
    ChildCheckinPatch,
    ChildFollowupAdd,
    add_checkin_followup_with_hint,
    patch_checkin_labels,
    remove_checkin_followup,
)
from omnigent.server.creation_logging import creation_metadata, creation_stage, session_created
from omnigent.server.failed_status_diagnostics import bound_runner_connection
from omnigent.server.feature_flags import Feature
from omnigent.server.host_load_queue import LABEL as HOST_LOAD_LABEL
from omnigent.server.host_load_queue import (
    HostLoadHold,
    create_presentation,
    decide_hold,
    require_start_allowed,
)
from omnigent.server.host_registry import HostLaunchResult, HostRegistry, RunnerExitReports
from omnigent.server.instruction_layers import session_instructions_text
from omnigent.server.openapi_request_bodies import SESSION_CREATE_OPENAPI_EXTRA
from omnigent.server.permissions import check_session_access, project_session_levels
from omnigent.server.proactive_agent import (
    finish_provisioning as finish_proactive_provisioning,
)
from omnigent.server.proactive_agent import reject_proactive_agent_id
from omnigent.server.proactive_agent import (
    start_provisioning as start_proactive_provisioning,
)
from omnigent.server.routes._agent_origin import is_agent_connection
from omnigent.server.routes._auth_helpers import SessionAccess
from omnigent.server.routes._auth_helpers import (
    get_permission_level as _get_permission_level,
)
from omnigent.server.routes._auth_helpers import (
    get_session_owner_id as _get_session_owner_id,
)
from omnigent.server.routes._auth_helpers import (
    get_session_owner_ids as _get_session_owner_ids,
)
from omnigent.server.routes._auth_helpers import (
    get_user_id as _get_user_id,
)
from omnigent.server.routes._auth_helpers import (
    is_session_owner as _is_session_owner,
)
from omnigent.server.routes._auth_helpers import (
    require_access as _require_access,
)
from omnigent.server.routes._auth_helpers import (
    require_access_and_level as _require_access_and_level,
)
from omnigent.server.routes._auth_helpers import (
    require_user as _require_user,
)
from omnigent.server.routes._content_type import (
    require_json_content_type,
    require_json_or_multipart_content_type,
)
from omnigent.server.routes._errors import (
    STALE_CURSOR_RESPONSE,
    agent_removed,
)
from omnigent.server.routes._errors import session_not_found as _session_not_found
from omnigent.server.routes._host_launch import _deployment_is_sharded, routed_slice_key
from omnigent.server.routes._member_placement import resolve_member_worktree_on_host
from omnigent.server.routes._origin import require_trusted_origin
from omnigent.server.routes._session_create_validation import (
    CLAUDE_NATIVE_LAUNCH_PERMISSION_MODES,
    IdentitySessionTaken,
)
from omnigent.server.routes._sessions.common import (
    _ARCHIVE_EXEMPT_SINCE_LABEL_KEY,
    _ARCHIVE_REASON_HOST_OFFLINE,
    _ARCHIVE_REASON_IDLE_AUTO_ARCHIVE,
    _ARCHIVE_REASON_LABEL_KEY,
    _ARCHIVED_BY_LABEL_KEY,
    _CLAUDE_NATIVE_PERMISSION_MODE_LABEL_KEY,
    _CLAUDE_NATIVE_PERMISSION_MODES,
    _CLAUDE_NATIVE_UI_LABEL_KEY,
    _CLAUDE_NATIVE_UI_LABEL_VALUE,
    _CLAUDE_NATIVE_WRAPPER_LABEL_KEY,
    _CLAUDE_NATIVE_WRAPPER_LABEL_VALUE,
    _CODEX_NATIVE_APPROVAL_MODE_LABEL_KEY,
    _CODEX_NATIVE_COLLABORATION_MODE_LABEL_KEY,
    _CODEX_NATIVE_COLLABORATION_MODES,
    _CODEX_NATIVE_WRAPPER_LABEL_VALUE,
    _DEVIN_NATIVE_WRAPPER_LABEL_VALUE,
    _EXTERNAL_CONVERSATION_ITEM_TYPE,
    _FORK_HISTORY_NATIVE_HARNESSES,
    _RUNNER_SESSION_INIT_TIMEOUT_S,
    _SUBAGENT_ACTIVITY_UNVERIFIED_LABEL_KEY,
    PI_SETTINGS_DEFERRED_LABEL,
    _acp_effort_options_cache,
    _logger,
    _model_catalog_attempt_at,
    _model_options_cache,
    _model_options_inflight,
    get_server_runner_router,
    set_server_runner_router,
)
from omnigent.server.routes._sessions.helpers import (
    _TUI_INJECT_FORWARD_TIMEOUT_S,
    SessionLiveness,
    _agent_carries_cursor_fork_history,
    _agent_carries_native_fork_history,
    _agent_forks_opencode_native_session,
    _announce_session_added,
    _apply_liveness_to_items,
    _apply_pending_approval_attention,
    _authorize_bundled_parent_and_inherit_runner,
    _child_pending_elicitations_by_parent,
    _codex_plan_mode_enabled,
    _create_session_worktree,
    _delete_stored_session_bundle_after_failure,
    _discovery_key,
    _enforce_filesystem_attachment_policy,
    _forward_session_change_to_runner,
    _get_runner_client,
    _grant_default_public,
    _is_codex_native_subagent,
    _last_task_error_from_labels,
    _latest_assistant_tail,
    _latest_message_preview,
    _live_settings_change,
    _LiveSettingsChange,
    _log_runner_allocation,
    _managed_launch_handoffs,
    _member_hosts_from_library_agent,
    _member_snapshot_labels,
    _model_options_from_wire,
    _multipart_missing_detail,
    _native_coding_agent_for_agent,
    _native_coding_agent_for_session,
    _note_settings_write,
    _notify_runner_of_bundled_child,
    _owns_host_runner,
    _parse_session_create_metadata,
    _permission_level_from_grants,
    _persist_web_codex_permission_observation,
    _pin_claude_permission_launch_args,
    _place_project_session,
    _presentation_labels_for_agent,
    _prune_session_read_state,
    _publish_child_status_to_parent,
    _publish_codex_approval_mode,
    _publish_collaboration_mode,
    _publish_model_options,
    _publish_permission_mode,
    _publish_sandbox_status,
    _publish_session_superseded,
    _publish_speed_tier,
    _publish_terminal_pending,
    _reject_model_resolution_label_seed,
    _reject_reserved_cost_control_label_seed,
    _reject_server_reserved_label_seed,
    _remove_session_worktree_best_effort,
    _require_codex_approval_mode_forward,
    _require_collaboration_mode_forward,
    _require_cost_control_label_authority,
    _require_permission_mode_forward,
    _resolve_harness,
    _resolve_llm_model,
    _runner_supports_side_chat_settings,
    _RunnerForwardResult,
    _same_provider_family,
    _scope_muted_label_seed,
    _session_status_cache,
    _session_status_from_cache,
    _set_read_state,
    _stamp_antigravity_permission_tier,
    _start_managed_launch_task,
    _stop_superseded_loops,
    _strip_succession_operation_labels,
    _surface_model_change_forward_failure,
    _title_content_from_item,
    _validate_session_workspace,
    _validate_terminal_launch_args,
    _validated_cost_control_mode_override,
    _validated_subagent_routing_override,
    effective_host_id,
    reconcile_orphaned_running_status,
)
from omnigent.server.routes._sessions.orchestration import (
    HOST_OFFLINE_HOLD_S,
    SeededChoice,
    _best_effort_stop,
    _build_session_list_item,
    _build_session_response,
    _cancel_pending_archive_stop,
    _create_session_from_bundle,
    _create_session_from_existing_agent,
    _ensure_native_terminal_ready,
    _ensure_runner_relay_ready,
    _ensure_runner_session_initialized,
    _get_session_snapshot,
    _host_row_offline,
    _is_native_terminal_session,
    _labels_for_viewer,
    _mark_session_moving,
    _persist_external_conversation_item,
    _persist_model_change_note,
    _persist_unlisted_model_notice,
    _publish_runner_recovered_status,
    _read_session_snapshot_inputs,
    _retry_host_admission_lease,
    _run_managed_launch,
    _session_agent_template_id,
    _session_is_moving,
    _session_is_starting,
    _settle_orphaned_running_rows,
    _spawn_archive_fence,
    _spawn_archive_stop,
    _spawn_archive_unfence,
    _validate_session_model_selection,
    ensure_runner_connected,
)
from omnigent.server.routes.scheduled_task_permissions import request_from_agent
from omnigent.server.runner_session_init import (
    runner_archive_states_for_conversation,
)
from omnigent.server.sandbox_profile_launch import prepare_profile, record_profile
from omnigent.server.schemas import (
    AcpSessionSettingsReadback,
    ArchivedSessionFacetsResponse,
    AutomaticSessionRenameRequest,
    AutomaticSessionRenameResponse,
    AutoRotationPatch,
    CodexSessionSettingsReadback,
    CreatedSessionResponse,
    PaginatedList,
    PiSessionSettingsReadback,
    ProjectSessionCreateRequest,
    ReadStatePutRequest,
    ResetSessionModelOverrideRequest,
    ResetSessionModelOverrideResponse,
    SessionCreateInput,
    SessionCreateMetadata,
    SessionCreateRequest,
    SessionEventInput,
    SessionFamily,
    SessionForkRequest,
    SessionLabelsResponse,
    SessionList,
    SessionListItem,
    SessionManagedHostRequest,
    SessionProjectSummary,
    SessionPullRequestSummary,
    SessionResponse,
    SessionRewindAttachment,
    SessionRewindRequest,
    SessionRewindResponse,
    StoppedSessionList,
    SupersessionReason,
    UpdateSessionRequest,
)
from omnigent.server.session_instructions import with_session_instructions
from omnigent.server.session_journal import titled_for_workflow_run
from omnigent.server.session_open_rate import (
    CREATE_ORIGIN_AGENT,
    CREATE_ORIGIN_HEADER,
    admit_open,
)
from omnigent.server.session_orchestration import (
    require_archive_outside_source_lineage,
    require_named_source_private,
    require_orchestration_source,
)
from omnigent.server.session_reply_state import stored_reply_state
from omnigent.server.standing_approval import (
    STANDING_APPROVAL_ITEM_MAX_CHARS,
    STANDING_APPROVAL_MAX_KINDS,
)
from omnigent.session_default_modes import (
    SPEED_TIER_LABEL_KEY,
    SPEED_TIER_REQUESTED_LABEL_KEY,
    valid_speed_tier,
)
from omnigent.session_wait import (
    WAIT_LABEL_PREFIX,
    WAIT_META_KEY,
    WAIT_TEST_KEY,
    decode_wait_meta,
    decode_wait_state,
    encode_wait_meta,
    encode_wait_spec_labels,
    parse_wait_spec,
    validate_test_run,
)
from omnigent.stores import AgentStore, ConversationStore
from omnigent.stores.artifact_store import ArtifactStore
from omnigent.stores.comment_store import CommentStore
from omnigent.stores.conversation_store import (
    ARCHIVE_LOCK_LABEL_KEY,
    CODEX_NATIVE_PERMISSION_OBSERVATION_LABEL_KEY,
    CONTINUED_TO_LABEL_KEY,
    DELETION_CLAIM_STALE_AFTER_S,
    MUTED_LABEL_KEY,
    PINNED_LABEL_KEY,
    PROJECT_IDENTITY_LABEL_KEY,
    PROJECT_IDENTITY_PENDING_LABEL_KEY,
    PROJECT_LABEL_KEY,
    RUNNER_LIVENESS_TTL_S,
    SCHEDULED_TASK_ORIGIN_LABEL_KEY,
    SIDE_CHAT_LABEL_KEY,
    SIDE_CHAT_SOURCE_LABEL_KEY,
    ConversationNotFoundError,
    ConversationUpdateResult,
    _may_collate_to,
    muted_label_key,
    pinned_label_key,
    runner_seen_is_fresh,
    touched_label_key,
)
from omnigent.stores.conversation_store import (
    CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY as _CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY,
)
from omnigent.stores.file_store import FileStore
from omnigent.stores.host_store import host_is_live
from omnigent.stores.permission_store import PermissionStore, read_all_grants
from omnigent.stores.project_store import ProjectStore
from omnigent.stores.session_pull_request_store import SessionSummary
from omnigent.telemetry.surface import CLIENT_SURFACE_LABEL_KEY, resolve_session_surface
from omnigent.util.claude_launch_args import (
    claude_legacy_launch_prompt,
    without_claude_session_id_arg,
)
from omnigent.util.cost_plan import (
    reserved_cost_control_keys,
)
from omnigent.util.reasoning_effort import (
    CODEX_PERSISTENT_EFFORT,
    EFFORT_CLEAR_VALUES,
    EFFORT_SOURCE_LABEL_KEY,
    EFFORT_VALUES,
    EffortSource,
    codex_model_supports_effort,
    validate_effort,
    validate_effort_for_harness,
)
from omnigent.util.session_lifecycle import (
    is_session_closed,
    labels_with_closed_status,
)
from omnigent.util.uuid import normalize_uuid, uuid_to_bytes
from omnigent.version import VERSION

if TYPE_CHECKING:
    from omnigent.server.routes.sessions.routes_peer import PeerSend
    from omnigent.server.user_preferences_store import KeepWarmSettings

# Harnesses whose sessions offer ``/rewind``.
_REWIND_HARNESSES = frozenset({"claude-sdk", "claude-native"})

# An image a prompt carries inline rather than as a stored file.
_INLINE_IMAGE_URL = re.compile(r"^data:image/[\w.+-]+;base64,", re.IGNORECASE)
# A document a prompt carries inline as ``input_file.file_data``, e.g. a PDF.
_INLINE_FILE_DATA = re.compile(
    r"^data:[\w.+-]+/[\w.+-]+(;[\w.+-]+=[^;,]*)*;base64,", re.IGNORECASE
)

# Continues a claude-sdk session in a fresh session on ``/clear`` once the
# release callback has freed its client; returns the new session's id.
ClearSessionIntoFreshSession = Callable[
    [Request, Conversation, Callable[[], Awaitable[None]]], Awaitable[str]
]
# Creates a top-level session from a server-built body, as ``POST /v1/sessions`` does
# for a person's request: ``(request, user_id, body, *, identity_source=None)``.
PersonSessionCreate = Callable[..., Awaitable[SessionResponse]]
_SESSION_LIST_BATCH_SIZE = 1000
# Wider re-reads one session-list page may spend making room for dropped side
# chats. Past this a long run of side chats returns a short page with
# ``has_more``, and the client continues from ``last_id``.
_SIDE_CHAT_PAGE_REREADS = 3


def _project_levels(
    user_id: str | None,
    conversations: Sequence[Conversation],
    perms_by_conv: Mapping[str, list[SessionPermission]],
    user_is_admin: bool,
) -> dict[str, int]:
    """Levels list rows get through their projects, asked only for rows below MANAGE."""
    below = [
        conv
        for conv in conversations
        if conv.agent_id is not None
        and (
            _permission_level_from_grants(user_id, perms_by_conv.get(conv.id, []), user_is_admin)
            or 0
        )
        < LEVEL_MANAGE
    ]
    return project_session_levels(user_id, below)


def _update_skips_approval(body: UpdateSessionRequest) -> bool:
    """Whether a session edit asks for a mode or launch args that skip approval, or turns
    on Codex's sandbox bypass."""
    from omnigent.server.scheduled.fire import launch_args_skip_approval

    return (
        body.permission_mode in APPROVAL_SKIPPING_PERMISSION_MODES
        or body.approval_mode in APPROVAL_SKIPPING_PERMISSION_MODES
        or launch_args_skip_approval(body.terminal_launch_args or [])
        or (body.labels or {}).get(_CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY) == "1"
        or (body.labels or {}).get(_CLAUDE_NATIVE_PERMISSION_MODE_LABEL_KEY)
        in APPROVAL_SKIPPING_PERMISSION_MODES
    )


async def _validate_factory_role_edit(
    session_id: str,
    conversation_store: ConversationStore,
    body: UpdateSessionRequest,
    *,
    agent_store: AgentStore,
    agent_cache: AgentCache | None,
) -> None:
    """Validate a Factory role's permission or launch-argument edit.

    A role's session runs with the project owner's credentials, so it never switches to
    a mode that skips approval, even at the owner's request. The server sets the role
    label itself, so this reads only the session row, never a Factory table, and an
    ordinary session is unaffected.

    :raises OmnigentError: ``INVALID_INPUT`` for a role's session.
    """
    session = await asyncio.to_thread(conversation_store.get_conversation, session_id)
    from omnigent.factory.role_launch import role_requires_approval

    if session is not None and role_requires_approval(session.labels or {}):
        from omnigent.factory.role_launch import require_role_launch_flags, role_permission_args

        require_role_launch_flags(body.terminal_launch_args)
        if _update_skips_approval(body):
            raise OmnigentError(
                "A Factory role's session can't use a mode that skips approval",
                code=ErrorCode.INVALID_INPUT,
            )
        harness = _resolve_harness(session, agent_store=agent_store, agent_cache=agent_cache)
        if body.permission_mode is not None or body.approval_mode is not None:
            role_permission_args(harness, body.permission_mode or body.approval_mode)
        labels = body.labels or {}
        if _CLAUDE_NATIVE_PERMISSION_MODE_LABEL_KEY in labels:
            role_permission_args("claude-native", labels[_CLAUDE_NATIVE_PERMISSION_MODE_LABEL_KEY])
        if body.terminal_launch_args is not None:
            body.terminal_launch_args = role_permission_args(harness, None)


def _without_side_chats(conversations: list[Conversation]) -> list[Conversation]:
    """Drop side chats, which surface as Workspace-rail tabs rather than sidebar rows."""
    return [conv for conv in conversations if SIDE_CHAT_LABEL_KEY not in (conv.labels or {})]


def _list_page_without_side_chats(
    read_page: Callable[[int], PagedList[Conversation]], limit: int, *, allow_reread: bool
) -> PagedList[Conversation]:
    """
    Read up to ``limit`` sessions, re-reading a wider range when side chats crowd them out.

    Every read starts from the caller's cursor and the result is one read's rows and
    cursor, so rows changing between reads cannot duplicate or skip sessions, and no
    internal cursor can go stale.

    :param read_page: Reads the requested range with the given row limit.
    :param limit: Maximum number of visible sessions to return.
    :param allow_reread: Whether a short page may be re-read with a wider limit.
    :returns: The visible sessions and the store's cursor for them.
    """
    page = read_page(limit)
    visible = _without_side_chats(page.data)
    for _ in range(_SIDE_CHAT_PAGE_REREADS if allow_reread else 0):
        if not page.has_more or len(visible) >= limit:
            break
        # Room for exactly the side chats seen so far, so the wider read holds at
        # most ``limit`` visible rows unless rows changed in between.
        wider = read_page(limit + len(page.data) - len(visible))
        wider_visible = _without_side_chats(wider.data)
        if len(wider_visible) > limit:
            break
        page, visible = wider, wider_visible
    page.data = visible
    return page


async def _wake_runner_for_model_change(
    request: Request,
    conv: Conversation,
    conversation_store: ConversationStore,
    runner_router: RunnerRouter | None,
) -> Conversation:
    """Restore a sleeping native session before applying an explicit model pick."""
    require_start_allowed(conv)
    if await _get_runner_client(conv.id, runner_router) is not None:
        return conv
    runner_client, conv = await ensure_runner_connected(
        session_id=conv.id,
        conv=conv,
        app_state=request.app.state,
        conversation_store=conversation_store,
        runner_router=runner_router,
        raise_host_refusal=True,
        request=request,
    )
    if runner_client is None:
        raise OmnigentError(
            "Cannot switch models while the session host is offline. Reconnect the host and retry.",
            code=ErrorCode.RUNNER_UNAVAILABLE,
        )
    terminal_ready = await _ensure_runner_session_initialized(
        conv.id,
        conv,
        runner_client,
        conversation_store,
        initializer=getattr(request.app.state, "runner_session_initializer", None),
        suppress_recovery_turn=True,
        require_success=True,
    )
    # Initialization resolves the session's model and rewrites its resolution
    # labels, so re-read the row before reporting or acting on the stored state.
    refreshed = await asyncio.to_thread(conversation_store.get_conversation, conv.id)
    if refreshed is not None:
        conv = refreshed
    if not terminal_ready:
        outcome = await _ensure_native_terminal_ready(
            runner_client,
            conv.id,
            conv,
            persist_resource_event=False,
            runner_router=runner_router,
        )
        if outcome.error is not None:
            from omnigent.server.model_resolution import annotate_mapped_model_error

            raise OmnigentError(
                annotate_mapped_model_error(
                    outcome.error.message,
                    conv.labels,
                    conv.model_override,
                    code=outcome.error.code,
                ),
                code=ErrorCode.RUNNER_UNAVAILABLE,
            )
    await _ensure_runner_relay_ready(
        conv.id, conv.runner_id, runner_client, conversation_store, conversation=conv
    )
    return conv


_CODEX_SETTINGS_RESTORED_MESSAGE = (
    "The terminal did not apply the model and reasoning effort changes. "
    "The previous selections have been restored."
)


async def _resolve_patch_model_selection(
    request: Request,
    conversation: Conversation,
    requested: str | None,
    *,
    agent_store: AgentStore | None,
    agent_cache: AgentCache | None,
    conversation_store: ConversationStore,
    permission_store: PermissionStore | None,
) -> tuple[Any | None, str | None, str | None, str | None]:
    """Apply the owner's ``model.map`` once to a live model PATCH.

    A mapped pick is resolved against the same destination create uses (the
    session's saved inference snapshot, else the host catalog), with the same
    positive-evidence rule: a target the destination cannot offer or verify is
    refused naming ``A \u2192 B`` before any row changes, never silently
    substituted. An unmapped pick is returned untouched, so a session with no
    rules keeps the pre-mapping behaviour byte for byte.

    :param request: The PATCH request, whose app carries the stores.
    :param conversation: The session row being changed.
    :param requested: The validated pick, or ``None`` for a clear/reset.
    :param agent_store: Store resolving the session's harness.
    :param agent_cache: Cache loading the agent's parsed spec.
    :param conversation_store: Store read for the session's effective host.
    :param permission_store: Store used to find a shared session's owner.
    :returns: ``(resolution, harness, owner, host)``; the resolution is ``None``
        when no rule applies, and the host is where the evidence came from.
    :raises OmnigentError: ``INVALID_INPUT`` when a mapped target is missing
        or unverified on the destination.
    """
    preferences = getattr(request.app.state, "user_preferences_store", None)
    if requested is None or preferences is None:
        return None, None, None, None
    from omnigent.agent_controls import effective_controls
    from omnigent.server.model_resolution import resolution_context
    from omnigent.server.routes.sandbox_inference import (
        model_destination_catalog,
        model_destination_record,
    )
    from omnigent.server.session_collab import collab_owner_for

    harness = await asyncio.to_thread(
        _resolve_harness,
        conversation,
        agent_store=agent_store,
        agent_cache=agent_cache,
        preserve_acp_namespace=True,
    )
    if not harness:
        return None, None, None, None
    # The same owner the resume boundary uses (``resolve_session_model``), so a
    # rule that applied here applies there too and cannot disagree.
    owner = await asyncio.to_thread(
        collab_owner_for, conversation, conversation_store, permission_store
    )
    host = conversation.host_id or await asyncio.to_thread(
        effective_host_id, conversation_store, conversation
    )
    context = await resolution_context(
        host=host, owner=owner, preferences=preferences, catalogs=None
    )
    if (
        effective_controls(harness, context.controls, provider_groups=context.groups).map_model(
            requested
        )
        == requested
    ):
        return None, None, None, None

    catalog = await model_destination_catalog(
        request.app.state,
        snapshot=conversation.inference_snapshot,
        harness=harness,
        user_id=owner,
        host=host,
    )
    if (record := model_destination_record(catalog)) is not None:
        context.records = {harness: record}
    return context.resolve_required(harness, requested, "patch"), harness, owner, host


async def _require_archive_teardown_replica(
    request: Request,
    session_id: str,
    conversation_store: ConversationStore,
) -> None:
    """
    Reject an archive this replica cannot tear down, before the flag commits.

    Archive stops the session's host-launched runner over the host's tunnel,
    which only the replica holding that tunnel can reach. Committing the flag
    on any other replica hides the session while its runner keeps running and
    accepting turns, so a live host held elsewhere gets ``WRONG_REPLICA`` and
    the client re-addresses with the host's slice key.

    :param request: The PATCH request, for this replica's host registry/store.
    :param session_id: Session being archived, e.g. ``"conv_abc123"``.
    :param conversation_store: Store to read the session's host binding from.
    :raises WrongReplicaError: When the session's routing host is live on
        another replica of a sharded deployment.
    """
    if not _deployment_is_sharded():
        return
    host_registry = getattr(request.app.state, "host_registry", None)
    host_store = getattr(request.app.state, "host_store", None)
    if host_registry is None or host_store is None:
        return
    conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
    if conv is None or conv.runner_id is None:
        return
    # A sub-agent or side chat on its ancestor's runner inherits that ancestor's host.
    owner = await asyncio.to_thread(routing_host_session, conv, conversation_store)
    if owner is None or owner.host_id is None or owner.runner_id != conv.runner_id:
        return
    host_id = owner.host_id
    if host_registry.get(host_id) is not None:
        return
    host = await asyncio.to_thread(host_store.get_host, host_id)
    # An offline host has no runner to stop; archiving it here loses nothing.
    if host is not None and host_is_live(host):
        raise WrongReplicaError(
            "host is on another replica; retry with the host's slice key", host_id=host_id
        )


async def _require_archive_spares_source_runner(
    request: Request,
    session_id: str,
    conversation_store: ConversationStore,
) -> None:
    """
    Refuse an agent-tool archive whose teardown would stop the caller's runner.

    Archive stops a host runner the target owns. A caller on that runner, such
    as a sibling left on it after their parent was rebound, would stop mid-turn.
    A caller archiving itself is deferred until its turn ends, so it is allowed.

    :param request: The PATCH request; its orchestration-source header names the caller.
    :param session_id: Session being archived, e.g. ``"conv_abc123"``.
    :param conversation_store: Store to read both sessions' runner bindings from.
    :raises OmnigentError: ``FORBIDDEN`` when the caller shares a runner the target owns.
    """
    raw_source = request.headers.get(ORCHESTRATION_SOURCE_HEADER)
    if not raw_source:
        return
    source_id = normalize_uuid(raw_source)
    if not source_id or source_id == normalize_uuid(session_id):
        return
    target = await asyncio.to_thread(conversation_store.get_conversation, session_id)
    source = await asyncio.to_thread(conversation_store.get_conversation, source_id)
    if target is None or source is None or not source.runner_id:
        return
    if source.runner_id == target.runner_id and await _owns_host_runner(
        target, conversation_store
    ):
        raise OmnigentError(
            "An agent cannot archive a session that owns the runner it runs on",
            code=ErrorCode.FORBIDDEN,
        )


#: One shared forward budget, one rollback budget, then reply transport slack.
_AGY_PERMISSION_SWITCH_FORWARD_TIMEOUT_S = AGY_SWITCH_STEP_TIMEOUT_S * 2 + 5


def _runner_reply_field(body: str, key: str) -> object:
    """Return *key* from a runner's JSON reply, or ``None`` when it has none."""
    try:
        result = json.loads(body)
    except ValueError:
        return None
    return result.get(key) if isinstance(result, dict) else None


async def _switch_session_permission_tier(
    conversation: Conversation,
    conversation_store: ConversationStore,
    runner_router: Any,
    *,
    harness: str,
    target: str,
    expected_revision: int | None,
    controls_doc: dict[str, Any] | None = None,
    prefs_store: Any | None = None,
    owner_id: str | None = None,
) -> None:
    from omnigent.agent_controls import (
        AGY_STAMPED_SETTING_LABEL_KEY,
        PERMISSION_ENTRY_LABEL_KEY,
        agy_native_args_for_entry,
        decode_permission_entry_label,
        effective_controls,
        encode_agy_stamped_setting,
        encode_permission_entry_label,
    )
    from omnigent.harnesses.pi_native.bridge import PERMISSION_SWITCH_ACK_TIMEOUT_S
    from omnigent.permission_tiers import PERMISSION_TIERS, PermissionTier
    from omnigent.server.permission_tiers import (
        LIVE_PERMISSION_SWITCH_PREFIX,
        PERMISSION_CAPABILITY_LABEL_KEY,
        PERMISSION_CAPABILITY_VALUE,
        PERMISSION_STATE_LABEL_KEY,
        ConfirmedPermissionState,
        publish_permission_tier_state,
        read_permission_state,
        tier_label_key,
    )

    controls = effective_controls(harness, controls_doc)
    entry = controls.entry_for(target)
    if entry is None:
        if target not in PERMISSION_TIERS:
            raise OmnigentError("Invalid permission tier", code=ErrorCode.INVALID_INPUT)
        resolved_base_tier = target
        target_entry_label = ""
        target_entry_id: str | None = None
    else:
        if not entry.live_switch:
            raise OmnigentError(
                "This permission setting applies at session start only.",
                code=ErrorCode.INVALID_INPUT,
            )
        if entry.source == "composite":
            resolved_base_tier = entry.base or "accept-edits"
            target_entry_label = encode_permission_entry_label(entry)
            target_entry_id = entry.id
        else:
            resolved_base_tier = entry.id
            target_entry_label = ""
            target_entry_id = None
    if resolved_base_tier not in PERMISSION_TIERS:
        raise OmnigentError("Invalid permission tier", code=ErrorCode.INVALID_INPUT)
    session_id = conversation.id
    native_ag = harness == "antigravity-native"
    state = read_permission_state(conversation.labels, harness=harness)
    raw_state = conversation.labels.get(PERMISSION_STATE_LABEL_KEY)
    current_entry_binding = decode_permission_entry_label(
        conversation.labels.get(PERMISSION_ENTRY_LABEL_KEY)
    )
    current_entry_id = current_entry_binding["tier"] if current_entry_binding is not None else None
    current_entry_digest = (
        current_entry_binding["digest"] if current_entry_binding is not None else None
    )
    target_entry_digest = (
        entry.recipe_digest if entry is not None and entry.source == "composite" else None
    )
    if native_ag:
        state = ConfirmedPermissionState(
            resolve_agy_permission_tier(
                conversation.labels, conversation.terminal_launch_args or []
            ),
            state.revision,
            state.status,
            state.transaction_id,
        )
    if expected_revision != state.revision or state.status != "ready":
        raise OmnigentError(
            "Permission revision is stale or unconfirmed. Refresh the session.",
            code=ErrorCode.CONFLICT,
        )
    if (
        resolved_base_tier == state.tier
        and target_entry_id == current_entry_id
        and target_entry_digest == current_entry_digest
    ):
        return
    if raw_state is None:
        raw_state = await asyncio.to_thread(
            conversation_store.insert_label_if_absent,
            session_id,
            PERMISSION_STATE_LABEL_KEY,
            state.state_label(),
        )
        if raw_state != state.state_label():
            raise OmnigentError("Permission revision changed", code=ErrorCode.CONFLICT)

    extra_commit_updates: dict[str, str] = {}
    if native_ag:
        extra_commit_updates[PERMISSION_ENTRY_LABEL_KEY] = target_entry_label
        if entry is not None:
            extra_commit_updates[AGY_STAMPED_SETTING_LABEL_KEY] = encode_agy_stamped_setting(
                entry,
                base_tier=resolved_base_tier,
                launch_args=agy_native_args_for_entry(entry),
            )

    # Same underlying confirmed native tier on AG (e.g. accept-edits <-> omni-auto):
    # only skip runner apply when launch was already confirmed (raw_state present) and
    # the stamped mode matches the target entry's resolved mode.
    from omnigent.agent_controls import decode_agy_stamped_setting

    stamped_ag = decode_agy_stamped_setting(conversation.labels)
    stamped_ag_mode = stamped_ag.get("mode") if stamped_ag is not None else None
    same_confirmed_recipe = (
        raw_state is not None
        and resolved_base_tier == state.tier
        and (stamped_ag is None or entry is None or stamped_ag_mode == entry.mode)
    )
    if native_ag and same_confirmed_recipe:
        ready = ConfirmedPermissionState(
            cast(PermissionTier, resolved_base_tier), state.revision + 1, "ready"
        )
        swapped = await asyncio.to_thread(
            conversation_store.compare_and_set_label,
            session_id,
            PERMISSION_STATE_LABEL_KEY,
            raw_state,
            ready.state_label(),
            updates={
                tier_label_key(harness): resolved_base_tier,
                PERMISSION_CAPABILITY_LABEL_KEY: PERMISSION_CAPABILITY_VALUE,
                **extra_commit_updates,
            },
        )
        if not swapped:
            raise OmnigentError("Permission revision changed", code=ErrorCode.CONFLICT)
        publish_permission_tier_state(session_id, ready, permission_entry=target_entry_id or "")
        return

    transaction_id = LIVE_PERMISSION_SWITCH_PREFIX + uuid.uuid4().hex
    switching = ConfirmedPermissionState(state.tier, state.revision, "switching", transaction_id)
    blocked = ConfirmedPermissionState(state.tier, state.revision, "blocked", transaction_id)
    ready = ConfirmedPermissionState(
        cast(PermissionTier, resolved_base_tier), state.revision + 1, "ready"
    )
    switching_label = switching.state_label()

    async def finish(value: str, *, updates: dict[str, str] | None = None) -> bool:
        return await asyncio.to_thread(
            conversation_store.compare_and_set_label,
            session_id,
            PERMISSION_STATE_LABEL_KEY,
            switching_label,
            value,
            updates=updates,
        )

    async def forward(event_type: str) -> _RunnerForwardResult | None:
        return await _forward_session_change_to_runner(
            session_id,
            runner_router,
            {
                "type": event_type,
                "permission_mode" if native_ag else "permission_tier": resolved_base_tier,
                "expected_revision": state.revision,
                "revision": ready.revision,
                "transaction_id": transaction_id,
            },
            timeout_s=(
                _AGY_PERMISSION_SWITCH_FORWARD_TIMEOUT_S
                if native_ag
                else PERMISSION_SWITCH_ACK_TIMEOUT_S + 5
            ),
            conversation=conversation,
        )

    def confirmed(reply: _RunnerForwardResult | None, phase: str, revision: int) -> bool:
        if reply is None or reply.status_code != 200:
            return False
        applied_revision = _runner_reply_field(reply.body, "tier_revision")
        return (
            _runner_reply_field(reply.body, phase) is True
            and _runner_reply_field(reply.body, "transaction_id") == transaction_id
            and _runner_reply_field(reply.body, "permission_tier") == resolved_base_tier
            and type(applied_revision) is int
            and applied_revision == revision
            and _runner_reply_field(reply.body, "permission_tiers_capability")
            == PERMISSION_CAPABILITY_VALUE
        )

    begin = asyncio.create_task(
        asyncio.to_thread(
            conversation_store.compare_and_set_label,
            session_id,
            PERMISSION_STATE_LABEL_KEY,
            raw_state,
            switching_label,
        )
    )
    try:
        started = await asyncio.shield(begin)
    except asyncio.CancelledError:
        if await begin:
            await finish(raw_state)
        raise
    if not started:
        raise OmnigentError("Permission revision changed", code=ErrorCode.CONFLICT)
    try:
        publish_permission_tier_state(session_id, switching)
        response = await forward(
            "permission_mode_change" if native_ag else "permission_tier_prepare"
        )
        refusal = _runner_reply_field(response.body, "error") if response is not None else None
        if (
            response is not None
            and response.status_code == 409
            and refusal
            in (
                "session_busy",
                "session_cold",
                "permission_tier_stale",
            )
        ):
            if await finish(raw_state):
                publish_permission_tier_state(session_id, state)
            raise OmnigentError(
                "Start the session before switching permissions."
                if refusal == "session_cold"
                else "Session is busy or its permission revision changed. Refresh and try again.",
                code=ErrorCode.CONFLICT,
            )
        phase = "committed" if native_ag else "prepared"
        revision = ready.revision if native_ag else state.revision
        applied = confirmed(response, phase, revision)
        if applied and not native_ag:
            settled = await forward("permission_tier_commit")
            if settled is None:
                settled = await forward("permission_tier_commit")
            applied = confirmed(settled, "committed", ready.revision)
        if not applied:
            if (
                prefs_store is not None
                and owner_id
                and entry is not None
                and entry.source in {"custom", "composite"}
            ):
                await asyncio.to_thread(
                    prefs_store.record_agent_control_failure,
                    owner_id,
                    harness=harness,
                    entry_id=entry.id,
                    host=conversation.host_id or "host",
                    message="Runner did not confirm the live permission switch.",
                )
            raise OmnigentError(
                "The runner did not confirm the permission change. The previous selection is retained.",
                code=ErrorCode.RUNNER_UNAVAILABLE,
            )
        if not await finish(
            ready.state_label(),
            updates={
                tier_label_key(harness): resolved_base_tier,
                PERMISSION_CAPABILITY_LABEL_KEY: PERMISSION_CAPABILITY_VALUE,
                **extra_commit_updates,
            },
        ):
            raise OmnigentError("Permission revision changed", code=ErrorCode.CONFLICT)
        publish_permission_tier_state(session_id, ready, permission_entry=target_entry_id or "")
        if native_ag:
            launch_args = _stamp_antigravity_permission_tier(
                {}, conversation.terminal_launch_args, tier=resolved_base_tier
            )
            if launch_args != (conversation.terminal_launch_args or []):
                await asyncio.to_thread(
                    conversation_store.update_conversation,
                    session_id,
                    terminal_launch_args=launch_args,
                )
    finally:
        # A timeout or cancellation can hide an applied runner change.
        if await finish(blocked.state_label()):
            publish_permission_tier_state(session_id, blocked)
            if not native_ag:
                try:
                    await forward("permission_tier_block")
                except OmnigentError:
                    _logger.warning("Could not mark unconfirmed runner tier for %s", session_id)


def _native_model_change_confirmed(
    forward_result: _RunnerForwardResult | None,
    *,
    model_override: str | None,
    clear_model: bool,
    codex_native: bool,
    agy_native: bool,
    unconfirmed: bool,
    unsupported: str | None,
    forward_failed: bool,
) -> bool:
    """Whether a native live ``model_change`` forward genuinely confirmed applying a model.

    Excludes Antigravity (launch requests only), no-op clears, deferred/queued
    202/204 responses (such as Pi bridge enqueue or Claude busy-turn deferral),
    and unconfirmed/failed forwards.
    """
    if (
        agy_native
        or clear_model
        or not isinstance(model_override, str)
        or not model_override.strip()
        or unconfirmed
        or unsupported is not None
        or forward_failed
        or forward_result is None
        or not (200 <= forward_result.status_code < 300)
    ):
        return False
    if _runner_reply_field(forward_result.body, "deferred") is True:
        return False
    if (
        forward_result.model_applied
        or _runner_reply_field(forward_result.body, "model_applied") is True
    ):
        return True
    del codex_native
    return False


async def _restore_refused_settings(
    conversation_store: ConversationStore,
    session_id: str,
    *,
    previous: Conversation,
    attempted: Conversation,
    restore_model: bool,
    live_change: _LiveSettingsChange | None,
    began: int,
    saved: int,
    restore_effort: bool = True,
) -> None:
    """Undo a refused live change, keeping newer writes and restoring what it replaced."""
    from omnigent.server.routes.sessions.routes_events import (
        _raise_if_runner_re_tunnelled_to_another_replica,
    )

    # A runner that re-tunnelled is ordered by its new replica, which may have applied
    # a newer selection; re-address the request there instead of undoing it here.
    await _raise_if_runner_re_tunnelled_to_another_replica(
        session_id, attempted.runner_id, conversation_store
    )
    restore = {"reasoning_effort": restore_effort, "model_override": restore_model}
    replaced = {
        "reasoning_effort": previous.reasoning_effort,
        "model_override": previous.model_override,
    }
    if live_change is not None:
        for key, wanted in restore.items():
            if wanted:
                restore[key], replaced[key] = live_change.restore_target(
                    key, replaced[key], began=began, saved=saved
                )
    await asyncio.to_thread(
        conversation_store.restore_session_settings_if_matches,
        session_id,
        previous=dataclasses.replace(previous, **replaced),
        attempted=attempted,
        restore_effort=restore["reasoning_effort"],
        restore_model=restore["model_override"],
    )


def _codex_update_unconfirmed(result: _RunnerForwardResult) -> bool:
    """Return whether Codex timed out before confirming a settings update it may still apply."""
    return _runner_reply_field(result.body, "error") == "codex_native_settings_update_timeout"


class _RecentCursorUnsupported(OmnigentError):
    """Recent sessions are ordered by a label value, so a cursor cannot apply.

    Rejected as unprocessable (422) — this API books query-validation
    rejections as ``invalid_input`` on the schema path, while ``invalid_input``
    alone maps to 400.
    """

    @property
    def http_status(self) -> int:
        return 422


class SoundAlertClaimRequest(BaseModel):
    """Body of ``POST /v1/me/sound-alerts/claim``."""

    model_config = ConfigDict(extra="forbid")

    alert_id: str = Field(min_length=1, max_length=200)
    session_id: str = Field(min_length=1, max_length=200)
    level: Literal["done", "error", "needs_response"]


def _sound_alert_primary_device_id(app_state: Any, owner: str) -> str | None:
    """
    Read the account's primary sound-alert device, ``None`` on any gap.

    A malformed or absent preference must not break alert delivery, so a
    missing store / envelope / namespace / key, a non-string value, or a
    failed row read all resolve to ``None`` and the picker falls back to
    the most recently active connection.

    :param app_state: The FastAPI app state holding the preferences store.
    :param owner: User id the preferences belong to.
    :returns: The stored device id, or ``None``.
    """
    store = getattr(app_state, "user_preferences_store", None)
    if store is None:
        return None
    try:
        envelope = store.get(owner)
    except Exception:
        return None
    if not isinstance(envelope, dict):
        return None
    settings = envelope.get("settings")
    if not isinstance(settings, dict):
        return None
    namespace = settings.get("sound_alerts")
    if not isinstance(namespace, dict):
        return None
    value = namespace.get("primaryDeviceId")
    return value if isinstance(value, str) and value else None


class ChildCapPatch(BaseModel):
    """A session override; 'none' explicitly removes the owner's limit."""

    model_config = ConfigDict(extra="forbid")
    cap: Annotated[StrictInt, Field(gt=0)] | Literal["none"]


class StandingApprovalChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    op: Literal["revoke", "grant"]
    kinds: list[
        Annotated[str, Field(min_length=1, max_length=STANDING_APPROVAL_ITEM_MAX_CHARS)]
    ] = Field(max_length=STANDING_APPROVAL_MAX_KINDS)
    source: str | None = Field(default=None, max_length=256)


async def apply_session_archive_transition(
    request: Request,
    conv: Conversation,
    body: UpdateSessionRequest,
    conversation_store: ConversationStore,
    permission_store: PermissionStore | None,
    runner_router: RunnerRouter | None,
    *,
    expect_archived: bool | None = None,
    expect_revision: int | None = None,
    set_labels: dict[str, str] | None = None,
    remove_labels: list[str] | None = None,
    project_archive_batch: str | None = None,
    expected_binding: Conversation | None = None,
    move_to_project: str | None = None,
    expected_archive_family_id: str | None = None,
    family_pin_value: str | None = None,
    family_pin_user_id: str | None = None,
    **update_fields: Any,
) -> ConversationUpdateResult:
    """Apply an archive write and its runner lifecycle for session and project callers."""
    session_id = conv.id
    guard_archive_snapshot = expect_archived is None and body.archived is True
    if guard_archive_snapshot:
        expect_archived = conv.archived
        expect_revision = conv.archive_revision
    condition_kwargs: dict[str, Any] = {}
    if expect_archived is not None:
        condition_kwargs.update(expect_archived=expect_archived, expect_revision=expect_revision)
    if set_labels is not None:
        condition_kwargs["set_labels"] = set_labels
    if remove_labels is not None:
        condition_kwargs["remove_labels"] = remove_labels
    if project_archive_batch is not None:
        condition_kwargs["project_archive_batch"] = project_archive_batch
    if expected_binding is not None:
        condition_kwargs["expected_binding"] = expected_binding
    if move_to_project is not None or family_pin_value is not None:
        condition_kwargs["expected_archive_family_id"] = expected_archive_family_id
    if move_to_project is not None:
        condition_kwargs["move_to_project"] = move_to_project
    if family_pin_value is not None:
        condition_kwargs.update(
            family_pin_value=family_pin_value, family_pin_user_id=family_pin_user_id
        )
    close_on_archive = False
    archive_stop_when_idle = False
    interrupt_archive_turn = False
    if body.archived is True and not conv.archived:
        # Resolve the Host policy before the row mutation so the archive
        # transition and its close request commit atomically below.
        close_on_archive = True
        # A target with a parent or sub-sessions also defers the teardown:
        # its tree may be mid-turn (D5 / D4). Any retained child row
        # counts — the teardown walks the same genealogy.
        self_archive = (
            normalize_uuid(request.headers.get(ORCHESTRATION_SOURCE_HEADER)) == session_id
        )
        interrupt_archive_turn = not (self_archive or body.stop_when_idle)
        archive_stop_when_idle = (
            self_archive or body.stop_when_idle or conv.parent_conversation_id is not None
        )
        if not archive_stop_when_idle:
            try:
                children = (
                    await asyncio.to_thread(
                        conversation_store.list_child_conversation_ids_by_parent,
                        [session_id],
                    )
                ).get(session_id)
            except Exception:  # A failed lookup must not cut a running tree.
                archive_stop_when_idle = True
                _logger.warning(
                    "Could not list children of %s for the archive deferral; "
                    "deferring the teardown conservatively",
                    session_id,
                    exc_info=True,
                )
            else:
                archive_stop_when_idle = bool(children)
        if conv.host_id is not None:
            host_store = getattr(request.app.state, "host_store", None)
            if host_store is not None:
                try:
                    policy_host = await asyncio.to_thread(
                        host_store.get_host,
                        conv.host_id,
                    )
                except Exception:
                    _logger.warning(
                        "Could not load CLI retention policy for archived session %s; "
                        "using legacy close behavior",
                        session_id,
                        exc_info=True,
                    )
                else:
                    if policy_host is not None and policy_host.cli_retention_policy is not None:
                        close_on_archive = policy_host.cli_retention_policy.close_on_archive
    safe_archive_cleanup = False
    effective_mode = "never"
    archive_paths: list[str] | None = None
    if (
        body.archived is True
        and (not conv.archived or body.delete_worktree or body.worktree_archive_mode)
        and not body.keep_worktree
    ):
        from omnigent.server.user_preferences_store import (
            read_worktree_archive_preference_for_cleanup,
        )

        preferences_store = getattr(request.app.state, "user_preferences_store", None)
        archive_preference = await asyncio.to_thread(
            lambda: read_worktree_archive_preference_for_cleanup(
                preferences_store,
                _get_session_owner_id(session_id, permission_store) or RESERVED_USER_LOCAL,
            )
        )
        if archive_preference is not None:
            effective_mode = body.worktree_archive_mode or archive_preference["mode"]
            archive_paths = archive_preference["rebuildable_paths"]
            if effective_mode != "never":
                close_on_archive = True
                safe_archive_cleanup = True

    # Only a real archive transition carries the idle deferral; passing it
    # through the store keeps the label write in the same commit. Spread
    # conditionally so fakes with explicit signatures see only the kwargs
    # they define.
    archive_stop_when_idle_kwargs: dict[str, Any] = (
        {"archive_stop_when_idle": True} if archive_stop_when_idle else {}
    )
    delete_worktree_kwargs: dict[str, Any] = (
        {"delete_worktree": True} if safe_archive_cleanup else {}
    )
    archive_mode_kwargs: dict[str, Any] = (
        {
            "worktree_archive_mode": effective_mode,
            "override_keep_worktree": body.delete_worktree,
        }
        if safe_archive_cleanup
        else {}
    )
    keep_worktree_kwargs: dict[str, Any] = (
        {"keep_worktree": True}
        if body.keep_worktree or body.worktree_archive_mode == "never"
        else {}
    )
    update_result = await asyncio.to_thread(
        conversation_store.update_conversation_with_changes,
        session_id,
        **update_fields,
        archived=body.archived,
        close_cli_on_archive=close_on_archive,
        **archive_stop_when_idle_kwargs,
        **delete_worktree_kwargs,
        **archive_mode_kwargs,
        **keep_worktree_kwargs,
        **condition_kwargs,
    )
    if update_result is None:
        raise _session_not_found()
    archive_outcome = getattr(update_result, "archive_outcome", None)
    if guard_archive_snapshot and (
        archive_outcome == "conflict"
        or (
            archive_outcome == "already" and body.model_fields_set - {"archived", "stop_when_idle"}
        )
    ):
        raise OmnigentError(
            "The archive state changed. Reload and try again.",
            code=ErrorCode.CONFLICT,
        )
    if archive_outcome in {"already", "conflict"}:
        return update_result
    updated = update_result.conversation
    if body.archived is not None:
        from omnigent.server.turn_recovery import cancel_turn_recovery
        from omnigent.stores.conversation_store import archive_cascade_members

        for child_id in archive_cascade_members(updated if body.archived else conv):
            _publish_child_status_to_parent(child_id, None)
            if body.archived:
                await cancel_turn_recovery(conversation_store, child_id)
                _prune_session_read_state(child_id)
    # Archive / unarchive changes a child's rail membership, and an
    # archived child emits no further status edges — publish its fresh
    # summary to the parent's stream directly so the row moves without a
    # reload. Only a real transition is worth an event.
    if (
        body.archived is not None
        and bool(conv.archived) != bool(body.archived)
        and updated.parent_conversation_id is not None
    ):
        _publish_child_status_to_parent(session_id, None)
    # Archiving hides the session from the default view (and its unread
    # dot), so drop its per-user read-state to bound in-memory growth.
    # Only on archive→true; unarchiving leaves it pruned (reads as seen).
    if body.archived is True:
        from omnigent.server.turn_recovery import cancel_turn_recovery

        await cancel_turn_recovery(conversation_store, session_id)
        _prune_session_read_state(session_id)
        if (load_queue := getattr(request.app.state, "host_load_queue", None)) is not None:
            load_queue.cancel_session(session_id)
            if updated.parent_conversation_id is not None:
                from omnigent.runner.routing import routing_host_id

                child_host = await asyncio.to_thread(routing_host_id, updated, conversation_store)
                if child_host:
                    load_queue.notify_host(
                        request.app,
                        current_workspace_id(),
                        child_host,
                        reason="child_archived",
                    )
        if (
            pending_opens := getattr(request.app.state, "pending_session_opens", None)
        ) is not None:
            if hasattr(pending_opens, "cancel_for_sender"):
                await pending_opens.cancel_for_sender(
                    current_workspace_id(), session_id, updated.archive_revision
                )
        if (availability := getattr(request.app.state, "dispatch_availability", None)) is not None:
            ws = current_workspace_id()
            availability.cancel_parent(ws, session_id)
            if not conv.archived and updated.parent_conversation_id is not None:
                availability.notify_child_cap_slot_open(
                    request.app, ws, updated.parent_conversation_id
                )
        if (
            not conv.archived
            and (disc_coord := getattr(request.app.state, "discussion_coordinator", None))
            is not None
        ):
            await disc_coord.adjourn_for_starter_archive(session_id)
        if archive_stop_when_idle or interrupt_archive_turn:
            # Fence new turns even on hosts that keep the runner. External
            # archive also interrupts active work before the Undo grace.
            _spawn_archive_fence(
                session_id,
                updated.archive_revision,
                conversation_store,
                runner_router,
                interrupt_turn=interrupt_archive_turn,
            )
        # Defer the stop now that the flag is committed, so a request
        # rejected after this point can't leave a live runner on a session
        # that ends up archived. Detached, not awaited: the response must
        # not wait out the stop's per-runner timeouts (seconds against a
        # wedged or asleep runner). The teardown sleeps past the Undo
        # window, then re-reads the archived flag and skips if undone, so
        # undoing keeps the runner alive. Archive has no client-side stop,
        # so this also carries the host-runner teardown.
        if (
            close_on_archive
            and updated.archive_close_requested_revision == updated.archive_revision
        ):
            _spawn_archive_stop(
                session_id,
                conversation_store,
                runner_router,
                getattr(request.app.state, "host_registry", None),
                getattr(request.app.state, "archive_close_coordinator", None),
                delete_worktree=safe_archive_cleanup,
                archive_mode=effective_mode if safe_archive_cleanup else None,
                rebuildable_paths=archive_paths if safe_archive_cleanup else None,
                project_host_binding_store=getattr(
                    request.app.state, "project_host_binding_store", None
                ),
                host_store=getattr(request.app.state, "host_store", None),
                sandbox_config=getattr(request.app.state, "sandbox_config", None),
                host_session_recoverer=getattr(request.app.state, "host_session_recoverer", None),
            )
    elif body.archived is False:
        # Unarchive (including Undo, which re-PATCHes archived=false within
        # the pill's window): cancel a still-pending archive stop so the
        # runner is kept alive instead of torn down for a session the user
        # decided to keep. Same-replica fast path; the deferred stop's
        # archived-flag re-check covers a cross-replica Undo.
        _cancel_pending_archive_stop(session_id)
        if conv.archived:
            # The transition above deleted the idle-deferral marker in the
            # same commit; the revision bump already voided it.
            # Clear the runner-side archive fence for the newer revision.
            _spawn_archive_unfence(
                session_id,
                updated.archive_revision,
                conversation_store,
                runner_router,
            )
            # Unarchiving a keep-warm host-offline archive opts out of that
            # pass for the host's current offline spell: drop the provenance
            # and pin the host's last-seen stamp (a reconnect bumps it,
            # re-arming the pass).
            if updated.labels.get(_ARCHIVE_REASON_LABEL_KEY) == _ARCHIVE_REASON_HOST_OFFLINE:
                await asyncio.to_thread(
                    conversation_store.delete_label, session_id, _ARCHIVE_REASON_LABEL_KEY
                )
                await asyncio.to_thread(
                    conversation_store.delete_label, session_id, _ARCHIVED_BY_LABEL_KEY
                )
                exempt_host_id = await asyncio.to_thread(
                    effective_host_id, conversation_store, updated
                )
                host_store = getattr(request.app.state, "host_store", None)
                exempt_host = (
                    await asyncio.to_thread(host_store.get_host, exempt_host_id)
                    if exempt_host_id is not None and host_store is not None
                    else None
                )
                if exempt_host is not None:
                    await asyncio.to_thread(
                        conversation_store.set_labels,
                        session_id,
                        {_ARCHIVE_EXEMPT_SINCE_LABEL_KEY: str(exempt_host.updated_at)},
                    )
            # An idle auto-archive left its provenance behind; a restored row
            # must not keep reading as auto-archived. The transition above
            # already moved updated_at, so the row gets a fresh full window.
            if updated.labels.get(_ARCHIVE_REASON_LABEL_KEY) == _ARCHIVE_REASON_IDLE_AUTO_ARCHIVE:
                await asyncio.to_thread(
                    conversation_store.delete_label, session_id, _ARCHIVE_REASON_LABEL_KEY
                )
                await asyncio.to_thread(
                    conversation_store.delete_label, session_id, _ARCHIVED_BY_LABEL_KEY
                )
    return update_result


def _unsupported_model_detail(result: _RunnerForwardResult | None) -> str | None:
    """Return the runner's reason when the terminal has no way to select the requested model."""
    if result is None or _runner_reply_field(result.body, "error") != (
        "claude_native_model_unsupported"
    ):
        return None
    detail = _runner_reply_field(result.body, "detail")
    return detail if isinstance(detail, str) and detail else "This terminal cannot use that model."


async def _validate_deferred_acp_selection(
    request: Request,
    conversation: Conversation,
    conversation_store: ConversationStore,
    harness: str,
    changes: Mapping[str, Any],
    agent_store: AgentStore,
    agent_cache: AgentCache | None,
) -> None:
    """Check pending cold selections against the same host and ACP source."""
    model = changes.get("model")
    effort = changes.get("effort")
    if model is None and effort is None:
        return
    host_id = await asyncio.to_thread(effective_host_id, conversation_store, conversation)
    if not host_id:
        # Unbound sessions have no host catalog to sync; provider/spec validation already ran.
        return
    store = getattr(request.app.state, "host_model_catalog_cache_store", None)
    records = await asyncio.to_thread(store.list, [host_id]) if store else []
    catalog = next((row for row in records if row["harness"] == harness), None)
    rows = [
        row
        for row in (catalog or {}).get("models", [])
        if isinstance(row, dict)
        and not (
            isinstance(row.get("source"), dict) and row["source"].get("kind") == "agy-cli-preview"
        )
    ]
    if not rows:
        raise OmnigentError(
            "ACP options are unavailable. Sync the host's model catalog before selecting.",
            code=ErrorCode.RUNNER_UNAVAILABLE,
        )
    target = changes.get("model", conversation.model_override)
    if target is None and effort is not None:
        target = await asyncio.to_thread(
            _acp_saved_default_model, conversation, harness, agent_store, agent_cache
        )
    if target is None:
        raise OmnigentError(
            "Choose an explicit ACP model before setting its effort.", code=ErrorCode.INVALID_INPUT
        )
    row = next((row for row in rows if row.get("id") == target), None)
    if model is not None and (row is None or model == "__default__"):
        raise OmnigentError(f"ACP model {model!r} is unavailable.", code=ErrorCode.INVALID_INPUT)
    efforts = {
        choice
        for field in ("start_efforts", "efforts")
        if row is not None and isinstance(row.get(field), list)
        for choice in row[field]
        if isinstance(choice, str)
    }
    if effort is not None and effort not in efforts:
        raise OmnigentError(
            f"ACP effort {effort!r} is unavailable for the selected model.",
            code=ErrorCode.INVALID_INPUT,
        )


async def _validate_deferred_pi_selection(
    request: Request,
    conversation: Conversation,
    conversation_store: ConversationStore,
    changes: Mapping[str, Any],
    agent_store: AgentStore,
    agent_cache: AgentCache | None,
) -> list[str] | None:
    """Validate a cold Pi selection using the host's pre-launch catalog."""
    from omnigent.runtime.workflow import _find_spec_by_name
    from omnigent.server.routes._sessions.helpers import _load_agent_spec_for_session
    from omnigent.server.routes.sandbox_inference import configured_snapshot, inference_service

    model = changes.get("model")
    effort = changes.get("effort")
    if model is None and effort is None:
        return None
    binding = conversation.inference_snapshot
    configured = configured_snapshot(binding)
    target = changes.get("model", conversation.model_override)
    if binding is not None and configured:
        catalog = await inference_service(request).catalog(binding)
        rows = catalog["models"]
        target = target or catalog.get("default_model")
    else:
        host_id = await asyncio.to_thread(effective_host_id, conversation_store, conversation)
        store = getattr(request.app.state, "host_model_catalog_cache_store", None)
        records = await asyncio.to_thread(store.list, [host_id]) if store and host_id else []
        record = next((row for row in records if row["harness"] == "pi"), None)
        rows = (record or {}).get("models", [])
        if not rows and host_id is not None:
            from omnigent.server.routes._sessions.helpers import _host_model_options_via_registry

            rows = await _host_model_options_via_registry(host_id, "pi") or []
        if target is None:
            spec = await asyncio.to_thread(
                _load_agent_spec_for_session, conversation, agent_store, agent_cache=agent_cache
            )
            if spec is not None and conversation.sub_agent_name:
                spec = _find_spec_by_name(spec, conversation.sub_agent_name)
            target = spec.executor.model if spec is not None else None
    rows = [row for row in rows if isinstance(row, dict)]
    if not rows:
        raise OmnigentError(
            "Pi options are unavailable. Sync the host's model catalog before selecting.",
            code=ErrorCode.RUNNER_UNAVAILABLE,
        )
    matches = [row for row in rows if row.get("id") == target]
    if not matches and isinstance(target, str) and not configured:
        from omnigent.harnesses.pi_native.credentials import _split_pi_native_model_selection

        managed = _split_pi_native_model_selection(target)
        model_id = managed[1] if managed else target
        matches = [
            row
            for row in rows
            if row.get("id") == model_id or str(row.get("id", "")).partition("/")[2] == model_id
        ]
    elif target is None:
        matches = [row for row in rows if row.get("isDefault") is True]
        if not matches and len(rows) == 1:
            matches = rows
    if len(matches) != 1:
        raise OmnigentError(
            "Choose a Pi model available from a unique provider on this host.",
            code=ErrorCode.INVALID_INPUT,
        )
    advertised = matches[0].get("efforts")
    if advertised is None and isinstance(matches[0].get("supportedReasoningEfforts"), list):
        advertised = [
            option.get("reasoningEffort")
            for option in matches[0]["supportedReasoningEfforts"]
            if isinstance(option, dict)
        ]
    efforts = (
        [choice for choice in advertised if isinstance(choice, str)]
        if isinstance(advertised, list)
        else None
    )
    if effort is not None and (not isinstance(efforts, list) or effort not in efforts):
        raise OmnigentError(
            f"Pi effort {effort!r} is unavailable for the selected model.",
            code=ErrorCode.INVALID_INPUT,
        )
    return efforts


def _acp_saved_default_model(
    conversation: Conversation,
    harness: str,
    agent_store: AgentStore,
    agent_cache: AgentCache | None,
) -> str | None:
    from omnigent.models.model_catalog import _acp_launch_model
    from omnigent.runtime.workflow import _find_spec_by_name
    from omnigent.server.routes._sessions.helpers import _load_agent_spec_for_session
    from omnigent.server.routes.sandbox_inference import configured_snapshot

    if configured_snapshot(conversation.inference_snapshot):
        return (conversation.inference_snapshot or {}).get("catalog", {}).get("default_model")
    spec = _load_agent_spec_for_session(conversation, agent_store, agent_cache=agent_cache)
    if spec is not None and conversation.sub_agent_name:
        spec = _find_spec_by_name(spec, conversation.sub_agent_name)
    if spec is None:
        return None
    return _acp_launch_model(spec, harness=harness, include_host_agent=False)


@dataclasses.dataclass(frozen=True)
class _SessionBatchReads:
    """Per-batch enrichment reads behind one ``GET /sessions`` page."""

    conversations: list[Conversation]
    conv_ids: list[str]
    perms_by_conv: dict[str, list[SessionPermission]]
    agents_by_id: dict[str, Agent]
    agent_template_ids: dict[str, str]
    child_ids_by_parent: dict[str, list[str]]
    comments_fingerprints: dict[str, CommentsFingerprint]
    pull_request_summaries: dict[str, SessionSummary]
    cold_after_settings: dict[str, KeepWarmSettings | None] | None
    project_levels: dict[str, int] = dataclasses.field(default_factory=dict)


@dataclasses.dataclass(frozen=True)
class _SessionPageReads:
    """Store reads behind one ``GET /sessions`` page, taken in a single read burst."""

    page: PagedList[Conversation]
    page_boundary: dict[str, Any] | None = None
    family_info: dict[str, SessionFamily] = dataclasses.field(default_factory=dict)
    hidden_ids: set[str] = dataclasses.field(default_factory=set)
    user_is_admin: bool = False
    batches: list[_SessionBatchReads] = dataclasses.field(default_factory=list)


# Request work running on after its request was cancelled.
# custom-lint: disable-next=workspace-scoped-cache -- holds globally unique task objects
_unattended_work: set[asyncio.Task[Any]] = set()


def _forget_unattended(done: asyncio.Task[Any]) -> None:
    """Drop finished work, logging a failure no request is left to report."""
    _unattended_work.discard(done)
    if not done.cancelled() and (error := done.exception()) is not None:
        _logger.warning(
            "%s failed after its request was cancelled", done.get_name(), exc_info=error
        )


async def _finish_despite_cancellation[T](work: Coroutine[Any, Any, T], *, name: str) -> T:
    """Await *work*, letting it run to its end if the request is cancelled."""
    task = asyncio.create_task(work, name=name)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        # Work that failed just before the cancellation landed still needs its failure logged.
        _unattended_work.add(task)
        task.add_done_callback(_forget_unattended)
        raise


@dataclasses.dataclass
class _UnreturnedCreate:
    """The persisted session a failing create must undo, once one exists."""

    session_id: str | None = None
    # The session as its runner knows it, or None when it was created on no runner.
    runner_routing: Conversation | None = None
    remove_worktree: Callable[[], Awaitable[None]] | None = None
    # Whether the create set the session's terminal spin-up flag.
    terminal_pending: bool = False

    def persisted(
        self,
        session_id: str,
        runner_routing: Conversation | None,
        remove_worktree: Callable[[], Awaitable[None]] | None,
    ) -> None:
        """Record the new session; from here on a failing create undoes it."""
        self.session_id = session_id
        self.runner_routing = (
            runner_routing
            if runner_routing is not None and runner_routing.runner_id is not None
            else None
        )
        self.remove_worktree = remove_worktree

    def committed(self) -> None:
        """Disarm undo once an irreversible durable admission has committed."""
        self.session_id = None
        self.runner_routing = None
        self.remove_worktree = None
        self.terminal_pending = False


def register_core_routes(
    router: APIRouter,
    *,
    conversation_store: ConversationStore,
    agent_store: AgentStore,
    file_store: FileStore | None = None,
    artifact_store: ArtifactStore | None = None,
    runner_router: RunnerRouter | None = None,
    auth_provider: AuthProvider | None = None,
    permission_store: PermissionStore | None = None,
    agent_cache: AgentCache | None = None,
    liveness_lookup: Callable[[list[str]], dict[str, SessionLiveness]] | None = None,
    comment_store: CommentStore | None = None,
    runner_tunnel_tokens: frozenset[str] | None = None,
    runner_exit_reports: RunnerExitReports | None = None,
    host_registry: HostRegistry | None = None,
    project_store: ProjectStore | None = None,
    background_title_coordinator: BackgroundSessionTitleCoordinator | None = None,
    pull_request_refresher: server_prs.PullRequestRefresher | None = None,
    peer_send: PeerSend | None = None,
    register_session_create: Callable[[PersonSessionCreate], None] | None = None,
) -> ClearSessionIntoFreshSession:
    """Register the core session routes on router.

    :param register_session_create: Receives the JSON create, for server routes that
        start a session for the person making their request.
    :returns: The claude-sdk ``/clear`` rotation the events route calls.
    """

    model_refresh_at: WorkspaceScopedCache[str, float] = WorkspaceScopedCache()
    model_refresh_inflight: WorkspaceScopedCache[str, asyncio.Task[list[dict[str, Any]]]] = (
        WorkspaceScopedCache()
    )

    async def standing_approval_session(
        request: Request, session_id: str, level: int
    ) -> Conversation:
        user_id = _get_user_id(request, auth_provider)
        access = await _require_access_and_level(
            user_id, session_id, level, permission_store, conversation_store
        )
        conv = access.conversation or await asyncio.to_thread(
            conversation_store.get_conversation, session_id
        )
        if conv is None:
            raise _session_not_found()
        return conv

    @router.get("/sessions/{session_id}/standing-pass", include_in_schema=False)
    @router.get("/sessions/{session_id}/standing-approval", include_in_schema=False)
    async def get_standing_approval(request: Request, session_id: str) -> dict[str, Any]:
        from omnigent.server.standing_approval import standing_approval_line

        if request.url.path.endswith("/standing-pass"):
            _logger.info("legacy name used: /standing-pass")
        conv = await standing_approval_session(request, session_id, LEVEL_READ)
        service = request.app.state.standing_approval_service
        record = await asyncio.to_thread(service.resolve, conv)
        root = await asyncio.to_thread(service.root, conv)
        return {"root_id": root.id, "record": record, "line": standing_approval_line(record)}

    @router.post("/sessions/{session_id}/standing-pass", include_in_schema=False)
    @router.post("/sessions/{session_id}/standing-approval", include_in_schema=False)
    async def change_standing_approval(
        request: Request, session_id: str, body: StandingApprovalChange
    ) -> dict[str, Any]:
        from omnigent.server.standing_approval import approval_strings, consume_grant_approval

        if request.url.path.endswith("/standing-pass"):
            _logger.info("legacy name used: /standing-pass")
        conv = await standing_approval_session(request, session_id, LEVEL_EDIT)
        service = request.app.state.standing_approval_service
        await asyncio.to_thread(service.require_mutable_root, conv)
        try:
            kinds = approval_strings(body.kinds)
        except ValueError as exc:
            raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from exc
        source = body.source or ""
        if body.op == "grant":
            approval = consume_grant_approval(session_id, kinds)
            if approval is None:
                from uuid import uuid4

                from omnigent.server.routes._sessions.orchestration import (
                    _publish_and_wait_for_harness_elicitation,
                    _resolve_policy_ask_timeout_and_class,
                )
                from omnigent.server.schemas import ElicitationRequestParams

                approval = f"elicit_{uuid4().hex}"
                grant_params = ElicitationRequestParams(
                    message=f"Grant these standing approval kinds: {json.dumps(kinds)}. Approve?",
                    requestedSchema={},
                    policy_name="ask_on_standing_approval_grant",
                )
                grant_timeout_s, grant_timeout_policy = await asyncio.to_thread(
                    _resolve_policy_ask_timeout_and_class,
                    request,
                    session_id=session_id,
                    params=grant_params,
                    conversation_store=conversation_store,
                )
                verdict = await _publish_and_wait_for_harness_elicitation(
                    request,
                    session_id=session_id,
                    params=grant_params,
                    timeout_s=grant_timeout_s,
                    conversation_store=conversation_store,
                    elicitation_id=approval,
                    timeout_policy=grant_timeout_policy,
                )
                if verdict is None or verdict.action != "accept":
                    raise OmnigentError(
                        "Standing approval grant was not approved", code=ErrorCode.FORBIDDEN
                    )
            source = f"approval:{approval}"
        record = await asyncio.to_thread(service.change, conv, body.op, kinds, source)

        async def post(child_id: str, text: str) -> bool:
            child = await asyncio.to_thread(conversation_store.get_conversation, child_id)
            if (
                child is None
                or child.archived
                or _session_status_cache.get(child_id, child.live_status) != "running"
                or await _get_runner_client(child_id, runner_router, conversation=child) is None
            ):
                return False
            dispatcher = request.app.state.standing_approval_post_event
            await dispatcher(request, child_id, text)
            return True

        notices = await service.steer(session_id, record, post)
        from omnigent.runtime import session_stream
        from omnigent.server.schemas import SessionStandingApprovalEvent

        for changed_id in [session_id, *notices]:
            session_stream.publish(
                changed_id,
                SessionStandingApprovalEvent(
                    type="session.standing_approval",
                    conversation_id=changed_id,
                    root_id=session_id,
                    record=record,
                ).model_dump(),
            )
        return {"root_id": session_id, "record": record, "notices": notices}

    async def auto_rotation_session(request: Request, session_id: str, level: int) -> Conversation:
        user_id = _get_user_id(request, auth_provider)
        access = await _require_access_and_level(
            user_id, session_id, level, permission_store, conversation_store
        )
        conv = access.conversation or await asyncio.to_thread(
            conversation_store.get_conversation, session_id
        )
        if conv is None:
            raise _session_not_found()
        return conv

    async def auto_rotation_status(request: Request, conv: Conversation) -> dict[str, Any]:
        resolved = await asyncio.to_thread(
            auto_rotation_for,
            conv,
            conversation_store,
            permission_store,
            getattr(request.app.state, "user_preferences_store", None),
        )
        return resolved.model_dump()

    @router.get("/sessions/{session_id}/auto-rotation", include_in_schema=False)
    async def get_auto_rotation(request: Request, session_id: str) -> dict[str, Any]:
        conv = await auto_rotation_session(request, session_id, LEVEL_READ)
        return await auto_rotation_status(request, conv)

    @router.patch("/sessions/{session_id}/auto-rotation", include_in_schema=False)
    async def patch_auto_rotation(request: Request, session_id: str) -> dict[str, Any]:
        conv = await auto_rotation_session(request, session_id, LEVEL_EDIT)
        try:
            body = AutoRotationPatch.model_validate(await request.json())
        except (ValueError, ValidationError) as exc:
            raise OmnigentError(
                "Invalid auto-rotation settings", code=ErrorCode.INVALID_INPUT
            ) from exc
        resolved = await auto_rotation_status(request, conv)
        if not resolved["eligible"]:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "not_eligible",
                    "message": "Auto-rotation applies only to top-level Claude Code, Codex, Pi and Antigravity sessions",
                },
            )
        from omnigent.stores.conversation_store import LabelGroupChange

        values = body.model_dump(exclude_unset=True)
        change = LabelGroupChange(
            {
                AUTO_ROTATION_LABEL_KEYS[key]: str(value)
                for key, value in values.items()
                if value != "default"
            },
            {AUTO_ROTATION_LABEL_KEYS[key] for key, value in values.items() if value == "default"},
        )
        await asyncio.to_thread(
            conversation_store.mutate_label_group,
            session_id,
            "omnigent.auto_rotation",
            lambda _labels: change,
        )
        conv = await auto_rotation_session(request, session_id, LEVEL_READ)
        return await auto_rotation_status(request, conv)

    @router.get("/sessions/{session_id}/child-cap", include_in_schema=False)
    async def get_child_cap(request: Request, session_id: str) -> dict[str, Any]:
        user_id = _get_user_id(request, auth_provider)
        access = await _require_access_and_level(
            user_id, session_id, LEVEL_READ, permission_store, conversation_store
        )
        conv = access.conversation or await asyncio.to_thread(
            conversation_store.get_conversation, session_id
        )
        if conv is None:
            raise _session_not_found()
        cap, source = await asyncio.to_thread(
            child_cap_for,
            conv,
            conversation_store,
            permission_store,
            getattr(request.app.state, "user_preferences_store", None),
            project_store,
        )
        open_children = await asyncio.to_thread(
            conversation_store.count_counted_children, session_id
        )
        return {"cap": cap, "source": source, "open_children": open_children}

    @router.patch("/sessions/{session_id}/child-cap", include_in_schema=False)
    async def patch_child_cap(
        request: Request, session_id: str, body: ChildCapPatch
    ) -> dict[str, Any]:
        user_id = _get_user_id(request, auth_provider)
        await _require_access_and_level(
            user_id, session_id, LEVEL_EDIT, permission_store, conversation_store
        )
        async with request.app.state.child_cap_locks.hold(session_id):
            await complete_child_write(
                asyncio.to_thread(
                    conversation_store.set_labels, session_id, {CHILD_CAP_LABEL_KEY: str(body.cap)}
                )
            )
            open_children = await asyncio.to_thread(
                conversation_store.count_counted_children, session_id
            )
        if (availability := getattr(request.app.state, "dispatch_availability", None)) is not None:
            if body.cap is None or (isinstance(body.cap, int) and body.cap > open_children):
                availability.notify_child_cap_slot_open(
                    request.app, current_workspace_id(), session_id
                )
        return {
            "cap": body.cap if isinstance(body.cap, int) else None,
            "source": "session",
            "open_children": open_children,
        }

    @router.post("/sessions/{session_id}/startup-hold/cancel", include_in_schema=False)
    async def cancel_startup_hold(request: Request, session_id: str) -> dict[str, Any]:
        user_id = _get_user_id(request, auth_provider)
        await _require_access_and_level(
            user_id, session_id, LEVEL_EDIT, permission_store, conversation_store
        )
        load_queue = getattr(request.app.state, "host_load_queue", None)
        if load_queue is None:
            return {"cancelled": False, "state": "none"}
        result = await load_queue.cancel_hold(session_id, app=request.app)
        if result.get("cancelled"):
            _publish_child_status_to_parent(session_id, None)
        return result

    async def checkin_session(request: Request, session_id: str, level: int) -> Conversation:
        user_id = _get_user_id(request, auth_provider)
        access = await _require_access_and_level(
            user_id, session_id, level, permission_store, conversation_store
        )
        conv = access.conversation or await asyncio.to_thread(
            conversation_store.get_conversation, session_id
        )
        if conv is None:
            raise _session_not_found()
        return conv

    @router.get("/sessions/{session_id}/child-checkin", include_in_schema=False)
    async def get_child_checkin(request: Request, session_id: str) -> dict[str, Any]:
        from omnigent.child_checkin import LAST_KEY
        from omnigent.server.child_checkin import checkin_followups
        from omnigent.server.child_idle import effective_checkin_policy
        from omnigent.server.session_collab import collab_owner_for
        from omnigent.server.user_preferences_store import read_child_idle_settings

        conv = await checkin_session(request, session_id, LEVEL_READ)
        owner = await asyncio.to_thread(
            collab_owner_for, conv, conversation_store, permission_store
        )
        prefs = getattr(request.app.state, "user_preferences_store", None)
        settings = await asyncio.to_thread(read_child_idle_settings, prefs, owner)
        policy = effective_checkin_policy(conv, settings)
        try:
            last = int(conv.labels[LAST_KEY])
            if last < 0:
                last = None
        except (KeyError, ValueError):
            last = None
        cap, _source = await asyncio.to_thread(
            child_cap_for, conv, conversation_store, permission_store, prefs, project_store
        )
        return {
            "min_gap_seconds": policy.min_gap_s,
            "coverage": policy.coverage,
            "instructions_source": policy.instructions_source,
            "source": policy.min_gap_source,
            "coverage_source": policy.coverage_source,
            "delivery": "on" if settings.enabled else "off",
            "last_delivery": last,
            "next_allowed": last + policy.min_gap_s if last is not None else None,
            "follow_ups": [
                {
                    "id": item.id,
                    "due": item.due,
                    "text": item.text,
                    "delivery_uncertain": item.uncertain,
                }
                for item in sorted(
                    checkin_followups(conv.labels).values(), key=lambda item: (item.due, item.id)
                )
            ],
            "cap": cap,
            "open_children": await asyncio.to_thread(
                conversation_store.count_counted_children, session_id
            ),
        }

    @router.patch("/sessions/{session_id}/child-checkin", include_in_schema=False)
    async def patch_child_checkin(
        request: Request, session_id: str, body: ChildCheckinPatch
    ) -> dict[str, str]:
        await checkin_session(request, session_id, LEVEL_EDIT)
        try:
            await asyncio.to_thread(patch_checkin_labels, conversation_store, session_id, body)
        except ConversationNotFoundError as exc:
            raise _session_not_found() from exc
        return {"status": "updated"}

    @router.post(
        "/sessions/{session_id}/child-checkin/follow-ups", status_code=201, include_in_schema=False
    )
    async def add_child_checkin_followup(
        request: Request, session_id: str, body: ChildFollowupAdd
    ) -> dict[str, Any]:
        from omnigent.server.session_collab import collab_owner_for
        from omnigent.server.user_preferences_store import read_child_idle_settings

        conv = await checkin_session(request, session_id, LEVEL_EDIT)
        try:
            item, duplicate_id = await asyncio.to_thread(
                add_checkin_followup_with_hint,
                conversation_store,
                session_id,
                body,
                int(time.time()),
            )
        except ConversationNotFoundError as exc:
            raise _session_not_found() from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        owner = await asyncio.to_thread(
            collab_owner_for, conv, conversation_store, permission_store
        )
        settings = await asyncio.to_thread(
            read_child_idle_settings,
            getattr(request.app.state, "user_preferences_store", None),
            owner,
        )
        return {
            "id": item.id,
            "due": item.due,
            "delivery": "on" if settings.enabled else "off",
            **({"possible_duplicate_id": duplicate_id} if duplicate_id is not None else {}),
        }

    @router.delete(
        "/sessions/{session_id}/child-checkin/follow-ups/{fid}", include_in_schema=False
    )
    async def remove_child_checkin_followup(
        request: Request, session_id: str, fid: str
    ) -> dict[str, str]:
        await checkin_session(request, session_id, LEVEL_EDIT)
        try:
            await asyncio.to_thread(remove_checkin_followup, conversation_store, session_id, fid)
        except ConversationNotFoundError as exc:
            raise _session_not_found() from exc
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Follow-up not found") from exc
        return {"id": fid, "status": "removed"}

    @router.get("/sessions/{session_id}/wait", include_in_schema=False)
    async def get_session_wait(request: Request, session_id: str) -> dict[str, Any]:
        from omnigent.server.owner_wake import (
            TRN_VERIFY_PREFIX,
            decode_owner_wake_receipt,
            decode_trn_verify_receipt,
        )

        conv = await checkin_session(request, session_id, LEVEL_READ)
        meta = decode_wait_meta(conv.labels)
        state = decode_wait_state(conv.labels)
        result: dict[str, Any] = {
            "wait": dataclasses.asdict(meta) if meta else None,
            "state": dataclasses.asdict(state) if state else None,
        }
        owner_wake = decode_owner_wake_receipt(conv.labels)
        if owner_wake is not None:
            result["owner_wake"] = dataclasses.asdict(owner_wake)
        trn_rows = [
            dataclasses.asdict(dec)
            for key, raw in sorted(conv.labels.items())
            if key.startswith(TRN_VERIFY_PREFIX)
            and (dec := decode_trn_verify_receipt(raw)) is not None
        ]
        if trn_rows:
            result["test_run_verifications"] = trn_rows
        return result

    @router.delete("/sessions/{session_id}/wait", include_in_schema=False)
    async def clear_session_wait(request: Request, session_id: str) -> dict[str, bool]:
        from omnigent.stores.conversation_store import LabelGroupChange

        await checkin_session(request, session_id, LEVEL_EDIT)

        def remove_waits(current: dict[str, str]) -> LabelGroupChange:
            deletes = {key for key in current if key.startswith(WAIT_LABEL_PREFIX)}
            return LabelGroupChange({}, deletes)

        await complete_child_write(
            asyncio.to_thread(
                conversation_store.mutate_label_group,
                session_id,
                CHECKIN_LABEL_PREFIX,
                remove_waits,
            )
        )
        _publish_child_status_to_parent(session_id, None)
        return {"cleared": True}

    @router.put("/sessions/{session_id}/wait", include_in_schema=False)
    async def set_session_wait(request: Request, session_id: str) -> dict[str, Any]:
        from omnigent.server.routes._sessions.helpers import _has_runner_tunnel_authority

        conv = await checkin_session(request, session_id, LEVEL_EDIT)
        if conv.archived or is_session_closed(conv.labels, conv.title):
            raise HTTPException(
                status_code=409, detail="Session is archived or closed; clear its wait instead"
            )
        try:
            payload = await request.json()
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Wait body must be JSON") from exc
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="Wait body must be a JSON object")
        body = dict(payload)
        kind = body.get("kind")
        eff_host_id = await asyncio.to_thread(effective_host_id, conversation_store, conv)
        if kind != "manual" and not _has_runner_tunnel_authority(
            request, conv, runner_tunnel_tokens
        ):
            raise HTTPException(
                status_code=403,
                detail="Only the session runner may arm process, file or command waits",
            )
        if eff_host_id is not None:
            host_store_inst = getattr(request.app.state, "host_store", None)
            if host_store_inst is not None:
                host = await asyncio.to_thread(host_store_inst.get_host, eff_host_id)
                owner = await asyncio.to_thread(
                    _get_session_owner_id, session_id, permission_store
                )
                if host is None or (auth_provider is not None and host.user_id != owner):
                    raise HTTPException(
                        status_code=403, detail="Host is not owned by this session"
                    )
        now = int(time.time())
        # The server mints the wait id: a client-chosen id could alias another
        # observer's state record or a stale spec from a copied snapshot.
        body["id"] = uuid.uuid4().hex[:12]
        body["session_id"] = session_id
        body["host_id"] = eff_host_id
        body["created_at"] = now
        # Declare the fence this arming was authorized under. It is also stored
        # in the spec so a probe can prove it still observes the same session.
        body["cancel_gen"] = conv.cancel_generation
        body["archive_rev"] = conv.archive_revision
        body["declared_pos"] = conv.next_position
        body["declared_running_since"] = conv.labels.get(
            session_live_state.RUNNING_SINCE_LABEL_KEY
        )
        if "deadline_minutes" in body:
            minutes = body.pop("deadline_minutes")
            if type(minutes) is not int or not 1 <= minutes <= 10080:
                raise HTTPException(
                    status_code=400,
                    detail="deadline_minutes must be an integer between 1 and 10080",
                )
            body["deadline_at"] = now + minutes * 60
        try:
            test_run = validate_test_run(body.pop("test_run")) if "test_run" in body else None
            spec = parse_wait_spec(body)
            spec_labels = encode_wait_spec_labels(spec)
            if test_run:
                spec_labels[WAIT_TEST_KEY] = json.dumps([spec.id, *test_run], ensure_ascii=False)
            meta_json = encode_wait_meta(spec)
        except (ValueError, ValidationError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        armed = await complete_child_write(
            asyncio.to_thread(
                conversation_store.arm_wait_labels,
                session_id,
                {**spec_labels, WAIT_META_KEY: meta_json},
                expected_cancel_gen=conv.cancel_generation,
                expected_archive_rev=conv.archive_revision,
            )
        )
        if not armed:
            raise HTTPException(
                status_code=409,
                detail="Session was archived or superseded while arming the wait; retry",
            )

        if conv.parent_conversation_id:
            _publish_child_status_to_parent(session_id, None)
        probe_supported = spec.kind == "manual"
        if not probe_supported:
            if eff_host_id is not None:
                eff_host_registry = host_registry or getattr(
                    request.app.state, "host_registry", None
                )
                probe_supported = bool(
                    eff_host_registry is not None
                    and eff_host_registry.host_supports_wait_probe(eff_host_id)
                )
            else:
                probe_supported = conv.runner_id is None

        from omnigent.server.session_collab import collab_owner_for
        from omnigent.server.user_preferences_store import read_child_idle_settings

        prefs_store = getattr(request.app.state, "user_preferences_store", None)
        checkin_delivery = "off"
        parent_id = conv.parent_conversation_id
        if parent_id:
            parent = await asyncio.to_thread(conversation_store.get_conversation, parent_id)
            if parent is not None and not parent.archived:
                settings = await asyncio.to_thread(
                    read_child_idle_settings,
                    prefs_store,
                    await asyncio.to_thread(_get_session_owner_id, parent_id, permission_store)
                    or RESERVED_USER_LOCAL,
                )
                if settings.enabled:
                    checkin_delivery = "on"
        owner_settings = await asyncio.to_thread(
            read_child_idle_settings,
            prefs_store,
            await asyncio.to_thread(collab_owner_for, conv, conversation_store, permission_store),
        )
        sweeper = getattr(request.app.state, "child_idle", None)
        owner_resume_enabled = bool(
            sweeper is not None
            and getattr(sweeper, "_wake_wait_owner", None) is not None
            and owner_settings.wait_owner_resume_enabled
        )
        quiet_turn_recommended = (checkin_delivery == "on" or owner_resume_enabled) and (
            probe_supported or spec.kind == "manual"
        )
        if (
            sweeper is not None
            and owner_resume_enabled
            and (probe_supported or spec.kind == "manual")
        ):
            sweeper.nudge()
        meta = decode_wait_meta(meta_json)
        return {
            "id": spec.id,
            "armed": True,
            "kind": spec.kind,
            "probe_supported": probe_supported,
            "quiet_turn_recommended": quiet_turn_recommended,
            "checkin_delivery": checkin_delivery,
            "wait": dataclasses.asdict(meta) if meta else None,
        }

    @router.get("/sessions/{session_id}/model-options")
    async def refresh_session_model_options(
        request: Request,
        session_id: str,
        refresh: Literal["auto", "force"] | None = None,
    ) -> dict[str, list[dict[str, Any]]]:
        user_id = _get_user_id(request, auth_provider)
        await _require_access(
            user_id, session_id, LEVEL_READ, permission_store, conversation_store
        )
        conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
        if conv is None:
            raise _session_not_found()
        from omnigent.server.routes._session_create_validation import session_acp_harness
        from omnigent.server.routes._sessions import orchestration as catalog_routes
        from omnigent.server.routes._sessions.common import (
            _bind_model_catalog,
            _model_catalog_error,
            _model_catalog_fetched_at,
            _model_catalog_scope,
        )
        from omnigent.server.routes._sessions.helpers import _cached_codex_sdk_model_options

        catalog_host_id = await asyncio.to_thread(effective_host_id, conversation_store, conv)
        catalog_harness = _resolve_harness(conv, agent_store=agent_store, agent_cache=agent_cache)
        from omnigent.harness_aliases import canonicalize_harness

        catalog_harness = canonicalize_harness(catalog_harness)
        pi_rpc = catalog_harness == "pi"
        _bind_model_catalog(
            session_id,
            (
                catalog_host_id,
                conv.labels.get(_CLAUDE_NATIVE_WRAPPER_LABEL_KEY) or catalog_harness,
                conv.agent_id,
                conv.sub_agent_name,
                repr(conv.inference_snapshot),
            ),
        )
        catalog_scope = _model_catalog_scope.get(session_id)

        acp_harness = await asyncio.to_thread(session_acp_harness, conv, agent_store, agent_cache)

        async def visible_models(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
            from omnigent.server.routes.sandbox_inference import (
                configured_snapshot,
                inference_service,
            )

            if (
                pi_rpc
                and conv.inference_snapshot is not None
                and configured_snapshot(conv.inference_snapshot)
            ):
                catalog = await inference_service(request).catalog(conv.inference_snapshot)
                return catalog_routes._pi_options_for_inference_catalog(catalog["models"], rows)
            return rows

        cached = _model_options_cache.get(session_id)
        curated = (
            await catalog_routes._load_acp_model_options(session_id, conv, agent_store)
            if acp_harness
            else []
        )
        if acp_harness:
            cached = catalog_routes._acp_model_options_with_effort(
                curated,
                catalog_routes._acp_effort_options_cache.get(session_id, []),
                advertised_only=acp_harness == "ag-acp",
            )
        if refresh is None or (
            refresh == "auto"
            and bool(cached)
            and time.monotonic() - model_refresh_at.get(session_id, 0) <= 300
        ):
            options = cached or await _cached_codex_sdk_model_options(
                request, conv, catalog_host_id, catalog_harness, catalog_scope
            )
            return {"models": await visible_models(options)}

        async def probe() -> list[dict[str, Any]]:
            wrapper = conv.labels.get(_CLAUDE_NATIVE_WRAPPER_LABEL_KEY)
            client = (
                await _get_runner_client(session_id, runner_router)
                if acp_harness or pi_rpc
                else None
            )
            if acp_harness == "ag-acp" and client is None:
                raise HTTPException(status_code=503, detail="AG ACP session runner unavailable")
            rows = None
            if wrapper is not None or client is not None:
                from omnigent.server.routes._sessions.common import (
                    _MODEL_OPTIONS_ENDPOINT_BY_WRAPPER,
                )

                legacy_endpoint = _MODEL_OPTIONS_ENDPOINT_BY_WRAPPER.get(wrapper or "")
                if legacy_endpoint is None and not (acp_harness or pi_rpc):
                    raise HTTPException(status_code=409, detail="session catalog is push-owned")
                client = await _get_runner_client(session_id, runner_router)
                if client is None:
                    raise HTTPException(status_code=503, detail="session runner unavailable")
                try:
                    response = await client.get(
                        f"/v1/sessions/{session_id}/model-options",
                        timeout=15.0 if pi_rpc else 10.0,
                    )
                    if response.status_code == 404 and legacy_endpoint:
                        response = await client.get(
                            f"/v1/sessions/{session_id}/{legacy_endpoint}", timeout=10.0
                        )
                    if response.status_code != 404 or not pi_rpc:
                        response.raise_for_status()
                        payload = response.json()
                        if payload.get("ready") is False:
                            raise HTTPException(
                                status_code=503, detail="session model options are not ready"
                            )
                        rows = payload.get("models")
                except (httpx.HTTPError, ValueError, AttributeError) as exc:
                    raise HTTPException(
                        status_code=502, detail="session model refresh failed"
                    ) from exc
            if pi_rpc and rows == [] and _model_catalog_scope.get(session_id) == catalog_scope:
                catalog_routes._clear_pi_model_observation(session_id)
            if (wrapper is None and client is None) or (pi_rpc and rows in (None, [])):
                from omnigent.harness_aliases import canonicalize_harness
                from omnigent.server.routes._sessions.common import get_server_host_registry
                from omnigent.server.routes.hosts import _proxy_model_options

                harness = acp_harness or canonicalize_harness(
                    _resolve_harness(conv, agent_store=agent_store, agent_cache=agent_cache)
                )
                registry = get_server_host_registry()
                catalog_host_id = await asyncio.to_thread(
                    effective_host_id, conversation_store, conv
                )
                connection = (
                    registry.get(catalog_host_id) if registry and catalog_host_id else None
                )
                if registry is None or connection is None or harness is None:
                    raise HTTPException(status_code=503, detail="session host unavailable")
                result = await _proxy_model_options(
                    host_registry=registry,
                    host_conn=connection,
                    harness=harness,
                    refresh=refresh,
                )
                if result.get("status") != "ok":
                    raise HTTPException(status_code=502, detail="session model refresh failed")
                rows = result.get("models")
            try:
                options = _model_options_from_wire(rows)
            except (ValueError, TypeError) as exc:
                raise HTTPException(
                    status_code=502, detail="invalid session model catalog"
                ) from exc
            if not options:
                raise HTTPException(status_code=502, detail="empty session model catalog")
            if _model_catalog_scope.get(session_id) != catalog_scope:
                raise HTTPException(
                    status_code=409, detail="session catalog source changed; retry"
                )
            if acp_harness:
                catalog_routes._acp_effort_options_cache[session_id] = options
                options = catalog_routes._acp_model_options_with_effort(
                    curated, options, advertised_only=acp_harness == "ag-acp"
                )
            else:
                _model_options_cache[session_id] = options
            model_refresh_at[session_id] = time.monotonic()
            _model_catalog_fetched_at[session_id] = time.time()
            _model_catalog_error.pop(session_id, None)
            _publish_model_options(session_id)
            return options

        task = model_refresh_inflight.get(session_id)
        if task is None or task.done():

            async def refresh_catalog() -> list[dict[str, Any]]:
                if not (acp_harness or pi_rpc):
                    return await probe()
                async with _live_settings_change(session_id).lock:
                    return await probe()

            task = asyncio.create_task(refresh_catalog())
            model_refresh_inflight[session_id] = task

            def clear_finished(finished: asyncio.Task[list[dict[str, Any]]]) -> None:
                if model_refresh_inflight.get(session_id) is finished:
                    model_refresh_inflight.pop(session_id, None)

            task.add_done_callback(clear_finished)
        try:
            return {"models": await visible_models(await asyncio.shield(task))}
        except HTTPException:
            if refresh == "auto" and not cached:
                fallback = await _cached_codex_sdk_model_options(
                    request, conv, catalog_host_id, catalog_harness, catalog_scope
                )
                if fallback:
                    return {"models": fallback}
            if _model_catalog_scope.get(session_id) == catalog_scope:
                _model_catalog_error[session_id] = "Model refresh failed; retry"
            raise

    @router.get("/sessions/{session_id}/worktree-status")
    async def worktree_status(
        session_id: str, request: Request, refresh: bool = False
    ) -> dict[str, Any]:
        """Return filename-only Git state for this session and its descendants."""
        from omnigent.host.frames import CAP_WORKTREE_ARCHIVE_CONTENT, CAP_WORKTREE_SAFE_ARCHIVE
        from omnigent.server.routes._host_worktree import (
            WORKTREE_ROOT_LABEL_KEY,
            WORKTREE_STATUS_CACHE_TTL_S,
            cached_worktrees_for_repo,
            recorded_worktree_root,
            worktree_root_fingerprint,
        )
        from omnigent.server.routes._sessions.helpers import _session_status_from_cache
        from omnigent.server.routes._sessions.orchestration import (
            _collect_descendant_conversation_ids,
        )
        from omnigent.server.routes._workspace_validation import _is_subpath_of
        from omnigent.server.user_preferences_store import read_worktree_archive_preference
        from omnigent.session_liveness import (
            KEEP_WARM_LABEL_KEY,
            MOVING_LIVENESS,
            derive_liveness,
            is_keep_warm_label_active,
        )
        from omnigent.stores.conversation_store import (
            ARCHIVE_KEEP_WORKTREE_LABEL_KEY,
            ARCHIVE_REMOVED_WORKTREE_LABEL_KEY,
        )
        from omnigent.worktree_archive import file_kind, worktree_state

        user_id = _require_user(request, auth_provider)
        await _require_access(
            user_id, session_id, LEVEL_READ, permission_store, conversation_store
        )
        root = await asyncio.to_thread(conversation_store.get_conversation, session_id)
        if root is None:
            raise _session_not_found()
        descendants = await _collect_descendant_conversation_ids(conversation_store, session_id)
        children = await asyncio.to_thread(conversation_store.get_conversations, descendants)
        rows = [root, *(children[child_id] for child_id in descendants if child_id in children)]
        # Sub-agent access delegates to the parent, so a row whose parent chain in
        # this same read reaches the root shares the root's access; a row moved
        # meanwhile (succession) is checked on its own.
        anchored = {session_id}
        for row in rows[1:]:
            if row.parent_conversation_id in anchored:
                anchored.add(row.id)
        row_ids = [row.id for row in rows]
        preferences_store = getattr(request.app.state, "user_preferences_store", None)
        shared_reads: dict[tuple[object, ...], asyncio.Future[Any]] = {}

        async def shared_read(
            key: tuple[object, ...], func: Callable[..., Any], *args: Any
        ) -> Any:
            # One worker-thread read per key per request, awaited by every row needing it.
            if key not in shared_reads:
                future = asyncio.ensure_future(asyncio.to_thread(func, *args))
                # Each waiter gets a failure; this keeps one nobody awaits any more quiet.
                future.add_done_callback(lambda done: done.cancelled() or done.exception())
                shared_reads[key] = future
            return await asyncio.shield(shared_reads[key])

        async def has_access(conv: Conversation, level: int) -> bool:
            if permission_store is None:
                return True
            target = session_id if conv.id in anchored else conv.id
            return await shared_read(
                ("access", target, level),
                check_session_access,
                user_id,
                target,
                level,
                permission_store,
                conversation_store,
                # A polled sub-agent may have moved since it was read: reload it.
                root if target == session_id and root.parent_conversation_id is None else None,
            )

        async def archive_preference(conv: Conversation) -> dict[str, Any]:
            owners = await shared_read(
                ("owners",), _get_session_owner_ids, row_ids, permission_store
            )
            owner = owners[conv.id] or RESERVED_USER_LOCAL
            return await shared_read(
                ("preference", owner), read_worktree_archive_preference, preferences_store, owner
            )

        registry = getattr(request.app.state, "host_registry", None)
        bindings = getattr(request.app.state, "project_host_binding_store", None)
        semaphore = asyncio.Semaphore(4)
        row_semaphore = asyncio.Semaphore(8)

        async def one(conv: Conversation) -> dict[str, Any]:
            if conv.id != session_id and not await has_access(conv, LEVEL_READ):
                return {
                    "state": "unknown",
                    "reason": "descendant access unavailable",
                    "path": None,
                    "branch": None,
                    "merged": None,
                    "merge_target": None,
                    "files": [],
                }
            path = conv.worktree or conv.workspace
            owns_workspace = await has_access(conv, LEVEL_OWNER)
            can_read_files = (
                owns_workspace or conv.share_workspace_files or await has_access(conv, LEVEL_EDIT)
            )
            result: dict[str, Any] = {
                "state": "none",
                "reason": "no bound worktree",
                "path": None,
                "branch": None,
                "merged": None,
                "merge_target": None,
                "files": [],
            }
            if not conv.host_id or not path:
                return result
            result.update(path=path if owns_workspace else None, branch=conv.git_branch)
            if conv.archived and conv.labels.get(ARCHIVE_REMOVED_WORKTREE_LABEL_KEY) == str(
                conv.archive_revision
            ):
                result.update(state="removed", reason="removed on archive")
                return result
            cleanup_root = recorded_worktree_root(path, conv.labels.get(WORKTREE_ROOT_LABEL_KEY))
            if cleanup_root is None:
                result.update(state="protected", reason="recorded worktree binding changed")
                return result
            if bindings is not None and await asyncio.to_thread(
                bindings.entry_at_or_under, conv.host_id, cleanup_root
            ):
                result.update(state="protected", reason="project entry")
                return result
            if await asyncio.to_thread(
                conversation_store.has_other_live_session_in_workspace,
                host_id=conv.host_id,
                workspace=cleanup_root,
                exclude_conversation_id=conv.id,
                include_subdirectories=True,
                include_unclosed_archived=True,
            ):
                result.update(state="shared", reason="another live session uses this worktree")
                return result
            if (
                conv.archived
                and conv.runner_id is not None
                and conv.archive_close_completed_revision != conv.archive_revision
            ):
                result.update(state="protected", reason="archived runner may still use worktree")
                return result
            conn = registry.get(conv.host_id) if registry is not None else None
            if conn is None or CAP_WORKTREE_SAFE_ARCHIVE not in conn.hello.capabilities:
                result.update(state="unknown", reason="host unavailable or status unsupported")
                return result
            if CAP_WORKTREE_ARCHIVE_CONTENT not in conn.hello.capabilities:
                result.update(
                    state="unknown", reason="host update required for archive content policy"
                )
                return result
            assert registry is not None
            assert conv.host_id is not None
            try:
                async with semaphore:
                    trees = await cached_worktrees_for_repo(
                        host_registry=registry,
                        host_conn=conn,
                        host_id=conv.host_id,
                        repo_path=cleanup_root,
                        ttl_s=WORKTREE_STATUS_CACHE_TTL_S,
                        refresh=refresh,
                        for_all_status=not refresh,
                    )
            except Exception:
                result.update(state="unknown", reason="host Git state unavailable")
                return result
            expected = conv.labels.get(WORKTREE_ROOT_LABEL_KEY)
            if expected is None and conv.git_branch is not None:
                expected = worktree_root_fingerprint(path)
            matches = [
                tree
                for tree in trees
                if isinstance(tree.get("path"), str)
                and _is_subpath_of(path, tree["path"])
                and (expected is None or worktree_root_fingerprint(tree["path"]) == expected)
            ]
            match = max(matches, key=lambda tree: len(tree["path"])) if matches else None
            if match is None:
                result.update(state="unknown", reason="worktree missing without removal receipt")
            elif (
                match.get("is_main")
                or match.get("detached")
                or (conv.git_branch is not None and match.get("branch") != conv.git_branch)
            ):
                result.update(state="protected", reason="main checkout or branch binding changed")
            elif match.get("status_error") or not isinstance(match.get("files"), list):
                result.update(state="unknown", reason="Git status unavailable")
            else:
                preference = await archive_preference(conv)
                files = [
                    {
                        **file,
                        "kind": file_kind(
                            file["path"], file["status"], preference["rebuildable_paths"]
                        ),
                    }
                    for file in match["files"]
                ]
                state = worktree_state(files)
                result.update(
                    state="protected" if conv.git_branch is None else state,
                    reason=(
                        "uncommitted source files"
                        if state == "dirty"
                        else "other ignored local files"
                        if state == "local"
                        else "branch binding unrecorded"
                        if conv.git_branch is None
                        else "clean worktree"
                    ),
                    branch=match.get("branch") if conv.git_branch is None else conv.git_branch,
                    files=files if can_read_files else [],
                    merged=match.get("merged") if isinstance(match.get("merged"), bool) else None,
                    merge_target=match.get("merge_target")
                    if isinstance(match.get("merge_target"), str)
                    else None,
                )
            return result

        async def limited_one(conv: Conversation) -> dict[str, Any]:
            async with row_semaphore:
                try:
                    return await one(conv)
                except Exception:
                    return {
                        "state": "unknown",
                        "reason": "worktree state unavailable",
                        "path": None,
                        "branch": None,
                        "merged": None,
                        "merge_target": None,
                        "files": [],
                    }

        status_now = time.time()
        online_hosts = await asyncio.to_thread(
            session_live_state.online_liveness_hosts,
            getattr(request.app.state, "host_store", None),
        )

        def blocker_is_active(row: Conversation) -> bool:
            if row.archived:
                return False
            live = _session_status_from_cache(row.id, row.live_status)
            if (
                live in ("running", "waiting")
                or row.background_work_running
                or (row.task_board_shell_count or 0) > 0
                or pending_elicitations.count_for(row.id) > 0
                or (row.pending_elicitation_count or 0) > 0
            ):
                return True
            if live == "failed":
                return False
            if row.task_board_liveness is not None:
                derived = derive_liveness(
                    row.task_board_liveness,
                    now=status_now,
                    online=row.host_id is None or row.host_id in online_hosts,
                )
                if derived == "failed":
                    return False
                if derived in MOVING_LIVENESS or derived == "keep_warm":
                    return True
            return is_keep_warm_label_active(row.labels.get(KEEP_WARM_LABEL_KEY))

        if refresh or len(rows) <= 1:
            states = list(await asyncio.gather(*(limited_one(row) for row in rows)))
        else:
            states = [{} for _ in rows]
            grouped_rows: dict[tuple[str | None, str | None], list[tuple[int, Conversation]]] = {}
            for idx, row in enumerate(rows):
                grouped_rows.setdefault((row.host_id, row.project_id), []).append((idx, row))

            async def _eval_group(entries: list[tuple[int, Conversation]]) -> None:
                for idx, item in entries:
                    states[idx] = await limited_one(item)

            await asyncio.gather(*(_eval_group(entries) for entries in grouped_rows.values()))
        blockers = [
            {
                "session_id": row.id,
                "title": (
                    "Restricted session"
                    if state["reason"] == "descendant access unavailable"
                    else row.title or "Untitled session"
                ),
                "state": state["state"],
                "reason": state["reason"],
                "active": (
                    False
                    if state["reason"] == "descendant access unavailable"
                    else blocker_is_active(row)
                ),
            }
            for row, state in zip(rows, states, strict=True)
            if state["state"] in {"dirty", "local", "unknown", "protected", "shared"}
            and not (
                row.id != session_id
                and state["state"] == "protected"
                and state["reason"] == "project entry"
            )
        ]
        aggregate = next(
            (
                state["state"]
                for priority in ("dirty", "unknown", "protected", "shared", "local")
                for state in states
                if state["state"] == priority
            ),
            None,
        )
        if aggregate is None:
            aggregate = (
                "clean"
                if any(s["state"] == "clean" for s in states)
                else "removed"
                if any(s["state"] == "removed" for s in states)
                else "none"
            )
        return {
            "own": states[0],
            "aggregate": {
                "state": aggregate,
                "reason": (
                    "descendant worktree needs attention"
                    if blockers
                    else "all pending worktrees clean"
                    if aggregate == "clean"
                    else "no pending worktree"
                ),
            },
            "blockers": blockers,
            "worktrees": [
                {
                    "session_id": row.id,
                    "title": "Restricted session"
                    if state["reason"] == "descendant access unavailable"
                    else row.title or "Untitled session",
                    "state": state["state"],
                    "path": state["path"],
                    "reason": "already archived"
                    if row.id != session_id and row.archived
                    else "kept by archive choice"
                    if row.labels.get(ARCHIVE_KEEP_WORKTREE_LABEL_KEY) == str(row.archive_revision)
                    else state["reason"],
                    "kept": (row.id != session_id and row.archived)
                    or row.labels.get(ARCHIVE_KEEP_WORKTREE_LABEL_KEY)
                    == str(row.archive_revision),
                }
                for row, state in zip(rows, states, strict=True)
                if state["state"] != "none"
            ],
            "session_count": len(rows),
        }

    async def _check_initial_input(request: Request, event: SessionEventInput | None) -> None:
        """Refuse a malformed first input before the session exists."""
        from starlette.datastructures import UploadFile as FormUploadFile

        form = (
            await request.form()
            if request.headers.get("content-type", "").startswith("multipart/form-data")
            else None
        )
        files = form.getlist("initial_files") if form is not None else []
        if event is None:
            if files:
                raise OmnigentError(
                    "initial_files requires initial_input", code=ErrorCode.INVALID_INPUT
                )
            return
        if getattr(request.app.state, "startup_inputs", None) is None:
            raise OmnigentError(
                "durable initial input is not configured", code=ErrorCode.INVALID_INPUT
            )
        if files and (
            file_store is None or not all(isinstance(file, FormUploadFile) for file in files)
        ):
            raise OmnigentError(
                "initial_files must contain uploaded files", code=ErrorCode.INVALID_INPUT
            )

    async def _accept_initial_input(
        request: Request,
        session_id: str,
        event: SessionEventInput | None,
        user_id: str | None,
        *,
        first: bool = True,
        source: Conversation | None = None,
    ) -> None:
        """Save a checked first input; a create runs this under its undo guard."""
        if event is None:
            return
        conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
        origin = None
        if source is not None:
            from omnigent.server.peer_input import require_input_reach

            origin = PeerInputOrigin(
                source_id=source.id, orchestration_user=user_id, first_task=True
            )
            await asyncio.to_thread(
                require_input_reach,
                origin,
                session_id,
                request.app.state,
                conversation_store,
                permission_store,
                None,
            )
        from omnigent.server.session_choice import SLOT_LABEL

        startup = (
            request.app.state.host_load_inputs
            if conv
            and (
                conv.labels.get(HOST_LOAD_LABEL)
                or conv.labels.get(SLOT_LABEL, "").startswith("queued@")
            )
            else request.app.state.startup_inputs
        )
        form = (
            await request.form()
            if request.headers.get("content-type", "").startswith("multipart/form-data")
            else None
        )
        blocks = []
        for file in form.getlist("initial_files") if form is not None else []:
            assert file_store is not None  # _check_initial_input refused files without one
            resource = await await_joined(
                request.app.state.initial_file_upload(request, session_id, file)
            )
            stored = await asyncio.to_thread(file_store.get, resource["id"], session_id=session_id)
            assert stored is not None
            blocks.append(
                {
                    "type": "input_image"
                    if (stored.content_type or "").startswith("image/")
                    else "input_file",
                    "file_id": stored.id,
                    "filename": stored.filename,
                }
            )
        if blocks:
            event = event.model_copy(
                update={
                    "data": {
                        **event.data,
                        "content": [*blocks, *event.data.get("content", [])],
                    }
                }
            )
        await startup.enqueue(
            session_id,
            event,
            user_id=user_id,
            headers=request.headers,
            first=first,
            peer_origin=origin,
        )
        if not first:
            await startup.deliver_pending(request.app, session_id)

    async def _list_session_grants(session_id: str) -> dict[str, int]:
        """Every grant on *session_id*, as grantee to level."""
        assert permission_store is not None
        grants = await asyncio.to_thread(
            read_all_grants, permission_store.list_for_session, session_id
        )
        return {grant.user_id: grant.level for grant in grants}

    async def _copy_session_grants(source_id: str, target_id: str) -> None:
        """Give *target_id*, a session created with no grants, exactly *source_id*'s."""
        if permission_store is None:
            return
        for user_id, level in (await _list_session_grants(source_id)).items():
            await asyncio.to_thread(permission_store.grant, user_id, target_id, level)

    async def _release_unreturned_runner_session(session_id: str, routing: Conversation) -> None:
        """Best-effort: drop a deleted fork's session from the runner it was sent to.

        *routing* names that runner, since the fork's own binding may already
        be rolled back. The runner's delete is idempotent and also stops an
        initialization still in flight there.
        """
        try:
            runner_client = await _get_runner_client(
                session_id, runner_router, conversation=routing, for_control=True
            )
            if runner_client is not None:
                await runner_client.delete(f"/v1/sessions/{session_id}", timeout=30.0)
        except Exception:
            _logger.warning(
                "Failed to release the runner session of unreturned fork %s",
                session_id,
                exc_info=True,
            )

    async def _release_unreturned_fork_host(request: Request, host_id: str | None) -> None:
        """Tear down a deleted fork's managed sandbox if nothing else uses it.

        A fork may have been the sandbox's last reference (its source deleted
        meanwhile), so its removal ends the sandbox like a session delete.
        Best-effort: the original error is what the caller reports.
        """
        host_store = getattr(request.app.state, "host_store", None)
        if host_id is None or host_store is None:
            return
        from omnigent.server.managed_hosts import release_session_managed_host

        try:
            await release_session_managed_host(
                host_id, host_store, getattr(request.app.state, "sandbox_config", None)
            )
        except Exception:
            _logger.warning(
                "Failed to release the managed host %s of an unreturned fork",
                host_id,
                exc_info=True,
            )

    async def _delete_unreturned_session(session_id: str) -> None:
        """Delete a session whose creating request failed, with its unshared files."""
        if file_store is not None:
            try:
                blob_keys = await asyncio.to_thread(file_store.delete_all_for_session, session_id)
            except Exception:  # the session itself must still go
                _logger.warning(
                    "Failed to delete the files of unreturned session %s",
                    session_id,
                    exc_info=True,
                )
                blob_keys = []
            if artifact_store is not None:
                for blob_key in blob_keys:
                    with contextlib.suppress(Exception):
                        await asyncio.to_thread(artifact_store.delete, blob_key)
        await conversation_store.delete_conversation(session_id)

    async def _undo_unreturned_create(unreturned: _UnreturnedCreate) -> None:
        """Undo what a failed create made: its runner session, session and worktree.

        Each step runs even if an earlier one fails, so one bad store call doesn't
        leave the rest behind.
        """
        session_id = unreturned.session_id
        steps: list[tuple[str, Callable[[], Awaitable[None]]]] = []
        if session_id is not None:
            if unreturned.terminal_pending:
                # Otherwise the flag stays set for a session that no longer exists.
                _publish_terminal_pending(session_id, False)
            if unreturned.runner_routing is not None:
                routing = unreturned.runner_routing
                steps.append(
                    (
                        "release its runner session",
                        lambda: _release_unreturned_runner_session(session_id, routing),
                    )
                )
            steps.append(("delete it", lambda: _delete_unreturned_session(session_id)))
        if unreturned.remove_worktree is not None:
            steps.append(("remove its worktree", unreturned.remove_worktree))
        for description, step in steps:
            try:
                await step()
            except Exception:  # each undo step is best effort
                _logger.warning(
                    "Failed to %s while undoing the create of session %s",
                    description,
                    session_id,
                    exc_info=True,
                )

    async def _finish_undo(unreturned: _UnreturnedCreate) -> None:
        """Undo a failed create to its end, even if its request is cancelled meanwhile."""
        if unreturned.session_id is None and unreturned.remove_worktree is None:
            return
        await await_cleanup_task(asyncio.create_task(_undo_unreturned_create(unreturned)))

    @contextlib.asynccontextmanager
    async def _create_undone_on_failure(
        *, undo_cancelled: bool
    ) -> AsyncIterator[_UnreturnedCreate]:
        """Undo a create that stops after persisting its session, before it is seeded.

        Seeding is the owner grant and the first input: a create that stops earlier
        would leave a listed session with neither, and no launch. A cancellation is
        undone only when *undo_cancelled*; a cancelled top-level create runs to its
        end instead.
        """
        unreturned = _UnreturnedCreate()
        try:
            yield unreturned
        except asyncio.CancelledError:
            if undo_cancelled:
                await _finish_undo(unreturned)
            raise
        except Exception:
            await _finish_undo(unreturned)
            raise

    async def _unreturned_fork_agent_copy(
        fork_id: str, source_agent_id: str | None
    ) -> Agent | None:
        """The agent copy a failed fork was given in place of its source's agent."""
        try:
            fork = await asyncio.to_thread(conversation_store.get_conversation, fork_id)
            if fork is None or fork.agent_id is None or fork.agent_id == source_agent_id:
                return None
            return await asyncio.to_thread(agent_store.get, fork.agent_id)
        except Exception:
            _logger.exception("Failed to look up rejected fork's agent copy")
            return None

    async def _delete_unreturned_agent_copy(
        session_id: str, agent_id: str, bundle_location: str | None
    ) -> None:
        """Remove the agent copy a failed fork made, once its session is gone."""
        try:
            # Keep the copy if session rollback failed and still references it.
            if (
                await asyncio.to_thread(conversation_store.get_conversation, session_id)
                is not None
            ):
                return
            await asyncio.to_thread(agent_store.delete, agent_id)
            if bundle_location is not None and artifact_store is not None:
                await asyncio.to_thread(
                    _delete_stored_session_bundle_after_failure, artifact_store, bundle_location
                )
        except Exception:
            _logger.exception("Failed to remove rejected fork's agent copy")

    async def _schedule_managed_launch(
        request: Request,
        *,
        session_id: str,
        agent_id: str | None,
        user_id: str | None,
        sandbox_provider: str | None,
        workspaces: list[str],
        requested_host_id: str | None = None,
        held_runner_id: str | None = None,
        before_start: Callable[[], Awaitable[None]] | None = None,
        handoff: asyncio.Future[None] | None = None,
    ) -> None:
        """
        Provision a managed sandbox host for a session that has no host.

        Shared by the two create paths, the fork path and a move: the JSON
        create (an existing ``agent_id``), the multipart bundle create (a
        freshly-created session-scoped ``agent_id``), a fork (the clone's
        own session-scoped ``agent_id``), and a move of an existing session
        whose old host binding was just cleared. Validates that managed
        hosts are configured and the provider is offered, records the
        repository workspace for relaunch, seeds the launch-progress
        indicator, and schedules the background ``_run_managed_launch`` —
        returning immediately, since provisioning takes tens of seconds
        and must not block the POST. Config problems and malformed repo
        workspaces fail the POST synchronously (4xx).

        :param request: The originating request (for ``app.state``
            lookups).
        :param session_id: The newly-created session id to bind the host
            to, e.g. ``"conv_abc123"``.
        :param agent_id: The session's bound agent id (built-in for the
            JSON create path, session-scoped for the bundle and fork
            paths); the managed runner fetches its spec over the tunnel
            either way.
        :param user_id: Authenticated caller, or ``None`` on an
            auth-disabled server (registers under the reserved local
            owner).
        :param sandbox_provider: Provider to provision, or ``None`` for
            the server's first configured provider.
        :param workspaces: Managed workspaces — git repository URLs
            (each optionally ``#<branch>``) cloned into the sandbox in
            parallel; empty for an empty sandbox. One repo becomes the
            session's working directory; several are cloned as siblings
            and the working directory is the parent that holds them.
        :param requested_host_id: Host id the caller chose for the sandbox
            host (already checked against existing hosts),
            or ``None`` to mint one: here when *request* is keyed on a
            host-sharded deployment, so the host keys by it, else in the launch.
        :param held_runner_id: The claim a move holds on the session's runner
            until the sandbox binds; see :func:`_run_managed_launch`.
        :param before_start: Run once the launch is visible to message
            handling (startup label and tracker entry) and before it starts,
            e.g. a move detaching the old host. If it raises, the launch never
            starts and the error propagates; the caller withdraws it.
        :param handoff: Create's registration with shutdown until its launch
            task takes over. Cancelled if the server stopped waiting.
        :raises OmnigentError: If managed hosts aren't configured or the
            provider isn't offered.
        """
        sandbox_config = getattr(request.app.state, "sandbox_config", None)
        host_store_for_managed = getattr(request.app.state, "host_store", None)
        managed_launches = getattr(request.app.state, "managed_launches", None)
        if sandbox_config is None or host_store_for_managed is None or managed_launches is None:
            raise OmnigentError(
                "managed hosts are not configured on this server — add a "
                "'sandbox:' section to the server config",
                code=ErrorCode.INVALID_INPUT,
            )
        from omnigent.server.auth import RESERVED_USER_LOCAL
        from omnigent.server.managed_hosts import (
            REQUESTED_HOST_ID_LABEL_KEY,
            managed_repo_labels,
            parse_repo_workspace,
        )

        profile_catalog = getattr(request.app.state, "sandbox_profiles", None)
        if profile_catalog is not None:
            profile = await asyncio.to_thread(profile_catalog.get_session_snapshot, session_id)
            if profile is not None:
                sandbox_provider = profile["provider"]

        # Reject an unconfigured provider on the POST rather than in the
        # background launch.
        if sandbox_provider is not None and sandbox_config.for_provider(sandbox_provider) is None:
            offered = ", ".join(sandbox_config.launchable_providers()) or "none"
            raise OmnigentError(
                f"sandbox provider '{sandbox_provider}' is not configured "
                f"on this server — available: {offered}",
                code=ErrorCode.INVALID_INPUT,
            )
        # Reject several repos on a provider that clones only one, with a clear
        # 4xx (the web picker already caps this per provider; this guards direct
        # API callers). Resolve the provider the launch will actually use.
        if len(workspaces) > 1:
            resolved = sandbox_provider or sandbox_config.default.provider
            caps = sandbox_config.provider_ui_capabilities().get(resolved or "", {})
            if not caps.get("multi_repo", False):
                raise OmnigentError(
                    f"sandbox provider '{resolved}' clones only one repository; "
                    "select a single repository or choose a provider that supports several",
                    code=ErrorCode.INVALID_INPUT,
                )
        # A managed workspace is a repository URL (schema-validated) the
        # launch clones inside the sandbox; parse each now so a malformed
        # URL is a synchronous 4xx, not a background failure.
        repos = [parse_repo_workspace(w) for w in workspaces]
        if requested_host_id is None and _deployment_is_sharded() and routed_slice_key(request):
            # Keyed callers re-address via wrong_replica by host id, so mint one to key
            # the host; keyless callers only reach the default replica, so stay unkeyed.
            requested_host_id = uuid.uuid4().hex
        managed_labels: dict[str, str] = {}
        if requested_host_id is not None:
            managed_labels[REQUESTED_HOST_ID_LABEL_KEY] = requested_host_id
        if workspaces:
            # The session row's workspace is overwritten with the CLONED path at
            # bind time; record the raw request value(s) so a sandbox relaunch
            # can re-clone the same repositories. Stored one label per repo (not
            # a single joined value) so the 256-char label-value cap can't
            # silently truncate the list and drop repos on relaunch.
            managed_labels.update(managed_repo_labels(workspaces))
        if managed_labels:
            await _settled_write(
                session_id, conversation_store.set_labels, session_id, managed_labels
            )
        if getattr(request.app.state, "startup_inputs", None) is not None:
            from omnigent.server.startup_inputs import STARTUP_LABEL

            if handoff is None:
                await _settled_write(
                    session_id,
                    conversation_store.set_labels,
                    session_id,
                    {STARTUP_LABEL: "pending"},
                )
            else:
                # First input already seeded pending. A detached write must
                # never overwrite a shutdown failure, even if we never resume.
                await _settled_write(
                    session_id,
                    conversation_store.insert_label_if_absent,
                    session_id,
                    STARTUP_LABEL,
                    "pending",
                )
        if handoff is not None and handoff.cancelled():
            return
        managed_launches.begin(session_id)
        # Seed the launch-progress indicator before the background task
        # starts, so the first GET snapshot (the Web UI navigates to the
        # session page immediately after this 201) already carries the
        # "provisioning" stage and the provider being launched.
        _publish_sandbox_status(
            session_id,
            "provisioning",
            provider=sandbox_provider or sandbox_config.default.provider,
        )
        if before_start is not None:
            await before_start()
        launch = _run_managed_launch(
            session_id=session_id,
            # On auth-disabled servers user_id is None; the sandbox
            # host registers under the reserved local owner.
            owner=user_id if user_id is not None else RESERVED_USER_LOCAL,
            sandbox_config=sandbox_config,
            repos=repos,
            tracker=managed_launches,
            conversation_store=conversation_store,
            host_store=host_store_for_managed,
            host_registry=getattr(request.app.state, "host_registry", None),
            tunnel_registry=getattr(request.app.state, "tunnel_registry", None),
            provider=sandbox_provider,
            agent_store=agent_store,
            agent_id=agent_id,
            host_id=requested_host_id,
            sandbox_profiles=profile_catalog,
            held_runner_id=held_runner_id,
        )
        _start_managed_launch_task(
            session_id,
            launch,
            conversation_store=conversation_store,
            tracker=managed_launches,
            startup=getattr(request.app.state, "startup_inputs", None),
            held_runner_id=held_runner_id,
        )

    async def _withdraw_managed_launch(request: Request, session_id: str, claim: str) -> None:
        """
        Undo a launch registration that never started, so messages stop waiting on it.

        Best effort, like the rest of a refused move's rollback. A message saved
        for the launch in the meantime can't be delivered by it, so it is
        reported as not sent rather than left pending.

        :param request: The request that registered the launch.
        :param session_id: The session it was registered for.
        :param claim: The move's claim on the session's runner.
        """
        managed_launches = getattr(request.app.state, "managed_launches", None)
        if managed_launches is not None and managed_launches.get(session_id) is not None:
            managed_launches.finish(session_id)
            _publish_sandbox_status(session_id, "ready")
        startup = getattr(request.app.state, "startup_inputs", None)
        if startup is None:
            return
        try:
            await startup.release_held_inputs(
                session_id,
                "The message wasn't sent: the session's move to a new sandbox was "
                "refused. Send it again.",
                move_claim=claim,
            )
        except Exception:  # Must not replace the refusal being raised.
            _logger.warning(
                "Could not withdraw session %s's sandbox launch",
                session_id,
                exc_info=True,
                extra={"session_id": session_id},
            )

    async def _recover_lapsed_move(request: Request, conv: Conversation) -> Conversation:
        """
        Take over a lapsed move's claim, settle what it held, then release the session.

        The move stopped with its server. The claim is first replaced with this
        request's own, so a concurrent recovery or a new move can't take the
        session while its startup is settled: messages held for the lapsed move
        are marked not sent and later ones are dispatched normally again.

        :param request: The runner-update request recovering the session.
        :param conv: The session as read, its runner the lapsed claim.
        :returns: The session as released, with no runner.
        :raises OmnigentError: 409 if another request changed the runner first.
        """
        from omnigent.server.managed_hosts import new_move_claim

        takeover = new_move_claim()
        try:
            held = await asyncio.to_thread(
                conversation_store.replace_runner_id, conv.id, takeover, expected_runner=conv
            )
        except ValueError as exc:
            raise OmnigentError(
                "The session's runner changed. Reload and try again.",
                code=ErrorCode.CONFLICT,
            ) from exc
        startup = getattr(request.app.state, "startup_inputs", None)
        if startup is not None:
            await startup.release_held_inputs(
                conv.id,
                "The message wasn't sent: the session's move to a new sandbox didn't "
                "finish. Send it again.",
                move_claim=takeover,
            )
        return await asyncio.to_thread(
            conversation_store.clear_runner_id, conv.id, expected_runner=held
        )

    async def _check_requested_host_id(
        request: Request, requested_host_id: str, user_id: str | None
    ) -> None:
        """
        Reject a caller-chosen managed host id the launch could not register.

        Not an idempotency key: the host row is written by the background
        launch, so a retry could not find the session it would replay.

        :param request: The originating request (for ``app.state`` lookups).
        :param requested_host_id: The create's ``requested_host_id``.
        :param user_id: The caller, who will own the host.
        :raises OmnigentError: ``ALREADY_EXISTS`` if a host already has the id,
            or one of the caller's hosts already has its derived name.
        """
        from omnigent.server.auth import RESERVED_USER_LOCAL
        from omnigent.server.managed_hosts import managed_host_name

        host_store = getattr(request.app.state, "host_store", None)
        if host_store is None:
            return
        name = managed_host_name(requested_host_id)
        if await asyncio.to_thread(
            host_store.host_identity_taken,
            host_id=requested_host_id,
            user_id=user_id if user_id is not None else RESERVED_USER_LOCAL,
            name=name,
        ):
            raise OmnigentError(
                f"host {requested_host_id} or its name {name} is already in use",
                code=ErrorCode.ALREADY_EXISTS,
            )

    def _is_sandbox_launch_label(key: str) -> bool:
        """
        Whether *key* steers a managed launch's relaunches and routing.

        :param key: Session label key, e.g. ``"omnigent.sandbox.repo.1"``.
        :returns: True for the repository and requested-host-id labels.
        """
        from omnigent.server.managed_hosts import (
            MANAGED_REPO_LABEL_KEY,
            REQUESTED_HOST_ID_LABEL_KEY,
        )

        return key in (MANAGED_REPO_LABEL_KEY, REQUESTED_HOST_ID_LABEL_KEY) or key.startswith(
            f"{MANAGED_REPO_LABEL_KEY}."
        )

    # Store writes a move started, per session, until they land; a rollback
    # waits for them so a write that outlives its cancelled request isn't missed.
    _move_writes: dict[str, set[asyncio.Future[Any]]] = {}
    # Rollbacks finishing after their request was cancelled.
    _detached_rollbacks: set[asyncio.Task[None]] = set()

    async def _settled_write(
        session_id: str, call: Callable[..., Any], *args: Any, **kwargs: Any
    ) -> Any:
        """
        Run a store write for a move in a thread that survives the request's cancellation.

        A cancelled ``asyncio.to_thread`` await still lets the thread commit, so
        the write is tracked until it lands for the rollback to wait on.

        :param session_id: The session being moved.
        :param call: The store method, e.g. ``conversation_store.set_labels``.
        :returns: What *call* returned.
        """
        write = asyncio.ensure_future(asyncio.to_thread(call, *args, **kwargs))
        writes = _move_writes.setdefault(session_id, set())
        writes.add(write)

        def forget(done: asyncio.Future[Any]) -> None:
            writes.discard(done)
            if not writes:
                _move_writes.pop(session_id, None)

        write.add_done_callback(forget)
        return await asyncio.shield(write)

    async def _roll_back_sandbox_move(
        request: Request,
        session_id: str,
        *,
        host_id: str | None,
        workspace: str | None,
        git_branch: str | None,
        worktree: str | None,
        labels: dict[str, str] | None,
        claim: str,
    ) -> None:
        """
        Undo a refused sandbox move: old binding, then launch, then claim.

        A refused attach had no host to restore: its first step only restores
        labels, and the session ends with no host.

        Each step is best effort and runs even if an earlier one fails; the
        caller re-raises the refusal, which is the error to report. Whether this
        attempt holds the session is read from the store, after the writes it
        started have landed, so a cancelled claim that still committed counts.
        Only the move releases its claim, so holding it, nothing else can take
        the session until step 3.

        1. Holding the claim, the old host, directory and branch come back,
           with the sandbox labels this attempt removed (*labels*, ``None``
           when it never read them).
        2. Its launch registration is withdrawn, so a message held for it is
           marked not sent and later ones reach the restored host. An attempt
           that never held the claim wrote nothing to withdraw, and must not
           touch another attempt's startup.
        3. The claim is released. It is no runner's; left in place it would
           refuse every later move and launch.

        :param request: The request whose move is being rolled back.
        :param session_id: The session the move unbound, e.g. ``"conv_abc123"``.
        :param host_id: The host it was bound to before the move, or ``None`` for an attach.
        :param workspace: Its working directory on that host, or ``None`` for an attach.
        :param git_branch: Its worktree branch there, or ``None``.
        :param worktree: Its worktree root when different from the working directory.
        :param labels: The sandbox labels the move removed, or ``None``.
        :param claim: The runner id the move claimed the session with.
        """
        try:
            current = await asyncio.to_thread(conversation_store.get_conversation, session_id)
        except Exception:  # Must not replace the refusal being raised.
            current = None
        holds_claim = current is not None and current.runner_id == claim
        if holds_claim:
            try:
                if host_id is not None and workspace is not None:
                    try:
                        await asyncio.to_thread(
                            conversation_store.set_host_id,
                            session_id,
                            host_id,
                            workspace,
                            git_branch,
                            worktree=worktree,
                            expected_runner_id=claim,
                        )
                    except ValueError:
                        now = await asyncio.to_thread(
                            conversation_store.get_conversation, session_id
                        )
                        if now is None or now.runner_id != claim:
                            # The claim is gone, which only an expired lease allows:
                            # the session is another host's, and nothing here is this move's.
                            holds_claim = False
                        raise
                if labels is not None:
                    # A launch refused after writing its own sandbox labels leaves them.
                    restored = await asyncio.to_thread(
                        conversation_store.get_conversation, session_id
                    )
                    for key in [] if restored is None else list(restored.labels):
                        if _is_sandbox_launch_label(key) and key not in labels:
                            await asyncio.to_thread(
                                conversation_store.delete_label, session_id, key
                            )
                    if labels:
                        await asyncio.to_thread(conversation_store.set_labels, session_id, labels)
            except Exception:  # Must not replace the refusal being raised.
                _logger.warning(
                    "Could not restore session %s's host binding after a refused sandbox move",
                    session_id,
                    exc_info=True,
                    extra={"session_id": session_id},
                )
        if holds_claim:
            await _withdraw_managed_launch(request, session_id, claim)
        try:
            current = await asyncio.to_thread(conversation_store.get_conversation, session_id)
            if current is not None and current.runner_id == claim:
                await asyncio.to_thread(
                    conversation_store.clear_runner_id, session_id, expected_binding=current
                )
        except Exception:  # Must not replace the refusal being raised.
            _logger.warning(
                "Could not release session %s's claim after a refused sandbox move",
                session_id,
                exc_info=True,
                extra={"session_id": session_id},
            )

    async def _bind_and_launch_on_caller_host(
        request: Request,
        *,
        user_id: str | None,
        session_id: str,
        host_id: str,
        workspace: str | None,
        harness: str | None,
        conversation: Conversation | None = None,
    ) -> tuple[str, bool] | None:
        """
        Bind a just-created session to a caller-supplied host and launch.

        Shared by both create forms of ``POST /v1/sessions``: the JSON
        path and the multipart bundle path, so a bundled create with
        ``metadata.host_id`` launches a runner exactly like the JSON
        create does. Authorizes via ``resolve_host_launch`` (caller must
        own the host AND the session — same path as
        ``POST /v1/hosts/{host_id}/runners``), atomically sets
        ``runner_id`` (WHERE runner_id IS NULL closes the TOCTOU), then
        sends the ``host.launch_runner`` frame and waits for the host's
        verdict.

        Lenient on every launch failure: the picker's readiness data can
        be stale (the user may have run ``omnigent setup`` since the host
        last connected), so the create is never blocked. The session
        keeps the binding; the first message drives the real runner
        start, and if the host still refuses there, that path consults
        the daemon and persists a transcript error (see post_event's
        relaunch branch). No create-time harness gating.

        :param request: The create request (for ``app.state`` lookups).
        :param user_id: Authenticated caller, or ``None`` when auth is
            disabled.
        :param session_id: The newly-created session id, whose row
            already carries ``host_id`` and ``workspace``.
        :param host_id: The caller-supplied host to launch on.
        :param workspace: The session's persisted workspace. ``None``
            is impossible for a schema-valid row (the check constraint
            requires it with ``host_id``) and raises.
        :param harness: Canonical harness for the host-side
            configuration check, or ``None`` to skip it.
        :param conversation: Optional authoritative row already returned by
            session creation, used to avoid re-reading it during launch
            authorization. Its id must match ``session_id``.
        :returns: ``(runner_id, launch_failed)`` after the bind, or
            ``None`` when the server has no host registry/store wired
            (minimal test wirings — nothing was attempted).
        :raises OmnigentError: ``CONFLICT`` when a runner is already
            bound; ``INTERNAL_ERROR`` on a NULL workspace.
        :raises HTTPException: 403/404 from ``resolve_host_launch``.
        """
        host_registry = getattr(request.app.state, "host_registry", None)
        host_store_inst = getattr(request.app.state, "host_store", None)
        if host_registry is None or host_store_inst is None:
            return None
        from omnigent.host.frames import (
            HostLaunchRunnerFrame,
            encode_host_frame,
        )
        from omnigent.runner.identity import token_bound_runner_id
        from omnigent.server.routes._host_launch import (
            LAUNCH_TIMEOUT_ENV_VAR,
            resolve_host_launch,
            resolve_launch_timeout_s,
        )
        from omnigent.server.routes._sessions.helpers import retained_runner_ids
        from omnigent.server.session_choice_runtime import ProviderRouteLimited, choice_record

        with creation_stage("create_acl_ms"):
            target = await asyncio.to_thread(
                resolve_host_launch,
                user_id=user_id,
                host_id=host_id,
                session_id=session_id,
                host_store=host_store_inst,
                host_registry=host_registry,
                conversation_store=conversation_store,
                permission_store=permission_store,
                conversation=conversation,
                sandbox_profiles=getattr(request.app.state, "sandbox_profiles", None),
            )
        conn = target.conn
        retained = await asyncio.to_thread(
            retained_runner_ids, conversation_store, host_id, session_id
        )
        try:
            if choice_record(target.conv) is not None:
                with host_registry.same_launch_retry():
                    await host_registry.admit_launch(conn, session_id)
            else:
                await host_registry.admit_launch(conn, session_id)
        except ProviderRouteLimited:
            # Create already committed the session and its initial input.
            return None
        binding_token = secrets.token_urlsafe(32)
        runner_id = token_bound_runner_id(binding_token)
        # Atomic bind (WHERE runner_id IS NULL) closes the TOCTOU.
        bound = await _retry_host_admission_lease(
            conversation_store.set_runner_id,
            session_id,
            runner_id,
        )
        if not bound:
            raise OmnigentError(
                f"Session {session_id!r} already has a runner bound",
                code=ErrorCode.CONFLICT,
            )
        profile_catalog = getattr(request.app.state, "sandbox_profiles", None)
        if profile_catalog is not None:
            try:
                await asyncio.to_thread(profile_catalog.require_session_host, session_id, host_id)
            except Exception:
                with contextlib.suppress(ValueError):
                    await asyncio.to_thread(
                        conversation_store.clear_runner_id,
                        session_id,
                        expected_binding=dataclasses.replace(target.conv, runner_id=runner_id),
                    )
                raise
        set_current_runner_id(runner_id)
        add_audit_attrs(runner_id=runner_id)
        _logger.info(
            "Session bound to runner",
            extra=debug_event(
                "session_runner_bound",
                session_id=session_id,
                runner_id=runner_id,
                operation="create",
                stage="runner_launch",
            ),
        )
        request_id = secrets.token_hex(8)
        _log_runner_allocation(
            session_id,
            caller="session_create",
            request_id=getattr(request.state, "audit_request_id", None),
            old_runner_id=None,
            new_runner_id=runner_id,
            action="allocate",
            host_request_id=request_id,
            retained=retained,
        )
        future: asyncio.Future[HostLaunchResult] = asyncio.get_running_loop().create_future()
        conn.pending_launches[request_id] = future
        if workspace is None:  # pragma: no cover — schema guards
            raise OmnigentError(
                "session has host_id but no workspace; "
                "schema constraint should have prevented this",
                code=ErrorCode.INTERNAL_ERROR,
            )
        launch_frame = encode_host_frame(
            HostLaunchRunnerFrame(
                request_id=request_id,
                binding_token=binding_token,
                workspace=workspace,
                session_id=session_id,
                # Lets the host refuse an unconfigured harness before
                # spawning. None (agent not resolvable) skips the
                # host-side check.
                harness=harness,
                mcp_disabled_servers_active_harnesses=host_registry.mcp_disabled_servers_active_harnesses(),
                inference_config=(
                    target.conv.inference_snapshot["runtime_config"]
                    if target.conv.inference_snapshot
                    else None
                ),
                retain_runner_ids=retained,
                # The session had no runner bound, so nothing is superseded.
                superseded_runner_ids=(),
            )
        )
        launch_timeout_s = resolve_launch_timeout_s()
        launch_result: HostLaunchResult
        try:
            host_registry.send_text(conn, launch_frame)
            launch_result = await asyncio.wait_for(future, timeout=launch_timeout_s)
        except ConnectionError as exc:
            launch_result = {"status": "failed", "error": str(exc)}
        except TimeoutError:
            launch_result = {
                "status": "failed",
                "error": (
                    f"host launch timed out after {launch_timeout_s:g}s "
                    f"(raise {LAUNCH_TIMEOUT_ENV_VAR} if this launch needs longer)"
                ),
            }
        finally:
            conn.pending_launches.pop(request_id, None)
            if not future.done():
                future.cancel()
        launch_failed = launch_result.get("status") == "failed"
        if launch_failed:
            # The runner failed to come up (generic launch-failure path with no
            # structured error_code), blocking the session at launch. A coded
            # deployment failure (harness_not_configured, etc.) is attributed
            # CONFIG where it raises as OmnigentError.
            _logger.warning(
                "Host %s failed to launch runner for session %s: %s",
                host_id,
                session_id,
                launch_result.get("error"),
                extra=debug_event(
                    "runner_launch_failed",
                    session_id=session_id,
                    runner_id=runner_id,
                    stage="runner_launch",
                    error_code=launch_result.get("error_code") or "host_launch_failed",
                    error_category=ErrorCategory.RUNNER.value,
                    error_impact=ErrorImpact.BLOCKING.value,
                    error_phase=ErrorPhase.RUNNER_LAUNCH.value,
                ),
            )
        return runner_id, launch_failed

    async def _session_init_notify_body(
        conv: Conversation,
        request: Request,
        *,
        suppress_recovery_turn: bool = False,
    ) -> dict[str, Any]:
        # Envelope-less bodies reset the runner's flag cache to absent.
        init_body: dict[str, Any] = {
            "session_id": conv.id,
            "agent_id": conv.agent_id,
            "sub_agent_name": conv.sub_agent_name,
        }
        if conv.agent_id is not None:
            try:
                # Blocking store read; inside the try so a read failure still
                # falls back to the id-only body.
                quota_service = getattr(request.app.state, "agent_quota_service", None)
                global_instructions = await session_instructions_text(
                    conv,
                    standing_approval_resolver=request.app.state.standing_approval_service.line,
                    quota_resolver=(
                        lambda c: quota_service.line(c, _get_user_id(request, auth_provider))
                    )
                    if quota_service is not None
                    else None,
                )
                # Prefer the initializer's owner-aware snapshot; embedded
                # builds without one keep the deployment flag.
                initializer = getattr(request.app.state, "runner_session_initializer", None)
                peer_messaging_enabled = (
                    await initializer.resolve_peer_messaging(conv)
                    if initializer is not None
                    else request.app.state.feature_flags.enabled(Feature.SESSION_PEER_MESSAGING)
                )
                init_body = build_runner_session_init_payload(
                    conv,
                    usage_storage_location=getattr(conversation_store, "storage_location", None),
                    server_version=VERSION,
                    suppress_recovery_turn=suppress_recovery_turn,
                    peer_messaging_enabled=peer_messaging_enabled,
                    global_instructions=global_instructions,
                    instructions_override=(
                        await initializer.resolve_instructions_override(conv)
                        if initializer is not None
                        else None
                    ),
                )
            except Exception:
                # Must not fail the request; the fallback drops the seeded
                # model override. Broad on purpose: ValidationError is not
                # a ValueError.
                _logger.warning(
                    "session-init envelope build failed for %s; falling back to the "
                    "id-only body (a model-pinned first turn may respawn)",
                    conv.id,
                    exc_info=True,
                )
        return init_body

    @asynccontextmanager
    async def _admit_child_create(
        request: Request,
        *,
        user_id: str | None,
        parent_session_id: str | None,
        sub_agent_name: str | None,
        host_id: str | None = None,
        orchestration_source: str | None = None,
        discussion_seat: bool = False,
    ) -> AsyncIterator[HostLoadHold | None]:
        """Hold an agent child's cap check and rate admission through insertion.

        An agent's unnamed child create (the runner's ``sys_session_create``
        POST) is an open (D7), so it spends the parent owner's open-rate
        budget before any row is written. A create without the agent-origin
        header — the web UI's "Add agent" dialog, or any other client — is
        not an agent open and never counts. Named sub-agent dispatch
        (``sub_agent_name`` set) is not an open and does not count.

        :param request: The create request (for ``app.state`` and the
            agent-origin header).
        :param user_id: Authenticated caller, or ``None``.
        :param parent_session_id: The child's parent, or ``None`` for a
            top-level create (never counted).
        :param sub_agent_name: Named sub-agent dispatch, or ``None``.
        :raises HTTPException: 429 with the settings refusal text.
        """
        if orchestration_source is not None:
            source = await asyncio.to_thread(
                require_orchestration_source,
                request,
                user_id,
                conversation_store,
                permission_store,
            )
            from omnigent.server.session_collab import (
                collab_owner_for,
                require_collab_enabled,
                require_session_action_allowed,
            )

            prefs = getattr(request.app.state, "user_preferences_store", None)
            owner = await asyncio.to_thread(
                collab_owner_for, source, conversation_store, permission_store
            )
            await asyncio.to_thread(require_collab_enabled, prefs, owner)
            await asyncio.to_thread(
                require_session_action_allowed,
                source,
                conversation_store,
                permission_store,
                prefs,
            )
            refusal_text = await asyncio.to_thread(admit_open, request.app.state, owner)
            if refusal_text is not None:
                raise HTTPException(status_code=429, detail=refusal_text)
            yield None
            return
        hold = await decide_hold(
            request,
            parent_session_id,
            host_id,
            conversation_store,
            discussion_seat=discussion_seat,
        )
        if parent_session_id is None or sub_agent_name is not None:
            yield hold
            return
        # Only the runner's sys_session_create POST declares itself as
        # agent-initiated; without the header there is no budget to spend,
        # so the access check and the charge are both skipped.
        origin = request.headers.get(CREATE_ORIGIN_HEADER, "")
        if (
            origin.strip().lower() != CREATE_ORIGIN_AGENT
            and RUNNER_TUNNEL_TOKEN_HEADER not in request.headers
        ):
            yield hold
            return
        # Authorize the caller on the parent before charging its owner's
        # window: a forged parent link must not spend the real owner's
        # budget, and must be refused before the rate can mask the 403/404.
        if permission_store is not None:
            await _require_access(
                user_id,
                parent_session_id,
                LEVEL_READ,
                permission_store,
                conversation_store,
            )
        async with request.app.state.child_cap_locks.hold(parent_session_id):
            parent = await asyncio.to_thread(
                conversation_store.get_conversation, parent_session_id
            )
            if parent is None:
                raise _session_not_found()
            from omnigent.server.routes.sessions.routes_peer import _runner_authorized_for_sender
            from omnigent.server.session_collab import require_session_action_allowed

            if RUNNER_TUNNEL_TOKEN_HEADER in request.headers and not _runner_authorized_for_sender(
                request, parent, runner_tunnel_tokens
            ):
                raise OmnigentError(
                    "Runner tunnel token is not bound to the calling session's runner",
                    code=ErrorCode.FORBIDDEN,
                )
            await asyncio.to_thread(
                require_session_action_allowed,
                parent,
                conversation_store,
                permission_store,
                getattr(request.app.state, "user_preferences_store", None),
            )
            cap, _ = await asyncio.to_thread(
                child_cap_for,
                parent,
                conversation_store,
                permission_store,
                getattr(request.app.state, "user_preferences_store", None),
                project_store,
            )
            if cap is not None and not discussion_seat:
                count = await asyncio.to_thread(
                    conversation_store.count_counted_children, parent_session_id
                )
                if count >= cap:
                    availability = getattr(request.app.state, "dispatch_availability", None)
                    if availability is not None:
                        cap_owner: str | None = None
                        if permission_store is not None:
                            cap_owner = await asyncio.to_thread(
                                _get_session_owner_id, parent_session_id, permission_store
                            )
                        cap_owner = cap_owner or user_id or RESERVED_USER_LOCAL
                        availability.record_child_cap_blocked(
                            current_workspace_id(), parent_session_id, cap_owner
                        )
                    raise HTTPException(
                        status_code=409,
                        detail={
                            "code": "child_cap",
                            "message": (
                                f"This session already has {count} open child sessions "
                                f"(cap {cap}). Archive a finished child or reuse an idle "
                                "one, then retry."
                            ),
                        },
                    )
            owner: str | None = None
            if permission_store is not None:
                owner = await asyncio.to_thread(
                    _get_session_owner_id, parent_session_id, permission_store
                )
            owner = owner or user_id or RESERVED_USER_LOCAL
            refusal_text = await asyncio.to_thread(admit_open, request.app.state, owner)
            if refusal_text is not None:
                raise HTTPException(status_code=429, detail=refusal_text)
            yield hold

    def _side_chat_allowed_sync(user_id: str | None, conversation: Conversation) -> bool:
        """Synchronous :func:`side_chat_allowed` for an already-read *conversation*."""
        return _is_session_owner(
            user_id,
            conversation,
            auth_provider=auth_provider,
            permission_store=permission_store,
        )

    async def side_chat_allowed(
        user_id: str | None, session_id: str, conversation: Conversation | None = None
    ) -> bool:
        """Whether *user_id* may start side chats in a session: its root's owner only."""
        if auth_provider is None or permission_store is None:
            return True
        conv = conversation or await asyncio.to_thread(
            conversation_store.get_conversation, session_id
        )
        return conv is not None and await asyncio.to_thread(_side_chat_allowed_sync, user_id, conv)

    @router.post(
        "/sessions/orchestrated/host",
        status_code=201,
        response_model=None,
        include_in_schema=False,
        dependencies=[Depends(require_json_content_type), Depends(require_trusted_origin)],
    )
    @router.post(
        "/sessions/orchestrated",
        status_code=201,
        response_model=None,
        include_in_schema=False,
        dependencies=[Depends(require_json_content_type), Depends(require_trusted_origin)],
    )
    async def create_orchestrated_session(
        request: Request,
    ) -> SessionResponse | CreatedSessionResponse | Response:
        """Use a distinct route so unsupported servers reject before creation."""
        if not request.headers.get(ORCHESTRATION_SOURCE_HEADER):
            raise OmnigentError(
                "Independent sessions require an orchestration source", code=ErrorCode.FORBIDDEN
            )
        if request.url.path.endswith("/sessions/orchestrated/host") and not (
            request.app.state.feature_flags.enabled(Feature.SCRIPTED_SESSIONS)
        ):
            raise OmnigentError("Scripted sessions are disabled", code=ErrorCode.FORBIDDEN)
        return await create_session(request)

    @router.post(
        "/sessions",
        status_code=201,
        response_model=None,
        # CSRF hardening: this route dispatches on Content-Type (JSON vs
        # multipart bundled-create), so reject text/plain and other simple
        # types up front while still allowing both legitimate body shapes.
        # The multipart shape is CORS-safelisted, so the content-type guard
        # alone can't stop a cross-site bundle upload — require_trusted_origin
        # closes that gap (allows absent Origin for non-browser SDK/runner
        # clients; in local mode a present Origin must be loopback).
        dependencies=[
            Depends(require_json_or_multipart_content_type),
            Depends(require_trusted_origin),
        ],
        openapi_extra=SESSION_CREATE_OPENAPI_EXTRA,
    )
    async def create_session(
        request: Request,
    ) -> SessionResponse | CreatedSessionResponse | Response:
        """
        Create a session.

        ``application/json`` preserves the existing contract: bind to
        an already-registered agent by ``agent_id`` and return the full
        session snapshot. ``multipart/form-data`` is the Alpha
        runner-state create path: the request carries a JSON
        ``metadata`` part and a ``bundle`` file part, then the server
        stores the bundle and creates the conversation row plus
        session-scoped agent row in one database transaction.

        :param request: FastAPI request containing either JSON or
            multipart form data.
        :returns: :class:`SessionResponse` for JSON create, or
            :class:`CreatedSessionResponse` for bundled create.
        :raises OmnigentError: If metadata, bundle, or agent lookup
            validation fails, artifact storage is unavailable, or
            database creation fails.
        """
        user_id = _require_user(request, auth_provider)
        # Provision the caller's proactive task alongside the create; it never fails it.
        provisioning = start_proactive_provisioning(request, user_id)
        try:
            return await _create_session(request, user_id)
        finally:
            await finish_proactive_provisioning(provisioning)

    async def _create_session(
        request: Request,
        user_id: str | None,
    ) -> SessionResponse | CreatedSessionResponse | Response:
        """Create a session for *user_id*; see :func:`create_session`."""
        content_type = request.headers.get("content-type", "").split(";", 1)[0].lower()
        if (
            content_type == "multipart/form-data"
            and ORCHESTRATION_SOURCE_HEADER in request.headers
        ):
            raise OmnigentError(
                "Independent sessions require agent_id", code=ErrorCode.INVALID_INPUT
            )
        # Form/File parameters or an async form context would close uploads when
        # the request ends, before an outliving create can finish reading them.
        form = await request.form(max_files=21) if content_type == "multipart/form-data" else None
        if form is not None and (form.get("bundle") is not None or "initial_files" not in form):
            result = await _create_bundled_session_from_multipart(request, user_id)
            # Surface the freshly-minted session id (the request path has no
            # {session_id} on create); the middleware promotes a bag session_id
            # to the audit row's session_id column.
            add_audit_attrs(session_id=result.session_id, agent=result.agent_id)
            return result

        if form is not None and not isinstance(form.get("metadata"), str):
            raise HTTPException(status_code=422, detail=[_multipart_missing_detail("metadata")])
        try:
            payload = (
                json.loads(str(form.get("metadata", "{}")))
                if form is not None
                else await request.json()
            )
            # Dispatch on the VALUE, not key presence: a null project_id is
            # "no project", so it must keep the legacy request shape (and its
            # 422 contract) byte-identical to an absent key. A child create
            # that omits the agent also opts into the project shape, so the
            # server can fill the parent project's default agent.
            create_model = (
                ProjectSessionCreateRequest
                if isinstance(payload, dict)
                and (
                    payload.get("project_id") is not None
                    or ORCHESTRATION_SOURCE_HEADER in request.headers
                    or (
                        payload.get("parent_session_id") is not None
                        and payload.get("agent_id") is None
                    )
                )
                else SessionCreateRequest
            )
            body = create_model.model_validate(payload)
        except json.JSONDecodeError as exc:
            raise HTTPException(
                status_code=422,
                detail=[
                    {
                        "type": "json_invalid",
                        "loc": ["body"],
                        "msg": "Invalid JSON",
                        "input": None,
                    },
                ],
            ) from exc
        except ValidationError as exc:
            # include_context=False: pydantic v2 puts the RAW exception
            # object in ctx for validator-raised ValueErrors, which
            # JSONResponse cannot serialize — every model_validator 422
            # on this route 500'd as internal_error. The human-readable
            # message survives in each entry's `msg`.
            raise HTTPException(status_code=422, detail=exc.errors(include_context=False)) from exc

        await scope_session_create(request, body)
        reject_proactive_agent_id(body.agent_id)
        explicit_host = request.url.path.endswith("/sessions/orchestrated/host")
        if explicit_host and (
            body.host_type != "external" or not body.host_id or not body.workspace
        ):
            raise OmnigentError(
                "Explicit host placement requires host_id and workspace on an external host",
                code=ErrorCode.INVALID_INPUT,
            )
        orchestration_source = request.headers.get(ORCHESTRATION_SOURCE_HEADER)
        source = None
        orchestrated_first_message: str | None = None
        if orchestration_source is not None:
            source = await asyncio.to_thread(
                require_orchestration_source,
                request,
                user_id,
                conversation_store,
                permission_store,
            )
            if body.parent_session_id is not None:
                raise OmnigentError(
                    "Orchestration creates independent sessions", code=ErrorCode.INVALID_INPUT
                )
            if body.host_type == "managed":
                deployment = getattr(request.app.state, "sandbox_config", None)
                if deployment is None or not deployment.managed_launch_supported:
                    raise OmnigentError(
                        "Managed sandboxes are unavailable; configure a sandbox provider "
                        "or use placement='same_host'",
                        code=ErrorCode.INVALID_INPUT,
                    )

        # Checked before the session exists so a rejected create leaves nothing
        # behind.
        await _check_initial_input(request, body.initial_input)
        if body.requested_host_id is not None:
            await _check_requested_host_id(request, body.requested_host_id, user_id)
        if orchestration_source is not None:
            # Recheck source permissions and placement after asynchronous validation.
            source = await asyncio.to_thread(
                require_orchestration_source,
                request,
                user_id,
                conversation_store,
                permission_store,
            )
            if body.initial_items:
                raise OmnigentError(
                    "Use initial_input for the first task", code=ErrorCode.INVALID_INPUT
                )
            if body.initial_input is not None:
                from omnigent.server.session_orchestration import orchestration_message

                first = body.initial_input
                content = first.data.get("content")
                if (
                    first.type != "message"
                    or first.data.get("role") != "user"
                    or not isinstance(content, list)
                    or len(content) != 1
                    or not isinstance(content[0], dict)
                    or content[0].get("type") != "input_text"
                ):
                    raise OmnigentError(
                        "The first task must be text", code=ErrorCode.INVALID_INPUT
                    )
                ordinary_message = orchestration_message(source.id, content[0].get("text"))
                from omnigent.server.peer_input import require_first_task_reach

                assert user_id is not None  # require_orchestration_source checked ownership.
                await asyncio.to_thread(
                    require_first_task_reach,
                    source.id,
                    user_id,
                    request.app.state,
                    conversation_store,
                )
                if request.app.state.feature_flags.enabled(Feature.SESSION_PEER_MESSAGING):
                    orchestrated_first_message = content[0]["text"]
                    if peer_send is None:
                        raise OmnigentError(
                            "Peer messaging is not configured", code=ErrorCode.INTERNAL_ERROR
                        )
                    # A durable peer record owns the first task, so startup cannot
                    # also inject it as an ordinary user input.
                    body.initial_input = None
                else:
                    body.initial_input = ordinary_message
            if body.host_type == "external":
                placement = await asyncio.to_thread(
                    routing_host_session, source, conversation_store
                )
                destination_host = body.host_id
                destination_workspace = body.workspace
                if explicit_host:
                    from omnigent.server.session_families import require_sibling_destination

                    require_sibling_destination(
                        request,
                        placement.host_id if placement is not None else None,
                        host_id=body.host_id,
                        host_type=body.host_type,
                    )
                elif placement is None or not placement.host_id or not placement.workspace:
                    raise OmnigentError(
                        "Sender needs a connected host and workspace", code=ErrorCode.INVALID_INPUT
                    )
                else:
                    destination_host = placement.host_id
                    destination_workspace = placement.workspace
                inherited_project = body.project_id
                explicit_project = "project_id" in body.model_fields_set
                try:
                    body = type(body).model_validate(
                        {
                            **body.model_dump(exclude_unset=True),
                            "host_id": destination_host,
                            "workspace": destination_workspace,
                        }
                    )
                except ValidationError as exc:
                    raise OmnigentError(
                        "Sender host/workspace is invalid for independent creation",
                        code=ErrorCode.INVALID_INPUT,
                    ) from exc
                if not explicit_project:
                    body.project_id = inherited_project
                    body.model_fields_set.discard("project_id")
        agent_sibling = False
        if source is not None and request.app.state.feature_flags.enabled(
            Feature.SIBLING_SESSIONS
        ):
            body.sibling_source_id = source.root_conversation_id
            agent_sibling = True
        if body.sibling_source_id is not None:
            from omnigent.server.session_families import authorize_sibling_source

            sibling_source = await asyncio.to_thread(
                authorize_sibling_source,
                request,
                body.sibling_source_id,
                user_id,
                conversation_store,
                permission_store,
                parent_id=body.parent_session_id,
                host_id=body.host_id,
                host_type=body.host_type,
            )
            if body.initial_items:
                raise OmnigentError(
                    "Siblings start a fresh conversation", code=ErrorCode.INVALID_INPUT
                )
            if (
                "project_id" in body.model_fields_set
                and body.project_id != sibling_source.project_id
            ):
                if not agent_sibling:
                    raise OmnigentError(
                        "Nested agents stay in their source session's project",
                        code=ErrorCode.INVALID_INPUT,
                    )
                # An agent that names another project gets a standalone session there;
                # the source and destination checks above still apply.
                body.sibling_source_id = None
            else:
                body.sibling_source_id = sibling_source.id
                body.project_id = sibling_source.project_id
        launching_task = None
        if source is not None:
            from omnigent.server.scheduled.run_sharing import launching_automation

            # An agent's launch from an automation run's tree joins that automation's runs.
            launching_task = await asyncio.to_thread(
                launching_automation,
                source,
                user_id=user_id,
                conversation_store=conversation_store,
                scheduled_task_store=getattr(request.app.state, "scheduled_task_store", None),
            )
        create = _create_validated_session(
            request,
            user_id,
            body,
            source=source,
            orchestration_source=orchestration_source,
            orchestrated_first_message=orchestrated_first_message,
            launching_task=launching_task,
        )
        if body.parent_session_id is not None:
            # A runner reconciles and retries its own timed-out child create, so
            # finishing an abandoned one would leave a duplicate child.
            return await create
        # A stored session gets its first input and launch even if the client
        # gives up, so a cancelled request never strands it half-made.
        return await _finish_despite_cancellation(create, name="create-session")

    async def _create_validated_session(
        request: Request,
        user_id: str | None,
        body: SessionCreateInput,
        *,
        source: Conversation | None,
        orchestration_source: str | None,
        orchestrated_first_message: str | None = None,
        launching_task: ScheduledTask | None,
        identity_source: str | None = None,
        propagate_identity_race: bool = False,
        conversation_id: str | None = None,
        created_by_session_id: str | None = None,
        created_by_project_id: str | None = None,
        created_by: Conversation | None = None,
        suppress_default_public: bool = False,
        discussion_seat_id: str | None = None,
    ) -> SessionResponse | JSONResponse:
        """Store, grant, and launch a session from a validated JSON create *body*.

        When another start of the same project identity bound its session first, the
        new one is retired unstarted, its input goes to that session, and that
        session is returned.

        :param identity_source: The verified agent session a server route starts a
            project identity's session for.
        """
        creation_metadata(parent_session_id=body.parent_session_id, host_type=body.host_type)
        # A create that stops before it is seeded leaves no session. Only a child
        # create stops with its request; a cancelled top-level create runs to its end.
        seeded = SeededChoice()
        seed_cancelled = False
        handoff: asyncio.Future[None] | None = None
        try:
            async with (
                _admit_child_create(
                    request,
                    user_id=user_id,
                    parent_session_id=body.parent_session_id,
                    sub_agent_name=body.sub_agent_name,
                    host_id=body.host_id,
                    orchestration_source=orchestration_source,
                    discussion_seat=discussion_seat_id is not None,
                ) as hold,
                _create_undone_on_failure(
                    undo_cancelled=body.parent_session_id is not None
                ) as unreturned,
            ):
                resp, conv, resolved_body = await _create_session_from_existing_agent(
                    conversation_store,
                    agent_store,
                    runner_router,
                    body,
                    request,
                    agent_cache=agent_cache,
                    user_id=user_id,
                    permission_store=permission_store,
                    liveness_lookup=liveness_lookup,
                    file_store=file_store,
                    artifact_store=artifact_store,
                    background_title_coordinator=background_title_coordinator,
                    project_store=project_store,
                    host_load_hold=hold,
                    conversation_id=conversation_id,
                    created_by_session_id=(
                        created_by_session_id
                        if created_by_session_id is not None
                        else (source.id if source is not None else None)
                    ),
                    created_by_project_id=(
                        created_by_project_id
                        if created_by_project_id is not None
                        else (source.project_id if source is not None else None)
                    ),
                    created_by_scheduled_task_id=(
                        source.labels.get(SCHEDULED_TASK_ORIGIN_LABEL_KEY)
                        if source is not None
                        else None
                    ),
                    created_by=created_by if created_by is not None else source,
                    launched_by_scheduled_task_id=(
                        launching_task.id if launching_task is not None else None
                    ),
                    mute_launched_session=(
                        launching_task is not None and not launching_task.notifications
                    ),
                    on_persisted=unreturned.persisted,
                    on_committed=unreturned.committed,
                    defer_until_seeded=seeded.defer,
                    identity_source_session_id=identity_source,
                    discussion_seat_id=discussion_seat_id,
                )
                from omnigent.server.session_choice import SLOT_LABEL

                if conv is not None and conv.labels.get(SLOT_LABEL, "").startswith("queued@"):
                    hold = hold or HostLoadHold(conv.labels[SLOT_LABEL].split("@")[1], time.time())
                _terminal_first_create = (
                    hold is None
                    and conv is not None
                    and body.host_id is not None
                    and conv.labels.get(_CLAUDE_NATIVE_UI_LABEL_KEY)
                    == _CLAUDE_NATIVE_UI_LABEL_VALUE
                )
                if _terminal_first_create:
                    _publish_terminal_pending(resp.id, True)
                    unreturned.terminal_pending = True
                _rc = await _get_runner_client(
                    resp.id,
                    runner_router,
                    conversation=conv,
                )
                if _rc is not None and conv is not None and hold is None:
                    initializer = getattr(request.app.state, "runner_session_initializer", None)
                    initialized = False
                    if initializer is not None and conv.runner_id is not None:
                        try:
                            archive_states = await runner_archive_states_for_conversation(
                                conv, conversation_store
                            )
                            await initializer.initialize(
                                conv,
                                _rc,
                                timeout=_RUNNER_SESSION_INIT_TIMEOUT_S,
                                suppress_recovery_turn=True,
                                archive_states=archive_states,
                            )
                            initialized = True
                        except Exception:
                            _logger.warning(
                                "Runner session initialization failed for session %s; "
                                "falling back to the direct notify",
                                resp.id,
                                exc_info=True,
                            )
                    if not initialized:
                        init_body = await _session_init_notify_body(
                            conv, request, suppress_recovery_turn=True
                        )
                        try:
                            await _rc.post(
                                "/v1/sessions",
                                json=await with_session_instructions(init_body, conv),
                                timeout=10.0,
                            )
                        except (httpx.HTTPError, ConnectionError):
                            _logger.warning(
                                "Failed to notify runner about session %s",
                                resp.id,
                                exc_info=True,
                            )
                # Grant the creator ownership BEFORE any host launch so the
                # launch's session-ownership check (shared with
                # POST /v1/hosts/{host_id}/runners via resolve_host_launch)
                # sees the grant.
                if permission_store is not None and user_id is not None:
                    # Joined, so a create undone after a cancellation deletes the grant too.
                    with creation_stage("create_identity_ms"):
                        await to_thread_joined(permission_store.ensure_user, user_id)
                    with creation_stage("create_acl_ms"):
                        grant = await to_thread_joined(
                            permission_store.grant,
                            user_id,
                            resp.id,
                            LEVEL_OWNER,
                        )
                    resp.permission_level = grant.level
                session_live_state.note_liveness_edge(resp.id)
                if launching_task is not None and conv is not None and source is not None:
                    from omnigent.server.scheduled.run_sharing import share_launched_session

                    # Before the first input is saved: a sandbox host's recovery may deliver it at
                    # once, and the worker's own launches need these grants. A failed save deletes
                    # the session with its grants, and recipients' lists drop it.
                    await share_launched_session(
                        launching_task,
                        conv,
                        launched_from_root=source.root_conversation_id,
                        managed=resolved_body.host_type == "managed",
                        permission_store=permission_store,
                        app_state=request.app.state,
                        host_registry=getattr(request.app.state, "host_registry", None),
                    )
                if (
                    conv is not None
                    and getattr(request.app.state, "attention_hub", None) is not None
                ):
                    from omnigent.server.attention.star import maybe_enqueue_star_list_for_app

                    await asyncio.to_thread(
                        maybe_enqueue_star_list_for_app,
                        request.app.state,
                        conv,
                        owner_id=user_id,
                    )
                await _accept_initial_input(
                    request, resp.id, body.initial_input, user_id, source=source
                )
                if (
                    hold is None
                    and resolved_body.host_type == "managed"
                    and resp.runner_id is None
                ):
                    handoff = asyncio.get_running_loop().create_future()
                    _managed_launch_handoffs[handoff] = (
                        contextvars.copy_context(),
                        getattr(request.app.state, "startup_inputs", None),
                        resp.id,
                    )
                if conv is not None and PROJECT_IDENTITY_PENDING_LABEL_KEY in conv.labels:
                    await to_thread_joined(
                        request.app.state.factory.finish_identity_session_start, resp.id
                    )
                    resp.labels.pop(PROJECT_IDENTITY_PENDING_LABEL_KEY, None)
                if orchestrated_first_message is None:
                    try:
                        await seeded.finish(resp.session_choice)
                    except asyncio.CancelledError:
                        # Finalization joined after the first input committed. Give
                        # the owned row its launch handoff before reporting cancellation.
                        seed_cancelled = True
            # Managed host: schedule a BACKGROUND sandbox provision bound
            # to this session and return immediately — provisioning takes
            # tens of seconds and must not block the create POST. The
            # background task binds host + workspace to the session row
            # and launches the runner once the sandbox host registers; a
            # message POST racing the provision rendezvouses on the
            # tracker entry registered here (see post_event). Config
            # problems and malformed repo workspaces still fail the POST
            # synchronously.
            launch_host_id = resp.host_id
            try:
                if handoff is not None:
                    # The owned session and its first input have committed. Request
                    # cancellation must not interrupt the writes before task creation.
                    await await_joined(
                        _schedule_managed_launch(
                            request,
                            session_id=resp.id,
                            agent_id=conv.agent_id if conv is not None else None,
                            user_id=user_id,
                            sandbox_provider=resolved_body.sandbox_provider,
                            workspaces=resolved_body.managed_repo_workspaces(),
                            requested_host_id=resolved_body.requested_host_id,
                            handoff=handoff,
                        )
                    )
            finally:
                # Push the new session to this user's other open tabs (see the
                # multipart path above for the rationale) once its managed labels
                # are written, so a tab that lists it on this push sees the row the
                # create returns. Still pushed when the managed guard fails: the
                # owned row stays visible either way (see the grant above).
                _announce_session_added(user_id, resp.id)
        except IdentitySessionTaken as taken:
            await _accept_initial_input(
                request, taken.winner_id, body.initial_input, user_id, first=False, source=source
            )
            if propagate_identity_race:
                from omnigent.factory.runtime import IdentitySessionLive

                raise IdentitySessionLive("Identity", taken.winner_id) from taken
            return await _get_session_snapshot(
                conversation_store,
                taken.winner_id,
                agent_store=agent_store,
                agent_cache=agent_cache,
                liveness_lookup=liveness_lookup,
                request=request,
            )

        finally:
            if handoff is not None:
                _managed_launch_handoffs.pop(handoff)
                if not handoff.done():
                    handoff.set_result(None)

        # Host launch: if a host is targeted (caller-supplied or
        # managed) and no runner is bound yet, authorize (caller must
        # own the host AND the session), atomically bind, then launch.
        # Same authorization path as POST /v1/hosts/{host_id}/runners.
        with creation_stage("create_host_launch_ms"):
            if hold is None and launch_host_id is not None and resp.runner_id is None:
                launched = await _bind_and_launch_on_caller_host(
                    request,
                    user_id=user_id,
                    session_id=resp.id,
                    host_id=launch_host_id,
                    # Already written by _create_session_from_existing_agent;
                    # only runner_id still needs the atomic set inside.
                    workspace=resp.workspace,
                    # Already canonical (see _resolve_harness).
                    harness=resp.harness,
                    conversation=conv,
                )
                if launched is not None:
                    runner_id, launch_failed = launched
                    if launch_failed and _terminal_first_create:
                        # The runner never booted, so its pending=False clear
                        # will never fire. Clear the spin-up flag here so a
                        # failed launch doesn't strand the Terminal-pill
                        # spinner. No-op when we never set it.
                        _publish_terminal_pending(resp.id, False)
                    resp.runner_id = runner_id
                    resp.host_id = launch_host_id

        # Default-public grant only once every launch step has been accepted, so a
        # rejected request never leaves a public session behind. Sub-agent
        # children follow their parent's grants instead.
        if (
            user_id is not None
            and body.parent_session_id is None
            and orchestration_source is None
            and body.sibling_source_id is None
            and not suppress_default_public
        ):
            await _grant_default_public(
                request.app.state,
                permission_store,
                resp.id,
                managed=body.host_type == "managed",
                workspace=conv.workspace if conv is not None else None,
                host_id=launch_host_id,
            )
        initial_peer_result: dict[str, Any] | None = None
        if source is not None and orchestrated_first_message is not None:
            from omnigent.server.user_preferences_store import read_collab_settings

            assert peer_send is not None
            settings = await asyncio.to_thread(
                read_collab_settings,
                getattr(request.app.state, "user_preferences_store", None),
                user_id,
            )
            try:
                delivery = peer_send(
                    sender=source,
                    receiver_id=resp.id,
                    text=orchestrated_first_message,
                    correlation_id=None,
                    wait_seconds=settings.undelivered_ttl_s,
                    request=request,
                )
                result = await seeded.send(delivery, resp.session_choice)
            except (OmnigentError, HTTPException) as exc:
                result = {
                    "disposition": "refused",
                    "reason": exc.message if isinstance(exc, OmnigentError) else str(exc.detail),
                }
            from omnigent.server.session_orchestration import orchestration_peer_acknowledgement

            initial_peer_result = orchestration_peer_acknowledgement(result)
        if body.sibling_source_id is not None and conv is not None:
            from omnigent.server.session_families import project_families

            _, families = await asyncio.to_thread(
                project_families, conversation_store, permission_store, [conv], user_id
            )
            resp.family = families.get(conv.id)
        add_audit_attrs(session_id=resp.id, agent=resp.agent_id)
        create_presentation(
            request, resp, hold.host_id if hold else (resp.effective_host_id or resp.host_id)
        )
        if (
            conv is not None
            and (load_queue := getattr(request.app.state, "host_load_queue", None)) is not None
        ):
            load_queue.schedule_for_conversation(request.app, conv)
        if seed_cancelled:
            raise asyncio.CancelledError
        if initial_peer_result is not None:
            return JSONResponse(
                {**resp.model_dump(mode="json"), "initial_message": initial_peer_result},
                status_code=201,
            )
        return resp

    async def create_session_for_person(
        request: Request,
        user_id: str | None,
        body: SessionCreateInput,
        *,
        identity_source: str | None = None,
        conversation_id: str | None = None,
        created_by_session_id: str | None = None,
        created_by_project_id: str | None = None,
        suppress_default_public: bool = False,
        discussion_seat_id: str | None = None,
    ) -> SessionResponse:
        """Create a top-level session from *body* for *user_id*'s own request.

        It takes no creator's placement or mode. A runner's request is refused unless
        the caller verified its source session and passes it as *identity_source*,
        to start a project identity's session with only that identity's settings,
        or *discussion_seat_id* when creating a discussion seat child.
        """
        if request_from_agent(request) and identity_source is None and discussion_seat_id is None:
            raise OmnigentError(
                "Only a person's request can start this session", code=ErrorCode.FORBIDDEN
            )
        reject_proactive_agent_id(body.agent_id)
        create = _create_validated_session(
            request,
            user_id,
            body,
            source=None,
            orchestration_source=None,
            launching_task=None,
            identity_source=identity_source,
            propagate_identity_race=True,
            conversation_id=conversation_id,
            created_by_session_id=created_by_session_id,
            created_by_project_id=created_by_project_id,
            suppress_default_public=suppress_default_public,
            discussion_seat_id=discussion_seat_id,
        )
        if body.parent_session_id is not None:
            return cast(SessionResponse, await create)
        return cast(
            SessionResponse,
            await _finish_despite_cancellation(create, name="create-session"),
        )

    if register_session_create is not None:
        register_session_create(create_session_for_person)

    async def _create_bundled_session_from_multipart(
        request: Request,
        user_id: str | None,
    ) -> CreatedSessionResponse:
        """
        Handle multipart ``POST /v1/sessions`` with inline agent upload.

        :param request: FastAPI request containing ``metadata`` and
            ``bundle`` form parts.
        :param user_id: Authenticated caller, e.g.
            ``"alice@example.com"``. Used to authorize
            ``metadata.parent_session_id`` and enforce
            runner ownership on parent inheritance.
        :returns: :class:`CreatedSessionResponse` with the new
            session id.
        :raises HTTPException: 422 when a required multipart part is
            absent.
        :raises OmnigentError: If metadata or bundle validation
            fails, or ``parent_session_id`` fails authorization.
        """
        if artifact_store is None:
            raise OmnigentError(
                "artifact store is not configured",
                code=ErrorCode.INTERNAL_ERROR,
            )
        form = await request.form()
        metadata = form.get("metadata")
        bundle = form.get("bundle")
        missing = [
            _multipart_missing_detail(field)
            for field, value in (("metadata", metadata), ("bundle", bundle))
            if value is None
        ]
        if missing:
            raise HTTPException(status_code=422, detail=missing)
        if not isinstance(metadata, str):
            raise HTTPException(status_code=422, detail=[_multipart_missing_detail("metadata")])
        if not isinstance(bundle, StarletteUploadFile):
            raise HTTPException(status_code=422, detail=[_multipart_missing_detail("bundle")])
        parsed_metadata = _parse_session_create_metadata(metadata)
        await scope_session_create(request, parsed_metadata)
        if parsed_metadata.sibling_source_id is not None:
            from omnigent.server.session_families import authorize_sibling_source

            sibling_source = await asyncio.to_thread(
                authorize_sibling_source,
                request,
                parsed_metadata.sibling_source_id,
                user_id,
                conversation_store,
                permission_store,
                parent_id=parsed_metadata.parent_session_id,
                host_id=parsed_metadata.host_id,
                host_type=parsed_metadata.host_type,
            )
            if (
                "project_id" in parsed_metadata.model_fields_set
                and parsed_metadata.project_id != sibling_source.project_id
            ):
                raise OmnigentError(
                    "Nested agents stay in their source session's project",
                    code=ErrorCode.INVALID_INPUT,
                )
            parsed_metadata.sibling_source_id = sibling_source.id
            parsed_metadata.project_id = sibling_source.project_id
        creation_metadata(
            parent_session_id=parsed_metadata.parent_session_id,
            host_type=parsed_metadata.host_type,
        )
        from omnigent.server.routes._session_create_validation import (
            resolve_project_session_create,
            server_sandbox_providers,
            session_creation_source_tier,
            validate_session_model_metadata,
        )

        if (
            parsed_metadata.sibling_source_id is None
            and "git" not in parsed_metadata.model_fields_set
        ):
            # Ordinary uploads choose worktrees in their separate runner launch.
            parsed_metadata = parsed_metadata.model_copy(update={"git": None})
        request_fields_set = parsed_metadata.model_fields_set
        explicit_project_label = "omni_project" in parsed_metadata.labels
        bundle_bytes = await bundle.read()
        # The lead Agent's saved speed is an explicit launch value. Seed it
        # before resolving project defaults so an inherited tier cannot be
        # rejected against the catalog or overwrite the saved spec.
        calling_warnings: list[str] = []
        spec = await asyncio.to_thread(
            validate_agent_bundle,
            bundle_bytes,
            enforce_handler_allowlist=True,
        )
        from omnigent.server.permission_tiers import (
            TIER_HARNESSES,
            agent_originated_create,
            configured_acp_default_tier,
            creation_permission_tier,
            is_acp_permission_harness,
            require_permission_protocol,
            supports_delegated_acp_tier,
        )

        require_permission_protocol(request, harness=spec.executor.harness_kind)
        if (
            parsed_metadata.permission_tier is not None
            and spec.executor.harness_kind not in TIER_HARNESSES
            and spec.executor.harness_kind != "antigravity-native"
            and not is_acp_permission_harness(spec.executor.harness_kind)
        ):
            raise OmnigentError(
                "permission_tier is only supported by Pi and Antigravity sessions",
                code=ErrorCode.INVALID_INPUT,
            )
        _, effort = validate_session_model_metadata(
            model_override=parsed_metadata.model_override,
            reasoning_effort=(
                parsed_metadata.reasoning_effort
                if "reasoning_effort" in request_fields_set
                else spec.executor.reasoning_effort
            ),
            harness=spec.executor.harness_kind,
            allow_codex_persistent="reasoning_effort" in request_fields_set,
        )
        if effort != parsed_metadata.reasoning_effort:
            parsed_metadata = parsed_metadata.model_copy(update={"reasoning_effort": effort})
        spec_speed = spec.executor.config.get("service_tier")
        if SPEED_TIER_LABEL_KEY not in parsed_metadata.labels and valid_speed_tier(
            spec_speed, spec.executor.harness_kind
        ):
            parsed_metadata = parsed_metadata.model_copy(
                update={"labels": {**parsed_metadata.labels, SPEED_TIER_LABEL_KEY: spec_speed}}
            )
        _reject_model_resolution_label_seed(parsed_metadata.labels)
        project_resolution = await resolve_project_session_create(
            body=parsed_metadata,
            user_id=user_id,
            project_store=project_store,
            binding_store=getattr(request.app.state, "project_host_binding_store", None),
            feature_flags=getattr(request.app.state, "feature_flags", None),
            host_store=getattr(request.app.state, "host_store", None),
            launchable_sandbox_providers=server_sandbox_providers(request),
        )
        parsed_metadata = project_resolution.body
        await _check_initial_input(request, parsed_metadata.initial_input)
        if parsed_metadata.requested_host_id is not None:
            await _check_requested_host_id(request, parsed_metadata.requested_host_id, user_id)
        creation_metadata(
            parent_session_id=parsed_metadata.parent_session_id,
            host_type=parsed_metadata.host_type,
        )
        _strip_succession_operation_labels(parsed_metadata.labels)
        _reject_reserved_cost_control_label_seed(parsed_metadata.labels)
        from omnigent.server.permission_tiers import strip_creation_permission_labels
        from omnigent.tools.browser_agent_tools import apply_browser_agent_tools_creation_labels

        strip_creation_permission_labels(parsed_metadata.labels)
        _reject_server_reserved_label_seed(
            parsed_metadata.labels, at_creation=True, allow_model_resolution=True
        )
        _scope_muted_label_seed(parsed_metadata.labels, user_id)
        apply_browser_agent_tools_creation_labels(parsed_metadata.labels, request.headers)

        inherited_runner_id: str | None = None
        parent_conv: Conversation | None = None
        if parsed_metadata.parent_session_id is not None:
            parent_conv, inherited_runner_id = await _authorize_bundled_parent_and_inherit_runner(
                parsed_metadata.parent_session_id,
                user_id=user_id,
                permission_store=permission_store,
                conversation_store=conversation_store,
                runner_router=runner_router,
            )
            if parent_conv is None:
                raise _session_not_found()
            if "project_id" not in request_fields_set and project_store is not None:
                parent_project_id = parent_conv.project_id if parent_conv is not None else None
                if (
                    parent_project_id is not None
                    and await asyncio.to_thread(
                        project_store.get, parent_project_id, user_id=user_id
                    )
                    is not None
                ):
                    parsed_metadata = parsed_metadata.model_copy(
                        update={"project_id": parent_project_id}
                    )
        from omnigent.server.routes._session_create_validation import (
            load_effort_catalog,
            preserve_acp_harness,
            require_session_effort,
        )
        from omnigent.server.routes.scheduled_task_permissions import request_from_agent

        bundle_effort_harness = preserve_acp_harness(spec.executor.harness_kind, spec=spec)
        bundle_effort_source: EffortSource | None = (
            "explicit"
            if "reasoning_effort" in request_fields_set and effort is not None
            else ("agent_spec" if effort is not None else None)
        )
        bundle_catalog = await load_effort_catalog(
            catalog_store=getattr(request.app.state, "host_model_catalog_cache_store", None),
            host_id=parsed_metadata.host_id,
            harness=bundle_effort_harness,
        )
        is_agent_bundle_start = agent_originated_create(request.headers) or request_from_agent(
            request
        )
        effort, bundle_effort_source = require_session_effort(
            agent_label=spec.name,
            harness=bundle_effort_harness,
            model=parsed_metadata.model_override or spec.executor.model,
            reasoning_effort=effort,
            effort_source=bundle_effort_source,
            catalog_models=bundle_catalog,
            enforce=is_agent_bundle_start,
            allow_codex_persistent="reasoning_effort" in request_fields_set,
        )
        if effort != parsed_metadata.reasoning_effort:
            parsed_metadata = parsed_metadata.model_copy(update={"reasoning_effort": effort})
        sandbox_profile = await prepare_profile(
            request,
            parsed_metadata,
            user_id=user_id,
            inherited_session_id=parsed_metadata.parent_session_id,
        )
        if sandbox_profile is not None and parsed_metadata.host_type == "managed":
            parsed_metadata = parsed_metadata.model_copy(
                update={"sandbox_provider": sandbox_profile["provider"]}
            )

        parsed_metadata = parsed_metadata.model_copy(
            update={
                "labels": {
                    **parsed_metadata.labels,
                    **(
                        {EFFORT_SOURCE_LABEL_KEY: bundle_effort_source}
                        if bundle_effort_source is not None
                        and EFFORT_SOURCE_LABEL_KEY not in parsed_metadata.labels
                        else {}
                    ),
                    CLIENT_SURFACE_LABEL_KEY: resolve_session_surface(
                        request.headers,
                        parent_labels=parent_conv.labels if parent_conv is not None else None,
                        requested_labels=parsed_metadata.labels,
                    ),
                }
            }
        )

        from omnigent.server.session_mcp_selection import resolve_session_mcp_selection

        mcp_selection = resolve_session_mcp_selection(
            getattr(request.app.state, "mcp_registry", None),
            spec,
            user_id,
            explicit_services=(
                parsed_metadata.mcp_registry_services
                if "mcp_registry_services" in request_fields_set
                else None
            ),
        )

        if parsed_metadata.mcp_registry_services:
            from omnigent.mcp_selection import registry_selection_labels, selected_mcp_spec
            from omnigent.server.routes.session_mcp_servers import _require_registry_service

            for service_id in parsed_metadata.mcp_registry_services:
                _require_registry_service(request, service_id, user_id)
            labels = {
                **parsed_metadata.labels,
                **registry_selection_labels(spec, parsed_metadata.mcp_registry_services),
            }
            parsed_metadata = parsed_metadata.model_copy(update={"labels": labels})
            spec = selected_mcp_spec(spec, labels)

        from omnigent.factory.role_launch import role_requires_approval

        if parent_conv is not None and role_requires_approval(parent_conv.labels):
            from omnigent.factory.agent_rules import role_spec_launch_args

            role_spec_launch_args(
                spec,
                parsed_metadata.labels,
                parsed_metadata.terminal_launch_args,
                "This role's child",
            )
        # Caller-supplied external host: validate the workspace against
        # the uploaded spec's os_env boundary BEFORE creating the row
        # (mirroring the JSON path — a bad workspace never produces a
        # session) and persist the canonical path the host returned.
        os_env = getattr(spec, "os_env", None)
        spec_cwd = getattr(os_env, "cwd", None) if os_env is not None else None
        if parsed_metadata.host_id is not None:
            from omnigent.server.routes._session_create_validation import (
                validate_uploaded_bundle_host_workspace,
            )

            canonical_workspace = await validate_uploaded_bundle_host_workspace(
                user_id=user_id,
                host_id=parsed_metadata.host_id,
                workspace=parsed_metadata.workspace,
                spec_cwd=spec_cwd,
                host_store=getattr(request.app.state, "host_store", None),
                host_registry=getattr(request.app.state, "host_registry", None),
            )
            parsed_metadata = parsed_metadata.model_copy(update={"workspace": canonical_workspace})

        # Shared with the JSON create: a child created without an explicit
        # workspace keeps its directory and takes the parent's worktree;
        # everything else launches at the target.
        inherit_parent: Conversation | None = None
        if (
            parsed_metadata.parent_session_id is not None
            and "workspace" not in request_fields_set
            and parent_conv is not None
        ):
            inherit_parent = parent_conv
        _, placed_worktree = _place_project_session(
            target=parsed_metadata.workspace,
            git_used=False,
            parent=inherit_parent,
        )
        bound_branch: str | None = None
        if inherit_parent is None and parsed_metadata.host_id is not None:
            from omnigent.server.routes._host_worktree import (
                WORKTREE_ROOT_LABEL_KEY,
                existing_linked_worktree,
                refresh_worktree_admission_fence,
                worktree_root_fingerprint,
            )

            registry = getattr(request.app.state, "host_registry", None)
            bound = await existing_linked_worktree(
                host_registry=registry,
                host_id=parsed_metadata.host_id,
                workspace=parsed_metadata.workspace,
            )
            if bound is not None:
                placed_worktree, bound_branch = bound
                conn = registry.get(parsed_metadata.host_id) if registry is not None else None
                if registry is not None and conn is not None:
                    await refresh_worktree_admission_fence(
                        host_registry=registry,
                        host_conn=conn,
                        conversation_store=conversation_store,
                        host_id=parsed_metadata.host_id,
                        workspace=placed_worktree,
                        branch=bound_branch,
                    )
                parsed_metadata = parsed_metadata.model_copy(
                    update={
                        "labels": {
                            **(parsed_metadata.labels or {}),
                            WORKTREE_ROOT_LABEL_KEY: worktree_root_fingerprint(placed_worktree),
                        }
                    }
                )
        from omnigent.mcp_selection import selected_mcp_spec
        from omnigent.server.runtime_compatibility import registry_services, uses_tcp_egress

        services = registry_services(spec)
        tcp_egress_required = uses_tcp_egress(spec)
        runtime_host_id = parsed_metadata.host_id
        if (
            runtime_host_id is None
            and inherited_runner_id
            and parent_conv is not None
            and (tcp_egress_required or services or mcp_selection.labels)
        ):
            from omnigent.runner.routing import routing_host_id

            runtime_host_id = await asyncio.to_thread(
                routing_host_id, parent_conv, conversation_store
            )
        mcp_selection = await asyncio.to_thread(
            mcp_selection.for_runtime,
            authored_services=services,
            tcp_egress_required=tcp_egress_required,
            host_id=runtime_host_id,
            runner_id=inherited_runner_id,
            host_registry=getattr(request.app.state, "host_registry", None),
            tunnel_registry=getattr(request.app.state, "tunnel_registry", None),
            runner_router=runner_router,
        )
        if mcp_selection.labels:
            parsed_metadata = parsed_metadata.model_copy(
                update={"labels": {**(parsed_metadata.labels or {}), **mcp_selection.labels}}
            )
            spec = selected_mcp_spec(spec, mcp_selection.labels)

        from omnigent.server.routes.sandbox_inference import prepare_create_inference

        bundle_host_id = parsed_metadata.host_id or (
            effective_host_id(conversation_store, parent_conv) if parent_conv is not None else None
        )
        bundle_calling_permission: str | None = None
        if is_acp_permission_harness(spec.executor.harness_kind):
            from omnigent.server.routes._session_create_validation import resolve_create_calling

            project = None
            if parsed_metadata.project_id is not None and project_store is not None:
                project = await asyncio.to_thread(
                    project_store.get, parsed_metadata.project_id, user_id=user_id
                )
            # The uploaded bundle is the explicit agent; only its omitted
            # model/effort fields inherit the matching ACP row.
            explicit = {
                **parsed_metadata.model_dump(),
                "agent_id": None,
                "harness_override": spec.executor.harness_kind,
            }
            explicit_fields = set(request_fields_set) | {"agent_id", "harness_override"}
            spec_model_mapped = False
            if (
                spec.executor.model is not None
                and "model_override" not in explicit_fields
                and parsed_metadata.host_type != "managed"
            ):
                prefs_store = getattr(request.app.state, "user_preferences_store", None)
                if prefs_store is not None and hasattr(prefs_store, "read_agent_controls"):
                    from omnigent.agent_controls import effective_controls
                    from omnigent.server.model_resolution import read_provider_groups

                    raw_controls_doc, controls_unreadable = await asyncio.to_thread(
                        prefs_store.read_agent_controls, user_id or RESERVED_USER_LOCAL
                    )
                    controls_doc = None if controls_unreadable else raw_controls_doc
                    groups = await asyncio.to_thread(
                        read_provider_groups, prefs_store, user_id or RESERVED_USER_LOCAL
                    )
                    spec_model_mapped = (
                        effective_controls(
                            spec.executor.harness_kind, controls_doc, provider_groups=groups
                        ).map_model(spec.executor.model)
                        != spec.executor.model
                    )
            if spec.executor.model is not None:
                if spec_model_mapped:
                    explicit["model_override"] = spec.executor.model
                explicit_fields.add("model_override")
            if spec.executor.reasoning_effort is not None:
                if spec_model_mapped and "reasoning_effort" not in explicit_fields:
                    explicit["reasoning_effort"] = spec.executor.reasoning_effort
                explicit_fields.add("reasoning_effort")
            resolution = await resolve_create_calling(
                request=request,
                user_id=user_id,
                project=project,
                host_id=bundle_host_id,
                explicit=explicit,
                explicit_fields=explicit_fields,
                path_label="POST /v1/sessions (bundle)",
                parent_session_id=parsed_metadata.parent_session_id,
                warnings=calling_warnings,
                apply_model_map=parsed_metadata.host_type != "managed",
                host_from_parent=parsed_metadata.host_id is None and parent_conv is not None,
            )
            bundle_calling_permission = resolution.permission
            mapped_notes = [
                note
                for note in resolution.notes
                if note.get("outcome") == "mapped" or "target" in note
            ]
            updates: dict[str, Any] = {}
            if ("model_override" not in explicit_fields and resolution.model is not None) or (
                mapped_notes
                and resolution.model is not None
                and resolution.model != parsed_metadata.model_override
            ):
                updates["model_override"] = resolution.model
            if "reasoning_effort" not in explicit_fields and resolution.effort is not None:
                updates["reasoning_effort"] = resolution.effort
            if mapped_notes:
                from omnigent.server.model_resolution import resolution_labels

                updates["labels"] = {
                    **parsed_metadata.labels,
                    **resolution_labels(mapped_notes),
                }
            if updates:
                parsed_metadata = parsed_metadata.model_copy(update=updates)

        from omnigent.server.model_resolution import notes_from_labels
        from omnigent.server.routes.sandbox_inference import configured_snapshot

        bundle_labels = dict(parsed_metadata.labels or {})
        inference_snapshot, inference_model = await prepare_create_inference(
            request,
            parsed_metadata,
            spec,
            user_id,
            conversation_store,
            model_override=parsed_metadata.model_override,
            labels=bundle_labels,
            warnings=calling_warnings,
        )
        if bundle_labels != parsed_metadata.labels:
            parsed_metadata = parsed_metadata.model_copy(update={"labels": bundle_labels})
        if (
            configured_snapshot(inference_snapshot)
            and inference_model is not None
            and (
                is_acp_permission_harness(spec.executor.harness_kind)
                or any(
                    note.get("outcome") == "mapped" for note in notes_from_labels(bundle_labels)
                )
            )
        ):
            parsed_metadata = parsed_metadata.model_copy(
                update={"model_override": inference_model}
            )
        if (
            not is_acp_permission_harness(spec.executor.harness_kind)
            and not configured_snapshot(inference_snapshot)
            and parsed_metadata.host_type != "managed"
        ):
            from omnigent.server.custom_agent_bundles import project_members

            bundle_model = (
                parsed_metadata.model_override
                or spec.executor.model
                or (spec.llm.model if spec.llm is not None else None)
            )
            prefs_store = getattr(request.app.state, "user_preferences_store", None)
            catalog_store = getattr(request.app.state, "host_model_catalog_cache_store", None)
            if bundle_model and len(project_members(spec)) < 2 and prefs_store is not None:
                from omnigent.agent_controls import effective_controls
                from omnigent.server.model_resolution import (
                    ResolutionContext,
                    read_provider_groups,
                )

                raw_controls_doc, controls_unreadable = await asyncio.to_thread(
                    prefs_store.read_agent_controls, user_id or RESERVED_USER_LOCAL
                )
                controls_doc = None if controls_unreadable else raw_controls_doc
                groups = await asyncio.to_thread(
                    read_provider_groups, prefs_store, user_id or RESERVED_USER_LOCAL
                )
                mapped_target = effective_controls(
                    spec.executor.harness_kind, controls_doc, provider_groups=groups
                ).map_model(bundle_model)
                if mapped_target != bundle_model:
                    records = (
                        await asyncio.to_thread(catalog_store.list, [bundle_host_id])
                        if bundle_host_id is not None and catalog_store is not None
                        else []
                    )
                    bundle_ctx = ResolutionContext(
                        bundle_host_id or "",
                        {row["harness"]: row for row in records},
                        groups,
                        controls=controls_doc,
                    )
                    bundle_setting = (
                        "explicit"
                        if parsed_metadata.model_override is not None
                        else "agent_default"
                    )
                    bundle_ev = bundle_ctx.resolve(
                        spec.executor.harness_kind, bundle_model, bundle_setting
                    )
                    if bundle_ev.target is not None and bundle_ev.outcome in {
                        "missing",
                        "unverified",
                    }:
                        location = (
                            f"host {bundle_host_id!r}"
                            if bundle_host_id is not None
                            else "no host catalog"
                        )
                        raise OmnigentError(
                            f"Model {bundle_ev.target!r} (from mapping {bundle_ev.saved} \u2192 "
                            f"{bundle_ev.target}) could not be verified ({location}, "
                            f"{spec.executor.harness_kind}).",
                            code=ErrorCode.INVALID_INPUT,
                        )
                    bundle_updates: dict[str, Any] = {}
                    if (
                        bundle_ev.model != bundle_model
                        and (
                            parsed_metadata.model_override is not None
                            or bundle_ev.target is not None
                        )
                    ) or (
                        bundle_ev.target is not None
                        and bundle_ev.outcome == "mapped"
                        and parsed_metadata.model_override is None
                    ):
                        bundle_updates["model_override"] = bundle_ev.model
                    bundle_note_labels = bundle_ctx.labels()
                    if bundle_note_labels:
                        bundle_updates["labels"] = {
                            **(parsed_metadata.labels or {}),
                            **bundle_note_labels,
                        }
                    if bundle_updates:
                        parsed_metadata = parsed_metadata.model_copy(update=bundle_updates)
                        if "model_override" in bundle_updates:
                            inference_model = bundle_updates["model_override"]
                    calling_warnings.extend(bundle_ctx.warnings())
        if parsed_metadata.reasoning_effort == CODEX_PERSISTENT_EFFORT:
            from omnigent.server.routes._session_create_validation import (
                validate_codex_persistent_effort,
            )

            await validate_codex_persistent_effort(
                effort=parsed_metadata.reasoning_effort,
                harness=spec.executor.harness_kind,
                model=parsed_metadata.model_override,
                agent_default_model=(
                    spec.executor.model or (spec.llm.model if spec.llm is not None else None)
                ),
                host_id=None if parsed_metadata.host_type == "managed" else bundle_host_id,
                request=request,
            )
        from omnigent.models.model_catalog import spec_harness
        from omnigent.server.routes._session_harness_readiness import (
            require_codex_plan_launch_support,
            validate_create_harness_readiness,
        )

        await validate_create_harness_readiness(
            harness=spec_harness(spec),
            host_id=parsed_metadata.host_id,
            parent_session_id=parsed_metadata.parent_session_id,
            inherited_runner_id=inherited_runner_id,
            user_id=user_id,
            conversation_store=conversation_store,
            host_store=getattr(request.app.state, "host_store", None),
            parent=parent_conv,
        )
        # A joint-agent bundle freezes its member snapshot on the session now,
        # in the async section: the resolver may round-trip to the host catalog
        # for a member's "default" model, which the synchronous persistence
        # call must not do. A 1-member bundle resolves to no labels. A create
        # that names an owned library Agent (the interactive New Chat label)
        # takes that Agent's saved member hosts.
        member_project_config: dict[str, Any] | None = None
        if parsed_metadata.project_id is not None and project_store is not None:
            # Best-effort: a failed project read leaves the member chain to the
            # master layers instead of aborting an otherwise valid create.
            try:
                member_project = await asyncio.to_thread(
                    project_store.get, parsed_metadata.project_id, user_id=user_id
                )
            except Exception:
                _logger.warning(
                    "member snapshot: project lookup failed for %s; members use "
                    "their declared values and the master table",
                    parsed_metadata.project_id,
                    exc_info=True,
                )
            else:
                if member_project is not None:
                    member_project_config = member_project.config
        member_hosts = await _member_hosts_from_library_agent(
            template_id=(parsed_metadata.labels or {}).get("omnigent:agent-template-id"),
            owner=user_id,
            custom_agents_store=getattr(request.app.state, "custom_agents_store", None),
        )
        from omnigent.server.model_resolution import (
            agent_controls_document,
            read_provider_groups,
        )

        member_prefs = getattr(request.app.state, "user_preferences_store", None)
        member_labels = await _member_snapshot_labels(
            spec,
            host_id=parsed_metadata.host_id,
            host_store=getattr(request.app.state, "host_store", None),
            locked=launched_from_library_agent(parsed_metadata.labels),
            member_hosts=member_hosts,
            model_groups=await asyncio.to_thread(
                read_provider_groups,
                member_prefs,
                user_id or RESERVED_USER_LOCAL,
            ),
            # A member launches with the owner's rules applied at dispatch, so its
            # frozen snapshot carries the same target instead of a stale source id.
            model_controls=await asyncio.to_thread(
                agent_controls_document, member_prefs, user_id or RESERVED_USER_LOCAL
            ),
            project_config=member_project_config,
            master=await load_master(
                user_id,
                member_prefs,
                warnings=calling_warnings,
            ),
        )
        if member_labels:
            parsed_metadata = parsed_metadata.model_copy(
                update={"labels": {**parsed_metadata.labels, **member_labels}}
            )
        require_codex_plan_launch_support(
            harness=spec_harness(spec),
            host_id=parsed_metadata.host_id,
            labels=parsed_metadata.labels,
            host_registry=getattr(request.app.state, "host_registry", None),
        )
        bundle_harness = spec_harness(spec)
        agent_create = agent_originated_create(request.headers)
        acp_tier_enabled = False
        default_tier = (
            bundle_calling_permission
            if bundle_calling_permission is not None
            else project_resolution.permission
        )
        if is_acp_permission_harness(bundle_harness):
            from omnigent.session_default_modes import parse_acp_host_tier

            host_registry = getattr(request.app.state, "host_registry", None)
            permission_host_id = parsed_metadata.host_id or (
                effective_host_id(conversation_store, parent_conv) if parent_conv else None
            )
            calling_default_tier = parse_acp_host_tier(default_tier)
            configured_default_tier = configured_acp_default_tier(
                host_registry, permission_host_id, bundle_harness
            )
            acp_supported = configured_default_tier is not None or supports_delegated_acp_tier(
                host_registry, permission_host_id, bundle_harness, spec
            )
            default_tier = (
                calling_default_tier
                if calling_default_tier is not None
                else configured_default_tier
            )
            acp_tier_enabled = (
                parsed_metadata.permission_tier is not None
                or default_tier is not None
                or acp_supported
            )
        git_options = parsed_metadata.git
        if git_options is not None and git_options.existing_worktree:
            from omnigent.host.git_worktree import WorktreeError, validate_branch_name

            try:
                validate_branch_name(git_options.branch_name)
            except WorktreeError as exc:
                raise OmnigentError(exc.message, code=ErrorCode.INVALID_INPUT) from exc

        async def create(
            parsed_metadata: SessionCreateMetadata,
            *,
            placed_worktree: str | None = placed_worktree,
            bound_branch: str | None = bound_branch,
        ) -> CreatedSessionResponse:
            created_worktree_path: str | None = None

            async def remove_created_worktree() -> None:
                if (
                    created_worktree_path is not None
                    and parsed_metadata.host_id is not None
                    and bound_branch is not None
                ):
                    await _remove_session_worktree_best_effort(
                        host_id=parsed_metadata.host_id,
                        worktree_path=created_worktree_path,
                        branch=bound_branch,
                        delete_branch=git_options is None or not git_options.existing_branch,
                        host_registry=getattr(request.app.state, "host_registry", None),
                        reason="create-rollback",
                    )

            # The parent was authorized above; hold its check through the bundle
            # and conversation write, after other request validation completes.
            # A create that stops before it is seeded leaves nothing it made behind;
            # only a child create stops with its request.
            async with (
                _admit_child_create(
                    request,
                    user_id=user_id,
                    parent_session_id=parsed_metadata.parent_session_id,
                    sub_agent_name=None,
                    host_id=parsed_metadata.host_id,
                ) as hold,
                _create_undone_on_failure(
                    undo_cancelled=parsed_metadata.parent_session_id is not None
                ) as unreturned,
            ):
                unreturned.remove_worktree = remove_created_worktree
                if hold:
                    parsed_metadata = parsed_metadata.model_copy(
                        update={
                            "labels": {
                                **parsed_metadata.labels,
                                HOST_LOAD_LABEL: f"queued@{hold.host_id}",
                            }
                        }
                    )
                if git_options is not None:
                    from omnigent.host.git_worktree import WorktreeError, validate_branch_name

                    try:
                        validate_branch_name(git_options.branch_name)
                    except WorktreeError as exc:
                        raise OmnigentError(exc.message, code=ErrorCode.INVALID_INPUT) from exc
                    if git_options.existing_worktree:
                        bound_branch = git_options.branch_name
                    else:
                        from omnigent.server.user_preferences_store import (
                            read_worktree_path_template,
                        )

                        path_template = await asyncio.to_thread(
                            read_worktree_path_template,
                            getattr(request.app.state, "user_preferences_store", None),
                            user_id or RESERVED_USER_LOCAL,
                        )
                        project = (
                            await asyncio.to_thread(
                                project_store.get, parsed_metadata.project_id, user_id=user_id
                            )
                            if project_store is not None and parsed_metadata.project_id is not None
                            else None
                        )
                        source_repo = (
                            project_resolution.worktree_checkout or parsed_metadata.workspace
                        )
                        if parsed_metadata.host_id is None:
                            raise OmnigentError(
                                "Creating a worktree requires a target host.",
                                code=ErrorCode.INVALID_INPUT,
                            )
                        if source_repo != parsed_metadata.workspace:
                            from omnigent.server.routes._session_create_validation import (
                                validate_uploaded_bundle_host_workspace,
                            )

                            source_repo = await validate_uploaded_bundle_host_workspace(
                                user_id=user_id,
                                host_id=parsed_metadata.host_id,
                                workspace=source_repo,
                                spec_cwd=spec_cwd,
                                host_store=getattr(request.app.state, "host_store", None),
                                host_registry=getattr(request.app.state, "host_registry", None),
                            )
                        created_worktree = await _create_session_worktree(
                            host_id=parsed_metadata.host_id,
                            source_repo=source_repo,
                            git=git_options,
                            request=request,
                            entry=project_resolution.worktree_entry,
                            path_template=path_template,
                            project=project,
                        )
                        placed_worktree = created_worktree.worktree_path
                        bound_branch = created_worktree.branch
                        created_worktree_path = placed_worktree
                        from omnigent.server.routes._host_worktree import (
                            WORKTREE_ROOT_LABEL_KEY,
                            worktree_root_fingerprint,
                        )

                        parsed_metadata = parsed_metadata.model_copy(
                            update={
                                "workspace": created_worktree.workspace or placed_worktree,
                                "labels": {
                                    **parsed_metadata.labels,
                                    WORKTREE_ROOT_LABEL_KEY: worktree_root_fingerprint(
                                        placed_worktree
                                    ),
                                },
                            }
                        )
                with creation_stage("create_persistence_ms"):
                    metadata = parsed_metadata
                    if (
                        bundle_harness in TIER_HARNESSES
                        or bundle_harness == "antigravity-native"
                        or acp_tier_enabled
                    ):
                        assert bundle_harness is not None
                        source = parent_conv
                        if source is not None and agent_create:
                            source = await asyncio.to_thread(
                                conversation_store.get_conversation, source.id
                            )
                            if source is None:
                                raise _session_not_found()
                        inherited_tier = (
                            await session_creation_source_tier(
                                request, source, require_ready=False
                            )
                            if source is not None
                            else None
                        )
                        tier = creation_permission_tier(
                            harness=bundle_harness,
                            explicit=metadata.permission_tier,
                            default=default_tier,
                            inherited=inherited_tier,
                        )
                        metadata = metadata.model_copy(update={"permission_tier": tier})

                    async def persist_bundle() -> CreatedSessionResponse:
                        stored = await asyncio.to_thread(
                            _create_session_from_bundle,
                            conversation_store,
                            artifact_store,
                            metadata,
                            bundle_bytes,
                            inherited_runner_id,
                            spec,
                            inference_snapshot,
                            inference_model,
                            created_by=user_id,
                            worktree=placed_worktree,
                            git_branch=bound_branch,
                            agent_store=agent_store,
                            project_admission="reject"
                            if "project_id" in request_fields_set or explicit_project_label
                            else "inherit",
                            parent=parent_conv,
                        )
                        # A cancelled request still needs the stored ID for rollback.
                        unreturned.persisted(
                            stored.session_id,
                            dataclasses.replace(parent_conv, id=stored.session_id)
                            if inherited_runner_id is not None and parent_conv is not None
                            else None,
                            remove_created_worktree,
                        )
                        return stored

                    result = await complete_child_write(persist_bundle())
                if parsed_metadata.sibling_source_id is not None:
                    from omnigent.server.session_families import complete_sibling_creation

                    await complete_sibling_creation(
                        conversation_store,
                        parsed_metadata.sibling_source_id,
                        result.session_id,
                        user_id=user_id,
                    )
                await record_profile(
                    request, result.session_id, sandbox_profile, conversation_store
                )
                session_created(
                    result.session_id,
                    inherited_runner_id,
                    parent_session_id=parsed_metadata.parent_session_id,
                    agent_id=result.agent_id,
                    harness=spec_harness(spec),
                )
                created_conversation = None
                try:
                    created_conversation = await asyncio.to_thread(
                        conversation_store.get_conversation, result.session_id
                    )
                except Exception:
                    _logger.warning("Could not read created session labels", exc_info=True)
                if created_conversation is not None:
                    result = result.model_copy(
                        update={"labels": dict(created_conversation.labels or {})}
                    )
                # Top-level creates (no inherited runner) skip the notify —
                # their runner registers itself later.
                if hold is None and inherited_runner_id is not None:
                    notify_body = None
                    try:
                        if created_conversation is not None:
                            notify_body = await _session_init_notify_body(
                                created_conversation, request
                            )
                            notify_body = await with_session_instructions(
                                notify_body, created_conversation
                            )
                    except Exception:
                        _logger.warning(
                            "Could not build bundled session notification", exc_info=True
                        )
                    await _notify_runner_of_bundled_child(
                        result.session_id,
                        result.agent_id,
                        runner_router,
                        init_body=notify_body,
                        conversation_store=conversation_store,
                    )
                # Grant the creator ownership BEFORE scheduling the managed
                # launch, mirroring the JSON path: a managed-guard failure
                # (misconfigured server, unconfigured provider) must not leave
                # the just-persisted session unowned and thus invisible to the
                # caller. Push to the caller's other open tabs, too.
                if permission_store is not None and user_id is not None:
                    # Joined, so a create undone after a cancellation deletes the grant too.
                    with creation_stage("create_identity_ms"):
                        await to_thread_joined(permission_store.ensure_user, user_id)
                    with creation_stage("create_acl_ms"):
                        await to_thread_joined(
                            permission_store.grant, user_id, result.session_id, LEVEL_OWNER
                        )
                if getattr(request.app.state, "attention_hub", None) is not None:
                    from omnigent.server.attention.star import maybe_enqueue_star_list_for_app

                    _created_conv = await asyncio.to_thread(
                        conversation_store.get_conversation, result.session_id
                    )
                    await asyncio.to_thread(
                        maybe_enqueue_star_list_for_app,
                        request.app.state,
                        _created_conv,
                        owner_id=user_id,
                    )
                await _accept_initial_input(
                    request, result.session_id, parsed_metadata.initial_input, user_id
                )
            _announce_session_added(user_id, result.session_id)
            # Managed bundle create: provision a sandbox host for the
            # just-uploaded session-scoped agent (same background launch as
            # the JSON path). The managed runner fetches the uploaded bundle
            # over its tunnel like any session-scoped agent, so no separate
            # bundle delivery is needed. A sub-agent child (inherited runner)
            # is never itself managed — it co-locates on the parent's runner.
            if (
                hold is None
                and parsed_metadata.host_type == "managed"
                and inherited_runner_id is None
            ):
                await _schedule_managed_launch(
                    request,
                    session_id=result.session_id,
                    agent_id=result.agent_id,
                    user_id=user_id,
                    sandbox_provider=parsed_metadata.sandbox_provider,
                    workspaces=parsed_metadata.managed_repo_workspaces(),
                    requested_host_id=parsed_metadata.requested_host_id,
                )
            # Caller-supplied external host: bind + launch a runner on it,
            # exactly like the JSON create form (same authorization, atomic
            # bind, and lenient launch-failure semantics — the ownership
            # grant above is what resolve_host_launch's session-owner check
            # sees). A sub-agent child (inherited runner) is never launched
            # here — it co-locates on the parent's runner.
            if (
                hold is None
                and parsed_metadata.host_id is not None
                and inherited_runner_id is None
            ):
                from omnigent.harness_aliases import canonicalize_harness

                raw_harness = spec_harness(spec)
                with creation_stage("create_host_launch_ms"):
                    await _bind_and_launch_on_caller_host(
                        request,
                        user_id=user_id,
                        session_id=result.session_id,
                        host_id=parsed_metadata.host_id,
                        workspace=parsed_metadata.workspace,
                        harness=canonicalize_harness(raw_harness) or raw_harness,
                    )
            # Default-public grant only after the launch steps were accepted (see the
            # JSON path). Sub-agent children follow their parent's grants, whether or
            # not they inherited its runner.
            if (
                user_id is not None
                and parsed_metadata.parent_session_id is None
                and parsed_metadata.sibling_source_id is None
            ):
                await _grant_default_public(
                    request.app.state,
                    permission_store,
                    result.session_id,
                    managed=parsed_metadata.host_type == "managed",
                    workspace=parsed_metadata.workspace,
                    host_id=parsed_metadata.host_id,
                )
            create_presentation(request, result, hold.host_id if hold else parsed_metadata.host_id)
            if (
                created_conversation is not None
                and (load_queue := getattr(request.app.state, "host_load_queue", None)) is not None
            ):
                load_queue.schedule_for_conversation(request.app, created_conversation)
            result.warnings.extend(calling_warnings)
            if created_conversation is not None:
                from omnigent.server.model_resolution import (
                    notes_from_labels,
                    resolve_app_session_model,
                )

                created_conversation = await resolve_app_session_model(
                    request.app, created_conversation
                )
                result.notes = notes_from_labels(created_conversation.labels)
                for note in result.notes:
                    reason = note.get("reason")
                    if (
                        str(note.get("setting", "")).startswith("member:")
                        and isinstance(reason, str)
                        and reason not in result.warnings
                    ):
                        result.warnings.append(reason)
                result.labels.update(created_conversation.labels)
            return result

        if parsed_metadata.parent_session_id is not None:
            # Like JSON creates, children stay cancellable: finishing one after a
            # timeout could duplicate it if the caller retries.
            return await create(parsed_metadata)
        # Bundle and worktree writes can't be stopped by a cancelled await,
        # so finish everything from the first write on.
        return await _finish_despite_cancellation(
            create(parsed_metadata), name="create-bundled-session"
        )

    # ── GET /sessions/projects ────────────────────────────────────
    #
    # MUST be registered before ``GET /sessions/{session_id}``: FastAPI
    # matches routes in registration order, so a literal ``/sessions/projects``
    # would otherwise be captured by the ``{session_id}`` path param and 404
    # as a missing conversation.

    @router.get("/sessions/projects")
    async def list_session_projects(
        request: Request,
        include_archived: bool = False,
        archived: Literal["only"] | None = None,
    ) -> list[SessionProjectSummary]:
        """
        Return the caller's project summaries in their preferred display order.

        Dual-reads both project representations and unions them by name:
        - **First-class projects** (``project_store``) — carry an ``id`` and
          appear even when empty (the whole point of the first-class entity).
        - **Legacy label-projects** (implicit ``omni_project`` label) — exist
          while at least one owned session carries the label; ``id`` is
          ``None`` until such a project is promoted to first-class.

        A name present in both sources collapses to one entry that keeps the
        first-class ``id``. Filing is owner-only, so both halves are scoped to
        the caller (label-projects to their owned sessions, first-class to
        their owned rows) — a project shared to them but owned by another user
        does not surface as one of their own folders.

        :returns: Project summaries in custom order, or alphabetical order by default.
        """
        user_id = _require_user(request, auth_provider)

        def _list_union() -> list[SessionProjectSummary]:
            source = (
                request.app.state.agent_session_scope.source(request)
                if agent_scope_enabled(request)
                else None
            )
            project_ids = (
                {project_id for _, project_id in source.sessions} if source is not None else None
            )
            # First-class first so its id wins when a name exists in both.
            by_name: dict[str, SessionProjectSummary] = {}
            archived_names: set[str] = set()
            if project_store is not None:
                all_projects = project_store.list(user_id=user_id, archived="include")
                archived_names = {
                    proj.name for proj in all_projects if proj.archived_at is not None
                }
                for proj in all_projects:
                    if project_ids is not None and proj.id not in project_ids:
                        continue
                    if archived and proj.archived_at is None:
                        continue
                    if not archived and not include_archived and proj.archived_at is not None:
                        continue
                    icon = proj.config.get("icon")
                    batch = proj.archive_state.get("batch")
                    summary = {"sessions": 0, "tasks": 0}
                    if batch:
                        summary["sessions"] = len(
                            conversation_store.list_project_archive_sessions(
                                proj.id,
                                proj.name,
                                user_id,
                                batch=batch,
                            )
                        )
                        task_store = getattr(request.app.state, "scheduled_task_store", None)
                        if task_store is not None:
                            summary["tasks"] = len(
                                task_store.list_for_project_archive(
                                    proj.id,
                                    owner_user_id=user_id,
                                    batch=batch,
                                )
                            )
                    by_name[proj.name] = SessionProjectSummary(
                        id=proj.id,
                        name=proj.name,
                        icon=icon if isinstance(icon, str) else None,
                        archived_at=proj.archived_at,
                        archive_summary=summary,
                        muted=proj.config.get("muted") is True,
                    )
            # Legacy path: label-derived projects (id=None unless already first-class).
            legacy_names = (
                [] if source is not None else conversation_store.list_projects(owned_by=user_id)
            )
            for name in sorted(legacy_names):
                if not archived and (include_archived or name not in archived_names):
                    by_name.setdefault(name, SessionProjectSummary(id=None, name=name))
            from omnigent.stores.project_store import apply_project_order

            order = project_store.get_order(user_id=user_id) if project_store is not None else None
            return apply_project_order(
                list(by_name.values()),
                order,
                project_id=lambda p: p.id,
                project_name=lambda p: p.name,
            )

        return await asyncio.to_thread(_list_union)

    @router.get(
        "/sessions/archived-facets",
        response_model=ArchivedSessionFacetsResponse,
    )
    async def list_archived_session_facets(
        request: Request,
        response: Response,
        search_query: str | None = Query(default=None),
        search_scope: str = Query(default="title", pattern="^(title|content)$"),
        project: str | None = Query(default=None),
        host_id: str | None = Query(default=None),
        agent_name: str | None = Query(default=None),
        created_after: int | None = Query(default=None, ge=0),
        created_before: int | None = Query(default=None, ge=0),
        active_after: int | None = Query(default=None, ge=0),
        active_before: int | None = Query(default=None, ge=0),
        archived_after: int | None = Query(default=None, ge=0),
        archived_before: int | None = Query(default=None, ge=0),
    ) -> ArchivedSessionFacetsResponse:
        """Return linked filter values for the visible archived-session set.

        The candidate query applies search and date bounds once, then the three
        facet sets are computed while excluding each facet's own current value.
        This keeps Project/Host/Agent switchable while removing combinations
        that cannot produce a result.
        """
        response.headers["Cache-Control"] = "no-store"
        user_id = _require_user(request, auth_provider)
        facets = await asyncio.to_thread(
            conversation_store.list_archived_facets,
            user_id,
            search_query=search_query if search_query else None,
            search_scope=search_scope,
            project=project,
            host_id=host_id,
            agent_name=agent_name,
            created_after=created_after,
            created_before=created_before,
            active_after=active_after,
            active_before=active_before,
            archived_after=archived_after,
            archived_before=archived_before,
        )
        agent_names_by_id = await asyncio.to_thread(agent_store.get_names, facets.agent_ids)
        return ArchivedSessionFacetsResponse(
            projects=facets.projects,
            host_ids=facets.host_ids,
            agent_names=sorted(set(agent_names_by_id.values())),
        )

    # ── PUT /sessions/{session_id}/read-state ─────────────────────
    #
    # The per-user read-state *write* path. The *read* path is the
    # per-viewer ``viewer_last_seen`` / ``viewer_unread`` fields embedded in
    # the ``GET /v1/sessions`` list items — no separate read endpoint.

    @router.put(
        "/sessions/{session_id}/read-state",
        status_code=204,
    )
    async def put_read_state(
        request: Request,
        session_id: str,
        body: ReadStatePutRequest,
    ) -> Response:
        """
        Set the calling user's read-state for one session.

        Requires ``LEVEL_READ`` on the session in multi-user mode — you can
        only track read-state for sessions you can see. Stores the values
        verbatim (the client enforces the baseline's monotonicity and the
        unread semantics); the server does not interpret them against
        session status. Returns ``204`` — the client already has the
        optimistic state and re-reads the authoritative value on the next
        ``GET /v1/sessions`` poll.

        :param request: The incoming FastAPI request (for auth).
        :param session_id: Session/conversation identifier.
        :param body: The validated :class:`ReadStatePutRequest`.
        :returns: An empty ``204 No Content`` response.
        :raises OmnigentError: 403 if the caller lacks read access.
        """
        user_id = _require_user(request, auth_provider)
        await _require_access_and_level(
            user_id, session_id, LEVEL_READ, permission_store, conversation_store
        )
        _set_read_state(user_id, session_id, body.last_seen, body.unread)
        return Response(status_code=204)

    # ── GET /sessions/{session_id} ───────────────────────────────

    @router.get(
        "/sessions/{session_id}/startup-observation/v1",
        response_model=None,
    )
    @router.options(
        "/sessions/{session_id}/startup-observation/v1",
        response_model=None,
    )
    async def get_permission_startup_observation_v1(
        request: Request,
        response: Response,
        session_id: str,
    ) -> dict[str, object]:
        from omnigent.server.permission_tiers import require_permission_protocol

        response.headers["Cache-Control"] = "no-store"
        user_id = _get_user_id(request, auth_provider)
        access = await _require_access_and_level(
            user_id,
            session_id,
            LEVEL_OWNER,
            permission_store,
            conversation_store,
        )
        conv = access.conversation
        if conv is None:
            conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
        if conv is None:
            raise _session_not_found()
        require_permission_protocol(request, harness=None, required=True)
        if request.method == "OPTIONS":
            # Actual registered handler, authenticated owner scope; no runner/spec/cache read.
            response.headers["X-Omnigent-Startup-Observation"] = "1"
            return {"protocol": "permission_startup_observation", "version": 1}
        from omnigent.server.startup_observation import read_startup_observation

        observation = await read_startup_observation(
            conv,
            harness=conv.harness_override,
            router=runner_router,
            registry=getattr(request.app.state, "tunnel_registry", None),
            store=conversation_store,
        )
        return {"id": session_id, "startup_observation": observation}

    @router.get(
        "/sessions/{session_id}",
        # See create_session for the response_model=None rationale. We keep
        # response_model=None (no response re-validation/serialization) but
        # still advertise the body schema for docs/SDK tooling via responses=.
        response_model=None,
        responses={200: {"model": SessionResponse}},
    )
    async def get_session(
        request: Request,
        response: Response,
        session_id: str,
        include_items: bool = Query(default=True),
        include_liveness: bool = Query(default=True),
        include_live_status: bool = Query(default=True),
        refresh_state: bool = Query(default=False),
        include_usage: bool = Query(default=True),
        include_preview: bool = Query(default=False),
        pending_prompt_id: Annotated[list[str] | None, Query()] = None,
    ) -> SessionResponse:
        """
        Return a session snapshot: identity, status, and committed
        items.

        :param request: The incoming FastAPI request (for auth).
        :param response: The FastAPI response (for cache headers).
        :param session_id: Session/conversation identifier,
            e.g. ``"conv_abc123"``.
        :param include_items: When ``False``, skip the committed-items
            read and return ``items=[]``. The web chat surface passes
            ``False`` because it hydrates the transcript via the
            paginated ``GET /sessions/{id}/items`` endpoint in parallel
            and never reads the snapshot's copy; the items read is the
            single most expensive step of the snapshot build.
        :param include_liveness: When ``False``, skip the runner/host
            liveness lookup and return ``runner_online``/``host_online``
            as ``None``. The web chat surface passes ``False`` because
            it sources liveness from the ``/health`` poll and the WS
            stream, not the snapshot.
        :param include_live_status: When ``False``, skip the live-status
            probe of the session's bound runner on a status-cache miss
            and report ``status`` from the cached or persisted value.
            Runner-owned reads pass ``False`` because the probe targets
            the very runner waiting on this response.
        :param include_usage: When ``False``, skip the subtree usage read and
            return null usage fields with ``usage_included=False``. Display
            clients can independently request this route with
            ``include_usage=true``, ``include_items=false``,
            ``include_liveness=false``, and ``refresh_state=false``.
        :param refresh_state: When ``True``, refresh runner-derived
            snapshot overlays from the live session instead of serving
            stale AP-process caches. Browser reload/bind requests use
            this to recover from fixed bugs without restarting the AP
            server.
        :param include_preview: When ``True``, fill
            ``last_message_preview`` with an excerpt of the session's
            newest visible message and ``last_message_tail`` with the
            end of its newest assistant message (one batched items
            read). The web chat never sets it; orchestrating callers use
            it to peek at a peer session without fetching the
            transcript.
        :param pending_prompt_id: Limit the pending prompt snapshot to
            these IDs and return its actionable prompt revision.
        :returns: The matching :class:`SessionResponse`.
        :raises OmnigentError: 404 if no session exists.
        """
        response.headers["Cache-Control"] = "no-store"
        user_id = _get_user_id(request, auth_provider)
        sweeper = getattr(request.app.state, "child_keep_warm", None)
        preferences_store = getattr(request.app.state, "user_preferences_store", None)

        # Authorize and read the snapshot's stored inputs over one checkout.
        def _read_inputs() -> tuple[
            SessionAccess,
            Conversation,
            Agent | None,
            bool,
            str | None,
            KeepWarmSettings | None,
        ]:
            with shared_read_scope():
                access, conv, agent = _read_session_snapshot_inputs(
                    user_id,
                    session_id,
                    permission_store,
                    conversation_store,
                    agent_store,
                )
                side_chat_ok = _side_chat_allowed_sync(user_id, conv)
                agent_template_id = _session_agent_template_id(agent_store, conv.agent_id)
                cold_after_settings = (
                    sweeper.read_cold_after_settings([conv], preferences_store).get(conv.id)
                    if sweeper is not None
                    else None
                )
                return access, conv, agent, side_chat_ok, agent_template_id, cold_after_settings

        (
            access,
            conv,
            agent,
            side_chat_ok,
            agent_template_id,
            cold_after_settings,
        ) = await asyncio.to_thread(_read_inputs)
        from omnigent.server.permission_tiers import require_permission_protocol

        harness = await asyncio.to_thread(
            _resolve_harness, conv, agent_store=agent_store, agent_cache=agent_cache, agent=agent
        )
        require_permission_protocol(request, harness=harness)
        snapshot = await _get_session_snapshot(
            conversation_store,
            session_id,
            access.level,
            agent_store,
            agent_cache,
            conversation=conv,
            agent=agent,
            harness=harness,
            agent_template_id=agent_template_id,
            cold_after_settings=cold_after_settings,
            liveness_lookup=liveness_lookup if include_liveness else None,
            include_items=include_items,
            include_live_status=include_live_status,
            include_usage=include_usage,
            runner_exit_reports=runner_exit_reports,
            refresh_state=refresh_state,
            host_store=getattr(request.app.state, "host_store", None),
            sandbox_config=getattr(request.app.state, "sandbox_config", None),
            viewer_id=user_id,
            request=request,
        )
        if include_preview:
            latest_items = (await _latest_message_items_for([session_id])).get(session_id, [])
            snapshot.last_message_preview = _latest_message_preview(latest_items)
            tail = _latest_assistant_tail(latest_items)
            if tail is None and len(latest_items) >= 10:
                # Ten newer user/meta turns can fill the 10-newest window and
                # hide the latest assistant reply; one deeper read recovers it.
                try:
                    deeper = await asyncio.to_thread(
                        conversation_store.list_items,
                        session_id,
                        type="message",
                        order="desc",
                        limit=100,
                    )
                except Exception:
                    deeper = None
                if deeper is not None:
                    tail = _latest_assistant_tail(deeper.data)
            snapshot.last_message_tail = tail
        snapshot.side_chat_allowed = side_chat_ok
        from omnigent.factory.role_launch import (
            ROLE_CONTINUATION_SOURCE_LABEL_KEY,
            role_requires_approval,
        )

        if role_requires_approval(conv.labels):
            # Installed native clients copy snapshot labels when rotating on /clear.
            snapshot.labels[ROLE_CONTINUATION_SOURCE_LABEL_KEY] = conv.id
        if pending_prompt_id is not None:
            requested = set(pending_prompt_id)
            snapshot.pending_elicitations = [
                event
                for event in snapshot.pending_elicitations
                if isinstance(event_id := event.get("elicitation_id"), str)
                and event_id in requested
            ]
            snapshot.pending_elicitation_key = pending_elicitations.snapshot_revision_key(
                snapshot.pending_elicitations
            )
        from omnigent.server.approval_advice import (
            is_agent_http_request,
            project_elicitation_for_caller,
        )

        if is_agent_http_request(request) and snapshot.pending_elicitations:
            snapshot.pending_elicitations = [
                project_elicitation_for_caller(event, is_agent=True)
                for event in snapshot.pending_elicitations
            ]
            snapshot.pending_elicitation_key = pending_elicitations.snapshot_revision_key(
                snapshot.pending_elicitations
            )
        # The session list also reads the stored pending count, which stays stale
        # when a prompt is resolved on a replica that never recorded it.
        tunnel_registry = getattr(request.app.state, "tunnel_registry", None)
        if bound_runner_connection(tunnel_registry, conv.runner_id) is not None and (
            pending_elicitations.count_for(conv.id) != (conv.pending_elicitation_count or 0)
        ):
            session_live_state.reconcile_pending_count(
                conv.id, conv.pending_elicitation_count, runner_id=conv.runner_id
            )
        return snapshot

    # Imported here: ``routes_peer`` imports this module's router surface at call
    # time, so a module-level import would close the cycle.
    from omnigent.server.routes.sessions.routes_peer import resolve_succeeded_by

    @router.get(
        "/sessions/by-harness-session/{harness_session_id}",
        response_model=None,
    )
    async def find_session_by_harness_session(
        request: Request,
        response: Response,
        harness_session_id: str,
        id: str | None = Query(default=None),
    ) -> dict[str, object]:
        """
        Resolve a harness's own conversation id to the Omnigent session.

        An agent CLI records the id ITS vendor conversation carries (Claude's
        session uuid, a codex thread, an ACP ``sessionId``, agy's cascade) so a
        later resume can find it again. A caller holding only such an id — an
        old one, recorded before a ``/clear`` — needs the Omnigent session it
        belonged to; this is that read-only join. The caller's own access level
        on the matched session decides whether it is named at all.

        :param request: The incoming FastAPI request (for auth).
        :param response: The FastAPI response (for cache headers).
        :param harness_session_id: A harness-native session/conversation id.
        :returns: ``{"data": [...], "has_more": false}`` — the same envelope as
            the list routes; empty when nothing records the id.
        """
        response.headers["Cache-Control"] = "no-store"
        user_id = _get_user_id(request, auth_provider)
        if user_id is None and permission_store is not None:
            # Same demand the sibling session reads make: with auth configured
            # there is no anonymous read, and an empty page would invite a
            # caller to read a 200 as "no such session" for a real one.
            raise OmnigentError("Authentication required", code=ErrorCode.UNAUTHORIZED)
        # A path segment cannot carry every harness id (one may contain "/"), so
        # ``?id=`` takes the id verbatim and wins. The path form stays for the
        # common case and for callers written before this parameter existed.
        wanted = id if id is not None else harness_session_id
        # Every row that carries the id, from both places it can live. The
        # per-source helpers each collapse or drop a collision, which is right for
        # their own callers and wrong here: a lookup must see the collision.
        external_matches = await asyncio.to_thread(
            conversation_store.find_conversations_by_external_session_ids,
            {wanted},
        )
        acp_matches = await asyncio.to_thread(
            conversation_store.find_acp_session_id_candidates,
            wanted,
        )
        candidates = {conv.id for conv in external_matches} | acp_matches
        if len(candidates) != 1:
            # No row recorded it, or more than one did. Both answer empty: a
            # guess here would name the wrong session with no way to notice.
            return {"data": [], "has_more": False}
        conv = await asyncio.to_thread(conversation_store.get_conversation, next(iter(candidates)))
        if conv is None:
            return {"data": [], "has_more": False}
        if permission_store is not None:
            allowed = await asyncio.to_thread(
                check_session_access,
                user_id,
                conv.id,
                LEVEL_READ,
                permission_store,
                conversation_store,
                conv,
            )
            if not allowed:
                # Same answer as an id nobody recorded: the lookup never
                # confirms that somebody else's session exists.
                return {"data": [], "has_more": False}
        successor = await asyncio.to_thread(resolve_succeeded_by, conversation_store, conv.id)
        if successor != conv.id and permission_store is not None:
            # The successor is a different session: naming it needs its own
            # access answer, or the lookup becomes a way to discover sessions.
            successor_conv = await asyncio.to_thread(
                conversation_store.get_conversation, successor
            )
            if successor_conv is None or not await asyncio.to_thread(
                check_session_access,
                user_id,
                successor,
                LEVEL_READ,
                permission_store,
                conversation_store,
                successor_conv,
            ):
                successor = conv.id
        return {
            "data": [
                {
                    "id": conv.id,
                    "parent_session_id": conv.parent_conversation_id,
                    "root_session_id": conv.root_conversation_id,
                    "title": conv.title,
                    "harness": await asyncio.to_thread(
                        _resolve_harness, conv, agent_store=agent_store, agent_cache=agent_cache
                    ),
                    # The FINAL successor, not one hop: an id can hand over more
                    # than once (agy /clear, then again). ``resolve_succeeded_by``
                    # is the store's own walk, cycle-safe, so the caller never has
                    # to follow the chain. Absent when it is not the caller's to see.
                    "succeeded_by": successor if successor != conv.id else None,
                }
            ],
            "has_more": False,
        }

    @router.get(
        "/sessions/{session_id}/labels",
        response_model=SessionLabelsResponse,
    )
    async def get_session_labels(
        request: Request,
        response: Response,
        session_id: str,
    ) -> SessionLabelsResponse:
        """
        Return only the labels for a session.

        Native runner bridge setup needs labels during harness spawn,
        but the full session snapshot also loads history, skills,
        runner status, and agent metadata. This endpoint keeps that
        spawn-time dependency to one authorized conversation read.

        :param request: The incoming FastAPI request (for auth).
        :param response: The FastAPI response (for cache headers).
        :param session_id: Session/conversation identifier,
            e.g. ``"conv_abc123"``.
        :returns: The session id and labels.
        :raises OmnigentError: 404 if no session exists.
        """
        response.headers["Cache-Control"] = "no-store"
        user_id = _get_user_id(request, auth_provider)
        access = await _require_access_and_level(
            user_id, session_id, LEVEL_READ, permission_store, conversation_store
        )
        conv = access.conversation
        if conv is None:
            conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
        if conv is None:
            raise _session_not_found()
        from omnigent.server.permission_tiers import require_permission_protocol

        # Label reads do not require an agent bundle. Access was checked above.
        require_permission_protocol(request, harness=None)
        return SessionLabelsResponse(
            id=conv.id,
            # Collapse per-user pin keys for this caller (never leak another
            # user's pin key to a native harness bridge).
            labels=labels_with_closed_status(_labels_for_viewer(conv.labels, user_id), conv.title),
        )

    @router.get(
        "/sessions/{session_id}/member-worktree",
        response_model=None,
    )
    async def get_session_member_worktree(
        request: Request,
        response: Response,
        session_id: str,
        host_id: str = Query(min_length=1, max_length=128),
    ) -> dict[str, Any]:
        """
        Resolve a session's branch worktree on a target host.

        A joint-agent member saved on another host runs there in the checkout
        of the same repository and branch the lead session is working in. The
        runner resolving a remote member dispatch calls this before creating
        the child: the target host is authorized for the caller (same owner
        rule as ``GET /v1/hosts/{id}``), the repository is mapped to *host_id*
        through the lead session's project, and the lead's recorded branch is
        matched against that host's worktrees. Every missing fact is a 4xx
        naming it, so the member dispatch fails loud instead of running
        somewhere else.

        :param request: The incoming FastAPI request (for ``app.state``).
        :param response: The FastAPI response (for cache headers).
        :param session_id: The lead session id, e.g. ``"conv_abc123"``.
        :param host_id: Target host to resolve the worktree on.
        :returns: ``{session_id, host_id, workspace, repository, branch}``.
        :raises OmnigentError: 403/404 without read access to the session;
            400/409 when the project, host directory, branch, or worktree is
            missing.
        :raises HTTPException: 404 if the target host is unknown; 403 if it
            is owned by a different user.
        """
        response.headers["Cache-Control"] = "no-store"
        user_id = _get_user_id(request, auth_provider)
        access = await _require_access_and_level(
            user_id, session_id, LEVEL_READ, permission_store, conversation_store
        )
        conv = access.conversation
        if conv is None:
            conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
        if conv is None:
            raise _session_not_found()
        resolved = await resolve_member_worktree_on_host(
            conversation=conv,
            host_id=host_id,
            user_id=user_id,
            project_store=project_store,
            binding_store=getattr(request.app.state, "project_host_binding_store", None),
            host_registry=(
                host_registry
                if host_registry is not None
                else getattr(request.app.state, "host_registry", None)
            ),
            host_store=getattr(request.app.state, "host_store", None),
            feature_flags=getattr(request.app.state, "feature_flags", None),
        )
        return {
            "session_id": session_id,
            "host_id": host_id,
            "workspace": resolved.workspace,
            "repository": resolved.repository,
            "branch": resolved.branch,
        }

    async def _require_list_permission_protocol(
        connection: HTTPConnection, conversations: list[Conversation]
    ) -> None:
        from omnigent.server.permission_tiers import require_permission_protocol

        if (
            connection.headers.get("X-Omnigent-Permission-Tiers") == "1"
            or connection.query_params.get("permission_tiers") == "1"
        ):
            return
        for conv in conversations:
            if "omnigent.pi.permission_tier" in conv.labels:
                harness = "pi"
            elif "omnigent.antigravity_native.permission_tier" in conv.labels:
                harness = "antigravity-native"
            else:
                harness = await asyncio.to_thread(
                    _resolve_harness, conv, agent_store=agent_store, agent_cache=agent_cache
                )
            try:
                require_permission_protocol(connection, harness=harness)
            except HTTPException:
                if isinstance(connection, WebSocket):
                    await connection.close(code=4406, reason="permission_tiers_refresh_required")
                    raise WebSocketDisconnect(code=4406) from None
                raise

    async def _session_list_page(
        request: Request,
        read_page: Callable[[], PagedList[Conversation]],
        *,
        user_id: str | None,
        include_preview: bool,
        include_side_chats: bool = False,
        expand_families: bool = False,
        include_archived: bool = False,
        archived_only: bool = False,
        liveness_hosts: set[str] | None = None,
    ) -> dict[str, Any]:
        """
        Decorate one store page into sidebar session rows.

        Shared by ``GET /v1/sessions`` and ``GET /v1/me/recent-sessions`` so
        both render identical rows and both run the orphaned-running
        reconciliation; only the store query differs.

        :param request: The incoming request (app state for cold-after marks).
        :param read_page: Query for the store page to decorate.
        :param user_id: Caller identity for permission checks and rows.
        :param include_preview: When ``True``, batch-fetch last-message previews.
        :param include_side_chats: Include side chats in a host inventory.
        :returns: The serialized :class:`PaginatedList` response body.
        """
        sweeper = getattr(request.app.state, "child_keep_warm", None)
        preferences_store = getattr(request.app.state, "user_preferences_store", None)

        def _read_enrichment() -> _SessionPageReads:
            from omnigent.server.session_families import project_families

            with shared_read_scope():
                page = read_page()
                if not include_side_chats:
                    page.data = [
                        conv
                        for conv in page.data
                        if SIDE_CHAT_LABEL_KEY not in (conv.labels or {})
                    ]
                boundary_row = page.data[-1] if page.data else None
                page_boundary = (
                    {
                        "id": boundary_row.id,
                        "created_at": boundary_row.created_at,
                        "updated_at": boundary_row.updated_at,
                    }
                    if boundary_row is not None
                    else None
                )
                page.data, family_info = project_families(
                    conversation_store,
                    permission_store,
                    page.data,
                    user_id,
                    expand=expand_families,
                    include_archived=include_archived,
                    archived_only=archived_only,
                )
                hidden_ids = (
                    request.app.state.agent_session_scope.hidden_ids(request, page.data)
                    if agent_scope_enabled(request)
                    else set()
                )
                user_is_admin = (
                    permission_store.is_admin(user_id)
                    if permission_store is not None and user_id is not None
                    else False
                )
                batches = []
                for list_batch in batched(page.data, _SESSION_LIST_BATCH_SIZE):
                    conv_ids = [conv.id for conv in list_batch if conv.agent_id is not None]
                    if not conv_ids:
                        continue
                    visible = [
                        conv
                        for conv in list_batch
                        if conv.agent_id is not None and conv.id not in hidden_ids
                    ]
                    unique_agent_ids = list(
                        {c.agent_id for c in visible if c.agent_id is not None}
                    )
                    perms_by_conv = (
                        permission_store.list_for_sessions(conv_ids)
                        if permission_store is not None
                        else {}
                    )
                    batches.append(
                        _SessionBatchReads(
                            conversations=list(list_batch),
                            conv_ids=conv_ids,
                            perms_by_conv=perms_by_conv,
                            project_levels=(
                                _project_levels(user_id, list_batch, perms_by_conv, user_is_admin)
                                if permission_store is not None
                                else {}
                            ),
                            agents_by_id=_session_agents(list_batch),
                            agent_template_ids=agent_store.get_template_ids(unique_agent_ids),
                            child_ids_by_parent=(
                                conversation_store.list_child_conversation_ids_by_parent(conv_ids)
                            ),
                            comments_fingerprints=_comments_fingerprints_sync(conv_ids),
                            pull_request_summaries=_pull_request_summaries_sync(conv_ids),
                            cold_after_settings=(
                                sweeper.read_cold_after_settings(visible, preferences_store)
                                if sweeper is not None
                                else None
                            ),
                        )
                    )
                return _SessionPageReads(
                    page=page,
                    page_boundary=page_boundary,
                    family_info=family_info,
                    hidden_ids=hidden_ids,
                    user_is_admin=user_is_admin,
                    batches=batches,
                )

        reads = await asyncio.to_thread(_read_enrichment)
        page, page_boundary, family_info = reads.page, reads.page_boundary, reads.family_info
        if liveness_hosts is None and any(
            conv.host_id is not None and conv.task_board_liveness is not None for conv in page.data
        ):
            liveness_hosts = await asyncio.to_thread(
                session_live_state.online_liveness_hosts,
                getattr(request.app.state, "host_store", None),
            )
        user_is_admin = reads.user_is_admin
        items: list[SessionListItem] = []
        for batch in reads.batches:
            list_batch = batch.conversations
            conv_ids = batch.conv_ids
            perms_by_conv = batch.perms_by_conv
            agent_template_ids = batch.agent_template_ids
            child_ids_by_parent = batch.child_ids_by_parent
            comments_fingerprints = batch.comments_fingerprints
            agent_names_by_id, harnesses_by_id = await asyncio.to_thread(
                _session_agent_metadata, list_batch, batch.agents_by_id
            )
            pending_counts, pending_revisions = pending_elicitations.counts_and_revisions_for(
                conv_ids
            )
            own_pending_ids = pending_elicitations.actionable_prompts_for(conv_ids)
            pull_requests = _pull_requests_from_summaries(batch.pull_request_summaries)
            # Preview excerpts ride one batched message read capped by the page
            # size; per-row ``list_items`` would be N+1 traffic. The child rail
            # already shares this pattern via
            # ``_child_session_summaries_from_conversations``.
            previews_by_conv: dict[str, str | None] = {}
            if include_preview:
                previews_by_conv = await _message_previews_for(
                    [conv.id for conv in list_batch if conv.agent_id is not None]
                )
            await _settle_orphaned_running_rows(
                list_batch,
                conversation_store=conversation_store,
                request=request,
                liveness_lookup=liveness_lookup,
                host_store=getattr(request.app.state, "host_store", None),
                host_session_recoverer=getattr(request.app.state, "host_session_recoverer", None),
                may_settle=lambda conv, perms=perms_by_conv: (
                    permission_store is None
                    or _permission_level_from_grants(
                        user_id, perms.get(conv.id, []), user_is_admin
                    )
                    == LEVEL_OWNER
                ),
            )
            # Build items after reconciliation so each settled row reads its new
            # status straight from the (now-updated) cache.
            all_child_ids = {child_id for ids in child_ids_by_parent.values() for child_id in ids}
            child_rows = (
                await asyncio.to_thread(
                    conversation_store.get_session_list_state,
                    list(all_child_ids),
                    label_keys=(_SUBAGENT_ACTIVITY_UNVERIFIED_LABEL_KEY,),
                )
                if all_child_ids
                else {}
            )
            activity_unverified_child_ids = {
                child_id
                for child_id, child in child_rows.items()
                if child.labels.get(_SUBAGENT_ACTIVITY_UNVERIFIED_LABEL_KEY) == "true"
            }
            child_pending = await _child_pending_elicitations_by_parent(
                child_ids_by_parent,
                child_rows,
                liveness_lookup,
            )
            keep_warm_harnesses = _keep_warm_harnesses_for(list_batch, harnesses_by_id)
            cold_after_by_session = None
            if sweeper is not None and (settings := batch.cold_after_settings) is not None:
                cold_after_by_session = await asyncio.to_thread(
                    sweeper.cold_after_from_settings,
                    [conv for conv in list_batch if conv.id in settings],
                    settings,
                    agents_by_id=batch.agents_by_id,
                )
            reply_tier_sessions = await _reply_tier_sessions_for(
                list_batch, perms_by_conv, request.app.state
            )
            batch_items: list[SessionListItem] = [
                _build_session_list_item(
                    conv,
                    agent_names_by_id=agent_names_by_id,
                    agent_template_ids=agent_template_ids,
                    harness=harnesses_by_id.get(conv.id),
                    grants=perms_by_conv.get(conv.id, []),
                    user_id=user_id,
                    user_is_admin=user_is_admin,
                    permissions_enabled=permission_store is not None,
                    pending_count=pending_counts.get(conv.id, 0),
                    pending_revision=pending_revisions.get(conv.id, 0),
                    child_pending_count=child_pending.counts.get(conv.id, 0),
                    child_session_ids=child_ids_by_parent[conv.id],
                    comments_fingerprint=comments_fingerprints.get(conv.id),
                    pull_request=pull_requests.get(conv.id, (None, None))[0],
                    pull_requests_synced=pull_requests.get(conv.id, (None, None))[1],
                    project_level=batch.project_levels.get(conv.id),
                    activity_unverified_child_ids=activity_unverified_child_ids,
                    last_message_preview=(
                        previews_by_conv.get(conv.id) if include_preview else None
                    ),
                    keep_warm_harnesses=keep_warm_harnesses,
                    cold_after_by_session=cold_after_by_session,
                    reply_tier_enabled=conv.id in reply_tier_sessions,
                    liveness_hosts=liveness_hosts,
                )
                for conv in list_batch
                if conv.agent_id is not None
            ]
            await _apply_pending_approval_attention(
                batch_items,
                own_pending_ids,
                child_pending.actionable_ids_by_parent,
                liveness_lookup,
            )
            items.extend(batch_items)
        for item in items:
            item.family = family_info.get(item.id)
            if item.family and item.family.pinned and item.family.representative_id == item.id:
                item.labels[PINNED_LABEL_KEY] = item.family.pinned_at or "1"
        # Apart from the bounded orphan-suspect probe above, the list does not
        # compute per-item liveness
        # (runner_online / host_online). No list consumer reads it: the
        # sidebar no longer surfaces connection state, and the only live
        # consumer — the open-session view — sources liveness from the
        # single-session snapshot, the WS stream, and the /health poll, not
        # from list rows. Skipping it here removes the session-connectivity
        # and hosts-table queries from every GET /v1/sessions.
        if reads.hidden_ids:
            items = [item for item in items if item.id not in reads.hidden_ids]
        data = [item.model_dump(exclude_none=True) for item in items]
        # Host self-update needs this inventory before it can upgrade its client.
        # Keep every row available without exposing tier controls to old clients.
        if request.headers.get("X-Omnigent-Permission-Tiers") != "1":
            from omnigent.server.permission_tiers import is_permission_label_key

            for row in data:
                row["labels"] = {
                    key: value
                    for key, value in row["labels"].items()
                    if not is_permission_label_key(key)
                }
        result = PaginatedList(
            data=data,
            first_id=page.first_id,
            last_id=page.last_id,
            has_more=page.has_more,
        ).model_dump()
        result["page_boundary"] = page_boundary
        return result

    # ── GET /sessions ───────────────────────────────────────────

    def _session_agents(conversations: Sequence[Conversation]) -> dict[str, Agent]:
        """Read the agents bound to *conversations* in one batched store call."""
        return agent_store.get_many(
            list({conv.agent_id for conv in conversations if conv.agent_id is not None})
        )

    def _session_agent_metadata(
        conversations: Sequence[Conversation],
        agents: dict[str, Agent] | None = None,
    ) -> tuple[dict[str, str], dict[str, str | None]]:
        """Resolve list metadata off the event loop with one batched agent read.

        Pass already-read *agents* to skip the store read; spec loads for the
        harness may still fetch bundles, so keep this outside a read scope.
        """
        if agents is None:
            agents = _session_agents(conversations)
        harnesses_by_id: dict[str, str | None] = {}
        for conv in conversations:
            try:
                harnesses_by_id[conv.id] = _resolve_harness(
                    conv, agent_cache=agent_cache, agents_by_id=agents
                )
            except Exception as error:
                # Optional artifact metadata must not hide an otherwise readable session.
                harnesses_by_id[conv.id] = None
                _logger.warning(
                    "Could not resolve list harness for session %s (%s)",
                    conv.id,
                    type(error).__name__,
                )
        return (
            {agent.id: agent.name for agent in agents.values()},
            harnesses_by_id,
        )

    @router.get(
        "/sessions",
        response_model=None,
        responses={200: {"model": SessionList}, **STALE_CURSOR_RESPONSE},
    )
    async def list_sessions(
        request: Request,
        limit: int = Query(default=20, ge=1, le=1000),
        after: str | None = Query(default=None),
        before: str | None = Query(default=None),
        agent_id: str | None = Query(default=None),
        agent_name: str | None = Query(default=None),
        order: str = Query(default="desc", pattern="^(asc|desc)$"),
        sort_by: str = Query(
            default="created_at",
            pattern="^(created_at|updated_at|archived_at|title)$",
        ),
        search_query: str | None = Query(default=None),
        search_scope: str = Query(default="all", pattern="^(all|title|content)$"),
        include_archived: bool = Query(default=False),
        archived_only: bool = Query(default=False),
        host_id: str | None = Query(default=None),
        live_only: bool = Query(default=False),
        created_after: int | None = Query(default=None, ge=0),
        created_before: int | None = Query(default=None, ge=0),
        updated_after: int | None = Query(default=None, ge=0),
        updated_before: int | None = Query(default=None, ge=0),
        active_after: int | None = Query(default=None, ge=0),
        active_before: int | None = Query(default=None, ge=0),
        archived_after: int | None = Query(default=None, ge=0),
        archived_before: int | None = Query(default=None, ge=0),
        kind: str = Query(default="default", pattern="^(default|sub_agent|any)$"),
        include_side_chats: bool = Query(default=False),
        project: str | None = Query(default=None),
        pinned: bool = Query(default=False),
        expand_families: bool = Query(default=False),
        visibility: str = Query(default="all", pattern="^(all|mine|shared|archived)$"),
        include_preview: bool = Query(default=False),
    ) -> dict[str, Any]:
        """
        List sessions with cursor-based pagination.

        Sessions are conversations with a non-``None`` ``agent_id``
        — i.e. those created via ``POST /v1/sessions``.
        Conversations without an agent binding are excluded.

        :param limit: Maximum number of sessions to return
            (1-1000, default 20).
        :param after: Cursor — return sessions after this
            session ID in sort order, e.g. ``"conv_abc123"``.
        :param before: Cursor — return sessions before this
            session ID.
        :param agent_id: When set, only return sessions bound
            to this agent, e.g. ``"ag_abc123"``. ``None``
            returns sessions across all agents.
        :param agent_name: When set, only return sessions whose
            bound agent row has this name. This intentionally
            includes session-scoped agents that share a name but
            have distinct bundles. ``None`` disables the filter.
        :param order: Sort direction, ``"desc"`` (newest-first)
            or ``"asc"`` (oldest-first).
        :param sort_by: Column to sort on: ``"created_at"``,
            ``"updated_at"``, ``"archived_at"``, or ``"title"``.
        :param search_query: Case-insensitive substring filter on
            the session title or conversation content. ``None``
            or empty string disables the filter. A session
            matches if its title contains the query or any of
            its conversation items' text does. Powers the
            sidebar's session search.
        :param search_scope: Limit search to ``"title"`` or ``"content"``;
            ``"all"`` keeps the existing title/content/workspace behavior.
        :param include_archived: When ``False`` (default), archived
            sessions are omitted. When ``True``, archived sessions
            are returned alongside active ones (the sidebar groups
            them into an "Archived" section). Powers the sidebar's
            "Show archived" toggle.
        :param kind: Conversation kind to return. ``"default"``
            (the default) returns only top-level user-initiated
            sessions — the sidebar's view. ``"sub_agent"`` returns
            only sub-agent child sessions. ``"any"`` returns both;
            this lets the new-session agent picker discover agents
            that are only bound to sub-agent sessions (e.g. ones
            uploaded via ``sys_session_create``).
            When combined with ``host_id``, ``"any"`` also includes side chats.
        :param live_only: Return only sessions with a fresh runner heartbeat
            or a running/waiting turn. Includes idle connected sessions;
            an online host alone does not make a session live.
        :param pinned: When ``True``, return only sessions the user
            has pinned (the ``omnigent.pinned`` label). Lets the
            sidebar enumerate pinned sessions that fall outside the
            loaded pagination window. ``False`` (default) disables it.
        :param expand_families: Add owned family context to matching rows,
            including members outside the agent, pin, and page filters.
            Ownership and archive filters still apply; search disables expansion.
            Pagination cursors refer to the original filtered page.
        :param visibility: Ownership/archive filter for the sidebar tabs.
            ``"mine"`` returns only sessions the caller owns (owner-level
            grant). ``"shared"`` returns only sessions accessible but not
            owned. ``"archived"`` returns only archived sessions; with
            ``project``, only owned sessions are returned so first-class
            project names resolve within the caller's projects.
            ``"all"`` (default) returns all accessible non-archived
            sessions, matching the legacy behaviour. ``include_archived``
            adds archived rows to ``"mine"``, ``"shared"`` and ``"all"``.
        :param include_preview: When ``True`` each row also carries
            ``last_message_preview`` — a single-line excerpt of its
            newest visible message. ``False`` (default) omits it.
        :returns: A :class:`PaginatedList` of
            :class:`SessionListItem`.
        """
        # Empty-string normalization — the UI sends
        # ``?search_query=`` when the search box is cleared and
        # that should behave identically to the param being
        # absent. Keeping the store's contract crisp: ``None``
        # means "no filter", anything else means "search".
        #
        # require_user, not get_user_id: ``accessible_by=None`` below
        # means "no ACL filter", so an unauthenticated request slipping
        # through as None would list EVERY user's sessions. Fail closed
        # with 401 instead (user_id stays None only when auth is
        # disabled entirely — no auth_provider).
        user_id = _require_user(request, auth_provider)
        normalized_query = search_query if search_query else None
        # Map the visibility filter to store-level ACL params.
        # "mine": only sessions the caller owns — no accessible_by needed
        #   because owner-level implies access.
        # "shared": sessions accessible but not owned — shared_only=True
        #   computes the set difference (accessible − owned).
        # "all": all accessible sessions (legacy default). A project folder
        #   additionally gates on owned_by so a shared session with a
        #   like-named project stays out of the viewer's own folder.
        # mine/shared require an identity anchor (owned_by / accessible_by).
        # Passing None into the store's shared_only path raises ValueError.
        # "archived" is owner-scoped with a project (name resolution needs owned_by);
        # without a project it includes accessible archives. Preserve it in no-auth.
        effective_visibility = visibility
        if user_id is None and visibility in ("mine", "shared"):
            effective_visibility = "all"
        if effective_visibility == "mine":
            accessible_by_param: str | None = None
            owned_by_param: str | None = user_id
            shared_only_param = False
            # The sidebar tabs never send include_archived; agents listing their
            # own sessions (sys_session_list) do, to find archived workers.
            include_archived_param = include_archived
            archived_only_param = False
        elif effective_visibility == "shared":
            accessible_by_param = user_id
            owned_by_param = None
            shared_only_param = True
            include_archived_param = include_archived
            archived_only_param = False
        elif effective_visibility == "archived":
            accessible_by_param = user_id
            owned_by_param = user_id if project else None
            shared_only_param = False
            # archived_only=True implies include_archived=True — the store
            # filters to archived=True regardless of include_archived.
            include_archived_param = True
            archived_only_param = True
        else:  # "all"
            accessible_by_param = user_id
            # A specific project folder ("My sessions"-only) must show only the
            # viewer's own sessions — a session shared with them but filed under a
            # like-named project belongs on "Shared with me", not in this folder.
            # Passing owned_by here also scopes the dual-read's first-class half:
            # the store resolves the project NAME to the caller's own project id.
            # The flat list (project=None) and Unfiled (project="") stay unscoped so
            # shared sessions still surface for the "Shared with me" tab.
            owned_by_param = user_id if project else None
            shared_only_param = False
            include_archived_param = include_archived
            archived_only_param = False
        # Keep the legacy archive parameters used by Archive Library while
        # accepting upstream's visibility tabs. An explicit archive-only query
        # wins over the default "all" visibility.
        if archived_only:
            include_archived_param = True
            archived_only_param = True
        if sort_by == "archived_at" and not archived_only_param:
            raise OmnigentError(
                "sort_by='archived_at' requires an archived-only view",
                code=ErrorCode.INVALID_INPUT,
            )
        include_side_chats_resolved = kind == "any" and (host_id is not None or include_side_chats)

        def _list_store_page(page_limit: int) -> PagedList[Conversation]:
            return conversation_store.list_conversations(
                limit=page_limit,
                after=after,
                before=before,
                agent_id=agent_id,
                agent_name=agent_name,
                accessible_by=accessible_by_param,
                owned_by=owned_by_param,
                shared_only=shared_only_param,
                has_agent_id=True,
                # The store treats ``None`` as "no kind filter"; the API
                # spells that ``kind=any`` to keep the param required-ish
                # and pattern-validated.
                kind=None if kind == "any" else kind,
                order=order,
                sort_by=sort_by,
                search_query=normalized_query,
                search_scope=search_scope,
                include_archived=include_archived_param,
                archived_only=archived_only_param,
                host_id=host_id,
                live_only=live_only,
                created_after=created_after,
                created_before=created_before,
                updated_after=updated_after,
                updated_before=updated_before,
                active_after=active_after,
                active_before=active_before,
                archived_after=archived_after,
                archived_before=archived_before,
                project=project,
                pinned=pinned,
                # Pins are per-user: filter to the caller's own pin key.
                pinned_owner=user_id,
            )

        def read_page() -> PagedList[Conversation]:
            if include_side_chats_resolved:
                return _list_store_page(limit)
            return _list_page_without_side_chats(
                _list_store_page, limit, allow_reread=before is None
            )

        return await _session_list_page(
            request,
            read_page,
            user_id=user_id,
            include_preview=include_preview,
            include_side_chats=include_side_chats_resolved,
            expand_families=expand_families and not normalized_query,
            include_archived=include_archived_param,
            archived_only=archived_only_param,
        )

    @router.get(
        "/me/sessions", response_model=None, responses={200: {"model": StoppedSessionList}}
    )
    async def list_stopped_sessions(
        request: Request,
        liveness: Literal["stopped"],
        cursor: str | None = Query(default=None, max_length=96),
        limit: int = Query(default=50, ge=1, le=50),
        top_level_only: bool = Query(default=False),
    ) -> dict[str, Any]:
        """List the caller's stopped sessions, including failed sessions and children."""
        user_id = _require_user(request, auth_provider)
        store = getattr(request.app.state, "session_liveness_store", None)
        if store is None:
            raise HTTPException(404, "Session liveness is unavailable")
        boundary: tuple[float, str] | None = None
        if cursor is not None:
            try:
                stamp, session_id = cursor.split("/", 1)
                timestamp = float(stamp)
                if not math.isfinite(timestamp) or len(session_id) != 32:
                    raise ValueError("invalid cursor")
                boundary = timestamp, uuid_to_bytes(session_id).hex()
            except ValueError:
                raise OmnigentError(
                    "Invalid stopped-session cursor", code=ErrorCode.INVALID_INPUT
                ) from None
        now = time.time()
        hosts = await asyncio.to_thread(
            session_live_state.online_liveness_hosts,
            getattr(request.app.state, "host_store", None),
        )
        rows = await asyncio.to_thread(
            store.stopped_ids,
            user_id or RESERVED_USER_LOCAL,
            hosts,
            now=now,
            limit=limit + 1,
            cursor=boundary,
            top_level_only=top_level_only,
        )
        ids = [session_id for session_id, _ in rows[:limit]]

        def read_page() -> PagedList[Conversation]:
            conversations = conversation_store.get_conversations(ids)
            return PagedList(data=[conversations[sid] for sid in ids if sid in conversations])

        page = await _session_list_page(
            request,
            read_page,
            user_id=user_id,
            include_preview=False,
            include_side_chats=True,
            liveness_hosts=hosts,
        )
        board_store = getattr(request.app.state, "task_board_store", None)
        task_notes = (
            await asyncio.to_thread(
                board_store.latest_open_task_by_session, user_id or RESERVED_USER_LOCAL, ids
            )
            if board_store is not None
            else {}
        )
        messages = await _latest_message_items_for([item["id"] for item in page["data"]])
        for item in page["data"]:
            item["linked_task"] = task_notes.get(item["id"])
            error = (
                _last_task_error_from_labels(item.get("labels", {}))
                if item.get("liveness") == "failed"
                else None
            )
            preview = (
                error["message"]
                if error is not None
                else _latest_assistant_tail(messages.get(item["id"], []))
            )
            if preview:
                item["last_message_preview"] = preview
        next_cursor = None
        if len(rows) > limit:
            last_id, last_stamp = rows[limit - 1]
            next_cursor = f"{last_stamp}/{last_id}"
        return {"items": page["data"], "next_cursor": next_cursor}

    # ── GET /me/recent-sessions ─────────────────────────────────

    @router.get(
        "/me/recent-sessions",
        response_model=None,
        responses={200: {"model": SessionList}},
    )
    async def list_recent_sessions(
        request: Request,
        limit: int = Query(default=20, ge=1, le=20),
        after: str | None = Query(default=None),
        before: str | None = Query(default=None),
    ) -> dict[str, Any]:
        """
        List the caller's sessions by their own last interaction.

        "Interaction" is a human-origin user message, approval, or
        elicitation resolve, recorded per user on the session's root as an
        ``omnigent.touched.<user>`` label. Results are the caller's
        accessible, non-archived, ``kind="default"`` sessions, newest
        interaction first, falling back to creation time for sessions with
        no interaction. Agent activity never changes this order. Powers
        the sidebar's Recent sessions section, which shows a bounded count; cursors are rejected
        because the order is a label value with no row position.

        :param request: The incoming FastAPI request (for auth).
        :param limit: Maximum number of sessions to return (1-20,
            default 20).
        :param after: Unsupported — 422 when given.
        :param before: Unsupported — 422 when given.
        :returns: A :class:`PaginatedList` of :class:`SessionListItem`.
        """
        # require_user, not get_user_id: ``accessible_by=None`` means "no ACL
        # filter", so an unauthenticated request must fail closed with 401
        # (user_id stays None only when auth is disabled entirely).
        user_id = _require_user(request, auth_provider)
        if after is not None or before is not None:
            raise _RecentCursorUnsupported(
                "recent sessions are ordered by last interaction and do not support cursors",
                code=ErrorCode.INVALID_INPUT,
            )
        read_page = partial(
            conversation_store.list_conversations,
            limit=limit,
            accessible_by=user_id,
            has_agent_id=True,
            kind="default",
            include_archived=False,
            # Touches are per-user: order by the caller's own key, exactly as
            # the pin filter uses the caller's own pin key.
            touched_label_key=touched_label_key(user_id),
        )
        return await _session_list_page(request, read_page, user_id=user_id, include_preview=False)

    def _keep_warm_harnesses_for(
        convs: Sequence[Conversation],
        harnesses_by_id: dict[str, str | None],
    ) -> dict[tuple[str | None, str | None, str | None], str | None]:
        """
        Resolve harnesses for cache state and unsupported-source reasons.

        One harness resolution per distinct ``(agent_id, harness_override,
        sub_agent_name)`` triple, mirroring the sweeper's ``_harness_for``.
        Reuse the page's batched agent metadata.

        :param convs: Session rows on the page.
        :returns: Lookup keyed by the resolution triple; a missing key means
            the row's harness could not be resolved.
        """
        pending: dict[tuple[str | None, str | None, str | None], Conversation] = {}
        for conv in convs:
            key = (conv.agent_id, conv.harness_override, conv.sub_agent_name)
            pending.setdefault(key, conv)
        return {key: harnesses_by_id.get(conv.id) for key, conv in pending.items()}

    async def _cold_after_by_session_for(
        convs: Sequence[Conversation],
        app_state: Any,
    ) -> dict[str, int | None] | None:
        """
        Resolve each row's agent cold-after seconds through the sweeper.

        One preferences read per distinct owner, shared across the page.
        Blocking store reads, so they run on a worker thread. ``None`` when
        no sweeper is wired — rows then keep the per-family pill rule.

        :param convs: Session rows on the page.
        :param app_state: The app's ``.state``.
        :returns: Map keyed by conversation id, or ``None``.
        """
        sweeper = getattr(app_state, "child_keep_warm", None)
        if sweeper is None:
            return None
        return await asyncio.to_thread(
            sweeper.cold_after_for_many,
            convs,
            getattr(app_state, "user_preferences_store", None),
        )

    async def _reply_tier_sessions_for(
        convs: Sequence[Conversation],
        grants: Mapping[str, list[SessionPermission]],
        app_state: Any,
    ) -> set[str]:
        owners: dict[str, str] = {}
        for conv in convs:
            if stored_reply_state(conv.labels) is not None:
                owners[conv.id] = next(
                    (
                        grant.user_id
                        for grant in grants.get(conv.id, [])
                        if grant.level >= LEVEL_OWNER
                    ),
                    RESERVED_USER_LOCAL,
                )
        if not owners:
            return set()

        def enabled_sessions() -> set[str]:
            preferences = getattr(app_state, "user_preferences_store", None)
            if preferences is None:
                return set()
            enabled = {
                owner for owner in set(owners.values()) if preferences.reply_tier_enabled(owner)
            }
            return {session_id for session_id, owner in owners.items() if owner in enabled}

        return await asyncio.to_thread(enabled_sessions)

    def _comments_fingerprints_sync(
        conv_ids: list[str],
    ) -> dict[str, CommentsFingerprint]:
        """
        Batch-fetch comment change fingerprints for the given sessions.

        Shared by the ``GET /v1/sessions`` page builder (inside its read
        burst) and ``WS /v1/sessions/updates`` so both emit the same
        ``comments_count`` / ``comments_updated_at`` values and the
        stream's diff fires when a comment is added, edited, addressed,
        or deleted.

        :param conv_ids: Session ids to summarize,
            e.g. ``["conv_abc123"]``.
        :returns: Map from session id to its
            :class:`CommentsFingerprint`; empty when no comment store
            is wired. Sessions without comments are absent.
        """
        if comment_store is None or not conv_ids:
            return {}
        return comment_store.get_comments_fingerprints(conv_ids)

    async def _comments_fingerprints_for(
        conv_ids: list[str],
    ) -> dict[str, CommentsFingerprint]:
        """Threaded :func:`_comments_fingerprints_sync` for the updates stream."""
        return await asyncio.to_thread(_comments_fingerprints_sync, conv_ids)

    async def _latest_message_items_for(
        conv_ids: list[str],
    ) -> dict[str, list[ConversationItem]]:
        """
        Batch-fetch newest-first message items per session.

        One batched ``list_latest_message_items_for_conversations`` read
        serves the whole page (per-row ``list_items`` would be N+1
        traffic); stores without that method fall back to one
        ``list_items`` read per session. Shared by the preview and tail
        excerpt computations.

        :param conv_ids: Session ids on the current page,
            e.g. ``["conv_abc123"]``.
        :returns: Map from session id to its newest-first message items,
            ``[]`` where a per-session read failed and ``{}`` when the
            batch read fails outright.
        """
        if not conv_ids:
            return {}
        try:
            batched = await asyncio.to_thread(
                conversation_store.list_latest_message_items_for_conversations,
                conv_ids,
                10,
            )
        except (AttributeError, TypeError):
            per_row: dict[str, list[ConversationItem]] = {}
            for conv_id in conv_ids:
                try:
                    items = await asyncio.to_thread(
                        conversation_store.list_items,
                        conv_id,
                        type="message",
                        order="desc",
                        limit=10,
                    )
                except Exception:
                    per_row[conv_id] = []
                    continue
                per_row[conv_id] = items.data
            return per_row
        except Exception:
            return {}
        return {conv_id: batched.get(conv_id, []) for conv_id in conv_ids}

    async def _message_previews_for(
        conv_ids: list[str],
    ) -> dict[str, str | None]:
        """
        Batch-fetch one message preview excerpt per session.

        Previews are computed with the shared ``_latest_message_preview``
        excerpt function over the newest-first items from
        ``_latest_message_items_for``. Sessions without visible
        messages map to ``None``.

        :param conv_ids: Session ids on the current page,
            e.g. ``["conv_abc123"]``.
        :returns: Map from session id to its preview excerpt.
        """
        latest_items = await _latest_message_items_for(conv_ids)
        return {
            conv_id: _latest_message_preview(latest_items.get(conv_id, [])) for conv_id in conv_ids
        }

    pull_request_store = server_prs.open_store(conversation_store)

    def _pull_request_summaries_sync(conv_ids: list[str]) -> dict[str, SessionSummary]:
        """
        Read each session's first linked pull request in one query.

        Safe inside :func:`shared_read_scope`: a failed read rolls the shared
        session back so the enclosing burst's later reads still run.

        :param conv_ids: Session ids to summarize, e.g. ``["conv_abc123"]``.
        :returns: Raw store summaries; empty without PR storage or on failure.
        """
        if pull_request_store is None or not conv_ids:
            return {}
        try:
            return pull_request_store.summaries(conv_ids)
        except Exception:  # The list must load even if PR storage fails.
            rollback_shared_reads()
            _logger.warning("Could not load session pull requests", exc_info=True)
            return {}

    async def _pull_requests_for(
        conv_ids: list[str],
    ) -> dict[str, tuple[SessionPullRequestSummary | None, bool]]:
        """
        Batch-fetch each session's first linked pull request in one query.

        Shared by the ``GET /v1/sessions`` page builder and
        ``WS /v1/sessions/updates``, so a PR the host reports reaches the
        sidebar and canvas through the stream's diff. Listed sessions the
        server hasn't imported, or whose first open PR is stale, are
        refreshed from their runner or host in the background.

        :param conv_ids: Session ids to summarize, e.g. ``["conv_abc123"]``.
        :returns: Map from session id to its first PR (or ``None``) and whether
            it is synced; the map is empty without PR storage.
        """
        summaries = await asyncio.to_thread(_pull_request_summaries_sync, conv_ids)
        return _pull_requests_from_summaries(summaries)

    def _pull_requests_from_summaries(
        summaries: dict[str, SessionSummary],
    ) -> dict[str, tuple[SessionPullRequestSummary | None, bool]]:
        """Shape store summaries for list items, requesting refreshes of stale ones.

        :param summaries: Output of :func:`_pull_request_summaries_sync`.
        :returns: Map from session id to its first PR (or ``None``) and whether
            it is synced.
        """
        now = time.time()
        if pull_request_refresher is not None:
            for conv_id, summary in summaries.items():
                if server_prs.needs_refresh(summary, now=now):
                    pull_request_refresher.request(conv_id)
        return {
            conv_id: (
                SessionPullRequestSummary(**server_prs.primary_summary(summary.primary))
                if summary.primary is not None
                else None,
                summary.synced,
            )
            for conv_id, summary in summaries.items()
        }

    # ── WS /sessions/updates ────────────────────────────────────

    async def _fetch_watched_items(
        watched: list[str],
        user_id: str | None,
        app_state: Any,
        connection: HTTPConnection | None = None,
    ) -> list[dict[str, Any]]:
        """
        Build current list-item payloads for the watched ids.

        Reads exactly the same sources as ``GET /v1/sessions`` (the
        relay-fed status cache plus the conversation store) and enforces
        per-session read access: ids the user cannot access, that don't
        exist, or that aren't sessions (no ``agent_id``) are silently
        omitted. This is the pull the session-updates stream diffs each
        interval — it is a drop-in for the client's former list poll, not
        a new event source, so it carries no new cross-replica semantics.

        When ``liveness_lookup`` is wired, each payload also carries
        ``runner_online`` and ``host_online`` (the same values
        ``GET /health`` and ``GET /v1/sessions`` return), so the client
        can drop its per-session ``/health`` poll for watched sessions.

        :param watched: Conversation ids the client is currently
            displaying, e.g. ``["conv_abc", "conv_def"]``. Already
            deduplicated and length-capped by the caller.
        :param user_id: The authenticated requesting user, or ``None``
            when permissions are disabled, e.g. ``"alice@example.com"``.
        :param app_state: The websocket app's ``.state``, read for the
            keep-warm sweeper and preferences store.
        :param connection: The stream's connection. Checks permission protocol and limits an
            agent's watched sessions the same way as its session list.
        :returns: One JSON-ready dict per accessible, existing watched
            session, in no particular order.
        """
        if not watched:
            return []
        if permission_store is not None:
            perms_by_conv = await asyncio.to_thread(permission_store.list_for_sessions, watched)
            user_is_admin = (
                await asyncio.to_thread(permission_store.is_admin, user_id)
                if user_id is not None
                else False
            )
        else:
            perms_by_conv = {}
            user_is_admin = False

        def _load_sessions(ids: list[str]) -> list[Conversation]:
            """Bulk-load the accessible conversations that are sessions
            (non-null ``agent_id``) in one batched store call, preserving
            the caller's id order for deterministic output."""
            by_id = conversation_store.get_conversations(ids)
            return [
                conv
                for cid in ids
                if (conv := by_id.get(cid)) is not None and conv.agent_id is not None
            ]

        convs = await asyncio.to_thread(_load_sessions, list(watched))
        project_levels = (
            await asyncio.to_thread(_project_levels, user_id, convs, perms_by_conv, user_is_admin)
            if permission_store is not None
            else {}
        )
        if permission_store is not None:
            convs = [
                conv
                for conv in convs
                if conv.id in project_levels
                or _permission_level_from_grants(
                    user_id, perms_by_conv.get(conv.id, []), user_is_admin
                )
                is not None
            ]
        if connection is not None:
            await _require_list_permission_protocol(connection, convs)
            if agent_scope_enabled(connection):
                # An agent watches only sessions it may read, as in the list.
                hidden = await asyncio.to_thread(
                    connection.app.state.agent_session_scope.hidden_ids, connection, convs
                )
                convs = [conv for conv in convs if conv.id not in hidden]
        if not convs:
            return []
        from omnigent.server.session_families import project_families

        convs, family_info = await asyncio.to_thread(
            project_families, conversation_store, permission_store, convs, user_id
        )
        unique_agent_ids = list({c.agent_id for c in convs if c.agent_id is not None})
        agent_template_ids = await asyncio.to_thread(
            agent_store.get_template_ids, unique_agent_ids
        )
        conv_ids = [c.id for c in convs]
        (
            agent_metadata,
            child_ids_by_parent,
            comments_fingerprints,
            pull_requests,
        ) = await asyncio.gather(
            asyncio.to_thread(_session_agent_metadata, convs),
            asyncio.to_thread(
                conversation_store.list_child_conversation_ids_by_parent,
                conv_ids,
            ),
            _comments_fingerprints_for(conv_ids),
            _pull_requests_for(conv_ids),
        )
        agent_names_by_id, harnesses_by_id = agent_metadata
        pending_counts, pending_revisions = pending_elicitations.counts_and_revisions_for(conv_ids)
        own_pending_ids = pending_elicitations.actionable_prompts_for(conv_ids)
        all_child_ids = {child_id for ids in child_ids_by_parent.values() for child_id in ids}
        child_rows = (
            await asyncio.to_thread(
                conversation_store.get_session_list_state,
                list(all_child_ids),
                label_keys=(_SUBAGENT_ACTIVITY_UNVERIFIED_LABEL_KEY,),
            )
            if all_child_ids
            else {}
        )
        activity_unverified_child_ids = {
            child_id
            for child_id, child in child_rows.items()
            if child.labels.get(_SUBAGENT_ACTIVITY_UNVERIFIED_LABEL_KEY) == "true"
        }
        child_pending = await _child_pending_elicitations_by_parent(
            child_ids_by_parent,
            child_rows,
            liveness_lookup,
        )
        keep_warm_harnesses = _keep_warm_harnesses_for(convs, harnesses_by_id)
        cold_after_by_session = await _cold_after_by_session_for(convs, app_state)
        reply_tier_sessions = await _reply_tier_sessions_for(convs, perms_by_conv, app_state)
        liveness_hosts = (
            await asyncio.to_thread(
                session_live_state.online_liveness_hosts, getattr(app_state, "host_store", None)
            )
            if any(
                conv.host_id is not None and conv.task_board_liveness is not None for conv in convs
            )
            else None
        )
        items = [
            _build_session_list_item(
                conv,
                agent_names_by_id=agent_names_by_id,
                agent_template_ids=agent_template_ids,
                harness=harnesses_by_id.get(conv.id),
                grants=perms_by_conv.get(conv.id, []),
                user_id=user_id,
                user_is_admin=user_is_admin,
                permissions_enabled=permission_store is not None,
                project_level=project_levels.get(conv.id),
                pending_count=pending_counts.get(conv.id, 0),
                child_pending_count=child_pending.counts.get(conv.id, 0),
                pending_revision=pending_revisions.get(conv.id, 0),
                child_session_ids=child_ids_by_parent[conv.id],
                comments_fingerprint=comments_fingerprints.get(conv.id),
                activity_unverified_child_ids=activity_unverified_child_ids,
                keep_warm_harnesses=keep_warm_harnesses,
                cold_after_by_session=cold_after_by_session,
                pull_request=pull_requests.get(conv.id, (None, None))[0],
                pull_requests_synced=pull_requests.get(conv.id, (None, None))[1],
                reply_tier_enabled=conv.id in reply_tier_sessions,
                liveness_hosts=liveness_hosts,
            )
            for conv in convs
        ]
        for item in items:
            item.family = family_info.get(item.id)
            if item.family and item.family.pinned and item.family.representative_id == item.id:
                item.labels[PINNED_LABEL_KEY] = item.family.pinned_at or "1"
        await _apply_liveness_to_items(items, liveness_lookup)
        await _apply_pending_approval_attention(
            items, own_pending_ids, child_pending.actionable_ids_by_parent, liveness_lookup
        )
        # Full-row dumps (every field, nulls included) — NOT exclude_none. The
        # stream is a diff source: the client overlays these onto its cached
        # rows, so a field that cleared to null must arrive as an explicit null
        # (an absent key would leave the stale value in the cache). The client
        # converts null → undefined on apply, so a cleared field lands in the
        # same shape GET /v1/sessions produces (absent), and the
        # ``permission_level === null`` full-access sentinel in the web sidebar
        # is never tripped by a streamed null. The GET list endpoint keeps
        # exclude_none — it replaces whole pages, so it has nothing to clear.
        #
        # search_snippet is excluded: it is search-only (populated just by
        # GET /v1/sessions?search_query=), so this no-query path always has it
        # None. Dumping it as an explicit null would overwrite a snippet the
        # search response put in the client cache, making the palette's match
        # preview flicker away on the next stream tick. Omitting the key leaves
        # the cached snippet untouched.
        return [item.model_dump(exclude={"search_snippet"}) for item in items]

    @router.websocket("/sessions/updates")
    async def session_updates(websocket: WebSocket) -> None:
        """
        Push session-list changes for a client-supplied watch-set.

        Replaces the web app's 4 s HTTP poll of ``GET /v1/sessions``
        with one persistent connection. Protocol (JSON text frames):

        - **client → server**:
          ``{"type": "watch", "session_ids": [...]}`` — the ids the
          client is currently displaying. Sent on connect and re-sent
          whenever the visible set changes (scroll / filter /
          pagination); it fully replaces the prior watch-set. Unknown
          message shapes are ignored for forward compatibility.
          ``{"type": "hello", "device_id": str, "device_label": str,
          "can_ring": bool}`` — announce this connection as a
          sound-alert ringer for the user; re-sent when the device's
          sound preferences change.
          ``{"type": "activity"}`` — the user interacted with this
          device; lets the alert picker prefer it.
        - **server → client**:
          ``{"type": "snapshot", "items": [SessionListItem, ...]}`` once
          per ``watch`` (full state for the new set), then
          ``{"type": "changed", "items": [...]}`` /
          ``{"type": "removed", "ids": [...]}`` deltas as watched
          sessions change, ``{"type": "access_changed", "ids": [...]}``
          when a watched session is newly shared with the user (its row
          may be unchanged, so list membership must be re-read), and
          ``{"type": "heartbeat"}`` when idle.
          ``{"type": "sound_alert", "alert_id": str, "session_id": str,
          "level": str}`` on the one connection chosen to play a
          claimed alert.

        Optional feature extensions accept additional watch fields. Factory accepts
        ``tickets: [{project_id, ticket_id}]`` (at most ten); omitted preserves it,
        an empty list clears it. It emits ``ticket_activity`` with a position or
        ``ticket_removed`` without one, rechecking access on every scan.

        Watched-row freshness is pull-based — each interval the server
        re-reads the watched ids (the same read ``GET /v1/sessions`` does)
        and emits only what changed. *Discovery* of sessions the client
        isn't watching yet (created / forked / shared elsewhere) is instead
        push-based: a ``session_added`` event on this user's
        :mod:`user_session_stream` channel makes the server push the new
        session as a ``changed`` frame, which the client reconciles into the
        sidebar. Together these mean an idle list makes zero HTTP polls yet a
        new session still appears within a tick of being created.

        :param websocket: The incoming FastAPI :class:`WebSocket`.
        """
        user_id = auth_provider.get_user_id(websocket) if auth_provider is not None else None
        # When permissions are enabled, an unauthenticated socket can see
        # nothing useful and must not be allowed to probe ids; reject the
        # handshake (mirrors the terminal-attach authorization gate).
        if permission_store is not None and user_id is None:
            raise WebSocketException(
                code=status.WS_1008_POLICY_VIOLATION,
                reason="authentication required",
            )
        # WebSockets bypass the HTTP middleware that attributes debug-log rows
        # to the request's user; this handler task is per-connection, so the
        # binding cannot leak across sockets.
        set_current_user_id(user_id)
        await websocket.accept()
        _logger.info(
            "session-updates stream connected",
            extra=debug_event("session_updates", phase="connected"),
        )
        owner = user_id or RESERVED_USER_LOCAL
        conn_id = uuid.uuid4().hex

        watched: list[str] = []
        # Last SessionListItem dump sent per id, used to diff. Keyed only
        # by currently-watched ids; pruned when the watch-set narrows.
        last_sent: dict[str, dict[str, Any]] = {}
        last_send_monotonic = time.monotonic()
        # Serializes the read-diff-send-update critical section between the
        # reader (snapshot on watch) and the ticker (interval deltas) so
        # they never interleave updates to ``last_sent``.
        emit_lock = asyncio.Lock()

        async def _send(frame: dict[str, Any]) -> None:
            """
            Serialize and send one frame, stamping the last-send time so
            the heartbeat timer measures idleness from the last real send.

            :param frame: The outgoing frame, e.g.
                ``{"type": "changed", "items": [...]}``. Sent as JSON text.
            """
            nonlocal last_send_monotonic
            # Stamp the active trace context into the frame so a client
            # with browser-side propagation can correlate sidebar updates
            # to the trace that produced them. No-op when no span is
            # active (idle heartbeats/snapshots), keeping the frame
            # wire-identical in the common case.
            from omnigent.runtime import telemetry

            telemetry.record_message_payload(frame)
            telemetry.inject_trace_context(frame)
            await websocket.send_text(json.dumps(frame))
            last_send_monotonic = time.monotonic()

        async def _send_sound_alert(frame: dict[str, Any]) -> None:
            """
            Deliver a sound-alert frame from the claim route.

            Registered as this connection's ringer ``send``; serializes
            with the ticker/reader through the handler's emit lock like
            every other frame on the stream.

            :param frame: The ``sound_alert`` frame to send.
            """
            async with emit_lock:
                await _send(frame)

        from omnigent.server.session_updates_extensions import SessionUpdatesExtension

        extension_factory = getattr(websocket.app.state, "session_updates_extension", None)
        extension: SessionUpdatesExtension | None = None
        extension_ready = asyncio.Event()

        async def _emit_extension(*, snapshot: bool = False) -> None:
            if extension is None:
                return
            try:
                async with contextlib.aclosing(extension.frames(snapshot=snapshot)) as frames:
                    async for frame in frames:
                        await _send(frame)
            except WebSocketDisconnect:
                raise
            except Exception:
                _logger.warning("session-updates extension read failed; retrying", exc_info=True)

        async def _extension_wakes() -> None:
            await extension_ready.wait()
            assert extension is not None
            while True:
                try:
                    await extension.wait()
                    async with emit_lock:
                        await _emit_extension()
                except WebSocketDisconnect:
                    raise
                except Exception:
                    _logger.warning(
                        "session-updates extension wake failed; retrying", exc_info=True
                    )
                    await asyncio.sleep(1)

        async def _emit_snapshot() -> None:
            """Send a full snapshot for the current watch-set and reset the
            diff baseline to it."""
            items = await _fetch_watched_items(watched, user_id, websocket.app.state, websocket)
            dumps = {item["id"]: item for item in items}
            last_sent.clear()
            last_sent.update(dumps)
            await _send({"type": "snapshot", "items": list(dumps.values())})

        async def _emit_deltas() -> None:
            """Diff the watched ids against the last frame and send only the
            changes; emit a heartbeat when nothing changed but the link has
            been idle."""
            nonlocal last_send_monotonic
            if watched:
                items = await _fetch_watched_items(
                    watched, user_id, websocket.app.state, websocket
                )
                current = {item["id"]: item for item in items}
                changed = [dump for cid, dump in current.items() if last_sent.get(cid) != dump]
                # Removed = a still-watched id that no longer resolves (lost
                # access or deleted). De-watched ids are pruned silently
                # below, not reported as removed.
                removed = [cid for cid in watched if cid not in current and cid in last_sent]
                last_sent.clear()
                last_sent.update(current)
                if changed:
                    await _send({"type": "changed", "items": changed})
                if removed:
                    await _send({"type": "removed", "ids": removed})
            from omnigent.server.routes import sessions as _sf

            if time.monotonic() - last_send_monotonic >= _sf._SESSION_UPDATES_HEARTBEAT_INTERVAL_S:
                await _send({"type": "heartbeat"})

        async def _reader() -> None:
            """Apply incoming watch-set updates and snapshot each one."""
            nonlocal watched, extension
            while True:
                raw = await websocket.receive_text()
                try:
                    msg = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if not isinstance(msg, dict):
                    continue
                msg_type = msg.get("type")
                if msg_type == "hello":
                    # Device announcement; a repeated hello replaces the record.
                    device_id = msg.get("device_id")
                    device_label = msg.get("device_label")
                    can_ring = msg.get("can_ring")
                    if (
                        isinstance(device_id, str)
                        and len(device_id) <= 64
                        and isinstance(device_label, str)
                        and len(device_label) <= 80
                        and isinstance(can_ring, bool)
                    ):
                        sound_alerts.register(
                            owner,
                            conn_id,
                            device_id=device_id,
                            device_label=device_label,
                            can_ring=can_ring,
                            send=_send_sound_alert,
                        )
                    continue
                if msg_type == "activity":
                    sound_alerts.touch(owner, conn_id)
                    continue
                if msg_type != "watch":
                    # Forward-compatible: ignore frames we don't understand.
                    continue
                ids = msg.get("session_ids")
                if not isinstance(ids, list):
                    continue
                # Dedupe preserving order, keep only strings. Dedupe fully
                # first, then cap — so the truncation count below is the real
                # number of distinct ids dropped, not skewed by duplicates that
                # happen to sit past the cap.
                deduped: list[str] = []
                unique: set[str] = set()
                for cid in ids:
                    if isinstance(cid, str) and cid not in unique:
                        unique.add(cid)
                        deduped.append(cid)
                from omnigent.server.routes import sessions as _sf

                if len(deduped) > _sf._SESSION_UPDATES_MAX_WATCHED:
                    # Ids past the cap get no push updates and are never reported
                    # "removed" (they aren't watched). The client's low-rate list
                    # reconciliation still covers them, but log the silent drop so
                    # an oversized watch-set is diagnosable rather than invisible.
                    _logger.warning(
                        "session-updates watch-set truncated to %d of %d distinct ids "
                        "for user %r; ids beyond the cap rely on list-poll reconciliation",
                        _sf._SESSION_UPDATES_MAX_WATCHED,
                        len(deduped),
                        user_id,
                    )
                    deduped = deduped[: _sf._SESSION_UPDATES_MAX_WATCHED]
                # The watched set after capping — used to prune baselines for ids
                # the client no longer watches (including any just truncated).
                watched_set = set(deduped)
                # Handle the watch under a span parented on any trace
                # context the browser stamped into the frame, so the
                # snapshot read (and its DB spans) nest under the
                # client-originated trace.
                from omnigent.runtime import telemetry

                with telemetry.consume_frame_span("session_updates.watch", msg):
                    async with emit_lock:
                        watched = deduped
                        # Drop baselines for ids no longer watched so they
                        # can't surface as spurious "removed" later.
                        for stale in [cid for cid in last_sent if cid not in watched_set]:
                            del last_sent[stale]
                        await _emit_snapshot()
                        if extension is None and extension_factory is not None:
                            try:
                                extension = extension_factory(websocket, user_id, msg)
                                if extension is not None:
                                    extension_ready.set()
                            except Exception:
                                _logger.warning(
                                    "session-updates extension unavailable", exc_info=True
                                )
                        if extension is not None and extension.watch(msg):
                            await _emit_extension(snapshot=True)

        async def _ticker() -> None:
            """Emit deltas / heartbeats on a fixed interval."""
            while True:
                from omnigent.server.routes import sessions as _sf

                await asyncio.sleep(_sf._SESSION_UPDATES_RESCAN_INTERVAL_S)
                async with emit_lock:
                    try:
                        await _emit_deltas()
                    except WebSocketDisconnect:
                        # The client went away mid-send — the normal terminal
                        # condition. Propagate so the stream tears down and the
                        # reader/ticker pair is cancelled.
                        raise
                    except Exception:
                        # A transient store/DB read failure must not kill a live
                        # stream and force every watcher to reconnect +
                        # re-snapshot. Log it and try again next interval; the
                        # diff is recomputed from scratch each tick, so a skipped
                        # tick costs at most one delayed delta. (CancelledError
                        # is not an Exception subclass, so cancellation still
                        # propagates.)
                        _logger.warning(
                            "session-updates delta tick failed; retrying next interval",
                            exc_info=True,
                        )
                    await _emit_extension()

        async def _discovery() -> None:
            """Push sessions newly made accessible to this user — created,
            forked, or shared from elsewhere — so they enter the sidebar
            without a list poll.

            Such ids are NOT in the client's watch-set (the client doesn't
            know about them yet), so the per-interval diff can't surface them.
            This reacts to the create/grant event instead: it fetches the one
            announced id (access-checked, same as the watch path) and pushes
            it. The client reconciles the unknown id into its cache, then
            re-sends its watch-set including it, after which it is tracked
            like any normal watched row. Idle users with no new sessions
            receive nothing — so the zero-traffic property holds."""
            async for evt in user_session_stream.subscribe(_discovery_key(user_id)):
                if not isinstance(evt, dict):
                    continue
                evt_type = evt.get("type")
                if evt_type == "session_added":
                    sid = evt.get("session_id")
                    if not isinstance(sid, str):
                        continue
                    async with emit_lock:
                        try:
                            items = await _fetch_watched_items(
                                [sid], user_id, websocket.app.state, websocket
                            )
                            if items and sid in watched:
                                # The interval diff covers the row, but a grant
                                # that leaves the row unchanged (e.g. a direct
                                # read share of a session already readable by
                                # link) emits no delta. Tell the client its access
                                # changed so it re-reads list membership.
                                await _send({"type": "access_changed", "ids": [sid]})
                            elif items:
                                await _send({"type": "changed", "items": items})
                        except WebSocketDisconnect:
                            # Client gone mid-send — propagate to tear the stream down.
                            raise
                        except Exception:
                            # A transient read/send failure for one announcement
                            # must not drop the whole stream; the session is still
                            # discoverable on the client's next list reconcile.
                            _logger.warning(
                                "session-updates discovery push failed for %r; "
                                "falling back to list reconcile",
                                sid,
                                exc_info=True,
                            )
                elif evt_type == "hosts_changed":
                    async with emit_lock:
                        try:
                            await _send({"type": "hosts_changed"})
                        except WebSocketDisconnect:
                            raise
                        except Exception:
                            _logger.warning(
                                "hosts-changed push failed; client will rely on fallback poll",
                                exc_info=True,
                            )
                elif evt_type == "projects_changed":
                    async with emit_lock:
                        try:
                            await _send({"type": "projects_changed"})
                        except WebSocketDisconnect:
                            raise
                        except Exception:
                            _logger.warning(
                                "projects-changed push failed; client converges on next load",
                                exc_info=True,
                            )
                elif evt_type == "system_status_changed":
                    async with emit_lock:
                        try:
                            await _send({"type": "system_status_changed"})
                        except WebSocketDisconnect:
                            raise
                        except Exception:
                            _logger.warning(
                                "system-status-changed push failed; client converges on next load",
                                exc_info=True,
                            )

        reader_task = asyncio.create_task(_reader(), name="session-updates-reader")
        ticker_task = asyncio.create_task(_ticker(), name="session-updates-ticker")
        discovery_task = asyncio.create_task(_discovery(), name="session-updates-discovery")
        extension_task = asyncio.create_task(_extension_wakes(), name="session-updates-extension")
        tasks = {reader_task, ticker_task, discovery_task, extension_task}
        try:
            done, pending = await asyncio.wait(
                tasks,
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
            for task in done:
                exc = task.exception()
                # A client disconnect is the normal terminal condition; any
                # other exception is a real bug worth surfacing in logs.
                if exc is not None and not isinstance(exc, WebSocketDisconnect):
                    _logger.warning(
                        "session-updates stream task crashed: %r",
                        exc,
                        extra=debug_event("session_updates", phase="error"),
                    )
        finally:
            sound_alerts.unregister(owner, conn_id)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if extension is not None:
                extension.close()
            _logger.info(
                "session-updates stream disconnected",
                extra=debug_event("session_updates", phase="disconnected"),
            )
            with contextlib.suppress(RuntimeError):
                await websocket.close()

    @router.post("/me/sound-alerts/claim", status_code=status.HTTP_202_ACCEPTED)
    async def claim_sound_alert(request: Request, body: SoundAlertClaimRequest) -> dict[str, bool]:
        """
        Claim one sound alert and deliver it to exactly one device.

        Every client that detects the same transition calls this; the first
        claim wins. The server picks one of the owner's registered ringer
        connections (see :mod:`omnigent.server.sound_alerts`) and pushes the
        alert to it — the chosen device plays, not necessarily the caller.

        :param request: The incoming claim request.
        :param body: Alert identity, session, and transition level.
        :returns: ``{"delivered": bool}`` — whether a device accepted it.
        """
        user_id = _get_user_id(request, auth_provider)
        owner = user_id or RESERVED_USER_LOCAL
        await _require_access(
            user_id, body.session_id, LEVEL_READ, permission_store, conversation_store
        )
        primary_device_id = await asyncio.to_thread(
            _sound_alert_primary_device_id, request.app.state, owner
        )
        delivered = await sound_alerts.claim(
            owner,
            alert_id=body.alert_id,
            session_id=body.session_id,
            level=body.level,
            primary_device_id=primary_device_id,
        )
        return {"delivered": delivered}

    # ── Codex-native goal controls ───────────────────────────────

    from omnigent.server.routes.codex.sessions import register_codex_session_routes

    register_codex_session_routes(
        router,
        conversation_store=conversation_store,
        runner_router=runner_router,
        auth_provider=auth_provider,
        permission_store=permission_store,
        runner_exit_reports=runner_exit_reports,
    )

    # ── PATCH /sessions/{session_id} ────────────────────────────

    @router.post(
        "/sessions/{session_id}/agent-title",
        response_model=AutomaticSessionRenameResponse,
    )
    async def rename_session_from_agent(
        request: Request,
        session_id: str,
        body: AutomaticSessionRenameRequest,
    ) -> AutomaticSessionRenameResponse:
        """Apply title requirements to an agent proposal before a guarded rename."""
        user_id = _get_user_id(request, auth_provider)
        await _require_access(
            user_id, session_id, LEVEL_EDIT, permission_store, conversation_store
        )
        conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
        if conv is None:
            raise _session_not_found()
        if conv.parent_conversation_id is not None:
            return AutomaticSessionRenameResponse(renamed=False, reason="not_top_level")

        title = " ".join(body.title.split())
        if "\n" in body.title or "\r" in body.title or len(title) < 2:
            raise OmnigentError(
                "title must be a single non-empty line",
                code=ErrorCode.INVALID_INPUT,
            )
        if background_title_coordinator is not None:
            title = await background_title_coordinator.format_agent_title(
                BackgroundTitleRequest(
                    session_id=session_id,
                    prompt=title,
                    agent_id=conv.agent_id,
                    harness_override=conv.harness_override,
                    model_override=conv.model_override,
                    sub_agent_name=conv.sub_agent_name,
                )
            )
            if title is None:
                return AutomaticSessionRenameResponse(renamed=False, reason="generation_failed")
        updated = await asyncio.to_thread(
            conversation_store.rename_conversation_if_title_matches,
            session_id,
            conv.title or "",
            title,
        )
        if updated is None:
            return AutomaticSessionRenameResponse(renamed=False, reason="title_changed")
        return AutomaticSessionRenameResponse(renamed=True, title=updated.title)

    @router.post(
        "/sessions/{session_id}/auto-title",
        response_model=AutomaticSessionRenameResponse,
    )
    async def automatically_rename_session(
        request: Request,
        session_id: str,
        body: AutomaticSessionRenameRequest,
    ) -> AutomaticSessionRenameResponse:
        """Replace the deterministic first-message title when still current."""
        user_id = _get_user_id(request, auth_provider)
        await _require_access(
            user_id,
            session_id,
            LEVEL_EDIT,
            permission_store,
            conversation_store,
        )
        conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
        if conv is None:
            raise OmnigentError("Session not found", code=ErrorCode.NOT_FOUND)
        if conv.parent_conversation_id is not None:
            return AutomaticSessionRenameResponse(renamed=False, reason="not_top_level")

        title = " ".join(body.title.split())
        if "\n" in body.title or "\r" in body.title or len(title) < 2:
            raise OmnigentError(
                "title must be a single non-empty line",
                code=ErrorCode.INVALID_INPUT,
            )

        page = await asyncio.to_thread(
            conversation_store.list_items,
            session_id,
            100,
            None,
            None,
            "asc",
            None,
        )
        seed_title: str | None = None
        for item in page.data:
            seed_title = synthesize_conversation_title(_title_content_from_item(item))
            if seed_title is not None:
                break
        if seed_title is None:
            return AutomaticSessionRenameResponse(renamed=False, reason="no_seed")
        if conv.title != seed_title:
            return AutomaticSessionRenameResponse(renamed=False, reason="title_changed")
        # A run's workflow name isn't a seed, even when its first message reads the same.
        if await asyncio.to_thread(
            titled_for_workflow_run, conversation_store, session_id, conv.title
        ):
            return AutomaticSessionRenameResponse(renamed=False, reason="title_changed")
        updated = await asyncio.to_thread(
            conversation_store.rename_conversation_if_title_matches,
            session_id,
            seed_title,
            title,
        )
        if updated is None:
            return AutomaticSessionRenameResponse(renamed=False, reason="title_changed")
        return AutomaticSessionRenameResponse(renamed=True, title=updated.title)

    @router.post(
        "/sessions/{session_id}/model-override/reset",
        response_model=ResetSessionModelOverrideResponse,
    )
    async def reset_session_model_override(
        request: Request,
        session_id: str,
        body: ResetSessionModelOverrideRequest,
    ) -> ResetSessionModelOverrideResponse:
        """Retire a rejected pick after fallback without replacing a newer selection."""
        user_id = _get_user_id(request, auth_provider)
        await _require_access(
            user_id, session_id, LEVEL_EDIT, permission_store, conversation_store
        )
        conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
        if conv is None or conv.agent_id is None:
            raise _session_not_found()
        try:
            validate_model_override(body.expected_model_override)
        except ValueError as exc:
            raise OmnigentError(
                f"invalid expected_model_override: {exc}", code=ErrorCode.INVALID_INPUT
            ) from exc
        # The terminal already launched its fallback. This only retires metadata;
        # forwarding another model change could undo a concurrent live selection.
        # Winning compare-and-clear also clears session-level model-resolution
        # notes atomically inside the same store transaction.
        reset = await asyncio.to_thread(
            conversation_store.clear_model_override_if_matches,
            session_id,
            body.expected_model_override,
        )
        return ResetSessionModelOverrideResponse(reset=reset)

    @router.patch(
        "/sessions/{session_id}",
        response_model=None,
        responses={200: {"model": SessionResponse}},
    )
    async def update_session(
        request: Request,
        session_id: str,
        body: UpdateSessionRequest,
        background_tasks: BackgroundTasks,
        include_usage: bool = Query(default=True),
    ) -> SessionResponse | JSONResponse:
        """
        Update a session's mutable fields. When ``runner_id`` is
        provided, this is the mutable affinity primitive for the Alpha
        runner-state pivot: create-bind, resume-bind, and recover-bind
        all send the currently registered runner id, and the server
        atomically replaces ``conversations.runner_id`` with that
        value using last-write-wins semantics. Title, labels, and
        reasoning-effort updates remain supported for existing
        sessions clients.

        :param request: The incoming FastAPI request (for auth).
        :param session_id: Session/conversation identifier,
            e.g. ``"conv_abc123"``.
        :param body: The validated :class:`UpdateSessionRequest`.
        :param background_tasks: Work run after the response is sent, e.g. the
            ``unlisted_model`` notice.
        :param include_usage: When ``False``, skip usage aggregation in the
            response. Metadata writes during native launch do not need it.
        :returns: The updated :class:`SessionResponse` snapshot, with
            ``items`` always empty — PATCH callers use only scalar
            fields, and transcripts are served by
            ``GET /sessions/{id}/items``.
        :raises OmnigentError: 400 if the runner is not
            registered; 404 if no session exists.
        """
        # A live effort/model change must read the settings its predecessor confirmed
        # or restored; otherwise a refusal can restore a value Codex never applied.
        settings_change_requested = bool(
            {"reasoning_effort", "model_override"} & body.model_fields_set
        )
        if body.silent and settings_change_requested:
            from omnigent.server.routes._session_create_validation import session_acp_harness
            from omnigent.server.routes._sessions.helpers import _has_runner_tunnel_authority

            current = await asyncio.to_thread(conversation_store.get_conversation, session_id)
            if current is not None and not _has_runner_tunnel_authority(
                request, current, runner_tunnel_tokens
            ):
                harness = await asyncio.to_thread(
                    _resolve_harness, current, agent_store=agent_store, agent_cache=agent_cache
                )
                if harness == "pi" or await asyncio.to_thread(
                    session_acp_harness, current, agent_store, agent_cache
                ):
                    body = body.model_copy(update={"silent": False})
        if body.runner_id is not None and body.model_fields_set == {"runner_id"}:
            from omnigent.server.managed_hosts import move_claim_is_live

            user_id = _get_user_id(request, auth_provider)
            await _require_access(
                user_id, session_id, LEVEL_EDIT, permission_store, conversation_store
            )
            await asyncio.to_thread(
                require_named_source_private,
                request,
                user_id,
                conversation_store,
                permission_store,
            )
            owner_allowed = permission_store is None or check_session_access(
                user_id, session_id, LEVEL_OWNER, permission_store, conversation_store
            )
            if owner_allowed:
                current_for_move = await asyncio.to_thread(
                    conversation_store.get_conversation, session_id
                )
                if current_for_move is not None and move_claim_is_live(current_for_move.runner_id):
                    # Reject live move claims immediately without waiting behind recovery
                    # settlement; every actual runner mutation still acquires live_change.lock.
                    raise OmnigentError(
                        "The session is moving to a new sandbox. Try again once the move finishes.",
                        code=ErrorCode.CONFLICT,
                    )
        if (
            "speed_tier" in body.model_fields_set
            or "permission_mode" in body.model_fields_set
            or "approval_mode" in body.model_fields_set
            or body.runner_id is not None
            or (not body.silent and settings_change_requested)
        ):
            live_change = _live_settings_change(session_id)
            async with live_change.lock:
                return await _update_session(
                    request, session_id, body, include_usage, live_change, background_tasks
                )
        if settings_change_requested:
            return await _update_session(
                request,
                session_id,
                body,
                include_usage,
                _live_settings_change(session_id),
                background_tasks,
            )
        # Replay only archive requests whose lease conflict precedes
        # all writes. A new attempt reloads the caller's access and archive policy.
        if body.archived is not None and body.model_fields_set <= {
            "archived",
            "stop_when_idle",
            "keep_worktree",
            "delete_worktree",
            "worktree_archive_mode",
        }:
            return await _retry_host_admission_lease(
                _update_session,
                request,
                session_id,
                body,
                include_usage,
                background_tasks=background_tasks,
                run_in_thread=False,
            )
        return await _update_session(
            request, session_id, body, include_usage, background_tasks=background_tasks
        )

    async def _update_session(
        request: Request,
        session_id: str,
        body: UpdateSessionRequest,
        include_usage: bool,
        live_change: _LiveSettingsChange | None = None,
        background_tasks: BackgroundTasks | None = None,
        *,
        suppress_recovery_turn: bool = False,
    ) -> SessionResponse | JSONResponse:
        """Apply the PATCH that :func:`update_session` documents.

        Internal callers without a response of their own pass no
        ``background_tasks``; a notice they request is then awaited inline.
        """
        began = live_change.position() if live_change is not None else 0
        user_id = _get_user_id(request, auth_provider)
        if (
            body.delete_worktree or body.keep_worktree or body.worktree_archive_mode
        ) and body.archived is not True:
            raise OmnigentError(
                "delete_worktree is only valid with archived=true",
                code=ErrorCode.INVALID_INPUT,
            )
        if body.unlisted_model is not None:
            if body.external_session_id is None:
                raise OmnigentError(
                    "unlisted_model is only valid with external_session_id",
                    code=ErrorCode.INVALID_INPUT,
                )
            try:
                validate_model_override(body.unlisted_model)
            except ValueError as exc:
                raise OmnigentError(
                    f"invalid unlisted_model: {exc}", code=ErrorCode.INVALID_INPUT
                ) from exc
        # This PATCH gates at the least level the request actually needs, in
        # three tiers matching the if/elif/else below:
        #
        # * READ — a pin-only PATCH. Pinning is a personal, per-viewer
        #   preference (stored as the caller's own ``omnigent.pinned.<user>``
        #   label), not an edit to the session, so anyone who can SEE the
        #   session may pin it — including a read-only collaborator on a session
        #   shared with them. Only when the pinned label is the request's ONLY
        #   mutation.
        # * OWNER — launch arguments and permission mode control host execution.
        #   Archiving/unarchiving and filing into a project are also
        #   owner-only: projects are owner-private (an editor must not move a
        #   session between them), and archive pairs with a client-driven,
        #   owner-gated stop (an editor must not hide/stop a session they can't
        #   issue that stop for). Presence is the signal for project (``""``
        #   unfiles), so gate on model_fields_set, not a non-None value.
        # * MANAGE — exposing the workspace to view-level collaborators
        #   (``share_workspace_files``). It is a sharing decision, so it sits
        #   with the same tier that already controls who is granted access
        #   (grant/revoke, public toggle) — the share dialog is manage-gated.
        #   Presence is the signal (the flag's own True/False is the value).
        # * EDIT — every other field.
        #
        # A higher tier implies the lower ones, so a single check at the
        # resolved (strictest requested) level gates them all with no redundant
        # second permission-store read.
        set_project = "project_id" in body.model_fields_set
        tool_settings = ORCHESTRATION_SOURCE_HEADER in request.headers and bool(
            {"model_override", "reasoning_effort"} & body.model_fields_set
        )
        set_nest = "nest_source_id" in body.model_fields_set
        if set_nest and body.model_fields_set != {"nest_source_id"}:
            raise OmnigentError(
                "Move a session separately from other updates", code=ErrorCode.INVALID_INPUT
            )
        set_launch_args = (
            body.terminal_launch_args is not None
            or body.permission_mode is not None
            or body.approval_mode is not None
            or _CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY in (body.labels or {})
            or _CLAUDE_NATIVE_PERMISSION_MODE_LABEL_KEY in (body.labels or {})
        )
        set_share_workspace = "share_workspace_files" in body.model_fields_set
        # Mute is a per-viewer preference like a pin, so it needs only READ too.
        viewer_preference_only = (
            body.model_fields_set == {"labels"}
            and bool(body.labels)
            and set(body.labels) <= {PINNED_LABEL_KEY, MUTED_LABEL_KEY}
        )
        if viewer_preference_only:
            required_level = LEVEL_READ
        elif (
            body.archived is not None
            or body.archive_locked is not None
            or set_project
            or set_nest
            or set_launch_args
            or tool_settings
        ):
            required_level = LEVEL_OWNER
        elif set_share_workspace:
            required_level = LEVEL_MANAGE
        else:
            required_level = LEVEL_EDIT
        await _require_access(
            user_id, session_id, required_level, permission_store, conversation_store
        )
        if set_launch_args:
            await _validate_factory_role_edit(
                session_id,
                conversation_store,
                body,
                agent_store=agent_store,
                agent_cache=agent_cache,
            )
        # A session shared with edit access must not let collaborators refile,
        # rename, pin or archive the owner's other sessions through agent tools.
        # Only those tools name a calling session, so other PATCHes are unaffected.
        await asyncio.to_thread(
            require_named_source_private,
            request,
            user_id,
            conversation_store,
            permission_store,
        )

        labels_to_set = dict(body.labels or {})
        scalar_keys = [
            key
            for key in labels_to_set
            if _may_collate_to(key, _CODEX_NATIVE_APPROVAL_MODE_LABEL_KEY, prefix=False)
        ]
        if len(scalar_keys) > 1:
            raise OmnigentError(
                "labels contains duplicate Codex approval mode keys",
                code=ErrorCode.INVALID_INPUT,
            )
        if scalar_keys:
            labels_to_set[_CODEX_NATIVE_APPROVAL_MODE_LABEL_KEY] = labels_to_set.pop(
                scalar_keys[0]
            )
        from omnigent.server.model_resolution import LAUNCHED_MODEL_LABEL
        from omnigent.usage.routes import LAUNCHED_ENDPOINT_LABEL

        launched_keys = [
            key
            for key in labels_to_set
            if _may_collate_to(key, LAUNCHED_MODEL_LABEL, prefix=False)
        ]
        if len(launched_keys) > 1:
            raise OmnigentError(
                "labels contains duplicate launched model keys",
                code=ErrorCode.INVALID_INPUT,
            )
        if launched_keys:
            labels_to_set[LAUNCHED_MODEL_LABEL] = labels_to_set.pop(launched_keys[0])
        endpoint_keys = [
            key
            for key in labels_to_set
            if _may_collate_to(key, LAUNCHED_ENDPOINT_LABEL, prefix=False)
        ]
        endpoint_update: tuple[str, str] | None = None
        if endpoint_keys:
            from omnigent.runner.identity import token_bound_runner_id

            conv_for_endpoint = await asyncio.to_thread(
                conversation_store.get_conversation, session_id
            )
            token = (request.headers.get(RUNNER_TUNNEL_TOKEN_HEADER) or "").strip()
            bound = token_bound_runner_id(token) if token else None
            if conv_for_endpoint is None or not bound or bound != conv_for_endpoint.runner_id:
                raise OmnigentError(
                    "The launched endpoint is runner-owned", code=ErrorCode.INVALID_INPUT
                )
            value = labels_to_set[endpoint_keys[0]]
            if len(endpoint_keys) != 1 or (
                value not in {"", "default"} and re.fullmatch(r"ep-[0-9a-f]{12}", value) is None
            ):
                raise OmnigentError("Invalid launched endpoint", code=ErrorCode.INVALID_INPUT)
            labels_to_set.pop(endpoint_keys[0])
            if value:
                from omnigent.server.session_choice_runtime import admit_launched_endpoint

                await admit_launched_endpoint(request.app, conv_for_endpoint, value)
            endpoint_update = (bound, value)
        from omnigent.server.session_collab import (
            AGENT_SESSION_HEADER,
            require_session_action_allowed,
            require_session_archive_allowed,
        )

        if body.archived is not None and (
            AGENT_SESSION_HEADER in request.headers
            or (body.archived is False and RUNNER_TUNNEL_TOKEN_HEADER in request.headers)
        ):
            caller_id = request.headers.get(AGENT_SESSION_HEADER)
            if not caller_id:
                raise OmnigentError(
                    "Agent archive or unarchive requires the calling session identity",
                    code=ErrorCode.INVALID_INPUT,
                )
            await _require_access(
                user_id, caller_id, LEVEL_READ, permission_store, conversation_store
            )
            caller = await asyncio.to_thread(conversation_store.get_conversation, caller_id)
            if caller is None:
                raise _session_not_found()
            from omnigent.server.routes.sessions.routes_peer import _runner_authorized_for_sender

            if not _runner_authorized_for_sender(request, caller, runner_tunnel_tokens):
                raise OmnigentError(
                    "Runner tunnel token is not bound to the calling session's runner",
                    code=ErrorCode.FORBIDDEN,
                )
            target = await asyncio.to_thread(conversation_store.get_conversation, session_id)
            if target is None:
                raise _session_not_found()
            await asyncio.to_thread(
                require_session_archive_allowed,
                caller,
                target,
                conversation_store,
                permission_store,
                getattr(request.app.state, "user_preferences_store", None),
                peer_flag_on=request.app.state.feature_flags.enabled(
                    Feature.SESSION_PEER_MESSAGING
                ),
            )
            if body.archived is False:
                await asyncio.to_thread(
                    require_session_action_allowed,
                    caller,
                    conversation_store,
                    permission_store,
                    getattr(request.app.state, "user_preferences_store", None),
                    action="unarchive",
                )
        from omnigent.server.permission_tiers import (
            is_acp_permission_harness,
            permission_tier_active,
            require_permission_protocol,
        )

        conv_for_protocol = await asyncio.to_thread(
            conversation_store.get_conversation, session_id
        )
        if conv_for_protocol is not None:
            effective_harness = await asyncio.to_thread(
                _resolve_harness,
                conv_for_protocol,
                agent_store=agent_store,
                agent_cache=agent_cache,
                preserve_acp_namespace=True,
            )
            if conv_for_protocol.labels.get(_CLAUDE_NATIVE_WRAPPER_LABEL_KEY) in (
                ANTIGRAVITY_NATIVE_WRAPPER_VALUE,
                ANTIGRAVITY_NATIVE_SUBAGENT_WRAPPER_VALUE,
            ):
                effective_harness = "antigravity-native"
            managed_tier = permission_tier_active(effective_harness, conv_for_protocol.labels)
            require_permission_protocol(
                request,
                harness=effective_harness,
                required=managed_tier,
            )
            acp_tier_patch = is_acp_permission_harness(effective_harness) and (
                body.expected_permission_tier_revision is not None
            )
            if body.permission_mode is not None and (
                effective_harness == "antigravity-native"
                or (
                    managed_tier
                    and (not is_acp_permission_harness(effective_harness) or acp_tier_patch)
                )
            ):
                assert effective_harness is not None
                if body.model_fields_set - {
                    "permission_mode",
                    "expected_permission_tier_revision",
                }:
                    raise OmnigentError(
                        "Change the permission tier separately from other settings.",
                        code=ErrorCode.INVALID_INPUT,
                    )
                prefs_for_switch = getattr(request.app.state, "user_preferences_store", None)
                owner_controls_doc: dict[str, Any] | None = None
                switch_owner_id: str | None = None
                if prefs_for_switch is not None:
                    from omnigent.server.auth import RESERVED_USER_LOCAL
                    from omnigent.server.session_collab import collab_owner_for

                    switch_owner_id = (
                        await asyncio.to_thread(
                            collab_owner_for,
                            conv_for_protocol,
                            conversation_store,
                            permission_store,
                        )
                        or user_id
                        or RESERVED_USER_LOCAL
                    )
                    owner_controls_doc, _ = await asyncio.to_thread(
                        prefs_for_switch.read_agent_controls,
                        switch_owner_id,
                    )
                await _switch_session_permission_tier(
                    conv_for_protocol,
                    conversation_store,
                    runner_router,
                    harness=effective_harness,
                    target=body.permission_mode,
                    expected_revision=body.expected_permission_tier_revision,
                    controls_doc=owner_controls_doc,
                    prefs_store=prefs_for_switch,
                    owner_id=switch_owner_id,
                )
                level = await _get_permission_level(user_id, session_id, permission_store)
                return await _get_session_snapshot(
                    conversation_store,
                    session_id,
                    level,
                    agent_store,
                    agent_cache,
                    liveness_lookup=liveness_lookup,
                    include_items=False,
                    include_usage=include_usage,
                    runner_exit_reports=runner_exit_reports,
                    viewer_id=user_id,
                    request=request,
                )
        if body.expected_permission_tier_revision is not None:
            raise OmnigentError(
                "This session does not support revision-checked permission switching.",
                code=ErrorCode.INVALID_INPUT,
            )
        if body.archived is True:
            await asyncio.to_thread(
                require_archive_outside_source_lineage, request, session_id, conversation_store
            )
            await _require_archive_spares_source_runner(request, session_id, conversation_store)
            await _require_archive_teardown_replica(request, session_id, conversation_store)
        if body.runner_id is not None and permission_store is not None:
            if not check_session_access(
                user_id, session_id, LEVEL_OWNER, permission_store, conversation_store
            ):
                raise OmnigentError(
                    f"Only the session owner can attach a runner to session {session_id!r}. "
                    f"To fork this session instead, run: omnigent run --fork {session_id}",
                    code=ErrorCode.FORBIDDEN,
                )
        if body.labels and AGY_PERMISSION_TIER_LABEL_KEY in body.labels:
            raise OmnigentError(
                "Antigravity permission tier is server-owned", code=ErrorCode.INVALID_INPUT
            )
        if body.labels:
            client_labels = {
                key: value for key, value in body.labels.items() if key not in endpoint_keys
            }
            if LAUNCHED_MODEL_LABEL in labels_to_set:
                from omnigent.server.routes._sessions.helpers import _has_runner_tunnel_authority

                _conv_for_launched = await asyncio.to_thread(
                    conversation_store.get_conversation, session_id
                )
                if _conv_for_launched is None or not _has_runner_tunnel_authority(
                    request, _conv_for_launched, runner_tunnel_tokens
                ):
                    raise OmnigentError(
                        f"label {LAUNCHED_MODEL_LABEL!r} is server-internal and cannot be set by clients",
                        code=ErrorCode.INVALID_INPUT,
                    )
                _reject_server_reserved_label_seed(
                    {
                        k: v
                        for k, v in client_labels.items()
                        if not _may_collate_to(k, LAUNCHED_MODEL_LABEL, prefix=False)
                    }
                )
            else:
                _reject_server_reserved_label_seed(client_labels)
            # Advisor-owned cost_control.* labels are written only by the
            # session's bound runner; gate them on runner proof BEFORE any
            # store mutation so a rejected request leaves the session untouched.
            _reserved_labels = reserved_cost_control_keys(body.labels)
            if _reserved_labels:
                _conv_for_reserved = await asyncio.to_thread(
                    conversation_store.get_conversation, session_id
                )
                _require_cost_control_label_authority(
                    reserved_keys=_reserved_labels,
                    tunnel_token=request.headers.get(RUNNER_TUNNEL_TOKEN_HEADER),
                    bound_runner_id=(
                        _conv_for_reserved.runner_id if _conv_for_reserved is not None else None
                    ),
                    allowed_tunnel_tokens=runner_tunnel_tokens,
                    multi_user=permission_store is not None,
                )
        collaboration_mode_requested = "collaboration_mode" in body.model_fields_set
        requested_codex_collaboration_mode: str | None = None
        conv_for_collaboration_mode: Conversation | None = None
        if collaboration_mode_requested:
            if body.collaboration_mode is None:
                raise OmnigentError(
                    "collaboration_mode must be a non-empty string",
                    code=ErrorCode.INVALID_INPUT,
                )
            if body.collaboration_mode not in _CODEX_NATIVE_COLLABORATION_MODES:
                raise OmnigentError(
                    "collaboration_mode must be one of "
                    f"{sorted(_CODEX_NATIVE_COLLABORATION_MODES)}",
                    code=ErrorCode.INVALID_INPUT,
                )
            conv_for_collaboration_mode = await asyncio.to_thread(
                conversation_store.get_conversation,
                session_id,
            )
            if conv_for_collaboration_mode is None:
                raise _session_not_found()
            if (
                conv_for_collaboration_mode.labels.get(_CLAUDE_NATIVE_WRAPPER_LABEL_KEY)
                != _CODEX_NATIVE_WRAPPER_LABEL_VALUE
            ):
                raise OmnigentError(
                    "collaboration_mode is only supported for codex-native sessions",
                    code=ErrorCode.INVALID_INPUT,
                )
            requested_codex_collaboration_mode = body.collaboration_mode
        permission_mode_requested = "permission_mode" in body.model_fields_set
        requested_permission_mode: str | None = None
        sdk_permission_mode = False
        acp_permission_mode = False
        if permission_mode_requested:
            if body.permission_mode is None:
                raise OmnigentError(
                    "permission_mode must be a non-empty string",
                    code=ErrorCode.INVALID_INPUT,
                )
            conv_for_permission_mode = await asyncio.to_thread(
                conversation_store.get_conversation,
                session_id,
            )
            if conv_for_permission_mode is None:
                raise _session_not_found()
            # The mode lives in the harness's own TUI, so both the eligible wrapper
            # and the vocabulary are per harness — Devin's rungs are not Claude's,
            # and validating one against the other would reject a valid switch.
            wrapper_for_permission_mode = conv_for_permission_mode.labels.get(
                _CLAUDE_NATIVE_WRAPPER_LABEL_KEY
            )
            from omnigent.server.permission_tiers import is_acp_permission_harness
            from omnigent.server.routes._session_create_validation import (
                cached_acp_permission_options,
                require_acp_permission_mode,
                session_acp_harness,
            )

            permission_harness = await asyncio.to_thread(
                session_acp_harness, conv_for_permission_mode, agent_store, agent_cache
            )
            if permission_harness is not None and is_acp_permission_harness(permission_harness):
                permission_host_id = await asyncio.to_thread(
                    effective_host_id, conversation_store, conv_for_permission_mode
                )
                options = await cached_acp_permission_options(
                    request, permission_host_id, permission_harness
                )
                require_acp_permission_mode(
                    body.permission_mode,
                    options,
                    permission_harness,
                    permission_host_id,
                )
                allowed_permission_modes = tuple(row["value"] for row in options)
                acp_permission_mode = True
                if body.silent:
                    body = body.model_copy(update={"silent": False})
            elif wrapper_for_permission_mode == _CLAUDE_NATIVE_WRAPPER_LABEL_VALUE:
                from omnigent.agent_controls import effective_controls
                from omnigent.server.auth import RESERVED_USER_LOCAL
                from omnigent.server.session_collab import collab_owner_for

                prefs_for_claude = getattr(request.app.state, "user_preferences_store", None)
                claude_controls_doc: dict[str, Any] | None = None
                if prefs_for_claude is not None:
                    claude_owner = await asyncio.to_thread(
                        collab_owner_for,
                        conv_for_permission_mode,
                        conversation_store,
                        permission_store,
                    )
                    claude_controls_doc, _ = await asyncio.to_thread(
                        prefs_for_claude.read_agent_controls,
                        claude_owner or user_id or RESERVED_USER_LOCAL,
                    )
                claude_entry = effective_controls("claude-native", claude_controls_doc).entry_for(
                    body.permission_mode
                )
                if claude_entry is not None and not claude_entry.live_switch:
                    raise OmnigentError(
                        "This permission setting applies at session start only.",
                        code=ErrorCode.INVALID_INPUT,
                    )
                if (
                    claude_entry is not None
                    and claude_entry.mode in _CLAUDE_NATIVE_PERMISSION_MODES
                ):
                    body = body.model_copy(update={"permission_mode": claude_entry.mode})
                allowed_permission_modes: tuple[str, ...] = tuple(_CLAUDE_NATIVE_PERMISSION_MODES)
            elif wrapper_for_permission_mode == _DEVIN_NATIVE_WRAPPER_LABEL_VALUE:
                from omnigent.harnesses.devin_native.bridge import DEVIN_PERMISSION_MODES

                allowed_permission_modes = DEVIN_PERMISSION_MODES
            elif wrapper_for_permission_mode is None:
                resolved_permission_harness = await asyncio.to_thread(
                    _resolve_harness,
                    conv_for_permission_mode,
                    agent_store=agent_store,
                    agent_cache=agent_cache,
                )
                if resolved_permission_harness == "claude-sdk":
                    allowed_permission_modes = tuple(CLAUDE_NATIVE_LAUNCH_PERMISSION_MODES)
                    sdk_permission_mode = True
                else:
                    raise OmnigentError(
                        "permission_mode is only supported for claude-native and "
                        "devin-native or claude-sdk sessions",
                        code=ErrorCode.INVALID_INPUT,
                    )
            else:
                raise OmnigentError(
                    "permission_mode is only supported for claude-native and "
                    "devin-native or claude-sdk sessions",
                    code=ErrorCode.INVALID_INPUT,
                )
            if body.permission_mode not in allowed_permission_modes:
                raise OmnigentError(
                    f"permission_mode must be one of {sorted(allowed_permission_modes)}",
                    code=ErrorCode.INVALID_INPUT,
                )
            requested_permission_mode = body.permission_mode
        approval_mode_requested = "approval_mode" in body.model_fields_set
        requested_codex_approval_mode: str | None = None
        sdk_approval_mode = False
        if approval_mode_requested:
            if body.approval_mode is None:
                raise OmnigentError(
                    "approval_mode must be a non-empty string",
                    code=ErrorCode.INVALID_INPUT,
                )
            conv_for_approval_mode = await asyncio.to_thread(
                conversation_store.get_conversation,
                session_id,
            )
            if conv_for_approval_mode is None:
                raise _session_not_found()
            if (
                conv_for_approval_mode.labels.get(_CLAUDE_NATIVE_WRAPPER_LABEL_KEY)
                == _CODEX_NATIVE_WRAPPER_LABEL_VALUE
            ):
                allowed_approval_modes = CODEX_NATIVE_PERMISSION_VALUES
            elif conv_for_approval_mode.labels.get(_CLAUDE_NATIVE_WRAPPER_LABEL_KEY) is None and (
                await asyncio.to_thread(
                    _resolve_harness,
                    conv_for_approval_mode,
                    agent_store=agent_store,
                    agent_cache=agent_cache,
                )
                == "codex"
            ):
                allowed_approval_modes = CODEX_SDK_APPROVAL_MODES
                sdk_approval_mode = True
            else:
                raise OmnigentError(
                    "approval_mode is only supported for codex-native or codex sessions",
                    code=ErrorCode.INVALID_INPUT,
                )
            if body.approval_mode not in allowed_approval_modes:
                raise OmnigentError(
                    f"approval_mode must be one of {sorted(allowed_approval_modes)}",
                    code=ErrorCode.INVALID_INPUT,
                )
            requested_codex_approval_mode = body.approval_mode
        if _CODEX_NATIVE_APPROVAL_MODE_LABEL_KEY in labels_to_set:
            # A legacy scalar edit cannot retain an earlier settings observation.
            labels_to_set[CODEX_NATIVE_PERMISSION_OBSERVATION_LABEL_KEY] = ""
        requested_speed: str | None = None
        if "speed_tier" in body.model_fields_set:
            speed_conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
            if speed_conv is None:
                raise _session_not_found()
            speed_harness = (
                "codex-native"
                if speed_conv.labels.get(_CLAUDE_NATIVE_WRAPPER_LABEL_KEY)
                == _CODEX_NATIVE_WRAPPER_LABEL_VALUE
                else _resolve_harness(speed_conv, agent_store=agent_store, agent_cache=agent_cache)
            )
            if speed_harness not in {"codex", "codex-native"}:
                raise OmnigentError(
                    "live speed changes require a Codex session",
                    code=ErrorCode.INVALID_INPUT,
                )
            if not valid_speed_tier(body.speed_tier, speed_harness):
                raise OmnigentError(
                    "speed_tier is unsupported for this session harness",
                    code=ErrorCode.INVALID_INPUT,
                )
            requested_speed = body.speed_tier
        family_pin_value: str | None = None
        if body.family_pinned is not None:
            from omnigent.server.session_orchestration import require_owned_session

            if user_id is None or permission_store is None:
                raise OmnigentError("Family pins require ownership", code=ErrorCode.FORBIDDEN)
            await asyncio.to_thread(
                require_owned_session, session_id, user_id, conversation_store, permission_store
            )
            family_pin_value = str(int(time.time() * 1000)) if body.family_pinned else ""
        if PROJECT_LABEL_KEY in labels_to_set and (
            not set_project or labels_to_set[PROJECT_LABEL_KEY]
        ):
            project_source = await asyncio.to_thread(
                conversation_store.get_conversation, session_id
            )
            if project_source and project_source.family_id is not None:
                raise OmnigentError(
                    "Move a session family through its representative's project action",
                    code=ErrorCode.INVALID_INPUT,
                )
        if PINNED_LABEL_KEY in labels_to_set:
            pin_source = await asyncio.to_thread(conversation_store.get_conversation, session_id)
            owner_grant = (
                await asyncio.to_thread(permission_store.get, user_id, session_id)
                if permission_store is not None and user_id is not None
                else None
            )
            if (
                pin_source is not None
                and pin_source.family_id is not None
                and (
                    permission_store is None
                    or (
                        user_id is not None
                        and owner_grant is not None
                        and owner_grant.level == LEVEL_OWNER
                    )
                )
            ):
                members = await asyncio.to_thread(
                    conversation_store.get_session_family, session_id
                )
                active = [member for member in members if not member.archived]
                retained = active or members
                if retained and retained[0].id == session_id:
                    family_pin_value = labels_to_set.pop(PINNED_LABEL_KEY)
                    if not family_pin_value:
                        labels_to_set[pinned_label_key(user_id)] = ""
        # Pins are per-user. The client writes the canonical ``omnigent.pinned``
        # key; rewrite it to the caller's per-user key so one user's pin doesn't
        # pin the session for everyone with access. Empty value (unpin) carries
        # through to the delete-clear loop below under the per-user key.
        if PINNED_LABEL_KEY in labels_to_set:
            labels_to_set[pinned_label_key(user_id)] = labels_to_set.pop(PINNED_LABEL_KEY)
        if MUTED_LABEL_KEY in labels_to_set:
            labels_to_set[muted_label_key(user_id)] = labels_to_set.pop(MUTED_LABEL_KEY)
        if requested_codex_collaboration_mode is not None:
            labels_to_set[_CODEX_NATIVE_COLLABORATION_MODE_LABEL_KEY] = (
                requested_codex_collaboration_mode
            )
        effort = body.reasoning_effort
        effort_harness = None
        effort_conv = None
        dynamic_effort = False
        if "reasoning_effort" in body.model_fields_set:
            from omnigent.harness_capabilities import EffortFamily
            from omnigent.harness_plugins import harness_capabilities
            from omnigent.native.native_coding_agents import native_coding_agent_for_wrapper_label

            effort_conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
            if effort_conv is None:
                raise _session_not_found()
            effort_harness = _resolve_harness(
                effort_conv, agent_store=agent_store, agent_cache=agent_cache
            )
            native_agent = native_coding_agent_for_wrapper_label(
                effort_conv.labels.get("omnigent.wrapper")
            )
            if native_agent is not None:
                effort_harness = native_agent.harness
            capabilities = harness_capabilities().get(effort_harness or "")
            dynamic_effort = (
                capabilities is not None and capabilities.effort is EffortFamily.DYNAMIC
            ) or bool(effort_harness and effort_harness.startswith("acp:"))
        clear_effort = (
            (effort is None and "reasoning_effort" in body.model_fields_set)
            if dynamic_effort
            else effort in EFFORT_CLEAR_VALUES
            or (effort is None and "reasoning_effort" in body.model_fields_set)
        )
        if effort is not None and not clear_effort:
            try:
                effort = (
                    validate_effort(effort, "session metadata", None)
                    if dynamic_effort
                    else validate_effort_for_harness(
                        effort, effort_harness, allow_codex_persistent=True
                    )
                )
            except ValueError as exc:
                raise OmnigentError(
                    f"invalid reasoning_effort: {exc}",
                    code=ErrorCode.INVALID_INPUT,
                ) from exc

        # Empty / whitespace strings are rejected loud — the only
        # clear path is the explicit ``default | off | reset`` alias.
        model_override = body.model_override
        clear_model = (
            isinstance(model_override, str)
            and model_override.strip().lower() in EFFORT_CLEAR_VALUES
        )
        patch_model_resolution = None
        patch_model_harness: str | None = None
        patch_model_owner: str | None = None
        patch_model_host: str | None = None
        conv_for_model = None
        if model_override is not None and not clear_model:
            # Mirror the create path: the persisted value reaches a native
            # CLI as a ``--model`` argv element and the Codex provider
            # ``config.toml`` as a ``model="..."`` field, so it must pass the
            # conservative model-id charset before it is stored. A bare
            # strip()/non-empty check here let shell-/TOML-shaped values
            # through, enabling host RCE via the Codex ``auth.command``.
            if not isinstance(model_override, str):
                raise OmnigentError(
                    "invalid model_override: must be a non-empty string",
                    code=ErrorCode.INVALID_INPUT,
                )
            try:
                model_override = validate_model_override(model_override)
            except ValueError as exc:
                raise OmnigentError(
                    f"invalid model_override: {exc}",
                    code=ErrorCode.INVALID_INPUT,
                ) from exc
        if model_override is not None:
            requested_model = None if clear_model else model_override
            conv_for_model = await asyncio.to_thread(
                conversation_store.get_conversation, session_id
            )
            if conv_for_model is None:
                raise _session_not_found()
            from omnigent.server.routes.sandbox_inference import (
                configured_snapshot,
                validate_saved_selection,
            )

            (
                patch_model_resolution,
                patch_model_harness,
                patch_model_owner,
                patch_model_host,
            ) = await _resolve_patch_model_selection(
                request,
                conv_for_model,
                requested_model,
                agent_store=agent_store,
                agent_cache=agent_cache,
                conversation_store=conversation_store,
                permission_store=permission_store,
            )
            selected_model = (
                patch_model_resolution.model
                if patch_model_resolution is not None
                else requested_model
            )
            if configured_snapshot(conv_for_model.inference_snapshot):
                model_override = (
                    selected_model
                    if patch_model_resolution is not None
                    else await validate_saved_selection(request, conv_for_model, selected_model)
                )
                clear_model = False
            else:
                await asyncio.to_thread(
                    _validate_session_model_selection,
                    conv_for_model,
                    selected_model,
                    agent_store,
                )
            # A mapped pick is stored and forwarded as its target; the note and
            # the user-facing `requested` field keep the rule's source.
            if patch_model_resolution is not None:
                model_override = patch_model_resolution.model
                clear_model = False

        def _patch_model_failure_message(message: str) -> str:
            if patch_model_resolution is None or patch_model_resolution.outcome != "mapped":
                return message
            rule = f"{patch_model_resolution.saved} → {patch_model_resolution.target}"
            return message if rule in message else f"{message} (model mapping: {rule})"

        async def _record_patch_model_failure(message: str) -> str:
            """Mark the mapped rule that just failed, as the permission path does.

            Only a mapped pick writes a mark: an unmapped pick that a runner
            refuses says nothing about a rule, and the same rule failing on many
            hosts must not hide the newest failure (the store keeps one row per
            ``model:<A>`` under the 16 KiB cap).
            """
            if (
                patch_model_resolution is None
                or patch_model_resolution.outcome != "mapped"
                or not patch_model_owner
                or not patch_model_harness
            ):
                return message
            prefs = getattr(request.app.state, "user_preferences_store", None)
            if prefs is None:
                return _patch_model_failure_message(message)
            from omnigent.agent_controls import _canonical_agent_lookup_key

            await asyncio.to_thread(
                prefs.record_agent_control_failure,
                patch_model_owner,
                harness=_canonical_agent_lookup_key(patch_model_harness),
                entry_id=f"model:{patch_model_resolution.saved}",
                host=patch_model_host or "host",
                message=message,
                expected_model_target=patch_model_resolution.target,
            )
            return _patch_model_failure_message(message)

        if model_override is not None or requested_speed is not None:
            tier_conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
            if tier_conv is None:
                raise _session_not_found()
            selected_model = (
                (None if clear_model else model_override)
                if model_override is not None
                else tier_conv.model_override
            )
            rows = _model_options_cache.get(session_id) or []
            selected_row = next(
                (
                    row
                    for row in rows
                    if selected_model is not None
                    and (row.get("id") == selected_model or row.get("model") == selected_model)
                ),
                None,
            )
            if selected_row is None and selected_model is None:
                selected_row = next((row for row in rows if row.get("isDefault") is True), None)
            if selected_row is not None and (
                tier_conv.labels.get(_CLAUDE_NATIVE_WRAPPER_LABEL_KEY)
                == _CODEX_NATIVE_WRAPPER_LABEL_VALUE
                or _resolve_harness(tier_conv, agent_store=agent_store, agent_cache=agent_cache)
                == "codex"
            ):
                tiers = selected_row.get("serviceTiers")
                offered = {"standard", "default"}
                if isinstance(tiers, list):
                    offered.update(
                        tier["id"]
                        for tier in tiers
                        if isinstance(tier, dict) and isinstance(tier.get("id"), str)
                    )
                default_tier = selected_row.get("defaultServiceTier")
                if isinstance(default_tier, str) and valid_speed_tier(default_tier, "codex"):
                    offered.add(default_tier)
                if "priority" in offered:
                    offered.add("fast")
                if requested_speed is not None and requested_speed not in offered:
                    raise OmnigentError(
                        "speed_tier is not offered by the selected model",
                        code=ErrorCode.INVALID_INPUT,
                    )
                previous_speed = tier_conv.labels.get(SPEED_TIER_LABEL_KEY)
                if (
                    requested_speed is None
                    and model_override is not None
                    and previous_speed is not None
                    and previous_speed not in offered
                ):
                    requested_speed = "standard"

        if effort == CODEX_PERSISTENT_EFFORT:
            from omnigent.server.routes._session_create_validation import (
                validate_codex_persistent_effort,
            )

            assert effort_conv is not None and effort_harness is not None
            persistent_model = (
                (None if clear_model else model_override)
                if model_override is not None
                else effort_conv.model_override
            )
            persistent_default_model = None
            if persistent_model is None:
                persistent_default_model = await asyncio.to_thread(
                    _resolve_llm_model,
                    effort_conv,
                    agent_store=agent_store,
                    agent_cache=agent_cache,
                    include_executor=True,
                )
            persistent_host_id = await asyncio.to_thread(
                effective_host_id, conversation_store, effort_conv
            )
            await validate_codex_persistent_effort(
                effort=effort,
                harness=effort_harness,
                model=persistent_model,
                agent_default_model=persistent_default_model,
                host_id=persistent_host_id,
                session_id=session_id,
                request=request,
            )
        elif (
            "reasoning_effort" not in body.model_fields_set
            and model_override is not None
            and conv_for_model is not None
            and conv_for_model.reasoning_effort == CODEX_PERSISTENT_EFFORT
        ):
            from omnigent.harnesses.codex_native.app_server import clamp_codex_effort_for_model
            from omnigent.server.routes._session_create_validation import (
                load_codex_native_catalog_rows,
            )

            next_model = None if clear_model else model_override
            patch_host_id = await asyncio.to_thread(
                effective_host_id, conversation_store, conv_for_model
            )
            catalog_rows = await load_codex_native_catalog_rows(
                request=request, host_id=patch_host_id, session_id=session_id
            )
            if not catalog_rows:
                clear_effort = True
            elif not codex_model_supports_effort(
                next_model, catalog_rows, CODEX_PERSISTENT_EFFORT
            ):
                clamped_effort = clamp_codex_effort_for_model(
                    CODEX_PERSISTENT_EFFORT, next_model, catalog_rows
                )
                if clamped_effort and clamped_effort != CODEX_PERSISTENT_EFFORT:
                    effort = clamped_effort
                else:
                    clear_effort = True

        # Cost-control switch: ``"off"`` is a real stored value here,
        # so the clear signal is an explicit JSON null (field present,
        # value None) rather than a clear alias; an omitted field
        # leaves the stored value unchanged.
        clear_cost_control = (
            "cost_control_mode_override" in body.model_fields_set
            and body.cost_control_mode_override is None
        )
        cost_control_mode_override = _validated_cost_control_mode_override(
            body.cost_control_mode_override
        )

        # Same presence-is-the-clear-signal rule for the subagent-routing
        # switch: an explicit null returns the session to inheriting its
        # main routing state.
        clear_subagent_routing = (
            "subagent_routing_override" in body.model_fields_set
            and body.subagent_routing_override is None
        )
        subagent_routing_override = _validated_subagent_routing_override(
            body.subagent_routing_override
        )

        # Native-terminal pass-through args: ``None`` leaves them
        # unchanged; a provided list (including ``[]``) replaces the
        # stored value wholesale (resume is last-write-wins, never an
        # append). Bounds are validated here so a malformed list fails
        # loud at the route rather than at the DB.
        try:
            terminal_launch_args = _validate_terminal_launch_args(body.terminal_launch_args)
        except ValueError as exc:
            raise OmnigentError(
                f"invalid terminal_launch_args: {exc}",
                code=ErrorCode.INVALID_INPUT,
            ) from exc

        conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
        if conv is None:
            raise _session_not_found()
        acp_harness = None
        pi_rpc = False
        if model_override is not None or clear_effort or effort is not None or acp_permission_mode:
            from omnigent.server.routes._session_create_validation import session_acp_harness

            acp_harness = await asyncio.to_thread(
                session_acp_harness, conv, agent_store, agent_cache
            )
            if acp_harness is None:
                pi_rpc = (
                    await asyncio.to_thread(
                        _resolve_harness, conv, agent_store=agent_store, agent_cache=agent_cache
                    )
                    == "pi"
                )
        if (acp_harness or pi_rpc) and (
            body.runner_id is not None or body.archive_locked is not None
        ):
            raise OmnigentError(
                f"Update {'Pi' if pi_rpc else 'ACP'} settings separately from runner binding or archive locking.",
                code=ErrorCode.INVALID_INPUT,
            )
        if pi_rpc and effort == "ultra":
            effort = "max"
        if terminal_launch_args is not None:
            agy_native_session = (
                conv.labels.get(_CLAUDE_NATIVE_WRAPPER_LABEL_KEY)
                in (
                    ANTIGRAVITY_NATIVE_WRAPPER_VALUE,
                    ANTIGRAVITY_NATIVE_SUBAGENT_WRAPPER_VALUE,
                )
                or _resolve_harness(conv, agent_store=agent_store, agent_cache=agent_cache)
                == "antigravity-native"
            )
            if agy_native_session and (
                "--dangerously-skip-permissions" in terminal_launch_args
            ) != ("--dangerously-skip-permissions" in (conv.terminal_launch_args or [])):
                raise OmnigentError(
                    "Skip permissions is create-only", code=ErrorCode.INVALID_INPUT
                )
        previous_runner_id = conv.runner_id
        previous_runner_binding = conv
        profile_catalog = getattr(request.app.state, "sandbox_profiles", None)
        if body.runner_id is not None:
            add_audit_attrs(
                previous_runner_id=previous_runner_id,
                previous_host_id=conv.host_id,
                requested_runner_id=body.runner_id
                if len(body.runner_id) <= 256
                and body.runner_id.isascii()
                and (body.runner_id == "" or body.runner_id.isprintable())
                else None,
                binding_action="clear" if body.runner_id == "" else "bind",
            )
            from omnigent.server.managed_hosts import is_move_claim, move_claim_is_live

            if move_claim_is_live(conv.runner_id):
                # Only the move releases its claim, so its cleanup can't land on
                # a host that took the session meanwhile.
                raise OmnigentError(
                    "The session is moving to a new sandbox. Try again once the move finishes.",
                    code=ErrorCode.CONFLICT,
                )
            if is_move_claim(conv.runner_id):
                conv = await _recover_lapsed_move(request, conv)
                previous_runner_id = conv.runner_id
                previous_runner_binding = conv
            # Empty string is the clear sentinel (None = leave unchanged);
            # used by /clear and /switch to move the runner between sessions.
            # Each write below requires the runner read above, so a move that
            # claims the session meanwhile keeps its claim.
            if body.runner_id == "":
                try:
                    recoverer = getattr(request.app.state, "host_session_recoverer", None)
                    if recoverer is not None:
                        await asyncio.to_thread(recoverer.stop_recovery, conv, only_pending=True)
                    if profile_catalog is not None:
                        await asyncio.to_thread(
                            profile_catalog.reassign_runner,
                            conv,
                            None,
                            conversation_store=conversation_store,
                            host_store=getattr(request.app.state, "host_store", None),
                            user_id=user_id,
                        )
                    else:
                        await asyncio.to_thread(
                            conversation_store.clear_runner_id, session_id, expected_runner=conv
                        )
                except ConversationNotFoundError as exc:
                    raise _session_not_found() from exc
                except ValueError as exc:
                    raise OmnigentError(
                        "The session's runner changed. Reload and try again.",
                        code=ErrorCode.CONFLICT,
                    ) from exc
                _logger.info(
                    "Session unbound from runner",
                    extra=debug_event(
                        "session_runner_unbound",
                        session_id=session_id,
                        previous_runner_id=previous_runner_id,
                        previous_host_id=conv.host_id,
                    ),
                )
            else:
                from omnigent.server.routes import sessions as _sf

                if (
                    runner_router is not None
                    and conv.host_id is None
                    and conv.kind == "default"
                    and conv.labels.get(SIDE_CHAT_LABEL_KEY) == "1"
                    and not runner_router.runner_is_online(body.runner_id.strip())
                ):
                    host_id = await asyncio.to_thread(
                        routing_host_id,
                        dataclasses.replace(conv, runner_id=body.runner_id.strip()),
                        conversation_store,
                    )
                    if host_id is not None and await asyncio.to_thread(
                        runner_router.host_is_on_another_replica, host_id
                    ):
                        raise WrongReplicaError(
                            "side chat runner is connected to another server replica",
                            host_id=host_id,
                        )
                runner_id = _sf._registered_runner_id(
                    runner_router, body.runner_id, user_id=user_id
                )
                if runner_router is not None:
                    await asyncio.to_thread(
                        runner_router.require_runtime_support,
                        dataclasses.replace(conv, runner_id=runner_id),
                    )
                try:
                    if (
                        conv.family_id is not None
                        and runner_id != conv.runner_id
                        and request.app.state.feature_flags.enabled(Feature.SIBLING_SESSIONS)
                    ):
                        from omnigent.server.session_families import require_sibling_destination

                        runner_hosts = await asyncio.to_thread(
                            conversation_store.get_runner_host_ids, runner_id
                        )
                        await asyncio.to_thread(
                            require_sibling_destination,
                            request,
                            conv.host_id,
                            host_id=runner_hosts[0] if len(runner_hosts) == 1 else None,
                            host_type="external",
                        )
                    recoverer = getattr(request.app.state, "host_session_recoverer", None)
                    if recoverer is not None and runner_id != conv.runner_id:
                        await asyncio.to_thread(recoverer.stop_recovery, conv, only_pending=True)
                    handled = profile_catalog is not None and await asyncio.to_thread(
                        profile_catalog.reassign_runner,
                        conv,
                        runner_id,
                        conversation_store=conversation_store,
                        host_store=getattr(request.app.state, "host_store", None),
                        user_id=user_id,
                    )
                    if not handled:
                        if profile_catalog is None:
                            try:
                                await _retry_host_admission_lease(
                                    conversation_store.replace_runner_id,
                                    session_id,
                                    runner_id,
                                    expected_runner=conv,
                                )
                            except ValueError as exc:
                                raise OmnigentError(
                                    "The session's runner changed. Reload and try again.",
                                    code=ErrorCode.CONFLICT,
                                ) from exc
                        else:
                            await _retry_host_admission_lease(
                                conversation_store.replace_runner_id,
                                session_id,
                                runner_id,
                                expected_binding=conv,
                            )
                except ConversationNotFoundError as exc:
                    raise _session_not_found() from exc
                except ValueError as exc:
                    raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from exc
                set_current_runner_id(runner_id)
                _logger.info(
                    "Session bound to runner",
                    extra=debug_event(
                        "session_runner_bound",
                        session_id=session_id,
                        runner_id=runner_id,
                        previous_runner_id=previous_runner_id,
                        previous_host_id=conv.host_id,
                        operation="bind",
                        stage="runner_launch",
                    ),
                )
                _runner_client = await _get_runner_client(
                    session_id,
                    runner_router,
                )
                # Same envelope as create so a rebind keeps the flag cache.
                conv = conversation_store.get_conversation(
                    session_id,
                )
                parent_initialized = False
                if _runner_client is not None and conv is not None and conv.agent_id is not None:
                    # The versioned snapshot keeps harness_override on rebind.
                    # Recovery runs the pending kickoff, except a side chat's copied turn.
                    init_body = await _session_init_notify_body(
                        conv,
                        request,
                        suppress_recovery_turn=(
                            suppress_recovery_turn or conv.labels.get(SIDE_CHAT_LABEL_KEY) == "1"
                        ),
                    )
                    runner_init_timeout = _RUNNER_SESSION_INIT_TIMEOUT_S
                    if (
                        conv.labels.get(_CLAUDE_NATIVE_WRAPPER_LABEL_KEY)
                        in (
                            ANTIGRAVITY_NATIVE_WRAPPER_VALUE,
                            ANTIGRAVITY_NATIVE_SUBAGENT_WRAPPER_VALUE,
                        )
                        or _resolve_harness(
                            conv,
                            agent_store=agent_store,
                            agent_cache=agent_cache,
                        )
                        == "antigravity-native"
                    ):
                        runner_init_timeout = AGY_RUNNER_INIT_TIMEOUT_S
                    try:
                        runner_init_resp = await _runner_client.post(
                            "/v1/sessions",
                            json=await with_session_instructions(init_body, conv),
                            timeout=runner_init_timeout,
                        )
                    except (httpx.HTTPError, ConnectionError):
                        # ConnectionError covers a tunnel close mid-POST
                        # (same source as the relay's except clause).
                        _logger.warning(
                            "Failed to notify runner about session %s",
                            session_id,
                            exc_info=True,
                        )
                    else:
                        from omnigent.server.runner_session_init import (
                            runner_inference_verified,
                            runner_permission_verified,
                        )

                        initializer = getattr(
                            request.app.state, "runner_session_initializer", None
                        )
                        if initializer is not None:
                            runner_init_resp = await initializer.confirm_permission_ready(
                                conv, runner_init_resp, store_slots=None
                            )
                        if runner_init_resp.status_code < 400 and not runner_permission_verified(
                            conv, runner_init_resp
                        ):
                            _logger.warning(
                                "Runner did not confirm permission tier revision on rebind for "
                                "session %s; allowing",
                                session_id,
                            )

                        parent_initialized = (
                            runner_init_resp.status_code < 400
                            and runner_inference_verified(conv, runner_init_resp)
                        )
                if (
                    conv is not None
                    and conv.inference_snapshot is not None
                    and not parent_initialized
                ):
                    if handled:
                        restored = await asyncio.to_thread(
                            conversation_store.rollback_runner_reassignment,
                            previous_runner_binding,
                            expected_runner_id=runner_id,
                            expected_host_id=conv.host_id,
                        )
                        if not restored:
                            _logger.info(
                                "Retaining a newer binding or the last runner/host association"
                            )
                    elif profile_catalog is None:
                        if previous_runner_id is None:
                            await asyncio.to_thread(conversation_store.clear_runner_id, session_id)
                        else:
                            await _retry_host_admission_lease(
                                conversation_store.replace_runner_id,
                                session_id,
                                previous_runner_id,
                            )
                    else:
                        rollback_binding = dataclasses.replace(
                            previous_runner_binding, runner_id=runner_id
                        )
                        try:
                            if previous_runner_id is None:
                                await asyncio.to_thread(
                                    conversation_store.clear_runner_id,
                                    session_id,
                                    expected_binding=rollback_binding,
                                )
                            else:
                                await asyncio.to_thread(
                                    conversation_store.replace_runner_id,
                                    session_id,
                                    previous_runner_id,
                                    expected_binding=rollback_binding,
                                )
                        except ValueError:
                            _logger.info("Retaining a newer runner/host binding")
                    raise OmnigentError(
                        "The runner did not accept this session's saved inference configuration",
                        code=ErrorCode.RUNNER_UNAVAILABLE,
                    )
                if _runner_client is None:
                    # Runner deregistered between validation and
                    # lookup; PATCH still returns 200 but no
                    # relay starts, so log the silent-skip case.
                    _logger.warning(
                        "PATCH rebind to %s on session %s: no runner "
                        "client resolved; relay not restarted.",
                        runner_id,
                        session_id,
                    )
                # Restart the relay for the new runner; replaces
                # any relay still pointing at the prior runner.
                await _ensure_runner_relay_ready(
                    session_id,
                    runner_id,
                    _runner_client,
                    conversation_store,
                    conversation=conv,
                )
                if parent_initialized:
                    assert conv is not None and _runner_client is not None
                    await _publish_runner_recovered_status(session_id, conversation_store)
                    from omnigent.server.child_session_recovery import restore_active_children

                    await restore_active_children(
                        conv,
                        _runner_client,
                        conversation_store,
                        request.app.state.runner_session_initializer,
                    )
        else:
            conv = conv_for_collaboration_mode
            if conv is None:
                conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
            if conv is None:
                raise _session_not_found()
            if conv.agent_id is None:
                raise OmnigentError(
                    "Not a session (no agent binding)",
                    code=ErrorCode.NOT_FOUND,
                )

        from omnigent.server.routes.sandbox_inference import configured_snapshot

        if (
            conv is not None
            and configured_snapshot(conv.inference_snapshot)
            and (cost_control_mode_override == "on" or subagent_routing_override == "on")
        ):
            raise OmnigentError(
                "Automatic provider routing is unavailable for a bound inference profile",
                code=ErrorCode.INVALID_INPUT,
            )

        if body.archive_locked is not None:
            _lock_now = int(time.time())
            _lock_result = await asyncio.to_thread(
                conversation_store.set_archive_lock,
                session_id,
                body.archive_locked,
                updated_at=_lock_now,
                stale_before=_lock_now - DELETION_CLAIM_STALE_AFTER_S,
            )
            if _lock_result == "not_found":
                raise _session_not_found()
            if _lock_result == "busy":
                raise OmnigentError(
                    "Session deletion is already in progress.",
                    code=ErrorCode.CONFLICT,
                )

        assert conv is not None
        # Ephemeral side threads have no terminal; apply their saved picks on the next turn.
        defer_side_settings = (
            conv is not None
            and _is_codex_native_subagent(conv)
            and is_side_chat_child(conv.labels)
        )
        if defer_side_settings and clear_model:
            raise OmnigentError(
                "Choose a specific model for this side chat; resetting its model is not supported.",
                code=ErrorCode.INVALID_INPUT,
            )
        if (
            defer_side_settings
            and not body.silent
            and (model_override is not None or clear_model or effort is not None or clear_effort)
        ):
            assert conv is not None
            if not await _runner_supports_side_chat_settings(
                conv, conversation_store, getattr(request.app.state, "tunnel_registry", None)
            ):
                raise OmnigentError(
                    "This runner cannot apply side-chat settings. Update the host and restart the session.",
                    code=ErrorCode.RUNNER_UNAVAILABLE,
                )
        live_model_change = (
            not body.silent
            and not defer_side_settings
            and (model_override is not None or clear_model)
        )
        wake_for_model_change = (
            live_model_change
            and conv is not None
            and conv.host_id is not None
            and await asyncio.to_thread(_is_native_terminal_session, conv)
        )
        if wake_for_model_change:
            assert conv is not None
            conv = await _wake_runner_for_model_change(
                request, conv, conversation_store, runner_router
            )

        if set_project or family_pin_value is not None:
            members = await asyncio.to_thread(conversation_store.get_session_family, session_id)
            if family_pin_value is not None and (conv is None or conv.family_id is None):
                raise OmnigentError("Session has no family", code=ErrorCode.INVALID_INPUT)
            active = [member for member in members if not member.archived]
            if members and (active or members)[0].id != session_id:
                raise OmnigentError(
                    "Only the family representative can move or pin the family",
                    code=ErrorCode.CONFLICT,
                )
            if set_project:
                for member in members:
                    await _require_access(
                        user_id, member.id, LEVEL_OWNER, permission_store, conversation_store
                    )
                if body.project_id is None:
                    raise OmnigentError(
                        'project_id must be a project id or "" to unfile; '
                        "omit the field to leave membership unchanged",
                        code=ErrorCode.INVALID_INPUT,
                    )
                if body.project_id:
                    if project_store is None:
                        raise OmnigentError(
                            "Filing a session into a project is not supported by this server",
                            code=ErrorCode.INVALID_INPUT,
                        )
                    owned = await asyncio.to_thread(
                        project_store.get, body.project_id, user_id=user_id
                    )
                    if owned is None:
                        raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
        if set_nest:
            from omnigent.server.session_orchestration import require_owned_session

            if user_id is None or permission_store is None:
                raise OmnigentError("Moving sessions requires an owner", code=ErrorCode.FORBIDDEN)
            if body.nest_source_id is not None and not request.app.state.feature_flags.enabled(
                Feature.SIBLING_SESSIONS
            ):
                raise OmnigentError("Nested agents are disabled", code=ErrorCode.FORBIDDEN)
            for participant_id in dict.fromkeys([session_id, body.nest_source_id]):
                if participant_id is None:
                    continue
                await asyncio.to_thread(
                    require_owned_session,
                    participant_id,
                    user_id,
                    conversation_store,
                    permission_store,
                )
            await asyncio.to_thread(
                conversation_store.set_session_nest,
                session_id,
                body.nest_source_id,
                user_id=user_id,
            )
        settings_write = (
            bool({"reasoning_effort", "model_override"} & body.model_fields_set)
            or acp_permission_mode
        )
        defer_archive = body.archived is not None and settings_write
        if body.archived is False and set_project and not defer_archive:
            # Unfiling first can be required to restore a session from an archived project.
            target_project_id = body.project_id or None
            if target_project_id is not None:
                owned = (
                    await asyncio.to_thread(project_store.get, target_project_id, user_id=user_id)
                    if project_store is not None
                    else None
                )
                if owned is None:
                    raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
            if not await asyncio.to_thread(
                conversation_store.set_conversation_project, session_id, target_project_id
            ):
                raise _session_not_found()
            set_project = False

        archive_moves_project = body.archived is True and set_project
        archive_family_pin = family_pin_value if body.archived is True else None
        write_body = body
        if defer_archive:
            # A terminal can reject the settings after they are saved. Keep the
            # archive and its durable teardown intent behind that confirmation.
            write_body = body.model_copy(
                update={
                    "archived": None,
                    "delete_worktree": False,
                    "keep_worktree": False,
                    "worktree_archive_mode": None,
                }
            )
        write_guard = (
            live_change.write_lock
            if live_change is not None and (settings_write or acp_permission_mode)
            else contextlib.nullcontext()
        )
        acp_settings = None
        pi_settings = None
        codex_settings: CodexSessionSettingsReadback | None = None
        runtime_runner_deferred = False
        acp_options: list[dict[str, Any]] = []
        acp_selection_id = secrets.token_hex(16) if acp_permission_mode else None
        settings_labels: dict[str, str] = {}
        if defer_side_settings and (clear_effort or effort is not None):
            settings_labels[EFFORT_RESET_LABEL] = "true" if clear_effort else "false"
        if requested_permission_mode is not None and acp_selection_id is not None:
            settings_labels[ACP_SESSION_MODE_LABEL_KEY] = requested_permission_mode
            settings_labels[ACP_SESSION_MODE_SELECTION_LABEL_KEY] = acp_selection_id
        async with write_guard:
            if (acp_harness or pi_rpc) and not body.silent:
                runtime = "Pi" if pi_rpc else "ACP"
                changes: dict[str, Any] = {"type": f"{runtime.lower()}_settings_change"}
                if live_model_change:
                    changes["model"] = None if clear_model else model_override
                if effort is not None or clear_effort:
                    changes["effort"] = None if clear_effort else effort
                elif acp_harness and live_model_change and conv.reasoning_effort is not None:
                    changes["effort"] = conv.reasoning_effort
                elif pi_rpc and live_model_change and conv.reasoning_effort is not None:
                    changes["preserve_effort"] = conv.reasoning_effort
                if acp_permission_mode:
                    changes["permission_mode"] = requested_permission_mode
                    changes["selection_id"] = acp_selection_id
                result = await _forward_session_change_to_runner(
                    session_id, runner_router, changes, timeout_s=40.0, conversation=conv
                )
                status = result.status_code if result is not None else None
                data = result.body if result is not None else ""
                detail = _runner_reply_field(data, "detail")
                state = _runner_reply_field(data, "state")
                runtime_runner_deferred = status == 202 and state == "deferred"
                if result is None and conv.runner_id is None:
                    status, state, data = 202, "deferred", '{"state":"deferred"}'
                if status in (400, 409):
                    err_msg = (
                        detail if isinstance(detail, str) else f"{runtime} settings were rejected."
                    )
                    if (
                        live_model_change
                        and _runner_reply_field(data, "error") == "model_rejected"
                    ):
                        err_msg = await _record_patch_model_failure(err_msg)
                    raise OmnigentError(
                        err_msg,
                        code=ErrorCode.INVALID_INPUT if status == 400 else ErrorCode.CONFLICT,
                    )
                if (status, state) not in (
                    (202, "deferred"),
                    (200, "applied"),
                    (200, "unchanged"),
                ):
                    err_msg = (
                        detail
                        if isinstance(detail, str)
                        else f"{runtime} settings could not be confirmed."
                    )
                    raise OmnigentError(
                        err_msg,
                        code=ErrorCode.RUNNER_UNAVAILABLE,
                    )
                model_unconfirmed = not concrete_reported_model(
                    _runner_reply_field(data, "model")
                ) or (
                    changes.get("model") is not None
                    and _runner_reply_field(data, "requested_model" if pi_rpc else "model")
                    != changes["model"]
                )
                try:
                    if pi_rpc:
                        pi_settings = PiSessionSettingsReadback.model_validate_json(data)
                    else:
                        acp_settings = AcpSessionSettingsReadback.model_validate_json(data)
                except ValidationError as exc:
                    err_msg = f"Invalid {runtime} settings readback."
                    if live_model_change and status == 200 and model_unconfirmed:
                        err_msg = await _record_patch_model_failure(err_msg)
                    raise OmnigentError(err_msg, code=ErrorCode.RUNNER_UNAVAILABLE) from exc
                if pi_settings is not None:
                    settings_labels[PI_SETTINGS_DEFERRED_LABEL] = (
                        "true" if state == "deferred" else "false"
                    )
                    if state == "deferred":
                        cold_efforts = await _validate_deferred_pi_selection(
                            request, conv, conversation_store, changes, agent_store, agent_cache
                        )
                        if (
                            "model" in changes
                            and "effort" not in changes
                            and conv.reasoning_effort is not None
                            and cold_efforts is not None
                            and conv.reasoning_effort not in cold_efforts
                        ):
                            clear_effort = True
                    else:
                        if (
                            model_unconfirmed
                            or not pi_settings.effort
                            or (
                                changes.get("effort") is not None
                                and changes["effort"] != pi_settings.effort
                            )
                        ):
                            err_msg = "Pi did not confirm the requested setting."
                            if live_model_change and model_unconfirmed:
                                err_msg = await _record_patch_model_failure(err_msg)
                            raise OmnigentError(
                                err_msg,
                                code=ErrorCode.RUNNER_UNAVAILABLE,
                            )
                        if "effort" not in changes and conv.reasoning_effort is not None:
                            effort = pi_settings.effort
                elif acp_harness and state == "deferred":
                    await _validate_deferred_acp_selection(
                        request,
                        conv,
                        conversation_store,
                        acp_harness,
                        changes,
                        agent_store,
                        agent_cache,
                    )
                elif acp_settings is not None:
                    for key in ("model", "effort", "permission_mode"):
                        if (
                            changes.get(key) is not None
                            and getattr(acp_settings, key) != changes[key]
                        ):
                            err_msg = f"ACP did not confirm the requested {key}."
                            if key == "model" and live_model_change:
                                err_msg = await _record_patch_model_failure(err_msg)
                            raise OmnigentError(
                                err_msg,
                                code=ErrorCode.RUNNER_UNAVAILABLE,
                            )
                    with contextlib.suppress(ValueError):
                        acp_options = _model_options_from_wire(_runner_reply_field(data, "models"))
            if effort is not None and not clear_effort:
                settings_labels[EFFORT_SOURCE_LABEL_KEY] = "explicit"
            update_result = await apply_session_archive_transition(
                request,
                conv,
                write_body,
                conversation_store,
                permission_store,
                runner_router,
                expected_binding=conv
                if acp_settings is not None or pi_settings is not None
                else None,
                title=body.title,
                reasoning_effort=None if clear_effort else effort,
                _unset_reasoning_effort=clear_effort,
                model_override=None if clear_model else model_override,
                _unset_model_override=clear_model,
                cost_control_mode_override=None
                if clear_cost_control
                else cost_control_mode_override,
                _unset_cost_control_mode_override=clear_cost_control,
                subagent_routing_override=(
                    None if clear_subagent_routing else subagent_routing_override
                ),
                _unset_subagent_routing_override=clear_subagent_routing,
                # Owner opt-in for workspace-file browsing. Presence is the signal:
                # an omitted field leaves it unchanged; True/False set or clear it.
                share_workspace_files=(
                    body.share_workspace_files if set_share_workspace else None
                ),
                terminal_launch_args=terminal_launch_args,
                label_updates=settings_labels or None,
                remove_labels=[EFFORT_SOURCE_LABEL_KEY] if clear_effort else None,
                move_to_project=body.project_id
                if archive_moves_project and not defer_archive
                else None,
                expected_archive_family_id=conv.family_id,
                family_pin_value=archive_family_pin if not defer_archive else None,
                family_pin_user_id=user_id,
            )
            updated = update_result.conversation
            runtime_settings = acp_settings or pi_settings
            if runtime_settings is not None and concrete_reported_model(runtime_settings.model):
                from omnigent.server.routes._sessions.orchestration import (
                    _persist_relay_reported_model,
                )

                await _persist_relay_reported_model(
                    {"usage": {"model": runtime_settings.model}}, session_id, conversation_store
                )
            if pi_settings is not None:
                pending_catalog = _model_options_inflight.pop(session_id, None)
                if pending_catalog is not None:
                    pending_catalog.cancel()
                _model_catalog_attempt_at.pop(session_id, None)
                rows = _model_options_cache.get(session_id, [])
                for row in rows:
                    row.pop("piSettings", None)
                    row["isActive"] = pi_settings.model is not None and pi_settings.model in (
                        row.get("id"),
                        row.get("model"),
                    )
                if pi_settings.model is not None:
                    active_model: dict[str, Any] | None = next(
                        (row for row in rows if row["isActive"]), None
                    )
                    if active_model is None:
                        active_model = {
                            "id": pi_settings.model,
                            "model": pi_settings.model,
                            "isActive": True,
                        }
                        _model_options_cache[session_id] = [*rows, active_model]
                    active_model["piSettings"] = {**pi_settings.model_dump(), "state": "observed"}
                _publish_model_options(session_id)
            if acp_options:
                pending_catalog = _model_options_inflight.get(session_id)
                if pending_catalog is not None:
                    pending_catalog.cancel()
                _acp_effort_options_cache[session_id] = acp_options
                _publish_model_options(session_id)
            effort_changed = update_result.reasoning_effort_changed
            saved = live_change.position() if live_change is not None else 0
            if body.silent:
                # Record the DB write under the same short lock a live
                # reconciliation uses for its compare, commit and event.
                _note_settings_write(
                    session_id,
                    {
                        key: getattr(updated, key)
                        for key in ("reasoning_effort", "model_override")
                        if key in body.model_fields_set
                    },
                )
        # The runner applies native settings live and caches SDK settings for the
        # next turn. Silent startup metadata writes skip both recovery and
        # forwarding to avoid recursive launches.
        live_forward = not body.silent and not defer_side_settings
        sdk_runner_bound = False
        if live_forward and (sdk_permission_mode or sdk_approval_mode):
            sdk_runner_bound = (
                updated.runner_id is not None
                or await _get_runner_client(session_id, runner_router) is not None
                or get_runner_client() is not None
            )
        codex_native = (
            updated.labels.get(_CLAUDE_NATIVE_WRAPPER_LABEL_KEY)
            == _CODEX_NATIVE_WRAPPER_LABEL_VALUE
        )
        agy_native = (
            updated.labels.get(_CLAUDE_NATIVE_WRAPPER_LABEL_KEY)
            == ANTIGRAVITY_NATIVE_WRAPPER_VALUE
        )
        # This server rolls back Codex refusals and keeps unconfirmed changes, so the
        # runner neither saves a refusal nor waits out this server's forward timeout.
        negotiation: dict[str, object] = (
            {"rollback_on_refusal": True, "cold_start_settings": True}
            if codex_native
            else {"rollback_on_refusal": True}
            if agy_native
            else {}
        )
        settings_forward_timeout = (
            _CODEX_SETTINGS_FORWARD_TIMEOUT_S if codex_native else _TUI_INJECT_FORWARD_TIMEOUT_S
        )
        combined_model_forward = False
        _model_forward = None
        effort_forward = None
        if (
            live_forward
            and not (acp_harness or pi_rpc)
            and (effort is not None or clear_effort)
            and (effort_changed or (live_model_change and (codex_native or agy_native)))
        ):
            effort_event: dict[str, object] = {
                "type": "effort_change",
                "effort": updated.reasoning_effort,
                **negotiation,
            }
            combined_model_forward = bool(
                live_model_change and updated.model_override and (codex_native or agy_native)
            )
            event = (
                {
                    "type": "model_change",
                    "model": updated.model_override,
                    "effort": updated.reasoning_effort,
                    **negotiation,
                }
                if combined_model_forward
                else effort_event
            )
            effort_forward = await _forward_session_change_to_runner(
                session_id,
                runner_router,
                event,
                timeout_s=settings_forward_timeout,
            )
            model_applied = bool(
                combined_model_forward
                and effort_forward is not None
                and 200 <= effort_forward.status_code < 300
            )
            if combined_model_forward:
                _model_forward = effort_forward
            if codex_native and model_applied and effort_forward is not None:
                if (
                    _runner_reply_field(effort_forward.body, "codex_settings_applied") is not True
                    and _runner_reply_field(effort_forward.body, "deferred") is not True
                ):
                    # Older runners apply only the model; reset against that
                    # model after its update has completed.
                    effort_forward = await _forward_session_change_to_runner(
                        session_id,
                        runner_router,
                        effort_event,
                        timeout_s=settings_forward_timeout,
                    )
            confirmed_model = (
                _runner_reply_field(effort_forward.body, "model")
                if agy_native and effort_forward is not None and combined_model_forward
                else None
            )
            agy_settings_confirmed = (
                effort_forward is not None
                and effort_forward.status_code == 200
                and (
                    isinstance(confirmed_model, str) and bool(confirmed_model.strip())
                    if combined_model_forward
                    else _runner_reply_field(effort_forward.body, "effort")
                    == updated.reasoning_effort
                )
            )
            if agy_native and not agy_settings_confirmed:
                assert conv is not None
                await _restore_refused_settings(
                    conversation_store,
                    session_id,
                    previous=conv,
                    attempted=updated,
                    restore_model=combined_model_forward,
                    live_change=live_change,
                    began=began,
                    saved=saved,
                )
                message = (
                    "The terminal did not confirm the settings change. "
                    "The previous selection has been restored."
                )
                if combined_model_forward:
                    message = await _record_patch_model_failure(message)
                raise OmnigentError(
                    message,
                    code=ErrorCode.RUNNER_UNAVAILABLE,
                )
            if codex_native and (
                (effort_forward is None and model_applied)
                or (
                    effort_forward is not None
                    and not 200 <= effort_forward.status_code < 300
                    and not _codex_update_unconfirmed(effort_forward)
                    and (
                        (combined_model_forward and not model_applied)
                        or _runner_reply_field(effort_forward.body, "rollback_on_refusal") is True
                    )
                )
            ):
                # A live refusal must not leave the picker claiming unapplied settings.
                # Older runners keep a refused effort themselves, so roll back only
                # when the runner confirms it did not, or after a lost fallback reply.
                restore_model = live_model_change and not model_applied
                if conv is None:
                    raise OmnigentError(
                        "The terminal did not apply the settings change.",
                        code=ErrorCode.RUNNER_UNAVAILABLE,
                    )
                await _restore_refused_settings(
                    conversation_store,
                    session_id,
                    previous=conv,
                    attempted=updated,
                    restore_model=restore_model,
                    live_change=live_change,
                    began=began,
                    saved=saved,
                )
                message = (
                    "The terminal did not apply the reasoning effort change. Please try again."
                )
                if restore_model:
                    message = await _record_patch_model_failure(_CODEX_SETTINGS_RESTORED_MESSAGE)
                error_code = (
                    ErrorCode.CONFLICT
                    if effort_forward is not None and effort_forward.status_code == 409
                    else ErrorCode.INVALID_INPUT
                    if effort_forward is not None and effort_forward.status_code == 400
                    else ErrorCode.RUNNER_UNAVAILABLE
                )
                raise OmnigentError(
                    message,
                    code=error_code,
                )
        native_model_applied = False
        if live_model_change:
            if not combined_model_forward and not (acp_harness or pi_rpc):
                _model_forward = await _forward_session_change_to_runner(
                    session_id,
                    runner_router,
                    {"type": "model_change", "model": updated.model_override, **negotiation},
                    timeout_s=settings_forward_timeout,
                )
            confirmed_model = (
                _runner_reply_field(_model_forward.body, "model")
                if agy_native and _model_forward is not None
                else None
            )
            if agy_native and (
                _model_forward is None
                or _model_forward.status_code != 200
                or not isinstance(confirmed_model, str)
                or not confirmed_model.strip()
            ):
                assert conv is not None
                await _restore_refused_settings(
                    conversation_store,
                    session_id,
                    previous=conv,
                    attempted=updated,
                    restore_model=True,
                    live_change=live_change,
                    began=began,
                    saved=saved,
                )
                message = await _record_patch_model_failure(
                    "The terminal did not confirm the settings change. "
                    "The previous selection has been restored."
                )
                raise OmnigentError(
                    message,
                    code=ErrorCode.RUNNER_UNAVAILABLE,
                )
            if agy_native and _model_forward is not None:
                confirmed_effort = _runner_reply_field(_model_forward.body, "effort")
                if (
                    isinstance(confirmed_effort, str)
                    and confirmed_effort in EFFORT_VALUES
                    and confirmed_effort != updated.reasoning_effort
                ):
                    reconcile_guard = (
                        live_change.write_lock
                        if live_change is not None
                        else contextlib.nullcontext()
                    )
                    async with reconcile_guard:
                        write_back_allowed = True
                        if live_change is not None:
                            write_back_allowed, _ = live_change.restore_target(
                                "reasoning_effort",
                                updated.reasoning_effort,
                                began=saved,
                                saved=saved,
                            )
                        committed = False
                        if write_back_allowed:
                            committed = await asyncio.to_thread(
                                conversation_store.restore_session_settings_if_matches,
                                session_id,
                                previous=dataclasses.replace(
                                    updated, reasoning_effort=confirmed_effort
                                ),
                                attempted=updated,
                            )
                        latest = await asyncio.to_thread(
                            conversation_store.get_conversation, session_id
                        )
                        if latest is not None:
                            updated = latest
                        if committed:
                            from omnigent.runtime import session_stream
                            from omnigent.server.schemas import SessionReasoningEffortEvent

                            session_stream.publish(
                                session_id,
                                SessionReasoningEffortEvent(
                                    type="session.reasoning_effort",
                                    conversation_id=session_id,
                                    reasoning_effort=confirmed_effort,
                                ).model_dump(),
                            )
            # Append a durable [System: model changed to X] note for sessions
            # whose history Omnigent writes. Gate on the wrapper label (NOT
            # omnigent.ui, which chat-first SDK terminal-view sessions like
            # polly/debby also carry) — see _persist_model_change_note for the
            # full rationale. live_forward (== not silent) already excludes
            # bind-time auto-applies, so only an explicit /model lands a note.
            if await asyncio.to_thread(_is_native_terminal_session, updated):
                if (
                    codex_native
                    and _model_forward is not None
                    and 200 <= _model_forward.status_code < 300
                    and _runner_reply_field(_model_forward.body, "deferred") is True
                ):
                    # Deferred Codex picker selections stay effective at the prior model
                    # until the next completed turn confirms the provider.
                    if conv is not None:
                        await _restore_refused_settings(
                            conversation_store,
                            session_id,
                            previous=conv,
                            attempted=updated,
                            restore_model=True,
                            restore_effort=combined_model_forward,
                            live_change=live_change,
                            began=began,
                            saved=saved,
                        )
                    raw_deferred_model = _runner_reply_field(_model_forward.body, "model")
                    raw_deferred_effort = _runner_reply_field(_model_forward.body, "effort")
                    deferred_model = (
                        raw_deferred_model
                        if isinstance(raw_deferred_model, str)
                        else updated.model_override
                    )
                    deferred_effort = (
                        raw_deferred_effort
                        if isinstance(raw_deferred_effort, str)
                        else (updated.reasoning_effort if combined_model_forward else None)
                    )
                    codex_settings = CodexSessionSettingsReadback(
                        state="deferred",
                        model=deferred_model,
                        effort=deferred_effort,
                    )
                else:
                    # Neither a lost request nor a refusal confirms a model switch, but an
                    # unconfirmed Codex update may still apply; the next turn re-applies it.
                    unconfirmed = _model_forward is not None and _codex_update_unconfirmed(
                        _model_forward
                    )
                    # A model the terminal can't select is a bad request, not a failed session.
                    unsupported = _unsupported_model_detail(_model_forward)
                    forward_failed = (
                        unsupported is None
                        and not unconfirmed
                        and await _surface_model_change_forward_failure(
                            session_id,
                            updated.model_override,
                            _model_forward,
                            conversation_store,
                        )
                    )
                    if conv is not None and (
                        unsupported is not None
                        or (wake_for_model_change and (_model_forward is None or forward_failed))
                        or (
                            forward_failed
                            and (codex_native or configured_snapshot(conv.inference_snapshot))
                        )
                    ):
                        if combined_model_forward:
                            # The lost request also carried the effort, so restore both.
                            await _restore_refused_settings(
                                conversation_store,
                                session_id,
                                previous=conv,
                                attempted=updated,
                                restore_model=True,
                                live_change=live_change,
                                began=began,
                                saved=saved,
                            )
                            message = await _record_patch_model_failure(
                                _CODEX_SETTINGS_RESTORED_MESSAGE
                            )
                            error_code = (
                                ErrorCode.CONFLICT
                                if codex_native
                                and _model_forward is not None
                                and _model_forward.status_code == 409
                                else ErrorCode.INVALID_INPUT
                                if codex_native
                                and _model_forward is not None
                                and _model_forward.status_code == 400
                                else ErrorCode.RUNNER_UNAVAILABLE
                            )
                            raise OmnigentError(message, code=error_code)
                        await _restore_refused_settings(
                            conversation_store,
                            session_id,
                            previous=conv,
                            attempted=updated,
                            restore_model=True,
                            restore_effort=False,
                            live_change=live_change,
                            began=began,
                            saved=saved,
                        )
                        if unsupported is not None:
                            raise OmnigentError(
                                await _record_patch_model_failure(unsupported),
                                code=ErrorCode.INVALID_INPUT,
                            )
                        message = await _record_patch_model_failure(
                            "The terminal did not apply the model change. "
                            "Please check the current selection and try again."
                        )
                        error_code = (
                            ErrorCode.CONFLICT
                            if codex_native
                            and _model_forward is not None
                            and _model_forward.status_code == 409
                            else ErrorCode.INVALID_INPUT
                            if codex_native
                            and _model_forward is not None
                            and _model_forward.status_code == 400
                            else ErrorCode.RUNNER_UNAVAILABLE
                        )
                        raise OmnigentError(message, code=error_code)
                    if _native_model_change_confirmed(
                        _model_forward,
                        model_override=updated.model_override,
                        clear_model=clear_model,
                        codex_native=codex_native,
                        agy_native=agy_native,
                        unconfirmed=unconfirmed,
                        unsupported=unsupported,
                        forward_failed=forward_failed,
                    ):
                        native_model_applied = True
            elif not (acp_harness or pi_rpc) or (
                runtime_settings is not None and runtime_settings.state == "applied"
            ):
                await _persist_model_change_note(
                    session_id,
                    updated.model_override,
                    conversation_store,
                )
        if requested_codex_collaboration_mode is not None and live_forward:
            _codex_plan_enabled = _codex_plan_mode_enabled(requested_codex_collaboration_mode)
            _runner_result = await _forward_session_change_to_runner(
                session_id,
                runner_router,
                {
                    "type": "plan_mode_change",
                    "enabled": _codex_plan_enabled,
                },
            )
            _require_collaboration_mode_forward(
                session_id,
                _codex_plan_enabled,
                _runner_result,
            )
        if (
            requested_permission_mode is not None
            and not acp_permission_mode
            and live_forward
            and (not sdk_permission_mode or sdk_runner_bound)
        ):
            _mode_result = await _forward_session_change_to_runner(
                session_id,
                runner_router,
                {
                    "type": "permission_mode_change",
                    "permission_mode": requested_permission_mode,
                },
            )
            if (
                sdk_permission_mode
                and _mode_result is not None
                and _mode_result.status_code == 204
            ):
                raise OmnigentError(
                    "SDK permission mode was not applied by the runner; try again",
                    code=ErrorCode.RUNNER_UNAVAILABLE,
                )
            # Raises unless the runner confirms the switch, so the label can
            # never claim a mode Claude isn't in. Stores the mode it reached.
            _confirmed_permission_mode = _require_permission_mode_forward(
                session_id,
                requested_permission_mode,
                _mode_result,
            )
            if not sdk_permission_mode:
                labels_to_set[_CLAUDE_NATIVE_PERMISSION_MODE_LABEL_KEY] = (
                    _confirmed_permission_mode
                )
                # The launcher restores the mode from terminal_launch_args, not the
                # label above, so pin the confirmed mode there too — otherwise a
                # relaunch reopens in the launch mode, which is Claude's default
                # (manual) for a session created without --permission-mode. Merge
                # against ``updated`` (the post-write row), not the pre-update
                # snapshot, so a combined PATCH that also set terminal_launch_args
                # keeps those.
                _merged_permission_args = _pin_claude_permission_launch_args(
                    updated.terminal_launch_args,
                    _confirmed_permission_mode,
                )
                if updated.terminal_launch_args != _merged_permission_args:
                    await asyncio.to_thread(
                        conversation_store.update_conversation,
                        session_id,
                        terminal_launch_args=_merged_permission_args,
                    )
        if requested_permission_mode is not None and sdk_permission_mode and live_forward:
            labels_to_set[CLAUDE_SDK_PERMISSION_MODE_LABEL_KEY] = requested_permission_mode
        if (
            requested_codex_approval_mode is not None
            and live_forward
            and (not sdk_approval_mode or sdk_runner_bound)
        ):
            _approval_result = await _forward_session_change_to_runner(
                session_id,
                runner_router,
                {
                    "type": "codex_approval_mode_change",
                    "approval_mode": requested_codex_approval_mode,
                },
                # The runner drives Codex's /permissions popup — reading the rows,
                # pressing the preset's digit, then confirming the echo — which
                # outlasts the default forward budget.
                timeout_s=_TUI_INJECT_FORWARD_TIMEOUT_S,
                conversation=updated,
            )
            if (
                sdk_approval_mode
                and _approval_result is not None
                and _approval_result.status_code == 204
            ):
                raise OmnigentError(
                    "SDK approval mode was not applied by the runner; try again",
                    code=ErrorCode.RUNNER_UNAVAILABLE,
                )
            approval_payload = None
            if _approval_result is not None:
                try:
                    approval_payload = json.loads(_approval_result.body)
                except (TypeError, ValueError):
                    approval_payload = None
                if (
                    isinstance(approval_payload, dict)
                    and approval_payload.get("error") == "codex_helper_stop_pending"
                ):
                    if sdk_approval_mode:
                        # The next parent turn must still inherit the requested restriction.
                        await asyncio.to_thread(
                            conversation_store.set_labels,
                            session_id,
                            {CODEX_SDK_APPROVAL_MODE_LABEL_KEY: requested_codex_approval_mode},
                        )
                    else:
                        saved = await _persist_web_codex_permission_observation(
                            session_id,
                            updated,
                            requested_codex_approval_mode,
                            codex_permission_application_receipt(requested_codex_approval_mode),
                            conversation_store,
                            runner_router,
                            save_launch_args=True,
                        )
                        if not saved:
                            raise OmnigentError(
                                "The session's runner changed before the restriction could be "
                                "confirmed. Retry the mode change.",
                                code=ErrorCode.CONFLICT,
                            )
                    return JSONResponse(status_code=409, content=approval_payload)
            _require_codex_approval_mode_forward(
                session_id,
                requested_codex_approval_mode,
                _approval_result,
            )
            if not sdk_approval_mode:
                # The live readback takes precedence over a scalar label in the same PATCH.
                labels_to_set.pop(_CODEX_NATIVE_APPROVAL_MODE_LABEL_KEY, None)
                labels_to_set.pop(CODEX_NATIVE_PERMISSION_OBSERVATION_LABEL_KEY, None)
                observed = codex_permission_application_receipt(requested_codex_approval_mode)
                if (
                    isinstance(approval_payload, dict)
                    and "permission_observation" in approval_payload
                ):
                    with contextlib.suppress(ValueError):
                        confirmed = codex_permission_observation_from_payload(
                            approval_payload["permission_observation"]
                        )
                        if (
                            confirmed.origin == "resume"
                            and confirmed.mode == requested_codex_approval_mode
                        ):
                            observed = confirmed
                await _persist_web_codex_permission_observation(
                    session_id,
                    updated,
                    requested_codex_approval_mode,
                    observed,
                    conversation_store,
                    runner_router,
                )
        if requested_codex_approval_mode is not None and sdk_approval_mode and live_forward:
            labels_to_set[CODEX_SDK_APPROVAL_MODE_LABEL_KEY] = requested_codex_approval_mode
        if requested_speed is not None:
            _speed_result = await _forward_session_change_to_runner(
                session_id,
                runner_router,
                {"type": "speed_tier_change", "speed_tier": requested_speed},
                timeout_s=_TUI_INJECT_FORWARD_TIMEOUT_S,
            )
            if _speed_result is not None and not (
                200 <= _speed_result.status_code < 300 or _speed_result.status_code in {404, 504}
            ):
                raise OmnigentError(
                    "Unable to change speed; the runner refused the update. Try again.",
                    code=ErrorCode.RUNNER_UNAVAILABLE,
                )
            labels_to_set[SPEED_TIER_LABEL_KEY] = requested_speed
            labels_to_set[SPEED_TIER_REQUESTED_LABEL_KEY] = requested_speed
        if defer_archive:
            if any(
                result is not None and _codex_update_unconfirmed(result)
                for result in (_model_forward, effort_forward)
            ):
                raise OmnigentError(
                    "The terminal has not confirmed the settings yet. The selection is saved "
                    "for the next turn. Try archiving after it applies.",
                    code=ErrorCode.RUNNER_UNAVAILABLE,
                )
            archive_result = await apply_session_archive_transition(
                request,
                updated,
                body,
                conversation_store,
                permission_store,
                runner_router,
                expect_archived=bool(conv.archived),
                expect_revision=conv.archive_revision,
                move_to_project=body.project_id if archive_moves_project else None,
                expected_archive_family_id=conv.family_id,
                family_pin_value=archive_family_pin,
                family_pin_user_id=user_id,
            )
            if archive_result.archive_outcome == "conflict" or (
                archive_result.archive_outcome == "already"
                and (archive_moves_project or archive_family_pin is not None)
            ):
                raise OmnigentError(
                    "The archive state changed while applying settings. Reload and try again.",
                    code=ErrorCode.CONFLICT,
                )
        if family_pin_value is not None and archive_family_pin is None:
            await asyncio.to_thread(
                conversation_store.set_family_pin, session_id, family_pin_value, user_id=user_id
            )
        if set_project and not archive_moves_project:
            filed = await asyncio.to_thread(
                conversation_store.set_conversation_project, session_id, body.project_id or None
            )
            if not filed:
                raise _session_not_found()
        # Some labels are cleared by DELETE, not by upserting an empty value:
        # the project membership (empty = "remove from project") and the pinned
        # flag (empty = "unpin"). Split any empty-valued clear keys out before
        # the bulk upsert so other labels are unaffected. Labels are upsert-only,
        # so without this an empty string would linger as a stored value.
        # The pinned key was rewritten to the caller's per-user key above, so
        # clear that one (not the canonical bare key) on an empty value.
        from omnigent.server.model_resolution import (
            mutate_session_resolution_notes,
        )

        if native_model_applied and updated.model_override:
            labels_to_set[LAUNCHED_MODEL_LABEL] = updated.model_override
        launched_model_updated = LAUNCHED_MODEL_LABEL in labels_to_set
        launched_model_value = (
            labels_to_set[LAUNCHED_MODEL_LABEL].strip() or None if launched_model_updated else None
        )
        _labels_to_clear: list[str] = []
        for _clear_key in (
            PROJECT_LABEL_KEY,
            pinned_label_key(user_id),
            muted_label_key(user_id),
            LAUNCHED_MODEL_LABEL,
        ):
            if labels_to_set.get(_clear_key) == "":
                labels_to_set = {k: v for k, v in labels_to_set.items() if k != _clear_key}
                _labels_to_clear.append(_clear_key)
        for _clear_key in _labels_to_clear:
            await asyncio.to_thread(conversation_store.delete_label, session_id, _clear_key)
        if labels_to_set:
            initial_raw = labels_to_set.get("omnigent.initial_message")
            if isinstance(initial_raw, str):
                from omnigent.server.host_load_queue import CANCELLED_LABEL
                from omnigent.stores.conversation_store import LabelGroupChange

                queued_initial = False
                with contextlib.suppress(ValueError):
                    parsed_initial = json.loads(initial_raw)
                    queued_initial = (
                        isinstance(parsed_initial, dict)
                        and parsed_initial.get("status") == "queued"
                    )
                internal_labels = {
                    k: v for k, v in labels_to_set.items() if k.startswith("omnigent.")
                }
                other_labels = {k: v for k, v in labels_to_set.items() if k not in internal_labels}

                def update_initial(labels: dict[str, str]) -> LabelGroupChange:
                    upserts = dict(internal_labels)
                    preserve = CANCELLED_LABEL in labels
                    if queued_initial and not preserve:
                        with contextlib.suppress(ValueError):
                            existing = json.loads(labels.get("omnigent.initial_message", "null"))
                            preserve = isinstance(existing, dict) and existing.get("status") in (
                                "sent",
                                "failed",
                                "cancelled",
                            )
                    if preserve:
                        upserts.pop("omnigent.initial_message", None)
                    return LabelGroupChange(upserts, set())

                held_inputs = getattr(request.app.state, "host_load_inputs", None)
                barrier_ctx = (
                    held_inputs.session_barrier(session_id)
                    if held_inputs is not None
                    else contextlib.nullcontext()
                )
                async with barrier_ctx:
                    await asyncio.to_thread(
                        conversation_store.mutate_label_group,
                        session_id,
                        "omnigent.",
                        update_initial,
                    )
                if other_labels:
                    await asyncio.to_thread(
                        conversation_store.set_labels, session_id, other_labels
                    )
            else:
                await asyncio.to_thread(conversation_store.set_labels, session_id, labels_to_set)
            # The result and its drain receipt can arrive after the idle edge.
            if conv.parent_conversation_id and labels_to_set.keys() & {
                "omnigent.subagent.dispatch_id",
                "omnigent.subagent.result_item",
                "omnigent.subagent.delivered_id",
            }:
                _publish_child_status_to_parent(session_id, None)
        if endpoint_update is not None:
            endpoint_runner, endpoint = endpoint_update
            encoded = json.dumps([endpoint_runner, endpoint])
            for _ in range(2):
                current = await asyncio.to_thread(conversation_store.get_conversation, session_id)
                if current is None or current.runner_id != endpoint_runner:
                    break
                expected = current.labels.get(LAUNCHED_ENDPOINT_LABEL)
                if expected is None:
                    saved = await asyncio.to_thread(
                        conversation_store.insert_label_if_absent,
                        session_id,
                        LAUNCHED_ENDPOINT_LABEL,
                        encoded,
                    )
                    if saved == encoded:
                        break
                elif await asyncio.to_thread(
                    conversation_store.compare_and_set_label,
                    session_id,
                    LAUNCHED_ENDPOINT_LABEL,
                    expected,
                    encoded,
                ):
                    break
        if runtime_runner_deferred:
            # Only seed a cold runner after validating and saving the selections.
            if effort is not None or clear_effort:
                await _forward_session_change_to_runner(
                    session_id,
                    runner_router,
                    {"type": "effort_change", "effort": updated.reasoning_effort},
                )
            if acp_permission_mode:
                await _forward_session_change_to_runner(
                    session_id,
                    runner_router,
                    {
                        "type": "permission_mode_change",
                        "permission_mode": requested_permission_mode,
                        "selection_id": acp_selection_id,
                    },
                )
        if not body.silent and (model_override is not None or clear_model):
            # Tie session-note cleanup to the winning override update and run
            # atomically against the live resolution label group.
            async with write_guard:
                latest_for_notes = await asyncio.to_thread(
                    conversation_store.get_conversation, session_id
                )
                if (
                    latest_for_notes is not None
                    and latest_for_notes.model_override == updated.model_override
                ):
                    from omnigent.server.model_resolution import ResolutionNote

                    def _patch_notes(
                        notes: list[dict[str, str]],
                    ) -> list[dict[str, str]]:
                        """Keep member notes, then this pick's own provenance."""
                        kept = [
                            note
                            for note in notes
                            if isinstance(note.get("setting"), str)
                            and note["setting"].startswith("member:")
                        ]
                        if (
                            patch_model_resolution is not None
                            and patch_model_resolution.outcome == "mapped"
                            and updated.model_override == patch_model_resolution.model
                        ):
                            kept.append(
                                ResolutionNote(
                                    setting="patch",
                                    saved=patch_model_resolution.saved,
                                    model=patch_model_resolution.model,
                                    outcome=patch_model_resolution.outcome,
                                    host=patch_model_host or updated.host_id or "",
                                    target=patch_model_resolution.target,
                                ).payload()
                            )
                        return kept

                    await asyncio.to_thread(
                        mutate_session_resolution_notes,
                        conversation_store,
                        session_id,
                        _patch_notes,
                    )
        if launched_model_updated:
            from omnigent.runtime import session_stream
            from omnigent.server.schemas import SessionLaunchedModelEvent

            session_stream.publish(
                session_id,
                SessionLaunchedModelEvent(
                    type="session.launched_model",
                    conversation_id=session_id,
                    launched=launched_model_value,
                ).model_dump(),
            )
        if SPEED_TIER_LABEL_KEY in labels_to_set:
            _publish_speed_tier(session_id, labels_to_set[SPEED_TIER_LABEL_KEY])
        if _CLAUDE_NATIVE_PERMISSION_MODE_LABEL_KEY in labels_to_set:
            _publish_permission_mode(
                session_id,
                labels_to_set[_CLAUDE_NATIVE_PERMISSION_MODE_LABEL_KEY],
            )
        if CLAUDE_SDK_PERMISSION_MODE_LABEL_KEY in labels_to_set:
            _publish_permission_mode(
                session_id,
                labels_to_set[CLAUDE_SDK_PERMISSION_MODE_LABEL_KEY],
            )
        if _CODEX_NATIVE_APPROVAL_MODE_LABEL_KEY in labels_to_set:
            encoded_observation = labels_to_set.get(CODEX_NATIVE_PERMISSION_OBSERVATION_LABEL_KEY)
            _publish_codex_approval_mode(
                session_id,
                labels_to_set[_CODEX_NATIVE_APPROVAL_MODE_LABEL_KEY],
                decode_codex_permission_observation(encoded_observation)
                if encoded_observation
                else None,
            )
        if CODEX_SDK_APPROVAL_MODE_LABEL_KEY in labels_to_set:
            _publish_codex_approval_mode(
                session_id,
                labels_to_set[CODEX_SDK_APPROVAL_MODE_LABEL_KEY],
            )
        # Archiving means "get this out of my way", which contradicts a pin
        # ("keep it at the top"), so drop the archiver's own pin — otherwise the
        # session lingers as a pinned row if later unarchived. Runs after the
        # label upsert so a same-request {archived, pin} can't re-add the pin,
        # and after _spawn_archive_stop so a raise here can't leave the session
        # archived-but-not-stopped. Per-user key only; delete_label no-ops when
        # the session wasn't pinned.
        if body.archived is True:
            await asyncio.to_thread(
                conversation_store.delete_label, session_id, pinned_label_key(user_id)
            )
        if requested_codex_collaboration_mode is not None:
            _publish_collaboration_mode(
                session_id,
                requested_codex_collaboration_mode,
            )
        if body.external_session_id is not None:
            try:
                await asyncio.to_thread(
                    conversation_store.set_external_session_id,
                    session_id,
                    body.external_session_id,
                )
            except ConversationNotFoundError as exc:
                # Race: row vanished between the update above and this
                # write. Reuse the NOT_FOUND code for consistency.
                raise _session_not_found() from exc
            except ValueError as exc:
                # Store raises ValueError on attempted overwrite of an
                # already-set external_session_id — surface as
                # invalid_input so the caller (a wrapper bridge) sees a
                # 400 with the conflict explained.
                raise OmnigentError(
                    str(exc),
                    code=ErrorCode.INVALID_INPUT,
                ) from exc
            if body.unlisted_model is not None:
                # Only after the binding, and after the response: the notice can
                # never change who binds or delay the binding's answer.
                notice_args = (
                    session_id,
                    body.external_session_id,
                    body.unlisted_model,
                    conversation_store,
                )
                if background_tasks is None:
                    await _persist_unlisted_model_notice(*notice_args)
                else:
                    background_tasks.add_task(_persist_unlisted_model_notice, *notice_args)
        access = await _require_access_and_level(
            user_id, session_id, LEVEL_READ, permission_store, conversation_store
        )
        # PATCH callers consume only the snapshot's scalar fields (clients
        # hydrate transcripts via GET /sessions/{id}/items), so skip the
        # items read — it dominated this response's size and build time.
        snapshot = await _get_session_snapshot(
            conversation_store,
            session_id,
            access.level,
            agent_store,
            agent_cache,
            conversation=access.conversation,
            liveness_lookup=liveness_lookup,
            include_items=False,
            include_usage=include_usage,
            runner_exit_reports=runner_exit_reports,
            viewer_id=user_id,
            request=request,
        )
        snapshot.side_chat_allowed = await side_chat_allowed(user_id, session_id)
        if acp_settings is not None:
            snapshot.acp_settings = acp_settings
        if pi_settings is not None:
            snapshot.pi_settings = pi_settings
        if codex_settings is not None:
            snapshot.codex_settings = codex_settings
        return snapshot

    # ── POST /sessions/{source_id}/fork ─────────────────────────

    @router.post(
        "/sessions/{source_id}/fork",
        status_code=201,
        # response_model=None keeps FastAPI from re-validating/serializing
        # the handler's SessionResponse; responses= still advertises the
        # body schema to docs/SDK tooling.
        response_model=None,
        responses={201: {"model": SessionResponse}},
    )
    async def fork_session(
        request: Request,
        source_id: str,
        body: SessionForkRequest,
    ) -> SessionResponse:
        """
        Fork an existing session into a new session.

        Deep-copies the source session's conversation items and
        clones the agent into a new session. When ``body.agent_id``
        is set, the fork binds that agent instead of the
        source's — switching harness (e.g. Claude-SDK → Claude Code,
        or Claude → Codex). The source's model settings carry over
        only within the same provider family; a same-family native
        target also carries conversation history (the runner rebuilds
        its transcript). The REPL/CLI binds the fork to its runner via
        ``PATCH /v1/sessions/{id}`` after creation.

        When ``body.up_to_response_id`` is set, only history up to and
        including that response is copied into the fork (a "fork from
        this response"); a native target then rebuilds its transcript
        from the truncated items instead of resuming the source's full
        native transcript.

        The dialog's run-config picks (``body.model_override``,
        ``body.reasoning_effort``, ``body.terminal_launch_args`` — the
        permission-/approval-mode selector) override what the fork would
        otherwise inherit. Each is opt-in: a field omitted from the request
        keeps the inherited value (model/effort within the same provider
        family; launch args on a same-agent fork), while a field present
        wins — a clear alias (``"default"``) resets to the bound agent's
        default, and an explicit launch-args list also drops the source's
        copied permission-mode / codex-bypass labels so they can't shadow
        the freshly chosen mode.

        A sub-agent source is allowed, which is how a sub-agent is
        promoted to a session of its own: the fork is always a fresh
        top-level conversation (no parent, its own spawn-tree root, its
        own owner grant), so it appears in the sidebar and outlives the
        parent. The source keeps running under its parent untouched,
        and the fork does not adopt the source's own children.

        ``body.host_type: "managed"`` gives the fork its own
        server-provisioned sandbox instead of leaving it unbound for the
        caller to bind a host to. It schedules the same background launch
        a managed create does — this POST returns before the sandbox
        exists — and the sandbox is registered to the FORKING caller, not
        to the source session's owner. The fork's workspace is the
        repository named by ``body.workspace``, or the one the source
        recorded when that field is omitted. ``body.host_id`` names the
        fork's new sandbox host, as on a managed create.

        :param request: The incoming FastAPI request (for auth).
        :param source_id: Session/conversation identifier of the
            source session to fork, e.g. ``"conv_abc123"``.
        :param body: The validated :class:`SessionForkRequest`.
        :returns: A :class:`SessionResponse` describing the newly
            created fork (status ``"idle"``).
        :raises OmnigentError: 404 if *source_id* does not exist or
            ``body.agent_id`` names no agent; 403/404 if the caller
            lacks read access on the source, or on the session that
            owns a session-scoped ``body.agent_id``; 403 for a side chat
            unless the caller owns the source's root session; 400 if the source
            has no agent binding, ``body.up_to_response_id`` names
            no response in the source session, or a managed fork asks
            for a sandbox this server has not configured; 409 if
            ``body.host_id`` is already in use; 410 if the
            source's agent was removed or a required bundle copy finds
            its source missing.
        """
        fork = await _fork_session(request, source_id, body)
        assert fork is not None
        return fork

    async def _fork_session(
        request: Request,
        source_id: str,
        body: SessionForkRequest,
        *,
        before_item_id: str | None = None,
        keep_sandbox_labels: bool = False,
        copy_history: bool = True,
        continue_source: bool = False,
        continuation_identity_id: str | None = None,
        fork_id: str | None = None,
        validate_only: bool = False,
        copied_files: dict[str, str] | None = None,
        kept_title: str | None = None,
    ) -> SessionResponse | None:
        """Fork *source_id* as :func:`fork_session` documents.

        :param before_item_id: Internal cutoff for rewind and clear: copy only
            the items before this one, e.g. ``"msg_abc123"``.
        :param keep_sandbox_labels: Copy the source's managed-sandbox labels,
            for a fork that stays in the source's sandbox.
        :param copy_history: ``False`` copies none of the source's items or
            files, whatever it holds when the fork commits.
        :param continue_source: Create the fork on the source's host and
            workspace, with its routing switches, as a same-owner continuation;
            it gets no creation-default sharing nor owner grant (the caller sets
            its grants), is not announced here, and the response carries no
            items or permission.
        :param continuation_identity_id: Validated live identity to transfer to a continuation.
            Deleted identities leave the continuation detached, with approval provenance kept.
        :param fork_id: Id to create the fork under, e.g. so a caller can
            remove it by id even if this call fails part-way.
        :param validate_only: Run every check that could refuse the fork, then
            return ``None`` without creating anything.
        :param copied_files: Filled with each source file id and the id of the
            fork's copy, e.g. ``{"file_src": "file_fork"}``.
        :param kept_title: An already-stored title the fork keeps as is, in
            place of ``body.title``, which a caller writes and is size-limited;
            ``""`` leaves the fork untitled.
        """
        user_id = _get_user_id(request, auth_provider)
        access = await _require_access_and_level(
            user_id, source_id, LEVEL_READ, permission_store, conversation_store
        )
        source = access.conversation
        if source is None:
            source = await asyncio.to_thread(conversation_store.get_conversation, source_id)
            if source is None:
                raise OmnigentError(
                    f"Session not found: {source_id!r}",
                    code=ErrorCode.NOT_FOUND,
                )
        if body.side_chat and not await asyncio.to_thread(
            _is_session_owner,
            user_id,
            source,
            auth_provider=auth_provider,
            permission_store=permission_store,
        ):
            raise OmnigentError(
                "Only the session's owner can start a side chat", code=ErrorCode.FORBIDDEN
            )
        if source.agent_id is None:
            raise OmnigentError(
                "Source session has no agent binding — cannot fork.",
                code=ErrorCode.INVALID_INPUT,
            )
        sandbox_profile = await prepare_profile(
            request, body, user_id=user_id, inherited_session_id=source_id
        )
        if sandbox_profile is not None and body.host_type == "managed":
            body = body.model_copy(update={"sandbox_provider": sandbox_profile["provider"]})

        from omnigent.server.routes.sandbox_inference import (
            actual_harness,
            configured_snapshot,
            model_destination_catalog,
            model_destination_record,
            resolve_sandbox_catalog_and_snapshot,
            validate_saved_selection,
        )

        source_configured = configured_snapshot(source.inference_snapshot)
        from omnigent.server.routes._sessions.helpers import _load_agent_spec_for_session

        if source.inference_snapshot is not None:
            assert source.inference_snapshot is not None
            if source.inference_snapshot["owner_id"] != (user_id or RESERVED_USER_LOCAL):
                raise OmnigentError(
                    "This session's inference configuration belongs to another user. "
                    "Start a new session to use your own provider connection.",
                    code=ErrorCode.INVALID_INPUT,
                )

        # The fork keeps the source's agent unless the body names another, so
        # check the agent the fork would actually bind.
        reject_proactive_agent_id(body.agent_id if body.agent_id is not None else source.agent_id)
        source_agent = await asyncio.to_thread(agent_store.get, source.agent_id)
        target_agent_id = body.agent_id
        switching_agent = target_agent_id is not None and target_agent_id != source.agent_id
        if source_agent is None and not switching_agent:
            # The agent was removed: forking into another agent still works.
            raise agent_removed()

        # By default the fork uses the source's agent (same harness). When
        # ``body.agent_id`` names a different agent, the fork SWITCHES to it
        # (e.g. fork a Claude-SDK session into Claude Code). A target another
        # session uses is bindable if the caller can read that session.
        base_agent = source_agent
        if target_agent_id is not None and switching_agent:
            from omnigent.server.routes._session_create_validation import (
                validate_session_agent,
            )

            base_agent = await validate_session_agent(
                user_id=user_id,
                agent_id=target_agent_id,
                agent_store=agent_store,
                permission_store=permission_store,
                conversation_store=conversation_store,
            )
        assert base_agent is not None
        from omnigent.factory.role_launch import (
            require_role_labels,
            require_role_launch_flags,
            role_permission_args,
            role_relaunch_args,
            role_requires_approval,
        )

        approval_required = role_requires_approval(source.labels)
        role_target_spec = None
        if approval_required:
            require_role_launch_flags(body.terminal_launch_args)
            require_role_labels(source.labels)
            if body.codex_bypass_sandbox:
                raise OmnigentError(
                    "A Factory role's fork can't skip approval", code=ErrorCode.INVALID_INPUT
                )
            from omnigent.factory.agent_rules import require_cached_agent_keeps_approval
            from omnigent.runtime import get_agent_cache

            role_target_spec = await asyncio.to_thread(
                require_cached_agent_keeps_approval,
                agent_cache or get_agent_cache(),
                base_agent,
                "This role's fork",
                sub_agent_name=source.sub_agent_name if continue_source else None,
            )

        if source.inference_snapshot is not None and switching_agent:
            from omnigent.harness_aliases import canonicalize_harness
            from omnigent.inference_config import resolve_bound_provider
            from omnigent.runtime import get_agent_cache

            assert source.inference_snapshot is not None
            cache = agent_cache or get_agent_cache()
            try:
                target_spec = (
                    await asyncio.to_thread(
                        cache.load,
                        base_agent.id,
                        base_agent.bundle_location,
                        expand_env=base_agent.operator_authored,
                    )
                ).spec
            except (KeyError, AttributeError, ValueError, ImportError, OSError) as exc:
                raise OmnigentError(
                    "Cannot load the target agent to validate its saved inference configuration",
                    code=ErrorCode.INVALID_INPUT,
                ) from exc
            source_harness = source.inference_snapshot["harness"]
            target_harness = actual_harness(target_spec)
            same_harness = (
                source_harness == target_harness
                if source_harness.startswith("acp:") or target_harness.startswith("acp:")
                else canonicalize_harness(source_harness) == canonicalize_harness(target_harness)
            )
            if not same_harness:
                raise OmnigentError(
                    "A configured session can only fork into the same harness. "
                    "Start a new session to choose another harness and provider.",
                    code=ErrorCode.INVALID_INPUT,
                )
            bound_provider = resolve_bound_provider(
                source.inference_snapshot["runtime_config"],
                source_harness,
                target_spec.executor.auth,
            )
            if bound_provider is not None and target_spec.executor.profile:
                raise OmnigentError(
                    "The target agent's Databricks profile conflicts with the saved provider. "
                    "Start a new session to use that agent.",
                    code=ErrorCode.INVALID_INPUT,
                )

        # A continuation keeps running the source's effective harness, which a
        # per-session override or a native wrapper label can make native while
        # the agent declares otherwise.
        continuation_harness: str | None = None
        if continue_source:
            wrapped = native_coding_agent_for_wrapper_label(
                source.labels.get(_CLAUDE_NATIVE_WRAPPER_LABEL_KEY)
            )
            continuation_harness = (
                wrapped.harness
                if wrapped is not None
                else await asyncio.to_thread(
                    _resolve_harness, source, agent_store=agent_store, agent_cache=agent_cache
                )
            )
        # Cross-user forks copy the agent (bundle under the copy's id) so its owner
        # can never change code in the caller's sessions; same-user forks share it.
        # A fork by a caller without EDIT on the source gets a redacted copy, since
        # the bundle can carry its author's credentials.
        redacted_fork = (
            not switching_agent
            and permission_store is not None
            and not await asyncio.to_thread(
                check_session_access,
                user_id,
                source_id,
                LEVEL_EDIT,
                permission_store,
                conversation_store,
                conversation=source,
            )
        )
        needs_own_copy = redacted_fork or agent_needs_own_copy(base_agent, user_id)
        if needs_own_copy and artifact_store is None:
            raise OmnigentError("artifact store is not configured", code=ErrorCode.INTERNAL_ERROR)

        # A model id is provider-bound, so the source's model_override /
        # reasoning_effort only carry over when the switch stays in the same
        # provider family. A cross-family switch (or an undeterminable
        # family) resets them; same-agent forks always copy.
        copy_model_settings = True
        if switching_agent:
            copy_model_settings = source_agent is not None and await asyncio.to_thread(
                _same_provider_family, source_agent, base_agent
            )

        if role_target_spec is not None and copy_model_settings:
            from omnigent.factory.agent_rules import require_spec_keeps_approval

            require_spec_keeps_approval(
                role_target_spec, "This role's fork", harness_override=source.harness_override
            )

        # Explicit run-config overrides from the fork dialog. Each field is
        # opt-in: a field the client OMITS (not in model_fields_set) inherits
        # the source per the copy rules above; a field the client SENDS wins,
        # overriding the inheritance (a clear alias like "default" resets to
        # the bound agent's default). Validated before any row exists — the
        # persisted values reach a native CLI as --model / --effort argv at
        # terminal launch, so a bad value must never create an orphan fork.
        fields_set = body.model_fields_set
        model_override_set = "model_override" in fields_set
        effort_set = "reasoning_effort" in fields_set
        launch_args_set = "terminal_launch_args" in fields_set
        workspace_set = "workspace" in fields_set

        override_model: str | None = None
        clear_override_model = False
        new_model_selection = model_override_set or switching_agent
        keep_source_model = continue_source and not new_model_selection
        if model_override_set:
            raw_model = body.model_override
            if isinstance(raw_model, str) and raw_model.strip().lower() in EFFORT_CLEAR_VALUES:
                clear_override_model = True
            elif raw_model is not None:
                try:
                    override_model = validate_model_override(raw_model)
                except ValueError as exc:
                    raise OmnigentError(
                        f"invalid model_override: {exc}",
                        code=ErrorCode.INVALID_INPUT,
                    ) from exc
            else:
                # Explicit JSON null clears the override (matches the clear
                # aliases), so the fork falls back to the bound agent default.
                clear_override_model = True

        override_effort: str | None = None
        clear_override_effort = False
        if effort_set:
            raw_effort = body.reasoning_effort
            if raw_effort is None or raw_effort in EFFORT_CLEAR_VALUES:
                clear_override_effort = True
            else:
                try:
                    override_effort = validate_effort(
                        raw_effort, "fork", EFFORT_VALUES | {CODEX_PERSISTENT_EFFORT}
                    )
                except ValueError as exc:
                    raise OmnigentError(
                        f"invalid reasoning_effort: {exc}",
                        code=ErrorCode.INVALID_INPUT,
                    ) from exc

        override_launch_args: list[str] | None = None
        if launch_args_set:
            try:
                override_launch_args = _validate_terminal_launch_args(body.terminal_launch_args)
            except ValueError as exc:
                raise OmnigentError(
                    f"invalid terminal_launch_args: {exc}",
                    code=ErrorCode.INVALID_INPUT,
                ) from exc

        from dataclasses import replace

        target_conversation = (
            replace(source, agent_id=base_agent.id, harness_override=None, sub_agent_name=None)
            if switching_agent
            else source
        )
        target_native = await asyncio.to_thread(_native_coding_agent_for_agent, base_agent)
        target_harness = (
            target_native.harness
            if target_native is not None
            else await asyncio.to_thread(
                _resolve_harness,
                target_conversation,
                agent_store=agent_store,
                agent_cache=agent_cache,
            )
        )
        from omnigent.server.permission_tiers import (
            PERMISSION_LABEL_KEYS,
            TIER_HARNESSES,
            ConfirmedPermissionState,
            creation_permission_tier,
            is_acp_permission_harness,
            permission_tier_active,
            require_permission_protocol,
            source_permission_tier,
        )

        source_harness = await asyncio.to_thread(
            _resolve_harness, source, agent_store=agent_store, agent_cache=agent_cache
        )
        # The mapping rule applies to the FORK's own harness, and its own
        # label group records the outcome, so the clone never inherits the
        # source's rule as if it had chosen that model itself.
        fork_resolution: Any | None = None
        fork_inference_snapshot: dict[str, Any] | None = None
        fork_harness = await asyncio.to_thread(
            _resolve_harness,
            target_conversation,
            agent_store=agent_store,
            agent_cache=agent_cache,
            preserve_acp_namespace=True,
        )
        fork_host = (source.host_id if continue_source else body.host_id) or source.host_id
        fork_managed = body.host_type == "managed"

        async def _resolve_fork_model(selected: str | None) -> str | None:
            """Map one fork model pick once, refusing an unproven target."""
            nonlocal fork_resolution, fork_inference_snapshot
            if selected is None or not fork_harness:
                return selected
            prefs = getattr(request.app.state, "user_preferences_store", None)
            if prefs is None:
                return selected
            from omnigent.agent_controls import effective_controls
            from omnigent.server.model_resolution import resolution_context

            fork_owner = user_id or RESERVED_USER_LOCAL
            if continue_source:
                from omnigent.server.session_collab import collab_owner_for

                fork_owner = await asyncio.to_thread(
                    collab_owner_for, source, conversation_store, permission_store
                )
            context = await resolution_context(
                host=None if fork_managed else fork_host,
                owner=fork_owner,
                preferences=prefs,
                catalogs=None,
            )
            if (
                effective_controls(
                    fork_harness, context.controls, provider_groups=context.groups
                ).map_model(selected)
                == selected
            ):
                return selected
            if fork_managed and not source_configured:
                fork_spec = await asyncio.to_thread(
                    _load_agent_spec_for_session,
                    target_conversation,
                    agent_store,
                    base_agent,
                    agent_cache=agent_cache,
                )
                catalog, fork_inference_snapshot = await resolve_sandbox_catalog_and_snapshot(
                    request.app.state,
                    harness=fork_harness,
                    provider=body.sandbox_provider,
                    user_id=fork_owner,
                    spec=fork_spec,
                    auth=fork_spec.executor.auth if fork_spec is not None else None,
                )
            else:
                catalog = await model_destination_catalog(
                    request.app.state,
                    harness=fork_harness,
                    snapshot=source.inference_snapshot,
                    managed=fork_managed,
                    provider=body.sandbox_provider,
                    host=fork_host,
                    user_id=fork_owner,
                )
            if (record := model_destination_record(catalog)) is not None:
                context.records = {fork_harness: record}
            fork_resolution = context.resolve_required(fork_harness, selected, "fork")
            return fork_resolution.model

        if source_configured:
            selected_model = (
                (None if clear_override_model else override_model)
                if model_override_set
                else source.model_override
            )
            override_model = (
                selected_model if keep_source_model else await _resolve_fork_model(selected_model)
            )
            if fork_resolution is None:
                override_model = await validate_saved_selection(request, source, override_model)
            clear_override_model = False
            model_override_set = True
        elif model_override_set and not clear_override_model:
            # An explicit pick maps once for the fork's own harness; a mapped
            # target the destination cannot verify is refused by the resolver.
            override_model = await _resolve_fork_model(override_model)
            clear_override_model = False
        elif not model_override_set and not keep_source_model:
            candidate = (
                source.model_override
                if copy_model_settings
                else await asyncio.to_thread(
                    _resolve_llm_model,
                    target_conversation,
                    agent_store=agent_store,
                    agent_cache=agent_cache,
                    include_executor=True,
                )
            )
            mapped_model = await _resolve_fork_model(candidate)
            if fork_resolution is not None and fork_resolution.outcome == "mapped":
                override_model = mapped_model
                model_override_set = True

        effective_fork_effort = (
            None
            if clear_override_effort
            else (
                override_effort
                if effort_set
                else (source.reasoning_effort if copy_model_settings else None)
            )
        )
        if effective_fork_effort == CODEX_PERSISTENT_EFFORT:
            from omnigent.server.routes._session_create_validation import (
                validate_codex_persistent_effort,
            )

            effective_fork_model = (
                (None if clear_override_model else override_model)
                if model_override_set
                else (
                    source.model_override
                    if (keep_source_model or copy_model_settings)
                    else await asyncio.to_thread(
                        _resolve_llm_model,
                        target_conversation,
                        agent_store=agent_store,
                        agent_cache=agent_cache,
                        include_executor=True,
                    )
                )
            )
            await validate_codex_persistent_effort(
                effort=CODEX_PERSISTENT_EFFORT,
                harness=target_harness,
                model=effective_fork_model,
                host_id=None if fork_managed else fork_host,
                session_id=(
                    source.id
                    if (
                        target_harness == "codex-native"
                        and not fork_managed
                        and fork_host == source.host_id
                    )
                    else None
                ),
                request=request,
            )

        from omnigent.server.model_resolution import (
            LAUNCHED_MODEL_LABEL,
            _resolution_label_keys,
            resolution_labels,
        )
        from omnigent.usage.routes import LAUNCHED_ENDPOINT_LABEL

        fork_label_updates: dict[str, str] = {}
        drop_source_provenance = new_model_selection
        if fork_resolution is not None and fork_resolution.outcome == "mapped":
            drop_source_provenance = True
            fork_label_updates = resolution_labels(
                [
                    {
                        "setting": "fork",
                        "saved": fork_resolution.saved,
                        "model": fork_resolution.model,
                        "outcome": "mapped",
                        "host": "" if fork_managed else (fork_host or ""),
                    }
                ]
            )

        # Permission mode lives BOTH in launch args (``--permission-mode``) and
        # as a copied label — and the label wins when both are present. So when
        # the dialog picks explicit launch args, drop the source's mode-derived
        # labels from the fork; otherwise the copied label would shadow the
        # freshly chosen mode. Only on an explicit pick: an untouched picker
        # sends no launch args and the label carries over as before.
        from omnigent.server.quota_resume import ACTIVE_LABEL as QUOTA_RESUME_ACTIVE_LABEL
        from omnigent.server.quota_resume import LABEL as QUOTA_RESUME_LABEL

        dropped_label_keys_set: set[str] = {
            LAUNCHED_MODEL_LABEL,
            LAUNCHED_ENDPOINT_LABEL,
            ACP_SESSION_ID_LABEL_KEY,
            QUOTA_RESUME_LABEL,
            QUOTA_RESUME_ACTIVE_LABEL,
        }
        if drop_source_provenance:
            dropped_label_keys_set.update(_resolution_label_keys(source.labels))
        if launch_args_set:
            dropped_label_keys_set |= {
                _CLAUDE_NATIVE_PERMISSION_MODE_LABEL_KEY,
                _CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY,
            }
        # The claude-native permission-mode label is Claude-specific; on an
        # agent switch (which already drops the source's launch args) it would
        # otherwise ride along as stale metadata that could hydrate a wrong mode
        # in generic native-wrapper UI state. Drop it whenever the agent changes.
        if switching_agent:
            from omnigent.mcp_selection import MCP_SELECTION_PREFIX

            dropped_label_keys_set.add(_CLAUDE_NATIVE_PERMISSION_MODE_LABEL_KEY)
            dropped_label_keys_set.add(ACP_SESSION_MODE_LABEL_KEY)
            dropped_label_keys_set.add(ACP_SESSION_MODE_SELECTION_LABEL_KEY)
            dropped_label_keys_set.add("omnigent:agent-template-id")
            # A joint session's frozen member roster belongs to the source
            # agent; on an agent switch the fork must not inherit it (the
            # retired in-place switch dropped the same keys).
            dropped_label_keys_set |= {
                key for key in (source.labels or {}) if key.startswith(MEMBER_LABEL_PREFIX)
            }
            dropped_label_keys_set.update(
                key for key in source.labels if key.startswith(MCP_SELECTION_PREFIX)
            )
        # An independent fork takes its browser-tool labels from the forking
        # app's request; a continuation of the source (a clear) keeps them.
        from omnigent.tools.browser_agent_tools import (
            BROWSER_AGENT_TOOLS_CREATION_LABEL_KEYS,
            browser_agent_tools_creation_labels,
        )

        if not continue_source:
            dropped_label_keys_set |= (
                BROWSER_AGENT_TOOLS_CREATION_LABEL_KEYS & source.labels.keys()
            )
        dropped_label_keys: frozenset[str] = frozenset(dropped_label_keys_set)

        # DANGEROUS codex full-bypass. The source's bypass label is always
        # dropped above (instance-scoped), so a bypass-armed source never
        # silently re-arms its clone. The ONLY way a fork enables bypass is an
        # explicit, banner-gated opt-in from the dialog — and only when the
        # bound target is actually codex-native (the label is inert elsewhere,
        # so refuse to stamp it on a non-Codex fork). Stamped via extra_labels,
        # which the store applies AFTER the drop so the opt-in wins.
        # Internal forks (TUI /fork, codex bypass) keep the source's surface.
        extra_labels: dict[str, str] = {
            CLIENT_SURFACE_LABEL_KEY: resolve_session_surface(
                request.headers, source_labels=source.labels
            ),
            **fork_label_updates,
        }
        if switching_agent:
            from omnigent.server.session_mcp_selection import select_default_mcp_for_agent

            selection = await select_default_mcp_for_agent(
                getattr(request.app.state, "mcp_registry", None), base_agent, agent_cache, user_id
            )
            selection = selection.for_runtime(
                host_id=source.host_id if continue_source else body.host_id,
                runner_id=source.runner_id if body.side_chat else None,
                host_registry=getattr(request.app.state, "host_registry", None),
                tunnel_registry=getattr(request.app.state, "tunnel_registry", None),
            )
            extra_labels.update(selection.labels)
        # As on a create (applied after the drop above); a continuation keeps the source's.
        if not continue_source:
            extra_labels.update(browser_agent_tools_creation_labels(request.headers))
        if body.codex_bypass_sandbox:
            target_native = await asyncio.to_thread(_native_coding_agent_for_agent, base_agent)
            if target_native is None or target_native.harness != "codex-native":
                raise OmnigentError(
                    "codex_bypass_sandbox is only valid for a codex-native fork target",
                    code=ErrorCode.INVALID_INPUT,
                )
            extra_labels[_CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY] = "1"
        # The dialog's Claude mode pick becomes the fork's recorded mode, so a
        # later bind to another host, which keeps only that mode, keeps the pick.
        if (
            override_launch_args is not None
            and len(override_launch_args) == 2
            and override_launch_args[0] == "--permission-mode"
            and override_launch_args[1] in _CLAUDE_NATIVE_PERMISSION_MODES
        ):
            extra_labels[_CLAUDE_NATIVE_PERMISSION_MODE_LABEL_KEY] = override_launch_args[1]

        source_managed = permission_tier_active(source_harness, source.labels)
        target_acp = is_acp_permission_harness(target_harness)
        target_managed = target_harness in TIER_HARNESSES or (
            target_acp
            and (
                target_harness == "ag-acp"
                or body.permission_tier is not None
                or (is_acp_permission_harness(source_harness) and source_managed)
            )
        )
        target_agy = target_harness == "antigravity-native"
        if body.permission_tier is not None and not (target_managed or target_agy):
            raise OmnigentError(
                "The target harness does not support permission tiers",
                code=ErrorCode.INVALID_INPUT,
            )
        fork_controls_doc: dict[str, Any] | None = None
        prefs_for_fork = getattr(request.app.state, "user_preferences_store", None)
        if prefs_for_fork is not None:
            fork_controls_doc, _ = await asyncio.to_thread(
                prefs_for_fork.read_agent_controls,
                user_id or RESERVED_USER_LOCAL,
            )
        if body.permission_mode is not None:
            from omnigent.server.routes._session_create_validation import (
                cached_acp_permission_options,
                require_acp_permission_mode,
            )
            from omnigent.session_default_modes import apply_mode, valid_mode

            if target_harness == "acp":
                from omnigent.server.routes._sessions.orchestration import _create_resolved_harness

                target_harness = await asyncio.to_thread(
                    _create_resolved_harness,
                    base_agent,
                    None if switching_agent else source.harness_override,
                    agent_cache,
                )
            permission_host_id = await asyncio.to_thread(
                effective_host_id, conversation_store, source
            )
            acp_options = await cached_acp_permission_options(
                request, permission_host_id, target_harness
            )
            if target_harness is not None and is_acp_permission_harness(target_harness):
                require_acp_permission_mode(
                    body.permission_mode, acp_options, target_harness, permission_host_id
                )
            if not valid_mode(
                body.permission_mode,
                target_harness,
                "permission",
                "create",
                acp_options,
                controls_doc=fork_controls_doc,
            ):
                raise OmnigentError(
                    "Unsupported fork permission mode", code=ErrorCode.INVALID_INPUT
                )
            application = apply_mode(
                target_harness,
                "permission",
                body.permission_mode,
                acp_options=acp_options,
                controls_doc=fork_controls_doc,
            )
            if application.tier is not None:
                raise OmnigentError(
                    "Use permission_tier for tiered forks", code=ErrorCode.INVALID_INPUT
                )
            extra_labels.update(application.labels)
            if application.args or target_harness in {
                "claude-native",
                "codex-native",
                "cursor-native",
                "devin-native",
            }:
                override_launch_args = _validate_terminal_launch_args(
                    [*(override_launch_args or []), *application.args]
                )
                launch_args_set = True
                dropped_label_keys_set.update(
                    {
                        _CLAUDE_NATIVE_PERMISSION_MODE_LABEL_KEY,
                        _CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY,
                    }
                )
        dropped_label_keys_set.update(PERMISSION_LABEL_KEYS)
        tier = None
        fork_tier_app: Any | None = None
        if target_managed or target_agy:
            assert target_harness is not None
            raw_fork_tier = body.permission_tier
            if raw_fork_tier is not None and target_harness in (
                TIER_HARNESSES | {"antigravity-native"}
            ):
                from omnigent.agent_controls import effective_controls as _fork_eff_controls
                from omnigent.session_default_modes import apply_mode as _fork_apply_mode

                fork_entry = _fork_eff_controls(target_harness, fork_controls_doc).entry_for(
                    raw_fork_tier
                )
                if fork_entry is not None:
                    fork_tier_app = _fork_apply_mode(
                        target_harness,
                        "permission",
                        fork_entry.id,
                        context="create",
                        controls_doc=fork_controls_doc,
                    )
                    if fork_tier_app.tier is not None:
                        raw_fork_tier = fork_tier_app.tier
            tier = creation_permission_tier(
                harness=target_harness,
                explicit=raw_fork_tier,
                inherited=source_permission_tier(
                    source_harness, source.labels, source.terminal_launch_args or []
                ),
            )
            if target_managed:
                extra_labels.update(
                    ConfirmedPermissionState(tier, 1, "ready").labels(target_harness)
                )
            if fork_tier_app is not None:
                for label_key, label_val in fork_tier_app.labels.items():
                    if label_key not in extra_labels or target_agy:
                        extra_labels[label_key] = label_val
        if target_harness == "antigravity-native":
            assert tier is not None
            inherited_args = (
                override_launch_args
                if launch_args_set
                else source.terminal_launch_args
                if not switching_agent
                else None
            )
            override_launch_args = _stamp_antigravity_permission_tier(
                extra_labels, inherited_args, tier=tier
            )
            launch_args_set = True
        elif source_harness == "antigravity-native" and not launch_args_set:
            override_launch_args = [
                arg
                for arg in (source.terminal_launch_args or [])
                if arg != "--dangerously-skip-permissions"
            ]
            launch_args_set = True
        dropped_label_keys: frozenset[str] = frozenset(dropped_label_keys_set)
        # A continuation is a new session, so it can't reuse the explicit Claude
        # ``--session-id`` its source launched with, nor replay a legacy startup
        # prompt the source already ran; the other launch args carry over.
        if continue_source and not launch_args_set and source.terminal_launch_args:
            fresh_launch_args = without_claude_session_id_arg(source.terminal_launch_args)
            legacy_prompt = claude_legacy_launch_prompt(fresh_launch_args)
            if legacy_prompt is not None and await asyncio.to_thread(
                _user_prompt_in_history, source.id, legacy_prompt
            ):
                fresh_launch_args = fresh_launch_args[1:]
            if fresh_launch_args != source.terminal_launch_args:
                override_launch_args, launch_args_set = fresh_launch_args, True

        if approval_required:
            from omnigent.stores.conversation_store import ROLE_APPROVAL_REQUIRED_LABEL_KEY

            effective_target = dataclasses.replace(
                source,
                agent_id=base_agent.id,
                sub_agent_name=source.sub_agent_name if continue_source else None,
                harness_override=source.harness_override if copy_model_settings else None,
            )
            harness = continuation_harness or await asyncio.to_thread(
                _resolve_harness,
                effective_target,
                agent_store=agent_store,
                agent_cache=agent_cache,
            )
            if switching_agent:
                assert role_target_spec is not None
                override_launch_args = role_permission_args(
                    harness, role_target_spec.executor.config.get("permission_mode")
                )
            else:
                override_launch_args = role_relaunch_args(
                    harness or "", source.labels, source.terminal_launch_args
                )
                mode = source.labels.get(_CLAUDE_NATIVE_PERMISSION_MODE_LABEL_KEY)
                if harness == "claude-native" and mode is not None:
                    override_launch_args = role_permission_args(harness, mode)
            launch_args_set = True
            extra_labels[ROLE_APPROVAL_REQUIRED_LABEL_KEY] = "1"
            if continue_source and continuation_identity_id is not None:
                extra_labels[PROJECT_IDENTITY_LABEL_KEY] = continuation_identity_id
                extra_labels[PROJECT_IDENTITY_PENDING_LABEL_KEY] = "1"

        # Side chats use the source for shared-runner routing and stay hidden
        # from the sidebar while appearing in the Workspace rail.
        if body.side_chat:
            extra_labels[SIDE_CHAT_LABEL_KEY] = "1"
            extra_labels[SIDE_CHAT_SOURCE_LABEL_KEY] = source_id

        # A managed fork's chosen sandbox host id is born with the row, as on a
        # create: the caller routes the fork by it until its host binds, so no
        # read of the row may miss it. The source's own id was dropped above.
        if body.host_type == "managed" and body.host_id is not None:
            from omnigent.server.managed_hosts import REQUESTED_HOST_ID_LABEL_KEY

            extra_labels[REQUESTED_HOST_ID_LABEL_KEY] = body.host_id
        # A fork staying in the source's sandbox keeps what its relaunch
        # re-clones (repositories) and how its host routes.
        if keep_sandbox_labels:
            from omnigent.server.managed_hosts import MANAGED_SANDBOX_LABEL_NAMESPACE

            extra_labels.update(
                (key, value)
                for key, value in source.labels.items()
                if key.startswith(MANAGED_SANDBOX_LABEL_NAMESPACE)
            )

        # When the fork binds a NATIVE target, the native CLI won't replay
        # the copied Omnigent transcript on its own — mark the fork so the
        # runner carries history into the native harness. Same-family: clone
        # the source's native transcript when present, else rebuild from the
        # copied Omnigent items. Cross-family: the source's native transcript
        # is the wrong format, so ALWAYS rebuild from the copied Omnigent
        # items (the converters consume Omnigent's normalized item shape, so
        # the source harness doesn't matter). SDK targets replay the
        # transcript as context regardless, so the marker is inert for them.
        # claude/codex/pi native rebuild the transcript (each rebuilds its
        # resumable session file from the copied items, so all three sit in
        # _FORK_HISTORY_NATIVE_HARNESSES); cursor native instead replays prior
        # turns as a text preamble (its conversation is server-backed, so a
        # local store can't be seeded — fork-only, see
        # _agent_carries_cursor_fork_history). The single FORK_CARRY_HISTORY
        # label drives both; the runner branches on harness.
        target_is_cursor = await asyncio.to_thread(_agent_carries_cursor_fork_history, base_agent)
        target_forks_opencode = await asyncio.to_thread(
            _agent_forks_opencode_native_session, base_agent
        )
        carry_history_into_native = target_is_cursor or await asyncio.to_thread(
            _agent_carries_native_fork_history, base_agent
        )
        if continue_source and not carry_history_into_native:
            carry_history_into_native = continuation_harness in _FORK_HISTORY_NATIVE_HARNESSES
        # The source's native session id is only resumable by a target in the
        # SAME provider family — a Claude target can't clone a Codex rollout.
        # Cross-family, the store must skip the fork-source directive so the
        # runner takes the rebuild path instead of a doomed clone attempt
        # (a failed clone launches fresh, losing history). cursor never clones a
        # native session (server-backed; it carries history via the preamble),
        # so it skips the source directive; opencode keeps it to fork the
        # source session natively. A managed fork gets its OWN fresh sandbox,
        # whose filesystem has no copy of the source's local native rollout,
        # so the clone is likewise doomed — skip the directive so the runner
        # rebuilds from the copied Omnigent items instead.
        resume_source_native_session = (
            (not switching_agent or copy_model_settings)
            and (not target_is_cursor or target_forks_opencode)
            and body.host_type != "managed"
        )

        # On an agent switch, recompute the Web UI presentation labels for
        # the TARGET harness so the clone isn't left in the source's UI mode
        # (e.g. a claude-native source's terminal-first labels would put an
        # SDK clone in terminal mode with a stale interactive terminal).
        # A sub-agent source needs the same recompute even without a switch:
        # its wrapper label marks it as a child with no terminal of its own
        # (the parent owns the tmux pane), which would strand the top-level
        # fork in a child's UI mode. A same-agent fork of a top-level source
        # leaves the copied labels untouched (None).
        presentation_labels = (
            await asyncio.to_thread(_presentation_labels_for_agent, base_agent)
            if switching_agent or source.kind == "sub_agent"
            else None
        )

        # Keep the fork filed in the source's first-class project, but route
        # that inherited (not caller-requested) decision through the same
        # ownership/default chokepoint as a direct create. Forks do not inherit
        # workspace or worktree settings, so explicit nulls preserve those fork
        # semantics. A shared source's foreign project retains the historical
        # terminal behavior: silently leave the fork unfiled.
        fork_project_id = None
        from omnigent.server.routes._session_create_validation import (
            resolve_project_session_create,
        )

        source_project_id = source.project_id
        if agent_scope_enabled(request):
            source_project_id = await asyncio.to_thread(
                request.app.state.agent_session_scope.project_for_create,
                request,
                source.id,
                None,
                False,
            )

        fork_create_body = (
            ProjectSessionCreateRequest(
                project_id=source_project_id,
                agent_id=base_agent.id,
                workspace=None,
                git=None,
            )
            if source_project_id is not None
            else SessionCreateRequest(
                agent_id=base_agent.id,
                workspace=None,
                git=None,
            )
        )

        try:
            fork_resolution = await resolve_project_session_create(
                body=fork_create_body,
                user_id=user_id,
                project_store=project_store,
            )
        except OmnigentError as exc:
            if (
                agent_scope_enabled(request)
                or source.project_id is None
                or exc.code
                not in (
                    ErrorCode.NOT_FOUND,
                    ErrorCode.PROJECT_ARCHIVED,
                )
            ):
                raise
        else:
            fork_project_id = fork_resolution.project_id

        # The deep-copied items reference the source's session-scoped file
        # resources by raw file_id (attachment blocks are persisted
        # pre-resolution), but a fork owns none of those rows — its own file
        # endpoints would 404, so the web transcript shows broken
        # attachments and a native transcript rebuild receives the file_id
        # unresolved. Pre-allocate a fork-owned id per source file; the store
        # rewrites the copied items to those ids, and a fork-owned row per id
        # is created right after the fork commits. Each row points at the
        # SOURCE's blob (blob_key), so the fork shares the bytes and copies
        # nothing — reference-counted deletion keeps that blob alive until
        # every referencing row is gone.
        #
        # This is pure metadata: we deliberately do NOT probe the artifact
        # store for each blob (an S3 HEAD / Volumes stat per file is real
        # per-fork latency). A file whose blob happens to be gone yields a
        # fork row that 404s on read — exactly how the source itself already
        # degrades — so a probe would only trade latency for the same outcome.
        fork_file_id_map: dict[str, str] = {}
        fork_source_files: list[StoredFile] = []
        if copy_history and file_store is not None and artifact_store is not None:
            files_after: str | None = None
            while True:
                files_page = await asyncio.to_thread(
                    file_store.list,
                    source_id,
                    limit=1000,
                    after=files_after,
                    order="asc",
                )
                for stored_file in files_page.data:
                    fork_source_files.append(stored_file)
                    fork_file_id_map[stored_file.id] = generate_file_id()
                if not files_page.has_more or not files_page.data:
                    break
                files_after = files_page.last_id
            if copied_files is not None:
                copied_files.update(fork_file_id_map)

            from omnigent.inner.native_attachments import is_by_path

            filesystem_sources = [
                stored
                for stored in fork_source_files
                if is_by_path(stored.filename, stored.source_metadata)
            ]
            if filesystem_sources:
                await asyncio.to_thread(
                    _enforce_filesystem_attachment_policy,
                    [stored.filename or "" for stored in filesystem_sources],
                    session_id=None,
                    file_store=file_store,
                    sizes=[stored.bytes for stored in filesystem_sources],
                )

        if body.host_id is not None:
            await _check_requested_host_id(request, body.host_id, user_id)

        if switching_agent and fork_project_id is not None and project_store is not None:
            fork_project = await asyncio.to_thread(
                project_store.get, fork_project_id, user_id=user_id
            )
            if fork_project is not None:
                from omnigent.native.native_coding_agents import public_agent_name
                from omnigent.project_agent_blocks import assert_agent_allowed

                fork_host_id = (
                    effective_host_id(conversation_store, source) if body.side_chat else None
                )
                fork_host_store = getattr(request.app.state, "host_store", None)
                fork_host_row = (
                    await asyncio.to_thread(fork_host_store.get_host, fork_host_id)
                    if fork_host_id is not None and fork_host_store is not None
                    else None
                )
                assert_agent_allowed(
                    project=fork_project,
                    host_id=fork_host_id,
                    agent_id=base_agent.id,
                    agent_label=public_agent_name(base_agent.name) or base_agent.name,
                    host_label=(
                        fork_host_row.name
                        if fork_host_row is not None and fork_host_row.name
                        else fork_host_id
                    ),
                )

        if validate_only:
            return None
        # Copied last, after every validation above; the copy row itself is
        # inserted inside fork_conversation's transaction.
        fork_agent_id = base_agent.id
        clone_location: str | None = None
        if needs_own_copy:
            assert artifact_store is not None
            fork_agent_id = generate_agent_id()
            clone_location = await asyncio.to_thread(
                copy_agent_bundle,
                artifact_store,
                base_agent.bundle_location,
                fork_agent_id,
                redacted_name=base_agent.name if redacted_fork else None,
                operator_authored=base_agent.operator_authored,
            )

        async def drop_unused_copy() -> None:
            if clone_location is not None and artifact_store is not None:
                await asyncio.to_thread(
                    _delete_stored_session_bundle_after_failure, artifact_store, clone_location
                )

        from omnigent.project_agent_blocks import FORK_SAME_AGENT_LABEL_KEY

        fork_extra_labels = (
            {**(extra_labels or {}), FORK_SAME_AGENT_LABEL_KEY: "1"}
            if not switching_agent
            else dict(extra_labels or {})
        )
        if effort_set and not clear_override_effort and override_effort is not None:
            fork_extra_labels = {**fork_extra_labels, EFFORT_SOURCE_LABEL_KEY: "explicit"}
        elif not effort_set and copy_model_settings and source.reasoning_effort is not None:
            fork_extra_labels = {**fork_extra_labels, EFFORT_SOURCE_LABEL_KEY: "inherited"}
        fork_dropped_label_keys = (
            {*(dropped_label_keys or ()), FORK_SAME_AGENT_LABEL_KEY}
            if switching_agent
            else set(dropped_label_keys or ())
        )
        if clear_override_effort:
            fork_dropped_label_keys = {*fork_dropped_label_keys, EFFORT_SOURCE_LABEL_KEY}
        fork_extra_labels = fork_extra_labels or None

        fork_conversation = conversation_store.fork_conversation
        if fork_inference_snapshot is not None:
            fork_conversation = partial(
                fork_conversation, inference_snapshot=fork_inference_snapshot
            )
        try:
            new_conv = await asyncio.to_thread(
                fork_conversation,
                source_id,
                project_admission="inherit",
                title=body.title if kept_title is None else kept_title,
                agent_id=fork_agent_id,
                cloned_agent_name=base_agent.name if clone_location else None,
                cloned_agent_bundle_location=clone_location,
                cloned_agent_description=base_agent.description if clone_location else None,
                copy_model_settings=copy_model_settings,
                # Explicit run-config picks from the fork dialog. Each rides a
                # (value, set-flag) pair so the store can tell "override to
                # None / clear" from "not chosen — inherit". When unset, the
                # store falls back to copy_model_settings / copy_terminal_launch_args.
                override_model_override=None if clear_override_model else override_model,
                override_model_override_set=model_override_set,
                override_reasoning_effort=None if clear_override_effort else override_effort,
                override_reasoning_effort_set=effort_set,
                override_terminal_launch_args=override_launch_args,
                override_terminal_launch_args_set=launch_args_set,
                dropped_label_keys=frozenset(fork_dropped_label_keys),
                extra_labels=fork_extra_labels,
                # Launch flags are CLI-specific. On an agent switch the fork may
                # bind a different CLI (e.g. claude-code → pi), whose flag set
                # differs — Claude Code's ``--permission-mode`` makes pi exit at
                # launch (unknown option → ``required_terminal_exited``). Only
                # carry the source's launch args on a same-agent fork. An
                # explicit override above supersedes this.
                copy_terminal_launch_args=not switching_agent,
                carry_history_into_native=carry_history_into_native,
                resume_source_native_session=resume_source_native_session,
                presentation_labels=presentation_labels,
                up_to_response_id=body.up_to_response_id,
                before_item_id=before_item_id,
                copy_items=copy_history,
                continue_source=continue_source,
                conversation_id=fork_id,
                project_id=fork_project_id,
                file_id_map=fork_file_id_map,
                created_by=user_id,
                side_chat_parent_id=source.id if body.side_chat else None,
            )
        except LookupError as exc:
            await drop_unused_copy()
            raise OmnigentError(
                f"Session not found: {source_id!r}",
                code=ErrorCode.NOT_FOUND,
            ) from exc
        except ValueError as exc:
            await drop_unused_copy()
            # Store raises ValueError when up_to_response_id names no
            # response in the source conversation (stale client state).
            raise OmnigentError(
                str(exc),
                code=ErrorCode.INVALID_INPUT,
            ) from exc
        except Exception:
            await drop_unused_copy()
            raise

        try:
            await record_profile(request, new_conv.id, sandbox_profile, conversation_store)
        except Exception:
            if clone_location is not None:
                await _delete_unreturned_agent_copy(new_conv.id, fork_agent_id, clone_location)
            raise

        # Create the fork-owned rows the rewritten items now reference —
        # before the fork is announced or returned, so no reader sees the ids
        # dangling. Each row points at the SOURCE's blob (blob_key), so no
        # bytes move: the fork shares the source's artifact and both sessions
        # resolve the same content independently, and the source's
        # source_metadata (e.g. an image's pre-downscale dimensions) is
        # carried so the fork's copy is not left less descriptive than the
        # original. Row creation is best-effort and touches no artifact store:
        # a failed create is logged and skipped — nothing to roll back since
        # no blob was written — so forking never fails on a deleted file, and
        # a source file whose blob is already gone just yields a row that
        # 404s on read, exactly as the source already does.
        #
        # Accepted residual race (not closed here): a source-file/session
        # delete that runs fully concurrently with this fork can pass its
        # own orphan check before the row below is inserted, then delete the
        # shared blob after the fork completes, 404-ing the fork's attachment.
        # Forking a session while deleting its attachments is unlikely enough
        # that we accept it rather than add cross-operation locking or
        # deferred blob GC; the copy-bytes alternative is the fallback if it
        # ever proves to matter.
        if file_store is not None and artifact_store is not None:
            for stored_file in fork_source_files:
                copied_file_id = fork_file_id_map[stored_file.id]
                try:
                    await asyncio.to_thread(
                        file_store.create,
                        filename=stored_file.filename,
                        bytes=stored_file.bytes,
                        content_type=stored_file.content_type,
                        session_id=new_conv.id,
                        file_id=copied_file_id,
                        blob_key=stored_file.blob_key or stored_file.id,
                        source_metadata=stored_file.source_metadata,
                    )
                except Exception:
                    _logger.warning(
                        "failed to create fork file row %s in fork %s of session %s",
                        copied_file_id,
                        new_conv.id,
                        source_id,
                        exc_info=True,
                    )

        # Grant ownership BEFORE scheduling the managed launch, mirroring
        # both create paths: a managed-guard failure (misconfigured server,
        # unconfigured provider) must not leave the just-forked session
        # unowned and thus invisible to the caller.
        if permission_store is not None and user_id is not None and not continue_source:
            await asyncio.to_thread(permission_store.ensure_user, user_id)
            await asyncio.to_thread(permission_store.grant, user_id, new_conv.id, LEVEL_OWNER)
        if not continue_source:
            session_live_state.note_liveness_edge(new_conv.id)
        from omnigent.server.managed_hosts import read_managed_repo_workspaces

        # Provision in the background with the caller's credentials. Use explicit
        # workspaces, else workspace, else every repository recorded on the source.
        try:
            if body.host_type == "managed":
                if "workspaces" in fields_set:
                    fork_workspaces = list(body.workspaces or [])
                elif workspace_set:
                    fork_workspaces = [body.workspace] if body.workspace is not None else []
                else:
                    fork_workspaces = read_managed_repo_workspaces(source.labels)
                await _schedule_managed_launch(
                    request,
                    session_id=new_conv.id,
                    agent_id=new_conv.agent_id,
                    user_id=user_id,
                    sandbox_provider=body.sandbox_provider,
                    workspaces=fork_workspaces,
                    requested_host_id=body.host_id,
                )
        finally:
            # Push the forked session to this user's other open tabs — but NOT a
            # side chat: it surfaces only as a Workspace-rail tab, never a sidebar
            # row, so announcing it would leak it into every open sidebar (the
            # real-time path bypasses the list-endpoint's side-chat filter).
            # Pushed once its managed labels are written, as on a create.
            # A continuation is announced once placed, with the source's sharing.
            if not body.side_chat and not continue_source:
                _announce_session_added(user_id, new_conv.id)
        # Default-public grant only after the managed launch was accepted (see
        # the create paths). A side chat is a private scratch fork of the
        # caller's own view; a continuation takes its source's sharing instead.
        if user_id is not None and not body.side_chat and not continue_source:
            await _grant_default_public(
                request.app.state,
                permission_store,
                new_conv.id,
                managed=body.host_type == "managed",
                workspace=new_conv.workspace,
                host_id=new_conv.host_id,
            )

        if (
            not body.side_chat
            and not continue_source
            and getattr(request.app.state, "attention_hub", None) is not None
        ):
            from omnigent.server.attention.star import maybe_enqueue_star_list_for_app

            await asyncio.to_thread(
                maybe_enqueue_star_list_for_app, request.app.state, new_conv, owner_id=user_id
            )
        # Bound the response like the GET-session snapshot: newest item page,
        # chronological. Clients navigate by the fork's id and hydrate the
        # transcript via the paged items endpoint, so returning the whole
        # copied history only made the user-blocked response scale with
        # source size.
        if continue_source:
            # The continuation reads only the new session's metadata.
            return _build_session_response(new_conv, [], "idle", agent_name=base_agent.name)
        fork_items = await asyncio.to_thread(
            conversation_store.list_items,
            new_conv.id,
            limit=100,
            order="desc",
        )
        level = await _get_permission_level(user_id, new_conv.id, permission_store)
        response = await asyncio.to_thread(
            _build_session_response,
            new_conv,
            list(reversed(fork_items.data)),
            "idle",
            permission_level=level,
            last_task_error=None,
            agent_name=base_agent.name,
        )
        response.side_chat_allowed = await side_chat_allowed(user_id, new_conv.id, new_conv)
        return response

    # ── POST /sessions/{source_id}/continue ─────────────────────

    @router.post(
        "/sessions/{source_id}/continue",
        status_code=201,
        # response_model=None keeps FastAPI from re-validating/serializing
        # the handler's SessionResponse; responses= still advertises the
        # body schema to docs/SDK tooling.
        response_model=None,
        responses={201: {"model": SessionResponse}},
    )
    async def continue_session(
        request: Request,
        source_id: str,
    ) -> SessionResponse:
        """
        Start a fresh session continuing an archived one.

        The caller needs ``LEVEL_EDIT`` on the archived session, and an
        unarchived session is refused (409). The new session is top-level
        with no history: same host, same launch directory (the archived
        session's worktree when it had one, else its workspace — validated
        against the host exactly like session create), same project, and
        the same run configuration — model / reasoning-effort / harness /
        cost-control / sub-agent-routing overrides, ``terminal_launch_args``
        (a native session's permission mode lives there), the presentation
        labels the bound agent's harness stamps (``omnigent.wrapper`` and
        ``omnigent.ui``, re-derived like create and fork), the run-config
        labels on an allowlist (claude-native / claude-sdk permission mode,
        codex-sdk approval mode, the auto-harness pick, the agent-template
        id, the joint-agent member snapshot), and the archived session's
        inference snapshot when it belongs to the caller.
        The archived session's agent carries over either way: a template
        agent is bound by id, while a session-scoped agent is cloned into a
        fresh session-scoped row from the same bundle. The raw
        session-scoped id is never bound, because that row belongs to the
        archived session — switching the new session's agent would delete
        it.

        Idempotent: the archived session records
        ``omnigent.continued_to=<new id>``, and a repeat call returns that
        session while it still exists, is not archived and the caller may
        edit it; otherwise a new session is created and the pointer moves.

        :param request: The incoming FastAPI request (for auth).
        :param source_id: The archived session to continue, e.g.
            ``"conv_abc123"``.
        :returns: A :class:`SessionResponse` describing the new session.
        :raises OmnigentError: 404 if the source session (or its agent)
            does not exist; 403/404 if the caller lacks edit access;
            409 if the source is not archived; 400 if the source has no
            agent binding or its inference snapshot belongs to another
            user; the create path's workspace error (e.g. a missing
            directory or offline host) when the workspace cannot be
            validated.
        """
        user_id = _get_user_id(request, auth_provider)
        access = await _require_access_and_level(
            user_id, source_id, LEVEL_EDIT, permission_store, conversation_store
        )
        source = access.conversation
        if source is None:
            source = await asyncio.to_thread(conversation_store.get_conversation, source_id)
            if source is None:
                raise OmnigentError(
                    f"Session not found: {source_id!r}",
                    code=ErrorCode.NOT_FOUND,
                )
        if not source.archived:
            raise OmnigentError(
                "Only an archived session can be continued.",
                code=ErrorCode.CONFLICT,
            )
        if source.agent_id is None:
            raise OmnigentError(
                "Source session has no agent binding — cannot continue.",
                code=ErrorCode.INVALID_INPUT,
            )

        # A repeat call returns the pointed-to session only while it
        # exists, is unarchived, and the caller may edit it: the pointer
        # is a hint, not a grant, so a refusal mints a fresh successor.
        continued_to = source.labels.get(CONTINUED_TO_LABEL_KEY)
        if continued_to:
            existing = await asyncio.to_thread(conversation_store.get_conversation, continued_to)
            if existing is not None and not existing.archived:
                try:
                    reuse = await _require_access_and_level(
                        user_id, existing.id, LEVEL_EDIT, permission_store, conversation_store
                    )
                except OmnigentError:
                    reuse = None
                if reuse is not None:
                    return await _get_session_snapshot(
                        conversation_store,
                        existing.id,
                        reuse.level,
                        agent_store=agent_store,
                        agent_cache=agent_cache,
                        conversation=existing,
                        liveness_lookup=liveness_lookup,
                        include_items=False,
                        request=request,
                        allow_host_fill=False,
                    )

        source_agent = await asyncio.to_thread(agent_store.get, source.agent_id)
        if source_agent is None:
            raise OmnigentError(
                f"Source agent not found: {source.agent_id!r}",
                code=ErrorCode.NOT_FOUND,
            )

        # A saved inference configuration names the user whose provider
        # credentials it carries, so only that user may continue with it —
        # the same rule and error as fork.
        if source.inference_snapshot is not None:
            from omnigent.server.auth import RESERVED_USER_LOCAL

            if source.inference_snapshot["owner_id"] != (user_id or RESERVED_USER_LOCAL):
                raise OmnigentError(
                    "This session's inference configuration belongs to another user. "
                    "Start a new session to use your own provider connection.",
                    code=ErrorCode.INVALID_INPUT,
                )

        # Only run-config labels carry over: the permission / approval modes,
        # the auto-harness pick, the template id and the member snapshot.
        # Instance-scoped, archive, pin, artifact-key, continued_to,
        # codex-bypass, fork-source and side-chat labels stay behind, so a
        # continuation never re-arms a bypass and owns none of the archived
        # session's secret or placement state.
        from omnigent.runner.subagent_routing import AUTO_HARNESS_LABEL_KEY

        continued_labels = {
            key: value
            for key, value in source.labels.items()
            if key
            in (
                _CLAUDE_NATIVE_PERMISSION_MODE_LABEL_KEY,
                CLAUDE_SDK_PERMISSION_MODE_LABEL_KEY,
                CODEX_SDK_APPROVAL_MODE_LABEL_KEY,
                ACP_SESSION_MODE_LABEL_KEY,
                ACP_SESSION_MODE_SELECTION_LABEL_KEY,
                AUTO_HARNESS_LABEL_KEY,
                "omnigent:agent-template-id",
            )
            or key.startswith(MEMBER_LABEL_PREFIX)
        }
        from omnigent.server.permission_tiers import (
            TIER_HARNESSES,
            ConfirmedPermissionState,
            permission_tier_active,
            source_permission_tier,
        )
        from omnigent.server.session_mcp_selection import resolve_session_mcp_selection

        continued_harness = await asyncio.to_thread(
            _resolve_harness, source, agent_store=agent_store, agent_cache=agent_cache
        )
        if continued_harness is not None and (
            continued_harness in TIER_HARNESSES
            or permission_tier_active(continued_harness, source.labels)
        ):
            tier = source_permission_tier(
                continued_harness, source.labels, source.terminal_launch_args or []
            )
            if tier is not None:
                continued_labels.update(
                    ConfirmedPermissionState(tier, 1, "ready").labels(continued_harness)
                )
        elif continued_harness == "antigravity-native":
            tier = source_permission_tier(
                continued_harness, source.labels, source.terminal_launch_args or []
            )
            if tier is not None:
                continued_labels[AGY_PERMISSION_TIER_LABEL_KEY] = tier

        continued_labels.update(
            resolve_session_mcp_selection(None, None, user_id, source_labels=source.labels).labels
        )
        # The successor binds the source's agent or a clone from the same
        # bundle, so the source agent's harness decides the Web UI mode. A
        # missing wrapper/ui pair renders a native continuation as plain chat
        # (no permission-mode control) and misroutes every server branch
        # keyed on the wrapper label; updated last so it wins over anything
        # copied for the same key.
        continued_labels.update(
            await asyncio.to_thread(_presentation_labels_for_agent, source_agent)
        )

        # The archived session's working tree wins over its launch
        # directory, so the continuation edits the same checkout. A
        # host-bound workspace goes through the same validator session
        # create uses, so a missing directory or offline host fails with
        # the create path's error instead of landing a dead session.
        workspace = source.worktree or source.workspace
        if source.host_id is not None:
            workspace = await _validate_session_workspace(
                user_id=user_id,
                host_id=source.host_id,
                workspace=workspace,
                agent=source_agent,
                agent_cache=agent_cache,
                request=request,
            )

        if source.reasoning_effort is not None:
            continued_labels[EFFORT_SOURCE_LABEL_KEY] = "inherited"
        elif EFFORT_SOURCE_LABEL_KEY in source.labels:
            continued_labels[EFFORT_SOURCE_LABEL_KEY] = source.labels[EFFORT_SOURCE_LABEL_KEY]

        if source_agent.session_id is None:
            # Template/shared agent: safe to bind the same row directly.
            conv = await asyncio.to_thread(
                conversation_store.create_conversation,
                agent_id=source_agent.id,
                project_admission="inherit",
                host_id=source.host_id,
                workspace=workspace,
                project_id=source.project_id,
                model_override=source.model_override,
                reasoning_effort=source.reasoning_effort,
                harness_override=source.harness_override,
                cost_control_mode_override=source.cost_control_mode_override,
                subagent_routing_override=source.subagent_routing_override,
                terminal_launch_args=source.terminal_launch_args,
                inference_snapshot=source.inference_snapshot,
                labels=continued_labels or None,
            )
        else:
            # Session-scoped agent: clone a fresh row from the same bundle
            # (same name/description), the way fork clones — never bind the
            # raw id, which the archived session owns.
            created = await asyncio.to_thread(
                conversation_store.create_session_with_agent,
                agent_id=generate_agent_id(),
                project_admission="inherit",
                agent_name=source_agent.name,
                agent_bundle_location=source_agent.bundle_location,
                agent_description=source_agent.description,
                host_id=source.host_id,
                workspace=workspace,
                project_id=source.project_id,
                model_override=source.model_override,
                reasoning_effort=source.reasoning_effort,
                terminal_launch_args=source.terminal_launch_args,
                inference_snapshot=source.inference_snapshot,
                labels=continued_labels or None,
                created_by=user_id,
            )
            conv = created.conversation
            # create_session_with_agent takes no run-config overrides, so
            # apply them via update_conversation.
            if (
                source.harness_override is not None
                or source.cost_control_mode_override is not None
                or source.subagent_routing_override is not None
            ):
                updated = await asyncio.to_thread(
                    conversation_store.update_conversation,
                    conv.id,
                    harness_override=source.harness_override,
                    cost_control_mode_override=source.cost_control_mode_override,
                    subagent_routing_override=source.subagent_routing_override,
                )
                if updated is not None:
                    conv = updated

        if permission_store is not None and user_id is not None:
            await asyncio.to_thread(permission_store.ensure_user, user_id)
            await asyncio.to_thread(permission_store.grant, user_id, conv.id, LEVEL_OWNER)
        _announce_session_added(user_id, conv.id)
        if getattr(request.app.state, "attention_hub", None) is not None:
            from omnigent.server.attention.star import maybe_enqueue_star_list_for_app

            await asyncio.to_thread(
                maybe_enqueue_star_list_for_app, request.app.state, conv, owner_id=user_id
            )
        await _grant_default_public(
            request.app.state,
            permission_store,
            conv.id,
            managed=False,
            workspace=conv.workspace,
            host_id=source.host_id,
        )
        # Record the pointer only after the new session exists, so a failed
        # create never leaves the archived session claiming a live successor.
        await asyncio.to_thread(
            conversation_store.set_labels,
            source_id,
            {CONTINUED_TO_LABEL_KEY: conv.id},
        )

        level = await _get_permission_level(user_id, conv.id, permission_store)
        return await _get_session_snapshot(
            conversation_store,
            conv.id,
            level,
            agent_store=agent_store,
            agent_cache=agent_cache,
            conversation=conv,
            liveness_lookup=liveness_lookup,
            include_items=False,
            request=request,
            allow_host_fill=False,
        )

    # ── POST /sessions/{session_id}/managed-host ────────────────

    @router.post(
        "/sessions/{session_id}/managed-host",
        status_code=202,
        # Same snapshot shape as PATCH; responses= advertises it to tooling.
        response_model=None,
        responses={202: {"model": SessionResponse}},
    )
    async def move_session_to_managed_host(
        request: Request,
        session_id: str,
        body: SessionManagedHostRequest,
    ) -> SessionResponse:
        """
        Move an existing session onto a new server-provisioned sandbox.

        The sandbox counterpart of ``POST /v1/hosts/{host_id}/runners``: the
        caller first releases the session's runner (``PATCH`` with
        ``runner_id: ""``), then this claims the session's runner, registers
        the background launch a managed create does, and only then drops the
        old host binding. It returns before the sandbox exists. Until the new
        host binds, the claim keeps any other host from taking the session and
        a message sent meanwhile waits for the launch rather than relaunching
        on the old host.

        A session with no host and no runner (an import, or one a failed move
        left unbound) has nothing to move from, so the same request attaches a
        sandbox instead: no old host is read or detached, and a failed launch
        leaves the session without a host.

        :param request: The incoming FastAPI request (for auth).
        :param session_id: Session to move, e.g. ``"conv_abc123"``.
        :param body: The validated :class:`SessionManagedHostRequest`.
        :returns: The session snapshot, with ``host_id`` and ``workspace``
            null and ``sandbox_status`` reporting the launch.
        :raises OmnigentError: 403/404 unless the caller owns the session;
            400 for a sub-agent or side chat, a session with no agent, one
            already on a sandbox, or a sandbox this server has not configured;
            409 while a runner is bound, while a sandbox is already starting
            for a session with no host, if the binding changed during the
            move, or if ``body.host_id`` is taken.
        """
        user_id = _get_user_id(request, auth_provider)
        await _require_access(
            user_id, session_id, LEVEL_OWNER, permission_store, conversation_store
        )
        conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
        if conv is None:
            raise _session_not_found()
        if conv.kind == "sub_agent" or conv.labels.get(SIDE_CHAT_LABEL_KEY) == "1":
            raise OmnigentError(
                "Sub-agents and side chats run on their parent's runner; "
                "move the parent session instead.",
                code=ErrorCode.INVALID_INPUT,
            )
        if conv.agent_id is None:
            raise OmnigentError(
                "Session has no agent binding — cannot start it in a sandbox.",
                code=ErrorCode.INVALID_INPUT,
            )
        if conv.runner_id is not None:
            raise OmnigentError(
                "Session still has a runner bound. Release it first with "
                'PATCH /v1/sessions/{session_id} and {"runner_id": ""}.',
                code=ErrorCode.CONFLICT,
            )
        # With no host or runner there is nothing to move from, so the request
        # attaches a sandbox. A mid-move session also has no host but holds a
        # runner claim, which the check above already refuses.
        attach = conv.host_id is None
        if not attach and conv.workspace is None:
            raise OmnigentError(
                "This session has no host to move from: it is already moving to a "
                "sandbox, or it needs resuming on a machine.",
                code=ErrorCode.CONFLICT,
            )
        previous_host_id, previous_workspace = conv.host_id, conv.workspace
        host_store = getattr(request.app.state, "host_store", None)
        if attach:
            managed_launches = getattr(request.app.state, "managed_launches", None)
            in_flight = managed_launches.get(session_id) if managed_launches is not None else None
            # Best effort: the tracker is per process, the claim below is the guard.
            if in_flight is not None and not in_flight.settled.is_set():
                raise OmnigentError(
                    "A sandbox is already starting for this session.",
                    code=ErrorCode.CONFLICT,
                )
        elif host_store is not None and previous_host_id is not None:
            current_host = await asyncio.to_thread(host_store.get_host, previous_host_id)
            # Nothing would tear the old sandbox down once the session leaves it.
            if current_host is not None and current_host.sandbox_provider is not None:
                raise OmnigentError(
                    "This session already runs in a sandbox; "
                    "moving it to another sandbox is not supported.",
                    code=ErrorCode.INVALID_INPUT,
                )
        sandbox_config = getattr(request.app.state, "sandbox_config", None)
        if attach:
            # The launch resolves the provider's default profile for a session
            # with none; a saved profile is immutable, so the provider must match it.
            profile_catalog = getattr(request.app.state, "sandbox_profiles", None)
            saved_profile = (
                await asyncio.to_thread(profile_catalog.get_session_snapshot, session_id)
                if profile_catalog is not None
                else None
            )
            requested_provider = body.sandbox_provider or (
                sandbox_config.default.provider if sandbox_config is not None else None
            )
            if saved_profile is not None and saved_profile["provider"] != requested_provider:
                raise OmnigentError(
                    f"This session already has a sandbox profile for "
                    f"'{saved_profile['provider']}'; attach a sandbox from that provider.",
                    code=ErrorCode.INVALID_INPUT,
                )
        elif (
            sandbox_config is not None
            and (target_config := sandbox_config.for_provider(body.sandbox_provider)) is not None
            and target_config.manages_profiles
        ):
            # A profiled sandbox binds its profile at session create, which
            # a move doesn't have; refuse before the session is touched.
            raise OmnigentError(
                "This sandbox provider uses sandbox profiles, so a session can't be "
                "moved onto it. Fork the session onto it instead.",
                code=ErrorCode.INVALID_INPUT,
            )
        if conv.family_id is not None and request.app.state.feature_flags.enabled(
            Feature.SIBLING_SESSIONS
        ):
            from omnigent.server.session_families import require_sibling_destination

            await asyncio.to_thread(
                require_sibling_destination,
                request,
                conv.host_id,
                host_id=body.host_id,
                host_type="managed",
            )
        if body.host_id is not None:
            await _check_requested_host_id(request, body.host_id, user_id)

        # The session is claimed with a runner id no runner holds, until the
        # sandbox's runner replaces it. Message handling holds messages for the
        # sandbox while the claim stands.
        from omnigent.server.managed_hosts import new_move_claim

        claim = new_move_claim()
        # The labels this attempt removed, once it has read them; ``None`` until
        # then, so a rollback before that leaves the session's labels alone.
        stale_labels: dict[str, str] | None = None

        async def detach_old_host() -> None:
            # Runs once the launch is visible to message handling, so a message
            # sent from now on waits for the sandbox instead of being dropped.
            cleared = await _settled_write(
                session_id,
                conversation_store.clear_host_binding,
                session_id,
                expected_host_id=previous_host_id,
                expected_runner_id=claim,
                keep_runner=True,
            )
            if cleared.host_id is not None or cleared.runner_id != claim:
                raise OmnigentError(
                    "The session's host or runner changed while moving it. Reload and try again.",
                    code=ErrorCode.CONFLICT,
                )

        try:
            # Against the binding the checks above read, so a runner bound or a
            # host changed since, or a concurrent move, makes it fail.
            try:
                held = await _settled_write(
                    session_id,
                    conversation_store.replace_runner_id,
                    session_id,
                    claim,
                    expected_binding=conv,
                )
            except ValueError as exc:
                raise OmnigentError(
                    "The session's host or runner changed while moving it. Reload and try again.",
                    code=ErrorCode.CONFLICT,
                ) from exc
            if getattr(request.app.state, "startup_inputs", None) is not None:
                from omnigent.server.startup_inputs import STARTUP_LABEL

                # An earlier startup's end state (withdrawn, failed, cancelled)
                # would settle or hide messages held for this one.
                await _settled_write(
                    session_id,
                    conversation_store.set_labels,
                    session_id,
                    {STARTUP_LABEL: "pending"},
                )
            # An earlier sandbox's repositories and host id would steer this
            # launch's relaunches and routing, so they leave with the old binding.
            stale_labels = {
                key: value for key, value in held.labels.items() if _is_sandbox_launch_label(key)
            }
            for key in stale_labels:
                await _settled_write(session_id, conversation_store.delete_label, session_id, key)
            await _schedule_managed_launch(
                request,
                session_id=session_id,
                agent_id=conv.agent_id,
                user_id=user_id,
                sandbox_provider=body.sandbox_provider,
                workspaces=[body.workspace] if body.workspace is not None else [],
                requested_host_id=body.host_id,
                held_runner_id=claim,
                before_start=None if attach else detach_old_host,
            )
        except BaseException as exc:

            async def roll_back() -> None:
                # Writes the cancelled request left running land before the undo.
                await asyncio.gather(*_move_writes.get(session_id, ()), return_exceptions=True)
                await _roll_back_sandbox_move(
                    request,
                    session_id,
                    host_id=previous_host_id,
                    workspace=previous_workspace,
                    git_branch=conv.git_branch,
                    worktree=conv.worktree,
                    labels=stale_labels,
                    claim=claim,
                )

            if isinstance(exc, asyncio.CancelledError):
                # A cancelled request can't await its own cleanup, so it runs on.
                rollback = asyncio.ensure_future(roll_back())
                _detached_rollbacks.add(rollback)
                rollback.add_done_callback(_detached_rollbacks.discard)
                raise
            await roll_back()
            if isinstance(exc, ConversationNotFoundError):
                raise _session_not_found() from exc
            raise
        _logger.info(
            "Session moving to a managed sandbox",
            extra=debug_event(
                "session_managed_host_requested",
                session_id=session_id,
                previous_host_id=conv.host_id,
                provider=body.sandbox_provider,
            ),
        )
        level = await _get_permission_level(user_id, session_id, permission_store)
        return await _get_session_snapshot(
            conversation_store,
            session_id,
            level,
            agent_store,
            agent_cache,
            liveness_lookup=liveness_lookup,
            include_items=False,
            include_usage=False,
            runner_exit_reports=runner_exit_reports,
            viewer_id=user_id,
            request=request,
        )

    # ── POST /sessions/{session_id}/switch-agent (reserved) ──────
    # Placeholder: in-place agent switching was retired and will return with a
    # new request shape in a future release, so the path stays reserved.
    @router.post("/sessions/{session_id}/switch-agent", include_in_schema=False)
    async def switch_session_agent(session_id: str) -> None:
        """Always 410: switching a session's agent in place is not available."""
        del session_id
        raise HTTPException(
            status_code=410,
            detail=(
                "Switching a session's agent in place is not available. "
                "Fork the session into another agent instead."
            ),
        )

    # ── Continuing a session's work in another session ──────────

    async def _continue_session_in_fork(
        request: Request,
        source: Conversation,
        *,
        before_item_id: str | None,
        command: str,
        title: str,
        notice: Callable[[str], str],
        reason: SupersessionReason,
        prepare: Callable[[], Awaitable[None]] | None = None,
        copy_history: bool = True,
        copied_files: dict[str, str] | None = None,
    ) -> str:
        """
        Continue *source* in a fork on the same placement, superseding it.

        The fork keeps the source's agent, labels (managed-sandbox ones
        included) and run settings and only the history before
        *before_item_id*. It is bound to the source's host and workspace and
        to its live runner, and the source gets a notice linking to it plus a
        ``session.superseded`` redirect for live viewers. A fork that cannot
        be placed is deleted again. Messages to *source* are refused until
        the redirect is published.

        :param request: The incoming request, whose caller must own *source*.
        :param source: Session to supersede.
        :param before_item_id: First item the fork drops, e.g. ``"msg_abc"``;
            ``None`` keeps the whole history.
        :param command: The slash command being run, e.g. ``"/clear"``, for errors.
        :param title: The fork's title; ``""`` lets its first message name it.
        :param notice: Builds the source's notice from the fork's id.
        :param reason: ``session.superseded`` reason, e.g. ``"clear"``.
        :param prepare: Runs once the request is known to be allowed, before
            the fork exists, e.g. to free the source's live client.
        :param copy_history: ``False`` starts the fork empty, with none of the
            source's items or files; *before_item_id* must then be ``None``.
        :param copied_files: Filled with each source file id and the id of
            the fork's copy.
        :returns: The fork's session id.
        :raises OmnigentError: When the caller does not own *source*, it is a
            sub-agent, a side chat or running a turn, or no runner or host can take the fork;
            ``WRONG_REPLICA`` when its runner is live on another replica.
        """
        user_id = _get_user_id(request, auth_provider)
        await _require_access_and_level(
            user_id, source.id, LEVEL_OWNER, permission_store, conversation_store
        )
        factory = getattr(request.app.state, "factory", None)
        identity_id = source.labels.get(PROJECT_IDENTITY_LABEL_KEY)
        if identity_id is not None:
            identity = (
                await asyncio.to_thread(
                    factory.identities.get_identity, source.project_id, identity_id
                )
                if factory is not None
                and factory.may_be_enabled()
                and source.project_id is not None
                else None
            )
            if (
                (identity is not None and identity.active_session_id != source.id)
                or (factory is None and source.project_id is not None)
                or PROJECT_IDENTITY_PENDING_LABEL_KEY in source.labels
            ):
                raise OmnigentError(
                    "Role continuation source is no longer active", code=ErrorCode.CONFLICT
                )
            if identity is None:
                identity_id = None
        if source.kind == "sub_agent":
            raise OmnigentError(
                f"{command} is only available in a top-level session.",
                code=ErrorCode.INVALID_INPUT,
            )
        # A side chat rides its source's runner with no host of its own, so a
        # fork (which drops the side-chat labels) would have no placement.
        if source.labels.get(SIDE_CHAT_LABEL_KEY) == "1":
            raise OmnigentError(
                f"{command} isn't available in a side chat.",
                code=ErrorCode.INVALID_INPUT,
            )
        if _session_is_moving(source.id):
            raise OmnigentError(
                f"This chat is already moving to a new session; wait before running {command}.",
                code=ErrorCode.CONFLICT,
            )
        # An input still reaching its runner counts as a running turn, whatever
        # status the session shows (a failed one can be recovering).
        status = _session_status_from_cache(source.id, source.live_status)
        if status == "running" or _session_is_starting(source.id):
            raise OmnigentError(
                f"Stop the current turn before running {command}.",
                code=ErrorCode.INVALID_INPUT,
            )
        # Held, with no await since the checks above, until viewers are
        # redirected: messages arriving meanwhile are refused, not run here.
        moving = contextlib.ExitStack()
        moving.enter_context(_mark_session_moving(source.id))

        async def move() -> str:
            with moving:
                from omnigent.server.routes.sessions.routes_events import (
                    _raise_if_runner_on_another_replica,
                )

                # A saved startup input still to be delivered is a turn waiting to
                # start. Checked once moving, so no new one can be saved meanwhile.
                from omnigent.server.startup_inputs import session_inputs

                startup = session_inputs(request.app)
                if startup is not None and await startup.has_undelivered(source.id):
                    raise OmnigentError(
                        f"Wait for this session's first message to start before running {command}.",
                        code=ErrorCode.INVALID_INPUT,
                    )
                runner_online = (
                    source.runner_id is not None
                    and runner_router is not None
                    and runner_router.runner_is_online(source.runner_id)
                )
                if not runner_online and source.runner_id is not None:
                    # A runner live on another replica is not offline: re-address there
                    # rather than continue without it.
                    await _raise_if_runner_on_another_replica(
                        source, request.app.state, conversation_store
                    )
                host_bound = source.host_id is not None and source.workspace is not None
                runner_offline = OmnigentError(
                    f"Can't run {command} while this session's runner is offline. "
                    "Reconnect the session (send a message to wake it), then try again.",
                    code=ErrorCode.RUNNER_UNAVAILABLE,
                )
                if not runner_online and not host_bound:
                    raise runner_offline
                fork_request = SessionForkRequest()
                fork_options: dict[str, Any] = {
                    "kept_title": title,
                    "before_item_id": before_item_id,
                    "keep_sandbox_labels": True,
                    "copy_history": copy_history,
                    "continue_source": True,
                    "continuation_identity_id": identity_id,
                }
                if prepare is not None:
                    # Refuse before the source's live client is freed, so a clear
                    # that can't continue leaves it untouched.
                    await _fork_session(
                        request, source.id, fork_request, validate_only=True, **fork_options
                    )
                profile_catalog = getattr(request.app.state, "sandbox_profiles", None)
                if host_bound and profile_catalog is not None:
                    await asyncio.to_thread(
                        profile_catalog.require_session_host,
                        source.id,
                        source.host_id,
                        bind=False,
                    )
                if prepare is not None:
                    await prepare()

                # Chosen up front so a failure anywhere after the fork is
                # written, inside the fork call included, can remove it by id.
                fork_id = generate_conversation_id()
                runner_bound = runner_online
                runner_initialized = False
                # Set once the fork is sent to the runner, which may set it up
                # (or still be doing so) even when the bind then fails.
                runner_dispatched = False
                try:
                    fork = await _fork_session(
                        request,
                        source.id,
                        fork_request,
                        fork_id=fork_id,
                        copied_files=copied_files,
                        **fork_options,
                    )
                    assert fork is not None
                    if identity_id is not None:
                        assert factory is not None
                        bound = await asyncio.to_thread(
                            factory.identities.set_active_session,
                            source.project_id,
                            identity_id,
                            fork.id,
                            expected=source.id,
                        )
                        if not bound:
                            raise OmnigentError(
                                "Role continuation source is no longer active",
                                code=ErrorCode.CONFLICT,
                            )
                    # The same conversation continues there, and every live viewer
                    # of the source is redirected to it, so it shares exactly as
                    # the source does (no creation default was applied).
                    await _copy_session_grants(source.id, fork.id)
                    # Created with no grants of its own, the fork is the caller's
                    # only through the copy: a source deleted meanwhile had none.
                    try:
                        await _require_access_and_level(
                            user_id, fork.id, LEVEL_OWNER, permission_store, conversation_store
                        )
                    except OmnigentError as exc:
                        raise OmnigentError(
                            f"This session was deleted or changed hands during {command}.",
                            code=ErrorCode.CONFLICT,
                        ) from exc
                    session_live_state.note_liveness_edge(fork.id)
                    if host_bound:
                        assert source.host_id is not None
                        # The fork was born on the host under its row lock, so a
                        # delete of the source from here on keeps it; a host torn
                        # down first was not copied and leaves the fork unplaced.
                        if fork.host_id != source.host_id:
                            raise OmnigentError(
                                f"This session's host went away during {command}; try again.",
                                code=ErrorCode.CONFLICT,
                            )
                        if profile_catalog is not None:
                            # Adopt and reauthorize the sandbox's accepted profile
                            # now, so the fork can wake it even with no runner.
                            await asyncio.to_thread(
                                profile_catalog.require_session_host, fork.id, source.host_id
                            )
                    if runner_online:
                        assert source.runner_id is not None and runner_router is not None
                        runner_dispatched = True
                        try:
                            await _update_session(
                                request,
                                fork.id,
                                UpdateSessionRequest(runner_id=source.runner_id),
                                include_usage=False,
                                # Copied history is context, even when its last item
                                # looks like an interrupted turn to crash recovery.
                                suppress_recovery_turn=True,
                            )
                        except Exception:
                            if runner_router.runner_is_online(source.runner_id):
                                raise
                            runner_bound = False
                        else:
                            runner_initialized = True
                            # The bind tolerates a runner gone before its client
                            # lookup, so confirm the placement it reports.
                            runner_bound = runner_router.runner_is_online(source.runner_id)
                        if not runner_bound:
                            # The runner left after the check. One now on another
                            # replica is re-addressed; a host-bound fork otherwise
                            # relaunches on its host, as with an offline runner.
                            await _raise_if_runner_on_another_replica(
                                source, request.app.state, conversation_store
                            )
                            if not host_bound:
                                raise runner_offline
                            if runner_initialized:
                                # Drop the binding to the vanished runner, so the
                                # fork relaunches on its host like an offline one.
                                await asyncio.to_thread(
                                    conversation_store.clear_runner_id, fork.id
                                )
                    if runner_bound and host_bound:
                        # As native /clear does: the fork now holds the runner, so
                        # stopping or archiving the source must not stop it. The
                        # source keeps its host and resumes on a relaunched runner.
                        try:
                            await _update_session(
                                request,
                                source.id,
                                UpdateSessionRequest(runner_id=""),
                                include_usage=False,
                            )
                        except OmnigentError as exc:
                            # A source deleted meanwhile has nothing left to detach.
                            if exc.code != ErrorCode.NOT_FOUND:
                                raise
                    if identity_id is not None:
                        assert factory is not None
                        await asyncio.to_thread(factory.finish_identity_session_start, fork.id)
                except Exception:
                    if identity_id is not None:
                        assert factory is not None
                        try:
                            await asyncio.to_thread(
                                factory.identities.set_active_session,
                                source.project_id,
                                identity_id,
                                source.id,
                                expected=fork_id,
                            )
                        except Exception:
                            _logger.warning(
                                "Failed to restore the role after continuation", exc_info=True
                            )
                    # Leave no fork for a retry to duplicate, nor its runner session.
                    if runner_dispatched:
                        await _release_unreturned_runner_session(
                            fork_id, dataclasses.replace(source, id=fork_id)
                        )
                    agent_copy = await _unreturned_fork_agent_copy(fork_id, source.agent_id)
                    await _delete_unreturned_session(fork_id)
                    if agent_copy is not None:
                        await _delete_unreturned_agent_copy(
                            fork_id, agent_copy.id, agent_copy.bundle_location
                        )
                    await _release_unreturned_fork_host(
                        request, source.host_id if host_bound else None
                    )
                    raise
                await _stop_superseded_loops(source.id, conversation_store)
                # Placed and shared as the source is: now the owner's tabs list it.
                _announce_session_added(user_id, fork.id)
                if getattr(request.app.state, "attention_hub", None) is not None:
                    from omnigent.server.attention.star import maybe_enqueue_star_list_for_app

                    _fork_conv = await asyncio.to_thread(
                        conversation_store.get_conversation, fork.id
                    )
                    await asyncio.to_thread(
                        maybe_enqueue_star_list_for_app,
                        request.app.state,
                        _fork_conv,
                        owner_id=user_id,
                    )

                # Best-effort, as for native supersession: the fork already holds the
                # work, so a lost notice must not strand it unreturned.
                try:
                    await _persist_external_conversation_item(
                        source.id,
                        source,
                        SessionEventInput(
                            type=_EXTERNAL_CONVERSATION_ITEM_TYPE,
                            data={
                                "item_type": "message",
                                "item_data": {
                                    "role": "assistant",
                                    "agent": fork.agent_name or "assistant",
                                    "content": [{"type": "output_text", "text": notice(fork.id)}],
                                },
                            },
                        ),
                        conversation_store,
                    )
                except Exception:
                    _logger.warning(
                        "Failed to persist the %s supersession notice; old_session=%s new_session=%s",
                        command,
                        source.id,
                        fork.id,
                        exc_info=True,
                        extra={"session_id": source.id},
                    )
                _publish_session_superseded(source.id, fork.id, reason=reason)
                _logger.info(
                    "Session superseded by %s",
                    command,
                    extra=debug_event(
                        "session_superseded",
                        session_id=source.id,
                        target_session_id=fork.id,
                        command=command,
                        runner_bound=runner_bound,
                    ),
                )
                return fork.id

        # Shielded: once allowed, the move runs to its end (placed, or rolled
        # back) even if the request is cancelled, e.g. by a client disconnect,
        # so a cancellation never strands a half-made successor; meanwhile the
        # move guard refuses a retry.
        return await _finish_despite_cancellation(move(), name=f"continue-{source.id}")

    async def clear_session_into_fresh_session(
        request: Request,
        source: Conversation,
        release_source: Callable[[], Awaitable[None]],
    ) -> str:
        """
        Continue *source* in a fresh session on the same placement.

        Used for claude-sdk ``/clear``: the SDK replays the Omnigent
        transcript whenever its client restarts, so clearing in place would
        bring the old context back.

        :param request: The incoming request, whose caller must own *source*.
        :param source: Session being cleared.
        :param release_source: Frees the source's live client; runs only once
            the clear is allowed.
        :returns: The new session's id.
        """
        return await _continue_session_in_fork(
            request,
            source,
            before_item_id=None,
            command="/clear",
            # Untitled, so the first message names it like any new chat.
            title="",
            notice=supersession_notice_text,
            reason="clear",
            prepare=release_source,
            # Decided as the fork commits, so items a concurrent write adds
            # meanwhile stay behind too.
            copy_history=False,
        )

    # ── POST /sessions/{session_id}/rewind ──────────────────────

    @router.post("/sessions/{session_id}/rewind", response_model=SessionRewindResponse)
    async def rewind_session(
        request: Request,
        session_id: str,
        body: SessionRewindRequest,
    ) -> SessionRewindResponse:
        """
        Rewind a Claude session to just before one of its prompts.

        Forks the session with the history before ``body.item_id`` onto the
        same host, workspace and runner, links the source to the fork, and
        redirects live viewers there. The source keeps its full history. A
        claude-native fork rebuilds Claude's transcript from the kept items.
        Advertised by ``GET /v1/info`` ``session_rewind``.

        :param request: The incoming FastAPI request (for auth).
        :param session_id: Session to rewind, e.g. ``"conv_abc123"``.
        :param body: The prompt to rewind to.
        :returns: The new session id and the chosen prompt's text.
        :raises OmnigentError: 400 for a harness without ``/rewind``, an item
            that is not one of the session's prompts, a sub-agent, or a
            running turn; 403/404 when the caller does not own the session;
            503 when neither its runner nor its host can take the fork.
        """
        user_id = _get_user_id(request, auth_provider)
        access = await _require_access_and_level(
            user_id, session_id, LEVEL_OWNER, permission_store, conversation_store
        )
        conv = access.conversation or await asyncio.to_thread(
            conversation_store.get_conversation, session_id
        )
        if conv is None:
            raise _session_not_found()
        harness = await asyncio.to_thread(
            _resolve_harness, conv, agent_store=agent_store, agent_cache=agent_cache
        )
        native = _native_coding_agent_for_session(conv)
        if harness not in _REWIND_HARNESSES and (
            native is None or native.harness not in _REWIND_HARNESSES
        ):
            raise OmnigentError(
                "/rewind is not available for this session type.",
                code=ErrorCode.INVALID_INPUT,
            )
        prompt = await asyncio.to_thread(_rewind_prompt, conv.id, body.item_id)
        copied_files: dict[str, str] = {}
        new_session_id = await _continue_session_in_fork(
            request,
            conv,
            before_item_id=body.item_id,
            command="/rewind",
            title=conv.title or "",
            notice=lambda new_id: supersession_notice_text(
                new_id,
                outcome="This conversation was rewound with `/rewind`.",
                link_text="the rewound chat",
            ),
            reason="rewind",
            copied_files=copied_files,
        )
        # The rewound session already exists, so a failed lookup costs only
        # the attachments the composer would have restored.
        try:
            attachments = await asyncio.to_thread(
                _rewind_attachments, new_session_id, copied_files, prompt.content
            )
        except Exception:
            _logger.warning(
                "Failed to look up the rewound prompt's attachments; "
                "old_session=%s new_session=%s",
                conv.id,
                new_session_id,
                exc_info=True,
                extra={"session_id": conv.id},
            )
            attachments = []
        return SessionRewindResponse(
            session_id=new_session_id,
            prompt="\n".join(
                part["text"]
                for part in prompt.content
                if part.get("type") == "input_text" and isinstance(part.get("text"), str)
            ),
            attachments=attachments,
            attachments_incomplete=len(attachments)
            < sum(part.get("type") in ("input_file", "input_image") for part in prompt.content),
        )

    def _user_prompt_in_history(session_id: str, prompt: str) -> bool:
        """
        Report whether *prompt* is the exact text of a user message in *session_id*.

        :param session_id: Session to search, e.g. ``"conv_abc"``.
        :param prompt: Text to find, e.g. ``"Fix the parser"``.
        :returns: Whether any user message carries that text block.
        """
        after: str | None = None
        while True:
            page = conversation_store.list_items(
                session_id, limit=1000, after=after, order="asc", type="message"
            )
            for item in page.data:
                if (
                    isinstance(item.data, MessageData)
                    and item.data.role == "user"
                    and any(part.get("text") == prompt for part in item.data.content)
                ):
                    return True
            if not page.has_more or page.last_id is None:
                return False
            after = page.last_id

    def _rewind_prompt(session_id: str, item_id: str) -> MessageData:
        """
        Return *session_id*'s user prompt *item_id*.

        :raises OmnigentError: 400 when the item is not a user prompt there.
        """
        not_a_prompt = OmnigentError(
            "/rewind needs one of this session's prompts.",
            code=ErrorCode.INVALID_INPUT,
        )
        try:
            uuid_to_bytes(item_id)
        except ValueError as exc:
            raise not_a_prompt from exc
        item = conversation_store.get_item(session_id, item_id)
        # Hidden context (``is_meta``), e.g. a loaded skill's body, isn't a
        # prompt the user wrote, so the picker doesn't list it either.
        if (
            item is None
            or not isinstance(item.data, MessageData)
            or item.data.role != "user"
            or item.data.is_meta
        ):
            raise not_a_prompt
        return item.data

    def _rewind_attachments(
        fork_id: str, copied_files: Mapping[str, str], content: list[dict[str, Any]]
    ) -> list[SessionRewindAttachment]:
        """
        Return the files *content* attached, as the fork's copies of them.

        An image or document carried inline as a ``data:`` URI, with no
        stored file, comes back as that URI for the client to upload on send.
        Attachments whose file the fork holds no copy of are left out.

        :param fork_id: The fork continuing the rewound session.
        :param copied_files: Each source file id and the id of the fork's copy.
        :param content: The prompt's content blocks.
        """
        attachments: list[SessionRewindAttachment] = []
        for part in content:
            block_type, file_id = part.get("type"), part.get("file_id")
            if block_type not in ("input_file", "input_image"):
                continue
            if not isinstance(file_id, str):
                is_image = block_type == "input_image"
                inline = part.get("image_url" if is_image else "file_data")
                pattern = _INLINE_IMAGE_URL if is_image else _INLINE_FILE_DATA
                filename = part.get("filename")
                if isinstance(inline, str) and pattern.match(inline):
                    attachments.append(
                        SessionRewindAttachment(
                            type=block_type,
                            image_url=inline if is_image else None,
                            file_data=None if is_image else inline,
                            filename=filename
                            if isinstance(filename, str)
                            else ("image" if is_image else "document"),
                        )
                    )
                continue
            copy_id = copied_files.get(file_id)
            if file_store is None or copy_id is None:
                continue
            copy = file_store.get(copy_id, session_id=fork_id)
            if copy is None:
                continue
            attachments.append(
                SessionRewindAttachment(type=block_type, file_id=copy.id, filename=copy.filename)
            )
        return attachments

    return clear_session_into_fresh_session
