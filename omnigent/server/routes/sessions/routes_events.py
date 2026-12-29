"""Events, stream, and delete session routes."""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import hashlib
import inspect
import itertools
import json
import secrets
import time
import weakref
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING, Any, Literal, Never, cast

import httpx
from fastapi import (
    APIRouter,
    HTTPException,
    Query,
    Request,
    Response,
)
from fastapi.responses import StreamingResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.datastructures import Headers
from starlette.types import Message, Receive, Scope, Send

from omnigent.cli_invocation import cli_invocation
from omnigent.db.workspace_cache import WorkspaceScopedCache
from omnigent.debug_logging import (
    add_audit_attrs,
    debug_event,
    debug_sink_enabled,
    mark_request_audit_suppressed,
)
from omnigent.entities import (
    Conversation,
    ErrorData,
    NewConversationItem,
)
from omnigent.entities.conversation import (
    MessageData,
    PeerInputOrigin,
    parse_item_data,
)
from omnigent.entities.subagent_retry import (
    ControlInputReference,
    ControlInputResolution,
    InputExecutionClaim,
)
from omnigent.entities.subagent_terminal import (
    EMPTY_SUBAGENT_RESULT_ITEM,
    RESULT_IDENTITY_LABEL_PREFIX,
    SUBAGENT_DISPATCH_ID_LABEL_KEY,
    SUBAGENT_RESULT_ITEM_LABEL_KEY,
    TERMINAL_IDENTITY_LABEL_PREFIX,
    TurnIdentity,
)
from omnigent.entities.workflow_questions import workflow_answer_input_id
from omnigent.errors import ErrorCode, OmnigentError, SessionSupersededError, WrongReplicaError
from omnigent.harness_aliases import is_native_harness
from omnigent.harness_plugins import NativeCodingAgent
from omnigent.harnesses.codex_native.shell_input import shell_command_from_input
from omnigent.harnesses.codex_native.side_chat import is_side_chat_child
from omnigent.harnesses.codex_native.timeouts import HELPER_STOP_FORWARD_TIMEOUT_SECONDS
from omnigent.host.frames import (
    HARNESS_NOT_CONFIGURED_ERROR_CODE as _HARNESS_NOT_CONFIGURED_ERROR_CODE,
)
from omnigent.host.frames import (
    WORKSPACE_MISSING_ERROR_CODE as _WORKSPACE_MISSING_ERROR_CODE,
)
from omnigent.host.frames import (
    classify_launch_refusal as _classify_launch_refusal,
)
from omnigent.host.frames import (
    workspace_missing_message as _workspace_missing_message,
)
from omnigent.inner.native_attachments import parse_data_uri
from omnigent.mcp_selection import mcp_selection_revision, selected_mcp_spec
from omnigent.native.input_diagnostics import (
    input_attributes,
    log_native_input_timing,
    native_input_timing_start,
)
from omnigent.native_subagent_snapshot import parse_native_subagent_snapshot
from omnigent.router_refusal import ROUTER_REFUSAL_ERROR_CODES
from omnigent.runner.identity import (
    ORCHESTRATION_SOURCE_HEADER,
    RUNNER_TUNNEL_TOKEN_HEADER,
    token_bound_runner_id,
)
from omnigent.runner.launch_failure import (
    CODEX_COMPACTION_MODEL_FAILED,
    CODEX_PROVIDER_AUTH_FAILED,
    classify_native_turn_error,
    diagnose_client_update_required,
    diagnose_codex_compaction_model_failure,
    diagnose_codex_model_rejection,
    diagnose_codex_provider_auth_failure,
    diagnose_content_policy_refusal,
    diagnose_model_unavailable,
    diagnose_router_refusal,
    turn_error_display_message,
)
from omnigent.runner.routing import RunnerRouter, routing_host_id
from omnigent.runner.transports.ws_tunnel.frames import (
    EventAckFrame,
    EventBatchFrame,
    encode_frame,
)
from omnigent.runtime import (
    inflight_text,
    pending_elicitations,
    pending_inputs,
    session_stream,
)
from omnigent.runtime.agent_cache import AgentCache
from omnigent.runtime.content_resolver import _resolve_message_content
from omnigent.runtime.policies.approval import _ELICITATION_MODE
from omnigent.sdk_peer_delivery import (
    SDK_PEER_RECEIPT_EVENT,
    AttemptPhase,
    SDKPeerInput,
    sdk_attempt,
    sdk_attempt_reason,
)
from omnigent.server import presence, session_live_state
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
    require_session_events,
    require_session_scope,
    visible_sessions,
)
from omnigent.server.auth import (
    LEVEL_EDIT,
    LEVEL_OWNER,
    LEVEL_READ,
    AuthProvider,
    effective_admin,
)
from omnigent.server.background_session_titles import (
    BackgroundSessionTitleCoordinator,
    background_session_titles_enabled,
    background_title_prompt,
    prepare_background_session_title,
    schedule_background_child_task_summary,
)
from omnigent.server.child_keep_warm import pi_cache_warming_allowed
from omnigent.server.failed_status_diagnostics import (
    bound_runner_connection,
    failed_status_intake_attributes,
)
from omnigent.server.feature_flags import Feature, FeatureFlags, resolve_feature_flags
from omnigent.server.host_registry import HostConnection, HostRegistry, RunnerExitReports
from omnigent.server.native_subagent_watchdog import (
    NativeSubagentWatchdog,
    disarm_native_subagent_watchdogs,
)
from omnigent.server.peer_input import (
    bind_peer_input,
    confirmed_dispatch,
    defer_input,
    defer_pending_input,
    legacy_discussion_input,
    require_input_reach,
    resume_input,
    settle_input,
)
from omnigent.server.routes._auth_helpers import (
    attribution_user as _attribution_user,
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
from omnigent.server.routes._errors import session_not_found as _session_not_found
from omnigent.server.routes._sessions.common import (
    _ACKNOWLEDGED_RELAUNCH_CONNECT_FACTOR,
    _ALLOWED_EVENT_TYPES,
    _APPROVAL_TYPE,
    _CLEAR_TYPE,
    _CODEX_NATIVE_SUBAGENT_THREAD_ID_LABEL_KEY,
    _COMPACT_TYPE,
    _EXTERNAL_ACP_SUBAGENT_START_TYPE,
    _EXTERNAL_ANTIGRAVITY_SUBAGENT_START_TYPE,
    _EXTERNAL_ASSISTANT_MESSAGE_TYPE,
    _EXTERNAL_BACKGROUND_WORK_TYPE,
    _EXTERNAL_BTW_DISMISS_TYPE,
    _EXTERNAL_BTW_SIDECHAT_TYPE,
    _EXTERNAL_CODEX_APPROVAL_MODE_CHANGE_TYPE,
    _EXTERNAL_CODEX_COLLABORATION_MODE_CHANGE_TYPE,
    _EXTERNAL_CODEX_SUBAGENT_START_TYPE,
    _EXTERNAL_COMPACTION_STATUS_TYPE,
    _EXTERNAL_COMPACTION_STATUS_VALUES,
    _EXTERNAL_CONVERSATION_ITEM_TYPE,
    _EXTERNAL_DEVIN_SUBAGENT_START_TYPE,
    _EXTERNAL_ELICITATION_RESOLVED_TYPE,
    _EXTERNAL_GOAL_STATE_TYPE,
    _EXTERNAL_KEEP_WARM_RECEIPT_TYPE,
    _EXTERNAL_MCP_STARTUP_STATUS_VALUES,
    _EXTERNAL_MCP_STARTUP_TYPE,
    _EXTERNAL_MODEL_CHANGE_TYPE,
    _EXTERNAL_MODEL_OPTIONS_TYPE,
    _EXTERNAL_NATIVE_SUBAGENT_SNAPSHOT_TYPE,
    _EXTERNAL_OUTPUT_REASONING_DELTA_TYPE,
    _EXTERNAL_OUTPUT_TEXT_DELTA_TYPE,
    _EXTERNAL_PERMISSION_MODE_CHANGE_TYPE,
    _EXTERNAL_PULL_REQUESTS_TYPE,
    _EXTERNAL_QUEUE_OPERATIONS_TYPE,
    _EXTERNAL_REASONING_EFFORT_CHANGE_TYPE,
    _EXTERNAL_SESSION_INTERRUPTED_TYPE,
    _EXTERNAL_SESSION_STATUS_TYPE,
    _EXTERNAL_SESSION_STATUS_VALUES,
    _EXTERNAL_SESSION_SUPERSEDED_TYPE,
    _EXTERNAL_SESSION_TITLE_TYPE,
    _EXTERNAL_SESSION_TODOS_TYPE,
    _EXTERNAL_SESSION_USAGE_TYPE,
    _EXTERNAL_SPEED_TIER_CHANGE_TYPE,
    _EXTERNAL_SUBAGENT_START_TYPE,
    _EXTERNAL_TOOL_OUTPUT_DELTA_TYPE,
    _HOST_RELAUNCH_RUNNER_CONNECT_TIMEOUT_S,
    _INTERRUPT_TYPE,
    _MCP_ELICITATION_TYPE,
    _PENDING_WORK_TYPE,
    _QUEUED_MESSAGE_EDIT_TYPE,
    _RETIRED_SERVER_OWNED_EVENT_KEYS,
    _RETRY_SESSION_TYPE,
    _SLASH_COMMAND_TYPE,
    _SNAPSHOT_RUNNER_TIMEOUT_S,
    _STOP_SESSION_TYPE,
    _SUBAGENT_ACTIVITY_UNVERIFIED_LABEL_KEY,
    _SUBAGENT_FORWARD_RECONNECT_WAIT_S,
    _SUBAGENT_STATUS_GENERATION_LABEL_KEY,
    _SUBAGENT_STATUS_TYPE,
    _SUBAGENT_TERMINAL_STATUS_LABEL_KEY,
    _intentional_stop_sessions,
    _interrupt_fenced_sessions,
    _logger,
    _pushed_model_options_cache,
    _session_active_response_cache,
    _session_background_task_count_cache,
    _session_background_tasks_cache,
    _session_mcp_startup_cache,
    _session_sandbox_status_cache,
    _session_status_cache,
    get_server_runner_router,
    set_server_runner_router,
)
from omnigent.server.routes._sessions.helpers import (
    _TUI_INJECT_FORWARD_TIMEOUT_S,
    SessionLiveness,
    _apply_pending_policy_ask_writes,
    _await_settled_managed_launch,
    _background_task_delivery_status,
    _build_actor,
    _build_skill_slash_command_policy_body,
    _collect_descendant_conversation_ids_paged,
    _delete_session_tree_files,
    _dispatch_skill_slash_command_to_runner,
    _evaluate_output_policy,
    _extract_user_text_from_event,
    _filesystem_attachment_in_history,
    _filesystem_attachment_policy,
    _forward_session_change_to_runner,
    _get_runner_client,
    _get_runner_client_for_resource_access,
    _handle_external_session_todos,
    _has_runner_tunnel_authority,
    _is_codex_native_subagent,
    _is_devin_native_subagent,
    _launch_runner_on_host,
    _message_text,
    _native_coding_agent_for_session,
    _owns_host_runner,
    _parse_background_tasks,
    _persist_external_acp_subagent_start,
    _persist_external_assistant_message,
    _persist_external_codex_approval_mode_change,
    _persist_external_codex_collaboration_mode_change,
    _persist_external_goal_state,
    _persist_external_model_change,
    _persist_external_model_options,
    _persist_external_permission_mode_change,
    _persist_external_reasoning_effort_change,
    _persist_external_session_title,
    _persist_external_subagent_start,
    _persist_policy_deny_sentinel,
    _persist_session_status_error_labels,
    _prune_session_read_state,
    _publish_btw_sidechat,
    _publish_child_status_to_parent,
    _publish_compaction_completed,
    _publish_compaction_failed,
    _publish_compaction_in_progress,
    _publish_elicitation_request_to_ancestors,
    _publish_elicitation_resolved,
    _publish_elicitation_resolved_to_ancestors,
    _publish_external_output_reasoning_delta,
    _publish_external_output_text_delta,
    _publish_external_tool_output_delta,
    _publish_input_consumed,
    _publish_input_deny_terminal,
    _publish_input_edited,
    _publish_interrupted,
    _publish_mcp_startup,
    _publish_policy_deny,
    _publish_session_superseded,
    _publish_speed_tier,
    _publish_status,
    _query_host_runner_status,
    _remove_session_worktree_best_effort,
    _require_external_status_forward,
    _resolve_harness,
    _response_agent_name_from_store,
    _RunnerForwardResult,
    _session_status_from_cache,
    _set_background_tasks,
    _set_background_work_running,
    _signal_harness_elicitation_resolved_by_id,
    _stop_session_via_runner,
    _stop_superseded_loops,
    _stream_live_events,
    _wait_for_runner_client,
    _write_touched_label,
    cleanup_worktree,
    effective_host_id,
    reconcile_orphaned_running_status,
    require_filesystem_attachment_runtime,
)
from omnigent.server.routes._sessions.orchestration import (
    SteerRefusedError,
    _append_pending_deferred_approvals,
    _archive_close_in_progress,
    _await_exit_report,
    _best_effort_stop,
    _cancel_runner_relays,
    _child_session_summaries_from_conversations,
    _codex_side_chat_thread_id,
    _dispatch_session_event_to_runner,
    _enrich_terminal_status_with_subagent_output,
    _ensure_native_terminal_ready,
    _ensure_runner_relay_ready,
    _ensure_runner_session_initialized,
    _evaluate_input_policy,
    _evaluate_tool_call_policy,
    _heal_subagent_runner_binding_via_parent,
    _host_launch_failure_message,
    _is_native_terminal_session,
    _mark_dispatch_in_flight,
    _maybe_relaunch_managed_sandbox,
    _maybe_wake_stale_resumable_managed_sandbox,
    _native_pane_harness,
    _opens_codex_side_chat,
    _persist_external_antigravity_subagent_start,
    _persist_external_codex_subagent_start,
    _persist_external_conversation_item,
    _persist_external_conversation_items,
    _persist_external_devin_subagent_start,
    _persist_external_session_usage,
    _persist_host_launch_failure_turn,
    _persist_native_terminal_failure,
    _recover_side_chat_runner_via_source,
    _resolve_elicitation,
    _runner_live_on_another_replica_from_conversations,
    _session_is_moving,
    _session_is_starting,
    _settle_lost_runner_input,
    _side_chat_source_id,
    _stop_host_runner_intentionally,
    _wait_for_host_bound_runner_client,
    _wait_for_host_reconnect,
    ensure_runner_connected,
)
from omnigent.server.routes._sessions.subagent_reconciliation import _read_native_subagent_probe
from omnigent.server.routes.sessions.native_terminal_generation import (
    NATIVE_TERMINAL_GENERATION_LABEL,
    native_terminal_generation,
    native_terminal_generation_is_current,
)
from omnigent.server.runner_session_init import conversation_archive_lineage
from omnigent.server.scheduled.telemetry import start_fire_stage
from omnigent.server.schemas import (
    BackgroundTaskInfo,
    ConversationDeleted,
    ElicitationRequestEvent,
    ElicitationRequestParams,
    ErrorDetail,
    McpServerStartup,
    SessionCompactionCountChangedEvent,
    SessionEventInput,
)
from omnigent.server.session_collab import AGENT_SESSION_HEADER, collab_owner_for
from omnigent.server.session_hooks import notify_stored_turn_end
from omnigent.server.session_live_state import (
    PendingWork,
    forget_live_status,
    handoff_count,
    last_liveness_stamp,
    persist_reply_state,
    reply_state_session_eligible,
    report_pending_work,
)
from omnigent.server.session_metadata_logging import log_session_metadata
from omnigent.server.session_orchestration import require_orchestration_source
from omnigent.server.session_succession import (
    committed_claude_transfer,
    copy_succession_file,
    is_requested_claude_transfer,
)
from omnigent.server.startup_inputs import StartupDispatch, StartupInputContext, session_inputs
from omnigent.server.subagent_activity import (
    native_subagent_terminal_status,
    record_subagent_activity,
)
from omnigent.server.subagent_retry_admission import (
    ControlDeliveryRefused,
    ControlDispatch,
    SubagentRetryAdmission,
    control_dispatch_scope,
    control_not_sent,
    control_transport_event,
    control_was_not_sent,
)
from omnigent.server.user_preferences_store import read_keep_warm_settings
from omnigent.session_event_batch import (
    MAX_SESSION_EVENT_BATCH_EVENTS,
    MAX_SESSION_EVENT_REQUEST_BYTES,
)
from omnigent.session_liveness import derive_liveness
from omnigent.stores import AgentStore, ConversationStore
from omnigent.stores.artifact_store import ArtifactStore
from omnigent.stores.conversation_store import (
    ARCHIVE_CLOSE_CLAIM_STALE_AFTER_S,
    DELETION_CLAIM_HEARTBEAT_INTERVAL_S,
    DELETION_CLAIM_STALE_AFTER_S,
    OPEN_USER_TERMINALS_GEN_LABEL_KEY,
    OPEN_USER_TERMINALS_LABEL_KEY,
    QUOTA_STOPPED_AT_LABEL_KEY,
    RUN_INTERRUPTED_AT_LABEL_KEY,
    RUNNER_LIVENESS_TTL_S,
    SCHEDULED_TASK_ORIGIN_LABEL_KEY,
    SCHEDULED_TASK_PENDING_RUN_LABEL_PREFIX,
    SCHEDULED_TASK_RUN_LABEL_KEY,
    SIDE_CHAT_LABEL_KEY,
    SIDE_CHAT_SOURCE_LABEL_KEY,
    SUCCEEDED_BY_LABEL_KEY,
    ConversationArchiveClosingError,
    LabelGroupChange,
    runner_seen_is_fresh,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store import FileStore
from omnigent.stores.host_store import host_is_live
from omnigent.stores.peer_message_store import PeerMessageStore
from omnigent.stores.permission_store import PermissionStore
from omnigent.stores.project_store import ProjectStore
from omnigent.stores.session_pull_request_store import UnreadablePullRequestsError
from omnigent.telemetry import emit as _tel_emit
from omnigent.telemetry.anon import anon_user_id as _tel_anon_user_id
from omnigent.telemetry.events import SessionDeletedEvent as _TelSessionDeletedEvent
from omnigent.telemetry.events import SessionStoppedEvent as _TelSessionStoppedEvent
from omnigent.telemetry.events import TurnEndEvent as _TelTurnEndEvent
from omnigent.telemetry.installation_id import get_installation_id as _get_installation_id
from omnigent.telemetry.request_headers import (
    INSTALLATION_ID_HEADER as _TEL_INSTALLATION_ID_HEADER,
)
from omnigent.telemetry.request_headers import (
    parse_installation_id_header as _tel_parse_installation_id,
)
from omnigent.tools.client_specified import parse_client_side_tool_specs
from omnigent.util.session_lifecycle import (
    CLOSED_LABEL_KEY,
    CLOSED_LABEL_VALUE,
    is_session_closed,
    title_without_closed_marker,
)

# custom-lint: disable-next=workspace-scoped-cache -- lock; collision only serializes
_retry_recovery_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = (
    weakref.WeakValueDictionary()
)
# custom-lint: disable-next=workspace-scoped-cache -- lock; collision only serializes
_native_status_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = (
    weakref.WeakValueDictionary()
)
# One shared Resume attempt per session, split by caller for side chats; see
# _retry_session_single_flight.
_RetryFlight = tuple[str, str | None]
_retry_recovery_tasks: WorkspaceScopedCache[_RetryFlight, asyncio.Task[dict[str, bool | str]]] = (
    WorkspaceScopedCache()
)
_interrupt_delivery_tasks: WorkspaceScopedCache[str, asyncio.Task[bool]] = WorkspaceScopedCache()

# Leading text of the runner's sub-agent wake notice
# (``omnigent.runner.app._format_subagent_wake_notice``).
_SUBAGENT_WAKE_PREFIX = "[System: sub-agent"
_TIMER_WAKE_PREFIX = "[System: timer "


async def _deliver_interrupt_once(
    session_id: str,
    runner_router: RunnerRouter | None,
    *,
    startup_cancelled_before_dispatch: bool = False,
    expected_wake_id: str | None = None,
    expected_turn_id: str | None = None,
    expected_input_id: str | None = None,
    expected_response_id: str | None = None,
) -> bool:
    """Forward one interrupt and publish only after the runner accepts it.

    :returns: ``True`` when the runner accepted the interrupt request,
        ``False`` when the runner reports a no-op or startup ended before dispatch.
    """
    # Read before the forward so a message sent after Stop stays live; marked
    # only if the interrupt lands, else the turn may still run them.
    queued_pending_ids = pending_inputs.pending_ids(session_id)
    interrupt_payload: dict[str, Any] = {"type": _INTERRUPT_TYPE}
    if expected_wake_id is not None:
        interrupt_payload["expected_wake_id"] = expected_wake_id
    if expected_turn_id is not None:
        interrupt_payload["expected_turn_id"] = expected_turn_id
    if expected_input_id is not None:
        interrupt_payload["expected_input_id"] = expected_input_id
    if expected_response_id is not None:
        interrupt_payload["expected_response_id"] = expected_response_id
    runner_result = await _forward_session_change_to_runner(
        session_id,
        runner_router,
        interrupt_payload,
    )
    if runner_result is None or not 200 <= runner_result.status_code < 300:
        # The turn keeps running and nothing else lifts the fence — remove it
        # so the turn's remaining output isn't dropped and a retry can forward.
        _interrupt_fenced_sessions.discard(session_id)
        if runner_result is None and startup_cancelled_before_dispatch:
            return False
        if runner_result is None:
            message = (
                "Interrupt was not delivered because no live runner was available. "
                "The turn is still running; reconnect and try again."
            )
        else:
            message = (
                "The runner rejected the interrupt with status "
                f"{runner_result.status_code}. The turn is still running; try again."
            )
        if control_was_not_sent() or (
            runner_result is not None and 400 <= runner_result.status_code < 500
        ):
            raise ControlDeliveryRefused(message, code=ErrorCode.RUNNER_UNAVAILABLE)
        raise OmnigentError(message, code=ErrorCode.RUNNER_UNAVAILABLE)
    if runner_result.body:
        try:
            interrupt_result = json.loads(runner_result.body)
        except (TypeError, ValueError):
            interrupt_result = None
        if isinstance(interrupt_result, dict) and interrupt_result.get("interrupted") is False:
            # The runner reported no interrupt. Release the fence without
            # marking pending inputs or publishing cancellation.
            _interrupt_fenced_sessions.discard(session_id)
            return False
    # The runner accepted the interrupt request: flag the web inputs queued at
    # the snapshot as interrupted so they don't look live in a later turn.
    pending_inputs.mark_interrupted(session_id, queued_pending_ids)
    if session_id not in _interrupt_fenced_sessions:
        # A terminal or next-running edge won the race while Runner handled the
        # control. That edge is authoritative; publishing interrupted now would
        # retroactively cancel the settled/new turn in connected clients.
        return True
    # Publish the accepted interrupt only while the original turn fence still
    # identifies the same unsettled boundary.
    _publish_interrupted(session_id)
    return True


def _forget_interrupt_delivery(session_id: str, task: asyncio.Task[bool]) -> None:
    """Drop a completed delivery task without cancelling shared delivery."""
    if _interrupt_delivery_tasks.get(session_id) is task:
        _interrupt_delivery_tasks.pop(session_id, None)
    # Retrieve a failure even if every HTTP waiter disconnected. Awaiters still
    # receive the same exception from the completed task.
    if not task.cancelled():
        task.exception()


async def _archive_blocks_external_user_work(
    request: Request | _RunnerEventContext | StartupInputContext,
    conv: Any,
    conversation_store: ConversationStore,
    *,
    allow_inflight_spawn_without_close: bool = False,
) -> bool:
    """Fence user work and preserve in-flight spawns only for close=false."""
    scopes = await conversation_archive_lineage(conv, conversation_store)
    if any(_archive_close_in_progress(scope.id) for scope in scopes):
        return True
    for index, scope in enumerate(scopes):
        if getattr(scope, "archive_close_claimed", False):
            archive_revision = getattr(scope, "archive_revision", 0)
            requested = getattr(scope, "archive_close_requested_revision", None)
            completed = getattr(scope, "archive_close_completed_revision", None)
            request_no_longer_current = (
                not scope.archived
                or requested is None
                or requested != archive_revision
                or (requested is not None and completed == requested)
            )
            if request_no_longer_current:
                # Safe because the store refuses a still-current request and
                # refuses a lease renewed by a live worker; only a dead
                # holder's stale token can be dropped here.
                now = int(time.time())
                cleared = await asyncio.to_thread(
                    conversation_store.clear_stale_archive_close_claim,
                    scope.id,
                    stale_before=now - ARCHIVE_CLOSE_CLAIM_STALE_AFTER_S,
                )
                if cleared:
                    refreshed = await asyncio.to_thread(
                        conversation_store.get_conversation, scope.id
                    )
                    if refreshed is None:
                        continue
                    scopes[index] = refreshed
                    scope = refreshed
                    if getattr(scope, "archive_close_claimed", False):
                        return True
                else:
                    return True
            else:
                return True
        archive_revision = getattr(scope, "archive_revision", 0)
        if (
            scope.archived
            and getattr(scope, "archive_close_requested_revision", None) == archive_revision
        ):
            return True
    archived_scopes = [scope for scope in scopes if scope.archived]
    if not archived_scopes:
        return False
    if not allow_inflight_spawn_without_close:
        return True
    host_store = getattr(request.app.state, "host_store", None)
    if host_store is None:
        return True
    for scope in archived_scopes:
        if scope.host_id is None:
            return True
        try:
            host = await asyncio.to_thread(host_store.get_host, scope.host_id)
        except Exception:
            _logger.warning(
                "Could not load CLI retention policy for archived session %s; "
                "using legacy user-work gate",
                scope.id,
                exc_info=True,
            )
            return True
        if (
            host is None
            or host.cli_retention_policy is None
            or host.cli_retention_policy.close_on_archive
        ):
            return True
    return False


async def _persist_subagent_start_with_archive_fence(
    factory: Any, *args: Any, **kwargs: Any
) -> Any:
    """Translate the store's atomic archive-vs-child result to a 409."""
    try:
        return await factory(*args, **kwargs)
    except ConversationArchiveClosingError as exc:
        raise OmnigentError(
            "Session is being archived. Unarchive it before starting new work.",
            code=ErrorCode.CONFLICT,
        ) from exc


class _DeletionClaimLease:
    """Keep a DB deletion claim until all shielded cleanup workers settle."""

    def __init__(
        self,
        conversation_store: ConversationStore,
        session_id: str,
        token: str,
    ) -> None:
        self._conversation_store = conversation_store
        self._session_id = session_id
        self._token = token
        self._workers: set[asyncio.Task[Any]] = set()
        self._release_task: asyncio.Task[None] | None = None
        self._heartbeat_task: asyncio.Task[None] | None = None

    def start_heartbeat(self) -> None:
        """Renew the claim until cleanup settles or ownership is lost."""
        if self._heartbeat_task is None:
            self._heartbeat_task = asyncio.create_task(self._heartbeat())

    async def _heartbeat(self) -> None:
        while True:
            await asyncio.sleep(DELETION_CLAIM_HEARTBEAT_INTERVAL_S)
            try:
                renewed = await asyncio.to_thread(
                    self._conversation_store.renew_conversation_deletion,
                    self._session_id,
                    self._token,
                    claimed_at=int(time.time()),
                )
            except Exception:
                _logger.warning(
                    "Failed to renew deletion claim for session %s",
                    self._session_id,
                    exc_info=True,
                )
                continue
            if not renewed:
                return

    async def run(self, awaitable: Any) -> Any:
        """Shield one cleanup operation from request-task cancellation."""
        worker = asyncio.create_task(awaitable)
        self._workers.add(worker)
        return await asyncio.shield(worker)

    async def to_thread(self, func: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Any:
        """Run a synchronous cleanup while retaining its worker identity."""
        return await self.run(asyncio.to_thread(func, *args, **kwargs))

    def _ensure_release_task(self) -> asyncio.Task[None]:
        if self._release_task is None:
            self._release_task = asyncio.create_task(self._release_when_settled())
        return self._release_task

    async def _release_when_settled(self) -> None:
        if self._workers:
            await asyncio.gather(*self._workers, return_exceptions=True)
        if self._heartbeat_task is not None:
            self._heartbeat_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._heartbeat_task
        await asyncio.to_thread(
            self._conversation_store.release_conversation_deletion,
            self._session_id,
            self._token,
        )

    async def release(self) -> None:
        """Release idempotently after every started worker is done."""
        await asyncio.shield(self._ensure_release_task())

    def schedule_release(self) -> None:
        """Outer-task completion fallback; stale recovery covers loop shutdown."""
        with contextlib.suppress(RuntimeError):
            self._ensure_release_task()


# Sentinel default for ``_post_event_impl``'s ``acting_user_id`` override:
# ``None`` is a legal user id in no-auth mode, so "not given" needs its own
# value distinct from every legal argument.
_ACTING_USER_ID_UNSET: Any = object()

# POST /events types that arrive per streamed chunk — the harness echoing its
# own live output back. Their per-call audit row is pure noise (the content is
# already on the SSE-event logger), so the envelope is suppressed for them.
_TRANSIENT_AUDIT_EVENT_TYPES = frozenset(
    {
        _EXTERNAL_NATIVE_SUBAGENT_SNAPSHOT_TYPE,
        _EXTERNAL_OUTPUT_TEXT_DELTA_TYPE,
        _EXTERNAL_OUTPUT_REASONING_DELTA_TYPE,
        _EXTERNAL_TOOL_OUTPUT_DELTA_TYPE,
        _EXTERNAL_SESSION_USAGE_TYPE,
        _EXTERNAL_PULL_REQUESTS_TYPE,
    }
)

_METADATA_OBSERVATION_EVENT_TYPES = frozenset(
    {
        "message",
        _SLASH_COMMAND_TYPE,
        _RETRY_SESSION_TYPE,
        _EXTERNAL_SESSION_STATUS_TYPE,
        _SUBAGENT_STATUS_TYPE,
    }
)


# Bounds the side-chat source walk; nested side chats rarely go past a few levels.
_MAX_SIDE_CHAT_SOURCE_DEPTH = 16


def _relaunch_connect_timeout_s(*, acknowledged: bool) -> float:
    """Seconds a relaunch waits for its runner to connect.

    :param acknowledged: Whether the host confirmed it spawned the runner.
    :returns: The base relaunch budget (30 s), doubled for a confirmed spawn.
    """
    if acknowledged:
        return _HOST_RELAUNCH_RUNNER_CONNECT_TIMEOUT_S * _ACKNOWLEDGED_RELAUNCH_CONNECT_FACTOR
    return _HOST_RELAUNCH_RUNNER_CONNECT_TIMEOUT_S


def _is_batchable_external_item(event: SessionEventInput) -> bool:
    """
    Whether a batch entry can skip :func:`_post_event_impl` and be appended
    with its neighbors, which is the shape the claude-native forwarder posts.

    User messages and shell inputs need pending-input settlement; slash commands
    need title seeding. Entries carrying ``created_by`` or ``tools`` also stay
    per-entry so their validation is not duplicated here.
    """
    if (
        event.type != _EXTERNAL_CONVERSATION_ITEM_TYPE
        or event.created_by is not None
        or event.tools
        # A child-history recovery item keeps its per-entry replay-cursor checks.
        or "recovery_after" in event.data
        or any(key in event.data for key in _RETIRED_SERVER_OWNED_EVENT_KEYS)
        or any(
            key in event.data
            for key in ("peer_message_id", "peer_delivery", "peer_delivery_start")
        )
        or (
            isinstance(event.data.get("item_data"), dict)
            and "peer_message_id" in event.data["item_data"]
        )
    ):
        return False
    item_type = event.data.get("item_type")
    item_data = event.data.get("item_data")
    is_user_message = (
        item_type == "message" and isinstance(item_data, dict) and item_data.get("role") == "user"
    )
    is_shell_input = (
        item_type == "terminal_command"
        and isinstance(item_data, dict)
        and item_data.get("kind") == "input"
    )
    return (
        item_type not in {"slash_command", "error"} and not is_user_message and not is_shell_input
    )


def _rejected_reply(item_id: str, reason: str) -> dict[str, Any]:
    """The accepted reply for a message consumed into a turn that failed before any harness
    ran: it is queued, with its item, and ``rejected`` with the reason, so a sender that
    needs the prompt to run (the composer's /loop first run) doesn't count it as sent."""
    return {"queued": True, "item_id": item_id, "rejected": True, "reason": reason}


def _event_body_too_large() -> HTTPException:
    """Build the shared error for an oversized session-event request."""
    return HTTPException(
        status_code=400,
        detail="session event request exceeds the 10 MiB limit",
    )


# A compaction boundary's optional stable identity, bounded like an external
# item's ``source_id``.
_COMPACTION_SOURCE_ID_MAX_CHARS = 256


def _compaction_source_id(data: Mapping[str, Any]) -> str | None:
    """
    Validate and return a ``compaction`` event's optional stable source id.

    Producers that can post one compaction boundary more than once — the
    claude-native and codex-native forwarders after a retried POST or a
    replayed native turn — send the boundary's own identity so the second
    post is recognised as the same compaction.

    :param data: The event's ``data`` payload, e.g.
        ``{"summary": ..., "last_item_id": ..., "source_id": "summary-uuid"}``.
    :returns: The stripped source id, or ``None`` when the event carries none.
    :raises OmnigentError: If one is present but not a non-empty string of at
        most :data:`_COMPACTION_SOURCE_ID_MAX_CHARS` characters.
    """
    source_id = data.get("source_id")
    if source_id is None:
        return None
    if (
        not isinstance(source_id, str)
        or not source_id.strip()
        or len(source_id) > _COMPACTION_SOURCE_ID_MAX_CHARS
    ):
        raise OmnigentError(
            "compaction source_id must be a non-empty string up to "
            f"{_COMPACTION_SOURCE_ID_MAX_CHARS} characters",
            code=ErrorCode.INVALID_INPUT,
        )
    return source_id.strip()


def _compaction_item_id(session_id: str, source_id: str) -> str:
    """
    Return the store id one compaction boundary's source identity derives.

    The id is stable across repeated posts of the same boundary, so a replayed
    Codex turn or a retried forwarder POST finds the existing row instead of
    appending a second compaction. Same derivation shape as the store's
    ``_idempotent_item_id``, with the session id keeping two sessions' equal
    source ids apart.

    :param session_id: Session/conversation the boundary belongs to.
    :param source_id: The boundary's vendor-side identity, e.g.
        ``"0f1e2d3c:0:compact_summary"``.
    :returns: A 32-char lowercase hex item id.
    """
    key = json.dumps([session_id, f"compaction:{source_id}"])
    return hashlib.sha256(key.encode()).hexdigest()[:32]


class _PendingWorkReport(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)

    session_id: str
    runner_id: str
    handoffs: int = Field(ge=0)
    reported_at: int = Field(ge=0, le=2**63 - 1)
    async_calls: int = Field(ge=0)
    sub_agents: int = Field(ge=0)
    queued_inputs: int = Field(ge=0)
    next_timer_at: float | None = Field(default=None, ge=0)
    user_terminals: int = Field(default=0, ge=0)


class _SessionEventBodyLimitRoute(APIRoute):
    """Reject oversized event bodies before FastAPI parses them."""

    async def handle(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Enforce the encoded request limit from headers and ASGI chunks."""
        if scope["type"] != "http":
            await super().handle(scope, receive, send)
            return

        content_length = Headers(scope=scope).get("content-length")
        if content_length is not None:
            try:
                declared_bytes = int(content_length)
            except ValueError:
                declared_bytes = 0
            if declared_bytes > MAX_SESSION_EVENT_REQUEST_BYTES:
                raise _event_body_too_large()

        received_bytes = 0

        async def receive_bounded() -> Message:
            nonlocal received_bytes
            message = await receive()
            if message["type"] == "http.request":
                received_bytes += len(message.get("body", b""))
                if received_bytes > MAX_SESSION_EVENT_REQUEST_BYTES:
                    raise _event_body_too_large()
            return message

        await super().handle(scope, receive_bounded, send)


def _retry_recovery_lock(session_id: str) -> asyncio.Lock:
    """Return the process-local lock coordinating one session's retry."""
    lock = _retry_recovery_locks.get(session_id)
    if lock is None:
        lock = asyncio.Lock()
        _retry_recovery_locks[session_id] = lock
    return lock


def _evict_retry_recovery_task(
    flight: _RetryFlight,
    completed_task: asyncio.Task[dict[str, bool | str]],
) -> None:
    """Evict a settled retry task without disturbing a newer attempt."""
    if _retry_recovery_tasks.get(flight) is completed_task:
        _retry_recovery_tasks.pop(flight, None)
    if not completed_task.cancelled():
        completed_task.exception()


async def _raise_if_runner_on_another_replica(
    conv: Conversation,
    app_state: Any,
    conversation_store: ConversationStore,
) -> None:
    """
    Re-address a routing miss instead of treating the runner as gone.

    A runner tunnel registers on the replica holding its host, so a bound
    runner whose tunnel is absent here while that host is live elsewhere means
    the request landed on the wrong replica. That holds for a sub-agent child
    too: it is served by its host-bound ancestor's runner (see
    :func:`routing_host_id`). Raising ``WRONG_REPLICA`` makes the client
    re-address rather than heal or relaunch against this replica's registry.

    :param conv: Session row whose runner client could not be resolved here.
    :param app_state: ``request.app.state`` — supplies the host registry and
        the host store.
    :param conversation_store: Store used to resolve a sub-agent's ancestors.
    :raises WrongReplicaError: When the routing host is live on another
        replica.
    """
    host_registry = getattr(app_state, "host_registry", None)
    host_store = getattr(app_state, "host_store", None)
    if host_registry is None or host_store is None:
        return
    host_id = await asyncio.to_thread(routing_host_id, conv, conversation_store)
    if host_id is None or host_registry.get(host_id) is not None:
        return
    host = await asyncio.to_thread(host_store.get_host, host_id)
    if host is not None and host_is_live(host):
        raise WrongReplicaError("session runner is on another replica", host_id=host_id)


async def _raise_if_runner_re_tunnelled_to_another_replica(
    session_id: str,
    runner_id: str | None,
    conversation_store: ConversationStore,
) -> None:
    """
    Re-address a rollout miss where the runner re-tunnelled to a sibling replica.

    Re-reads runner liveness after the connect waits and raises ``WRONG_REPLICA``
    only when the row's binding is unchanged and its ``runner_last_seen`` is
    fresh and newer than this process's own last write — i.e. a sibling replica
    the runner reconnected to during a rollout. The host-level
    :func:`_raise_if_runner_on_another_replica` can miss this window because the
    host's liveness has not re-settled when the message lands; the runner stamp
    settles first.

    Bounded worst case: if the replica that held the tunnel died ungracefully
    (no ``clear_runner_liveness``) and the runner did not reconnect anywhere,
    the stale stamp stays fresh for up to ``RUNNER_LIVENESS_TTL_S``; callers
    retry on ``WRONG_REPLICA`` for that window before the real failure surfaces.

    :param session_id: Session/conversation identifier.
    :param runner_id: Runner id being classified (captured before the wait).
    :param conversation_store: Store used to re-read the fresh runner stamp.
    :raises WrongReplicaError: When the bound runner's liveness stamp is fresh
        evidence written by another replica, naming the session's routing host.
    :raises OmnigentError: ``WRONG_REPLICA`` for the same miss when no host is
        bound anywhere in the session's chain.
    """
    if runner_id is None:
        return
    fresh = await asyncio.to_thread(conversation_store.get_conversation, session_id)
    if fresh is None:
        return
    # Reuse the shared freshness+binding classifier: it only counts the row when
    # it is still bound to ``runner_id`` (a concurrent relaunch rebinds without
    # clearing the stamp) and the stamp is fresh and newer than this replica's
    # own last write — i.e. written by a live sibling.
    if _runner_live_on_another_replica_from_conversations(
        [fresh], runner_id, last_liveness_stamp(runner_id)
    ):
        host_id = await asyncio.to_thread(routing_host_id, fresh, conversation_store)
        if host_id is not None:
            raise WrongReplicaError(
                "session runner re-tunnelled to another replica", host_id=host_id
            )
        raise OmnigentError(
            "session runner re-tunnelled to another replica; retry",
            code=ErrorCode.WRONG_REPLICA,
        )


def _borrows_parent_runner(conversation_store: ConversationStore, conv: Conversation) -> bool:
    """
    Report whether a session runs on its parent's runner rather than its own.

    A child co-located on its parent's runner may still carry a host binding,
    so ``host_id`` alone cannot tell the runner's owner from a borrower.

    :param conversation_store: Store used to read the parent row.
    :param conv: The session row to classify.
    :returns: ``True`` when the parent is bound to the same runner.
    """
    if conv.runner_id is None or conv.parent_conversation_id is None:
        return False
    parent = conversation_store.get_conversation(conv.parent_conversation_id)
    return parent is not None and parent.runner_id == conv.runner_id


async def _session_offline_host_id(
    conv: Conversation,
    app_state: Any,
    conversation_store: ConversationStore,
) -> str | None:
    """
    Return the session's user-run routing host when it has no live tunnel.

    Called after a send found no runner to use and the host never took a
    launch. A host that is not connected cannot start a runner, so the failure
    is an offline host rather than a runner that failed to start. Managed
    sandboxes are excluded (the server wakes those itself and the user cannot
    start them), as is a host whose row still reads live, which can only be
    connected to another replica.

    Side chats and sub-agents can inherit their host from an ancestor, so the
    routing host is authoritative rather than only ``conv.host_id``.

    :param conv: The session row whose send failed.
    :param app_state: ``request.app.state`` — supplies the host registry and
        the host store.
    :param conversation_store: Store used to resolve an inherited routing host.
    :returns: The offline user-run host id, or ``None`` when the session has no
        such host.
    """
    host_id = conv.host_id
    if host_id is None:
        host_id = await asyncio.to_thread(routing_host_id, conv, conversation_store)
    if host_id is None:
        return None
    host_registry = getattr(app_state, "host_registry", None)
    if host_registry is None or host_registry.get(host_id) is not None:
        return None
    host_store = getattr(app_state, "host_store", None)
    if host_store is None:
        return host_id
    host = await asyncio.to_thread(host_store.get_host, host_id)
    if host is None or host.sandbox_provider is not None or host_is_live(host):
        return None
    return host_id


def _host_offline_message() -> str:
    """Return the failure text for a send that found its session's host offline."""
    return (
        "The host for this session is offline. "
        f"Start it with `{cli_invocation()} host` (or reconnect it) and send the message again."
    )


def _hostless_runner_gone_message(
    conv: Conversation, agent: NativeCodingAgent | None, *, side_chat: bool = False
) -> str:
    """Return the refusal text for a send whose host-less runner is gone.

    :param conv: The session that owns the runner: the session itself, or the
        source session of a side chat.
    :param agent: The owner's native coding agent, or ``None`` when unknown.
    :param side_chat: Whether the send was to a side chat of ``conv``.
    :returns: The user-facing refusal text.
    """
    message = "No host can restart this session's runner, so your message was not sent."
    if side_chat:
        message = (
            "This side chat runs on its source session's runner, and no host can "
            "restart it, so your message was not sent."
        )
    if agent is None:
        return f"{message} Resume the session from the machine that ran it."
    return (
        f"{message} Resume it from the machine that ran it with "
        f"`{cli_invocation()} {agent.key} --resume {conv.id}`, then send the message again."
    )


async def _unrecoverable_side_chat_source(
    conv: Conversation,
    conversation_store: ConversationStore,
    runner_router: RunnerRouter | None,
) -> Conversation | None:
    """Return a side chat's source session when its runner is still unreachable.

    Called after side-chat recovery found no runner. The source's binding then
    decides how the send fails: a host-less source can't be relaunched, and a
    source whose host is offline waits for that host.

    :param conv: The session whose send found no runner.
    :param conversation_store: Store used to read the source session.
    :param runner_router: Router used to check the source's runner.
    :returns: The source session, or ``None`` when ``conv`` is not a side chat,
        the source is gone, or the source's runner is reachable.
    """
    source_id = _side_chat_source_id(conv)
    if source_id is None:
        return None
    source = await asyncio.to_thread(conversation_store.get_conversation, source_id)
    if source is None:
        return None
    if await _get_runner_client(source_id, runner_router, conversation=source) is not None:
        return None
    return source


# A client that keeps an unsent message and resends it when the host is back
# sets this header; the server then refuses instead of recording a failed turn.
HOST_OFFLINE_HOLD_HEADER = "x-omnigent-hold-when-host-offline"


def _client_holds_host_offline_sends(headers: Mapping[str, str]) -> bool:
    """Report whether the posting client resends a message after its host reconnects."""
    return headers.get(HOST_OFFLINE_HOLD_HEADER, "").lower() == "on"


def _host_offline_hold_message() -> str:
    """Return the refusal text for a send the client holds until the host reconnects."""
    return "The host for this session is offline. Your message will be sent when it reconnects."


def _refuse_offline_host_send(
    *,
    headers: Mapping[str, str],
    session_id: str,
    runner_id: str | None,
    host_id: str,
    waited_s: float,
) -> Never:
    """Refuse an unconsumed send using the caller's supported retry contract."""
    client_holds = _client_holds_host_offline_sends(headers)
    outcome = "host_offline_held" if client_holds else "host_offline_refused"
    _logger.info(
        "Host %s is offline; refusing the send for session %s",
        host_id,
        session_id,
        extra=debug_event(
            "runner_client_wait",
            session_id=session_id,
            runner_id=runner_id,
            host_id=host_id,
            outcome=outcome,
            attempts=0,
            waited_s=round(waited_s, 3),
        ),
    )
    if client_holds:
        raise OmnigentError(_host_offline_hold_message(), code=ErrorCode.HOST_OFFLINE)
    raise OmnigentError(_host_offline_message(), code=ErrorCode.RUNNER_UNAVAILABLE)


async def _resume_codex_side_chat(
    *,
    request: Request,
    conv: Conversation,
    conversation_store: ConversationStore,
    runner_router: RunnerRouter | None,
    user_id: str | None,
    permission_store: PermissionStore | None,
) -> Conversation:
    """Use a live side thread or restore it through its parent."""
    from omnigent.harnesses.claude_native.bridge import url_component

    if (
        conv.parent_conversation_id is not None
        and conv.runner_id is not None
        and not is_session_closed(conv.labels, conv.title)
    ):
        parent = await asyncio.to_thread(
            conversation_store.get_conversation, conv.parent_conversation_id
        )
        if (
            parent is not None
            and parent.runner_id == conv.runner_id
            and await _get_runner_client(parent.id, runner_router, conversation=parent) is not None
        ):
            return conv
    runner_client, conv = await _recover_side_chat_runner_via_source(
        conv,
        request=request,
        app_state=request.app.state,
        conversation_store=conversation_store,
        runner_router=runner_router,
        user_id=user_id,
        permission_store=permission_store,
        raise_host_refusal=True,
    )
    if runner_client is None:
        raise OmnigentError(
            "No runner is available to resume this side chat.", code=ErrorCode.RUNNER_UNAVAILABLE
        )
    if not is_session_closed(conv.labels, conv.title):
        return conv
    assert conv.parent_conversation_id is not None
    await _recover_retry_session(
        request=request,
        session_id=conv.parent_conversation_id,
        conversation_store=conversation_store,
        runner_router=runner_router,
        user_id=user_id,
        permission_store=permission_store,
    )
    # Parent initialization can advance its runner generation.
    runner_client, conv = await _recover_side_chat_runner_via_source(
        conv,
        request=request,
        app_state=request.app.state,
        conversation_store=conversation_store,
        runner_router=runner_router,
        user_id=user_id,
        permission_store=permission_store,
        raise_host_refusal=True,
    )
    if runner_client is None:
        raise OmnigentError(
            "The side chat's runner changed while reconnecting. Try again.",
            code=ErrorCode.RUNNER_UNAVAILABLE,
        )
    assert conv.parent_conversation_id is not None
    try:
        response = await runner_client.post(
            f"/v1/sessions/{url_component(conv.parent_conversation_id)}/events",
            json={"type": "codex_side_chat_resume", "codex_side_session_id": conv.id},
        )
    except (httpx.HTTPError, ConnectionError, TimeoutError) as exc:
        raise OmnigentError(
            "The side chat could not reconnect to its runner. Try again.",
            code=ErrorCode.RUNNER_UNAVAILABLE,
        ) from exc
    try:
        payload = response.json()
    except ValueError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    resumed = response.status_code == 200 and payload.get("resumed") is True
    if response.status_code >= 400:
        from omnigent.server.routes._sessions.orchestration import _codex_side_chat_runner_error

        raise _codex_side_chat_runner_error(response)
    if not resumed:
        raise OmnigentError(
            "This runner cannot resume side chats. Update the host and restart the session.",
            code=ErrorCode.RUNNER_UNAVAILABLE,
        )
    if is_session_closed(conv.labels, conv.title):
        if conv.title != title_without_closed_marker(conv.title):
            await asyncio.to_thread(
                conversation_store.update_conversation,
                conv.id,
                title=title_without_closed_marker(conv.title),
            )
        await asyncio.to_thread(conversation_store.delete_label, conv.id, CLOSED_LABEL_KEY)
        refreshed = await asyncio.to_thread(conversation_store.get_conversation, conv.id)
        if refreshed is None:
            raise _session_not_found()
        conv = refreshed
    return conv


def _queue_operations_from_event(data: Mapping[str, Any]) -> list[pending_inputs.QueueOperation]:
    """
    Parse an ``external_queue_operations`` payload.

    :param data: Event data, e.g. ``{"operations": [{"operation": "popAll",
        "content": "Then summarize", "timestamp": "2026-11-05T09:45:15.794Z"}]}``.
    :returns: The queue records in transcript order.
    :raises OmnigentError: ``INVALID_INPUT`` for a malformed payload.
    """
    raw_operations = data.get("operations")
    if not isinstance(raw_operations, list):
        raise OmnigentError(
            "external_queue_operations requires a list data.operations",
            code=ErrorCode.INVALID_INPUT,
        )
    operations: list[pending_inputs.QueueOperation] = []
    for raw in raw_operations:
        timestamp = raw.get("timestamp", "") if isinstance(raw, dict) else None
        if (
            not isinstance(raw, dict)
            or not isinstance(raw.get("operation"), str)
            or not isinstance(raw.get("content"), str)
            or not isinstance(timestamp, str)
        ):
            raise OmnigentError(
                "external_queue_operations entries require string operation and "
                "content, and an optional string timestamp",
                code=ErrorCode.INVALID_INPUT,
            )
        operations.append(
            pending_inputs.QueueOperation(
                operation=raw["operation"], content=raw["content"], timestamp=timestamp
            )
        )
    return operations


_PANE_EDIT_ERRORS = frozenset(
    {
        "claude_native_queued_message_edit_not_started",
        "claude_native_queued_message_edit_failed",
        ErrorCode.CLAUDE_NATIVE_QUEUED_MESSAGE_EDIT_INCOMPLETE,
    }
)
# Runners built before queued edits hand the event to the harness, which refuses it.
_PRE_EDIT_RUNNER_ERRORS = frozenset({"no_live_harness", "no_harness"})
_AMBIGUOUS_EDIT_MESSAGE = (
    "Another queued message has the same text, so this one can't be edited here. "
    "Edit it in the terminal."
)


async def _settle_partial_queue_edit(
    conversation_store: ConversationStore, session_id: str, payload: object
) -> None:
    if not isinstance(payload, dict) or not isinstance(
        attempt_id := payload.get("attempt_id"), str
    ):
        raise OmnigentError(
            "Queue edit outcome requires an attempt id.", code=ErrorCode.INVALID_INPUT
        )
    plan = pending_inputs.queue_recovery_by_attempt(session_id, attempt_id)
    if plan is None:
        return
    pending_id, recoverable = plan
    restored = payload.get("confirmed_edit") is True
    unsent = payload.get("unsent")
    uncertain = payload.get("uncertain")
    lost = (
        {key: False for key in unsent if isinstance(key, str)} if isinstance(unsent, list) else {}
    )
    if isinstance(uncertain, str):
        lost[uncertain] = True
    for key, unconfirmed in lost.items():
        identity = recoverable.get(key)
        if identity is None or (identity[0] == pending_id and restored):
            continue
        input_id, delivery_attempt_id = identity
        code = (
            "native_input_delivery_uncertain"
            if unconfirmed
            else ErrorCode.CLAUDE_NATIVE_QUEUED_MESSAGE_EDIT_INCOMPLETE
        )
        settled = await _settle_lost_runner_input(
            conversation_store,
            session_id,
            input_id,
            code,
            claim_outcome=unconfirmed,
            expected_attempt_id=delivery_attempt_id,
            reported_error=ErrorData(
                source="execution",
                code=code,
                message=(
                    "Claude may have received this message. Check before resending."
                    if unconfirmed
                    else "Claude did not put this message back in its queue."
                ),
            ),
        )
        if not settled:
            current = pending_inputs.delivery_attributes_for(session_id, input_id)
            if current.get("delivery_attempt_id") == delivery_attempt_id:
                raise OmnigentError(
                    "Couldn't persist the queue edit outcome.", code=ErrorCode.RUNNER_UNAVAILABLE
                )
    if restored:
        edit = pending_inputs.confirm_queued_edit(session_id, pending_id, attempt_id=attempt_id)
        if edit is not None:
            _publish_input_edited(session_id, edit)
    elif any(identity[0] == pending_id for key, identity in recoverable.items() if key in lost):
        pending_inputs.cancel_queued_edit(session_id, pending_id, attempt_id=attempt_id)
    pending_inputs.forget_queue_recovery(session_id, attempt_id)


async def _edit_queued_native_message(
    session_id: str,
    conv: Conversation,
    data: Mapping[str, Any],
    *,
    author: str | None,
    runner_router: RunnerRouter | None,
    agent_store: AgentStore,
    agent_cache: AgentCache | None,
) -> None:
    """
    Replace a queued claude-native message with edited text in its pane.

    The pane's queue records report the edit back through
    ``external_queue_operations``; once the runner confirms the edit, any
    part those records have not applied yet is applied here.

    :param session_id: Session id, e.g. ``"conv_abc123"``.
    :param conv: The session's conversation.
    :param data: Event data, e.g. ``{"pending_id": "pending_a1b2c3",
        "content": "Then summarize the logs"}``.
    :param author: Attributed identity of the editor, e.g.
        ``"alice@example.com"``; only the message's sender may edit it.
    :param runner_router: The session's runner router.
    :param agent_store: Agent store used to resolve the harness.
    :param agent_cache: Agent cache used to resolve the harness.
    :raises OmnigentError: ``INVALID_INPUT`` for a malformed payload or a
        non-claude-native session, ``FORBIDDEN`` for someone else's message,
        ``CONFLICT`` when the message is no longer queued or shares its text
        with another queued message, ``RUNNER_CAPABILITY_MISMATCH`` when the
        runner predates queued edits, and ``RUNNER_UNAVAILABLE`` when an
        earlier edit of it is unsettled or the pane edit failed or went
        unconfirmed.
    """
    from omnigent.server.routes.sessions.routes_core import _runner_reply_field

    pending_id = data.get("pending_id")
    content = data.get("content")
    if (
        not isinstance(pending_id, str)
        or not isinstance(content, str)
        or not pending_inputs.is_claude_queue_edit_text(content)
    ):
        raise OmnigentError(
            "queued_message_edit requires string data.pending_id and a plain-text prompt.",
            code=ErrorCode.INVALID_INPUT,
        )
    harness = await _native_pane_harness(conv, agent_store=agent_store, agent_cache=agent_cache)
    if harness != "claude-native":
        raise OmnigentError(
            "Queued messages can only be edited in Claude Code sessions.",
            code=ErrorCode.INVALID_INPUT,
        )
    attempt_id = secrets.token_hex(16)
    try:
        original = pending_inputs.plan_queued_edit(
            session_id, pending_id, content, author=author, attempt_id=attempt_id
        )
    except pending_inputs.QueuedEditForbidden:
        raise OmnigentError(
            "You can only edit queued messages you sent.", code=ErrorCode.FORBIDDEN
        ) from None
    except pending_inputs.QueuedEditAmbiguous:
        raise OmnigentError(_AMBIGUOUS_EDIT_MESSAGE, code=ErrorCode.CONFLICT) from None
    except pending_inputs.QueuedEditInProgress:
        # Not CONFLICT, which tells the client not to retry the edit.
        raise OmnigentError(
            "An earlier edit of this message is still being applied. Try again shortly.",
            code=ErrorCode.RUNNER_UNAVAILABLE,
        ) from None
    if original is None:
        raise OmnigentError("This message is no longer queued.", code=ErrorCode.CONFLICT)
    recoverable = pending_inputs.queue_recovery_candidates(session_id)
    pending_inputs.remember_queue_recovery(session_id, pending_id, attempt_id, recoverable)
    result = await _forward_session_change_to_runner(
        session_id,
        runner_router,
        {
            "type": _QUEUED_MESSAGE_EDIT_TYPE,
            "original": original,
            "replacement": content,
            "recoverable": {key: identity[1] for key, identity in recoverable.items()},
            "attempt_id": attempt_id,
        },
        timeout_s=_TUI_INJECT_FORWARD_TIMEOUT_S,
        conversation=conv,
    )
    if result is not None and result.status_code == 200:
        edit = pending_inputs.confirm_queued_edit(session_id, pending_id, attempt_id=attempt_id)
        if edit is not None:
            _publish_input_edited(session_id, edit)
        return
    if result is None:
        # The pane may still take the edit, so the plan stays to attribute its late queue records.
        raise OmnigentError(
            "Couldn't confirm the edit with the terminal. It may still apply.",
            code=ErrorCode.RUNNER_UNAVAILABLE,
        )
    runner_error = _runner_reply_field(result.body, "error")
    error = runner_error if isinstance(runner_error, str) else None
    old_runner = result.status_code == 422 or error in _PRE_EDIT_RUNNER_ERRORS
    # A 204 is a runner without this claude-native session, which never touched the pane.
    if (
        old_runner
        or result.status_code < 500
        or error == "claude_native_queued_message_edit_not_started"
        or error == "queued_message_edit_not_dispatched"
    ):
        pending_inputs.cancel_queued_edit(session_id, pending_id, attempt_id=attempt_id)
    if old_runner:
        raise OmnigentError(
            "This session's runner can't edit queued messages. Update omnigent on its host, "
            "or edit the message in the terminal.",
            code=ErrorCode.RUNNER_CAPABILITY_MISMATCH,
        )
    if error == "queued_message_missing":
        raise OmnigentError("This message is no longer queued.", code=ErrorCode.CONFLICT)
    if error == "queued_message_ambiguous":
        raise OmnigentError(_AMBIGUOUS_EDIT_MESSAGE, code=ErrorCode.CONFLICT)
    if error == "queued_message_edit_not_dispatched":
        raise OmnigentError(
            "The terminal was unreachable. Try editing the queued message again.",
            code=ErrorCode.RUNNER_UNAVAILABLE,
        )
    message = "Couldn't edit the queued message in the terminal."
    # Only the pane edit's own errors carry a detail written for the person.
    detail = _runner_reply_field(result.body, "detail") if error in _PANE_EDIT_ERRORS else None
    if isinstance(detail, str) and detail.strip():
        message = f"{message} {detail.strip()}"
    code = (
        ErrorCode.CLAUDE_NATIVE_QUEUED_MESSAGE_EDIT_INCOMPLETE
        if error == ErrorCode.CLAUDE_NATIVE_QUEUED_MESSAGE_EDIT_INCOMPLETE
        else ErrorCode.RUNNER_UNAVAILABLE
    )
    raise OmnigentError(message, code=code)


async def _recover_retry_session(
    *,
    request: Request,
    session_id: str,
    conversation_store: ConversationStore,
    runner_router: RunnerRouter | None,
    user_id: str | None,
    permission_store: PermissionStore | None,
) -> dict[str, bool | str]:
    """Recover runner/terminal readiness without creating transcript input."""
    await require_session_scope(request, session_id)
    conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
    if conv is None:
        raise _session_not_found()

    original_runner_id = conv.runner_id
    runner_client = await _get_runner_client(session_id, runner_router)
    was_connected = runner_client is not None
    runner_relaunched = False
    terminal_ready_from_init = False
    if runner_client is None:
        await _raise_if_runner_on_another_replica(conv, request.app.state, conversation_store)
        runner_client, conv = await ensure_runner_connected(
            session_id=session_id,
            conv=conv,
            request=request,
            app_state=request.app.state,
            conversation_store=conversation_store,
            runner_router=runner_router,
            raise_host_refusal=True,
        )
        if runner_client is None:
            runner_client, conv = await _recover_side_chat_runner_via_source(
                conv,
                request=request,
                app_state=request.app.state,
                conversation_store=conversation_store,
                runner_router=runner_router,
                user_id=user_id,
                permission_store=permission_store,
                raise_host_refusal=True,
            )
        if runner_client is None:
            raise OmnigentError(
                "No runner is available to recover this session.",
                code=ErrorCode.RUNNER_UNAVAILABLE,
            )
        runner_relaunched = conv.runner_id != original_runner_id
    startup = session_inputs(request.app)
    saved_inputs = (
        await asyncio.to_thread(conversation_store.list_pending_inputs, session_id)
        if startup
        else []
    )
    terminal_ready_from_init = await _ensure_runner_session_initialized(
        session_id,
        conv,
        runner_client,
        conversation_store,
        initializer=getattr(request.app.state, "runner_session_initializer", None),
        suppress_recovery_turn=was_connected or bool(saved_inputs),
        require_success=True,
        trigger="retry_session",
    )
    # Initialization resolves the session's model and rewrites its resolution
    # labels; report failures against the row it left behind.
    refreshed = await asyncio.to_thread(conversation_store.get_conversation, session_id)
    if refreshed is not None:
        conv = refreshed

    if await asyncio.to_thread(_is_native_terminal_session, conv):
        # A cached init response cannot prove that a connected runner's pane still exists.
        if was_connected or not terminal_ready_from_init:
            terminal_outcome = await _ensure_native_terminal_ready(
                runner_client,
                session_id,
                conv,
                persist_resource_event=False,
                runner_router=runner_router,
            )
            if terminal_outcome.error is not None:
                from omnigent.server.model_resolution import annotate_mapped_model_error

                raise OmnigentError(
                    annotate_mapped_model_error(
                        terminal_outcome.error.message,
                        conv.labels,
                        conv.model_override,
                        code=terminal_outcome.error.code,
                    ),
                    code=ErrorCode.RUNNER_UNAVAILABLE,
                )
        await _ensure_runner_relay_ready(
            session_id,
            conv.runner_id,
            runner_client,
            conversation_store,
            conversation=conv,
        )
        return {
            "queued": False,
            "recovered": True,
            "recovery": "runner_relaunched" if runner_relaunched else "native_terminal_ready",
        }

    if runner_relaunched:
        await _ensure_runner_relay_ready(
            session_id,
            conv.runner_id,
            runner_client,
            conversation_store,
            conversation=conv,
        )
        return {"queued": False, "recovered": True, "recovery": "runner_relaunched"}

    return {"queued": False, "recovered": False, "recovery": "already_connected"}


async def _retry_session_single_flight(
    *,
    request: Request,
    session_id: str,
    conversation: Conversation | None,
    conversation_store: ConversationStore,
    runner_router: RunnerRouter | None,
    user_id: str | None,
    permission_store: PermissionStore | None,
) -> dict[str, bool | str]:
    """Share one in-flight recovery attempt across concurrent callers.

    A side chat's recovery depends on the caller's access to its source and
    ownership of the source's runner, so it is shared only by one caller's
    concurrent requests.
    """
    is_side_chat = conversation is not None and _side_chat_source_id(conversation) is not None
    flight: _RetryFlight = (session_id, user_id if is_side_chat else None)
    lock = _retry_recovery_lock(session_id)
    async with lock:
        task = _retry_recovery_tasks.get(flight)
        if task is None:
            task = asyncio.create_task(
                _recover_retry_session(
                    request=request,
                    session_id=session_id,
                    conversation_store=conversation_store,
                    runner_router=runner_router,
                    user_id=user_id,
                    permission_store=permission_store,
                )
            )
            _retry_recovery_tasks[flight] = task
            task.add_done_callback(
                lambda completed_task: _evict_retry_recovery_task(flight, completed_task)
            )
    return await asyncio.shield(task)


async def _cross_host_subagent_parent(
    conv: Conversation,
    conversation_store: ConversationStore,
) -> Conversation | None:
    """
    Return the parent when *conv* is a sub-agent running on another host.

    A cross-host member child runs on its own host's runner, so
    its terminal status cannot be delivered into the parent inbox the way a
    co-located child's is; the parent's runner owns that inbox. ``None`` for a
    top-level session, a hostless child, or a child on its parent's host.

    :param conv: The child conversation the status edge belongs to.
    :param conversation_store: Store used to read the parent row.
    :returns: The parent conversation when the child is cross-host, else
        ``None``.
    """
    parent_id = conv.parent_conversation_id
    if conv.kind != "sub_agent" or parent_id is None:
        return None
    parent = await asyncio.to_thread(conversation_store.get_conversation, parent_id)
    if parent is None:
        return None
    # Compare effective hosts: a hostless-row parent under a host-bound root
    # shares that root's runner, so a child placed on the same host is not
    # cross-host and must not be forwarded to a second runner.
    child_host, parent_host = await asyncio.to_thread(
        lambda: (
            effective_host_id(conversation_store, conv),
            effective_host_id(conversation_store, parent),
        )
    )
    if child_host == parent_host:
        return None
    return parent


async def _forward_subagent_terminal_to_parent_runner(
    child_conv: Conversation,
    parent_conv: Conversation,
    runner_router: RunnerRouter | None,
    tunnel_registry: Any,
    forward_body: dict[str, Any],
) -> _RunnerForwardResult | None:
    """
    POST a child's terminal status to the PARENT's runner.

    The event keeps the child id, so the parent runner's
    ``external_session_status`` handler rebuilds the work entry from the
    server and enqueues the result in the parent inbox — the same delivery a
    co-located child gets from its shared runner.

    :param child_conv: The child whose terminal edge to deliver.
    :param parent_conv: The child's parent, whose runner owns the inbox.
    :param runner_router: Router used to resolve the parent's runner client.
    :param tunnel_registry: Runner-tunnel registry used to await the parent
        runner's (re)connect, or ``None`` in test setups.
    :param forward_body: The ``external_session_status`` event body.
    :returns: The parent runner's HTTP result, or ``None`` when no live parent
        runner could be resolved.
    """
    if parent_conv.runner_id is None:
        return None
    client = await _wait_for_runner_client(
        parent_conv.id,
        runner_router,
        tunnel_registry,
        runner_id=parent_conv.runner_id,
        timeout_s=_SUBAGENT_FORWARD_RECONNECT_WAIT_S,
    )
    if client is None:
        return None
    try:
        resp = await client.post(
            f"/v1/sessions/{child_conv.id}/events",
            json=forward_body,
            timeout=5.0,
        )
    except (httpx.HTTPError, ConnectionError):
        return None
    return _RunnerForwardResult(status_code=resp.status_code, body=resp.text)


class _RunnerNotBoundError(OmnigentError):
    """A runner sent events for a session that is now bound to another runner."""


@dataclass(frozen=True)
class _RunnerEventContext:
    """Authenticated tunnel identity for runner-originated external events."""

    app: Any
    headers: Headers
    user_id: str | None
    runner_id: str


_RUNNER_EVENT_TYPES = frozenset(
    {
        SDK_PEER_RECEIPT_EVENT,
        _EXTERNAL_CONVERSATION_ITEM_TYPE,
        _EXTERNAL_OUTPUT_TEXT_DELTA_TYPE,
        _EXTERNAL_SESSION_STATUS_TYPE,
        _EXTERNAL_SESSION_USAGE_TYPE,
        _EXTERNAL_PULL_REQUESTS_TYPE,
    }
)


def _event_touches_recent(
    event: SessionEventInput,
    ack: dict[str, bool | str | None] | None,
) -> bool:
    """
    Whether a processed event records the caller's last interaction.

    Only human-origin user messages and successful approvals / elicitation
    resolves count. A policy-denied message returns an ack with
    ``denied=True`` and is not an interaction.

    :param event: The submitted event.
    :param ack: The acknowledgement the event was processed into, or
        ``None`` when the event was persisted through the batch path.
    :returns: ``True`` when the event should stamp the recent-session label.
    """
    if event.type == "message" and event.data.get("role", "user") == "user":
        return not (ack or {}).get("denied")
    return event.type == _APPROVAL_TYPE


if TYPE_CHECKING:
    from omnigent.server.routes.sessions.routes_peer import PeerRoutes


# Inputs that can start a turn: each counts as in flight until its request
# ends, and is refused while ``/clear`` moves the session.
_TURN_STARTING_EVENT_TYPES = frozenset({"message", "session_message", _SLASH_COMMAND_TYPE})
_MCP_APP_MESSAGE_TYPE = "mcp_app_message"
# Also given ``in_flight``: a claude-sdk ``/compact`` runs a harness turn.
_IN_FLIGHT_EVENT_TYPES = _TURN_STARTING_EVENT_TYPES | {_COMPACT_TYPE, _MCP_APP_MESSAGE_TYPE}


def _ordinary_message(event: SessionEventInput) -> bool:
    """A typed message that cannot be a redirected wake, command or lone attachment."""
    if event.type != "message" or event.data.get("role", "user") != "user":
        return False
    content = event.data.get("content")
    if not isinstance(content, list):
        return False
    from omnigent.harnesses.codex_native.side_chat import side_chat_text_from_content

    text = side_chat_text_from_content(content).lstrip()
    return (
        bool(text)
        and not text.startswith("/")
        and not (_message_text(content) or "").startswith(_SUBAGENT_WAKE_PREFIX)
    )


def _legacy_side_chat_attachment(
    content: object,
    session_id: str,
    file_store: FileStore | None,
    artifact_store: ArtifactStore | None,
) -> bool:
    """Old Codex executors interpret a lone text attachment as a slash command."""
    from omnigent.harnesses.codex_native.side_chat import side_chat_question_from_text

    if not isinstance(content, list):
        return False
    blocks = [block for block in content if isinstance(block, dict)]
    if any(
        block.get("type") == "input_image"
        or (
            block.get("type") in {"text", "input_text"}
            and isinstance(block.get("text"), str)
            and block["text"]
        )
        for block in blocks
    ):
        return False
    if file_store is not None and artifact_store is not None:
        try:
            blocks = _resolve_message_content(
                blocks,
                file_store,
                artifact_store,
                session_id=session_id,
                defer_filesystem_files=True,
            )
        except (ValueError, KeyError) as exc:
            raise OmnigentError(
                "Could not read the attachment", code=ErrorCode.INVALID_INPUT
            ) from exc
    texts = []
    for block in blocks:
        if block.get("type") != "input_file":
            continue
        data = block.get("file_data")
        if not isinstance(data, str):
            return False
        try:
            parsed = parse_data_uri(data)
            if not parsed.mime_type.startswith("text/"):
                return False
            text = base64.b64decode(parsed.base64_payload).decode("utf-8", errors="replace")
        except (ValueError, binascii.Error):
            return False
        if text:
            texts.append(text)
    return len(texts) == 1 and side_chat_question_from_text(texts[0]) is not None


def register_events_routes(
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
    runner_exit_reports: RunnerExitReports | None = None,
    host_registry: HostRegistry | None = None,
    background_title_coordinator: BackgroundSessionTitleCoordinator | None = None,
    runner_tunnel_tokens: frozenset[str] | None = None,
    feature_flags: FeatureFlags | None = None,
    peer_message_store: PeerMessageStore | None = None,
    project_store: ProjectStore | None = None,
    app_state: Any | None = None,
    register_runner_ingest: Callable[[Callable[..., Awaitable[EventAckFrame]]], None]
    | None = None,
    register_startup_dispatch: Callable[[StartupDispatch], None] | None = None,
    clear_session_into_fresh_session: Callable[
        [Request, Conversation, Callable[[], Awaitable[None]]], Awaitable[str]
    ]
    | None = None,
) -> PeerRoutes:
    """Register the events, stream, and delete routes on router.

    :param clear_session_into_fresh_session: Continues a claude-sdk session in
        a fresh session on ``/clear`` and returns its id; ``None`` leaves
        claude-sdk ``/clear`` unsupported.
    """

    event_router = APIRouter(route_class=_SessionEventBodyLimitRoute)

    async def _verify_native_inventory(parent_id: str, binding: str) -> bool:
        # Only GET existing Host evidence. This does not ensure a runner,
        # resume a native thread, inject input or settle any child task.
        parent = await asyncio.to_thread(conversation_store.get_conversation, parent_id)
        if (
            parent is None
            or parent.archived
            or parent.runner_id != binding
            or _intentional_stop_sessions.get(parent_id) == binding
        ):
            return False
        client = await _get_runner_client(parent_id, runner_router, conversation=parent)
        if client is not None:
            await _read_native_subagent_probe(client, parent_id)
        return True

    def _native_inventory_changed(children: frozenset[str]) -> None:
        for child_id in children:
            _publish_child_status_to_parent(child_id, _session_status_cache.get(child_id))

    native_watchdog = NativeSubagentWatchdog(
        verify=_verify_native_inventory,
        changed=_native_inventory_changed,
    )
    router.add_event_handler("shutdown", native_watchdog.close)

    def _has_bound_runner_authority(
        request: Request | _RunnerEventContext | StartupInputContext, conv: Any
    ) -> bool:
        if isinstance(request, _RunnerEventContext):
            return conv.runner_id == request.runner_id
        token = (request.headers.get(RUNNER_TUNNEL_TOKEN_HEADER) or "").strip()
        if not token:
            return False
        runner_id = getattr(conv, "runner_id", None)
        return isinstance(runner_id, str) and token_bound_runner_id(token) == runner_id

    def _server_notice(request: Request | _RunnerEventContext | StartupInputContext) -> bool:
        """Whether *request* is the server's own runtime notice, live or replayed."""
        if isinstance(request, StartupInputContext):
            return request.runtime_notice
        return isinstance(request, Request) and getattr(request.state, "runtime_notice", False)

    def _reporting_runner_id(
        request: Request | _RunnerEventContext | StartupInputContext,
    ) -> str | None:
        """Return the runner that sent *request*, or ``None`` for a non-runner caller."""
        if isinstance(request, _RunnerEventContext):
            return request.runner_id
        token = (request.headers.get(RUNNER_TUNNEL_TOKEN_HEADER) or "").strip()
        return token_bound_runner_id(token) if token else None

    def _has_runner_created_by_authority(
        request: Request | _RunnerEventContext | StartupInputContext, conv: Any
    ) -> bool:
        if isinstance(request, _RunnerEventContext):
            return _has_bound_runner_authority(request, conv)
        token = (request.headers.get(RUNNER_TUNNEL_TOKEN_HEADER) or "").strip()
        if token and runner_tunnel_tokens is not None and token in runner_tunnel_tokens:
            return True
        return _has_bound_runner_authority(request, conv)

    async def _require_bound_runner_context(request: _RunnerEventContext, conv: Any) -> None:
        # Native Agent-tool mirrors share the owning parent's process;
        # their saved runner binding can lag behind a parent restart.
        ancestor = conv
        seen = {conv.id}
        while (
            ancestor.kind == "sub_agent"
            and ancestor.labels.get("omnigent.wrapper") == "claude-code-native-ui-subagent"
        ):
            if ancestor.parent_conversation_id is None or ancestor.parent_conversation_id in seen:
                ancestor = None
                break
            seen.add(ancestor.parent_conversation_id)
            ancestor = await asyncio.to_thread(
                conversation_store.get_conversation, ancestor.parent_conversation_id
            )
            if ancestor is None:
                break
        if ancestor is None or ancestor.runner_id != request.runner_id:
            raise _RunnerNotBoundError(
                "session is not bound to this runner", code=ErrorCode.FORBIDDEN
            )

    async def _authorized_conversation(
        request: Request | _RunnerEventContext | StartupInputContext,
        session_id: str,
        *,
        external_transcript: bool = False,
        acting_user_id: Any = _ACTING_USER_ID_UNSET,
    ) -> tuple[str | None, Any]:
        """Authorize event writes, reserving transcripts for owners and bound runners."""
        user_id = (
            acting_user_id
            if acting_user_id is not _ACTING_USER_ID_UNSET
            else request.user_id
            if isinstance(request, (_RunnerEventContext, StartupInputContext))
            else _get_user_id(request, auth_provider)
        )
        conv = None
        if external_transcript:
            conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
            if conv is None:
                raise _session_not_found()
            if isinstance(request, _RunnerEventContext):
                await _require_bound_runner_context(request, conv)
                return user_id, conv
            if _has_bound_runner_authority(request, conv):
                return user_id, conv
        require_owner = external_transcript or (
            isinstance(request, Request) and getattr(request.state, "require_owner", False)
        )
        access = await _require_access_and_level(
            user_id,
            session_id,
            LEVEL_OWNER if require_owner else LEVEL_EDIT,
            permission_store,
            conversation_store,
        )
        conv = access.conversation or conv
        if conv is None:
            conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
            if conv is None:
                raise _session_not_found()
        if isinstance(request, _RunnerEventContext):
            await _require_bound_runner_context(request, conv)
        return user_id, conv

    async def _record_touch(
        request: Request,
        session_id: str,
        user_id: str | None,
    ) -> None:
        """
        Stamp the caller's last interaction on the session's root.

        Human-origin only: a request carrying runner tunnel authority must not
        stamp. Best-effort — the label is advisory, so a lookup or write
        failure is logged and never fails the user's request.
        """
        try:
            conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
            if conv is None or _has_runner_created_by_authority(request, conv):
                return
            await _write_touched_label(conversation_store, conv, user_id)
        except Exception:
            _logger.warning(
                "Failed to resolve session %s for last-interaction touch",
                session_id,
                exc_info=True,
            )

    @event_router.post("/sessions/{session_id}/recovery/admit", include_in_schema=False)
    async def admit_recovery_turn(
        request: Request,
        session_id: str,
        recovery_id: str = Query(min_length=1, max_length=128),
    ) -> dict[str, bool]:
        _, conv = await _authorized_conversation(request, session_id, external_transcript=True)
        reporting_runner = _reporting_runner_id(request)
        if reporting_runner is not None and reporting_runner != conv.runner_id:
            raise OmnigentError("session is not bound to this runner", code=ErrorCode.FORBIDDEN)
        if conv.cancel_fenced_generation is not None:
            return {"admitted": False}
        recoverer = getattr(request.app.state, "host_session_recoverer", None)
        admitted = recoverer is not None and await asyncio.to_thread(
            recoverer.admit_turn, session_id, recovery_id
        )
        return {"admitted": admitted}

    @event_router.post(
        "/sessions/{session_id}/quota-resume/cancel",
        include_in_schema=False,
    )
    async def cancel_quota_resume(
        request: Request, session_id: str, expected: str
    ) -> dict[str, bool]:
        from omnigent.server.quota_resume import LABEL, QuotaCut, cancel_wait

        _, conv = await _authorized_conversation(request, session_id)
        cut = QuotaCut.read(conv.labels.get(LABEL))
        if cut is None or cut.id != expected:
            return {"cancelled": False}
        cancelled = await cancel_wait(conversation_store, conv, expected_id=cut.id)
        if cancelled is not None:
            code, message = cancelled.notice()
            _publish_status(
                session_id,
                "failed",
                ErrorDetail(code=code, message=message, title=message),
                failure_origin="quota_resume",
            )
        return {"cancelled": cancelled is not None}

    @event_router.post(
        "/sessions/{session_id}/events",
        # Internal event ingestion — hidden from the public API reference.
        include_in_schema=False,
        status_code=202,
        # response_model=None: the body is a small acknowledgement
        # dict, not a domain model.
        response_model=None,
    )
    async def post_event(
        request: Request,
        response: Response,
        session_id: str,
        body: SessionEventInput | list[SessionEventInput],
    ) -> dict[str, bool | str | None] | list[dict[str, bool | str | None]] | Response:
        """
        Route entry for :func:`_post_event_impl`.

        A single object preserves the existing API. A top-level JSON array is
        processed in order and returns one acknowledgement per event when all
        entries succeed. Batch execution is not atomic: if an entry fails,
        earlier entries remain applied, later entries are not attempted, and
        the error response does not include acknowledgements from earlier
        entries. Messages count as in flight for the whole request, including
        runner launch.

        A successful human user message or approval also stamps the caller's
        last-interaction label on the session's root (once per request); the
        runner, peer, and sweeper paths reach :func:`_post_event_impl`
        directly and never stamp.
        """
        from omnigent.server.subtree_cancel import strip_http_cancel_stamp

        if isinstance(body, list):
            if not body:
                raise OmnigentError(
                    "session event batch must not be empty",
                    code=ErrorCode.INVALID_INPUT,
                )
            if len(body) > MAX_SESSION_EVENT_BATCH_EVENTS:
                raise OmnigentError(
                    "session event batch exceeds the 100-event limit",
                    code=ErrorCode.INVALID_INPUT,
                )
        events = body if isinstance(body, list) else [body]
        timing_started_ns = (
            native_input_timing_start()
            if any(event.type == "message" for event in events)
            else None
        )
        user_id = _get_user_id(request, auth_provider)
        for event in events:
            event.data.pop("_input_approval_wait_seconds", None)
            strip_http_cancel_stamp(event.data)
        await require_session_events(request, session_id, events)
        # The retired protocol hook discards the harness. Ordinary sends already
        # authorize this same session in _post_event_core before any dispatch.
        if (isinstance(body, list) or not _ordinary_message(body)) and (
            request.headers.get("X-Omnigent-Permission-Tiers") != "1"
            or any(
                event.type in {"message", "approval", _MCP_APP_MESSAGE_TYPE} for event in events
            )
        ):
            from omnigent.server.permission_tiers import require_permission_protocol

            _, protocol_conv = await _authorized_conversation(
                request,
                session_id,
                external_transcript=events[0].type
                in (_EXTERNAL_CONVERSATION_ITEM_TYPE, _EXTERNAL_ASSISTANT_MESSAGE_TYPE),
            )
            require_permission_protocol(
                request,
                harness=await asyncio.to_thread(
                    _resolve_harness,
                    protocol_conv,
                    agent_store=agent_store,
                    agent_cache=agent_cache,
                ),
            )
        with contextlib.ExitStack() as in_flight:
            if isinstance(body, list):
                # A sub-agent transcript arrives as one array of up to 100 items with a
                # 10 s client timeout, and persisting it per entry on a store with
                # per-append overhead outlasts that. Each run of batchable entries is
                # authorized once and appended in one store call; every other entry
                # keeps the per-entry path, in order.
                acks: list[dict[str, bool | str | None]] = []
                touched = False
                try:
                    for batchable, run in itertools.groupby(body, key=_is_batchable_external_item):
                        if not batchable:
                            for event in run:
                                ack = await _post_event_impl(
                                    request,
                                    session_id,
                                    event,
                                    in_flight=in_flight
                                    if event.type in _IN_FLIGHT_EVENT_TYPES
                                    else None,
                                    scope_checked=True,
                                    timing_started_ns=timing_started_ns,
                                )
                                acks.append(ack)
                                touched = touched or _event_touches_recent(event, ack)
                            continue
                        await _authorized_conversation(
                            request, session_id, external_transcript=True
                        )
                        add_audit_attrs(event_type=_EXTERNAL_CONVERSATION_ITEM_TYPE)
                        persisted = await _persist_external_conversation_items(
                            session_id, list(run), conversation_store
                        )
                        acks.extend(
                            {"queued": False, "item_id": item_id, "replayed": replayed}
                            for item_id, replayed in persisted
                        )
                finally:
                    # A later entry's failure must not lose an earlier entry's
                    # touch; the original exception still propagates.
                    if touched:
                        await _record_touch(request, session_id, user_id)
                return acks
            try:
                ack = await _post_event_impl(
                    request,
                    session_id,
                    body,
                    in_flight=in_flight if body.type in _IN_FLIGHT_EVENT_TYPES else None,
                    timing_started_ns=timing_started_ns,
                )
            except SteerRefusedError as exc:
                from fastapi.responses import JSONResponse

                return JSONResponse(
                    status_code=exc.status_code,
                    content={
                        "error": "steer_ambiguous" if exc.status_code == 502 else "steer_refused",
                        "reason": exc.reason,
                        "detail": exc.detail,
                    },
                )
            except HTTPException as exc:
                waited = body.data.get("_input_approval_wait_seconds")
                if isinstance(waited, (int, float)) and waited > 0:
                    exc.headers = {
                        **(exc.headers or {}),
                        "X-Omnigent-Approval-Wait-Seconds": str(waited),
                    }
                raise
            if _event_touches_recent(body, ack):
                await _record_touch(request, session_id, user_id)
            waited = body.data.get("_input_approval_wait_seconds")
            if isinstance(waited, (int, float)) and waited > 0:
                response.headers["X-Omnigent-Approval-Wait-Seconds"] = str(waited)
            return ack

    async def _peer_post_event(
        request: Request,
        session_id: str,
        body: SessionEventInput,
        *,
        acting_user_id: Any = _ACTING_USER_ID_UNSET,
        require_init_success: bool = False,
        trusted_peer: bool = False,
    ) -> dict[str, bool | str | None]:
        with contextlib.ExitStack() as in_flight:
            return await _post_event_impl(
                request,
                session_id,
                body,
                in_flight=in_flight if body.type in _IN_FLIGHT_EVENT_TYPES else None,
                acting_user_id=acting_user_id,
                require_init_success=require_init_success,
                trusted_peer=trusted_peer,
                scope_checked=True,
            )

    async def _redirected_message(
        body: SessionEventInput,
        old_id: str,
        new_id: str,
    ) -> SessionEventInput:
        content = body.data.get("content")
        copied = []
        for block in content if isinstance(content, list) else []:
            file_id = block.get("file_id") if isinstance(block, dict) else None
            if isinstance(file_id, str) and file_id and file_store is not None:
                new_file_id = await asyncio.to_thread(
                    copy_succession_file, file_store, file_id, old_id, new_id
                )
                block = {**block, "file_id": new_file_id}
            copied.append(block)
        return body.model_copy(
            update={
                "data": {
                    **body.data,
                    "content": [
                        {"type": "input_text", "text": f"[Sent to previous session: /c/{old_id}]"},
                        *copied,
                    ],
                }
            }
        )

    async def _subagent_wake_successor(
        request: Request | _RunnerEventContext | StartupInputContext,
        session_id: str,
        body: SessionEventInput,
    ) -> str | None:
        """Return the successor a runner-posted sub-agent wake must reach.

        Only a runner-authenticated post (tunnel token bound to the addressed
        session or to its successor — the rotation clears the old binding) of
        a wake-notice text is redirected; any other post keeps today's path,
        as does a cycle in the succession chain.

        :param request: The incoming request carrying the tunnel header.
        :param session_id: The session the event was addressed to.
        :param body: The validated event.
        :returns: The successor id, *session_id* when not redirected, or
            ``None`` when the redirect applies but the successor has not
            released its held delivery yet (do not dispatch).
        """
        if body.type != "message" or body.data.get("role", "user") != "user":
            return session_id
        content = body.data.get("content")
        text = _message_text(content) if isinstance(content, list) else None
        if text is None or not text.startswith(_SUBAGENT_WAKE_PREFIX):
            return session_id
        addressed = await asyncio.to_thread(conversation_store.get_conversation, session_id)
        if addressed is None:
            return session_id
        successor_id = await asyncio.to_thread(
            resolve_succeeded_by, conversation_store, session_id
        )
        if successor_id == session_id:
            return session_id
        authorized = _has_runner_created_by_authority(request, addressed)
        if not authorized:
            successor = await asyncio.to_thread(conversation_store.get_conversation, successor_id)
            authorized = successor is not None and _has_runner_created_by_authority(
                request, successor
            )
        if not authorized:
            return session_id

        direct_id = addressed.labels.get(SUCCEEDED_BY_LABEL_KEY)
        if direct_id is not None:
            direct = await asyncio.to_thread(conversation_store.get_conversation, direct_id)
            if (
                direct is not None
                and _has_bound_runner_authority(request, direct)
                and is_requested_claude_transfer(addressed, direct)
            ):
                # This runner's inbox moves with the pane. Release owns its wake.
                return None
        if addressed.archived:
            from omnigent.server.session_collab import require_session_action_allowed

            await asyncio.to_thread(
                require_session_action_allowed,
                addressed,
                conversation_store,
                permission_store,
                getattr(request.app.state, "user_preferences_store", None),
                action="send",
                target=addressed,
            )

        def _chain_has_pre_release_link() -> bool:
            current = session_id
            for _ in range(_SUCCESSOR_MAX_HOPS):
                if current == successor_id:
                    return False
                conv = conversation_store.get_conversation(current)
                link = (
                    (conv.labels or {}).get(SUCCEEDED_BY_LABEL_KEY) if conv is not None else None
                )
                if not link:
                    return False
                receipt = conversation_store.get_succession(current, link)
                if receipt is not None and receipt.phase in ("moved", "rekeyed", "opened"):
                    return True
                current = link
            return False

        if await asyncio.to_thread(_chain_has_pre_release_link):
            # Re-key has not released the successor yet: the result this wake
            # announces is held for it, and its own release wakes it after the
            # opening exists. Dispatching now would start its turn first.
            return None
        return successor_id

    from omnigent.server.routes.sessions.peer_child_turn import classify_child_turn
    from omnigent.server.routes.sessions.routes_peer import (
        _SUCCESSOR_MAX_HOPS,
        register_peer_routes,
        resolve_succeeded_by,
    )

    peer = register_peer_routes(
        router,
        post_event_impl=_peer_post_event,
        conversation_store=conversation_store,
        permission_store=permission_store,
        auth_provider=auth_provider,
        liveness_lookup=liveness_lookup,
        runner_tunnel_tokens=runner_tunnel_tokens,
        feature_flags=feature_flags,
        peer_message_store=peer_message_store,
        runner_router=runner_router,
        agent_store=agent_store,
        host_registry=host_registry,
        app_state=app_state,
    )
    from omnigent.server.routes.sessions.routes_open import register_open_routes

    register_open_routes(
        router,
        peer=peer,
        project_store=project_store,
        conversation_store=conversation_store,
        agent_store=agent_store,
        runner_router=runner_router,
        permission_store=permission_store,
        auth_provider=auth_provider,
        runner_tunnel_tokens=runner_tunnel_tokens,
        feature_flags=feature_flags,
        host_registry=host_registry,
        agent_cache=agent_cache,
        file_store=file_store,
        artifact_store=artifact_store,
        background_title_coordinator=background_title_coordinator,
        peer_message_store=peer_message_store,
        app_state=app_state,
    )

    async def ingest_runner_batch(
        *,
        app: Any,
        headers: Headers,
        owner: str | None,
        runner_id: str,
        batch: EventBatchFrame,
    ) -> EventAckFrame:
        """Apply bounded, authenticated runner events through the HTTP event logic."""
        if len(batch.events) > 32 or len(encode_frame(batch).encode("utf-8")) > 256 * 1024:
            return EventAckFrame(batch.id, 0, "event batch exceeds count or size limit")
        request = _RunnerEventContext(app, headers, owner, runner_id)
        for index, payload in enumerate(batch.events):
            event_type = payload.get("type")
            if event_type not in _RUNNER_EVENT_TYPES:
                return EventAckFrame(batch.id, index, "event type is not allowed on runner tunnel")
            if event_type == _EXTERNAL_CONVERSATION_ITEM_TYPE:
                data = payload.get("data")
                if not isinstance(data, dict) or not isinstance(data.get("source_id"), str):
                    return EventAckFrame(batch.id, index, "source_id required for tunnel replay")
            try:
                from omnigent.server.subtree_cancel import strip_http_cancel_stamp

                body = SessionEventInput.model_validate(payload)
                strip_http_cancel_stamp(body.data)
                await _post_event_impl(request, batch.session_id, body)
            except _RunnerNotBoundError:
                # The session moved to another runner, which mirrors its own
                # transcript. Acknowledge this runner's late events as handled:
                # older runners turn any rejection into a session failure.
                _logger.info(
                    "Discarding events for session %s from runner %s it was moved off",
                    batch.session_id,
                    runner_id,
                    extra=debug_event(
                        "runner_event_batch_superseded",
                        session_id=batch.session_id,
                        runner_id=runner_id,
                        batch_id=batch.id,
                        batch_size=len(batch.events),
                        event_type=event_type,
                    ),
                )
                return EventAckFrame(batch.id, len(batch.events))
            except OmnigentError as exc:
                return EventAckFrame(
                    batch.id,
                    index,
                    exc.code,
                    retryable=exc.http_status in {408, 429} or exc.http_status >= 500,
                )
            except ValueError:
                return EventAckFrame(batch.id, index, "invalid session event")
            except Exception as exc:
                _logger.exception(
                    "Runner event ingestion failed for session %s",
                    batch.session_id,
                    extra=debug_event(
                        "runner_event_ingest_failed",
                        session_id=batch.session_id,
                        runner_id=runner_id,
                        batch_id=batch.id,
                        batch_size=len(batch.events),
                        applied_count=index,
                        event_type=event_type,
                        failure_stage="apply",
                        error_type=type(exc).__name__,
                        retryable=True,
                    ),
                )
                return EventAckFrame(batch.id, index, "ingest failed", retryable=True)
        return EventAckFrame(batch.id, len(batch.events))

    if register_runner_ingest is not None:
        register_runner_ingest(ingest_runner_batch)

    pull_request_store = server_prs.open_store(conversation_store)

    async def _end_run_pull_request_turn(
        app: Any, session_id: str, labels: Mapping[str, str]
    ) -> None:
        """End the run's PR attribution because a person wrote to the session.

        Also for a session the automation created, whose run label stays for its
        journal. A prompt still being dispatched keeps its run unless that run
        finished or its pending stamp went stale, as when clearing the label.
        """
        run_id = labels.get(SCHEDULED_TASK_RUN_LABEL_KEY)
        if not run_id or pull_request_store is None:
            return
        run_finished = False
        if SCHEDULED_TASK_PENDING_RUN_LABEL_PREFIX + run_id in labels:
            scheduled_store = getattr(getattr(app, "state", None), "scheduled_task_store", None)
            run = (
                await asyncio.to_thread(scheduled_store.get_run, run_id)
                if scheduled_store is not None
                else None
            )
            run_finished = run is not None and run.status not in {
                "scheduled",
                "starting",
                "running",
            }
        try:
            await asyncio.to_thread(
                pull_request_store.end_run_turn, session_id, run_id, run_finished=run_finished
            )
        except Exception:  # PR attribution must not block the message.
            _logger.warning(
                "Could not end a run's pull request attribution",
                exc_info=True,
                extra={"session_id": session_id},
            )

    async def _editable_side_chat_sources(user_id: str | None, conv: Conversation) -> list[str]:
        """Return the sessions a side chat was forked from, nearest first.

        Stops at the first source the reporter cannot edit, since a side chat
        needs only read access to its source.
        """
        sources: list[str] = []
        visited = {conv.id}
        current = conv
        while len(sources) < _MAX_SIDE_CHAT_SOURCE_DEPTH:
            labels = current.labels or {}
            source_id = labels.get(SIDE_CHAT_SOURCE_LABEL_KEY)
            if labels.get(SIDE_CHAT_LABEL_KEY) != "1" or not source_id or source_id in visited:
                break
            visited.add(source_id)
            try:
                access = await _require_access_and_level(
                    user_id, source_id, LEVEL_EDIT, permission_store, conversation_store
                )
            except OmnigentError:
                break
            source = access.conversation or await asyncio.to_thread(
                conversation_store.get_conversation, source_id
            )
            if source is None:
                break
            sources.append(source_id)
            current = source
        return sources

    async def _store_reported_pull_requests(
        request: Any,
        session_id: str,
        conv: Conversation,
        user_id: str | None,
        body: SessionEventInput,
    ) -> None:
        """Merge the PRs a runner discovered; the runner retries until this succeeds.

        A side chat's PRs are also linked to the sessions it was forked from.
        """
        if pull_request_store is None:
            return
        reports = server_prs.parse_reports(body.data.get("prs"))
        if not reports:
            return
        targets = [session_id, *await _editable_side_chat_sources(user_id, conv)]
        for target_id in targets:
            await require_session_scope(request, target_id)
        for target_id in targets:
            try:
                await asyncio.to_thread(pull_request_store.apply_report, target_id, reports)
            except UnreadablePullRequestsError:  # Retrying cannot help.
                _logger.warning(
                    "Ignoring reported pull requests for an unreadable document",
                    exc_info=True,
                    extra={"session_id": target_id},
                )

    async def _post_event_core(
        request: Request | _RunnerEventContext | StartupInputContext,
        session_id: str,
        body: SessionEventInput,
        in_flight: contextlib.ExitStack | None = None,
        *,
        acting_user_id: Any = _ACTING_USER_ID_UNSET,
        require_init_success: bool = False,
        trusted_peer: bool = False,
        scope_checked: bool = False,
        timing_started_ns: int | None = None,
    ) -> dict[str, bool | str | None]:
        """
        Submit a session event (input message, tool output,
        approval, or interrupt).

        Dispatches on ``body.type``:

        - ``"interrupt"`` cancels any active task and publishes a
          ``session.interrupted`` event. Bypasses item persistence.
        - ``"approval"`` resolves an outstanding elicitation
          in-band (see :func:`_dispatch_approval`).
        - ``"external_assistant_message"`` appends and streams an
          assistant message observed outside the Omnigent task runtime,
          without starting or steering a task.
        - ``"external_conversation_item"`` appends and streams a
          completed item observed outside the Omnigent task runtime,
          without starting or steering a task.
        - ``"external_output_text_delta"`` publishes a transient
          ``response.output_text.delta`` event observed outside the
          Omnigent task runtime, without persisting an item or starting /
          steering a task.
        - ``"external_tool_output_delta"`` publishes transient output for
          an in-progress function call without persisting an item.
        - ``"external_output_reasoning_delta"`` publishes a transient
          ``response.reasoning_text.delta`` event (preceded by one
          ``response.reasoning.started`` when ``data.started`` is true)
          observed outside the Omnigent task runtime, without persisting an
          item or starting / steering a task.
        - ``"external_session_interrupted"`` publishes a
          ``session.interrupted`` event observed outside the Omnigent task
          runtime, without persisting an item or starting / steering a
          task.
        - ``"external_elicitation_resolved"`` marks a native
          harness-originated elicitation as resolved elsewhere so
          subscribed clients clear the pending approval card.
        - ``"external_session_status"`` publishes a terminal-observed
          ``session.status`` edge without persisting an item or
          starting/steering a task.
        - ``"external_background_work"`` records whether work outlives the
          ended turn (``data.running`` boolean) for the sidebar only; it
          publishes no status edge.
        - ``"subagent.status"`` with ``data.idle=true`` publishes idle status
          for transcript inactivity without forwarding a completion
          to the runner.
        - ``"external_model_change"`` persists a terminal-observed
          model switch to ``model_override`` and publishes a
          ``session.model`` SSE event so the web picker reflects it.
        - ``"external_model_options"`` records the model catalog a native
          harness's extension reported (its live model registry) into a
          reload-surviving cache and publishes ``session.model_options`` so
          the web picker populates regardless of how the harness authenticated.
        - ``"external_reasoning_effort_change"`` persists a terminal-observed
          thinking-level switch to ``reasoning_effort`` and publishes a
          ``session.reasoning_effort`` SSE event so the web picker reflects it.
        - ``"external_codex_collaboration_mode_change"`` persists the
          Codex app-server collaboration mode kind as an internal session label
          (``omnigent.codex_native.collaboration_mode``).
        - ``"external_codex_approval_mode_change"`` persists Codex
          approval/sandbox ``terminal_launch_args``.
        - ``"stop_session"`` terminates the live session without
          deleting the conversation (owner-only). Forwarded
          harness-agnostically to the runner, which hard-kills the
          external process for harnesses that have one (claude-native
          kills its tmux pane) and 204s otherwise. Stop is non-sticky:
          it writes no persistent marker, so the next message
          auto-relaunches the session on its (still-online) host via
          the normal message-dispatch relaunch path.
        - ``"retry_session"`` reconnects or relaunches the existing runner
          and retries a failed saved startup input, if one is present.
        - ``"message"`` on an ``omnigent claude`` terminal session
          is forwarded to the bound runner for tmux injection only;
          the accepted prompt is persisted later when Claude records
          it in the terminal transcript.
        - Any other (item-typed) event is persisted into
          ``conversation_items`` via the legacy create-or-steer path
          (legacy persist path): if an active
          task is present, the item is delivered into its inbox;
          otherwise a new task is created and started. In both
          cases ``session.input.consumed`` fires with the persisted
          item's id.

        :param session_id: Session/conversation identifier.
        :param body: The validated :class:`SessionEventInput`.
        :param in_flight: When given, the session is marked as having a
            dispatch in flight once the caller is authorized, for the rest
            of the request.
        :param acting_user_id: When given (even ``None``), replaces the
            ``_get_user_id(request, auth_provider)`` call — the peer sweeper
            posts through a synthetic request with no auth headers, so it
            must supply the acting user (a resolved session owner, or
            ``None`` in no-permission-store mode) directly.
        :returns: ``{"queued": True, "item_id": "..."}`` for
            item-typed events, where ``item_id`` is the persisted
            conversation item id also emitted by
            ``session.input.consumed``; ``{"queued": False}`` for
            control and internal transient events.
        :raises OmnigentError: 404 if no session exists.
        """
        input_timing: Callable[[str], None] | None = None
        successor_id = await _subagent_wake_successor(request, session_id, body)
        if successor_id is None:
            return {"queued": False}
        session_id = successor_id
        # A report must not land on a replica that hands the session off before it is written.
        handoffs_at_request = handoff_count(session_id)
        start_fire_stage("owner_authorization", session_id=session_id)
        user_id, conv = await _authorized_conversation(
            request,
            session_id,
            acting_user_id=acting_user_id,
            external_transcript=body.type
            in (
                _EXTERNAL_CONVERSATION_ITEM_TYPE,
                _EXTERNAL_ASSISTANT_MESSAGE_TYPE,
            ),
        )
        authorized_conv = conv
        if not scope_checked:
            await require_session_events(request, session_id, [body])
        # A server notice with a checked receiver must not inherit ordinary
        # chat's redirect or cold-relaunch behavior after a concurrent move.
        notice_target = (
            getattr(request.state, "notice_target", None) if isinstance(request, Request) else None
        )
        if notice_target is not None and (
            notice_target != (session_id, conv.runner_id)
            or conv.archived
            or conv.labels.get(SUCCEEDED_BY_LABEL_KEY)
        ):
            return {"queued": False, "reason": "notice_target_changed"}
        stopped_only = (
            body.type == "message" and request.headers.get("X-Omnigent-If-Stopped") == "1"
        )
        if stopped_only:
            online = conv.host_id is None or conv.host_id in await asyncio.to_thread(
                session_live_state.online_liveness_hosts,
                getattr(request.app.state, "host_store", None),
            )
            activity = conv.task_board_liveness
            if (
                conv.archived
                or conv.labels.get(SUCCEEDED_BY_LABEL_KEY)
                or activity is None
                or derive_liveness(activity, now=time.time(), online=online)
                not in ("stopped", "failed")
            ):
                raise OmnigentError("The session is no longer stopped.", code=ErrorCode.CONFLICT)
        from omnigent.server.session_journal import require_current_workflow_run

        await require_current_workflow_run(conversation_store, session_id, body.workflow_run_id)
        if (
            committed_claude_transfer(conv)
            and body.type == "message"
            and body.data.get("is_meta") is True
        ):
            content = body.data.get("content")
            text = _message_text(content) if isinstance(content, list) else None
            if text is not None and text.startswith(_TIMER_WAKE_PREFIX):
                receipt = await asyncio.to_thread(
                    conversation_store.get_succession,
                    session_id,
                    conv.labels[SUCCEEDED_BY_LABEL_KEY],
                )
                if receipt is not None:
                    # Keep a one-shot firing registered until rekey inventories and cancels it.
                    return {
                        "queued": False,
                        "timer_delivery": "held" if receipt.phase == "moved" else "dropped",
                    }
        answer_id = None
        receipt = None
        from omnigent.server.subtree_cancel import (
            SUBTREE_CANCEL_REASON,
            parse_cancel_generation_stamp,
            parse_wake_generation,
            strip_client_cancel_keys,
            subtree_cancel_admission,
        )

        # Strip client cancel_*/subtree_* keys on every non-control event so
        # no client can smuggle runner-only cancel control fields.
        strip_client_cancel_keys(body.data)
        raw_wake_gen = body.data.pop("wake_generation", None)
        wake_generation = parse_wake_generation(raw_wake_gen)
        if wake_generation is not None and wake_generation < conv.cancel_generation:
            return {"queued": False, "reason": SUBTREE_CANCEL_REASON}
        carried_stamp = parse_cancel_generation_stamp(body.data)
        if carried_stamp is not None and carried_stamp < conv.cancel_generation:
            return {"queued": False, "reason": SUBTREE_CANCEL_REASON}
        if body.type in (
            "message",
            _SLASH_COMMAND_TYPE,
            "compact",
            "workflow_run",
            "workflow_resume",
        ):
            admitted_cancel_gen = subtree_cancel_admission(conv)
            if parse_cancel_generation_stamp(body.data) is None:
                body.data["_cancel_generation"] = admitted_cancel_gen
        if body.type in ("message", _SLASH_COMMAND_TYPE):
            from omnigent.server.permission_tiers import (
                PERMISSION_STATE_LABEL_KEY,
                pending_permission_switch,
            )

            if pending_permission_switch(conv.labels.get(PERMISSION_STATE_LABEL_KEY)):
                raise OmnigentError(
                    "Wait for permission switching or stop and reopen the session to recover.",
                    code=ErrorCode.CONFLICT,
                )
        if body.type == "message":
            answer_id = body.data.pop("workflow_answer", None)
            # Only the server's own notices and a bound runner may mark a runtime notice.
            claimed_notice = body.data.pop("runtime_notice", None) is True
            replayed_item = isinstance(request, StartupInputContext) and request.notice_item
            if (
                claimed_notice and (replayed_item or _has_bound_runner_authority(request, conv))
            ) or _server_notice(request):
                body.data["runtime_notice"] = True
            # Retired retry keys stay scrubbed so an older runner never sees caller values.
            for key in (
                "auto_retry",
                "retry_guard",
                "input_admission_required",
                "input_id",
                "input_generation",
                "_input_admission_required",
                "_final_wake",
                "_runtime_notice",
                "_approval_notice",
                "input_admission_deadline",
                "workflow_answer_digest",
            ):
                body.data.pop(key, None)
            service = getattr(request.app.state, "subagent_retry_admission", None)
            stable_input = body.data.get("stable_id")
            workflow_answer = (
                isinstance(answer_id, str)
                and answer_id.startswith("elicit_journal_")
                and len(answer_id) == len("elicit_journal_") + 32
                and stable_input == workflow_answer_input_id(answer_id)
                and body.data.get("role") == "user"
                and _has_runner_created_by_authority(request, conv)
            )
            if workflow_answer:
                body.data["workflow_answer"] = True
                if service is not None:
                    receipt = await asyncio.to_thread(service.journal.get_input, stable_input)
            if service is not None and (conv.parent_conversation_id or workflow_answer):
                body.data["_input_admission_required"] = True
            raw_content = body.data.get("content")
            notice_text = (
                raw_content
                if isinstance(raw_content, str)
                else (_message_text(raw_content) if isinstance(raw_content, list) else None)
            )
            runner_runtime_notice = (
                _has_runner_created_by_authority(request, conv)
                and not workflow_answer
                and AGENT_SESSION_HEADER not in request.headers
                and ORCHESTRATION_SOURCE_HEADER not in request.headers
                and (
                    body.data.get("is_meta") is True
                    or (
                        isinstance(notice_text, str)
                        and notice_text.lstrip().startswith("[System: ")
                    )
                )
            )
            if not body.data.get("peer_message_id") and (
                _server_notice(request)
                or runner_runtime_notice
                or (isinstance(request, StartupInputContext) and request.notice_turn)
            ):
                body.data["_runtime_notice"] = True
            raw_wake_meta = body.data.pop("subagent_wake_meta", None)
            if (
                isinstance(raw_wake_meta, dict)
                and isinstance(request, Request)
                and runner_runtime_notice
                and not workflow_answer
                and not body.data.get("peer_message_id")
                and body.data.get("is_meta") is not True
            ):
                from omnigent.db.db_models import current_workspace_id
                from omnigent.server.owner_wake import (
                    build_digest_text,
                    claim_digest_batch,
                    compute_auth_scope_key,
                    digest_stable_id,
                    enqueue_digest_item,
                    new_attempt_id,
                )
                from omnigent.server.user_preferences_store import read_child_idle_settings

                prefs_store = getattr(request.app.state, "user_preferences_store", None)
                settings_owner = user_id or await asyncio.to_thread(
                    collab_owner_for, conv, conversation_store, permission_store
                )
                ci_settings = await asyncio.to_thread(
                    read_child_idle_settings, prefs_store, settings_owner
                )
                window_s = ci_settings.normal_batch_window_s
                wake_status = str(raw_wake_meta.get("status") or "")
                has_deferred_approvals = raw_wake_meta.get("has_deferred_approvals") is True
                child_id = str(raw_wake_meta.get("child_id") or "")
                child_row = (
                    await asyncio.to_thread(conversation_store.get_conversation, child_id)
                    if child_id
                    else None
                )
                child_belongs_to_parent = (
                    child_row is not None and child_row.parent_conversation_id == session_id
                )
                now_s = int(time.time())
                child_has_approval = bool(
                    child_row is not None
                    and (
                        pending_elicitations.snapshot_for(child_id)
                        or (child_row.pending_elicitation_count or 0) > 0
                    )
                )
                parent_has_approval = bool(
                    pending_elicitations.snapshot_for(session_id)
                    or (conv.pending_elicitation_count or 0) > 0
                )
                detached_approval_blocked = False
                if (
                    window_s > 0
                    and child_belongs_to_parent
                    and not has_deferred_approvals
                    and not child_has_approval
                    and not parent_has_approval
                ):
                    try:
                        for target_id in (child_id, session_id):
                            detached_cards = await asyncio.to_thread(
                                conversation_store.list_detached_cards_for_session, target_id
                            )
                            if any(
                                card.kind == "approval"
                                and card.state == "pending"
                                and card.expires_at > now_s
                                for card in detached_cards
                            ):
                                detached_approval_blocked = True
                                break
                    except Exception:
                        _logger.warning(
                            "Could not check detached approvals for %s; bypassing batch",
                            session_id,
                            exc_info=True,
                        )
                        detached_approval_blocked = True
                if (
                    window_s > 0
                    and child_belongs_to_parent
                    and not has_deferred_approvals
                    and not child_has_approval
                    and not parent_has_approval
                    and not detached_approval_blocked
                    and wake_status
                    in {"completed", "failed", "stopped", "killed", "launch_unconfirmed"}
                ):
                    ws_id = current_workspace_id()
                    is_admin_flag = False
                    if permission_store is not None and user_id is not None:
                        try:
                            raw_admin = await asyncio.to_thread(permission_store.is_admin, user_id)
                            is_admin_flag = bool(effective_admin(raw_admin))
                        except Exception:
                            _logger.warning(
                                "Could not verify admin flag for %s; using isolated scope",
                                user_id,
                                exc_info=True,
                            )
                            is_admin_flag = True
                    privilege_scope = "admin" if is_admin_flag else "standard"
                    auth_scope = compute_auth_scope_key(
                        user_id, privilege_scope, workspace_id=ws_id
                    )
                    if wake_status == "completed":
                        seq, due_at = await asyncio.to_thread(
                            enqueue_digest_item,
                            conversation_store,
                            session_id,
                            child_id=child_id,
                            task_id=str(raw_wake_meta.get("work_id") or child_id),
                            attempt_id=str(raw_wake_meta.get("attempt_id") or ""),
                            occurred_at=int(raw_wake_meta.get("occurred_at") or now_s),
                            outcome=wake_status,
                            detail_ref=str(raw_wake_meta.get("detail_ref") or ""),
                            cancel_gen=conv.cancel_generation,
                            auth_scope_key=auth_scope,
                            workspace_id=ws_id,
                            window_s=window_s,
                            now=now_s,
                        )
                        sweeper = getattr(request.app.state, "child_idle", None)
                        if sweeper is not None and callable(getattr(sweeper, "nudge", None)):
                            sweeper.nudge()
                        return {
                            "queued": True,
                            "batched": True,
                            "batch_due_at": str(due_at),
                            "batch_seq": str(seq),
                            "forwarded": False,
                        }
                    # Lane 2: non-privileged prompt blocker safely piggybacks same-scope pending items.
                    delivery_id = new_attempt_id("dg")
                    claimed, overflow = await asyncio.to_thread(
                        claim_digest_batch,
                        conversation_store,
                        session_id,
                        auth_scope_key=auth_scope,
                        delivery_id=delivery_id,
                        parent_cancel_gen=conv.cancel_generation,
                    )
                    if claimed or overflow > 0:
                        orig_text = notice_text or ""
                        combined = build_digest_text(
                            [entry[2] for entry in claimed],
                            delivery_id=delivery_id,
                            overflow_count=overflow,
                            escalation_header=orig_text,
                        )
                        body.data["content"] = [{"type": "input_text", "text": combined}]
                        body.data["stable_id"] = digest_stable_id(delivery_id)
                        request.state._scc034_piggyback = (
                            delivery_id,
                            auth_scope,
                            overflow,
                            ws_id,
                            window_s,
                            now_s,
                        )
        check_side_chat = body.type == "message" and not _ordinary_message(body)
        opens_codex_side_chat = check_side_chat and await _opens_codex_side_chat(conv, body)
        if (
            check_side_chat
            and isinstance(request, Request)
            and await _native_pane_harness(conv) == "codex-native"
            and not await asyncio.to_thread(
                _is_session_owner,
                user_id,
                conv,
                auth_provider=auth_provider,
                permission_store=permission_store,
            )
            and (
                opens_codex_side_chat
                or await asyncio.to_thread(
                    _legacy_side_chat_attachment,
                    body.data.get("content"),
                    conv.id,
                    file_store,
                    artifact_store,
                )
            )
        ):
            raise OmnigentError(
                "Only the session's owner can start a side chat", code=ErrorCode.FORBIDDEN
            )
        start_fire_stage("input_validation", session_id=session_id)
        peer_message = body.type == "session_message"
        peer_origin: PeerInputOrigin | None = (
            request.peer_origin
            if isinstance(request, StartupInputContext)
            else getattr(request.state, "peer_origin", None)
            if isinstance(request, Request)
            else None
        )
        replay = peer_origin is not None
        queued_peer = (
            request.peer_producer
            if isinstance(request, StartupInputContext)
            else isinstance(request, Request) and getattr(request.state, "peer_producer", False)
        )
        if (
            queued_peer
            and peer_origin is None
            and getattr(request.app.state, "session_peer_reach_ready", False)
        ):
            raise OmnigentError("Missing peer input source", code=ErrorCode.FORBIDDEN)
        if peer_origin is not None and isinstance(request, (Request, StartupInputContext)):
            replay_id = (
                request.input_id
                if isinstance(request, StartupInputContext)
                else request.state.discussion_release["input_id"]
            )
            await asyncio.to_thread(
                resume_input, peer_message_store, session_id, peer_origin, replay_id, body.data
            )
            trusted_peer = peer_origin.peer_id is not None
        elif trusted_peer and isinstance(body.data.get("peer_message_id"), str):
            peer_id = body.data["peer_message_id"]
            release = (
                getattr(request.state, "discussion_release", None)
                if isinstance(request, Request)
                else None
            )
            if not (
                release
                and not getattr(request.app.state, "session_peer_reach_ready", False)
                and await asyncio.to_thread(
                    legacy_discussion_input,
                    peer_message_store,
                    session_id,
                    peer_id,
                    release["input_id"],
                )
            ):
                peer_origin = await asyncio.to_thread(
                    bind_peer_input, peer_message_store, session_id, peer_id
                )
        # A person writing to the session, not an agent, workflow or runner.
        human_input = (
            isinstance(request, Request)
            and not getattr(request.state, "runtime_notice", False)
            and not peer_message
            and peer_origin is None
            and body.workflow_run_id is None
            and not request.headers.get(ORCHESTRATION_SOURCE_HEADER)
            and not request.headers.get(RUNNER_TUNNEL_TOKEN_HEADER)
            and (
                (body.type == "message" and body.data.get("role", "user") == "user")
                or body.type == _SLASH_COMMAND_TYPE
            )
        )
        interactive_run_id = (
            conv.labels.get(SCHEDULED_TASK_RUN_LABEL_KEY)
            if human_input and not conv.labels.get(SCHEDULED_TASK_ORIGIN_LABEL_KEY)
            else None
        )
        if peer_message:
            if not isinstance(request, Request):
                raise OmnigentError(
                    "Session messages require a runner HTTP request", code=ErrorCode.FORBIDDEN
                )
            source = await asyncio.to_thread(
                require_orchestration_source,
                request,
                user_id,
                conversation_store,
                permission_store,
                target_id=session_id,
            )
            from omnigent.server.session_orchestration import orchestration_message

            message = body.data.get("message")
            ordinary_message = orchestration_message(source.id, message)
            assert isinstance(message, str)
            flags = feature_flags if feature_flags is not None else resolve_feature_flags()
            if flags.enabled(Feature.SESSION_PEER_MESSAGING):
                from omnigent.server.session_orchestration import (
                    orchestration_peer_acknowledgement,
                )
                from omnigent.server.user_preferences_store import read_collab_settings

                # Re-address before durable admission: retrying after a peer record
                # exists would collide with its duplicate and delivery fences.
                if await _get_runner_client(session_id, runner_router) is None:
                    await _raise_if_runner_on_another_replica(
                        conv, request.app.state, conversation_store
                    )
                settings = await asyncio.to_thread(
                    read_collab_settings,
                    getattr(request.app.state, "user_preferences_store", None),
                    user_id,
                )
                result = await peer.send(
                    sender=source,
                    receiver_id=session_id,
                    text=message,
                    correlation_id=None,
                    wait_seconds=settings.undelivered_ttl_s,
                    require_init_success=require_init_success,
                    request=request,
                )
                return cast(
                    dict[str, bool | str | None], orchestration_peer_acknowledgement(result)
                )
            body = ordinary_message
        # Inline peer delivery re-enters here with an ordinary message. Keep
        # upstream's source checks around runner startup and before persistence.
        peer_message = peer_message or (
            trusted_peer and ORCHESTRATION_SOURCE_HEADER in request.headers
        )
        if peer_message:
            source = await asyncio.to_thread(
                require_orchestration_source,
                cast(Request, request),
                user_id,
                conversation_store,
                permission_store,
                target_id=session_id,
            )
            if peer_origin is None:
                peer_origin = PeerInputOrigin(source_id=source.id, orchestration_user=user_id)

        async def check_reach() -> None:
            if peer_origin is None:
                return
            try:
                await asyncio.to_thread(
                    require_input_reach,
                    peer_origin,
                    session_id,
                    request.app.state,
                    conversation_store,
                    permission_store,
                    peer_message_store,
                )
            except OmnigentError:
                if replay:
                    await asyncio.to_thread(
                        settle_input,
                        peer_message_store,
                        session_id,
                        peer_origin,
                        refusal="peer_input_refused",
                    )
                raise

        if peer_origin is not None and (
            peer_origin.peer_id or not conv.labels.get(SUCCEEDED_BY_LABEL_KEY)
        ):
            await check_reach()
        if body.type == _MCP_APP_MESSAGE_TYPE:
            if conv.archived or conv.labels.get(SUCCEEDED_BY_LABEL_KEY):
                raise OmnigentError("The MCP App's session has ended", code=ErrorCode.CONFLICT)
            text = body.data.get("text")
            if (
                not isinstance(text, str)
                or not text.strip()
                or len(text) > 2000
                or any(not char.isprintable() and char not in "\n\t" for char in text)
                or any(line.lstrip().startswith(("!", "/", "<")) for line in text.splitlines())
            ):
                raise OmnigentError(
                    "MCP Apps accept plain chat text", code=ErrorCode.INVALID_INPUT
                )
            body = SessionEventInput(
                type="message",
                data={"role": "user", "content": [{"type": "input_text", "text": text}]},
            )
        if conv.labels.get(SUCCEEDED_BY_LABEL_KEY):
            target_id = await asyncio.to_thread(
                resolve_succeeded_by, conversation_store, session_id
            )
            observation = body.type.startswith("external_") or body.type in {
                _SUBAGENT_STATUS_TYPE,
                SDK_PEER_RECEIPT_EVENT,
            }
            if not observation:
                content = body.data.get("content")
                text = _message_text(content) if isinstance(content, list) else ""
                command = (text or "").strip().split(maxsplit=1)[0] if (text or "").strip() else ""
                is_message = body.type == "message" and body.data.get("role", "user") == "user"
                control = command in {
                    "/clear",
                    "/new",
                    "/compact",
                    "/model",
                    "/effort",
                    "/permissions",
                    "/permission",
                    "/interrupt",
                    "/stop",
                    "/sandbox",
                    "/approval-mode",
                    "/speed",
                    "/plan",
                    "/resume",
                    "/fork",
                }
                if not is_message or control or target_id == session_id:
                    raise SessionSupersededError(
                        target_id
                        if target_id != session_id
                        else conv.labels[SUCCEEDED_BY_LABEL_KEY]
                    )
                try:
                    parse_item_data(body.type, {"type": body.type, **body.data})
                except (ValueError, TypeError) as exc:
                    raise OmnigentError(
                        f"Invalid message payload: {exc}", code=ErrorCode.INVALID_INPUT
                    ) from exc
                if conv.archived and (
                    AGENT_SESSION_HEADER in request.headers
                    or RUNNER_TUNNEL_TOKEN_HEADER in request.headers
                ):
                    from omnigent.server.session_collab import require_session_action_allowed

                    await asyncio.to_thread(
                        require_session_action_allowed,
                        conv,
                        conversation_store,
                        permission_store,
                        getattr(request.app.state, "user_preferences_store", None),
                        action="send",
                        target=conv,
                    )
                await _authorized_conversation(request, target_id, acting_user_id=acting_user_id)
                redirected = await _redirected_message(body, session_id, target_id)
                # Carry an orchestration message's provenance to the successor:
                # the conversion above replaced the ``session_message`` that
                # marked it, so the forwarding call would skip the source
                # rechecks this pass already ran against the old id. Only a body
                # that passed ``require_orchestration_source`` sets it, and that
                # body carries no peer-delivery metadata, so nothing else is
                # trusted here.
                ack = await _post_event_impl(
                    request,
                    target_id,
                    redirected,
                    in_flight=in_flight,
                    acting_user_id=acting_user_id,
                    require_init_success=require_init_success,
                    trusted_peer=trusted_peer or peer_message,
                    timing_started_ns=timing_started_ns,
                )
                return {**ack, "redirected_to": ack.get("redirected_to") or target_id}
        native_shell_authorized = False
        if (
            body.type == "message"
            and shell_command_from_input(body.data.get("content")) is not None
            and await _native_pane_harness(conv) == "codex-native"
        ):
            # Direct native shell bypasses tool policies, like the environment shell route.
            await _require_access_and_level(
                user_id, session_id, LEVEL_OWNER, permission_store, conversation_store
            )
            native_shell_authorized = True
        # A chat-first agent may need a blocking spec lookup to identify its harness.
        if body.type == "message" and await asyncio.to_thread(_is_native_terminal_session, conv):
            if timing_started_ns is not None:
                input_timing = partial(
                    log_native_input_timing,
                    _logger,
                    "native_first_input_dispatch",
                    session_id,
                    body.data.get("stable_id"),
                    timing_started_ns,
                )
                input_timing("authorized_ingress")
            _logger.info(
                "Native input received before runner initialization",
                extra=debug_event(
                    "native_input_received",
                    session_id=session_id,
                    runner_id=conv.runner_id,
                    turn_id=None,
                    user_id=None,
                    input_received_at_ms=time.time_ns() // 1_000_000,
                    **input_attributes({"input_stable_id": body.data.get("stable_id")}),
                ),
            )
        if body.type in {
            _EXTERNAL_CODEX_APPROVAL_MODE_CHANGE_TYPE,
            _EXTERNAL_PERMISSION_MODE_CHANGE_TYPE,
        } and not _has_bound_runner_authority(request, conv):
            # Owner-authenticated local forwarders also report native settings.
            await _require_access_and_level(
                user_id, session_id, LEVEL_OWNER, permission_store, conversation_store
            )
        nested_item = body.data.get("item_data")
        if "sdk_peer_delivery" in body.data and (
            body.type != _EXTERNAL_SESSION_STATUS_TYPE
            or not _has_bound_runner_authority(request, conv)
        ):
            raise OmnigentError(
                "SDK peer terminal metadata requires the current bound runner",
                code=ErrorCode.FORBIDDEN,
            )
        if any(key in body.data for key in _RETIRED_SERVER_OWNED_EVENT_KEYS):
            raise OmnigentError("Startup metadata is server-owned", code=ErrorCode.FORBIDDEN)
        if any(
            key in body.data
            for key in (
                "discussion_capability",
                "discussion_wake",
                "_discussion_capability",
                "discussion_release",
            )
        ):
            raise OmnigentError("Discussion capability is server-owned", code=ErrorCode.FORBIDDEN)
        if not trusted_peer and (
            any(
                key in body.data
                for key in ("peer_message_id", "peer_delivery", "peer_delivery_start")
            )
            or (isinstance(nested_item, dict) and "peer_message_id" in nested_item)
        ):
            raise OmnigentError("Peer delivery metadata is server-owned", code=ErrorCode.FORBIDDEN)
        if body.type == SDK_PEER_RECEIPT_EVENT:
            receipt_token = (request.headers.get(RUNNER_TUNNEL_TOKEN_HEADER) or "").strip()
            receipt_runner = (
                request.runner_id
                if isinstance(request, _RunnerEventContext)
                else token_bound_runner_id(receipt_token)
                if receipt_token
                else None
            )
            if not conv.runner_id or receipt_runner != conv.runner_id:
                raise OmnigentError(
                    "SDK receipts require the bound runner", code=ErrorCode.FORBIDDEN
                )
            try:
                identity = SDKPeerInput.from_metadata(
                    {key: body.data.get(key) for key in ("peer_id", "attempt_id")}, ""
                )
                outcome = body.data.get("outcome")
                if outcome not in ("accepted", "refused", "unknown"):
                    raise ValueError("Invalid SDK peer outcome")
            except ValueError as exc:
                raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from exc
            if peer_message_store is not None:
                record = await asyncio.to_thread(peer_message_store.get, identity.peer_id)
                attempt = sdk_attempt(record.reason) if record is not None else None
                receipt_accepted = bool(
                    record is not None
                    and record.receiver_session_id == session_id
                    and record.state == "delivered"
                    and attempt == (identity.attempt_id, "accepted")
                    and outcome == "accepted"
                )
                if (
                    record is not None
                    and record.receiver_session_id == session_id
                    and record.state == "delivering"
                    and attempt is not None
                    and attempt[0] == identity.attempt_id
                    and attempt[1] in ("wait", "unknown")
                ):
                    from omnigent.sdk_peer_delivery import sdk_attempt_delivery

                    attempt_delivery = sdk_attempt_delivery(record.reason)
                    phases: dict[str, AttemptPhase] = {
                        "accepted": "accepted",
                        "refused": "refused",
                        "unknown": "unknown",
                    }
                    phase = phases[outcome]
                    next_state = (
                        "failed"
                        if outcome == "refused" and attempt_delivery == "steer"
                        else {
                            "accepted": "delivered",
                            "refused": "queued",
                            "unknown": "delivering",
                        }[outcome]
                    )
                    moved = await asyncio.to_thread(
                        peer_message_store.transition,
                        record.id,
                        next_state,
                        sdk_attempt_reason(
                            identity.attempt_id,
                            phase,
                            released=(record.reason or "").startswith("released:"),
                            delivery=attempt_delivery,
                        ),
                        ("delivering",),
                        expected_reason=record.reason,
                        expected_receiver_id=session_id,
                        accepted=outcome == "accepted",
                    )
                    receipt_accepted = bool(moved and outcome == "accepted")
                if receipt_accepted and record is not None:
                    from omnigent.server.routes.sessions.routes_peer import (
                        _sender_agent_name,
                        _sender_project_id,
                        format_peer_envelope,
                    )

                    sender = await asyncio.to_thread(
                        conversation_store.get_conversation, record.sender_session_id
                    )
                    envelope = format_peer_envelope(
                        sender_session_id=record.sender_session_id,
                        sender_title=sender.title if sender is not None else None,
                        sender_agent_name=_sender_agent_name(sender, agent_store)
                        if sender is not None
                        else "session",
                        sender_project_id=_sender_project_id(sender)
                        if sender is not None
                        else None,
                        ref=record.ref,
                        peer_id=record.id,
                        text=record.text,
                    )
                    persisted = await asyncio.to_thread(
                        conversation_store.append,
                        session_id,
                        [
                            NewConversationItem(
                                type="message",
                                response_id=f"peer_{identity.attempt_id}",
                                stable_id=identity.attempt_id,
                                data=MessageData(
                                    role="user",
                                    content=[{"type": "input_text", "text": envelope}],
                                    peer_message_id=record.id,
                                ),
                            )
                        ],
                    )
                    if not persisted[0].deduplicated:
                        _publish_input_consumed(session_id, persisted[0])
            return {"queued": False}
        starts_turn = body.type in _TURN_STARTING_EVENT_TYPES or (
            body.type == _COMPACT_TYPE
            and await asyncio.to_thread(
                _resolve_harness, conv, agent_store=agent_store, agent_cache=agent_cache
            )
            == "claude-sdk"
        )
        # Checked and marked with no await between, so an input and a
        # ``/clear`` moving the session cannot both proceed. Covers saved
        # startup inputs too, which are dispatched without ``in_flight``.
        # Any compact would work on the original chat, so none runs mid-move.
        if (starts_turn or body.type == _COMPACT_TYPE) and _session_is_moving(session_id):
            raise OmnigentError(
                "This chat is moving to a new session; "
                + (
                    "run /compact there."
                    if body.type == _COMPACT_TYPE
                    else "send the message there."
                ),
                code=ErrorCode.CONFLICT,
            )
        if in_flight is not None and starts_turn:
            if stopped_only and (
                _session_is_starting(session_id)
                or _session_status_from_cache(session_id, conv.live_status)
                not in ("idle", "failed")
            ):
                raise OmnigentError("The session is no longer stopped.", code=ErrorCode.CONFLICT)
            # Marked only after authorization, so an unauthorized caller
            # cannot flip a session to "running" even transiently.
            in_flight.enter_context(_mark_dispatch_in_flight(session_id))
        created_by = _attribution_user(user_id)
        body_created_by = _attribution_user(body.created_by)
        if body_created_by is not None:
            if not _has_runner_created_by_authority(request, conv):
                raise OmnigentError(
                    "created_by is reserved for runner-originated session events",
                    code=ErrorCode.FORBIDDEN,
                )
            try:
                await _require_access_and_level(
                    body_created_by,
                    session_id,
                    LEVEL_EDIT,
                    permission_store,
                    conversation_store,
                )
            except OmnigentError:
                pass
            else:
                created_by = body_created_by
        if body.type == "message" and body.data.get("workflow_answer") is True:
            # The admission journal must prove it consumed this exact workflow
            # answer under the effective actor, even before a native mirror arrives.
            digest = hashlib.sha256(
                json.dumps(
                    [answer_id, created_by, body.data.get("content")],
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode()
            ).hexdigest()
            body.data["workflow_answer_digest"] = digest
            if receipt is not None:
                if (
                    receipt.target_id != session_id
                    or receipt.kind != "human"
                    or receipt.payload.get("workflow_answer_digest") != digest
                ):
                    raise HTTPException(409, "Input identity already names a different delivery")
                if receipt.state == "accepted":
                    return {"queued": True, "forwarded": True}
        # Validate event type at the route boundary. Anything not in
        # ``_ALLOWED_EVENT_TYPES`` is a client mistake — failing here
        # is far better than silently persisting an item the agent
        # loop will only crash on later when ``parse_item_data`` runs
        # against the payload (rule 15 — fail loud).
        if body.type not in _ALLOWED_EVENT_TYPES:
            raise OmnigentError(
                f"Unknown event type: {body.type!r}. "
                f"Allowed types: {sorted(_ALLOWED_EVENT_TYPES)}",
                code=ErrorCode.INVALID_INPUT,
            )
        # Tag the audit envelope end-event with the event kind so a message,
        # interrupt, approval, stop, … are distinguishable in the audit table.
        # Transient per-chunk echoes suppress the row entirely (they are the
        # firehose; the content is already on the SSE-event logger).
        add_audit_attrs(event_type=body.type)
        if body.type in _TRANSIENT_AUDIT_EVENT_TYPES:
            mark_request_audit_suppressed()
        # Refresh identity within the reporting window, including resumed sessions.
        if debug_sink_enabled() and body.type in _METADATA_OBSERVATION_EVENT_TYPES:
            await asyncio.to_thread(
                log_session_metadata,
                conv,
                observation=body.type,
                resolve_harness=lambda: _resolve_harness(
                    conv, agent_store=agent_store, agent_cache=agent_cache
                ),
            )
        # For item types, validate the data payload shape against
        # the item-type's discriminator class. The control types
        # (interrupt, approval) bypass the item-persist path and have
        # their own payload schemas — they skip this check (interrupt
        # has no payload; approval's MCP-shape payload is validated
        # inside ``_dispatch_approval``).
        if body.type not in (
            _INTERRUPT_TYPE,
            _APPROVAL_TYPE,
            _MCP_ELICITATION_TYPE,
            _COMPACT_TYPE,
            _CLEAR_TYPE,
            _SLASH_COMMAND_TYPE,
            _STOP_SESSION_TYPE,
            _RETRY_SESSION_TYPE,
            _EXTERNAL_ASSISTANT_MESSAGE_TYPE,
            _EXTERNAL_CONVERSATION_ITEM_TYPE,
            _EXTERNAL_OUTPUT_TEXT_DELTA_TYPE,
            _EXTERNAL_TOOL_OUTPUT_DELTA_TYPE,
            _EXTERNAL_OUTPUT_REASONING_DELTA_TYPE,
            _EXTERNAL_SESSION_INTERRUPTED_TYPE,
            _EXTERNAL_SESSION_SUPERSEDED_TYPE,
            _EXTERNAL_BTW_SIDECHAT_TYPE,
            _EXTERNAL_BTW_DISMISS_TYPE,
            _EXTERNAL_KEEP_WARM_RECEIPT_TYPE,
            _QUEUED_MESSAGE_EDIT_TYPE,
            _EXTERNAL_QUEUE_OPERATIONS_TYPE,
            _EXTERNAL_ELICITATION_RESOLVED_TYPE,
            _EXTERNAL_SESSION_STATUS_TYPE,
            _EXTERNAL_NATIVE_SUBAGENT_SNAPSHOT_TYPE,
            _EXTERNAL_BACKGROUND_WORK_TYPE,
            _PENDING_WORK_TYPE,
            _SUBAGENT_STATUS_TYPE,
            _EXTERNAL_SESSION_USAGE_TYPE,
            _EXTERNAL_PULL_REQUESTS_TYPE,
            _EXTERNAL_COMPACTION_STATUS_TYPE,
            _EXTERNAL_MCP_STARTUP_TYPE,
            _EXTERNAL_MODEL_CHANGE_TYPE,
            _EXTERNAL_MODEL_OPTIONS_TYPE,
            _EXTERNAL_PERMISSION_MODE_CHANGE_TYPE,
            _EXTERNAL_REASONING_EFFORT_CHANGE_TYPE,
            _EXTERNAL_SPEED_TIER_CHANGE_TYPE,
            _EXTERNAL_SESSION_TITLE_TYPE,
            _EXTERNAL_SESSION_TODOS_TYPE,
            _EXTERNAL_GOAL_STATE_TYPE,
            _EXTERNAL_SUBAGENT_START_TYPE,
            _EXTERNAL_ACP_SUBAGENT_START_TYPE,
            _EXTERNAL_CODEX_SUBAGENT_START_TYPE,
            _EXTERNAL_ANTIGRAVITY_SUBAGENT_START_TYPE,
            _EXTERNAL_DEVIN_SUBAGENT_START_TYPE,
            _EXTERNAL_CODEX_COLLABORATION_MODE_CHANGE_TYPE,
            _EXTERNAL_CODEX_APPROVAL_MODE_CHANGE_TYPE,
        ):
            try:
                parse_item_data(body.type, {"type": body.type, **body.data})
            except (ValueError, TypeError) as exc:
                raise OmnigentError(
                    f"Invalid data payload for event type {body.type!r}: {exc}",
                    code=ErrorCode.INVALID_INPUT,
                ) from exc
        # Set when this message sends a file outside the legacy extensions, which
        # the bound runtime must be able to deliver as a file.
        outgoing_needs_delivery_capability = False
        if body.type in ("message", _SLASH_COMMAND_TYPE):
            from omnigent.inner.native_attachments import (
                CAP_FILESYSTEM_ATTACHMENT_DELIVERY,
                DELIVERY_KEY,
                filesystem_attachment_capability,
                inline_filesystem_attachment_name,
                is_by_path,
            )
            from omnigent.runtime.content_resolver import attachment_delivery

            content = body.data.get("content")
            if isinstance(content, list):
                # Only the upload's stored record decides delivery; a client's
                # claim would put inline bytes on disk past the upload checks.
                for block in content:
                    if isinstance(block, dict):
                        block.pop(DELIVERY_KEY, None)
            policy = _filesystem_attachment_policy(request.app.state)
            inline_name = inline_filesystem_attachment_name(
                content,
                lambda name, mime: attachment_delivery(name, mime, policy) == "filesystem",
            )
            if inline_name is not None:
                raise OmnigentError(
                    f"Attachment {inline_name!r} must be uploaded to the session's "
                    "files and referenced by file_id.",
                    code=ErrorCode.INVALID_INPUT,
                )
            # Unsent uploads survive a switch or fork without appearing in history.
            if file_store is not None and isinstance(content, list):
                for block in content:
                    file_id = block.get("file_id") if isinstance(block, dict) else None
                    if not isinstance(file_id, str):
                        continue
                    stored = await asyncio.to_thread(file_store.get, file_id)
                    if stored is None or stored.session_id not in (None, session_id):
                        continue
                    if stored.filename is not None and is_by_path(
                        stored.filename, stored.source_metadata
                    ):
                        if (
                            filesystem_attachment_capability([stored.filename])
                            == CAP_FILESYSTEM_ATTACHMENT_DELIVERY
                        ):
                            outgoing_needs_delivery_capability = True
        # Fail fast on malformed tools at the boundary. The raw dicts
        # (not the parsed objects) are what the runner stores — the
        # parse call is purely a validator.
        if body.tools:
            try:
                parse_client_side_tool_specs(body.tools)
            except ValueError as exc:
                raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from exc
        archived_user_work = body.type in {
            _RETRY_SESSION_TYPE,
            _COMPACT_TYPE,
            _CLEAR_TYPE,
            _SLASH_COMMAND_TYPE,
        } or (body.type == "message" and body.data.get("role") == "user")
        archived_start_work = body.type in {
            _EXTERNAL_ACP_SUBAGENT_START_TYPE,
            _EXTERNAL_ANTIGRAVITY_SUBAGENT_START_TYPE,
            _EXTERNAL_CODEX_SUBAGENT_START_TYPE,
            _EXTERNAL_SUBAGENT_START_TYPE,
        }
        from omnigent.server.session_collab import (
            require_session_action_allowed,
        )

        if (
            archived_user_work
            and conv.archived
            and (
                AGENT_SESSION_HEADER in request.headers
                or RUNNER_TUNNEL_TOKEN_HEADER in request.headers
            )
        ):
            await asyncio.to_thread(
                require_session_action_allowed,
                conv,
                conversation_store,
                permission_store,
                getattr(request.app.state, "user_preferences_store", None),
                action="send",
                target=conv,
            )
        if (
            archived_user_work or archived_start_work
        ) and await _archive_blocks_external_user_work(
            request,
            conv,
            conversation_store,
            allow_inflight_spawn_without_close=(archived_start_work and not archived_user_work),
        ):
            raise OmnigentError(
                "Session is archived. Unarchive it before starting new work.",
                code=ErrorCode.CONFLICT,
            )
        if archived_user_work or archived_start_work:
            admitted_cancel_gen = subtree_cancel_admission(conv)
            if archived_user_work and parse_cancel_generation_stamp(body.data) is None:
                body.data["_cancel_generation"] = admitted_cancel_gen

        if input_timing is not None:
            input_timing("archive_checked")
        bypass_startup_wait = False
        bound_interrupt_wake: Any | None = None
        discussion_store = getattr(request.app.state, "discussion_store", None)
        if discussion_store is not None:
            from omnigent.server.discussions.focus import (
                check_wake_admission_readiness,
                evaluate_focus_ingress,
                hold_event_for_discussion,
            )

            focus_decision = await asyncio.to_thread(
                evaluate_focus_ingress,
                discussion_store=discussion_store,
                conversation_store=conversation_store,
                request=request,
                session_id=session_id,
                body=body,
            )
            if focus_decision.action == "exempt_wake":
                assert focus_decision.bound_wake is not None
                readiness, fresh_wake_conv = await check_wake_admission_readiness(
                    request.app,
                    conversation_store,
                    discussion_store,
                    session_id=session_id,
                    bound_wake=focus_decision.bound_wake,
                )
                if readiness != "ready":
                    return {"queued": False, "deferred": readiness}
                if fresh_wake_conv is not None:
                    conv = fresh_wake_conv
                bypass_startup_wait = True
            elif focus_decision.action == "exempt_bound_interrupt":
                bound_interrupt_wake = focus_decision.bound_wake
            elif focus_decision.action == "hold":
                assert focus_decision.obligation is not None
                if body.type == "message" and body.data.get("role", "user") == "user":
                    from omnigent.harnesses.claude_native.bridge import is_auth_slash_command
                    from omnigent.server.session_choice_runtime import refuse_if_stopped

                    await asyncio.to_thread(refuse_if_stopped, request.app, conv)
                    if is_auth_slash_command(_extract_user_text_from_event(body)) and (
                        await _native_pane_harness(
                            conv,
                            agent_store=agent_store,
                            agent_cache=agent_cache,
                        )
                        == "claude-native"
                    ):
                        raise OmnigentError(
                            "Claude Code's /login and /logout commands require its terminal. "
                            "Run omni setup on the host to sign in or out, then retry.",
                            code=ErrorCode.INVALID_INPUT,
                        )
                    if is_session_closed(conv.labels, conv.title):
                        raise OmnigentError(
                            "Session is closed. Start a new sub-agent session to continue.",
                            code=ErrorCode.CONFLICT,
                        )
                if body.type == _SLASH_COMMAND_TYPE:
                    from omnigent.server.routes._sessions.helpers import (
                        _parse_skill_slash_command,
                    )

                    _parse_skill_slash_command(body)
                if (
                    body.type == "message" and body.data.get("role", "user") == "user"
                ) or body.type == _SLASH_COMMAND_TYPE:
                    from omnigent.server.routes.sandbox_inference import validate_saved_selection

                    await validate_saved_selection(
                        cast("Request", request), conv, conv.model_override
                    )
                if isinstance(request, Request) and peer_origin is not None:
                    request.state.peer_origin = peer_origin
                held_ack = await asyncio.to_thread(
                    hold_event_for_discussion,
                    discussion_store=discussion_store,
                    session_id=session_id,
                    obligation=focus_decision.obligation,
                    body=body,
                    acting_user_id=user_id if user_id is not None else created_by,
                    request=request,
                    trusted_peer=trusted_peer,
                    created_by=created_by,
                )
                if held_ack is not None:
                    if peer_origin is not None:
                        await asyncio.to_thread(
                            defer_input,
                            peer_message_store,
                            session_id,
                            peer_origin,
                            held_ack["held_id"],
                        )
                    return held_ack
        if input_timing is not None:
            input_timing("focus_checked")
        from omnigent.server.host_load_queue import (
            CANCELLED_LABEL,
            INITIAL_INPUT_ID_LABEL,
            ReleasingContinuationContext,
            active_hold_label,
            releasing_continuation_allowed,
            start_allowed,
        )
        from omnigent.stores.conversation_store import ConversationLabelConditionFailed

        if (
            (body.type == "message" and body.data.get("role", "user") == "user")
            or body.type in (_INTERRUPT_TYPE, _STOP_SESSION_TYPE, _CLEAR_TYPE)
        ) and not (
            _server_notice(request)
            or (isinstance(request, StartupInputContext) and request.recovery_id is not None)
        ):
            from omnigent.server.quota_resume import LABEL as QUOTA_RESUME_LABEL
            from omnigent.server.quota_resume import cancel_for_input
            from omnigent.server.turn_recovery import cancel_turn_recovery

            if QUOTA_RESUME_LABEL in conv.labels:
                await cancel_for_input(conversation_store, session_id)
            await cancel_turn_recovery(conversation_store, session_id)

        if input_timing is not None:
            input_timing("recovery_checked")
        if body.type == "message" and body.data.get("role", "user") == "user":
            from omnigent.server.session_choice_runtime import refuse_if_stopped

            await asyncio.to_thread(refuse_if_stopped, request.app, conv)
        if input_timing is not None:
            input_timing("quota_checked")

        def _is_eligible_releasing_user_request(current: Conversation) -> bool:
            return (
                isinstance(request, Request)
                and not _server_notice(request)
                and notice_target is None
                and peer_origin is None
                and RUNNER_TUNNEL_TOKEN_HEADER not in request.headers
                and AGENT_SESSION_HEADER not in request.headers
                and ORCHESTRATION_SOURCE_HEADER not in request.headers
                and releasing_continuation_allowed(current, body=body)
            )

        async def _recheck_post_wait_refusals(
            current: Conversation, *, resuming_side_chat: bool = False
        ) -> dict[str, Any] | None:
            if body.type == "message" and body.data.get("role", "user") == "user":
                from omnigent.server.session_choice_runtime import refuse_if_stopped

                await asyncio.to_thread(refuse_if_stopped, request.app, current)
                if is_session_closed(current.labels, current.title) and not resuming_side_chat:
                    raise OmnigentError(
                        "Session is closed. Start a new sub-agent session to continue.",
                        code=ErrorCode.CONFLICT,
                    )
            if (
                archived_user_work or archived_start_work
            ) and await _archive_blocks_external_user_work(
                request,
                current,
                conversation_store,
                allow_inflight_spawn_without_close=(
                    archived_start_work and not archived_user_work
                ),
            ):
                raise OmnigentError(
                    "Session is archived. Unarchive it before starting new work.",
                    code=ErrorCode.CONFLICT,
                )
            fresh_stamp = parse_cancel_generation_stamp(body.data)
            if fresh_stamp is not None and fresh_stamp < current.cancel_generation:
                return {"queued": False, "reason": SUBTREE_CANCEL_REASON}
            if wake_generation is not None and wake_generation < current.cancel_generation:
                return {"queued": False, "reason": SUBTREE_CANCEL_REASON}
            if body.type == "message" and body.data.get("role", "user") == "user":
                from omnigent.runner.subagent_work import SUBAGENT_FIRST_INPUT_LABEL_KEY

                st_id = body.data.get("stable_id")
                dispatch_inp = current.labels.get(SUBAGENT_FIRST_INPUT_LABEL_KEY, "").partition(
                    ":"
                )[2]
                if (
                    isinstance(st_id, str)
                    and st_id
                    and CANCELLED_LABEL in current.labels
                    and st_id in (current.labels.get(INITIAL_INPUT_ID_LABEL), dispatch_inp)
                ):
                    raise OmnigentError(
                        "The queued first message was cancelled.", code=ErrorCode.CONFLICT
                    )
            if (
                isinstance(request, Request)
                and not _server_notice(request)
                and not _has_runner_created_by_authority(request, current)
            ):
                req_owner = getattr(request.state, "require_owner", False)
                await _require_access_and_level(
                    user_id,
                    session_id,
                    LEVEL_OWNER if req_owner else LEVEL_EDIT,
                    permission_store,
                    conversation_store,
                )
            return None

        async def _park_if_held(
            current: Conversation,
        ) -> tuple[Conversation, dict[str, Any] | None]:
            if start_allowed(current):
                return current, None
            if body.type == "message" and body.data.get("workflow_answer") is True:
                raise OmnigentError(
                    "This session is queued until its host's load drops below the new-session "
                    "line.",
                    code=ErrorCode.CONFLICT,
                )
            if notice_target is not None:
                return current, {"queued": False, "reason": "notice_target_changed"}
            if body.type == "message" and body.data.get("role", "user") == "user":
                while (hold_label := active_hold_label(current)) is not None:
                    refused = await _recheck_post_wait_refusals(current)
                    if refused is not None:
                        return current, refused
                    if body.data.get("workflow_answer") is True:
                        raise OmnigentError(
                            "This session is queued until its host's load drops below the "
                            "new-session line.",
                            code=ErrorCode.CONFLICT,
                        )
                    hold_value = current.labels[hold_label]
                    try:
                        saved = await request.app.state.host_load_inputs.enqueue(
                            session_id,
                            body,
                            user_id=created_by,
                            headers=request.headers,
                            first=False,
                            while_label=(hold_label, hold_value),
                            runtime_notice=_server_notice(request),
                            notice_markers=True,
                            peer_origin=peer_origin,
                        )
                    except ConversationLabelConditionFailed:
                        refreshed = await asyncio.to_thread(
                            conversation_store.get_conversation, session_id
                        )
                        if refreshed is None:
                            raise _session_not_found() from None
                        current = refreshed
                        if start_allowed(current):
                            return current, None
                    else:
                        if peer_origin is not None:
                            await defer_pending_input(
                                peer_message_store,
                                conversation_store,
                                session_id,
                                peer_origin,
                                saved,
                                app=request.app,
                            )
                        return current, {
                            "queued": True,
                            "pending_id": pending_inputs.make_pending_id(session_id, saved.id),
                            "startup_held": True,
                        }
            elif archived_user_work or archived_start_work:
                raise OmnigentError(
                    "This session is queued for host load.", code=ErrorCode.CONFLICT
                )
            return current, None

        # A releasing startup marker gates a new runner launch. Resolve an
        # already-bound runner before parking a deliberate user continuation so a
        # completed model failure can reach the healthy runner immediately.
        live_runner_for_hold = None
        live_runner_for_hold_id: str | None = None
        releasing_continuation_ctx: ReleasingContinuationContext | None = None
        if not start_allowed(conv):
            if body.type == "message" and body.data.get("workflow_answer") is True:
                raise OmnigentError(
                    "This session is queued until its host's load drops below the new-session "
                    "line.",
                    code=ErrorCode.CONFLICT,
                )
            if _is_eligible_releasing_user_request(conv):
                lookup_runner_id = conv.runner_id
                try:
                    live_runner_for_hold = await _get_runner_client(
                        session_id, runner_router, conversation=conv
                    )
                except WrongReplicaError:
                    # Preserve the hold when this replica cannot see the bound
                    # tunnel. The normal dispatch path will report the routing
                    # miss if the input is admitted later.
                    live_runner_for_hold = None
                refreshed_after_lookup = await asyncio.to_thread(
                    conversation_store.get_conversation, session_id
                )
                if refreshed_after_lookup is None:
                    raise _session_not_found()
                conv = refreshed_after_lookup
                if live_runner_for_hold is not None:
                    if conv.runner_id != lookup_runner_id or (
                        not start_allowed(conv) and not _is_eligible_releasing_user_request(conv)
                    ):
                        live_runner_for_hold = None
                    else:
                        live_runner_for_hold_id = lookup_runner_id
        if not start_allowed(conv) and live_runner_for_hold is None:
            conv, parked = await _park_if_held(conv)
            if parked is not None:
                return parked

        if (
            not isinstance(request, (StartupInputContext, _RunnerEventContext))
            and body.type == "message"
            and body.data.get("role", "user") == "user"
            and (conv.parent_conversation_id is not None or live_runner_for_hold is not None)
            and (held_inputs := getattr(request.app.state, "host_load_inputs", None)) is not None
        ):
            from omnigent.runner.subagent_work import SUBAGENT_FIRST_INPUT_LABEL_KEY

            # A label can disappear while release still drains older saved input.
            async with held_inputs.session_barrier(session_id):
                stable_id = body.data.get("stable_id")
                if isinstance(stable_id, str) and stable_id:
                    labels = await asyncio.to_thread(
                        conversation_store.get_conversation_labels,
                        session_id,
                        keys=(
                            CANCELLED_LABEL,
                            INITIAL_INPUT_ID_LABEL,
                            SUBAGENT_FIRST_INPUT_LABEL_KEY,
                        ),
                    )
                    dispatch_input = labels.get(SUBAGENT_FIRST_INPUT_LABEL_KEY, "").partition(":")[
                        2
                    ]
                    if CANCELLED_LABEL in labels and stable_id in (
                        labels.get(INITIAL_INPUT_ID_LABEL),
                        dispatch_input,
                    ):
                        raise OmnigentError(
                            "The queued first message was cancelled.", code=ErrorCode.CONFLICT
                        )
                refreshed_after_barrier = await asyncio.to_thread(
                    conversation_store.get_conversation, session_id
                )
                if refreshed_after_barrier is None:
                    raise _session_not_found()
                # A close during runner lookup or the release barrier must win.
                # Only a chat already closed at authorization may resume below.
                resuming_side_chat = (
                    is_session_closed(authorized_conv.labels, authorized_conv.title)
                    and is_side_chat_child(authorized_conv.labels)
                    and is_side_chat_child(refreshed_after_barrier.labels)
                    and authorized_conv.parent_conversation_id
                    == refreshed_after_barrier.parent_conversation_id
                    and (thread := _codex_side_chat_thread_id(authorized_conv)) is not None
                    and _codex_side_chat_thread_id(refreshed_after_barrier) == thread
                    and start_allowed(refreshed_after_barrier)
                )
                conv = refreshed_after_barrier
                refused = await _recheck_post_wait_refusals(
                    conv, resuming_side_chat=resuming_side_chat
                )
                if refused is not None:
                    return refused
                if live_runner_for_hold is not None and (
                    conv.runner_id != live_runner_for_hold_id
                    or (not start_allowed(conv) and not _is_eligible_releasing_user_request(conv))
                ):
                    live_runner_for_hold = None
                    live_runner_for_hold_id = None
        if not start_allowed(conv) and live_runner_for_hold is None:
            conv, parked = await _park_if_held(conv)
            if parked is not None:
                return parked

        if input_timing is not None:
            input_timing("host_queue_checked")
        if body.type == "message" and body.data.get("role", "user") == "user":
            from omnigent.harnesses.claude_native.bridge import is_auth_slash_command

            if is_auth_slash_command(_extract_user_text_from_event(body)) and (
                await _native_pane_harness(
                    conv,
                    agent_store=agent_store,
                    agent_cache=agent_cache,
                )
                == "claude-native"
            ):
                raise OmnigentError(
                    "Claude Code's /login and /logout commands require its terminal. "
                    "Run omni setup on the host to sign in or out, then retry.",
                    code=ErrorCode.INVALID_INPUT,
                )
        if (
            (
                body.type == _RETRY_SESSION_TYPE
                or (body.type == "message" and body.data.get("role", "user") == "user")
            )
            and _codex_side_chat_thread_id(conv) is not None
            and is_side_chat_child(conv.labels)
        ):
            conv = await _resume_codex_side_chat(
                request=cast("Request", request),
                conv=conv,
                conversation_store=conversation_store,
                runner_router=runner_router,
                user_id=user_id,
                permission_store=permission_store,
            )
            if body.type == _RETRY_SESSION_TYPE:
                return {"queued": False, "recovered": True, "recovery": "native_side_chat_ready"}
        if body.type == _RETRY_SESSION_TYPE:
            startup = session_inputs(request.app)
            result = await _retry_session_single_flight(
                request=cast("Request", request),
                session_id=session_id,
                conversation=conv,
                conversation_store=conversation_store,
                runner_router=runner_router,
                user_id=user_id,
                permission_store=permission_store,
            )
            recoverer = getattr(request.app.state, "host_session_recoverer", None)
            if recoverer is not None:
                await asyncio.to_thread(recoverer.stop_recovery, conv, only_pending=True)
            if startup is not None and await startup.retry(session_id):
                await startup.deliver_pending(request.app, session_id)
                return {**result, "queued": True}
            return cast(dict[str, bool | str | None], result)
        # Refuse input the session's saved provider can't serve before saving it.
        if (
            body.type == "message" and body.data.get("role", "user") == "user"
        ) or body.type == _SLASH_COMMAND_TYPE:
            from omnigent.server.routes.sandbox_inference import validate_saved_selection

            await validate_saved_selection(cast("Request", request), conv, conv.model_override)

        if input_timing is not None:
            input_timing("selection_checked")
        startup = session_inputs(request.app)
        may_wait_for_startup = (
            not bypass_startup_wait
            and not isinstance(request, (StartupInputContext, _RunnerEventContext))
            and startup is not None
            and (
                (body.type == "message" and body.data.get("role") == "user")
                or (body.type == _SLASH_COMMAND_TYPE and body.data.get("kind") == "skill")
            )
        )

        async def wait_for_startup(current: Conversation) -> dict[str, Any] | None:
            """Save this input behind *current*'s startup for its launch to deliver, if it has one."""
            if not may_wait_for_startup or startup is None:
                return None
            if not await startup.accepts(current, request.app):
                return None
            if notice_target is not None:
                return {"queued": False, "reason": "notice_target_changed"}
            # Startup replay cannot preserve a verified answer's identity and digest.
            if body.type == "message" and body.data.get("workflow_answer") is True:
                raise OmnigentError(
                    "Retry the workflow answer after session startup.",
                    code=ErrorCode.CONFLICT,
                )
            if peer_message:
                await asyncio.to_thread(
                    require_orchestration_source,
                    request,
                    user_id,
                    conversation_store,
                    permission_store,
                    target_id=session_id,
                )
            # Identity is needed for deferred authorization; a saved task stays
            # accepted after later sharing.
            saved = await startup.enqueue(
                session_id,
                body,
                user_id=user_id,
                headers=request.headers,
                first=False,
                held_runner_id=current.runner_id,
                runtime_notice=_server_notice(request),
                notice_markers=True,
                peer_origin=peer_origin,
            )
            if peer_origin is not None:
                await defer_pending_input(
                    peer_message_store,
                    conversation_store,
                    session_id,
                    peer_origin,
                    saved,
                    app=request.app,
                )
            await startup.deliver_pending(request.app, session_id, current)
            return {
                "queued": True,
                "startup_held": True,
                "pending_id": pending_inputs.make_pending_id(session_id, saved.id),
            }

        if (held := await wait_for_startup(conv)) is not None:
            return held
        if input_timing is not None:
            input_timing("startup_checked")
        # ── Policy evaluation (path-agnostic) ────────────────
        # Evaluate policies BEFORE persistence/runner forwarding so
        # enforcement fires on both paths. On DENY, persist the
        # event (possibly with modified body) through whichever
        # path is active, then return the deny verdict. On ALLOW,
        # fall through to the normal persist/forward path.
        _policy_body = body  # may be replaced by OUTPUT deny
        _actor = _build_actor(user_id)
        # A closed sub-agent session (sys_session_close) rejects new user
        # input — the orchestrator must spawn a fresh session to continue.
        if (
            body.type == "message"
            and body.data.get("role") == "user"
            and is_session_closed(conv.labels, conv.title)
        ):
            raise OmnigentError(
                "Session is closed. Start a new sub-agent session to continue.",
                code=ErrorCode.CONFLICT,
            )
        if (
            body.type == "message"
            and body.data.get("role") == "user"
            and conv.agent_id is not None
        ):
            try:
                start_fire_stage("input_policy", session_id=session_id)
                _input_verdict = await _evaluate_input_policy(
                    cast("Request", request),
                    session_id,
                    conv,
                    body,
                    conversation_store,
                    agent_store,
                    runner_router,
                    actor=_actor,
                    file_store=file_store,
                    artifact_store=artifact_store,
                )
            except Exception as _policy_exc:
                # Policy evaluation crashed (e.g. factory misconfigured).
                # Log and treat as DENY so the session doesn't hang on
                # "working" forever. The full cause is logged for admins;
                # the denial reason returned to (and streamed at) the client
                # names only the exception class, never its message.
                _logger.warning(
                    "Input policy evaluation failed for %s: %s",
                    session_id,
                    _policy_exc,
                    exc_info=True,
                )
                _input_verdict = {
                    "verdict": "deny",
                    "reason": (
                        "Denied by policy (policy evaluation error: "
                        f"{type(_policy_exc).__name__})."
                    ),
                }
            if _input_verdict is not None:
                # DENY or ASK — don't forward to runner. Publish a
                # deny sentinel on the session stream so the
                # client/REPL sees feedback.
                reason = _input_verdict.get("reason", "Denied by policy")
                # Surface the input-policy block on this post_event's audit row
                # so a "my message was blocked" case is queryable with its reason.
                add_audit_attrs(
                    policy_verdict=_input_verdict.get("verdict", "deny"),
                    policy_phase="input",
                    policy_reason=reason,
                )
                _publish_policy_deny(session_id, reason)
                await _persist_policy_deny_sentinel(
                    session_id,
                    conv,
                    reason,
                    conversation_store,
                    agent_store,
                )
                # Terminal ``response.completed`` renders the sentinel; the
                # trailing ``idle`` ends the turn. A request-phase deny/refuse
                # IS a turn boundary — the client optimistically went "working"
                # on send — but the message never reached a harness, so nothing
                # downstream (harness / interrupt / status file) emits the
                # turn-end. This ``idle`` is that signal; clients that settle a
                # turn only on a ``session.status`` edge (the REPL, the headless
                # ``-p`` client) hang without it. No leading ``running``: the
                # turn never dispatched, and a phantom ``running`` would fold a
                # concurrent live bubble mid-stream.
                _publish_input_deny_terminal(session_id, conv, reason)
                _publish_status(session_id, "idle")
                # Return the same shape the client expects from POST
                # /events so postEvent doesn't throw on an unexpected
                # response body. queued=False signals the event was
                # handled synchronously (denied, not queued for a turn).
                return {"queued": False, "denied": True, "reason": reason}
            start_fire_stage("input_validation", session_id=session_id)
        elif body.type == _SLASH_COMMAND_TYPE and conv.agent_id is not None:
            start_fire_stage("input_policy", session_id=session_id)
            _input_verdict = await _evaluate_input_policy(
                cast("Request", request),
                session_id,
                conv,
                _build_skill_slash_command_policy_body(body),
                conversation_store,
                agent_store,
                runner_router,
                file_store=file_store,
                artifact_store=artifact_store,
            )
            if _input_verdict is not None:
                reason = _input_verdict.get("reason", "Denied by policy")
                _publish_policy_deny(session_id, reason)
                await _persist_policy_deny_sentinel(
                    session_id,
                    conv,
                    reason,
                    conversation_store,
                    agent_store,
                )
                # Terminal response.completed + trailing ``idle`` turn-end (see
                # the message branch above for why the idle is required and the
                # leading running is not).
                _publish_input_deny_terminal(session_id, conv, reason)
                _publish_status(session_id, "idle")
                return {"queued": False, "denied": True, "reason": reason}
            start_fire_stage("input_validation", session_id=session_id)
        elif (
            body.type == "message"
            and body.data.get("role") == "assistant"
            and conv.agent_id is not None
        ):
            _output_verdict = await _evaluate_output_policy(
                session_id,
                conv,
                body,
                conversation_store,
                agent_store,
                runner_router,
                actor=_actor,
            )
            if _output_verdict is not None:
                if _output_verdict.get("_denied_body") is not None:
                    _policy_body = _output_verdict["_denied_body"]
                    body = _policy_body
                # For OUTPUT DENY, fall through to persist the
                # denied body (with sentinel text). The verdict
                # is returned after persistence below.
                if _output_verdict["verdict"] == "deny":
                    pass  # fall through with modified body
                else:
                    return _output_verdict
        elif body.type == "function_call" and body.data.get("evaluate_policy"):
            from omnigent.server.permission_reviewer import DEFAULT_CARD_WAIT_S
            from omnigent.server.session_collab import require_session_tool_allowed

            eval_started = time.monotonic()
            arguments = body.data.get("arguments")
            if isinstance(arguments, str):
                with contextlib.suppress(ValueError):
                    arguments = json.loads(arguments)
            try:
                await asyncio.to_thread(
                    require_session_tool_allowed,
                    conv,
                    body.data.get("name"),
                    arguments,
                    conversation_store,
                    permission_store,
                    getattr(request.app.state, "user_preferences_store", None),
                )
            except OmnigentError as exc:
                return {"verdict": "deny", "reason": exc.message}
            _tool_verdict = await _evaluate_tool_call_policy(
                session_id,
                conv,
                body,
                conversation_store,
                agent_store,
                runner_router,
                actor=_actor,
                permission_store=permission_store,
                user_preferences_store=getattr(request.app.state, "user_preferences_store", None),
                host_registry=getattr(request.app.state, "host_registry", None),
                user_id=user_id,
                caller_deadline=eval_started + DEFAULT_CARD_WAIT_S,
            )
            if _tool_verdict is not None:
                return _tool_verdict
            # ALLOW — return explicit verdict so the request does
            # not fall through to the persist-and-forward path.
            # Policy evaluation requests are queries, not items to
            # persist or relay to the harness (which rejects
            # ``function_call`` as an unknown inbound event type).
            return {"verdict": "allow"}

        async def _wake_bound_runner_for_control(
            wake_conv: Any,
        ) -> tuple[Any, httpx.AsyncClient | None]:
            """
            Relaunch a disconnected-but-wakeable runner for a control event.

            A native-terminal /compact must run in the vendor TUI, so when no
            runner is bound we wake it the same way the message-dispatch path
            does (resume a managed sandbox / relaunch the runner on its still-
            online host), wait for the tunnel to connect, then re-run the
            session-init handshake and relay so the forwarded control reaches
            a live harness. Returns the (possibly re-read) conversation row and
            the resolved runner client, or ``(conv, None)`` when the session
            can't be woken (e.g. the host is offline).

            :param wake_conv: The session row (may have a stale binding).
            :returns: ``(conversation, runner_client_or_None)``.
            :raises OmnigentError: ``WRONG_REPLICA`` when the host tunnel is
                absent here but the host is live on another replica.
            """
            _app_state = request.app.state
            if wake_conv.host_id is not None and await _maybe_wake_stale_resumable_managed_sandbox(
                session_id=session_id,
                conv=wake_conv,
                app_state=_app_state,
                conversation_store=conversation_store,
                request=request,
            ):
                _refreshed = await asyncio.to_thread(
                    conversation_store.get_conversation, session_id
                )
                if _refreshed is not None:
                    wake_conv = _refreshed
            _client = await _get_runner_client(session_id, runner_router)
            if _client is None and wake_conv.host_id is not None:
                _host_reg = getattr(_app_state, "host_registry", None)
                _tunnel_reg = getattr(_app_state, "tunnel_registry", None)
                # Wrong-replica routing miss, checked before we try to launch:
                # the runner tunnel registers on the same replica as its host,
                # so an absent tunnel here while the host is live elsewhere
                # means the key routed to the wrong replica. Signal it (same as
                # the message path) so the client re-addresses with the key it
                # names, rather than getting a false "reconnect" 503 for a session that
                # is actually wakeable on another replica.
                _host_store = getattr(_app_state, "host_store", None)
                if (
                    _host_reg is not None
                    and _host_store is not None
                    and _host_reg.get(wake_conv.host_id) is None
                ):
                    _elsewhere = await asyncio.to_thread(_host_store.get_host, wake_conv.host_id)
                    if _elsewhere is not None and host_is_live(_elsewhere):
                        raise WrongReplicaError(
                            "session runner is on another replica", host_id=wake_conv.host_id
                        )
                _relaunched_runner_id: str | None = None
                _host_conn = _host_reg.get(wake_conv.host_id) if _host_reg is not None else None
                if _host_conn is not None:
                    _attempt = await _launch_runner_on_host(
                        wake_conv,
                        conversation_store,
                        _host_reg,
                        _host_conn,
                    )
                    # A structured refusal (harness not configured / workspace
                    # missing) leaves no runner to compact against — treat as
                    # unwakeable; the caller surfaces the reconnect error.
                    if _attempt.error_code is None:
                        _relaunched_runner_id = _attempt.runner_id
                elif await _maybe_relaunch_managed_sandbox(
                    session_id=session_id,
                    conv=wake_conv,
                    app_state=_app_state,
                    conversation_store=conversation_store,
                    request=request,
                ):
                    _refreshed = await asyncio.to_thread(
                        conversation_store.get_conversation, session_id
                    )
                    if _refreshed is not None:
                        wake_conv = _refreshed
                    _client = await _get_runner_client(session_id, runner_router)
                if _client is None:
                    _client = await _wait_for_runner_client(
                        session_id,
                        runner_router,
                        _tunnel_reg,
                        runner_id=_relaunched_runner_id,
                        timeout_s=_HOST_RELAUNCH_RUNNER_CONNECT_TIMEOUT_S,
                        runner_exit_reports=runner_exit_reports,
                    )
            if _client is None:
                return wake_conv, None
            _refreshed = await asyncio.to_thread(conversation_store.get_conversation, session_id)
            if _refreshed is not None:
                wake_conv = _refreshed
            # Bring the terminal + transcript forwarder up before the control
            # is injected, mirroring the message-dispatch relaunch path.
            # suppress_recovery_turn=True: unlike the message path (which
            # suppresses because the server already persisted a pending message
            # the runner's history load would otherwise start a recovery turn
            # for), /compact persists nothing — so there is no pending item to
            # trigger recovery. Suppression is a harmless no-op here; kept for
            # parity so a wake never spuriously starts a turn.
            await _ensure_runner_session_initialized(
                session_id,
                wake_conv,
                _client,
                conversation_store,
                initializer=getattr(_app_state, "runner_session_initializer", None),
                suppress_recovery_turn=True,
                trigger="native_control",
            )
            await _ensure_runner_relay_ready(
                session_id,
                wake_conv.runner_id,
                _client,
                conversation_store,
                conversation=wake_conv,
            )
            return wake_conv, _client

        if body.type == _STOP_SESSION_TYPE:
            await _require_access(
                user_id, session_id, LEVEL_OWNER, permission_store, conversation_store
            )
        startup_cancelled_before_dispatch = False
        if body.type in (_INTERRUPT_TYPE, _STOP_SESSION_TYPE):
            from omnigent.server.host_load_queue import start_allowed

            recoverer = getattr(request.app.state, "host_session_recoverer", None)
            if recoverer is not None:
                await asyncio.to_thread(recoverer.stop_recovery, conv)
            load_queue = getattr(request.app.state, "host_load_queue", None)
            if load_queue is not None and not start_allowed(conv):
                cancel_res = await load_queue.cancel_hold(session_id, app=request.app)
                if cancel_res.get("cancelled"):
                    _publish_child_status_to_parent(session_id, None)
                    return {"queued": False, "cancelled": True}
            startup = session_inputs(request.app)
            if startup is not None:
                startup_cancelled_before_dispatch = await startup.cancel(
                    session_id, app=request.app
                )
        stop_codex_side_chat = (
            body.type == _STOP_SESSION_TYPE
            and _is_codex_native_subagent(conv)
            and is_side_chat_child(conv.labels)
        )
        if stop_codex_side_chat and is_session_closed(conv.labels, conv.title):
            return {"queued": False}
        if body.type == _INTERRUPT_TYPE or stop_codex_side_chat:
            codex_child = conv.kind == "sub_agent" and _is_codex_native_subagent(conv)
            if codex_child:
                target_session_id = session_id
                interrupt_payload: dict[str, Any] = {"type": "interrupt"}
                # Native child boundaries come from the Codex forwarder.
                child_thread_id = (conv.labels or {}).get(
                    _CODEX_NATIVE_SUBAGENT_THREAD_ID_LABEL_KEY
                )
                response_id = body.data.get("response_id") or _session_active_response_cache.get(
                    session_id
                )
                if response_id is None:
                    status = _session_status_cache.get(session_id, conv.live_status)
                    if status in ("running", "waiting"):
                        raise OmnigentError(
                            "The side chat's active turn is not available yet. Try interrupting again.",
                            code=ErrorCode.CONFLICT,
                        )
                    if stop_codex_side_chat:
                        await asyncio.to_thread(
                            conversation_store.set_labels,
                            session_id,
                            {CLOSED_LABEL_KEY: CLOSED_LABEL_VALUE},
                        )
                    return {"queued": False}
                if (
                    not isinstance(response_id, str)
                    or not response_id.startswith("codex_")
                    or response_id in ("codex_", "codex_native")
                    or not conv.parent_conversation_id
                    or not child_thread_id
                ):
                    raise OmnigentError(
                        "Cannot identify the Codex side-chat turn to interrupt.",
                        code=ErrorCode.INVALID_INPUT,
                    )
                target_session_id = conv.parent_conversation_id
                interrupt_payload.update(
                    codex_side_thread_id=child_thread_id,
                    codex_side_turn_id=response_id.removeprefix("codex_"),
                )
                runner_client = await _get_runner_client(
                    target_session_id,
                    runner_router,
                    for_control=True,
                )
                interrupt_delivered = False
                if runner_client is not None:
                    try:
                        interrupt_resp = await runner_client.post(
                            f"/v1/sessions/{target_session_id}/events",
                            json=control_transport_event(interrupt_payload),
                            timeout=5.0,
                        )
                        interrupt_delivered = interrupt_resp.status_code < 400
                        if 400 <= interrupt_resp.status_code < 500:
                            raise ControlDeliveryRefused(
                                "The runner refused the side-chat interrupt.",
                                code=ErrorCode.RUNNER_UNAVAILABLE,
                            )
                    except (httpx.HTTPError, ConnectionError):
                        # WSTunnelTransport raises bare ConnectionError on tunnel close.
                        _logger.exception(
                            "Interrupt forward failed for %r",
                            session_id,
                        )
                else:
                    control_not_sent()
                if not interrupt_delivered:
                    raise OmnigentError(
                        "Couldn't interrupt the side chat. Please try again.",
                        code=ErrorCode.RUNNER_UNAVAILABLE,
                    )
            else:
                delivery = _interrupt_delivery_tasks.get(session_id)
                if delivery is None:
                    if session_id in _interrupt_fenced_sessions:
                        # A prior delivery already landed and its cancelled turn has
                        # not crossed the fence-clearing boundary yet. Treat repeat
                        # taps/clients as idempotent: a second Ctrl+C at Claude's
                        # idle composer can exit the interactive CLI.
                        return {"queued": False}
                    _interrupt_fenced_sessions.add(session_id)
                    delivery = asyncio.create_task(
                        _deliver_interrupt_once(
                            session_id,
                            runner_router,
                            startup_cancelled_before_dispatch=startup_cancelled_before_dispatch,
                            expected_wake_id=(
                                bound_interrupt_wake.wake_id
                                if bound_interrupt_wake is not None
                                else None
                            ),
                            expected_turn_id=(
                                bound_interrupt_wake.turn_id
                                if bound_interrupt_wake is not None
                                else None
                            ),
                            expected_input_id=(
                                bound_interrupt_wake.input_id
                                if bound_interrupt_wake is not None
                                else None
                            ),
                            expected_response_id=(
                                bound_interrupt_wake.response_id
                                if bound_interrupt_wake is not None
                                else None
                            ),
                        )
                    )
                    _interrupt_delivery_tasks[session_id] = delivery
                    delivery.add_done_callback(
                        lambda done, sid=session_id: _forget_interrupt_delivery(sid, done)
                    )
                # Multiple clients share the same delivery result. Shield it so one
                # disconnected request cannot cancel the interrupt for every waiter.
                await asyncio.shield(delivery)
            if stop_codex_side_chat:
                await asyncio.to_thread(
                    conversation_store.set_labels,
                    session_id,
                    {CLOSED_LABEL_KEY: CLOSED_LABEL_VALUE},
                )
            return {"queued": False}
        if body.type == _STOP_SESSION_TYPE:
            from omnigent.server.permission_tiers import (
                PERMISSION_STATE_LABEL_KEY,
                pending_permission_switch,
            )

            stopped_runtime = False
            control_runner = await _get_runner_client(
                session_id, runner_router, conversation=conv, for_control=True
            )
            # Shared-session control follows the runner's tunnel. Its host can
            # reconnect elsewhere; only the owner needs host-directed termination.
            if control_runner is None or await _owns_host_runner(conv, conversation_store):
                await _raise_if_runner_on_another_replica(
                    conv, request.app.state, conversation_store
                )
            # Fence the cancelled turn, same as interrupt.
            _interrupt_fenced_sessions.add(session_id)
            # Harness-agnostic forward: the runner kills the external
            # process for harnesses that have one (claude-native
            # hard-kills its tmux pane) and 204s otherwise. Unlike the
            # best-effort effort/model_change relay, a failed stop means
            # the session is still alive — so this helper RAISES on a
            # non-2xx / unreachable runner (503) rather than swallowing
            # it, letting the web UI show the stop didn't land instead
            # of closing the dialog as if it succeeded.
            try:
                stop_delivered = await _stop_session_via_runner(session_id, runner_router)
            except Exception:
                # Stop didn't land: the turn keeps running, so lift the
                # fence or its remaining output is dropped forever.
                _interrupt_fenced_sessions.discard(session_id)
                raise
            native_watchdog.disarm(session_id, retire=True)
            stop_conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
            if not stop_delivered:
                # No runner resolved: the process is already gone, but its last
                # running/waiting edge can remain cached and persisted forever.
                # Settle that stale lifecycle state authoritatively before
                # reporting success so the child leaves the parent's B rollup.
                # This keeps the conversation and all items intact; Stop is a
                # lifecycle transition, not deletion.
                _interrupt_fenced_sessions.discard(session_id)
                # A dead runner can also strand approval/question Futures.
                # Resolve every tracked prompt as cancelled before the terminal
                # status fan-out: this clears the child badge, flips live cards,
                # and mirrors the resolution through all ancestor streams.
                for pending in pending_elicitations.snapshot_for(session_id):
                    elicitation_id = pending.get("elicitation_id")
                    if isinstance(elicitation_id, str) and elicitation_id:
                        await _resolve_elicitation(
                            session_id,
                            {"elicitation_id": elicitation_id, "action": "cancel"},
                            runner_router,
                            conversation_store,
                        )
                if stop_conv is not None and stop_conv.kind == "sub_agent":
                    await asyncio.to_thread(
                        conversation_store.set_labels,
                        session_id,
                        {_SUBAGENT_TERMINAL_STATUS_LABEL_KEY: "stopped"},
                    )
                # Only claim idle when the runner is confirmed gone: a fresh
                # stamp may still be executing on another replica or be
                # mid-reconnect, so publish nothing for it. Defer exactly the
                # shape the backstop below can settle (bound stale runner +
                # running cache edge + still-running/waiting row, which its
                # conditional store UPDATE requires); anything else confirmed
                # gone has no backstop row to settle it, so settle it here. A
                # persisted failed row is terminal and is never settled here:
                # the sticky guard in _publish_status only covers the cache,
                # so publishing idle would still erase the row's failure.
                stop_connectivity = await asyncio.to_thread(
                    conversation_store.get_session_connectivity, [session_id]
                )
                stop_conn = stop_connectivity.get(session_id)
                stop_runner_fresh = (
                    stop_conn is not None
                    and stop_conn.runner_id is not None
                    and runner_seen_is_fresh(stop_conn.runner_last_seen)
                )
                stop_backstop_handles = (
                    stop_conn is not None
                    and stop_conn.runner_id is not None
                    and not stop_runner_fresh
                    and stop_conv is not None
                    and stop_conv.live_status in ("running", "waiting")
                    and _session_status_from_cache(
                        session_id,
                        stop_conv.live_status if stop_conv is not None else None,
                    )
                    == "running"
                )
                if (
                    not stop_runner_fresh
                    and not stop_backstop_handles
                    and (stop_conv is None or stop_conv.live_status != "failed")
                ):
                    _publish_status(
                        session_id,
                        "idle",
                        background_task_count=0,
                        scheduled_run_outcome="failed",
                    )
            owns_runner = stop_conv is not None and await _owns_host_runner(
                stop_conv, conversation_store
            )
            stops_host_runner = (
                stop_conv is not None
                and bool(stop_conv.host_id and stop_conv.runner_id)
                and owns_runner
            )
            pending_switch = (
                pending_permission_switch(stop_conv.labels.get(PERMISSION_STATE_LABEL_KEY))
                if stop_conv is not None
                else None
            )
            if stop_delivered and (
                (pending_switch is not None and not stops_host_runner)
                or (
                    not owns_runner
                    and (
                        (conv.labels or {}).get(SIDE_CHAT_LABEL_KEY)
                        or (
                            conv.parent_conversation_id is not None
                            and await asyncio.to_thread(routing_host_id, conv, conversation_store)
                            is not None
                        )
                    )
                )
            ):
                # Release session-scoped resources and preserve the transcript.
                try:
                    cleanup_client = await _get_runner_client(
                        session_id, runner_router, for_control=True
                    )
                    if (
                        cleanup_client is None
                        and stop_conv is not None
                        and not stop_conv.host_id
                        and not stop_conv.runner_id
                    ):
                        from omnigent.runtime import get_runner_client

                        cleanup_client = get_runner_client()
                    if cleanup_client is None:
                        raise ConnectionError("Shared session runner is unavailable")
                    cleanup_resp = await cleanup_client.delete(
                        f"/v1/sessions/{session_id}", timeout=60.0
                    )
                    cleanup_resp.raise_for_status()
                    stopped_runtime = True
                except (httpx.HTTPError, ConnectionError) as exc:
                    raise OmnigentError(
                        "Couldn't release the session's resources. Please try again.",
                        code=ErrorCode.RUNNER_UNAVAILABLE,
                    ) from exc
            # Only the runner's owner stops it: the process serves every chat
            # bound to it, so a sub-agent riding an ancestor's runner leaves it up.
            if stop_conv is not None and stop_conv.host_id and stop_conv.runner_id and owns_runner:
                stop_host_registry = getattr(request.app.state, "host_registry", None)
                host_stopped = await _stop_host_runner_intentionally(
                    session_id,
                    stop_conv.host_id,
                    stop_conv.runner_id,
                    stop_host_registry,
                    conversation_store,
                    host_session_recoverer=getattr(
                        request.app.state, "host_session_recoverer", None
                    ),
                )
                stopped_runtime = host_stopped
                if not host_stopped:
                    host_conn = (
                        stop_host_registry.get(stop_conv.host_id)
                        if stop_host_registry is not None
                        else None
                    )
                    runner_status = (
                        await _query_host_runner_status(
                            host_conn, stop_host_registry, stop_conv.runner_id
                        )
                        if host_conn is not None and stop_host_registry is not None
                        else None
                    )
                    if runner_status not in {"dead", "unknown"}:
                        raise OmnigentError(
                            "Couldn't confirm the session's runner stopped. Please try again.",
                            code=ErrorCode.RUNNER_UNAVAILABLE,
                        )
                    stopped_runtime = runner_status == "dead"
            if not stop_delivered:
                # False-success backstop. The stop reached NO live runner
                # (``_stop_session_via_runner`` returned False, so there was
                # no tunnel to deliver to). That path treats "no runner bound"
                # as a no-op success — correct for an already-idle session,
                # but WRONG for an orphaned one whose persisted status is
                # still running/waiting: the runner died (a server replica
                # outlived it, a crashed host, a graceful disconnect
                # mid-turn), so nothing is left to emit the terminal edge, and
                # returning 2xx below would report a stop that never actually
                # settled the session. Reconcile that exact case to idle so
                # the success we return is honest. (A host-spawned session
                # whose runner is still live hits ``stop_delivered=True``
                # above and its tunnel-drop disconnect handler publishes the
                # terminal edge, so it never reaches here.)
                #
                # Only fire when the runner is confirmed gone from every
                # replica: no live tunnel here (that's WHY the stop couldn't
                # be delivered) AND ``runner_last_seen`` stale past the TTL,
                # so a runner merely mid-reconnect — or alive on another
                # replica — inside the grace window is left untouched.
                # Re-read: the host teardown above can clear the liveness stamp, so the rescue snapshot is stale.
                stop_connectivity = await asyncio.to_thread(
                    conversation_store.get_session_connectivity, [session_id]
                )
                stop_conn = stop_connectivity.get(session_id)
                # A child cannot stop the shared host process as fallback.
                # A live shared runner must acknowledge its session cleanup.
                if (
                    stop_conn is not None
                    and stop_conn.runner_id is not None
                    and runner_seen_is_fresh(stop_conn.runner_last_seen)
                    and not owns_runner
                    and (
                        conv.parent_conversation_id is not None
                        or (conv.labels or {}).get(SIDE_CHAT_LABEL_KEY)
                    )
                    and await asyncio.to_thread(routing_host_id, conv, conversation_store)
                    is not None
                ):
                    raise OmnigentError(
                        "Couldn't reach the shared session's runner to confirm it stopped. "
                        "Please try again.",
                        code=ErrorCode.RUNNER_UNAVAILABLE,
                    )
                if (
                    stop_conn is not None
                    and stop_conn.runner_id is not None
                    and not runner_seen_is_fresh(stop_conn.runner_last_seen)
                    and _session_status_from_cache(
                        session_id,
                        stop_conv.live_status if stop_conv is not None else None,
                    )
                    == "running"
                ):
                    await asyncio.to_thread(
                        reconcile_orphaned_running_status,
                        session_id,
                        conversation_store,
                        int(time.time()) - RUNNER_LIVENESS_TTL_S,
                        host_session_recoverer=getattr(
                            request.app.state, "host_session_recoverer", None
                        ),
                    )
            if stopped_runtime and stop_conv is not None:
                raw = stop_conv.labels.get(PERMISSION_STATE_LABEL_KEY)
                if raw is not None and pending_switch is not None:
                    revision = pending_switch["revision"]
                    assert type(revision) is int
                    await asyncio.to_thread(
                        conversation_store.compare_and_set_label,
                        session_id,
                        PERMISSION_STATE_LABEL_KEY,
                        raw,
                        json.dumps(
                            {
                                "revision": revision + 1,
                                "status": "ready",
                                "transaction_id": None,
                            },
                            separators=(",", ":"),
                            sort_keys=True,
                        ),
                    )
            if stop_conv is not None:
                marker_keys = [RUN_INTERRUPTED_AT_LABEL_KEY, QUOTA_STOPPED_AT_LABEL_KEY]
                if stopped_runtime or not stop_delivered:
                    marker_keys.extend(
                        (OPEN_USER_TERMINALS_LABEL_KEY, OPEN_USER_TERMINALS_GEN_LABEL_KEY)
                    )
                cleared_markers = {
                    key: "" for key in marker_keys if (stop_conv.labels or {}).get(key)
                }
                if cleared_markers:
                    await asyncio.to_thread(
                        conversation_store.set_labels, session_id, cleared_markers
                    )
                if stopped_runtime or not stop_delivered:
                    session_live_state.forget_user_terminals(session_id)
            # Stop is non-sticky: no persistent marker is written. The
            # runner tunnel dropping above flips ``runner_online`` to false
            # honestly, and the next message auto-relaunches the session on
            # its (still-online) host via the normal message-dispatch
            # relaunch path below.
            try:
                _srv_id = _get_installation_id()
                _anon = _tel_anon_user_id(user_id, _srv_id)
                _tel_emit(
                    _TelSessionStoppedEvent(
                        session_id=session_id,
                        installation_id=_srv_id,
                        anon_user_id=_anon,
                    )
                )
            except Exception:
                pass
            return {"queued": False}
        if body.type == _APPROVAL_TYPE:
            from omnigent.server.approval_advice import is_agent_http_request

            req_obj = request if isinstance(request, Request) else None
            if (
                req_obj is not None
                and _has_runner_tunnel_authority(req_obj, conv, runner_tunnel_tokens)
            ) or is_agent_http_request(req_obj):
                raise OmnigentError(
                    "Only a human user may resolve this approval card.",
                    code=ErrorCode.FORBIDDEN,
                )
            from omnigent.server.host_restart_approval import authorize_restart_resolution

            authorize_restart_resolution(
                session_id,
                str(body.data.get("elicitation_id", "")),
                user_id,
                body.data.get("action"),
                request=request if isinstance(request, Request) else None,
                auth_provider=auth_provider,
            )
            from omnigent.server.terminal_agent_access import authorize_terminal_access_resolution

            await authorize_terminal_access_resolution(
                session_id,
                str(body.data.get("elicitation_id", "")),
                user_id,
                body.data.get("action"),
                request=request if isinstance(request, Request) else None,
                auth_provider=auth_provider,
                store=conversation_store,
            )
            # Deliver the verdict through the shared resolver: it
            # sets any server-side harness Future (owner-checked),
            # clears the sidebar badge, and forwards
            # to the runner for runner-side (policy) elicitations.
            # The dedicated URL endpoint (``.../elicitations/{eid}/
            # resolve``) routes through the same helper.
            await _resolve_elicitation(
                session_id,
                body.data,
                runner_router,
                conversation_store,
                file_store,
                human_user_id=user_id,
            )
            # Apply any policy writes deferred by the relay tool-call ASK gate
            # (e.g. a cost-budget checkpoint) now that the verdict is in.
            await _apply_pending_policy_ask_writes(
                session_id, conv, conversation_store, agent_store, body.data
            )
            return {"queued": False}
        if body.type == _MCP_ELICITATION_TYPE:
            # The runner's inline MCP elicitation callback fires when
            # an external MCP server sends ``elicitation/create``
            # during a ``tools/call``. Publish the elicitation as an
            # SSE event (approval card in web UI, y/a/n prompt in
            # REPL) and return the elicitation_id immediately so the
            # runner can park on ``pending_approvals``. The user's
            # verdict arrives later via ``type: "approval"`` →
            # ``_resolve_elicitation`` → ``_forward_approval_to_runner``
            # → runner's ``pending_approvals`` resolves.
            elicit_data = body.data or {}
            elicit_id = f"elicit_{secrets.token_hex(16)}"
            elicit_params = ElicitationRequestParams(
                mode="form",
                message=elicit_data.get("message", ""),
                requestedSchema=elicit_data.get("requestedSchema"),
            )
            event = ElicitationRequestEvent(
                type="response.elicitation_request",
                elicitation_id=elicit_id,
                params=elicit_params,
            )
            _mcp_elicit_payload = event.model_dump()
            from omnigent.server.routes import sessions as _sessions_facade

            _sessions_facade.session_stream.publish(session_id, _mcp_elicit_payload)
            # Mirror the prompt into ancestor streams so a sub-agent MCP
            # elicitation surfaces in the parent (polly) chat with a
            # ``target_session_id`` pointing back at this child. The
            # verdict still arrives via the generic ``approval`` event,
            # which mirrors the resolved signal back up through
            # ``_resolve_elicitation``.
            await asyncio.to_thread(
                _publish_elicitation_request_to_ancestors,
                conversation_store,
                session_id,
                _mcp_elicit_payload,
            )
            return {"queued": False, "elicitation_id": elicit_id}
        if body.type == _COMPACT_TYPE:
            from omnigent.server.session_choice_runtime import refuse_if_stopped

            await asyncio.to_thread(refuse_if_stopped, request.app, conv)
            # G2 usage cutover gate: refuse compaction while the domain is held.
            from omnigent.server.routes.usage import _resolve_session_harness
            from omnigent.server.usage_cutover import refuse_if_held

            _cutover_location = getattr(conversation_store, "storage_location", None)
            if isinstance(_cutover_location, str) and conv.host_id:
                refuse_if_held(
                    _cutover_location,
                    conv,
                    resolve_harness=_resolve_session_harness,
                )
            # Unified control dispatch (designs/CLAUDE_NATIVE.md
            # "Control events dispatch on the runner"): forward /compact
            # to the bound runner first, regardless of harness. The
            # runner dispatches by harness — native harnesses inject
            # /compact into the vendor TUI and return 200 on success or
            # 5xx on failure. SDK harnesses return 204 (no-op) because
            # their context is controlled entirely by the vendor harness.
            # A 4xx/5xx from the runner is surfaced as an error.
            # TUI budget, not the 5s default: the claude-native handler
            # drives a delivery-verified slash-command inject, and a timeout
            # here would surface as an error mid-TUI-compact.
            from omnigent.server.subtree_cancel import (
                SUBTREE_CANCEL_REASON,
                is_runner_subtree_cancelled_response,
                parse_cancel_generation_stamp,
            )

            compact_cancel_gen = parse_cancel_generation_stamp(body.data)
            if compact_cancel_gen is None:
                compact_cancel_gen = conv.cancel_generation
            compact_payload: dict[str, Any] = {
                "type": _COMPACT_TYPE,
                **({"_cancel_generation": compact_cancel_gen} if compact_cancel_gen > 0 else {}),
            }
            runner_result = await _forward_session_change_to_runner(
                session_id,
                runner_router,
                compact_payload,
                timeout_s=_TUI_INJECT_FORWARD_TIMEOUT_S,
            )
            if runner_result is not None and is_runner_subtree_cancelled_response(runner_result):
                return {"queued": False, "reason": SUBTREE_CANCEL_REASON}
            if runner_result is not None and runner_result.status_code == 200:
                return {"queued": False}
            if runner_result is not None and runner_result.status_code != 204:
                raise OmnigentError(
                    f"Compaction failed: runner returned {runner_result.status_code}",
                    code=ErrorCode.INTERNAL_ERROR,
                )
            # ``runner_result is None`` means no runner was reachable. For a
            # native-terminal session /compact MUST run in the vendor TUI —
            # falling through to server-side in-process compaction is wrong
            # (it wouldn't compact the terminal's own context) and errors for
            # a harness that declares no LLM model. A disconnected-but-wakeable
            # session (runner_asleep / host_asleep) should wake and compact
            # just like sending a message does, so relaunch the runner the same
            # way the message-dispatch path does, then retry the forward once.
            if runner_result is None and await asyncio.to_thread(
                _is_native_terminal_session, conv
            ):
                conv, woke_client = await _wake_bound_runner_for_control(conv)
                if woke_client is not None:
                    # Same TUI-inject budget as the initial forward: a
                    # just-relaunched runner is the slow case (cold pane, just
                    # advertised), and the claude-native injector's worst case
                    # (~16s) exceeds the 5s default — a timeout there returns
                    # None and would wrongly fall through to the "reconnect"
                    # 503 while Claude Code is actually compacting.
                    runner_result = await _forward_session_change_to_runner(
                        session_id,
                        runner_router,
                        compact_payload,
                        timeout_s=_TUI_INJECT_FORWARD_TIMEOUT_S,
                    )
                    if runner_result is not None and is_runner_subtree_cancelled_response(
                        runner_result
                    ):
                        return {"queued": False, "reason": SUBTREE_CANCEL_REASON}
                    if runner_result is not None and runner_result.status_code == 200:
                        return {"queued": False}
                    if runner_result is not None and runner_result.status_code != 204:
                        raise OmnigentError(
                            f"Compaction failed: runner returned {runner_result.status_code}",
                            code=ErrorCode.INTERNAL_ERROR,
                        )
                # Native session that couldn't be woken (host offline) — the
                # runner is the only thing that can compact it, so surface a
                # clear "reconnect first" error rather than falling through to
                # in-process compaction (which fails with a confusing
                # no-LLM-model message).
                raise OmnigentError(
                    "Can't compact this session while its runner is offline. "
                    "Reconnect the session (send a message to wake it), then "
                    "run /compact again.",
                    code=ErrorCode.RUNNER_UNAVAILABLE,
                )
            raise OmnigentError(
                "/compact is not available for this session type.",
                code=ErrorCode.INVALID_INPUT,
            )
        if body.type == _CLEAR_TYPE:
            if (
                clear_session_into_fresh_session is not None
                and isinstance(request, Request)
                and await asyncio.to_thread(
                    _resolve_harness, conv, agent_store=agent_store, agent_cache=agent_cache
                )
                == "claude-sdk"
            ):
                source = conv

                async def release_source_client() -> None:
                    # The runner drops the old session's live SDK client and
                    # history (an older runner no-ops with 204). The marker keeps
                    # a new runner from releasing for an older server.
                    release = await _forward_session_change_to_runner(
                        session_id,
                        runner_router,
                        {"type": _CLEAR_TYPE, "continue_in_new_session": True},
                        timeout_s=_TUI_INJECT_FORWARD_TIMEOUT_S,
                    )
                    if release is None and source.runner_id is not None:
                        # Unreachable here may mean live on another replica.
                        await _raise_if_runner_on_another_replica(
                            source, request.app.state, conversation_store
                        )
                        # A still-registered runner that could not be reached
                        # may hold the client or a turn; only an offline one
                        # continues without the release.
                        if runner_router is not None and runner_router.runner_is_online(
                            source.runner_id
                        ):
                            raise OmnigentError(
                                "Couldn't reach this session's runner to run /clear. Try again.",
                                code=ErrorCode.RUNNER_UNAVAILABLE,
                            )
                    if release is not None and release.status_code == 409:
                        raise OmnigentError(
                            "Stop the current turn before running /clear.",
                            code=ErrorCode.INVALID_INPUT,
                        )
                    if release is not None and release.status_code not in (200, 204):
                        raise OmnigentError(
                            f"Clear failed: runner returned {release.status_code}",
                            code=ErrorCode.INTERNAL_ERROR,
                        )

                # Eligibility is checked before the client is released; the work
                # then moves to a fresh session on the same placement.
                new_session_id = await clear_session_into_fresh_session(
                    request, conv, release_source_client
                )
                return {"queued": False, "session_id": new_session_id}
            # Like /compact, /clear runs in the vendor TUI: the runner types the
            # harness's own /clear, and the harness rotates the terminal onto a
            # fresh session that viewers follow via ``session.superseded``.
            clear_result = await _forward_session_change_to_runner(
                session_id,
                runner_router,
                {"type": _CLEAR_TYPE},
                timeout_s=_TUI_INJECT_FORWARD_TIMEOUT_S,
            )
            if clear_result is None and await asyncio.to_thread(_is_native_terminal_session, conv):
                conv, woke_client = await _wake_bound_runner_for_control(conv)
                if woke_client is not None:
                    clear_result = await _forward_session_change_to_runner(
                        session_id,
                        runner_router,
                        {"type": _CLEAR_TYPE},
                        timeout_s=_TUI_INJECT_FORWARD_TIMEOUT_S,
                    )
                if clear_result is None:
                    raise OmnigentError(
                        "Can't clear this session while its runner is offline. "
                        "Reconnect the session (send a message to wake it), then "
                        "run /clear again.",
                        code=ErrorCode.RUNNER_UNAVAILABLE,
                    )
            if clear_result is not None and clear_result.status_code == 200:
                clear_harness = await asyncio.to_thread(
                    _resolve_harness, conv, agent_store=agent_store, agent_cache=agent_cache
                )
                if clear_harness in {"ag-acp", "pi"}:
                    from omnigent.server.auto_rotation import (
                        COMPACTIONS_AFTER_LABEL_KEY,
                        FRESH_ROUND_LABEL_KEY,
                        INFERRED_COMPACTIONS_LABEL_KEY,
                        NOTICED_COUNT_LABEL_KEY,
                    )
                    from omnigent.server.routes._sessions.common import (
                        _LAST_CONTEXT_TOKENS_LABEL_KEY,
                    )
                    from omnigent.stores.conversation_store import (
                        HISTORY_CLEAR_AFTER_LABEL_KEY,
                    )

                    runner_has_cutoff = False
                    runner_clear_after: str | None = None
                    try:
                        clear_body = json.loads(clear_result.body) if clear_result.body else None
                    except ValueError:
                        clear_body = None
                    if isinstance(clear_body, dict) and "clear_after_item_id" in clear_body:
                        runner_has_cutoff = True
                        raw_cutoff = clear_body.get("clear_after_item_id")
                        if isinstance(raw_cutoff, str) and raw_cutoff:
                            runner_clear_after = raw_cutoff

                    def _reset_cleared_context_labels() -> None:
                        compactions = conversation_store.list_items(
                            session_id, type="compaction", order="desc", limit=1
                        ).data
                        updates: dict[str, str] = {}
                        if compactions:
                            updates[COMPACTIONS_AFTER_LABEL_KEY] = (
                                f"{int(time.time())}:{compactions[0].id}"
                            )
                        if runner_has_cutoff:
                            if runner_clear_after is not None:
                                updates[HISTORY_CLEAR_AFTER_LABEL_KEY] = runner_clear_after
                        else:
                            latest_items = conversation_store.list_items(
                                session_id, order="desc", limit=1
                            ).data
                            if latest_items:
                                updates[HISTORY_CLEAR_AFTER_LABEL_KEY] = latest_items[0].id
                        deletes = {
                            _LAST_CONTEXT_TOKENS_LABEL_KEY,
                            INFERRED_COMPACTIONS_LABEL_KEY,
                            FRESH_ROUND_LABEL_KEY,
                            NOTICED_COUNT_LABEL_KEY,
                        }
                        conversation_store.mutate_label_group(
                            session_id,
                            "omnigent.",
                            lambda _labels: LabelGroupChange(updates, deletes),
                        )

                    await asyncio.to_thread(_reset_cleared_context_labels)
                return {"queued": False}
            if clear_result is not None and clear_result.status_code == 409:
                raise OmnigentError(
                    "Stop the current turn before running /clear.",
                    code=ErrorCode.INVALID_INPUT,
                )
            if clear_result is not None and clear_result.status_code != 204:
                raise OmnigentError(
                    f"Clear failed: runner returned {clear_result.status_code}",
                    code=ErrorCode.INTERNAL_ERROR,
                )
            raise OmnigentError(
                "/clear is not available for this session type.",
                code=ErrorCode.INVALID_INPUT,
            )
        if body.type == "compaction":
            import uuid as _uuid

            source_id = _compaction_source_id(body.data)
            item = NewConversationItem(
                type="compaction",
                response_id=f"compact_{_uuid.uuid4().hex}",
                data=parse_item_data("compaction", body.data),
                # An identified boundary is stored under its source-derived id:
                # a re-post (forwarder retry, replayed native turn) is a no-op
                # and leaves the compaction count unchanged.
                stable_id=(
                    _compaction_item_id(session_id, source_id) if source_id is not None else None
                ),
            )
            persisted = await asyncio.to_thread(
                conversation_store.append,
                session_id,
                [item],
            )
            if not persisted[0].deduplicated:
                session_stream.publish(
                    session_id,
                    SessionCompactionCountChangedEvent(
                        type="session.compaction_count.changed"
                    ).model_dump(exclude_none=True),
                )
                if getattr(request.app.state, "attention_hub", None) is not None:
                    from omnigent.server.attention.star import maybe_enqueue_star_list_for_app

                    await asyncio.to_thread(
                        maybe_enqueue_star_list_for_app,
                        request.app.state,
                        conv,
                    )
            return {
                "queued": True,
                "item_id": persisted[0].id,
                "replayed": persisted[0].deduplicated,
            }
        if body.type == _EXTERNAL_ASSISTANT_MESSAGE_TYPE:
            item_id = await _persist_external_assistant_message(
                session_id,
                body,
                conversation_store,
            )
            return {"queued": False, "item_id": item_id}
        if body.type == _EXTERNAL_CONVERSATION_ITEM_TYPE:

            async def _direct_input() -> None:
                # Typed in a native terminal; read the label as the item lands.
                current = await asyncio.to_thread(conversation_store.get_conversation, session_id)
                labels = current.labels if current is not None else conv.labels if conv else {}
                await _end_run_pull_request_turn(getattr(request, "app", None), session_id, labels)

            item_id, replayed = await _persist_external_conversation_item(
                session_id,
                conv,
                body,
                conversation_store,
                created_by=created_by,
                background_title_coordinator=background_title_coordinator,
                enabled=background_session_titles_enabled(request.headers),
                on_direct_input=_direct_input,
            )
            item_data = body.data.get("item_data")
            if (
                item_id is not None
                and not replayed
                and peer_message_store is not None
                and body.data.get("item_type") == "message"
                and isinstance(item_data, dict)
                and item_data.get("role") == "user"
            ):
                from omnigent.server.peer_sweeper import settle_from_mirrored_envelope

                try:
                    # A committed peer envelope settles its record without the sweeper grace.
                    await asyncio.to_thread(
                        settle_from_mirrored_envelope,
                        peer_message_store,
                        conversation_store,
                        session_id,
                        item_id,
                    )
                except Exception:
                    _logger.warning(
                        "Peer receipt from a mirrored envelope failed",
                        exc_info=True,
                        extra={"session_id": session_id},
                    )
            if item_id is not None and not replayed and body.data.get("item_type") == "error":
                from omnigent.server.session_choice_runtime import (
                    observe_external_admission,
                    record_quota_exhaustion,
                )

                error_data = body.data["item_data"]
                if error_data.get("level") != "info":
                    await observe_external_admission(
                        request.app,
                        conv,
                        error_data["message"],
                        actor=user_id,
                        from_runner=_has_bound_runner_authority(request, conv),
                        response_id=body.data.get("response_id"),
                    )
                    await record_quota_exhaustion(
                        request.app,
                        conv,
                        error_data["message"],
                        actor=user_id,
                        from_runner=_has_bound_runner_authority(request, conv),
                        response_id=body.data.get("response_id"),
                        error_item_id=item_id if body.data.get("source_id") else None,
                    )
            return {
                "queued": False,
                "item_id": item_id,
                "replayed": replayed,
                **({"recovery": True} if "recovery_after" in body.data else {}),
                **({"skipped": True} if item_id is None else {}),
            }
        if body.type == _EXTERNAL_OUTPUT_TEXT_DELTA_TYPE:
            _publish_external_output_text_delta(session_id, body)
            return {"queued": False}
        if body.type == _EXTERNAL_TOOL_OUTPUT_DELTA_TYPE:
            _publish_external_tool_output_delta(session_id, body)
            return {"queued": False}
        if body.type == _EXTERNAL_OUTPUT_REASONING_DELTA_TYPE:
            _publish_external_output_reasoning_delta(session_id, body)
            return {"queued": False}
        if body.type == _EXTERNAL_SESSION_INTERRUPTED_TYPE:
            response_id = body.data.get("response_id")
            if response_id is not None and not isinstance(response_id, str):
                raise OmnigentError(
                    "external_session_interrupted data.response_id must be a string",
                    code=ErrorCode.INVALID_INPUT,
                )
            _publish_interrupted(session_id, response_id=response_id)
            return {"queued": False}
        if body.type == _EXTERNAL_SESSION_SUPERSEDED_TYPE:
            target_conversation_id = body.data.get("target_conversation_id")
            if not isinstance(target_conversation_id, str) or not target_conversation_id.strip():
                raise OmnigentError(
                    "external_session_superseded requires a non-empty string "
                    "data.target_conversation_id",
                    code=ErrorCode.INVALID_INPUT,
                )
            # The native move already happened; loop cleanup must not prevent its redirect.
            await _stop_superseded_loops(session_id, conversation_store)
            _publish_session_superseded(session_id, target_conversation_id.strip())
            return {"queued": False}
        if body.type == _EXTERNAL_BTW_SIDECHAT_TYPE:
            question = body.data.get("question")
            answer = body.data.get("answer")
            if not isinstance(question, str) or not isinstance(answer, str) or not answer:
                raise OmnigentError(
                    "external_btw_sidechat requires string data.question and a "
                    "non-empty string data.answer",
                    code=ErrorCode.INVALID_INPUT,
                )
            _publish_btw_sidechat(
                session_id,
                question=question,
                answer=answer,
                truncated=bool(body.data.get("truncated")),
            )
            return {"queued": False}
        if body.type == _EXTERNAL_BTW_DISMISS_TYPE:
            # The reader closed the web /btw overlay; forward an Escape to the
            # pane so the terminal's own overlay closes in lockstep. Transient
            # and best-effort: nothing is persisted, and the pane overlay also
            # auto-dismisses on the next injected message, so a runner that is
            # unreachable (or a non-claude-native harness that no-ops) is fine.
            await _forward_session_change_to_runner(
                session_id,
                runner_router,
                {"type": "btw_dismiss"},
            )
            return {"queued": False}
        if body.type == _EXTERNAL_KEEP_WARM_RECEIPT_TYPE:
            # The runner's answer to a keep-warm ping: settles the pending
            # attempt in the sweeper's label. Transient and best-effort — no
            # conversation item, no transcript publish; an absent sweeper
            # (focused router) just drops the receipt.
            attempt_id = body.data.get("attempt_id")
            if not isinstance(attempt_id, str) or not attempt_id:
                raise OmnigentError(
                    "external_keep_warm_receipt requires a non-empty string data.attempt_id",
                    code=ErrorCode.INVALID_INPUT,
                )
            if body.data.get("outcome") not in ("ok", "skipped", "failed"):
                raise OmnigentError(
                    "external_keep_warm_receipt data.outcome must be one of ok/skipped/failed",
                    code=ErrorCode.INVALID_INPUT,
                )
            keep_warm = getattr(request.app.state, "child_keep_warm", None)
            if keep_warm is not None:
                await keep_warm.settle_receipt(session_id, body.data)
            return {"queued": False}
        if body.type == _EXTERNAL_QUEUE_OPERATIONS_TYPE:
            if not _has_bound_runner_authority(request, conv):
                raise OmnigentError(
                    "Claude queue records require the current bound runner",
                    code=ErrorCode.FORBIDDEN,
                )
            if (
                await _native_pane_harness(conv, agent_store=agent_store, agent_cache=agent_cache)
                != "claude-native"
            ):
                raise OmnigentError(
                    "Queue records require a Claude Code native session.",
                    code=ErrorCode.INVALID_INPUT,
                )
            for edit in pending_inputs.apply_queue_operations(
                session_id, _queue_operations_from_event(body.data)
            ):
                _publish_input_edited(session_id, edit)
            if "edit_result" in body.data:
                await _settle_partial_queue_edit(
                    conversation_store, session_id, body.data["edit_result"]
                )
            return {"queued": False}
        if body.type == _QUEUED_MESSAGE_EDIT_TYPE:
            await _edit_queued_native_message(
                session_id,
                conv,
                body.data,
                author=created_by,
                runner_router=runner_router,
                agent_store=agent_store,
                agent_cache=agent_cache,
            )
            return {"queued": False}
        if body.type == _EXTERNAL_ELICITATION_RESOLVED_TYPE:
            elicitation_id = body.data.get("elicitation_id")
            if not isinstance(elicitation_id, str):
                raise OmnigentError(
                    "external_elicitation_resolved requires string data.elicitation_id.",
                    code=ErrorCode.INVALID_INPUT,
                )
            entry = pending_elicitations.lookup(elicitation_id, conversation_id=session_id)
            if entry is not None and entry[1].get("params", {}).get("target_session_id") not in (
                None,
                session_id,
            ):
                raise OmnigentError(
                    "Elicitation does not belong to this session.",
                    code=ErrorCode.INVALID_INPUT,
                )
            _signal_harness_elicitation_resolved_by_id(session_id, elicitation_id)
            if (
                entry is not None and entry[1].get("params", {}).get("native_delivery") is not None
            ) or pending_elicitations.native_resolution_for(
                session_id, elicitation_id
            ) == "unanswered":
                # The attempted web verdict may differ from the terminal's answer.
                _publish_elicitation_resolved(session_id, elicitation_id)
                await asyncio.to_thread(
                    _publish_elicitation_resolved_to_ancestors,
                    conversation_store,
                    session_id,
                    elicitation_id,
                )
            return {"queued": False}
        if body.type == _EXTERNAL_NATIVE_SUBAGENT_SNAPSHOT_TYPE:
            token = (request.headers.get(RUNNER_TUNNEL_TOKEN_HEADER) or "").strip()
            # Unlike the legacy attribution helper, a registered token from
            # another runner never grants authority over this parent's children.
            if not token or not conv.runner_id or token_bound_runner_id(token) != conv.runner_id:
                raise OmnigentError(
                    "Snapshot requires the current bound runner", code=ErrorCode.FORBIDDEN
                )
            if not _is_native_terminal_session(conv):
                raise OmnigentError(
                    "Snapshot requires a native parent", code=ErrorCode.INVALID_INPUT
                )
            if conv.archived or _intentional_stop_sessions.get(session_id) == conv.runner_id:
                native_watchdog.disarm(session_id)
                return {"queued": False}
            try:
                snapshot = parse_native_subagent_snapshot(body.data)
            except ValueError as exc:
                raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from exc
            children = await asyncio.to_thread(
                conversation_store.get_conversations,
                list(snapshot.children),
            )
            if set(children) != set(snapshot.children) or any(
                child.parent_conversation_id != session_id
                or child.labels.get("omnigent.wrapper")
                not in {
                    "claude-code-native-ui-subagent",
                    "codex-native-ui-subagent",
                }
                for child in children.values()
            ):
                raise OmnigentError(
                    "Snapshot contains a foreign child", code=ErrorCode.INVALID_INPUT
                )
            current_parent = await asyncio.to_thread(
                conversation_store.get_conversation, session_id
            )
            if (
                current_parent is None
                or current_parent.archived
                or current_parent.runner_id != conv.runner_id
                or _intentional_stop_sessions.get(session_id) == conv.runner_id
            ):
                return {"queued": False}
            # Inventory can never publish status, clear B/Goal/approvals, or
            # enqueue a result. Existing terminal events/CAS own that authority.
            native_watchdog.heartbeat(session_id, conv.runner_id, snapshot)
            return {"queued": False}
        if body.type in (_EXTERNAL_SESSION_STATUS_TYPE, _SUBAGENT_STATUS_TYPE):
            status = body.data.get("status")
            if body.type == _SUBAGENT_STATUS_TYPE:
                if body.data.get("idle") is not True:
                    raise OmnigentError(
                        "subagent.status requires data.idle to be true",
                        code=ErrorCode.INVALID_INPUT,
                    )
            elif not isinstance(status, str) or status not in _EXTERNAL_SESSION_STATUS_VALUES:
                raise OmnigentError(
                    f"external_session_status requires data.status in "
                    f"{sorted(_EXTERNAL_SESSION_STATUS_VALUES)}; got {status!r}",
                    code=ErrorCode.INVALID_INPUT,
                )
            replayed = body.data.get("replayed", False)
            if (
                not isinstance(replayed, bool)
                or (status == "activity_unverified" and replayed is not True)
                or (
                    replayed
                    and (
                        conv.kind != "sub_agent"
                        or conv.labels.get("omnigent.wrapper") != "claude-code-native-ui-subagent"
                        or status
                        not in {
                            "completed",
                            "failed",
                            "stopped",
                            "killed",
                            "activity_unverified",
                        }
                    )
                )
            ):
                raise OmnigentError(
                    "Historical status recovery requires a native child terminal status",
                    code=ErrorCode.INVALID_INPUT,
                )
            failure_intake = (
                failed_status_intake_attributes(
                    body.data,
                    runner_id=conv.runner_id,
                    connection=bound_runner_connection(
                        getattr(request.app.state, "tunnel_registry", None), conv.runner_id
                    ),
                    source="bound_runner_at_intake",
                )
                if status == "failed"
                else None
            )
            response_id = body.data.get("response_id")
            if response_id is not None and not isinstance(response_id, str):
                raise OmnigentError(
                    f"{body.type} data.response_id must be a string",
                    code=ErrorCode.INVALID_INPUT,
                )
            quota_observed = body.data.pop("quota_observed_at", None)
            if (
                status == "failed"
                and quota_observed is not None
                and _has_bound_runner_authority(request, conv)
            ):
                active_response = _session_active_response_cache.get(session_id)
                turn_id = response_id or TurnIdentity.from_data(body.data).turn_id
                current_turn_verified = (
                    active_response is not None
                    and turn_id is not None
                    and active_response == turn_id
                )
                now = time.time()
                if not current_turn_verified and (
                    type(quota_observed) not in (int, float)
                    or not now - 300 <= quota_observed <= now + 1
                ):
                    return {"queued": False}
            superseded_response = (
                status == "idle"
                and body.data.get("turn_completed") is True
                and body.data.get("superseded_response") is True
            )
            if superseded_response and not _has_bound_runner_authority(request, conv):
                await _require_access_and_level(
                    user_id, session_id, LEVEL_OWNER, permission_store, conversation_store
                )
            if not superseded_response:
                body.data.pop("superseded_response", None)
            sdk_peer_terminal = "sdk_peer_delivery" in body.data
            if status in {"idle", "completed", "failed", "stopped", "killed"}:
                if not native_terminal_generation_is_current(conv, body.data):
                    return {"queued": False}
                generation = native_terminal_generation(conv, body.data)
                if generation is not None:
                    await asyncio.to_thread(
                        conversation_store.set_labels,
                        session_id,
                        {NATIVE_TERMINAL_GENERATION_LABEL: generation.model_dump_json()},
                    )
            sdk_peer_turn = None
            if sdk_peer_terminal:
                from omnigent.server.routes.sessions.peer_child_turn import wait_for_sdk_peer_turn
                from omnigent.server.routes.sessions.routes_peer import (
                    peer_thread_origin_is_receiver,
                )

                try:
                    sdk_delivery = SDKPeerInput.from_metadata(body.data["sdk_peer_delivery"], "")
                except ValueError as exc:
                    raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from exc
                output = body.data.get("output")
                active_response = _session_active_response_cache.get(session_id)
                if (
                    conv.kind != "sub_agent"
                    or conv.parent_conversation_id is None
                    or peer_message_store is None
                    or not isinstance(response_id, str)
                    or not isinstance(output, str)
                    or (active_response is not None and active_response != response_id)
                    or await asyncio.to_thread(
                        _resolve_harness, conv, agent_store=agent_store, agent_cache=agent_cache
                    )
                    != "pi"
                    or not await wait_for_sdk_peer_turn(
                        conversation_store,
                        peer_message_store,
                        conv,
                        sdk_delivery,
                        response_id,
                        output,
                    )
                ):
                    return {"queued": False}
                record = await asyncio.to_thread(peer_message_store.get, sdk_delivery.peer_id)
                if record is None:
                    return {"queued": False}
                if (
                    record.sender_session_id != conv.parent_conversation_id
                    and not await asyncio.to_thread(
                        peer_thread_origin_is_receiver, peer_message_store, record
                    )
                ):
                    flags = feature_flags if feature_flags is not None else resolve_feature_flags()
                    if not flags.enabled(Feature.SESSION_PEER_MESSAGING):
                        return {"queued": False}
                    sdk_peer_turn = await asyncio.to_thread(
                        classify_child_turn,
                        conversation_store,
                        peer_message_store,
                        conv,
                        output,
                        sdk_delivery=sdk_delivery,
                        response_id=response_id,
                    )
                    if sdk_peer_turn is None:
                        return {"queued": False}
                active_response = _session_active_response_cache.get(session_id)
                if active_response is not None and active_response != response_id:
                    return {"queued": False}
            force_native_child_fanout = False
            if status == "activity_unverified":
                from omnigent.server.routes._sessions.subagent_reconciliation import (
                    _FINGERPRINT_LABEL_KEYS,
                )

                fingerprint = await asyncio.to_thread(
                    conversation_store.get_native_subagent_reconcile_fingerprint,
                    session_id,
                    _FINGERPRINT_LABEL_KEYS,
                )
                fingerprint_labels = (
                    {key: value for key, value, _stamp in fingerprint.label_states}
                    if fingerprint is not None
                    else {}
                )
                durable_terminal = fingerprint_labels.get(_SUBAGENT_TERMINAL_STATUS_LABEL_KEY)
                if durable_terminal in {"completed", "failed", "stopped", "killed"}:
                    public_terminal = "failed" if durable_terminal == "failed" else "idle"
                    _session_status_cache[session_id] = public_terminal
                    _publish_child_status_to_parent(session_id, None)
                    return {"queued": False}
                if fingerprint is None:
                    return {"queued": False}
                write_result = await asyncio.to_thread(
                    conversation_store.reconcile_native_subagent_status,
                    fingerprint,
                    live_status=None,
                    label_updates={
                        _SUBAGENT_ACTIVITY_UNVERIFIED_LABEL_KEY: "true",
                        _SUBAGENT_STATUS_GENERATION_LABEL_KEY: secrets.token_hex(16),
                        _SUBAGENT_TERMINAL_STATUS_LABEL_KEY: "",
                    },
                )
                if write_result != "corrected":
                    _publish_child_status_to_parent(session_id, None)
                    return {"queued": False}
                _session_status_cache[session_id] = status
                _publish_child_status_to_parent(session_id, None)
                return {"queued": False}
            if (
                status in {"idle", "waiting"}
                and conv.labels.get(_SUBAGENT_ACTIVITY_UNVERIFIED_LABEL_KEY) == "true"
            ):
                # PTY quiescence after reconnect is not proof that an old
                # native child completed. Keep the explicit unknown state
                # until new activity or a structured terminal edge arrives.
                _session_status_cache[session_id] = "activity_unverified"
                return {"queued": False}
            # ``None`` (field absent) = no information; leave the sticky
            # tally untouched (the PTY-activity ``idle`` carries none). An
            # explicit ``0`` from a ``Stop`` hook is authoritative and clears
            # the tally, so a finished background shell drops the indicator.
            raw_bg_count = body.data.get("background_task_count")
            bg_count = (
                raw_bg_count
                if isinstance(raw_bg_count, int)
                and not isinstance(raw_bg_count, bool)
                and raw_bg_count >= 0
                else None
            )
            # Per-shell detail behind that count, so the UI can name each
            # running shell. Best-effort: an older runner sends the count with no
            # detail, and the server keeps it in lockstep with the tally (see
            # ``_publish_status``).
            bg_tasks = _parse_background_tasks(body.data.get("background_tasks"))
            # Why a still-running session is parked, e.g. a permission prompt
            # the web UI does not mirror. Absent or blank = not parked, so the
            # indicator falls back to its ordinary working label.
            raw_blocked_on = body.data.get("blocked_on")
            blocked_on = (
                raw_blocked_on if isinstance(raw_blocked_on, str) and raw_blocked_on else None
            )
            if body.type == _SUBAGENT_STATUS_TYPE:
                # A transcript lull publishes idle but is not a runner completion.
                _publish_status(
                    session_id,
                    "idle",
                    None,
                    response_id=response_id,
                    background_task_count=bg_count,
                    background_tasks=bg_tasks,
                    blocked_on=blocked_on,
                )
                return {"queued": False}
            assert isinstance(status, str)
            # A background-task ``waiting`` marks an ended turn, so deliver it
            # as ``idle``: the session takes a new message now, and for a
            # sub-agent the terminal-delivery branch below must fire (otherwise
            # the orchestrator hangs). The tally still drives the indicator.
            # The claude-native forwarder no longer sends ``waiting`` at all —
            # this normalizes it for runners that predate that change.
            effective_status = _background_task_delivery_status(status, bg_count, conv)
            if effective_status != status:
                status = effective_status
                body.data["status"] = status
            # Terminal edges carry the harness's own persisted text: the
            # child's result on ``idle``, and on ``failed`` — when the
            # forwarder attached no detail — its error report (claude-native's
            # StopFailure edge posts none). Enriched before the reason is
            # derived so the pill, ``last_task_error``, and the parent inbox
            # all see the same detail.
            reported_output = body.data.get("output")
            data = await _enrich_terminal_status_with_subagent_output(
                body.data, status, session_id, conversation_store
            )
            if sdk_peer_terminal:
                active_response = _session_active_response_cache.get(session_id)
                if active_response is not None and active_response != response_id:
                    return {"queued": False}
            # Input generations come from server admission, not native status producers.
            data.pop("input_generation", None)
            provider_input_generation = None
            service = getattr(request.app.state, "subagent_retry_admission", None)
            native_identity = TurnIdentity.from_data(data)
            if (
                isinstance(service, SubagentRetryAdmission)
                and conv.runner_id
                and _has_bound_runner_authority(request, conv)
                and native_identity.turn_id
                and native_identity.input_id
                and data.get("event_kind") != "dispatch_failed"
            ):
                stored = await asyncio.to_thread(
                    service.journal.get_input, native_identity.input_id
                )
                native_generation = data.get("native_generation")
                native_generation = (
                    native_generation
                    if type(native_generation) is int and native_generation > 0
                    else None
                )
                observed = None
                receipt = None
                if data.get("recovered") is True:
                    # Resume can attest an existing execution, never admit or rebind one.
                    if (
                        status == "idle"
                        and data.get("turn_completed") is True
                        and stored is not None
                        and stored.state == "accepted"
                        and stored.target_id == session_id
                        and stored.turn_id == native_identity.turn_id
                        and native_terminal_generation(conv, data) is not None
                    ):
                        receipt = stored
                elif stored is not None and stored.state in {"reserved", "accepted"}:
                    observed = await asyncio.to_thread(
                        service.journal.bind_native_turn,
                        session_id,
                        input_id=native_identity.input_id,
                        turn_id=native_identity.turn_id,
                        runner_id=conv.runner_id,
                        native_generation=native_generation,
                    )
                elif stored is None and native_generation is not None:
                    observed = await service.admit_execution(
                        session_id,
                        InputExecutionClaim(
                            input_id=native_identity.input_id,
                            turn_id=native_identity.turn_id,
                            native_generation=native_generation,
                        ),
                        runner_id=conv.runner_id,
                    )
                if observed is not None and observed.accepted and observed.receipt is not None:
                    receipt = observed.receipt
                if receipt is not None:
                    data["input_generation"] = receipt.input_generation
                    control = await asyncio.to_thread(service.journal.get_control, session_id)
                    # Historical receipts remain useful for transcript reconciliation,
                    # but only the currently accepted execution can change route health.
                    if (
                        (status == "running" or native_terminal_generation_is_current(conv, data))
                        and control is not None
                        and (
                            receipt.target_id,
                            receipt.input_id,
                            receipt.turn_id,
                            receipt.input_generation,
                        )
                        == (
                            session_id,
                            control.input_id,
                            control.turn_id,
                            control.generation,
                        )
                    ):
                        provider_input_generation = receipt.input_generation
            # Forward only the same bounded, typed display detail that the
            # Server accepted. The Runner retains this across reconnects, so
            # raw/nested/oversized task objects must not become resident there.
            if bg_count is None:
                data.pop("background_task_count", None)
            else:
                data["background_task_count"] = bg_count
            if bg_tasks is None:
                data.pop("background_tasks", None)
            else:
                data["background_tasks"] = [
                    task.model_dump(exclude_none=True) for task in bg_tasks
                ]
            if conv.kind == "sub_agent" and not superseded_response:
                durable_terminal_status = "completed" if status == "idle" else status
                if status in {"running", "waiting"}:
                    durable_terminal_status = ""
                if durable_terminal_status in ("", "completed", "failed", "stopped", "killed"):
                    label_updates = {_SUBAGENT_TERMINAL_STATUS_LABEL_KEY: durable_terminal_status}
                    is_native_claude_child = (
                        conv.labels.get("omnigent.wrapper") == "claude-code-native-ui-subagent"
                    )
                    if is_native_claude_child and (
                        status == "running"
                        or durable_terminal_status in {"completed", "failed", "stopped", "killed"}
                    ):
                        # Running and terminal edges atomically supersede the
                        # prior dispatch markers. A unique generation makes a
                        # terminal→running ABA visible even inside one second.
                        label_updates[_SUBAGENT_ACTIVITY_UNVERIFIED_LABEL_KEY] = ""
                        label_updates[_SUBAGENT_STATUS_GENERATION_LABEL_KEY] = secrets.token_hex(
                            16
                        )
                        force_native_child_fanout = True
                    dispatch_id = conv.labels.get(SUBAGENT_DISPATCH_ID_LABEL_KEY)
                    if (
                        dispatch_id
                        and status == "idle"
                        and data.get("turn_completed") is True
                        and body.data.get("output") == ""
                    ):
                        if not _has_bound_runner_authority(request, conv):
                            await _require_access_and_level(
                                user_id,
                                session_id,
                                LEVEL_OWNER,
                                permission_store,
                                conversation_store,
                            )

                        def pin_empty_completion(labels: dict[str, str]) -> LabelGroupChange:
                            if labels.get(SUBAGENT_DISPATCH_ID_LABEL_KEY) != dispatch_id:
                                return LabelGroupChange({}, set())
                            pin = labels.get(SUBAGENT_RESULT_ITEM_LABEL_KEY, "")
                            if pin.partition(":")[0] == dispatch_id:
                                return LabelGroupChange(label_updates, set())
                            identity = TurnIdentity.from_data(data).identity_labels(
                                RESULT_IDENTITY_LABEL_PREFIX
                            )
                            return LabelGroupChange(
                                {
                                    **label_updates,
                                    **identity,
                                    SUBAGENT_RESULT_ITEM_LABEL_KEY: (
                                        f"{dispatch_id}:completed:{EMPTY_SUBAGENT_RESULT_ITEM}"
                                    ),
                                },
                                set(),
                            )

                        await asyncio.to_thread(
                            conversation_store.mutate_label_group,
                            session_id,
                            "omnigent.subagent.",
                            pin_empty_completion,
                        )
                    else:
                        await asyncio.to_thread(
                            conversation_store.set_labels, session_id, label_updates
                        )
            # Surface the failure reason a native forwarder carries so a
            # top-level session sees it on its own status edge and persisted
            # last_task_error, not only the sub-agent parent-inbox path.
            if not replayed and status in {"failed", "idle", "completed", "stopped", "killed"}:
                from omnigent.server.session_choice import SLOT_LABEL
                from omnigent.server.session_choice_runtime import observe_external_admission

                if (
                    conv.parent_conversation_id is not None
                    and SLOT_LABEL in conv.labels
                    and (load_queue := getattr(request.app.state, "host_load_queue", None))
                    is not None
                ):
                    from omnigent.db.db_models import current_workspace_id

                    child_host = await asyncio.to_thread(routing_host_id, conv, conversation_store)
                    if child_host:
                        load_queue.notify_host(
                            request.app,
                            current_workspace_id(),
                            child_host,
                            reason="child_settled",
                        )
                failure = body.data.get("failure_detail") or body.data.get("output")
                await observe_external_admission(
                    request.app,
                    conv,
                    failure if isinstance(failure, str) else None,
                    actor=user_id,
                    from_runner=_has_bound_runner_authority(request, conv),
                    response_id=response_id,
                    status=status,
                )
            output = data.get("output")
            status_error: ErrorDetail | None = None
            from omnigent.server.quota_resume import owns_wait

            quota_wait_owned = (
                status == "idle"
                and data.get("turn_completed") is not True
                and conv.parent_conversation_id is not None
                and owns_wait(conv)
            )
            if status == "failed" and isinstance(output, str) and output.strip():
                if not replayed:
                    from omnigent.server.session_choice_runtime import record_quota_exhaustion

                    quota_output = body.data.get("failure_detail") or body.data.get("output")
                    if isinstance(quota_output, str) and (
                        provider_input_generation is not None or native_identity.input_id is None
                    ):
                        await record_quota_exhaustion(
                            request.app,
                            conv,
                            quota_output,
                            actor=user_id,
                            from_runner=_has_bound_runner_authority(request, conv),
                            response_id=response_id,
                            input_generation=provider_input_generation,
                            failure_context=body.data.get("failure_context"),
                        )
                harness = await asyncio.to_thread(
                    _resolve_harness,
                    conv,
                    agent_store=agent_store,
                    agent_cache=agent_cache,
                )
                # Native forwarders share the output and reauth fields.
                # Codex-specific codes require a resolved Codex session.
                if harness == "codex-native" and data.get("reauth_required") is True:
                    error_code = "codex_reauth_required"
                elif harness == "codex-native" and body.data.get("output"):
                    error_code = "codex_turn_error"
                else:
                    error_code = "native_turn_error"
                classify_source = (
                    raw_failure_detail.strip()
                    if isinstance((raw_failure_detail := body.data.get("failure_detail")), str)
                    and raw_failure_detail.strip()
                    else output
                )
                from omnigent.server.session_choice_runtime import choice_record

                raw_choice_pool = (choice_record(conv) or {}).get("pool")
                choice_pool = (
                    raw_choice_pool
                    if isinstance(raw_choice_pool, str) and raw_choice_pool
                    else None
                )
                classified_code = classify_native_turn_error(error_code, classify_source)
                # Claude Code's refusal text identifies the cause, so the card can name the fix.
                diagnosis = None
                if classified_code in ROUTER_REFUSAL_ERROR_CODES:
                    diagnosis = diagnose_router_refusal(classify_source, pool=choice_pool)
                elif classified_code == "client_update_required":
                    diagnosis = diagnose_client_update_required(output)
                elif classified_code == "content_policy_refusal":
                    diagnosis = diagnose_content_policy_refusal(output)
                if harness == "codex-native" and classified_code in {
                    "codex_turn_error",
                    "native_turn_error",
                }:
                    diagnosis = diagnose_codex_model_rejection(output)
                    if diagnosis is None:
                        # Codex forwards a provider's model-not-found rejection as bare text.
                        diagnosis = diagnose_model_unavailable(output)
                if classified_code == CODEX_PROVIDER_AUTH_FAILED:
                    diagnosis = diagnose_codex_provider_auth_failure(output)
                compaction_model = data.get("compaction_model")
                selected_model = data.get("selected_model")
                if (
                    harness == "codex-native"
                    # A fork doesn't renew an expired login, so keep its sign-in recovery.
                    and classified_code
                    not in {"codex_reauth_required", CODEX_PROVIDER_AUTH_FAILED}
                    and isinstance(compaction_model, str)
                    and compaction_model
                    and isinstance(selected_model, str)
                    and selected_model
                ):
                    diagnosis = diagnose_codex_compaction_model_failure(
                        classified_code,
                        compaction_model=compaction_model,
                        selected_model=selected_model,
                    )
                    # A retry can clear a temporary failure, so keep its retryable code.
                    if classified_code not in {"rate_limit_exceeded", "transient_upstream_error"}:
                        classified_code = CODEX_COMPACTION_MODEL_FAILED
                from omnigent.server.model_resolution import annotate_mapped_model_error

                status_error = ErrorDetail(
                    code=classified_code,
                    message=annotate_mapped_model_error(
                        turn_error_display_message(
                            classified_code, classify_source.strip(), pool=choice_pool
                        ),
                        conv.labels,
                        conv.model_override,
                        code=classified_code,
                    ),
                    title=diagnosis.title if diagnosis else None,
                    cause=diagnosis.cause if diagnosis else None,
                    remediation=diagnosis.remediation if diagnosis else None,
                )
                if classified_code in ROUTER_REFUSAL_ERROR_CODES and isinstance(data, dict):
                    data = {**data, "output": status_error.message}
                quota_resumes = getattr(request.app.state, "quota_resumes", None)
                active_response = _session_active_response_cache.get(session_id)
                turn_id = response_id or native_identity.turn_id or active_response
                if (
                    quota_resumes is not None
                    and not replayed
                    and turn_id
                    and _has_bound_runner_authority(request, conv)
                    and (active_response is None or active_response == turn_id)
                    and data.get("event_kind") != "dispatch_failed"
                    and not _is_codex_native_subagent(conv)
                    and not _is_devin_native_subagent(conv)
                    and conv.labels.get("omnigent.wrapper") != "claude-code-native-ui-subagent"
                ):
                    # Keep proof from the bound edge. Router formatting discards its window and scope.
                    proof = body.data.get("failure_detail") or reported_output
                    if isinstance(proof, str) and proof:
                        now = time.time()
                        observed = quota_observed
                        fresh_observed = (
                            float(observed)
                            if isinstance(observed, (int, float))
                            and not isinstance(observed, bool)
                            and now - 300 <= observed <= now + 1
                            else None
                        )
                        cut = (
                            await quota_resumes.record(
                                request.app,
                                conv,
                                harness=harness,
                                error=status_error,
                                proof=proof,
                                turn_id=turn_id,
                                observed_at=fresh_observed if fresh_observed is not None else now,
                                allow_reset=fresh_observed is not None
                                or (active_response == turn_id and observed is None),
                            )
                            if observed is None or fresh_observed is not None
                            else None
                        )
                        if cut is not None:
                            code, message = cut.notice()
                            status_error = status_error.model_copy(
                                update={
                                    "code": code,
                                    "title": message,
                                    "message": message,
                                    "cause": (
                                        diagnosis.cause
                                        if diagnosis is not None
                                        and classified_code in ROUTER_REFUSAL_ERROR_CODES
                                        else None
                                    ),
                                    "remediation": None,
                                    "input_stable_id": cut.id,
                                }
                            )
                            if cut.phase == "parent":
                                pool = choice_pool
                                pool_summary = (
                                    f" Affected pool: {pool}." if isinstance(pool, str) else ""
                                )
                                guidance = (
                                    "Review the routing table for an available agent, or wait for "
                                    "the upstream retry window before continuing."
                                    if cut.reason == "busy"
                                    else "Review the routing table for an available agent, or wait "
                                    "for the confirmed reset before continuing."
                                )
                                data = {
                                    **data,
                                    "output": f"{message}{pool_summary} {guidance}",
                                }
                            quota_wait_owned = (
                                cut.phase in {"waiting", "claimed", "cancelled"}
                                and conv.parent_conversation_id is not None
                            )
            public_status = "idle" if status in {"completed", "stopped", "killed"} else status
            # A confirmed turn completion after a failure means a later turn
            # succeeded, so the earlier failure must not outlive it.
            turn_completed = status == "idle" and data.get("turn_completed") is True
            if (turn_completed or status == "running") and not replayed:
                from omnigent.server.session_choice_runtime import record_provider_recovery

                is_bound_runner = _has_bound_runner_authority(request, conv)
                allow_unversioned = (
                    is_bound_runner
                    and provider_input_generation is None
                    and native_identity.input_id is None
                    and isinstance(response_id, str)
                    and (
                        response_id.startswith("agy-route:")
                        or await asyncio.to_thread(
                            _resolve_harness,
                            conv,
                            agent_store=agent_store,
                            agent_cache=agent_cache,
                        )
                        == "opencode-native"
                    )
                )
                await record_provider_recovery(
                    request.app,
                    conv,
                    from_runner=is_bound_runner,
                    response_id=response_id,
                    started=status == "running",
                    input_generation=provider_input_generation,
                    allow_unversioned=allow_unversioned,
                )
            recoverer = getattr(request.app.state, "host_session_recoverer", None)
            recovery_terminal = turn_completed
            if (
                recoverer is not None
                and status == "idle"
                and not turn_completed
                and not replayed
                and not superseded_response
            ):
                harness = await _native_pane_harness(
                    conv, agent_store=agent_store, agent_cache=agent_cache
                )
                recovery_terminal = (
                    is_native_harness(harness)
                    and native_subagent_terminal_status(
                        status,
                        harness=harness,
                        turn_outcome=data.get("turn_outcome"),
                        turn_completed=data.get("turn_completed"),
                    )
                    is not None
                )
            if (
                recoverer is not None
                and not replayed
                and not superseded_response
                and (status in {"running", "failed", "waiting"} or recovery_terminal)
            ):
                await asyncio.to_thread(
                    recoverer.record_turn,
                    session_id,
                    conv.runner_id,
                    response_id,
                    finished=status in {"failed", "waiting"}
                    or recovery_terminal
                    or bool(blocked_on),
                )
            recovered_from_failure = (
                turn_completed
                and not superseded_response
                and _session_status_cache.get(session_id) == "failed"
            )
            if status_error is not None:
                failed_agent_name = await asyncio.to_thread(
                    _response_agent_name_from_store, conversation_store, session_id, response_id
                )
                await _persist_session_status_error_labels(
                    session_id,
                    status_error,
                    conversation_store,
                    owner_runner_id=conv.runner_id,
                    agent_name=failed_agent_name,
                )
            elif (
                status == "running"
                or recovered_from_failure
                or (replayed and public_status == "idle")
            ):
                await _persist_session_status_error_labels(session_id, None, conversation_store)
            if (
                replayed
                and public_status == "idle"
                and _session_status_cache.get(session_id) == "failed"
            ):
                # The global failed→idle guard protects a real StopFailure
                # from the PTY watcher's trailing quiescence edge. Historical
                # native-child terminal evidence is authoritative instead: it
                # describes the same already-ended child after reconnect, so
                # release only that stale cache entry before publishing the
                # recovered terminal state. The replay was validated above and
                # returns before Runner delivery, so this cannot wake work.
                _session_status_cache.pop(session_id, None)
            if sdk_peer_terminal:
                active_response = _session_active_response_cache.get(session_id)
                if active_response is not None and active_response != response_id:
                    return {"queued": False}
            if conv.parent_conversation_id is not None and not superseded_response:
                identity = TurnIdentity.from_data(data)
                identity_labels = identity.identity_labels()
                if data.get("event_kind") == "dispatch_failed":
                    identity_labels[TERMINAL_IDENTITY_LABEL_PREFIX + "event_kind"] = (
                        "dispatch_failed"
                    )
                await asyncio.to_thread(conversation_store.set_labels, session_id, identity_labels)
            if not superseded_response:
                _publish_status(
                    session_id,
                    public_status,
                    status_error,
                    turn_completed=turn_completed,
                    failure_origin="external_session_status",
                    failure_intake=failure_intake,
                    failure_context=data.get("failure_context"),
                    response_id=response_id,
                    background_task_count=bg_count,
                    background_tasks=bg_tasks,
                    blocked_on=blocked_on,
                )
                if status == "running" and reply_state_session_eligible(conv):
                    await asyncio.to_thread(
                        persist_reply_state, session_id, response_id=response_id
                    )
                turn_outcome = data.get("turn_outcome")
                if (
                    not replayed
                    and public_status == "idle"
                    and status in ("idle", "completed")
                    and turn_outcome not in ("failed", "cancelled")
                    and reply_state_session_eligible(conv)
                ):

                    def legacy_native_completion(current: Conversation) -> bool:
                        harness = _resolve_harness(
                            current, agent_store=agent_store, agent_cache=agent_cache
                        )
                        return is_native_harness(harness) and (
                            native_subagent_terminal_status(status, harness=harness) == "completed"
                        )

                    confirmed = (
                        turn_completed or status == "completed" or turn_outcome == "completed"
                    )
                    final_source_id = body.data.get("final_item_source_id")
                    await asyncio.to_thread(
                        persist_reply_state,
                        session_id,
                        completed=True,
                        response_id=response_id,
                        turn_id=native_identity.turn_id,
                        output=reported_output if isinstance(reported_output, str) else None,
                        final_source_id=final_source_id
                        if isinstance(final_source_id, str) and 0 < len(final_source_id) <= 256
                        else None,
                        await_final=turn_completed,
                        confirmed_idle=_session_status_cache.get(session_id) == "idle",
                        blocked_on=blocked_on,
                        background_task_count=_session_background_task_count_cache.get(
                            session_id, 0
                        ),
                        confirm_completion=None if confirmed else legacy_native_completion,
                    )
            if force_native_child_fanout:
                # A same-value cache edge is still a durable marker change;
                # always send the latest DB projection to the parent rail.
                _publish_child_status_to_parent(session_id, None)
            if (
                conv.parent_conversation_id is not None
                and not superseded_response
                and status in {"idle", "completed", "failed", "stopped", "killed"}
                and conv.labels.get("omnigent.wrapper") != "claude-code-native-ui-subagent"
            ):
                harness = await _native_pane_harness(
                    conv,
                    agent_store=agent_store,
                    agent_cache=agent_cache,
                )
                outcome = native_subagent_terminal_status(
                    status,
                    harness=harness,
                    turn_outcome=data.get("turn_outcome"),
                    turn_completed=data.get("turn_completed"),
                )
                if outcome is None:
                    # The fork's structured terminal edges feed the
                    # same "returned" activity: completed → completed,
                    # stopped / killed → cancelled.
                    outcome = {
                        "completed": "completed",
                        "stopped": "cancelled",
                        "killed": "cancelled",
                    }.get(status)
                if outcome is not None:
                    await record_subagent_activity(
                        session_id,
                        "returned",
                        conversation_store,
                        turn_id=response_id,
                        status=outcome,
                    )
            # Emit a turn-end telemetry event for native harnesses. "idle"
            # means the turn completed normally; "failed" means it errored.
            # No latency or token deltas are available on this path.
            if replayed:
                # Restore the display and durable terminal label only. A
                # replay must not re-register work, enqueue a result, or wake
                # the parent in a freshly started Runner.
                return {"queued": False}
            if status in {"idle", "completed", "failed", "stopped", "killed"}:
                if status in {"idle", "failed"}:
                    await notify_stored_turn_end(
                        session_id,
                        "completed" if status == "idle" else "failed",
                        conversation_store,
                        owner_id=user_id,
                        before_position=conv.next_position,
                    )
                _tel_emit(
                    _TelTurnEndEvent(
                        installation_id=_get_installation_id(),
                        session_id=session_id,
                        anon_user_id=_tel_anon_user_id(user_id, _get_installation_id()),
                        host_installation_id=_tel_parse_installation_id(
                            request.headers.get(_TEL_INSTALLATION_ID_HEADER)
                        ),
                        status=("completed" if status in {"idle", "completed"} else "failed"),
                        latency_ms=None,
                        model=None,
                        input_tokens=None,
                        output_tokens=None,
                        cost_usd=None,
                    )
                )
            # A caller cannot forge turn attribution: strip any incoming
            # ``peer_turn`` from the edge data before classification, then set
            # it only from the server's own classifier hit.
            data.pop("peer_turn", None)
            data.pop("sdk_peer_turn", None)
            # Attribute a dispatched child's settling turn to a peer sender so
            # the parent's runner can keep a silent copy instead of a result.
            # Stateless and best-effort: any error, including one before the
            # classifier runs, leaves the edge on today's delivery path.
            if (
                conv.parent_conversation_id is not None
                and conv.kind == "sub_agent"
                and peer_message_store is not None
                and status in {"idle", "completed", "failed", "stopped", "killed"}
            ):
                flags = feature_flags if feature_flags is not None else resolve_feature_flags()
                if flags.enabled(Feature.SESSION_PEER_MESSAGING):
                    try:
                        peer_turn = sdk_peer_turn
                        if not sdk_peer_terminal and (not superseded_response or response_id):
                            peer_turn = await asyncio.to_thread(
                                classify_child_turn,
                                conversation_store,
                                peer_message_store,
                                conv,
                                data.get("output"),
                                response_id=response_id if superseded_response else None,
                            )
                    except Exception:
                        _logger.warning(
                            "Peer turn classification dispatch failed (%s)",
                            session_id,
                            exc_info=True,
                        )
                        peer_turn = None
                    if peer_turn is not None:
                        data["peer_turn"] = peer_turn.as_dict()
                        if sdk_peer_terminal:
                            data["sdk_peer_turn"] = True
            if (
                conv.kind == "sub_agent"
                and status in {"idle", "completed", "failed", "stopped", "killed"}
                and not _is_codex_native_subagent(conv)
                and not _is_devin_native_subagent(conv)
            ):
                data = await _append_pending_deferred_approvals(
                    data, session_id, conversation_store
                )
            forward_body = body.model_dump(exclude={"workflow_run_id"})
            data.pop("quota_wait_owned", None)
            forward_body["data"] = {**data, "quota_wait_owned": True} if quota_wait_owned else data
            # A cross-host member child's own runner has no parent inbox: the
            # terminal edge it gets is a mirror for its pane / exit bookkeeping
            # (marked so it does not attempt undeliverable work), while the
            # PARENT's runner owns delivery into the parent inbox.
            cross_host_parent = (
                await _cross_host_subagent_parent(conv, conversation_store)
                if not quota_wait_owned
                and status in {"idle", "completed", "failed", "stopped", "killed"}
                else None
            )
            child_forward_body = (
                {**forward_body, "data": {**data, "cross_host": True}}
                if cross_host_parent is not None
                else forward_body
            )
            runner_result = await _forward_session_change_to_runner(
                session_id,
                runner_router,
                child_forward_body,
            )
            if (
                conv.kind == "sub_agent"
                and not quota_wait_owned
                and status in {"idle", "completed", "failed", "stopped", "killed"}
                and not _is_codex_native_subagent(conv)
                and not _is_devin_native_subagent(conv)
            ):
                # Codex-internal and devin-native children are mirrors with no
                # runner inbox work entry to forward terminal status to: codex
                # collab threads live in the app-server thread tree, and a
                # devin sub-agent is a reconstructed chain of the parent
                # session, never an omnigent-dispatched runner sub-agent.
                if cross_host_parent is not None:
                    # The delivery contract is the parent-runner forward; the
                    # mirror to the child's runner above is best-effort.
                    runner_result = await _forward_subagent_terminal_to_parent_runner(
                        conv,
                        cross_host_parent,
                        runner_router,
                        getattr(request.app.state, "tunnel_registry", None),
                        forward_body,
                    )
                elif runner_result is None:
                    # The child's pinned runner_id is stale — its runner was
                    # relaunched under a new id and only the parent was
                    # rebound, so the child points at a dead runner forever and
                    # this terminal status would 503 indefinitely while the
                    # parent hangs waiting for the child's inbox result. Heal
                    # the binding and re-deliver through the parent's live
                    # runner before failing.
                    from omnigent.server.routes import sessions as _sf

                    recovered = await _sf._recover_subagent_status_forward_via_parent(
                        conv,
                        runner_router,
                        getattr(request.app.state, "tunnel_registry", None),
                        conversation_store,
                        forward_body,
                    )
                    if recovered is not None:
                        runner_result = recovered
                elif runner_result.status_code == 503:
                    try:
                        rejection = json.loads(runner_result.body)
                    except ValueError:
                        rejection = None
                    if (
                        isinstance(rejection, dict)
                        and rejection.get("error") == "subagent_delivery_not_confirmed"
                        and rejection.get("reason") == "missing_parent_inbox"
                        and conv.parent_conversation_id is not None
                    ):
                        # Same-host children can own separate runners after a
                        # restart. Deliver through the parent without rebinding
                        # the child's still-live terminal to another runner.
                        parent = await asyncio.to_thread(
                            conversation_store.get_conversation, conv.parent_conversation_id
                        )
                        if parent is not None:
                            recovered = await _forward_subagent_terminal_to_parent_runner(
                                conv,
                                parent,
                                runner_router,
                                getattr(request.app.state, "tunnel_registry", None),
                                forward_body,
                            )
                            if recovered is not None:
                                runner_result = recovered
                _require_external_status_forward(
                    session_id,
                    status,
                    runner_result,
                )
            return {"queued": False}
        if body.type == _PENDING_WORK_TYPE:
            try:
                report = _PendingWorkReport.model_validate(body.data)
            except ValidationError:
                raise OmnigentError(
                    "Invalid pending-work report", code=ErrorCode.INVALID_INPUT
                ) from None
            reporter = _reporting_runner_id(request)
            if (
                not reporter
                or reporter != conv.runner_id
                or reporter != report.runner_id
                or report.session_id != session_id
            ):
                raise OmnigentError(
                    "session is not bound to this runner", code=ErrorCode.FORBIDDEN
                )
            current_handoffs = handoff_count(session_id)
            if report.handoffs != current_handoffs or handoffs_at_request != current_handoffs:
                raise HTTPException(
                    503,
                    "Session ownership changed; retry with the current handoff generation",
                    headers={"X-Omnigent-Session-Handoffs": str(current_handoffs)},
                )
            registry = getattr(request.app.state, "tunnel_registry", None)
            connection = registry.get(reporter) if registry is not None else None
            future = report_pending_work(
                session_id,
                reporter,
                reported_at=report.reported_at,
                handoffs=handoffs_at_request,
                connection_at=connection.connected_at if connection is not None else 0.0,
                work=PendingWork(
                    report.async_calls,
                    report.sub_agents,
                    report.queued_inputs,
                    report.next_timer_at,
                    user_terminals=report.user_terminals,
                ),
            )
            if await asyncio.wrap_future(future) is not True:
                raise HTTPException(
                    503,
                    "Pending work was not stored; retry the report",
                    headers={"X-Omnigent-Session-Handoffs": str(handoff_count(session_id))},
                )
            return {"queued": False}
        if body.type == _EXTERNAL_BACKGROUND_WORK_TYPE:
            # Sidebar flag and composer tally: no status edge, so the turn status
            # stays as reported. A post may carry either or both.
            running = body.data.get("running")
            raw_count = body.data.get("background_task_count")
            if (running is not None or raw_count is None) and not isinstance(running, bool):
                raise OmnigentError(
                    f"external_background_work requires data.running to be a boolean; "
                    f"got {running!r}",
                    code=ErrorCode.INVALID_INPUT,
                )
            reported_at = body.data.get("reported_at")
            if reported_at is not None and (
                not isinstance(reported_at, int)
                or isinstance(reported_at, bool)
                or reported_at < 0
            ):
                raise OmnigentError(
                    f"external_background_work requires data.reported_at to be a non-negative "
                    f"integer; got {reported_at!r}",
                    code=ErrorCode.INVALID_INPUT,
                )
            if raw_count is not None and (
                not isinstance(raw_count, int) or isinstance(raw_count, bool) or raw_count < 0
            ):
                raise OmnigentError(
                    f"external_background_work requires data.background_task_count to be "
                    f"a non-negative integer; got {raw_count!r}",
                    code=ErrorCode.INVALID_INPUT,
                )
            reporter = _reporting_runner_id(request)
            if reporter is not None and conv.runner_id != reporter:
                # A late report from a runner the session left must not overwrite its replacement.
                raise OmnigentError(
                    "session is not bound to this runner", code=ErrorCode.FORBIDDEN
                )
            if handoff_count(session_id) != handoffs_at_request:
                # Handed to another replica mid-request: the runner retries there.
                raise OmnigentError(
                    "the session moved to another server replica; retry the report",
                    code=ErrorCode.RUNNER_UNAVAILABLE,
                )
            if running is not None:
                written = _set_background_work_running(
                    session_id,
                    running,
                    runner_id=reporter,
                    handoffs=handoffs_at_request,
                    # Only the session's runner orders its reports; another caller's
                    # time could otherwise hold back every later report from the runner.
                    reported_at=reported_at if reporter is not None else None,
                )
                # Acknowledge only a stored report, so the runner retries one that was not.
                if written is not None and await asyncio.wrap_future(written) is not True:
                    raise OmnigentError(
                        "the background-work report was not stored; retry it",
                        code=ErrorCode.RUNNER_UNAVAILABLE,
                    )
            if raw_count is not None:
                _set_background_tasks(
                    session_id,
                    raw_count,
                    _parse_background_tasks(body.data.get("background_tasks")),
                )
            return {"queued": False}
        if body.type == _EXTERNAL_COMPACTION_STATUS_TYPE:
            # Terminal-observed compaction edge (claude-native forwarder):
            # republish as the standard compaction SSE so the web UI
            # spinner brackets Claude's real terminal compaction. No token
            # count is available here — the context ring is updated
            # separately by external_session_usage — so completed carries
            # total_tokens=None.
            compaction_status = body.data.get("status")
            if compaction_status not in _EXTERNAL_COMPACTION_STATUS_VALUES:
                raise OmnigentError(
                    f"external_compaction_status requires data.status in "
                    f"{sorted(_EXTERNAL_COMPACTION_STATUS_VALUES)}; got {compaction_status!r}",
                    code=ErrorCode.INVALID_INPUT,
                )
            if compaction_status == "in_progress":
                _publish_compaction_in_progress(session_id)
            elif compaction_status == "completed":
                _publish_compaction_completed(session_id, None)
            else:
                _publish_compaction_failed(session_id)
            return {"queued": False}
        if body.type == _EXTERNAL_MCP_STARTUP_TYPE:
            # Harness MCP-server startup progress (codex-native forwarder):
            # republish as a ``session.mcp_startup`` SSE so the web UI shows
            # per-server startup state while the harness boots. Malformed
            # entries are rejected at the boundary — a bogus map would only
            # strand the UI's startup band.
            raw_servers = body.data.get("servers")
            if not isinstance(raw_servers, dict):
                raise OmnigentError(
                    "external_mcp_startup requires data.servers to be an object "
                    f"mapping server names to startup records; got {raw_servers!r}",
                    code=ErrorCode.INVALID_INPUT,
                )
            mcp_servers: dict[str, McpServerStartup] = {}
            for server_name, record in raw_servers.items():
                record_status = record.get("status") if isinstance(record, dict) else None
                if not (
                    isinstance(server_name, str)
                    and server_name
                    and isinstance(record_status, str)
                    and record_status in _EXTERNAL_MCP_STARTUP_STATUS_VALUES
                ):
                    raise OmnigentError(
                        "external_mcp_startup server records require a status in "
                        f"{sorted(_EXTERNAL_MCP_STARTUP_STATUS_VALUES)}; got "
                        f"{server_name!r}: {record!r}",
                        code=ErrorCode.INVALID_INPUT,
                    )
                record_error = record.get("error")
                mcp_servers[server_name] = McpServerStartup(
                    status=cast(
                        Literal["starting", "ready", "failed", "cancelled"],
                        record_status,
                    ),
                    error=record_error if isinstance(record_error, str) and record_error else None,
                )
            _publish_mcp_startup(session_id, mcp_servers)
            return {"queued": False}
        if body.type == _EXTERNAL_PULL_REQUESTS_TYPE:
            await _store_reported_pull_requests(request, session_id, conv, user_id, body)
            return {"queued": False}
        if body.type == _EXTERNAL_SESSION_USAGE_TYPE:
            if body.data.get("pi_cache_warming_probe") is True:
                harness = await asyncio.to_thread(
                    _resolve_harness, conv, agent_store=agent_store, agent_cache=agent_cache
                )
                allowed = False
                if harness in ("pi", "pi-native"):
                    owner = await asyncio.to_thread(
                        collab_owner_for, conv, conversation_store, permission_store
                    )
                    settings = await asyncio.to_thread(
                        read_keep_warm_settings,
                        getattr(request.app.state, "user_preferences_store", None),
                        owner,
                    )
                    allowed = pi_cache_warming_allowed(conv, settings, int(time.time()))
                    if pending_elicitations.snapshot_for(session_id):
                        allowed = False
                return {"queued": False, "pi_cache_warming_allowed": allowed}
            # Persist the harness-reported cumulative usage so the
            # tool-call cost gate can read the running
            # ``total_cost_usd`` on the next tool call. (Cost budgets
            # now enforce at ``tool_call`` via the PreToolUse hook, not
            # post-hoc here — a logged output cannot be un-logged.)
            await _persist_external_session_usage(
                session_id,
                body,
                conversation_store,
                conv,
                user_id,
                _tel_parse_installation_id(request.headers.get(_TEL_INSTALLATION_ID_HEADER)),
                quota_service=getattr(request.app.state, "agent_quota_service", None),
                auto_rotation_app_state=request.app.state,
            )
            return {"queued": False}
        if body.type == _EXTERNAL_MODEL_CHANGE_TYPE:
            await _persist_external_model_change(
                session_id,
                conv,
                body,
                conversation_store,
            )
            return {"queued": False}
        if body.type == _EXTERNAL_PERMISSION_MODE_CHANGE_TYPE:
            await _persist_external_permission_mode_change(
                session_id,
                conv,
                body,
                conversation_store,
            )
            return {"queued": False}
        if body.type == _EXTERNAL_SESSION_TITLE_TYPE:
            await _persist_external_session_title(
                session_id,
                conv,
                body,
                conversation_store,
            )
            return {"queued": False}
        if body.type == _EXTERNAL_MODEL_OPTIONS_TYPE:
            _persist_external_model_options(session_id, conv, body)
            return {"queued": False}
        if body.type == _EXTERNAL_REASONING_EFFORT_CHANGE_TYPE:
            catalog_store = getattr(
                getattr(getattr(request, "app", None), "state", None),
                "host_model_catalog_cache_store",
                None,
            )
            await _persist_external_reasoning_effort_change(
                session_id,
                conv,
                body,
                conversation_store,
                catalog_store=catalog_store,
            )
            return {"queued": False}
        if body.type == _EXTERNAL_SPEED_TIER_CHANGE_TYPE:
            from omnigent.server.routes._sessions.common import (
                _CLAUDE_NATIVE_WRAPPER_LABEL_KEY,
                _CODEX_NATIVE_WRAPPER_LABEL_VALUE,
            )
            from omnigent.server.routes._sessions.helpers import _live_settings_change
            from omnigent.session_default_modes import (
                SPEED_TIER_LABEL_KEY,
                SPEED_TIER_REQUESTED_LABEL_KEY,
                valid_speed_tier,
            )

            speed = body.data.get("speed_tier") if isinstance(body.data, dict) else None
            if not isinstance(speed, str) or not valid_speed_tier(speed, "codex-native"):
                raise OmnigentError("invalid native speed tier", code=ErrorCode.INVALID_INPUT)
            if (
                conv.labels.get(_CLAUDE_NATIVE_WRAPPER_LABEL_KEY)
                != _CODEX_NATIVE_WRAPPER_LABEL_VALUE
            ):
                raise OmnigentError(
                    "speed event requires Codex native", code=ErrorCode.INVALID_INPUT
                )
            live_change = _live_settings_change(session_id)
            async with live_change.lock:
                latest = await asyncio.to_thread(conversation_store.get_conversation, session_id)
                if latest is None:
                    raise _session_not_found()
                # Native reports are observations; an explicit session selection
                # remains the desired speed even when delayed reports arrive.
                if SPEED_TIER_REQUESTED_LABEL_KEY in latest.labels:
                    return {"queued": False}
                if latest.labels.get(SPEED_TIER_LABEL_KEY) != speed:
                    await asyncio.to_thread(
                        conversation_store.set_labels, session_id, {SPEED_TIER_LABEL_KEY: speed}
                    )
                    _publish_speed_tier(session_id, speed)
            return {"queued": False}
        if body.type == _EXTERNAL_CODEX_COLLABORATION_MODE_CHANGE_TYPE:
            await _persist_external_codex_collaboration_mode_change(
                session_id,
                conv,
                body,
                conversation_store,
            )
            return {"queued": False}
        if body.type == _EXTERNAL_CODEX_APPROVAL_MODE_CHANGE_TYPE:
            if isinstance(body.data, dict) and body.data.get("helper_action") in {
                "recovery",
                "tightening",
            }:
                from omnigent._wrapper_labels import CODEX_NATIVE_WRAPPER_VALUE, WRAPPER_LABEL_KEY

                if conv.labels.get(WRAPPER_LABEL_KEY) != CODEX_NATIVE_WRAPPER_VALUE:
                    raise OmnigentError(
                        "Helper control requires Codex native", code=ErrorCode.INVALID_INPUT
                    )
                runner_client = await _get_runner_client(session_id, runner_router)
                if runner_client is None:
                    raise OmnigentError(
                        "Runner unavailable for helper control", code=ErrorCode.RUNNER_UNAVAILABLE
                    )
                result = await runner_client.post(
                    f"/v1/sessions/{session_id}/events",
                    json={
                        "type": "codex_helpers_stop",
                        "reason": body.data["helper_action"],
                        "children": body.data.get("children", {}),
                    },
                    timeout=HELPER_STOP_FORWARD_TIMEOUT_SECONDS,
                )
                result.raise_for_status()
                return result.json()
            await _persist_external_codex_approval_mode_change(
                session_id,
                conv,
                body,
                conversation_store,
                runner_router,
            )
            return {"queued": False}
        if body.type == _EXTERNAL_SESSION_TODOS_TYPE:
            await _handle_external_session_todos(session_id, body, conversation_store)
            return {"queued": False}
        if body.type == _EXTERNAL_GOAL_STATE_TYPE:
            await _persist_external_goal_state(session_id, conv, body, conversation_store)
            return {"queued": False}
        if body.type == _EXTERNAL_SUBAGENT_START_TYPE:
            child_id, existing_child = await _persist_subagent_start_with_archive_fence(
                _persist_external_subagent_start,
                session_id,
                conv,
                body,
                conversation_store,
            )
            # Returned to the claude-native forwarder so it can address
            # subsequent ``external_conversation_item`` /
            # ``external_session_status`` events to the child id.
            return {"queued": False, "child_session_id": child_id, "existing": existing_child}
        if body.type == _EXTERNAL_ANTIGRAVITY_SUBAGENT_START_TYPE:
            child_id = await _persist_subagent_start_with_archive_fence(
                _persist_external_antigravity_subagent_start,
                session_id,
                conv,
                body,
                conversation_store,
            )
            # Returned to the agy reader so it can mirror the child cascade's
            # steps into this id.
            return {"queued": False, "child_session_id": child_id}
        if body.type == _EXTERNAL_CODEX_SUBAGENT_START_TYPE:
            child_id = await _persist_subagent_start_with_archive_fence(
                _persist_external_codex_subagent_start,
                session_id,
                conv,
                body,
                conversation_store,
                allow_side_chat=_has_bound_runner_authority(request, conv)
                or await asyncio.to_thread(
                    _is_session_owner,
                    user_id,
                    conv,
                    auth_provider=auth_provider,
                    permission_store=permission_store,
                ),
            )
            return {"queued": False, "child_session_id": child_id}
        if body.type == _EXTERNAL_DEVIN_SUBAGENT_START_TYPE:
            child_id = await _persist_external_devin_subagent_start(
                session_id,
                conv,
                body,
                conversation_store,
            )
            # Returned to the devin-native forwarder so it can post the
            # reconstructed sub-agent transcript into the child id.
            return {"queued": False, "child_session_id": child_id}
        if body.type == _EXTERNAL_ACP_SUBAGENT_START_TYPE:
            child_id = await _persist_subagent_start_with_archive_fence(
                _persist_external_acp_subagent_start,
                session_id,
                conv,
                body,
                conversation_store,
            )
            # Returned to the runner so it can address the sub-agent's transcript
            # items and its completion status to the child id.
            return {"queued": False, "child_session_id": child_id}
        if body.type == "function_call_output":
            # A client-side tool's result tunneling back to a parked turn.
            # The harness scaffold resolves the parked tool Future on a
            # ``tool_result`` event (ToolResultEvent {call_id, output}), so
            # translate the session-API ``function_call_output`` into that
            # wire shape and forward to the bound runner, which relays it
            # verbatim to the parked harness. Mirrors the runner's own
            # dispatch_tool_locally tool_result post; the output here came
            # from the caller (a client-side tool) instead of a local
            # dispatch. ``parse_item_data`` above already validated the
            # payload against ``FunctionCallOutputData`` (call_id: str,
            # output: str), so both fields are present strings. Stale
            # call_ids no-op at the scaffold; the harness re-emits the
            # completed function_call + output on resume, so history is
            # written through the normal stream path (no separate persist).
            runner_client = await _get_runner_client(session_id, runner_router)
            if runner_client is None:
                raise OmnigentError(
                    "No runner bound to this session; cannot deliver the tool result.",
                    code=ErrorCode.RUNNER_UNAVAILABLE,
                )
            try:
                tool_response = await runner_client.post(
                    f"/v1/sessions/{session_id}/events",
                    json={
                        "type": "tool_result",
                        "call_id": body.data["call_id"],
                        "output": body.data["output"],
                    },
                    timeout=10.0,
                )
            except (httpx.HTTPError, ConnectionError) as exc:
                # Fail loud (503), not best-effort: unlike the advisory
                # interrupt-forward, a dropped tool_result leaves the parked
                # turn hanging until it times out. Surfacing the failure lets
                # the caller retry the delivery (the scaffold no-ops if a
                # retry double-delivers a now-stale call_id).
                raise OmnigentError(
                    "Failed to deliver the tool result to the session runner.",
                    code=ErrorCode.RUNNER_UNAVAILABLE,
                ) from exc
            return {
                "queued": True,
                "item_id": body.data["call_id"],
                "forwarded": tool_response.status_code < 400,
            }
        if input_timing is not None:
            input_timing("input_policy_checked")
        start_fire_stage("runner_start", session_id=session_id)
        # Whether the runner was initially unavailable or was woken below. In
        # that case the session-init handshake may still be racing the first
        # message, even if we reused the original binding instead of launching
        # a replacement.
        _runner_needs_session_init = False
        # Item event (message, function_call_output, etc.).
        if (
            notice_target is None
            and conv.host_id is not None
            and await _maybe_wake_stale_resumable_managed_sandbox(
                session_id=session_id,
                conv=conv,
                app_state=request.app.state,
                conversation_store=conversation_store,
                request=request,
            )
        ):
            # A resumable managed wake may have re-launched the runner and
            # updated liveness while this handler was holding an old row.
            conv_after_wake = await asyncio.to_thread(
                conversation_store.get_conversation,
                session_id,
            )
            if conv_after_wake is None:
                raise _session_not_found()
            conv = conv_after_wake
            _runner_needs_session_init = True
        if input_timing is not None:
            input_timing("runner_lookup_started")
        if live_runner_for_hold is not None:
            runner_client = live_runner_for_hold
            resolved_runner_id: str | None = live_runner_for_hold_id
        else:
            resolved_runner_id = conv.runner_id
            runner_client = await _get_runner_client(session_id, runner_router, conversation=conv)
        if runner_client is None and notice_target is not None:
            return {"queued": False, "reason": "notice_target_changed"}
        if input_timing is not None and runner_client is None:
            input_timing("runner_lookup_missed")
        # Managed-launch rendezvous: a ``host_type="managed"`` create
        # returns before the sandbox exists, so the first message (the
        # Web UI auto-sends the composer prompt right after navigate)
        # can land while the background provision is still running.
        # Instead of failing with "no runner bound", wait for the
        # launch to settle: success leaves the session host-bound with
        # its runner tunnel already up (the background task awaits
        # it), failure surfaces the recorded reason.
        if runner_client is None and conv.host_id is None:
            _managed_tracker = getattr(request.app.state, "managed_launches", None)
            _managed_launch = (
                _managed_tracker.get(session_id) if _managed_tracker is not None else None
            )
            if _managed_launch is not None:
                await _await_settled_managed_launch(_managed_launch)
                # The launch bound host_id / workspace / runner_id to
                # the row after this handler's fetch — re-read so the
                # resolution below sees the bound runner.
                conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
                if conv is None:
                    raise _session_not_found()
                resolved_runner_id = conv.runner_id
                runner_client = await _get_runner_client(session_id, runner_router)
        # Check for a wrong-replica routing miss before attempting healing or
        # dispatch. The runner tunnel is registered on the same replica as its
        # host; when the tunnel is absent here but the host is live elsewhere,
        # the request landed on the wrong replica (a hostless sub-agent child
        # resolves to its ancestor's host). Signal this to the client so it
        # re-addresses rather than healing against this replica's registry.
        if runner_client is None:
            await _raise_if_runner_on_another_replica(conv, request.app.state, conversation_store)
        if runner_client is None and conv.kind == "sub_agent":
            # A sub-agent copies its parent's runner_id at creation and is
            # never repointed when the parent's runner is relaunched.  If the
            # runner is dead but the parent has a live replacement, repair the
            # stale binding via the ancestor chain and continue through the
            # normal init+dispatch flow.
            _tunnel_registry = getattr(request.app.state, "tunnel_registry", None)
            healed_client = await _heal_subagent_runner_binding_via_parent(
                conv,
                runner_router,
                _tunnel_registry,
                conversation_store,
            )
            if healed_client is not None:
                runner_client = healed_client
                conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
                if conv is None:
                    raise _session_not_found()
                resolved_runner_id = conv.runner_id
                # For native-terminal sub-agents (pi-native, claude-native)
                # the runner must initialize the child's terminal session.
                # For SDK/non-native sub-agents the parent runner already
                # holds the child's state — no re-initialization needed.
                _runner_needs_session_init = await asyncio.to_thread(
                    _is_native_terminal_session, conv
                )
        if runner_client is None:
            # Side chats share the source's runner and have no host. A categorical
            # source relaunch refusal consumes the message with its actionable
            # reason, like the host-bound relaunch below.
            try:
                runner_client, conv = await _recover_side_chat_runner_via_source(
                    conv,
                    request=request,
                    app_state=request.app.state,
                    conversation_store=conversation_store,
                    runner_router=runner_router,
                    user_id=user_id,
                    permission_store=permission_store,
                    raise_host_refusal=True,
                )
            except OmnigentError as exc:
                if exc.code not in (
                    ErrorCode.HARNESS_NOT_CONFIGURED,
                    ErrorCode.WORKSPACE_MISSING,
                ):
                    raise
                refusal_code = (
                    _HARNESS_NOT_CONFIGURED_ERROR_CODE
                    if exc.code == ErrorCode.HARNESS_NOT_CONFIGURED
                    else _WORKSPACE_MISSING_ERROR_CODE
                )
                item_id = await _persist_host_launch_failure_turn(
                    session_id,
                    conv,
                    body,
                    conversation_store,
                    str(exc),
                    runner_router,
                    created_by=created_by,
                    host_error_code=refusal_code,
                )
                return {**_rejected_reply(item_id, str(exc)), "forwarded": False}
            if runner_client is not None:
                # The source's runner has never initialized this side chat.
                resolved_runner_id = conv.runner_id
                _runner_needs_session_init = True
        # Track the host's launch verdict for the unavailable response below.
        relaunched_runner_id: str | None = None
        relaunched_launch_acknowledged = False
        relaunched_launch_refused = False
        # The host's launch-refusal reason and whether THIS requester may
        # see it verbatim. Kept out of runner_exit_reports on purpose: that
        # store also feeds the unscoped session-snapshot path
        # (last_task_error), which would hand every read-level collaborator
        # the raw host text the 503 below deliberately owner-scopes.
        relaunch_refusal_reason: str | None = None
        relaunch_refusal_visible = False
        host_wait_started = time.monotonic()
        _host_conn: HostConnection | None = None
        from omnigent.server.routes._sessions.orchestration import SteerRefusedError

        if (
            runner_client is None
            and body.type == "message"
            and body.data.get("delivery_mode") == "steer"
        ):
            raise SteerRefusedError(
                "runner_offline",
                "Cannot steer: session runner is offline.",
            )
        if runner_client is None and conv.host_id is not None:
            known_exit = (
                runner_exit_reports.get(conv.runner_id)
                if runner_exit_reports is not None and conv.runner_id is not None
                else None
            )
            offline_before_grace = (
                await _session_offline_host_id(
                    conv,
                    request.app.state,
                    conversation_store,
                )
                if known_exit is None
                else None
            )
            _tunnel_registry = getattr(request.app.state, "tunnel_registry", None)
            _grace_host_reg = cast(
                HostRegistry | None,
                getattr(request.app.state, "host_registry", None),
            )
            _grace_host_conn = (
                _grace_host_reg.get(conv.host_id) if _grace_host_reg is not None else None
            )
            # A just-created host session already has a runner_id before
            # the runner's tunnel is registered. The Web UI can post the
            # first message during that gap; wait briefly for the pinned
            # runner before treating it as dead and replacing it — but end
            # that wait early when the runner is not actually coming. The
            # host owns runner-process liveness (it holds the Popen), so we
            # race a ``host.runner_status`` query against the connect grace:
            # a booting runner connects (or reads "alive") and we forward,
            # while one that was stopped, crashed, or lost to a host restart
            # reads "dead"/"unknown" and cuts the wait short so the relaunch
            # below runs at once. A host still offline skips this redundant
            # runner wait; one that returned during the liveness lookup gets
            # the ordinary query/grace. Pending sign-in retains the input.
            from omnigent.server.routes import sessions as _sf

            if (
                conv.runner_id is not None
                and (offline_before_grace is None or _grace_host_conn is not None)
                and _sf._HOST_BOUND_RUNNER_CONNECT_GRACE_S > 0
            ):
                _logger.info(
                    "Waiting up to %.1fs for host-bound runner %s to register "
                    "for session %s before relaunch",
                    _sf._HOST_BOUND_RUNNER_CONNECT_GRACE_S,
                    conv.runner_id,
                    session_id,
                    extra={"session_id": session_id},
                )
                if _grace_host_reg is not None and _grace_host_conn is not None:
                    runner_client = await _wait_for_host_bound_runner_client(
                        session_id,
                        runner_router,
                        _tunnel_registry,
                        runner_id=conv.runner_id,
                        timeout_s=_sf._HOST_BOUND_RUNNER_CONNECT_GRACE_S,
                        runner_exit_reports=runner_exit_reports,
                        host_conn=_grace_host_conn,
                        host_registry=_grace_host_reg,
                        conversation_store=conversation_store,
                    )
                else:
                    # Host tunnel absent: no one to query, so this is the
                    # plain connect grace (unchanged pre-existing behavior).
                    runner_client = await _wait_for_runner_client(
                        session_id,
                        runner_router,
                        _tunnel_registry,
                        runner_id=conv.runner_id,
                        timeout_s=_sf._HOST_BOUND_RUNNER_CONNECT_GRACE_S,
                        runner_exit_reports=runner_exit_reports,
                    )
            # Relaunch on the session's host after runner recovery fails.
            # An absent host needs its own grace before it can spawn a runner.
            _host_reg = getattr(request.app.state, "host_registry", None)
            if runner_client is None and _host_reg is not None:
                _host_conn = _host_reg.get(conv.host_id)
                if _host_conn is None:
                    if await _maybe_relaunch_managed_sandbox(
                        session_id=session_id,
                        conv=conv,
                        app_state=request.app.state,
                        conversation_store=conversation_store,
                        request=request,
                    ):
                        conv_after_relaunch = await asyncio.to_thread(
                            conversation_store.get_conversation, session_id
                        )
                        if conv_after_relaunch is None:
                            raise _session_not_found()
                        conv = conv_after_relaunch
                        resolved_runner_id = conv.runner_id
                        runner_client = await _get_runner_client(session_id, runner_router)
                    else:
                        _logger.info(
                            "Waiting up to %.0fs for host %s to reconnect for session %s",
                            _sf._HOST_RECONNECT_GRACE_S,
                            conv.host_id,
                            session_id,
                        )
                        _host_conn = await _wait_for_host_reconnect(
                            conv.host_id,
                            _host_reg,
                            _tunnel_registry,
                            runner_id=conv.runner_id,
                            timeout_s=_sf._HOST_RECONNECT_GRACE_S,
                        )
                        # A surviving or concurrently replaced runner may have
                        # connected during the host grace; reuse it if available.
                        fresh_conv = await asyncio.to_thread(
                            conversation_store.get_conversation, session_id
                        )
                        if fresh_conv is None:
                            raise _session_not_found()
                        runner_client = await _get_runner_client(
                            session_id, runner_router, conversation=fresh_conv
                        )
                        # The launch helper needs the original offline binding
                        # to recognize and join a concurrent replacement launch.
                        if runner_client is not None:
                            conv = fresh_conv
                            resolved_runner_id = conv.runner_id
                if runner_client is None and _host_conn is not None:
                    launch_attempt = await _launch_runner_on_host(
                        conv,
                        conversation_store,
                        _host_reg,
                        _host_conn,
                        runner_router=runner_router,
                        caller="post_event",
                        request_id=getattr(
                            getattr(request, "state", None), "audit_request_id", None
                        ),
                    )
                    from omnigent.server.managed_hosts import is_move_claim

                    if is_move_claim(launch_attempt.runner_id):
                        # A move claimed the session after this message was
                        # checked against its startup: wait for the sandbox,
                        # like a message sent once the move had started.
                        moving = await asyncio.to_thread(
                            conversation_store.get_conversation, session_id
                        )
                        if moving is None:
                            raise _session_not_found()
                        if (held := await wait_for_startup(moving)) is not None:
                            return held
                    host_error_code = _classify_launch_refusal(
                        launch_attempt.error_code,
                        launch_attempt.error,
                        conv.workspace,
                    )
                    host_error: str | None = launch_attempt.error
                    if host_error_code == _WORKSPACE_MISSING_ERROR_CODE:
                        # Rebuild from the authorized session row instead
                        # of reflecting arbitrary host-provided text.
                        host_error = _workspace_missing_message(conv.workspace)
                    if host_error_code is not None:
                        if isinstance(request, StartupInputContext):
                            raise OmnigentError(
                                host_error or "The host refused to launch the session",
                                code=ErrorCode.RUNNER_UNAVAILABLE,
                            )
                        # No runner can connect after either safe categorical
                        # refusal. Consume the message and record the actionable
                        # reason instead of waiting into a generic unavailable
                        # response. The binding stays for a later retry.
                        item_id = await _persist_host_launch_failure_turn(
                            session_id,
                            conv,
                            body,
                            conversation_store,
                            host_error,
                            runner_router,
                            created_by=created_by,
                            host_error_code=host_error_code,
                        )
                        return {
                            **_rejected_reply(
                                item_id, _host_launch_failure_message(host_error, host_error_code)
                            ),
                            "forwarded": False,
                        }
                    relaunched_runner_id = launch_attempt.runner_id
                    relaunched_launch_acknowledged = launch_attempt.acknowledged
                    if launch_attempt.error or launch_attempt.error_code:
                        # The host answered "failed" without a recognized
                        # category: no runner is coming. Keep the host's
                        # reason in locals for the raise below — recording it
                        # in runner_exit_reports would leak it to non-owners
                        # via the unscoped snapshot read — and skip the
                        # pointless connect wait. Visibility mirrors
                        # RunnerExitReports.get_visible: unauthenticated
                        # deployments and the host owner see the reason;
                        # other session viewers get the phase-level cause.
                        relaunched_launch_refused = True
                        relaunch_refusal_reason = launch_attempt.error
                        relaunch_refusal_visible = (
                            user_id is None
                            or _host_conn.owner is None
                            or _host_conn.owner == user_id
                        )
            if (
                runner_client is None
                and relaunched_runner_id is not None
                and not relaunched_launch_refused
            ):
                relaunch_connect_timeout_s = _relaunch_connect_timeout_s(
                    acknowledged=relaunched_launch_acknowledged
                )
                _logger.info(
                    "Waiting up to %.0fs for host %s to spawn a runner for session %s",
                    relaunch_connect_timeout_s,
                    conv.host_id,
                    session_id,
                )
                assert _host_conn is not None and _host_reg is not None
                runner_client = await _wait_for_host_bound_runner_client(
                    session_id,
                    runner_router,
                    _tunnel_registry,
                    runner_id=relaunched_runner_id,
                    timeout_s=relaunch_connect_timeout_s,
                    runner_exit_reports=runner_exit_reports,
                    host_conn=_host_conn,
                    host_registry=_host_reg,
                    conversation_store=conversation_store,
                )
                if runner_client is not None:
                    resolved_runner_id = relaunched_runner_id
            if runner_client is None:
                _runner_needs_session_init = False
            else:
                _runner_needs_session_init = True
        if runner_client is None and not relaunched_launch_refused:
            # Binding and tunnel registration can change during a lookup or
            # connect wait. Resolve once more from the same fresh row we dispatch.
            fresh_conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
            if fresh_conv is None:
                raise _session_not_found()
            runner_client = await _get_runner_client(
                session_id, runner_router, conversation=fresh_conv
            )
            if runner_client is None:
                await _raise_if_runner_on_another_replica(
                    fresh_conv, request.app.state, conversation_store
                )
                expected_runner_id = relaunched_runner_id or conv.runner_id
                if fresh_conv.runner_id is not None and fresh_conv.runner_id != expected_runner_id:
                    # A concurrent rebind invalidated this request's routing.
                    # Retry without attributing the old runner's stamp to the new one.
                    raise OmnigentError(
                        "session runner binding changed during dispatch; retry",
                        code=ErrorCode.WRONG_REPLICA,
                    )
                await _raise_if_runner_re_tunnelled_to_another_replica(
                    session_id, expected_runner_id, conversation_store
                )
            conv = fresh_conv
            if runner_client is not None:
                resolved_runner_id = fresh_conv.runner_id
            _runner_needs_session_init = runner_client is not None and (
                conv.kind != "sub_agent"
                or await asyncio.to_thread(_is_native_terminal_session, conv)
            )
        if runner_client is None:
            # A native terminal-session message must NOT be silently dropped
            # when no runner is reachable. Persist a definitive runner failure
            # with the input so it survives reload. A confirmed-offline host is
            # different: no launch verdict exists, so refuse without recording
            # the input and let the caller retry it after reconnect.
            if body.type == "message" and await asyncio.to_thread(
                _is_native_terminal_session, conv
            ):
                exit_cause = (
                    runner_exit_reports.get(conv.runner_id)
                    if runner_exit_reports is not None and conv.runner_id is not None
                    else None
                )
                # A side chat runs on its source's runner, so the source decides
                # whether that runner can come back.
                side_chat_source = await _unrecoverable_side_chat_source(
                    conv, conversation_store, runner_router
                )
                runner_owner = side_chat_source or conv
                # A launch the host acknowledged or refused reached the host,
                # so only a host still missing from this server reads as offline.
                offline_host_id = (
                    await _session_offline_host_id(
                        runner_owner,
                        request.app.state,
                        conversation_store,
                    )
                    if not exit_cause
                    and not relaunched_launch_acknowledged
                    and not relaunched_launch_refused
                    else None
                )
                host_offline = offline_host_id is not None
                if (
                    conv.host_id is not None
                    and conv.kind != "sub_agent"
                    and not exit_cause
                    and not host_offline
                    and not relaunched_launch_acknowledged
                    and not relaunched_launch_refused
                ):
                    # A connected host that never took the launch shows no runner failed
                    # to start. Refuse the send so the client keeps the message, as for a
                    # dropped tunnel, instead of consuming it into a failed turn.
                    raise OmnigentError(
                        "The host for this session is not responding. "
                        "Wait for it to reconnect and send the message again.",
                        code=ErrorCode.RUNNER_UNAVAILABLE,
                    )
                if (
                    runner_owner.host_id is None
                    and runner_owner.runner_id is not None
                    and runner_owner.kind != "sub_agent"
                    and (
                        side_chat_source is not None
                        or (conv.labels or {}).get(SIDE_CHAT_LABEL_KEY) != "1"
                    )
                    and not exit_cause
                ):
                    # A runner bound without a host (a local terminal) can't be relaunched;
                    # refuse so the client keeps the message.
                    agent = await asyncio.to_thread(_native_coding_agent_for_session, runner_owner)
                    raise OmnigentError(
                        _hostless_runner_gone_message(
                            runner_owner, agent, side_chat=side_chat_source is not None
                        ),
                        code=ErrorCode.RUNNER_UNAVAILABLE,
                    )
                if offline_host_id is not None:
                    _refuse_offline_host_send(
                        headers=request.headers,
                        session_id=session_id,
                        runner_id=relaunched_runner_id or conv.runner_id,
                        host_id=offline_host_id,
                        waited_s=time.monotonic() - host_wait_started,
                    )
                if exit_cause:
                    failure_message = exit_cause
                else:
                    failure_message = (
                        "The runner for this session is not available — "
                        "it may have failed to start. See the host logs."
                    )
                offline_error = ErrorData(
                    source="execution",
                    code="runner_failed_to_start",
                    message=failure_message,
                )
                item_id = await _persist_native_terminal_failure(
                    session_id,
                    conv,
                    body,
                    conversation_store,
                    offline_error,
                    runner_router,
                    created_by=created_by,
                )
                return {**_rejected_reply(item_id, offline_error.message), "forwarded": False}
            # Raise so the Omnigent server doesn't persist an item the
            # harness will never see. Other event paths (interrupt,
            # approval) are best-effort and silently skip when no
            # runner is bound — item events can't, because that
            # would desync conversation store and harness state.
            if relaunched_runner_id:
                # The wait can end on a dead status before the runner's exit report arrives.
                if not relaunched_launch_refused:
                    await _await_exit_report(relaunched_runner_id, runner_exit_reports)
                # Name the failed phase to users and log a correlated ERROR.
                exit_report = (
                    runner_exit_reports.get(relaunched_runner_id)
                    if runner_exit_reports is not None
                    else None
                )
                # Host-produced log tails are owner-visible only; other
                # viewers receive the phase, while operators get the full log.
                visible_report = (
                    runner_exit_reports.get_visible(relaunched_runner_id, user_id)
                    if runner_exit_reports is not None
                    else None
                )
                if relaunched_launch_refused:
                    # The host answered "failed": no runner process started.
                    event_name = "runner_launch_failed"
                    log_detail = "the host reported the launch failed" + (
                        f": {relaunch_refusal_reason}" if relaunch_refusal_reason else ""
                    )
                    if relaunch_refusal_reason and relaunch_refusal_visible:
                        launch_detail = (
                            f"the host reported the launch failed: {relaunch_refusal_reason}"
                        )
                    else:
                        launch_detail = (
                            "the host reported the launch failed. The reason "
                            "is in the daemon log on the host, visible to the "
                            "host owner."
                        )
                    launch_message = (
                        f"The host could not start runner {relaunched_runner_id} "
                        f"for this session — {launch_detail}"
                    )
                elif exit_report:
                    event_name = "runner_never_connected"
                    log_detail = f"the runner exited before connecting: {exit_report}"
                    if visible_report:
                        launch_detail = f"the runner exited before connecting: {visible_report}"
                    else:
                        launch_detail = (
                            "the runner exited before connecting. The exit "
                            "report is in the runner log on the host, visible "
                            "to the host owner."
                        )
                    launch_message = (
                        f"The host launched runner {relaunched_runner_id} for "
                        f"this session, but {launch_detail}"
                    )
                elif relaunched_launch_acknowledged:
                    event_name = "runner_never_connected"
                    launch_detail = (
                        "it never connected to the server within "
                        f"{_relaunch_connect_timeout_s(acknowledged=True):.0f}s — the "
                        "runner process may be hung or unable to reach the "
                        "server. Check the runner log on the host."
                    )
                    log_detail = launch_detail
                    launch_message = (
                        f"The host launched runner {relaunched_runner_id} for "
                        f"this session, but {launch_detail}"
                    )
                else:
                    # No host acknowledgment: do not claim a launch happened.
                    event_name = "runner_never_connected"
                    launch_detail = (
                        "the host never confirmed the launch and no runner "
                        "connected to the server within "
                        f"{_HOST_RELAUNCH_RUNNER_CONNECT_TIMEOUT_S:.0f}s. "
                        "Check the daemon and runner logs on the host."
                    )
                    log_detail = launch_detail
                    launch_message = (
                        f"The host was asked to launch runner "
                        f"{relaunched_runner_id} for this session, but "
                        f"{launch_detail}"
                    )
                _logger.error(
                    "Runner %s for session %s did not become available after a "
                    "relaunch on host %s; failing the send as runner_unavailable (%s)",
                    relaunched_runner_id,
                    session_id,
                    conv.host_id,
                    log_detail,
                    extra=debug_event(
                        event_name,
                        session_id=session_id,
                        runner_id=relaunched_runner_id,
                        host_id=conv.host_id,
                    ),
                )
                raise OmnigentError(
                    launch_message,
                    code=ErrorCode.RUNNER_UNAVAILABLE,
                )
            raise OmnigentError(
                "No runner bound for session",
                code=ErrorCode.RUNNER_UNAVAILABLE,
            )
        if input_timing is not None:
            input_timing("runner_available")
        refreshed_conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
        if refreshed_conv is None:
            raise _session_not_found()
        conv = refreshed_conv
        if conv.runner_id != resolved_runner_id:
            live_runner_for_hold = None
            live_runner_for_hold_id = None
            runner_client = None
            resolved_runner_id = None
        if notice_target is not None and (
            notice_target != (session_id, conv.runner_id)
            or conv.archived
            or conv.labels.get(SUCCEEDED_BY_LABEL_KEY)
            or runner_client is None
        ):
            return {"queued": False, "reason": "notice_target_changed"}
        if not start_allowed(conv) or runner_client is None:
            refused = await _recheck_post_wait_refusals(conv)
            if refused is not None:
                return refused
        if not start_allowed(conv):
            if body.type == "message" and body.data.get("workflow_answer") is True:
                raise OmnigentError(
                    "This session is queued until its host's load drops below the new-session "
                    "line.",
                    code=ErrorCode.CONFLICT,
                )
            if (
                live_runner_for_hold is not None
                and runner_client is not None
                and conv.runner_id is not None
                and conv.runner_id == live_runner_for_hold_id
                and _is_eligible_releasing_user_request(conv)
            ):
                releasing_continuation_ctx = ReleasingContinuationContext(
                    session_id=session_id, runner_id=conv.runner_id
                )
            else:
                live_runner_for_hold = None
                live_runner_for_hold_id = None
                releasing_continuation_ctx = None
                conv, parked = await _park_if_held(conv)
                if parked is not None:
                    return parked
        else:
            releasing_continuation_ctx = None
            if runner_client is None:
                re_lookup_runner_id = conv.runner_id
                runner_client = await _get_runner_client(
                    session_id, runner_router, conversation=conv
                )
                if runner_client is None:
                    raise OmnigentError(
                        "No runner bound for session", code=ErrorCode.RUNNER_UNAVAILABLE
                    )
                post_rebind_conv = await asyncio.to_thread(
                    conversation_store.get_conversation, session_id
                )
                if post_rebind_conv is None:
                    raise _session_not_found()
                if post_rebind_conv.runner_id != re_lookup_runner_id:
                    raise OmnigentError(
                        "session runner binding changed during dispatch; retry",
                        code=ErrorCode.WRONG_REPLICA,
                    )
                conv = post_rebind_conv
                resolved_runner_id = re_lookup_runner_id
                if not start_allowed(conv):
                    conv, parked = await _park_if_held(conv)
                    if parked is not None:
                        return parked
        if runner_client is None:
            raise OmnigentError("No runner bound for session", code=ErrorCode.RUNNER_UNAVAILABLE)
        if input_timing is not None:
            input_timing("binding_refreshed")
        if human_input:
            await _end_run_pull_request_turn(request.app, session_id, conv.labels)
        # A human's next turn ends attribution from an earlier continuation.
        # Leave a newer fire or a prompt still being dispatched untouched.
        pending_run_finished = False
        if (
            interactive_run_id
            and SCHEDULED_TASK_PENDING_RUN_LABEL_PREFIX + interactive_run_id in conv.labels
        ):
            scheduled_store = getattr(request.app.state, "scheduled_task_store", None)
            if scheduled_store is not None:
                pending_run = await asyncio.to_thread(scheduled_store.get_run, interactive_run_id)
                pending_run_finished = pending_run is not None and pending_run.status not in {
                    "scheduled",
                    "starting",
                    "running",
                }
        if interactive_run_id and await asyncio.to_thread(
            conversation_store.clear_scheduled_run_label,
            session_id,
            interactive_run_id,
            pending_run_finished=pending_run_finished,
        ):
            conv.labels.pop(SCHEDULED_TASK_RUN_LABEL_KEY, None)
        # Recheck the bound runtime for every harness: a fork, rebind or host
        # restart can put an upload on a build without path-attachment support
        # after its upload checks passed, while retained history still needs
        # these files.
        if file_store is not None and body.type in ("message", _SLASH_COMMAND_TYPE):
            from omnigent.inner.native_attachments import CAP_FILESYSTEM_ATTACHMENT_DELIVERY

            # Only page through the chat for attachment references if the
            # current runtime would reject them.
            check_runtime = partial(
                require_filesystem_attachment_runtime,
                host_id=conv.host_id,
                runner_id=conv.runner_id,
                host_registry=getattr(request.app.state, "host_registry", None),
                tunnel_registry=getattr(request.app.state, "tunnel_registry", None),
                runner_router=runner_router,
                # Retained files only need restoring; files sent now must
                # also reach the harness as files.
                capability=(
                    CAP_FILESYSTEM_ATTACHMENT_DELIVERY
                    if outgoing_needs_delivery_capability
                    else None
                ),
            )
            try:
                await asyncio.to_thread(check_runtime)
            except OmnigentError as exc:
                if exc.code not in (ErrorCode.CONFLICT, ErrorCode.WRONG_REPLICA):
                    raise
                content = body.data.get("content")
                attachment = await asyncio.to_thread(
                    _filesystem_attachment_in_history,
                    session_id,
                    conversation_store,
                    file_store,
                    content=content if isinstance(content, list) else [],
                )
                if attachment is not None:
                    # A history scan can outlast a rebind or tunnel replacement.
                    # Only reject files on the current runtime. If it changed,
                    # retry dispatch from scratch instead of using the old client.
                    current = await asyncio.to_thread(
                        conversation_store.get_conversation, session_id
                    )
                    if current is None:
                        raise _session_not_found() from None
                    if current.runner_id == conv.runner_id and current.host_id == conv.host_id:
                        await asyncio.to_thread(check_runtime)
                    raise OmnigentError(
                        "Session runtime changed during attachment validation. Retry the send.",
                        code=ErrorCode.WRONG_REPLICA,
                    ) from None
        if input_timing is not None:
            input_timing("runner_resolved")
        # A flipped collaboration or terminal-tools setting re-sends the
        # session-init envelope before this forward.
        if not _runner_needs_session_init and body.type in ("message", _SLASH_COMMAND_TYPE):
            initializer = getattr(request.app.state, "runner_session_initializer", None)
            if initializer is not None and (
                await initializer.peer_flag_stale(conv, runner_client)
                or await initializer.allow_terminals_flag_stale(conv, runner_client)
            ):
                _runner_needs_session_init = True
        native_terminal_ready = False
        initializer = getattr(request.app.state, "runner_session_initializer", None)
        # Codex child turns run on a thread in the parent's app-server, not their own session.
        codex_child_turn = body.type == "message" and _codex_side_chat_thread_id(conv) is not None
        if not codex_child_turn and (
            _runner_needs_session_init
            or (
                conv.runner_id is not None
                and initializer is not None
                and await asyncio.to_thread(_is_native_terminal_session, conv)
                and not initializer.is_initialized(conv, runner_client)
            )
        ):
            # Idle reconnects defer initialization until the next interaction.
            # The initializer coalesces completed handshakes for this generation.
            # Input is already persisted; only this forward should start its turn.
            if input_timing is not None:
                input_timing("runner_init_started")
            native_terminal_ready = await _ensure_runner_session_initialized(
                session_id,
                conv,
                runner_client,
                conversation_store,
                initializer=initializer,
                suppress_recovery_turn=True,
                require_success=require_init_success,
                trigger="web_message",
                input_stable_id=body.data.get("stable_id") if input_timing is not None else None,
                releasing_continuation=releasing_continuation_ctx,
            )
            if input_timing is not None:
                input_timing("runner_init_finished")
        if input_timing is not None:
            input_timing("relay_check_started")
        await _ensure_runner_relay_ready(
            session_id,
            conv.runner_id,
            runner_client,
            conversation_store,
            conversation=conv,
        )
        if input_timing is not None:
            input_timing("relay_check_finished")
        _agent = await asyncio.to_thread(agent_store.get, conv.agent_id) if conv.agent_id else None
        # Determine whether the agent has MCP servers so the runner's
        # proxy_stream handler knows to initialise ProxyMcpManager.
        # agent_cache.load() is O(1) on a warm in-memory cache; the
        # asyncio.to_thread wrapper covers the rare cold-cache path
        # where the bundle is extracted from disk for the first time.
        _has_mcp_servers = False
        _legacy_skill_names: dict[str, str] = {}
        if _agent is not None and agent_cache is not None and _agent.bundle_location:
            try:
                _loaded_agent = await asyncio.to_thread(
                    agent_cache.load,
                    _agent.id,
                    _agent.bundle_location,
                    expand_env=_agent.operator_authored,
                )
                _has_mcp_servers = bool(
                    selected_mcp_spec(_loaded_agent.spec, conv.labels).mcp_servers
                )
                # A declared sub-agent session resolves skills from its own child spec.
                _skill_spec = _loaded_agent.spec
                if conv.sub_agent_name:
                    from omnigent.runtime.workflow import _find_spec_by_name

                    _skill_spec = (
                        _find_spec_by_name(_skill_spec, conv.sub_agent_name) or _skill_spec
                    )
                _legacy_skill_names = {
                    skill.name: skill.display_name
                    for skill in _skill_spec.skills
                    if skill.display_name is not None
                }
            except Exception:
                _logger.warning(
                    "Failed to load agent spec for MCP hint for session=%s",
                    session_id,
                    exc_info=True,
                )
        if peer_message:
            await asyncio.to_thread(
                require_orchestration_source,
                cast(Request, request),
                user_id,
                conversation_store,
                permission_store,
                target_id=session_id,
            )
        await check_reach()
        start_fire_stage("prompt_prepare", session_id=session_id)
        pending_background_title = prepare_background_session_title(
            coordinator=background_title_coordinator,
            conversation=conv,
            event=body,
            enabled=background_session_titles_enabled(request.headers),
        )
        # Schedule display-name generation for child sessions (the
        # title coordinator skips children because their title is
        # the stable spawn-or-continue key).
        if (
            conv.parent_conversation_id is not None
            and conv.task_summary is None
            and background_title_coordinator is not None
        ):
            _prompt_for_display = background_title_prompt(body)
            if _prompt_for_display:
                schedule_background_child_task_summary(
                    coordinator=background_title_coordinator,
                    conversation=conv,
                    prompt=_prompt_for_display,
                )
        from omnigent.server.routes._sessions.helpers import resolve_session_allow_terminals

        turn_allow_terminals = await asyncio.to_thread(
            resolve_session_allow_terminals,
            conv,
            conversation_store=conversation_store,
            permission_store=permission_store,
            agent_store=agent_store,
            user_preferences_store=getattr(request.app.state, "user_preferences_store", None),
            fallback_owner=created_by,
        )
        release_marker = (
            getattr(request.state, "discussion_release", None)
            if isinstance(request, Request)
            else None
        )
        release_disc_store = getattr(request.app.state, "discussion_store", None)
        release_fence_check = None
        if release_marker is not None and release_disc_store is not None:
            from omnigent.server.discussions.focus import assert_release_fence_valid

            async def _verify_release_fence() -> None:
                await asyncio.to_thread(
                    assert_release_fence_valid,
                    release_disc_store,
                    session_id,
                    release_marker,
                )

            release_fence_check = _verify_release_fence

        if body.type == _SLASH_COMMAND_TYPE:
            if _agent is None:
                raise OmnigentError(
                    f"Session {session_id!r} has no agent; cannot run slash command",
                    code=ErrorCode.INVALID_INPUT,
                )
            if runner_router is not None:
                await asyncio.to_thread(runner_router.require_runtime_support, conv)
            dispatch = await _dispatch_skill_slash_command_to_runner(
                session_id,
                conv,
                body,
                conversation_store,
                runner_client,
                agent=_agent,
                has_mcp_servers=_has_mcp_servers,
                created_by=created_by,
                legacy_skill_names=_legacy_skill_names,
                startup_input=request if isinstance(request, StartupInputContext) else None,
                allow_terminals=turn_allow_terminals,
                before_forward=release_fence_check,
            )
            if pending_background_title is not None:
                pending_background_title.schedule(expected_seed_title=conv.title)
            return {
                "queued": True,
                "item_id": dispatch.item_id,
                "forwarded": dispatch.forwarded,
            }
        body = await asyncio.to_thread(
            request.app.state.standing_approval_service.first_message, conv, body
        )
        comment_ids = body.data.pop("omnigent_comment_ids", None)
        comment_store = None
        if comment_ids is not None:
            from omnigent.runtime import get_comment_store

            comment_store = get_comment_store()
            if (
                body.type != "message"
                or body.data.get("role") != "user"
                or not isinstance(comment_ids, list)
                or not comment_ids
                or len(comment_ids) > 100
                or comment_store is None
                or any(
                    not isinstance(comment_id, str)
                    or comment_store.get(comment_id, session_id) is None
                    for comment_id in comment_ids
                )
            ):
                raise OmnigentError(
                    "Invalid question reply comments.", code=ErrorCode.INVALID_INPUT
                )
        from omnigent.server.routes.blind_secret import mint_blind_native_turn

        dispatch = await _dispatch_session_event_to_runner(
            session_id,
            conv,
            body,
            conversation_store,
            runner_client,
            agent_name=_agent.name if _agent else None,
            file_store=file_store,
            artifact_store=artifact_store,
            has_mcp_servers=_has_mcp_servers,
            created_by=created_by,
            native_shell_authorized=native_shell_authorized,
            **(
                {"peer_origin": peer_origin, "peer_message_store": peer_message_store}
                if peer_origin is not None
                else {}
            ),
            runner_router=runner_router,
            native_terminal_ready=native_terminal_ready,
            blind_native_turn=(
                mint_blind_native_turn(auth_provider, conv, created_by)
                if native_terminal_ready and body.data.get("delivery_mode") != "steer"
                else None
            ),
            agent_revision=mcp_selection_revision(_agent.bundle_location, conv.labels)
            if _agent
            else None,
            background_titles_enabled=background_session_titles_enabled(request.headers),
            # Read only for the gateway-backing check that decides which router
            # serves this turn; absent, routing keeps its default posture.
            host_store=getattr(request.app.state, "host_store", None),
            # Read only to refuse a codex `/side` when the host is too old to fork
            # one; absent, the dispatch forwards as before.
            host_registry=getattr(request.app.state, "host_registry", None),
            startup_input=request if isinstance(request, StartupInputContext) else None,
            allow_terminals=turn_allow_terminals,
            input_timing=input_timing,
            discussion_wake=(
                getattr(request.state, "discussion_wake", None)
                if isinstance(request, Request)
                else None
            ),
            before_forward=release_fence_check,
            releasing_continuation=releasing_continuation_ctx,
        )
        if not dispatch.forwarded and (
            comment_ids
            or any(
                isinstance(block, dict) and block.get("type") in ("input_image", "input_file")
                for block in (body.data.get("content") or [])
            )
        ):
            raise OmnigentError(
                "Question reply did not reach the runner.", code=ErrorCode.CONFLICT
            )
        if comment_ids:
            assert comment_store is not None
            for comment_id in comment_ids:
                try:
                    await asyncio.to_thread(
                        comment_store.update_comment, comment_id, session_id, status="addressed"
                    )
                except Exception:
                    _logger.warning(
                        "Question comment status update failed: session=%s comment=%s",
                        session_id,
                        comment_id,
                        exc_info=True,
                    )
        if pending_background_title is not None:
            pending_background_title.schedule(expected_seed_title=conv.title)
        response: dict[str, Any] = {"queued": True, "forwarded": dispatch.forwarded}
        if getattr(dispatch, "delivery_outcome", None) is not None:
            response["delivery_outcome"] = dispatch.delivery_outcome
        if getattr(dispatch, "native_receipt_pending", False) is True:
            response["native_receipt_pending"] = True
        if dispatch.item_id is not None:
            response["item_id"] = dispatch.item_id
        if getattr(dispatch, "response_id", None) is not None:
            response["response_id"] = dispatch.response_id
        if getattr(dispatch, "turn_id", None) is not None:
            response["turn_id"] = dispatch.turn_id
        # Native-terminal web message: hand back the pending-input id. It
        # identifies the snapshot's replayed bubble on rebind and is the
        # cleared_pending_id the consume event carries to drop it. Clients
        # may adopt it onto their optimistic bubble for id-based dedupe;
        # the first-party web client keeps its client temp id (React-key
        # stability) and relies on stableKey + FIFO instead.
        if dispatch.pending_id is not None:
            response["pending_id"] = dispatch.pending_id
        if dispatch.rejected is not None:
            assert dispatch.item_id is not None  # the consumed message
            return {**response, **_rejected_reply(dispatch.item_id, dispatch.rejected)}
        if (
            replay
            and peer_origin is not None
            and peer_origin.peer_id
            and confirmed_dispatch(response)
            and not await asyncio.to_thread(_is_native_terminal_session, conv)
        ):
            await asyncio.to_thread(settle_input, peer_message_store, session_id, peer_origin)
        return response

    async def _post_event_impl(
        request: Request | _RunnerEventContext | StartupInputContext,
        session_id: str,
        body: SessionEventInput,
        in_flight: contextlib.ExitStack | None = None,
        *,
        acting_user_id: Any = _ACTING_USER_ID_UNSET,
        require_init_success: bool = False,
        trusted_peer: bool = False,
        scope_checked: bool = False,
        timing_started_ns: int | None = None,
    ) -> dict[str, bool | str | None]:
        service = getattr(request.app.state, "subagent_retry_admission", None)
        control_id = None
        control_dispatch = None
        conv = None
        if isinstance(service, SubagentRetryAdmission) and body.type in {
            _INTERRUPT_TYPE,
            _STOP_SESSION_TYPE,
            _EXTERNAL_SESSION_INTERRUPTED_TYPE,
        }:
            user_id, conv = await _authorized_conversation(
                request, session_id, acting_user_id=acting_user_id
            )
            if body.type == _STOP_SESSION_TYPE:
                await _require_access_and_level(
                    user_id, session_id, LEVEL_OWNER, permission_store, conversation_store
                )
            if conv.parent_conversation_id:
                control_id = secrets.token_hex(16)
                control_dispatch = ControlDispatch(
                    ControlInputReference(session_id=session_id, input_id=control_id)
                )
                if not await asyncio.to_thread(
                    service.journal.begin_control, session_id, control_id, runner_id=conv.runner_id
                ):
                    raise HTTPException(409, "Control binding changed")

        async def apply() -> dict[str, bool | str | None]:
            try:
                with control_dispatch_scope(control_dispatch):
                    result = await _post_event_core(
                        request,
                        session_id,
                        body,
                        in_flight,
                        acting_user_id=acting_user_id,
                        require_init_success=require_init_success,
                        trusted_peer=trusted_peer,
                        scope_checked=scope_checked,
                        timing_started_ns=timing_started_ns,
                    )
            except asyncio.CancelledError:
                piggyback = (
                    getattr(request.state, "_scc034_piggyback", None)
                    if isinstance(request, Request)
                    else None
                )
                if isinstance(request, Request) and piggyback is not None:
                    from omnigent.server.owner_wake import settle_digest_batch

                    del request.state._scc034_piggyback
                    did, scope, ov, ws_id, win_s, now_s = piggyback
                    await asyncio.to_thread(
                        settle_digest_batch,
                        conversation_store,
                        session_id,
                        did,
                        "uncertain",
                        auth_scope_key=scope,
                        overflow_count=ov,
                        workspace_id=ws_id,
                        window_s=win_s,
                        now=now_s,
                        preserve_boundary_on_retry=True,
                    )
                # An interrupted waiter cannot prove an in-flight control failed.
                # Keep its reservation for same-ID recovery rather than unblock retries.
                raise
            except Exception as exc:
                piggyback = (
                    getattr(request.state, "_scc034_piggyback", None)
                    if isinstance(request, Request)
                    else None
                )
                if isinstance(request, Request) and piggyback is not None:
                    from omnigent.server.owner_wake import settle_digest_batch

                    del request.state._scc034_piggyback
                    did, scope, ov, ws_id, win_s, now_s = piggyback
                    definite_not_sent = isinstance(exc, OmnigentError) and exc.code in {
                        ErrorCode.INVALID_INPUT,
                        ErrorCode.FORBIDDEN,
                        ErrorCode.CONFLICT,
                        ErrorCode.RUNNER_UNAVAILABLE,
                    }
                    await asyncio.to_thread(
                        settle_digest_batch,
                        conversation_store,
                        session_id,
                        did,
                        "rejected" if definite_not_sent else "uncertain",
                        auth_scope_key=scope,
                        overflow_count=ov,
                        workspace_id=ws_id,
                        window_s=win_s,
                        now=now_s,
                        preserve_boundary_on_retry=True,
                    )
                definite_refusal = (
                    bool(control_dispatch and control_dispatch.not_sent)
                    or isinstance(exc, ControlDeliveryRefused)
                    or (
                        isinstance(exc, OmnigentError)
                        and exc.code
                        in {ErrorCode.INVALID_INPUT, ErrorCode.FORBIDDEN, ErrorCode.CONFLICT}
                    )
                )
                if control_id is not None and definite_refusal:
                    assert isinstance(service, SubagentRetryAdmission) and conv is not None
                    await asyncio.to_thread(
                        service.journal.finish_control,
                        session_id,
                        control_id,
                        accepted=False,
                    )
                raise
            piggyback = (
                getattr(request.state, "_scc034_piggyback", None)
                if isinstance(request, Request)
                else None
            )
            if isinstance(request, Request) and piggyback is not None:
                from omnigent.server.owner_wake import settle_digest_batch

                del request.state._scc034_piggyback
                did, scope, ov, ws_id, win_s, now_s = piggyback
                settle_outcome: Literal["accepted", "deferred", "rejected", "uncertain"]
                if (
                    result.get("forwarded") is False
                    or result.get("denied") is True
                    or result.get("reason") in ("subtree_cancelled", "notice_target_changed")
                ):
                    settle_outcome = "rejected"
                elif (
                    result.get("forwarded") is True
                    or result.get("delivery_outcome") == "held_discussion"
                    or result.get("queued") is True
                ):
                    settle_outcome = "accepted"
                else:
                    settle_outcome = "uncertain"
                await asyncio.to_thread(
                    settle_digest_batch,
                    conversation_store,
                    session_id,
                    did,
                    settle_outcome,
                    auth_scope_key=scope,
                    overflow_count=ov,
                    workspace_id=ws_id,
                    window_s=win_s,
                    now=now_s,
                    preserve_boundary_on_retry=True,
                )
            if control_id is not None:
                assert isinstance(service, SubagentRetryAdmission) and conv is not None
                await asyncio.to_thread(
                    service.journal.finish_control,
                    session_id,
                    control_id,
                    accepted=not result.get("denied") and result.get("forwarded") is not False,
                )
            return result

        if control_id is None:
            if body.type == _EXTERNAL_SESSION_STATUS_TYPE:
                lock = _native_status_locks.get(session_id)
                if lock is None:
                    lock = asyncio.Lock()
                    _native_status_locks[session_id] = lock
                async with lock:
                    return await apply()
            return await apply()
        assert isinstance(service, SubagentRetryAdmission)
        task = asyncio.create_task(apply())
        service.control_tasks.add(task)
        task.add_done_callback(service.control_tasks.discard)
        return await asyncio.shield(task)

    def _retry_admission(request: Request) -> SubagentRetryAdmission:
        service = getattr(request.app.state, "subagent_retry_admission", None)
        if not isinstance(service, SubagentRetryAdmission):
            raise HTTPException(503, "Retry admission is unavailable")
        return service

    @event_router.post("/sessions/{session_id}/input-admission", include_in_schema=False)
    async def input_execution_admission(
        request: Request, session_id: str, body: InputExecutionClaim
    ):
        service = _retry_admission(request)
        conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
        if conv is None or not _has_bound_runner_authority(request, conv):
            raise HTTPException(403, "Bound receiver authority required")
        assert conv.runner_id is not None
        saved_input = await asyncio.to_thread(
            conversation_store.get_item, session_id, body.input_id
        )
        if (
            saved_input is not None
            and isinstance(saved_input.data, MessageData)
            and saved_input.data.startup_options is not None
            and saved_input.data.startup_options.recovery_id == body.input_id
        ):
            body = body.model_copy(update={"kind": "recovery"})
        result = await service.admit_execution(session_id, body, runner_id=conv.runner_id)
        if result.accepted and body.kind == "recovery":
            from omnigent.server.turn_recovery import reconcile_turn_recovery

            await reconcile_turn_recovery(conversation_store, conv)
        return result

    @event_router.post("/sessions/{session_id}/input-admission/resolve", include_in_schema=False)
    async def resolve_input_execution(
        request: Request, session_id: str, body: InputExecutionClaim, close: bool = True
    ):
        service = _retry_admission(request)
        conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
        if conv is None or not _has_bound_runner_authority(request, conv):
            raise HTTPException(403, "Bound receiver authority required")
        assert conv.runner_id is not None
        return await asyncio.to_thread(
            service.journal.resolve_execution,
            session_id,
            body,
            runner_id=conv.runner_id,
            close=close,
        )

    async def _control_receiver(request: Request, session_id: str):
        conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
        if conv is None or not _has_bound_runner_authority(request, conv):
            raise HTTPException(403, "Bound receiver authority required")
        return _retry_admission(request)

    @event_router.post(
        "/sessions/{session_id}/pending-inputs/{pending_id}/claim", include_in_schema=False
    )
    async def claim_pending_native_input(
        request: Request, session_id: str, pending_id: str, claim_id: str, attempt_id: str
    ) -> dict[str, bool]:
        conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
        if conv is None or not _has_bound_runner_authority(request, conv):
            raise HTTPException(403, "Bound receiver authority required")
        claimed = await asyncio.to_thread(
            pending_inputs.claim_runner_input,
            session_id,
            pending_id,
            claim_id,
            expected_attempt_id=attempt_id,
        )
        peer_id = pending_inputs.peer_message_id_for(session_id, pending_id) if claimed else None
        if claimed and peer_id is None:
            ordinary_origin = pending_inputs.peer_origin_for(session_id, pending_id)
            if ordinary_origin is not None:
                try:
                    await asyncio.to_thread(
                        require_input_reach,
                        ordinary_origin,
                        session_id,
                        request.app.state,
                        conversation_store,
                        permission_store,
                        peer_message_store,
                    )
                except OmnigentError:
                    pending_inputs.unclaim_runner_input(session_id, pending_id, claim_id)
                    return {"claimed": False}
        if peer_id is None or peer_message_store is None:
            return {"claimed": claimed}
        from omnigent.server.peer_sweeper import mark_peer_copy_claimed

        try:
            current = await asyncio.to_thread(peer_message_store.get, peer_id)
            if current is not None and not (current.reason or "").startswith("native_claimed:"):
                try:
                    origin = await asyncio.to_thread(
                        bind_peer_input, peer_message_store, session_id, peer_id
                    )
                except OmnigentError as exc:
                    if exc.code != ErrorCode.FORBIDDEN:
                        raise
                    # A reverted or retargeted copy no longer owns this attempt.
                    pending_inputs.unclaim_runner_input(session_id, pending_id, claim_id)
                    return {"claimed": False}
                try:
                    await asyncio.to_thread(
                        require_input_reach,
                        origin,
                        session_id,
                        request.app.state,
                        conversation_store,
                        permission_store,
                        peer_message_store,
                    )
                except OmnigentError:
                    await asyncio.to_thread(
                        settle_input,
                        peer_message_store,
                        session_id,
                        origin,
                        refusal="peer_input_refused",
                    )
                    pending_inputs.unclaim_runner_input(session_id, pending_id, claim_id)
                    return {"claimed": False}
                from omnigent.server.routes.sessions.routes_peer import _native_attempt_id

                if _native_attempt_id(current.reason) is not None:
                    stamped = pending_inputs.peer_origin_for(session_id, pending_id)
                    if stamped is not None and stamped.attempt_reason == current.reason:
                        return {"claimed": True}
                    pending_inputs.unclaim_runner_input(session_id, pending_id, claim_id)
                    return {"claimed": False}
            # A peer copy may paste only once its record durably says so; a
            # claimed record is never resent.
            marked = await asyncio.to_thread(
                mark_peer_copy_claimed, peer_message_store, session_id, peer_id, attempt_id
            )
        except Exception:
            _logger.warning(
                "Peer copy claim mark failed", exc_info=True, extra={"session_id": session_id}
            )
            # The runner retries this claim id until its deadline.
            raise HTTPException(503, "Peer copy claim could not be recorded") from None
        if not marked:
            pending_inputs.unclaim_runner_input(session_id, pending_id, claim_id)
        return {"claimed": marked}

    @event_router.delete(
        "/sessions/{session_id}/pending-inputs/{pending_id}",
        include_in_schema=False,
        status_code=204,
    )
    async def dismiss_pending_native_input(
        request: Request, session_id: str, pending_id: str
    ) -> Response:
        _, conv = await _authorized_conversation(request, session_id)
        await _raise_if_runner_on_another_replica(conv, request.app.state, conversation_store)
        outcome = pending_inputs.dismiss_from_chat(session_id, pending_id)
        if outcome == "waiting":
            raise HTTPException(409, "The native input has not been handed off")
        if outcome == "dismissed":
            session_stream.publish(
                session_id, {"type": "session.input.dismissed", "pending_id": pending_id}
            )
        return Response(status_code=204)

    @event_router.get("/sessions/{session_id}/input-controls", include_in_schema=False)
    async def pending_input_controls(request: Request, session_id: str):
        service = await _control_receiver(request, session_id)
        return await asyncio.to_thread(service.journal.list_controls, session_id)

    @event_router.get("/sessions/{session_id}/input-controls/{input_id}", include_in_schema=False)
    async def input_control_lookup(request: Request, session_id: str, input_id: str):
        service = await _control_receiver(request, session_id)
        receipt = await asyncio.to_thread(service.journal.get_input, input_id)
        if receipt is None or receipt.target_id != session_id or receipt.kind != "control":
            raise HTTPException(404, "Control input not found")
        return receipt

    @event_router.post(
        "/sessions/{session_id}/input-controls/{input_id}/resolve", include_in_schema=False
    )
    async def input_control_resolve(
        request: Request, session_id: str, input_id: str, body: ControlInputResolution
    ):
        service = await _control_receiver(request, session_id)
        receipt = await input_control_lookup(request, session_id, input_id)
        if receipt.state == "prepared" and receipt.version == body.expected_version:
            if body.outcome == "retired":
                await asyncio.to_thread(
                    service.journal.retire_control,
                    session_id,
                    input_id,
                    expected_version=body.expected_version,
                )
            else:
                await asyncio.to_thread(
                    service.journal.finish_control,
                    session_id,
                    input_id,
                    accepted=body.outcome == "accepted",
                )
        return await input_control_lookup(request, session_id, input_id)

    if register_startup_dispatch is not None:
        register_startup_dispatch(_post_event_impl)

    async def post_standing_approval_notice(request: Request, session_id: str, text: str) -> None:
        await _post_event_impl(
            request,
            session_id,
            SessionEventInput(
                type="message",
                data={"role": "user", "content": [{"type": "input_text", "text": text}]},
            ),
        )

    # The same intake owns persistence and steering for ordinary child messages.
    if app_state is not None:
        app_state.standing_approval_post_event = post_standing_approval_notice
        app_state.host_restart_post_event = _post_event_impl
        app_state.quota_stop_post_event = _post_event_impl
        app_state.discussion_post_event_impl = _post_event_impl

    # ── GET /sessions/{session_id}/stream ────────────────────────

    # Live-tail only. Clients reconnect via GET /v1/sessions/{id}
    # for snapshot, then open a new stream; events that fire
    # between are deduped client-side by item id (see API.md).
    @router.get(
        "/sessions/{session_id}/stream",
        # response_model=None: returns StreamingResponse, not a model.
        response_model=None,
        # responses=: surface the SSE union to OpenAPI. The
        # ``text/event-stream`` content entry's schema points at the
        # discriminated union so generated clients know what to
        # expect on the wire. ``scripts/dump_openapi.py`` rewrites
        # this in OpenAPI 3.2's ``itemSchema`` form (the OAS 3.2
        # mechanism for typing each item in a sequential stream)
        # before writing ``openapi.json`` to disk.
        responses={
            200: {
                "description": ("SSE stream of :data:`ServerStreamEvent` frames for the session."),
                "content": {
                    "text/event-stream": {
                        "schema": {"$ref": "#/components/schemas/ServerStreamEvent"},
                    },
                },
            },
        },
    )
    async def stream_session(
        request: Request,
        session_id: str,
        idle: bool = False,
    ) -> StreamingResponse:
        """
        Subscribe to the session's live SSE event stream.

        Does NOT replay history; clients reconcile via the snapshot
        endpoint. The generator emits ``[DONE]`` on normal completion
        and uses ``finally`` only for presence cleanup — see
        :func:`_stream_live_events`.

        Holding this stream open registers the caller as a session
        *viewer* (presence): co-viewers' streams receive
        ``session.presence`` events on join/leave/idle edges, and
        this stream's snapshot-on-connect includes the current
        viewer list. Presence is scoped to the session tree's root
        conversation, so viewers of different agents/sub-agents in
        one session see each other. See
        ``omnigent/server/presence.py``.

        :param request: The FastAPI request, used to detect
            disconnect.
        :param session_id: Session/conversation identifier,
            e.g. ``"conv_abc123"``.
        :param idle: Presence idle flag computed by the web client
            at connect time (tab backgrounded ≥ its debounce). An
            idle *flip* mid-view arrives as a reconnect carrying the
            new value — there is no separate update endpoint.
        :returns: An SSE :class:`StreamingResponse`.
        :raises OmnigentError: 404 if no session exists.
        """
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

        require_permission_protocol(
            request,
            harness=await asyncio.to_thread(
                _resolve_harness, conv, agent_store=agent_store, agent_cache=agent_cache
            ),
            allow_query=True,
        )
        runner_client = await _get_runner_client(
            session_id,
            runner_router,
            conversation=conv,
            for_control=True,
        )
        # Hostless children stream on their ancestor's replica too. Reject a
        # routing miss before accepting a stream that would only send heartbeats.
        if runner_client is None and conv.runner_id:
            await _raise_if_runner_on_another_replica(conv, request.app.state, conversation_store)
        await _ensure_runner_relay_ready(
            session_id,
            conv.runner_id,
            runner_client,
            conversation_store,
            conversation=conv,
        )

        async def _resource_snapshot() -> list[dict[str, Any]]:
            """Gather current resource state to emit as snapshot-on-connect.

            Best-effort: every runner-touching gather is time-boxed and
            guarded so a slow/unavailable runner never blocks the live
            tail. Terminals arrive as ``session.resource.created`` (the
            same shape the web's live handler already consumes); child
            sessions as ``session.child_session.updated``; changed files
            as a single invalidate that triggers a client refetch.

            The in-flight assistant-text replay is NOT read here: it is
            dedup-sensitive and must be captured synchronously at slot
            registration via ``subscribe``'s ``pre_ready_snapshot`` hook,
            before ``ready_event`` suspends. The resource
            gathers below need awaits and are not dedup-sensitive, so they
            stay in this async hook.
            """
            events: list[dict[str, Any]] = []
            try:
                page = await asyncio.to_thread(
                    conversation_store.list_conversations,
                    limit=100,
                    kind="sub_agent",
                    parent_conversation_id=session_id,
                    order="desc",
                    sort_by="created_at",
                )
                visible = await visible_sessions(request, page.data)
                summaries = await _child_session_summaries_from_conversations(
                    visible,
                    session_id,
                    conversation_store,
                    request.app.state,
                )
                for summary in summaries:
                    events.append(
                        {
                            "type": "session.child_session.updated",
                            "conversation_id": session_id,
                            "child_session_id": summary.id,
                            "child": summary.model_dump(mode="json"),
                        }
                    )
            except Exception:
                _logger.debug("snapshot: child sessions failed for %s", session_id, exc_info=True)
            if runner_client is not None:
                try:
                    resp = await asyncio.wait_for(
                        # order=asc: the web cache appends each replayed
                        # ``created`` event, so the replay must arrive in
                        # creation order or the session's own terminal (always
                        # created first) lands behind later agent-launched
                        # ones. limit=1000 (the runner endpoint max) keeps the
                        # oldest-first window from dropping the newest
                        # terminals past the default page of 20.
                        runner_client.get(
                            f"/v1/sessions/{session_id}/resources/terminals",
                            params={"order": "asc", "limit": "1000"},
                        ),
                        timeout=_SNAPSHOT_RUNNER_TIMEOUT_S,
                    )
                    if resp.status_code == 200:
                        for item in resp.json().get("data", []):
                            events.append({"type": "session.resource.created", "resource": item})
                except Exception:
                    _logger.debug("snapshot: terminals failed for %s", session_id, exc_info=True)
            # Tell the client to (re)fetch the changed-files list rather
            # than fetching it here (avoids a second runner round-trip).
            events.append(
                {
                    "type": "session.changed_files.invalidated",
                    "session_id": session_id,
                    "environment_id": "default",
                }
            )
            # Current viewer list (full state, includes this stream's own
            # registration) so a joiner never waits for the next presence
            # edge to learn who's here. Scoped to the session tree's root
            # so a sub-agent page sees viewers of every agent in the tree.
            events.append(presence.snapshot(conv.root_conversation_id, session_id))
            # Close the gap between the initial session GET and stream subscription.
            from omnigent.usage.ag_router import session_binding

            if session_binding(conv.labels):
                events.append({"type": "session.ag_launch"})
            return events

        return StreamingResponse(
            _stream_live_events(
                request,
                session_id,
                _resource_snapshot,
                # Presence tracks distinct human actors only — the reserved
                # single-user "local" sentinel maps to None (no tracking),
                # same as message attribution.
                viewer_user_id=_attribution_user(user_id),
                viewer_idle=idle,
                # Scope presence to the tree's root: sub-agent pages open
                # the CHILD conversation's stream, and per-conversation
                # scoping would hide co-viewers on other agents.
                presence_root_id=conv.root_conversation_id,
                stream_user_id=user_id,
                permission_store=permission_store,
                conversation_store=conversation_store,
            ),
            media_type="text/event-stream",
            headers={
                "X-Omnigent-Stream-Epoch": inflight_text.stream_epoch(),
                # Keep intermediaries from buffering the SSE stream:
                # ``X-Accel-Buffering: no`` disables nginx-style response
                # buffering so heartbeats and deltas reach the client as
                # they're written (a buffered proxy can delay the 15s
                # heartbeat past a client/idle timeout), and ``no-cache``
                # keeps the long-lived response out of any shared cache.
                # NOTE: this does NOT defeat the Databricks Apps ingress'
                # hard ~5-min HTTP/2 stream-duration cap — that drop is
                # handled by the client's transparent reconnect.
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )

    # ── DELETE /sessions/{session_id} ──────────────────────────────

    @router.delete(
        "/sessions/{session_id}",
        response_model=None,
        responses={200: {"model": ConversationDeleted}},
    )
    async def delete_session(
        request: Request,
        session_id: str,
        delete_branch: bool = False,
        capture_logs: bool = False,
    ) -> ConversationDeleted:
        """Delete a session and all associated resources.

        Requires owner-level access. Tears down tasks, runner-side
        resources (environments, terminals), session files, and the
        conversation row.

        :param request: The incoming FastAPI request (for auth).
        :param session_id: Session/conversation identifier,
            e.g. ``"conv_abc123"``.
        :param delete_branch: Opt-in git cleanup, as a query param
            (``?delete_branch=true``). When ``True`` and the session
            has a server-created worktree (``git_branch`` set), the
            host removes the worktree directory and deletes its branch
            (``git worktree remove --force`` then ``git branch -D``).
            Ignored for sessions with no worktree. If the host
            tunnel is down (typically ``runner_online: false``), the
            delete is rejected with 409 so the caller can retry
            without cleanup rather than receiving a misleading 404.
            A host-reported git failure is still logged and does not
            block the delete. Defaults to ``False`` (worktree and
            branch left untouched). See
            designs/SESSION_GIT_WORKTREE.md.
        :param capture_logs: Opt-in, as a query param
            (``?capture_logs=true``). When ``True`` and the session runs on a
            managed sandbox, the server logs the sandbox's host and runner
            log tails before terminating it, so a client that saw a turn fail
            keeps the evidence. Ignored for sessions without a managed
            sandbox. Defaults to ``False``.
        :returns: A :class:`ConversationDeleted` confirmation.
        :raises OmnigentError: 404 if no session or no access,
            403 if insufficient permissions, 409 if
            ``delete_branch=true`` and the host is offline so
            worktree cleanup cannot run.
        """
        user_id = _require_user(request, auth_provider)
        if permission_store is not None and user_id is not None:
            is_admin = await asyncio.to_thread(permission_store.is_admin, user_id)
            if not effective_admin(is_admin):
                grant = await asyncio.to_thread(permission_store.get, user_id, session_id)
                if grant is None or grant.level < LEVEL_OWNER:
                    if grant is not None:
                        raise OmnigentError(
                            "Only the session owner can delete this session",
                            code=ErrorCode.FORBIDDEN,
                        )
                    raise OmnigentError(
                        "Conversation not found",
                        code=ErrorCode.NOT_FOUND,
                    )
        if agent_scope_enabled(request):
            await asyncio.to_thread(
                request.app.state.agent_session_scope.require_subtree, request, session_id
            )
        return await _delete_session_authorized(
            session_id,
            state=request.app.state,
            delete_branch=delete_branch,
            capture_logs=capture_logs,
            user_id=user_id,
        )

    async def _delete_session_authorized(
        session_id: str,
        *,
        state: Any,
        delete_branch: bool = False,
        capture_logs: bool = False,
        user_id: str | None = None,
        retention_guard: Any | None = None,
    ) -> ConversationDeleted:
        """Delete after caller authorization; also used by the retention job."""
        claim_token = secrets.token_hex(16)
        delete_lease = _DeletionClaimLease(conversation_store, session_id, claim_token)
        current_task = asyncio.current_task()
        if current_task is not None:
            current_task.add_done_callback(lambda _task: delete_lease.schedule_release())
        claim_now = int(time.time())
        claim_kwargs: dict[str, Any] = {
            "claimed_at": claim_now,
            "stale_before": claim_now - DELETION_CLAIM_STALE_AFTER_S,
        }
        if retention_guard is not None:
            claim_kwargs["retention_guard"] = retention_guard
        claim_result = await delete_lease.to_thread(
            conversation_store.claim_conversation_deletion,
            session_id,
            claim_token,
            **claim_kwargs,
        )
        if claim_result == "not_found":
            await delete_lease.release()
            raise _session_not_found()
        if claim_result == "locked":
            await delete_lease.release()
            raise OmnigentError(
                "This archived session is locked. Unlock it before deleting.",
                code=ErrorCode.CONFLICT,
            )
        if claim_result == "busy":
            await delete_lease.release()
            raise OmnigentError(
                "Session deletion is already in progress.",
                code=ErrorCode.CONFLICT,
            )
        delete_lease.start_heartbeat()
        conv = await delete_lease.to_thread(conversation_store.get_conversation, session_id)
        if conv is None:
            await delete_lease.release()
            raise _session_not_found()
        if isinstance(
            conversation_store, SqlAlchemyConversationStore
        ) and await delete_lease.to_thread(
            conversation_store.has_unresolved_worktree_hold, session_id
        ):
            await delete_lease.release()
            raise OmnigentError(
                "Worktree removal is unresolved; retry deletion after host confirmation",
                code=ErrorCode.CONFLICT,
            )
        if (disc_coord := getattr(state, "discussion_coordinator", None)) is not None:
            owners_for_disc = await _collect_descendant_conversation_ids_paged(
                conversation_store, session_id
            )
            await disc_coord.prepare_starter_delete([session_id, *owners_for_disc])
        await delete_lease.run(_best_effort_stop(session_id, conversation_store, runner_router))
        # Runner-side resource cleanup is best-effort: if the bound
        # runner is offline or unbound, the session must still be
        # deletable. Server-owned records (files and conversation row
        # below) live independently of the runner, and runner-side
        # resources are gone with the runner anyway.
        runner_client: httpx.AsyncClient | None = None
        try:
            runner_client = await delete_lease.run(
                _get_runner_client(session_id, runner_router, conversation=conv, for_control=True)
            )
        except OmnigentError as exc:
            _logger.info(
                "Skipping runner-side cleanup for %s; proceeding with server-side delete: %s",
                session_id,
                exc,
            )
        if runner_client is not None:
            try:
                # Allow initialization, forwarder, and resource cleanup to finish.
                await delete_lease.run(
                    runner_client.delete(
                        f"/v1/sessions/{session_id}",
                        timeout=60.0,
                    )
                )
            except (httpx.HTTPError, ConnectionError):
                _logger.warning(
                    "Runner cleanup failed for %s, falling back",
                    session_id,
                )
        else:
            from omnigent.runtime import get_terminal_registry

            with contextlib.suppress(RuntimeError):
                await delete_lease.run(get_terminal_registry().cleanup_conversation(session_id))
        # Opt-in git worktree cleanup: only when delete_branch=true and
        # the session has a server-created worktree. Runs after runner
        # teardown but before the irreversible file cleanup below: an
        # unreachable host fails the delete (409) with the session
        # retained, so nothing irrecoverable may be destroyed first.
        # Git errors on a reachable host stay best-effort.
        if delete_branch:
            binding_store = getattr(state, "project_host_binding_store", None)

            def is_entry(host_id: str, path: str) -> bool:
                """Whether an entry sits at or under ``(host_id, path)``."""
                if binding_store is None:
                    return False
                return binding_store.entry_at_or_under(host_id, path)

            # ``is_entry`` hits the store synchronously (``entry_at_or_under``);
            # run the whole call off-thread so it never blocks this async route.
            worktree_target = await asyncio.to_thread(cleanup_worktree, conv, is_entry=is_entry)
            if worktree_target is not None:
                from omnigent.server.routes._host_worktree import WORKTREE_ROOT_LABEL_KEY

                # cleanup_worktree returns a path only with a host and a branch.
                await delete_lease.run(
                    _remove_session_worktree_best_effort(
                        host_id=cast(str, conv.host_id),
                        worktree_path=worktree_target,
                        branch=cast(str, conv.git_branch),
                        delete_branch=True,
                        host_registry=getattr(state, "host_registry", None),
                        reason="session-delete",
                        host_store=getattr(state, "host_store", None),
                        expected_root_fingerprint=conv.labels.get(WORKTREE_ROOT_LABEL_KEY),
                        conversation_store=conversation_store,
                        exclude_conversation_id=conv.id,
                        fail_if_unavailable=True,
                    )
                )

        async def finish_delete() -> None:
            owners = await _collect_descendant_conversation_ids_paged(
                conversation_store, session_id
            )
            discussion_blob_keys: set[str] = set()
            try:
                if retention_guard is not None:
                    deleted = await conversation_store.delete_conversation(
                        session_id, retention_guard=retention_guard
                    )
                elif (
                    "deleted_blob_keys_out"
                    in inspect.signature(conversation_store.delete_conversation).parameters
                ):
                    deleted = await conversation_store.delete_conversation(
                        session_id,
                        deleted_blob_keys_out=discussion_blob_keys,
                    )
                else:
                    deleted = await conversation_store.delete_conversation(session_id)
            except Exception:  # The store commits the conversation before cleaning metadata.
                if await asyncio.to_thread(conversation_store.get_conversation, session_id):
                    raise
                _logger.exception(
                    "Session %s deleted with incomplete metadata cleanup", session_id
                )
                deleted = True
            if not deleted:
                raise _session_not_found()
            _interrupt_fenced_sessions.discard(session_id)
            _intentional_stop_sessions.pop(session_id, None)
            disarm_native_subagent_watchdogs(session_id)
            # A relay still inside an offline runner's reconnect grace must not
            # fail the deleted turns when that grace expires.
            _cancel_runner_relays([session_id, *owners])
            for deleted_id in (session_id, *owners):
                forget_live_status(deleted_id)
            if file_store is not None and artifact_store is not None:
                if retention_guard is not None:
                    # File rows were already removed atomically inside delete_conversation;
                    # serialize orphan blob cleanup with ColdArchive.restore_tree.
                    blob_keys = sorted(retention_guard.deleted_blob_keys)
                    lock_factory = retention_guard.io_lock_factory
                    if blob_keys:

                        def _cleanup_orphaned_blobs() -> None:
                            ctx = (
                                lock_factory()
                                if lock_factory is not None
                                else contextlib.nullcontext()
                            )
                            with ctx:
                                for blob_key in blob_keys:
                                    try:
                                        if not file_store.is_blob_key_orphaned(blob_key):
                                            continue
                                        artifact_store.delete(blob_key)
                                    except Exception as exc:
                                        _logger.warning(
                                            "Failed to clean cold-archived blob %s for %s: %s",
                                            blob_key,
                                            session_id,
                                            type(exc).__name__,
                                        )

                        await asyncio.to_thread(_cleanup_orphaned_blobs)
                else:
                    await _delete_session_tree_files(
                        file_store, artifact_store, session_id, owners
                    )
            if artifact_store is not None and discussion_blob_keys:
                for bkey in sorted(discussion_blob_keys):
                    try:
                        await asyncio.to_thread(artifact_store.delete, bkey)
                    except Exception as exc:
                        _logger.warning(
                            "Failed to clean discussion artifact blob %s for %s: %s",
                            bkey,
                            session_id,
                            type(exc).__name__,
                        )
            # The session is gone, so is its launch-progress state. Failed
            # launches are retained in the cache for reload visibility while
            # the session exists; without this eviction every deleted
            # failed-launch session would leak one entry for the process
            # lifetime.
            _session_sandbox_status_cache.pop(session_id, None)
            # Same for MCP startup state: failed/cancelled maps are retained
            # for reload visibility while the session exists, so a session
            # whose MCP startup never settled clean would leak its entry.
            _session_mcp_startup_cache.pop(session_id, None)
            # Same for the extension-pushed model catalog: kept across reloads
            # while the session exists (the extension only pushes on start), so a
            # deleted session would otherwise leak its entry for the process life.
            _pushed_model_options_cache.pop(session_id, None)
            # The durable todo snapshot is deleted with the conversation, so its
            # process-local fast path must go too.
            # Background detail and the last live status are also retained across
            # reloads while a session exists. Deletion makes those entries dead.
            _session_background_task_count_cache.pop(session_id, None)
            _session_background_tasks_cache.pop(session_id, None)
            _session_status_cache.pop(session_id, None)
            # Drop the deleted session's per-user read-state from every user's
            # caches so they don't accumulate orphan entries for the process
            # lifetime.
            _prune_session_read_state(session_id)
            # Same for the tracker's entry — a deleted session's launch can
            # never be rendezvoused again (access checks 404 first), so a
            # retained failure is dead weight. ``finish`` also settles a
            # still-in-flight entry, releasing any parked message POST into
            # its session re-read (which now correctly 404s); the background
            # task's later ``fail`` on the popped entry is a no-op.
            managed_launches_for_delete = getattr(state, "managed_launches", None)
            if managed_launches_for_delete is not None:
                managed_launches_for_delete.finish(session_id)
            # Managed-host cleanup: terminate a server-provisioned sandbox and
            # delete its host row (revoking its token) once no other session, such
            # as a /clear continuation, uses it. Best-effort: the provider's
            # lifetime cap reaps stragglers. Laptop hosts are never touched.
            host_store_for_managed = getattr(state, "host_store", None)
            if conv.host_id is not None and host_store_for_managed is not None:
                from omnigent.server.managed_hosts import release_session_managed_host

                await release_session_managed_host(
                    conv.host_id,
                    host_store_for_managed,
                    getattr(state, "sandbox_config", None),
                    capture_logs=capture_logs,
                )
            try:
                import time as _time

                _srv_id = _get_installation_id()
                _anon_d = _tel_anon_user_id(user_id, _srv_id)
                _usage = conv.session_usage or {}
                _duration: float | None = None
                with contextlib.suppress(Exception):
                    _duration = _time.time() - conv.created_at
                _tel_emit(
                    _TelSessionDeletedEvent(
                        session_id=session_id,
                        installation_id=_srv_id,
                        anon_user_id=_anon_d,
                        duration_seconds=_duration,
                        input_tokens=_usage.get("input_tokens"),
                        output_tokens=_usage.get("output_tokens"),
                        total_cost_usd=_usage.get("total_cost_usd"),
                    )
                )
            except Exception:
                pass

        await delete_lease.run(finish_delete())
        await delete_lease.release()
        return ConversationDeleted(id=session_id)

    async def session_tree_idle(session_ids: list[str]) -> bool:
        """Use the route's status and background-shell readings before retention."""
        conversations = await asyncio.to_thread(conversation_store.get_conversations, session_ids)
        return len(conversations) == len(session_ids) and all(
            _session_status_from_cache(session_id, conv.live_status) == "idle"
            and _session_background_task_count_cache.get(session_id, 0) == 0
            for session_id, conv in conversations.items()
        )

    if app_state is not None:
        app_state.delete_session_authorized = partial(_delete_session_authorized, state=app_state)
        app_state.session_tree_idle = session_tree_idle

    router.include_router(event_router)
    return peer
