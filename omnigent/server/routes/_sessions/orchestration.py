"""Higher-layer orchestration helpers for the sessions routes (call-depth 2+).

Flows that compose the lower-layer ``.helpers`` primitives: runner relay,
session-event dispatch, native-terminal launch, MCP tool calls, fork/switch.
Imports state/constants from ``.common`` and primitives from ``.helpers``;
imported by the router in ``sessions.py``."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import math
import re
import secrets
import time
import uuid
import weakref
from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Literal, TypedDict, cast

import httpx
from fastapi import (
    HTTPException,
    Request,
)
from fastapi.responses import Response
from pydantic import ValidationError
from starlette.datastructures import State

from omnigent.cli_invocation import cli_invocation
from omnigent.db.utils import (
    generate_agent_id,
    generate_task_id,
    now_epoch,
    rollback_shared_reads,
    shared_read_scope,
)
from omnigent.db.workspace_cache import WorkspaceScopedCache, WorkspaceScopedSet
from omnigent.debug_logging import debug_event, runner_log_scope
from omnigent.entities import (
    Agent,
    CommentsFingerprint,
    Conversation,
    ConversationItem,
    ErrorData,
    MessageData,
    NewConversationItem,
    Project,
    ResourceEventData,
    SlashCommandData,
    TerminalCommandData,
)
from omnigent.entities.conversation import (
    FunctionCallData,
    FunctionCallOutputData,
    parse_item_data,
)
from omnigent.entities.permission import SessionPermission
from omnigent.entities.subagent_terminal import TurnIdentity
from omnigent.errors import ElicitationDeclinedError, ErrorCode, OmnigentError, WrongReplicaError
from omnigent.harness_availability import (
    HARNESS_BINARY_MISSING,
    HARNESS_CLI_UNRESPONSIVE,
    HARNESS_NEEDS_AUTH,
    HARNESS_TMUX_UNAVAILABLE,
    HARNESS_VERSION_TOO_LOW,
)
from omnigent.harnesses.claude_native import PEER_MESSAGE_WAKE_KIND, PEER_MESSAGE_WAKE_TEXT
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
from omnigent.llms.context_window import resolve_effective_context_window
from omnigent.mcp_selection import mcp_selection_revision, selected_mcp_spec
from omnigent.models.model_metadata import concrete_reported_model
from omnigent.native.failure_telemetry import (
    FailureContext,
    normalize_failure_context,
    provider_error_context_from_text,
)
from omnigent.native.input_diagnostics import (
    input_attributes,
    log_input_event,
    with_input_attributes,
)
from omnigent.native.native_coding_agents import (
    native_coding_agent_for_agent_name,
    native_coding_agent_for_harness,
    native_coding_agent_for_wrapper_label,
)
from omnigent.onboarding.provider_config import harness_owns_its_credential
from omnigent.policies.types import (
    ElicitationRequest,
    EvaluationContext,
    PolicyResult,
)
from omnigent.provider_usage_limits import (
    parse_provider_usage_limits_snapshot_json,
    pi_provider_usage_limits_from_headers,
    validate_provider_usage_limits_snapshot,
)
from omnigent.runner.launch_failure import RUNNER_PROCESS_CRASH
from omnigent.runner.mcp_execution_registry import (
    MCP_OPERATION_ID_PARAM,
    RUNNER_MCP_EXECUTION_DETACHED_CODE,
    RUNNER_MCP_EXECUTION_DETACHED_MESSAGE,
)
from omnigent.runner.routing import RunnerRouter, routing_host_id
from omnigent.runner.session_init_protocol import build_runner_session_init_payload
from omnigent.runner.subagent_routing import (
    ROUTING_DECISION_LABEL_KEY,
    auto_harness_session,
    harness_family,
    subagent_routing_enabled,
)
from omnigent.runner.transports.ws_tunnel.registry import TunnelRegistry, TunnelRequestNotSent
from omnigent.runtime import (
    disconnect_outcome,
    get_policy_store,
    inflight_text,
    pending_elicitations,
    pending_inputs,
    turn_activity,
)
from omnigent.runtime.agent_cache import AgentCache
from omnigent.runtime.policies.approval import (
    build_elicitation_request_event,
    resolve_ask_timeout,
)
from omnigent.runtime.policies.builder import (
    _sum_subtree_usage,
    ancestor_ids_from_tree,
    load_session_tree,
    load_session_usage,
    load_session_usage_and_tree,
)
from omnigent.runtime.policies.engine import PolicyEngine
from omnigent.runtime.workflow import _find_spec_by_name
from omnigent.scheduled_context import scheduled_run_scope
from omnigent.sdk_permission_modes import (
    CODEX_SDK_APPROVAL_MODE_LABEL_KEY,
    CODEX_SDK_APPROVAL_MODES,
)
from omnigent.server import session_live_state, shell_notes, shutdown_state
from omnigent.server._elicitation_registry import (
    _harness_elicitation_owners,
    _harness_elicitation_registry,
    _harness_elicitation_timeouts,
    _harness_parked_elicitations,
    _harness_pre_resolved_elicitations,
    _HarnessElicitationTimeoutSnapshot,
    _ParkedHarnessElicitation,
    _PreResolvedHarnessElicitation,
)
from omnigent.server.auth import (
    LEVEL_EDIT,
    LEVEL_READ,
    RESERVED_USER_LOCAL,
    RESERVED_USER_PUBLIC,
    local_single_user_enabled,
)
from omnigent.server.background_session_titles import (
    BackgroundSessionTitleCoordinator,
    background_session_titles_enabled,
    prepare_background_session_title,
)
from omnigent.server.bundles import (
    agent_for_user,
    bundle_location,
    uploaded_agent_for,
    validate_agent_bundle,
)
from omnigent.server.child_keep_warm import (
    ARCHIVE_REASON_LABEL,
    keep_warm_family_for_harness,
    keep_warm_status_from_labels,
    pi_cache_label,
    warm_state_for_labels,
    warm_state_reason_for_harness,
)
from omnigent.server.creation_logging import creation_metadata, creation_stage, session_created
from omnigent.server.failed_status_diagnostics import failed_status_intake_attributes
from omnigent.server.feature_flags import FeatureFlags
from omnigent.server.handover_notes import annotate_handover_note
from omnigent.server.host_registry import HostConnection, HostRegistry, RunnerExitReports
from omnigent.server.instruction_layers import session_instructions_text
from omnigent.server.managed_hosts import (
    MANAGED_REPO_LABEL_KEY,
    REQUESTED_HOST_ID_LABEL_KEY,
    ManagedHostLaunch,
    ManagedLaunchTracker,
    ManagedSandboxDeployment,
    RepoWorkspace,
    host_resume_supported,
    host_sandbox_is_running,
    parse_repo_workspace,
    read_managed_repo_workspaces,
    stop_archived_session_sandbox,
)
from omnigent.server.permissions import check_session_access
from omnigent.server.project_placement import project_owning_workspace, same_canonical_path
from omnigent.server.routes._auth_helpers import (
    SessionAccess,
    require_access_and_level_sync,
)
from omnigent.server.routes._auth_helpers import (
    attribution_user as _attribution_user,
)
from omnigent.server.routes._auth_helpers import (
    require_access as _require_access,
)
from omnigent.server.routes._errors import agent_removed as _agent_removed
from omnigent.server.routes._errors import session_not_found as _session_not_found
from omnigent.server.routes._session_create_validation import (
    _authorize_host_for_workspace,
    validate_session_agent,
    validate_session_model_metadata,
)

# Shared constants, state, and small dataclasses live in the _sessions.common
# leaf module; import them here so this module and its re-exporters see the same
# objects. The mutable caches are shared by reference across the package.
# Runtime bindings that tests patch on the historical ``sessions`` facade are
# imported from common as facade-delegating proxies. They stay out of common's
# ``__all__`` and the facade's explicit re-exports, preserving its real runtime
# bindings so a facade-level monkeypatch is honoured in this module too.
from omnigent.server.routes._sessions.common import (  # noqa: F401
    _APPROVAL_TIMEOUT_SNAPSHOT_TTL_S,
    _CLAUDE_NATIVE_MESSAGE_TIMEOUT_S,
    _CLAUDE_NATIVE_MODEL,
    _CLAUDE_NATIVE_UI_LABEL_KEY,
    _CLAUDE_NATIVE_UI_LABEL_VALUE,
    _CLAUDE_NATIVE_WRAPPER_LABEL_KEY,
    _CLAUDE_NATIVE_WRAPPER_LABEL_VALUE,
    _CODEX_NATIVE_MODEL,
    _CURSOR_NATIVE_WRAPPER_LABEL_VALUE,
    _EXTERNAL_SESSION_STATUS_TYPE,
    _FENCE_EXEMPT_EVENT_TYPES,
    _GOAL_STATE_LABEL_KEY,
    _LABEL_VALUE_MAX_LEN,
    _LAST_AUTO_COMPACT_TOKEN_LIMIT_LABEL_KEY,
    _LAST_CACHE_LABEL_KEY,
    _LAST_CONTEXT_TOKENS_LABEL_KEY,
    _LAST_CONTEXT_WINDOW_LABEL_KEY,
    _LAST_PROVIDER_USAGE_LIMITS_LABEL_KEY,
    _MANAGED_RESUMABLE_TUNNEL_STALE_S,
    _MODEL_OPTIONS_ENDPOINT_BY_WRAPPER,
    _MODEL_TOKEN_KEYS,
    _PI_NATIVE_WRAPPER_LABEL_VALUE,
    _RUNNER_FORWARD_TIMEOUT,
    _RUNNER_RELAY_READY_TIMEOUT_S,
    _RUNNER_SESSION_INIT_TIMEOUT_S,
    _RUNNING_SINCE_LABEL_KEY,
    _SUBAGENT_ACTIVITY_UNVERIFIED_LABEL_KEY,
    _SUBAGENT_FORWARD_RECONNECT_WAIT_S,
    _TERMINAL_RESPONSE_EVENT_TYPES,
    _TURN_ACTOR_LABEL,
    PI_SETTINGS_DEFERRED_LABEL,
    _acp_effort_options_cache,
    _deferred_elicitation_clear_tasks,
    _detached_elicitation_tasks,
    _input_admission_deadline,
    _intentional_runner_stop_locks,
    _intentional_stop_sessions,
    _interrupt_fenced_sessions,
    _llm_response_denied_turns,
    _logger,
    _managed_launch_tasks,
    _MirroredToolCall,
    _model_catalog_scope,
    _model_options_cache,
    _model_options_inflight,
    _model_options_stale,
    _native_mirror_locks,
    _native_popup_forward_tasks,
    _pending_policy_ask_writes,
    _PendingPolicyAskWrites,
    _policy_evaluation_locks,
    _pushed_model_options_cache,
    _recent_mirrored_tool_calls,
    _RelayHandle,
    _RelayStatusSnapshot,
    _runner_relay_tasks,
    _runner_status_probe_backoff,
    _runner_status_probe_inflight,
    _RunnerStatusProbeBackoff,
    _session_active_response_cache,
    _session_background_agents_cache,
    _session_background_task_count_cache,
    _session_background_tasks_cache,
    _session_blocked_on_cache,
    _session_mcp_startup_cache,
    _session_running_since_cache,
    _session_sandbox_status_cache,
    _session_status_cache,
    _session_terminal_pending_cache,
    _unbound_managed_launch_tasks,
    get_caps,
    get_server_runner_router,
    session_stream,
    set_server_runner_router,
)
from omnigent.server.routes._sessions.context_readings import (
    context_reading_from_labels,
    persist_context_reading,
)

# Lower-layer helpers (SSE builders, publishers, persistence, runner-forward
# primitives) live in _sessions.helpers.
from omnigent.server.routes._sessions.helpers import (
    _USAGE_HOUR_TOKEN_KEYS,
    Placement,
    SessionLiveness,
    _antigravity_subagent_labels_from_body,
    _antigravity_subagent_title,
    _await_settled_managed_launch,
    _blocked_on_for,
    _build_new_item,
    _build_policy_engine_from_spec,
    _cached_codex_sdk_model_options,
    _can_wake_for_card_answer,
    _canonical_worktree_path,
    _child_session_summary_from_conversation,
    _child_summary_identity,
    _codex_side_chat_resume_capability,
    _codex_subagent_labels_from_body,
    _coerce_cumulative_field,
    _collect_descendant_conversation_ids,
    _consume_pre_resolved_harness_elicitation,
    _create_and_publish_antigravity_child,
    _create_and_publish_codex_child,
    _create_and_publish_devin_child,
    _create_session_worktree,
    _cumulative_tokens_by_model,
    _delete_stored_session_bundle_after_failure,
    _derive_terminal_launch_args_from_spec,
    _devin_subagent_labels_from_body,
    _drop_claude_launch_args_from_another_host,
    _effective_placement,
    _emit_server_routing_decision,
    _error_item_from_sse,
    _extract_claude_native_runner_failure,
    _extract_persistent_item_from_sse,
    _extract_user_text_for_routing,
    _extract_user_text_from_event,
    _find_codex_native_subagent_child,
    _find_devin_native_subagent_child,
    _find_subagent_child_by_title,
    _flush_relay_text,
    _forward_approval_to_runner,
    _forward_session_change_to_runner,
    _get_runner_client,
    _had_recorded_usage,
    _handle_advise_models_mcp,
    _HostRunnerStopAttempt,
    _inherited_parent_permission_launch_args,
    _inherited_placement,
    _invalidate_runner_backed_snapshot_state,
    _is_codex_native_subagent,
    _is_kiro_native_session,
    _is_native_interrupt_record,
    _last_task_error_from_labels,
    _last_task_error_runner_id_from_labels,
    _latest_assistant_text_from_store,
    _latest_message_preview,
    _launch_runner_on_host,
    _live_settings_change,
    _load_agent_spec_for_session,
    _load_model_options,
    _load_model_options_from_host,
    _mcp_error_response,
    _mcp_input_required_response,
    _mcp_ok_response,
    _merge_pending_file_blocks,
    _message_text,
    _model_usage_bucket,
    _native_coding_agent_for_session,
    _native_runner_response_events,
    _native_subagent_wrapper_labels_from_spec,
    _native_terminal_ensure_transport_error,
    _native_terminal_failure_from_runner_response,
    _native_terminal_name_for_harness,
    _NativeTerminalEnsureOutcome,
    _note_running_edge,
    _optional_error_text,
    _owner_from_grants,
    _parse_background_tasks,
    _parse_external_conversation_item,
    _parse_token_buckets,
    _parse_tokens_by_model,
    _pending_elicitation_snapshot_for_session,
    _permission_level_from_grants,
    _persist_native_policy_notice,
    _persist_session_for_uploaded_agent,
    _persist_session_status_error_labels,
    _persist_stored_session_bundle,
    _place_project_session,
    _policy_notice_from_ensure_response,
    _poll_request_disconnect,
    _priced_cost_for_display,
    _provision_managed_sandbox,
    _prune_pre_resolved_harness_elicitations,
    _publish_child_status_to_parent,
    _publish_elicitation_request_to_ancestors,
    _publish_elicitation_resolved,
    _publish_elicitation_resolved_to_ancestors,
    _publish_error_event,
    _publish_external_conversation_item,
    _publish_input_consumed,
    _publish_model_options,
    _publish_sandbox_status,
    _publish_status,
    _publish_terminal_pending,
    _query_host_runner_status,
    _read_state_entry,
    _record_daily_cost,
    _record_native_hours,
    _record_usage_hours,
    _recorded_token_total,
    _reject_reserved_cost_control_label_seed,
    _reject_server_reserved_label_seed,
    _relay_persist,
    _relay_persist_error_once,
    _remove_session_worktree_best_effort,
    _repl_terminal_ui_labels,
    _require_declared_subagent,
    _require_external_status_forward,
    _resolve_harness,
    _resolve_harness_async,
    _resolve_llm_model,
    _resolve_subagent_spec,
    _resource_event_item_from_sse,
    _routing_decision_item_from_sse,
    _runner_supports_side_chat_settings,
    _RunnerForwardResult,
    _same_parked_question,
    _seed_missing_title_from_user_message,
    _session_background_activity_count,
    _session_status_from_cache,
    _session_status_with_child_rollup,
    _SessionEventDispatchResult,
    _signal_terminal_resolved_harness_elicitation,
    _spec_harness,
    _stable_id_reuse_is_exact_retry,
    _stamp_antigravity_permission_tier,
    _stop_session_via_runner,
    _strip_succession_operation_labels,
    _usage_by_model_for_display,
    _validate_session_workspace,
    _validate_terminal_launch_args,
    _validated_cost_control_mode_override,
    _validated_harness_override,
    _validated_harness_override_executor_type,
    _validated_spec_smart_routing_harness,
    _validated_subagent_routing_override,
    _wait_for_managed_runner_tunnel,
    _wait_for_runner_client,
    cost_display_hidden,
    effective_host_id,
    reconcile_orphaned_running_status,
)
from omnigent.server.routes._workspace_validation import validate_workspace
from omnigent.server.runner_session_init import (
    RunnerSessionInitializer,
    runner_archive_states_for_conversation,
)
from omnigent.server.sandbox_profile_launch import (
    default_profile_for_unrecorded_host,
    prepare_profile,
    record_profile,
    saved_profile,
)
from omnigent.server.schemas import (
    AcpSessionSettingsReadback,
    AgentCost,
    BackgroundTaskInfo,
    ChildSessionSummary,
    CreatedSessionResponse,
    ElicitationRequestEvent,
    ElicitationRequestParams,
    ElicitationResult,
    ErrorDetail,
    NativeModelOption,
    NativeUsageBaseline,
    PiSessionSettingsReadback,
    SessionCreateInput,
    SessionCreateMetadata,
    SessionEventInput,
    SessionFamily,
    SessionListItem,
    SessionModelEvent,
    SessionPullRequestSummary,
    SessionResponse,
    SessionSearchMatch,
    SessionStatusEvent,
    SessionUsageEvent,
)
from omnigent.server.session_mcp_selection import (
    mcp_selection_for,
    session_mcp_services,
    worker_sandbox,
)
from omnigent.server.startup_inputs import (
    STARTUP_LABEL,
    StartupInputContext,
    restore_pending_inputs,
    wake_startup_worker,
)
from omnigent.server.subagent_activity import (
    claude_subagent_completion_markers,
    record_claude_subagent_return,
    record_subagent_activity,
)
from omnigent.server.subagent_retry_admission import (
    active_final_dispatch,
    active_retry_dispatch,
    claim_retry_forward,
    native_retry_marker,
)
from omnigent.server.user_preferences_store import read_worktree_path_template
from omnigent.session_default_modes import (
    SPEED_TIER_LABEL_KEY,
    apply_mode,
    mode_values,
    valid_mode,
    valid_speed_tier,
)
from omnigent.session_event_batch import MAX_SESSION_EVENT_REQUEST_BYTES
from omnigent.session_recovery import is_native_recovery_echo
from omnigent.spec.types import (
    AgentSpec,
    Phase,
    PolicyAction,
)
from omnigent.startup_protocol import StartupAttemptRef
from omnigent.stores import AgentStore, ConversationStore
from omnigent.stores.artifact_store import ArtifactStore
from omnigent.stores.conversation_store import (
    ARCHIVE_STOP_WHEN_IDLE_LABEL_KEY,
    CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY,
    CREATED_BY_SESSION_LABEL_KEY,
    MUTED_LABEL_KEY,
    PENDING_INPUT_RESPONSE_ID,
    PINNED_LABEL_KEY,
    RUNNER_LIVENESS_TTL_S,
    SCHEDULED_TASK_LAUNCH_LABEL_KEY,
    SIDE_CHAT_LABEL_KEY,
    SIDE_CHAT_SOURCE_LABEL_KEY,
    ConversationNotFoundError,
    NameAlreadyExistsError,
    NativeRecoveryItemSkipped,
    NativeReplayConflictError,
    SessionActivity,
    SpawnTreeUsage,
    drop_server_secret_labels,
    muted_label_key,
    pinned_label_key,
    runner_seen_is_fresh,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store import FileStore
from omnigent.stores.host_store import Host, HostStore, host_is_live
from omnigent.stores.peer_message_store import PeerMessageStore
from omnigent.stores.permission_store import PermissionStore
from omnigent.stores.project_store import ProjectStore
from omnigent.stores.sandbox_profile_store import PROFILE_LABEL_PREFIX, public_profile
from omnigent.stores.usage_hours_store import TokenGrowth
from omnigent.telemetry import emit as _tel_emit
from omnigent.telemetry.anon import anon_user_id as _tel_anon_user_id
from omnigent.telemetry.anon import current_anon_user_id as _tel_current_anon
from omnigent.telemetry.events import NativeSessionUsageEvent as _TelNativeSessionUsageEvent
from omnigent.telemetry.events import SessionCreatedEvent as _TelSessionCreatedEvent
from omnigent.telemetry.events import TurnEndEvent as _TelTurnEndEvent
from omnigent.telemetry.installation_id import get_installation_id as _get_installation_id
from omnigent.telemetry.surface import CLIENT_SURFACE_LABEL_KEY, resolve_session_surface
from omnigent.util.session_lifecycle import (
    CLOSED_LABEL_KEY,
    CLOSED_LABEL_VALUE,
    is_session_closed,
    labels_with_closed_status,
    title_without_closed_marker,
)
from omnigent.util.tmux_compat import MIN_TMUX_VERSION_HINT

if TYPE_CHECKING:
    from omnigent.entities.workflow import Workflow
    from omnigent.server.host_session_recovery import HostSessionRecoverer


def _harness_elicitation_request_fingerprint(params: ElicitationRequestParams) -> str:
    """
    Digest one elicitation's request params for tombstone matching.

    Harness elicitation ids can recur for DIFFERENT questions (e.g. the
    codex id derives from a JSON-RPC request id that a later request may
    reuse), so a verdict tombstone written against a possibly-zombie
    waiter carries this digest and a re-park adopts it only for the same
    logical question.

    :param params: The elicitation's request params.
    :returns: A sha256 hex digest of the canonicalized params, e.g.
        ``"9f86d081..."``.
    """
    canonical = json.dumps(
        params.model_dump(mode="json", exclude={"triage"}),
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class HarnessTimeoutPolicy:
    """
    Opt-in timeout behaviour for one harness elicitation wait.

    :param timeout_s: Wait budget in seconds for the first park, e.g.
        ``3000.0``.
    :param stop: Async callback enacted at the deadline. It returns the
        verdict to hand back, or ``None`` when the stop could not be
        delivered (the native timeout path then applies). ``None`` keeps
        the harness's native action at the deadline.
    """

    timeout_s: float
    stop: Callable[[], Awaitable[ElicitationResult | None]] | None = None


def _prune_harness_elicitation_timeouts(now: float | None = None) -> None:
    """
    Drop timeout snapshots older than their retention window.

    :param now: Optional wall-clock timestamp from ``time.time()``,
        e.g. ``1710000000.0``. ``None`` reads the current time.
    :returns: None.
    """
    if not _harness_elicitation_timeouts:
        return
    now = time.time() if now is None else now
    stale = [
        elicitation_id
        for elicitation_id, snapshot in _harness_elicitation_timeouts.items()
        if now - snapshot.created_at > _APPROVAL_TIMEOUT_SNAPSHOT_TTL_S
    ]
    for elicitation_id in stale:
        _harness_elicitation_timeouts.pop(elicitation_id, None)


def _harness_timeout_snapshot(
    elicitation_id: str,
    request_fingerprint: str,
    policy: HarnessTimeoutPolicy,
) -> _HarnessElicitationTimeoutSnapshot:
    """
    Return the first-park timeout snapshot, taking one if needed.

    A re-POST of the same id with the same request fingerprint keeps the
    original deadline and stop callback, so neither a later settings
    change nor a retry's fresh policy can alter a prompt already
    waiting. A different fingerprint is a different question and starts
    fresh.

    :param elicitation_id: Harness elicitation id, e.g.
        ``"elicit_claude_abc123"``.
    :param request_fingerprint: Digest of the request params, e.g. a
        sha256 hex string.
    :param policy: The caller's current timeout policy.
    :returns: The snapshot governing this wait.
    """
    _prune_harness_elicitation_timeouts()
    existing = _harness_elicitation_timeouts.get(elicitation_id)
    if existing is not None and existing.request_fingerprint == request_fingerprint:
        return existing
    now = time.time()
    snapshot = _HarnessElicitationTimeoutSnapshot(
        request_fingerprint=request_fingerprint,
        deadline=now + max(0.0, policy.timeout_s),
        stop_enabled=policy.stop is not None,
        stop=policy.stop,
        created_at=now,
    )
    _harness_elicitation_timeouts[elicitation_id] = snapshot
    return snapshot


def _drop_harness_elicitation_timeout(elicitation_id: str) -> None:
    """Drop one settled wait's timeout snapshot, keeping a re-park's own."""
    _harness_elicitation_timeouts.pop(elicitation_id, None)


def _mark_harness_elicitation_timed_out(
    session_id: str,
    elicitation_id: str,
    request_fingerprint: str,
) -> None:
    """
    Write the placeholder that refuses answers from now on.

    Written synchronously before the stop callback awaits, so a web
    verdict racing the stop cannot resolve a prompt the server already
    decided to end. The verdict replaces this record once the stop
    lands; a failed stop clears it again.
    """
    _prune_pre_resolved_harness_elicitations()
    _harness_pre_resolved_elicitations[elicitation_id] = _PreResolvedHarnessElicitation(
        session_id=session_id,
        created_at=time.time(),
        request_fingerprint=request_fingerprint,
        timed_out=True,
    )


def _write_timed_out_harness_elicitation(
    session_id: str,
    elicitation_id: str,
    request_fingerprint: str,
    result: ElicitationResult,
) -> None:
    """Keep the stop verdict for replay by a hook / forwarder retry."""
    _prune_pre_resolved_harness_elicitations()
    _harness_pre_resolved_elicitations[elicitation_id] = _PreResolvedHarnessElicitation(
        session_id=session_id,
        created_at=time.time(),
        result=result,
        request_fingerprint=request_fingerprint,
        timed_out=True,
    )


def _clear_timed_out_harness_elicitation(session_id: str, elicitation_id: str) -> None:
    """Remove our own placeholder after a stop that could not be delivered."""
    existing = _harness_pre_resolved_elicitations.get(elicitation_id)
    if existing is not None and existing.timed_out and existing.session_id == session_id:
        _harness_pre_resolved_elicitations.pop(elicitation_id, None)


#: Error code + line for the persisted "the deadline stopped the turn" notice.
_APPROVAL_TIMED_OUT_CODE = "approval_timed_out"
_APPROVAL_TIMED_OUT_MESSAGE = "Timed out · turn stopped"


def _launch_args_set_permission(args: list[str] | None, harness: str | None) -> bool:
    """Whether launch args explicitly choose a harness's permission stance."""
    args = args or []
    if harness in {"codex", "codex-native"}:
        from omnigent.harnesses.codex_native.launch_args import codex_launch_args_set_permission

        try:
            return codex_launch_args_set_permission(args)
        except ValueError:
            # Unparseable Codex args (e.g. a bad ``--profile``): leave them alone
            # and let the launch report them rather than layering a default on top.
            return True
    if harness in {"claude-native", "claude-sdk"}:
        return any(
            arg.split("=", 1)[0]
            in {
                "--permission-mode",
                "--dangerously-skip-permissions",
                "--allow-dangerously-skip-permissions",
            }
            for arg in args
        )
    return False


async def _persist_approval_timeout_notice(
    session_id: str,
    elicitation_id: str,
    conversation_store: ConversationStore | None,
) -> None:
    """
    Persist + publish the one-line notice replacing a timed-out card.

    The id derives from the elicitation so a replay of the same stop
    cannot append a second notice. A deduplicated append is not
    re-published — the live item is already on the stream.

    :param session_id: Session/conversation identifier.
    :param elicitation_id: Elicitation whose card the notice replaces.
    :param conversation_store: Store for the durable append, or ``None``
        to skip (the resolved event still tells clients to drop the card).
    """
    if conversation_store is None:
        return
    notice_key = f"{_APPROVAL_TIMED_OUT_CODE}:{elicitation_id}"
    stable_id = hashlib.sha256(notice_key.encode()).hexdigest()[:32]
    item = NewConversationItem(
        type="error",
        response_id=generate_task_id(),
        data=ErrorData(
            source="harness",
            code=_APPROVAL_TIMED_OUT_CODE,
            message=_APPROVAL_TIMED_OUT_MESSAGE,
            level="info",
        ),
        stable_id=stable_id,
    )
    try:
        persisted = await asyncio.to_thread(
            conversation_store.append,
            session_id,
            [item],
        )
    except Exception:  # noqa: BLE001
        _logger.warning(
            "Failed to persist approval-timeout notice for session %s",
            session_id,
            exc_info=True,
            extra={"session_id": session_id},
        )
        return
    if persisted and not persisted[0].deduplicated:
        _publish_external_conversation_item(session_id, persisted[0])


def _delivery_reference(text: str) -> str | None:
    """
    Extract the ``#<id>`` correlation token from a system delivery message.

    :param text: The ``[System: …]`` message, e.g. ``"[System: answers
        to your question card #q1a2b3c]"``.
    :returns: The token including ``#``, e.g. ``"#q1a2b3c"``, or ``None``.
    """
    match = re.search(r"#([A-Za-z0-9]+)", text)
    return f"#{match.group(1)}" if match is not None else None


async def _persist_answer_delivery_notice(
    session_id: str,
    text: str,
    conversation_store: ConversationStore,
    *,
    status: Literal["waiting", "delivered", "expired", "undelivered", "delivery_uncertain"],
) -> None:
    """
    Persist + publish one deduplicated delivery status for a card answer.

    Uses the same stable-id dedupe as
    :func:`_persist_approval_timeout_notice` so repeated retry windows
    cannot append the same status twice.

    :param session_id: Session/conversation identifier.
    :param text: The ``[System: …]`` message, used for correlation.
    :param conversation_store: Store for the durable append.
    :param status: Delivery progress or the final outcome.
    """
    reference = _delivery_reference(text)
    subject = f"Answer to {reference}" if reference is not None else "An answer"
    code = f"answer_{status}"
    message = {
        "waiting": f"{subject} was saved and is waiting for the agent; retrying.",
        "delivered": f"{subject} reached the agent.",
        "expired": (
            f"{subject} expired before reaching the agent; approval must be requested again."
        ),
        "undelivered": f"{subject} could not be delivered; re-ask.",
        "delivery_uncertain": f"{subject} may have arrived. Check the terminal before resending.",
    }[status]
    item = NewConversationItem(
        type="error",
        response_id=generate_task_id(),
        data=ErrorData(
            source="harness",
            code=code,
            message=message,
            level="info",
        ),
        stable_id=_answer_delivery_notice_id(text, status),
    )
    try:
        persisted = await asyncio.to_thread(
            conversation_store.append,
            session_id,
            [item],
        )
    except Exception:  # noqa: BLE001
        _logger.warning(
            "Failed to persist answer-delivery notice for session %s",
            session_id,
            exc_info=True,
            extra={"session_id": session_id},
        )
        return
    if persisted and not persisted[0].deduplicated:
        _publish_external_conversation_item(session_id, persisted[0])


def _answer_delivery_notice_id(text: str, status: str) -> str:
    notice_key = f"answer_{status}:{_delivery_reference(text) or text}"
    return hashlib.sha256(notice_key.encode()).hexdigest()[:32]


#: Backoff schedule for a verdict that could not be delivered.
_DELIVER_RETRY_BACKOFFS_S: tuple[float, ...] = (2.0, 5.0, 15.0, 30.0, 60.0)
#: Steady interval once the schedule above is exhausted.
_DELIVER_RETRY_INTERVAL_S = 120.0
#: Hard ceiling on the whole retry window.
_DELIVER_RETRY_MAX_S = 1800.0


class _NativeForwardReplyLost(HTTPException):
    """The runner's response was lost, so the paste outcome still needs proof."""


class NativeForwardRejected(HTTPException):
    """The native runner did not take the input."""


class _NativeDeliveryUncertain(RuntimeError):
    """The runner may still deliver this input, so it must not be replayed."""


class _NativePeerBuffered(HTTPException):
    """A claim-capable runner holds this peer message until its terminal can take it."""


class SteerRefusedError(Exception):
    """A strict ``delivery_mode='steer'`` request could not be honoured."""

    def __init__(self, reason: str, detail: str, *, status_code: int = 409) -> None:
        super().__init__(detail)
        self.reason = reason
        self.detail = detail
        self.status_code = status_code


def _parse_steer_refused_response(resp: httpx.Response) -> SteerRefusedError | None:
    """Return :class:`SteerRefusedError` if *resp* is a 409 refusal or 502 ambiguous steer."""
    if resp.status_code not in (409, 502):
        return None
    try:
        payload = resp.json()
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    err = payload.get("error")
    if resp.status_code == 409 and err == "steer_refused":
        reason = payload.get("reason")
        detail = payload.get("detail")
        return SteerRefusedError(
            reason if isinstance(reason, str) and reason else "steer_rejected",
            detail if isinstance(detail, str) and detail else "Steering was refused.",
            status_code=409,
        )
    if resp.status_code == 502 and err == "steer_ambiguous":
        reason = payload.get("reason")
        detail = payload.get("detail")
        return SteerRefusedError(
            reason if isinstance(reason, str) and reason else "delivery_ambiguous",
            detail
            if isinstance(detail, str) and detail
            else "Steering delivery outcome could not be confirmed.",
            status_code=502,
        )
    return None


def _extract_delivery_outcome(resp: httpx.Response) -> str | None:
    """Extract optional ``delivery_outcome`` from a 2xx runner response."""
    try:
        payload = resp.json()
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    outcome = payload.get("delivery_outcome")
    return outcome if isinstance(outcome, str) and outcome else None


def _has_blocking_pending_elicitation(conv: Conversation, session_id: str) -> bool:
    """Whether a blocking (non-async) elicitation owns the session's input."""
    events = pending_elicitations.snapshot_for(session_id)
    for event in events:
        params = event.get("params")
        if not isinstance(params, dict) or params.get("async_kind") not in (
            "question",
            "approval",
        ):
            return True
    persisted = conv.pending_elicitation_count or 0
    return persisted > len(events)


@dataclass
class _CardAnswerWake:
    app_state: State | None
    elicitation_id: str
    attempted: bool = False

    def mark_frame_enqueued(self) -> None:
        self.attempted = True


class _CardDeliveryOptions(TypedDict, total=False):
    image_ids: list[str]
    card_answer_wake: _CardAnswerWake


async def _delivery_retry_sleep(seconds: float) -> None:
    """
    Indirection over :func:`asyncio.sleep` for the delivery retry backoff.

    :param seconds: Seconds to sleep, e.g. ``120.0``.
    :returns: None.
    """
    await asyncio.sleep(seconds)


async def _deliver_with_retry(
    session_id: str,
    text: str,
    *,
    conversation_store: ConversationStore,
    runner_router: RunnerRouter | None,
    persist_failure: bool = True,
    image_ids: list[str] | None = None,
    card_answer_wake: _CardAnswerWake | None = None,
) -> bool | None:
    """
    Post one system message, retrying until it lands or the window elapses.

    ``_post_system_message`` is best-effort and returns ``False`` when no
    runner is bound, so a verdict that arrives while the runner is
    reconnecting would otherwise be lost. Retries follow the backoff
    ``_DELIVER_RETRY_BACKOFFS_S`` then ``_DELIVER_RETRY_INTERVAL_S`` for at
    most ``_DELIVER_RETRY_MAX_S``; on final failure a visible transcript
    notice is persisted so the loss is legible.

    :param session_id: Session/conversation identifier.
    :param text: The ``[System: …]`` message carrying its ``#<id>``.
    :param conversation_store: Store used to resolve the runner and to
        persist the final-failure notice.
    :param runner_router: Router used to resolve the session's bound runner.
    :param persist_failure: Whether an exhausted window records a visible
        undelivered-answer notice. Detached cards keep retrying themselves.
    :param card_answer_wake: Shared wake state across retries of one saved answer.
    :returns: ``True`` for confirmed delivery, ``False`` for failure, or ``None``
        for an uncertain handoff that must not be replayed.
    """
    options: _CardDeliveryOptions = {}
    if image_ids:
        options["image_ids"] = image_ids
    if card_answer_wake is not None:
        options["card_answer_wake"] = card_answer_wake

    async def post(target_id: str) -> bool:
        target_options = options.copy()
        if (
            target_id == session_id
            and card_answer_wake is not None
            and card_answer_wake.app_state is None
        ):
            target_options.pop("card_answer_wake", None)
        if target_id != session_id and image_ids:
            from omnigent.runtime import get_file_store
            from omnigent.server.session_succession import copy_succession_file

            file_store = get_file_store()
            if file_store is None:
                return False
            target_options["image_ids"] = await asyncio.to_thread(
                lambda: [
                    copy_succession_file(file_store, file_id, session_id, target_id)
                    for file_id in image_ids
                ]
            )
        return await _post_system_message(
            target_id,
            text,
            conversation_store=conversation_store,
            runner_router=runner_router,
            confirm_delivery=True,
            **target_options,
        )

    started = time.monotonic()
    attempt = 0
    while True:
        try:
            if card_answer_wake is None:
                delivered = await post(session_id)
            else:
                from omnigent.server.session_succession import released_claude_answer_target

                target = await asyncio.to_thread(
                    released_claude_answer_target, conversation_store, session_id
                )
                delivered = target is not None and await post(target)
        except _NativeDeliveryUncertain:
            await _persist_answer_delivery_notice(
                session_id, text, conversation_store, status="delivery_uncertain"
            )
            return None
        except Exception:  # noqa: BLE001
            # Broad: a delivery failure must never crash the background
            # verdict handler.
            _logger.warning(
                "Failed to deliver system message to session %s (attempt %d)",
                session_id,
                attempt + 1,
                exc_info=True,
                extra={"session_id": session_id},
            )
            delivered = False
        if delivered:
            return True
        attempt += 1
        if attempt <= len(_DELIVER_RETRY_BACKOFFS_S):
            delay = _DELIVER_RETRY_BACKOFFS_S[attempt - 1]
        else:
            delay = _DELIVER_RETRY_INTERVAL_S
        if time.monotonic() - started + delay > _DELIVER_RETRY_MAX_S:
            break
        await _delivery_retry_sleep(delay)
    _logger.warning(
        "System message undelivered after %d attempt(s) for session %s",
        attempt,
        session_id,
        extra={"session_id": session_id},
    )
    if persist_failure:
        await _persist_answer_delivery_notice(
            session_id, text, conversation_store, status="undelivered"
        )
    return False


async def _publish_and_wait_for_harness_elicitation(
    request: Request | None,
    *,
    session_id: str,
    params: ElicitationRequestParams,
    timeout_s: float,
    conversation_store: ConversationStore | None = None,
    elicitation_id: str | None = None,
    tool_name: str | None = None,
    tool_input: dict[str, Any] | None = None,
    timeout_policy: HarnessTimeoutPolicy | None = None,
    published: asyncio.Event | None = None,
) -> ElicitationResult | None:
    """
    Publish one harness-originated elicitation and wait for web verdict.

    Mirrors the ``omnigent claude`` permission hook contract: the
    hook parks a server-side Future, publishes the standard
    ``response.elicitation_request`` event, waits until the session
    ``approval`` event resolves the Future, and always publishes
    ``response.elicitation_resolved`` when the upstream wait ends.

    The wait ends on the first of three signals: (1) the web verdict
    Future (session ``approval`` event); (2) the terminal-resolved
    Event, set when a mirrored tool result for this gated tool proves
    the prompt was answered in the native TUI (see
    :func:`_signal_terminal_resolved_harness_elicitation`); or (3)
    upstream disconnect / ``timeout_s``. Only (1) yields a verdict;
    (2) and (3) return ``None`` (fail-ask). (1) and (2) publish
    ``response.elicitation_resolved`` immediately; (3) defers it by
    ``_HARNESS_ELICITATION_REPARK_GRACE_S`` and skips it when the
    caller re-parks the same ``elicitation_id`` (hook retries after a
    severed long-poll reuse their id), so a still-blocked prompt's
    card survives the gap. A caller-supplied id likewise re-attaches
    to a verdict that landed during a gap via the pre-resolved
    tombstone, returned at registration time without re-publishing.

    ``timeout_policy`` opts this wait into the owner's configured
    timeout: the first park snapshots the deadline and stop callback
    (so a re-POST keeps both), and at the deadline with a stop enabled
    the server ends the turn instead of falling back to the native
    prompt. Callers that pass no policy keep the historical
    timeout/disconnect behaviour byte for byte.

    :param request: FastAPI request object so upstream disconnect can
        be detected. ``None`` for a detached park (no HTTP request
        attached): the disconnect leg is dropped.
    :param session_id: Omnigent session id, e.g. ``"conv_abc123"``.
    :param params: Elicitation params to publish.
    :param timeout_s: Maximum wait in seconds, e.g. ``300.0``. Ignored
        once ``timeout_policy`` has a first-park snapshot.
    :param conversation_store: Optional store used to mirror
        child-session prompts into ancestor streams and to persist the
        timeout notice. ``None`` keeps the prompt scoped to
        ``session_id`` only.
    :param elicitation_id: Optional precomputed correlation id, e.g.
        ``"elicit_codex_abc123"``. ``None`` mints a random id.
    :param tool_name: Gated tool name, e.g. ``"Bash"``, used to
        correlate a mirrored tool result back to this prompt for the
        terminal-resolved fast path. ``None`` (e.g. Codex) disables
        that correlation; the prompt still resolves via web verdict,
        disconnect, or timeout.
    :param tool_input: Gated tool input, e.g. ``{"command": "ls"}``,
        used with ``tool_name`` to disambiguate the result when several
        same-named prompts are parked at once.
    :param timeout_policy: Optional configured-timeout behaviour; see
        :class:`HarnessTimeoutPolicy`. ``None`` = historical behaviour.
    :param published: Set once the request is published (ancestor mirrors
        included) or the wait ends without publishing.
    :returns: Web verdict, or the stop verdict on a timed-out wait that
        stopped the turn; ``None`` on terminal-side resolution, native
        timeout, or disconnect.
    """
    if elicitation_id is None:
        elicitation_id = f"elicit_{secrets.token_hex(16)}"
    from omnigent.server.host_restart_approval import restart_card_fields

    try:
        restart_fields = await restart_card_fields(
            session_id, elicitation_id, tool_name, tool_input, conversation_store
        )
    except OmnigentError as exc:
        if published is not None:
            published.set()
        return ElicitationResult(action="decline", content={"reason": exc.message})
    if restart_fields:
        params = params.model_copy(update=restart_fields)
    from omnigent.server.terminal_agent_access import terminal_access_card_fields

    try:
        terminal_fields = await terminal_access_card_fields(
            session_id, elicitation_id, tool_name, tool_input, conversation_store, timeout_s
        )
    except OmnigentError as exc:
        if published is not None:
            published.set()
        return ElicitationResult(action="decline", content={"reason": exc.message})
    if terminal_fields:
        params = params.model_copy(update=terminal_fields)
    future: asyncio.Future[ElicitationResult] = asyncio.get_running_loop().create_future()

    def approved_verdict(verdict: ElicitationResult | None) -> ElicitationResult | None:
        if (
            verdict is not None
            and verdict.action == "accept"
            and tool_name is not None
            and tool_name.removeprefix("mcp__omnigent__")
            in {"sys_standing_approval", "sys_standing_pass"}
            and isinstance(tool_input, dict)
        ):
            from omnigent.server.standing_approval import remember_grant_approval

            remember_grant_approval(session_id, tool_input, elicitation_id)
        return verdict

    # ``resolved_elsewhere`` is set when a native-side signal proves the
    # prompt was answered outside the web UI: either a mirrored tool
    # result for this gated tool, or Codex app-server's exact
    # ``serverRequest/resolved`` notification. Raced below so the wait
    # ends promptly without relying on the web verdict or on disconnect
    # detection (unreliable behind the Databricks Apps proxy).
    request_fingerprint = _harness_elicitation_request_fingerprint(params)
    timeout_snapshot: _HarnessElicitationTimeoutSnapshot | None = None
    wait_timeout_s = timeout_s
    parked = _ParkedHarnessElicitation(
        session_id=session_id,
        tool_name=tool_name,
        tool_input=tool_input,
        resolved_elsewhere=asyncio.Event(),
        request_fingerprint=request_fingerprint,
    )
    from omnigent.server.child_approvals import card_lock

    publication_lock = card_lock(session_id, elicitation_id)
    await publication_lock.acquire()
    publication_locked = True
    _harness_elicitation_registry[elicitation_id] = future
    _harness_elicitation_owners[elicitation_id] = session_id
    _harness_parked_elicitations[elicitation_id] = parked
    # settled = verdict / terminal-resolved (clear the card now); a
    # severed wait instead defers the clear so a hook retry can re-park.
    published_request = False
    settled = False
    # MCP verdict when a real web verdict settles the wait, so the
    # finally's resolved fan-out carries it (None = severed / terminal).
    settled_action: str | None = None
    # No-verdict reason when the wait ends without one (timed-out stop).
    settled_reason: str | None = None
    try:
        tombstone = _consume_pre_resolved_harness_elicitation(
            session_id, elicitation_id, request_fingerprint
        )
        if tombstone is not None:
            # Verdict from the un-parked gap; None = terminal answered (fail-ask).
            if (
                getattr(params, "native_delivery", None) is not None
                and tombstone.result is not None
            ):
                published_request = True
                settled = True
                settled_action = tombstone.result.action
            return approved_verdict(tombstone.result)
        if timeout_policy is not None:
            # First park for this (id, fingerprint): take the snapshot the
            # whole wait — including a later retry — is governed by.
            timeout_snapshot = _harness_timeout_snapshot(
                elicitation_id, request_fingerprint, timeout_policy
            )
        event = ElicitationRequestEvent(
            type="response.elicitation_request",
            elicitation_id=elicitation_id,
            params=params,
        )
        event_payload = event.model_dump()
        offer_ticket = None
        # Publication can expose the local card before awaiting ancestor delivery.
        # A cancellation during that await must still arrange its cleanup.
        published_request = True
        if conversation_store is not None:
            from omnigent.server.child_approvals import publish_request_locked

            offer_ticket = await publish_request_locked(
                session_id, event_payload, conversation_store
            )
        else:
            session_stream.publish(session_id, event_payload)
        publication_lock.release()
        publication_locked = False
        if offer_ticket is not None:
            offer_ticket.deliver()
        if published is not None:
            published.set()
        disconnect_task: asyncio.Task[Any] | None = None
        if request is not None:
            disconnect_task = asyncio.create_task(
                _poll_request_disconnect(request),
            )
        resolved_elsewhere_task = asyncio.create_task(parked.resolved_elsewhere.wait())
        race_tasks: tuple[asyncio.Task[Any], ...] = (
            (disconnect_task, resolved_elsewhere_task)
            if disconnect_task is not None
            else (resolved_elsewhere_task,)
        )
        stop_callback: Callable[[], Awaitable[ElicitationResult | None]] | None = None
        try:
            if timeout_snapshot is not None:
                # The snapshot's deadline is fixed at the first park; the
                # ancestor publish above awaited, so the remaining budget is
                # measured here — a slow publish must not extend the wait.
                wait_timeout_s = max(0.0, timeout_snapshot.deadline - time.time())
            waiters: set[asyncio.Future[Any]] = {future, *race_tasks}
            done, _pending = await asyncio.wait(
                waiters,
                timeout=wait_timeout_s,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if (
                not done
                and timeout_snapshot is not None
                and timeout_snapshot.stop_enabled
                and timeout_snapshot.stop is not None
            ):
                async with card_lock(session_id, elicitation_id):
                    # A receipt and verdict already holding the lock win;
                    # otherwise the tombstone refuses a late answer.
                    if future.done() and future.exception() is None:
                        settled = True
                        verdict = future.result()
                        settled_action = getattr(verdict, "action", None)
                        _drop_harness_elicitation_timeout(elicitation_id)
                        return approved_verdict(verdict)
                    existing_timed_out = _harness_pre_resolved_elicitations.get(elicitation_id)
                    if _harness_elicitation_registry.get(elicitation_id) is future and not (
                        existing_timed_out is not None and existing_timed_out.timed_out
                    ):
                        _mark_harness_elicitation_timed_out(
                            session_id, elicitation_id, request_fingerprint
                        )
                        stop_callback = timeout_snapshot.stop
        finally:
            for race_task in race_tasks:
                if not race_task.done():
                    race_task.cancel()
                    # Bounded: a cancellation swallowed inside the race
                    # task (e.g. coalesced into an anyio cancel-scope
                    # unwind) must not convert this cleanup into an
                    # unbounded wait — that wedged the whole request
                    # for the gate's timeout. ``asyncio.wait`` absorbs
                    # the CancelledError outcome; an unreaped task is
                    # logged and abandoned to die with the request.
                    # Resolve through the facade so a test's
                    # monkeypatch of this constant is honored here.
                    from omnigent.server.routes import sessions as _facade

                    _reaped, still_pending = await asyncio.wait(
                        {race_task},
                        timeout=_facade._RACE_TASK_REAP_TIMEOUT_S,
                    )
                    if still_pending:
                        _logger.warning(
                            "Race task %r for elicitation %s survived its "
                            "cancellation (swallowed cancel); abandoning it.",
                            race_task.get_coro(),
                            elicitation_id,
                        )
        if stop_callback is not None:
            try:
                stop_verdict = await stop_callback()
            except Exception:  # noqa: BLE001
                _logger.exception(
                    "Approval-timeout stop failed for elicitation %s",
                    elicitation_id,
                    extra={"session_id": session_id},
                )
                stop_verdict = None
            if stop_verdict is not None:
                _write_timed_out_harness_elicitation(
                    session_id, elicitation_id, request_fingerprint, stop_verdict
                )
                _drop_harness_elicitation_timeout(elicitation_id)
                await _persist_approval_timeout_notice(
                    session_id, elicitation_id, conversation_store
                )
                settled = True
                # The verdict rides in the replay record, not the resolved
                # event: a verdict and a reason stay mutually exclusive.
                settled_reason = "timed_out"
                return stop_verdict
            # The stop could not be delivered — clear the placeholder and
            # fall through to the native timeout path.
            _clear_timed_out_harness_elicitation(session_id, elicitation_id)
        # Only an actual web verdict yields a result; a terminal-side
        # resolution, disconnect, or timeout returns None (fail-ask).
        # Checking ``future in done`` (not ``future.done()``) avoids
        # honoring a verdict that lands in the same tick as a disconnect.
        if future in done and future.exception() is None:
            settled = True
            verdict = future.result()
            settled_action = getattr(verdict, "action", None)
            _drop_harness_elicitation_timeout(elicitation_id)
            return approved_verdict(verdict)
        settled = parked.resolved_elsewhere.is_set()
        if settled:
            _drop_harness_elicitation_timeout(elicitation_id)
        return None
    finally:
        if publication_locked:
            publication_lock.release()
        if published is not None:
            published.set()
        async with card_lock(session_id, elicitation_id):
            current_future = _harness_elicitation_registry.get(elicitation_id)
            current_parked = _harness_parked_elicitations.get(elicitation_id)
            owns_generation = current_future is future or (
                current_future is None and (current_parked is None or current_parked is parked)
            )
            if owns_generation:
                # Pop only our own entries — a hook retry may have re-parked
                # this id with a new future while this wait was unwinding.
                if _harness_elicitation_registry.get(elicitation_id) is future:
                    _harness_elicitation_registry.pop(elicitation_id, None)
                    _harness_elicitation_owners.pop(elicitation_id, None)
                delivery = getattr(params, "native_delivery", None)
                deferring_clear = published_request and (
                    not settled or (delivery is not None and settled_action is not None)
                )
                # A deferred clear keeps the parked record alive for the grace so a
                # terminal-side resolution that is still in flight can still land on
                # it; that task owns the pop. Popping here instead is what made a
                # CLI-answered question expire: the answer severs the poll
                # instantly, while the mirrored tool result proving it was answered
                # needs a transcript poll plus a POST, so it always arrived after
                # the record it had to correlate against was gone. The owners entry
                # is still dropped above, which keeps the web-verdict path from
                # reaching this record — only the terminal correlation can.
                if (
                    not deferring_clear
                    and _harness_parked_elicitations.get(elicitation_id) is parked
                ):
                    _harness_parked_elicitations.pop(elicitation_id, None)
                if deferring_clear:
                    # Severed without an answer — defer the clear (scheduled
                    # before any await so handler cancellation can't skip it).
                    _schedule_deferred_elicitation_clear(
                        session_id,
                        elicitation_id,
                        conversation_store,
                        parked=parked,
                        native_delivery_attempt=delivery["attempt"]
                        if delivery is not None
                        else None,
                    )
                elif published_request:
                    _publish_elicitation_resolved(
                        session_id,
                        elicitation_id,
                        action=settled_action,
                        reason=settled_reason,
                    )
                    if conversation_store is not None:
                        await asyncio.to_thread(
                            _publish_elicitation_resolved_to_ancestors,
                            conversation_store,
                            session_id,
                            elicitation_id,
                            settled_action,
                            settled_reason,
                        )


# custom-lint: disable-next=workspace-scoped-cache -- server-minted globally unique elicitation IDs
_detached_result_observers: dict[str, Callable[[ElicitationResult | None], None]] = {}


def _observe_detached_result(elicitation_id: str, result: ElicitationResult) -> None:
    observer = _detached_result_observers.pop(elicitation_id, None)
    if observer is not None:
        observer(result)


def start_detached_elicitation(
    session_id: str,
    params: ElicitationRequestParams,
    *,
    conversation_store: ConversationStore | None,
    on_result: Callable[[ElicitationResult | None], Awaitable[None]],
    on_resolved: Callable[[ElicitationResult | None], None] | None = None,
    timeout_s: float = 86400.0,
    elicitation_id: str | None = None,
    published: asyncio.Event | None = None,
) -> str:
    """
    Park an elicitation with no HTTP request attached and return immediately.

    Runs :func:`_publish_and_wait_for_harness_elicitation` with
    ``request=None`` (no disconnect leg) in a background task held in a
    module-level strong-ref set until it settles. The web verdict is
    delivered to ``on_result`` — including ``None`` on timeout — after
    the park ends. Tasks are cancelled at lifespan teardown.

    :param session_id: Session the card belongs to, e.g.
        ``"conv_abc123"``.
    :param params: Elicitation params to publish.
    :param conversation_store: Optional store used to mirror the card
        into ancestor streams. ``None`` keeps it scoped to ``session_id``.
    :param on_result: Coroutine invoked with the verdict, or ``None``
        when the wait expired / was severed without one.
    :param on_resolved: Synchronous observer before the resolved Future wakes;
        called with ``None`` when the detached task ends for cleanup.
    :param timeout_s: Maximum wait in seconds before
        ``on_result(None)``; defaults to one day.
    :param elicitation_id: Server-minted correlation id the caller
        already stamped into ``params`` (a card that must name its own
        reference). ``None`` mints one.
    :param published: Set once the card is published, ancestor mirrors
        included; see :func:`_publish_and_wait_for_harness_elicitation`.
    :returns: The elicitation id, e.g. ``"elicit_abc123"``.
    """
    if elicitation_id is None:
        elicitation_id = f"elicit_{secrets.token_hex(16)}"
    if on_resolved is not None:
        _detached_result_observers[elicitation_id] = on_resolved

    async def _park_and_report() -> None:
        try:
            result = await _publish_and_wait_for_harness_elicitation(
                None,
                session_id=session_id,
                params=params,
                timeout_s=timeout_s,
                conversation_store=conversation_store,
                elicitation_id=elicitation_id,
                published=published,
            )
            if result is not None:
                _observe_detached_result(elicitation_id, result)
            await on_result(result)
        finally:
            _detached_result_observers.pop(elicitation_id, None)
            if on_resolved is not None:
                on_resolved(None)

    task = asyncio.create_task(_park_and_report())
    _detached_elicitation_tasks.add(task)
    task.add_done_callback(_detached_elicitation_tasks.discard)
    return elicitation_id


async def cancel_detached_elicitation_tasks() -> None:
    """
    Cancel and await every request-detached task.

    Covers detached elicitation parks and pending-notice deliveries.
    Lifespan-teardown hook: a parked card has no request to sever, so
    without this it would outlive the ASGI shutdown and die wherever the
    loop teardown happens to kill it. Pending cards are lost, which is
    the accepted restart tradeoff (same as every other elicitation).

    :returns: None once every task has settled.
    """
    tasks = list(_detached_elicitation_tasks)
    if not tasks:
        return
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


def _schedule_deferred_elicitation_clear(
    session_id: str,
    elicitation_id: str,
    conversation_store: ConversationStore | None,
    parked: _ParkedHarnessElicitation | None = None,
    *,
    native_delivery_attempt: str | None = None,
) -> None:
    """
    Clear one elicitation's approval card after the re-park grace, unless
    a hook retry re-parks the id or the terminal answers first.

    A wait severed without an answer (proxy cut, timeout) may still be
    blocked in the native terminal; clearing immediately wiped the only
    surface a headless sub-agent's user can answer from. A hook that
    died for real never re-parks, so the clear still fires after the
    grace and badges don't stick. That clear carries
    ``reason="unanswered"``: nobody decided anything, so the card can say
    the prompt expired instead of implying someone resolved it elsewhere.

    The grace is also the window in which a terminal-side answer proves
    itself. Answering in the native TUI severs the hook's poll at once,
    but the evidence — the mirrored tool result correlated by
    :func:`_signal_terminal_resolved_harness_elicitation` — needs a
    transcript poll and a POST to arrive, so it lands here rather than on
    the live wait. Waiting on ``parked.resolved_elsewhere`` instead of
    sleeping blind both wakes the moment that evidence arrives and turns
    the clear into a plain resolution, so a question answered in the CLI
    reads as answered rather than expired.

    :param session_id: Session that owns the elicitation, e.g.
        ``"conv_abc123"``.
    :param elicitation_id: Correlation id whose card may need clearing,
        e.g. ``"elicit_claude_0f3a..."``.
    :param conversation_store: Store used to mirror the clear into
        ancestor streams, or ``None`` to keep it session-local.
    :param parked: The severed wait's own parked record, left in the
        registry so a late terminal resolution can still correlate
        against it; this task owns its removal. ``None`` keeps the
        legacy blind sleep for callers that hold no record.
    :param native_delivery_attempt: Only expire this delivery attempt, never
        a newer attempt or a card already confirmed by the recorder.
    """

    async def _clear_after_grace() -> None:
        """
        Wait out the grace, then publish the clear unless re-parked.

        :returns: None.
        """
        # Resolve through the facade so a test's monkeypatch of this
        # constant is honored here.
        from omnigent.server.routes import sessions as _facade

        grace_s = _facade._HARNESS_ELICITATION_REPARK_GRACE_S
        resolved_in_terminal = False
        parked_is_current = True
        if parked is None:
            await asyncio.sleep(grace_s)
        else:
            try:
                await asyncio.wait_for(parked.resolved_elsewhere.wait(), timeout=grace_s)
                resolved_in_terminal = True
            except TimeoutError:
                pass

        from omnigent.server.child_approvals import card_lock

        async with card_lock(session_id, elicitation_id):
            current = _harness_parked_elicitations.get(elicitation_id)
            if parked is not None and current is not None and current is not parked:
                if resolved_in_terminal and _same_parked_question(parked, current):
                    current.resolved_elsewhere.set()
                return
            parked_is_current = _harness_parked_elicitations.get(elicitation_id) is parked
            if parked_is_current:
                _harness_parked_elicitations.pop(elicitation_id, None)
            if elicitation_id in _harness_elicitation_registry:
                # Re-parked — the new wait owns the eventual clear. Hand it the
                # terminal's answer, whose only other carrier was the record
                # just popped: its own race is watching a fresh Event, and the
                # mirrored result that proved the answer will not be sent twice.
                if resolved_in_terminal:
                    current = _harness_parked_elicitations.get(elicitation_id)
                    if current is not None and _same_parked_question(parked, current):
                        current.resolved_elsewhere.set()
                return
            if native_delivery_attempt is not None:
                if not parked_is_current:
                    return  # A reconnect owns its own delivery grace, even for the same attempt.
                entry = pending_elicitations.lookup(elicitation_id, conversation_id=session_id)
                if (
                    entry is None
                    or entry[1].get("params", {}).get("native_delivery", {}).get("attempt")
                    != native_delivery_attempt
                ):
                    return  # A receipt or a newer delivery attempt superseded this wait.
            if resolved_in_terminal and elicitation_id not in _harness_pre_resolved_elicitations:
                # Keep the terminal-side tombstone the resolve helper would have
                # written had the record already been gone. A hook retry can
                # re-park after this clear (it backs off between POSTs), and
                # without the tombstone it re-publishes an answered question and
                # waits out its own timeout.
                #
                # Never over an existing one. ``resolved_elsewhere`` has two
                # producers, and the web verdict is the other: it sets the event
                # AND writes a verdict-carrying tombstone, so when a cancellation
                # lands between that verdict and ``settled`` being read, this
                # clear sees the event set and would replace the user's answer
                # with a no-verdict tombstone. The retry would then fail-ask a
                # question that was already approved.
                _prune_pre_resolved_harness_elicitations()
                _harness_pre_resolved_elicitations[elicitation_id] = (
                    _PreResolvedHarnessElicitation(
                        session_id=session_id,
                        created_at=time.time(),
                    )
                )
                _prune_pre_resolved_harness_elicitations()
            reason = None if resolved_in_terminal else "unanswered"
            _publish_elicitation_resolved(session_id, elicitation_id, reason=reason)
            if conversation_store is not None:
                await asyncio.to_thread(
                    _publish_elicitation_resolved_to_ancestors,
                    conversation_store,
                    session_id,
                    elicitation_id,
                    reason=reason,
                )

    clear_coroutine = _clear_after_grace()
    try:
        task = asyncio.create_task(clear_coroutine)
    except BaseException:
        clear_coroutine.close()
        raise
    _deferred_elicitation_clear_tasks.add(task)
    task.add_done_callback(_deferred_elicitation_clear_tasks.discard)


async def _best_effort_stop(
    session_id: str,
    conversation_store: ConversationStore,
    runner_router: Any,
) -> list[str]:
    """Stop a running session before a destructive lifecycle action.

    Mirrors the client-side stop-then-archive/delete pattern. A session
    reads as "running" here if it is itself running, has live background
    tasks, or has any sub-agent descendant (child, grandchild, and so on)
    still running or waiting, matching the unbounded depth that
    ``delete_conversation``'s recursive subtree delete already covers.
    Each running descendant must be stopped on its own session id: it
    executes on its own runner, separate from its ancestors', so stopping
    a parent never reaches it. Every stop attempt is independently
    best-effort, so one runner being unreachable does not skip stopping
    the others, and none of this may block the caller from archiving or
    deleting the session.

    :param session_id: Session/conversation identifier.
    :param conversation_store: Store for descendant-id lookup.
    :param runner_router: The ``RunnerRouter`` for runner-client
        resolution, or ``None`` in tests / in-process setups.
    :returns: The sub-agent descendant ids it looked up, so the caller can
        clean them up too; empty when the lookup failed.
    """
    try:
        descendant_ids = await _collect_descendant_conversation_ids(conversation_store, session_id)
        status = _session_status_with_child_rollup(session_id, descendant_ids)
        own_status = _session_status_from_cache(session_id)
    except Exception:  # noqa: BLE001
        _logger.warning(
            "Descendant lookup failed for %s; skipping best-effort stop",
            session_id,
            exc_info=True,
            extra={"session_id": session_id},
        )
        return []

    # Background shells outlive their turn without making the session's status
    # running (it still takes a new message), but they are live work on the
    # runner — a destructive action still has to stop them.
    has_background_tasks = (
        own_status != "failed" and _session_background_task_count_cache.get(session_id, 0) > 0
    )
    if status != "running" and not has_background_tasks:
        return descendant_ids

    async def _stop(target_id: str) -> None:
        try:
            await _stop_session_via_runner(target_id, runner_router)
        except Exception:  # noqa: BLE001
            _logger.debug(
                "Best-effort stop failed for %s; proceeding anyway",
                target_id,
                exc_info=True,
                extra={"session_id": target_id},
            )

    if own_status == "running" or has_background_tasks:
        await _stop(session_id)
    for descendant_id in descendant_ids:
        if _session_status_cache.get(descendant_id) in ("running", "waiting"):
            await _stop(descendant_id)
    return descendant_ids


def _cancel_runner_relays(session_ids: list[str]) -> None:
    """Cancel the runner relays of deleted sessions.

    A relay riding out an offline runner's reconnect grace would otherwise fail
    the deleted session's turn when the grace expires.
    """
    for session_id in session_ids:
        handle = _runner_relay_tasks.get(session_id)
        if handle is not None and not handle.task.done():
            handle.task.cancel()


# Strong references to detached archive stops so the tasks can't be
# garbage-collected mid-stop (asyncio only holds weak refs to tasks).
# custom-lint: disable-next=workspace-scoped-cache -- set of Task objects
_detached_stop_tasks: set[asyncio.Task[Any]] = set()
# Root session ids whose archive-triggered teardown has not settled. The gate
# is separate from ``archived`` because close_on_archive=false intentionally
# lets an archived session's existing runtime continue.
_archive_close_intents: WorkspaceScopedSet[str] = WorkspaceScopedSet()


def _archive_close_in_progress(root_session_id: str) -> bool:
    """Return whether an archive-triggered resource teardown still owns the root."""
    return root_session_id in _archive_close_intents


# A tree reads as idle only after this many seconds with no session in
# ``running``/``waiting``: native PTY watchers publish ``idle`` on a quiet pane
# mid-turn, so a single idle reading is not proof the turn ended.
_ARCHIVE_IDLE_SETTLE_S = 20.0
# Leak guard for the archive idle wait: a status stuck at ``running`` must not
# pin a runner forever after the archive. Measured from ``archived_at``.
_ARCHIVE_IDLE_MAX_WAIT_S = 3600.0
# How often the idle wait re-reads the root row and the status cache.
_ARCHIVE_IDLE_POLL_S = 2.0


def _archive_idle_deferred(conv: Any) -> bool:
    """
    Return whether a conversation row still asks for an idle archive teardown.

    :param conv: A conversation row, or ``None`` when the read found nothing.
    :returns: ``True`` when the row is archived and its deferral label names
        its own current archive revision.
    """
    return (
        conv is not None
        and bool(conv.archived)
        and conv.labels.get(ARCHIVE_STOP_WHEN_IDLE_LABEL_KEY) == str(conv.archive_revision)
    )


async def _wait_for_archive_idle(
    session_id: str,
    revision: int,
    conversation_store: ConversationStore,
) -> None:
    """
    Wait until one archive revision's tree is idle (or its leak guard expires).

    Used by the archive teardown for a ``stop_when_idle`` archive: the
    caller's turn ends with the closing reply, so tearing the runner down
    before the whole tree reads idle would cut it. Every poll re-reads the
    root and returns as soon as a successful read shows the row is no longer
    archived, its revision differs from ``revision``, or its deferral label
    no longer names ``revision`` — an unarchive or re-archive voids the wait
    and the new revision is evaluated afresh. A member with no status-cache
    entry (server restart, another replica) is read from its persisted
    ``live_status``; a failed read (root or descendants) is never evidence
    of idleness: that poll counts as busy and the settle clock restarts.
    Bounded by ``_ARCHIVE_IDLE_MAX_WAIT_S`` from the ``archived_at`` of this
    revision.

    :param session_id: Root session/conversation identifier.
    :param revision: The archive revision whose teardown is deferred.
    :param conversation_store: Store for the root row and descendant lookups.
    """
    # Resolve through the facade so a test's monkeypatch of the constants is
    # honored here.
    from omnigent.server.routes import sessions as _facade

    first_call = time.time()
    deadline: float | None = None
    idle_since: float | None = None
    # The tree is collected once and reused; a failed lookup is retried on
    # every poll, and until it succeeds the tree counts as busy.
    tree: list[str] | None = None
    while True:
        now = time.time()
        if tree is None:
            try:
                descendant_ids = await _collect_descendant_conversation_ids(
                    conversation_store, session_id
                )
            except Exception:  # noqa: BLE001 - a failed lookup is not idleness.
                _logger.debug(
                    "Archive idle descendant lookup failed for %s; tree stays busy",
                    session_id,
                    exc_info=True,
                    extra={"session_id": session_id},
                )
            else:
                tree = [session_id, *descendant_ids]
        root_ok = False
        try:
            root = await asyncio.to_thread(conversation_store.get_conversation, session_id)
        except Exception:  # noqa: BLE001 - a failed read is not idleness.
            _logger.debug(
                "Archive idle root re-read failed for %s; poll counts as busy",
                session_id,
                exc_info=True,
                extra={"session_id": session_id},
            )
        else:
            root_ok = True
            if (
                root is None
                or not _archive_idle_deferred(root)
                or root.archive_revision != revision
            ):
                return
            if deadline is None:
                deadline = (root.archived_at or now) + _facade._ARCHIVE_IDLE_MAX_WAIT_S
        if deadline is None:
            # No successful read at this revision yet: bound the wait from the
            # first call rather than trusting an unreadable row.
            deadline = first_call + _facade._ARCHIVE_IDLE_MAX_WAIT_S
        if now >= deadline:
            return
        busy = tree is None or not root_ok
        if not busy:
            assert tree is not None
            for member_id in tree:
                if member_id in _session_status_cache:
                    member_busy = _session_status_cache.get(member_id) in ("running", "waiting")
                else:
                    # No status-cache entry on this replica: the member row's
                    # persisted live_status is the fallback. A failed read is
                    # not evidence of idleness, so it counts as busy.
                    try:
                        member = await asyncio.to_thread(
                            conversation_store.get_conversation, member_id
                        )
                    except Exception:  # noqa: BLE001
                        _logger.debug(
                            "Archive idle member re-read failed for %s; poll counts as busy",
                            member_id,
                            exc_info=True,
                            extra={"session_id": member_id},
                        )
                        member_busy = True
                    else:
                        member_busy = member is not None and member.live_status in (
                            "running",
                            "waiting",
                        )
                if member_busy:
                    busy = True
                    break
        if busy:
            idle_since = None
        elif idle_since is None:
            idle_since = now
        if idle_since is not None and now - idle_since >= _facade._ARCHIVE_IDLE_SETTLE_S:
            return
        await asyncio.sleep(_facade._ARCHIVE_IDLE_POLL_S)


def _runner_has_live_session(conversation_store: ConversationStore, runner_id: str) -> bool:
    """Whether a session bound to ``runner_id`` is neither archived nor under an archived ancestor.

    Archive flags only the archived root's row, and children share their parent's runner, so
    one archived subtree must not tear down a runner the rest of its tree still uses.
    """
    archived_by_id: dict[str, bool] = {}

    def _archived(conversation: Any) -> bool:
        chain: list[str] = []
        node = conversation
        result = False
        while node is not None and node.id not in chain:
            if node.id in archived_by_id:
                result = archived_by_id[node.id]
                break
            chain.append(node.id)
            if node.archived:
                result = True
                break
            parent_id = node.parent_conversation_id
            node = conversation_store.get_conversation(parent_id) if parent_id else None
        for conversation_id in chain:
            archived_by_id[conversation_id] = result
        return result

    return any(
        not _archived(conversation)
        for conversation in conversation_store.list_conversations_by_runner_id(runner_id)
    )


async def _archive_stop_one(
    target_id: str,
    conversation: Any,
    runner_router: Any,
    host_registry: Any,
    *,
    conversation_store: ConversationStore,
    archive_scope_id: str | None = None,
    archive_revision: int | None = None,
    stop_host_runner: bool = True,
    release_required: bool = False,
) -> bool:
    """Release one captured session binding for a durable target intent."""
    released = False
    try:
        runner_client = await _get_runner_client(
            target_id,
            runner_router,
            conversation=conversation,
            for_control=True,
        )
        if runner_client is not None:
            response = await asyncio.wait_for(
                runner_client.post(
                    f"/v1/sessions/{target_id}/cli-retention/release",
                    json={
                        "reason": "archive",
                        "archive_scope_id": archive_scope_id or target_id,
                        **(
                            {"archive_revision": archive_revision}
                            if archive_revision is not None
                            else {}
                        ),
                    },
                    timeout=_ARCHIVE_SESSION_TEARDOWN_TIMEOUT_S,
                ),
                timeout=_ARCHIVE_SESSION_TEARDOWN_TIMEOUT_S,
            )
            released = response.status_code < 400 or response.status_code == 404
            if not released:
                _logger.warning(
                    "Runner failed to release archived CLI resources for %s (status=%s)",
                    target_id,
                    response.status_code,
                    extra={"session_id": target_id},
                )
        elif conversation.runner_id is None or (not stop_host_runner and not release_required):
            # Nothing addressable of this target's own is left: it either never had a
            # runner, or it does not own this binding's teardown. The last target on
            # the runner still has to prove the runner is gone. A runner a live session
            # keeps is never stopped, so its targets must prove their own release.
            released = True
    except TimeoutError:
        _logger.warning(
            "Archive runner resource release failed for %s: timed out",
            target_id,
            exc_info=True,
            extra={"session_id": target_id},
        )
    except Exception:  # noqa: BLE001 - Host stop remains the captured-binding fallback.
        _logger.debug(
            "Archive runner resource release failed for %s",
            target_id,
            exc_info=True,
            extra={"session_id": target_id},
        )

    if (
        stop_host_runner
        and conversation.host_id is not None
        and conversation.runner_id is not None
    ):
        attempt = _HostRunnerStopAttempt()
        try:
            acknowledged = await _stop_host_runner_intentionally(
                target_id,
                conversation.host_id,
                conversation.runner_id,
                host_registry,
                conversation_store,
                attempt=attempt,
            )
        except Exception:  # noqa: BLE001 - retry remains durable when release also failed.
            acknowledged = False
            _logger.debug(
                "Archive target Host runner stop failed for %s",
                target_id,
                exc_info=True,
                extra={"session_id": target_id},
            )
        if acknowledged:
            outcome = "acked"
        elif attempt.unknown_runner:
            outcome = "unknown_runner"
        else:
            outcome = "unavailable"
        # The last target on this Host Runner owns its teardown. A successful
        # per-session release is not enough to complete the durable intent if
        # the dedicated runner could not be stopped; keep retrying only while
        # the host may still know the runner. A runner the host reports as
        # unknown is already reaped, so the intent completes without an ack.
        # INVARIANT: a runner the host still knows is never reported released
        # without an ack.
        return outcome in {"acked", "unknown_runner"}
    return released


# Deferred archive stops still inside the undo grace, keyed by session id.
# Scheduling a stop cancels the session's prior pending one, and an unarchive
# cancels it outright — so a stale timer from an earlier archive can't fire
# after an Undo + re-archive on the same replica. This is the same-replica
# fast path; the persisted ``archived`` re-check in _archive_stop is the
# cross-replica backstop. One entry per session.
# custom-lint: disable-next=workspace-scoped-cache -- undo-window teardown timers
_pending_archive_stops: dict[str, asyncio.Task[None]] = {}

# When the deferred archive stop re-reads the row and that read fails, retry a
# few times before giving up: a transient blip must not force a blind stop-or-
# skip guess (either can be wrong). Small/short — this only rides out a brief
# failure, not a sustained outage.
_ARCHIVE_STOP_LOOKUP_ATTEMPTS = 3
_ARCHIVE_STOP_LOOKUP_RETRY_S = 0.2
_ARCHIVE_SESSION_TEARDOWN_TIMEOUT_S = 10.0
# A session that archives itself keeps its runner until the turn that asked
# ends. The wait is bounded so a turn that never settles still gets torn down.
_SELF_ARCHIVE_TURN_POLL_S = 2.0
_SELF_ARCHIVE_TURN_WAIT_S = 60 * 60
_RUNNER_STOP_STATUS_BATCH_SIZE = 200


async def _stop_host_runner_intentionally(
    session_id: str,
    host_id: str,
    runner_id: str,
    host_registry: Any,
    conversation_store: ConversationStore,
    *,
    attempt: _HostRunnerStopAttempt | None = None,
    host_session_recoverer: HostSessionRecoverer | None = None,
) -> bool:
    """Carry stop intent to the active sessions sharing the terminated runner.

    Relays consume their own markers; the disconnect sweep settles sessions
    without a relay. Definitive rejection removes newly added markers, while
    an unacknowledged dispatch retains intent through timeout or cancellation.
    """
    from omnigent.server.routes import sessions as _facade

    # An unsuccessful concurrent stop must not roll back a delivered stop's intent.
    lock = _intentional_runner_stop_locks.setdefault(runner_id, asyncio.Lock())
    async with lock:
        statuses: dict[str, str | None] = {}
        after: str | None = None
        try:
            while True:
                batch = await asyncio.to_thread(
                    conversation_store.list_runner_session_statuses,
                    runner_id,
                    after=after,
                    limit=_RUNNER_STOP_STATUS_BATCH_SIZE,
                )
                statuses.update(batch)
                if len(batch) < _RUNNER_STOP_STATUS_BATCH_SIZE:
                    break
                after = batch[-1][0]
        except Exception:  # noqa: BLE001
            # Keep Stop available during a store outage; only known sessions can
            # inherit intent, so unseen cold sessions keep normal disconnect handling.
            _logger.warning(
                "Cannot load all sessions for intentionally stopped runner %s; "
                "using partial results and live relays",
                runner_id,
                exc_info=True,
                extra={"session_id": session_id},
            )
        for related_id, handle in _runner_relay_tasks.items():
            if handle.runner_id == runner_id and not handle.task.done():
                statuses.setdefault(related_id, None)
        statuses.setdefault(session_id, None)
        marked: set[str] = set()
        stop_targets: set[str] = set()
        completed_stop_relays: dict[str, tuple[_RelayHandle, int]] = {}
        for related_id, persisted_status in statuses.items():
            handle = _runner_relay_tasks.get(related_id)
            if handle is not None and handle.runner_id != runner_id:
                continue
            live_status = _session_status_cache.get(related_id, persisted_status)
            # Earlier task failures keep their outcome. An idle session without a
            # relay is covered too: the exiting runner can still publish its activity.
            if related_id != session_id and live_status not in (*_MID_TURN_STATUSES, None):
                if live_status != "idle" or handle is not None:
                    continue
            stop_targets.add(related_id)
            if _intentional_stop_sessions.get(related_id) != runner_id:
                marked.add(related_id)
            # Each Stop needs a fresh disconnect window, including repeated requests.
            _intentional_stop_sessions[related_id] = runner_id
            if handle is not None:
                if handle.intentional_stop_turn_ended:
                    completed_stop_relays[related_id] = (handle, handle.running_event_count)
                handle.intentional_stop_turn_ended = False

        if host_session_recoverer is not None:
            for related_id in stop_targets:
                related = await asyncio.to_thread(conversation_store.get_conversation, related_id)
                if related is not None and related.runner_id == runner_id:
                    await asyncio.to_thread(host_session_recoverer.stop_recovery, related)

        acknowledged = False
        attempt = attempt or _HostRunnerStopAttempt()
        try:
            acknowledged = await _facade._stop_session_host_runner(
                session_id, host_id, runner_id, host_registry, attempt=attempt
            )
        finally:
            if not acknowledged and (not attempt.dispatched or attempt.rejected):
                for related_id in marked:
                    if _intentional_stop_sessions.get(related_id) == runner_id:
                        _intentional_stop_sessions.pop(related_id, None)
                # Rejection must not revive stale intent from an earlier completed turn.
                for related_id, (handle, running_event_count) in completed_stop_relays.items():
                    if (
                        _intentional_stop_sessions.get(related_id) == runner_id
                        and _runner_relay_tasks.get(related_id) is handle
                    ):
                        if handle.running_event_count == running_event_count:
                            handle.intentional_stop_turn_ended = True
                        else:
                            _intentional_stop_sessions.pop(related_id, None)
        if acknowledged:
            # Native forwarders can publish activity after the relay closes.
            # The host acknowledgement confirms those publishers have exited.
            for related_id in stop_targets:
                if (
                    _session_status_cache.get(related_id, statuses[related_id])
                    not in _MID_TURN_STATUSES
                ):
                    continue
                handle = _runner_relay_tasks.get(related_id)
                if handle is not None and handle.runner_id != runner_id:
                    continue
                settled = await asyncio.wrap_future(
                    session_live_state.submit(
                        "settle_intentional_stop",
                        conversation_store.settle_intentionally_stopped_session,
                        related_id,
                        runner_id,
                    )
                )
                handle = _runner_relay_tasks.get(related_id)
                if settled and (handle is None or handle.runner_id == runner_id):
                    session_live_state.forget_live_status(related_id)
                    _publish_status(related_id, "idle", persist_live_status=False)
        return acknowledged


async def _archive_stop(
    session_id: str,
    conversation_store: ConversationStore,
    runner_router: Any,
    host_registry: Any,
    *,
    delete_worktree: bool = False,
    archive_mode: str | None = None,
    rebuildable_paths: list[str] | None = None,
    project_host_binding_store: Any = None,
    host_store: HostStore | None = None,
    sandbox_config: ManagedSandboxDeployment | None = None,
    host_session_recoverer: HostSessionRecoverer | None = None,
) -> bool:
    """
    Stop an archived session and tear down its host-launched runner.

    Archive carries the whole teardown: it is the one lifecycle action
    with no client-side stop, so both halves run here. Killing the pane
    alone leaves a host-spawned session's dedicated runner connected,
    which keeps ``runner_online`` true and hangs a later message on
    "working" against a dead pane — the failure
    :func:`_stop_session_host_runner` exists to prevent.

    Every step is best-effort: a wedged, offline, or already-stopped
    runner must not leave the session un-archived.

    The persisted ``archived`` flag is the undo guard: archiving pops an
    Undo pill, and teardown is deferred past that window (see
    :func:`_spawn_archive_stop`). When it fires it re-reads the row and
    skips when the session is no longer archived, so undoing keeps the
    runner alive. Reading the persisted flag — not a per-replica in-memory
    marker — makes this correct even when the Undo lands on a different
    replica than the one holding the timer.

    :param session_id: Session/conversation identifier.
    :param conversation_store: Store for descendant and row lookups.
    :param runner_router: The ``RunnerRouter`` for runner-client
        resolution, or ``None`` in tests / in-process setups.
    :param host_registry: The ``HostRegistry`` tracking live host
        tunnels, or ``None`` when host support is not wired.
    :param delete_worktree: After the stop, also remove the session's
        server-created worktree directory (the branch is kept).
    :param project_host_binding_store: Project-to-host binding store used to
        keep a project entry from being removed as a worktree, or ``None``
        when project collaboration is not wired.
    :param host_store: Persistent host registrations, or ``None`` when host
        support is not wired.
    :param sandbox_config: The deployment's managed-sandbox config; when the
        host's provider opts in (``stop_on_archive``), the session's sandbox is
        stopped last.
    """
    # Resolve through the facade so a test's monkeypatch is honored here.
    from omnigent.server.routes import sessions as _facade

    # Re-read the row to honor a late Undo before tearing down. Neither guess on
    # a failed read is safe — stopping could kill a session just unarchived on
    # another replica (dead pane), skipping could leak a runner that should be
    # down. So retry a transient blip a few times; only give up (and skip, the
    # conservative choice that never kills a live session) on a sustained
    # outage, which a later lifecycle event then reaps.
    conv: Any = None
    for _attempt in range(_ARCHIVE_STOP_LOOKUP_ATTEMPTS):
        try:
            conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
            break
        except Exception:  # noqa: BLE001
            if _attempt + 1 >= _ARCHIVE_STOP_LOOKUP_ATTEMPTS:
                _logger.warning(
                    "Archive teardown lookup failed for %s after %d attempts; "
                    "leaving the runner (reaped by a later lifecycle event)",
                    session_id,
                    _ARCHIVE_STOP_LOOKUP_ATTEMPTS,
                    exc_info=True,
                    extra={"session_id": session_id},
                )
                return False
            await asyncio.sleep(_ARCHIVE_STOP_LOOKUP_RETRY_S)
    # Confirmed read: skip when the session is no longer archived (an Undo,
    # possibly on another replica) — it's live again, so leave its runner alone.
    if conv is None or not conv.archived:
        return True
    # Past the point of no return: unregister so a late cancel (an Undo racing
    # this teardown) can't interrupt it mid-stop and strand the intentional-
    # stop marker below, which would exclude the session from child recovery.
    _pending_archive_stops.pop(session_id, None)
    root_conv = conv

    try:
        descendant_ids = await _collect_descendant_conversation_ids(
            conversation_store,
            session_id,
        )
    except Exception:  # noqa: BLE001
        _logger.debug(
            "Archive descendant lookup failed for %s; releasing the root only",
            session_id,
            exc_info=True,
            extra={"session_id": session_id},
        )
        descendant_ids = []

    targets = [session_id, *descendant_ids]
    # Freeze resource ownership before any stop request can detach or rebind a
    # session. A quick unarchive may allow a later generation only after this
    # close intent settles; late cleanup must keep addressing the old runner.
    target_conversations: dict[str, Any] = {}
    release_results: dict[str, bool] = {}
    for target_id in targets:
        try:
            conv = await asyncio.to_thread(conversation_store.get_conversation, target_id)
        except Exception:  # noqa: BLE001
            _logger.debug(
                "Archive resource binding lookup failed for %s",
                target_id,
                exc_info=True,
                extra={"session_id": target_id},
            )
            release_results[target_id] = False
            continue
        if conv is not None:
            target_conversations[target_id] = conv
            release_results[target_id] = not bool(conv.runner_id)
        else:
            # A descendant deleted after enumeration has no remaining runtime
            # binding to close.
            release_results[target_id] = True

    await _facade._best_effort_stop(session_id, conversation_store, runner_router)
    root_archive_revision = getattr(target_conversations.get(session_id), "archive_revision", None)
    # The legacy stop path only interrupts work. The runner-owned release
    # endpoint also tears down an idle native pane, SDK harness subprocess,
    # forwarder/app-server, and session router without touching history.
    for target_id in targets:
        try:
            runner_client = await _get_runner_client(
                target_id,
                runner_router,
                conversation=target_conversations.get(target_id),
                for_control=True,
            )
            if runner_client is None:
                continue
            response = await asyncio.wait_for(
                runner_client.post(
                    f"/v1/sessions/{target_id}/cli-retention/release",
                    json={
                        "reason": "archive",
                        "archive_scope_id": session_id,
                        **(
                            {"archive_revision": root_archive_revision}
                            if isinstance(root_archive_revision, int)
                            else {}
                        ),
                    },
                    timeout=_ARCHIVE_SESSION_TEARDOWN_TIMEOUT_S,
                ),
                timeout=_ARCHIVE_SESSION_TEARDOWN_TIMEOUT_S,
            )
            if response.status_code >= 400 and response.status_code != 404:
                release_results[target_id] = False
                _logger.warning(
                    "Runner failed to release archived CLI resources for %s (status=%s body=%s)",
                    target_id,
                    response.status_code,
                    response.text,
                    extra={"session_id": target_id},
                )
            else:
                release_results[target_id] = True
        except Exception:  # noqa: BLE001 — archive stays committed; Host stop is the fallback
            release_results[target_id] = False
            _logger.debug(
                "Archive runner resource release failed for %s",
                target_id,
                exc_info=True,
                extra={"session_id": target_id},
            )

    # Terminate every distinct Host-launched runner in the archived tree after
    # the runner had a chance to clean its session-scoped resources. Descendants
    # may share the root runner, so de-duplicate by (host, runner).
    stopped_bindings: set[tuple[str, str]] = set()
    successfully_stopped_bindings: set[tuple[str, str]] = set()
    for target_id in targets:
        conv = target_conversations.get(target_id)
        if conv is None or not conv.host_id or not conv.runner_id:
            continue
        binding = (conv.host_id, conv.runner_id)
        if binding in stopped_bindings:
            continue
        stopped_bindings.add(binding)
        try:
            runner_in_use = await asyncio.to_thread(
                _runner_has_live_session, conversation_store, conv.runner_id
            )
        except Exception:  # noqa: BLE001 - never stop a runner not proven unused.
            runner_in_use = True
        if runner_in_use:
            continue
        try:
            delivered = await _stop_host_runner_intentionally(
                target_id,
                conv.host_id,
                conv.runner_id,
                host_registry,
                conversation_store,
                host_session_recoverer=host_session_recoverer,
            )
        except Exception:  # noqa: BLE001
            _logger.debug(
                "Archive host-runner teardown failed for %s",
                target_id,
                exc_info=True,
                extra={"session_id": target_id},
            )
            delivered = False
        if delivered:
            successfully_stopped_bindings.add(binding)

    for target_id, conv in target_conversations.items():
        binding = (
            (conv.host_id, conv.runner_id)
            if conv.host_id is not None and conv.runner_id is not None
            else None
        )
        if binding is not None and binding in successfully_stopped_bindings:
            release_results[target_id] = True
    result = all(release_results.get(target_id, False) for target_id in targets)
    # Runs after the runner teardown so the agent isn't left in a deleted cwd.
    if result:
        from omnigent.stores.conversation_store import archive_cascade_members

        if archive_cascade_members(root_conv):
            await asyncio.to_thread(
                conversation_store.complete_archive_descendants,
                session_id,
                root_conv.archive_revision,
            )
        if delete_worktree:
            from omnigent.server.routes._sessions.helpers import (
                remove_archived_tree_worktrees_best_effort,
            )

            await remove_archived_tree_worktrees_best_effort(
                root_conv,
                host_registry=host_registry,
                host_store=host_store,
                project_host_binding_store=project_host_binding_store,
                conversation_store=conversation_store,
                archive_mode=archive_mode or "green_only",
                rebuildable_paths=rebuildable_paths,
            )
        if host_store is not None and sandbox_config is not None:
            archived = await asyncio.to_thread(conversation_store.get_conversation, session_id)
            if (
                archived is not None
                and archived.archived
                and archived.archive_revision == root_conv.archive_revision
            ):
                await stop_archived_session_sandbox(
                    archived, host_store, conversation_store, sandbox_config
                )
    return result


async def _await_archived_turn_end(session_id: str, conversation_store: ConversationStore) -> bool:
    """
    Wait until an archived session's own turn ends, or the wait runs out.

    The status comes from this replica's relay cache, falling back to the row's
    persisted live status, so the wait works on a replica without the tunnel.
    Each poll reads only the session's activity, never its labels. A failed
    read says nothing about the turn, so the wait keeps polling.

    :returns: ``False`` once the session is no longer archived (an Undo), so the
        caller skips the teardown; ``True`` otherwise.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _SELF_ARCHIVE_TURN_WAIT_S
    while True:
        try:
            activity = await asyncio.to_thread(
                conversation_store.get_session_activity, [session_id]
            )
        except Exception:  # noqa: BLE001
            _logger.debug(
                "Self-archive turn check failed for %s; retrying",
                session_id,
                exc_info=True,
                extra={"session_id": session_id},
            )
        else:
            row = activity.get(session_id)
            # A missing row is a deleted session. A store that doesn't report
            # the flag (None) keeps waiting; _archive_stop re-reads it anyway.
            if row is None or row.archived is False:
                return False
            # No relay status here and none persisted says nothing about the
            # turn (the first status write may have failed), so keep waiting.
            known = session_id in _session_status_cache or row.live_status is not None
            if known and _session_status_from_cache(session_id, row.live_status) != "running":
                return True
        if loop.time() >= deadline:
            _logger.warning(
                "Self-archived session %s still running after %ss; tearing it down",
                session_id,
                _SELF_ARCHIVE_TURN_WAIT_S,
                extra={"session_id": session_id},
            )
            return True
        await asyncio.sleep(_SELF_ARCHIVE_TURN_POLL_S)


def _spawn_archive_stop(
    session_id: str,
    conversation_store: ConversationStore,
    runner_router: Any,
    host_registry: Any = None,
    archive_close_coordinator: Any = None,
    *,
    delete_worktree: bool = False,
    archive_mode: str | None = None,
    rebuildable_paths: list[str] | None = None,
    project_host_binding_store: Any = None,
    host_store: HostStore | None = None,
    sandbox_config: ManagedSandboxDeployment | None = None,
    host_session_recoverer: HostSessionRecoverer | None = None,
    after_turn: bool = False,
) -> None:
    """
    Defer :func:`_archive_stop` past the undo grace, as a retained task.

    Archiving pops an Undo pill; undoing it unarchives the session. A stop
    that tore the runner down immediately would leave an unarchived
    session with a dead pane, so the teardown sleeps past the grace
    (``_ARCHIVE_STOP_UNDO_GRACE_S``, wider than the pill) and then re-reads
    the persisted ``archived`` flag, skipping if the session was undone.
    That store re-check is the guard that matters, and it holds across
    replicas.

    Awaiting the stop inline would hold the PATCH for its per-runner
    timeouts (seconds against a wedged runner) even though the archive
    proceeds regardless of the stop's outcome, so it is detached.

    Scheduling here also cancels the session's prior pending stop, so a
    re-archive replaces it rather than leaving two timers; that plus the
    unarchive cancel in :func:`_cancel_pending_archive_stop` covers the
    common same-replica undo without waiting out the grace.

    :param session_id: Session/conversation identifier.
    :param conversation_store: Store for descendant and row lookups.
    :param runner_router: The ``RunnerRouter`` for runner-client
        resolution, or ``None`` in tests / in-process setups.
    :param host_registry: The ``HostRegistry`` tracking live host
        tunnels, or ``None`` when host support is not wired.
    :param archive_close_coordinator: The durable coordinator owning the
        teardown, or ``None`` to run the coordinator-less fallback path.
    :param delete_worktree: Forwarded to :func:`_archive_stop`.
    :param sandbox_config: Forwarded to :func:`_archive_stop`.
    :param project_host_binding_store: Forwarded to :func:`_archive_stop`.
    :param after_turn: Wait for the current turn on the coordinator-less path.
    """
    # Replace any pending stop from an earlier archive of this session.
    _cancel_pending_archive_stop(session_id)

    async def _stop_after_grace() -> None:
        # Resolve through the facade so a test's monkeypatch of the grace
        # constant is honored here.
        from omnigent.server.routes import sessions as _facade

        try:
            await asyncio.sleep(_facade._ARCHIVE_STOP_UNDO_GRACE_S)
            if after_turn and not await _await_archived_turn_end(session_id, conversation_store):
                return
        except asyncio.CancelledError:
            return
        if archive_close_coordinator is not None:
            # The durable coordinator re-reads the row and fences on the archive
            # revision: that is the cross-replica Undo guard on this path.
            # Unregister first so a late Undo cannot cancel the hand-off, then
            # wait on the root expansion so a drain of detached stops covers the
            # whole teardown. The shield keeps a cancelled waiter from cancelling
            # the coordinator-owned task; the coordinator owns its failures.
            _pending_archive_stops.pop(session_id, None)
            with contextlib.suppress(Exception):
                await asyncio.shield(archive_close_coordinator.trigger(session_id))
            return
        # Coordinator-less fallback (tests / in-process setups): honour the
        # durable deferral marker ourselves. A failed re-read is not evidence
        # of idleness, so retry a transient blip; a sustained failure returns
        # without stopping — never kill a session whose state we could not
        # read, a later lifecycle event reaps it.
        # A wait binds to one revision: after a cross-replica re-archive the
        # loop re-reads and waits again for the new revision's own idleness.
        idle_waited_revision: int | None = None
        while True:
            row: Any = None
            for _attempt in range(_ARCHIVE_STOP_LOOKUP_ATTEMPTS):
                try:
                    row = await asyncio.to_thread(conversation_store.get_conversation, session_id)
                    break
                except Exception:  # noqa: BLE001
                    if _attempt + 1 >= _ARCHIVE_STOP_LOOKUP_ATTEMPTS:
                        _logger.warning(
                            "Archive deferral lookup failed for %s after %d attempts; "
                            "leaving the runner (reaped by a later lifecycle event)",
                            session_id,
                            _ARCHIVE_STOP_LOOKUP_ATTEMPTS,
                            exc_info=True,
                            extra={"session_id": session_id},
                        )
                        return
                    await asyncio.sleep(_ARCHIVE_STOP_LOOKUP_RETRY_S)
            if row is None or not row.archived:
                return
            revision = row.archive_revision
            if _archive_idle_deferred(row) and revision != idle_waited_revision:
                await _wait_for_archive_idle(session_id, revision, conversation_store)
                idle_waited_revision = revision
                continue
            break
        _archive_close_intents.add(session_id)
        try:
            await _archive_stop(
                session_id,
                conversation_store,
                runner_router,
                host_registry,
                delete_worktree=delete_worktree,
                archive_mode=archive_mode,
                rebuildable_paths=rebuildable_paths,
                project_host_binding_store=project_host_binding_store,
                host_store=host_store,
                sandbox_config=sandbox_config,
                host_session_recoverer=host_session_recoverer,
            )
        finally:
            _archive_close_intents.discard(session_id)

    task = asyncio.create_task(_stop_after_grace())
    _pending_archive_stops[session_id] = task
    _detached_stop_tasks.add(task)

    def _done(t: asyncio.Task[None]) -> None:
        _detached_stop_tasks.discard(t)
        # Clear the map entry only if it still points at this task — a
        # re-archive may have already replaced it.
        if _pending_archive_stops.get(session_id) is t:
            del _pending_archive_stops[session_id]

    task.add_done_callback(_done)


def _cancel_pending_archive_stop(session_id: str) -> None:
    """
    Cancel a session's pending deferred archive stop if it hasn't fired.

    Called when a session is unarchived (Undo, or an explicit unarchive)
    and when a re-archive supersedes an earlier one, so the common
    same-replica undo keeps the runner alive without waiting out the
    grace. A no-op when none is pending or it already ran. Cancelling only
    reaches the grace sleep: once :func:`_archive_stop` begins the teardown
    it unregisters itself, so this can't interrupt a stop in flight. The
    persisted-flag re-check in :func:`_archive_stop` covers the case a
    cross-replica Undo can't reach this in-memory timer.

    :param session_id: Session/conversation identifier.
    """
    task = _pending_archive_stops.pop(session_id, None)
    if task is not None:
        task.cancel()


async def _fence_archive_tree(
    session_id: str,
    revision: int,
    conversation_store: ConversationStore,
    runner_router: Any,
    *,
    archived: bool,
) -> None:
    """Tell every currently reachable target one revision's archive state."""
    try:
        descendant_ids = await _collect_descendant_conversation_ids(conversation_store, session_id)
    except Exception:  # noqa: BLE001 - a later user event carries the same revision.
        descendant_ids = []
    for target_id in [session_id, *descendant_ids]:
        try:
            conversation = await asyncio.to_thread(conversation_store.get_conversation, target_id)
            if conversation is None or conversation.runner_id is None:
                continue
            runner_client = await _get_runner_client(
                target_id,
                runner_router,
                conversation=conversation,
            )
            if runner_client is None:
                continue
            await runner_client.post(
                f"/v1/sessions/{target_id}/cli-retention/archive-state",
                json={
                    "archive_scope_id": session_id,
                    "archive_revision": revision,
                    "archived": archived,
                },
                timeout=10.0,
            )
        except Exception:  # noqa: BLE001 - first later event repeats the versioned state.
            _logger.debug(
                "Could not %s archive runtime fence for %s",
                "apply" if archived else "clear",
                target_id,
                exc_info=True,
                extra={"session_id": target_id},
            )


def _spawn_archive_unfence(
    session_id: str,
    revision: int,
    conversation_store: ConversationStore,
    runner_router: Any,
) -> None:
    """Clear Runner archive fences without delaying the unarchive response."""
    task = asyncio.create_task(
        _fence_archive_tree(
            session_id,
            revision,
            conversation_store,
            runner_router,
            archived=False,
        ),
        name=f"archive-cli-unfence:{session_id}",
    )
    _detached_stop_tasks.add(task)
    task.add_done_callback(_detached_stop_tasks.discard)


def _spawn_archive_fence(
    session_id: str,
    revision: int,
    conversation_store: ConversationStore,
    runner_router: Any,
) -> None:
    """Set Runner archive fences without delaying the archive response."""
    task = asyncio.create_task(
        _fence_archive_tree(
            session_id,
            revision,
            conversation_store,
            runner_router,
            archived=True,
        ),
        name=f"archive-cli-fence:{session_id}",
    )
    _detached_stop_tasks.add(task)
    task.add_done_callback(_detached_stop_tasks.discard)


def _labels_for_viewer(labels: dict[str, str], user_id: str | None) -> dict[str, str]:
    """
    Collapse the dynamic-suffix label families to their canonical bare keys.

    Two families are stored under indexed/per-user keys but presented on the
    wire as one bare key, so the client reads the same key it writes:

    - Pins are stored per-user as ``omnigent.pinned.<user>`` (see
      :func:`pinned_label_key`); we present a single ``omnigent.pinned`` set iff
      THIS viewer pinned the session, and drop every ``omnigent.pinned.*`` key.
      That keeps the per-user dimension server-side and stops other users' pins
      from bloating the payload.
    - Mutes are per-user like pins: ``omnigent.muted`` is set iff THIS viewer
      muted the session.
    - Sandbox repos are stored one per repo as ``omnigent.sandbox.repo.<index>``
      (avoiding the 256-char label-value cap); we present the canonical
      ``omnigent.sandbox.repo`` as the space-joined list so clients that read
      the bare key (e.g. the fork dialog) see every repo.

    The artifact-link secret (``ARTIFACT_LINK_KEY_LABEL``) is never presented:
    it keys every artifact URL of the session, so a viewer holding it could
    forge links.

    :param labels: The stored conversation labels.
    :param user_id: The requesting viewer, or ``None`` in single-user mode.
    :returns: A copy with the pin and sandbox-repo families collapsed to their
        canonical bare keys, and server-secret keys removed.
    """
    labels = drop_server_secret_labels(labels)
    from omnigent.stores.conversation_store import FAMILY_PIN_LABEL_PREFIX

    my_key = pinned_label_key(user_id)
    my_pin = labels.get(my_key)
    my_mute = labels.get(muted_label_key(user_id))
    repos = read_managed_repo_workspaces(labels)
    cleaned = {
        k: v
        for k, v in labels.items()
        if not k.startswith(FAMILY_PIN_LABEL_PREFIX)
        and not k.startswith(PROFILE_LABEL_PREFIX)
        and k != PINNED_LABEL_KEY
        and not k.startswith(f"{PINNED_LABEL_KEY}.")
        and k != MUTED_LABEL_KEY
        and not k.startswith(f"{MUTED_LABEL_KEY}.")
        and k != MANAGED_REPO_LABEL_KEY
        and not k.startswith(f"{MANAGED_REPO_LABEL_KEY}.")
    }
    if my_pin is not None:
        cleaned[PINNED_LABEL_KEY] = my_pin
    if my_mute is not None:
        cleaned[MUTED_LABEL_KEY] = my_mute
    if repos:
        cleaned[MANAGED_REPO_LABEL_KEY] = " ".join(repos)
    return cleaned


def _build_session_list_item(
    conv: Conversation,
    *,
    agent_names_by_id: Mapping[str, str | None],
    grants: list[SessionPermission],
    user_id: str | None,
    user_is_admin: bool,
    permissions_enabled: bool,
    pending_count: int,
    child_pending_count: int = 0,
    pending_key: str | None = None,
    child_session_ids: list[str],
    comments_fingerprint: CommentsFingerprint | None,
    activity_unverified_child_ids: set[str] | None = None,
    agent_template_ids: Mapping[str, str] | None = None,
    last_message_preview: str | None = None,
    keep_warm_harnesses: Mapping[tuple[str | None, str | None, str | None], str | None]
    | None = None,
    cold_after_by_session: Mapping[str, int | None] | None = None,
    harness: str | None = None,
    pull_request: SessionPullRequestSummary | None = None,
    pull_requests_synced: bool | None = None,
) -> SessionListItem:
    """
    Assemble one :class:`SessionListItem` from a conversation row and
    pre-fetched batch data.

    Single source of truth for the list-item shape, shared by the
    ``GET /v1/sessions`` page builder and the ``WS /v1/sessions/updates``
    push stream so the two never drift. The caller is responsible for
    batching the permission grants, agent names, and pending-elicitation
    counts across the whole set and passing the per-conversation slice
    here.

    :param conv: The persisted conversation entity. Must have a
        non-``None`` ``agent_id`` (i.e. be a session, not a plain
        conversation) — the caller filters these out beforehand.
    :param agent_names_by_id: Map from agent id to display name, as
        returned by ``agent_store.get_names()``,
        e.g. ``{"ag_abc": "research-agent"}``.
    :param grants: All permission grants for this conversation, as
        returned by ``permission_store.list_for_sessions()[conv.id]``.
        Empty list when permissions are disabled.
    :param user_id: The authenticated requesting user, or ``None`` when
        unauthenticated / permissions disabled,
        e.g. ``"alice@example.com"``.
    :param user_is_admin: Whether ``user_id`` holds the admin flag, from
        a single ``permission_store.is_admin()`` call made once for the
        whole batch.
    :param permissions_enabled: ``True`` when a permission store is
        wired; gates owner/level population to mirror ``list_sessions``.
    :param pending_count: Number of outstanding elicitations for this
        conversation, from ``pending_elicitations.counts_for()``.
    :param child_pending_count: Number of outstanding elicitations on
        this conversation's live direct children, summed per child with
        the same persisted-row fallback as ``pending_count`` and
        filtered to live child runners by the caller.
    :param pending_key: Opaque key identifying this row's outstanding
        prompts (own plus counted live children), from
        :func:`_pending_elicitation_key`. ``None`` when none are
        indexed.
    :param child_session_ids: Direct sub-agent children for this
        conversation, as returned by
        ``conversation_store.list_child_conversation_ids_by_parent()``.
    :param comments_fingerprint: Change-detection summary of this
        conversation's review comments, from
        ``comment_store.get_comments_fingerprints()[conv.id]``. ``None``
        when the conversation has no comments or no comment store is
        wired — emitted as ``comments_count=0`` /
        ``comments_updated_at=None`` so the two states look identical
        on the wire.
    :param last_message_preview: Single-line excerpt of the newest
        visible message, or ``None`` when the list request did not ask
        for previews.
    :param keep_warm_harnesses: Optional lookup from ``(agent_id,
        harness_override, sub_agent_name)`` to the resolved harness, used
        for cache state and unsupported-source reasons. ``None`` skips
        the harness lookup.
    :param cold_after_by_session: Optional map from conversation id to the
        agent's idle seconds to cold (``0`` = never cold); rows missing from
        it keep the per-family rule. ``None`` skips the lookup entirely.
    :param harness: Resolved session harness from the batch's cached agent specs.
    :param pull_request: The conversation's first linked pull request,
        from the server's PR store; ``None`` when it has none.
    :param pull_requests_synced: Whether the server has imported the
        conversation's PRs, or ``None`` without PR storage.
    :returns: The assembled :class:`SessionListItem`.
    """
    # ``conv.agent_id`` is guaranteed non-None by the caller (sessions
    # only); assert for the type checker without a runtime branch.
    assert conv.agent_id is not None
    level = _permission_level_from_grants(user_id, grants, user_is_admin)
    owner = _owner_from_grants(grants) if permissions_enabled else None
    # Owner-only, and the public link doesn't count: deployments can make every
    # new session public by default, which would mark every row.
    shared_with_others = (
        any(g.user_id not in (owner, RESERVED_USER_PUBLIC) for g in grants)
        if owner is not None and owner == user_id
        else None
    )
    # Per-viewer read tracking, embedded so the client hydrates the unread
    # dots straight from the list (no separate fetch). Built per-user here —
    # `user_id` is the requesting caller, never broadcast to other viewers.
    viewer_last_seen, viewer_unread = _read_state_entry(user_id, conv.id)
    own_activity_unverified = conv.labels.get(_SUBAGENT_ACTIVITY_UNVERIFIED_LABEL_KEY) == "true"
    own_status = (
        "idle"
        if own_activity_unverified
        else _session_status_from_cache(conv.id, conv.live_status)
    )
    derived_status = _list_status_with_starting(
        (
            "idle"
            if own_activity_unverified
            else _session_status_with_child_rollup(
                conv.id,
                child_session_ids,
                conv.live_status,
                activity_unverified_child_ids,
            )
        ),
        conv.id,
    )
    # Only this session's own turn refreshes its provider cache; a child's
    # activity rolls up into ``status`` but must not read as busy here.
    busy = own_status in ("running", "waiting")
    now = now_epoch()
    warm_harness = (
        keep_warm_harnesses.get((conv.agent_id, conv.harness_override, conv.sub_agent_name))
        if keep_warm_harnesses is not None
        else None
    )
    warm_family = keep_warm_family_for_harness(warm_harness)
    warm_reason = warm_state_reason_for_harness(warm_harness)
    return SessionListItem(
        id=conv.id,
        agent_id=conv.agent_id,
        agent_name=agent_names_by_id.get(conv.agent_id),
        harness=harness,
        agent_template_id=(agent_template_ids or {}).get(conv.agent_id),
        status=derived_status,
        foreground_status=own_status,
        background_activity_count=_session_background_activity_count(
            conv.id,
            child_session_ids,
            conv.live_status,
            activity_unverified_child_ids,
        ),
        goal_state=(
            cast(Literal["active", "paused"], conv.labels[_GOAL_STATE_LABEL_KEY])
            if conv.labels.get(_GOAL_STATE_LABEL_KEY) in {"active", "paused"}
            else None
        ),
        created_at=conv.created_at,
        updated_at=conv.updated_at,
        archived_at=conv.archived_at,
        title=title_without_closed_marker(conv.title),
        # Collapse per-user pin keys to the canonical bare key for this viewer
        # (never leak another user's pin key), then add the closed marker.
        labels=labels_with_closed_status(_labels_for_viewer(conv.labels, user_id), conv.title),
        runner_id=conv.runner_id,
        host_id=conv.host_id,
        reasoning_effort=conv.reasoning_effort,
        permission_level=level,
        owner=owner,
        external_session_id=conv.external_session_id,
        shared_with_others=shared_with_others,
        # The persisted row count is a CROSS-REPLICA mirror: the replica
        # holding the runner's tunnel writes it, and a replica that doesn't
        # hold it falls back to the row (max() prefers "shows the parked
        # approval" whichever side lags). That fallback only makes sense for
        # a runner-bound session — an unbound session (no runner_id) has no
        # tunnel on any replica, so the local in-memory index is
        # authoritative and the row (an async mirror that lags a resolve's
        # decrement) must not override it. Gating on runner_id keeps the
        # cross-replica fallback where it's needed while making the unbound
        # path index-only and free of the persist-lag race.
        pending_elicitations_count=pending_elicitations.display_count(
            conv.id,
            (
                max(pending_count, conv.pending_elicitation_count or 0)
                if conv.runner_id is not None
                else pending_count
            ),
        ),
        child_pending_elicitations_count=child_pending_count,
        pending_elicitation_key=pending_key,
        background_work_running=conv.background_work_running is True,
        blocked_on=_blocked_on_for(conv.id, conv.blocked_on),
        workspace=conv.workspace,
        worktree=conv.worktree,
        git_branch=conv.git_branch,
        archived=conv.archived,
        comments_count=comments_fingerprint.count if comments_fingerprint else 0,
        comments_updated_at=(
            comments_fingerprint.last_updated_at if comments_fingerprint else None
        ),
        viewer_last_seen=viewer_last_seen,
        viewer_unread=viewer_unread,
        # Transient; set by the store only on a content search. The WS
        # push-stream path leaves it None (no query in flight there).
        search_snippet=conv.search_snippet,
        search_match_count=conv.search_match_count,
        search_match=(
            SessionSearchMatch(
                item_id=conv.search_item_id,
                response_id=conv.search_response_id,
                created_at=conv.search_item_created_at,
                snippet=conv.search_snippet,
            )
            if conv.search_item_id is not None
            and conv.search_response_id is not None
            and conv.search_item_created_at is not None
            and conv.search_snippet is not None
            else None
        ),
        parent_session_id=conv.parent_conversation_id,
        project_id=conv.project_id,
        last_message_preview=last_message_preview,
        warm_state=None
        if warm_reason
        else warm_state_for_labels(
            conv.labels,
            archived=bool(conv.archived),
            busy=busy,
            now=now,
            family=warm_family,
            cold_after_s=(
                cold_after_by_session.get(conv.id) if cold_after_by_session is not None else None
            ),
        ),
        warm_state_reason=warm_reason,
        keep_warm=keep_warm_status_from_labels(conv.labels, archived=bool(conv.archived), now=now),
        pull_request=pull_request,
        pull_requests_synced=pull_requests_synced,
    )


def _publish_subtree_cost_to_ancestors(
    conv_store: ConversationStore,
    session_id: str,
    conv: Conversation | None = None,
) -> None:
    """
    Re-publish each ancestor's subtree-summed cost after a child usage update.

    A sub-agent's spend is persisted on its own child conversation, so an
    ancestor's stored ``session_usage`` doesn't move when the child spends —
    yet the ancestor's displayed "Session cost" reads its own number, so a
    parent's badge would never reflect a running sub-agent. (The policy gate
    already reads the subtree sum via :func:`load_session_usage`; this is the
    display side.) For each ancestor of *session_id*, recompute its subtree
    priced cost and publish a ``session.usage`` event carrying it.

    One tree load serves the whole walk. Every ancestor of this session is in
    the same tree, so both the chain and each ancestor's sum are derived from
    one set of freshly-read rows — previously each ancestor paged the tree
    again, and the chain came from a conversation row that may have been read
    before a concurrent delete/recreate moved this session elsewhere.

    Sync (does store reads + SSE fan-out); call via
    :func:`asyncio.to_thread`, mirroring the elicitation ancestor-publish
    helpers. ``session_stream.publish`` is safe to call from a worker thread.

    :param conv_store: Store used to load the tree.
    :param session_id: The child session whose usage just changed, e.g.
        ``"conv_child123"``.
    :param conv: The child's already-loaded conversation row, when the caller
        holds one. Only its ``root_conversation_id`` is used, and only as a
        hint: :func:`load_session_tree` verifies the tree it names actually
        contains this session and resolves the root itself when it does not.
        The parameter belongs to this function, not to whichever caller first
        needed it, so that no caller can be removed and leave a signature
        behind that its remaining callers already depend on.
    :returns: None.
    """
    tree = load_session_tree(
        session_id,
        conv_store,
        conv.root_conversation_id if conv is not None else None,
    )
    _publish_ancestor_subtree_costs(tree, session_id)


def _publish_ancestor_subtree_costs(tree: list[Conversation], session_id: str) -> None:
    """
    Publish each ancestor's subtree cost from an already-loaded spawn tree.

    The store-free half of :func:`_publish_subtree_cost_to_ancestors`, for a
    usage flush that has just loaded this session's tree to sum its own
    subtree: reusing that tree keeps a flush to one tree load, which dominates
    its cost on a large spawn tree. Whether the session has ancestors at all
    is read from *tree*, never from a row the caller holds, because a stale
    row can name a parent the session no longer has. A top-level session
    publishes nothing.

    Sync (sums the tree once per ancestor + SSE fan-out); call via
    :func:`asyncio.to_thread`.

    :param tree: The session's spawn tree as returned by
        :func:`load_session_tree` or :func:`load_session_usage_and_tree`,
        which verify that it is the tree the session currently belongs to.
    :param session_id: The session whose usage just changed, e.g.
        ``"conv_child123"``.
    :returns: None.
    """
    for ancestor_id in ancestor_ids_from_tree(tree, session_id):
        ancestor_usage = _sum_subtree_usage(tree, ancestor_id)
        subtree_cost = _priced_cost_for_display(ancestor_usage)
        usage_by_model = _usage_by_model_for_display(ancestor_usage)
        if subtree_cost is None and usage_by_model is None:
            # Ancestor's subtree has no priced cost or token usage yet —
            # leave its badge showing "—"/its snapshot value rather than
            # emit $0.00.
            continue
        payload: dict[str, Any] = {
            "type": "session.usage",
            "conversation_id": ancestor_id,
        }
        if subtree_cost is not None:
            payload["total_cost_usd"] = subtree_cost
        if cost_display_hidden():
            payload["cost_hidden"] = True
        if usage_by_model is not None:
            payload["usage_by_model"] = usage_by_model
        event = SessionUsageEvent(**payload)
        session_stream.publish(ancestor_id, event.model_dump(exclude_none=True))


def _agent_costs(tree: Sequence[SpawnTreeUsage], session_id: str) -> list[AgentCost]:
    """
    Display costs for *session_id* and its descendants from one loaded tree.

    An agent's cost is its priced subtree total, the figure its own session
    displays. An agent with nothing priced instead gets the display-only
    ``subagent_costs_usd`` estimate of its nearest ancestor that reported one
    (a Claude session reports its nested sub-agents too), which no total sums.

    :param tree: The whole spawn tree, from
        :meth:`ConversationStore.list_spawn_tree_usage`.
    :param session_id: Subtree root to report, e.g. ``"conv_abc123"``.
    :returns: One :class:`AgentCost` per subtree member, in tree order.
    """
    by_id = {row.id: row for row in tree}
    children: dict[str, list[SpawnTreeUsage]] = {}
    for row in tree:
        if row.parent_conversation_id is not None:
            children.setdefault(row.parent_conversation_id, []).append(row)
    # One depth-first walk of the whole tree (cycle-safe). A row is another's
    # ancestor exactly when its entry/exit ticks enclose the other's, and rows
    # exit after all their descendants.
    enter: dict[str, int] = {}
    leave: dict[str, int] = {}
    exits: list[SpawnTreeUsage] = []
    pending = [(row, False) for row in tree if row.parent_conversation_id not in by_id]
    while pending:
        row, done = pending.pop()
        if done:
            leave[row.id] = len(enter) + len(leave)
            exits.append(row)
        elif row.id not in enter:
            enter[row.id] = len(enter) + len(leave)
            pending.append((row, True))
            pending.extend((child, False) for child in children.get(row.id, ()))

    def is_ancestor(outer: str, inner: str) -> bool:
        return (
            outer in leave
            and inner in leave
            and enter[outer] < enter[inner]
            and leave[inner] < leave[outer]
        )

    totals: dict[str, float] = {}
    for row in exits:
        cost = _priced_cost_for_display(row.session_usage)
        if cost is not None:
            totals[row.id] = totals.get(row.id, 0.0) + cost
        parent_id = row.parent_conversation_id
        if row.id in totals and parent_id is not None and parent_id in by_id:
            totals[parent_id] = totals.get(parent_id, 0.0) + totals[row.id]
    # Each child's estimate from its nearest reporting ancestor (latest entry tick).
    estimates: dict[str, tuple[int, float]] = {}
    for row in tree:
        reported = row.session_usage.get("subagent_costs_usd")
        if not isinstance(reported, dict):
            continue
        for child_id, estimate in reported.items():
            if is_ancestor(row.id, child_id) and enter[row.id] > estimates.get(child_id, (-1,))[0]:
                estimates[child_id] = (enter[row.id], estimate)
    return [
        AgentCost(
            id=row.id,
            cost_usd=totals.get(row.id),
            estimated_cost_usd=(
                estimates[row.id][1]
                if row.id not in totals and row.id in estimates and not cost_display_hidden()
                else None
            ),
        )
        for row in tree
        if row.id == session_id or is_ancestor(session_id, row.id)
    ]


class _UnresolvedHarness:
    """Sentinel: the caller has not resolved the session harness yet."""


_UNRESOLVED_HARNESS = _UnresolvedHarness()


def _build_session_response(
    conv: Conversation,
    items: list[ConversationItem],
    status: Literal["idle", "running", "waiting", "failed"],
    permission_level: int | None = None,
    background_task_count: int | None = None,
    background_tasks: list[BackgroundTaskInfo] | None = None,
    llm_model: str | None = None,
    context_window: int | None = None,
    last_total_tokens: int | None = None,
    last_task_error: dict[str, str] | None = None,
    agent_name: str | None = None,
    runner_online: bool | None = None,
    host_online: bool | None = None,
    host_resumable: bool = False,
    pending_elicitation_events: list[dict[str, Any]] | None = None,
    subtree_usage: dict[str, Any] | None = None,
    model_options: list[dict[str, Any]] | None = None,
    viewer_id: str | None = None,
    agent_store: AgentStore | None = None,
    agent_cache: AgentCache | None = None,
    conv_store: ConversationStore | None = None,
    cold_after_s: int | None = None,
    agent: Agent | None = None,
    background_agents: list[BackgroundTaskInfo] | None = None,
    harness: str | _UnresolvedHarness | None = _UNRESOLVED_HARNESS,
) -> SessionResponse:
    """
    Build a :class:`SessionResponse` from store-side entities.

    ``status`` is derived from the conversation's tasks by the
    caller via :func:`_derive_session_lifecycle` — the conversation
    row itself owns no lifecycle column.

    :param conv: The persisted conversation entity.
    :param items: Committed conversation items in chronological
        order, each a :class:`ConversationItem`.
    :param status: Derived session lifecycle status,
        e.g. ``"running"``.
    :param background_task_count: Background shells still running as of the
        last status edge (claude-native), so a reload re-shows "N shells
        still running" even after the session settles to ``"idle"``. ``None``
        when none are tracked.
    :param background_tasks: Per-shell detail for that tally, so a reload can
        restore it. ``None`` when none are tracked.
    :param background_agents: Background agents a finished claude-native turn
        left running while its session waits on them (the snapshot *status*
        still reads ``"running"``). ``None`` otherwise.
    :param permission_level: The requesting user's numeric level
        on this session (1=read, 2=edit, 3=manage), or ``None``
        when permissions are disabled.
    :param runner_online: Session-scoped liveness for the bound
        runner/host, e.g. ``False`` for a dead tunneled runner.
        ``None`` when no lookup is wired.
    :param llm_model: The LLM model identifier from the bound
        agent's spec, e.g. ``"anthropic/claude-sonnet-4-6"``.
        ``None`` when not available.
    :param context_window: Context window size in tokens looked up
        from litellm server-side, e.g. ``200_000``. ``None`` when
        the model is not in litellm's registry.
    :param last_total_tokens: Total token count (input + output) from
        the most recently completed task's usage, e.g. ``45231``.
        ``None`` when no task has completed yet. Lets clients seed
        their context-ring on conversation resume without waiting for
        the next ``response.completed`` SSE event.
    :param last_task_error: Error dict from the most recently failed
        task, e.g. ``{"code": "executor_error", "message": "..."}``.
        ``None`` when ``status`` is not ``"failed"`` or the task has
        no stored error.
    :param agent_name: Human-readable agent name, e.g.
        ``"research-agent"``. ``None`` when the agent row is not
        available at snapshot-build time.
    :param runner_online: Strict runner reachability — ``True`` iff a
        runner tunnel is currently registered for this session (see
        :class:`SessionLiveness`). ``None`` when the caller has no
        liveness lookup wired (e.g. focused tests), in which case the
        field is omitted from the API projection.
    :param host_online: Whether the session's host tunnel is live, or
        ``None`` when the session has no ``host_id`` or no lookup is
        wired (see :class:`SessionLiveness`). Used only to decide what
        the open view shows when ``runner_online`` is ``False``.
    :param pending_elicitation_events: Optional precomputed
        outstanding elicitation events. ``None`` reads only the
        current session's entries from the pending-elicitations index.
    :param subtree_usage: Precomputed subtree usage dict (this session
        plus its sub-agent descendants, from
        :func:`load_session_usage`), used to display a cost that
        includes sub-agents, e.g. ``{"total_cost_usd": 11.19}``.
        ``None`` falls back to this conversation's own ``session_usage``
        (correct for childless sessions). Passed by the snapshot path;
        other callers omit it.
    :param model_options: Runner-owned native model picker options,
        e.g. ``[{"id": "gpt-5.5", "displayName": "GPT-5.5"}]``.
        ``None`` is treated as ``[]``.
    :param agent_store: Optional store used to resolve the session harness.
    :param agent_cache: Optional cache used to load the session harness spec.
    :param conv_store: Optional store used to resolve a child session's
        effective placement (nearest ancestor's host / cwd / branch). The
        caller supplies it so the ancestor walk runs on this builder's
        worker thread; ``None`` leaves the effective placement fields null.
    :param cold_after_s: The session agent's idle seconds to cold (``0`` =
        never cold), or ``None`` for the per-family keep-warm rule.
    :param harness: The session harness when the caller already resolved it,
        e.g. ``"claude-sdk"``; resolved here from the agent spec otherwise.
    :param agent: The bound agent row when the caller already read it, so the
        harness resolution does not read it again.
    :returns: The :class:`SessionResponse` for the API.
    :raises OmnigentError: If ``conv.agent_id`` is ``None``.
    """
    if conv.agent_id is None:
        raise OmnigentError(
            "Session has no agent binding",
            code=ErrorCode.INTERNAL_ERROR,
        )
    # Only sub-agent sessions report placement; the ancestor walk reads the
    # store, so it runs here on the caller's worker thread.
    effective_placement = (
        _effective_placement(
            conv,
            _inherited_placement(conv_store, conv.parent_conversation_id),
        )
        if conv.parent_conversation_id is not None and conv_store is not None
        else Placement(None, None, None)
    )
    # Usage to display for this node: the SUBTREE total (this session + its
    # sub-agents) when the caller computed it, else this conversation's own
    # usage. Shared by the cost indicator and the per-model breakdown so
    # both read the same numbers.
    display_usage = subtree_usage if subtree_usage is not None else (conv.session_usage or {})
    if isinstance(harness, _UnresolvedHarness):
        harness = _resolve_harness(
            conv, agent_store=agent_store, agent_cache=agent_cache, agent=agent
        )
    from omnigent.harnesses.codex_native.side_chat import is_side_chat_child
    from omnigent.server.scheduled.harness_settings import session_permission_mode

    native_usage_baseline = None
    if harness in ("pi-native", "claude-native") or (
        _is_codex_native_subagent(conv) and is_side_chat_child(conv.labels)
    ):
        own_usage = conv.session_usage or {}
        cached = int(own_usage.get("cache_read_input_tokens", 0) or 0)
        # Claude-native stores Claude Code's own billing total, so it is always complete.
        cost_complete = harness == "claude-native" or own_usage.get("native_cost_complete") is True
        native_usage_baseline = NativeUsageBaseline(
            cumulative_input_tokens=int(own_usage.get("input_tokens", 0) or 0) + cached,
            cumulative_output_tokens=int(own_usage.get("output_tokens", 0) or 0),
            cumulative_cache_read_input_tokens=cached,
            cumulative_cost_usd=own_usage.get("total_cost_usd") if cost_complete else None,
        )
    # Collapse per-user pin keys to the canonical bare key for this viewer, so
    # the snapshot never carries another user's pin key (see _labels_for_viewer).
    labels = labels_with_closed_status(_labels_for_viewer(conv.labels, viewer_id), conv.title)
    reading = context_reading_from_labels(conv.labels)
    auto_compact_token_limit = reading["auto_compact_token_limit"] if reading else None
    if reading is not None:
        context_window = reading["context_window"]
    provider_usage_limits = conv.provider_usage_limits
    raw_provider_usage_limits = conv.labels.get(_LAST_PROVIDER_USAGE_LIMITS_LABEL_KEY)
    if provider_usage_limits is None and isinstance(raw_provider_usage_limits, str):
        # Split-DB deployments migrate metadata and labels through separate
        # connections, so Alembic cannot backfill the legacy label there. Read
        # it compatibly until the next Host report writes first-class metadata.
        provider_usage_limits = parse_provider_usage_limits_snapshot_json(
            raw_provider_usage_limits,
            repair_clipped_label=True,
        )
    # Restore terminal access for older custom native sessions. Child mirrors
    # can inherit the parent's harness without owning a terminal of their own.
    if conv.parent_conversation_id is None and (
        agent_name in (_CLAUDE_NATIVE_MODEL, _CODEX_NATIVE_MODEL)
        or native_coding_agent_for_harness(harness) is not None
    ):
        labels = {**labels, _CLAUDE_NATIVE_UI_LABEL_KEY: _CLAUDE_NATIVE_UI_LABEL_VALUE}
    busy = status in ("running", "waiting")
    now = now_epoch()
    warm_reason = warm_state_reason_for_harness(harness)
    permission_tier = None
    permission_tier_revision = None
    permission_tier_state = None
    permission_tiers_capability = False
    from omnigent.server.permission_tiers import (
        PERMISSION_CAPABILITY_LABEL_KEY,
        PERMISSION_CAPABILITY_VALUE,
        is_acp_permission_harness,
        legacy_permission_tier,
        permission_tier_active,
        read_permission_state,
    )

    if harness == "antigravity-native":
        from omnigent.harnesses.antigravity_native.bridge import resolve_agy_permission_tier

        confirmed = read_permission_state(conv.labels, harness=harness)
        permission_tier = resolve_agy_permission_tier(conv.labels, conv.terminal_launch_args or [])
        permission_tier_revision = confirmed.revision
        permission_tier_state = confirmed.status
        permission_tiers_capability = True
    elif permission_tier_active(harness, conv.labels):
        assert harness is not None
        try:
            confirmed = read_permission_state(conv.labels, harness=harness)
        except (ValueError, TypeError, json.JSONDecodeError):
            try:
                permission_tier = legacy_permission_tier(
                    harness=harness,
                    labels=conv.labels,
                    launch_args=conv.terminal_launch_args or [],
                )
            except ValueError:
                permission_tier = None
            permission_tier_state = "ready"
        else:
            permission_tier = confirmed.tier
            permission_tier_revision = confirmed.revision
            permission_tier_state = confirmed.status
            permission_tiers_capability = (
                conv.labels.get(PERMISSION_CAPABILITY_LABEL_KEY) == PERMISSION_CAPABILITY_VALUE
            )
    from omnigent.server.model_resolution import session_model_display
    from omnigent.server.routes._session_create_validation import session_acp_harness
    from omnigent.server.session_choice_runtime import choice_record

    model_display = session_model_display(
        conv.labels,
        conv.model_override,
        conv.reported_model,
        harness=harness,
    )

    return SessionResponse(
        id=conv.id,
        session_prompt=conv.session_prompt,
        agent_id=conv.agent_id,
        agent_template_id=(
            getattr(agent_store, "get_template_ids", lambda _ids: {})([conv.agent_id]).get(
                conv.agent_id
            )
            if agent_store is not None and conv.agent_id is not None
            else None
        ),
        agent_name=agent_name,
        status=status,
        blocked_on=_blocked_on_for(conv.id, conv.blocked_on),
        background_agents=background_agents or None,
        background_task_count=background_task_count,
        background_tasks=background_tasks,
        created_at=conv.created_at,
        updated_at=conv.updated_at,
        archived_at=conv.archived_at,
        archive_revision=conv.archive_revision,
        title=title_without_closed_marker(conv.title),
        labels=labels,
        session_choice=choice_record(conv),
        sandbox_profile=public_profile(conv.labels),
        runner_id=conv.runner_id,
        host_id=conv.host_id,
        runner_online=runner_online,
        host_online=host_online,
        host_resumable=host_resumable,
        effective_host_id=effective_placement.host_id,
        effective_cwd=effective_placement.cwd,
        effective_git_branch=effective_placement.git_branch,
        reasoning_effort=conv.reasoning_effort,
        items=[annotate_handover_note(item, conv) for item in items],
        permission_level=permission_level,
        sub_agent_name=conv.sub_agent_name,
        kind=conv.kind,
        parent_session_id=conv.parent_conversation_id,
        root_conversation_id=conv.root_conversation_id,
        llm_model=llm_model,
        harness=harness,
        harness_namespace=(
            session_acp_harness(conv, agent_store, agent_cache)
            if is_acp_permission_harness(harness)
            else None
        ),
        permission_tier=permission_tier,
        permission_tier_revision=permission_tier_revision,
        permission_tier_state=permission_tier_state,
        permission_tiers_capability=permission_tiers_capability,
        permission_mode=session_permission_mode(conv, harness) if harness else None,
        model_override=conv.model_override,
        requested=model_display.requested,
        launched=model_display.launched,
        running=model_display.running,
        cost_control_mode_override=conv.cost_control_mode_override,
        subagent_routing_override=conv.subagent_routing_override,
        share_workspace_files=conv.share_workspace_files,
        context_window=context_window,
        auto_compact_token_limit=auto_compact_token_limit,
        provider_usage_limits=provider_usage_limits,
        last_total_tokens=last_total_tokens,
        # Seed the client's cost indicator on resume. Uses the SUBTREE
        # total (this session + its sub-agents) when the caller computed
        # it, so a parent's badge reflects its sub-agents' spend; falls
        # back to this conversation's own usage otherwise. A priced
        # cumulative total, or None (rendered "—") when never priced.
        total_cost_usd=_priced_cost_for_display(display_usage),
        cost_hidden=True if cost_display_hidden() else None,
        # Per-model breakdown over the same subtree usage. None (omitted)
        # when no per-model usage was recorded.
        usage_by_model=_usage_by_model_for_display(display_usage),
        native_usage_baseline=native_usage_baseline,
        last_task_error=last_task_error,
        external_session_id=conv.external_session_id,
        terminal_launch_args=conv.terminal_launch_args,
        # Replay outstanding approval prompts into the snapshot.
        # The live SSE stream has no buffer, so a prompt emitted
        # before the user opened this chat would otherwise never
        # render — the UI rebuilds blocks from the snapshot on
        # cold load, then live-tails. Empty list when nothing is
        # outstanding (the common case).
        pending_elicitations=(
            pending_elicitation_events
            if pending_elicitation_events is not None
            else pending_elicitations.snapshot_for(conv.id)
        ),
        # Replay un-consumed web messages on native-terminal sessions
        # so a client that posted then navigated away / rebound re-
        # hydrates the optimistic bubble. Empty for non-native sessions
        # (their message is already persisted into ``items``).
        pending_inputs=pending_inputs.snapshot_for(conv.id),
        workspace=conv.workspace,
        worktree=conv.worktree,
        git_branch=conv.git_branch,
        archived=conv.archived,
        # Replay the last native Plan after a Server restart.
        todos=conv.session_todos,
        model_options=[
            NativeModelOption.model_validate(option) for option in (model_options or [])
        ],
        # Replay terminal spin-up state so a client connecting while the
        # runner is still creating a terminal-first session's terminal
        # sees the Terminal-pill spinner. Populated by the runner SSE
        # relay; absent (False) for non-terminal-first sessions or once
        # the terminal lands / auto-create fails.
        terminal_pending=_session_terminal_pending_cache.get(conv.id, False),
        # Replay managed-sandbox launch progress so a client opening the
        # session mid-launch (the Web UI navigates here immediately
        # after the non-blocking managed create) sees the provisioning
        # indicator. None for sessions without a managed launch and
        # once the launch succeeds; a failed launch is retained with
        # its reason. Populated by _publish_sandbox_status.
        sandbox_status=_session_sandbox_status_cache.get(conv.id),
        # Replay harness MCP-server startup state (codex-native) so a
        # client opening the session mid-startup sees the startup band.
        mcp_startup=_session_mcp_startup_cache.get(conv.id),
        # In-flight turn id so a mid-turn reconnect can reopen a streaming
        # ``activeResponse`` (the turn-start ``running`` edge that carried it
        # is not replayed on the SSE stream). Populated for native-terminal
        # sessions whose forwarder stamps a turn id; ``None`` otherwise.
        active_response_id=_session_active_response_cache.get(conv.id),
        project_id=conv.project_id,
        warm_state=None
        if warm_reason
        else warm_state_for_labels(
            conv.labels,
            archived=bool(conv.archived),
            busy=busy,
            now=now,
            family=keep_warm_family_for_harness(harness),
            cold_after_s=cold_after_s,
        ),
        warm_state_reason=warm_reason,
        keep_warm=keep_warm_status_from_labels(conv.labels, archived=bool(conv.archived), now=now),
        archive_reason=conv.labels.get(ARCHIVE_REASON_LABEL),
        side_chat_parent_id=conv.side_chat_parent_id,
    )


# Warn-once keys for pricing fallbacks: an unconfigured provider name, or a
# per-agent lookup failure. Pricing runs per usage event, so each logs once.
_WARNED_PRICING_LOOKUPS: WorkspaceScopedSet[str] = WorkspaceScopedSet()


def _resolve_session_provider_entry(
    conv: Any,
) -> Any | None:
    """Return the ProviderEntry for the session's actual named provider, if any.

    When a session's agent declares ``executor.auth: {type: provider, name: X}``,
    the pricing path must use provider X's configured rates rather than the
    harness default's rates. This helper loads the agent spec via the agent
    cache and returns the named entry when the auth is a ProviderAuth, else
    None so the caller falls back to the default-provider lookup.

    A failed lookup returns None with a warning, so it never breaks cost
    accounting; the caller then falls back to catalog or default-provider pricing.

    Known limitation: the provider is read from the agent's current bundle, not
    the identity captured at launch. Republishing an agent with a different
    named provider while one of its sessions is running can misattribute that
    session's cost until the session restarts. Persisting the launch identity
    needs an additive column, tracked as a follow-up in a separate schema PR.
    """
    if conv is None or not getattr(conv, "agent_id", None):
        return None
    try:
        from omnigent.inference_config import load_runtime_inference_config
        from omnigent.onboarding.detected import resolve_named_provider
        from omnigent.onboarding.provider_config import load_config
        from omnigent.runtime import get_agent_cache, get_agent_store
        from omnigent.spec.types import ProviderAuth

        # Bundle-resolution site: this reads the agent's CURRENT bundle (see the
        # known limitation in the docstring), not the provider the live process
        # launched with.
        agent = get_agent_store().get(conv.agent_id)
        if agent is None:
            return None
        agent_cache = get_agent_cache()
        # Gate env expansion on operator_authored, not session_id: a user bundle
        # can have no session yet still be tenant input whose ${VAR} must not expand.
        loaded = agent_cache.load(
            agent.id, agent.bundle_location, expand_env=agent.operator_authored
        )
        # Sub-agent sessions price on their own executor; resolve the child
        # spec recursively (as the policy builder does) so nested sub-agents
        # and the synthesized web_fetch researcher use their own provider.
        executor = loaded.spec.executor
        if conv.sub_agent_name:
            sub = _find_spec_by_name(loaded.spec, conv.sub_agent_name)
            if sub is not None and sub is not loaded.spec:
                executor = sub.executor
        auth = executor.auth if executor else None
        if not isinstance(auth, ProviderAuth):
            return None
        entry = resolve_named_provider(auth.name, load_runtime_inference_config(load_config()))
        if entry is None and auth.name not in _WARNED_PRICING_LOOKUPS:
            # A declared provider absent from config silently reverts to
            # default-provider pricing; warn once per name so persistent
            # mispricing is visible without spamming this per-event path.
            _WARNED_PRICING_LOOKUPS.add(auth.name)
            _logger.warning(
                "session executor names provider %r but it is not configured; "
                "pricing falls back to the default provider",
                auth.name,
            )
        return entry
    except Exception:  # noqa: BLE001 — broken spec must never break cost accounting
        # Pricing reverts to the default provider here, the mispricing this
        # resolver exists to remove, so make it visible: once per agent, since
        # this runs on every usage event.
        warn_key = f"lookup-error:{getattr(conv, 'agent_id', None)}"
        if warn_key not in _WARNED_PRICING_LOOKUPS:
            _WARNED_PRICING_LOOKUPS.add(warn_key)
            _logger.warning("named-provider lookup failed for pricing", exc_info=True)
        return None


def _sane_relay_token_count(value: object) -> int:
    """
    Coerce a runner-reported token count to a trusted non-negative int.

    Relay usage frames are POSTed under the session owner's own bearer
    token, so a forged negative or non-finite count must never reach the
    additive :meth:`ConversationStore.increment_session_usage` delta: a
    negative would claw back the session's cumulative ``total_cost_usd``
    (the figure the relay cost-budget gate reads, since relay sessions
    never post ``policy_cost_usd``) and a ``NaN`` / ``inf`` would poison
    every downstream sum. Anything that is not a finite, non-negative,
    non-bool number collapses to ``0``; the turn is then priced on
    whatever counts survive.

    :param value: Raw ``usage`` field from the harness response, e.g.
        ``1200``, ``-1``, or ``float("nan")``.
    :returns: The value as a non-negative ``int``, or ``0`` when it is
        missing / the wrong type / negative / non-finite.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    if not math.isfinite(value) or value < 0:
        return 0
    return int(value)


def _accumulate_session_usage(
    resp_obj: dict[str, Any],
    session_id: str,
    conversation_store: ConversationStore,
) -> float | None:
    """
    Increment the session's cumulative token counters from a terminal
    response event's usage data (completed, failed, cancelled or incomplete).

    Called synchronously from the relay loop. Builds a usage delta from
    the response's ``usage`` field and atomically applies it to the
    persisted ``session_usage`` via a single database transaction
    (``SELECT FOR UPDATE`` on PostgreSQL, SQLite's single-writer lock
    otherwise). This prevents the read-modify-write race that caused
    concurrent relay completions to silently drop each other's cost /
    token deltas (#9). No-op when the response carries no usage data.

    Cost is computed when the model's per-token pricing is
    available from the MLflow catalog (looked up once per call
    from the response's ``model`` field). When the harness instead
    reports an authoritative per-turn ``cost_usd`` (e.g. Copilot's
    AI-credit total), that value is used directly in preference to
    the catalog estimate. The ``total_cost_usd`` key is written
    **only when the turn is priced** (catalog pricing available or a
    harness-reported cost) — an unpriced session leaves it absent
    (its presence is what distinguishes a priced ``$0.00`` from
    "unpriced"; see :func:`_priced_cost_for_display`).

    :param resp_obj: The ``response`` dict from a terminal
        response SSE event.
    :param session_id: Session/conversation identifier,
        e.g. ``"conv_abc123"``.
    :param conversation_store: Store for reading and writing
        the ``session_usage`` column.
    :returns: The session's cumulative priced cost in USD after this
        update (for the caller to broadcast on a ``session.usage``
        event), or ``None`` when the session is unpriced or carries no
        usage to accumulate.
    """
    usage_obj = resp_obj.get("usage")
    if not isinstance(usage_obj, dict):
        return None
    # Sanitize every runner-reported count: a forged negative / non-finite
    # value here would otherwise flow into both the additive token counters
    # and (via the catalog-pricing branch below) the additive cost delta.
    input_tokens = _sane_relay_token_count(usage_obj.get("input_tokens", 0))
    output_tokens = _sane_relay_token_count(usage_obj.get("output_tokens", 0))
    total_tokens = _sane_relay_token_count(usage_obj.get("total_tokens", 0))
    if not any((input_tokens, output_tokens, total_tokens)):
        return None

    cache_read_input_tokens = _sane_relay_token_count(usage_obj.get("cache_read_input_tokens", 0))
    cache_creation_input_tokens = _sane_relay_token_count(
        usage_obj.get("cache_creation_input_tokens", 0)
    )

    # Load conversation metadata for pricing only (NOT for reading session_usage —
    # the atomic increment_session_usage call below handles that separately to
    # avoid the read-modify-write race).
    conv = conversation_store.get_conversation(session_id)

    # Compute cost delta if pricing is available for the model. Resolve
    # the model to price with, most-specific first:
    #   1. ``usage.model`` — the model the harness actually used this turn.
    #      Relay executors report it; it's the only signal when the spec
    #      pins no ``llm.model`` (a supervisor that delegates / uses the
    #      harness default), so it's what makes those sessions priceable.
    #   2. the session's ``model_override`` (a ``/model`` switch).
    #   3. the agent spec's ``llm.model`` (the static default).
    # The response's top-level ``model`` is the AGENT NAME, not the LLM
    # model, so it is never used here. The ``total_cost_usd`` key is
    # created only on this priced branch, so an unpriced session never
    # gains a (misleading $0.00) cost key.
    cost_delta = 0.0
    price_ref = None
    priced = False
    # Prefer an authoritative harness-reported cost over the catalog estimate.
    provider_cost = usage_obj.get("cost_usd")
    usage_model = usage_obj.get("model")
    llm_model = (
        usage_model
        if isinstance(usage_model, str) and usage_model
        else (
            conv.reported_model
            if conv and conv.reported_model
            else (
                conv.model_override if conv and conv.model_override else _resolve_llm_model(conv)
            )
        )
    )
    if llm_model:
        if (
            isinstance(provider_cost, (int, float))
            and math.isfinite(provider_cost)
            and provider_cost >= 0
        ):
            price_ref = "provider"
            cost_delta = float(provider_cost)
            priced = True
        else:
            from omnigent.llms.context_window import (
                compute_llm_cost,
                fetch_model_pricing_with_provider,
            )
            from omnigent.onboarding.provider_config import load_config

            # Load provider config to check for custom pricing
            provider_config = load_config()
            # Resolve harness from conversation (agent spec + overrides)
            harness = _resolve_harness(conv) if conv else None
            # Resolve the actual provider the session was launched with so
            # sessions on a non-default named provider are priced at their
            # configured rate rather than the harness default's rate.
            provider_entry = _resolve_session_provider_entry(conv)
            pricing = fetch_model_pricing_with_provider(
                llm_model,
                provider_config=provider_config,
                harness=harness,
                provider_entry=provider_entry,
            )
            price_ref = pricing.price_ref if pricing is not None else None
            priced = pricing is not None
            if pricing is not None:
                # Cache-aware: price the sanitized cache-read / cache-creation
                # token counts at their own (cheaper read / pricier write)
                # rates. Pass the validated locals, not the raw response usage
                # — a forged negative / non-finite count must not reach the
                # cost sum (compute_llm_cost multiplies without a lower bound).
                cost_delta = compute_llm_cost(
                    {
                        "input_tokens": input_tokens,
                        "output_tokens": output_tokens,
                        "cache_read_input_tokens": cache_read_input_tokens,
                        "cache_creation_input_tokens": cache_creation_input_tokens,
                    },
                    pricing,
                )

    # Build the delta dict and atomically apply it to the persisted
    # session_usage in a single DB transaction (SELECT FOR UPDATE on
    # PostgreSQL; SQLite's exclusive write lock on SQLite). This is the fix
    # for the read-modify-write race that caused concurrent completions to
    # overwrite each other's deltas (#9).
    delta: dict[str, Any] = {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": total_tokens,
        "cache_read_input_tokens": cache_read_input_tokens,
        "cache_creation_input_tokens": cache_creation_input_tokens,
    }
    if priced:
        delta["total_cost_usd"] = cost_delta
    if llm_model:
        # Per-model attribution. Tokens are attributed whenever the model is
        # known — including unpriced turns — so the per-model token view is
        # complete; cost is attributed only when this model's turn was priced
        # (keeping the model's cost key absent otherwise, matching the flat
        # "priced ⟺ key present" contract).
        model_delta: dict[str, Any] = {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "total_tokens": total_tokens,
            "cache_read_input_tokens": cache_read_input_tokens,
            "cache_creation_input_tokens": cache_creation_input_tokens,
        }
        if priced:
            model_delta["total_cost_usd"] = cost_delta
        delta["by_model"] = {llm_model: model_delta}

    new_current = conversation_store.increment_session_usage(session_id, delta)
    # Per-user daily rollup (policy-gated; this is the per-turn delta).
    _record_daily_cost(conv, cost_delta, conversation_store)
    # Hourly usage rows: the board's amounts, one row per model and hour.
    _record_usage_hours(
        conv,
        conversation_store,
        model=llm_model,
        growth=TokenGrowth(
            input_tokens=input_tokens,
            cached_tokens=cache_read_input_tokens,
            cache_write_tokens=cache_creation_input_tokens,
            output_tokens=output_tokens,
            total_tokens=total_tokens,
        ),
        cost_usd=cost_delta,
        priced=priced,
        price_ref=price_ref,
    )
    return _priced_cost_for_display(new_current)


async def _persist_relay_reported_model(
    resp_obj: dict[str, Any],
    session_id: str,
    conversation_store: ConversationStore,
) -> None:
    """Persist the concrete model reported by an SDK harness response."""
    usage_obj = resp_obj.get("usage")
    if not isinstance(usage_obj, dict):
        return
    raw_model = usage_obj.get("model")
    model = concrete_reported_model(raw_model)
    if model is None:
        return
    conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
    if conv is None or conv.reported_model == model:
        return
    await asyncio.to_thread(
        conversation_store.update_conversation,
        session_id,
        reported_model=model,
    )
    session_stream.publish(
        session_id,
        SessionModelEvent(
            type="session.model",
            conversation_id=session_id,
            model=model,
            reported=True,
        ).model_dump(exclude_none=True),
    )


# Estimates kept per session. 200 × (32-hex id + 6-decimal float) stays near 12 KB of
# JSON, far below the 64 KB usage column, so they never fail the authoritative write.
_MAX_SUBAGENT_COSTS = 200
_CONVERSATION_ID_RE = re.compile(r"[0-9a-f]{32}")


def _subagent_costs_from_report(data: dict[str, Any]) -> dict[str, float]:
    """
    Read the well-formed entries of an optional ``subagent_costs_usd`` map.

    The estimates are display-only, so a malformed map or entry is dropped
    rather than failing the report whose authoritative costs it rides along.

    :param data: The ``external_session_usage`` event ``data`` dict.
    :returns: ``{child_id: usd}`` for conversation ids with finite
        non-negative numbers, rounded to 6 decimals; empty when the key is
        absent or holds no such entry.
    """
    raw = data.get("subagent_costs_usd")
    if not isinstance(raw, dict):
        return {}
    costs: dict[str, float] = {}
    for child_id, value in raw.items():
        if (
            not isinstance(child_id, str)
            or not _CONVERSATION_ID_RE.fullmatch(child_id)
            or isinstance(value, bool)
            or not isinstance(value, (int, float))
        ):
            continue
        try:
            cost = float(value)
        except OverflowError:  # an integer too large for a float
            continue
        if math.isfinite(cost) and cost >= 0:
            costs[child_id] = round(cost, 6)
    return costs


def _persist_native_cumulative_usage(
    session_id: str,
    data: dict[str, Any],
    conversation_store: ConversationStore,
) -> float | None:
    """
    Persist cumulative cost / token usage reported by a native harness.

    Unlike the Omnigent relay path (:func:`_accumulate_session_usage`), which adds
    per-response *deltas*, native harnesses (claude-native / codex-native)
    report *cumulative* session usage — so the flat session fields are written
    with SET semantics. The per-model ``by_model`` buckets are the exception:
    they accumulate each report's growth (new - old) attributed to the active
    model, so they stay correct across mid-session model switches (see below).
    The two paths never run for the same session, so they don't conflict.

    Reads explicit cumulative fields from the ``external_session_usage`` event's
    ``data`` (all optional; a no-op when none are present):

    - ``cumulative_cost_usd`` — total session cost for DISPLAY, e.g.
      claude-native forwards Claude Code's own ``cost.total_cost_usd``
      (exact billing; used directly). Stored in ``total_cost_usd``, which
      drives the badge and the per-user daily rollup, so the badge matches
      ``/cost`` in the Claude TUI.
    - ``cost_complete`` — whether the reporter priced all accumulated usage.
      Native Pi uses this to distinguish a resumable cost baseline from a
      display subtotal that excludes unpriced turns.
    - ``policy_cost_usd`` — total session cost for ENFORCEMENT (the
      cost-budget gate). claude-native forwards ``max(S, real-time
      transcript estimate)`` here so the gate reflects in-flight sub-agent
      spend while the displayed ``S`` is frozen for the sub-agent's run.
      Stored verbatim in ``policy_cost_usd`` (the policy engine seeds from
      it, falling back to ``total_cost_usd`` when absent). Not fed into the
      daily rollup — that uses the authoritative ``total_cost_usd``.
    - ``cumulative_input_tokens`` / ``cumulative_output_tokens`` — total session
      tokens, e.g. codex-native's ``tokenUsage.total``. When
      ``cumulative_cost_usd`` is absent, cost is computed from these via
      :func:`fetch_model_pricing`.
    - ``cumulative_cache_read_input_tokens`` — the cached portion *included
      in* ``cumulative_input_tokens`` (e.g. codex-native's
      ``tokenUsage.total.cachedInputTokens``). Split out of the input total
      so :func:`compute_llm_cost` prices it at the cache-read rate rather
      than the full input rate. Absent for harnesses that don't report it;
      a token report that omits it keeps the persisted cached count.
    - ``model`` — LLM model id to price with (e.g. ``"databricks-gpt-5-5"``);
      falls back to the agent spec's model when absent.
    - ``subagent_costs_usd`` — display-only per-child estimates, e.g.
      claude-native's ``{"<child conversation id>": 0.55}``. This session's
      own cost already includes them, so they are stored apart (each child's
      maximum, for at most :data:`_MAX_SUBAGENT_COSTS` children) and never
      summed into totals, policy or the daily rollup. Malformed entries are
      dropped, never rejected.

    The ``total_cost_usd`` key is written only on the priced branches
    below (exact billing, or token-priced when the model is in the
    catalog), so an unpriced native session leaves it absent — the same
    "priced ⟺ key present" contract the relay path uses. ``policy_cost_usd``
    is written only when the event carries it (claude-native with the
    display/policy split); codex-native and the relay omit it and the
    policy engine falls back to ``total_cost_usd``.

    :param session_id: Session/conversation identifier, e.g. ``"conv_abc"``.
    :param data: The ``external_session_usage`` event ``data`` dict.
    :param conversation_store: Store for reading and writing ``session_usage``.
    :returns: The session's cumulative priced cost in USD after this
        update (for the caller to broadcast on a ``session.usage``
        event), or ``None`` when the session is unpriced or no
        cumulative field was present.
    :raises OmnigentError: When a cumulative field is the wrong type.
    """
    cost = _coerce_cumulative_field(data, "cumulative_cost_usd", numeric=True)
    policy_cost = _coerce_cumulative_field(data, "policy_cost_usd", numeric=True)
    cin = _coerce_cumulative_field(data, "cumulative_input_tokens", numeric=False)
    cout = _coerce_cumulative_field(data, "cumulative_output_tokens", numeric=False)
    ccache = _coerce_cumulative_field(data, "cumulative_cache_read_input_tokens", numeric=False)
    subagent_costs = _subagent_costs_from_report(data)
    tokens_by_model = _cumulative_tokens_by_model(data)
    if (
        cost is None
        and policy_cost is None
        and cin is None
        and cout is None
        and not tokens_by_model
    ):
        return None

    # Deliberately a FRESH read — never a caller-supplied row. This row is the
    # baseline for the monotonic clamps and the daily-rollup delta below, and
    # ``set_session_usage`` rewrites the whole usage JSON; a row read earlier
    # in the request would widen the forged-low-report race window and could
    # overwrite a concurrent report's growth with stale state.
    conv = conversation_store.get_conversation(session_id)
    current: dict[str, Any] = dict(conv.session_usage) if conv and conv.session_usage else {}
    # Native usage is cumulative (SET semantics), so the per-turn delta
    # for the daily rollup is new_total - old_total. Capture the old
    # cumulative + enforcement costs before the fields below overwrite them.
    # Both are clamped MONOTONIC below (a write may only raise them): the
    # ``external_session_usage`` event is posted with the session owner's own
    # bearer token (the forwarder uses no privileged identity), so a client
    # could otherwise replay it with a falsified low cost to reset the gate's
    # cost to ~0 (disabling the budget DENY/ASK) and drive the daily rollup
    # delta negative (clawing back already-spent budget). Monotonicity makes a
    # downward report a no-op, so the worst a forged post can do is leave the
    # figure unchanged. (See also the runner-token guard on cost_control.*
    # label writes — usage was the missing half.)
    if "cost_complete" in data:
        if type(data["cost_complete"]) is not bool:
            raise OmnigentError("cost_complete must be a bool", code=ErrorCode.INVALID_INPUT)
        current["native_cost_complete"] = data["cost_complete"] and cost is not None
    else:
        current.pop("native_cost_complete", None)
    old_cost = float(current.get("total_cost_usd", 0.0) or 0.0)
    old_policy_cost = float(current.get("policy_cost_usd", 0.0) or 0.0)
    # Old cumulative token totals, captured before the overwrites below so
    # per-model attribution can add only this report's growth (new - old).
    old_tokens = {key: int(current.get(key, 0) or 0) for key in _MODEL_TOKEN_KEYS}
    # The BILLING baseline: a per-bucket high-water mark, kept apart from the
    # displayed (SET) counters above. Growth is measured from the mark, so a
    # replayed or rebased report below it bills nothing, and the count coming
    # back up is not charged a second time.
    billed_tokens = _parse_token_buckets(current.get("native_billed_tokens"))
    if not billed_tokens:
        # A session persisted before this build has counters and a cost but no
        # mark. Seed it from those counters, so upgrading neither bills the
        # history again nor charges it once a price appears. A brand-new
        # session's counters are zero, so it still records its first report in
        # full.
        billed_tokens = dict(old_tokens)
    # Whether this session already carries usage from before this build: the
    # first report of such a session adopts its totals instead of backfilling
    # history into the current hour.
    had_recorded_usage = _had_recorded_usage(current, old_cost)
    # Baseline for the per-model token growth a Claude host reports with its
    # cost: cumulative per model, so a retried or repeated post adds nothing.
    old_tokens_by_model = _parse_tokens_by_model(current.get("native_tokens_by_model"))
    if cin is not None:
        # The reported input total is INCLUSIVE of cached tokens (codex's
        # ``inputTokens`` counts cache reads). Split the cached portion into
        # its own bucket so compute_llm_cost prices it at the cache-read rate;
        # ``input_tokens`` keeps only the non-cached remainder (its contract).
        # Clamp cached to the total so a malformed report never makes
        # ``input_tokens`` negative.
        if ccache is None:
            # Cumulative cache counts never shrink: a report that omits the
            # field keeps the persisted split instead of re-billing earlier
            # cache reads at the full input rate.
            ccache = int(current.get("cache_read_input_tokens", 0) or 0)
        cached = min(int(ccache), int(cin))
        if int(ccache) > int(cin):
            # Reported or carried cache reads exceed the input total; surface it
            # so operators can spot a malformed or shrunken cumulative report
            # instead of silently clamping.
            _logger.warning(
                "Cumulative cache reads (%d) exceed the reported input total (%d) "
                "for session %r; clamping cache reads to the input total.",
                int(ccache),
                int(cin),
                session_id,
            )
        current["cache_read_input_tokens"] = cached
        current["input_tokens"] = int(cin) - cached
    if cout is not None:
        current["output_tokens"] = cout
    if cin is not None or cout is not None:
        # ``total_tokens`` reflects the full input (non-cached + cached) plus
        # output, so the split above doesn't shrink the displayed total.
        current["total_tokens"] = (
            int(current.get("input_tokens", 0))
            + int(current.get("cache_read_input_tokens", 0))
            + int(current.get("output_tokens", 0))
        )

    # Resolve the model for per-model attribution on any broadcast that carries
    # tokens OR a priced cost — both the token-pricing branch and the per-model
    # attribution below need it. A cost-only broadcast must resolve it too:
    # claude-native forwards Claude Code's statusLine total (S) with NO token
    # counts, so gating model resolution on tokens alone dropped that cost from
    # ``by_model`` entirely — the per-model TOKEN USAGE view undercounted the
    # session total by every native (sub-)agent's spend, while the flat
    # ``total_cost_usd`` (and the Session-cost badge) still included it.
    # Priority mirrors the relay path's ``_accumulate_session_usage``: the
    # event's ``model`` (the statusLine's active model, forwarded alongside the
    # cost) wins, then the session's ``model_override`` (the forwarder mirrors
    # in-pane /model switches there), then the agent spec's static model.
    # Computed once out of the pricing-only branch so attribution works even on
    # an unpriced turn. (The agent-cache lookup in ``_resolve_llm_model`` is
    # memoized, so resolving on cost-only polls is cheap.)
    has_tokens = cin is not None or cout is not None
    # Whether THIS report's growth carries a cost. A reported cumulative cost
    # covers it; so does a price for the model its tokens are priced with.
    # Anything else records the growth as an unpriced row the board can fill
    # once a price exists.
    price_ref = "provider" if cost is not None else None
    growth_priced = cost is not None
    needs_model = has_tokens or cost is not None
    model_name = (
        (
            data.get("model")
            or (conv.model_override if conv and conv.model_override else None)
            or _resolve_llm_model(conv)
        )
        if needs_model
        else None
    )
    if cost is not None:
        # Monotonic: a reported total below the persisted one is ignored.
        current["total_cost_usd"] = max(old_cost, float(cost))
    elif has_tokens:
        if isinstance(model_name, str) and model_name:
            from omnigent.llms.context_window import (
                compute_llm_cost,
                fetch_model_pricing_with_provider,
            )
            from omnigent.onboarding.provider_config import load_config

            # Load provider config to check for custom pricing
            provider_config = load_config()
            # Resolve harness from conversation (agent spec + overrides)
            harness = _resolve_harness(conv) if conv else None
            # Resolve the actual named provider so non-default sessions are
            # priced at their configured rate, not the harness default's rate.
            provider_entry = _resolve_session_provider_entry(conv)
            pricing = fetch_model_pricing_with_provider(
                model_name,
                provider_config=provider_config,
                harness=harness,
                provider_entry=provider_entry,
            )
            if pricing is not None:
                # PER GROWTH, not the running total: this report's token growth
                # is priced at the price in force now, so a mid-session model
                # switch or a model that gains a price never reprices earlier
                # usage. At a fixed price and model this equals pricing the
                # running total, because compute_llm_cost is linear in each
                # count. Growth is measured from the monotonic billing mark, so
                # a lower report bills nothing and the count coming back up
                # bills nothing either — a replayed total cannot double charge.
                growth = {
                    key: max(0, int(current.get(key, 0) or 0) - billed_tokens.get(key, 0))
                    for key in _MODEL_TOKEN_KEYS
                }
                current["total_cost_usd"] = old_cost + compute_llm_cost(growth, pricing)
                price_ref = pricing.price_ref
                growth_priced = True

    if has_tokens:
        # Advance the billing mark unconditionally: an unpriced growth is
        # recorded once, in its own hourly row, and must not be charged later
        # when a price appears (design §2.10 — only the fill reaches it).
        current["native_billed_tokens"] = {
            key: max(int(current.get(key, 0) or 0), billed_tokens.get(key, 0))
            for key in _MODEL_TOKEN_KEYS
        }

    # ADD this report's growth (new - old) to the active model, not the whole
    # cumulative total, so per-model buckets sum to the flat total across model
    # switches. Clamp >= 0 so a lowered report never claws a bucket back (flat
    # tokens are SET not clamped, so buckets can exceed them then — fail-safe).
    if isinstance(model_name, str) and model_name:
        bucket = _model_usage_bucket(current, model_name)
        for key in _MODEL_TOKEN_KEYS:
            if key in current:
                bucket[key] = int(bucket.get(key, 0)) + max(0, int(current[key]) - old_tokens[key])
        if "total_cost_usd" in current:
            bucket["total_cost_usd"] = float(bucket.get("total_cost_usd", 0.0)) + max(
                0.0, float(current["total_cost_usd"]) - old_cost
            )

    # Enforcement value (claude-native display/policy split). Stored
    # separately from the displayed ``total_cost_usd`` so the gate can read
    # the real-time figure (incl. in-flight sub-agent spend) while the badge
    # shows the frozen statusLine total. Monotonic, like total_cost_usd: this
    # is the value the cost-budget gate actually reads, so a forged low report
    # must never lower it. When an in-flight estimate later resolves below a
    # prior peak the clamp keeps the peak — conservative (the gate errs toward
    # MORE enforcement, never less), which is the safe direction for a budget.
    if policy_cost is not None:
        current["policy_cost_usd"] = max(old_policy_cost, float(policy_cost))
    if subagent_costs:
        stored = current.get("subagent_costs_usd")
        merged: dict[str, float] = dict(stored) if isinstance(stored, dict) else {}
        for child_id, child_cost in subagent_costs.items():
            # Past the cap, new children stay unestimated; known ones keep updating.
            if child_id in merged or len(merged) < _MAX_SUBAGENT_COSTS:
                merged[child_id] = max(float(merged.get(child_id, 0.0)), child_cost)
        current["subagent_costs_usd"] = merged

    # Per-model token growth a Claude host reports alongside its cost. The
    # baseline is monotonic per model, so a retried post adds nothing and a
    # shrunken report (a ``/clear``) contributes no negative growth.
    token_growth_by_model: dict[str, TokenGrowth] = {}
    if tokens_by_model:
        if not old_tokens_by_model and had_recorded_usage:
            # An existing session upgraded to this build: its usage predates the
            # hourly table, and there is no history to take (design §2.7 closes
            # the hours at install). Adopt the reported totals as the baseline
            # and record no token growth for this report, so history is not
            # backfilled into the current hour.
            current["native_tokens_by_model"] = {
                token_model: {key: counts.get(key, 0) for key in _USAGE_HOUR_TOKEN_KEYS}
                for token_model, counts in tokens_by_model.items()
            }
        else:
            merged_baseline = dict(old_tokens_by_model)
            for token_model, counts in tokens_by_model.items():
                prior = old_tokens_by_model.get(token_model, {})
                if prior and _recorded_token_total(counts) < _recorded_token_total(prior):
                    # The transcript ledger restarted below the persisted
                    # baseline — a cross-host reconstruction replays history
                    # without usage. Rebase this model to zero so the new
                    # transcript's tokens are recorded rather than masked; the
                    # billing mark above keeps the money from being recharged.
                    prior = {}
                token_growth_by_model[token_model] = TokenGrowth(
                    input_tokens=max(
                        0, counts.get("input_tokens", 0) - prior.get("input_tokens", 0)
                    ),
                    cached_tokens=max(
                        0, counts.get("cached_tokens", 0) - prior.get("cached_tokens", 0)
                    ),
                    cache_write_tokens=max(
                        0,
                        counts.get("cache_write_tokens", 0) - prior.get("cache_write_tokens", 0),
                    ),
                    output_tokens=max(
                        0, counts.get("output_tokens", 0) - prior.get("output_tokens", 0)
                    ),
                    total_tokens=max(
                        0, counts.get("total_tokens", 0) - prior.get("total_tokens", 0)
                    ),
                )
                merged_baseline[token_model] = {
                    key: max(counts.get(key, 0), prior.get(key, 0))
                    for key in _USAGE_HOUR_TOKEN_KEYS
                }
            current["native_tokens_by_model"] = merged_baseline

    conversation_store.set_session_usage(session_id, current)
    # Per-user daily rollup. Native reports cumulative totals, so the turn's
    # delta is the increase in cumulative cost. Uses the authoritative
    # ``total_cost_usd`` (= statusLine S), NOT ``policy_cost_usd`` — the
    # daily report must reflect real spend, not the real-time gate estimate.
    new_cost = float(current.get("total_cost_usd", 0.0) or 0.0)
    # Non-negative by the monotonic clamp above; ``max(0.0, ...)`` keeps the
    # daily rollup from ever being clawed back even if that invariant changes.
    cost_growth = max(0.0, new_cost - old_cost)
    _record_daily_cost(conv, cost_growth, conversation_store)
    # The whole hourly-recording operation is guarded here as well as inside
    # itself: a bookkeeping write must never fail a turn whose usage and cost
    # are already persisted.
    try:
        _record_native_hours(
            conv,
            conversation_store,
            model=model_name if isinstance(model_name, str) else None,
            billed_tokens=billed_tokens,
            current=current,
            cost_growth=cost_growth,
            priced=growth_priced,
            price_ref=price_ref,
            tokens_by_model_reported=bool(tokens_by_model),
            token_growth_by_model=token_growth_by_model,
        )
    except Exception:  # noqa: BLE001 — the turn continues without hourly rows
        _logger.warning("usage_hours recording failed; continuing the turn", exc_info=True)
    return _priced_cost_for_display(current)


def _optional_label_int(value: object) -> int | None:
    """Return *value* as a non-negative int, or ``None`` when malformed."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


async def _persist_external_session_usage(
    session_id: str,
    body: SessionEventInput,
    conversation_store: ConversationStore,
    conv: Conversation | None = None,
    user_id: str | None = None,
    host_installation_id: str | None = None,
    quota_service: Any = None,
    auto_rotation_app_state: Any = None,
) -> int | None:
    """
    Persist and broadcast a token-usage update from a terminal-backed runtime.

    At least one of ``data.context_tokens`` (non-negative int),
    ``data.context_window`` (positive int), or a cumulative usage field
    (:func:`_persist_native_cumulative_usage`) must be present.

    :param session_id: Session/conversation identifier.
    :param body: External session-usage event body.
    :param conversation_store: Store used to upsert the labels.
    :param conv: The session's already-loaded conversation row, when the
        caller holds one (the events route's access check reads it). Supplies
        the tree root to the one tree load the subtree roll-up and the
        ancestor publish share — read-only, and it verifies a supplied root
        against the tree it produces — so that load doesn't re-read the row.
        NOT passed to the own-usage persist: its monotonic-clamp baseline must
        be a fresh read (see :func:`_persist_native_cumulative_usage`).
        ``None`` makes each step resolve the row itself.
    :param user_id: The flush POST's authenticated caller, hashed into the
        usage telemetry event. ``None`` falls back to the ambient request user.
    :param host_installation_id: Installation ID of the machine that posted the
        flush, read from the request header. Recorded on the usage telemetry
        event; ``None`` leaves the field unset rather than costing a lookup.
    :returns: The persisted ``context_tokens`` when present, else ``None``.
    :raises OmnigentError: On missing / malformed fields.
    """
    raw_tokens = body.data.get("context_tokens")
    if raw_tokens is not None and (type(raw_tokens) is not int or raw_tokens < 0):
        raise OmnigentError(
            "external_session_usage data.context_tokens must be a non-negative int",
            code=ErrorCode.INVALID_INPUT,
        )
    raw_window = body.data.get("context_window")
    if raw_window is not None and (type(raw_window) is not int or raw_window <= 0):
        raise OmnigentError(
            "external_session_usage data.context_window must be a positive int",
            code=ErrorCode.INVALID_INPUT,
        )
    has_auto_compact_token_limit = "auto_compact_token_limit" in body.data
    raw_auto_compact_token_limit = body.data.get("auto_compact_token_limit")
    if (
        has_auto_compact_token_limit
        and raw_auto_compact_token_limit is not None
        and (
            isinstance(raw_auto_compact_token_limit, bool)
            or not isinstance(raw_auto_compact_token_limit, int)
            or raw_auto_compact_token_limit <= 0
        )
    ):
        raise OmnigentError(
            "external_session_usage data.auto_compact_token_limit must be a positive int",
            code=ErrorCode.INVALID_INPUT,
        )
    has_provider_usage_limits = "provider_usage_limits" in body.data
    raw_provider_usage_limits = body.data.get("provider_usage_limits")
    has_pi_provider_headers = "pi_provider_usage_limits_headers" in body.data
    if has_pi_provider_headers:
        raw_provider_usage_limits = pi_provider_usage_limits_from_headers(
            body.data["pi_provider_usage_limits_headers"], captured_at=now_epoch()
        )
        has_provider_usage_limits = True
    try:
        provider_usage_limits = validate_provider_usage_limits_snapshot(raw_provider_usage_limits)
    except ValueError as exc:
        raise OmnigentError(
            f"external_session_usage data.provider_usage_limits is invalid: {exc}",
            code=ErrorCode.INVALID_INPUT,
        ) from exc
    # Optional last-call cache split from the claude-native forwarder, read
    # by the keep-warm sweeper's cache-miss probe. Malformed values are
    # ignored, never fatal: an older forwarder omits the keys entirely.
    last_cache_read = _optional_label_int(body.data.get("last_cache_read_input_tokens"))
    last_cache_creation = _optional_label_int(body.data.get("last_cache_creation_input_tokens"))
    last_cache_observed_at = _optional_label_int(body.data.get("last_usage_observed_at"))
    has_pi_cache = "pi_cache_ttl_seconds" in body.data
    pi_cache_ttl = body.data.get("pi_cache_ttl_seconds")
    pi_cache_values: list[int] = []
    if (
        has_pi_cache
        and pi_cache_ttl is not None
        and (
            isinstance(pi_cache_ttl, bool)
            or not isinstance(pi_cache_ttl, int)
            or not 1 <= pi_cache_ttl <= 86400
        )
    ):
        raise OmnigentError(
            "external_session_usage has invalid Pi cache data", code=ErrorCode.INVALID_INPUT
        )
    if has_pi_cache and pi_cache_ttl is not None:
        for key in (
            "pi_cache_observed_at",
            "pi_cache_read_input_tokens",
            "pi_cache_write_input_tokens",
        ):
            value = body.data.get(key)
            if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value < 2**53:
                raise OmnigentError(
                    "external_session_usage has invalid Pi cache data",
                    code=ErrorCode.INVALID_INPUT,
                )
            pi_cache_values.append(value)
    _CUMULATIVE_USAGE_KEYS = (
        "cumulative_cost_usd",
        # ``policy_cost_usd`` alone is a valid post: mid-turn the displayed
        # statusLine total (``cumulative_cost_usd``) is frozen, so the
        # forwarder posts only the advancing real-time enforcement cost.
        "policy_cost_usd",
        "cumulative_input_tokens",
        "cumulative_output_tokens",
    )
    has_cumulative = any(body.data.get(k) is not None for k in _CUMULATIVE_USAGE_KEYS)
    if (
        raw_tokens is None
        and raw_window is None
        and not has_auto_compact_token_limit
        and not has_provider_usage_limits
        and not has_pi_cache
        and not has_cumulative
        and "context_window" not in body.data
        and not isinstance(body.data.get("model"), str)
    ):
        raise OmnigentError(
            "external_session_usage requires at least one of "
            "data.context_tokens, data.context_window, data.auto_compact_token_limit, "
            "data.provider_usage_limits, "
            "data.pi_cache_ttl_seconds, "
            "or a cumulative usage field",
            code=ErrorCode.INVALID_INPUT,
        )

    # Native harnesses report cumulative cost / tokens (SET semantics) — distinct
    # from the Omnigent relay's per-response accumulation. Persist this session's
    # own cumulative usage (its priced own-cost return is unused — the badge shows
    # the subtree total computed below, not own cost).
    await asyncio.to_thread(
        _persist_native_cumulative_usage,
        session_id,
        body.data,
        conversation_store,
    )
    _n_in = body.data.get("cumulative_input_tokens")
    _n_out = body.data.get("cumulative_output_tokens")
    _n_cost = body.data.get("cumulative_cost_usd")
    _n_model: str | None = body.data.get("model") or None
    if _n_in is not None or _n_out is not None or _n_cost is not None:
        _tel_emit(
            _TelNativeSessionUsageEvent(
                installation_id=_get_installation_id(),
                session_id=session_id,
                anon_user_id=(
                    _tel_anon_user_id(user_id, _get_installation_id())
                    if user_id is not None
                    else _tel_current_anon()
                ),
                host_installation_id=host_installation_id,
                input_tokens=int(_n_in) if _n_in is not None else None,
                output_tokens=int(_n_out) if _n_out is not None else None,
                cost_usd=(float(_n_cost) if isinstance(_n_cost, (int, float)) else None),
                model=_n_model,
            )
        )
    context_payload: dict[str, object] = {}
    label_updates: dict[str, str] = {}
    if has_pi_cache and pi_cache_ttl is not None:
        label_updates["omnigent.pi_cache"] = pi_cache_label(pi_cache_ttl, *pi_cache_values)
    if (
        last_cache_read is not None
        and last_cache_creation is not None
        and last_cache_observed_at is not None
    ):
        label_updates[_LAST_CACHE_LABEL_KEY] = (
            f"{last_cache_read},{last_cache_creation},{last_cache_observed_at}"
        )
    if raw_tokens is not None and auto_rotation_app_state is not None:
        from omnigent.server.auto_rotation import record_auto_rotation_usage

        context_payload, rotation_status = await asyncio.to_thread(
            record_auto_rotation_usage,
            session_id,
            body.data,
            conversation_store,
            getattr(auto_rotation_app_state, "permission_store", None),
            getattr(auto_rotation_app_state, "user_preferences_store", None),
            conv,
            label_updates=label_updates,
        )
        notices = getattr(auto_rotation_app_state, "auto_rotation_notices", None)
        if rotation_status is not None and rotation_status.due and notices is not None:
            notices.mark_due(session_id, rotation_status.round_marker)
    else:
        context_payload = await asyncio.to_thread(
            persist_context_reading, conversation_store, session_id, body.data
        )
        if label_updates:
            await asyncio.to_thread(conversation_store.set_labels, session_id, label_updates)
    if has_pi_cache and pi_cache_ttl is None:
        await asyncio.to_thread(conversation_store.delete_label, session_id, "omnigent.pi_cache")
    if has_provider_usage_limits:
        await asyncio.to_thread(
            conversation_store.set_provider_usage_limits,
            session_id,
            provider_usage_limits,
        )
        if quota_service is not None and conv is not None:
            report_quota = (
                quota_service.report_pi if has_pi_provider_headers else quota_service.report_claude
            )
            await asyncio.to_thread(report_quota, conv, provider_usage_limits)
        # Remove the legacy label after the metadata write. Old snapshots can
        # exceed conversation_labels.value (256 chars) and become invalid JSON.
        await asyncio.to_thread(
            conversation_store.delete_label,
            session_id,
            _LAST_PROVIDER_USAGE_LIMITS_LABEL_KEY,
        )
    # The displayed cost is this session's SUBTREE total (itself + its
    # sub-agents), matching the GET snapshot. A sub-agent persists its spend on
    # its own child conversation, so broadcasting only this session's own cost
    # would drop a parent's badge back to own-cost on every parent flush and
    # hide in-flight sub-agent spend until the next child flush (the badge would
    # oscillate own ⇄ subtree). For a childless session the subtree is just
    # itself, so this equals own cost — one indexed tree query per flush. The
    # caller's row supplies the root so the tree scan needs no extra row read.
    subtree_usage, tree = await asyncio.to_thread(
        load_session_usage_and_tree,
        session_id,
        conversation_store,
        root_conversation_id=conv.root_conversation_id if conv is not None else None,
    )
    subtree_cost = _priced_cost_for_display(subtree_usage)
    usage_by_model = _usage_by_model_for_display(subtree_usage)
    # Only include fields that were sent; the client treats absent
    # fields as "no change" so a window-only update doesn't zero tokens.
    # ``total_cost_usd`` is included only when the subtree is priced
    # (``exclude_none`` strips it otherwise) — an unpriced session keeps
    # showing "—" from the snapshot rather than a misleading $0.00.
    event_payload: dict[str, Any] = {
        "type": "session.usage",
        "conversation_id": session_id,
        **context_payload,
    }
    if has_provider_usage_limits:
        event_payload["provider_usage_limits"] = provider_usage_limits
    if subtree_cost is not None:
        event_payload["total_cost_usd"] = subtree_cost
    if cost_display_hidden():
        event_payload["cost_hidden"] = True
    if usage_by_model is not None:
        event_payload["usage_by_model"] = usage_by_model
    event = SessionUsageEvent(**event_payload)
    # ``exclude_unset`` preserves an explicit compact-limit null, which clears
    # a stale threshold after the current Host/model becomes unresolvable.
    session_stream.publish(session_id, event.model_dump(exclude_unset=True))
    # This session's usage also moves its ANCESTORS' subtree cost (its spend
    # rolls up into every ancestor), so re-publish each ancestor's subtree cost
    # too — otherwise a grandparent's badge wouldn't reflect a deep descendant.
    # Reuses the tree summed above, so a flush loads it once. No-op for a
    # top-level session (no ancestors). Threaded: it sums the tree per ancestor.
    await asyncio.to_thread(_publish_ancestor_subtree_costs, tree, session_id)
    return raw_tokens


async def _persist_model_change_note(
    session_id: str,
    model_override: str | None,
    conversation_store: ConversationStore,
) -> None:
    """
    Append a ``[System: ...]`` transcript note recording a model switch.

    Records a web/REPL ``/model`` change as a user-role system marker
    (the web UI renders ``[System: ...]`` user messages centered + muted
    via ``SystemMessageView``) so the user gets a durable record in the
    conversation that the switch happened — not just a transient composer
    hint. Persisted through the store as append-only history (does NOT
    start an agent turn, unlike the message-post path) and published over
    SSE so connected clients render it live.

    The caller gates this to **non-native** sessions (those WITHOUT an
    ``omnigent.wrapper`` native label, via ``_is_native_terminal_session``)
    and to real ``/model`` commands: claude-native / codex-native manage
    their model through the in-TUI picker / launch flag and must not receive
    an injected AP-side item, and ``silent`` bind-time auto-applies are
    skipped (see the ``live_forward`` guard in ``update_session``). The gate
    keys on ``omnigent.wrapper`` rather than ``omnigent.ui == "terminal"``
    because the latter is also set on chat-first SDK sessions that expose a
    REPL terminal view (e.g. polly / debby), which DO want the note. The note
    is a user-role message, so the agent sees it in history on the next turn —
    consistent with other ``[System: ...]`` markers (timer fired, sub-agent
    done).

    :param session_id: Session/conversation identifier, e.g.
        ``"conv_abc123"``.
    :param model_override: The new model id, e.g.
        ``"databricks-gpt-5-4"``, or ``None`` when the override was
        cleared back to the agent default.
    :param conversation_store: Store used to append the note item.
    :returns: None.
    """
    text = (
        f"[System: model changed to {model_override}]"
        if model_override is not None
        else "[System: model reset to the agent default]"
    )
    item = NewConversationItem(
        type="message",
        response_id=generate_task_id(),
        data=MessageData(
            role="user",
            content=[{"type": "input_text", "text": text}],
        ),
    )
    persisted_items = await asyncio.to_thread(conversation_store.append, session_id, [item])
    _publish_external_conversation_item(session_id, persisted_items[0])


#: Info notice for a started Codex thread running an explicit pick its model list lacks.
_CODEX_NATIVE_MODEL_UNLISTED_CODE = "codex_native_model_unlisted"


async def _persist_unlisted_model_notice(
    session_id: str,
    thread_id: str,
    model: str,
    conversation_store: ConversationStore,
) -> None:
    """
    Post the info notice for a bound Codex thread running an unlisted model pick.

    Best effort, after the binding is recorded: the item id derives from the
    session and thread, so a retried binding posts nothing new, and a failed
    write or publish only loses the notice.

    :param session_id: Session/conversation identifier, e.g. ``"conv_abc123"``.
    :param thread_id: The Codex thread the binding recorded.
    :param model: The pick the launch ran as requested, e.g. ``"router-a/gpt-6.2-sol"``.
    :param conversation_store: Store used for the durable append.
    """
    notice_key = f"{_CODEX_NATIVE_MODEL_UNLISTED_CODE}:{session_id}:{thread_id}"
    item = NewConversationItem(
        type="error",
        response_id=generate_task_id(),
        data=ErrorData(
            source="execution",
            code=_CODEX_NATIVE_MODEL_UNLISTED_CODE,
            message=(
                f"{model} isn't in this host's Codex model list; launched as requested. "
                "If the provider rejects it, this turn fails."
            ),
            level="info",
        ),
        stable_id=hashlib.sha256(notice_key.encode()).hexdigest()[:32],
    )
    try:
        persisted = await asyncio.to_thread(conversation_store.append, session_id, [item])
        if persisted and not persisted[0].deduplicated:
            _publish_external_conversation_item(session_id, persisted[0])
    except Exception:  # noqa: BLE001
        _logger.warning(
            "Failed to post unlisted-model notice for session %s",
            session_id,
            exc_info=True,
            extra={"session_id": session_id},
        )


def _question_card_image_ids(result: ElicitationResult) -> list[str]:
    """Read the already-validated attachment file ids in question order."""
    raw = (result.meta or {}).get("omnigent_question_images")
    if not isinstance(raw, dict):
        return []
    return [file_id for ids in raw.values() if isinstance(ids, list) for file_id in ids]


def _question_card_attachment_blocks(
    file_ids: Sequence[str],
    *,
    session_id: str,
    file_store: FileStore | None,
) -> list[dict[str, Any]]:
    """Build ``input_image`` / ``input_file`` blocks for validated question attachments."""
    get_file = getattr(file_store, "get", None)
    blocks: list[dict[str, Any]] = []
    for file_id in file_ids:
        stored = get_file(file_id, session_id=session_id) if callable(get_file) else None
        content_type = getattr(stored, "content_type", None) if stored is not None else None
        if stored is None or (isinstance(content_type, str) and content_type.startswith("image/")):
            blocks.append({"type": "input_image", "file_id": file_id})
            continue
        block: dict[str, Any] = {"type": "input_file", "file_id": file_id}
        filename = getattr(stored, "filename", None)
        if isinstance(filename, str) and filename:
            block["filename"] = filename
        blocks.append(block)
    return blocks


def _validate_question_card_attachments(
    result: ElicitationResult,
    session_id: str,
    params: dict[str, Any] | None,
    file_store: FileStore | None,
) -> None:
    """Reject forged, foreign, or purged file references before resolving a card."""
    meta = result.meta or {}
    images = meta.get("omnigent_question_images")
    comments = meta.get("omnigent_comment_ids")
    if images is None and comments is None:
        return
    if (
        result.action != "accept"
        or not isinstance(params, dict)
        or params.get("async_kind") != "question"
    ):
        raise OmnigentError(
            "Attachments require an accepted async question.", code=ErrorCode.INVALID_INPUT
        )
    question_payload = params.get("ask_user_question")
    questions = question_payload.get("questions") if isinstance(question_payload, dict) else None
    allowed: set[str] = set()
    if isinstance(questions, list):
        for question in questions:
            if isinstance(question, dict):
                for name in (question.get("id"), question.get("question")):
                    if isinstance(name, str) and name:
                        allowed.add(name)
    if images is not None:
        from omnigent.inner.native_attachments import is_purged

        if not isinstance(images, dict) or not images or not allowed or file_store is None:
            raise OmnigentError("Invalid question attachments.", code=ErrorCode.INVALID_INPUT)
        file_ids_to_check: list[str] = []
        for key, ids in images.items():
            if key not in allowed or not isinstance(ids, list) or not ids:
                raise OmnigentError(
                    "Invalid question attachment mapping.", code=ErrorCode.INVALID_INPUT
                )
            for file_id in ids:
                if not isinstance(file_id, str) or not file_id:
                    raise OmnigentError(
                        "Invalid question attachment id.", code=ErrorCode.INVALID_INPUT
                    )
                file_ids_to_check.append(file_id)
        if len(file_ids_to_check) > 20:
            raise OmnigentError("Too many question attachments.", code=ErrorCode.INVALID_INPUT)
        for file_id in file_ids_to_check:
            file = file_store.get(file_id, session_id=session_id)
            if file is None or is_purged(file.source_metadata):
                raise OmnigentError(
                    "Question attachment is missing or not owned by this session.",
                    code=ErrorCode.INVALID_INPUT,
                )
    if comments is not None:
        from omnigent.runtime import get_comment_store

        comment_store = get_comment_store()
        if (
            not isinstance(comments, list)
            or not comments
            or len(comments) > 100
            or comment_store is None
        ):
            raise OmnigentError("Invalid question comments.", code=ErrorCode.INVALID_INPUT)
        for comment_id in comments:
            if (
                not isinstance(comment_id, str)
                or comment_store.get(comment_id, session_id) is None
            ):
                raise OmnigentError(
                    "Question comment is missing or not owned by this session.",
                    code=ErrorCode.INVALID_INPUT,
                )


async def _persist_elicitation_answer(
    session_id: str,
    elicitation_id: str,
    params: dict[str, Any],
    result: ElicitationResult,
    conversation_store: ConversationStore,
    file_store: FileStore | None = None,
) -> None:
    """Save the user's complete answer before resolving or delivering the card."""
    content = result.content or {}
    if not content and not _question_card_image_ids(result):
        return
    answers: list[dict[str, str]] = []
    used: set[str] = set()
    question_payload = params.get("ask_user_question")
    questions = question_payload.get("questions", []) if isinstance(question_payload, dict) else []
    for question in questions:
        if not isinstance(question, dict) or not isinstance(question.get("question"), str):
            continue
        text = question["question"]
        question_id = question.get("id")
        key = question_id if isinstance(question_id, str) and question_id in content else text
        if key not in content:
            continue
        used.add(text)
        if isinstance(question_id, str):
            used.add(question_id)
        value = content[key]
        answer = (
            "[redacted]"
            if question.get("isSecret") is True
            else "; ".join(value)
            if isinstance(value, list)
            else str(value)
        )
        entry = {"question": text, "answer": answer}
        if isinstance(question_id, str):
            entry["id"] = question_id
        answers.append(entry)
    schema = params.get("requestedSchema")
    properties = schema.get("properties", {}) if isinstance(schema, dict) else {}
    for key, value in content.items():
        if key in used:
            continue
        field = properties.get(key, {}) if isinstance(properties, dict) else {}
        title = field.get("title") if isinstance(field, dict) else None
        text = title if isinstance(title, str) else key
        if key in {"feedback", "answer"} and not field:
            text = params.get("message") or key
        elif params.get("message"):
            text = f"{params['message']}\n{text}"
        description = field.get("description") if isinstance(field, dict) else None
        if isinstance(description, str) and description:
            text = f"{text}\n{description}"
        secret = isinstance(field, dict) and (
            field.get("writeOnly") is True or field.get("format") == "password"
        )
        answer = (
            "[redacted]" if secret else "; ".join(value) if isinstance(value, list) else str(value)
        )
        answers.append({"question": text, "answer": answer})
    actor = (result.meta or {}).get("omnigent_answered_by")
    payload = {"elicitation_id": elicitation_id, "action": result.action, "answers": answers}
    if actor is not None:
        payload["answered_by"] = actor
    text = "[System: Question answered]\n" + json.dumps(payload, ensure_ascii=False)
    fingerprint = hashlib.sha256(
        json.dumps(
            {key: value for key, value in params.items() if key != "triage"}, sort_keys=True
        ).encode()
    ).hexdigest()
    stable_id = hashlib.sha256(
        f"elicitation_answer:{session_id}:{elicitation_id}:{fingerprint}".encode()
    ).hexdigest()[:32]
    attachment_ids = _question_card_image_ids(result)
    attachment_blocks = (
        await asyncio.to_thread(
            _question_card_attachment_blocks,
            attachment_ids,
            session_id=session_id,
            file_store=file_store,
        )
        if attachment_ids
        else []
    )
    item = NewConversationItem(
        type="message",
        response_id=generate_task_id(),
        data=MessageData(
            role="user",
            user_authored=actor is None,
            content=[
                {"type": "input_text", "text": text},
                *attachment_blocks,
            ],
        ),
        stable_id=stable_id,
    )
    persisted = await asyncio.to_thread(conversation_store.append, session_id, [item])
    if persisted and not persisted[0].deduplicated:
        _publish_external_conversation_item(session_id, persisted[0])


_elicitation_resolution_locks: WorkspaceScopedCache[tuple[str, str], asyncio.Lock] = (
    WorkspaceScopedCache(weakref.WeakValueDictionary)
)


async def _resolve_native_delivery(
    session_id: str,
    elicitation_id: str,
    data: dict[str, Any],
    conversation_store: ConversationStore | None,
) -> bool:
    """Accept one delivery attempt while keeping its card pending for the native receipt."""
    entry = pending_elicitations.lookup(elicitation_id, conversation_id=session_id)
    if entry is None:
        return False
    event = entry[1]
    params = event.get("params", {})
    delivery = params.get("native_delivery") if isinstance(params, dict) else None
    if not isinstance(delivery, dict):
        return False
    if params.get("target_session_id") not in (None, session_id):
        return True
    if delivery.get("state") == "sending":
        return True
    if delivery.get("state") == "unconfirmed":
        meta = data.get("_meta")
        if not isinstance(meta, dict) or not meta.get("native_delivery_attempt"):
            raise OmnigentError(
                "This client cannot retry delivery. Update Omnigent or answer in the terminal.",
                code=ErrorCode.INVALID_INPUT,
            )
        if meta.get("native_delivery_attempt") != delivery.get("attempt") or data.get(
            "action"
        ) != delivery.get("action"):
            raise OmnigentError(
                "This delivery attempt changed. Refresh the approval before retrying.",
                code=ErrorCode.INVALID_INPUT,
            )
    try:
        result = ElicitationResult.model_validate(
            {k: v for k, v in data.items() if k != "elicitation_id"}
        )
    except ValidationError as err:
        raise OmnigentError("Invalid approval payload.", code=ErrorCode.INVALID_INPUT) from err
    future = _harness_elicitation_registry.get(elicitation_id)
    if future is not None:
        if _harness_elicitation_owners.get(elicitation_id) != session_id or future.done():
            return True
    _observe_detached_result(elicitation_id, result)
    if conversation_store is not None:
        await _persist_elicitation_answer(
            session_id, elicitation_id, params, result, conversation_store
        )
    if future is not None:
        future.set_result(result)
    fingerprint = _harness_elicitation_request_fingerprint(
        ElicitationRequestParams.model_validate(params)
    )
    _prune_pre_resolved_harness_elicitations()
    _harness_pre_resolved_elicitations[elicitation_id] = _PreResolvedHarnessElicitation(
        session_id=session_id,
        created_at=time.time(),
        result=result,
        request_fingerprint=fingerprint,
    )
    waiting = {
        **event,
        "params": {
            **params,
            "native_delivery": {**delivery, "state": "sending", "action": result.action},
        },
    }
    session_stream.publish(session_id, waiting)
    if conversation_store is not None:
        await asyncio.to_thread(
            _publish_elicitation_request_to_ancestors, conversation_store, session_id, waiting
        )
    return True


async def _resolve_elicitation(
    session_id: str,
    data: dict[str, Any],
    runner_router: RunnerRouter | None,
    conversation_store: ConversationStore | None = None,
    file_store: FileStore | None = None,
) -> None:
    """Serialize a card's durable receipt and verdict; unused locks are collected."""
    key = (session_id, str(data.get("elicitation_id", "")))
    lock = _elicitation_resolution_locks.setdefault(key, asyncio.Lock())
    async with lock:
        await _resolve_elicitation_locked(
            session_id, data, runner_router, conversation_store, file_store
        )


async def _resolve_elicitation_locked(
    session_id: str,
    data: dict[str, Any],
    runner_router: RunnerRouter | None,
    conversation_store: ConversationStore | None = None,
    file_store: FileStore | None = None,
    *,
    answered_by: dict[str, str] | None = None,
    skip_runner_forward: bool = False,
) -> Literal["won", "already_resolved"]:
    """
    Resolve one outstanding elicitation from an approval payload.

    Shared by the two entry points that deliver a verdict for a
    parked elicitation: the ``type == "approval"`` branch of
    ``POST /v1/sessions/{id}/events`` and the dedicated
    ``POST /v1/sessions/{id}/elicitations/{eid}/resolve`` URL
    endpoint (URL-based elicitation). Both converge here so
    resolution semantics — server-side harness Future, sidebar
    badge clear, and runner forward — stay identical regardless of
    how the verdict arrived.

    A verdict for an id the server already timed out is refused with
    ``elicitation_timed_out`` before any effect below: the wait is
    over, and accepting a late answer would resurrect a stopped turn.

    Submitted answer content is saved before the three resolution effects below,
    independently of whether the harness can receive it.

    Three resolution effects, in order:

    1. **Server-side harness Future.** Claude-native permission
       hooks (and any other server-parked elicitation) register a
       Future in ``_harness_elicitation_registry``. If one exists
       for this id, is unresolved, and is owned by *this* session
       (cross-user guard), set its result. An
       ownership mismatch silently skips resolution — the runner
       forward below still fires so a runner-side elicitation with
       the same id can reject it on its own terms.
    2. **Sidebar badge clear.** Publish
       ``response.elicitation_resolved`` so every subscribed client
       (other tabs, the REPL TUI) flips its ``ApprovalCard`` and the
       pending-elicitation badge decrements. Idempotent.
    3. **Runner forward.** Runner-side elicitations (policy
       approvals parked in the runner's ``_pending_approvals`` dict)
       resolve when the approval event reaches the runner's
       ``/events``. Forwarded as a canonical ``approval`` event.

    :param session_id: Session/conversation identifier that owns
        the elicitation, e.g. ``"conv_abc123"``.
    :param data: Approval payload carrying the ``elicitation_id``
        correlation key plus the MCP ``ElicitationResult`` fields
        (``action``, optional ``content``), e.g.
        ``{"elicitation_id": "elicit_abc", "action": "accept"}``.
    :param runner_router: Router used to resolve the session's bound
        runner for the forward, or ``None`` in in-process setups
        (the forward is skipped when no runner is bound).
    :param conversation_store: Optional store used to mirror the
        resolved signal into ancestor streams when ``session_id`` is
        a child session. ``None`` keeps the signal scoped locally.
    """
    # Empty-string default is intentional, NOT a fail-loud miss: the
    # resolve-URL caller always supplies the id (it comes from the URL
    # path), but the public ``approval`` event caller may post a
    # malformed body. A missing id degrades gracefully below (no Future
    # matches, no resolved event published) rather than 500-ing the
    # client — the runner forward still fires so the runner can reject.
    # Attribution can only be supplied by the server's authenticated parent
    # answer path, never by a user's resolve payload or a runner's metadata.
    meta = dict(data["_meta"]) if isinstance(data.get("_meta"), dict) else {}
    meta.pop("omnigent_answered_by", None)
    if answered_by is not None:
        meta["omnigent_answered_by"] = answered_by
    if meta:
        data["_meta"] = meta
    else:
        data.pop("_meta", None)
    elicitation_id = data.get("elicitation_id", "")
    # A timed-out id belongs to a wait the server already ended. Refuse
    # the answer before the live-future and unknown-id branches can
    # tombstone or forward it, so the stop is authoritative: no runner
    # forward, no resolved publish, no overwrite of the replay record.
    timed_out_record = (
        _harness_pre_resolved_elicitations.get(elicitation_id)
        if isinstance(elicitation_id, str) and elicitation_id
        else None
    )
    if (
        timed_out_record is not None
        and timed_out_record.timed_out
        and timed_out_record.session_id == session_id
    ):
        raise OmnigentError(
            "This approval timed out and the turn was stopped.",
            code=ErrorCode.ELICITATION_TIMED_OUT,
        )
    pending_entry = next(
        (
            event
            for event in pending_elicitations.snapshot_for(session_id)
            if event.get("elicitation_id") == elicitation_id
        ),
        None,
    )
    if answered_by is not None and pending_entry is None:
        return "already_resolved"
    reuse_verdict = False
    if (
        pending_entry is None
        and timed_out_record is not None
        and timed_out_record.session_id == session_id
        and timed_out_record.result is not None
    ):
        # A duplicate must not replace the winning verdict while the native
        # hook is reconnecting and its receipt has already been saved.
        data.clear()
        data.update(
            {
                "elicitation_id": elicitation_id,
                **timed_out_record.result.model_dump(exclude_none=True),
            }
        )
        reuse_verdict = True
    if (
        not reuse_verdict
        and isinstance(data.get("_meta"), dict)
        and (
            "omnigent_question_images" in data["_meta"] or "omnigent_comment_ids" in data["_meta"]
        )
    ):
        if pending_entry is None:
            raise OmnigentError(
                "Question card is no longer pending.", code=ErrorCode.INVALID_INPUT
            )
        try:
            result_for_attachments = ElicitationResult.model_validate(
                {key: value for key, value in data.items() if key != "elicitation_id"}
            )
        except ValidationError as exc:
            raise OmnigentError(
                "Invalid question attachment verdict.", code=ErrorCode.INVALID_INPUT
            ) from exc
        _validate_question_card_attachments(
            result_for_attachments,
            session_id,
            pending_entry.get("params"),
            file_store,
        )
    if not reuse_verdict and isinstance(elicitation_id, str):
        raw_content = data.get("content")
        content = raw_content if isinstance(raw_content, dict) else {}
        request_params = pending_entry.get("params") if pending_entry is not None else None
        if not isinstance(request_params, dict):
            if "request_fingerprint" in content:
                raise OmnigentError(
                    "This command approval is no longer pending.", code=ErrorCode.INVALID_INPUT
                )
        elif request_params.get("phase") == "codex_command_approval":
            displayed_fingerprint = content.get("request_fingerprint")
            current_fingerprint = request_params.get("approval_request_fingerprint")
            parked = _harness_parked_elicitations.get(elicitation_id)
            try:
                pending_fingerprint = _harness_elicitation_request_fingerprint(
                    ElicitationRequestParams.model_validate(request_params)
                )
            except ValidationError as err:
                raise OmnigentError(
                    "Invalid command approval request.", code=ErrorCode.INVALID_INPUT
                ) from err
            if (
                displayed_fingerprint != current_fingerprint
                or (content.get("remember") is True and not isinstance(current_fingerprint, str))
                or (
                    parked is not None
                    and (
                        parked.session_id != session_id
                        or _harness_elicitation_owners.get(elicitation_id, session_id)
                        != session_id
                        or parked.request_fingerprint != pending_fingerprint
                    )
                )
            ):
                raise OmnigentError(
                    "This command approval changed. Refresh it before answering.",
                    code=ErrorCode.INVALID_INPUT,
                )
    if isinstance(elicitation_id, str) and await _resolve_native_delivery(
        session_id, elicitation_id, data, conversation_store
    ):
        return "won"
    if conversation_store is not None and pending_entry is not None:
        params = pending_entry.get("params")
        try:
            answer_result = ElicitationResult.model_validate(
                {key: value for key, value in data.items() if key != "elicitation_id"}
            )
        except ValidationError:
            answer_result = None
        if (
            isinstance(params, dict)
            and answer_result is not None
            and params.get("target_session_id") in (None, session_id)
            and _harness_elicitation_owners.get(elicitation_id, session_id) == session_id
        ):
            _observe_detached_result(elicitation_id, answer_result)
            await _persist_elicitation_answer(
                session_id,
                elicitation_id,
                params,
                answer_result,
                conversation_store,
                file_store=file_store,
            )
    harness_future = _harness_elicitation_registry.get(elicitation_id)
    if harness_future is not None and not harness_future.done():
        # Only the session that owns this elicitation
        # may resolve its server-side Future. A mismatch skips
        # resolution (the runner forward still fires below).
        if _harness_elicitation_owners.get(elicitation_id) == session_id:
            result_payload = {k: v for k, v in data.items() if k != "elicitation_id"}
            try:
                verdict_result = ElicitationResult.model_validate(result_payload)
            except ValidationError:
                _logger.warning(
                    "Invalid approval payload for %r",
                    elicitation_id,
                    exc_info=True,
                )
            else:
                _observe_detached_result(elicitation_id, verdict_result)
                harness_future.set_result(verdict_result)
                # The waiter may be a zombie: a proxy can sever the
                # long-poll client-side while holding the backend
                # connection open, so the verdict set above is written to
                # a connection nobody reads and disconnect detection never
                # fires. Tombstone the verdict too, so a re-park of the
                # same stable id adopts it instead of re-asking; a verdict
                # that WAS delivered leaves a tombstone that ages out
                # unconsumed (session-checked, TTL-pruned). The parked
                # waiter's request fingerprint rides along so a LATER,
                # different question reusing the id can't inherit it.
                _parked_for_fingerprint = _harness_parked_elicitations.get(elicitation_id)
                _prune_pre_resolved_harness_elicitations()
                _harness_pre_resolved_elicitations[elicitation_id] = (
                    _PreResolvedHarnessElicitation(
                        session_id=session_id,
                        created_at=time.time(),
                        result=verdict_result,
                        request_fingerprint=(
                            _parked_for_fingerprint.request_fingerprint
                            if _parked_for_fingerprint is not None
                            else None
                        ),
                    )
                )
                _prune_pre_resolved_harness_elicitations()
    elif (
        harness_future is None
        and isinstance(elicitation_id, str)
        and elicitation_id
        and not reuse_verdict
    ):
        # Nothing parked (severed long-poll mid-retry, or a runner-side
        # id that just ages out) — tombstone the verdict so a re-park
        # returns it; consume is session-checked, so no cross-session use.
        result_payload = {k: v for k, v in data.items() if k != "elicitation_id"}
        try:
            pre_resolved = ElicitationResult.model_validate(result_payload)
        except ValidationError:
            pre_resolved = None
        if pre_resolved is not None:
            # The pending index still holds the answered prompt (the
            # resolved fan-out below drains it), so fingerprint the
            # tombstone with the question's params: a later, different
            # question that reuses this id must not inherit the verdict.
            gap_fingerprint: str | None = None
            pending_entry = pending_elicitations.lookup(elicitation_id, conversation_id=session_id)
            if pending_entry is not None:
                try:
                    gap_fingerprint = _harness_elicitation_request_fingerprint(
                        ElicitationRequestParams.model_validate(pending_entry[1].get("params"))
                    )
                except ValidationError:
                    gap_fingerprint = None
            _prune_pre_resolved_harness_elicitations()
            _harness_pre_resolved_elicitations[elicitation_id] = _PreResolvedHarnessElicitation(
                session_id=session_id,
                created_at=time.time(),
                result=pre_resolved,
                request_fingerprint=gap_fingerprint,
            )
            _prune_pre_resolved_harness_elicitations()
    # Wake a currently-parked long-poll via resolved_elsewhere, not only its
    # Future: setting the Future alone races the sever/re-park cycle and the
    # ASK-gated call hangs. Set the event directly; the signal helper's
    # parked-is-None branch would clobber the verdict-carrying tombstone.
    if isinstance(elicitation_id, str) and elicitation_id:
        _parked = _harness_parked_elicitations.get(elicitation_id)
        if _parked is not None and _harness_elicitation_owners.get(elicitation_id) == session_id:
            _parked.resolved_elsewhere.set()

    # Fan-out for every other subscribed client (other tabs, REPL
    # TUI). Idempotent vs. the runner's own ``wait_for_user_approval``
    # finally / harness hook finally — those also publish for the id.
    # The verdict rides along so the parent-side resolution notice
    # states how the gate was answered instead of a bare "resolved".
    if isinstance(elicitation_id, str) and elicitation_id:
        _publish_elicitation_resolved(
            session_id, elicitation_id, action=data.get("action"), answered_by=answered_by
        )
        if conversation_store is not None:
            await asyncio.to_thread(
                _publish_elicitation_resolved_to_ancestors,
                conversation_store,
                session_id,
                elicitation_id,
                data.get("action"),
                answered_by=answered_by,
            )
    # Runner-side elicitations (policy approvals, scaffold dispatch)
    # resolve when the canonical approval event reaches the runner.
    if not skip_runner_forward:
        await _forward_approval_to_runner(session_id, data, runner_router)
    return "won"


def _spawn_native_approval_popup_forward(
    session_id: str, elicitation_id: str, message: str, policy_name: str | None = None
) -> None:
    """
    Ask the bound runner to pop a native-terminal modal for a parked ASK.

    Fire-and-forget. Forwards the same ``cost_approval_popup`` control event
    the cost gate uses — the runner dispatch + popup launcher are
    policy-agnostic — so a user working in the native terminal can answer a
    parked tool-policy ASK there, not only in the web ApprovalCard. (Native
    tool-policy ASKs were moved server-side, which took them out of the
    TUI; this puts them back.) The popup resolves the SAME elicitation via
    the same resolve endpoint the web card uses, so whichever surface
    answers first releases the gate. Non-native harnesses 204 no-op on the
    runner.

    :param session_id: Omnigent session id, e.g. ``"conv_abc123"``.
    :param elicitation_id: The parked elicitation's id, e.g. ``"elicit_x"``.
    :param message: The approval reason shown in the popup.
    :param policy_name: Name of the deciding policy, rendered as the
        popup header so it reflects the actual policy rather than a
        hardcoded cost-budget label. ``None`` falls back to a generic
        header on the runner.
    :returns: None. Fire-and-forget: forwarding failures (runner offline,
        no runner bound) are swallowed by ``_forward_session_change_to_runner``
        and never block the gate — the web ApprovalCard remains the surface.
    """

    async def _forward() -> None:
        await _forward_session_change_to_runner(
            session_id,
            get_server_runner_router(),
            {
                "type": "cost_approval_popup",
                "elicitation_id": elicitation_id,
                "message": message,
                "policy_name": policy_name,
            },
        )

    task = asyncio.create_task(_forward())
    _native_popup_forward_tasks.add(task)
    task.add_done_callback(_native_popup_forward_tasks.discard)


def _spawn_native_blocked_notice_forward(
    session_id: str, message: str, policy_name: str | None = None
) -> None:
    """
    Ask the bound runner to pop an INFORMATIONAL hard-block notice on the pane.

    The request-phase HARD-DENY counterpart of
    :func:`_spawn_native_approval_popup_forward`: no approve/decline (the prompt
    is blocked). opencode can only hard-block a prompt by its policy plugin
    throwing, which opencode renders as a generic "Unexpected server error";
    this forwards the policy reason so the runner can surface it as a dismissable
    tmux popup on the opencode pane. Fire-and-forget; the runner dispatch is
    harness-gated (only ``opencode-native`` pops — claude/codex already show a
    clean ``UserPromptSubmit`` block, so they no-op).

    :param session_id: Omnigent session id, e.g. ``"conv_abc123"``.
    :param message: The block reason shown in the popup.
    :param policy_name: Deciding policy, rendered as the popup header. ``None``
        falls back to a generic header on the runner.
    :returns: None. Forwarding failures (runner offline / none bound) are
        swallowed and never affect the verdict.
    """

    async def _forward() -> None:
        await _forward_session_change_to_runner(
            session_id,
            get_server_runner_router(),
            {
                "type": "policy_blocked_notice",
                "message": message,
                "policy_name": policy_name,
            },
        )

    task = asyncio.create_task(_forward())
    _native_popup_forward_tasks.add(task)
    task.add_done_callback(_native_popup_forward_tasks.discard)


async def _hold_native_ask_gate(*args: Any, **kwargs: Any) -> bool:
    """Call-time proxy so a facade patch of this symbol is honored here."""
    from omnigent.server.routes import sessions as _facade

    return await _facade._hold_native_ask_gate(*args, **kwargs)


async def _hold_native_ask_gate_impl(
    request: Request,
    *,
    session_id: str,
    phase: Phase,
    data: dict[str, Any],
    engine: PolicyEngine,
    result: PolicyResult,
    conversation_store: ConversationStore,
    elicitation_id: str | None = None,
) -> bool:
    """
    Hold a server-side ASK gate until a human resolves it.

    Publishes a ``response.elicitation_request`` (the web UI / REPL
    render the approve card) and parks a server-side Future via
    :func:`_publish_and_wait_for_harness_elicitation`, exactly as the
    ``PermissionRequest`` hook does. The human approves through the
    elicitation's resolve URL; this collapses the verdict to a single
    boolean the caller maps to ALLOW / DENY.

    Used for any phase whose ASK must be resolved on the server rather
    than by a runner-side ``wait_for_user_approval`` park:
    :attr:`Phase.TOOL_CALL` (the native ``PreToolUse`` hook gate) and
    :attr:`Phase.REQUEST` (the user-message input gate, which has no
    runner in the loop yet — see :func:`_evaluate_input_policy`).

    Unlike the old ASK→``defer`` path, the gate lives on the server,
    so a permissive native ``permission_mode`` (``acceptEdits`` /
    ``bypassPermissions``) cannot skip it — the action stays blocked
    until a real human verdict. Timeout / disconnect fail closed
    (return ``False`` → DENY).

    On approve, the ASK-accumulated ``set_labels`` / ``state_updates``
    are applied (POLICIES.md §7.2: side effects land only on approve);
    a denied / timed-out ASK leaves no trace.

    :param request: FastAPI request, for upstream-disconnect detection
        inside the parking helper.
    :param session_id: Omnigent session id, e.g. ``"conv_abc123"``.
    :param phase: Enforcement phase being gated, e.g.
        :attr:`Phase.TOOL_CALL` or :attr:`Phase.REQUEST`.
    :param data: The proto event ``data`` — for a tool call,
        ``{"name": "Bash", "arguments": {"command": "ls"}}``; for a
        request, the user ``message`` body
        (``{"role": "user", "content": [...]}``).
    :param engine: The policy engine, used to resolve the per-policy
        ``ask_timeout`` and to apply approved side effects.
    :param result: The composed ASK :class:`PolicyResult` — carries
        the reason, deciding_policy, and withheld set_labels.
    :param conversation_store: Store used to mirror child-session
        prompts into ancestor streams.
    :param elicitation_id: Optional stable re-attach id from the
        calling hook, e.g. ``"elicit_evaluate_abc123"``. When supplied,
        ``_publish_and_wait_for_harness_elicitation`` re-attaches to the
        existing parked elicitation rather than publishing a new card —
        used by ``POST /policies/evaluate`` retries so a hook retry after
        a transient 5xx / connect-drop does not prompt the human twice.
        ``None`` mints a fresh id (the default for non-retry callers).
    :returns: ``True`` iff a human accepted; ``False`` on cancel /
        timeout / disconnect (fail closed).
    :raises ElicitationDeclinedError: when the human explicitly
        declines (``action == "decline"``). Callers should abort the
        turn rather than continuing with a DENY.
    """
    tool_name = data.get("name")
    tool_input = data.get("arguments")
    params = ElicitationRequestParams(
        mode="form",
        message=result.reason or "Approval required",
        requestedSchema={},
        phase=phase.value,
        policy_name=result.deciding_policy or "unknown",
        content_preview=json.dumps(data)[:1024],
    )
    # Per-policy ``ask_timeout`` override wins over the spec-level default.
    timeout_s = float(resolve_ask_timeout(engine, result))
    # Use the caller-supplied id when present (hook retries re-attach to
    # the same elicitation); otherwise mint a fresh one so we can surface
    # this ASK in the native terminal before parking on the web verdict.
    if elicitation_id is None:
        elicitation_id = f"elicit_{secrets.token_hex(16)}"
    _spawn_native_approval_popup_forward(
        session_id, elicitation_id, params.message, result.deciding_policy
    )
    verdict = await _publish_and_wait_for_harness_elicitation(
        request,
        session_id=session_id,
        params=params,
        timeout_s=timeout_s,
        elicitation_id=elicitation_id,
        conversation_store=conversation_store,
        tool_name=tool_name if isinstance(tool_name, str) else None,
        tool_input=tool_input if isinstance(tool_input, dict) else None,
    )
    # Explicit user decline → raise so callers can abort the turn rather
    # than feeding a DENY message to the LLM and letting it continue.
    if verdict is not None and verdict.action == "decline":
        raise ElicitationDeclinedError(
            result.reason or "",
            policy_name=result.deciding_policy,
        )
    approved = verdict is not None and verdict.action == "accept"
    if approved:
        # POLICIES.md §7.2: writes accumulated by the ASKing policy
        # land only on approve.
        def apply_approved_writes() -> None:
            if result.set_labels:
                engine.apply_label_writes(result.set_labels)
            if result.state_updates:
                with contextlib.suppress(ConversationNotFoundError):
                    engine.apply_state_updates(result.state_updates, approved=True)

        if result.set_labels or result.state_updates:
            await asyncio.to_thread(apply_approved_writes)
    return approved


async def _persist_external_antigravity_subagent_start(
    parent_id: str,
    parent_conv: Conversation,
    body: SessionEventInput,
    conversation_store: ConversationStore,
) -> str:
    """
    Mint or update a child Conversation for an agy sub-agent.

    agy spawns each sub-agent as its own cascade and names them on the parent's
    ``INVOKE_SUBAGENT`` step; the reader posts one of these per named child so
    the Agents rail can show it. Unlike claude (which is discovered from an
    on-disk ``subagents/`` directory) the child already has a stable id of its
    own, so that id is both the label and the title's unique half.

    Idempotent: a redelivered start for the same ``cascade_id`` resolves to the
    existing row and upserts labels rather than minting a duplicate.

    :param parent_id: Parent antigravity-native conversation id, e.g.
        ``"conv_parent987"``.
    :param parent_conv: Pre-fetched parent row.
    :param body: POST event body. Required ``data.cascade_id``; optional
        ``role``, ``agent_type``, ``tool_call_id``.
    :param conversation_store: Store for reading/creating child rows.
    :returns: Child conversation id, e.g. ``"conv_child456"``.
    :raises OmnigentError: 400 if ``cascade_id`` is missing, or the parent has
        no bound agent.
    """
    cascade_id = body.data.get("cascade_id")
    if not isinstance(cascade_id, str) or not cascade_id:
        raise OmnigentError(
            "external_antigravity_subagent_start requires non-empty data.cascade_id",
            code=ErrorCode.INVALID_INPUT,
        )
    if parent_conv.agent_id is None:
        raise OmnigentError(
            f"parent session {parent_id!r} has no agent_id; cannot "
            "create an antigravity-native sub-agent child",
            code=ErrorCode.INVALID_INPUT,
        )
    role = body.data.get("role")
    agent_type = body.data.get("agent_type")
    title = _antigravity_subagent_title(
        role if isinstance(role, str) else "",
        cascade_id,
    )
    labels = _antigravity_subagent_labels_from_body(cascade_id, body)
    existing = await asyncio.to_thread(
        _find_subagent_child_by_title, conversation_store, parent_id, title
    )
    if existing is not None:
        await asyncio.to_thread(conversation_store.set_labels, existing.id, labels)
        await record_subagent_activity(
            existing.id, "delegated", conversation_store, parent_id=parent_id
        )
        return existing.id
    return await _create_and_publish_antigravity_child(
        parent_id,
        parent_conv,
        title,
        agent_type if isinstance(agent_type, str) else "",
        labels,
        conversation_store,
    )


async def _persist_external_codex_subagent_start(
    parent_id: str,
    parent_conv: Conversation,
    body: SessionEventInput,
    conversation_store: ConversationStore,
    *,
    allow_side_chat: bool = False,
) -> str:
    """
    Mint or update a child Conversation for a Codex AgentControl sub-agent.

    Idempotent: repeated POSTs for the same ``thread_id`` return the
    existing child id and upsert any new labels.

    :param parent_id: Parent codex-native conversation id, e.g.
        ``"conv_parent987"``.
    :param parent_conv: Pre-fetched parent row.
    :param body: POST event body with ``data.thread_id`` required.
    :param conversation_store: Store for reading/creating child rows.
    :param allow_side_chat: Whether the caller is the owner or bound runner.
    :returns: Child conversation id, e.g. ``"conv_child456"``.
    :raises OmnigentError: If ``thread_id`` is missing or parent has
        no bound agent.
    """
    thread_id = body.data.get("thread_id")
    if not isinstance(thread_id, str) or not thread_id:
        raise OmnigentError(
            "external_codex_subagent_start requires non-empty data.thread_id",
            code=ErrorCode.INVALID_INPUT,
        )
    if parent_conv.agent_id is None:
        raise OmnigentError(
            f"parent session {parent_id!r} has no agent_id; cannot "
            "create a codex-native sub-agent child",
            code=ErrorCode.INVALID_INPUT,
        )
    existing = await asyncio.to_thread(
        _find_codex_native_subagent_child, conversation_store, parent_id, thread_id
    )
    labels = _codex_subagent_labels_from_body(thread_id, body)
    from omnigent.harnesses.codex_native.side_chat import is_side_chat_child

    if is_side_chat_child(labels) and not allow_side_chat:
        raise OmnigentError(
            "Only the session's owner can start a side chat", code=ErrorCode.FORBIDDEN
        )
    if existing is not None:
        await asyncio.to_thread(conversation_store.set_labels, existing.id, labels)
        await record_subagent_activity(
            existing.id, "delegated", conversation_store, parent_id=parent_id
        )
        return existing.id
    return await _create_and_publish_codex_child(
        parent_id,
        parent_conv,
        thread_id,
        labels,
        conversation_store,
    )


async def _persist_external_devin_subagent_start(
    parent_id: str,
    parent_conv: Conversation,
    body: SessionEventInput,
    conversation_store: ConversationStore,
) -> str:
    """
    Mint or update a child Conversation for a Devin ``run_subagent`` sub-agent.

    Devin runs each delegate as a chain inside the parent session's message
    forest, not as its own session; the forwarder reconstructs that chain from
    Devin's SQLite store on completion and posts it here as a child.

    Idempotent: the forwarder re-posts a sub-agent each time it mirrors the
    (already finished, stable) transcript, so repeated POSTs for the same
    ``agent_id`` return the existing child id and upsert any new labels.

    :param parent_id: Parent devin-native conversation id, e.g. ``"conv_parent987"``.
    :param parent_conv: Pre-fetched parent row.
    :param body: POST event body with ``data.agent_id`` required; optional
        ``title``, ``tool_use_id``.
    :param conversation_store: Store for reading/creating child rows.
    :returns: Child conversation id, e.g. ``"conv_child456"``.
    :raises OmnigentError: If ``agent_id`` is missing or the parent has no bound agent.
    """
    agent_id = body.data.get("agent_id")
    if not isinstance(agent_id, str) or not agent_id:
        raise OmnigentError(
            "external_devin_subagent_start requires non-empty data.agent_id",
            code=ErrorCode.INVALID_INPUT,
        )
    if parent_conv.agent_id is None:
        raise OmnigentError(
            f"parent session {parent_id!r} has no agent_id; cannot "
            "create a devin-native sub-agent child",
            code=ErrorCode.INVALID_INPUT,
        )
    existing = await asyncio.to_thread(
        _find_devin_native_subagent_child, conversation_store, parent_id, agent_id
    )
    labels = _devin_subagent_labels_from_body(agent_id, body)
    if existing is not None:
        await asyncio.to_thread(conversation_store.set_labels, existing.id, labels)
        return existing.id
    return await _create_and_publish_devin_child(
        parent_id, parent_conv, agent_id, labels, conversation_store
    )


def _native_mirror_lock(session_id: str) -> asyncio.Lock:
    """
    Return the lock serializing native transcript mirrors for one conversation.

    The persist site probes the store for an already-persisted mirror, drains
    the pending-input queue, and appends — three steps that must not interleave
    with a retry of the same mirror, or the retry can pass the probe, match a
    newer identical queued message, and write undelivered pairs for entries
    that are still on their way. Get-or-create is race-free because there is no
    ``await`` between the lookup and the insert (single event loop).

    :param session_id: Conversation id whose mirrors are serialized.
    :returns: A process-wide :class:`asyncio.Lock` shared by every concurrent
        mirror for ``session_id``.
    """
    lock = _native_mirror_locks.get(session_id)
    if lock is None:
        lock = asyncio.Lock()
        _native_mirror_locks[session_id] = lock
    return lock


def _shell_command_input(item: NewConversationItem) -> str | None:
    """Return a mirrored shell input's command, excluding its output half."""
    if (
        item.type == "terminal_command"
        and isinstance(item.data, TerminalCommandData)
        and item.data.kind == "input"
    ):
        return item.data.input or None
    return None


def _drains_pending_inputs(item: NewConversationItem) -> bool:
    """
    Whether a mirrored item settles a queued web message.

    User messages, slash commands, and shell-command inputs can settle web
    submissions. Assistant messages, tool items, and shell outputs cannot.

    :param item: The parsed external item.
    :returns: ``True`` when persisting *item* drains a pending-input entry.
    """
    if item.type == "slash_command":
        return isinstance(item.data, SlashCommandData)
    if item.type == "terminal_command":
        return _shell_command_input(item) is not None
    return (
        item.type == "message"
        and isinstance(item.data, MessageData)
        and item.data.role == "user"
        and not item.data.is_meta
        and not _is_native_interrupt_record(item.data)
    )


async def _persist_external_conversation_item(
    session_id: str,
    conv: Conversation,
    body: SessionEventInput,
    conversation_store: ConversationStore,
    created_by: str | None = None,
    background_title_coordinator: BackgroundSessionTitleCoordinator | None = None,
    enabled: bool = True,
    on_direct_input: Callable[[], Awaitable[None]] | None = None,
) -> tuple[str | None, bool]:
    """
    Persist and broadcast a conversation item produced outside AP.

    Serialized per conversation (see :func:`_native_mirror_lock`) so a retried
    mirror observes the first attempt's commit before it touches the
    pending-input queue, and shielded from the caller's cancellation: a
    request dropped mid-append must still settle the queue entries it holds
    and publish its receipts, or they would stay held until the TTL and the
    live tab would never be acknowledged. See
    :func:`_persist_external_conversation_item_unlocked` for the parameters
    and behaviour.

    :returns: Store-assigned conversation item id and whether this was a replay.
    """
    task = asyncio.ensure_future(
        _persist_external_conversation_item_serialized(
            session_id,
            conv,
            body,
            conversation_store,
            created_by=created_by,
            background_title_coordinator=background_title_coordinator,
            enabled=enabled,
            on_direct_input=on_direct_input,
        )
    )
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        # The detached persist finishes on its own; keep its failure visible.
        task.add_done_callback(lambda done: _log_detached_mirror_persist(session_id, done))
        raise


def _log_detached_mirror_persist(session_id: str, task: asyncio.Task[Any]) -> None:
    """
    Log a native mirror persist that failed after its request was cancelled.

    :param session_id: Conversation the mirror belonged to.
    :param task: The finished shielded persist task.
    """
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        _logger.warning(
            "native mirror persist for session=%s failed after its request was cancelled: %r",
            session_id,
            exc,
            extra={"session_id": session_id},
        )


async def _preserve_unmatched_annotation(
    conversation_store: ConversationStore,
    session_id: str,
    drained: pending_inputs.DrainedInput,
) -> bool:
    """Keep an annotation pending when a mirror has no matching text."""
    if (
        not isinstance(conversation_store, SqlAlchemyConversationStore)
        or drained.stable_id is None
    ):
        return False
    receipt = await asyncio.to_thread(
        conversation_store.annotation_receipt_for_item, session_id, drained.stable_id
    )
    if receipt is None:
        return False
    pending_inputs.restore(session_id, drained)
    pending_inputs.mark_uncertain(session_id)
    await asyncio.to_thread(
        conversation_store.mark_annotation_uncertain, session_id, drained.stable_id
    )
    return True


async def _persist_external_conversation_item_serialized(
    session_id: str,
    conv: Conversation,
    body: SessionEventInput,
    conversation_store: ConversationStore,
    created_by: str | None = None,
    background_title_coordinator: BackgroundSessionTitleCoordinator | None = None,
    enabled: bool = True,
    on_direct_input: Callable[[], Awaitable[None]] | None = None,
) -> tuple[str | None, bool]:
    """
    Run :func:`_persist_external_conversation_item_unlocked` under the mirror lock.

    :returns: Store-assigned conversation item id and whether this was a replay.
    """
    async with _native_mirror_lock(session_id):
        return await _persist_external_conversation_item_unlocked(
            session_id,
            conv,
            body,
            conversation_store,
            created_by=created_by,
            background_title_coordinator=background_title_coordinator,
            enabled=enabled,
            on_direct_input=on_direct_input,
        )


async def _persist_external_conversation_item_unlocked(
    session_id: str,
    conv: Conversation,
    body: SessionEventInput,
    conversation_store: ConversationStore,
    created_by: str | None = None,
    background_title_coordinator: BackgroundSessionTitleCoordinator | None = None,
    enabled: bool = True,
    on_direct_input: Callable[[], Awaitable[None]] | None = None,
) -> tuple[str | None, bool]:
    """
    Persist and broadcast a conversation item produced outside AP.

    This is the transcript bridge path for native Claude. It appends
    user messages, assistant messages, tool calls, and tool results
    without starting or steering the placeholder Omnigent agent.

    :param session_id: Session/conversation identifier,
        e.g. ``"conv_abc123"``.
    :param conv: Conversation row for title seeding.
    :param body: External item event body.
    :param conversation_store: Store used to append the item.
    :param on_direct_input: Called once a newly persisted input landed that no
        queued message accounts for: a person typing in the native terminal, not
        a web or automation message's echo or a replayed item. Its failure is
        logged and never fails the persist.
    :param created_by: Authenticated identity of the actor whose
        request triggered the forwarder POST, e.g.
        ``"alice@example.com"``. Used to attribute user messages typed
        directly in the native terminal (no pending-input entry exists
        for those). ``None`` in single-user / unauthenticated mode —
        no label is stamped in that case.
    :returns: Store-assigned item id and whether this was a replay. An omitted
        legacy reasoning item returns ``(None, True)`` without changing history.
    """
    item = _new_external_conversation_item(session_id, body)
    if "recovery_after" in body.data:
        after = body.data["recovery_after"]
        if (
            conv.kind != "sub_agent"
            or conv.labels.get("omnigent.wrapper") != "claude-code-native-ui-subagent"
            or item.idempotency_key is None
            or (after is not None and (not isinstance(after, str) or not after))
        ):
            raise OmnigentError(
                "Invalid native child recovery cursor", code=ErrorCode.INVALID_INPUT
            )
    existing = (
        await asyncio.to_thread(
            conversation_store.find_idempotent_item, session_id, item.idempotency_key
        )
        if item.idempotency_key is not None
        else None
    )
    saved_marker = (
        existing.data.auto_retry
        if existing is not None and isinstance(existing.data, MessageData)
        else None
    )
    correlated_retry = body.data.get("input_id") is not None
    if saved_marker is not None or correlated_retry:
        if not (
            isinstance(item.data, MessageData)
            and item.data.role == "user"
            and not item.data.is_meta
            and item.idempotency_key is not None
            and _message_text(item.data.content) == "retry"
        ):
            raise OmnigentError("Invalid native retry echo", code=ErrorCode.INVALID_INPUT)
        marker = saved_marker
        if correlated_retry:
            if existing is not None and (
                saved_marker is None or saved_marker.input_id != body.data["input_id"]
            ):
                raise OmnigentError("Native source input changed", code=ErrorCode.CONFLICT)
            marker = await asyncio.to_thread(
                native_retry_marker,
                conversation_store,
                session_id,
                body.data["input_id"],
                body.data.get("input_turn_id"),
                body.data["source_id"].strip(),
                body.data.get("item_data", {}).get("auto_retry"),
            )
            if existing is not None and saved_marker != marker:
                raise OmnigentError("Native source input changed", code=ErrorCode.CONFLICT)
        assert marker is not None
        supplied_marker = body.data.get("item_data", {}).get("auto_retry")
        if supplied_marker is not None and supplied_marker != marker.model_dump(mode="json"):
            raise OmnigentError("Native retry marker changed", code=ErrorCode.INVALID_INPUT)
        item = item.model_copy(
            update={"data": item.data.model_copy(update={"auto_retry": marker})}
        )
        if existing is not None and not existing.matches_native_replay(item, exact_source=True):
            raise OmnigentError("Native source data changed", code=ErrorCode.CONFLICT)
    if "recovery_after" in body.data:
        after = body.data["recovery_after"]
        historical = item.model_copy(update={"native_recovery": True, "recovery_after": after})
        try:
            persisted = (
                await asyncio.to_thread(conversation_store.append, session_id, [historical])
            )[0]
        except NativeRecoveryItemSkipped:
            return None, True
        except NativeReplayConflictError as exc:
            raise OmnigentError(str(exc), code=ErrorCode.CONFLICT) from exc
        # Hydration is not new input or work: no pending-input consumption,
        # title generation, unread event, elicitation, or Runner delivery.
        return persisted.id, True
    source_id = body.data.get("source_id")
    is_peer_wake_marker = (
        isinstance(source_id, str)
        and source_id.strip().endswith(f":0:{PEER_MESSAGE_WAKE_KIND}")
        and item.type == "message"
        and isinstance(item.data, MessageData)
        and item.data.role == "user"
        and item.data.content == [{"type": "input_text", "text": PEER_MESSAGE_WAKE_TEXT}]
    )
    is_recovery_echo = False
    if isinstance(item.data, MessageData) and is_native_recovery_echo(item.data):
        recovery = await asyncio.to_thread(conversation_store.get_session_recovery, session_id)
        is_recovery_echo = recovery is not None and recovery.accepts_native_echo
        item = item.model_copy(update={"recovery_prompt_echo": is_recovery_echo})
    # System prompts have no queued input. Preserve the same decision through the append.
    drains_pending_inputs = _drains_pending_inputs(item) and not (
        is_peer_wake_marker or is_recovery_echo
    )
    if is_peer_wake_marker and isinstance(item.data, MessageData):
        # The wire marker is hidden so older servers also preserve pending uploads.
        item = item.model_copy(update={"data": item.data.model_copy(update={"is_meta": False})})
    if item.idempotency_key is not None and drains_pending_inputs:
        # A forwarder retry of a mirror already persisted under its source-derived
        # key: nothing to drain, persist or publish. Draining again could match a
        # NEWER identical queued message and mark everything queued in between
        # as undelivered. Items that never touch the queue skip the lookup; their
        # retries are absorbed by the idempotent append below.
        if existing is not None:
            return existing.id, True
    expired_receipts = (
        await restore_pending_inputs(
            conversation_store,
            session_id,
            annotation_only=STARTUP_LABEL not in conv.labels,
        )
        if drains_pending_inputs
        else []
    )
    # A native user message round-tripping back from the transcript:
    # drain its optimistic pending-input entry and fold the entry's file
    # blocks (image / file) into the item BEFORE persisting. The transcript
    # is text-only, so without this the image is dropped from durable
    # history and disappears on every reload / navigation.
    # The vendor CLI's own interrupt record is exempt: it is synthesized by
    # Claude (not a queued web message) and has no pending entry, so
    # draining for it would hand the queued message's uploads to the marker.
    cleared_pending_id: str | None = None
    drained: pending_inputs.DrainedInput | None = None
    match_method: str | None = None
    delivery_confirmed = False
    source_less_successors: frozenset[str] = frozenset()
    # Every drain below holds its entries in place (``hold=True``): they keep
    # their slot until the append settles, so a failed append restores the
    # queue exactly and a refill meanwhile cannot evict them. Older entries a
    # text match jumped over: a user message with a retry-safe identity
    # surfaces them as undelivered; a source-less mirror or a slash command
    # only holds them and puts them back afterwards.
    skipped_pending: list[pending_inputs.DrainedInput] = []
    uncertain_pending: list[pending_inputs.DrainedInput] = []
    held_older: list[pending_inputs.DrainedInput] = []
    original_held: list[pending_inputs.DrainedInput] = []
    if drains_pending_inputs and item.type == "message" and isinstance(item.data, MessageData):
        # Match the mirror to its entry by text: a pasted message the TUI never
        # recorded leaves a stale head entry, and draining by position would
        # hand it to THIS message (see ``omnigent.runtime.pending_inputs``).
        # Skipped older entries are persisted as undelivered. A miss falls back
        # to the oldest entry, except for Kiro, whose prompt text is exact.
        text = _message_text(item.data.content) or ""
        agent_message_candidate = body.data.get("agent_message_candidate") is True
        if item.data.auto_retry is not None:
            pending_id = pending_inputs.pending_id_for_stable_id(
                session_id, item.data.auto_retry.input_id
            )
            matched = pending_inputs.MatchedDrain(
                matched=pending_inputs.resolve(session_id, pending_id, hold=True)
                if pending_id is not None
                else None,
                skipped=[],
                match_method="input_id",
            )
        else:
            native_agent = _native_coding_agent_for_session(conv)
            matched = pending_inputs.resolve_matching_text(
                session_id,
                text,
                hold=True,
                claude_commands=native_agent is not None
                and native_agent.harness == "claude-native",
                expired_receipts=expired_receipts,
            )
        drained = matched.matched
        match_method = matched.match_method
        original_held = [*matched.skipped, *matched.uncertain]
        if drained is not None:
            original_held.append(drained)
        if agent_message_candidate:
            # Ambiguous markup can be direct terminal input. Only its exact
            # pending match is evidence of a web submission; preserve others.
            held_older = [*matched.skipped, *matched.uncertain]
        elif (
            item.stable_id is not None
            or item.idempotency_key is not None
            or _is_kiro_native_session(conv)
        ):
            skipped_pending = [
                pending_inputs.classify_missing_native_record(entry) for entry in matched.skipped
            ]
            # Jumped-over entries that a positional drain may already have
            # settled: drained without an undelivered record.
            uncertain_pending = matched.uncertain
        else:
            # A mirror without a source id cannot be told from a retry of an
            # already-persisted one, and a retry matching a newer identical
            # message would brand everything queued in between undelivered.
            # Leave the older entries queued for a later mirror instead.
            held_older = [*matched.skipped, *matched.uncertain]
        try:
            if (
                drained is None
                and match_method
                not in ("attachment_attempt", "unattributed_claim", "expired_receipt")
                and item.data.auto_retry is None
                and not agent_message_candidate
                and not _is_kiro_native_session(conv)
            ):
                # The s10-guarded fallback: drain the FIFO head unless an
                # attachment-bearing head clearly differs from the mirrored text.
                drained = pending_inputs.resolve_oldest_for_mirrored_text(
                    session_id,
                    _message_text(item.data.content) or "",
                    hold=True,
                )
                if drained is not None:
                    original_held.append(drained)
                    match_method = "fifo_fallback"
                    if await _preserve_unmatched_annotation(
                        conversation_store, session_id, drained
                    ):
                        drained = None
                        match_method = None
                    else:
                        # The mirror's true owner may be any entry still queued.
                        pending_inputs.mark_uncertain(session_id)
            if skipped_pending:
                skipped_pending = [
                    entry
                    for entry in skipped_pending
                    if not await _preserve_unmatched_annotation(
                        conversation_store, session_id, entry
                    )
                ]
            if uncertain_pending:
                uncertain_pending = [
                    entry
                    for entry in uncertain_pending
                    if not await _preserve_unmatched_annotation(
                        conversation_store, session_id, entry
                    )
                ]
        except Exception:
            _restore_drained_inputs(session_id, original_held, None)
            raise
        if drained is not None:
            cleared_pending_id = drained.pending_id
            prior_unconfirmed = pending_inputs.matches_unconfirmed_input_text(session_id, text)
            clean_exact_match = match_method in (
                "normalized_text",
                "attachment_normalized_text",
            ) and not (drained.uncertain or drained.interrupted)
            delivery_confirmed = match_method in ("input_id", "attachment_attempt") or (
                match_method != "fifo_fallback"
                and not (
                    matched.shared_text
                    or drained.uncertain
                    or drained.interrupted
                    or prior_unconfirmed
                )
            )
            if match_method == "injected_prefix_text":
                item = item.model_copy(
                    update={"data": item.data.model_copy(update={"content": drained.content})}
                )
            item = _merge_pending_file_blocks(item, drained.content)
            # A text match preserves the sender recorded at POST time. FIFO
            # settlement alone does not establish authorship of the mirror.
            if (
                drained.created_by is not None
                and item.created_by is None
                and match_method != "fifo_fallback"
            ):
                item = item.model_copy(update={"created_by": drained.created_by})
            if (
                drained.notice_item
                and isinstance(item.data, MessageData)
                and match_method != "fifo_fallback"
            ):
                item = item.model_copy(
                    update={"data": item.data.model_copy(update={"runtime_notice": True})}
                )
            # A web client that sends stable_id gets store-level idempotency:
            # use it directly as the item id so the append is a no-op on retry.
            # source_id from the forwarder takes precedence when both are set.
            if (
                drained.stable_id is not None
                and item.stable_id is None
                and item.idempotency_key is None
                and (
                    not prior_unconfirmed
                    or match_method in ("input_id", "attachment_attempt")
                    or (
                        clean_exact_match
                        and not pending_inputs.matches_unconfirmed_input_text(
                            session_id, text, source_less_pending_id=drained.pending_id
                        )
                    )
                )
            ):
                item = item.model_copy(update={"stable_id": drained.stable_id})
                # Keep the legacy source-less ids for co-queued same-text
                # echoes without making the match proof for tagged echoes.
                if clean_exact_match:
                    source_less_successors = matched.same_text_successors
            if (
                drained.stable_id is not None
                and item.stable_id != drained.stable_id
                and item.idempotency_key is not None
                and delivery_confirmed
                and match_method
                in (
                    "normalized_text",
                    "attachment_normalized_text",
                    "attachment_attempt",
                )
                and isinstance(item.data, MessageData)
            ):
                item = item.model_copy(
                    update={
                        "data": item.data.model_copy(update={"web_stable_id": drained.stable_id})
                    }
                )
        elif item.created_by is None and created_by is not None:
            # No pending entry — direct terminal input. Fall back to the
            # identity authenticated on the forwarder's own request.
            item = item.model_copy(update={"created_by": created_by})
        if agent_message_candidate:
            item = item.model_copy(
                update={"data": item.data.model_copy(update={"user_authored": True})}
            )
    elif item.type == "slash_command" and isinstance(item.data, SlashCommandData):
        # A command typed in the web composer was queued as plain text but comes back
        # as a slash_command item; a plugin skill typed ``/simplify`` is recorded as
        # ``/<plugin>:simplify``. Drain its own entry so it is not mistaken for a lost message.
        spellings = dict.fromkeys((item.data.name, item.data.name.rpartition(":")[2]))
        command_lines = tuple(
            f"/{spelling} {item.data.arguments}".strip() for spelling in spellings
        )
        for command_line in command_lines:
            matched = pending_inputs.resolve_matching_text(
                session_id,
                command_line,
                hold=True,
                echo_spellings=command_lines,
                expired_receipts=expired_receipts,
            )
            if matched.matched is not None:
                break
        drained = matched.matched
        match_method = matched.match_method
        original_held = [*matched.skipped, *matched.uncertain]
        if drained is not None:
            original_held.append(drained)
            cleared_pending_id = drained.pending_id
            delivery_confirmed = not (
                drained.uncertain or drained.interrupted or matched.shared_text
            )
        held_older = [*matched.skipped, *matched.uncertain]
    elif (shell_command := _shell_command_input(item)) is not None:
        matched = pending_inputs.resolve_matching_text(
            session_id, shell_command, hold=True, shell_command=True
        )
        drained = matched.matched
        if drained is not None:
            original_held.append(drained)
            cleared_pending_id = drained.pending_id
            # A same-command entry still queued means the mirror may be its echo.
            delivery_confirmed = not (
                drained.uncertain or drained.interrupted or matched.shared_text
            )
    if drained is not None:
        item = item.model_copy(
            update={
                "replaces_pending_id": drained.stable_id,
                "annotation_delivery_confirmed": match_method
                in ("normalized_text", "attachment_normalized_text", "injected_prefix_text"),
            }
        )
    # Build the batch: skipped entries first (their positions must precede
    # the matched item to match broadcast order), then the anchor. Each
    # skipped entry gets a pair of items (user message + error) with stable
    # IDs derived from pending_id, so the whole batch is idempotent under the
    # append lock. A drain reports at most ``pending_inputs.
    # _MAX_ENTRIES_PER_CONVERSATION`` skipped entries, so one append writes at
    # most ``2 * cap + 1`` rows whatever state a rolled-back drain left the
    # queue in. A concurrent retry that slipped past the probe above comes
    # back deduplicated and its queue entries are unheld.
    try:
        skipped_new_items = _build_skipped_native_items(session_id, conv, skipped_pending)
        batch = [*skipped_new_items, item, *claude_subagent_completion_markers(item)]
        pending_background_title = prepare_background_session_title(
            coordinator=background_title_coordinator,
            conversation=conv,
            event=SessionEventInput(type=item.type, data=item.data.model_dump()),
            enabled=enabled
            and not is_recovery_echo
            and (drained is None or drained.background_titles_enabled),
        )
        persisted_items = await asyncio.to_thread(conversation_store.append, session_id, batch)
    except Exception as exc:
        # Nothing was committed: unhold every drained entry so the forwarder's
        # retry drains the same entries and surfaces the same undelivered
        # messages.
        _restore_drained_inputs(session_id, original_held, None)
        if isinstance(exc, NativeReplayConflictError):
            raise OmnigentError(str(exc), code=ErrorCode.CONFLICT) from exc
        raise
    persisted = persisted_items[len(skipped_new_items)]
    if persisted.replayed or persisted.deduplicated:
        # A re-post of an already-committed item: nothing new to render or
        # title. Every pending entry consumed above belongs to a LATER user
        # message.
        _restore_drained_inputs(session_id, original_held, None)
        await record_claude_subagent_return(session_id, persisted, conversation_store)
        return persisted.id, True
    # Skipped entries settled without their own echo. Entries merely held
    # during a command match go back into play.
    for entry in (*skipped_pending, *uncertain_pending):
        pending_inputs.release(session_id, entry, delivery_confirmed=False)
    if drained is not None:
        pending_inputs.release(
            session_id,
            drained,
            delivery_confirmed=delivery_confirmed,
            source_less_successors=(
                source_less_successors if persisted.id == drained.stable_id else frozenset()
            ),
        )
    _restore_drained_inputs(session_id, held_older, None)
    internal_input = (
        isinstance(persisted.data, MessageData)
        and persisted.data.is_meta
        and not persisted.data.user_authored
    )
    # Only a newly persisted human input can end the automation's attribution.
    if (
        on_direct_input is not None
        and _drains_pending_inputs(item)
        and not is_peer_wake_marker
        and not internal_input
        and match_method != "expired_receipt"
        and drained is None
        and body.data.get("agent_message_candidate") is not True
    ):
        try:
            await on_direct_input()
        except Exception:  # noqa: BLE001 — a follow-up must not fail the mirror
            _logger.warning(
                "Direct native input follow-up failed",
                exc_info=True,
                extra={"session_id": session_id},
            )
    if item.replaces_pending_id is not None and conv.host_id is not None:
        # A saved startup input's receipt frees the next one queued behind it.
        wake_startup_worker(conv.host_id)
    # Not a duplicate: publish side effects for each skipped pair. Items are
    # [user0, error0, user1, error1, ...]; 2 per skipped entry. The consumed
    # event names each skipped entry so clients settle those bubbles in order
    # before the matched message's own receipt arrives.
    for i, skipped in enumerate(skipped_pending):
        persisted_user = persisted_items[i * 2]
        persisted_error = persisted_items[i * 2 + 1]
        if not persisted_user.deduplicated:
            log_input_event(
                _logger,
                "native_input_settled",
                session_id=session_id,
                attributes=pending_inputs.delivery_attributes(skipped),
                outcome="skipped_without_native_record",
                item_id=persisted_user.id,
                error_item_id=persisted_error.id,
                response_id=persisted_error.response_id,
                matched_item_id=persisted.id,
                matched_response_id=persisted.response_id,
                matched_pending_id=cleared_pending_id,
                match_method=match_method,
            )
            _publish_input_consumed(
                session_id,
                persisted_user,
                cleared_pending_id=skipped.pending_id,
                delivery_confirmed=False,
            )
            _publish_external_conversation_item(session_id, persisted_error)
    if drained is not None:
        log_input_event(
            _logger,
            "native_input_settled",
            session_id=session_id,
            attributes=pending_inputs.delivery_attributes(drained),
            outcome=(
                "native_transcript_fifo_attributed"
                if match_method == "fifo_fallback"
                else "native_transcript_matched"
            ),
            item_id=persisted.id,
            response_id=persisted.response_id,
            match_method=match_method,
        )
    for uncertain in uncertain_pending:
        cause_class = (
            "interrupted_or_lifecycle" if uncertain.interrupted else "reconciliation_ambiguity"
        )
        log_input_event(
            _logger,
            "native_input_settled",
            session_id=session_id,
            attributes=pending_inputs.delivery_attributes(uncertain),
            outcome="user_interrupted" if uncertain.interrupted else "prior_fifo_match_uncertain",
            cause_class=cause_class,
            reason_code=uncertain.reason_code
            or ("turn_interrupted" if uncertain.interrupted else "prior_fifo_attribution"),
            matched_item_id=persisted.id,
            matched_response_id=persisted.response_id,
            matched_pending_id=cleared_pending_id,
            match_method=match_method,
        )
    if not internal_input:
        await _seed_missing_title_from_user_message(conv, item, conversation_store)
    if pending_background_title is not None and not internal_input:
        pending_background_title.schedule(expected_seed_title=conv.title)
    _publish_persisted_external_item(
        session_id,
        body,
        persisted,
        cleared_pending_id=cleared_pending_id,
        delivery_confirmed=cleared_pending_id is None or delivery_confirmed,
    )
    if drains_pending_inputs and isinstance(persisted.data, MessageData):
        log_input_event(
            _logger,
            "native_input_consumed_published",
            session_id=session_id,
            attributes={"item_id": persisted.id},
            response_id=persisted.response_id,
            matched_pending_id=cleared_pending_id,
            input_stable_id=persisted.data.web_stable_id,
            match_method=match_method,
        )
    await _drive_terminal_resolved_elicitation_from_store(
        session_id, persisted, conversation_store
    )
    await record_claude_subagent_return(session_id, persisted, conversation_store)
    return persisted.id, False


def _new_external_conversation_item(
    session_id: str, body: SessionEventInput
) -> NewConversationItem:
    """Parse an external item event, keyed by its ``source_id`` when it has one."""
    item = _parse_external_conversation_item(body)
    return_id = body.data.get("subagent_return_id")
    if (
        isinstance(return_id, str)
        and return_id
        and isinstance(item.data, (MessageData, FunctionCallOutputData))
    ):
        # Child discovery can lag behind the result; retain its explicit provenance.
        item = item.model_copy(
            update={"data": item.data.model_copy(update={"subagent_return_id": return_id})}
        )
    # Fork dedupe key: ``_parse_external_conversation_item`` validates
    # ``data.source_id`` and sets ``idempotency_key="external:<source_id>"``; the
    # store derives the row id from it and flags a re-post ``replayed``. Upstream's
    # uuid5 ``stable_id`` would re-id items persisted under the fork key, so the
    # next forwarder replay would duplicate them.
    del session_id
    return item


def _publish_persisted_external_item(
    session_id: str,
    body: SessionEventInput,
    persisted: ConversationItem,
    cleared_pending_id: str | None = None,
    *,
    delivery_confirmed: bool = True,
) -> None:
    """Broadcast a newly persisted external item and drive any elicitation it resolves."""
    message_id = body.data.get("message_id")
    _publish_external_conversation_item(
        session_id,
        persisted,
        cleared_pending_id=cleared_pending_id,
        message_id=message_id if isinstance(message_id, str) else None,
        delivery_confirmed=delivery_confirmed,
    )
    _drive_terminal_resolved_elicitation(session_id, persisted)


async def _persist_external_conversation_items(
    session_id: str,
    bodies: list[SessionEventInput],
    conversation_store: ConversationStore,
) -> list[tuple[str, bool]]:
    """
    Persist a run of external items with one store append.

    Matches :func:`_persist_external_conversation_item` per body for items
    that neither drain a pending input nor seed a title. As on the per-entry
    path, a malformed body raises only after the bodies before it are applied,
    the append runs under the session's native-mirror lock
    (:func:`_native_mirror_lock`), a transcript identity conflict answers 409,
    and a re-posted item is flagged instead of re-broadcast.

    :returns: ``(item_id, replayed)`` per applied body, in body order.
    """
    items: list[NewConversationItem] = []
    error: Exception | None = None
    for body in bodies:
        try:
            items.append(_new_external_conversation_item(session_id, body))
        except Exception as exc:  # noqa: BLE001 — re-raised once the valid prefix is applied
            error = exc
            break
    async with _native_mirror_lock(session_id):
        markers = [marker for item in items for marker in claude_subagent_completion_markers(item)]
        try:
            persisted_items = (
                (
                    await asyncio.to_thread(
                        conversation_store.append, session_id, [*items, *markers]
                    )
                )[: len(items)]
                if items
                else []
            )
        except NativeReplayConflictError as exc:
            raise OmnigentError(str(exc), code=ErrorCode.CONFLICT) from exc
        for body, persisted in zip(bodies[: len(items)], persisted_items, strict=True):
            if not (persisted.replayed or persisted.deduplicated):
                _publish_persisted_external_item(session_id, body, persisted)
            if not (persisted.replayed or persisted.deduplicated):
                await _drive_terminal_resolved_elicitation_from_store(
                    session_id, persisted, conversation_store
                )
            await record_claude_subagent_return(session_id, persisted, conversation_store)
    if error is not None:
        raise error
    return [
        (persisted.id, persisted.replayed or persisted.deduplicated)
        for persisted in persisted_items
    ]


def _failed_event_undelivered(event: Mapping[str, Any]) -> bool:
    """
    Return whether a ``response.failed`` event says the harness never received the message.

    The harness sets ``undelivered`` on the error when the turn failed before
    delivery (a launcher sign-in prompt, a missing bridge, a prompt that never
    rendered). A failure after the harness may have accepted the message must
    not settle anything: its own mirror can still arrive.
    """
    raw_response = event.get("response")
    raw_error = raw_response.get("error") if isinstance(raw_response, dict) else None
    if not isinstance(raw_error, dict):
        raw_error = event.get("error")
    return isinstance(raw_error, dict) and raw_error.get("undelivered") is True


_INPUT_ONLY_FAILURE_RESPONSE_ID_RE = re.compile(r"resp_[0-9a-f]{32}")


def _input_only_failure_response_id(event: Mapping[str, Any]) -> str | None:
    """
    Return the response id of a runner failure that reports one queued input alone.

    The runner sends one such ``response.failed`` per message it held for a
    native prompt nobody answered, each under its own response id and marked
    ``input_only``. It is not the end of the session's tracked turn, which may
    still be parked on that prompt.

    :param event: Runner SSE event.
    :returns: The failure's own response id, e.g. ``"resp_<32 hex>"``, or
        ``None`` when the event is not an input-only undelivered failure.
    """
    if event.get("type") != "response.failed" or event.get("input_only") is not True:
        return None
    if not _failed_event_undelivered(event):
        return None
    raw_response = event.get("response")
    response_id = raw_response.get("id") if isinstance(raw_response, dict) else None
    if isinstance(response_id, str) and _INPUT_ONLY_FAILURE_RESPONSE_ID_RE.fullmatch(response_id):
        return response_id
    return None


def _undelivered_input_content(event: Mapping[str, Any]) -> list[dict[str, Any]] | None:
    """
    Return the message content a runner sent with an undelivered input, within limits.

    Used only when the server's own queued copy is gone (its TTL ran out), so
    the message can still be recorded. Content larger than a session event
    request could carry is ignored.

    :param event: Runner ``response.failed`` event.
    :returns: Content blocks, e.g. ``[{"type": "input_text", "text": "hi"}]``,
        or ``None`` when absent, malformed or too large.
    """
    raw = event.get("input_content")
    if not isinstance(raw, list) or not raw or not all(isinstance(b, dict) for b in raw):
        return None
    try:
        # UTF-8 bytes, as the session event request limit counts them.
        encoded = json.dumps(raw, separators=(",", ":"), ensure_ascii=False).encode()
    except (TypeError, ValueError):
        return None
    if len(encoded) > MAX_SESSION_EVENT_REQUEST_BYTES:
        return None
    return raw


async def _settle_input_only_failure(
    conversation_store: ConversationStore | None,
    session_id: str,
    event: dict[str, Any],
    response_id: str,
) -> None:
    """
    Record a queued input the runner reports as not delivered, under its own response.

    Commits the message (from the server's queued copy, else the content the
    runner sent) and its error item, both under the failure's own response id,
    so neither borrows the session's tracked turn. Both reach live clients as
    conversation items (``session.input.consumed`` and
    ``response.output_item.done``), like a skipped native input, never as a
    ``response.failed`` that a client would apply to its active turn.

    :param conversation_store: Store to append to; ``None`` skips persistence.
    :param session_id: Session/conversation id, e.g. ``"conv_abc123"``.
    :param event: The runner's input-only ``response.failed`` event.
    :param response_id: The failure's own response id.
    """
    input_stable_id = event.get("input_stable_id")
    pending_id = event.get("pending_id")
    delivery_attempt_id = event.get("delivery_attempt_id")
    async with _native_mirror_lock(session_id):
        await _settle_undelivered_native_input(
            conversation_store,
            session_id,
            response_id,
            input_stable_id if isinstance(input_stable_id, str) else None,
            reason_code=_native_input_reason_code(event),
            pending_id=pending_id if isinstance(pending_id, str) else None,
            delivery_attempt_id=(
                delivery_attempt_id if isinstance(delivery_attempt_id, str) else None
            ),
            fallback_content=_undelivered_input_content(event),
        )
        if pending_inputs.was_retired_runtime_notice(
            session_id,
            pending_id=pending_id if isinstance(pending_id, str) else None,
            attempt_id=delivery_attempt_id if isinstance(delivery_attempt_id, str) else None,
            stable_id=input_stable_id if isinstance(input_stable_id, str) else None,
        ):
            return
    error_item = _error_item_from_sse(event, response_id=response_id)
    if error_item is None or conversation_store is None:
        return
    # Keyed by the failure's own response, so a relay retry appends nothing twice
    # while a second input with the same error text is still recorded and shown.
    error_item = error_item.model_copy(
        update={
            "stable_id": uuid.uuid5(
                uuid.NAMESPACE_URL, f"omnigent-input-only-error:{session_id}:{response_id}"
            ).hex
        }
    )
    try:
        persisted = await asyncio.to_thread(conversation_store.append, session_id, [error_item])
    except Exception:  # noqa: BLE001 — the input's message, if any, is already recorded
        _logger.exception(
            "Relay: could not persist an input-only failure for session=%s",
            session_id,
            extra={"session_id": session_id},
        )
        return
    if not persisted[0].deduplicated:
        _publish_external_conversation_item(session_id, persisted[0])


_NATIVE_INPUT_LIFECYCLE_STAGES: dict[str, pending_inputs.NativeInputDeliveryStage] = {
    "response.in_progress": "native_turn_started",
    "response.completed": "native_turn_completed",
    "response.failed": "native_turn_failed",
    "response.cancelled": "native_turn_cancelled",
    "response.incomplete": "native_turn_incomplete",
}
_NATIVE_INPUT_REASON_CODE_RE = re.compile(r"[A-Za-z0-9_.:-]{1,64}")


def _native_input_reason_code(event: Mapping[str, Any]) -> str:
    """Return a bounded lifecycle code without copying human-authored error text."""
    raw_response = event.get("response")
    raw_error = raw_response.get("error") if isinstance(raw_response, dict) else None
    if not isinstance(raw_error, dict):
        raw_error = event.get("error")
    raw_code = raw_error.get("code") if isinstance(raw_error, dict) else None
    if isinstance(raw_code, str) and _NATIVE_INPUT_REASON_CODE_RE.fullmatch(raw_code):
        return raw_code
    event_type = event.get("type")
    if isinstance(event_type, str):
        fallback = event_type.replace(".", "_")
        if _NATIVE_INPUT_REASON_CODE_RE.fullmatch(fallback):
            return fallback
    return "unknown_lifecycle"


def _native_delivery_error_identity(event: Mapping[str, Any]) -> dict[str, str]:
    """Expose attempt correlation only for failures about handing input to the harness."""
    if _native_input_reason_code(event) not in {
        "native_input_delivery_uncertain",
        "native_input_claim_refused",
    } and not _failed_event_undelivered(event):
        return {}
    identity = input_attributes(event)
    attempt = identity.get("delivery_attempt_id")
    if not isinstance(attempt, str):
        return {}
    stable_id = identity.get("input_stable_id")
    return {
        "delivery_attempt_id": attempt,
        **({"input_stable_id": stable_id} if isinstance(stable_id, str) else {}),
    }


def _record_native_input_lifecycle(session_id: str, event: Mapping[str, Any]) -> None:
    """Retain an identity-linked runner lifecycle edge on its queued web input."""
    event_type = event.get("type")
    stage = _NATIVE_INPUT_LIFECYCLE_STAGES.get(event_type) if isinstance(event_type, str) else None
    identity = input_attributes(event)
    if any(
        key in event and key not in identity
        for key in ("input_stable_id", "pending_id", "delivery_attempt_id")
    ):
        return
    stable_id = identity.get("input_stable_id")
    pending_id = identity.get("pending_id")
    delivery_attempt_id = identity.get("delivery_attempt_id")
    if stage is None:
        return
    raw_response = event.get("response")
    response_id = raw_response.get("id") if isinstance(raw_response, dict) else None
    native_turn_id = event.get("native_turn_id")
    cause_class: pending_inputs.NativeInputCauseClass | None = None
    if event_type == "response.failed" and _failed_event_undelivered(event):
        stage = "rejected_before_handoff"
        cause_class = "rejected_before_handoff"
    elif event_type in {"response.cancelled", "response.incomplete"}:
        cause_class = "interrupted_or_lifecycle"
    # A completed delivery turn can report the harness's own handoff evidence.
    input_received = event_type == "response.completed" and event.get("input_received") is True
    matched = pending_inputs.mark_lifecycle(
        session_id,
        stable_id if isinstance(stable_id, str) else None,
        pending_id=pending_id if isinstance(pending_id, str) else None,
        delivery_attempt_id=(
            delivery_attempt_id if isinstance(delivery_attempt_id, str) else None
        ),
        stage=stage,
        cause_class=cause_class,
        reason_code=_native_input_reason_code(event),
        native_turn_id=native_turn_id if isinstance(native_turn_id, str) else None,
        lifecycle_response_id=response_id if isinstance(response_id, str) else None,
        input_received=input_received,
    )
    # The agent may hold a received input queued for a whole turn; stop showing it as sending.
    received = (
        pending_inputs.agent_received(session_id, matched)
        if input_received and matched is not None
        else None
    )
    dismissible = (
        pending_inputs.dismissible_input(session_id, matched)
        if event_type == "response.completed" and matched is not None
        else None
    )
    if (queued := received or dismissible) is not None:
        session_stream.publish(
            session_id,
            {
                "type": "session.input.sending",
                "pending_id": queued.pending_id,
                "since_ms": queued.sending_since_ms,
                **({"received": True} if received is not None else {}),
                **({"can_dismiss": True} if dismissible is not None else {}),
                # The sender's bubble may not know its pending id before the POST returns.
                **({"stable_id": queued.stable_id} if queued.stable_id is not None else {}),
            },
        )


async def _settle_undelivered_native_input(
    conversation_store: ConversationStore | None,
    session_id: str,
    response_id: str | None,
    input_stable_id: str | None,
    reason_code: str | None = None,
    *,
    pending_id: str | None = None,
    delivery_attempt_id: str | None = None,
    delivery_error: ErrorData | None = None,
    uncertain: bool = False,
    fallback_content: list[dict[str, Any]] | None = None,
) -> bool:
    """
    Settle a failed native turn's own queued web message.

    Only native-terminal sessions queue web messages: the transcript forwarder
    normally mirrors each one back and drains its entry. When the runner
    reports the turn failed and names the message it carried
    (the client id or server pending and attempt ids), an entry still queued
    under that identity is a message the harness never received. Left in the
    queue it lingers for the TTL and the
    next mirrored message drains it instead of its own, so the transcript shows
    the reply above a still-queued bubble and the failed message vanishes on
    reload. Settlement is by identity, never by queue order: a turn that fails
    after its message was mirrored (entry already drained) settles nothing, so
    a later message still buffered in the runner keeps its own entry.
    An annotation stays pending for its owner's explicit retry.

    :param conversation_store: Store to append to; ``None`` skips persistence.
    :param session_id: Session/conversation id, e.g. ``"conv_abc123"``.
    :param response_id: The failed turn's response id, so the message groups
        with the error item persisted right after it; ``None`` mints one.
    :param input_stable_id: The web stable id the runner stamped on the failed
        turn, passed only when the harness reported the failure as undelivered;
        callers without one must supply both server identity fields.
    :param fallback_content: The message content the runner sent, committed
        only when no queued entry matches (its TTL ran out); ``None`` settles
        nothing in that case.
    """
    if input_stable_id is None and (pending_id is None or delivery_attempt_id is None):
        return False
    reported_pending_id = pending_id
    reported_attempt_id = delivery_attempt_id
    if input_stable_id is not None and delivery_error is None:
        # Restoring durable inputs regenerates their transient server identities.
        pending_id = None
        delivery_attempt_id = None
    identity = {
        key: value
        for key, value in {
            "input_stable_id": input_stable_id,
            "pending_id": pending_id,
            "delivery_attempt_id": delivery_attempt_id,
        }.items()
        if value is not None
    }
    if input_attributes(identity) != identity:
        return False
    if pending_inputs.was_retired_runtime_notice(
        session_id,
        pending_id=reported_pending_id,
        attempt_id=reported_attempt_id,
        stable_id=input_stable_id,
    ):
        return False

    async def defer_annotation(stable_id: str | None) -> bool:
        if stable_id is None or not isinstance(conversation_store, SqlAlchemyConversationStore):
            return False
        annotation = await asyncio.to_thread(
            conversation_store.annotation_receipt_for_item, session_id, stable_id
        )
        if annotation is not None and uncertain:
            await asyncio.to_thread(
                conversation_store.mark_annotation_uncertain, session_id, stable_id
            )
            return True
        if annotation is not None:
            # The runner proved it never handed this input to the harness.
            # Keep its pending row so the owner can explicitly retry it.
            await asyncio.to_thread(
                conversation_store.defer_unsubmitted_annotation,
                session_id,
                stable_id,
                runner_reported=True,
            )
            return True
        return False

    if delivery_error is None and await defer_annotation(input_stable_id):
        return False

    def mark_rejected_input() -> str | None:
        return pending_inputs.mark_lifecycle(
            session_id,
            input_stable_id,
            pending_id=pending_id,
            delivery_attempt_id=delivery_attempt_id,
            stage="native_turn_incomplete" if uncertain else "rejected_before_handoff",
            cause_class="reconciliation_ambiguity" if uncertain else "rejected_before_handoff",
            reason_code=reason_code or "reported_undelivered",
            lifecycle_response_id=response_id,
        )

    matched_pending_id = mark_rejected_input()
    if conversation_store is None:
        return False
    if matched_pending_id is None and input_stable_id is not None:
        # A saved startup input submitted before a server restart is matched
        # only once restored.
        await restore_pending_inputs(conversation_store, session_id)
        matched_pending_id = mark_rejected_input()
    if matched_pending_id is None:
        if fallback_content is not None and delivery_error is None and not uncertain:
            await _commit_undelivered_input_content(
                conversation_store,
                session_id,
                response_id,
                fallback_content,
                input_stable_id=input_stable_id,
                pending_id=reported_pending_id,
            )
        return False
    if delivery_error is None and input_stable_id is None:
        stable_id = pending_inputs.delivery_attributes_for(session_id, matched_pending_id).get(
            "input_stable_id"
        )
        if isinstance(stable_id, str) and await defer_annotation(stable_id):
            return False
    drained = pending_inputs.resolve(session_id, matched_pending_id, hold=True)
    if drained is None:
        return False
    if drained.runtime_notice and drained.peer_message_id is None:
        # Internal runtime notices must not leave failed user bubbles or
        # unconfirmed-delivery warning cards in the conversation transcript.
        log_input_event(
            _logger,
            "native_input_settled",
            session_id=session_id,
            attributes=pending_inputs.delivery_attributes(drained),
            outcome="runtime_notice_retired",
            response_id=response_id,
            match_method=(
                "input_stable_id"
                if input_stable_id is not None
                else "pending_id_and_delivery_attempt_id"
            ),
        )
        pending_inputs.release(session_id, drained, delivery_confirmed=True)
        return True
    if drained.dismissed:
        pending_inputs.release(session_id, drained)
        return True
    # A restored automatic retry keeps its completed transcript row and retry marker.
    restored_auto_retry = (
        drained.auto_retry is not None and not uncertain and delivery_error is None
    )
    item = NewConversationItem(
        type="message",
        response_id=response_id or generate_task_id(),
        status="completed" if restored_auto_retry else "failed",
        data=MessageData(
            role="user",
            content=drained.content,
            user_authored=True,
            auto_retry=None if uncertain else drained.auto_retry,
        ),
        created_by=drained.created_by,
        stable_id=drained.stable_id
        or uuid.uuid5(
            uuid.NAMESPACE_URL,
            f"omnigent-undelivered-native-user:{session_id}:{drained.pending_id}",
        ).hex,
        replaces_pending_id=drained.stable_id,
    )
    try:
        annotation = delivery_error is not None and await defer_annotation(drained.stable_id)
        items = [] if annotation else [item]
        if delivery_error is not None:
            delivery_item = NewConversationItem(
                type="error",
                response_id=item.response_id,
                data=delivery_error,
                stable_id=_runner_input_error_id(
                    session_id, drained.pending_id, drained.delivery_attempt_id, uncertain
                ),
            )
            delivery_error = delivery_error.model_copy(
                update={
                    "delivery_attempt_id": drained.delivery_attempt_id,
                    "input_stable_id": drained.stable_id,
                }
            )
            items.append(delivery_item.model_copy(update={"data": delivery_error}))
        persisted = await asyncio.to_thread(conversation_store.append, session_id, items)
    except Exception:  # noqa: BLE001 — the error item that follows still records the failure
        _logger.exception(
            "Relay: could not persist the undelivered native message for session=%s",
            session_id,
            extra={"session_id": session_id},
        )
        pending_inputs.restore(session_id, drained)
        return False
    if not persisted[0].deduplicated:
        log_input_event(
            _logger,
            "native_input_settled",
            session_id=session_id,
            attributes=pending_inputs.delivery_attributes(drained),
            outcome="delivery_uncertain" if uncertain else "reported_undelivered",
            item_id=persisted[0].id,
            response_id=persisted[0].response_id,
            match_method=(
                "input_stable_id"
                if input_stable_id is not None
                else "pending_id_and_delivery_attempt_id"
            ),
        )
    pending_inputs.release(session_id, drained, delivery_confirmed=False)
    _publish_input_consumed(
        session_id, persisted[0], cleared_pending_id=drained.pending_id, delivery_confirmed=False
    )
    if delivery_error is not None:
        _publish_error_event(session_id, delivery_error)
    return True


def _runner_input_error_id(
    session_id: str, pending_id: str, attempt_id: str | None, uncertain: bool
) -> str:
    # An uncertainty card also fences future attempts with the same pending ID.
    kind, identity = ("uncertain", pending_id) if uncertain else ("error", attempt_id)
    return uuid.uuid5(
        uuid.NAMESPACE_URL, f"omnigent-native-input-{kind}:{session_id}:{identity}"
    ).hex


async def _settle_lost_runner_input(
    conversation_store: ConversationStore,
    session_id: str,
    pending_id: str,
    code: str,
    *,
    expired: bool = False,
    claim_outcome: bool | None = None,
    expected_attempt_id: str | None = None,
    reported_error: ErrorData | None = None,
) -> bool:
    async def settle() -> bool:
        async with _native_mirror_lock(session_id):
            remaining = pending_inputs.runner_lease_remaining(session_id, pending_id)
            claimed = pending_inputs.runner_input_is_claimed(session_id, pending_id)
            attempt_id = pending_inputs.delivery_attributes_for(session_id, pending_id).get(
                "delivery_attempt_id"
            )
            if expected_attempt_id is not None and (
                remaining is None or attempt_id != expected_attempt_id
            ):
                if pending_inputs.was_retired_runtime_notice(
                    session_id, pending_id=pending_id, attempt_id=expected_attempt_id
                ):
                    return True
                persisted = await asyncio.to_thread(
                    conversation_store.get_item,
                    session_id,
                    _runner_input_error_id(
                        session_id, pending_id, expected_attempt_id, claim_outcome is True
                    ),
                )
                return persisted is not None and persisted.type == "error"
            if remaining is None or (expired and remaining > 0):
                return False
            if claimed and not expired and claim_outcome is None:
                return False
            uncertain = claimed if claim_outcome is None else claim_outcome
            if not isinstance(attempt_id, str):
                return False
            error_code = "native_input_delivery_uncertain" if uncertain else code
            return await _settle_undelivered_native_input(
                conversation_store,
                session_id,
                None,
                None,
                reason_code=error_code,
                pending_id=pending_id,
                delivery_attempt_id=attempt_id,
                uncertain=uncertain,
                delivery_error=reported_error
                or ErrorData(
                    source="execution",
                    code=error_code,
                    message=(
                        "This message may have arrived. "
                        "Check Claude's terminal before sending it again."
                        if uncertain
                        else "The runner no longer holds this message. "
                        "The message was not delivered."
                    ),
                ),
            )

    task = asyncio.create_task(settle())
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        task.add_done_callback(lambda done: _log_detached_mirror_persist(session_id, done))
        raise


_runner_input_lease_tasks: WorkspaceScopedSet[asyncio.Task[None]] = WorkspaceScopedSet()


async def _watch_runner_input_lease(
    conversation_store: ConversationStore, session_id: str, pending_id: str
) -> None:
    """Settle a lapsed input even when the runner stream never reconnects."""
    while (remaining := pending_inputs.runner_lease_remaining(session_id, pending_id)) is not None:
        if remaining <= 0:
            await _settle_lost_runner_input(
                conversation_store,
                session_id,
                pending_id,
                "native_input_lease_expired",
                expired=True,
            )
            if pending_inputs.runner_lease_remaining(session_id, pending_id) is None:
                return
        # A mirror normally settles long before the deadline. Release its
        # watcher promptly instead of retaining a sleeping task for two hours.
        await asyncio.sleep(min(remaining, 60) if remaining > 0 else 15)


async def _reconcile_runner_input_leases(
    conversation_store: ConversationStore,
    session_id: str,
    event: Mapping[str, Any],
    previous_ids: set[str],
) -> None:
    active, queued = event.get("active_pending_ids"), event.get("queued_pending_ids")
    if not isinstance(active, list) or not isinstance(queued, list):
        return  # Older runners send a plain heartbeat.
    if not all(isinstance(value, str) for value in (*active, *queued)):
        return
    active_ids = set(active)
    held_ids = active_ids.union(queued)
    sending = pending_inputs.renew_runner_inputs(session_id, held_ids, active_ids)
    for pending_id, since in sending.items():
        session_stream.publish(
            session_id,
            {"type": "session.input.sending", "pending_id": pending_id, "since_ms": since},
        )
    for pending_id in previous_ids.difference(held_ids):
        if pending_inputs.runner_lease_remaining(session_id, pending_id) is not None:
            await _settle_lost_runner_input(
                conversation_store, session_id, pending_id, "native_input_runner_lost"
            )
    previous_ids.clear()


async def _commit_undelivered_input_content(
    conversation_store: ConversationStore,
    session_id: str,
    response_id: str | None,
    content: list[dict[str, Any]],
    *,
    input_stable_id: str | None,
    pending_id: str | None,
) -> None:
    """
    Commit an undelivered input from the content the runner sent, as a user item.

    The server's queued copy expired, so this is the message's last copy. The
    stable id is derived from the input's identity, so a relay retry appends
    nothing twice.

    :param conversation_store: Store to append to.
    :param session_id: Session/conversation id, e.g. ``"conv_abc123"``.
    :param response_id: The failure's response id; ``None`` mints one.
    :param content: Bounded content blocks from the runner.
    :param input_stable_id: The web client's stable id, when it sent one.
    :param pending_id: The server pending id, used when there is no stable id.
    """
    stable_id = (
        input_stable_id
        or uuid.uuid5(
            uuid.NAMESPACE_URL, f"omnigent-undelivered-native-user:{session_id}:{pending_id}"
        ).hex
    )
    try:
        item = NewConversationItem(
            type="message",
            response_id=response_id or generate_task_id(),
            data=MessageData(role="user", content=content, user_authored=True),
            stable_id=stable_id,
            replaces_pending_id=input_stable_id,
        )
    except ValidationError:
        _logger.warning(
            "Relay: undelivered native message content for session=%s is not a message",
            session_id,
            extra={"session_id": session_id},
        )
        return
    try:
        persisted = await asyncio.to_thread(conversation_store.append, session_id, [item])
    except Exception:  # noqa: BLE001 — the error item that follows still records the failure
        _logger.exception(
            "Relay: could not persist the undelivered native message for session=%s",
            session_id,
            extra={"session_id": session_id},
        )
        return
    if not persisted[0].deduplicated:
        log_input_event(
            _logger,
            "native_input_settled",
            session_id=session_id,
            attributes={
                key: value
                for key, value in {
                    "input_stable_id": input_stable_id,
                    "pending_id": pending_id,
                }.items()
                if value is not None
            },
            outcome="reported_undelivered_from_runner_copy",
            item_id=persisted[0].id,
            response_id=persisted[0].response_id,
        )
    _publish_input_consumed(
        session_id, persisted[0], cleared_pending_id=pending_id, delivery_confirmed=False
    )


def _restore_drained_inputs(
    session_id: str,
    skipped: list[pending_inputs.DrainedInput],
    drained: pending_inputs.DrainedInput | None,
) -> None:
    """
    Put a mirror's drained pending entries back into play, in queue order.

    Compensation for a drain whose persist did not land (a deduplicated retry,
    or an append that raised), and the way a slash command hands back the
    older entries it only held. Held entries are unheld in place; one the TTL
    evicted meanwhile is re-inserted at the front, newest-first, so the
    original order survives either way.

    :param session_id: Conversation the entries belong to.
    :param skipped: Older entries skipped by the text match, oldest first.
    :param drained: The matched (or FIFO-drained) entry, or ``None``.
    """
    for entry in reversed([*skipped, drained]):
        if entry is not None:
            pending_inputs.restore(session_id, entry)


def _build_skipped_native_items(
    session_id: str,
    conv: Conversation,
    skipped_entries: list[pending_inputs.DrainedInput],
) -> list[NewConversationItem]:
    """
    Build ``NewConversationItem`` pairs for web inputs the native TUI never recorded.

    Each skipped entry produces ``[user_message, error_item]``: the message the
    person sent, followed by an error saying the harness never recorded it, so
    the transcript keeps the lost message instead of silently dropping it.
    Stable IDs derived from ``pending_id`` make each pair idempotent under the
    batch append so no pre-flight has_item probe is needed — if the anchor item
    is already persisted (a forwarder retry), these items are too, and append
    returns the whole batch deduplicated.

    :param session_id: Session/conversation identifier, e.g. ``"conv_abc123"``.
    :param conv: Conversation row, used to name the harness in the error.
    :param skipped_entries: Older queue entries skipped by a text-matched drain.
    :returns: The item pairs in queue order, empty when nothing was skipped.
    """
    if not skipped_entries:
        return []
    if _is_kiro_native_session(conv):
        harness_key = "kiro"
        code = "kiro_native_prompt_not_recorded"
        message = (
            "Kiro did not accept this web message into its structured session "
            "transcript. The native terminal may have shown the underlying error."
        )
    else:
        native_agent = _native_coding_agent_for_session(conv)
        display_name = native_agent.display_name if native_agent is not None else "The agent"
        harness_key = "native"
        code = "native_prompt_not_recorded"
        message = (
            f"{display_name} never recorded this message in its transcript before "
            "accepting a later one, so it was not delivered. The native terminal may "
            "have shown the underlying error."
        )
    items: list[NewConversationItem] = []
    for skipped in skipped_entries:
        turn_id = generate_task_id()
        items.append(
            NewConversationItem(
                type="message",
                response_id=turn_id,
                data=MessageData(
                    role="user",
                    content=skipped.content,
                    user_authored=True,
                    auto_retry=skipped.auto_retry,
                ),
                created_by=skipped.created_by,
                stable_id=uuid.uuid5(
                    uuid.NAMESPACE_URL,
                    f"omnigent-skipped-{harness_key}-user:{session_id}:{skipped.pending_id}",
                ).hex,
                replaces_pending_id=skipped.stable_id,
            )
        )
        items.append(
            NewConversationItem(
                type="error",
                response_id=turn_id,
                data=ErrorData(source="execution", code=code, message=message),
                stable_id=uuid.uuid5(
                    uuid.NAMESPACE_URL,
                    f"omnigent-skipped-{harness_key}-error:{session_id}:{skipped.pending_id}",
                ).hex,
            )
        )
    return items


# Placeholder the parent inbox shows when a terminal edge carries no assistant
# text this turn can claim. Without one the parent renders an empty result and
# the operator cannot tell a silent success from a silent failure.
TERMINAL_STATUS_FALLBACK_OUTPUTS = {
    "completed": "Sub-agent completed without a reliable final result.",
    "failed": "Error: native sub-agent failed without a reliable error detail.",
    "stopped": "Sub-agent stopped before producing a reliable final result.",
    "killed": "Sub-agent was killed before producing a reliable final result.",
}


async def _enrich_terminal_status_with_subagent_output(
    data: dict[str, Any],
    status: str,
    session_id: str,
    conversation_store: ConversationStore,
) -> dict[str, Any]:
    """
    Attach a native session's durable assistant text to a terminal status edge.

    Shared by both native delivery paths (the codex ``external_session_status``
    POST handler and the claude-native relay forward) so the parent inbox
    result carries the child's output. Native harnesses mirror transcript items
    to the store, not runner memory, so the text is read here and forwarded
    with the terminal edge.

    A harness-reported ``failure_detail`` wins over partial output on failures;
    otherwise forwarder-attached output wins over the store. Fallback text must
    belong to the current response or follow the latest user message without a response id.
    A turn stopped before any output must not borrow an earlier turn's reply.
    Explicit confirmed output, including an empty string, is authoritative
    for native and ACP callers.

    :param data: The ``external_session_status`` ``data`` to enrich, e.g.
        ``{"status": "idle"}``.
    :param status: Status edge. Legacy ``"idle"`` plus structured
        ``"completed"`` / ``"failed"`` / ``"stopped"`` / ``"killed"``
        terminal edges are enriched.
    :param session_id: Sub-agent session id, e.g. ``"conv_child123"``.
    :param conversation_store: Store read for the child's assistant text.
    :returns: ``data`` with ``"output"`` added when a terminal edge has a
        persisted assistant message; otherwise unchanged.
    """
    if status not in ("idle", "completed", "failed", "stopped", "killed"):
        return data
    context: FailureContext = {}
    if status == "failed":
        context = normalize_failure_context(data.get("failure_context"))
        context.setdefault("failure_source", "external_status")
        wire_detail = data.get("failure_detail")
        if not isinstance(wire_detail, str) or not wire_detail.strip():
            wire_detail = data.get("output")
        for key, value in provider_error_context_from_text(wire_detail).items():
            context.setdefault(key, value)
        data = {**data, "failure_context": context}
    superseded_response = data.get("superseded_response") is True
    current_turn_only = (
        status == "failed" or data.get("turn_outcome") == "cancelled" or superseded_response
    )
    failure_detail = data.get("failure_detail") if status == "failed" else None
    if isinstance(failure_detail, str) and failure_detail.strip():
        context.setdefault("detail_source", "external_status_failure_detail")
        return {**data, "output": failure_detail.strip()}
    existing = data.get("output")
    if status == "idle" and data.get("turn_completed") is True and isinstance(existing, str):
        return data
    if isinstance(existing, str) and existing.strip():
        if status == "failed":
            context.setdefault("detail_source", "external_status_output")
        return data
    raw_response_id = data.get("response_id") if current_turn_only else None
    response_id = raw_response_id if isinstance(raw_response_id, str) and raw_response_id else None
    if superseded_response and response_id is None:
        return data
    output = await asyncio.to_thread(
        _latest_assistant_text_from_store,
        conversation_store,
        session_id,
        response_id=response_id,
        # Every structured terminal edge claims one turn's own result; only
        # the legacy `idle` edge still reads past a turn boundary.
        stop_at_turn_boundary=status != "idle" or current_turn_only,
    )
    if output is not None:
        if status == "failed":
            context["detail_source"] = "assistant_output_fallback"
        return {**data, "output": output}
    if status == "failed":
        context["detail_source"] = "missing"
    fallback = TERMINAL_STATUS_FALLBACK_OUTPUTS.get(status)
    return {**data, "output": fallback} if fallback is not None else data


async def _append_pending_deferred_approvals(
    data: dict[str, Any],
    session_id: str,
    conversation_store: ConversationStore,
) -> dict[str, Any]:
    """Annotate parent delivery after the original output has been classified."""
    try:
        cards = await asyncio.to_thread(conversation_store.list_detached_cards)
    except Exception:  # noqa: BLE001 - annotation must not prevent terminal delivery.
        _logger.warning("Could not read pending approvals for %s", session_id, exc_info=True)
        return data
    now = now_epoch()
    pending = [
        f"- {card.payload.get('aid', card.elicitation_id)}: "
        f"{card.payload.get('action', 'Approval requested')} "
        f"(origin: {card.payload.get('origin') or 'unknown'})"
        for card in cards
        if card.session_id == session_id
        and card.kind == "approval"
        and card.state == "pending"
        and card.expires_at > now
    ]
    if not pending:
        return data
    summary = "Pending deferred approvals:\n" + "\n".join(pending)
    output = data.get("output")
    return {**data, "output": f"{output}\n\n{summary}" if output else summary}


async def _heal_subagent_runner_binding_via_parent(
    child_conv: Conversation,
    runner_router: RunnerRouter | None,
    tunnel_registry: TunnelRegistry | None,
    conversation_store: ConversationStore,
) -> httpx.AsyncClient | None:
    """
    Repair a sub-agent's stale ``runner_id`` and return its parent's live client.

    A sub-agent child copies its parent's ``runner_id`` once at creation and is
    never repointed when the parent's runner is later relaunched.  This walks up
    the ancestor chain (immediate parent → root) to find the nearest live runner,
    heals the child's DB row to point at that runner, and returns the live
    ``httpx.AsyncClient`` so the caller can proceed as if the binding were always
    current.

    After healing, the caller must re-read the conversation row (the healed
    ``runner_id`` is now in the DB).  Whether session re-initialization is
    needed depends on the harness:

    - **Native-terminal harnesses** (``pi-native``, ``claude-native``): the
      replacement runner does not automatically spawn the child's terminal
      process — the caller must set ``_runner_needs_session_init = True`` so
      ``_ensure_runner_session_initialized`` creates it.
    - **SDK / non-native harnesses**: all active sub-agent sessions are loaded
      in-process by the runner on startup; the parent's live runner already
      holds the child's session state, so ``_runner_needs_session_init``
      should remain ``False`` (calling ``_ensure_runner_session_initialized``
      would be a no-op at best and a spurious timeout at worst).

    :param child_conv: The sub-agent child whose ``runner_id`` may be stale.
    :param runner_router: Router used to resolve runner clients, or ``None`` in
        in-process setups.
    :param tunnel_registry: Runner-tunnel registry used to await the ancestor
        runner's (re)connect, or ``None`` in setups without runner tunnels.
    :param conversation_store: Store used to look up ancestors and persist the
        healed ``runner_id``.
    :returns: The live ``httpx.AsyncClient`` for the nearest live ancestor runner
        after healing, or ``None`` when no live ancestor could be found.
    """
    # A cross-host member child runs on its OWN host's runner, so
    # the parent's runner is not a valid place to heal it to; leave the binding
    # alone and let the caller fail the forward instead of misrouting it.
    parent_id = child_conv.parent_conversation_id
    if (
        getattr(child_conv, "host_id", None) is not None
        and parent_id is not None
        and parent_id != child_conv.id
    ):
        parent_conv = await asyncio.to_thread(conversation_store.get_conversation, parent_id)
        if parent_conv is not None and parent_conv.host_id != child_conv.host_id:
            return None
    # Walk the ancestor chain (immediate parent first, then root) to find a
    # live runner.  A single hop covers the common case; two hops cover nested
    # sub-agents where the immediate parent's runner is also stale but the root
    # is still healthy.
    candidate_ids: list[str] = []
    if child_conv.parent_conversation_id and child_conv.parent_conversation_id != child_conv.id:
        candidate_ids.append(child_conv.parent_conversation_id)
    if (
        child_conv.root_conversation_id
        and child_conv.root_conversation_id != child_conv.id
        and child_conv.root_conversation_id not in candidate_ids
    ):
        candidate_ids.append(child_conv.root_conversation_id)
    if not candidate_ids:
        return None

    live_runner_id: str | None = None
    live_client: httpx.AsyncClient | None = None
    for ancestor_id in candidate_ids:
        ancestor = await asyncio.to_thread(conversation_store.get_conversation, ancestor_id)
        if ancestor is None or ancestor.runner_id is None:
            continue
        ancestor_runner_id = ancestor.runner_id
        # Wait briefly for the ancestor's tunnel — covers the reconnect gap
        # right after a relaunch.  When no registry is wired (in-process /
        # tests) fall back to a best-effort direct resolve.
        if tunnel_registry is not None:
            client = await _wait_for_runner_client(
                ancestor_id,
                runner_router,
                tunnel_registry,
                runner_id=ancestor_runner_id,
                timeout_s=_SUBAGENT_FORWARD_RECONNECT_WAIT_S,
            )
        else:
            client = await _get_runner_client(ancestor_id, runner_router)
        if client is not None:
            live_runner_id = ancestor_runner_id
            live_client = client
            break

    if live_runner_id is None or live_client is None:
        return None

    if live_runner_id != child_conv.runner_id:
        from omnigent.harnesses.codex_native.side_chat import is_side_chat_child

        if is_side_chat_child(child_conv.labels):
            # The side chat's ephemeral fork died with its runner; it can't move.
            return None
        # Heal the divergence so this child's row matches the live runner: the
        # next forward resolves directly and a future ``_on_runner_connect``
        # (which rebinds by matching runner_id) can recover it.
        try:
            await asyncio.to_thread(
                conversation_store.replace_runner_id, child_conv.id, live_runner_id
            )
        except ConversationNotFoundError:
            # The child was deleted between reading it and this heal (e.g.
            # removed mid-teardown).  Degrade gracefully rather than surfacing
            # a benign race as an unhandled 500.
            return None

    return live_client


async def _recover_subagent_status_forward_via_parent(
    child_conv: Conversation,
    runner_router: RunnerRouter | None,
    tunnel_registry: TunnelRegistry | None,
    conversation_store: ConversationStore,
    forward_body: dict[str, Any],
) -> _RunnerForwardResult | None:
    """
    Re-deliver a sub-agent terminal status through the parent's live runner.

    A native sub-agent child copies its parent's ``runner_id`` once, at
    creation (``create_conversation(..., runner_id=parent_conv.runner_id)`` —
    see :func:`_persist_external_subagent_start`). It is never repointed when
    the runner is later relaunched under a freshly minted ``runner_id`` (a host
    relaunch after a tunnel drop / server redeploy / crash mints a new binding
    token; only the *parent* conversation is rebound, via the PATCH path on its
    next message). The child then points at a permanently offline ``runner_id``,
    so its terminal ``idle``/``failed`` forward resolves no runner client and
    503s forever (``_forward_session_change_to_runner`` → ``None`` →
    :func:`_require_external_status_forward`). The parent never receives the
    child's inbox result and hangs with no timeout.

    A child always runs on its parent's runner, so the live binding is the
    parent's. This re-resolves the forward through the parent/root
    conversation's *current* ``runner_id``: it waits briefly for that runner's
    tunnel to (re)connect (covering the reconnect gap right after a relaunch),
    heals the child's stale ``runner_id`` so future forwards and
    ``_on_runner_connect`` resolve it correctly, and retries the forward.

    :param child_conv: The sub-agent child conversation whose terminal-status
        forward could not reach its pinned runner.
    :param runner_router: Router used to resolve the bound runner client, or
        ``None`` in in-process setups.
    :param tunnel_registry: Runner-tunnel registry used to await the parent
        runner's (re)connect, or ``None`` in setups without runner tunnels.
    :param conversation_store: Store used to look up the parent and persist the
        child's healed ``runner_id``.
    :param forward_body: The ``external_session_status`` event body to re-POST.
    :returns: The retry's :class:`_RunnerForwardResult` when a live parent
        runner was resolved, or ``None`` when none could be (the caller then
        fails the forward as before).
    """
    client = await _heal_subagent_runner_binding_via_parent(
        child_conv, runner_router, tunnel_registry, conversation_store
    )
    if client is None:
        return None
    return await _forward_session_change_to_runner(
        child_conv.id,
        runner_router,
        forward_body,
    )


def _drive_terminal_resolved_elicitation(session_id: str, persisted: ConversationItem) -> None:
    """
    Feed a mirrored tool item into the terminal-resolved fast path.

    A ``function_call`` records its tool identity by ``call_id`` so the
    matching ``function_call_output`` can be correlated back to a parked
    permission prompt. A ``function_call_output`` means the gated tool
    already ran (or was rejected) in the native terminal, so the prompt
    the web UI may still be showing was resolved there — resolve the
    matching parked prompt now instead of waiting for the hook timeout.
    Other item types are ignored.

    :param session_id: Omnigent conversation id the item was mirrored for,
        e.g. ``"conv_abc123"``.
    :param persisted: The stored conversation item the forwarder just
        mirrored via ``external_conversation_item``.
    """
    data = persisted.data
    if persisted.type == "function_call" and isinstance(data, FunctionCallData):
        _recent_mirrored_tool_calls[data.call_id] = _mirrored_tool_call(data)
    elif persisted.type == "function_call_output" and isinstance(data, FunctionCallOutputData):
        identity = _recent_mirrored_tool_calls.get(data.call_id)
        if identity is not None:
            _signal_terminal_resolved_harness_elicitation(
                session_id, identity.tool_name, identity.tool_input
            )


def _mirrored_tool_call(data: FunctionCallData) -> _MirroredToolCall:
    """
    Tool identity of a mirrored ``function_call``, as cached by ``call_id``.

    :param data: The mirrored call, e.g. ``name="Bash"`` with
        ``arguments='{"command": "ls"}'``.
    :returns: Its name and parsed arguments; ``{}`` when the arguments
        are absent or not a JSON object.
    """
    try:
        parsed = json.loads(data.arguments) if data.arguments else {}
    except json.JSONDecodeError:
        parsed = {}
    return _MirroredToolCall(
        tool_name=data.name,
        tool_input=parsed if isinstance(parsed, dict) else {},
    )


# How many of the session's newest ``function_call`` items to search for a
# mirrored result's call. Its call is usually the newest one; parallel tool
# calls put a few more in between.
_MIRRORED_TOOL_CALL_STORE_LOOKBACK = 50


async def _drive_terminal_resolved_elicitation_from_store(
    session_id: str,
    persisted: ConversationItem,
    conversation_store: ConversationStore,
) -> None:
    """
    Resolve a parked prompt from a mirrored result whose call this replica never saw.

    :data:`_recent_mirrored_tool_calls` is per process, so a result can arrive
    on a replica that never cached its call (the session moved replicas in
    between). On a process-cache miss, load the mirrored call only while this
    session has a parked prompt. Best effort: a failed lookup is logged and
    must not interrupt transcript delivery.

    :param session_id: Omnigent conversation id the item was mirrored for,
        e.g. ``"conv_abc123"``.
    :param persisted: The stored conversation item the forwarder just
        mirrored via ``external_conversation_item``.
    :param conversation_store: Store holding the session's items.
    """
    data = persisted.data
    if persisted.type != "function_call_output" or not isinstance(data, FunctionCallOutputData):
        return
    if data.call_id in _recent_mirrored_tool_calls:
        return
    if not any(
        parked.session_id == session_id and not parked.resolved_elsewhere.is_set()
        for parked in _harness_parked_elicitations.values()
    ):
        return
    try:
        page = await asyncio.to_thread(
            conversation_store.list_items,
            session_id,
            limit=_MIRRORED_TOOL_CALL_STORE_LOOKBACK,
            order="desc",
            type="function_call",
        )
    except Exception:  # noqa: BLE001 — optional correlation must not interrupt delivery
        _logger.warning(
            "Could not load the mirrored call for a tool result in %s", session_id, exc_info=True
        )
        return
    for item in page.data:
        call = item.data
        if isinstance(call, FunctionCallData) and call.call_id == data.call_id:
            identity = _mirrored_tool_call(call)
            _recent_mirrored_tool_calls[data.call_id] = identity
            _signal_terminal_resolved_harness_elicitation(
                session_id, identity.tool_name, identity.tool_input
            )
            return


async def _publish_runner_recovered_status(*args: Any, **kwargs: Any) -> None:
    """Call-time proxy so a facade patch of this symbol is honored here."""
    from omnigent.server.routes import sessions as _facade

    return await _facade._publish_runner_recovered_status(*args, **kwargs)


async def _publish_runner_recovered_status_impl(
    session_id: str,
    conversation_store: ConversationStore,
    *,
    require_disconnect_code: bool = False,
) -> None:
    """
    Clear a stale failed session status after runner recovery.

    Native terminal startup failures are sticky against trailing
    ``idle`` PTY-quiescence signals so users can see the error. A
    later runner bind/session-init success is different: it proves AP
    reached a live runner for this session again, so the old failure is
    stale and should not keep the conversation marked failed until the
    next user turn emits ``running``.

    Recovery also clears the durable ``last_task_error`` labels the
    disconnect relay persisted. Those labels survive reload so an
    ongoing disconnect still projects a "Disconnected" pill, but once
    the runner is reachable again the session is healthy and idle — the
    pill must drop without waiting for the next ``running`` edge.

    An explicit rebind/handshake (a PATCH ``/clear`` or ``/switch``, or
    the message-forward session-init) is a user-driven proof the runner
    is live, so it clears any stale ``failed`` state. A *passive* tunnel
    reconnect is weaker: the process merely came back on its own, saying
    nothing about a genuine task error. Callers on that path pass
    ``require_disconnect_code=True`` so only a ``runner_disconnected``
    failure is cleared — a genuine task failure (``response.failed`` / a
    setup error with any other ``last_task_error`` code) survives the
    reconnect, keeping the red "Failed" pill instead of silently flipping
    it back to idle and hiding the error.

    :param session_id: Session/conversation identifier, e.g.
        ``"conv_abc123"``.
    :param conversation_store: Store used to read the persisted error
        code and clear the labels on genuine recovery.
    :param require_disconnect_code: When ``True`` (passive-reconnect
        caller), only clear if the persisted ``last_task_error.code`` is
        ``runner_disconnected``; when ``False`` (default, explicit
        rebind/handshake), clear any stale ``failed`` state. Labels are
        cleared in both cases.
    :returns: None.
    """
    if _session_status_cache.get(session_id) != "failed":
        return
    # A passive reconnect must distinguish a benign runner disconnect
    # from a real task failure: both land the cache on "failed", but only
    # the disconnect persists a ``runner_disconnected`` label. The
    # reconnect proves the runner is reachable again, which invalidates a
    # disconnect failure but says nothing about a genuine task error —
    # leave that one alone. Explicit rebinds skip this guard.
    if require_disconnect_code:
        conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
        last_error = _last_task_error_from_labels(conv.labels) if conv is not None else None
        if last_error is None or last_error.get("code") != "runner_disconnected":
            return
    _session_status_cache[session_id] = "idle"
    session_live_state.persist_live_status(session_id, "idle")
    event = SessionStatusEvent(
        type="session.status",
        conversation_id=session_id,
        status="idle",
        error=None,
    )
    session_stream.publish(session_id, event.model_dump())
    if require_disconnect_code:
        # Only a passive reconnect can show the same turn resuming on its own.
        disconnect_outcome.note_disconnect_failure_cleared(
            session_id, failure_code="runner_disconnected"
        )
    await _persist_session_status_error_labels(session_id, None, conversation_store)


_RUNNER_OFFLINE_RETRY_DELAYS_S = (0.5, 1.0)


async def _mark_runner_sessions_offline_impl(
    convs: list[Conversation],
    error: ErrorDetail,
    conversation_store: ConversationStore,
    *,
    fail_idle_top_level: bool = False,
    disconnect_evidence: Mapping[str, str] | None = None,
    host_session_recoverer: HostSessionRecoverer | None = None,
    interrupted_at: int | None = None,
) -> None:
    """
    Fail the sessions a departed runner actually interrupted, with the cause.

    A runner going away ends in-flight turns; it does not retroactively
    fail work that already finished. Sub-agents ride their parent's runner,
    so the departure reaches every child bound to it — marking the idle
    ones ``failed`` painted a whole Agents rail red for sub-agents that had
    completed successfully. The runner's absence is already carried by
    liveness (``clear_runner_liveness``), which is what drives the
    reconnect affordances, so a session that was not mid-turn needs no
    status edge at all.

    The sessions that DO get failed carry the cause, persisted as durable
    labels. The cause is what lets the client render a benign
    "Disconnected" instead of a red "Failed", and what lets
    :func:`_publish_runner_recovered_status` clear the state when the
    runner comes back — that helper only clears a failure it can identify
    as a disconnect.

    Retry transient binding and settlement errors after reconciling the
    other sessions. Each retry rechecks current intent and runner ownership;
    a persistent metadata outage leaves state untouched after three attempts.

    :param convs: Conversations bound to the departed runner, from
        :meth:`ConversationStore.list_conversations_by_runner_id`.
    :param error: The cause to publish and persist, e.g.
        ``ErrorDetail(code="runner_disconnected", message="...")``.
    :param conversation_store: Store used to persist the error labels.
    :param fail_idle_top_level: When ``True``, also fail an idle top-level
        session. A crash report covers the runner that died *before* it
        could run anything, so its session never reached ``running`` and
        would otherwise sit silent; a sub-agent is spawned by an
        already-live runner and can never be in that state, so idle
        children are skipped either way.
    :returns: None.
    """
    pending = convs
    swept_at = int(time.time())
    for delay in (0.0, *_RUNNER_OFFLINE_RETRY_DELAYS_S):
        if delay:
            await asyncio.sleep(delay)
        pending = await _mark_runner_sessions_offline_once(
            pending,
            error,
            conversation_store,
            fail_idle_top_level=fail_idle_top_level,
            disconnect_evidence=disconnect_evidence,
            host_session_recoverer=host_session_recoverer,
            interrupted_at=interrupted_at,
            swept_at=swept_at,
        )
        if not pending:
            return
    _logger.warning(
        "Runner offline reconciliation exhausted metadata retries for %d session(s); "
        "sample session IDs: %s",
        len(pending),
        [conv.id for conv in pending[:10]],
    )


def _clear_departed_runner_background_work(conv: Conversation, swept_at: int) -> None:
    """
    Drop the background flag of a session whose runner the offline sweep found gone.

    The departed runner's background work ended with it, and nothing on a runner
    that comes back under the same id would report it ending. A runner that
    reconnected since the sweep began keeps its report: one connected here is
    skipped, and the stored clear applies only while the session is still bound
    to the runner and the runner has not been seen since the sweep began.

    :param conv: Session snapshot the sweep loaded for the departed runner.
    :param swept_at: Epoch seconds when the sweep began.
    """
    if conv.runner_id is None:
        return
    router = get_server_runner_router()
    if router is not None and router.runner_is_online(conv.runner_id):
        return
    session_live_state.clear_background_work_running(
        conv.id, conv.runner_id, unseen_since=swept_at
    )


async def _mark_runner_sessions_offline_once(
    convs: list[Conversation],
    error: ErrorDetail,
    conversation_store: ConversationStore,
    *,
    fail_idle_top_level: bool,
    disconnect_evidence: Mapping[str, str] | None = None,
    swept_at: int,
    host_session_recoverer: HostSessionRecoverer | None = None,
    interrupted_at: int | None = None,
) -> list[Conversation]:
    """Reconcile each session once and return the ones blocked by metadata errors."""
    retry: list[Conversation] = []
    for conv in convs:
        handle = _runner_relay_tasks.get(conv.id)
        stopped_runner_id = _intentional_stop_sessions.get(conv.id)
        if handle is not None and handle.runner_id != conv.runner_id:
            # A stale sweep must not settle or fail work on a replacement runner.
            if stopped_runner_id == conv.runner_id:
                _intentional_stop_sessions.pop(conv.id, None)
            continue
        _clear_departed_runner_background_work(conv, swept_at)
        if stopped_runner_id is not None and stopped_runner_id != conv.runner_id:
            try:
                binding = await asyncio.to_thread(conversation_store.get_runner_liveness, conv.id)
            except Exception:  # noqa: BLE001
                _logger.warning(
                    "Cannot resolve runner binding for %s during offline sweep",
                    conv.id,
                    exc_info=True,
                    extra={"session_id": conv.id},
                )
                retry.append(conv)
                continue
            if binding is None or binding[0] != conv.runner_id:
                continue
            if _intentional_stop_sessions.get(conv.id) == stopped_runner_id:
                _intentional_stop_sessions.pop(conv.id, None)
        # The relay consumes stop intent; the sweep settles sessions without
        # a local relay so they cannot remain running after an expected exit.
        if stopped_runner_id is not None and stopped_runner_id == conv.runner_id:
            if handle is None or handle.task.done():
                if _session_status_cache.get(conv.id, conv.live_status) in _MID_TURN_STATUSES:
                    # Order the conditional settlement after earlier live-state writes.
                    # The database binding guards sessions rebound before a relay exists.
                    settled = await asyncio.wrap_future(
                        session_live_state.submit(
                            "settle_intentional_stop",
                            conversation_store.settle_intentionally_stopped_session,
                            conv.id,
                            stopped_runner_id,
                        )
                    )
                    if settled is None:
                        retry.append(conv)
                        continue
                    current_handle = _runner_relay_tasks.get(conv.id)
                    if (
                        current_handle is not None
                        and current_handle.runner_id == stopped_runner_id
                        and not current_handle.task.done()
                    ):
                        continue
                    if settled and (
                        current_handle is None or current_handle.runner_id == stopped_runner_id
                    ):
                        session_live_state.forget_live_status(conv.id)
                        _publish_status(conv.id, "idle", persist_live_status=False)
                if _intentional_stop_sessions.get(conv.id) == stopped_runner_id:
                    _intentional_stop_sessions.pop(conv.id, None)
            continue
        turn_id = _session_active_response_cache.get(conv.id)
        decision_stop_runner_id = _intentional_stop_sessions.get(conv.id)
        if not await _runner_disconnect_requires_failure(
            conv.id,
            conversation_store,
            origin="runner_offline_sweep",
            snapshot=conv,
            fail_idle_top_level=fail_idle_top_level,
            error_code=error.code,
        ):
            continue
        recovery = None
        if host_session_recoverer is not None:
            await asyncio.to_thread(
                host_session_recoverer.record_interruption, conv, interrupted_at=interrupted_at
            )
            if await asyncio.to_thread(host_session_recoverer.enabled, conv.host_id):
                recovery = await asyncio.to_thread(
                    conversation_store.get_session_recovery, conv.id
                )
        decision_status = _session_status_cache.get(conv.id)
        binding_unavailable = False
        try:
            binding = await asyncio.to_thread(conversation_store.get_runner_liveness, conv.id)
        except Exception:  # noqa: BLE001
            _logger.warning(
                "Cannot confirm runner ownership for %s during offline sweep",
                conv.id,
                exc_info=True,
                extra={"session_id": conv.id},
            )
            binding_unavailable = True
            binding = None
        # A status read or ownership check can yield to a replacement turn or Stop.
        if (
            _runner_relay_tasks.get(conv.id) is not handle
            or _session_active_response_cache.get(conv.id) != turn_id
            or _intentional_stop_sessions.get(conv.id) != decision_stop_runner_id
            or _session_status_cache.get(conv.id) != decision_status
        ):
            continue
        if binding_unavailable:
            retry.append(conv)
            continue
        if binding is None or binding[0] != conv.runner_id:
            continue
        if _runner_stamp_is_live_elsewhere(
            stamp=binding[1], reference_stamp=conv.runner_last_seen
        ):
            _relinquish_session_live_state(conv.id)
            _logger.info(
                "Runner %s renewed liveness for session %s during offline sweep; "
                "leaving the session to its adopting replica",
                conv.runner_id,
                conv.id,
            )
            continue
        if (
            recovery is not None
            and recovery.host_id == conv.host_id
            and recovery.runner_id == conv.runner_id
            and recovery.phase in {"pending", "launching", "dispatching", "submitted"}
        ):
            continue
        _publish_status(
            conv.id,
            "failed",
            error,
            failure_origin="runner_offline_sweep",
            disconnect_evidence=disconnect_evidence,
        )
        await record_subagent_activity(
            conv.id, "returned", conversation_store, turn_id=turn_id, status="failed"
        )
        await _persist_session_status_error_labels(
            conv.id, error, conversation_store, owner_runner_id=conv.runner_id, turn_id=turn_id
        )
    return retry


async def _wait_for_host_reconnect(
    host_id: str,
    host_registry: HostRegistry,
    tunnel_registry: TunnelRegistry | None,
    *,
    runner_id: str | None,
    timeout_s: float,
) -> HostConnection | None:
    """Wait for an absent host or its surviving runner to reconnect.

    Only reads the local registries; no database or network polling. A runner
    reconnect ends the host grace too, so a surviving runner can serve the
    input even while its host daemon remains offline. Callers re-resolve the
    runner before launching a replacement. Remote reconnects and changed
    runner bindings are resolved after this grace and can take the full timeout.

    :param host_id: Host whose tunnel must return before a launch is possible.
    :param host_registry: Workspace-scoped registry of host connections.
    :param tunnel_registry: Registry of locally connected runners, if configured.
    :param runner_id: Existing runner binding, or ``None`` before the first launch.
    :param timeout_s: Maximum host grace, separate from runner startup time.
    :returns: The reconnected host, or ``None`` on runner recovery or timeout.
    """
    deadline = time.monotonic() + timeout_s
    while True:
        host_conn = host_registry.get(host_id)
        if host_conn is not None:
            return host_conn
        if (
            runner_id is not None
            and tunnel_registry is not None
            and tunnel_registry.get(runner_id) is not None
        ):
            return None
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        await asyncio.sleep(min(0.1, remaining))


_HOST_RUNNER_STARTUP_POLL_S = 1.0
# The host forgets a dead runner before it sends that runner's exit report.
_EXIT_REPORT_GRACE_S = 3.0


async def _await_exit_report(
    runner_id: str, runner_exit_reports: RunnerExitReports | None
) -> None:
    """Give an in-flight exit report for a runner the host has forgotten a moment to arrive."""
    if runner_exit_reports is None:
        return
    deadline = time.monotonic() + _EXIT_REPORT_GRACE_S
    while runner_exit_reports.get(runner_id) is None and time.monotonic() < deadline:
        await asyncio.sleep(0.05)


async def _wait_for_host_bound_runner_client(
    session_id: str,
    runner_router: RunnerRouter | None,
    tunnel_registry: TunnelRegistry | None,
    *,
    runner_id: str,
    timeout_s: float,
    runner_exit_reports: RunnerExitReports | None,
    host_conn: HostConnection,
    host_registry: HostRegistry,
    conversation_store: ConversationStore | None = None,
) -> httpx.AsyncClient | None:
    """Wait for this runner, extending startup only for an explicit pending sign-in.

    Host liveness can end the ordinary grace early for a dead or untracked
    process. A bounded sign-in wait keeps the same binding and input until
    authentication finishes; old hosts retain the ordinary startup budget.
    Stop, rebind, cancellation and process exit still end the wait promptly.

    :param conversation_store: Optional binding check while sign-in is pending.
    """
    from omnigent.runner.identity import RUNNER_SIGN_IN_PENDING_WAIT_S

    def wait_for_connection(budget_s: float) -> asyncio.Task[httpx.AsyncClient | None]:
        return asyncio.create_task(
            _wait_for_runner_client(
                session_id,
                runner_router,
                tunnel_registry,
                runner_id=runner_id,
                timeout_s=budget_s,
                runner_exit_reports=runner_exit_reports,
            )
        )

    async def query_status(*, pause: bool = False) -> str | None:
        if pause:
            await asyncio.sleep(_HOST_RUNNER_STARTUP_POLL_S)
        return await _query_host_runner_status(host_conn, host_registry, runner_id)

    async def check_pending_owner() -> None:
        if _intentional_stop_sessions.get(session_id) == runner_id:
            raise OmnigentError(
                "The session was stopped while waiting for host sign-in; send the message again.",
                code=ErrorCode.RUNNER_UNAVAILABLE,
            )
        if conversation_store is not None:
            current = await asyncio.to_thread(conversation_store.get_conversation, session_id)
            if current is None or current.runner_id != runner_id:
                raise OmnigentError(
                    "session runner binding changed while waiting for host sign-in; retry",
                    code=ErrorCode.WRONG_REPLICA,
                )

    connect_task = wait_for_connection(timeout_s)
    status_task = asyncio.create_task(query_status())
    sign_in_deadline: float | None = None
    waiting_for_sign_in = False
    try:
        while True:
            done, _pending = await asyncio.wait(
                {connect_task, status_task}, return_when=asyncio.FIRST_COMPLETED
            )
            if sign_in_deadline is not None:
                await check_pending_owner()
            if connect_task in done:
                client = connect_task.result()
                if client is not None:
                    return client
                if waiting_for_sign_in:
                    return None
                if (
                    runner_exit_reports is not None
                    and runner_exit_reports.get(runner_id) is not None
                ):
                    return None
                if host_registry.get(host_conn.host_id) is not host_conn:
                    return None
                if status_task not in done:
                    # A responsive host may have entered sign-in between polls.
                    status_task.cancel()
                    await asyncio.gather(status_task, return_exceptions=True)
                    status_task = asyncio.create_task(query_status())
                    await status_task
                if status_task.result() != "sign_in_pending":
                    return None
            status = status_task.result()
            if status in ("dead", "unknown"):
                return None
            if sign_in_deadline is None and status not in {"alive", "sign_in_pending"}:
                return await connect_task
            if status == "sign_in_pending" and not waiting_for_sign_in:
                if sign_in_deadline is None:
                    sign_in_deadline = time.monotonic() + RUNNER_SIGN_IN_PENDING_WAIT_S
                await check_pending_owner()
                budget_s = sign_in_deadline - time.monotonic()
                if budget_s <= 0:
                    return None
                connect_task.cancel()
                await asyncio.gather(connect_task, return_exceptions=True)
                connect_task = wait_for_connection(budget_s)
                waiting_for_sign_in = True
            elif status == "alive" and waiting_for_sign_in:
                # Sign-in finished; normal startup must now make progress.
                assert sign_in_deadline is not None
                budget_s = min(timeout_s, max(0.0, sign_in_deadline - time.monotonic()))
                connect_task.cancel()
                await asyncio.gather(connect_task, return_exceptions=True)
                connect_task = wait_for_connection(budget_s)
                waiting_for_sign_in = False
            if (
                sign_in_deadline is not None
                and host_registry.get(host_conn.host_id) is not host_conn
            ):
                return None
            status_task = asyncio.create_task(query_status(pause=True))
    finally:
        outstanding = [task for task in (connect_task, status_task) if not task.done()]
        for task in outstanding:
            task.cancel()
        if outstanding:
            await asyncio.gather(*outstanding, return_exceptions=True)


async def _run_managed_launch(
    *,
    session_id: str,
    owner: str,
    sandbox_config: ManagedSandboxDeployment,
    repos: Sequence[RepoWorkspace],
    tracker: ManagedLaunchTracker,
    conversation_store: ConversationStore,
    host_store: HostStore,
    host_registry: HostRegistry | None,
    tunnel_registry: TunnelRegistry | None,
    relaunch_host: Host | None = None,
    provider: str | None = None,
    agent_store: AgentStore | None = None,
    agent_id: str | None = None,
    host_id: str | None = None,
    sandbox_profiles: Any = None,
    held_runner_id: str | None = None,
    adopt_default_profile: bool = False,
) -> None:
    """
    Provision a managed sandbox for a session in the background.

    The ``host_type="managed"`` create returns before the sandbox
    exists; this task carries the rest of the pipeline: provision the
    sandbox + start the host (:func:`launch_managed_host`), bind the
    host + workspace to the session row, launch a runner on the host,
    and wait for that runner's tunnel so a message POST rendezvousing
    on *tracker* can forward immediately once the launch settles.

    The same pipeline serves a sandbox RELAUNCH (*relaunch_host* set):
    a message arriving for a session whose managed sandbox died kicks
    this task with the existing host row, and
    :func:`relaunch_managed_host` provisions a new sandbox generation
    under the same host identity instead of minting a new one.

    Every exit path settles the tracker entry — success via
    ``finish`` (the session then looks like any host-bound session),
    failure via ``fail`` with the reason a waiting message POST
    reports. A session deleted mid-provision is detected at the bind
    step and the fresh sandbox is torn down.

    Cancellation drains both binding writes. A successful bind leaves the
    host's replica to finish startup; a failed bind rolls back a fresh host.
    Relaunches preserve the existing host identity and accepted profile.

    :param session_id: Session/conversation identifier,
        e.g. ``"conv_abc123"``.
    :param owner: User the managed host acts for — the session
        creator, e.g. ``"alice@example.com"`` (or the reserved local
        user on auth-disabled servers).
    :param sandbox_config: The deployment's sandbox config.
    :param repo: Parsed repository-URL workspace to clone inside the
        sandbox, or ``None`` for an empty workspace.
    :param tracker: The app's :class:`ManagedLaunchTracker`; this
        session's entry was registered by the caller.
    :param conversation_store: Store holding the session row.
    :param host_store: Persistent host registrations.
    :param host_registry: Live host tunnels, used to send the
        launch-runner frame. ``None`` in minimal test wirings.
    :param tunnel_registry: Runner-tunnel registry used to await the
        launched runner's connection. ``None`` in minimal test
        wirings (the rendezvous then settles at frame-send).
    :param relaunch_host: Existing managed host row to relaunch a new
        sandbox generation for, or ``None`` for a first launch (a
        fresh host identity is minted).
    The runner's agent classifier is resolved here rather than by the
    caller, so the read runs on the task that already owns the
    single-flight claim: the request path keeps no ``await`` between
    claiming and spawning, and only the winning caller reaches this
    function, so a losing concurrent message pays nothing for it. It is
    re-derived on every launch through the built-in gate, so there is no
    stored classifier to keep in sync — or to forge.

    :param provider: Sandbox provider the create chose, or ``None`` for
        the default. Ignored on a relaunch.
    :param agent_store: Store the classifier is resolved from, or
        ``None`` (a stripped test wiring) to leave the runner
        unclassified.
    :param agent_id: Agent the session is bound to, resolved through the
        built-in gate into the runner Pod's ``omnigent.ai/agent``
        classifier, or ``None`` to leave it unstamped.
    :param host_id: Host id a managed create asked for, or
        ``None`` to mint one. Ignored on a relaunch.
    :param held_runner_id: The claim a move holds on the session's runner
        while it provisions, or ``None``. The sandbox binds only while that
        claim stands, and any failure releases it.
    :param adopt_default_profile: Whether a relaunch whose host has no
        recorded profile takes the provider's default, as a scheduled
        fire's session reset does.
    """
    from omnigent.server.managed_hosts import (
        deployment_with_inference_snapshot,
        deployment_with_sandbox_profile,
        host_slice_key_enabled,
        resolve_managed_agent_label,
    )

    try:
        profile = None
        if adopt_default_profile and relaunch_host is not None:
            profile = await default_profile_for_unrecorded_host(
                sandbox_profiles,
                session_id,
                relaunch_host.host_id,
                relaunch_host.sandbox_provider,
                user_id=owner,
            )
        if profile is None:
            profile = await saved_profile(
                sandbox_profiles,
                session_id,
                user_id=owner,
                host_id=relaunch_host.host_id if relaunch_host is not None else None,
                bind_host=False,
            )
        if profile is not None:
            sandbox_config = deployment_with_sandbox_profile(sandbox_config, profile)
            provider = profile["provider"]
        elif sandbox_profiles is not None:
            if relaunch_host is not None:
                sandbox_config = deployment_with_sandbox_profile(
                    sandbox_config, None, unprofiled_host=relaunch_host
                )
            else:
                # A launch without a create-time selection (a scheduled fresh sandbox)
                # takes the provider's default, saved like an explicit selection.
                default = await asyncio.to_thread(
                    sandbox_profiles.default_selection, provider, user_id=owner
                )
                if default is None:
                    await asyncio.to_thread(
                        sandbox_profiles.require_selection, provider, user_id=owner
                    )
                else:
                    await asyncio.to_thread(sandbox_profiles.bind_session, session_id, default)
                    sandbox_config = deployment_with_sandbox_profile(sandbox_config, default)
                    provider = default["provider"]
    except (OmnigentError, HTTPException) as exc:
        reason = str(exc.detail) if isinstance(exc, HTTPException) else str(exc)
        tracker.fail(session_id, reason)
        _publish_sandbox_status(session_id, "failed", reason)
        return
    except Exception:  # noqa: BLE001 — background launches must settle their tracker
        _logger.exception("Failed to load sandbox profile", extra={"session_id": session_id})
        reason = "failed to load sandbox profile"
        tracker.fail(session_id, reason)
        _publish_sandbox_status(session_id, "failed", reason)
        return

    saved_conversation = await asyncio.to_thread(conversation_store.get_conversation, session_id)
    if saved_conversation is not None:
        sandbox_config = deployment_with_inference_snapshot(
            sandbox_config,
            saved_conversation.inference_snapshot,
        )

    agent_name: str | None = None
    if agent_store is not None and agent_id is not None:
        agent_name = await asyncio.to_thread(
            resolve_managed_agent_label,
            agent_store,
            agent_id,
            session_id=session_id,
        )
    with runner_log_scope(session_id, None):
        managed = await _provision_managed_sandbox(
            session_id=session_id,
            owner=owner,
            sandbox_config=sandbox_config,
            repos=repos,
            tracker=tracker,
            host_store=host_store,
            relaunch_host=relaunch_host,
            provider=provider,
            agent_name=agent_name,
            host_id=host_id,
            relaunch_slice_key_enabled=(
                relaunch_host is not None
                and saved_conversation is not None
                and host_slice_key_enabled(saved_conversation.labels, relaunch_host.host_id)
            ),
        )
        if managed is None:
            return
        if (
            relaunch_host is not None
            and saved_conversation is not None
            and saved_conversation.host_id == managed.host_id
            and saved_conversation.workspace is not None
        ):
            # Recovery shares compute, while the host restores each session's own cwd.
            managed.workspace = saved_conversation.workspace
        await _bind_and_launch_managed_runner(
            session_id=session_id,
            managed=managed,
            sandbox_config=sandbox_config,
            tracker=tracker,
            conversation_store=conversation_store,
            host_store=host_store,
            host_registry=host_registry,
            tunnel_registry=tunnel_registry,
            relaunch_host=relaunch_host,
            sandbox_profiles=sandbox_profiles,
            sandbox_profile=profile,
            held_runner_id=held_runner_id,
        )


class _SessionReboundDuringProvision(Exception):
    """The session gained a host or runner while its sandbox provisioned."""


_SESSION_REBOUND_REASON = "session was bound to another host while its sandbox was provisioning"


async def _stop_if_archived_while_provisioning(
    session_id: str,
    *,
    conversation_store: ConversationStore,
    host_store: HostStore,
    host_registry: HostRegistry | None,
    sandbox_config: ManagedSandboxDeployment,
) -> None:
    """
    Schedule the deferred archive teardown once a create's launch binds an archived session.

    The archive's own teardown ran before the bind and found no host to stop. A failed
    read leaves cleanup to the idle stop.

    :param session_id: Session the launch just bound, e.g. ``"conv_abc123"``.
    :param conversation_store: Store holding the session row.
    :param host_store: Persistent host registrations.
    :param host_registry: Live host tunnels, or ``None`` in minimal wirings.
    :param sandbox_config: The deployment's sandbox config.
    """
    try:
        activity = await asyncio.to_thread(conversation_store.get_session_activity, [session_id])
    except Exception:  # noqa: BLE001 — the launch already succeeded; never fail it here
        _logger.warning(
            "Could not check whether session %s was archived while provisioning",
            session_id,
            exc_info=True,
            extra={"session_id": session_id},
        )
        return
    row = activity.get(session_id)
    if row is None or not row.archived:
        return
    _logger.info(
        "Session %s was archived while its sandbox was provisioning; scheduling its teardown",
        session_id,
        extra={"session_id": session_id},
    )
    _spawn_archive_stop(
        session_id,
        conversation_store,
        get_server_runner_router(),
        host_registry,
        host_store=host_store,
        sandbox_config=sandbox_config,
        after_turn=await _turn_may_be_running(session_id, row, conversation_store),
    )


async def _turn_may_be_running(
    session_id: str, row: SessionActivity, conversation_store: ConversationStore
) -> bool:
    """
    Whether an archived session's turn may still be running, as a self-archive's wait sees it.

    A turn can archive its own session, leaving a turn-aware teardown pending on whichever
    replica took the request; a plain teardown would cut that turn short. An unknown status
    counts as running, as in :func:`_await_archived_turn_end`, unless the session has no
    items yet: then no turn has run, so none can have archived it.

    :param session_id: Session to check, e.g. ``"conv_abc123"``.
    :param row: The session's activity row, read just before.
    :param conversation_store: Store holding the session's items.
    :returns: ``True`` when the teardown must wait for the turn.
    """
    if session_id in _session_status_cache or row.live_status is not None:
        return _session_status_from_cache(session_id, row.live_status) == "running"
    try:
        page = await asyncio.to_thread(conversation_store.list_items, session_id, limit=1)
    except Exception:  # noqa: BLE001 — unknown, so never cut a turn short
        return True
    return bool(page.data)


async def _bind_and_launch_managed_runner(
    *,
    session_id: str,
    managed: ManagedHostLaunch,
    sandbox_config: ManagedSandboxDeployment,
    tracker: ManagedLaunchTracker,
    conversation_store: ConversationStore,
    host_store: HostStore,
    host_registry: HostRegistry | None,
    tunnel_registry: TunnelRegistry | None,
    relaunch_host: Host | None = None,
    sandbox_profiles: Any = None,
    sandbox_profile: dict[str, Any] | None = None,
    held_runner_id: str | None = None,
) -> None:
    """
    Bind a provisioned managed host to its session and launch a runner.

    The bind step doubles as the delete-race detector: a session
    deleted while its sandbox provisioned surfaces here as
    ``ConversationNotFoundError``, and the fresh sandbox is torn down
    (the delete route could not see the host binding yet). Settles
    the tracker on every path.

    A launch failure after the host is online also tears the sandbox
    down — UNLESS *relaunch_host* is set: that means ``managed.host_id``
    is an existing, persistent host identity getting a new sandbox
    generation, not a fresh one minted for this launch, so a failed
    generation is left alone (same reasoning as a failed wake: the
    identity is the user's, not this attempt's to destroy) rather than
    torn down.

    :param session_id: Session/conversation identifier.
    :param managed: The provision result (host id + workspace).
    :param sandbox_config: The deployment's sandbox config.
    :param tracker: The app's launch tracker.
    :param conversation_store: Store holding the session row.
    :param host_store: Persistent host registrations.
    :param host_registry: Live host tunnels, used to send the
        launch-runner frame. ``None`` in minimal test wirings.
    :param tunnel_registry: Runner-tunnel registry used to await the
        launched runner's connection. ``None`` in minimal test
        wirings (the rendezvous then settles at frame-send).
    :param relaunch_host: Existing managed host row being relaunched, or
        ``None`` for a first launch (a fresh host identity was just
        minted for ``managed.host_id``).
    :param held_runner_id: The claim a move holds on the session's runner,
        or ``None``. The sandbox binds only while it stands; if the claim was
        released and another host took the session, that binding wins, the
        fresh sandbox is torn down, and the launch settles without failing the
        session. :func:`_start_managed_launch_task` releases the claim when the
        launch fails.
    """
    from omnigent.server.managed_hosts import terminate_managed_host

    def persist_binding() -> Conversation:
        snapshot = sandbox_profile or (
            sandbox_profiles.get_session_snapshot(session_id)
            if sandbox_profiles is not None
            else None
        )
        if snapshot is None and held_runner_id is not None:
            try:
                conv = conversation_store.set_host_id(
                    session_id,
                    managed.host_id,
                    managed.workspace,
                    expected_runner_id=held_runner_id,
                )
            except ValueError as exc:
                raise _SessionReboundDuringProvision from exc
        elif snapshot is None:
            conv = conversation_store.set_host_id(session_id, managed.host_id, managed.workspace)
        else:
            conversation_store.bind_profiled_host(
                session_id, managed.host_id, managed.workspace, snapshot
            )
            conv = conversation_store.get_conversation(session_id)
            if conv is None:
                raise ConversationNotFoundError(f"conversation {session_id!r} does not exist")
        return _drop_claude_launch_args_from_another_host(conversation_store, conv)

    bind = asyncio.create_task(asyncio.to_thread(persist_binding))

    async def rollback_fresh_host() -> None:
        if relaunch_host is not None:
            return
        if not superseded:
            with contextlib.suppress(ConversationNotFoundError):
                await asyncio.to_thread(
                    conversation_store.clear_host_binding,
                    session_id,
                    expected_host_id=managed.host_id,
                    expected_sandbox_id=managed.sandbox_id,
                    clear_profile=sandbox_profiles is not None,
                )
        host = await asyncio.to_thread(host_store.get_host, managed.host_id)
        if host is not None and (
            managed.sandbox_id is None
            or (
                host.sandbox_id == managed.sandbox_id
                and host.sandbox_provider == managed.sandbox_provider
            )
        ):
            await terminate_managed_host(host, host_store, sandbox_config, keep_if_bound=True)

    reason: str | None = None
    superseded = False
    cancelled = False
    try:
        try:
            conv = await asyncio.shield(bind)
        except ConversationNotFoundError:
            reason = "session was deleted while its sandbox was provisioning"
            return
        except _SessionReboundDuringProvision:
            reason, superseded = _SESSION_REBOUND_REASON, True
            return
        except Exception:  # noqa: BLE001 — settle the tracker and release the fresh sandbox
            _logger.exception("Failed to bind managed host", extra={"session_id": session_id})
            reason = "failed to bind managed host"
            return
        if (launch_task := asyncio.current_task()) is not None:
            _unbound_managed_launch_tasks.discard(launch_task)
        if (launch := tracker.get(session_id)) is not None:
            launch.host_id = managed.host_id
            launch.bound.set()
        if relaunch_host is not None:
            await _note_workspace_reset_on_recreate(session_id, conversation_store)
        _publish_sandbox_status(session_id, "connecting")
        runner_id: str | None = None
        host_conn = host_registry.get(managed.host_id) if host_registry is not None else None
        if held_runner_id is not None and (
            host_conn is None
            or (host_registry is not None and host_registry.startup_admitter is not None)
        ):
            # The host's recovery worker owns queued starts, even on this replica.
            # It cannot advance a startup while the move's claim is still bound.
            try:
                await asyncio.to_thread(
                    conversation_store.clear_runner_id, session_id, expected_binding=conv
                )
            except (ConversationNotFoundError, ValueError):
                reason, superseded = _SESSION_REBOUND_REASON, True
                return
        elif host_registry is not None:
            if host_conn is not None:
                try:
                    launch_attempt = await _launch_runner_on_host(
                        conv,
                        conversation_store,
                        host_registry,
                        host_conn,
                        # Only a move's launch replaces its own claim.
                        **({"replace_move_claim": True} if held_runner_id is not None else {}),
                    )
                    runner_id = launch_attempt.runner_id
                    reason = (
                        launch_attempt.error or "harness not configured on the sandbox host"
                        if launch_attempt.error_code == _HARNESS_NOT_CONFIGURED_ERROR_CODE
                        else None
                    )
                    if launch_attempt.error_code == "session_binding_changed":
                        # Taken after the move's claim was released.
                        reason, superseded = _SESSION_REBOUND_REASON, True
                except OmnigentError as exc:
                    reason = str(exc)
                except Exception as exc:  # noqa: BLE001 — admission can fail after provisioning
                    _logger.exception(
                        "Failed to launch sandbox runner", extra={"session_id": session_id}
                    )
                    reason = (
                        str(exc.detail)
                        if isinstance(exc, HTTPException)
                        else "failed to launch sandbox runner"
                    )
                if reason is not None:
                    return
        if runner_id is not None and tunnel_registry is not None:
            connected = await _wait_for_managed_runner_tunnel(
                session_id,
                runner_id,
                tunnel_registry,
                tracker,
                settle_failure=False,
                conversation_store=conversation_store,
                host_id=managed.host_id,
            )
            if not connected:
                reason = "managed runner did not connect after launch"
                return
        tracker.finish(session_id)
        _publish_sandbox_status(session_id, "ready")
        # A relaunch or a move starts from a message or a move of the session, and that
        # work runs on this sandbox, so only a create's launch can have raced an archive.
        if relaunch_host is None and held_runner_id is None:
            await _stop_if_archived_while_provisioning(
                session_id,
                conversation_store=conversation_store,
                host_store=host_store,
                host_registry=host_registry,
                sandbox_config=sandbox_config,
            )
    except asyncio.CancelledError:
        cancelled = True
        raise
    except Exception:  # noqa: BLE001 — unexpected runner/tunnel failures also need rollback
        _logger.exception("Failed to launch sandbox runner", extra={"session_id": session_id})
        reason = "failed to launch sandbox runner"
    finally:
        if reason is not None or cancelled:

            async def settle_failure() -> None:
                nonlocal reason, superseded
                # A cancelled thread can still commit the binding before raising.
                try:
                    await bind
                except ConversationNotFoundError:
                    reason = "session was deleted while its sandbox was provisioning"
                except _SessionReboundDuringProvision:
                    reason, superseded = _SESSION_REBOUND_REASON, True
                except Exception:  # noqa: BLE001 — drain the transaction before compensating
                    reason = "failed to bind managed host"
                if reason is None:
                    # The binding committed; the host's replica can finish startup.
                    if (launch := tracker.get(session_id)) is not None:
                        launch.host_id = managed.host_id
                        launch.bound.set()
                    return
                try:
                    await rollback_fresh_host()
                finally:
                    if superseded:
                        # The session runs on the host that took it; nothing failed.
                        if (launch := tracker.get(session_id)) is not None:
                            launch.superseded = True
                        tracker.finish(session_id)
                        _publish_sandbox_status(session_id, "ready")
                    else:
                        tracker.fail(session_id, reason)
                        _publish_sandbox_status(session_id, "failed", reason)

            cleanup = asyncio.create_task(settle_failure())
            cleanup_cancelled = False
            try:
                while not cleanup.done():
                    try:
                        await asyncio.shield(cleanup)
                    except asyncio.CancelledError:
                        cleanup_cancelled = True
                cleanup.result()
            except Exception:  # noqa: BLE001 — keep the launch failure visible if cleanup fails
                _logger.exception(
                    "Failed to roll back managed host", extra={"session_id": session_id}
                )
            if cleanup_cancelled:
                raise asyncio.CancelledError


async def _maybe_relaunch_managed_sandbox(
    *,
    session_id: str,
    conv: Conversation,
    app_state: Any,
    conversation_store: ConversationStore,
    request: Any = None,
) -> bool:
    """
    Relaunch a dead managed sandbox for a session, if it has one.

    Called from the message-dispatch relaunch path when the session's
    host tunnel is gone. External hosts must reconnect themselves,
    but a managed host's sandbox is relaunchable: the
    host row is durable, so a new sandbox generation can be provisioned
    under the same host identity — "send a message to wake the
    sandbox", mirroring how a message relaunches a dead runner on a
    live host.

    Single-flighted through the app's :class:`ManagedLaunchTracker`:
    the first message kicks the background relaunch, concurrent and
    later messages rendezvous on the same entry (the check-then-begin
    below has no ``await`` between check and begin, so it is atomic on
    the event loop). A previously FAILED attempt's retained entry is
    replaced — every new message retries.

    :param session_id: Session/conversation identifier.
    :param conv: The session row (``host_id`` set; caller guards).
    :param app_state: ``request.app.state`` — supplies the host store,
        sandbox config, tracker, and registries.
    :param conversation_store: Store holding the session row.
    :returns: ``True`` when a relaunch engaged and settled
        successfully (the session row is re-bound; re-resolve the
        runner client). ``False`` when the host is not a managed
        sandbox or managed hosts are not configured — the caller
        can wait for the existing host to reconnect.
    :raises OmnigentError: 503 when the relaunch failed or timed out.
    """
    host_store = getattr(app_state, "host_store", None)
    sandbox_config = getattr(app_state, "sandbox_config", None)
    tracker = getattr(app_state, "managed_launches", None)
    if host_store is None or sandbox_config is None or tracker is None:
        return False
    if conv.host_id is None:
        return False
    host = await asyncio.to_thread(host_store.get_host, conv.host_id)
    if host is None or host.sandbox_provider is None:
        return False
    if host_is_live(host):
        host_registry = getattr(app_state, "host_registry", None)
        host_conn = host_registry.get(conv.host_id) if host_registry is not None else None
        if not (host_resume_supported(host, sandbox_config) and host_conn is None):
            # The host row still reads live (status online with a fresh
            # heartbeat). For non-resumable providers or a live local tunnel,
            # avoid replacing a healthy workspace and let normal unavailable
            # handling surface the transient. Resumable managed hosts are the
            # exception: an idle-paused VM can leave a fresh DB row while this
            # process has no usable tunnel, so the first post-idle message must
            # attempt a wake immediately.
            return False
    launch = tracker.get(session_id)
    if launch is None or launch.settled.is_set():
        _raise_if_managed_wake_misses_host_tunnel(
            conv=conv, host=host, request=request, app_state=app_state
        )
        # A resumable managed host whose sandbox merely idle-stopped is WOKEN
        # in place (resume: same sandbox + workspace volume) rather than
        # relaunched onto a fresh empty sandbox — same gate the wake itself
        # uses (host_resume_supported). Both run in the background through this
        # same tracker, so the message parks on the rendezvous either way; only
        # the provision step differs.
        if host_resume_supported(host, sandbox_config):
            _kick_managed_wake(
                session_id=session_id,
                conv=conv,
                sandbox_config=sandbox_config,
                tracker=tracker,
                conversation_store=conversation_store,
                host_store=host_store,
                app_state=app_state,
                provider=host.sandbox_provider,
            )
        else:
            _kick_managed_relaunch(
                session_id=session_id,
                conv=conv,
                host=host,
                sandbox_config=sandbox_config,
                tracker=tracker,
                conversation_store=conversation_store,
                host_store=host_store,
                app_state=app_state,
            )
        launch = tracker.get(session_id)
    if launch is not None:
        await _await_settled_managed_launch(launch)
    # A wake settles SUCCESSFULLY even when the host came online on a DIFFERENT
    # replica — and this one then holds no tunnel to write ``host.launch_runner``
    # to, so letting the caller fall through would spend its whole runner budget
    # waiting for a launch that cannot happen here. Raise WRONG_REPLICA instead:
    # the client re-addresses with the slice key it names, lands on the replica that
    # owns the tunnel, and the message-dispatch relaunch path there finds it in
    # its LOCAL registry and launches the runner inline (``routes_events``, gated
    # only on host presence, rebinding a stale ``runner_id`` on the way) — so the
    # turn completes on the retry, through machinery that already exists.
    #
    # Safe to raise: the rendezvous resolves before the handler persists anything,
    # so the re-addressed request is not a double-send. Skipped when there is
    # nothing to re-address — no host binding, no registry wired (single replica,
    # nothing can misroute), the tunnel IS here, or the host is dead everywhere
    # rather than merely elsewhere.
    local_host_registry = getattr(app_state, "host_registry", None)
    if (
        conv.host_id is not None
        and local_host_registry is not None
        and local_host_registry.get(conv.host_id) is None
        and await asyncio.to_thread(host_store.is_online, conv.host_id)
    ):
        raise WrongReplicaError(
            f"host {conv.host_id} is live on another replica after its managed launch",
            host_id=conv.host_id,
        )
    return True


def _raise_if_managed_wake_misses_host_tunnel(
    *,
    conv: Conversation,
    host: Host,
    request: Any,
    app_state: Any,
) -> None:
    """
    Re-address a client request that would wake a managed host off its tunnel's replica.

    A managed host dials the replica that owns its slice key: its own id when
    the create keyed it, otherwise the default route. A wake run from any other
    replica lands its tunnel elsewhere, so the request parks for the whole wake.
    Answer ``WRONG_REPLICA`` first so the client re-addresses to the key that
    starts the wake where the tunnel lands. Only a fastapi ``Request`` names a
    routing key; internal callers pass nothing and skip this check.

    :param conv: Session row whose host may need a wake.
    :param host: The session's managed host row, already loaded by the caller.
    :param request: The inbound request, or ``None``/a non-HTTP context to skip.
    :param app_state: ``request.app.state`` — supplies the host registry.
    :raises WrongReplicaError: For a keyed host whose key the request does not carry.
    :raises OmnigentError: ``WRONG_REPLICA`` (no key to resend) for an unkeyed host
        reached through a keyed request.
    """
    from fastapi import Request

    from omnigent.server.managed_hosts import host_slice_key_enabled
    from omnigent.server.routes._host_launch import _deployment_is_sharded, routed_slice_key

    if not isinstance(request, Request):
        return
    host_registry = getattr(app_state, "host_registry", None)
    if conv.host_id is None or host_registry is None or not _deployment_is_sharded():
        return
    keyed = host_slice_key_enabled(conv.labels, conv.host_id)
    expected_key = conv.host_id if keyed else None
    if routed_slice_key(request) == expected_key or host_registry.get(conv.host_id) is not None:
        return
    if host.sandbox_provider is None:
        return
    if keyed:
        raise WrongReplicaError(
            f"managed host {conv.host_id} wakes on the replica its slice key names",
            host_id=conv.host_id,
        )
    raise OmnigentError(
        f"managed host {conv.host_id} wakes on the default replica; retry without its slice key",
        code=ErrorCode.WRONG_REPLICA,
    )


async def _maybe_wake_stale_resumable_managed_sandbox(
    *,
    session_id: str,
    conv: Conversation,
    app_state: Any,
    conversation_store: ConversationStore,
    request: Any = None,
) -> bool:
    """
    Wake a resumable managed host whose persisted liveness has gone stale.

    Islo idle pause is memory-preserving: the local host/runner WebSocket
    objects can remain registered until their ping loops time out, even though
    the VM is already paused and cannot answer new requests. When the durable
    host-store liveness row is stale, trust it over those in-memory objects,
    drop the stale entries, and route through the normal managed wake path.

    :param session_id: Session/conversation identifier.
    :param conv: Current conversation row.
    :param app_state: ``request.app.state`` — supplies stores and registries.
    :param conversation_store: Store holding the session row.
    :returns: ``True`` when a managed wake ran and settled.
    """
    host_store = getattr(app_state, "host_store", None)
    sandbox_config = getattr(app_state, "sandbox_config", None)
    if host_store is None or sandbox_config is None or conv.host_id is None:
        return False

    host = await asyncio.to_thread(host_store.get_host, conv.host_id)
    if host is None or not host_resume_supported(host, sandbox_config):
        return False
    _raise_if_managed_wake_misses_host_tunnel(
        conv=conv, host=host, request=request, app_state=app_state
    )
    host_registry = cast(HostRegistry | None, getattr(app_state, "host_registry", None))
    tunnel_registry = cast(TunnelRegistry | None, getattr(app_state, "tunnel_registry", None))
    host_conn = host_registry.get(conv.host_id) if host_registry is not None else None
    host_tunnel_stale = (
        host_conn is not None
        and time.time() - host_conn.last_frame_at >= _MANAGED_RESUMABLE_TUNNEL_STALE_S
    )
    runner_session = (
        tunnel_registry.get(conv.runner_id)
        if tunnel_registry is not None and conv.runner_id is not None
        else None
    )
    runner_tunnel_stale = False
    if runner_session is not None and tunnel_registry is not None:
        runner_idle_s = tunnel_registry.seconds_since_last_frame(runner_session)
        runner_tunnel_stale = (
            runner_idle_s is not None and runner_idle_s >= _MANAGED_RESUMABLE_TUNNEL_STALE_S
        )

    host_row_online = host_is_live(host)
    sandbox_running = await asyncio.to_thread(host_sandbox_is_running, host, sandbox_config)
    if (
        sandbox_running is not False
        and host_row_online
        and host_conn is not None
        and not host_tunnel_stale
        and not runner_tunnel_stale
    ):
        return False

    if host_registry is not None:
        host_registry.deregister(conv.host_id)
    if tunnel_registry is not None and conv.runner_id is not None and runner_session is not None:
        # A stale tunnel is torn down, not handed to another replica.
        await tunnel_registry.deregister_async(conv.runner_id, runner_session, retire=False)

    _logger.info(
        "Managed host %s for session %s needs wake before reusing tunnels "
        "(host_row_online=%s, sandbox_running=%s, host_tunnel_stale=%s, "
        "runner_tunnel_stale=%s)",
        conv.host_id,
        session_id,
        host_row_online,
        sandbox_running,
        host_tunnel_stale,
        runner_tunnel_stale,
        extra={"session_id": session_id},
    )
    # The guard above ran before stale tunnels were torn down; the relaunch must not
    # re-check against the post-teardown registry.
    return await _maybe_relaunch_managed_sandbox(
        session_id=session_id,
        conv=conv,
        app_state=app_state,
        conversation_store=conversation_store,
    )


async def ensure_runner_connected(
    *,
    session_id: str,
    conv: Conversation,
    app_state: Any,
    conversation_store: ConversationStore,
    runner_router: RunnerRouter | None,
    raise_host_refusal: bool = False,
    card_answer_wake: _CardAnswerWake | None = None,
    request: Any = None,
) -> tuple[httpx.AsyncClient | None, Conversation]:
    """
    Bring a wakeable session's runner online for out-of-band resource access.

    Mirrors the message-dispatch relaunch ladder in ``post_event`` — wake a
    stale resumable managed sandbox, launch a runner on a live host, or
    relaunch a dead managed sandbox — but without any of the message-specific
    side effects (failed-turn persistence, session-init handshake, sub-agent
    binding heal). It answers one question: "is a live runner reachable, and
    if not, can we wake one right now?"

    Used by resource routes (e.g. shell create) so a user acting on a session
    whose runner merely went to sleep transparently reconnects it, instead of
    dead-ending on a 502. Only the wakeable states recover here:

    * runner already connected → returned as-is (the common fast path);
    * host online, pinned runner still booting → wait the connect grace
      (``_HOST_BOUND_RUNNER_CONNECT_GRACE_S``, racing a ``host.runner_status``
      query) before treating it as dead, so a booting runner isn't orphaned
      by an eager relaunch;
    * host online, runner truly dead → ``_launch_runner_on_host`` + connect wait;
    * host tunnel gone but managed/resumable → ``_maybe_relaunch_managed_sandbox``
      / ``_maybe_wake_stale_resumable_managed_sandbox``.

    Non-wakeable states (external host offline, not host-bound with a dead
    runner) return ``(None, conv)`` — the caller keeps its existing
    unavailable handling (the CLI reconnect path owns those).

    :param session_id: Session/conversation identifier.
    :param conv: Current session row.
    :param app_state: ``request.app.state`` — supplies the registries,
        managed-launch tracker, host store, and sandbox config.
    :param conversation_store: Store holding the session row.
    :param runner_router: The ``RunnerRouter``, or ``None`` for in-process.
    :param raise_host_refusal: Raise typed, non-persisting errors when the
        host rejects launch because the harness is unavailable or the
        workspace is gone. Resource callers keep the legacy ``False``
        behavior; retry recovery opts in because it has no message to persist.
    :param request: The client's HTTP request, or ``None`` for server-internal
        callers. A request's routing key guards any wake (see
        :func:`_raise_if_managed_wake_misses_host_tunnel`).
    :returns: ``(runner_client, conv)`` — the client is ``None`` when no
        runner is reachable and none is wakeable; ``conv`` is re-read after
        any wake/relaunch so the caller sees the rebound row.
    :raises OmnigentError: 503 when a managed relaunch/wake failed or timed
        out (propagated from ``_maybe_relaunch_managed_sandbox``).
    """

    from omnigent.server.routes import sessions as _facade

    async def _reread() -> Conversation:
        refreshed = await asyncio.to_thread(conversation_store.get_conversation, session_id)
        return refreshed if refreshed is not None else conv

    from omnigent.server.host_load_queue import require_start_allowed

    require_start_allowed(conv)
    # Fast path: a live runner tunnel is already reachable.
    runner_client = await _get_runner_client(
        session_id,
        runner_router,
        conversation=conv,
    )
    if runner_client is not None:
        return runner_client, conv

    tunnel_registry = cast(TunnelRegistry | None, getattr(app_state, "tunnel_registry", None))
    host_registry = cast(HostRegistry | None, getattr(app_state, "host_registry", None))

    # A resumable managed host whose persisted liveness has gone stale wakes
    # in place; re-read the row and re-resolve, since the wake may have
    # relaunched the runner and rebound the session.
    if (
        card_answer_wake is None
        and conv.host_id is not None
        and await _maybe_wake_stale_resumable_managed_sandbox(
            session_id=session_id,
            conv=conv,
            app_state=app_state,
            conversation_store=conversation_store,
            request=request,
        )
    ):
        conv = await _reread()
        runner_client = await _get_runner_client(
            session_id,
            runner_router,
            conversation=conv,
        )
        if runner_client is not None:
            return runner_client, conv

    # Host-bound but no runner: ask the still-online host to spawn one, or
    # relaunch a managed sandbox whose host tunnel is gone. Mirrors the
    # gating in post_event — host presence, then managed relaunch fallback.
    if runner_client is None and conv.host_id is not None:
        host_conn = host_registry.get(conv.host_id) if host_registry is not None else None
        relaunched_runner_id: str | None = None
        if host_conn is not None:
            # A session whose runner is merely booting already has a runner_id
            # before its tunnel registers. Mirror post_event's connect grace:
            # wait briefly for that pinned runner (racing a host.runner_status
            # query, which cuts the wait short if the host reports it truly
            # gone) before relaunching — otherwise we'd spawn a second runner
            # and orphan the one still coming up.
            if (
                card_answer_wake is None
                and conv.runner_id is not None
                and host_registry is not None
                and _facade._HOST_BOUND_RUNNER_CONNECT_GRACE_S > 0
            ):
                runner_client = await _wait_for_host_bound_runner_client(
                    session_id,
                    runner_router,
                    tunnel_registry,
                    runner_id=conv.runner_id,
                    timeout_s=_facade._HOST_BOUND_RUNNER_CONNECT_GRACE_S,
                    runner_exit_reports=getattr(app_state, "runner_exit_reports", None),
                    host_conn=host_conn,
                    host_registry=host_registry,
                    conversation_store=conversation_store,
                )
                if runner_client is not None:
                    return runner_client, await _reread()
            if card_answer_wake is None:
                launch_attempt = await _launch_runner_on_host(
                    conv, conversation_store, host_registry, host_conn
                )
            else:
                launch_attempt = await _launch_runner_on_host(
                    conv,
                    conversation_store,
                    host_registry,
                    host_conn,
                    runner_router=runner_router,
                    caller="card_answer",
                    request_id=card_answer_wake.elicitation_id,
                    on_frame_enqueued=card_answer_wake.mark_frame_enqueued,
                )
                if launch_attempt.lifecycle_blocked:
                    conv = await _reread()
                    # Keep the archive's existing teardown task and options.
                    if (
                        conv.archived
                        and conv.archive_close_requested_revision == conv.archive_revision
                        and conv.archive_close_completed_revision != conv.archive_revision
                        and session_id not in _pending_archive_stops
                    ):
                        _spawn_archive_stop(
                            session_id,
                            conversation_store,
                            runner_router,
                            host_registry,
                            getattr(app_state, "archive_close_coordinator", None),
                        )
                    elif not conv.archived and is_session_closed(conv.labels, conv.title):
                        await _stop_host_runner_intentionally(
                            session_id,
                            host_conn.host_id,
                            launch_attempt.runner_id,
                            host_registry,
                            conversation_store,
                        )
                    return None, conv
                if launch_attempt.not_enqueued:
                    return None, await _reread()
            # A harness-not-configured or workspace-missing refusal means the
            # runner will never appear — don't set relaunched_runner_id or the
            # caller will wait out the full connect timeout for nothing.
            # Record the refusal message in runner_exit_reports so the
            # runner_failed_to_start error surfaces the actionable cause
            # rather than the generic "may have failed to start" fallback.
            _refusal_code = _classify_launch_refusal(
                launch_attempt.error_code,
                launch_attempt.error,
                conv.workspace,
            )
            if _refusal_code == _WORKSPACE_MISSING_ERROR_CODE:
                # Rebuild from the authorized session row: the host's own
                # text is untrusted and may carry log tails or secrets.
                # Harness refusals keep the host's text by design: it is a
                # deterministic setup hint, not runner output.
                _refusal_message = _workspace_missing_message(conv.workspace)
            else:
                _refusal_message = launch_attempt.error or ""
            if _refusal_code is not None and raise_host_refusal:
                raise OmnigentError(
                    _refusal_message
                    or (
                        "The session harness is not configured on this host."
                        if _refusal_code == _HARNESS_NOT_CONFIGURED_ERROR_CODE
                        else "The session workspace no longer exists on the host."
                    ),
                    code=(
                        ErrorCode.HARNESS_NOT_CONFIGURED
                        if _refusal_code == _HARNESS_NOT_CONFIGURED_ERROR_CODE
                        else ErrorCode.WORKSPACE_MISSING
                    ),
                )
            if _refusal_code is not None and _refusal_message:
                _rer = getattr(app_state, "runner_exit_reports", None)
                if _rer is not None:
                    _rer.record(
                        launch_attempt.runner_id,
                        _refusal_message,
                        owner=host_conn.owner,
                    )
            if _refusal_code is None:
                relaunched_runner_id = launch_attempt.runner_id
        elif card_answer_wake is None and await _maybe_relaunch_managed_sandbox(
            session_id=session_id,
            conv=conv,
            app_state=app_state,
            conversation_store=conversation_store,
            request=request,
        ):
            conv = await _reread()
            runner_client = await _get_runner_client(
                session_id,
                runner_router,
                conversation=conv,
            )

        if runner_client is None:
            if (
                host_registry is not None
                and host_conn is not None
                and relaunched_runner_id is not None
            ):
                runner_client = await _wait_for_host_bound_runner_client(
                    session_id,
                    runner_router,
                    tunnel_registry,
                    runner_id=relaunched_runner_id,
                    timeout_s=_facade._HOST_RELAUNCH_RUNNER_CONNECT_TIMEOUT_S,
                    runner_exit_reports=getattr(app_state, "runner_exit_reports", None),
                    host_conn=host_conn,
                    host_registry=host_registry,
                    conversation_store=conversation_store,
                )
            else:
                runner_client = await _wait_for_runner_client(
                    session_id,
                    runner_router,
                    tunnel_registry,
                    runner_id=relaunched_runner_id,
                    timeout_s=_facade._HOST_RELAUNCH_RUNNER_CONNECT_TIMEOUT_S,
                    runner_exit_reports=getattr(app_state, "runner_exit_reports", None),
                )
            conv = await _reread()

    return runner_client, conv


def _side_chat_source_id(conv: Conversation) -> str | None:
    """Return the source session whose runner a side chat shares, if any."""
    from omnigent.harnesses.codex_native.side_chat import is_side_chat_child

    if _is_codex_native_subagent(conv) and is_side_chat_child(conv.labels):
        source_id = conv.parent_conversation_id
        return source_id if source_id != conv.id else None
    if conv.kind != "default" or conv.host_id is not None:
        return None
    labels = conv.labels or {}
    source_id = labels.get(SIDE_CHAT_SOURCE_LABEL_KEY)
    if labels.get(SIDE_CHAT_LABEL_KEY) != "1" or not source_id or source_id == conv.id:
        return None
    return source_id


_SIDE_CHAT_RECOVERY_ATTEMPTS = 3


async def _may_edit_side_chat_source(
    source_id: str,
    *,
    conversation_store: ConversationStore,
    user_id: str | None,
    permission_store: PermissionStore | None,
    source: Conversation | None = None,
) -> bool:
    """Return whether the caller may relaunch a side chat's source runner.

    Recovery restarts the source's runner, so it needs the same edit access a
    message to the source would. Always ``True`` when auth is off.
    """
    if permission_store is None:
        return True
    return await asyncio.to_thread(
        check_session_access,
        user_id,
        source_id,
        LEVEL_EDIT,
        permission_store,
        conversation_store,
        source,
    )


async def _recover_side_chat_runner_via_source(
    side_chat: Conversation,
    *,
    app_state: Any,
    conversation_store: ConversationStore,
    runner_router: RunnerRouter | None,
    user_id: str | None,
    permission_store: PermissionStore | None,
    raise_host_refusal: bool = False,
) -> tuple[httpx.AsyncClient | None, Conversation]:
    """
    Rebind a side chat whose shared runner is gone to its source's live runner.

    A side chat has no host of its own; its runner belongs to the source
    session. This brings that runner back with :func:`ensure_runner_connected`
    (relaunching it on the source's host when needed), revalidates the source,
    and rebinds the side chat atomically so concurrent rebindings are
    preserved. The caller must initialize the side chat on the returned
    runner. Recovery requires edit access to the source and, like an explicit
    runner attach, ownership when acquiring a runner. A native side chat may
    reuse its existing live runner without acquiring it again.
    """
    source_id = _side_chat_source_id(side_chat)
    if source_id is None:
        return None, side_chat
    native_side_chat = _is_codex_native_subagent(side_chat)
    source = await asyncio.to_thread(conversation_store.get_conversation, source_id)
    if source is None:
        return None, side_chat
    if not await _may_edit_side_chat_source(
        source_id,
        conversation_store=conversation_store,
        user_id=user_id,
        permission_store=permission_store,
        source=source,
    ):
        return None, side_chat
    original_source_runner_id = source.runner_id
    for _ in range(_SIDE_CHAT_RECOVERY_ATTEMPTS):
        # Checked per attempt: a retry's fresh source row can name another host.
        if (
            runner_router is not None
            and source.host_id is not None
            and await asyncio.to_thread(runner_router.host_is_on_another_replica, source.host_id)
        ):
            raise WrongReplicaError(
                "side chat runner is connected to another server replica",
                host_id=source.host_id,
            )
        source_client = None
        if (
            native_side_chat
            and source.runner_id is not None
            and source.runner_id == side_chat.runner_id
        ):
            source_client = await _get_runner_client(source_id, runner_router, conversation=source)
        reuse_existing = source_client is not None
        if not reuse_existing:
            source_client, source = await ensure_runner_connected(
                session_id=source_id,
                conv=source,
                app_state=app_state,
                conversation_store=conversation_store,
                runner_router=runner_router,
                raise_host_refusal=raise_host_refusal,
            )
        if source_client is None or source.runner_id is None:
            return None, side_chat
        # Revalidate after client resolution so a concurrent recovery cannot
        # bind the side chat to a superseded source runner.
        live_source = await asyncio.to_thread(conversation_store.get_conversation, source_id)
        if live_source is None:
            return None, side_chat
        if live_source.runner_id != source.runner_id:
            source = live_source
            continue
        if native_side_chat and not _codex_side_chat_resume_capability(
            source, runner_router, None
        ):
            if (
                not is_session_closed(side_chat.labels, side_chat.title)
                and side_chat.runner_id == source.runner_id == original_source_runner_id
            ):
                return source_client, side_chat
            raise OmnigentError(
                "This runner cannot resume side chats. Update the host and restart the session.",
                code=ErrorCode.RUNNER_UNAVAILABLE,
            )
        if not reuse_existing and user_id is not None and runner_router is not None:
            runner_owner = runner_router.runner_owner(source.runner_id)
            if runner_owner is not None and runner_owner != user_id:
                _logger.info(
                    "Side chat %s not recovered: source runner %s has another owner",
                    side_chat.id,
                    source.runner_id,
                    extra={"session_id": side_chat.id},
                )
                raise OmnigentError(
                    "This side chat can't reconnect: its parent session runs on "
                    "another user's runner.",
                    code=ErrorCode.FORBIDDEN,
                )
        if native_side_chat:
            # A failed native resume must remain retryable after its binding changes.
            await asyncio.to_thread(
                conversation_store.set_labels,
                side_chat.id,
                {CLOSED_LABEL_KEY: CLOSED_LABEL_VALUE},
            )
        if source.runner_id != side_chat.runner_id:
            try:
                if side_chat.runner_id is None:
                    # Absent-only bind: a concurrent recovery wins the
                    # NULL → runner transition instead of being overwritten.
                    await asyncio.to_thread(
                        conversation_store.set_runner_id, side_chat.id, source.runner_id
                    )
                    refreshed = await asyncio.to_thread(
                        conversation_store.get_conversation, side_chat.id
                    )
                    if refreshed is None:
                        return None, side_chat
                    side_chat = refreshed
                else:
                    # Compare-and-swap: a concurrent rebind of the side chat
                    # wins, and the store returns its row either way.
                    side_chat = await asyncio.to_thread(
                        conversation_store.replace_runner_id,
                        side_chat.id,
                        source.runner_id,
                        expected_runner_id=side_chat.runner_id,
                    )
            except ConversationNotFoundError:
                return None, side_chat
            if side_chat.runner_id != source.runner_id:
                _logger.info(
                    "Side chat %s kept concurrent binding %s",
                    side_chat.id,
                    side_chat.runner_id,
                    extra={"session_id": side_chat.id},
                )
            else:
                _logger.info(
                    "Side chat %s rebound to source %s runner %s",
                    side_chat.id,
                    source_id,
                    source.runner_id,
                    extra={"session_id": side_chat.id},
                )
        if native_side_chat:
            refreshed = await asyncio.to_thread(conversation_store.get_conversation, side_chat.id)
            if refreshed is None:
                return None, side_chat
            side_chat = refreshed
        if side_chat.runner_id is None:
            return None, side_chat
        return (
            await _get_runner_client(side_chat.id, runner_router, conversation=side_chat),
            side_chat,
        )
    _logger.warning(
        "Side chat %s recovery gave up after %d attempts; source %s kept changing runners",
        side_chat.id,
        _SIDE_CHAT_RECOVERY_ATTEMPTS,
        source_id,
        extra={"session_id": side_chat.id},
    )
    return None, side_chat


def _recorded_repo_workspaces(
    session_id: str, labels: dict[str, str], *, invalid_label_fallback: str
) -> list[RepoWorkspace]:
    """Parse the repositories recorded on a managed session label."""
    raw_workspaces = read_managed_repo_workspaces(labels)
    if not raw_workspaces:
        return []
    try:
        return [parse_repo_workspace(workspace) for workspace in raw_workspaces]
    except ValueError:
        _logger.warning(
            "Session %s has an unparseable sandbox repo label (%r); %s",
            session_id,
            raw_workspaces,
            invalid_label_fallback,
            extra={"session_id": session_id},
        )
        return []


_WORKSPACE_RESET_ERROR_CODE = "managed_sandbox_workspace_reset"
_WORKSPACE_RESET_NOTICE = (
    "The sandbox backing this session no longer exists. A fresh sandbox is being "
    "created. Local files that were not committed and pushed are gone. If the "
    "session started from a repository, that repository has been cloned again."
)


async def _note_workspace_reset_on_recreate(
    session_id: str,
    conversation_store: ConversationStore,
) -> None:
    """Persist and publish the user-facing notice that the workspace reset."""
    response_id = f"turn_{uuid.uuid4().hex}"
    visible_item = NewConversationItem(
        type="error",
        response_id=response_id,
        data=ErrorData(
            source="execution",
            code=_WORKSPACE_RESET_ERROR_CODE,
            message=_WORKSPACE_RESET_NOTICE,
            level="info",
        ),
    )
    try:
        persisted = await asyncio.to_thread(
            conversation_store.append,
            session_id,
            [visible_item],
        )
    except Exception:  # noqa: BLE001
        _logger.warning(
            "Failed to persist workspace-reset notice for session %s",
            session_id,
            exc_info=True,
            extra={"session_id": session_id},
        )
        return
    if persisted:
        _publish_external_conversation_item(session_id, persisted[0])


def _kick_managed_relaunch(
    *,
    session_id: str,
    conv: Conversation,
    host: Host,
    sandbox_config: ManagedSandboxDeployment,
    tracker: ManagedLaunchTracker,
    conversation_store: ConversationStore,
    host_store: HostStore,
    app_state: Any,
) -> None:
    """
    Register and spawn the background relaunch for a dead sandbox.

    Recovers the session's create-time repository workspace from its label so
    the fresh generation re-clones it, claims the single-flight tracker entry,
    and schedules :func:`_run_managed_launch` with the existing host row. The
    new Pod re-hits admission, so its ``omnigent.ai/agent`` classifier is
    re-stamped — resolved by the launch task through the same built-in gate the
    initial launch uses, never read from a stored label.

    Stays synchronous so no ``await`` falls between the caller's
    ``tracker.get`` check and the ``tracker.begin`` claim, and none falls
    between that claim and the task that settles it.

    :param session_id: Session/conversation identifier.
    :param conv: The session row (supplies the repo label and bound agent).
    :param host: The dead managed host row to relaunch.
    :param sandbox_config: The deployment's sandbox config.
    :param tracker: The app's launch tracker.
    :param conversation_store: Store holding the session row.
    :param host_store: Persistent host registrations.
    :param app_state: ``request.app.state`` — supplies the registries and the
        agent store the classifier is re-derived from.
    """
    repos = _recorded_repo_workspaces(
        session_id,
        conv.labels,
        invalid_label_fallback="relaunching with an empty workspace",
    )
    _logger.info(
        "Managed sandbox for session %s (host %s) is gone; relaunching a new generation",
        session_id,
        conv.host_id,
        extra={"session_id": session_id},
    )
    tracker.begin(session_id)
    # Seed the relaunch's progress indicator immediately — the user is
    # typically watching the session page when "wake the sandbox" runs.
    _publish_sandbox_status(session_id, "provisioning", provider=host.sandbox_provider)
    agent_store = getattr(app_state, "agent_store", None)
    if agent_store is None:
        _logger.warning(
            "session %s: relaunch has no agent store; runner stays unclassified",
            session_id,
            extra={"session_id": session_id},
        )
    relaunch_task = asyncio.create_task(
        _run_managed_launch(
            session_id=session_id,
            owner=host.user_id,
            sandbox_config=sandbox_config,
            repos=repos,
            tracker=tracker,
            conversation_store=conversation_store,
            host_store=host_store,
            host_registry=getattr(app_state, "host_registry", None),
            tunnel_registry=getattr(app_state, "tunnel_registry", None),
            relaunch_host=host,
            agent_store=agent_store,
            agent_id=conv.agent_id,
            sandbox_profiles=getattr(app_state, "sandbox_profiles", None),
        )
    )
    _managed_launch_tasks.add(relaunch_task)
    relaunch_task.add_done_callback(_managed_launch_tasks.discard)


def _kick_managed_wake(
    *,
    session_id: str,
    conv: Conversation,
    sandbox_config: ManagedSandboxDeployment,
    tracker: ManagedLaunchTracker,
    conversation_store: ConversationStore,
    host_store: HostStore,
    app_state: Any,
    provider: str | None = None,
) -> None:
    """
    Spawn the background wake for a dormant resumable host.

    Call-time proxy to the facade so a test's ``monkeypatch.setattr`` of this
    name on ``sessions`` is honored by sibling impl callers.
    """
    from omnigent.server.routes import sessions as _facade

    return _facade._kick_managed_wake(
        session_id=session_id,
        conv=conv,
        sandbox_config=sandbox_config,
        tracker=tracker,
        conversation_store=conversation_store,
        host_store=host_store,
        app_state=app_state,
        provider=provider,
    )


def _kick_managed_wake_impl(
    *,
    session_id: str,
    conv: Conversation,
    sandbox_config: ManagedSandboxDeployment,
    tracker: ManagedLaunchTracker,
    conversation_store: ConversationStore,
    host_store: HostStore,
    app_state: Any,
    provider: str | None = None,
) -> None:
    """
    Register and spawn the background WAKE for a dormant resumable host.

    Unlike :func:`_kick_managed_relaunch` (which provisions a NEW sandbox and
    re-clones the repo), this resumes the SAME stopped sandbox in place
    (reattaching its persistent volume) — so it does NOT re-bind the session's
    host/workspace. Reuses the launch tracker so a racing message POST parks on
    the rendezvous instead of forwarding into a half-woken host or triggering a
    workspace-destroying relaunch.

    :param session_id: Session/conversation identifier.
    :param conv: The session row bound to the dormant host.
    :param sandbox_config: The deployment's sandbox config.
    :param tracker: The app's launch tracker.
    :param conversation_store: Store holding the session row.
    :param host_store: Persistent host registrations.
    :param app_state: ``request.app.state`` — supplies the registries.
    :param provider: The dormant host's sandbox provider, e.g. ``"arclet"``,
        which the seeded launch status names.
    """
    _logger.info(
        "Managed host %s (session %s) is dormant but resumable; waking in background",
        conv.host_id,
        session_id,
        extra={"session_id": session_id},
    )
    tracker.begin(session_id)
    # Seed the progress indicator immediately — the user is watching the
    # session page when the wake fires (the composer let them send into a
    # host_asleep session).
    _publish_sandbox_status(session_id, "provisioning", provider=provider)
    wake_agent_store = getattr(app_state, "agent_store", None)
    if wake_agent_store is None:
        _logger.warning(
            "session %s: wake has no agent store; woken runner stays unclassified",
            session_id,
            extra={"session_id": session_id},
        )
    wake_task = asyncio.create_task(
        _run_managed_wake(
            session_id=session_id,
            conv=conv,
            sandbox_config=sandbox_config,
            tracker=tracker,
            conversation_store=conversation_store,
            host_store=host_store,
            host_registry=getattr(app_state, "host_registry", None),
            tunnel_registry=getattr(app_state, "tunnel_registry", None),
            agent_store=wake_agent_store,
            agent_id=conv.agent_id,
            sandbox_profiles=getattr(app_state, "sandbox_profiles", None),
        )
    )
    _managed_launch_tasks.add(wake_task)
    wake_task.add_done_callback(_managed_launch_tasks.discard)


async def _run_managed_wake(
    *,
    session_id: str,
    conv: Conversation,
    sandbox_config: ManagedSandboxDeployment,
    tracker: ManagedLaunchTracker,
    conversation_store: ConversationStore,
    host_store: HostStore,
    host_registry: HostRegistry | None,
    tunnel_registry: TunnelRegistry | None,
    agent_store: AgentStore | None = None,
    agent_id: str | None = None,
    sandbox_profiles: Any = None,
) -> None:
    """
    Wake a dormant resumable managed host in the background, settling the
    tracker so a parked message POST forwards once the host is back.

    Resumes the stopped sandbox in place (:func:`resume_managed_host`: resume +
    re-arm token + re-exec host, preserving the workspace volume — no re-bind),
    then launches a runner on the woken host and waits for its tunnel so a
    rendezvoused message resolves on the first try. The parked send runs the
    session-init handshake (transcript forwarder attach) before forwarding, so
    the first post-wake turn is mirrored + persisted.

    Mirrors :func:`_bind_and_launch_managed_runner` (launch runner + wait
    tunnel + settle) but with a resume instead of a fresh provision + bind.
    Every exit settles the tracker — a failed wake does NOT tear the sandbox
    down (the volume is the user's), it just surfaces the reason to the waiter.

    :param session_id: Session/conversation identifier.
    :param conv: The session row bound to the dormant host.
    :param sandbox_config: The deployment's sandbox config.
    :param tracker: The app's launch tracker (this session's entry was begun
        by the caller).
    :param conversation_store: Store holding the session row.
    :param host_store: Persistent host registrations.
    :param host_registry: Live host tunnels, used to send the launch-runner
        frame. ``None`` in minimal test wirings.
    :param tunnel_registry: Runner-tunnel registry used to await the launched
        runner's connection. ``None`` in minimal test wirings.
    :param agent_store: Store the runner's agent classifier is resolved from,
        or ``None`` (a stripped test wiring) to leave the runner unclassified.
    :param agent_id: Agent the session is bound to, resolved through the
        built-in gate into the woken runner Pod's ``omnigent.ai/agent``
        classifier, or ``None`` to leave it unstamped.
    """
    from omnigent.onboarding.sandboxes.base import SandboxGoneError
    from omnigent.server.managed_hosts import (
        deployment_with_inference_snapshot,
        deployment_with_sandbox_profile,
        host_slice_key_enabled,
        resolve_managed_agent_label,
        resume_managed_host,
    )
    from omnigent.server.routes import sessions as _facade

    sandbox_config = deployment_with_inference_snapshot(sandbox_config, conv.inference_snapshot)
    host_id = conv.host_id
    if host_id is None:
        reason = "managed session has no host binding"
        tracker.fail(session_id, reason)
        _publish_sandbox_status(session_id, "failed", reason)
        return

    def _on_stage(stage: str, details: str | None = None) -> None:
        """Relay the wake's launch-pipeline stage to the session's progress surface.

        Without it the wake shows the single ``"provisioning"`` band that
        ``_kick_managed_wake`` seeded for its whole duration, even while the host
        is already re-execing. resume_managed_host may invoke this from the
        worker thread its ``start_host`` runs on; ``_publish_sandbox_status`` is
        thread-safe.

        :param stage: The stage just entered, e.g. ``"starting"``.
        :param details: What the user needs to do, for ``"action_required"``.
        """
        _publish_sandbox_status(session_id, stage, details=details)

    try:
        profile = None
        unprofiled_host = None
        if sandbox_profiles is not None:
            host = await asyncio.to_thread(host_store.get_host, host_id)
            if host is None:
                raise HTTPException(status_code=404, detail="managed host not found")
            profile = await saved_profile(
                sandbox_profiles, session_id, user_id=host.user_id, host_id=host_id
            )
            if profile is None:
                unprofiled_host = host
        sandbox_config = deployment_with_sandbox_profile(
            sandbox_config, profile, unprofiled_host=unprofiled_host
        )
        # Wake the same sandbox in place; resume_managed_host is single-flight
        # per host and a no-op if it's already online.
        # Re-derived here rather than by the caller, matching the launch path:
        # the read runs on the task that already owns the single-flight claim,
        # and it is never read back from a stored label — so there is nothing to
        # keep in sync, or to forge.
        agent_name: str | None = None
        if agent_store is not None and agent_id is not None:
            agent_name = await asyncio.to_thread(
                resolve_managed_agent_label,
                agent_store,
                agent_id,
                session_id=session_id,
            )
        repos = _recorded_repo_workspaces(
            session_id,
            conv.labels,
            invalid_label_fallback="waking without a repository",
        )
        try:
            await resume_managed_host(
                host_id,
                host_store,
                sandbox_config,
                repos=repos,
                force=True,
                on_stage=_on_stage,
                agent_name=agent_name,
                slice_key_enabled=host_slice_key_enabled(conv.labels, host_id),
                launch_state=tracker.get(session_id),
            )
        except SandboxGoneError:
            _logger.info(
                "Managed host %s (session %s) sandbox is gone; recreating a fresh generation",
                host_id,
                session_id,
                extra={"session_id": session_id},
            )
            host = await asyncio.to_thread(host_store.get_host, host_id)
            if host is None:
                reason = "managed host not found after sandbox loss"
                tracker.fail(session_id, reason)
                _publish_sandbox_status(session_id, "failed", reason)
                return
            await _run_managed_launch(
                session_id=session_id,
                owner=host.user_id,
                sandbox_config=sandbox_config,
                repos=repos,
                tracker=tracker,
                conversation_store=conversation_store,
                host_store=host_store,
                host_registry=host_registry,
                tunnel_registry=tunnel_registry,
                relaunch_host=host,
                agent_store=agent_store,
                agent_id=agent_id,
                sandbox_profiles=sandbox_profiles,
            )
            return
        _publish_sandbox_status(session_id, "connecting")
        refreshed = await asyncio.to_thread(conversation_store.get_conversation, session_id)
        if refreshed is None:
            tracker.fail(session_id, "session not found after wake")
            return
        runner_id: str | None = None
        host_conn = host_registry.get(host_id) if host_registry is not None else None
        if host_registry is not None and host_conn is None:
            # resume_managed_host waits on cross-replica host-store liveness, not
            # this replica's in-memory tunnel registry — the woken host's tunnel
            # can lag here (or land on another replica). Poll briefly so the runner
            # launches once it reconnects, instead of settling "ready" with no
            # runner; fail only if it turns out to be online nowhere.
            _host_reconnect_deadline = (
                time.monotonic() + _facade._HOST_RELAUNCH_RUNNER_CONNECT_TIMEOUT_S
            )
            _cross_replica_online_poll_s = 3.0
            _next_cross_replica_check = time.monotonic() + _cross_replica_online_poll_s
            online_elsewhere = False
            while host_conn is None and time.monotonic() < _host_reconnect_deadline:
                await asyncio.sleep(0.5)
                host_conn = host_registry.get(host_id)
                if host_conn is not None:
                    break
                if time.monotonic() >= _next_cross_replica_check:
                    _next_cross_replica_check = time.monotonic() + _cross_replica_online_poll_s
                    if await asyncio.to_thread(host_store.is_online, host_id):
                        online_elsewhere = True
                        break
            if host_conn is None:
                # A host that reads live CROSS-REPLICA means the wake SUCCEEDED: the
                # sandbox booted and its tunnel registered, just not here. Publishing
                # a terminal "failed" for that is wrong AND it outlives the recovery —
                # sandbox_status is cached PER POD and only "ready" evicts it, so the
                # false failure is served back by every later keyed snapshot read (a
                # 200, with no wrong-replica signal to correct it). Settle as ready
                # instead; it clears any stale entry. The runner still has to launch
                # from the replica that owns the tunnel — the request parked on this
                # rendezvous is sent there by the WRONG_REPLICA raised in
                # _maybe_relaunch_managed_sandbox.
                if online_elsewhere or await asyncio.to_thread(host_store.is_online, host_id):
                    tracker.finish(session_id)
                    _publish_sandbox_status(session_id, "ready")
                    return
                tracker.fail(session_id, "managed host did not reconnect after wake")
                _publish_sandbox_status(
                    session_id, "failed", "managed host did not reconnect after wake"
                )
                return
        if host_conn is not None:
            launch_attempt = await _launch_runner_on_host(
                refreshed,
                conversation_store,
                host_registry,
                host_conn,
            )
            if launch_attempt.error_code == _HARNESS_NOT_CONFIGURED_ERROR_CODE:
                reason = launch_attempt.error or "harness not configured on the sandbox host"
                tracker.fail(session_id, reason)
                _publish_sandbox_status(session_id, "failed", reason)
                return
            runner_id = launch_attempt.runner_id
        if runner_id is not None and tunnel_registry is not None:
            connected = await _wait_for_managed_runner_tunnel(
                session_id,
                runner_id,
                tunnel_registry,
                tracker,
            )
            if not connected:
                return
        tracker.finish(session_id)
        _publish_sandbox_status(session_id, "ready")
    except OmnigentError as exc:
        tracker.fail(session_id, str(exc))
        _publish_sandbox_status(session_id, "failed", str(exc))
    except HTTPException as exc:
        tracker.fail(session_id, str(exc.detail))
        _publish_sandbox_status(session_id, "failed", str(exc.detail))
    except Exception:  # noqa: BLE001
        # Fire-and-forget task — settle the tracker (else a waiting message
        # POST hangs to its timeout) and never escape as an unhandled-task
        # traceback. A failed wake leaves the sandbox intact for a retry.
        _logger.exception(
            "Managed host wake crashed for session %s",
            session_id,
            extra={"session_id": session_id},
        )
        tracker.fail(session_id, "internal error during managed host wake")
        _publish_sandbox_status(session_id, "failed", "internal error during managed host wake")


async def _ensure_runner_session_initialized(
    session_id: str,
    conv: Conversation,
    runner_client: httpx.AsyncClient,
    conversation_store: ConversationStore,
    initializer: RunnerSessionInitializer | None = None,
    *,
    suppress_recovery_turn: bool = False,
    require_success: bool = False,
    trigger: str = "session_ensure",
) -> bool:
    """
    Drive — and wait for — the runner's session-init handshake.

    Posts ``POST /v1/sessions`` to a freshly (re)launched runner and
    awaits it, so the runner's ``create_session`` completes before the
    caller forwards a message. For a claude-native session that means
    the tmux terminal **and its transcript forwarder are watching**
    before the web message is injected into the TUI — the round-trip
    that promotes the optimistic bubble and streams the reply only
    happens if the forwarder is in place first.

    This closes the host-restart race: today the auto-relaunch /
    resume paths wait only for the runner's *tunnel* to register
    (``runner_client`` becomes non-None), not for the session
    handshake, so the message can be injected before the forwarder
    attaches and is lost. The new / runner-bound paths don't hit this
    because they run the handshake as a distinct step before any
    message (``create_session`` endpoint) or against a from-offset-0
    forwarder.

    Current servers route this and ``_on_runner_connect`` through one
    generation-aware initializer, so both callers await the same response.
    The runner retains its own single-flight as the compatibility backstop for
    older servers and cross-replica delivery.

    Best-effort and matching the create / PATCH handshakes: a transport
    error is logged and swallowed (the relay + ``_on_runner_connect``
    are the backstop), but the *await* — the actual fix — still
    serializes the handshake ahead of the caller's message forward.

    :param session_id: Session/conversation identifier, e.g.
        ``"conv_abc123"``.
    :param conv: Conversation row for *session_id*; supplies
        ``agent_id`` and ``sub_agent_name`` for the handshake body.
    :param runner_client: Runner client already resolved for
        *session_id* (its tunnel is up).
    :param conversation_store: Store used to clear persisted disconnect
        error labels once the handshake proves the runner recovered.
    :param suppress_recovery_turn: When ``True``, ask the runner not to
        start a crash-recovery turn during ``create_session``.  Must be
        set whenever the caller will forward a message immediately after
        this call: the server persists the message to DB before calling
        session-init, so the runner's history load would otherwise see
        the pending message and start a recovery turn — the subsequent
        forward then arrives to an active turn, is buffered, and is
        processed a second time once the (redundant) recovery turn
        finishes.
    :param require_success: Raise ``runner_unavailable`` when the handshake
        fails instead of using the message path's best-effort fallback.
    :returns: ``True`` when a current runner explicitly confirmed its native
        terminal is ready; ``False`` for legacy or non-native responses.
    """
    from omnigent.server.host_load_queue import require_start_allowed

    require_start_allowed(conv)
    archive_states = await runner_archive_states_for_conversation(
        conv,
        conversation_store,
    )
    try:
        if initializer is not None:
            resp = await initializer.initialize(
                conv,
                runner_client,
                timeout=_RUNNER_SESSION_INIT_TIMEOUT_S,
                suppress_recovery_turn=suppress_recovery_turn,
                archive_states=archive_states,
                trigger=trigger,
            )
        else:
            from omnigent.server.feature_flags import Feature, resolve_feature_flags
            from omnigent.version import VERSION

            global_instructions = await session_instructions_text(conv)
            resp = await runner_client.post(
                "/v1/sessions",
                json=build_runner_session_init_payload(
                    conv,
                    usage_storage_location=getattr(conversation_store, "storage_location", None),
                    server_version=VERSION,
                    suppress_recovery_turn=suppress_recovery_turn,
                    archive_states=archive_states,
                    peer_messaging_enabled=resolve_feature_flags().enabled(
                        Feature.SESSION_PEER_MESSAGING
                    ),
                    global_instructions=global_instructions,
                ),
                timeout=_RUNNER_SESSION_INIT_TIMEOUT_S,
            )
        from omnigent.server.runner_session_init import (
            is_session_agent_removed,
            runner_inference_verified,
        )

        if is_session_agent_removed(resp):
            # Forwarded anyway, the message gets the runner's own "this agent no
            # longer exists" reply; a caller that needs the runner ready gets it now.
            if require_success or conv.inference_snapshot is not None:
                raise _agent_removed()
            return False
        if not runner_inference_verified(conv, resp):
            raise OmnigentError(
                "The runner did not accept this session's saved inference configuration",
                code=ErrorCode.RUNNER_UNAVAILABLE,
            )
        # httpx only raises on transport errors; a 4xx/5xx means create_session
        # likely didn't run (terminal + forwarder not set up), so surface it
        # via the same warning path rather than silently forwarding into a
        # half-initialized runner.
        resp.raise_for_status()
    except (httpx.HTTPError, ConnectionError) as exc:
        _logger.warning(
            "Session-init handshake to runner failed for session %s; "
            "forwarding the message anyway",
            session_id,
            exc_info=True,
            extra={"session_id": session_id},
        )
        if require_success or conv.inference_snapshot is not None:
            raise OmnigentError(
                "The recovered runner did not finish session initialization.",
                code=ErrorCode.RUNNER_UNAVAILABLE,
            ) from exc
        return False

    await _publish_runner_recovered_status(session_id, conversation_store)
    from omnigent.server.child_session_recovery import (
        restore_active_children,
        schedule_child_restoration,
    )

    # Legacy callers leave descendant restoration to the runner-connect hook.
    if initializer is not None:
        if suppress_recovery_turn and not require_success:
            schedule_child_restoration(conv, runner_client, conversation_store, initializer)
        else:
            await _ensure_runner_relay_ready(
                session_id, conv.runner_id, runner_client, conversation_store, conversation=conv
            )
            await restore_active_children(conv, runner_client, conversation_store, initializer)
    try:
        payload = resp.json()
    except ValueError:
        return False
    return bool(
        isinstance(payload, dict)
        and payload.get("session_init_protocol_version") == 2
        and payload.get("terminal_ready") is True
    )


def _is_native_terminal_session(conv: Conversation) -> bool:
    """
    Return whether a session's turns are driven by a native terminal harness.

    True for both a built-in terminal-first wrapper (``omnigent.wrapper``
    label) and a custom chat-first agent bound to a native harness — see
    :func:`_native_coding_agent_for_session` for why routing keys on the
    resolved harness, not the presentation labels.

    :param conv: Conversation row for the target session.
    :returns: ``True`` when the session's harness is a native terminal harness.
    """
    return _native_coding_agent_for_session(conv) is not None


def _native_terminal_runtime(conv: Conversation) -> tuple[str, str, str]:
    """
    Return native terminal runtime strings for a native-harness session.

    Resolves by wrapper label OR resolved harness (see
    :func:`_native_coding_agent_for_session`), so a custom chat-first agent on
    a native harness (no wrapper label) resolves too — otherwise it would raise
    ``Unsupported native terminal session`` the moment its first web message
    reached the native dispatch branch.

    :param conv: Conversation row for the target session.
    :returns: ``(display_name, model, harness)``.
    :raises OmnigentError: If the session is not a native terminal harness.
    """
    native_agent = _native_coding_agent_for_session(conv)
    if native_agent is not None:
        return native_agent.display_name, native_agent.agent_name, native_agent.harness
    raise OmnigentError(
        "Unsupported native terminal session",
        code=ErrorCode.INVALID_INPUT,
    )


async def _ensure_native_terminal_ready(
    runner_client: httpx.AsyncClient,
    session_id: str,
    conv: Conversation,
    *,
    persist_resource_event: bool = True,
    runner_router: RunnerRouter | None = None,
) -> _NativeTerminalEnsureOutcome:
    """
    Ask the runner to create or return the native terminal for a message.

    The runner's explicit ``ensure_native_terminal`` endpoint is the
    authoritative readiness check for native user messages. Definitive failures
    return a durable error item; a 2xx response preserves the normal boot grace
    because the runner has accepted responsibility for terminal startup.

    A runner tunnel that drops while the request is in flight is not definitive:
    the runner is usually alive but stalled and re-registers shortly. With a
    *runner_router*, the probe waits up to
    ``_NATIVE_TERMINAL_ENSURE_RECONNECT_GRACE_S`` for the
    session's runner to reconnect and asks once more; the runner-side ensure
    is idempotent, so a terminal created before the drop is simply returned.
    If the tunnel is still lost, a host-bound session's send is refused
    with ``RUNNER_UNAVAILABLE`` rather than recorded as a boot failure.
    A timed-out readiness request also leaves its input unconsumed: terminal
    creation may still finish, but no message has reached the native agent.

    :param runner_client: HTTP client pointed at the session's runner.
    :param session_id: Session/conversation identifier, e.g.
        ``"conv_abc123"``.
    :param conv: Conversation row used to identify the native harness.
    :param persist_resource_event: Whether a newly created terminal should be
        appended to conversation history. Retry recovery disables persistence
        while retaining the live resource event for connected clients.
    :param runner_router: Router used to wait for the session's runner to
        reconnect after a tunnel drop. ``None`` fails a drop immediately.
    :returns: The probe outcome — a definitive ``error`` when the terminal
        could not start, else ``error=None``.
    :raises OmnigentError: ``RUNNER_UNAVAILABLE`` when a host-bound session's
        readiness request times out or its runner tunnel remains unreachable.
    """
    display_name, _, harness = await asyncio.to_thread(_native_terminal_runtime, conv)
    terminal_name = _native_terminal_name_for_harness(harness)
    timeout: float | httpx.Timeout = 10.0
    if harness == "antigravity-native" and conv.model_override:
        from omnigent.harnesses.antigravity_native.launch import AGY_MODEL_LAUNCH_TIMEOUT_S

        timeout = httpx.Timeout(10.0, read=AGY_MODEL_LAUNCH_TIMEOUT_S)

    async def _post_ensure() -> httpx.Response:
        if runner_router is not None:
            await asyncio.to_thread(runner_router.require_runtime_support, conv)
        return await runner_client.post(
            f"/v1/sessions/{session_id}/resources/terminals",
            json={
                "terminal": terminal_name,
                "session_key": "main",
                "ensure_native_terminal": True,
                "persist_resource_event": persist_resource_event,
            },
            timeout=timeout,
        )

    def _is_tunnel_loss(exc: httpx.HTTPError | ConnectionError) -> bool:
        # A bare ConnectionError is a tunnel dropped under the request; a
        # ConnectError is a runner already offline when it was sent.
        return isinstance(exc, ConnectionError | httpx.ConnectError)

    def _transport_failure(exc: httpx.HTTPError | ConnectionError) -> _NativeTerminalEnsureOutcome:
        # WSTunnelTransport raises bare ConnectionError on tunnel close
        # ("tunnel closed before request completed"); without this clause
        # a runner tunnel drop escaped to the catch-all handler and the
        # web client showed an opaque 500 ``internal_error`` instead of
        # the durable ensure-failure turn error below.
        _logger.warning(
            "%s terminal ensure transport failed for session=%s",
            display_name,
            session_id,
            exc_info=exc,
            extra={"session_id": session_id},
        )
        if conv.host_id is not None and isinstance(exc, httpx.TimeoutException):
            raise OmnigentError(
                "The terminal readiness check timed out before your message was sent. "
                "Retry your message.",
                code=ErrorCode.RUNNER_UNAVAILABLE,
            ) from exc
        if conv.host_id is not None and _is_tunnel_loss(exc):
            # A lost tunnel doesn't show the terminal failed to boot; refuse the send
            # so the client keeps the message, instead of consuming it into a failed turn.
            raise OmnigentError(
                "The runner is unreachable. Reconnect the host and retry your message.",
                code=ErrorCode.RUNNER_UNAVAILABLE,
            ) from exc
        return _NativeTerminalEnsureOutcome(
            error=_native_terminal_ensure_transport_error(exc, display_name=display_name),
        )

    try:
        resp = await _post_ensure()
    except (httpx.HTTPError, ConnectionError) as exc:
        if runner_router is None or conv.runner_id is None or not _is_tunnel_loss(exc):
            return _transport_failure(exc)
        _logger.warning(
            "%s terminal ensure lost the runner tunnel for session=%s; waiting up to "
            "%.0fs for runner %s to reconnect",
            display_name,
            session_id,
            _NATIVE_TERMINAL_ENSURE_RECONNECT_GRACE_S,
            conv.runner_id,
            extra={"session_id": session_id},
        )
        if not await runner_router.wait_for_runner(
            conv.runner_id, timeout_s=_NATIVE_TERMINAL_ENSURE_RECONNECT_GRACE_S
        ):
            return _transport_failure(exc)
        _logger.info(
            "Runner %s reconnected; repeating %s terminal ensure for session=%s",
            conv.runner_id,
            display_name,
            session_id,
            extra={"session_id": session_id},
        )
        try:
            resp = await _post_ensure()
        except (httpx.HTTPError, ConnectionError) as retry_exc:
            return _transport_failure(retry_exc)
    if resp.status_code < 400:
        return _NativeTerminalEnsureOutcome(
            error=None,
            policy_notice=_policy_notice_from_ensure_response(resp),
        )
    _logger.warning(
        "%s terminal ensure failed definitively for session=%s status=%s body=%s",
        display_name,
        session_id,
        resp.status_code,
        resp.text[:500],
        extra={"session_id": session_id},
    )
    return _native_terminal_failure_from_runner_response(resp, display_name=display_name)


async def _persist_native_terminal_failure(
    session_id: str,
    conv: Conversation,
    body: SessionEventInput,
    conversation_store: ConversationStore,
    error: ErrorData,
    runner_router: RunnerRouter | None,
    *,
    created_by: str | None,
    failure_context: FailureContext | None = None,
) -> str:
    """
    Persist a consumed user message and terminal-start error.

    Used when a native terminal definitively cannot start. The AP
    server becomes the writer for this failure turn only: it records
    the user's message so the input is consumed, records a sibling
    ``type="error"`` item so refresh/reconnect can render the banner,
    and publishes the same live error/status events clients already
    understand.

    When the failing session is a native sub-agent, the parent's runner
    is also notified via an ``external_session_status: failed`` forward
    (see :func:`_forward_native_subagent_terminal_failure`). The native
    bypass returns HTTP 200 to the parent's runner ``spawn`` call, so
    without this forward the parent's work entry would stay ``running``
    forever — no harness boots, so no Stop hook ever fires the terminal
    edge the normal completion path relies on.

    :param session_id: Session/conversation identifier, e.g.
        ``"conv_abc123"``.
    :param conv: Conversation row for the session.
    :param body: Original user message event.
    :param conversation_store: Store used for the durable append.
    :param error: Error data derived from the runner's ensure response.
    :param runner_router: Router used to resolve the (sub-agent's own)
        runner for the parent-wake forward, or ``None`` in
        in-process / test setups where the global client is used.
    :param created_by: Authenticated posting actor, e.g.
        ``"alice@example.com"``; ``None`` in single-user mode.
    :param failure_context: Normalized cause metadata from the runner's ensure response.
    :returns: Store-assigned id of the consumed user message item.
    """
    if active_retry_dispatch() is not None or active_final_dispatch() is not None:
        from omnigent.server.subagent_retry_admission import RetryDispatchRefused

        raise RetryDispatchRefused("launch_refused")
    turn_id = generate_task_id()
    user_item = _build_new_item(body, turn_id, created_by=created_by)
    persisted_items = await asyncio.to_thread(
        conversation_store.append,
        session_id,
        [user_item],
    )
    await _seed_missing_title_from_user_message(
        conv,
        user_item,
        conversation_store,
    )
    error_persist_result = await _relay_persist_error_once(
        conversation_store,
        session_id,
        NewConversationItem(
            type="error",
            response_id=turn_id,
            data=error,
        ),
    )
    consumed = persisted_items[0]
    _publish_input_consumed(session_id, consumed)
    if error_persist_result == "persisted":
        _publish_error_event(session_id, error)
    _publish_terminal_pending(session_id, False)
    _publish_status(
        session_id,
        "failed",
        ErrorDetail(code=error.code, message=error.message),
        failure_origin="native_terminal_boot_failed",
        failure_context=failure_context,
    )
    # A boot failure on a native sub-agent must wake the parent — mirror
    # the normal terminal-status path (publish + forward), gated on
    # ``kind == "sub_agent"`` so top-level native sessions are unaffected.
    await _forward_native_subagent_terminal_failure(
        session_id,
        conv,
        error,
        runner_router,
    )
    return consumed.id


async def _persist_host_launch_failure_turn(
    session_id: str,
    conv: Conversation,
    body: SessionEventInput,
    conversation_store: ConversationStore,
    host_error: str | None,
    runner_router: RunnerRouter | None,
    *,
    created_by: str | None,
    host_error_code: str,
) -> str:
    """
    Persist a consumed user message and a host-launch failure error.

    Used when a message arrives for a host-bound session whose runner is
    dead and the host deterministically refuses the relaunch. The message
    is the real runner-start attempt, so — exactly like a native terminal
    that can't boot (:func:`_persist_native_terminal_failure`) — the server
    records the user's message (so the input is consumed, not silently
    dropped) and a sibling ``type="error"`` item carrying the host's
    reason, then publishes the same live error/status events the web
    renders as an error banner. The host binding is left intact so a
    later message can relaunch after remediation.

    :param session_id: Session/conversation identifier, e.g.
        ``"conv_abc123"``.
    :param conv: Conversation row for the session.
    :param body: Original user message event.
    :param conversation_store: Store used for the durable append.
    :param host_error: The refusal text to surface. Workspace refusals must
        pass the server-rebuilt message (see
        :func:`~omnigent.host.frames.workspace_missing_message`); harness
        refusals pass the host's own text, which is a deterministic setup
        hint rather than runner output.
    :param runner_router: Router used to resolve a sub-agent's runner for
        the parent-wake forward, or ``None`` in in-process / test setups.
    :param created_by: Authenticated posting actor, e.g.
        ``"alice@example.com"``; ``None`` in single-user mode.
    :param host_error_code: Allowlisted structured host failure category.
    :returns: Store-assigned id of the consumed user message item.
    """
    if host_error_code not in {
        _HARNESS_NOT_CONFIGURED_ERROR_CODE,
        _WORKSPACE_MISSING_ERROR_CODE,
    }:
        raise ValueError(f"unsafe host launch error code: {host_error_code!r}")
    fallback_message = (
        "the agent's harness is not configured on the selected host — "
        f"run `{cli_invocation()} setup`"
        if host_error_code == _HARNESS_NOT_CONFIGURED_ERROR_CODE
        else "The session workspace no longer exists on the selected host."
    )
    error = ErrorData(
        source="execution",
        code=host_error_code,
        message=host_error if host_error else fallback_message,
    )
    turn_id = generate_task_id()
    user_item = _build_new_item(body, turn_id, created_by=created_by)
    persisted_items = await asyncio.to_thread(
        conversation_store.append,
        session_id,
        [user_item],
    )
    await _seed_missing_title_from_user_message(conv, user_item, conversation_store)
    error_persist_result = await _relay_persist_error_once(
        conversation_store,
        session_id,
        NewConversationItem(type="error", response_id=turn_id, data=error),
    )
    consumed = persisted_items[0]
    _publish_input_consumed(session_id, consumed)
    if error_persist_result == "persisted":
        _publish_error_event(session_id, error)
    _publish_terminal_pending(session_id, False)
    _publish_status(
        session_id,
        "failed",
        ErrorDetail(code=error.code, message=error.message),
        failure_origin="host_launch_failed",
    )
    # A host-launched sub-agent that cannot start must wake its parent,
    # the same way a boot failure does — no-ops for top-level sessions.
    await _forward_native_subagent_terminal_failure(session_id, conv, error, runner_router)
    return consumed.id


async def _forward_native_subagent_terminal_failure(
    session_id: str,
    conv: Conversation,
    error: ErrorData,
    runner_router: RunnerRouter | None,
) -> None:
    """
    Wake the parent runner when a native sub-agent fails to boot its terminal.

    Mirrors the terminal-status path's parent-wake (the ``idle`` /
    ``failed`` branch of ``external_session_status`` in
    :func:`post_event`): forward an ``external_session_status: failed``
    edge — carrying the boot error as ``output`` so it lands in the
    parent's inbox — to the sub-agent's own runner, then require the
    forward to land. The runner's ``external_session_status`` handler
    maps ``failed`` to ``mark_subagent_work_terminal(status="failed")``,
    which marks the parent's work entry terminal and wakes the parent.

    No-ops for non-sub-agent sessions and for codex-internal sub-agents
    (tracked inside the same app-server thread tree, with no runner
    inbox entry to forward to — identical to the normal path's
    ``_is_codex_native_subagent`` exclusion).

    :param session_id: Sub-agent session id, e.g. ``"conv_child123"``.
    :param conv: Conversation row for the sub-agent session.
    :param error: Boot error to relay to the parent as the turn result.
    :param runner_router: Router used to resolve the sub-agent's runner,
        or ``None`` (then the global client is used).
    :returns: None.
    :raises OmnigentError: If the parent's runner could not be reached
        or rejected the forwarded failure status — dropping it would
        strand the parent waiting forever.
    """
    if conv.kind != "sub_agent" or _is_codex_native_subagent(conv):
        return
    forward_body: dict[str, Any] = {
        "type": _EXTERNAL_SESSION_STATUS_TYPE,
        # ``output`` is the parent-inbox result text on a failed edge
        # (runner: ``output or "...turn failed"``); pass the real error.
        "data": {"status": "failed", "output": error.message},
    }
    runner_result = await _forward_session_change_to_runner(
        session_id,
        runner_router,
        forward_body,
    )
    _require_external_status_forward(session_id, "failed", runner_result)


def _build_native_terminal_message_event(
    conv: Conversation,
    body: SessionEventInput,
    model_override: str | None = None,
    input_delivery: Mapping[str, object] | None = None,
    agent_revision: str | None = None,
) -> dict[str, Any]:
    """
    Build the runner event that delivers a web message to a native TUI.

    :param conv: Conversation row for the target session.
    :param body: Validated Sessions API message event, e.g.
        ``{"type": "message", "data": {"role": "user",
        "content": [{"type": "input_text", "text": "Hi"}]}}``.
    :param model_override: Routed model to apply for THIS turn, e.g.
        ``"databricks-claude-sonnet-5"``. Carried in-band on the message
        so the claude-native executor applies ``/model`` and injects the
        message under one lock (no separate racing ``model_change``
        event). ``None`` when routing did not pick a model.
    :param input_delivery: Queued input identifiers and original enqueue time.
    :param agent_revision: Effective spec revision used to invalidate runner caches.
    :returns: Harness ``MessageEvent`` body for the runner-local
        native terminal harness, including ``agent_id`` so the runner
        can resolve the harness spec on the first message.
    :raises OmnigentError: If the event is not a user message.
    """
    display_name, model, harness = _native_terminal_runtime(conv)
    data = parse_item_data(body.type, {"type": body.type, **body.data})
    if not isinstance(data, MessageData) or data.role != "user":
        raise OmnigentError(
            f"{display_name} terminal sessions accept only user message events",
            code=ErrorCode.INVALID_INPUT,
        )
    event: dict[str, Any] = {
        "type": "message",
        "role": "user",
        "content": data.content,
        "model": model,
        "harness": harness,
        # The runner resolves the harness from the agent spec keyed by
        # agent_id; the forwarded ``harness`` hint is ignored on the turn
        # path. Without agent_id, the first message of a freshly
        # host-spawned runner (arriving before POST /v1/sessions caches
        # the spec) falls back to the test-only "runner-test-default"
        # harness and is dropped. Match the non-native forward path,
        # which always includes it.
        "agent_id": conv.agent_id,
    }
    if agent_revision is not None:
        event["agent_revision"] = agent_revision
    if body.workflow_run_id is not None:
        event["workflow_run_id"] = body.workflow_run_id
    raw_delivery_mode = body.data.get("delivery_mode")
    if raw_delivery_mode in ("queue", "steer"):
        event["delivery_mode"] = raw_delivery_mode
    if data.auto_retry is not None:
        event["auto_retry"] = data.auto_retry.model_dump(mode="json")
    # The web's stable id for this message rides along so the runner can name
    # it on a turn that fails before the harness receives it; the relay then
    # settles exactly that queued entry (see _settle_undelivered_native_input).
    raw_stable_id = body.data.get("stable_id")
    if isinstance(raw_stable_id, str) and re.fullmatch(r"[0-9a-f]{32}", raw_stable_id):
        event["stable_id"] = raw_stable_id
        if body.data.get("workflow_answer") is True:
            event["workflow_answer"] = True
            event["workflow_answer_digest"] = body.data["workflow_answer_digest"]
    if body.data.get("_input_admission_required") is True:
        event["input_admission_required"] = True
        event["input_id"] = event.get("stable_id") or uuid.uuid4().hex
        event["input_admission_deadline"] = _input_admission_deadline(body.data)
    event.update(input_attributes(input_delivery))
    if body.data.get("_runtime_notice") is True and not body.data.get("peer_message_id"):
        event["runtime_notice"] = True
    # Carry the persisted override in-band like the non-native forwards: a
    # runner whose session cache is cold (fresh process, missed init) must
    # not resolve this turn from the spec and evict the override harness.
    if conv.harness_override is not None and conv.harness_override != "auto":
        event["harness_override"] = conv.harness_override
    # Ride the routed model in-band as ``model_override`` (extra field the
    # harness MessageEvent forwards into ExecutorConfig.model). The
    # claude-native executor applies the ``/model`` switch and the message
    # inject as ONE locked step, so the switch can't race the message.
    if model_override is not None:
        event["model_override"] = model_override
    return event


async def _forward_native_terminal_message(
    runner_client: httpx.AsyncClient,
    session_id: str,
    conv: Conversation,
    body: SessionEventInput,
    file_store: FileStore | None = None,
    artifact_store: ArtifactStore | None = None,
    model_override: str | None = None,
    input_delivery: Mapping[str, object] | None = None,
    agent_revision: str | None = None,
    usage_admission: dict[str, Any] | None = None,
    startup_context: StartupInputContext | None = None,
    native_shell_authorized: bool = False,
    before_forward: Callable[[], Awaitable[None]] | None = None,
    delivery_outcome_out: list[str] | None = None,
) -> bool:
    """
    Forward one Omnigent web-chat message to the native terminal harness.

    The message is intentionally not persisted here. Claude Code
    and Codex record the accepted prompt in their terminal/app-server
    state, and their forwarders later post that terminal-originated
    item back through ``external_conversation_item``.

    :param runner_client: Runner client selected for ``session_id``.
    :param session_id: Session/conversation identifier, e.g.
        ``"conv_abc123"``.
    :param conv: Conversation row for *session_id*.
    :param body: Sessions API message event to inject.
    :param file_store: Optional file metadata store for resolving
        ``file_id`` references in ``input_image`` / ``input_file``
        content blocks.
    :param artifact_store: Optional binary content store for
        fetching file bytes during resolution.
    :param model_override: Routed model to apply for this turn, carried
        in-band on the message so the executor applies ``/model`` and the
        inject under one lock (no separate racing ``model_change``).
        ``None`` when routing did not pick a model.
    :param input_delivery: Queued input identifiers and original enqueue time.
    :param agent_revision: Effective spec revision used to invalidate runner caches.
    :param native_shell_authorized: Owner authorization for this shell delivery.
    :returns: Whether the receiving runner supports pending input claims.
    :raises HTTPException: 502 when the runner or harness rejects
        the injection request.
    """
    display_name, _, harness = await asyncio.to_thread(_native_terminal_runtime, conv)
    event = await asyncio.to_thread(
        _build_native_terminal_message_event,
        conv,
        body,
        model_override=model_override,
        input_delivery=input_delivery,
        agent_revision=agent_revision,
    )
    event["usage_admission"] = usage_admission
    if harness == "claude-native" and isinstance(event.get("pending_id"), str):
        event["pending_input_claim_required"] = True
    event.pop("startup_attempt", None)
    event.pop("startup_required", None)
    if startup_context is not None and startup_context.startup is not None:
        event["startup_required"] = True
        event["startup_attempt"] = startup_context.startup.model_dump()
    log_input_event(
        _logger,
        "native_input_forward_started",
        session_id=session_id,
        attributes=input_attributes(input_delivery),
        harness=harness,
    )
    _logger.info(
        "%s terminal message forward starting: session=%s block_types=%s model_override=%s",
        display_name,
        session_id,
        [block.get("type") for block in event.get("content", []) if isinstance(block, dict)]
        if isinstance(event.get("content"), list)
        else type(event.get("content")).__name__,
        event.get("model_override"),
        extra={"session_id": session_id},
    )
    if (
        file_store is not None
        and artifact_store is not None
        and isinstance(event.get("content"), list)
    ):
        from omnigent.runtime.content_resolver import (
            _resolve_message_content,
        )

        try:
            event["content"] = _resolve_message_content(
                event["content"],
                file_store,
                artifact_store,
                session_id=session_id,
                # The native runner caches filesystem attachments itself.
                defer_filesystem_files=True,
            )
        except (ValueError, KeyError):
            _logger.warning(
                "File reference resolution failed for native session=%s",
                session_id,
                exc_info=True,
                extra={"session_id": session_id},
            )
    forward_options: dict[str, Any] = {}
    if native_shell_authorized:
        from omnigent.harnesses.codex_native.shell_input import CODEX_SHELL_AUTHORIZED_HEADER

        forward_options["headers"] = {CODEX_SHELL_AUTHORIZED_HEADER: "1"}
    try:
        if startup_context is not None:
            startup_context.forward_started = True
        forward_deadline = event.get("input_admission_deadline") or _input_admission_deadline(
            body.data
        )
        confirm = harness == "claude-native" and body.data.get("confirm_delivery") is True
        forward_timeout = max(0.001, forward_deadline - time.time())
        if confirm:
            from omnigent.harnesses.claude_native.bridge import MESSAGE_READINESS_TIMEOUT_S

            forward_timeout = max(forward_timeout, MESSAGE_READINESS_TIMEOUT_S)
        await claim_retry_forward(session_id, event, deadline=forward_deadline)
        forward_timeout += 5.0
        if before_forward is not None:
            await before_forward()
        event_path = (
            f"/v1/sessions/{session_id}/workflow-control"
            if body.workflow_run_id is not None
            else f"/v1/sessions/{session_id}/events"
        )
        # The websocket transport does not apply HTTPX's per-request timeout.
        async with asyncio.timeout(forward_timeout if confirm else None):
            resp = await runner_client.post(
                f"{event_path}?stream=true" if confirm else event_path,
                json=event,
                timeout=forward_timeout,
                **forward_options,
            )
        _logger.info(
            "%s terminal message runner response: session=%s status=%s body=%s",
            display_name,
            session_id,
            resp.status_code,
            resp.text[:500],
            extra={"session_id": session_id},
        )
    except (httpx.HTTPError, ConnectionError, TimeoutError) as exc:
        # WSTunnelTransport raises bare ConnectionError on tunnel close;
        # map it to the same 502 as an httpx transport failure so a
        # runner tunnel drop mid-forward doesn't escape as an opaque 500.
        _logger.warning(
            "%s terminal message forward failed for session=%s",
            display_name,
            session_id,
            exc_info=True,
            extra={"session_id": session_id},
        )
        not_sent = isinstance(
            exc, (TunnelRequestNotSent, httpx.ConnectError, httpx.ConnectTimeout)
        )
        if body.data.get("delivery_mode") == "steer":
            if not_sent:
                raise SteerRefusedError(
                    "runner_offline",
                    f"{display_name} runner is unreachable; steering was not sent.",
                    status_code=409,
                ) from exc
            raise SteerRefusedError(
                "delivery_ambiguous",
                f"{display_name} steering reply was lost; inspect the session before retrying.",
                status_code=502,
            ) from exc
        error_type = NativeForwardRejected if not_sent else _NativeForwardReplyLost
        raise error_type(
            status_code=502,
            detail=f"{display_name} terminal message delivery failed",
        ) from exc
    if resp.status_code >= 400:
        if (steer_err := _parse_steer_refused_response(resp)) is not None:
            raise steer_err
        if startup_context is not None:
            startup_context.forward_rejected = True
        _logger.warning(
            "%s terminal message forward rejected for session=%s status=%s body=%s",
            display_name,
            session_id,
            resp.status_code,
            resp.text,
            extra={"session_id": session_id},
        )
        raise NativeForwardRejected(
            status_code=502,
            detail=f"{display_name} terminal message delivery failed ({resp.status_code})",
        )
    supports_claim = resp.headers.get("X-Omnigent-Pending-Input-Claim") == "1"
    runner_pending_id = event.get("pending_id")
    failure = _extract_claude_native_runner_failure(resp)
    if failure is not None:
        if confirm and (
            failure.uncertain
            or (
                not failure.undelivered
                and isinstance(runner_pending_id, str)
                and pending_inputs.runner_input_is_claimed(session_id, runner_pending_id)
            )
        ):
            raise _NativeDeliveryUncertain(failure.message)
        _logger.warning(
            "%s terminal message forward failed in runner SSE for session=%s: %s",
            display_name,
            session_id,
            failure.message,
            extra={"session_id": session_id},
        )
        failure_type = NativeForwardRejected if failure.undelivered else HTTPException
        raise failure_type(
            status_code=502,
            detail=f"{display_name} terminal message delivery failed: {failure.message}",
        )
    if body.data.get("peer_message_id"):
        with contextlib.suppress(ValueError):
            accepted = resp.json()
            if isinstance(accepted, dict) and accepted.get("status") == "buffered":
                # Keep the durable peer record until the CLI transcript proves
                # acceptance; a process-local buffer can vanish on restart.
                if (
                    supports_claim
                    and event.get("pending_input_claim_required") is True
                    and isinstance(runner_pending_id, str)
                ):
                    # A Claude runner holds this copy and will claim it later;
                    # its heartbeat keeps the queued entry alive until then.
                    pending_inputs.mark_delivery_stage(
                        session_id, runner_pending_id, "forward_accepted"
                    )
                    pending_inputs.enable_runner_lease(session_id, runner_pending_id)
                    raise _NativePeerBuffered(status_code=502, detail="Peer message is buffered")
                raise HTTPException(status_code=502, detail="Peer message is buffered")
    if confirm and not any(
        frame.get("type") == "response.completed" for frame in _native_runner_response_events(resp)
    ):
        if supports_claim and isinstance(runner_pending_id, str):
            pending_inputs.enable_runner_lease(session_id, runner_pending_id)
        raise _NativeDeliveryUncertain("The runner did not confirm delivery.")
    # Native-terminal counterpart to the SDK path's turn_dispatched (same event
    # name so a session reads uniformly across harnesses); the message was
    # injected into the live terminal rather than dispatched as a discrete turn.
    _logger.info(
        "%s terminal message dispatched for session=%s",
        display_name,
        session_id,
        extra=with_input_attributes(
            debug_event(
                "turn_dispatched",
                session_id=session_id,
                agent=conv.agent_id or "",
                harness=harness,
            ),
            input_delivery,
        ),
    )
    outcome = _extract_delivery_outcome(resp)
    if body.data.get("delivery_mode") == "steer" and outcome != "steered":
        raise SteerRefusedError(
            "steer_unconfirmed",
            f"{display_name} runner did not positively confirm mid-turn steering.",
            status_code=502,
        )
    if delivery_outcome_out is not None and outcome is not None:
        delivery_outcome_out.append(outcome)
    return supports_claim


async def _persist_session_event(
    session_id: str,
    body: SessionEventInput,
    conversation_store: ConversationStore,
) -> str:
    """
    Persist a user event without forwarding to a runner.

    Used when the runner isn't online yet but the session has a
    ``host_id`` — the message is stored so the runner's crash-
    recovery block picks it up from history when it connects.

    :param session_id: Session/conversation identifier.
    :param body: The validated event input.
    :param conversation_store: Store for item persistence.
    :param agent_name: Agent name for title seeding.
    :returns: The store-assigned item id.
    """
    import uuid

    if active_retry_dispatch() is not None or active_final_dispatch() is not None:
        from omnigent.server.subagent_retry_admission import RetryDispatchRefused

        raise RetryDispatchRefused("not_forwarded")

    turn_id = f"turn_{uuid.uuid4().hex}"
    item = _build_new_item(body, turn_id)
    persisted_items = await asyncio.to_thread(
        conversation_store.append,
        session_id,
        [item],
    )
    conv = await asyncio.to_thread(
        conversation_store.get_conversation,
        session_id,
    )
    if conv is not None:
        await _seed_missing_title_from_user_message(
            conv,
            item,
            conversation_store,
        )
    item_id = persisted_items[0].id if persisted_items else turn_id
    _publish_external_conversation_item(session_id, persisted_items[0])
    return item_id


# How long routing waits on a stale catalog refresh. The fetch itself retries
# a booting runner for ~30s, and it is only ever awaited to sharpen a routing
# candidate list — a wait that long would make the whole routing hazard path
# stall on a catalog rather than on the router. Bounding the AWAIT (not the
# task) leaves the single-flight running to fill the cache for the next turn.
_ROUTING_CATALOG_WAIT_S = 3.0


async def _refresh_stale_native_model_options(
    session_id: str,
    runner_client: httpx.AsyncClient | None,
) -> None:
    """
    Replace a pre-launch claude catalog with the runner's launch-exact one.

    The cache can hold a catalog resolved from the session's *host* before
    the terminal existed (``_load_model_options_from_host``), whose family
    aliases carry the workspace default rather than this session's routed
    pin. Such an entry is marked in ``_model_options_stale``; serving it to
    turn routing offers a vocabulary the pane does not have. Once a runner
    is bound its ``claude-model-options`` endpoint reports the pinned
    aliases, so await that fetch before reading the cache. Leaves the stale
    entry in place when there is no runner, the fetch fails, or it outruns
    :data:`_ROUTING_CATALOG_WAIT_S` — a stale vocabulary still beats none,
    and beats holding a prompt while the catalog retries a booting runner.

    :param session_id: Session/conversation identifier, e.g. ``"conv_abc"``.
    :param runner_client: HTTP client pointed at the bound runner, or
        ``None`` when no runner is bound.
    """
    if runner_client is None or session_id not in _model_options_stale:
        return
    # This wait was the biggest single term in routing's pre-router latency on
    # a first message, and nothing named it in the logs. Time it, so the ladder
    # above can be sized against a measurement rather than a guess.
    started = time.monotonic()
    inflight = _model_options_inflight.get(session_id)
    if inflight is None:
        endpoint = _MODEL_OPTIONS_ENDPOINT_BY_WRAPPER[_CLAUDE_NATIVE_WRAPPER_LABEL_VALUE]
        inflight = asyncio.create_task(
            _load_model_options(
                runner_client,
                session_id,
                f"/v1/sessions/{session_id}/model-options",
                fallback_path=f"/v1/sessions/{session_id}/{endpoint}",
            )
        )
        _model_options_inflight[session_id] = inflight
        inflight.add_done_callback(
            lambda _t, sid=session_id: _model_options_inflight.pop(sid, None)
        )
    await _await_briefly(inflight)
    _logger.info(
        "smart_routing: session=%s stale catalog refresh waited %.3fs (still_stale=%s)",
        session_id,
        time.monotonic() - started,
        session_id in _model_options_stale,
        extra={"session_id": session_id},
    )


async def _await_briefly(task: asyncio.Task[None]) -> None:
    """
    Wait up to :data:`_ROUTING_CATALOG_WAIT_S` for *task*, then give up on it.

    Shielded, so timing out abandons the wait rather than the fetch: the
    single-flight keeps running and its result lands in the cache for whoever
    reads it next.

    :param task: The in-flight model-options fetch.
    """
    with contextlib.suppress(Exception):
        await asyncio.wait_for(asyncio.shield(task), timeout=_ROUTING_CATALOG_WAIT_S)


async def _native_turn_catalog(
    session_id: str,
    conv: Conversation,
    runner_client: httpx.AsyncClient | None = None,
) -> list[str] | None:
    """
    Return the models a native session's terminal can switch onto.

    A claude-native pane switches by ``/model``, which takes its own picker
    vocabulary and nothing else — while the gateway behind it serves far
    more, including generations the pane cannot name. Routing a turn onto
    one of those would be dropped by the executor, so the picker rows are
    the candidate list for this session.

    :param session_id: Session/conversation identifier, e.g. ``"conv_abc"``.
    :param conv: Conversation row, read for the wrapper label.
    :param runner_client: HTTP client pointed at the bound runner, used to
        replace a stale pre-launch catalog with the launch-exact one.
        ``None`` serves whatever is cached.
    A pi-native pane is the same story: ``setModel`` resolves only its own
    registry's ``provider/id`` spellings (what the extension pushed as
    ``external_model_options``), never the runner's ``databricks-*`` catalog.

    :returns: Model ids, or ``None`` when the session is not a native
        terminal with a known vocabulary (the caller keeps its own
        candidate resolution).
    """
    wrapper = conv.labels.get(_CLAUDE_NATIVE_WRAPPER_LABEL_KEY)
    if wrapper == _PI_NATIVE_WRAPPER_LABEL_VALUE:
        options = _pushed_model_options_cache.get(session_id)
    elif wrapper == _CLAUDE_NATIVE_WRAPPER_LABEL_VALUE:
        await _refresh_stale_native_model_options(session_id, runner_client)
        options = _model_options_cache.get(session_id)
    else:
        return None
    if not options:
        return None
    # ``model`` is optional on a picker row and ``model_dump(exclude_none=True)``
    # drops it, so fall back to the row key the same way the host-side reader
    # does — otherwise the turn silently loses its vocabulary constraint.
    models: list[str] = []
    for option in options:
        if not isinstance(option, dict):
            continue
        raw = option.get("model") or option.get("id")
        if isinstance(raw, str) and raw and raw not in models:
            models.append(raw)
    return models or None


def _routed_turn_model_spelling(
    session_id: str,
    conv: Conversation,
    model: str,
) -> str | None:
    """
    Translate a routed model into the spelling this pane can switch to.

    A mid-turn switch on a Claude Code pane is typed as ``/model``, which
    takes only this session's own picker vocabulary — its picker values,
    its family aliases, its one custom slot. An id outside it is skipped by
    the executor (fail open, the turn runs on the current model), so it
    must be neither pinned on the row nor recorded as applied. Sessions
    that are not claude-native panes, and panes whose vocabulary is not
    known yet (no picker rows cached), keep the routed id: the launch env
    is the only authority and guessing would be its own inaccuracy.

    :param session_id: Session/conversation identifier, e.g. ``"conv_abc"``.
    :param conv: Conversation row, read for the wrapper label.
    :param model: The routed model id, e.g. ``"databricks-claude-opus-4-8"``.
    :returns: The picker-vocabulary spelling to apply (``model`` itself
        when no translation applies), or ``None`` when the pane has no
        spelling for it.
    """
    if conv.labels.get(_CLAUDE_NATIVE_WRAPPER_LABEL_KEY) != _CLAUDE_NATIVE_WRAPPER_LABEL_VALUE:
        return model
    options = _model_options_cache.get(session_id)
    if not options:
        return model
    from omnigent.models.claude_model_vocabulary import (
        claude_model_command_arg,
        model_vocabulary_env,
        picker_command_values,
        picker_value_for_model,
    )

    # Row ids are the pane's picker values, which ``/model`` takes verbatim —
    # the only spelling a managed row of no Claude family has, and exact
    # where a family alias would step onto the newest generation.
    picker_values = picker_command_values(options)
    picked = picker_value_for_model(model, picker_values)
    if picked is not None:
        return picked
    env = model_vocabulary_env(options)
    if not env:
        return model
    spelling = claude_model_command_arg(model, env)
    if spelling is None:
        _logger.warning(
            "smart_routing: routed model %s has no spelling the claude-native pane "
            "for session=%s accepts (vocabulary=%s, picker=%s); leaving the session's "
            "model alone",
            model,
            session_id,
            sorted(env.values()),
            picker_values,
            extra={"session_id": session_id},
        )
    return spelling


def _unapplied_routed_verdict(model: str, verdict: dict[str, Any]) -> dict[str, Any]:
    """
    Record on a verdict that the terminal cannot switch to *model*.

    :param model: The routed model id the pane has no spelling for.
    :param verdict: Router verdict about to be recorded as a chip.
    :returns: The verdict with ``applied`` cleared and the reason noted.
    """
    rationale = verdict.get("rationale")
    note = f"Not applied: this Claude terminal cannot switch to {model}."
    return {
        **verdict,
        "applied": False,
        "rationale": f"{rationale} {note}" if isinstance(rationale, str) and rationale else note,
    }


#: Placeholder model on a decision card for a routing call that never answered.
#: The same spelling the auto-harness path already uses, so the UI renders one
#: "not routed" outcome however routing failed.
_UNAVAILABLE_ROUTED_MODEL = "unavailable"


def _unavailable_routing_card(reason: str) -> tuple[str, dict[str, Any]]:
    """
    Build the declined ``routing_decision`` card for a routing call that failed.

    Routing is never allowed to block work, but a silent fall-through leaves
    the user with a session that quietly ignored the toggle they turned on.
    This is the visible half of failing open: no model is pinned, and the card
    names the reason.

    :param reason: Why nothing was routed, e.g.
        ``"Routing call failed: router returned HTTP 500"``.
    :returns: ``(model, verdict)`` ready for
        :func:`_emit_server_routing_decision`.
    """
    return _UNAVAILABLE_ROUTED_MODEL, {"rationale": reason, "applied": False}


async def _opens_codex_side_chat(conv: Conversation, body: SessionEventInput) -> bool:
    """Whether a message to *conv* is a Codex ``/side`` command, read as the runner reads it."""
    from omnigent.harnesses.codex_native.side_chat import side_chat_question_from_content

    return (
        await _native_pane_harness(conv) == "codex-native"
        and side_chat_question_from_content(body.data.get("content")) is not None
    )


async def _native_pane_harness(
    conv: Conversation,
    *,
    agent_store: AgentStore | None = None,
    agent_cache: AgentCache | None = None,
) -> str | None:
    """The native harness a pane actually runs, past the ``"auto"`` sentinel.

    A forced-auto child keeps ``harness_override="auto"`` until its first
    message routes, but its terminal is already up on one CLI. Routing that
    pane off the sentinel offered every family (the sentinel carries none), so
    the pick could be a model the running CLI cannot speak; its wrapper label
    names the real harness.

    :param conv: Conversation row for the native session.
    :param agent_store: Optional agent store for resolving the bound spec.
    :param agent_cache: Optional cache for loading the bound spec.
    :returns: The canonical native harness, e.g. ``"claude-native"``, or
        ``None`` when it cannot be resolved.
    """
    harness = await _resolve_harness_async(conv, agent_store=agent_store, agent_cache=agent_cache)
    if harness is not None and harness != "auto":
        return harness
    native = await asyncio.to_thread(_native_coding_agent_for_session, conv)
    return native.harness if native is not None else harness


def _pinned_spawn_family(parent: Conversation | None) -> str | None:
    """Return the family a parent's spawns are confined to, if any.

    Only a Smart Routing parent on a PINNED harness confines them — its
    spawns are routed inside its own family. An auto-harness parent hands
    the family choice to the router, and a parent that routes no spawns at
    all confines nothing.

    :param parent: The parent session's row, or ``None`` for a top-level
        create (nothing to stay in family with).
    :returns: ``"claude"`` / ``"gpt"`` / ``"pi"``, or ``None`` when the
        parent's spawns may land in any family.
    """
    if parent is None or not subagent_routing_enabled(parent.subagent_routing_override):
        return None
    if auto_harness_session(parent):
        return None
    return harness_family(_resolve_harness(parent))


def _reject_out_of_family_child(
    parent: Conversation | None,
    child_harness: str | None,
) -> None:
    """Refuse a pinned parent's create of a child in another family.

    The primary defense for the family rule: a pinned codex Smart Routing
    session must not be able to stand up a claude child at all, rather than
    standing one up and having routing decline it afterwards. The child is
    refused here, at the create, where the caller still sees the reason.

    :param parent: The parent session's row, or ``None`` for a top-level
        create.
    :param child_harness: The harness the child would run, e.g.
        ``"claude-native"``. ``None`` (unresolvable) is allowed through —
        nothing proves it is out of family.
    :raises OmnigentError: 400 ``INVALID_INPUT`` when the child's family
        differs from the family the parent's spawns are confined to.
    """
    family = _pinned_spawn_family(parent)
    child_family = harness_family(child_harness)
    if family is None or child_family is None or family == child_family:
        return
    parent_harness = _resolve_harness(parent)
    raise OmnigentError(
        f"A {parent_harness} session with Smart Routing spawns only agents in its own "
        f"model family; {child_harness} is not one. Pick an agent that runs on "
        f"{parent_harness}, or start the session in Smart Routing (auto) harness mode "
        "to let the router choose the family.",
        code=ErrorCode.INVALID_INPUT,
    )


def _out_of_family_spawn_notice(
    conv: Conversation,
    parent: Conversation | None,
    harness: str | None,
) -> str | None:
    """Why a pinned parent's cross-family spawn is not routed, if it is not.

    The fail-safe behind :func:`_reject_out_of_family_child`, which refuses
    the out-of-family child at its create: a pane that exists anyway (a
    legacy row, an unresolvable harness at create time) still must not be
    routed. Cross-family picks belong to sessions whose harness the router
    owns (Smart Routing / auto): a pinned codex session's spawns stay on
    codex, so a child pane running another family's CLI has no candidate the
    parent's family can serve. Same predicate the in-harness spawn gate uses,
    so "auto" means one thing on both spawn paths.

    :param conv: The child session's row.
    :param parent: The parent session's row, or ``None`` for a top-level
        session (nothing to stay in family with).
    :param harness: The child's resolved harness, e.g. ``"claude-native"``.
    :returns: The rationale for the declined decision, or ``None`` when the
        spawn may be routed.
    """
    if parent is None or auto_harness_session(conv, parent):
        return None
    parent_harness = _resolve_harness(parent)
    parent_family = harness_family(parent_harness)
    child_family = harness_family(harness)
    if parent_family is None or child_family is None or parent_family == child_family:
        return None
    return (
        f"Not routed: a {parent_harness} session's spawns stay in its own model "
        f"family, and this sub-agent runs on {harness}."
    )


def _publish_routed_model(session_id: str, model: str) -> None:
    """
    Publish a ``session.model`` SSE for a router-selected model.

    The model dropdown updates from PATCH responses and ``session.model``
    events only, so a routed session shows the launch model until this
    fires. Mirrors the event ``_persist_external_model_change`` publishes
    for harness-observed switches; if the harness-side apply later fails,
    that mirror corrects this value.

    :param session_id: Session/conversation identifier, e.g. ``"conv_abc"``.
    :param model: The model in the spelling this session's picker shows.
        For a switch applied to a running claude-native pane that is the
        pane's own ``/model`` vocabulary — a tier alias such as
        ``"opus"`` (see :func:`_routed_turn_model_spelling`); for a
        session pinned before its harness starts (a routed child) it is
        the catalog id the picker lists, e.g.
        ``"databricks-claude-opus-4-8"``. Either way it must be the value
        the picker can select, since the client sets its selection from it.
    :returns: None.
    """
    event = SessionModelEvent(
        type="session.model",
        conversation_id=session_id,
        model=model,
    )
    session_stream.publish(session_id, event.model_dump(exclude_none=True))


def _runner_reject_detail(response: httpx.Response) -> str:
    """
    Describe a runner's refusal of a forwarded event, for the user-visible error.

    Runner errors carry a flat code/detail pair or a nested error object. A
    proxy or an unhandled path can return any shape, so this falls back to a
    body preview and finally to the bare status code — the caller needs a
    non-empty message either way. Tolerates response fakes that expose only
    ``status_code``, since those stand in for the runner across the tests.

    :param response: The runner's 4xx/5xx response to the forwarded event.
    :returns: A one-line detail, e.g.
        ``"harness_spawn_failed: harness spawn failed (see runner log)"``.
    """
    detail: str | None = None
    code: str | None = None
    payload: object = None
    with contextlib.suppress(ValueError, AttributeError):
        payload = response.json()
    if isinstance(payload, dict):
        raw_detail = payload.get("detail")
        raw_code = payload.get("error")
        if isinstance(raw_code, dict):
            raw_detail = _optional_error_text(raw_code.get("message")) or raw_detail
            raw_code = raw_code.get("code")
        detail = raw_detail.strip() if isinstance(raw_detail, str) and raw_detail.strip() else None
        code = raw_code.strip() if isinstance(raw_code, str) and raw_code.strip() else None
    if detail is None and code is not None:
        return code
    if detail is None:
        body = getattr(response, "text", "") or ""
        return body.strip()[:200] or f"runner returned status {response.status_code}"
    return f"{code}: {detail}" if code else detail


async def _forward_event_to_runner(
    session_id: str,
    conv: Conversation,
    body: SessionEventInput,
    conversation_store: ConversationStore,
    runner_client: httpx.AsyncClient,
    agent_name: str | None = None,
    file_store: FileStore | None = None,
    artifact_store: ArtifactStore | None = None,
    has_mcp_servers: bool = False,
    created_by: str | None = None,
    host_store: HostStore | None = None,
    agent_revision: str | None = None,
    startup_input_id: str | None = None,
    startup_attempt: StartupAttemptRef | None = None,
    startup_required: bool = False,
    usage_admission: dict[str, Any] | None = None,
    startup_context: StartupInputContext | None = None,
    before_forward: Callable[[], Awaitable[None]] | None = None,
    delivery_outcome_out: list[str] | None = None,
) -> str:
    """
    Persist a user event and forward it to the runner.

    The server persists the item to the conversation store
    (invariant I1: persist-before-forward), publishes acknowledgment
    events, then POSTs the event to the runner's
    ``POST /v1/sessions/{id}/events``.

    :param session_id: Session/conversation identifier,
        e.g. ``"conv_abc123"``.
    :param conv: The conversation row for ``session_id``.
    :param body: The validated event input from the client.
    :param conversation_store: Store for item persistence.
    :param runner_client: HTTP client pointed at the runner.
    :param agent_name: Human-readable agent name for the
        ``model`` field on the runner body, e.g. ``"research-agent"``.
    :param file_store: Optional file metadata store for resolving
        ``file_id`` references before forwarding.
    :param artifact_store: Optional binary content store for
        resolving ``file_id`` references before forwarding.
    :param has_mcp_servers: ``True`` when the agent spec declares at
        least one MCP server. Forwarded to the runner as the
        ``has_mcp_servers`` hint so ``proxy_stream`` knows to load
        the agent spec and initialise :class:`ProxyMcpManager` for
        this turn. ``False`` by default (agents without MCP servers).
    :param created_by: Authenticated identity of the posting actor,
        recorded on the persisted item for attribution.
    :param host_store: Host registrations, read only to learn whether this
        session's harness is AI-Gateway-backed (which router may route it).
        ``None`` reads as unknown, which counts as backed.
    :param agent_revision: The agent's effective bundle and selection revision; the
        runner rebuilds the session's spec when it changes.
    :returns: The store-assigned id of the persisted item.
    """
    import uuid

    turn_id = (
        str(usage_admission["admission_id"]) if usage_admission else f"turn_{uuid.uuid4().hex}"
    )
    # A web send is persisted under its client stable id (see _web_send_stable_id).
    item = _build_new_item(body, turn_id, created_by=created_by, adopt_stable_id=True)
    item = item.model_copy(update={"replaces_pending_id": startup_input_id})
    sdk_peer = body.data.get("peer_delivery") is not None
    retry_guard = active_retry_dispatch()
    final_input = active_final_dispatch()
    annotation_lookup = getattr(conversation_store, "annotation_receipt_for_item", None)
    annotation_pending = bool(
        startup_input_id is not None
        and startup_attempt is None
        and annotation_lookup is not None
        and await asyncio.to_thread(annotation_lookup, session_id, startup_input_id) is not None
    )

    async def persist_input() -> list[ConversationItem]:
        nonlocal item
        # A card replay after persistence would create a second transcript item.
        if before_forward is not None:
            await before_forward()
        if annotation_pending:
            assert startup_input_id is not None
            canonical = await asyncio.to_thread(
                conversation_store.get_item, session_id, startup_input_id
            )
            if (
                canonical is None
                or canonical.response_id != PENDING_INPUT_RESPONSE_ID
                or canonical.status != "incomplete"
            ):
                raise HTTPException(409, "Annotation input owner changed")
            persisted_items = [canonical]
        elif startup_attempt is not None or (
            startup_context is not None and startup_context.recovery_id is not None
        ):
            canonical = (
                await asyncio.to_thread(conversation_store.get_item, session_id, startup_input_id)
                if startup_input_id is not None
                else None
            )
            if (
                canonical is None
                or canonical.id != startup_input_id
                or canonical.response_id != PENDING_INPUT_RESPONSE_ID
                or canonical.status != "incomplete"
            ):
                raise HTTPException(409, "Startup input owner changed")
            persisted_items = [canonical]
        elif sdk_peer or retry_guard is not None or final_input is not None:
            # The peer store owns undelivered input. Only an SDK accepted receipt
            # may put it in conversation history, where recovery could replay it.
            persisted_items = [
                ConversationItem(
                    id=retry_guard.input_id
                    if retry_guard
                    else (
                        final_input.input_id
                        if final_input
                        else body.data["peer_delivery"]["attempt_id"]
                    ),
                    type=item.type,
                    response_id=turn_id,
                    data=item.data,
                    status="completed",
                    created_at=now_epoch(),
                )
            ]
        else:
            persisted_items = await asyncio.to_thread(
                conversation_store.append,
                session_id,
                [item],
            )
        if (
            item.stable_id is not None
            and persisted_items[0].deduplicated
            and not _stable_id_reuse_is_exact_retry(persisted_items[0], item)
        ):
            if body.data.get("workflow_answer") is True:
                raise HTTPException(409, "Input identity already names a different delivery")
            # A persisted retry may still need forwarding if the first attempt
            # failed before reaching the runner. A different body under the id
            # (a pre-adoption web bundle resending an edited restored draft) is a
            # new message: give it a store-assigned id so it runs under the item
            # that holds it.
            item = _build_new_item(body, turn_id, created_by=created_by)
            persisted_items = await asyncio.to_thread(
                conversation_store.append,
                session_id,
                [item],
            )
        return persisted_items

    strict_steer = body.data.get("delivery_mode") == "steer"
    persisted_items = (
        await persist_input() if body.workflow_run_id is None and not strict_steer else None
    )
    if not sdk_peer and persisted_items is not None:
        await _seed_missing_title_from_user_message(conv, item, conversation_store)
    # Don't publish status="running" or input.consumed here —
    # wait until after the forward to the runner succeeds.
    # Publishing early causes the REPL to start its streaming
    # timer before the turn actually starts, showing a
    # premature "working" phase.

    # Resolve file_id references (input_image, input_file) to
    # inline base64 data: URIs before forwarding. The runner and
    # harness don't have access to the server's file store — the
    # LLM endpoint needs the actual content, not an internal ID.
    forwarded_data = dict(body.data)
    if (
        file_store is not None
        and artifact_store is not None
        and "content" in forwarded_data
        and isinstance(forwarded_data["content"], list)
    ):
        from omnigent.runtime.content_resolver import (
            _resolve_message_content,
        )

        _unresolved = [
            b for b in forwarded_data["content"] if isinstance(b, dict) and "file_id" in b
        ]
        if _unresolved:
            try:
                forwarded_data["content"] = _resolve_message_content(
                    forwarded_data["content"],
                    file_store,
                    artifact_store,
                    session_id=session_id,
                    # The runner streams by-path files to the agent host.
                    defer_filesystem_files=True,
                )
                _logger.debug(
                    "Resolved %d file_id block(s) for session=%s before forwarding",
                    len(_unresolved),
                    session_id,
                    extra={"session_id": session_id},
                )
            except (ValueError, KeyError):
                _logger.warning(
                    "File reference resolution failed for session=%s "
                    "(unresolved file_id blocks will reach the runner unresolved — "
                    "runner will attempt fallback resolution)",
                    session_id,
                    exc_info=True,
                    extra={"session_id": session_id},
                )

    from omnigent.tools.browser_agent_tools import browser_agent_tools_turn_flag

    # Flatten SessionEventInput {type, data} into the runner's
    # discriminated-union shape {type, ...data_fields}. The runner's
    # POST handler expects the harness event shape, not the
    # session-API wrapper. Include agent_id so the runner can
    # resolve the harness type and spawn environment.
    runner_body: dict[str, Any] = {
        "type": body.type,
        **forwarded_data,
        "usage_admission": usage_admission,
        "agent_id": conv.agent_id,
        # model tags the ResponseObject for REPL rendering.
        # Use the human-readable agent name when available.
        "model": agent_name or conv.agent_id or "",
        # Signal to proxy_stream that it should initialise
        # ProxyMcpManager and fetch MCP tool schemas for this turn.
        # Only included (and only True) when the agent has MCP
        # servers — False/absent saves the runner from a no-op spec
        # load on every turn for agents without MCP servers.
        "has_mcp_servers": has_mcp_servers,
        # Whether a live renderer (e.g. the desktop app's embedded
        # browser) is subscribed to this session's stream right now.
        # The runner drops the ``browser_*`` tool schemas for the turn
        # when this is False — a headless session must not advertise
        # tools that can never be served. Presence heuristic: any stream
        # subscriber counts (the protocol has no renderer-capability
        # registration), so a non-renderer viewer keeps tools advertised
        # — no worse than the pre-hint behavior.
        "browser_renderer_available": session_stream.has_subscribers(session_id),
        **browser_agent_tools_turn_flag(conv.labels),
    }
    runner_body.pop("workflow_run_id", None)
    if body.workflow_run_id is not None:
        runner_body["workflow_run_id"] = body.workflow_run_id
    runner_body.pop("recovered", None)
    if startup_context is not None and startup_context.recovery_id is not None:
        runner_body.update(
            recovered=True,
            input_admission_required=True,
            input_id=startup_context.recovery_id,
            turn_id="recovery_turn_" + uuid.uuid4().hex,
        )
    runner_body.pop("input_generation", None)
    runner_body.pop("_input_admission_required", None)
    runner_body.pop("_runtime_notice", None)
    runner_body.pop("runtime_notice", None)
    requires_pi_input = await _resolve_harness_async(conv) == "pi"

    async def apply_input_identity(input_id: str) -> None:
        if body.data.get("_input_admission_required") is True:
            runner_body["input_admission_required"] = True
            runner_body["input_id"] = input_id
        if requires_pi_input:
            runner_body["input_admission_required"] = True
            runner_body.setdefault("input_id", input_id)
            runner_body.setdefault("turn_id", "turn_" + input_id)
        if conv.parent_conversation_id is not None and not runner_body.get("recovered"):
            runner_body.update(
                turn_id="turn_" + input_id,
                input_id=input_id,
            )
            identity = TurnIdentity.from_data(runner_body)
            await asyncio.to_thread(
                conversation_store.set_labels, session_id, identity.identity_labels()
            )

    if persisted_items is not None:
        await apply_input_identity(persisted_items[0].id)
    runner_body.pop("startup_attempt", None)
    runner_body.pop("startup_required", None)
    if startup_required or startup_attempt is not None:
        runner_body["startup_required"] = True
    if startup_attempt is not None:
        runner_body["startup_attempt"] = startup_attempt.model_dump(mode="json")
    if runner_body["type"] == "message" and runner_body.get("role") == "user":
        archive_states = await runner_archive_states_for_conversation(
            conv,
            conversation_store,
        )
        runner_body["_archive_states"] = [
            state.model_dump(mode="json") for state in archive_states
        ]
    if agent_revision is not None:
        runner_body["agent_revision"] = agent_revision
    caller_user_id = created_by
    if caller_user_id is None and local_single_user_enabled():
        # Attribution drops the single-user identity; it is still the caller.
        caller_user_id = RESERVED_USER_LOCAL
    if caller_user_id is not None:
        runner_body["caller_user_id"] = caller_user_id
    # Persist the turn-initiating actor so /policies/evaluate and MCP
    # tools/call can read it back on any server replica.  Skip system-driven
    # forwards (sub-agent results, parent-wake carry created_by=None) — they
    # must not stomp the in-flight turn's actor.
    # Known gap: a queued message from user B can overwrite this label while
    # user A's turn is still executing tool calls on a shared session.  The
    # runner's _active_turns guard prevents two turns from running on the same
    # session concurrently, but the label is written at server-forward time
    # (before the runner queues the message), not at runner-turn-start time.
    # For the common case (sequential users or single-user sessions) this is
    # correct; strictly concurrent shared-session use is an accepted gap.
    if created_by is not None:
        await asyncio.to_thread(
            conversation_store.set_labels,
            session_id,
            {_TURN_ACTOR_LABEL: created_by},
        )
    # Forward request-supplied client-side tool schemas so non-native
    # harnesses can emit (and tunnel) the caller's tools — the runner
    # merges these into the harness tool list (_merge_request_client_tools).
    # Without this the runner only ever sees the spec's builtin/MCP tools
    # and the model can't invoke client-side Read/Write/Glob/etc.
    if body.tools:
        runner_body["tools"] = body.tools
    # Per-event override wins; fall back to the persisted column so a
    # UI / REPL PATCH applies even when the client doesn't repeat
    # model_override on every event. ``is not None`` over ``or`` per
    # the no-invented-defaults rule.
    effective_runner_override = (
        body.model_override if body.model_override is not None else conv.model_override
    )
    # ── Auto-harness resolution ───────────────────────────────────────
    # When the session was created with harness_override="auto", the real
    # harness + model are determined here on the first message where user
    # text is available.  After resolution the sentinel is replaced with
    # the concrete harness so subsequent turns behave normally.
    # Tracks whether this block ran the router this turn, so the message
    # routing block below doesn't re-route the same message (which would
    # double the judge call, emit two cards, and risk a mismatched pick).
    _auto_resolved_this_turn = False
    # Auto-harness verdict captured for card emission AFTER the runner forward
    # and input.consumed (so the live SSE stream delivers the user bubble
    # before the routing card, matching the message routing path).
    _auto_card_model: str | None = None
    _auto_card_verdict: dict[str, Any] | None = None
    # Set when the auto-harness routing call itself failed. The card still
    # says so, but the route-once label is left unclaimed — the same rule the
    # turn, native-pane and child-spawn paths follow, so one outage at create
    # cannot be the reason this session never routes again.
    _auto_route_failed = False
    # The resolved harness, read back at card-emission time below.
    _auto_harness: str | None = None
    if conv.harness_override == "auto" and body.type == "message":
        from omnigent.server.smart_routing import (
            _AUTO_ROUTING_HARNESSES,
            route_session_harness,
        )

        _auto_text = _extract_user_text_for_routing(body)
        if _auto_text:
            _auto_resolved_this_turn = True
            # The router may land this session on any auto-routing harness, so
            # every one of them must be gateway-backed for the workspace router
            # to serve the pick; otherwise the built-in judge does.
            _auto_backed = _gateway_backed(
                await _session_routing_host(conv, host_store), _AUTO_ROUTING_HARNESSES
            )
            # For a forced-auto child, route against the parent's catalog (full
            # spawnable-worker map) rather than the child's leaf "self" catalog.
            _auto_harness, _auto_model, _auto_verdict, _auto_error = await route_session_harness(
                _auto_text,
                session_id=session_id,
                catalog_session_id=conv.parent_conversation_id,
                runner_client=runner_client,
                gateway_backed=_auto_backed,
                allow_static_fallback=_auto_backed,
            )
            try:
                # Always clear the "auto" sentinel even when routing
                # returned no harness (unavailable/failed) so the branch
                # doesn't re-run on every subsequent turn.
                _conv_updates: dict[str, Any] = (
                    {"harness_override": _auto_harness}
                    if _auto_harness is not None
                    else {"_unset_harness_override": True}
                )
                if _auto_model is not None and effective_runner_override is None:
                    _conv_updates["model_override"] = _auto_model
                    effective_runner_override = _auto_model
                _updated = await asyncio.to_thread(
                    conversation_store.update_conversation,
                    session_id,
                    **_conv_updates,
                )
                if _updated is not None:
                    conv = _updated
            except (OSError, ValueError):
                _logger.warning(
                    "auto-harness: failed to persist resolved harness for session=%s",
                    session_id,
                    exc_info=True,
                    extra={"session_id": session_id},
                )
            # Defer card emission until after input.consumed (see below).
            if _auto_model is not None and _auto_verdict is not None:
                _auto_card_model = _auto_model
                _auto_card_verdict = _auto_verdict
            elif _auto_error is not None:
                # Routing failed — surface why auto-harness fell back to defaults.
                _auto_card_model, _auto_card_verdict = _unavailable_routing_card(_auto_error)
                _auto_route_failed = True
    # ── Server-side intelligent routing ──────────────────────────────
    # When the session toggle is ON and no model has been chosen yet,
    # call the judge LLM on the FIRST message to pick the model for
    # the entire session.  The verdict is persisted as model_override
    # on the conversation so subsequent turns reuse it without another
    # judge call.
    # Route if: this session's own toggle is on (top-level), OR this is a
    # sub-agent and its parent's subagent-routing switch is on — the same switch
    # the native-subagent hook and the child-create path gate on, so one visible
    # knob governs every spawn.
    _parent_routing_on = False
    _parent_conv: Conversation | None = None
    if conv.parent_conversation_id is not None:
        _parent_conv = await asyncio.to_thread(
            conversation_store.get_conversation, conv.parent_conversation_id
        )
        _parent_routing_on = _parent_conv is not None and subagent_routing_enabled(
            _parent_conv.subagent_routing_override
        )
    _routing_enabled = (
        conv.cost_control_mode_override == "on" and conv.parent_conversation_id is None
    ) or _parent_routing_on
    _routed_model: str | None = None
    _routed_harness: str | None = None
    _verdict: dict[str, Any] | None = None
    # Set when the pick has no spelling this session can be switched to, so
    # nothing was pinned and the chip must say so.
    _turn_unapplied = False
    # Set when the routing call itself failed — on either branch below. The
    # chip then carries the "unavailable" placeholder rather than a model,
    # nothing is pinned, and the route-once label is left unclaimed.
    _route_failed = False
    # The model the orchestrator's ``sys_session_send`` asked for, captured
    # before routing overwrites it: when the router picks something else the
    # attempt is recorded on the decision instead of silently vanishing.
    _attempted_override = effective_runner_override
    # A child that already carries a routing decision is done: its harness and
    # model were chosen on its first message and must not move again. Without
    # this the child clause below (which deliberately routes past an
    # orchestrator-supplied model) matched on EVERY message, so a follow-up
    # re-ran the judge and re-persisted ``harness_override`` — a mid-session
    # harness flip, contradicting the create-time-only contract the
    # ``harness_override`` forward below documents. The top-level arm's own
    # once-only gate is ``effective_runner_override is None``; the decision
    # label is the child's equivalent, because a child's model_override can be
    # set by ``sys_session_send`` without anything having routed.
    _child_routed_before = conv.parent_conversation_id is not None and bool(
        conv.labels.get(ROUTING_DECISION_LABEL_KEY)
    )
    # For child sessions, route even when the orchestrator specified a model via
    # sys_session_send (effective_runner_override is already set). Smart routing
    # always wins over the LLM's own model choice when the parent toggle is on.
    _should_route = (
        _routing_enabled
        and body.type == "message"
        # The auto-harness block above already routed this turn (harness +
        # model) — don't re-run the router for the same message.
        and not _auto_resolved_this_turn
        and not _child_routed_before
        and (effective_runner_override is None or conv.parent_conversation_id is not None)
    )
    if _should_route:
        _user_text = _extract_user_text_for_routing(body)
        if _user_text:
            if _parent_routing_on:
                # Child sessions: use route_session_harness to pick both harness
                # and model, overriding whatever the orchestrator specified in
                # sys_session_send.
                from omnigent.server.smart_routing import (
                    AUTO_NATIVE_ROUTING_HARNESSES,
                    route_session_harness,
                )

                # Confine the pick to the harness this CHILD runs. A child that
                # reaches here has one: either its sub-agent spec declares it
                # (a named worker like polly's ``pi``) or the spawn pinned it —
                # an unpinned child of a Smart Routing parent carries the
                # "auto" sentinel and was resolved by the auto block above.
                # Read off the PARENT before, which offered a pi worker the
                # brain's claude family and a claude worker the codex family;
                # under an auto parent it dropped the restriction entirely, so
                # a pi child could be handed a codex verdict it then ran pi on.
                _child_harness = await _resolve_harness_async(conv)
                _child_pinned = _child_harness is not None and _child_harness != "auto"
                _child_family = harness_family(_child_harness) if _child_pinned else None
                # A single-harness candidate set is the honest offer for a
                # pinned child: the family filter alone still admits the other
                # harnesses in that family (a ``codex-native`` child would be
                # offered SDK ``codex``), and it cannot narrow a harness whose
                # family is unknown at all.
                _child_candidates = (_child_harness,) if _child_pinned else None
                # Which harnesses the pick may land on decides whose gateway
                # backing must hold: a cross-harness child can go either way, a
                # pinned one only where it already runs.
                _child_gateway_harnesses = (
                    (_child_harness or "",) if _child_pinned else AUTO_NATIVE_ROUTING_HARNESSES
                )
                _child_host = await _session_routing_host(conv, host_store)
                if _child_host is None and _parent_conv is not None:
                    _child_host = await _session_routing_host(_parent_conv, host_store)
                _child_backed = _gateway_backed(_child_host, _child_gateway_harnesses)
                # Route against the PARENT's catalog: it enumerates the
                # spawnable workers (claude_code/codex/pi) with full model
                # lists, whereas this child's own leaf catalog is "self"-only
                # and would force the static fallback (a smaller/different set).
                _routed_harness, _routed_model, _verdict, _route_err = await route_session_harness(
                    _user_text,
                    session_id=session_id,
                    catalog_session_id=conv.parent_conversation_id,
                    runner_client=runner_client,
                    allowed_family=_child_family,
                    harness_candidates=_child_candidates,
                    gateway_backed=_child_backed,
                    allow_static_fallback=_child_backed,
                )
                if _routed_model is not None:
                    effective_runner_override = _routed_model
                try:
                    _child_updates: dict[str, Any] = {}
                    if _routed_model is not None:
                        _child_updates["model_override"] = _routed_model
                    if _routed_harness is not None:
                        _child_updates["harness_override"] = _routed_harness
                    if _child_updates:
                        await asyncio.to_thread(
                            conversation_store.update_conversation,
                            session_id,
                            **_child_updates,
                        )
                        if _routed_model is not None:
                            # The child's picker lists catalog ids and its
                            # harness starts on this pin, so the catalog id
                            # is the spelling to publish.
                            _publish_routed_model(session_id, _routed_model)
                except (OSError, ValueError):
                    _logger.warning(
                        "smart_routing: failed to persist harness/model for child session=%s",
                        session_id,
                        exc_info=True,
                        extra={"session_id": session_id},
                    )
                if _routed_model is None and _route_err is not None:
                    # ``route_session_harness`` already fails open, so the spawn
                    # runs on whatever the orchestrator asked for — but the
                    # reason was unpacked and dropped, leaving no card and no
                    # way to tell an outage from a router with no opinion. Say
                    # it, on the same placeholder the other paths use. Set last
                    # so nothing above can pin or publish the placeholder.
                    _routed_model, _verdict = _unavailable_routing_card(_route_err)
                    _route_failed = True
            else:
                # Top-level sessions: model-only routing (harness already fixed by spec).
                from omnigent.server.smart_routing import route_turn_or_decline

                _harness = await _resolve_harness_async(conv)
                # A turn cannot change harness, so only this session's own
                # family has to be gateway-backed for the workspace router.
                _turn_backed = _gateway_backed(
                    await _session_routing_host(conv, host_store), (_harness or "",)
                )
                # ``_or_decline``: a routing outage returns an error string
                # rather than raising. Raised here it became a 500 on the
                # events POST, so a router that was merely down cost the user
                # a message that had already been persisted.
                _routed_model, _verdict, _turn_route_err = await route_turn_or_decline(
                    _harness,
                    _user_text,
                    session_id=session_id,
                    runner_client=runner_client,
                    catalog=await _native_turn_catalog(session_id, conv, runner_client),
                    gateway_backed=_turn_backed,
                    allow_static_fallback=_turn_backed,
                )
                if _turn_route_err is not None:
                    # Not routed, and visibly so — the turn runs on the
                    # session's own model with the reason on its card.
                    _routed_model, _verdict = _unavailable_routing_card(_turn_route_err)
                    _route_failed = True
                if _routed_model is not None and not _route_failed:
                    # Whether the session can actually be switched onto the
                    # pick decides everything downstream: an unapplicable
                    # model must not be pinned (the pin disables routing for
                    # every later turn) nor reported as this turn's model.
                    _turn_spelling = _routed_turn_model_spelling(session_id, conv, _routed_model)
                    if _turn_spelling is None:
                        _turn_unapplied = True
                    else:
                        effective_runner_override = _routed_model
                        # Persist as the session's model_override so all
                        # subsequent turns use this model automatically.
                        try:
                            await asyncio.to_thread(
                                conversation_store.update_conversation,
                                session_id,
                                model_override=_routed_model,
                            )
                            _publish_routed_model(session_id, _turn_spelling)
                        except (OSError, ValueError):
                            _logger.warning(
                                "smart_routing: failed to persist model_override "
                                "for session=%s; turn still uses routed model",
                                session_id,
                                exc_info=True,
                                extra={"session_id": session_id},
                            )
    # ────────────────────────────────────────────────────────────────
    if effective_runner_override is not None:
        runner_body["model_override"] = effective_runner_override
    # Forward the persisted create-time effort on every downward event, like
    # model_override above. Safe and idempotent: the runner reads the body as a
    # raw dict (extra keys ignored) and the value never changes after create.
    if conv.reasoning_effort is not None:
        runner_body["reasoning"] = {"effort": conv.reasoning_effort}
    elif (_routed_harness or await _resolve_harness_async(conv)) == "pi":
        runner_body["reasoning"] = None
    # Per-session brain-harness override — create-time only, so no
    # per-event value exists; the persisted column is the source.
    # _routed_harness is non-None when the child routing path resolved one
    # this turn (conv is not refreshed, so we use the in-flight value).
    _effective_harness = _routed_harness or conv.harness_override
    if _effective_harness is not None and _effective_harness != "auto":
        runner_body["harness_override"] = _effective_harness

    if persisted_items is None and not strict_steer:
        from omnigent.server.session_journal import require_current_workflow_run

        await require_current_workflow_run(conversation_store, session_id, body.workflow_run_id)
        persisted_items = await persist_input()
        if not sdk_peer:
            await _seed_missing_title_from_user_message(conv, item, conversation_store)
        await apply_input_identity(persisted_items[0].id)
    # A cold runner replaces this stored, unresolved input with the resolved body by ID.
    if not sdk_peer and persisted_items is not None:
        runner_body["persisted_item_id"] = persisted_items[0].id

    # The runner's sessions-native POST returns 202 immediately
    # and starts the turn as a background task. No streaming
    # response to drain — events flow through GET /stream.
    taken_notes = (
        shell_notes.take(session_id)
        if shell_notes.SHELL_NOTE_HARNESSES
        and shell_notes.eligible(body.type, body.data, conv.labels)
        and await _resolve_harness_async(conv) in shell_notes.SHELL_NOTE_HARNESSES
        else None
    )
    if taken_notes is not None:
        runner_body["content"] = shell_notes.prepend(runner_body["content"], taken_notes.prefix)
    shell_forwarded = False
    try:
        if startup_context is not None:
            startup_context.forward_started = True
        if runner_body.get("input_admission_required") is True:
            runner_body["input_admission_deadline"] = (
                startup_context.recovery_deadline
                if startup_context is not None and startup_context.recovery_id is not None
                else _input_admission_deadline(body.data)
            )
        forward_deadline = runner_body.get(
            "input_admission_deadline"
        ) or _input_admission_deadline(body.data)
        await claim_retry_forward(session_id, runner_body, deadline=forward_deadline)
        _forward_resp = await runner_client.post(
            f"/v1/sessions/{session_id}/workflow-control"
            if body.workflow_run_id is not None
            else f"/v1/sessions/{session_id}/events",
            json=runner_body,
            timeout=httpx.Timeout(
                max(0.001, forward_deadline - time.time()) + 5.0,
                connect=_RUNNER_FORWARD_TIMEOUT.connect,
                write=_RUNNER_FORWARD_TIMEOUT.write,
                pool=_RUNNER_FORWARD_TIMEOUT.pool,
            ),
        )
        # httpx only raises on transport errors, so a rejection (e.g. a 400 on a
        # malformed body, or a 501 from a runner with no process manager) would
        # otherwise read as a started turn: input.consumed would tell the client
        # the runner has the message and the session would sit "running" until
        # something else moved it. The turn's own failures do NOT come back here
        # — the runner accepts with 202 and reports them over the relay — so
        # this only catches "the runner never took the message". Checked on the
        # status rather than via ``raise_for_status`` so the runner-client fakes
        # that only expose ``status_code`` behave as they do in production.
        if _forward_resp.status_code >= 400:
            if (steer_err := _parse_steer_refused_response(_forward_resp)) is not None:
                raise steer_err
            if retry_guard is not None:
                from omnigent.server.subagent_retry_admission import RetryDispatchRefused

                raise RetryDispatchRefused("runner_refused")
            if startup_context is not None:
                startup_context.forward_rejected = True
            if sdk_peer or startup_attempt is not None:
                raise HTTPException(status_code=502, detail="SDK peer forward has no receipt")
            if strict_steer and persisted_items is None:
                _reject_detail = _runner_reject_detail(_forward_resp)
                raise OmnigentError(
                    f"Runner rejected strict steer: {_reject_detail}",
                    code=ErrorCode.RUNNER_UNAVAILABLE,
                )
            # The live runner took nothing, so ``idle`` would read as a finished
            # turn that never ran. Persist the reason: the status edge is
            # SSE-only and would vanish on reload. Not strictly terminal — the
            # item stays persisted, so a later reconnect can still replay it as
            # a recovery turn.
            _reject_detail = _runner_reject_detail(_forward_resp)
            _logger.warning(
                "Runner rejected forwarded event for session=%s status=%s detail=%s",
                session_id,
                _forward_resp.status_code,
                _reject_detail,
                extra=debug_event(
                    "turn_dispatch_rejected",
                    session_id=session_id,
                    status=_forward_resp.status_code,
                    detail=_reject_detail,
                ),
            )
            if strict_steer and persisted_items is None:
                raise OmnigentError(
                    f"Runner rejected the steering message: {_reject_detail}",
                    code=ErrorCode.RUNNER_UNAVAILABLE,
                )
            _reject_error = ErrorDetail(code="runner_rejected_event", message=_reject_detail)
            # Persist before publishing: a client that reloads on the ``failed``
            # edge must not race a snapshot that has no ``last_task_error`` yet.
            # The item id lets a client whose 503 was lost match the refusal to
            # its own send instead of to any message the snapshot holds.
            await _persist_session_status_error_labels(
                session_id,
                _reject_error,
                conversation_store,
                owner_runner_id=conv.runner_id,
                item_id=persisted_items[0].id if persisted_items is not None else None,
            )
            _publish_status(
                session_id,
                "failed",
                _reject_error,
                failure_origin="runner_rejected_event",
            )
            raise OmnigentError(
                f"Runner rejected the message: {_reject_detail}",
                code=ErrorCode.RUNNER_UNAVAILABLE,
            )
        shell_forwarded = True
        _outcome = _extract_delivery_outcome(_forward_resp)
        if strict_steer and not sdk_peer and _outcome != "steered":
            raise SteerRefusedError(
                "steer_unconfirmed",
                "Runner did not positively confirm mid-turn steering.",
                status_code=502,
            )
        if delivery_outcome_out is not None and _outcome is not None:
            delivery_outcome_out.append(_outcome)
        if strict_steer and persisted_items is None:
            persisted_items = await persist_input()
            if not sdk_peer:
                await _seed_missing_title_from_user_message(conv, item, conversation_store)
            await apply_input_identity(persisted_items[0].id)
        if persisted_items is None:
            raise RuntimeError("persisted_items missing after runner acceptance")
        launched_model_seq = _next_launched_model_seq(session_id)
        # Publish input.consumed AFTER the forward succeeds —
        # the runner has the message and will start the turn.
        if annotation_pending:
            persisted_items = await asyncio.to_thread(
                conversation_store.append,
                session_id,
                [item.model_copy(update={"annotation_delivery_confirmed": True})],
            )
        if (
            not sdk_peer
            and retry_guard is None
            and final_input is None
            and startup_attempt is None
            and not (startup_context is not None and startup_context.recovery_id is not None)
        ):
            _publish_input_consumed(session_id, persisted_items[0])
        _logger.info(
            "turn dispatched to runner for session=%s",
            session_id,
            extra=debug_event(
                "turn_dispatched",
                session_id=session_id,
                agent=agent_name or conv.agent_id or "",
                harness=_effective_harness or "",
            ),
        )
        # Emit the routing_decision chip AFTER input.consumed so the
        # live SSE stream delivers the user bubble before the chip —
        # matching the store order (user message was persisted first).
        # Auto-harness card (success or failure) emitted here for the same
        # ordering reason; it was resolved earlier in the turn.
        if _auto_card_model is not None and _auto_card_verdict is not None:
            _auto_decision_id = await _emit_server_routing_decision(
                session_id,
                conversation_store,
                _auto_card_model,
                _auto_card_verdict,
                scope="session",
                harness=_auto_harness,
            )
            if not _auto_route_failed:
                # A failed call is NOT this session's routing decision: the
                # label is the route-once gate, so claiming it would make one
                # create-time outage the reason nothing routes this session
                # again. The card still shows what happened.
                await _stamp_routing_decision_label(
                    session_id, conversation_store, _auto_decision_id
                )
            if conv.parent_conversation_id is not None:
                await _emit_server_routing_decision(
                    conv.parent_conversation_id,
                    conversation_store,
                    _auto_card_model,
                    _auto_card_verdict,
                    agent=agent_name or "",
                    scope="session",
                    harness=_auto_harness,
                    decision_id=_auto_decision_id,
                )
        if _routed_model is not None and _verdict is not None:
            _decision_scope = "child_session" if _parent_routing_on else "turn"
            if _turn_unapplied:
                _verdict = _unapplied_routed_verdict(_routed_model, _verdict)
            # The router wins over the orchestrator's own pick; the attempt is
            # recorded so the UI can show what it overrode. Compared on the bare
            # arm, so another spelling of the same model (a spawn's
            # ``system.ai.glm-5-2`` against the router's ``databricks-glm-5-2``)
            # is not reported as an override.
            from omnigent.server.smart_routing import _bare_id as _bare_model_id

            _overridden = (
                _attempted_override
                if _attempted_override is not None
                and not _route_failed
                and _bare_model_id(_attempted_override) != _bare_model_id(_routed_model)
                else None
            )
            _decision_harness = _routed_harness or await _resolve_harness_async(conv)
            _decision_id = await _emit_server_routing_decision(
                session_id,
                conversation_store,
                _routed_model,
                _verdict,
                scope=_decision_scope,
                harness=_decision_harness,
                attempted_override=_overridden,
            )
            if not _route_failed:
                # A failed call is NOT this session's routing decision: the
                # label is the route-once gate, so stamping it would make one
                # outage the reason the session never routes again. The card
                # still shows what happened.
                await _stamp_routing_decision_label(session_id, conversation_store, _decision_id)
            # Mirror the routing decision into the parent session so the
            # orchestrator's transcript also shows which model was chosen
            # for this sub-agent — the decision is otherwise only visible
            # on the child session screen.
            if _parent_routing_on and conv.parent_conversation_id is not None:
                await _emit_server_routing_decision(
                    conv.parent_conversation_id,
                    conversation_store,
                    _routed_model,
                    _verdict,
                    agent=agent_name or "",
                    scope=_decision_scope,
                    harness=_decision_harness,
                    decision_id=_decision_id,
                    attempted_override=_overridden,
                )
    except (httpx.HTTPError, ConnectionError) as exc:
        if (
            sdk_peer
            or startup_attempt is not None
            or (startup_context is not None and startup_context.recovery_id is not None)
        ):
            raise HTTPException(status_code=502, detail="SDK peer forward has no receipt") from exc
        if strict_steer and persisted_items is None:
            raise SteerRefusedError(
                "delivery_ambiguous",
                "Steering delivery outcome could not be confirmed due to a transport error; "
                "inspect the target session before retrying.",
                status_code=502,
            ) from exc
        # Transport failure — the runner never answered. The message is already
        # persisted (invariant I1), and a trailing user item is what
        # ``create_session`` replays as a recovery turn when the runner
        # reconnects, so this really is a queued message rather than a failure.
        # Keep publishing ``idle`` so the composer is released for a retry.
        _logger.exception(
            "Forward to runner failed for session=%s",
            session_id,
            extra={"session_id": session_id},
        )
        _publish_status(session_id, "idle")
        raise OmnigentError(
            "Runner is unreachable; message was persisted but could not be delivered. "
            "The runner may be restarting — retry or spawn a new session.",
            code=ErrorCode.RUNNER_UNAVAILABLE,
        ) from exc

    finally:
        if not shell_forwarded and taken_notes is not None:
            shell_notes.restore(session_id, taken_notes)
        elif taken_notes is not None:
            shell_notes.release(session_id, taken_notes)

    if shell_forwarded:
        _schedule_sdk_launched_model_record(
            session_id,
            conv,
            effective_runner_override,
            conversation_store,
            seq=launched_model_seq,
        )

    return persisted_items[0].id


_LAUNCHED_MODEL_DISPATCH_SEQ: WorkspaceScopedCache[str, int] = WorkspaceScopedCache()
_LAUNCHED_MODEL_LOCKS: WorkspaceScopedCache[str, asyncio.Lock] = WorkspaceScopedCache()
_LAUNCHED_MODEL_TASKS: WorkspaceScopedSet[asyncio.Task[None]] = WorkspaceScopedSet()


def _next_launched_model_seq(session_id: str) -> int:
    """Reserve the next monotonic dispatch sequence for *session_id*."""
    seq = _LAUNCHED_MODEL_DISPATCH_SEQ.get(session_id, 0) + 1
    _LAUNCHED_MODEL_DISPATCH_SEQ[session_id] = seq
    return seq


def _schedule_sdk_launched_model_record(
    session_id: str,
    conv: Conversation,
    model_override: str | None,
    conversation_store: ConversationStore,
    *,
    seq: int | None = None,
) -> asyncio.Task[None] | None:
    """Record the dispatched SDK/ACP launched model off the delivery ack path.

    Runs in a retained background task fenced by per-session monotonic dispatch
    order and lock so a slow or failing label write never delays or fails
    ``input.consumed``, and an older delayed write cannot overwrite a newer
    dispatch's record.
    """
    effective_seq = _next_launched_model_seq(session_id) if seq is None else seq
    dispatched_model = (
        model_override.strip()
        if isinstance(model_override, str) and model_override.strip()
        else None
    )

    async def _write() -> None:
        lock = _LAUNCHED_MODEL_LOCKS.setdefault(session_id, asyncio.Lock())
        try:
            async with lock:
                if _LAUNCHED_MODEL_DISPATCH_SEQ.get(session_id) != effective_seq:
                    return
                if await asyncio.to_thread(_is_native_terminal_session, conv):
                    return
                if _LAUNCHED_MODEL_DISPATCH_SEQ.get(session_id) != effective_seq:
                    return
                from omnigent.server.model_resolution import LAUNCHED_MODEL_LABEL
                from omnigent.server.schemas import SessionLaunchedModelEvent

                live_conv = (
                    await asyncio.to_thread(conversation_store.get_conversation, session_id)
                    if callable(getattr(conversation_store, "get_conversation", None))
                    else None
                )
                if _LAUNCHED_MODEL_DISPATCH_SEQ.get(session_id) != effective_seq:
                    return
                live_labels = live_conv.labels if live_conv is not None else conv.labels
                current_launched = live_labels.get(LAUNCHED_MODEL_LABEL)
                changed = False
                if dispatched_model is not None and current_launched != dispatched_model:
                    set_labels = getattr(conversation_store, "set_labels", None)
                    if callable(set_labels):
                        await asyncio.to_thread(
                            set_labels, session_id, {LAUNCHED_MODEL_LABEL: dispatched_model}
                        )
                        if _LAUNCHED_MODEL_DISPATCH_SEQ.get(session_id) == effective_seq:
                            conv.labels[LAUNCHED_MODEL_LABEL] = dispatched_model
                        changed = True
                elif dispatched_model is None and LAUNCHED_MODEL_LABEL in live_labels:
                    delete_label = getattr(conversation_store, "delete_label", None)
                    if callable(delete_label):
                        await asyncio.to_thread(delete_label, session_id, LAUNCHED_MODEL_LABEL)
                        if _LAUNCHED_MODEL_DISPATCH_SEQ.get(session_id) == effective_seq:
                            conv.labels.pop(LAUNCHED_MODEL_LABEL, None)
                        changed = True
                if changed and _LAUNCHED_MODEL_DISPATCH_SEQ.get(session_id) == effective_seq:
                    session_stream.publish(
                        session_id,
                        SessionLaunchedModelEvent(
                            type="session.launched_model",
                            conversation_id=session_id,
                            launched=dispatched_model,
                        ).model_dump(),
                    )
        except Exception:  # noqa: BLE001
            _logger.warning(
                "launched_model: failed to persist launched model for session=%s",
                session_id,
                exc_info=True,
                extra={"session_id": session_id},
            )
        finally:
            if not lock.locked() and _LAUNCHED_MODEL_LOCKS.get(session_id) is lock:
                _LAUNCHED_MODEL_LOCKS.pop(session_id, None)

    task = asyncio.create_task(_write(), name=f"launched-model-{session_id}-{effective_seq}")
    _LAUNCHED_MODEL_TASKS.add(task)
    task.add_done_callback(_LAUNCHED_MODEL_TASKS.discard)
    return task


async def _stamp_routing_decision_label(
    session_id: str,
    conversation_store: ConversationStore,
    decision_id: str | None,
) -> None:
    """Record the decision behind a session's pinned model as a label.

    The child-sessions API reads it to render which decision produced a
    sub-agent's routed model, without a new conversation column.

    :param session_id: Session/conversation identifier.
    :param conversation_store: Store exposing ``set_labels``.
    :param decision_id: Decision identity, or ``None`` to skip.
    """
    if decision_id is None:
        return
    try:
        await asyncio.to_thread(
            conversation_store.set_labels,
            session_id,
            {ROUTING_DECISION_LABEL_KEY: decision_id},
        )
    except (OSError, ValueError):
        _logger.warning(
            "smart_routing: failed to label routing decision for session=%s",
            session_id,
            exc_info=True,
            extra={"session_id": session_id},
        )


async def _record_create_route_prompt(
    conv: Conversation,
    conversation_store: ConversationStore,
    prompt: str | None,
) -> Conversation:
    """Record which prompt a create-time route scored, as a fingerprint.

    Read by the in-harness first-prompt hook: the same prompt submitted again
    reuses the create's decision instead of paying a second router call for it
    (:func:`omnigent.runner.turn_routing.create_route_covers_prompt`).

    Best-effort — a label that cannot be written costs the session one extra
    routing call, not its turn.

    :param conv: The created conversation row.
    :param conversation_store: Store exposing ``set_labels``.
    :param prompt: The routed prompt, e.g. the create's
        ``smart_routing_message``. Blank records nothing.
    :returns: The refreshed row, or *conv* when nothing was recorded.
    """
    from omnigent.runner.subagent_routing import CREATE_ROUTE_PROMPT_LABEL_KEY
    from omnigent.runner.turn_routing import create_route_prompt_fingerprint

    fingerprint = create_route_prompt_fingerprint(prompt or "")
    if not fingerprint:
        return conv
    try:
        await asyncio.to_thread(
            conversation_store.set_labels,
            conv.id,
            {CREATE_ROUTE_PROMPT_LABEL_KEY: fingerprint},
        )
    except (OSError, ValueError):
        _logger.warning(
            "smart_routing: failed to record the create-time prompt for session=%s",
            conv.id,
            exc_info=True,
            extra={"session_id": conv.id},
        )
        return conv
    conv.labels[CREATE_ROUTE_PROMPT_LABEL_KEY] = fingerprint
    return conv


# Sessions with a message dispatch still awaiting its runner (cold boot). The
# session list reports them as running so a booting session spins instead of
# reading idle until the runner accepts the message. Process-local and
# best-effort: with several replicas only the one handling the POST knows.
_dispatch_in_flight: WorkspaceScopedCache[str, int] = WorkspaceScopedCache()


# Sessions whose work a slash command (e.g. claude-sdk ``/clear``) is moving
# into another session; messages to them are refused until the move ends.
# Process-local like ``_dispatch_in_flight``.
_session_moves_in_flight: WorkspaceScopedCache[str, int] = WorkspaceScopedCache()


@contextlib.contextmanager
def _count_in_flight(
    counts: WorkspaceScopedCache[str, int], conversation_id: str
) -> Iterator[None]:
    """Count *conversation_id* in *counts* until the block exits."""
    counts[conversation_id] = counts.get(conversation_id, 0) + 1
    try:
        yield
    finally:
        remaining = counts.get(conversation_id, 1) - 1
        if remaining > 0:
            counts[conversation_id] = remaining
        else:
            counts.pop(conversation_id, None)


def _mark_dispatch_in_flight(conversation_id: str) -> contextlib.AbstractContextManager[None]:
    """
    Count a message as in flight for *conversation_id* until the block exits.

    :param conversation_id: Session/conversation identifier.
    """
    return _count_in_flight(_dispatch_in_flight, conversation_id)


def _mark_session_moving(conversation_id: str) -> contextlib.AbstractContextManager[None]:
    """
    Hold *conversation_id* as moving to another session until the block exits.

    :param conversation_id: Session/conversation identifier.
    """
    return _count_in_flight(_session_moves_in_flight, conversation_id)


def _session_is_moving(conversation_id: str) -> bool:
    """Whether a slash command is moving *conversation_id*'s work elsewhere."""
    return _session_moves_in_flight.get(conversation_id, 0) > 0


def _session_is_starting(conversation_id: str) -> bool:
    """
    Whether a session has a message waiting on a runner that has not taken it.

    :param conversation_id: Session/conversation identifier.
    :returns: ``True`` while a dispatch is in flight or a native message is
        parked in :mod:`omnigent.runtime.pending_inputs`.
    """
    return _dispatch_in_flight.get(conversation_id, 0) > 0 or pending_inputs.has_pending(
        conversation_id, include_claimed=False
    )


def _list_status_with_starting(
    status: Literal["idle", "running", "failed"],
    conversation_id: str,
) -> Literal["idle", "running", "failed"]:
    """
    Promote an idle session with a message still waiting on its runner to running.

    :param status: Rolled-up list status for the session.
    :param conversation_id: Session/conversation identifier.
    :returns: ``"running"`` for a booting session, else *status* unchanged.
    """
    if status == "idle" and _session_is_starting(conversation_id):
        return "running"
    return status


async def _dispatch_session_event_to_runner(*args: Any, **kwargs: Any) -> Any:
    """Call-time proxy so a facade patch of this symbol is honored here."""
    from omnigent.server.routes import sessions as _facade

    session_id = kwargs.get("session_id", args[0] if args else None)
    if not isinstance(session_id, str):
        return await _facade._dispatch_session_event_to_runner(*args, **kwargs)
    with _mark_dispatch_in_flight(session_id):
        return await _facade._dispatch_session_event_to_runner(*args, **kwargs)


def _codex_side_chat_thread_id(conv: Conversation) -> str | None:
    """Return the parent app-server thread that runs a Codex child's turns, if forwardable."""
    from omnigent.server.routes._sessions.common import (
        _CODEX_NATIVE_SUBAGENT_THREAD_ID_LABEL_KEY,
    )

    if not _is_codex_native_subagent(conv) or not conv.parent_conversation_id:
        return None
    return (conv.labels or {}).get(_CODEX_NATIVE_SUBAGENT_THREAD_ID_LABEL_KEY) or None


async def _forward_codex_side_chat_turn(
    conv: Conversation,
    body: SessionEventInput,
    runner_client: httpx.AsyncClient,
    *,
    before_forward: Callable[[], Awaitable[None]] | None = None,
) -> _SessionEventDispatchResult | None:
    """
    Forward a Codex ``/side`` child's user turn to the PARENT runner.

    A side-chat child (``kind == "sub_agent"`` + ``_is_codex_native_subagent``) has
    no Codex process of its own: its thread lives in the parent's app-server. Forward
    the message to the parent runner's ``/events`` tagged with the child Codex thread
    id (``codex_side_thread_id``) so the runner drives it via ``turn/start`` on that
    thread. Not persisted AP-side: the transcript forwarder mirrors the child thread's
    echo, staying the single writer (same invariant as the native message bypass).

    :param conv: The side-chat child conversation row.
    :param body: The user message event.
    :param runner_client: The child's runner client (== the parent's runner).
    :returns: A no-persist dispatch result, or ``None`` to fall through when the
        child lacks a parent id or a Codex thread-id label.
    """
    from omnigent.harnesses.claude_native.bridge import url_component
    from omnigent.harnesses.codex_native.side_chat import EFFORT_RESET_LABEL
    from omnigent.server.routes._sessions.common import (
        _CODEX_NATIVE_SUBAGENT_THREAD_ID_LABEL_KEY,
    )

    parent_id = conv.parent_conversation_id
    child_thread_id = (conv.labels or {}).get(_CODEX_NATIVE_SUBAGENT_THREAD_ID_LABEL_KEY)
    if not parent_id or not child_thread_id:
        return None
    if body.workflow_run_id is not None:
        raise HTTPException(409, "Workflow controls are unavailable in Codex side chats.")
    side_delivery_mode = body.data.get("delivery_mode")
    if side_delivery_mode == "steer":
        raise SteerRefusedError(
            "harness_unsupported",
            "Codex side-child turns do not support mid-turn steering; use delivery='queue'.",
        )
    if before_forward is not None:
        await before_forward()
    resp = await runner_client.post(
        f"/v1/sessions/{url_component(parent_id)}/events",
        json={
            "type": "message",
            "content": body.data.get("content"),
            "codex_side_thread_id": child_thread_id,
            **({"delivery_mode": "queue"} if side_delivery_mode == "queue" else {}),
            **({"model_override": conv.model_override} if conv.model_override is not None else {}),
            **(
                {"reasoning_effort": conv.reasoning_effort}
                if conv.reasoning_effort is not None
                or conv.labels.get(EFFORT_RESET_LABEL) == "true"
                else {}
            ),
        },
    )
    if resp.status_code >= 400:
        if (steer_err := _parse_steer_refused_response(resp)) is not None:
            raise steer_err
        raise _codex_side_chat_runner_error(resp)
    return _SessionEventDispatchResult(
        item_id=None,
        pending_id=None,
        delivery_outcome=_extract_delivery_outcome(resp),
    )


def _codex_side_chat_runner_error(resp: httpx.Response) -> OmnigentError:
    """
    Translate a parent runner's refusal of a side-chat turn into a structured error.

    :param resp: Non-2xx response from the parent runner's ``/events``.
    :returns: An :class:`OmnigentError` carrying the runner's detail message.
    """
    detail: str | None = None
    try:
        payload = resp.json()
        if isinstance(payload, dict) and isinstance(payload.get("detail"), str):
            detail = payload["detail"]
    except ValueError:
        pass
    if resp.status_code == 404:
        code = ErrorCode.NOT_FOUND
    elif resp.status_code == 409:
        code = ErrorCode.CONFLICT
        detail = detail or "Codex rejected this message."
        if "multi-agent v2" in detail:
            detail = f"This Codex sub-agent cannot take direct input ({detail})."
    else:
        code = ErrorCode.RUNNER_UNAVAILABLE
    return OmnigentError(
        detail or "The Codex side chat could not accept this message right now.",
        code=code,
    )


async def _dispatch_session_event_to_runner_impl(
    session_id: str,
    conv: Conversation,
    body: SessionEventInput,
    conversation_store: ConversationStore,
    runner_client: httpx.AsyncClient,
    *,
    agent_name: str | None,
    file_store: FileStore | None,
    artifact_store: ArtifactStore | None,
    has_mcp_servers: bool = False,
    created_by: str | None = None,
    native_shell_authorized: bool = False,
    runner_router: RunnerRouter | None = None,
    native_terminal_ready: bool = False,
    host_store: HostStore | None = None,
    host_registry: HostRegistry | None = None,
    background_titles_enabled: bool = True,
    agent_revision: str | None = None,
    startup_input: StartupInputContext | None = None,
    before_forward: Callable[[], Awaitable[None]] | None = None,
) -> _SessionEventDispatchResult:
    """
    Forward an item-event to the runner with harness-aware dispatch.

    Callers stay harness-agnostic — the claude-native message bypass
    is encapsulated here. Two dispatch outcomes:

    * **transcript-forwarded native + ``type == "message"``**: web-chat user
      messages on these sessions must NOT be persisted by the AP
      server. The Omnigent would otherwise persist an AP-side copy AND
      let the transcript forwarder mirror the same message back
      (with its own store-assigned item id), so every web-typed
      prompt would land as two items in the chat panel. We forward
      to the bound runner so the native harness types the
      message into tmux; the transcript forwarder becomes the
      single writer for the conversation history. Returns a result
      with ``item_id=None`` (no AP-side persisted item) and a
      ``pending_id`` for the optimistic-bubble index entry.

    * **All other cases**: persist the item AP-side (invariant I1:
      persist-before-forward) and forward via the harness's
      ``/events`` scaffold. Returns the persisted item id and
      ``pending_id=None``.

    The single-writer invariant is the entire reason the bypass
    exists; do NOT collapse the two branches into a single forward
    that always persists. Doing so on a native session causes
    duplicate items in the chat panel as soon as the transcript
    forwarder mirrors the same prompt back.

    The pending-input entry recorded on the native path bridges the
    transcript round-trip: until the forwarder mirrors the message
    back, it lives nowhere durable, so a client that navigates away /
    rebinds would lose the optimistic bubble. The entry is replayed
    into the snapshot and drained when the message persists (see
    :mod:`omnigent.runtime.pending_inputs`). It is rolled back if the
    forward fails, so a never-delivered message leaves no ghost.

    :param session_id: Session/conversation identifier.
    :param conv: Conversation row for *session_id*.
    :param body: Validated event from the client.
    :param conversation_store: Used by the non-native path to
        persist the item.
    :param runner_client: The session's runner client, already
        resolved by the caller via :func:`_get_runner_client`.
    :param agent_name: Human-readable agent name for the
        ``model`` field on non-native forwards.
    :param file_store: Optional file metadata store for resolving
        ``file_id`` references before forwarding.
    :param artifact_store: Optional binary store for the same.
    :param has_mcp_servers: ``True`` when the agent spec declares at
        least one MCP server. Forwarded to the runner as the
        ``has_mcp_servers`` hint. ``False`` by default.
    :param created_by: Authenticated identity of the posting actor,
        e.g. ``"alice@example.com"``. On the non-native path it is
        recorded directly on the persisted item. On the claude-native
        bypass the transcript forwarder is the single writer, so
        ``created_by`` is stored in the ``pending_inputs`` entry via
        :func:`omnigent.runtime.pending_inputs.record` and applied
        to the item when the forwarder mirrors it back (see
        :func:`_persist_external_conversation_item`).
    :param native_shell_authorized: Owner authorization for this shell delivery.
    :param runner_router: Router used to resolve the runner for the
        native-terminal parent-wake forward when a sub-agent fails to
        boot (see :func:`_persist_native_terminal_failure`). ``None``
        in in-process / test setups where the global client is used.
    :param native_terminal_ready: A current initialization response already
        proved the terminal and forwarder ready, so the immediate duplicate
        ensure can be skipped.
    :param host_store: Host registrations, read only to learn whether this
        session's harness is AI-Gateway-backed (which router may route it).
        ``None`` reads as unknown, which counts as backed — the same posture
        an older host row gets.
    :param agent_revision: The agent's effective bundle and selection revision, stamped on
        both native and non-native forwards to invalidate runner caches.
    :returns: A :class:`_SessionEventDispatchResult` carrying the
        persisted item id (non-native) or the pending-input id
        (claude-native message bypass).
    """
    from omnigent.server.host_load_queue import require_start_allowed
    from omnigent.server.session_journal import require_current_workflow_run

    require_start_allowed(conv)
    if runner_router is not None:
        await asyncio.to_thread(runner_router.require_runtime_support, conv)
    await require_current_workflow_run(conversation_store, session_id, body.workflow_run_id)
    usage_admission = None
    if body.type == "message":
        # G1 usage cutover gate: refuse while the session's domain (or any
        # domain of its host, while the harness is undecided) is held, and
        # otherwise write the admission before the input leaves the server.
        from omnigent.server.routes.usage import _resolve_session_harness
        from omnigent.server.usage_cutover import admit_turn

        storage_location = getattr(conversation_store, "storage_location", None)
        if isinstance(storage_location, str) and conv.host_id:
            owner = created_by
            if (
                host_registry is not None
                and (connection := host_registry.get(conv.host_id)) is not None
            ):
                owner = connection.owner
            usage_id = await asyncio.to_thread(
                admit_turn,
                storage_location,
                conv,
                source="web",
                resolve_harness=_resolve_session_harness,
                owner_id=owner,
            )
            from omnigent.usage_export.cutover import UsageCutoverStore

            if usage_id is not None:
                usage_admission = await asyncio.to_thread(
                    UsageCutoverStore(storage_location).admission_snapshot,
                    owner or "local",
                    usage_id,
                )
    if body.type == "message":
        disconnect_outcome.note_user_turn(conv.id)
    if body.type == "message":
        raw_delivery_mode = body.data.get("delivery_mode")
        if raw_delivery_mode is not None and raw_delivery_mode not in ("queue", "steer"):
            raise OmnigentError(
                "delivery_mode must be 'queue' or 'steer'",
                code=ErrorCode.INVALID_INPUT,
            )
        if raw_delivery_mode == "steer" and _has_blocking_pending_elicitation(conv, session_id):
            raise SteerRefusedError(
                "awaiting_approval",
                "Session is waiting on an approval or prompt and cannot be steered.",
            )
    if body.type == "message" and _codex_side_chat_thread_id(conv) is not None:
        # Codex /side follow-up: drive the child on its own Codex thread via the
        # parent's runner/bridge; do not persist AP-side (the forwarder mirrors
        # the child thread echo, staying the single writer).
        side_result = await _forward_codex_side_chat_turn(
            conv, body, runner_client, before_forward=before_forward
        )
        if side_result is not None:
            return side_result
    if body.type == "message" and await asyncio.to_thread(_is_native_terminal_session, conv):
        # Validate before touching the runner. The ensure probe is only
        # for syntactically valid user messages; assistant/system-shaped
        # inputs should still fail locally without creating terminals.
        await asyncio.to_thread(_build_native_terminal_message_event, conv, body)
        ensure_outcome = (
            _NativeTerminalEnsureOutcome(error=None)
            if native_terminal_ready
            else await _ensure_native_terminal_ready(
                runner_client,
                session_id,
                conv,
                runner_router=runner_router,
            )
        )
        if ensure_outcome.error is not None:
            if body.data.get("delivery_mode") == "steer":
                raise SteerRefusedError(
                    "not_ready",
                    f"Cannot steer: native terminal is not ready ({ensure_outcome.error}).",
                )
            if startup_input is not None:
                raise OmnigentError(str(ensure_outcome.error), code=ErrorCode.RUNNER_UNAVAILABLE)
            item_id = await _persist_native_terminal_failure(
                session_id,
                conv,
                body,
                conversation_store,
                ensure_outcome.error,
                runner_router,
                created_by=created_by,
                failure_context=ensure_outcome.failure_context,
            )
            return _SessionEventDispatchResult(item_id=item_id, pending_id=None, forwarded=False)
        if ensure_outcome.policy_notice is not None:
            # Terminal is up but policy enforcement is off (fail-open). Post
            # a durable, non-fatal banner; the user message still forwards.
            await _persist_native_policy_notice(
                session_id,
                conversation_store,
                ensure_outcome.policy_notice,
            )
        # Record the optimistic bubble before forwarding so it's known
        # server-side immediately (replayed into the snapshot). Roll it
        # back on any failure/cancellation so a message the TUI never
        # received doesn't replay as a ghost.
        content = body.data.get("content")
        raw_stable_id = body.data.get("stable_id")
        web_stable_id = (
            raw_stable_id
            if isinstance(raw_stable_id, str) and re.fullmatch(r"[0-9a-f]{32}", raw_stable_id)
            else None
        )
        # A codex /side command never reaches the main thread — the executor
        # forks it into a side chat — so the transcript forwarder never mirrors
        # it back and this bubble would sit in the parent chat forever.
        opens_side_chat = await _opens_codex_side_chat(conv, body)
        # An older host forwards `/side` to Codex as a plain prompt (no fork), so
        # the web side chat opens and hangs and the question lands on the main
        # thread. Refuse here — before the forward — with a clear reason instead.
        if (
            opens_side_chat
            and conv.host_id is not None
            and host_registry is not None
            and not host_registry.host_supports_codex_side_chat(conv.host_id)
        ):
            raise OmnigentError(
                "This session's host is too old to open a Codex side chat. Update "
                "omnigent on the host (>= 0.15.0) and reconnect it, then try again.",
                code=ErrorCode.INVALID_INPUT,
            )
        # A Claude /btw answers in a TUI overlay that never enters the transcript, so nothing
        # mirrors it back to drain an entry (the web clears its own bubble). With an attachment
        # pasted ahead of the text it is an ordinary prompt, so only text-only content counts.
        native_harness = await _native_pane_harness(conv)
        claude_native = native_harness == "claude-native"
        is_btw = (
            claude_native
            and isinstance(content, list)
            and all(
                isinstance(block, dict) and block.get("type") == "input_text" for block in content
            )
            and bool(re.match(r"\s*/btw(\s|$)", _extract_user_text_for_routing(body)))
        )
        queues_message = (
            isinstance(content, list) and bool(content) and not opens_side_chat and not is_btw
        )
        # Serialize re-admission with transcript matching and lease settlement.
        # A settled stable id must never gain another right to paste.
        admission_lock = (
            _native_mirror_lock(session_id)
            if claude_native and queues_message and web_stable_id is not None
            else contextlib.nullcontext()
        )
        async with admission_lock:
            if queues_message and web_stable_id is not None:
                repeated_pending_id = pending_inputs.pending_id_for_stable_id(
                    session_id, web_stable_id
                )
                if claude_native and repeated_pending_id is None:
                    uncertain_id = _runner_input_error_id(
                        session_id,
                        pending_inputs.make_pending_id(session_id, web_stable_id),
                        None,
                        True,
                    )
                    settled = await asyncio.to_thread(
                        conversation_store.get_item, session_id, uncertain_id
                    )
                    if (
                        settled is not None
                        and isinstance(settled.data, ErrorData)
                        and (settled.data.code == "native_input_delivery_uncertain")
                    ):
                        return _SessionEventDispatchResult(
                            item_id=settled.id,
                            pending_id=None,
                            forwarded=body.data.get("workflow_answer") is not True,
                        )
                if repeated_pending_id is not None:
                    # Keep one native send for this pending id. A workflow
                    # replay needs the receiver's durable admission, which is
                    # checked before this dispatch path.
                    _logger.info(
                        "Native message %s is already queued for session=%s; not forwarding again",
                        repeated_pending_id,
                        session_id,
                        extra={"session_id": session_id},
                    )
                    log_input_event(
                        _logger,
                        "native_input_retry_deduplicated",
                        session_id=session_id,
                        attributes=pending_inputs.delivery_attributes_for(
                            session_id, repeated_pending_id
                        ),
                    )
                    return _SessionEventDispatchResult(
                        item_id=None,
                        pending_id=repeated_pending_id,
                        forwarded=body.data.get("workflow_answer") is not True,
                    )
            if startup_input is not None and not await startup_input.claim(
                conversation_store, session_id, wait_for_receipt=queues_message
            ):
                return _SessionEventDispatchResult(item_id=None, pending_id=None, forwarded=False)
            pending_id: str | None = (
                pending_inputs.record(
                    session_id,
                    content,
                    created_by=created_by,
                    stable_id=web_stable_id,
                    native_harness=native_harness,
                    runtime_notice=body.data.get("_runtime_notice") is True,
                    notice_item=body.data.get("runtime_notice") is True,
                    background_titles_enabled=background_titles_enabled,
                    admission_id=usage_admission["admission_id"] if usage_admission else None,
                    auto_retry=(
                        guard.metadata if (guard := active_retry_dispatch()) is not None else None
                    ),
                    peer_message_id=(
                        peer_message_id
                        if isinstance(peer_message_id := body.data.get("peer_message_id"), str)
                        else None
                    ),
                )
                if queues_message
                else None
            )
        input_delivery = (
            pending_inputs.delivery_attributes_for(session_id, pending_id)
            if pending_id is not None
            else {}
        )
        if pending_id is not None:
            log_input_event(
                _logger, "native_input_enqueued", session_id=session_id, attributes=input_delivery
            )
        # ── Server-side routing for native terminal sessions ────────
        # Same logic as the SDK path in _forward_event_to_runner: if
        # the toggle is on and no model_override is set, call the
        # judge and persist the chosen model on the conversation row.
        # The native CLI reads model_override from the session. A child
        # routes off its parent's subagent-routing switch.
        _native_parent_routing_on = False
        _native_parent_conv: Conversation | None = None
        if conv.parent_conversation_id is not None:
            _native_parent_conv = await asyncio.to_thread(
                conversation_store.get_conversation, conv.parent_conversation_id
            )
            _native_parent_routing_on = (
                _native_parent_conv is not None
                and subagent_routing_enabled(_native_parent_conv.subagent_routing_override)
            )
        _native_routing_enabled = (
            conv.cost_control_mode_override == "on" and conv.parent_conversation_id is None
        ) or _native_parent_routing_on
        _native_routed_model: str | None = None
        _native_verdict: dict[str, Any] | None = None
        # Set when nothing was routed — the call failed, or the family rule
        # below refused a cross-family spawn. The chip then carries the
        # "unavailable" placeholder, nothing is pinned or switched, and the
        # route-once label is left unclaimed.
        _native_route_failed = False
        _native_scope = "child_session" if _native_parent_routing_on else "turn"
        # The routed pick in the spelling this pane accepts, or ``None`` when
        # it has none. Gates the pin AND the in-band switch below: a model the
        # pane cannot take must not become ``model_override``, which would
        # disable routing for every later turn and misattribute usage.
        _native_applied_model: str | None = None
        if _native_routing_enabled and (
            conv.model_override is None or conv.parent_conversation_id is not None
        ):
            from omnigent.server.smart_routing import route_turn_or_decline

            _harness = await _native_pane_harness(conv)
            _user_text = _extract_user_text_for_routing(body)
            # Cross-family spawns belong to auto-harness sessions: a pinned
            # session's children stay in its family (the rule the in-harness
            # spawn gate applies via ``candidate_models(cross_harness=False)``).
            # This pane already runs another family's CLI, so the parent's
            # family has no candidate for it and nothing is routed.
            _native_out_of_family = await asyncio.to_thread(
                _out_of_family_spawn_notice,
                conv,
                _native_parent_conv,
                _harness,
            )
            if _user_text and _native_out_of_family is not None:
                _native_routed_model, _native_verdict = _unavailable_routing_card(
                    _native_out_of_family
                )
                _native_route_failed = True
            elif _user_text:
                _native_runner_client = await _get_runner_client(session_id, runner_router)
                # This pane's own family decides which router can serve it: off
                # the gateway the built-in judge routes off the pane's picker
                # vocabulary, which is the only reachable candidate set anyway.
                _native_backed = _gateway_backed(
                    await _session_routing_host(conv, host_store), (_harness or "",)
                )
                # ``_or_decline``: a routing outage must not 500 the message
                # POST. The pane keeps its own model and the card says why.
                (
                    _native_routed_model,
                    _native_verdict,
                    _native_route_err,
                ) = await route_turn_or_decline(
                    _harness,
                    _user_text,
                    session_id=session_id,
                    runner_client=_native_runner_client,
                    catalog=await _native_turn_catalog(session_id, conv, _native_runner_client),
                    gateway_backed=_native_backed,
                    allow_static_fallback=_native_backed,
                )
                if _native_route_err is not None:
                    _native_routed_model, _native_verdict = _unavailable_routing_card(
                        _native_route_err
                    )
                    _native_route_failed = True
                if _native_routed_model is not None and not _native_route_failed:
                    # A pane that already took a routed turn can only be moved
                    # by ``/model``, so the pick must be in its vocabulary —
                    # true of every top-level turn (the pane is up before
                    # routing runs) and of a child from its second spawn on.
                    # On a pane's first routed turn the launch env carries the
                    # id, so no spelling exists to require.
                    _native_pane_routed_before = ROUTING_DECISION_LABEL_KEY in conv.labels
                    _native_applied_model = (
                        _routed_turn_model_spelling(session_id, conv, _native_routed_model)
                        if _native_scope == "turn" or _native_pane_routed_before
                        else _native_routed_model
                    )
                if _native_applied_model is not None:
                    try:
                        await asyncio.to_thread(
                            conversation_store.update_conversation,
                            session_id,
                            model_override=_native_routed_model,
                        )
                        _publish_routed_model(session_id, _native_applied_model)
                    except (OSError, ValueError):
                        _logger.warning(
                            "smart_routing: persist failed for native session=%s",
                            session_id,
                            exc_info=True,
                            extra={"session_id": session_id},
                        )
        # ────────────────────────────────────────────────────────────
        # Forward the message, carrying any routed model in-band. The
        # executor applies ``/model`` and injects the message as ONE step
        # under its pane lock, so the switch can't race the message inject
        # on the tmux pane (the earlier separate ``model_change`` POST did,
        # dropping the first message). model_override alone is applied only
        # at spawn, so the in-band switch is what makes routing take on an
        # already-running pane.
        note_enabled = bool(shell_notes.SHELL_NOTE_HARNESSES) and (
            await _native_pane_harness(conv) in shell_notes.SHELL_NOTE_HARNESSES
        )
        taken_notes = (
            shell_notes.take(session_id)
            if queues_message
            and note_enabled
            and shell_notes.eligible(body.type, body.data, conv.labels)
            else None
        )
        forwarded = False
        native_receipt_pending = False
        try:
            # Native initialization or model routing may outlast the run shown by the UI.
            await require_current_workflow_run(
                conversation_store, session_id, body.workflow_run_id
            )
            if taken_notes is not None and (
                pending_id is None
                or not pending_inputs.set_injected_prefix(
                    session_id, pending_id, taken_notes.prefix
                )
            ):
                shell_notes.restore(session_id, taken_notes)
                taken_notes = None
            forward_body = body
            if taken_notes is not None:
                assert isinstance(content, list)
                forward_body = body.model_copy(
                    update={
                        "data": {
                            **body.data,
                            "content": shell_notes.prepend(content, taken_notes.prefix),
                        }
                    }
                )
            if pending_id is not None:
                pending_inputs.mark_delivery_stage(session_id, pending_id, "forward_requested")
            native_delivery_outcomes: list[str] = []
            supports_claim = await _forward_native_terminal_message(
                runner_client,
                session_id,
                conv,
                forward_body,
                file_store=file_store,
                artifact_store=artifact_store,
                # The executor speaks the pane's own vocabulary, so it takes the
                # routed id; ``None`` when the pane has no spelling for it.
                model_override=(
                    _native_routed_model if _native_applied_model is not None else None
                ),
                input_delivery=input_delivery,
                agent_revision=agent_revision,
                usage_admission=usage_admission,
                startup_context=startup_input,
                native_shell_authorized=native_shell_authorized,
                before_forward=before_forward,
                delivery_outcome_out=native_delivery_outcomes,
            )
            forwarded = True
            if pending_id is not None:
                pending_inputs.mark_delivery_stage(session_id, pending_id, "forward_accepted")
                if claude_native and supports_claim:
                    pending_inputs.enable_runner_lease(session_id, pending_id)
                    # The runner answers before it claims or pastes, and a failure
                    # or mirror may remove the entry before the caller reads it.
                    native_receipt_pending = bool(body.data.get("peer_message_id"))
            log_input_event(
                _logger,
                "native_input_forward_finished",
                session_id=session_id,
                attributes=input_attributes(input_delivery),
                outcome="forward_accepted",
            )
        except BaseException as exc:
            claimed = pending_id is not None and pending_inputs.runner_input_is_claimed(
                session_id, pending_id
            )
            lost_confirmation = isinstance(exc, _NativeForwardReplyLost) and (
                body.data.get("confirm_delivery") is True and claude_native
            )
            # The runner's claim proves receipt even if its forward reply was lost.
            forwarded = (
                forwarded
                or claimed
                or lost_confirmation
                or isinstance(exc, (_NativeDeliveryUncertain, _NativePeerBuffered))
            )
            log_input_event(
                _logger,
                "native_input_forward_finished",
                session_id=session_id,
                attributes=input_attributes(input_delivery),
                outcome="cancelled" if isinstance(exc, asyncio.CancelledError) else "error",
                exception_type=type(exc).__name__,
            )
            if lost_confirmation:
                raise _NativeDeliveryUncertain("The runner's delivery reply was lost.") from exc
            if claimed and claude_native and isinstance(exc, _NativeForwardReplyLost):
                native_receipt_pending = bool(body.data.get("peer_message_id"))
            if not (claimed and isinstance(exc, _NativeForwardReplyLost)):
                raise
        finally:
            if pending_id is not None:
                if not forwarded:
                    pending_inputs.resolve(session_id, pending_id)
                elif pending_inputs.runner_lease_remaining(session_id, pending_id) is not None:
                    watcher = asyncio.create_task(
                        _watch_runner_input_lease(conversation_store, session_id, pending_id)
                    )
                    _runner_input_lease_tasks.add(watcher)
                    watcher.add_done_callback(_runner_input_lease_tasks.discard)
            if not forwarded and taken_notes is not None:
                shell_notes.restore(session_id, taken_notes)
            elif taken_notes is not None:
                shell_notes.release(session_id, taken_notes)
        # Emit the routing chip AFTER forwarding the message to the
        # terminal so the live SSE stream delivers the user bubble
        # (echoed back by the CLI) before the chip.
        if _native_routed_model is not None and _native_verdict is not None:
            if _native_applied_model is None and not _native_route_failed:
                _native_verdict = _unapplied_routed_verdict(_native_routed_model, _native_verdict)
            _native_decision_harness = await _resolve_harness_async(conv)
            _native_decision_id = await _emit_server_routing_decision(
                session_id,
                conversation_store,
                _native_routed_model,
                _native_verdict,
                scope=_native_scope,
                harness=_native_decision_harness,
            )
            if not _native_route_failed:
                # The label is the route-once gate, so a failed call must not
                # claim it — one outage would otherwise stop this pane's
                # in-harness hook from ever routing.
                await _stamp_routing_decision_label(
                    session_id, conversation_store, _native_decision_id
                )
            if _native_parent_routing_on and conv.parent_conversation_id is not None:
                await _emit_server_routing_decision(
                    conv.parent_conversation_id,
                    conversation_store,
                    _native_routed_model,
                    _native_verdict,
                    agent=agent_name or "",
                    scope=_native_scope,
                    harness=_native_decision_harness,
                    decision_id=_native_decision_id,
                )
        return _SessionEventDispatchResult(
            item_id=None,
            pending_id=pending_id,
            native_receipt_pending=native_receipt_pending,
            delivery_outcome=native_delivery_outcomes[0] if native_delivery_outcomes else None,
        )
    if startup_input is not None and not await startup_input.claim(conversation_store, session_id):
        return _SessionEventDispatchResult(item_id=None, pending_id=None, forwarded=False)
    from omnigent.acp_cli_harnesses import is_acp_harness

    message_harness = await _resolve_harness_async(conv) if body.type == "message" else None
    confirmed_settings_turn = message_harness == "pi" or is_acp_harness(message_harness)
    live_change = _live_settings_change(session_id) if confirmed_settings_turn else None
    guard = live_change.lock if live_change is not None else contextlib.nullcontext()
    sdk_delivery_outcomes: list[str] = []
    async with guard:
        if confirmed_settings_turn:
            # A settings PATCH can finish while this input awaits admission.
            current = await asyncio.to_thread(conversation_store.get_conversation, session_id)
            if current is None:
                raise _session_not_found()
            if (current.runner_id, current.host_id) != (conv.runner_id, conv.host_id):
                raise HTTPException(409, "Session binding changed; retry the message")
            conv = current
        item_id = await _forward_event_to_runner(
            session_id,
            conv,
            body,
            conversation_store,
            runner_client,
            agent_name=agent_name,
            file_store=file_store,
            artifact_store=artifact_store,
            has_mcp_servers=has_mcp_servers,
            created_by=created_by,
            host_store=host_store,
            agent_revision=agent_revision,
            startup_input_id=startup_input.input_id if startup_input is not None else None,
            startup_attempt=startup_input.startup if startup_input is not None else None,
            startup_required=host_registry is not None
            and host_registry.startup_admitter is not None,
            usage_admission=usage_admission,
            startup_context=startup_input,
            before_forward=before_forward,
            delivery_outcome_out=sdk_delivery_outcomes,
        )
    return _SessionEventDispatchResult(
        item_id=item_id,
        pending_id=None,
        delivery_outcome=sdk_delivery_outcomes[0] if sdk_delivery_outcomes else None,
    )


# Sized to the runner liveness lease so the relay give-up, the disconnect
# timer, and the liveness-driven sidebar agree on when a dropped runner is
# gone; a crash is reported separately by the daemon and never waits this out.
RUNNER_DISCONNECT_GRACE_S: float = float(RUNNER_LIVENESS_TTL_S)
# Delay between relay stream reconnect attempts inside the grace window.
_RELAY_RETRY_INTERVAL_S: float = 0.5
# Version marker for the bounded relay recovery event contract. Keep this on
# every connected/ready row so rollout queries can separate old and new shapes.
_RELAY_TELEMETRY_SCHEMA = "runner_stream_recovery.v1"
# A tunnel that drops mid-ensure usually belongs to a runner that is alive but
# stalled and re-registers once it can (observed: 24 s). Hold the message that
# long before failing it instead of discarding it on a drop the runner outlives.
_NATIVE_TERMINAL_ENSURE_RECONNECT_GRACE_S: float = 30.0
# Session statuses that mean a turn was in flight. A runner going away
# only interrupts work in one of these states; from any other state the
# departure is a benign disconnect, carried by liveness rather than a
# failure. ``waiting`` counts because the turn's background work (shells,
# sub-agents) outlives the turn and dies with the runner.
_MID_TURN_STATUSES = ("running", "waiting")
# A laptop that sleeps or loses its network takes its runner with it and often
# resumes the turn hours later, so a turn interrupted that way waits this long.
# Three days covers a laptop closed over a weekend.
HOST_OFFLINE_HOLD_S: float = 72 * 3600.0
# How often a host-offline hold re-checks whether the host came back.
HOST_OFFLINE_RECHECK_S: float = 60.0

# Set at app startup: whether a lost relay's turn is being held by the
# runner's disconnect task because its host went offline too.
_relay_turn_held_for_host: Callable[[str, str], Awaitable[bool]] | None = None


def set_relay_host_offline_probe(probe: Callable[[str, str], Awaitable[bool]] | None) -> None:
    """
    Register how a relay learns its runner's turns wait for an offline host.

    :param probe: Called with ``(runner_id, session_id)``; ``None`` clears it.
    :returns: None.
    """
    global _relay_turn_held_for_host
    _relay_turn_held_for_host = probe


async def _host_row_offline(
    host_store: HostStore | None, host_id: str, *, updated_since: float | None = None
) -> bool | None:
    """
    Report whether a user-run host's row shows it offline on every replica.

    :param host_store: Persistent host registrations, or ``None`` without hosts.
    :param host_id: The host to check.
    :param updated_since: Optional oldest host observation eligible for recovery.
    :returns: ``True`` for a stale non-sandbox host within the optional window;
        ``False`` when live, managed, missing or too old; ``None`` when unreadable.
    """
    if host_store is None:
        return False
    try:
        host = await asyncio.to_thread(host_store.get_host, host_id)
    except Exception:  # noqa: BLE001 — an unreadable row proves nothing
        _logger.warning("Host lookup failed for host=%s", host_id, exc_info=True)
        return None
    return (
        host is not None
        and host.sandbox_provider is None
        and not host_is_live(host)
        and (updated_since is None or host.updated_at >= updated_since)
    )


async def _settle_orphaned_running_rows(
    convs: Sequence[Conversation],
    *,
    conversation_store: ConversationStore,
    liveness_lookup: Callable[[list[str]], dict[str, SessionLiveness]] | None,
    host_store: HostStore | None,
    may_settle: Callable[[Conversation], bool],
    host_session_recoverer: HostSessionRecoverer | None = None,
) -> None:
    """
    Settle rows whose persisted ``running`` outlived their runner, before a read.

    Shared by the session list and the child-session list so both report the
    same status for an orphaned session. Only rows with no local cache entry
    and a stale runner stamp are probed; a reconnecting runner within grace,
    or a sleeping host that may resume it, keeps its status.

    :param convs: Rows about to be serialized.
    :param conversation_store: Store performing the conditional transition.
    :param liveness_lookup: Bulk runner/host liveness lookup; ``None`` skips.
    :param host_store: Host registrations, for the sleeping-host hold.
    :param may_settle: Whether the caller may settle a row, e.g. owners only.
    """
    if liveness_lookup is None:
        return
    suspects = [
        conv
        for conv in convs
        if conv.agent_id is not None
        and conv.runner_id is not None
        and conv.live_status in ("running", "waiting")
        and _session_status_cache.get(conv.id) is None
        and not runner_seen_is_fresh(conv.runner_last_seen)
        and may_settle(conv)
    ]
    if not suspects:
        return
    liveness = await asyncio.to_thread(liveness_lookup, [conv.id for conv in suspects])
    offline_hosts: dict[str, bool | None] = {}
    now = int(time.time())
    # Heartbeat expiry and reconnect grace can precede the hold.
    hold_stale_before = now - HOST_OFFLINE_HOLD_S - 2 * RUNNER_LIVENESS_TTL_S
    for conv in suspects:
        result = liveness.get(conv.id)
        # False means no replica has a tunnel and the heartbeat expired, so
        # reconnecting runners within grace survive.
        if result is None or result.runner_online:
            continue
        # A hostless sub-agent shares its parent's runner, so the hold is the tunnel host's.
        host_id = conv.host_id or await asyncio.to_thread(
            routing_host_id, conv, conversation_store
        )
        if host_id is not None and result.host_online is not True:
            # A sleeping host can resume its runner; a read must not end that
            # bounded wait on another replica.
            if host_id not in offline_hosts:
                offline_hosts[host_id] = await _host_row_offline(
                    host_store, host_id, updated_since=hold_stale_before
                )
            if offline_hosts[host_id] is not False:
                continue
        await asyncio.to_thread(
            reconcile_orphaned_running_status,
            conv.id,
            conversation_store,
            now - RUNNER_LIVENESS_TTL_S,
            host_session_recoverer=host_session_recoverer,
        )


class _RelayTransportLost(Exception):
    """Runner stream transport dropped mid-relay.

    :param intentional: Whether the session carried the intentional-stop
        marker when the transport dropped, snapshotted before the relay
        teardown consumes it.
    :param stream_ready: Whether this attempt received the runner's ready
        heartbeat before losing its transport.
    """

    def __init__(self, *, intentional: bool, stream_ready: bool = False) -> None:
        super().__init__("runner stream transport lost")
        self.intentional = intentional
        self.stream_ready = stream_ready


def _relinquish_session_live_state(session_id: str) -> None:
    """Drop local live state for a session now owned by another replica."""
    _session_status_cache.pop(session_id, None)
    _session_active_response_cache.pop(session_id, None)
    _session_blocked_on_cache.pop(session_id, None)
    session_live_state.forget_live_status(session_id)


def _runner_stamp_is_live_elsewhere(
    *,
    stamp: int | None,
    reference_stamp: int | None,
) -> bool:
    """Return whether *stamp* is fresh evidence written by another replica."""
    return (
        stamp is not None
        and runner_seen_is_fresh(stamp)
        and (reference_stamp is None or stamp > reference_stamp)
    )


def _runner_live_on_another_replica_from_conversations(
    conversations: Sequence[Conversation],
    runner_id: str,
    reference_stamp: int | None,
) -> bool:
    """Check already-loaded runner-bound rows for a fresher replica's stamp."""
    return any(
        conv.runner_id == runner_id
        and _runner_stamp_is_live_elsewhere(
            stamp=conv.runner_last_seen,
            reference_stamp=reference_stamp,
        )
        for conv in conversations
    )


def _owned_by_parent_runtime(conv: Conversation | _RelayStatusSnapshot | None) -> bool:
    """Return whether ``conv`` mirrors an in-process sub-agent of a native parent."""
    from omnigent.server.child_session_recovery import is_parent_owned_subagent

    if isinstance(conv, _RelayStatusSnapshot):
        return conv.parent_owned
    return conv is not None and is_parent_owned_subagent(conv)


def _note_runner_idle_shutdown(runner_id: str, convs: Sequence[Conversation] = ()) -> int:
    """Mark an idle-shut-down runner's sessions as intentionally stopped.

    The runner's idle watchdog exits only with no active work, so the
    intentional-stop paths settle these sessions to idle instead of failing
    them. Relay-bound sessions are found here; *convs* adds stored sessions
    without a local relay. A session this replica still believes mid-turn is
    logged: the runner and server disagreed about whether a turn was in flight.

    :param runner_id: Runner that closed with ``RUNNER_IDLE_SHUTDOWN_CLOSE_REASON``.
    :param convs: Stored sessions bound to the runner.
    :returns: How many sessions were newly marked.
    """
    session_ids = {
        session_id
        for session_id, handle in _runner_relay_tasks.items()
        if handle.runner_id == runner_id
    }
    session_ids.update(conv.id for conv in convs if conv.runner_id == runner_id)
    marked = 0
    for session_id in sorted(session_ids):
        if _intentional_stop_sessions.get(session_id) is not None:
            continue
        cached = _session_status_cache.get(session_id)
        if cached in _MID_TURN_STATUSES:
            _logger.warning(
                "Runner %s shut down idle while session=%s was %s here; settling it idle",
                runner_id,
                session_id,
                cached,
                extra=debug_event(
                    "runner_idle_shutdown_status_mismatch",
                    session_id=session_id,
                    turn_id=_session_active_response_cache.get(session_id),
                    runner_id=runner_id,
                    cached_session_status=cached,
                ),
            )
        _intentional_stop_sessions[session_id] = runner_id
        marked += 1
    return marked


async def _runner_disconnect_requires_failure(
    session_id: str,
    conversation_store: ConversationStore,
    *,
    origin: str,
    snapshot: Conversation | None = None,
    fail_idle_top_level: bool = False,
    error_code: str = "runner_disconnected",
) -> bool:
    """Decide whether runner loss interrupted work, recording the state used.

    Local turn edges are newer than asynchronous persistence. A cold cache
    needs a fresh row: an offline sweep's snapshot may predate a child's idle
    observation. Recheck the cache after the read, even when the read fails.

    If the read is unavailable, use the sweep or relay's adoption snapshot.
    Without any known state, preserve the session: a failed read does not
    establish that a turn was interrupted.
    Only top-level sessions can fail before startup with ``fail_idle_top_level``;
    one that already failed with a persisted cause keeps that cause instead.

    A sub-agent mirrored from a native parent fails only on a turn in the
    cache: its saved status can still read mid-turn after its last idle edge.
    The parent's native runtime drives that turn and reports its outcome, so
    the saved status alone is no evidence of an interruption.
    """
    cached = _session_status_cache.get(session_id)
    persisted: Conversation | None = None
    lookup = "not_needed"
    if cached is None:
        try:
            persisted = await asyncio.to_thread(conversation_store.get_conversation, session_id)
            lookup = "found" if persisted is not None else "missing"
        except Exception:  # noqa: BLE001 — retain fallback state when storage is unavailable
            lookup = "error"
            _logger.warning(
                "Runner disconnect: live-status read failed for session=%s",
                session_id,
                exc_info=True,
                extra={"session_id": session_id},
            )
        cached = _session_status_cache.get(session_id)

    handle = _runner_relay_tasks.get(session_id)
    relay_snapshot = handle.status_snapshot if handle is not None else None
    fallback = snapshot if snapshot is not None else relay_snapshot

    if cached is not None:
        live, source = cached, "cache"
    elif persisted is not None:
        live, source = persisted.live_status, "persisted"
    elif fallback is not None:
        live = fallback.live_status
        source = "snapshot" if snapshot is not None else "relay_snapshot"
    else:
        live, source = None, "unknown"

    conv = persisted if persisted is not None else fallback
    runner_id = handle.runner_id if handle is not None else conv.runner_id if conv else None
    if (
        snapshot is not None
        and snapshot.runner_id is not None
        and _intentional_stop_sessions.get(session_id) == snapshot.runner_id
    ):
        # A Stop can arrive while the sweep refreshes its row.
        decision = "intentional_stop"
    elif shutdown_state.runner_handoff_reason(runner_id) is not None:
        # This replica moved the runner's tunnel to another replica, which now
        # owns the turn. A failed or stale local read must not fail a turn that
        # is still running there.
        decision = "handed_off"
    elif live in _MID_TURN_STATUSES and source != "cache" and _owned_by_parent_runtime(conv):
        decision = "subagent_unobserved"
    elif live in _MID_TURN_STATUSES:
        decision = "failed_mid_turn"
    elif source == "unknown":
        decision = "unknown_no_failure"
    elif fail_idle_top_level and conv is not None and conv.kind != "sub_agent":
        # A failed session keeps a cause its own runner recorded; a prior runner's
        # cause is stale, so this exit records its own startup failure. A cached
        # "failed" can precede the cause labels, so re-read a cause-less row first.
        cause_conv = conv if isinstance(conv, Conversation) else None
        read_failed = False
        if live == "failed" and (
            cause_conv is None or _last_task_error_from_labels(cause_conv.labels) is None
        ):
            try:
                reread = await asyncio.to_thread(conversation_store.get_conversation, session_id)
                # A missing row is as inconclusive as an unreadable one; keep the
                # prior cause rather than treating absence as proof of no cause.
                if reread is not None:
                    cause_conv = reread
            except Exception:  # noqa: BLE001 — an unreadable row cannot prove the cause absent
                read_failed = True
                _logger.warning(
                    "Runner disconnect: cause re-read failed for session=%s",
                    session_id,
                    exc_info=True,
                    extra={"session_id": session_id},
                )
        # The exiting runner owns the sweep snapshot; compare the cause against it,
        # not a re-read a mid-sweep rebind could have moved to another runner.
        exiting_runner = snapshot.runner_id if snapshot is not None else None
        own_cause = False
        if cause_conv is not None and _last_task_error_from_labels(cause_conv.labels) is not None:
            cause_runner = _last_task_error_runner_id_from_labels(cause_conv.labels)
            own_cause = cause_runner is None or cause_runner == exiting_runner
        # Preserve the failure when the cause is this runner's own, an unreadable row
        # leaves it inconclusive, or a rebind moved the session to another runner
        # whose exit is not ours to settle.
        rebound = (
            exiting_runner is not None
            and cause_conv is not None
            and cause_conv.runner_id is not None
            and cause_conv.runner_id != exiting_runner
        )
        preserve = own_cause or read_failed or rebound
        decision = "already_failed" if live == "failed" and preserve else "failed_before_start"
    else:
        decision = "idle_no_failure"

    _logger.warning(
        "Runner disconnect for session=%s: %s (status=%s source=%s)",
        session_id,
        decision,
        live,
        source,
        extra=debug_event(
            "runner_disconnect_decision",
            session_id=session_id,
            turn_id=_session_active_response_cache.get(session_id),
            origin=origin,
            decision=decision,
            error_code=error_code,
            status_source=source,
            cached_session_status=cached,
            # The cache retains positive counts only; absence is not an observed zero.
            cached_background_task_count=_session_background_task_count_cache.get(session_id),
            persisted_session_status=persisted.live_status if persisted is not None else None,
            snapshot_session_status=fallback.live_status if fallback is not None else None,
            status_lookup=lookup,
            session_kind=conv.kind if conv is not None else None,
            parent_session_id=conv.parent_conversation_id if conv is not None else None,
            runner_id=runner_id,
            host_id=conv.host_id if conv is not None else None,
            conversation_updated_at=conv.updated_at if conv is not None else None,
            fail_idle_top_level=fail_idle_top_level,
            **shutdown_state.disconnect_attributes(runner_id),
        ),
    )
    return decision in ("failed_mid_turn", "failed_before_start")


async def _relay_runner_live_elsewhere(
    session_id: str,
    conversation_store: ConversationStore,
) -> bool:
    """
    Check this relay's bound runner using shared runner metadata.

    A full-conversation read can depend on unrelated backends; their outage
    must not hide a fresh heartbeat from another replica. Prefer the active
    relay's runner binding, falling back to the metadata binding when called
    without a registered relay.

    :param session_id: Session/conversation identifier.
    :param conversation_store: Store used to read runner metadata.
    :returns: ``True`` when the bound runner is confirmed live on
        another replica; ``False`` when unbound, unreadable, or not.
    """
    try:
        liveness = await asyncio.to_thread(conversation_store.get_runner_liveness, session_id)
    except Exception:  # noqa: BLE001 — fall through to the mid-turn check instead
        _logger.warning(
            "Relay: runner liveness lookup failed for session=%s",
            session_id,
            exc_info=True,
            extra={"session_id": session_id},
        )
        return False
    if liveness is None:
        return False
    bound_runner_id, runner_last_seen = liveness
    handle = _runner_relay_tasks.get(session_id)
    runner_id = handle.runner_id if handle is not None else bound_runner_id
    if runner_id is None:
        return False
    reference_stamp = session_live_state.last_liveness_stamp(runner_id)
    return bound_runner_id == runner_id and _runner_stamp_is_live_elsewhere(
        stamp=runner_last_seen,
        reference_stamp=reference_stamp,
    )


async def _relay_session_rebound(
    session_id: str,
    conversation_store: ConversationStore,
    runner_id: str | None,
) -> bool:
    """
    Check whether the session is now bound to a runner other than *runner_id*.

    A rebind on this replica cancels the old relay, but a rebind served by
    another replica cannot, so this relay can outlive the move and later see
    its old runner exit. That exit says nothing about the new runner's turn.

    :param session_id: Session/conversation identifier.
    :param conversation_store: Store used to read runner metadata.
    :param runner_id: Runner whose transport this relay lost, e.g.
        ``"runner_abc123"``. ``None`` never counts as rebound.
    :returns: ``True`` when the stored binding names a different runner;
        ``False`` when it names *runner_id*, none, or cannot be read.
    """
    if runner_id is None:
        return False
    try:
        liveness = await asyncio.to_thread(conversation_store.get_runner_liveness, session_id)
    except Exception:  # noqa: BLE001 — fall through to the mid-turn check instead
        _logger.warning(
            "Relay: runner binding lookup failed for session=%s",
            session_id,
            exc_info=True,
            extra={"session_id": session_id},
        )
        return False
    bound_runner_id = liveness[0] if liveness is not None else None
    return bound_runner_id is not None and bound_runner_id != runner_id


async def _relay_runner_stream(
    session_id: str,
    runner_client: httpx.AsyncClient,
    conversation_store: ConversationStore,
    ready: asyncio.Event | None = None,
    *,
    runner_id: str | None = None,
) -> None:
    """
    Run the runner-stream relay, riding out transient tunnel drops.

    Transport drops from ingress recycles and sleep-wake reconnects
    re-register the runner within :data:`RUNNER_DISCONNECT_GRACE_S`, so a
    lost stream retries inside that window instead of failing the
    session. An intentional Stop exits quietly at once.

    Past the grace the runner is genuinely gone — unless this server is the
    one shutting down (:func:`omnigent.server.shutdown_state.server_shutting_down`):
    it closed the tunnel itself, so the loss says nothing about the runner
    and no session is failed. Otherwise only a session it caught mid-turn
    (:func:`_runner_disconnect_requires_failure`) gets the
    ``failed`` status and durable ``runner_disconnected`` labels — the same
    rule :func:`_mark_runner_sessions_offline_impl` applies to the runner's
    other sessions. An idle session had no work to interrupt, so it stays
    idle and the disconnect surfaces through liveness instead.

    :param session_id: Session/conversation identifier,
        e.g. ``"conv_abc123"``.
    :param runner_client: HTTP client pointed at the runner.
    :param conversation_store: Store for persisting conversation items
        extracted from the runner's SSE stream.
    :param ready: Optional event set once the runner stream emits its
        ready heartbeat; see :func:`_relay_runner_stream_once`.
    :param runner_id: The runner this relay owns, including after a session rebind.
    """
    loop = asyncio.get_running_loop()
    deadline: float | None = None
    outage_started: float | None = None
    outage_id: str | None = None
    outage_runner_id: str | None = None
    outage_turn_id: str | None = None
    # Whether the session was already bound to another runner when the outage began.
    outage_bound_elsewhere = False
    retries = 0

    def _on_stream_ready() -> None:
        """Record one ready-confirmed recovery for the active outage."""
        nonlocal outage_id, outage_started, outage_runner_id, outage_turn_id
        nonlocal outage_bound_elsewhere
        if outage_id is None or outage_started is None:
            # The first ready heartbeat is ordinary relay startup, not recovery.
            return
        recovered_id = outage_id
        recovered_started = outage_started
        recovered_runner_id = outage_runner_id
        recovered_turn_id = outage_turn_id
        outage_id = None
        outage_started = None
        outage_runner_id = None
        outage_turn_id = None
        outage_bound_elsewhere = False
        attributes = {
            "outage_id": recovered_id,
            "runner_id": recovered_runner_id,
            "recovery_attempt": max(1, retries),
            "outage_s": round(loop.time() - recovered_started, 3),
            "recovery_evidence": "stream_heartbeat",
            "telemetry_schema": _RELAY_TELEMETRY_SCHEMA,
        }
        _logger.info(
            "Relay: runner stream recovered for session=%s after %.1fs",
            session_id,
            attributes["outage_s"],
            extra=debug_event(
                "runner_stream_recovered",
                session_id=session_id,
                turn_id=recovered_turn_id,
                **attributes,
            ),
        )

    while True:
        started = loop.time()
        try:
            await _relay_runner_stream_once(
                session_id,
                runner_client,
                conversation_store,
                ready,
                runner_id=runner_id,
                on_stream_ready=_on_stream_ready,
            )
            return
        except _RelayTransportLost as lost:
            now = loop.time()
            # A ready heartbeat confirms recovery, even on a brief connection.
            # Its next disconnect starts a new outage with a full grace window.
            if deadline is None or lost.stream_ready or now - started > RUNNER_DISCONNECT_GRACE_S:
                deadline = now + RUNNER_DISCONNECT_GRACE_S
                outage_started = now
                retries = 0
                outage_id = uuid.uuid4().hex
                outage_runner_id = runner_id
                outage_turn_id = _session_active_response_cache.get(session_id)
                _logger.info(
                    "Relay: runner transport lost for session=%s (intentional=%s, grace=%.1fs)",
                    session_id,
                    lost.intentional,
                    RUNNER_DISCONNECT_GRACE_S,
                    extra=debug_event(
                        "runner_stream_transport_lost",
                        session_id=session_id,
                        turn_id=outage_turn_id,
                        outage_id=outage_id,
                        runner_id=outage_runner_id,
                        intentional_stop=lost.intentional,
                        stream_ready=lost.stream_ready,
                        cached_session_status=_session_status_cache.get(session_id),
                        grace_s=RUNNER_DISCONNECT_GRACE_S,
                        telemetry_schema=_RELAY_TELEMETRY_SCHEMA,
                    ),
                )
                # Read at the loss itself: a move during the outage can be this
                # runner's own crash recovery, whose interrupted turn must still fail.
                outage_bound_elsewhere = not lost.intentional and await _relay_session_rebound(
                    session_id, conversation_store, runner_id
                )
            if not lost.intentional and now + _RELAY_RETRY_INTERVAL_S < deadline:
                retries += 1
                _logger.info(
                    "Relay: runner transport lost for session=%s; retrying for %.1fs",
                    session_id,
                    deadline - now,
                    extra={"session_id": session_id},
                )
                # An absent runner: park until it re-registers rather than
                # re-opening the stream every interval, so an outage costs one
                # attempt, resolved the instant the tunnel is back. A runner
                # that is still registered failed the stream for another
                # reason (an HTTP error), so keep the interval backoff: the
                # waiter would return at once and spin. A client without a
                # tunnel transport (in-process tests) also keeps the interval.
                transport = getattr(runner_client, "_transport", None)
                wait = getattr(transport, "wait_for_runner", None)
                if wait is None or await wait(deadline - now):
                    await asyncio.sleep(_RELAY_RETRY_INTERVAL_S)
                continue
            if lost.intentional:
                decision = "intentional_stop"
            elif shutdown_state.server_shutting_down():
                decision = "server_shutdown"
            elif shutdown_state.runner_handoff_reason(outage_runner_id) is not None:
                # See _runner_disconnect_requires_failure.
                decision = "handed_off"
            elif await _relay_runner_live_elsewhere(session_id, conversation_store):
                decision = "live_elsewhere"
            elif outage_bound_elsewhere and await _relay_session_rebound(
                session_id, conversation_store, outage_runner_id
            ):
                decision = "rebound"
            elif (
                _relay_turn_held_for_host is not None
                and outage_runner_id is not None
                and await _relay_turn_held_for_host(outage_runner_id, session_id)
            ):
                decision = "held_host_offline"
            elif await _runner_disconnect_requires_failure(
                session_id, conversation_store, origin="runner_disconnected_mid_turn"
            ):
                decision = "failed_mid_turn"
            else:
                decision = "idle_no_failure"
            # One row per outage outcome: which branch below fired, how long the
            # runner was gone against the grace, and how many retries it got.
            _logger.warning(
                "Relay: runner transport lost for session=%s (%s)",
                session_id,
                decision,
                exc_info=True,
                extra=debug_event(
                    "runner_stream_disconnected",
                    session_id=session_id,
                    turn_id=outage_turn_id,
                    outage_id=outage_id,
                    runner_id=outage_runner_id,
                    intentional_stop=lost.intentional,
                    cached_session_status=_session_status_cache.get(session_id),
                    decision=decision,
                    grace_s=RUNNER_DISCONNECT_GRACE_S,
                    outage_s=(
                        round(now - outage_started, 3) if outage_started is not None else None
                    ),
                    retries=retries,
                    telemetry_schema=_RELAY_TELEMETRY_SCHEMA,
                    **shutdown_state.disconnect_attributes(outage_runner_id),
                ),
            )
            if decision == "intentional_stop":
                # An expected drop must not erase a real failure reported during
                # teardown: preserve its labels when the sticky status stays failed.
                _publish_status(session_id, "idle")
                if _session_status_cache.get(session_id) != "failed":
                    await _persist_session_status_error_labels(
                        session_id,
                        None,
                        conversation_store,
                    )
            elif decision == "server_shutdown":
                # This server closed the tunnel on its way down; the runner is
                # reachable, just not by a process that stopped listening. The
                # replacement server re-adopts it on reconnect.
                _logger.info(
                    "Relay: transport lost during server shutdown for session=%s; "
                    "not failing the turn",
                    session_id,
                    extra={"session_id": session_id},
                )
            elif decision in ("live_elsewhere", "handed_off"):
                # The runner re-tunnelled to another replica before this one
                # noticed the drop; that replica now owns the turn.
                _relinquish_session_live_state(session_id)
                _logger.info(
                    "Relay: runner live on another replica for session=%s; no failure to report",
                    session_id,
                    extra={"session_id": session_id},
                )
            elif decision == "rebound":
                # The session had moved to another runner before this one was lost,
                # on a replica that could not cancel this relay; that runner owns the turn.
                _relinquish_session_live_state(session_id)
                _logger.info(
                    "Relay: session=%s moved off runner %s; no failure to report",
                    session_id,
                    outage_runner_id,
                    extra={"session_id": session_id},
                )
            elif decision == "held_host_offline":
                # The disconnect task holds the turn; the reconnect restarts the relay.
                pass
            elif decision == "idle_no_failure":
                # No evidence of an interrupted turn. Liveness drives the
                # reconnect affordance; preserve status and prior error labels.
                _logger.info(
                    "Relay: runner gone without a known interrupted turn for session=%s; "
                    "no failure to report",
                    session_id,
                    extra={"session_id": session_id},
                )
            else:
                # Publish a failed status so the client's SSE stream sees a
                # clean error event instead of silent truncation (#1114).
                disconnect_error = ErrorDetail(
                    code="runner_disconnected",
                    message="Runner disconnected unexpectedly.",
                )
                turn_id = _session_active_response_cache.get(session_id)
                _publish_status(
                    session_id,
                    "failed",
                    disconnect_error,
                    failure_origin="runner_disconnected_mid_turn",
                )
                await record_subagent_activity(
                    session_id, "returned", conversation_store, turn_id=turn_id, status="failed"
                )
                # Persist the disconnect cause as durable labels so the
                # distinction survives into snapshots and child-session
                # summaries. Without this the relay-fed cache only carries a
                # generic ``failed`` and ``last_task_error`` is dropped,
                # leaving the UI unable to tell a benign runner disconnect
                # from a real task failure (Option B: render a "Disconnected"
                # pill, not the red "Failed" pill). Cleared on the next
                # ``running`` edge by the session.status handler, exactly
                # like other failure labels.
                await _persist_session_status_error_labels(
                    session_id,
                    disconnect_error,
                    conversation_store,
                    owner_runner_id=runner_id,
                )
            return


async def _relay_runner_stream_once(
    session_id: str,
    runner_client: httpx.AsyncClient,
    conversation_store: ConversationStore,
    ready: asyncio.Event | None = None,
    *,
    runner_id: str | None = None,
    on_stream_ready: Callable[[], None] | None = None,
) -> None:
    """
    Subscribe to the runner's SSE stream and relay events locally.

    One connection attempt: transport loss raises
    :class:`_RelayTransportLost` for the :func:`_relay_runner_stream`
    supervisor, which retries inside the disconnect grace and owns the
    terminal failure / quiet-stop handling. A natural HTTP EOF without the
    runner's ``[DONE]`` sentinel is transport loss too.

    Long-lived background task that opens
    ``GET /v1/sessions/{id}/stream`` on the runner and publishes
    each event to the local ``session_stream`` pub-sub. Also
    updates ``_session_status_cache`` from turn lifecycle events
    and persists conversation items (assistant messages, tool
    calls) to the conversation store as they arrive.

    :param session_id: Session/conversation identifier,
        e.g. ``"conv_abc123"``.
    :param runner_client: HTTP client pointed at the runner.
    :param conversation_store: Store for persisting conversation
        items extracted from the runner's SSE stream.
    :param ready: Optional event set once the runner stream emits its
        ready heartbeat, proving AP's runner-side no-replay subscriber
        slot is registered. ``None`` is accepted for direct unit tests
        that exercise relay parsing/persistence without asserting on
        startup readiness.
    :param runner_id: The runner this attempt owns, used to match stop intent.
    :param on_stream_ready: Optional callback after this attempt's first
        ``session.heartbeat``. The supervisor uses it for one recovery row;
        it is synchronous and does not create a helper task.
    """
    text_acc: list[str] = []
    current_response_id: str | None = None
    pending_subagent_return_id: str | None = None
    pending_subagent_return_status = "completed"
    # Model/agent label from the turn header, stamped on text segments
    # flushed at tool-call boundaries (the boundary event carries no model).
    current_model: str | None = None
    failure_agent_name: str | None = None
    # Wall-clock time when the current turn's response.in_progress arrived,
    # used to compute per-turn latency in TurnEndEvent.
    _turn_start_s: float | None = None
    # Map tool call_id → response_id so a function_call_output that
    # arrives after a new response.in_progress (different response_id)
    # still pairs with its matching function_call. Without this, the
    # web UI's block stream clears its pending-tool state on the
    # response_id transition and the tool card spinner never resolves.
    tool_call_response_ids: dict[str, str] = {}
    _logger.info(
        "Relay: connecting to runner GET /stream for session=%s",
        session_id,
        extra={"session_id": session_id},
    )

    # Read timeout: 3x the runner's session-stream heartbeat interval
    # (15s). Between turns the runner emits ``session.heartbeat`` every
    # 15s to keep proxies from dropping the idle connection. If 3
    # consecutive heartbeats are missed (45s), the connection is likely
    # dead — surface it so the supervising retry loop reconnects (or,
    # past the grace, fails the session). ``connect`` stays at httpx's
    # default (5s); ``write``/``pool`` are not rate-limiting here.
    _relay_timeout = httpx.Timeout(connect=5.0, read=45.0, write=None, pool=None)
    heartbeat_seen = False
    previous_pending_ids = pending_inputs.runner_accepted_ids(session_id)
    try:
        # Every connection reopens this stream, so the runner relearns that inferred
        # status edges and input-only failures are handled below; an older runner
        # ignores the parameters.
        async with runner_client.stream(
            "GET",
            f"/v1/sessions/{session_id}/stream"
            "?accepts_inferred_status=true&accepts_input_only_failures=true",
            timeout=_relay_timeout,
        ) as resp:
            resp.raise_for_status()
            _logger.info(
                "Relay: connected to runner GET /stream for session=%s",
                session_id,
                extra=debug_event(
                    "runner_stream_connected",
                    session_id=session_id,
                    runner_id=runner_id,
                    telemetry_schema=_RELAY_TELEMETRY_SCHEMA,
                ),
            )
            buffer = ""
            async for chunk in resp.aiter_text():
                buffer += chunk
                while "\n\n" in buffer:
                    frame, _, buffer = buffer.partition("\n\n")
                    data_line = next(
                        (ln for ln in frame.splitlines() if ln.startswith("data:")),
                        None,
                    )
                    if data_line is None:
                        continue
                    payload = data_line[5:].strip()
                    if payload == "[DONE]":
                        return
                    try:
                        event = json.loads(payload)
                    except json.JSONDecodeError:
                        continue
                    evt_type = event.get("type", "")
                    if evt_type == "session.permission_mode" and event.get("harness") == "acp":
                        from omnigent.sdk_permission_modes import (
                            ACP_SESSION_MODE_LABEL_KEY,
                            ACP_SESSION_MODE_SELECTION_LABEL_KEY,
                        )
                        from omnigent.server.routes._session_create_validation import (
                            session_acp_harness,
                        )
                        from omnigent.stores.conversation_store import LabelGroupChange

                        requested = event.get("requested_mode")
                        actual = event.get("permission_mode")
                        selection_id = event.get("selection_id")
                        conv = await asyncio.to_thread(
                            conversation_store.get_conversation, session_id
                        )
                        if (
                            not isinstance(actual, str)
                            or not actual
                            or conv is None
                            or not session_acp_harness(conv, None, None)
                        ):
                            continue
                        if requested is None and selection_id is None:
                            # A startup report cannot replace an operator's newer choice.
                            def observe_mode(
                                labels: dict[str, str], mode: str = actual
                            ) -> LabelGroupChange:
                                return LabelGroupChange(
                                    {ACP_SESSION_MODE_LABEL_KEY: mode}
                                    if ACP_SESSION_MODE_SELECTION_LABEL_KEY not in labels
                                    else {},
                                    set(),
                                )

                            try:
                                labels = await asyncio.to_thread(
                                    conversation_store.mutate_label_group,
                                    session_id,
                                    ACP_SESSION_MODE_LABEL_KEY,
                                    observe_mode,
                                )
                            except ConversationNotFoundError:
                                continue
                            accepted = ACP_SESSION_MODE_SELECTION_LABEL_KEY not in labels
                        elif not isinstance(requested, str):
                            accepted = False
                        elif isinstance(selection_id, str):
                            if ACP_SESSION_MODE_SELECTION_LABEL_KEY not in conv.labels:
                                await asyncio.to_thread(
                                    conversation_store.insert_label_if_absent,
                                    session_id,
                                    ACP_SESSION_MODE_SELECTION_LABEL_KEY,
                                    requested,
                                )
                            accepted = await asyncio.to_thread(
                                conversation_store.compare_and_set_label,
                                session_id,
                                ACP_SESSION_MODE_SELECTION_LABEL_KEY,
                                selection_id,
                                selection_id,
                                updates={ACP_SESSION_MODE_LABEL_KEY: actual},
                            )
                        elif ACP_SESSION_MODE_SELECTION_LABEL_KEY not in conv.labels:
                            accepted = await asyncio.to_thread(
                                conversation_store.compare_and_set_label,
                                session_id,
                                ACP_SESSION_MODE_LABEL_KEY,
                                requested,
                                actual,
                            )
                        else:
                            accepted = False
                        if not accepted:
                            continue
                    # The runner emits session.status events
                    # directly.
                    # Re-publish via _publish_status so the event
                    # gets the conversation_id field required by
                    # SessionStatusEvent's schema. The cache write
                    # happens inside _publish_status itself.
                    # Runner-emitted keepalive — consumed to reset the
                    # read timeout; not forwarded to the session stream
                    # (the Omnigent subscriber generates its own heartbeats).
                    if evt_type == "session.heartbeat":
                        if not heartbeat_seen:
                            heartbeat_seen = True
                            _logger.info(
                                "Relay: runner stream ready for session=%s",
                                session_id,
                                extra=debug_event(
                                    "runner_stream_ready",
                                    session_id=session_id,
                                    runner_id=runner_id,
                                    telemetry_schema=_RELAY_TELEMETRY_SCHEMA,
                                ),
                            )
                            if on_stream_ready is not None:
                                on_stream_ready()
                        if ready is not None:
                            ready.set()
                        if conversation_store is not None:
                            await _reconcile_runner_input_leases(
                                conversation_store,
                                session_id,
                                event,
                                previous_pending_ids,
                            )
                        continue

                    _record_native_input_lifecycle(session_id, event)

                    # A failure for one queued input under its own response id leaves the
                    # tracked turn (still parked on its prompt) untouched.
                    if (
                        input_only_response_id := _input_only_failure_response_id(event)
                    ) is not None:
                        await _settle_input_only_failure(
                            conversation_store, session_id, event, input_only_response_id
                        )
                        continue

                    # A pane-inferred reason only annotates a running turn. Publishing it
                    # without yielding keeps a hook's concurrent completion authoritative.
                    if evt_type == "session.status" and event.get("inferred") is True:
                        inferred_blocked_on = event.get("blocked_on")
                        if (
                            event.get("status") == "running"
                            and _session_status_cache.get(session_id) == "running"
                        ):
                            _publish_status(
                                session_id,
                                "running",
                                blocked_on=(
                                    inferred_blocked_on
                                    if isinstance(inferred_blocked_on, str) and inferred_blocked_on
                                    else None
                                ),
                            )
                        continue

                    if evt_type in _TERMINAL_RESPONSE_EVENT_TYPES or (
                        evt_type == "session.status" and event.get("status") == "running"
                    ):
                        relay = _runner_relay_tasks.get(session_id)
                        if relay is not None and relay.task is asyncio.current_task():
                            if evt_type in _TERMINAL_RESPONSE_EVENT_TYPES:
                                relay.intentional_stop_turn_ended = (
                                    runner_id is not None
                                    and _intentional_stop_sessions.get(session_id) == runner_id
                                )
                            else:
                                relay.running_event_count += 1
                                # Running can resume the same turn, including after PTY idle.
                                # Only completed stopped work makes its marker stale.
                                if (
                                    relay.intentional_stop_turn_ended
                                    and _intentional_stop_sessions.get(session_id) == runner_id
                                ):
                                    _intentional_stop_sessions.pop(session_id, None)
                                relay.intentional_stop_turn_ended = False

                    if evt_type == "session.created":
                        child_id = event.get("child_session_id")
                        if isinstance(child_id, str) and child_id:
                            await _flush_relay_text(
                                conversation_store,
                                session_id,
                                text_acc,
                                current_response_id,
                                current_model,
                            )
                            await record_subagent_activity(
                                child_id, "delegated", conversation_store, parent_id=session_id
                            )

                    # Stopped turn: drop its trailing response.* output (no
                    # forward, no persist) but keep text_acc — the pre-stop
                    # narration the user watched persists at the terminal flush.
                    if session_id in _interrupt_fenced_sessions:
                        if evt_type == "session.status" and event.get("status") == "running":
                            _interrupt_fenced_sessions.discard(session_id)
                        elif evt_type in _TERMINAL_RESPONSE_EVENT_TYPES:
                            # Terminal proves the stopped turn is over (completed =
                            # the stop lost the race); process it normally.
                            _interrupt_fenced_sessions.discard(session_id)
                        elif (
                            evt_type.startswith("response.")
                            and evt_type not in _FENCE_EXEMPT_EVENT_TYPES
                        ):
                            continue

                    turn_response = event.get("response")
                    turn_response_id = (
                        turn_response.get("id")
                        if isinstance(turn_response, dict)
                        else event.get("response_id")
                    )
                    terminal_turn = evt_type in _TERMINAL_RESPONSE_EVENT_TYPES
                    status = event.get("status")
                    blocked_turn = evt_type == "session.status" and (
                        status in {"failed", "waiting"}
                        or bool(event.get("blocked_on"))
                        or (status == "idle" and event.get("turn_completed") is True)
                    )
                    if terminal_turn or blocked_turn or evt_type == "response.in_progress":
                        await asyncio.to_thread(
                            session_live_state.record_recovery_turn,
                            conversation_store,
                            session_id,
                            runner_id,
                            turn_response_id if isinstance(turn_response_id, str) else None,
                            finished=terminal_turn or blocked_turn,
                        )

                    if evt_type == "session.status":
                        status = event.get("status", "")
                        if (
                            status in {"idle", "failed"}
                            and current_response_id is None
                            and pending_subagent_return_id is not None
                        ):
                            await record_subagent_activity(
                                session_id,
                                "returned",
                                conversation_store,
                                turn_id=pending_subagent_return_id,
                                status=(
                                    "failed"
                                    if status == "failed"
                                    else pending_subagent_return_status
                                ),
                                from_runner=True,
                            )
                            pending_subagent_return_id = None
                        if status:
                            # Forward the runner's failure detail on a
                            # ``failed`` transition so a SETUP-phase
                            # failure (which never emits response.failed)
                            # surfaces a real error message downstream
                            # instead of ending the turn silently.
                            raw_err = event.get("error")
                            status_error = (
                                ErrorDetail.model_validate(
                                    {**raw_err, **_native_delivery_error_identity(event)}
                                )
                                if isinstance(raw_err, dict)
                                else None
                            )
                            if status == "failed" and status_error is not None:
                                await _persist_session_status_error_labels(
                                    session_id,
                                    status_error,
                                    conversation_store,
                                    owner_runner_id=runner_id,
                                    agent_name=failure_agent_name,
                                    turn_id=event.get("response_id") or current_response_id,
                                )
                            elif status == "running":
                                failure_agent_name = None
                                await _persist_session_status_error_labels(
                                    session_id,
                                    None,
                                    conversation_store,
                                )
                            # PTY-activity status is a UI signal only. Terminal
                            # sub-agent delivery rides the Stop/StopFailure hook
                            # via external_session_status (the codex-shared path)
                            # — the PTY idle oscillates on mid-turn lulls and
                            # would deliver a premature, lock-out completion.
                            raw_blocked_on = event.get("blocked_on")
                            raw_background_task_count = event.get("background_task_count")
                            background_task_count = (
                                raw_background_task_count
                                if isinstance(raw_background_task_count, int)
                                and not isinstance(raw_background_task_count, bool)
                                and raw_background_task_count >= 0
                                else None
                            )
                            background_tasks = _parse_background_tasks(
                                event.get("background_tasks")
                            )
                            raw_response_id = event.get("response_id")
                            # The runner finishing a turn the server had written
                            # off as a runner drop proves the drop was transient:
                            # honor the completion and clear the disconnect cause.
                            # A genuine task failure keeps its sticky ``failed``
                            # (the guard only clears a ``runner_disconnected`` label).
                            if (
                                status == "idle"
                                and _session_status_cache.get(session_id) == "failed"
                            ):
                                try:
                                    await _publish_runner_recovered_status(
                                        session_id,
                                        conversation_store,
                                        require_disconnect_code=True,
                                    )
                                except Exception:  # noqa: BLE001 — a read error must not kill the relay
                                    # Fail soft: the session keeps its existing
                                    # failed status (the sticky rule below drops
                                    # this idle) and the relay keeps streaming.
                                    _logger.warning(
                                        "Relay: disconnect-recovery check failed for session=%s; "
                                        "keeping failed status",
                                        session_id,
                                        exc_info=True,
                                        extra={"session_id": session_id},
                                    )
                                else:
                                    continue
                            _publish_status(
                                session_id,
                                status,
                                status_error,
                                background_task_count=background_task_count,
                                background_tasks=background_tasks,
                                # The runner names the turn a failed edge closes so
                                # the web can fold it into that turn's error card.
                                response_id=(
                                    raw_response_id
                                    if isinstance(raw_response_id, str) and raw_response_id
                                    else None
                                ),
                                failure_origin="relayed_runner_status",
                                failure_intake=(
                                    failed_status_intake_attributes(
                                        event,
                                        runner_id=runner_id,
                                        connection=getattr(resp, "extensions", {}).get(
                                            "omnigent_runner_connection"
                                        ),
                                        source="relay_stream",
                                    )
                                    if status == "failed"
                                    else None
                                ),
                                failure_context=event.get("failure_context"),
                                blocked_on=(
                                    raw_blocked_on
                                    if isinstance(raw_blocked_on, str) and raw_blocked_on
                                    else None
                                ),
                                background_agents=_parse_background_tasks(
                                    event.get("background_agents")
                                ),
                            )
                        if status == "running":
                            text_acc.clear()
                            # A new turn invalidates any deny marker a prior
                            # turn left un-consumed (e.g. its terminal event
                            # never reached the relay across a reconnect).
                            _llm_response_denied_turns.pop(session_id, None)
                        continue

                    # Terminal spin-up status from the runner's auto-create
                    # path. Re-publish via _publish_terminal_pending so the
                    # event carries conversation_id and the cache write
                    # (read by the snapshot) stays coherent with the stream.
                    if evt_type == "session.terminal_pending":
                        # Use ``is True`` (not bool()) so a malformed frame
                        # with a string like ``"false"`` can't strand the
                        # spinner on — the runner always sends a real bool.
                        _publish_terminal_pending(
                            session_id,
                            event.get("pending") is True,
                        )
                        continue

                    # Track the turn's response_id from lifecycle
                    # events so persisted items share one id.
                    if evt_type == "response.in_progress":
                        _turn_start_s = time.monotonic()
                        resp_obj = event.get("response", {})
                        _rid = resp_obj.get("id")
                        if isinstance(_rid, str) and _rid:
                            current_response_id = _rid
                            # Keep the turn identity across transport retries until final status.
                            _session_active_response_cache[session_id] = _rid
                        _model = resp_obj.get("model")
                        failure_agent_name = _model if isinstance(_model, str) and _model else None
                        if isinstance(_model, str) and _model:
                            current_model = _model

                    # Accumulate response-scoped (scaffold) text deltas for
                    # persistence. Native message-scoped deltas (with a
                    # message_id) persist via their own output_item.done(message),
                    # so buffering them here would double-persist. Guard on
                    # non-empty str (like inflight_text.record_publish) so a
                    # malformed delta can't break the later "".join(text_acc).
                    if evt_type == "response.output_text.delta" and not event.get("message_id"):
                        _delta = event.get("delta")
                        if isinstance(_delta, str) and _delta:
                            text_acc.append(_delta)

                    # Track tool call_id → response_id so a
                    # function_call_output that arrives under a later
                    # response still pairs with its call.  Done
                    # before _extract_persistent_item_from_sse because
                    # the parse may fail (serialization alias mismatch)
                    # while the mapping is still needed for the live
                    # event patch below.
                    _raw_item = event.get("item")
                    _item = _raw_item if isinstance(_raw_item, dict) else {}
                    _item_type = _item.get("type")
                    _item_call_id = _item.get("call_id")
                    _persist_rid: str | None
                    if (
                        _item_type == "function_call"
                        and _item.get("status") == "completed"
                        and isinstance(_item_call_id, str)
                        and current_response_id is not None
                    ):
                        tool_call_response_ids[_item_call_id] = current_response_id

                    # For function_call_output, use the response_id
                    # of the matching function_call so the web UI
                    # pairs them in the same bubble even when a new
                    # response.in_progress has already overwritten
                    # current_response_id.
                    if (
                        _item_type == "function_call_output"
                        and isinstance(_item_call_id, str)
                        and _item_call_id in tool_call_response_ids
                    ):
                        _persist_rid = tool_call_response_ids[_item_call_id]
                    else:
                        _persist_rid = current_response_id

                    # Flush buffered narration as its own message BEFORE the
                    # function_call it preceded, so the transcript interleaves
                    # [text, tool, text, tool] instead of pooling a turn's text
                    # after its tool calls (tools-above-text + run-on on reload).
                    if (
                        _item_type == "function_call"
                        and _item.get("status") == "completed"
                        and text_acc
                    ):
                        # A deny recorded by a mid-turn LLM_RESPONSE evaluation
                        # (harnesses that gate per LLM call) marks this segment
                        # as denied content; consume it the same way the
                        # terminal flush does.
                        _boundary_deny = _llm_response_denied_turns.pop(session_id, None)
                        await _flush_relay_text(
                            conversation_store,
                            session_id,
                            text_acc,
                            current_response_id,
                            current_model,
                            deny_reason=_boundary_deny,
                            # Gate each segment as it becomes durable: without
                            # this a RESPONSE-phase policy is bypassed whenever
                            # the model emits the offending text before a tool
                            # call (the segment persists here, ahead of the
                            # terminal-flush evaluation).
                            evaluate_response_phase=_boundary_deny is None,
                            # Progress text precedes more tool calls.
                            turn_final=False,
                        )
                        # A failed append leaves text_acc for retry — re-arm
                        # the marker so the retry persists the sentinel.
                        if _boundary_deny is not None and text_acc:
                            _llm_response_denied_turns[session_id] = _boundary_deny

                    conv_item = _extract_persistent_item_from_sse(
                        event,
                        response_id=_persist_rid,
                    )
                    if conv_item is not None:
                        await _relay_persist(
                            conversation_store,
                            session_id,
                            conv_item,
                        )

                    # On ANY terminal event (not just completed), persist the
                    # final text segment: narration streamed before a failure /
                    # cancel must survive reload too, ordered BEFORE the error
                    # item below and before the publish pops the in-flight
                    # replay entry (flush → publish keeps reload == live).
                    # NB: fenced deltas never reached text_acc (the fence's
                    # continue precedes accumulation), so a post-Stop flush
                    # carries pre-stop narration only.
                    if evt_type in _TERMINAL_RESPONSE_EVENT_TYPES:
                        _resp_obj = event.get("response")
                        _resp_model = (
                            _resp_obj.get("model") if isinstance(_resp_obj, dict) else None
                        )
                        _final_model = (
                            _resp_model
                            if isinstance(_resp_model, str) and _resp_model
                            else current_model
                        )
                        # An LLM_RESPONSE DENY recorded by the policy-evaluate
                        # route means this buffered text is the denied content;
                        # the flush persists the deny sentinel instead. Popped
                        # here (not merely read) so the marker can never bleed
                        # into a later turn.
                        #
                        # Scope: the LLM_RESPONSE verdict exists only after the
                        # full stream, so it can sanitize only this final
                        # buffered segment; text persisted at earlier tool-call
                        # boundaries is already durable (the turn still fails
                        # with a persisted deny error item). Segment-complete
                        # durable gating is the RESPONSE phase's job — the
                        # boundary flush above evaluates it for every segment.
                        _deny_reason = _llm_response_denied_turns.pop(session_id, None)
                        await _flush_relay_text(
                            conversation_store,
                            session_id,
                            text_acc,
                            current_response_id,
                            _final_model,
                            deny_reason=_deny_reason,
                            # Gate any remaining text before persistence.
                            evaluate_response_phase=_deny_reason is None,
                            # Only successful completion triggers final-response actions.
                            turn_final=evt_type == "response.completed",
                        )
                        # A failed append leaves text_acc intact for a retry
                        # at a later flush — re-arm the marker so the retry
                        # still persists the sentinel, not the denied text.
                        if _deny_reason is not None and text_acc:
                            _llm_response_denied_turns[session_id] = _deny_reason
                        # A skipped opener cannot replace an executed turn that
                        # was waiting for the final idle edge of a buffered drain.
                        if event.get("input_execution_skipped") not in ("refused", "unknown"):
                            pending_subagent_return_id = current_response_id
                            pending_subagent_return_status = {
                                "response.failed": "failed",
                                "response.cancelled": "cancelled",
                            }.get(evt_type, "completed")

                    delivery_identity = _native_delivery_error_identity(event)
                    error_item = _error_item_from_sse(
                        event,
                        response_id=current_response_id,
                        fallback_response_id=generate_task_id() if delivery_identity else None,
                    )
                    pending_id = event.get("pending_id")
                    attempt_id = event.get("delivery_attempt_id")
                    if (
                        evt_type == "response.completed"
                        and event.get("input_execution_skipped") == "refused"
                        and event.get("input_received") is not True
                        and isinstance(pending_id, str)
                        and isinstance(attempt_id, str)
                    ):
                        async with _native_mirror_lock(session_id):
                            pending_inputs.discard_refused_notice(
                                session_id, pending_id, attempt_id
                            )
                    reason_code = (
                        _native_input_reason_code(event) if evt_type == "response.failed" else ""
                    )
                    undelivered = evt_type == "response.failed" and _failed_event_undelivered(
                        event
                    )
                    uncertain = reason_code == "native_input_delivery_uncertain"
                    claim_refused = reason_code == "native_input_claim_refused"
                    managed_failure = (
                        evt_type == "response.failed"
                        and isinstance(pending_id, str)
                        and isinstance(attempt_id, str)
                        and (
                            uncertain
                            or claim_refused
                            or (
                                undelivered
                                and pending_inputs.runner_lease_remaining(session_id, pending_id)
                                is not None
                            )
                        )
                    )
                    if managed_failure and conversation_store is not None:
                        assert isinstance(pending_id, str) and isinstance(attempt_id, str)
                        settled = await _settle_lost_runner_input(
                            conversation_store,
                            session_id,
                            pending_id,
                            reason_code,
                            claim_outcome=uncertain,
                            expected_attempt_id=attempt_id,
                            reported_error=(
                                error_item.data
                                if error_item is not None
                                and isinstance(error_item.data, ErrorData)
                                else None
                            ),
                        )
                        if settled:
                            # Publish the terminal edge without a second error card.
                            error_item = None
                            event.pop("error", None)
                            if isinstance(failure_response := event.get("response"), dict):
                                failure_response.pop("error", None)
                    elif undelivered:
                        # The runner could not hand this turn to a native
                        # harness, so the web message it carried was never
                        # mirrored back. Settle it before the error item;
                        # annotations stay pending for an explicit retry.
                        raw_input_stable_id = event.get("input_stable_id")
                        async with _native_mirror_lock(session_id):
                            await _settle_undelivered_native_input(
                                conversation_store,
                                session_id,
                                error_item.response_id
                                if error_item is not None
                                else current_response_id,
                                raw_input_stable_id,
                                reason_code=reason_code,
                                pending_id=event.get("pending_id"),
                                delivery_attempt_id=event.get("delivery_attempt_id"),
                            )
                            retired_notice = pending_inputs.was_retired_runtime_notice(
                                session_id,
                                pending_id=pending_id if isinstance(pending_id, str) else None,
                                attempt_id=attempt_id if isinstance(attempt_id, str) else None,
                                stable_id=(
                                    raw_input_stable_id
                                    if isinstance(raw_input_stable_id, str)
                                    else None
                                ),
                            )
                        if retired_notice:
                            error_item = None
                            event.pop("error", None)
                            if isinstance(failure_response := event.get("response"), dict):
                                failure_response.pop("error", None)
                    if delivery_identity:
                        for envelope in (event, event.get("response")):
                            if isinstance(envelope, dict) and isinstance(
                                raw_error := envelope.get("error"), dict
                            ):
                                raw_error.update(delivery_identity)
                    if error_item is not None:
                        raw_input_stable_id = event.get("input_stable_id")
                        if delivery_identity and isinstance(error_item.data, ErrorData):
                            error_item = error_item.model_copy(
                                update={
                                    "data": error_item.data.model_copy(update=delivery_identity),
                                    "stable_id": _runner_input_error_id(
                                        session_id,
                                        pending_id if isinstance(pending_id, str) else "",
                                        delivery_identity["delivery_attempt_id"],
                                        uncertain and isinstance(pending_id, str),
                                    ),
                                }
                            )
                            await _relay_persist(conversation_store, session_id, error_item)
                        elif (
                            isinstance(error_item.data, ErrorData)
                            and _failed_event_undelivered(event)
                            and isinstance(raw_input_stable_id, str)
                            and re.fullmatch(r"[0-9a-f]{32}", raw_input_stable_id)
                        ):
                            error_item = error_item.model_copy(
                                update={
                                    "stable_id": uuid.uuid5(
                                        uuid.NAMESPACE_URL,
                                        f"codex-native-refusal:{session_id}:{raw_input_stable_id}",
                                    ).hex
                                }
                            )
                            # The stable id already deduplicates this attempt.
                            # Payload-based error suppression could hide a
                            # second refused attempt with the same text.
                            await _relay_persist(conversation_store, session_id, error_item)
                        else:
                            await _relay_persist_error_once(
                                conversation_store,
                                session_id,
                                error_item,
                            )

                    # Persist resource lifecycle events
                    # (session.resource.created / .deleted) emitted by
                    # agent-tool terminal launches/closes so reconnecting
                    # clients rediscover the resource in the snapshot.
                    # The live publish below already updates connected
                    # clients.
                    resource_item = _resource_event_item_from_sse(session_id, event)
                    if (
                        event.get("type") == "session.resource.deleted"
                        and event.get("resource_type") == "terminal"
                        and isinstance(event.get("resource_id"), str)
                    ):
                        from omnigent.server.terminal_agent_access import (
                            end_terminal_access_requests,
                        )

                        await end_terminal_access_requests(
                            session_id,
                            event["resource_id"],
                            event.get("instance_id"),
                            conversation_store,
                        )
                    if (
                        resource_item is not None
                        and event.get("persist_resource_event") is not False
                    ):
                        resource_data = resource_item.data
                        await _relay_persist(
                            conversation_store,
                            session_id,
                            resource_item,
                        )
                        # Self-heal the spin-up flag: a created terminal is
                        # authoritative proof the session is no longer
                        # "starting up", so clear it even if the runner's
                        # auto-create finally was skipped (e.g. hard kill
                        # between launch and clear). Only fire on a real
                        # state change to avoid redundant stream traffic.
                        if (
                            isinstance(resource_data, ResourceEventData)
                            and resource_data.event_type == "session.resource.created"
                            and resource_data.resource_type == "terminal"
                            and _session_terminal_pending_cache.get(session_id, False)
                        ):
                            _publish_terminal_pending(session_id, False)
                        if (
                            isinstance(resource_data, ResourceEventData)
                            and resource_data.event_type == "session.resource.deleted"
                            and resource_data.resource_type == "terminal"
                            and resource_data.resource_id == "terminal_claude_main"
                        ):
                            from omnigent.server.routes._sessions.subagent_reconciliation import (
                                invalidate_native_subagents_for_missing_parent_terminal,
                            )

                            invalidate_missing_terminal = (
                                invalidate_native_subagents_for_missing_parent_terminal
                            )
                            if runner_id is not None:
                                await invalidate_missing_terminal(
                                    parent_session_id=session_id,
                                    conversation_store=conversation_store,
                                    observed_runner_id=runner_id,
                                )

                    # Intelligent-model-router decision emitted by the runner's
                    # cost advisor at turn start. Persist as a display-only
                    # transcript item (arrival order = BEFORE the assistant
                    # output), then re-publish the live event carrying the
                    # store-assigned id so the live chip and a turn-start
                    # snapshot refetch dedup by the same id. Handled
                    # exclusively here (persist + publish + continue) so the
                    # raw, id-less runner event is not also forwarded below.
                    routing_item = _routing_decision_item_from_sse(event)
                    if routing_item is not None:
                        # Persist failure must NOT suppress the live chip
                        # (the owner's hard requirement: the pick shows the
                        # moment the turn starts). On a store error, log and
                        # still publish the live event — id-less, so a later
                        # snapshot can't dedup it, but a missing reload chip
                        # beats no chip at all.
                        try:
                            persisted = await asyncio.to_thread(
                                conversation_store.append, session_id, [routing_item]
                            )
                            _persisted_id: str | None = persisted[0].id if persisted else None
                        except Exception:  # noqa: BLE001
                            _logger.exception(
                                "Relay: routing_decision persist failed for session=%s; "
                                "publishing the live chip without a durable id",
                                session_id,
                                extra={"session_id": session_id},
                            )
                            _persisted_id = None
                        session_stream.publish(
                            session_id,
                            {
                                **event,
                                "item": {**event["item"], "id": _persisted_id},
                            },
                        )
                        continue

                    # Accumulate LLM token usage from the harness
                    # response so policy callables can read
                    # event["context"]["usage"]["total_cost_usd"].
                    if evt_type in _TERMINAL_RESPONSE_EVENT_TYPES:
                        _terminal_response = event.get("response")
                        if isinstance(_terminal_response, dict):
                            await _persist_relay_reported_model(
                                _terminal_response,
                                session_id,
                                conversation_store,
                            )
                    if evt_type in _TERMINAL_RESPONSE_EVENT_TYPES:
                        # Persist every terminal turn's usage (failed/stopped turns also made
                        # model calls) for policy callables and the subtree roll-up below.
                        await asyncio.to_thread(
                            _accumulate_session_usage,
                            event.get("response", {}),
                            session_id,
                            conversation_store,
                        )
                    if evt_type in _TERMINAL_RESPONSE_EVENT_TYPES:
                        _turn_status = evt_type.split(".", 1)[1]  # "completed" etc.
                        _latency_ms: float | None = None
                        if _turn_start_s is not None:
                            _latency_ms = (time.monotonic() - _turn_start_s) * 1000
                        _turn_start_s = None
                        _response = event.get("response")
                        _resp_usage = (
                            _response.get("usage") or {} if isinstance(_response, dict) else {}
                        )
                        _turn_in = _resp_usage.get("input_tokens")
                        _turn_out = _resp_usage.get("output_tokens")
                        _turn_cost = _resp_usage.get("cost_usd")
                        _turn_model: str | None = _resp_usage.get("model") or current_model or None
                        _tel_emit(
                            _TelTurnEndEvent(
                                installation_id=_get_installation_id(),
                                session_id=session_id,
                                anon_user_id=_tel_current_anon(),
                                # The relay task has no request to carry the
                                # header, and resolving the host would cost a
                                # read per turn end — so the field is skipped.
                                host_installation_id=None,
                                status=_turn_status,
                                latency_ms=_latency_ms,
                                model=_turn_model,
                                input_tokens=(int(_turn_in) if _turn_in is not None else None),
                                output_tokens=(int(_turn_out) if _turn_out is not None else None),
                                cost_usd=(
                                    float(_turn_cost)
                                    if isinstance(_turn_cost, (int, float))
                                    else None
                                ),
                            )
                        )
                        _context_payload: dict[str, Any] = {}
                        if evt_type == "response.completed":
                            _context_payload = await asyncio.to_thread(
                                persist_context_reading,
                                conversation_store,
                                session_id,
                                _resp_usage,
                            )
                        if evt_type == "response.completed" or _resp_usage:
                            # Push the server-computed cost AND token breakdown
                            # to the web client's session indicator, rolled up
                            # over the spawn subtree. The session's own event
                            # carries its SUBTREE total (this conversation + its
                            # sub-agents), and each ancestor gets its own subtree
                            # total on its own stream — so a supervisor's badge
                            # includes its sub-agents and a parent updates live
                            # when a relay sub-agent spends. Mirrors the native
                            # path (_persist_external_session_usage); the roll-up
                            # was wired for native only, but relay agents (e.g.
                            # claude-sdk) need it too. Cost is included only when
                            # priced; the token breakdown rides along whenever any
                            # bucket is recorded (so an unpriced session still
                            # surfaces tokens). context_tokens/window ride on the
                            # same event so the ring updates live. Threaded: store
                            # reads + SSE fan-out.
                            # One tree load (which resolves the root with one
                            # row read) serves both the subtree sum and the
                            # ancestor publish below.
                            _subtree_usage, _usage_tree = await asyncio.to_thread(
                                load_session_usage_and_tree,
                                session_id,
                                conversation_store,
                            )
                            _subtree_cost = _priced_cost_for_display(_subtree_usage)
                            _usage_by_model = _usage_by_model_for_display(_subtree_usage)
                            if (
                                _subtree_cost is not None
                                or _usage_by_model is not None
                                or _context_payload
                            ):
                                _usage_payload: dict[str, Any] = {
                                    "type": "session.usage",
                                    "conversation_id": session_id,
                                    **_context_payload,
                                }
                                if _subtree_cost is not None:
                                    _usage_payload["total_cost_usd"] = _subtree_cost
                                if cost_display_hidden():
                                    _usage_payload["cost_hidden"] = True
                                if _usage_by_model is not None:
                                    _usage_payload["usage_by_model"] = _usage_by_model
                                _usage_event = SessionUsageEvent(**_usage_payload).model_dump(
                                    exclude_unset=True
                                )
                                session_stream.publish(session_id, _usage_event)
                                # Ancestors' badges only move on cost/usage, not a
                                # context-only publish — keep the roll-up gated.
                                if _subtree_cost is not None or _usage_by_model is not None:
                                    await asyncio.to_thread(
                                        _publish_ancestor_subtree_costs,
                                        _usage_tree,
                                        session_id,
                                    )

                    failed_response = event.get("response")
                    if (
                        evt_type == "response.failed"
                        and current_response_id is None
                        and not (isinstance(failed_response, dict) and failed_response.get("id"))
                        and _failed_event_undelivered(event)
                    ):
                        continue

                    # Reset the turn-scoped response_id on any
                    # terminal event so it doesn't leak to the
                    # next turn.
                    if evt_type in _TERMINAL_RESPONSE_EVENT_TYPES:
                        current_response_id = None

                    # Patch the live event's response_id for
                    # function_call_output items whose call_id maps
                    # to a known function_call response_id. This
                    # ensures the web UI's block stream pairs the
                    # tool result with its call in the same bubble.
                    if (
                        evt_type == "response.output_item.done"
                        and isinstance(event.get("item"), dict)
                        and event["item"].get("type") == "function_call_output"
                    ):
                        _live_cid = event["item"].get("call_id")
                        if isinstance(_live_cid, str) and _live_cid in tool_call_response_ids:
                            event = {
                                **event,
                                "item": {
                                    **event["item"],
                                    "response_id": tool_call_response_ids[_live_cid],
                                },
                            }
                    if evt_type == "response.elicitation_request":
                        from omnigent.server.child_approvals import publish_request

                        # Only the server stamps offers. Reconnects adopt a live
                        # indexed stamp; a runner cannot choose its answerer.
                        event = {**event, "params": {**event.get("params", {})}}
                        event["params"].pop("triage", None)
                        await publish_request(session_id, event, conversation_store)
                        continue
                    if evt_type == "response.elicitation_resolved":
                        from omnigent.server.child_approvals import card_lock

                        elicitation_id = event.get("elicitation_id")
                        if isinstance(elicitation_id, str) and elicitation_id:
                            async with card_lock(session_id, elicitation_id):
                                _publish_elicitation_resolved(
                                    session_id,
                                    elicitation_id,
                                    action=event.get("action"),
                                    reason=event.get("reason"),
                                )
                                await asyncio.to_thread(
                                    _publish_elicitation_resolved_to_ancestors,
                                    conversation_store,
                                    session_id,
                                    elicitation_id,
                                    event.get("action"),
                                    reason=event.get("reason"),
                                )
                        else:
                            session_stream.publish(session_id, event)
                        continue
                    session_stream.publish(session_id, event)

            # Treat a bare EOF without ``[DONE]`` as a tunnel drop.
            # Route it through the existing bounded recovery path.
            raise _RelayTransportLost(
                intentional=(
                    runner_id is not None
                    and _intentional_stop_sessions.get(session_id) == runner_id
                ),
                stream_ready=heartbeat_seen,
            )

    except (httpx.HTTPError, ConnectionError) as exc:
        if isinstance(exc, httpx.HTTPStatusError):
            _logger.warning(
                "Relay: runner GET /stream rejected for session=%s with HTTP %s",
                session_id,
                exc.response.status_code,
                extra=debug_event(
                    "runner_stream_http_rejected",
                    session_id=session_id,
                    http_status=exc.response.status_code,
                ),
            )
        # WSTunnelTransport raises bare ConnectionError on tunnel close;
        # treat the same as HTTPError. The finally below consumes the
        # intentional-stop marker, so snapshot it now for the supervisor's
        # retry-vs-quiet-exit decision.
        raise _RelayTransportLost(
            intentional=(
                runner_id is not None and _intentional_stop_sessions.get(session_id) == runner_id
            ),
            stream_ready=heartbeat_seen,
        ) from exc
    except asyncio.CancelledError:
        raise
    finally:
        _logger.info(
            "Relay: task exiting for session=%s",
            session_id,
            extra=debug_event("runner_stream_closed", session_id=session_id),
        )
        # Drop any in-flight assistant-text entry so a relay that exits
        # WITHOUT a terminal turn event (runner death / tunnel drop
        # mid-turn, or a rebind cancellation) can't strand it forever.
        # Normal turn-ends already clear via record_publish.
        inflight_text.discard(session_id)
        turn_activity.discard(session_id)
        # The intentional-stop marker is consumed by the disconnect handler
        # above on the expected path; discard it here too so a relay that
        # exits some other way (clean [DONE], rebind cancellation) can't
        # leave a stale marker to swallow a later genuine disconnect on the
        # reused per-session relay task.
        if _intentional_stop_sessions.get(session_id) == runner_id:
            _intentional_stop_sessions.pop(session_id, None)
        # Relay ended (runner dropped/rebound): re-discover runner-backed
        # snapshot overlays next time. Cancel in-flight fetches so they can't
        # land stale values from the dead runner; the model catalog is only
        # marked stale so the picker keeps serving it while the session sleeps.
        _invalidate_runner_backed_snapshot_state(
            session_id, cancel_inflight=True, drop_model_options=False
        )


def _ensure_runner_relay(
    session_id: str,
    runner_id: str | None,
    runner_client: httpx.AsyncClient | None,
    conversation_store: ConversationStore | None = None,
    *,
    conversation: Conversation | None = None,
) -> _RelayHandle | None:
    """
    Start (or replace) the SSE relay for ``session_id``.

    No-op when a healthy relay is already bound to ``runner_id``.
    When the bound runner changes (last-write-wins PATCH-rebind),
    the stale relay is cancelled and a fresh one is created
    against the new runner.

    :param session_id: Session/conversation identifier,
        e.g. ``"conv_abc123"``.
    :param runner_id: Runner id the new relay subscribes to,
        e.g. ``"runner_abc123"``. ``None`` skips relay
        (in-process path with no runner binding).
    :param runner_client: HTTP client pointed at ``runner_id``.
        ``None`` skips relay.
    :param conversation_store: Store for persisting items from
        the runner's SSE stream. ``None`` disables persistence.
    :param conversation: Row already read by the caller. Its known status
        is retained as a fallback for this runner binding, outside the live cache.
    :returns: The active relay handle, or ``None`` when no runner is
        bound.
    """
    if runner_client is None or runner_id is None:
        _logger.info(
            "Relay: skipping for session=%s (runner_client=%s, runner_id=%s)",
            session_id,
            runner_client is not None,
            runner_id,
            extra={"session_id": session_id},
        )
        return None
    stopped_runner_id = _intentional_stop_sessions.get(session_id)
    if stopped_runner_id is not None and stopped_runner_id != runner_id:
        _intentional_stop_sessions.pop(session_id, None)
    existing = _runner_relay_tasks.get(session_id)
    if existing is not None:
        if existing.runner_id == runner_id and not existing.task.done():
            _logger.info(
                "Relay: reusing existing for session=%s runner=%s",
                session_id,
                runner_id,
                extra={"session_id": session_id},
            )
            return existing  # same runner, healthy task
        _logger.info(
            "Relay: replacing stale for session=%s (old_runner=%s done=%s)",
            session_id,
            existing.runner_id,
            existing.task.done(),
            extra={"session_id": session_id},
        )
        if not existing.task.done():
            existing.task.cancel()  # stale binding; replace
    else:
        _logger.info(
            "Relay: creating new for session=%s runner=%s",
            session_id,
            runner_id,
            extra={"session_id": session_id},
        )
    from omnigent.server.child_session_recovery import is_parent_owned_subagent

    ready = asyncio.Event()
    # Runtime callers always supply a store. ``None`` is retained for
    # heartbeat-only relay readiness tests that never emit persistable frames.
    relay_store = cast(ConversationStore, conversation_store)
    with scheduled_run_scope(None, session_id=session_id), runner_log_scope(session_id, runner_id):
        task = asyncio.create_task(
            _relay_runner_stream(
                session_id,
                runner_client,
                relay_store,
                ready,
                runner_id=runner_id,
            ),
            name=f"runner-relay-{session_id}",
        )
    # A heartbeat-only stream may never repeat the pre-handoff idle edge.
    # Retain only immutable status metadata for this relay's lifetime.
    status_snapshot = (
        _RelayStatusSnapshot(
            live_status=conversation.live_status,
            kind=conversation.kind,
            parent_conversation_id=conversation.parent_conversation_id,
            runner_id=runner_id,
            host_id=conversation.host_id,
            updated_at=conversation.updated_at,
            parent_owned=is_parent_owned_subagent(conversation),
        )
        if conversation is not None
        and conversation.id == session_id
        and conversation.runner_id == runner_id
        and conversation.live_status is not None
        and conversation.live_status in {"idle", "running", "waiting", "failed"}
        else None
    )
    handle = _RelayHandle(
        runner_id=runner_id, task=task, ready=ready, status_snapshot=status_snapshot
    )
    _runner_relay_tasks[session_id] = handle

    def _on_done(t: asyncio.Task[None]) -> None:
        # Clear our slot only if it still holds this task — a
        # later rebind may have replaced us.
        current = _runner_relay_tasks.get(session_id)
        if current is not None and current.task is t:
            _runner_relay_tasks.pop(session_id, None)
            # A deny marker is only consumable by this relay's flushes;
            # drop any leftover so the (unbounded) marker dict cannot
            # leak entries for relays that died before their terminal
            # flush. A replacement relay re-records on the next verdict.
            _llm_response_denied_turns.pop(session_id, None)

    task.add_done_callback(_on_done)
    return handle


async def _ensure_runner_relay_ready(*args: Any, **kwargs: Any) -> _RelayHandle | None:
    """Call-time proxy so a facade patch of this symbol is honored here."""
    from omnigent.server.routes import sessions as _facade

    return await _facade._ensure_runner_relay_ready(*args, **kwargs)


async def _ensure_runner_relay_ready_impl(
    session_id: str,
    runner_id: str | None,
    runner_client: httpx.AsyncClient | None,
    conversation_store: ConversationStore | None = None,
    *,
    conversation: Conversation | None = None,
) -> _RelayHandle | None:
    """
    Start the runner SSE relay and wait for its subscription ack.

    The runner stream has no replay buffer. For item events, Omnigent must
    subscribe to runner output before it forwards the input event; a
    fast harness can otherwise complete before Omnigent is listening, leaving
    the user with an apparently successful empty response.

    :param session_id: Session/conversation identifier,
        e.g. ``"conv_abc123"``.
    :param runner_id: Runner id the relay should bind to, e.g.
        ``"runner_abc123"``. ``None`` skips relay setup.
    :param runner_client: HTTP client pointed at ``runner_id``.
        ``None`` skips relay setup.
    :param conversation_store: Store for persisting relayed items.
    :param conversation: Row already read by the caller, retained as a
        disconnect-status fallback by the relay.
    :returns: The active relay handle, or ``None`` when no runner is
        bound.
    :raises OmnigentError: If the relay cannot observe the
        runner stream's ready heartbeat before the timeout.
    """
    handle = _ensure_runner_relay(
        session_id,
        runner_id,
        runner_client,
        conversation_store,
        conversation=conversation,
    )
    if handle is None or handle.ready.is_set():
        return handle
    try:
        await asyncio.wait_for(
            handle.ready.wait(),
            timeout=_RUNNER_RELAY_READY_TIMEOUT_S,
        )
    except TimeoutError as exc:
        if handle.task.done():
            raise OmnigentError(
                "Runner stream relay exited before becoming ready",
                code=ErrorCode.RUNNER_UNAVAILABLE,
            ) from exc
        raise OmnigentError(
            "Timed out waiting for runner stream relay to subscribe",
            code=ErrorCode.RUNNER_UNAVAILABLE,
        ) from exc
    # The runner just acknowledged this session's stream. A session bound after
    # the tunnel connected has no ``runner_last_seen`` until the next ping; stamp
    # it here so a server recycle in that window cannot read it as orphaned.
    if runner_id is not None:
        session_live_state.touch_runner_liveness([runner_id])
    return handle


async def _register_policy_elicitation(
    session_id: str,
    result: PolicyResult,
    arguments_preview: str,
    conversation_store: ConversationStore,
    *,
    tool_name: str | None = None,
    tool_input: dict[str, Any] | None = None,
    ask_timeout_s: float = 86400,
) -> str:
    """
    Publish an elicitation request event on the session stream.

    Approval state lives on the runner (in-memory
    ``_pending_approvals`` dict). The server just publishes the
    ``response.elicitation_request`` SSE event so the client
    sees the approval prompt, and returns the elicitation_id
    so the runner can key its Future on it.

    :param session_id: Session/conversation identifier,
        e.g. ``"conv_abc123"``.
    :param result: The :class:`PolicyResult` with action=ASK,
        carrying the reason and deciding_policy fields.
    :param arguments_preview: Truncated argument string for
        the elicitation UI preview (max ~1024 chars).
    :param conversation_store: Store used to mirror child-session
        prompts into ancestor streams.
    :returns: The generated elicitation id,
        e.g. ``"elicit_a1b2c3..."``.
    """
    elicitation_id = f"elicit_{secrets.token_hex(16)}"
    elicitation = ElicitationRequest(
        message=result.reason or "Approval required",
        requested_schema={},
        phase=Phase.TOOL_CALL.value,
        policy_names=result.deciding_policies or ["unknown"],
        content_preview=arguments_preview[:1024],
    )
    # Approval state lives on the runner (in-memory
    # _pending_approvals dict of elicitation_id → Future).
    # The server just publishes the elicitation SSE event and
    # returns the elicitation_id. The runner parks on the
    # Future; the client's approval event is forwarded to the
    # runner which resolves it. No server-side state needed.
    _elicit_event = build_elicitation_request_event(
        elicitation_id, elicitation, session_id=session_id
    )
    from omnigent.server.host_restart_approval import restart_card_fields

    _elicit_event["params"].update(
        await restart_card_fields(
            session_id, elicitation_id, tool_name, tool_input, conversation_store
        )
    )
    from omnigent.server.terminal_agent_access import terminal_access_card_fields

    _elicit_event["params"].update(
        await terminal_access_card_fields(
            session_id, elicitation_id, tool_name, tool_input, conversation_store, ask_timeout_s
        )
    )
    session_stream.publish(session_id, _elicit_event)
    await asyncio.to_thread(
        _publish_elicitation_request_to_ancestors,
        conversation_store,
        session_id,
        _elicit_event,
    )
    return elicitation_id


def _policy_evaluation_lock(session_id: str) -> asyncio.Lock:
    """Return the lock serializing policy state updates for one session."""
    lock = _policy_evaluation_locks.get(session_id)
    if lock is None:
        lock = asyncio.Lock()
        _policy_evaluation_locks[session_id] = lock
    return lock


async def _evaluate_policy_with_fresh_engine(
    session_id: str,
    spec: AgentSpec,
    conversation_store: ConversationStore,
    conv: Conversation,
    ctx: EvaluationContext,
) -> tuple[PolicyEngine, PolicyResult]:
    """Build and evaluate atomically against persisted policy state."""
    async with _policy_evaluation_lock(session_id):
        engine = await asyncio.to_thread(
            _build_policy_engine_from_spec, spec, session_id, conversation_store, conv
        )
        return engine, await engine.evaluate(ctx)


async def _evaluate_tool_call_policy(
    session_id: str,
    conv: Conversation,
    body: SessionEventInput,
    conversation_store: ConversationStore,
    agent_store: AgentStore,
    _runner_router: RunnerRouter | None,
    *,
    actor: dict[str, str] | None = None,
) -> dict[str, Any] | None:
    harness = await asyncio.to_thread(_resolve_harness, conv, agent_store=agent_store)
    from omnigent.server.permission_tiers import TIER_HARNESSES

    if harness is not None and harness in TIER_HARNESSES:
        from omnigent.permission_tiers import (
            Verdict,
            format_denial_reason,
            format_tier_denial,
        )
        from omnigent.server.permission_gate import (
            authorize_permission_call,
            inspect_permission_call,
        )
        from omnigent.server.permission_tiers import read_permission_state

        session_tier = read_permission_state(conv.labels, harness=harness).tier
        name = body.data.get("name")
        arguments = body.data.get("arguments")
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments)
            except ValueError:
                arguments = None
        if not isinstance(name, str) or not isinstance(arguments, dict):
            _logger.warning(
                "Permission tier tool eval received malformed args for session=%s; allowing",
                session_id,
            )
            return await _evaluate_independent_tool_call_policy(
                session_id,
                conv,
                body,
                conversation_store,
                agent_store,
                _runner_router,
                actor=actor,
            )
        inspection = await inspect_permission_call(
            conv,
            harness=harness,
            name=name,
            arguments=arguments,
            call_id=body.data.get("call_id"),
            runner_router=_runner_router,
        )
        if inspection.decision.action == Verdict.DENY:
            return {
                "verdict": "deny",
                "reason": format_tier_denial(inspection.decision, tier=session_tier),
            }
        independent = await _evaluate_independent_tool_call_policy(
            session_id,
            conv,
            body,
            conversation_store,
            agent_store,
            _runner_router,
            actor=actor,
            blocking=True,
        )
        if independent is not None:
            if independent.get("verdict") == "deny":
                policy_name = independent.get("deciding_policy")
                return {
                    **independent,
                    "reason": format_denial_reason(
                        "policy",
                        str(independent.get("reason") or "Policy denied this tool call."),
                        detail=policy_name
                        if isinstance(policy_name, str) and policy_name
                        else None,
                    ),
                }
            return independent
        decision = await authorize_permission_call(
            inspection,
            request=None,
            harness=harness,
            arguments=arguments,
            conversation_store=conversation_store,
            runner_router=_runner_router,
        )
        if decision.action != Verdict.ALLOW:
            return {"verdict": "deny", "reason": format_tier_denial(decision, tier=session_tier)}
        return None
    return await _evaluate_independent_tool_call_policy(
        session_id, conv, body, conversation_store, agent_store, _runner_router, actor=actor
    )


async def _evaluate_independent_tool_call_policy(
    session_id: str,
    conv: Conversation,
    body: SessionEventInput,
    conversation_store: ConversationStore,
    agent_store: AgentStore,
    _runner_router: RunnerRouter | None,
    *,
    actor: dict[str, str] | None = None,
    blocking: bool = False,
) -> dict[str, Any] | None:
    """
    Evaluate a tool call against TOOL_CALL phase policy rules.

    Pure evaluation — does NOT persist the event. Returns
    ``None`` on ALLOW. Returns a verdict dict on DENY or ASK.

    :param session_id: Session/conversation identifier,
        e.g. ``"conv_abc123"``.
    :param conv: The session's :class:`Conversation` entity.
    :param body: The validated ``function_call`` event with
        ``evaluate_policy: true``.
    :param conversation_store: Store for label state.
    :param agent_store: Store for agent spec lookups.
    :param runner_router: Unused, kept for signature
        consistency.
    :param actor: Authenticated principal, e.g.
        ``{"run_as": "alice@example.com"}``. ``None`` when
        identity is unknown.
    :returns: ``None`` on ALLOW (fall through). Verdict dict
        on DENY/ASK.
    """

    tool_name = body.data.get("name")
    if not tool_name or not isinstance(tool_name, str):
        raise OmnigentError(
            "function_call event with evaluate_policy requires a non-empty 'name' field in data",
            code=ErrorCode.INVALID_INPUT,
        )
    arguments_str = body.data.get("arguments", "{}")

    # Resolve agent spec + build engine off the event loop (blocking
    # DB/IO). Tool-call policy always evaluates (no guardrails skip).
    spec = await asyncio.to_thread(_load_agent_spec_for_session, conv, agent_store)
    if spec is None:
        return None
    try:
        args_payload = json.loads(arguments_str)
    except (ValueError, TypeError):
        args_payload = arguments_str

    ctx = EvaluationContext(
        phase=Phase.TOOL_CALL,
        content={"name": tool_name, "arguments": args_payload},
        tool_name=tool_name,
        actor=actor,
    )
    engine, result = await _evaluate_policy_with_fresh_engine(
        session_id, spec, conversation_store, conv, ctx
    )

    if result.action == PolicyAction.ALLOW:
        if result.set_labels:
            await asyncio.to_thread(engine.apply_label_writes, result.set_labels)
        return None

    if result.action == PolicyAction.DENY:
        if result.set_labels:
            await asyncio.to_thread(engine.apply_label_writes, result.set_labels)
        deny_body: dict[str, Any] = {
            "verdict": "deny",
            "reason": result.reason or "Denied by policy",
        }
        if result.deciding_policy is not None:
            deny_body["deciding_policy"] = getattr(result.deciding_policy, "name", None) or str(
                result.deciding_policy
            )
        return deny_body

    if blocking:
        params = ElicitationRequestParams(
            mode="form",
            message=result.reason or "Approval required",
            requestedSchema=None,
            url=None,
            phase=Phase.TOOL_CALL.value,
            policy_name=result.deciding_policy or "unknown",
            content_preview=arguments_str[:4096],
        )
        approval = await _publish_and_wait_for_harness_elicitation(
            None,
            session_id=session_id,
            params=params,
            timeout_s=float(resolve_ask_timeout(engine, result)),
            conversation_store=conversation_store,
            tool_name=tool_name,
            tool_input=args_payload if isinstance(args_payload, dict) else None,
        )
        if approval is None or approval.action != "accept":
            reason = (approval.content or {}).get("reason") if approval is not None else None
            ask_deny_body: dict[str, Any] = {
                "verdict": "deny",
                "reason": reason or result.reason or "Approval was not granted",
            }
            if result.deciding_policy is not None:
                ask_deny_body["deciding_policy"] = getattr(
                    result.deciding_policy, "name", None
                ) or str(result.deciding_policy)
            return ask_deny_body
        if result.set_labels:
            await asyncio.to_thread(engine.apply_label_writes, result.set_labels)
        if result.state_updates:
            await asyncio.to_thread(
                engine.apply_state_updates, result.state_updates, approved=True
            )
        return None

    # ASK — publish elicitation event. Approval state lives
    # on the runner (_pending_approvals dict).
    try:
        elicitation_id = await _register_policy_elicitation(
            session_id=session_id,
            result=result,
            arguments_preview=arguments_str,
            conversation_store=conversation_store,
            tool_name=tool_name,
            tool_input=args_payload if isinstance(args_payload, dict) else None,
            ask_timeout_s=float(resolve_ask_timeout(engine, result)),
        )
    except OmnigentError as exc:
        return {"verdict": "deny", "reason": exc.message}
    # The deciding policy's writes (e.g. a cost-budget checkpoint via
    # ``state_updates``) must land ONLY on approve. This relay path returns
    # ``pending`` and the verdict arrives later off-request, so stash them to
    # apply when the matching ``approval`` resolves with accept (see
    # _apply_pending_policy_ask_writes). The native path applies these inline
    # in _hold_native_ask_gate; without this, a relay/non-native session's
    # checkpoint is never recorded and the ASK re-prompts every tool call.
    # Always store an entry even when there are no deferred writes —
    # the MCP retry path checks the pending map to verify the
    # elicitation was genuinely issued by the server.
    _pending_policy_ask_writes[elicitation_id] = _PendingPolicyAskWrites(
        state_updates=result.state_updates,
        set_labels=result.set_labels,
        reviewed_arguments=args_payload if isinstance(args_payload, dict) else None,
        mcp_call_identity=(session_id, tool_name, (actor or {}).get("run_as"), None),
    )
    return {
        "verdict": "pending",
        "elicitation_id": elicitation_id,
        # Spec-resolved approval window; the runner's park honors it.
        "ask_timeout": resolve_ask_timeout(engine, result),
    }


async def _evaluate_input_policy(
    request: Request | None,
    session_id: str,
    conv: Conversation,
    body: SessionEventInput,
    conversation_store: ConversationStore,
    agent_store: AgentStore,
    _runner_router: RunnerRouter | None,
    *,
    actor: dict[str, str] | None = None,
    file_store: FileStore | None = None,
    artifact_store: ArtifactStore | None = None,
) -> dict[str, Any] | None:
    """
    Evaluate a user message against REQUEST (input) phase policy rules.

    Does not persist the event. On ALLOW returns ``None`` (caller
    forwards the message). On DENY returns a verdict dict (caller does
    NOT forward). On ASK this function **parks for human approval**
    before returning: unlike the ``tool_call`` phase — where the runner
    parks via ``wait_for_user_approval`` — the REQUEST phase has no
    runner in the loop yet (the message hasn't been forwarded), so the
    approval gate must live here. It reuses :func:`_hold_native_ask_gate`
    (the same server-side park the native ``tool_call`` gate uses):
    accept collapses to ALLOW (``None``, forward the message), while
    decline / timeout collapses to a DENY verdict (fail-closed).

    :param request: The active FastAPI request, threaded to
        :func:`_hold_native_ask_gate` for upstream-disconnect detection
        while parked on an ASK. ``None`` when no one waits on this input,
        such as a timer's wake: an ASK then denies, as no one can approve it.
    :param session_id: Session/conversation identifier,
        e.g. ``"conv_abc123"``.
    :param conv: The session's :class:`Conversation` entity.
    :param body: The validated ``message`` event.
    :param conversation_store: Store for label state.
    :param agent_store: Store for agent spec lookups.
    :param _runner_router: Unused, kept for signature
        consistency.
    :param actor: Authenticated principal, e.g.
        ``{"run_as": "alice@example.com"}``. ``None`` when
        identity is unknown.
    :returns: ``None`` on ALLOW or an approved ASK (fall through to the
        forward path). A verdict dict ``{"verdict": "deny", "reason":
        ...}`` on DENY or a declined / timed-out ASK.
    """

    user_text = _extract_user_text_from_event(body)
    # A message with a text attachment (e.g. an uploaded CSV) may carry no typed
    # text — those ``input_file`` blocks are decoded below and must not be skipped
    # here. ``content`` being a list is the cheap precondition for that; the
    # actual (blocking) decode is deferred until after the policy-skip check.
    raw_content_blocks = body.data.get("content")
    content_blocks = (
        [block for block in raw_content_blocks if isinstance(block, dict)]
        if isinstance(raw_content_blocks, list)
        else []
    )
    has_content_blocks = bool(content_blocks)
    if not user_text and not has_content_blocks:
        return None

    # Resolve the agent spec off the event loop (blocking DB + cold-cache
    # bundle fetch). Spec only, so the cheap skip check below runs before
    # the more expensive engine build.
    spec = await asyncio.to_thread(_load_agent_spec_for_session, conv, agent_store)
    if spec is None:
        return None
    # Skip only when there are no agent guardrails AND no server-wide
    # default policies AND no session policies. Without this, default/
    # session policies (e.g. deny_pii_in_llm_request added via the UI)
    # are silently skipped for agents without a guardrails: YAML block.
    if not spec.guardrails and not get_caps().default_policies and get_policy_store() is None:
        return None

    # Text-like attachments (e.g. an uploaded CSV) arrive as ``input_file`` blocks
    # base64-inlined straight to the model — they are NOT part of ``user_text`` and
    # would otherwise reach the LLM unscanned. Decode their text here so
    # request-phase policies (e.g. deny_pii_in_llm_request) scan the attachment
    # content too. Deferred until after the skip check so a no-policy agent never
    # pays the artifact fetch. Best-effort; only runs when stores are wired.
    attachments: list[dict[str, str]] = []
    if has_content_blocks and file_store is not None and artifact_store is not None:
        from omnigent.runtime.content_resolver import extract_text_attachments

        attachments = await asyncio.to_thread(
            extract_text_attachments,
            content_blocks,
            file_store,
            artifact_store,
            session_id=session_id,
        )
    if not user_text and not attachments:
        return None
    # Structured request content ({"user_content", "attachments"}) so policies
    # can reason about attachments per-file instead of a merged string.
    request_content = {"user_content": user_text, "attachments": attachments}

    ctx = EvaluationContext(
        phase=Phase.REQUEST,
        content=request_content,
        tool_name=None,
        actor=actor,
    )
    engine, result = await _evaluate_policy_with_fresh_engine(
        session_id, spec, conversation_store, conv, ctx
    )

    if result.action == PolicyAction.ALLOW:
        if result.set_labels:
            await asyncio.to_thread(engine.apply_label_writes, result.set_labels)
        return None

    if result.action == PolicyAction.DENY:
        if result.set_labels:
            await asyncio.to_thread(engine.apply_label_writes, result.set_labels)
        return {
            "verdict": "deny",
            "reason": result.reason or "Denied by policy",
        }

    # ASK — park server-side for human approval. The REQUEST phase has no
    # runner-side approval round-trip (the message has not been forwarded to
    # a runner yet, so nothing would park on a "pending" verdict — it would
    # collapse to a silent deny). Hold the gate here exactly like the native
    # tool_call path: _hold_native_ask_gate publishes the approval card,
    # awaits the human verdict on a server-side Future, and applies the
    # deciding policy's writes only on accept (POLICIES.md §7.2). Accept ->
    # ALLOW (fall through to forward the message); decline / timeout ->
    # DENY (fail-closed).
    if request is None:
        return {
            "verdict": "deny",
            "reason": f"{result.reason or 'Approval required'} (no one can approve this wake)",
        }
    approval_started = time.monotonic()
    try:
        approved = await _hold_native_ask_gate(
            request,
            session_id=session_id,
            phase=Phase.REQUEST,
            data=body.data,
            engine=engine,
            result=result,
            conversation_store=conversation_store,
        )
    except ElicitationDeclinedError as exc:
        return {
            "verdict": "deny",
            "reason": exc.args[0] or "Denied by policy",
        }
    finally:
        waited = max(0.0, time.monotonic() - approval_started)
        if isinstance(request, Request):
            request.state.input_approval_wait_seconds = (
                getattr(request.state, "input_approval_wait_seconds", 0.0) + waited
            )
        body.data["_input_approval_wait_seconds"] = (
            body.data.get("_input_approval_wait_seconds", 0.0) + waited
        )
    if approved:
        return None
    return {
        "verdict": "deny",
        "reason": result.reason or "Denied by policy",
    }


async def _post_system_message(
    session_id: str,
    text: str,
    *,
    conversation_store: ConversationStore,
    runner_router: RunnerRouter | None,
    agent_store: AgentStore | None = None,
    confirm_delivery: bool = False,
    image_ids: list[str] | None = None,
    card_answer_wake: _CardAnswerWake | None = None,
) -> bool:
    """
    Deliver a synthetic ``[System: …]`` user message to a session's runner.

    Posts to the session's ``POST /v1/sessions/{id}/events`` — the same
    path the runner's terminal-completion wake uses, so it starts a
    continuation turn (idle session) or coalesces with pending input
    (busy session). Best-effort: a missing session, missing runner, or
    transport error is logged and swallowed (a dropped message is no
    worse than the pre-fix baseline), but the *outcome* is reported back
    so callers can retry or release a debounce.

    :param session_id: Session id to inject into, e.g.
        ``"conv_parent123"``.
    :param text: The ``[System: …]`` text to inject.
    :param conversation_store: Used to load the :class:`Conversation`
        and persist the synthetic user message item.
    :param runner_router: Router used to resolve the session's bound
        runner. ``None`` in in-process setups (the runtime singleton is
        consulted as a fallback).
    :param agent_store: Resolves the session agent's current bundle, so a
        reinstall since its last turn reaches this wake turn too.
    :param confirm_delivery: Wait for Claude's injection result before settling
        an async card verdict, rather than accepting a queued turn as delivered.
    :param card_answer_wake: Allow one host recovery for a saved question answer.
    :returns: ``True`` when the message was dispatched to the runner;
        ``False`` when delivery could not happen (session gone, no runner
        bound, or the forward raised a transport error).
    """
    conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
    if conv is None:
        # Session vanished between publish and delivery (cascading-delete race).
        _logger.debug(
            "system message: session %s missing; dropping message",
            session_id,
        )
        return False
    from omnigent.server.session_succession import committed_claude_transfer

    if card_answer_wake is not None and committed_claude_transfer(conv):
        return False
    if card_answer_wake is not None and not _can_wake_for_card_answer(conv):
        return False
    runner_client = await _get_runner_client(session_id, runner_router)
    initialize_woken_runner = card_answer_wake is not None and card_answer_wake.attempted
    if (
        runner_client is None
        and card_answer_wake is not None
        and card_answer_wake.app_state is not None
        and not card_answer_wake.attempted
    ):
        app_state = card_answer_wake.app_state
        host_registry = getattr(app_state, "host_registry", None)
        if (
            conv.host_id is not None
            and session_id not in _intentional_stop_sessions
            and host_registry is not None
            and host_registry.get(conv.host_id) is not None
        ):
            runner_client, conv = await ensure_runner_connected(
                session_id=session_id,
                conv=conv,
                app_state=app_state,
                conversation_store=conversation_store,
                runner_router=runner_router,
                raise_host_refusal=True,
                card_answer_wake=card_answer_wake,
            )
            initialize_woken_runner = True
    if runner_client is None:
        # WARNING (not DEBUG): an unbound session is the transient-miss case
        # retried by callers — surface it rather than burying it as routine.
        _logger.warning(
            "system message: no runner bound for session %s; dropping message",
            session_id,
        )
        return False
    if card_answer_wake is not None and initialize_woken_runner:
        if not _can_wake_for_card_answer(conv):
            return False
        await _ensure_runner_session_initialized(
            session_id,
            conv,
            runner_client,
            conversation_store,
            initializer=getattr(card_answer_wake.app_state, "runner_session_initializer", None),
            suppress_recovery_turn=True,
            trigger="card_answer",
        )
    # Ensure the session's SSE relay is live so the wake turn's output is
    # persisted (parity with post_event).
    _ensure_runner_relay(
        session_id,
        conv.runner_id,
        runner_client,
        conversation_store,
        conversation=conv,
    )
    if image_ids:
        from omnigent.runtime import get_artifact_store, get_file_store

        file_store = get_file_store()
        artifact_store = get_artifact_store()
        if file_store is None or artifact_store is None:
            return False
        attachment_blocks = await asyncio.to_thread(
            _question_card_attachment_blocks,
            image_ids,
            session_id=session_id,
            file_store=file_store,
        )
    else:
        file_store = None
        artifact_store = None
        attachment_blocks = []
    body = SessionEventInput(
        type="message",
        data={
            "role": "user",
            "content": [
                {"type": "input_text", "text": text},
                *attachment_blocks,
            ],
            "runtime_notice": True,
        },
    )
    if confirm_delivery:
        body.data["confirm_delivery"] = True
    elif card_answer_wake is None:
        body.data["_runtime_notice"] = True
    agent = (
        await asyncio.to_thread(agent_store.get, conv.agent_id)
        if agent_store is not None and conv.agent_id
        else None
    )
    marked_for_forward = False

    async def mark_for_forward() -> None:
        nonlocal marked_for_forward
        assert card_answer_wake is not None
        # If the process dies during the forward, recovery treats the answer
        # as possibly accepted. A definitive failure reopens it below.
        await asyncio.to_thread(
            conversation_store.update_detached_card,
            card_answer_wake.elicitation_id,
            state="settled",
        )
        marked_for_forward = True

    forward_options = {"before_forward": mark_for_forward} if card_answer_wake is not None else {}
    try:
        # None args: a system notice carries no agent/files/artifacts; the runner
        # recomputes has_mcp_servers from the session's cached spec.
        dispatch = await _dispatch_session_event_to_runner(
            session_id,
            conv,
            body,
            conversation_store,
            runner_client,
            agent_name=None,
            file_store=file_store,
            artifact_store=artifact_store,
            runner_router=runner_router,
            agent_revision=(
                mcp_selection_revision(agent.bundle_location, conv.labels)
                if agent is not None
                else None
            ),
            **forward_options,
        )
    except _NativeDeliveryUncertain:
        raise
    except Exception as exc:
        definite_failure = isinstance(exc, (httpx.HTTPError, HTTPException, OmnigentError))
        ambiguous_transport = isinstance(
            exc, (_NativeForwardReplyLost, httpx.TransportError)
        ) and (not isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)))
        if marked_for_forward and (not definite_failure or ambiguous_transport):
            raise _NativeDeliveryUncertain("The card answer forward did not settle.") from exc
        if not definite_failure:
            raise
        _logger.warning("system message POST failed for session=%s", session_id, exc_info=True)
        forwarded = False
    else:
        forwarded = dispatch.forwarded
    if not forwarded and marked_for_forward and card_answer_wake is not None:
        try:
            await asyncio.to_thread(
                conversation_store.update_detached_card,
                card_answer_wake.elicitation_id,
                state="answered",
            )
        except Exception as exc:
            raise _NativeDeliveryUncertain(
                "Could not reopen the card after a failed forward."
            ) from exc
    return forwarded


async def _wake_parent_for_blocked_child(
    parent_id: str,
    child: Conversation,
    notice: str,
    *,
    conversation_store: ConversationStore,
    runner_router: RunnerRouter | None,
    agent_store: AgentStore | None = None,
) -> bool:
    """
    Deliver a parent-wake notice when a sub-agent blocks on an approval.

    Delegates to :func:`_post_system_message`, which posts the
    ``[System: …]`` notice as a synthetic user message to the parent's
    ``POST /v1/sessions/{id}/events``. Best-effort: a missing parent,
    missing runner, or transport error is logged and swallowed, but the
    *outcome* is reported back so the notifier can release its per-block
    debounce and let a later publish retry rather than silencing the block.

    :param parent_id: Parent session id, e.g. ``"conv_parent123"``.
    :param child: The blocked child :class:`Conversation`; used only for its
        label/id in the notice and logs.
    :param notice: The ``[System: …]`` text to inject into the parent.
    :param conversation_store: Used to load the parent :class:`Conversation`
        and persist the synthetic user message item.
    :param runner_router: Router used to resolve the parent's bound
        runner. ``None`` in in-process setups (the runtime singleton is
        consulted as a fallback).
    :param agent_store: Resolves the parent agent's current bundle, so a
        reinstall since the parent's last turn reaches this wake turn too.
    :returns: ``True`` when the notice was dispatched to the parent's runner;
        ``False`` when delivery could not happen (parent gone, no runner bound,
        or the forward raised a transport error).
    """
    del child
    return await _post_system_message(
        parent_id,
        notice,
        conversation_store=conversation_store,
        runner_router=runner_router,
        agent_store=agent_store,
    )


def configure_subagent_block_notifier(
    conversation_store: ConversationStore,
    runner_router: RunnerRouter | None,
    agent_store: AgentStore | None = None,
    *,
    peer_message_store: PeerMessageStore | None = None,
    feature_flags: FeatureFlags | None = None,
) -> Callable[[], None]:
    """
    Install the parent-wake notifier on the elicitation publish path.

    Wires :class:`SubagentBlockNotifier` into
    :mod:`omnigent.runtime.pending_elicitations` so a sub-agent that
    blocks on an approval immediately wakes its immediate parent through
    the same ``/events`` ingest path the runner-side terminal-completion
    wake already uses (see
    :func:`_wake_parent_for_blocked_child`). Top-level sessions (no
    parent) are no-ops; multi-user safety is inherent because the wake
    is delivered to the recorded ``parent_conversation_id`` only, never
    fanned out to collaborators or unrelated sessions.

    :param conversation_store: Store used to resolve a child's
        ``parent_conversation_id`` and to persist the wake message.
    :param runner_router: Router used by the wake to reach the parent's
        bound runner. ``None`` in in-process setups.
    :param agent_store: Lets each wake name the parent agent's current bundle.
    :param peer_message_store: Durable peer store; with the peer feature on,
        the notifier routes a foreign-started turn's notices to its sender.
    :param feature_flags: Resolved feature snapshot; ``None`` resolves here.
    :returns: A callable that uninstalls the observer and cancels any
        in-flight wake futures. Call from the lifespan teardown.
    """
    from omnigent.runtime import pending_elicitations as _pending_elicitations
    from omnigent.runtime.subagent_block_notifier import SubagentBlockNotifier
    from omnigent.server.feature_flags import Feature, resolve_feature_flags
    from omnigent.server.routes.sessions.peer_child_turn import (
        foreign_turn_sender as _foreign_turn_sender,
    )

    loop = asyncio.get_running_loop()

    foreign_turn_sender: Callable[[Conversation], str | None] | None = None
    flags = feature_flags if feature_flags is not None else resolve_feature_flags()
    if flags.enabled(Feature.SESSION_PEER_MESSAGING) and peer_message_store is not None:

        def foreign_turn_sender(child: Conversation) -> str | None:
            """Resolve the peer sender of the child's active foreign turn."""
            return _foreign_turn_sender(conversation_store, peer_message_store, child)

    async def _wake_dispatch(parent_id: str, child: Conversation, notice: str) -> bool:
        """
        Deliver one wake notice (the notifier's injected dispatch).

        :param parent_id: Recipient session id.
        :param child: The blocked child :class:`Conversation`.
        :param notice: Pre-formatted ``[System: …]`` text.
        :returns: ``True`` when the notice reached the recipient's runner,
            ``False`` when it could not be delivered (so the notifier
            releases the debounce and a re-publish can retry).
        """
        return await _wake_parent_for_blocked_child(
            parent_id,
            child,
            notice,
            conversation_store=conversation_store,
            runner_router=runner_router,
            agent_store=agent_store,
        )

    notifier = SubagentBlockNotifier(
        conversation_store=conversation_store,
        wake_dispatch=_wake_dispatch,
        loop=loop,
        foreign_turn_sender=foreign_turn_sender,
    )
    _pending_elicitations.set_elicitation_observer(notifier.observe)

    def _uninstall() -> None:
        """Remove the observer and cancel any outstanding wake futures."""
        _pending_elicitations.set_elicitation_observer(None)
        notifier.close()

    return _uninstall


def _native_subagent_wrapper_labels(
    *,
    agent: Agent,
    sub_agent_name: str,
    agent_cache: AgentCache | None,
) -> dict[str, str]:
    """
    Resolve the terminal-first wrapper labels for a native-harness sub-agent.

    A sub-agent dispatched via ``sys_session_send`` whose own spec uses a
    native terminal harness (``claude-native`` / ``codex-native``) must
    render with the Chat/Terminal pill in the web UI, exactly like a
    top-level ``claude-native-ui`` / ``codex-native-ui`` wrapper session.
    The pill is gated on the conversation's ``omnigent.wrapper`` +
    ``omnigent.ui`` labels (see ``web`` ``TerminalFirstContext``), but
    the sub-agent create path never stamps them. This resolves the child
    sub-agent's spec from the parent bundle and returns the labels to stamp,
    or an empty dict when the sub-agent is not native (e.g. ``claude-sdk``).

    :param agent: The parent agent row, e.g. the ``polly`` orchestrator,
        whose bundle contains the sub-agent specs.
    :param sub_agent_name: The dispatched sub-agent's name, e.g.
        ``"claude_code"``.
    :param agent_cache: Cache for loading the parsed parent bundle. ``None``
        disables resolution (returns an empty dict).
    :returns: ``{wrapper_key: value, ui_key: "terminal"}`` for a native
        sub-agent, or ``{}`` when not native / not resolvable.
    """
    sub_spec = _resolve_subagent_spec(
        agent=agent,
        sub_agent_name=sub_agent_name,
        agent_cache=agent_cache,
    )
    if sub_spec is None:
        return {}
    return _native_subagent_wrapper_labels_from_spec(sub_spec)


# Host readiness values that keep a native harness out of Smart Routing. A
# routed session landing on a missing or unauthenticated binary, or on a host
# without a usable tmux, would fail to open its terminal. An unresponsive CLI may
# be stuck at a setup prompt, so routing never picks it either.
_NATIVE_UNAVAILABLE_READINESS: frozenset[object] = frozenset(
    {
        False,
        HARNESS_BINARY_MISSING,
        HARNESS_CLI_UNRESPONSIVE,
        HARNESS_NEEDS_AUTH,
        HARNESS_VERSION_TOO_LOW,
        HARNESS_TMUX_UNAVAILABLE,
    }
)


def _installed_native_harnesses(host: Host | None) -> list[str]:
    """Return the Smart Routing native harnesses ready to launch on *host*.

    Reads the host's ``configured_harnesses`` readiness map — the same signal
    the picker uses to gate its "needs setup" rows. Fails open (every
    candidate) when the host or its map is absent, so a host that reports
    nothing does not silently disable native Smart Routing.

    :param host: The session's target host, or ``None`` (e.g. a sandbox).
    :returns: Candidate harness ids in :data:`AUTO_NATIVE_ROUTING_HARNESSES`
        order, restricted to the ones that can launch.
    """
    from omnigent.server.smart_routing import AUTO_NATIVE_ROUTING_HARNESSES

    readiness = getattr(host, "configured_harnesses", None) if host is not None else None
    if not readiness:
        return list(AUTO_NATIVE_ROUTING_HARNESSES)
    return [
        harness
        for harness in AUTO_NATIVE_ROUTING_HARNESSES
        if harness in readiness and readiness[harness] not in _NATIVE_UNAVAILABLE_READINESS
    ]


def _no_native_candidate_error(host: Host | None) -> str:
    """Explain why *host* offers Smart Routing no native candidate.

    :param host: The session's target host, or ``None``.
    :returns: The tmux remedy when an installed CLI is blocked only by tmux,
        else the generic "no native CLI" message.
    """
    from omnigent.server.smart_routing import AUTO_NATIVE_ROUTING_HARNESSES

    readiness = (getattr(host, "configured_harnesses", None) if host is not None else None) or {}
    if any(readiness.get(h) == HARNESS_TMUX_UNAVAILABLE for h in AUTO_NATIVE_ROUTING_HARNESSES):
        return (
            f"Native CLIs on this host need tmux {MIN_TMUX_VERSION_HINT} or newer. "
            "Install or upgrade tmux on the host, then check the harness again."
        )
    return "No native CLI is installed on this host."


def _ungatewayed_native_harnesses(host: Host | None, harnesses: Sequence[str]) -> list[str]:
    """Which of *harnesses* this host does not back with the workspace Unity Gateway.

    The external router's picks are gateway catalog ids, so a CLI pointed at
    Bedrock, a personal subscription, or any other provider cannot run one even
    with the binary installed — those harnesses are served by the built-in judge
    instead. Reads the map the host reported on its connect handshake; unknown
    (nothing reported to this replica yet, or no host bound) counts as backed.

    :param host: The session's target host, or ``None`` (e.g. a sandbox).
    :param harnesses: Harness ids to check, e.g. ``("claude-native",)``.
    :returns: The not-backed ids, in the order given.
    """
    from omnigent.gateway_inference import not_gateway_backed
    from omnigent.server.routing_backend import reported_gateway_inference

    return not_gateway_backed(reported_gateway_inference(host), harnesses)


def _gateway_backed(host: Host | None, harnesses: Sequence[str]) -> bool:
    """Whether the external router can serve a call over *harnesses* on *host*.

    :param host: The session's target host, or ``None``.
    :param harnesses: Every harness family the call may land on.
    :returns: ``True`` unless the host explicitly reports one as not backed.
    """
    return not _ungatewayed_native_harnesses(host, harnesses)


def _oss_routing_available(caps: Any = None) -> bool:  # type: ignore[explicit-any]
    """Whether the built-in judge can answer for a harness off the gateway.

    The fallback source: with it configured, an ungatewayed pane still routes
    (with a smaller candidate set), so the refusals below only fire when this
    is unavailable too.

    :param caps: A ``RuntimeCaps``-shaped object. ``None`` reads the globals.
    :returns: ``True`` when a built-in routing client is configured.
    """
    from omnigent.server.routing_backend import backends_from_caps

    if caps is None:
        try:
            from omnigent.runtime._globals import _caps
        except ImportError:
            return False
        caps = _caps
    return backends_from_caps(caps).local is not None


def _external_router_usable(caps: Any = None) -> bool:  # type: ignore[explicit-any]
    """Whether the external ``routes:select`` router can still answer here.

    False for a deployment that configures none, and for one whose router has
    latched a permanent failure (its workspace has no routing API) — the
    surfaces that need a task_v1 menu then take their judge-only shape.

    :param caps: A ``RuntimeCaps``-shaped object. ``None`` reads the globals.
    :returns: ``True`` when an external routing client can serve a call.
    """
    from omnigent.server.routing_backend import backends_from_caps, usable_external

    if caps is None:
        try:
            from omnigent.runtime._globals import _caps
        except ImportError:
            return False
        caps = _caps
    return usable_external(backends_from_caps(caps)) is not None


def _judge_only_harness_note(harness: str, verdict: dict[str, Any]) -> str:
    """Explain on the chip why only the model was routed.

    :param harness: The pane the create kept, e.g. ``"claude-native"``.
    :param verdict: The routing verdict whose rationale is being extended.
    :returns: The rationale to show, with the harness note appended.
    """
    rationale = str(verdict.get("rationale") or "").strip()
    note = (
        f"Harness routing needs the workspace router, which is unavailable here; "
        f"kept {harness} and routed the model with the built-in judge."
    )
    return f"{rationale} {note}".strip()


async def _session_routing_host(
    conv: Conversation,
    host_store: HostStore | None,
) -> Host | None:
    """Read the host a live session is bound to, for the gateway-backing check.

    Never raises and never blocks the turn: no host store, no ``host_id``, or a
    store error all read as "unknown", which counts as gateway-backed.

    :param conv: The session row.
    :param host_store: Persistent host registrations, or ``None``.
    :returns: The host row, or ``None`` when it cannot be read.
    """
    if host_store is None or conv.host_id is None:
        return None
    try:
        return await asyncio.to_thread(host_store.get_host, conv.host_id)
    except Exception:  # noqa: BLE001 — an unreadable host row is just unknown
        _logger.debug(
            "routing: could not read host %r for session=%s",
            conv.host_id,
            conv.id,
            exc_info=True,
            extra={"session_id": conv.id},
        )
        return None


async def _spawn_gateway_backed(
    request: Request,
    conv: Conversation,
    harnesses: Sequence[str],
) -> bool:
    """Whether the workspace router can serve a spawn over *harnesses*.

    :param request: Used to reach the app's host store.
    :param conv: The parent session row.
    :param harnesses: Every harness family the spawn may land on.
    :returns: ``True`` unless the host explicitly reports one as not backed.
    """
    host_store = getattr(request.app.state, "host_store", None)
    return _gateway_backed(await _session_routing_host(conv, host_store), harnesses)


def _harness_labels(harnesses: Sequence[str]) -> str:
    """Join *harnesses* into user-facing prose, e.g. ``"Claude Code and Codex"``.

    :param harnesses: Harness ids, e.g. ``("claude-native", "codex-native")``.
    :returns: The display names, comma-joined with a trailing "and".
    """
    labels = []
    for harness in harnesses:
        native = native_coding_agent_for_harness(harness)
        labels.append(native.display_name if native is not None else harness)
    if len(labels) <= 1:
        return labels[0] if labels else ""
    return f"{', '.join(labels[:-1])} and {labels[-1]}"


def _ungatewayed_auto_routing_error(ungatewayed: Sequence[str]) -> str:
    """Message for a top-level Smart Routing create no router can serve.

    Both arms are on the menu, so one arm off the gateway takes the Unity Gateway's
    router off the table for the whole pick. That is only fatal when the server
    has no built-in router either — otherwise the built-in one answers.

    :param ungatewayed: The arms the host does not back, e.g.
        ``["codex-native"]``.
    :returns: One sentence naming the arms and the way out.
    """
    verb = "is" if len(ungatewayed) == 1 else "are"
    return (
        f"Smart Routing has no router available on this host: {_harness_labels(ungatewayed)} "
        f"{verb} not AI-Gateway-backed, so the workspace router's picks would not be "
        "reachable, and this server has no built-in routing model to fall back on. Pick a "
        "harness directly, configure a server `llm:` block, or point the harness at the "
        f"workspace Unity Gateway (`{cli_invocation()} configure harnesses`)."
    )


def _ungatewayed_model_routing_error(harness: str) -> str:
    """Message for a routing-on create no router can serve.

    Only reached when the harness is off the Unity Gateway AND the server has no
    built-in routing model — either one alone still routes.

    :param harness: The session's native harness, e.g. ``"codex-native"``.
    :returns: One sentence naming the harness and the way out.
    """
    return (
        f"Smart Routing has no router available for {harness} on this host: "
        f"{_harness_labels([harness])} is not AI-Gateway-backed, so the workspace router's "
        "picks would not be reachable from the pane, and this server has no built-in routing "
        'model to fall back on. Create the session without cost_control_mode_override="on", '
        "configure a server `llm:` block, or point the harness at the workspace Unity Gateway "
        f"(`{cli_invocation()} configure harnesses`)."
    )


async def _reject_ungatewayed_model_routing(
    body: SessionCreateInput,
    request: Request,
    user_id: str | None,
    agent: Agent,
    agent_cache: AgentCache | None,
) -> None:
    """Reject a routing-on create no router can serve.

    A pane off the Unity Gateway cannot run the workspace router's picks, but the
    built-in judge names models from the pane's own catalog, so it can. This
    only refuses when neither source is available — otherwise the create
    proceeds and the built-in judge answers.

    Children and sub-agent sessions are routed by the spawn/turn paths in their
    parent's family, so they are left to those gates.

    :param body: The validated create request.
    :param request: Used to reach the app's host store.
    :param user_id: Authenticated caller, or ``None`` when auth is disabled.
    :param agent: The bound agent row.
    :param agent_cache: Cache for loading the agent's parsed spec.
    :returns: None when the create may proceed.
    :raises OmnigentError: 400 when the harness is not AI-Gateway-backed AND
        the server has no built-in routing model to fall back on.
    :raises HTTPException: 404/403 from resolving ``body.host_id``.
    """
    from omnigent.server.smart_routing import AUTO_NATIVE_ROUTING_HARNESSES

    if body.cost_control_mode_override != "on":
        return
    if body.parent_session_id is not None or body.sub_agent_name is not None:
        return
    harness = await asyncio.to_thread(
        _create_resolved_harness, agent, body.harness_override, agent_cache
    )
    if harness not in AUTO_NATIVE_ROUTING_HARNESSES:
        return
    # The built-in judge routes off the pane's own catalog, so it reaches an
    # ungatewayed harness the workspace router cannot. Check it before refusing.
    if _oss_routing_available():
        return
    host = await _routing_host_for_create(body, request, user_id)
    if not _ungatewayed_native_harnesses(host, (harness,)):
        return
    raise OmnigentError(_ungatewayed_model_routing_error(harness), code=ErrorCode.INVALID_INPUT)


# Per-harness budget for the pre-session host model-options round-trip. This
# sits on the session-create path, so it stays well under the picker's own
# 15s ceiling: a slow or silent host degrades to the static table rather than
# stalling the create.
_PRE_SESSION_MODEL_OPTIONS_TIMEOUT_S = 5.0


async def _host_model_options(
    host_conn: HostConnection,
    host_registry: HostRegistry,
    harness: str,
) -> list[str]:
    """Ask a host which models *harness* could launch with right now.

    The pre-launch preview the landing screen's model picker already reads,
    reused as a routing candidate list, plus every other id the harness's
    endpoint serves. The picker names only the newest model of each family, so
    on its own it would drop a frozen arm the workspace still serves
    (``claude-opus-4-8`` once ``claude-opus-5`` ships) and the router's pick
    would substitute onto a generation nobody asked for; a launch takes an
    exact id, so the wider set is genuinely launchable. Hosts answer for the
    harnesses that can resolve a catalog without a running CLI and reject the
    rest, so a failure here is expected and yields no candidates.

    :param host_conn: Live host connection to query.
    :param host_registry: Registry used to enqueue the outbound frame.
    :param harness: Native harness id, e.g. ``"claude-native"``.
    :returns: Model ids the host reported, picker rows first, or an empty list.
    """
    from omnigent.server.routes._host_model_options import request_host_model_options

    try:
        result = await request_host_model_options(
            host_registry=host_registry,
            host_conn=host_conn,
            harness=harness,
            timeout_s=_PRE_SESSION_MODEL_OPTIONS_TIMEOUT_S,
        )
    except Exception:  # noqa: BLE001 — a timeout or host error just means no candidates
        _logger.debug("host model options unavailable for harness %r", harness, exc_info=True)
        return []
    if result.get("status") != "ok":
        return []
    options = result.get("models")
    models: list[str] = []
    if isinstance(options, list):
        for option in options:
            # Picker rows carry the launchable id in ``model``; ``id`` is the row key.
            raw = option.get("model") or option.get("id") if isinstance(option, dict) else None
            if isinstance(raw, str) and raw and raw not in models:
                models.append(raw)
    routable = result.get("routable_models")
    if isinstance(routable, list):
        for raw in routable:
            if isinstance(raw, str) and raw and raw not in models:
                models.append(raw)
    return models


async def _pre_session_model_catalog(
    request: Request,
    host: Host | None,
    harnesses: Sequence[str],
) -> dict[str, list[str]]:
    """Resolve a routing catalog for *harnesses* before any runner exists.

    A create routes with no session, so the live runner catalog
    (``fetch_runner_models``) is out of reach. The host is: it holds the CLIs and
    already resolves their pre-launch model options for the picker. Harnesses it
    cannot answer for are simply absent, and the static table covers them.

    :param request: Used to reach the app's host registry.
    :param host: The session's target host, or ``None`` (e.g. a sandbox).
    :param harnesses: Candidate native harness ids to ask about.
    :returns: ``{harness: model ids}`` for whatever the host answered.
    """
    host_registry = getattr(request.app.state, "host_registry", None)
    if host is None or host_registry is None:
        return {}
    host_conn = host_registry.get(host.host_id)
    if host_conn is None:
        return {}
    results = await asyncio.gather(
        *(_host_model_options(host_conn, host_registry, harness) for harness in harnesses)
    )
    return {harness: models for harness, models in zip(harnesses, results, strict=True) if models}


async def _routing_host_for_create(
    body: SessionCreateInput,
    request: Request,
    user_id: str | None,
) -> Host | None:
    """Resolve the create's target host for routing, authorizing ownership first.

    Routing reads the host's harness readiness and pushes model-options frames
    over its live connection, so a foreign ``host_id`` must be rejected before
    anything is read from the host or landed in its owner's connection.

    :param body: The create request; ``host_id`` selects the host.
    :param request: Used to reach the app's host store.
    :param user_id: Authenticated caller, or ``None`` when auth is disabled.
    :returns: The owned host, or ``None`` when the create names none.
    :raises HTTPException: 404 if ``host_id`` is unknown, 403 if it belongs
        to another user.
    """
    from omnigent.server.routes._host_launch import resolve_host_owner

    host_store = getattr(request.app.state, "host_store", None)
    if host_store is None or body.host_id is None:
        return None
    return await asyncio.to_thread(
        resolve_host_owner,
        user_id=user_id,
        host_id=body.host_id,
        host_store=host_store,
    )


def _create_resolved_harness(
    agent: Agent,
    harness_override: str | None,
    agent_cache: AgentCache | None,
) -> str | None:
    """Resolve the harness a create will run on, before any row exists.

    :param agent: The bound agent row.
    :param harness_override: The request's raw ``harness_override``, if any.
    :param agent_cache: Cache for loading the agent's parsed spec.
    :returns: The canonical harness id, or ``None`` when it cannot be resolved.
    """
    from omnigent.harness_aliases import canonicalize_harness

    native_agent = native_coding_agent_for_agent_name(agent.name)
    if native_agent is not None:
        return native_agent.harness
    if harness_override:
        return (
            harness_override
            if harness_override.startswith("acp:")
            else canonicalize_harness(harness_override) or harness_override
        )
    if agent_cache is None:
        return None
    try:
        loaded = agent_cache.load(
            agent.id, agent.bundle_location, expand_env=agent.operator_authored
        )
    except (KeyError, AttributeError, ValueError, ImportError, OSError):
        # An unloadable spec just means "harness unknown"; the create's own
        # validation reports it.
        _logger.debug("create-time routing: agent %r failed to load", agent.name, exc_info=True)
        return None
    raw = loaded.spec.executor.config.get("harness") or loaded.spec.executor.type
    return raw if raw.startswith("acp:") else canonicalize_harness(raw) or None


def _fixed_native_routing_harness(
    body: SessionCreateInput,
    agent: Agent,
    agent_cache: AgentCache | None,
) -> str | None:
    """The native harness whose model a create must route now, if any.

    A native terminal launches with the session row and its turns originate in
    the TUI, so the server never sees the first message pre-inference: a session
    pinned to claude-native / codex-native has to route its MODEL during the
    create or not at all. Everything else routes later — an SDK harness on its
    first turn through the server, the ``"auto"`` path on its own create branch.

    :param body: The validated create request.
    :param agent: The bound agent row.
    :param agent_cache: Cache for loading the agent's parsed spec.
    :returns: ``"claude-native"`` / ``"codex-native"`` when create-time model
        routing applies, else ``None``.
    """
    from omnigent.server.smart_routing import AUTO_NATIVE_ROUTING_HARNESSES

    if body.cost_control_mode_override != "on":
        return None
    if not (body.smart_routing_message or "").strip():
        return None
    # The auto path routes harness AND model on its own branch; a child or
    # sub-agent session is routed by the spawn/turn paths, which know the
    # parent's family. Neither may take this branch.
    if body.harness_override == "auto":
        return None
    if body.parent_session_id is not None or body.sub_agent_name is not None:
        return None
    # A client-pinned model wins over the router, exactly as it does per turn.
    if body.model_override is not None:
        return None
    harness = _create_resolved_harness(agent, body.harness_override, agent_cache)
    return harness if harness in AUTO_NATIVE_ROUTING_HARNESSES else None


def _spec_routes_its_own_harness(
    body: SessionCreateInput,
    agent: Agent,
    agent_cache: AgentCache | None,
) -> bool:
    """Whether this create must hand the brain harness to the router.

    A spec pinning ``executor.config.harness`` also pins the family its
    sub-agents are routed within, so a two-headed agent loses the head that
    lives in the other family. ``smart_routing_harness: auto`` opts the spec out
    of its own pin for a Smart Routing session, taking the same ``"auto"``
    sentinel path the brain-harness picker offers by hand.

    Off unless Smart Routing is on for this create, so a spec carrying the key
    behaves exactly as before with routing off. Deliberately narrow otherwise:
    a client's explicit ``harness_override`` or ``model_override`` is the user's
    own pick and outranks the spec, and a child / named sub-agent create is
    routed by the spawn and turn paths (which read the parent's routing state),
    not here.

    :param body: The validated create request.
    :param agent: The bound agent row.
    :param agent_cache: Cache for loading the agent's parsed spec.
    :returns: ``True`` when ``harness_override`` must become ``"auto"``.
    :raises OmnigentError: ``invalid_input`` when the spec's opt-in value is
        not the ``"auto"`` sentinel, or sits on a non-omnigent executor type.
    """
    if body.cost_control_mode_override != "on":
        return False
    if body.harness_override is not None or body.model_override is not None:
        return False
    if body.parent_session_id is not None or body.sub_agent_name is not None:
        return False
    if agent_cache is None:
        return False
    try:
        loaded = agent_cache.load(
            agent.id, agent.bundle_location, expand_env=agent.operator_authored
        )
    except (KeyError, AttributeError, ValueError, ImportError, OSError):
        # An unloadable spec just means "no opt-in"; the create's own
        # validation reports it.
        _logger.debug("create-time routing: agent %r failed to load", agent.name, exc_info=True)
        return False
    return _validated_spec_smart_routing_harness(loaded.spec) is not None


def _spawn_pins_its_harness(
    body: SessionCreateInput,
    agent: Agent,
    agent_cache: AgentCache | None,
) -> bool:
    """Whether this child create already names the harness the child runs on.

    Two pins count, and both come from outside the router: an explicit
    ``harness_override`` on the spawn, and a declared sub-agent whose spec
    carries its own harness (polly's ``pi`` / ``claude_code`` workers). Either
    way the child's CLI is decided before any message is routed, so handing the
    router the whole multi-harness catalog can only produce a verdict the pane
    will not honor.

    :param body: The validated create request.
    :param agent: The parent agent row whose bundle holds the sub-agent specs.
    :param agent_cache: Cache for loading the parsed parent bundle. ``None``
        cannot resolve a sub-agent spec, so only the explicit pin is seen.
    :returns: ``True`` when the child's harness is already chosen.
    """
    if body.harness_override is not None:
        return True
    if not body.sub_agent_name:
        return False
    from omnigent.models.model_catalog import spec_harness

    sub_spec = _resolve_subagent_spec(
        agent=agent,
        sub_agent_name=body.sub_agent_name,
        agent_cache=agent_cache,
    )
    return sub_spec is not None and spec_harness(sub_spec) is not None


async def _resolve_fixed_native_model_routing(
    body: SessionCreateInput,
    request: Request,
    user_id: str | None,
    harness: str,
) -> tuple[str | None, dict[str, Any] | None, str | None]:
    """Route the model for a create already pinned to one native harness.

    Candidates come from the host's pre-launch catalog for that single harness
    (:func:`_pre_session_model_catalog`) — no runner exists yet — and the pick is
    constrained to the session's own harness, so routing can only change the
    model. Fails open: an unavailable router or a pick this harness cannot run
    yields no model and a rationale for the routing card.

    :param body: The create request; ``smart_routing_message`` carries the
        routing text and ``host_id`` selects whose CLI catalog is read.
    :param request: Used to reach the app's host store and host registry.
    :param user_id: Authenticated caller, or ``None`` when auth is disabled.
    :param harness: The session's native harness, e.g. ``"claude-native"``.
    :returns: ``(model, verdict, error)``; ``model`` and ``verdict`` are
        ``None`` when nothing should be pinned, and ``error`` then explains why.
    :raises HTTPException: 404 if ``host_id`` is unknown, 403 if it belongs
        to another user.
    """
    from omnigent.server.smart_routing import models_in_family, route_session_harness

    host = await _routing_host_for_create(body, request, user_id)
    # Off the gateway the built-in judge answers, and the static table's
    # ``databricks-*`` ids are unreachable — the host's pre-launch catalog is the
    # only provider-accurate candidate source.
    backed = _gateway_backed(host, (harness,))
    _harness, model, verdict, error = await route_session_harness(
        body.smart_routing_message or "",
        harness_candidates=(harness,),
        catalog=await _pre_session_model_catalog(request, host, (harness,)),
        gateway_backed=backed,
        allow_static_fallback=backed,
    )
    if model is None or verdict is None:
        return None, None, error or "Routing unavailable; using the harness default model."
    if not models_in_family(harness, [model]):
        # With one harness on offer the seam has nothing to redirect an
        # out-of-family pick onto, and it resolves to the only candidate. The
        # launch would pass a ``--model`` this CLI cannot run, so leave the
        # session on its default and say so on the card.
        return (
            None,
            None,
            f"Not applied: this {harness} session cannot run {model}.",
        )
    return model, verdict, None


async def _resolve_native_smart_routing(
    body: SessionCreateInput,
    request: Request,
    user_id: str | None,
) -> tuple[str | None, str | None, dict[str, Any] | None, str | None]:
    """Route a top-level Smart Routing create onto a native terminal harness.

    The terminal launches as soon as the session row exists, so a native
    session's harness cannot wait for the first message event the way the
    bundle-agent auto path does. This routes ``body.smart_routing_message``
    over the host's installed native CLIs and returns the chosen native
    WRAPPER agent name, which the caller binds instead of the client's
    placeholder — from there the create is byte-identical to a normal native
    create, terminal launch and all, so nothing is launched twice.

    Falls back to the first installed candidate when routing is unavailable, so
    the session still lands on a terminal (with the CLI's own default model).
    Same candidate when only the built-in judge is configured: choosing between
    two panes is the workspace router's job, so a judge-only deployment routes
    the default pane's MODEL and says so on the chip.

    :param body: The create request; ``smart_routing_message`` carries the
        routing text and ``host_id`` selects whose CLIs are on offer.
    Candidate models come from the host's pre-launch catalog
    (:func:`_pre_session_model_catalog`) — no runner exists yet, so the live
    per-session catalog is out of reach and the static table is last resort.

    :param request: Used to reach the app's host store for readiness and the
        host registry for the pre-session model catalog.
    :param user_id: Authenticated caller, e.g. ``"alice@example.com"``, or
        ``None`` when auth is disabled. Host ownership is authorized before
        anything is read from the host or pushed over its connection.
    :returns: ``(wrapper_agent_name, model, verdict, error)``.
        ``wrapper_agent_name`` is ``None`` only when no native CLI is
        installed; ``error`` explains a fallback for the routing card.
    :raises HTTPException: 404 if ``host_id`` is unknown, 403 if it belongs
        to another user.
    """
    from omnigent.server.smart_routing import (
        AUTO_NATIVE_ROUTING_HARNESSES,
        models_in_family,
        route_session_harness,
    )

    host = await _routing_host_for_create(body, request, user_id)
    # Both arms must be gateway-backed before the WORKSPACE router may choose
    # between them: an arm off the gateway cannot run its picks, and the pick is
    # made after the create commits, so there is no safe half-menu. That only
    # ends the create when the built-in judge is unavailable too — it names
    # models from each arm's own pre-launch catalog, which every arm can run.
    ungatewayed = _ungatewayed_native_harnesses(host, AUTO_NATIVE_ROUTING_HARNESSES)
    if ungatewayed and not _oss_routing_available():
        return None, None, None, _ungatewayed_auto_routing_error(ungatewayed)
    backed = not ungatewayed
    installed = _installed_native_harnesses(host)
    if not installed:
        return None, None, None, _no_native_candidate_error(host)

    # Choosing BETWEEN native panes belongs to the workspace router: its menu is
    # what ranks two CLIs against one task, and the pick is baked into the
    # terminal launch. With no external router usable, this create keeps the
    # default pane and routes only its model with the built-in judge — a normal
    # Smart Routing session, minus the harness half — instead of declining.
    judge_only = not _external_router_usable()
    candidates = (installed[0],) if judge_only else installed
    harness, model, verdict, error = await route_session_harness(
        body.smart_routing_message or "",
        harness_candidates=candidates,
        catalog=await _pre_session_model_catalog(request, host, candidates),
        gateway_backed=backed,
        allow_static_fallback=backed,
    )
    if judge_only:
        kept = native_coding_agent_for_harness(candidates[0])
        kept_name = kept.agent_name if kept is not None else None
        if model is None or verdict is None:
            return (
                kept_name,
                None,
                None,
                error or "Routing unavailable; using the default native harness.",
            )
        if not models_in_family(candidates[0], [model]):
            # One pane on offer, so the seam resolves any pick onto it — and an
            # out-of-family model would reach the launch as a ``--model`` this
            # CLI cannot run. Keep the pane, pin nothing, say why.
            return (
                kept_name,
                None,
                None,
                f"Not applied: this {candidates[0]} session cannot run {model}.",
            )
        return (
            kept_name,
            model,
            {**verdict, "rationale": _judge_only_harness_note(candidates[0], verdict)},
            None,
        )
    native_agent = native_coding_agent_for_harness(harness) if harness is not None else None
    if native_agent is None:
        # Routing unavailable (or it named something that is not a native
        # terminal) — land on the first installed CLI so the session still
        # opens a terminal; the CLI keeps its own default model.
        fallback = native_coding_agent_for_harness(installed[0])
        return (
            fallback.agent_name if fallback is not None else None,
            None,
            None,
            error or "Routing unavailable; using the default native harness.",
        )
    return native_agent.agent_name, model, verdict, None


async def _inherited_mcp_labels(
    request: Request,
    created_by: Conversation,
    body: SessionCreateInput,
    conversation_store: ConversationStore,
    *,
    spec: AgentSpec | None,
    user_id: str | None,
    runner_id: str | None,
) -> dict[str, str]:
    """The MCP selection labels a worker that *created_by* starts inherits.

    The source's services are read whichever selection wrote them, and written
    with the selection of where the worker runs, so a worker in a provider that
    configures MCP servers differently gets labels it can read, or none.

    Empty when the worker already carries a selection, the source has none, or
    the worker's agent could not be loaded to check for name collisions. A
    selection the worker cannot use (a disconnected account, a name its agent
    uses for a custom server, a runtime without registry support, or services
    only another provider configures) is dropped whole, so the worker still
    starts.
    """
    from omnigent.runner.routing import routing_host_id
    from omnigent.server.runtime_compatibility import registry_services, require_runtime_support

    state = request.app.state
    deployment = getattr(state, "sandbox_config", None)
    services = session_mcp_services(deployment, created_by.labels)
    if not services or session_mcp_services(deployment, body.labels or {}) or spec is None:
        return {}
    new_sandbox = body.host_type == "managed"
    host_id = body.host_id
    if host_id is None and not new_sandbox:
        # Without a host of its own, the worker runs where its source's runner does,
        # which for a side chat is its source's host.
        host_id = await asyncio.to_thread(routing_host_id, created_by, conversation_store)
    sandbox = await asyncio.to_thread(
        worker_sandbox,
        state,
        new_sandbox=new_sandbox,
        new_sandbox_provider=body.sandbox_provider,
        host_id=host_id,
    )
    selection = mcp_selection_for(sandbox)
    inherited = selection.session_labels(services)
    try:
        await asyncio.to_thread(selection.validate, request, services, spec=spec, user_id=user_id)
        require_runtime_support(
            registry_services(selected_mcp_spec(spec, inherited)),
            host_id=host_id,
            runner_id=runner_id,
            host_registry=getattr(state, "host_registry", None),
            tunnel_registry=getattr(state, "tunnel_registry", None),
        )
    except OmnigentError as exc:
        if exc.code == ErrorCode.WRONG_REPLICA:
            raise
        _logger.warning("worker session does not inherit MCP services: %s", exc)
        return {}
    return inherited


def _created_session_title(body: SessionCreateInput, workflow: Workflow | None) -> str | None:
    """The new session's title: the caller's, else a top-level run's workflow name.

    A child's title is its sub-agent name, unique under its parent, so a child the
    caller doesn't name keeps the store's placeholder.
    """
    if body.title is not None or workflow is None or body.parent_session_id is not None:
        return body.title
    return workflow.name


# Agent-spec keys with which a worker's own agent chooses its permission mode.
_SPEC_PERMISSION_MODE_KEYS = ("permission_mode", "yolo", "exec_mode")


def _spec_leaves_permission_mode_open(spec: AgentSpec | None) -> bool:
    """
    Whether *spec* was read and chooses no permission mode of its own, even its default.

    A spec the server couldn't read might choose one, so it never counts as open.

    :param spec: The new session's agent spec, or ``None`` when it couldn't be loaded.
    :returns: ``True`` when the spec sets none of :data:`_SPEC_PERMISSION_MODE_KEYS`.
    """
    if spec is None:
        return False
    return not any(key in spec.executor.config for key in _SPEC_PERMISSION_MODE_KEYS)


def _creator_permission_launch_options(
    creator: Conversation,
    body: SessionCreateInput,
    *,
    harness: str | None,
    conversation_store: ConversationStore,
    agent_store: AgentStore,
    agent_cache: AgentCache | None,
) -> tuple[list[str] | None, dict[str, str]] | None:
    """
    Launch options that start a session *creator* asks for in *creator*'s permission mode.

    :param creator: The server-authorized session that requested the create.
    :param body: The create request, after its placement was resolved.
    :param harness: The new session's harness, e.g. ``"codex-native"``.
    :param conversation_store: Store used to find the creator's host.
    :param agent_store: Store used to resolve the creator's harness.
    :param agent_cache: Cache used to load the creator's spec.
    :returns: Launch args and labels, or ``None`` for the new session's agent default.
    """
    from omnigent.server.scheduled.harness_settings import creator_session_launch_options

    creator_host_id = routing_host_id(creator, conversation_store)
    return creator_session_launch_options(
        creator,
        harness=harness,
        creator_harness=_resolve_harness(
            creator, agent_store=agent_store, agent_cache=agent_cache
        ),
        on_creator_host=creator_host_id is not None and body.host_id == creator_host_id,
    )


async def _create_session_from_existing_agent(
    conversation_store: ConversationStore,
    agent_store: AgentStore,
    runner_router: RunnerRouter | None,
    body: SessionCreateInput,
    request: Request,
    **kwargs: Any,
) -> tuple[SessionResponse, Conversation, SessionCreateInput]:
    from omnigent.server.session_choice_runtime import (
        CHOICE_PROTOCOL_HEADER,
        CreateChoice,
        admit_create,
    )

    if request.headers.get(CHOICE_PROTOCOL_HEADER) != "1":
        return await _create_session_from_existing_agent_impl(
            conversation_store, agent_store, runner_router, body, request, **kwargs
        )
    caller_id = body.parent_session_id or kwargs.get("created_by_session_id")
    caller = (
        await asyncio.to_thread(conversation_store.get_conversation, caller_id)
        if caller_id
        else None
    )
    async with admit_create(request.app, body, caller, kwargs.get("user_id")) as selection:
        return await _create_session_from_existing_agent_impl(
            conversation_store,
            agent_store,
            runner_router,
            selection.body if selection else body,
            request,
            choice_admission=selection if isinstance(selection, CreateChoice) else None,
            **kwargs,
        )


def _is_host_admission_lease_busy(error: OmnigentError) -> bool:
    return error.code == ErrorCode.CONFLICT and "Host admission lease is busy" in error.message


async def _retry_host_admission_lease(
    fn: Callable[..., Any],
    *args: Any,
    timeout_s: float = 5.0,
    interval_s: float = 0.05,
    run_in_thread: bool = True,
    before_retry: Callable[[], Awaitable[None]] | None = None,
    **kwargs: Any,
) -> Any:
    """Retry a store operation while another writer holds its host admission lease."""
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            if not run_in_thread:
                return fn(*args, **kwargs)
            return await asyncio.to_thread(fn, *args, **kwargs)
        except OmnigentError as exc:
            if not _is_host_admission_lease_busy(exc) or time.monotonic() >= deadline:
                raise
        await asyncio.sleep(interval_s)
        if before_retry is not None:
            await before_retry()


async def _create_session_from_existing_agent_impl(
    conversation_store: ConversationStore,
    agent_store: AgentStore,
    runner_router: RunnerRouter | None,
    body: SessionCreateInput,
    request: Request,
    agent_cache: AgentCache | None = None,
    user_id: str | None = None,
    permission_store: PermissionStore | None = None,
    liveness_lookup: Callable[[list[str]], dict[str, SessionLiveness]] | None = None,
    file_store: FileStore | None = None,
    artifact_store: ArtifactStore | None = None,
    background_title_coordinator: BackgroundSessionTitleCoordinator | None = None,
    project_store: ProjectStore | None = None,
    conversation_id: str | None = None,
    calling_path_label: str = "POST /v1/sessions",
    host_load_hold: Any = None,
    created_by_session_id: str | None = None,
    choice_admission: Any = None,
    created_by_project_id: str | None = None,
    created_by_scheduled_task_id: str | None = None,
    created_by: Conversation | None = None,
    launched_by_scheduled_task_id: str | None = None,
) -> tuple[SessionResponse, Conversation, SessionCreateInput]:
    """
    Create a session bound to an already-registered agent.

    This preserves the existing JSON ``POST /v1/sessions`` contract:
    clients that uploaded an agent separately still bind by durable
    ``agent_id`` and receive the full session snapshot.

    :param conversation_store: Store for conversation persistence.
    :param agent_store: Store for agent lookup by durable id.
    :param runner_router: Runner router used to validate any initial
        dispatch triggered by ``initial_items``.
    :param body: Validated JSON create request.
    :param agent_cache: Optional cache for loading parsed agent specs
        from bundles, used to populate ``llm_model`` and
        ``context_window`` in the response.
    :param user_id: Authenticated caller, e.g.
        ``"alice@example.com"``. Used to authorize parent-session
        and agent ownership and enforce runner
        ownership on parent-session inheritance.
    :param permission_store: Permission store for session-access
        checks. Required for authorization of
        ``parent_session_id`` and session-scoped ``agent_id``.
    :param liveness_lookup: Optional session-scoped liveness lookup
        to populate ``SessionResponse.runner_online``.
    :param file_store: Optional file metadata store for resolving
        ``file_id`` references in ``initial_items`` before forwarding
        to the runner.
    :param artifact_store: Optional binary content store for the same.
    :param calling_path_label: The create path named in a refused calling
        default, e.g. ``"session_create"``.
    :param created_by_session_id: Server-authorized source of an independent worker.
    :param created_by_project_id: That source's project. A worker whose request names
        no project is filed there, so it sits beside the session that started it.
    :param created_by_scheduled_task_id: The automation whose run is that source, if
        any. A worker whose request carries no launch args runs in its permission mode.
    :param created_by: That source session. A worker that picks no MCP services or
        permission mode of its own starts with the source's.
    :param launched_by_scheduled_task_id: The automation whose run's tree that source
        is in, if any, stamped as the worker's ``SCHEDULED_TASK_LAUNCH_LABEL_KEY``.
    :returns: The newly created session snapshot, its conversation row, and
        the request body after project defaults were applied.
    :raises OmnigentError: 404 if no agent matches ``body.agent_id``;
        403/404 if ``parent_session_id`` or session-scoped ``agent_id``
        fails authorization.
    """
    from omnigent.server.routes._session_create_validation import (
        resolve_project_session_create,
        server_sandbox_providers,
        session_creation_source_tier,
    )
    from omnigent.server.session_journal import initialize_workflow_plan, load_workflow_for_run
    from omnigent.server.workflows import require_workflows

    workflow = None
    if body.workflow_id is not None:
        require_workflows(request)
        workflow = await load_workflow_for_run(
            conversation_store,
            body.workflow_id,
            user_id=user_id,
            permission_store=getattr(request.app.state, "permission_store", None),
        )

    request_fields_set = body.model_fields_set
    explicit_project_label = "omni_project" in (body.labels or {})
    admission_enabled = getattr(request.app.state, "startup_admission", None) is not None
    # The owner-checked project / host lookup feeds a child's calling defaults,
    # so it runs before the resolver; a child naming a workspace takes the
    # project owning that directory instead. The parent row is reused below.
    parent_conv: Conversation | None = None
    parent_project: Project | None = None
    parent_host_id: str | None = None
    if body.parent_session_id is not None:
        if admission_enabled:
            await _require_access(
                user_id,
                body.parent_session_id,
                LEVEL_READ,
                permission_store,
                conversation_store,
            )
        parent_conv = conversation_store.get_conversation(body.parent_session_id)
        if parent_conv is not None:
            parent_host_id = (
                effective_host_id(conversation_store, parent_conv)
                if admission_enabled
                else parent_conv.host_id
            )
            if (admission_enabled and parent_host_id is not None) or (
                parent_host_id is None and parent_conv.runner_id is not None
            ):
                inherited_fields: dict[str, Any] = {}
                if body.host_id is None and parent_host_id is not None:
                    inherited_fields["host_id"] = parent_host_id
                if (
                    "workspace" not in request_fields_set
                    and body.workspace is None
                    and body.host_id in (None, parent_host_id)
                ):
                    inherited_fields["workspace"] = parent_conv.workspace
                if inherited_fields:
                    body = body.model_copy(update=inherited_fields)
            if (
                "project_id" not in request_fields_set
                and parent_conv.project_id is not None
                and project_store is not None
            ):
                parent_project = await asyncio.to_thread(
                    project_store.get, parent_conv.project_id, user_id=user_id
                )
            if (
                "project_id" not in request_fields_set
                and "workspace" in request_fields_set
                and project_store is not None
            ):
                host_registry = getattr(request.app.state, "host_registry", None)
                host_store = getattr(request.app.state, "host_store", None)
                owning_host_id = body.host_id or parent_host_id
                if (
                    host_registry is not None
                    and host_store is not None
                    and owning_host_id is not None
                    and body.workspace
                ):
                    # Ownership before the stat round-trip: a non-owner falls
                    # through silently to the parent's project and the normal
                    # validation below still rejects an explicit foreign host.
                    try:
                        await _authorize_host_for_workspace(
                            user_id=user_id,
                            host_id=owning_host_id,
                            host_store=host_store,
                            host_registry=host_registry,
                        )
                    except Exception:  # noqa: BLE001 - optional lookup never fails a create
                        pass
                    else:
                        try:
                            if admission_enabled:
                                from omnigent.server.routes._session_create_validation import (
                                    _require_absolute_host_workspace,
                                )

                                canonical_owning_workspace = _require_absolute_host_workspace(
                                    body.workspace
                                )
                            else:
                                canonical_owning_workspace = await validate_workspace(
                                    host_registry=host_registry,
                                    host_id=owning_host_id,
                                    workspace=body.workspace,
                                    spec_cwd=None,
                                    host_name_for_errors=None,
                                )
                            owning = await project_owning_workspace(
                                project_store=project_store,
                                binding_store=getattr(
                                    request.app.state, "project_host_binding_store", None
                                ),
                                user_id=user_id,
                                host_id=owning_host_id,
                                workspace=canonical_owning_workspace,
                            )
                            if owning is not None:
                                parent_project = owning
                        except Exception:  # noqa: BLE001 - optional lookup never fails a create
                            _logger.warning(
                                "Project lookup for child workspace %r failed; keeping the "
                                "parent's project",
                                body.workspace,
                                exc_info=True,
                            )
    source_project: Project | None = None
    if (
        created_by_project_id is not None
        and "project_id" not in request_fields_set
        and project_store is not None
    ):
        source_project = await asyncio.to_thread(
            project_store.get, created_by_project_id, user_id=user_id
        )
    independent_j1_default = (
        created_by_session_id is not None
        and body.parent_session_id is None
        and body.sub_agent_name is None
        and "agent_id" not in request_fields_set
    )
    calling_warnings: list[str] = []
    project_resolution = await resolve_project_session_create(
        body=body,
        user_id=user_id,
        project_store=project_store,
        binding_store=getattr(request.app.state, "project_host_binding_store", None),
        feature_flags=getattr(request.app.state, "feature_flags", None),
        host_store=getattr(request.app.state, "host_store", None),
        fill_host=True,
        request=request,
        # A named sub-agent child carries the parent bundle's agent and gets its
        # model / effort from the runner's own member resolution; filling them
        # here would pin a model the worker's spec deliberately left unset.
        apply_calling_defaults=body.sub_agent_name is None,
        apply_project_calling_defaults=(created_by_session_id is None or independent_j1_default),
        apply_project_placement_defaults=created_by_session_id is None,
        parent_project=parent_project,
        calling_project=(
            source_project
            if independent_j1_default
            and source_project is not None
            and source_project.archived_at is None
            else None
        ),
        parent_host_id=parent_host_id,
        calling_path_label=calling_path_label,
        warnings=calling_warnings,
        launchable_sandbox_providers=server_sandbox_providers(request),
    )
    body = project_resolution.body
    project_id = project_resolution.project_id
    if (
        project_id is None
        and created_by_project_id is not None
        and "project_id" not in request_fields_set
        and source_project is not None
    ):
        # Only the filing carries over, not the project's workspace placement
        # defaults: the worker keeps the placement its source asked for. A
        # project deleted since leaves the worker unfiled.
        project_id = created_by_project_id
    creation_metadata(
        parent_session_id=body.parent_session_id,
        host_type=body.host_type,
        created_by_session_id=created_by_session_id,
    )
    assert body.agent_id is not None

    _strip_succession_operation_labels(body.labels)
    _reject_reserved_cost_control_label_seed(body.labels)
    from omnigent.server.permission_tiers import strip_creation_permission_labels
    from omnigent.tools.browser_agent_tools import apply_browser_agent_tools_creation_labels

    strip_creation_permission_labels(body.labels)
    _reject_server_reserved_label_seed(body.labels, at_creation=True)
    apply_browser_agent_tools_creation_labels(body.labels, request.headers)

    agent = await validate_session_agent(
        user_id=user_id,
        agent_id=body.agent_id,
        agent_store=agent_store,
        permission_store=permission_store,
        conversation_store=conversation_store,
    )

    # Top-level Smart Routing: "auto" on a native wrapper agent means the client
    # picked Smart Routing with no bundle agent, and its ``agent_id`` is only a
    # placeholder. Route now (the terminal launches with the row, so there is no
    # first-message event to wait for) and rebind to the wrapper the router
    # chose; the rest of this function then runs as a plain native create.
    _native_smart_routing = (
        body.harness_override == "auto"
        and body.parent_session_id is None
        and native_coding_agent_for_agent_name(agent.name) is not None
    )
    _native_routed_model: str | None = None
    _native_routing_verdict: dict[str, Any] | None = None
    _native_routing_error: str | None = None
    if _native_smart_routing:
        if admission_enabled and body.host_id is not None:
            raise OmnigentError(
                "Host model catalog cannot be read before startup admission; "
                "turn off Smart Routing or choose a model",
                code=ErrorCode.INVALID_INPUT,
            )
        (
            _routed_agent_name,
            _native_routed_model,
            _native_routing_verdict,
            _native_routing_error,
        ) = await _resolve_native_smart_routing(body, request, user_id)
        if _routed_agent_name is None:
            raise OmnigentError(
                _native_routing_error
                or "No native CLI is available for Smart Routing on this host.",
                code=ErrorCode.INVALID_INPUT,
            )
        _routed_agent_row = await asyncio.to_thread(agent_store.get_by_name, _routed_agent_name)
        if _routed_agent_row is None:
            raise OmnigentError(
                f"Native wrapper agent {_routed_agent_name!r} is not registered on this server.",
                code=ErrorCode.INTERNAL_ERROR,
            )
        agent = await validate_session_agent(
            user_id=user_id,
            agent_id=_routed_agent_row.id,
            agent_store=agent_store,
            permission_store=permission_store,
            conversation_store=conversation_store,
        )

    # Routing on a native pane whose CLI is not AI-Gateway-backed can never
    # apply, so an explicit request for it is an error rather than a session
    # that silently ignores it. (The auto path checks both arms itself, above.)
    if not _native_smart_routing:
        await _reject_ungatewayed_model_routing(body, request, user_id, agent, agent_cache)

    # Fixed native harness + Smart Routing on: the harness is the caller's own
    # choice, so only the MODEL is routed — and it has to happen here, since the
    # terminal launches with the row and its turns originate in the TUI (the
    # server never sees the first message pre-inference). Fails open: no pin, a
    # decision card with the reason, and the CLI's default model.
    # A spec that hands its brain harness to the router (``smart_routing_harness:
    # auto``) takes the sentinel path below instead of any create-time pick: the
    # harness is not decided until the first message, so there is no single
    # harness whose model could be routed here.
    _spec_auto_brain = not _native_smart_routing and await asyncio.to_thread(
        _spec_routes_its_own_harness, body, agent, agent_cache
    )
    _fixed_native_harness = (
        None
        if _native_smart_routing or _spec_auto_brain
        else await asyncio.to_thread(_fixed_native_routing_harness, body, agent, agent_cache)
    )
    _fixed_routed_model: str | None = None
    _fixed_routing_verdict: dict[str, Any] | None = None
    _fixed_routing_error: str | None = None
    if _fixed_native_harness is not None:
        if admission_enabled and body.host_id is not None:
            raise OmnigentError(
                "Host model catalog cannot be read before startup admission; "
                "turn off Smart Routing or choose a model",
                code=ErrorCode.INVALID_INPUT,
            )
        (
            _fixed_routed_model,
            _fixed_routing_verdict,
            _fixed_routing_error,
        ) = await _resolve_fixed_native_model_routing(
            body, request, user_id, _fixed_native_harness
        )

    # Authorize parent_session_id before inheriting anything.
    # The caller must own or have READ access to the parent session;
    # otherwise a forged parent link lets them inherit runner
    # bindings and establish a parent-child relationship with a
    # session they don't control.
    if body.parent_session_id is not None:
        await _require_access(
            user_id,
            body.parent_session_id,
            LEVEL_READ,
            permission_store,
            conversation_store,
        )

    sandbox_profile = await prepare_profile(
        request, body, user_id=user_id, inherited_session_id=body.parent_session_id
    )
    if sandbox_profile is not None and body.host_type == "managed":
        body = body.model_copy(update={"sandbox_provider": sandbox_profile["provider"]})

    # Reject an undeclared sub-agent before persisting the row. Downstream
    # spec swaps warn and keep the parent on a miss, which is right for a
    # name that once resolved and has since been renamed or removed — but
    # for a name the parent's spec NEVER declared it would boot the child as
    # a parent clone for the session's whole life, off a request that was
    # wrong when it arrived. Reject it while the caller is still here to be
    # told, and leave the parent-fallback to the cases it fits.
    if body.sub_agent_name is not None:
        if not body.sub_agent_name.strip():
            raise OmnigentError(
                "sub_agent_name must be a non-empty string",
                code=ErrorCode.INVALID_INPUT,
            )
        await asyncio.to_thread(
            _require_declared_subagent,
            agent=agent,
            sub_agent_name=body.sub_agent_name,
            agent_cache=agent_cache,
        )

    # The persisted override reaches a native CLI as a ``--model`` argv
    # element at terminal launch, so reject shell-/flag-shaped values
    # before any row or worktree exists.
    model_override, reasoning_effort = validate_session_model_metadata(
        harness=await asyncio.to_thread(
            _create_resolved_harness, agent, body.harness_override, agent_cache
        ),
        # Native Smart Routing bakes the routed model into the terminal launch;
        # the client sends none of its own on that path. A fixed-harness routed
        # create does the same, and only ever ran because the client sent none.
        model_override=(
            _native_routed_model
            if _native_smart_routing
            else _fixed_routed_model or body.model_override
        ),
        reasoning_effort=body.reasoning_effort,
    )

    # Validated before any row exists so a bad value never creates an
    # orphan session; None (unset) defers to the spec default.
    cost_control_mode_override = _validated_cost_control_mode_override(
        body.cost_control_mode_override
    )
    subagent_routing_override = _validated_subagent_routing_override(
        body.subagent_routing_override
    )

    # A child of an auto-harness parent whose subagent-routing switch is on is
    # routed regardless of the harness/model the orchestrator chose: force the
    # "auto" sentinel so the first-message routing path picks both harness and
    # model, ignoring the tool's ``agent``/``model`` args. Only applied to
    # omnigent-executor agents (auto requires a swappable brain harness).
    #
    # The gate is the parent's subagent-routing switch — the one routing knob the
    # in-session UI exposes — matching the gate the native-subagent hook applies
    # to in-harness spawns. A session that starts on Smart Routing is stamped
    # "on" at create; a legacy row that predates the stamp carries no switch, so
    # it reads as Default and its children are not forced.
    #
    # A child of a session pinned to one harness family (a plain codex or
    # claude session) must NOT be forced to auto: the sentinel would hand the
    # router the whole multi-harness catalog and stamp the auto marker on the
    # child, so a codex session ends up with claude children. Those children
    # keep the harness they were created with and are routed in-family (see
    # the child-routing call in ``_forward_event_to_runner``).
    #
    # Nor is a spawn that NAMED its harness forced: a declared sub-agent
    # (polly's ``pi``) and an explicit ``harness_override`` both pin the CLI the
    # child boots on, which the sentinel does not move — it only re-decides the
    # row. Forcing them handed the router the whole catalog for a pane already
    # committed to one harness, so a ``pi`` worker could be stamped with an
    # applied codex verdict while running pi, and a ``claude-native`` worker
    # lost its terminal labels (skipped for forced-auto children below). Those
    # children route in their own family instead.
    _force_auto_for_child = False
    _parent_for_routing: Conversation | None = None
    _registration_pending = False
    if body.parent_session_id is not None:
        _parent_for_routing = await asyncio.to_thread(
            conversation_store.get_conversation, body.parent_session_id
        )
        from omnigent.server.startup_registration import registration_pending_for_create

        _registration_pending = registration_pending_for_create(request, _parent_for_routing)
        if (
            _parent_for_routing is not None
            and subagent_routing_enabled(_parent_for_routing.subagent_routing_override)
            and auto_harness_session(_parent_for_routing)
            and not await asyncio.to_thread(_spawn_pins_its_harness, body, agent, agent_cache)
        ):
            try:
                await asyncio.to_thread(_validated_harness_override_executor_type, agent)
                _force_auto_for_child = True
            except OmnigentError:
                # Non-omnigent agent (e.g. a native wrapper) — can't route
                # harness; leave the orchestrator's choice untouched.
                _force_auto_for_child = False
        # A pinned Smart Routing parent may only spawn inside its own model
        # family, so the child that could never be routed is refused here
        # rather than created and declined afterwards. Auto parents are
        # unaffected (the router owns their family) and so is a parent that
        # routes no spawns — neither resolves the child's harness at all.
        if await asyncio.to_thread(_pinned_spawn_family, _parent_for_routing) is not None:
            await asyncio.to_thread(
                _reject_out_of_family_child,
                _parent_for_routing,
                await asyncio.to_thread(
                    _create_resolved_harness, agent, body.harness_override, agent_cache
                ),
            )

    # A session that starts on Smart Routing routes the subagents it spawns.
    # Stamped here, once, so the spawn gate reads one explicit switch instead
    # of re-deriving it from this session's (or its parent's) routing state.
    # Only "on" is written: unset already means Default, so stamping "off" on
    # every ordinary create would grow the overrides blob and cost a write for
    # no change in behavior. An explicit caller value always wins.
    #
    # Stamped for every routed create, pinned harness included: a pinned codex
    # session's launch installs the same generated ``hooks.json`` spawn gate and
    # routed-spawn tool pre-approvals a routed claude one does (see
    # ``ensure_session_router_quietly``), so the switch has a consumer on every
    # family. What a pinned session does *not* get is cross-family picks — the
    # router is offered its own family only. A plain create is still left unset:
    # nothing routes there, so nothing reads the switch.
    if subagent_routing_override is None and (
        cost_control_mode_override == "on"
        or _native_smart_routing
        or (
            _parent_for_routing is not None
            and subagent_routing_enabled(_parent_for_routing.subagent_routing_override)
        )
    ):
        subagent_routing_override = "on"

    # Validated against the loaded spec (known harness + omnigent
    # executor type) before any row exists, mirroring the CLI's
    # --harness fail-loud rules.
    # "auto" defers harness + model selection to the first-message routing
    # path; validate executor type now but store the sentinel unchanged.
    harness_override: str | None
    if _native_smart_routing:
        # The harness is already decided and the agent rebound, so the row keeps
        # no sentinel: a native wrapper rejects harness_override, and leaving
        # "auto" behind would make the first message re-route an already-running
        # terminal. The auto marker is stamped as a label below instead.
        harness_override = None
    elif _force_auto_for_child or _spec_auto_brain or body.harness_override == "auto":
        await asyncio.to_thread(_validated_harness_override_executor_type, agent)
        harness_override = "auto"
        # Ignore any orchestrator-supplied model; routing picks it. (The spec
        # opt-in never reaches here with a client model, so none is dropped.)
        model_override = None
    else:
        harness_override = await asyncio.to_thread(
            _validated_harness_override, body.harness_override, agent
        )

    from omnigent.server.permission_tiers import agent_originated_create

    agent_create = agent_originated_create(request.headers)
    delegated_permission_mode = body.permission_mode if agent_create else None
    if delegated_permission_mode is not None and (
        body.sub_agent_name or body.terminal_launch_args is not None
    ):
        raise OmnigentError(
            "permission_mode can't be combined with terminal_launch_args or sub_agent_name",
            code=ErrorCode.INVALID_INPUT,
        )

    sdk_permission_labels: dict[str, str] = {}
    permission_host_id = body.host_id or parent_host_id
    explicit_permission_application = None
    if body.permission_mode is not None or body.approval_mode is not None:
        if body.sub_agent_name is not None:
            raise OmnigentError(
                "permission_mode and approval_mode are not supported for named sub-agent sessions",
                code=ErrorCode.INVALID_INPUT,
            )
        resolved_harness = await asyncio.to_thread(
            _create_resolved_harness, agent, harness_override, agent_cache
        )
        if body.permission_mode is not None and delegated_permission_mode is None:
            from omnigent.server.routes._session_create_validation import (
                cached_acp_permission_options,
                require_acp_permission_mode,
            )

            acp_options = await cached_acp_permission_options(
                request, permission_host_id, resolved_harness
            )
            from omnigent.server.permission_tiers import is_acp_permission_harness

            if resolved_harness is not None and is_acp_permission_harness(resolved_harness):
                require_acp_permission_mode(
                    body.permission_mode, acp_options, resolved_harness, permission_host_id
                )
            if not valid_mode(
                body.permission_mode, resolved_harness, "permission", "create", acp_options
            ):
                raise OmnigentError(
                    f"permission_mode {body.permission_mode!r} is not supported "
                    f"for {resolved_harness!r}",
                    code=ErrorCode.INVALID_INPUT,
                )
            explicit_permission_application = apply_mode(
                resolved_harness, "permission", body.permission_mode, acp_options=acp_options
            )
            if (
                explicit_permission_application.tier is not None
                and body.permission_tier is not None
            ):
                raise OmnigentError(
                    "permission_mode and permission_tier cannot both select a tier",
                    code=ErrorCode.INVALID_INPUT,
                )
            sdk_permission_labels.update(explicit_permission_application.labels)
        if body.approval_mode is not None:
            if resolved_harness != "codex":
                raise OmnigentError(
                    "approval_mode is only supported for codex sessions, "
                    f"not {resolved_harness!r}",
                    code=ErrorCode.INVALID_INPUT,
                )
            if body.approval_mode not in CODEX_SDK_APPROVAL_MODES:
                raise OmnigentError(
                    f"approval_mode must be one of {sorted(CODEX_SDK_APPROVAL_MODES)}",
                    code=ErrorCode.INVALID_INPUT,
                )
            sdk_permission_labels[CODEX_SDK_APPROVAL_MODE_LABEL_KEY] = body.approval_mode

    inference_snapshot = None
    selection_spec = None
    from omnigent.server.runtime_compatibility import (
        registry_services,
        uses_tcp_egress,
    )
    from omnigent.server.session_mcp_selection import resolve_session_mcp_selection

    authored_registry_services: set[str] = set()
    tcp_egress_required = False
    if agent_cache is not None:
        from omnigent.acp_cli_harnesses import is_acp_harness
        from omnigent.runtime.workflow import _find_spec_by_name

        try:
            selection_spec = (
                await asyncio.to_thread(
                    agent_cache.load,
                    agent.id,
                    agent.bundle_location,
                    expand_env=agent.operator_authored,
                )
            ).spec
        except (KeyError, AttributeError, ValueError, ImportError, OSError):
            from omnigent.server.routes.sandbox_inference import managed_inference_configured

            if model_override is not None or (
                body.host_type == "managed"
                and managed_inference_configured(request, body.sandbox_provider)
            ):
                raise OmnigentError(
                    "Cannot load the agent to validate its configured inference provider",
                    code=ErrorCode.INVALID_INPUT,
                ) from None
            # Without a selection, retain creation when the harness is unknown.
            _logger.debug(
                "create-time model policy: agent %r failed to load", agent.name, exc_info=True
            )
            selection_spec = None
        authored_registry_services = registry_services(selection_spec)
        tcp_egress_required = uses_tcp_egress(selection_spec)
        if selection_spec is not None and body.sub_agent_name:
            selection_spec = _find_spec_by_name(selection_spec, body.sub_agent_name)
        from omnigent.server.routes.sandbox_inference import (
            configured_snapshot,
            prepare_create_inference,
        )

        if selection_spec is None and body.host_type == "managed":
            from omnigent.server.routes.sandbox_inference import managed_inference_configured

            if managed_inference_configured(request, body.sandbox_provider):
                raise OmnigentError(
                    "Cannot determine the harness for the configured inference provider",
                    code=ErrorCode.INVALID_INPUT,
                )
        if selection_spec is not None:
            inference_snapshot, model_override = await prepare_create_inference(
                request,
                body,
                selection_spec,
                user_id,
                conversation_store,
                harness_override=harness_override,
                model_override=model_override,
            )
        if (
            selection_spec is not None
            and not configured_snapshot(inference_snapshot)
            and is_acp_harness(harness_override or _spec_harness(selection_spec))
        ):
            await asyncio.to_thread(
                _validate_acp_spec_models, selection_spec, model_override, harness_override
            )

    # Inherit runner affinity from the parent session so the child
    # is assigned to the same runner (sub-agent co-location).
    inherited_runner_id: str | None = None
    # The project lookup ran before the resolver; it only counts for
    # inheritance when this caller still owns it.
    child_project_id: str | None = (
        parent_project.id
        if parent_project is not None and parent_project.archived_at is None
        else None
    )
    if body.parent_session_id is not None and parent_conv is not None:
        inherited_runner_id = parent_conv.runner_id
        if body.host_id is not None and body.host_id != effective_host_id(
            conversation_store, parent_conv
        ):
            # Cross-host member child: the parent's runner
            # cannot serve the member's host. Leave it unbound so the
            # create route's host launch starts a runner on that host. The
            # parent's effective host is its nearest host-bound ancestor:
            # a hostless-row parent still shares its root's runner, so a
            # child that names that same host stays on it.
            inherited_runner_id = None
        # Defense-in-depth: don't inherit a runner the caller doesn't own.
        if inherited_runner_id is not None and user_id is not None and runner_router is not None:
            runner_owner = runner_router.runner_owner(inherited_runner_id)
            if runner_owner is not None and runner_owner != user_id:
                inherited_runner_id = None
        if admission_enabled and ("workspace" in request_fields_set or body.git is not None):
            # A new placement needs admitted host preparation and its own runner.
            inherited_runner_id = None

    defer_host_preparation = admission_enabled and body.host_id is not None and not host_load_hold
    defer_initial_items = (
        admission_enabled
        and not host_load_hold
        and (body.host_id is not None or body.parent_session_id is not None)
    )
    if defer_initial_items and body.initial_items:
        from omnigent.server.schemas import SessionStartupInput

        if len(body.initial_items) != 1:
            raise OmnigentError(
                "Queued session create accepts one initial user input",
                code=ErrorCode.INVALID_INPUT,
            )
        try:
            SessionStartupInput.model_validate(body.initial_items[0].model_dump())
        except ValueError as exc:
            raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from exc
        if body.host_id is None:
            raise OmnigentError(
                "Queued child input requires a host binding",
                code=ErrorCode.INVALID_INPUT,
            )

    mcp_selection = resolve_session_mcp_selection(
        getattr(request.app.state, "mcp_registry", None),
        selection_spec,
        user_id,
        explicit_services=(
            body.mcp_registry_services if "mcp_registry_services" in request_fields_set else None
        ),
        named_subagent=bool(body.sub_agent_name),
    )

    # Validate the host workspace before creating a session or worktree.
    canonical_workspace: str | None = body.workspace
    if body.host_id is not None:
        if defer_host_preparation:
            from omnigent.server.routes._session_create_validation import (
                _require_absolute_host_workspace,
            )

            canonical_workspace = _require_absolute_host_workspace(body.workspace)
            if agent_cache is None:
                raise OmnigentError(
                    "workspace validation requires an agent cache",
                    code=ErrorCode.INTERNAL_ERROR,
                )
            if getattr(request.app.state, "host_registry", None) is None:
                raise OmnigentError(
                    "host registry is not configured on this server",
                    code=ErrorCode.INTERNAL_ERROR,
                )
            await _authorize_host_for_workspace(
                user_id=user_id,
                host_id=body.host_id,
                host_store=getattr(request.app.state, "host_store", None),
                host_registry=request.app.state.host_registry,
            )
        else:
            canonical_workspace = await _validate_session_workspace(
                user_id=user_id,
                host_id=body.host_id,
                workspace=body.workspace,
                agent=agent,
                agent_cache=agent_cache,
                request=request,
            )

    from omnigent.server.routes._session_harness_readiness import (
        require_codex_plan_launch_support,
        validate_create_harness_readiness,
    )

    runtime_host_id = body.host_id
    if (
        runtime_host_id is None
        and inherited_runner_id
        and _parent_for_routing is not None
        and (
            tcp_egress_required
            or authored_registry_services
            or mcp_selection.labels
            or created_by is not None
        )
    ):
        from omnigent.runner.routing import routing_host_id

        runtime_host_id = await asyncio.to_thread(
            routing_host_id, _parent_for_routing, conversation_store
        )
    mcp_selection = await asyncio.to_thread(
        mcp_selection.for_runtime,
        authored_services=authored_registry_services,
        tcp_egress_required=tcp_egress_required,
        host_id=runtime_host_id,
        runner_id=inherited_runner_id,
        host_registry=getattr(request.app.state, "host_registry", None),
        tunnel_registry=getattr(request.app.state, "tunnel_registry", None),
        runner_router=runner_router,
    )
    inherited_mcp_labels: dict[str, str] = {}
    if created_by is not None and mcp_selection.source == "default" and not body.sub_agent_name:
        inherited_mcp_labels = await _inherited_mcp_labels(
            request,
            created_by,
            body,
            conversation_store,
            spec=selection_spec,
            user_id=user_id,
            runner_id=inherited_runner_id,
        )

    sub_spec = (
        await asyncio.to_thread(
            _resolve_subagent_spec,
            agent=agent,
            sub_agent_name=body.sub_agent_name,
            agent_cache=agent_cache,
        )
        if body.sub_agent_name
        else None
    )
    selected_harness = (
        harness_override
        or (_spec_harness(sub_spec) if sub_spec is not None else None)
        or (_spec_harness(selection_spec) if selection_spec is not None else None)
        or await asyncio.to_thread(_create_resolved_harness, agent, harness_override, agent_cache)
    )
    from omnigent.server.permission_tiers import (
        TIER_HARNESSES,
        configured_acp_default_tier,
        is_acp_permission_harness,
        require_permission_protocol,
        supports_delegated_acp_tier,
    )

    require_permission_protocol(request, harness=selected_harness)
    if (
        body.permission_tier is not None
        and selected_harness not in TIER_HARNESSES
        and selected_harness != "antigravity-native"
        and not is_acp_permission_harness(selected_harness)
    ):
        raise OmnigentError(
            "permission_tier is only supported by Pi and Antigravity sessions",
            code=ErrorCode.INVALID_INPUT,
        )
    from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER
    from omnigent.server.routes.sessions.routes_peer import _runner_authorized_for_sender

    runner_bound_for_parent = _parent_for_routing is not None and (
        _runner_authorized_for_sender(
            request,
            _parent_for_routing,
            getattr(request.app.state, "runner_tunnel_tokens", None),
        )
        if RUNNER_TUNNEL_TOKEN_HEADER in request.headers
        else getattr(request.state, "auth_purpose", None) == "runner"
    )
    is_runner_subagent = bool(
        body.sub_agent_name
        and body.sub_agent_name.strip()
        and body.parent_session_id is not None
        and _parent_for_routing is not None
        and _parent_for_routing.agent_id == agent.id
        and runner_bound_for_parent
    )
    if not is_runner_subagent:
        effective_project_id = project_id or child_project_id
        if effective_project_id is not None and project_store is not None:
            if parent_project is not None and parent_project.id == effective_project_id:
                block_project = parent_project
            elif source_project is not None and source_project.id == effective_project_id:
                block_project = source_project
            else:
                block_project = await asyncio.to_thread(
                    project_store.get, effective_project_id, user_id=user_id
                )
            if block_project is not None:
                from omnigent.native.native_coding_agents import public_agent_name
                from omnigent.project_agent_blocks import assert_agent_allowed
                from omnigent.runner.routing import routing_host_id

                if body.host_type == "managed":
                    block_host_id = None
                else:
                    block_host_id = body.host_id or parent_host_id
                    if block_host_id is None and _parent_for_routing is not None:
                        block_host_id = await asyncio.to_thread(
                            routing_host_id, _parent_for_routing, conversation_store
                        )
                block_host_store = getattr(request.app.state, "host_store", None)
                block_host_row = (
                    await asyncio.to_thread(block_host_store.get_host, block_host_id)
                    if block_host_id is not None and block_host_store is not None
                    else None
                )
                assert_agent_allowed(
                    project=block_project,
                    host_id=block_host_id,
                    agent_id=agent.id,
                    agent_label=public_agent_name(agent.name) or agent.name,
                    host_label=(
                        block_host_row.name
                        if block_host_row is not None and block_host_row.name
                        else block_host_id
                    ),
                )
                if (
                    choice_admission is not None
                    and block_host_id is not None
                    and reasoning_effort is None
                ):
                    launch_model = model_override or (
                        selection_spec.executor.model if selection_spec is not None else None
                    )
                    reasoning_effort = await choice_admission.project_effort(
                        request.app,
                        block_project.config,
                        block_host_id,
                        selected_harness,
                        launch_model,
                    )
    await validate_create_harness_readiness(
        harness=selected_harness,
        host_id=body.host_id,
        parent_session_id=body.parent_session_id,
        inherited_runner_id=inherited_runner_id,
        user_id=user_id,
        conversation_store=conversation_store,
        host_store=getattr(request.app.state, "host_store", None),
        parent=_parent_for_routing,
    )
    require_codex_plan_launch_support(
        harness=selected_harness,
        host_id=body.host_id,
        labels=body.labels,
        host_registry=getattr(request.app.state, "host_registry", None),
    )
    # Checked before a worktree exists, so a refused mode leaves nothing behind.
    permission_launch_args: list[str] | None = None
    if delegated_permission_mode is not None:
        from omnigent.native.permission_modes import created_session_launch_args

        try:
            permission_launch_args = created_session_launch_args(
                selected_harness, delegated_permission_mode
            )
        except ValueError as exc:
            raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from exc

    # Git worktree options (optional). Two modes on body.git:
    #  - create (default): make a worktree; it becomes the stored
    #    workspace and its branch is recorded.
    #  - bind (existing_worktree): workspace already IS the worktree;
    #    record its branch only, create nothing.
    git_branch: str | None = None
    # Set to the created worktree path ONLY when Omnigent creates one.
    # Gates create-rollback: an existing worktree bound via
    # existing_worktree must never be force-removed on failure — it is
    # the user's, not an Omnigent orphan.
    created_worktree_path: str | None = None
    # Canonical root of a just-created worktree, recorded as the session
    # worktree; ``None`` unless Omnigent created one above.
    canonical_worktree_root: str | None = None
    if body.git is not None and defer_host_preparation:
        from omnigent.host.git_worktree import WorktreeError, validate_branch_name

        try:
            validate_branch_name(body.git.branch_name)
        except WorktreeError as exc:
            raise OmnigentError(exc.message, code=ErrorCode.INVALID_INPUT) from exc
    elif body.git is not None:
        if body.git.existing_worktree:
            # Starting in a pre-existing worktree: no worktree is created, but
            # record its branch so the sidebar shows it and the opt-in delete
            # flow can offer to remove it. Validate the name (the host never
            # runs git for this path, so the server is the only gate).
            from omnigent.host.git_worktree import WorktreeError, validate_branch_name

            try:
                validate_branch_name(body.git.branch_name)
            except WorktreeError as exc:
                raise OmnigentError(exc.message, code=ErrorCode.INVALID_INPUT) from exc
            from omnigent.server.routes._host_worktree import refresh_worktree_admission_fence

            registry = getattr(request.app.state, "host_registry", None)
            conn = registry.get(body.host_id) if registry is not None else None
            if (
                registry is not None
                and conn is not None
                and canonical_workspace is not None
                and body.host_id is not None
            ):
                await refresh_worktree_admission_fence(
                    host_registry=registry,
                    host_conn=conn,
                    conversation_store=conversation_store,
                    host_id=body.host_id,
                    workspace=canonical_workspace,
                    branch=body.git.branch_name,
                )
            git_branch = body.git.branch_name
        else:
            # A worktree made from the entry is sourced from the project's
            # checkout, not the entry itself.
            source_repo = canonical_workspace
            if (
                project_resolution.worktree_entry is not None
                and project_resolution.worktree_checkout is not None
                and canonical_workspace is not None
                and same_canonical_path(canonical_workspace, project_resolution.worktree_entry)
            ):
                source_repo = project_resolution.worktree_checkout
                if not same_canonical_path(source_repo, canonical_workspace):
                    # The checkout never passed the caller's workspace
                    # validation; check it against the agent's boundary
                    # before the host cuts from it.
                    assert body.host_id is not None
                    source_repo = await _validate_session_workspace(
                        user_id=user_id,
                        host_id=body.host_id,
                        workspace=source_repo,
                        agent=agent,
                        agent_cache=agent_cache,
                        request=request,
                    )
            # The owner's worktree location template rides the frame; an
            # unset preference keeps the upstream sibling layout.
            path_template = await asyncio.to_thread(
                read_worktree_path_template,
                getattr(request.app.state, "user_preferences_store", None),
                user_id or RESERVED_USER_LOCAL,
            )
            # A new branch with no explicit base forks from the project's
            # code repository when it has one; a child without its own
            # project inherits the parent project's.
            worktree_project = parent_project
            if project_resolution.project_id is not None and project_store is not None:
                worktree_project = await asyncio.to_thread(
                    project_store.get,
                    project_resolution.project_id,
                    user_id=user_id,
                )
            created_worktree = await _create_session_worktree(
                host_id=body.host_id,
                source_repo=source_repo,
                git=body.git,
                request=request,
                entry=project_resolution.worktree_entry,
                path_template=path_template,
                project=worktree_project,
            )
            # The host's path is canonicalised before any comparison or
            # persistence; rollback keeps the raw path it returned.
            created_worktree_path = created_worktree.worktree_path
            try:
                canonical_workspace = await _canonical_worktree_path(
                    host_id=body.host_id,
                    worktree_path=created_worktree.workspace or created_worktree_path,
                    request=request,
                )
                # The recorded worktree is the canonical ROOT: the launch may
                # relocate into a subdirectory of the new worktree, while
                # delete cleanup, sharer checks and git readers key on the root.
                # The host reports a workspace even for an unrelocated worktree;
                # only a relocated one needs a second canonicalisation.
                canonical_worktree_root = (
                    await _canonical_worktree_path(
                        host_id=body.host_id,
                        worktree_path=created_worktree_path,
                        request=request,
                    )
                    if created_worktree.workspace is not None
                    and not same_canonical_path(created_worktree.workspace, created_worktree_path)
                    else canonical_workspace
                )
                from omnigent.server.routes._host_worktree import refresh_worktree_admission_fence

                registry = getattr(request.app.state, "host_registry", None)
                conn = registry.get(body.host_id) if registry is not None else None
                if registry is not None and conn is not None and body.host_id is not None:
                    await refresh_worktree_admission_fence(
                        host_registry=registry,
                        host_conn=conn,
                        conversation_store=conversation_store,
                        host_id=body.host_id,
                        workspace=canonical_worktree_root,
                        branch=created_worktree.branch,
                    )
            except Exception:
                # The host already created this worktree; a failure
                # resolving its canonical path must not leak it. Same
                # branch-preservation rule as the create_conversation
                # rollback below: never -D a pre-existing branch.
                if body.host_id is not None:
                    await _remove_session_worktree_best_effort(
                        host_id=body.host_id,
                        worktree_path=created_worktree_path,
                        branch=created_worktree.branch,
                        delete_branch=body.git is None or not body.git.existing_branch,
                        host_registry=getattr(request.app.state, "host_registry", None),
                        reason="create-rollback",
                    )
                raise
            git_branch = created_worktree.branch

    # The launch directory and recorded worktree. A child created without
    # an explicit workspace keeps its directory and takes the parent's
    # worktree; everything else launches at the target.
    inherit_parent: Conversation | None = None
    if (
        body.parent_session_id is not None
        and "workspace" not in request_fields_set
        and body.git is None
        and parent_conv is not None
    ):
        inherit_parent = parent_conv

    if (
        body.git is None
        and inherit_parent is None
        and body.host_id is not None
        and not defer_host_preparation
    ):
        from omnigent.server.routes._host_worktree import (
            existing_linked_worktree,
            refresh_worktree_admission_fence,
        )

        registry = getattr(request.app.state, "host_registry", None)
        bound = await existing_linked_worktree(
            host_registry=registry, host_id=body.host_id, workspace=canonical_workspace
        )
        if bound is not None:
            canonical_worktree_root, git_branch = bound
            conn = registry.get(body.host_id) if registry is not None else None
            if registry is not None and conn is not None:
                await refresh_worktree_admission_fence(
                    host_registry=registry,
                    host_conn=conn,
                    conversation_store=conversation_store,
                    host_id=body.host_id,
                    workspace=canonical_worktree_root,
                    branch=git_branch,
                )

    workspace, worktree = _place_project_session(
        target=canonical_workspace,
        git_used=(body.git is not None and not defer_host_preparation) or git_branch is not None,
        parent=inherit_parent,
        worktree_root=canonical_worktree_root,
    )

    # Native-terminal pass-through args.
    #
    # Named sub-agent creates (``body.sub_agent_name`` set) DERIVE these
    # from the trusted, server-loaded sub-spec only — any caller-supplied
    # ``body.terminal_launch_args`` is ignored. This is the YOLO seam:
    # claude-native maps ``permission_mode`` to ``--permission-mode``,
    # codex-native defaults to full bypass
    # (``--dangerously-bypass-approvals-and-sandbox``), and cursor-native
    # defaults to ``--yolo`` so a headless worker can edit/run unattended
    # without stalling on native approval prompts (opt out with
    # ``yolo: false``). A caller cannot inject launch wiring by smuggling
    # args through the spawn body.
    #
    # Sessions that resolve their own agent (top-level sessions and the
    # manual Add Agent child flow where ``sub_agent_name`` is null) keep
    # the validated body args (e.g. ``["--permission-mode",
    # "bypassPermissions"]`` from the web permission-mode selector). The
    # flat-list shape plus this bounds check is the security boundary;
    # mirrors the multipart create + PATCH paths. A delegated permission mode
    # supplies the harness args and overrides the configured launch defaults.
    if body.sub_agent_name:
        try:
            validated_launch_args = (
                _derive_terminal_launch_args_from_spec(sub_spec)
                if sub_spec is not None and _spec_harness(sub_spec) == selected_harness
                else None
            )
        except ValueError as exc:
            raise OmnigentError(
                f"invalid terminal_launch_args in sub-agent spec: {exc}",
                code=ErrorCode.INVALID_INPUT,
            ) from exc
    elif delegated_permission_mode is not None:
        validated_launch_args = permission_launch_args
    else:
        try:
            validated_launch_args = _validate_terminal_launch_args(body.terminal_launch_args)
        except ValueError as exc:
            raise OmnigentError(
                f"invalid terminal_launch_args: {exc}",
                code=ErrorCode.INVALID_INPUT,
            ) from exc

    # Workers an automation's run starts are unattended like the run itself, so they
    # use the automation's permission mode instead of their agent's default. A mode
    # the request names wins.
    automation_launch_options: tuple[list[str] | None, dict[str, str]] | None = None
    if not body.sub_agent_name and validated_launch_args is None and body.permission_mode is None:
        from omnigent.server.scheduled.harness_settings import automation_session_launch_options

        automation_launch_options = await automation_session_launch_options(
            getattr(request.app.state, "scheduled_task_store", None),
            created_by_scheduled_task_id,
            source_session_id=created_by_session_id,
            user_id=user_id,
            harness=selected_harness,
        )
    automation_permission_labels: dict[str, str] = {}
    if automation_launch_options is not None:
        validated_launch_args, automation_permission_labels = automation_launch_options

    # Spec-seeded defaults: a self-resolved agent's stored spec supplies the
    # spec-level reasoning effort and, when the body carried no launch args,
    # its explicit native-bypass opt-ins; one tolerant load serves both.
    own_spec: AgentSpec | None = None
    # A requested or inherited mode, even the harness default, replaces the spec's
    # own opt-ins.
    needs_launch_args_from_spec = (
        not body.sub_agent_name
        and validated_launch_args is None
        and delegated_permission_mode is None
        and not (explicit_permission_application and explicit_permission_application.args)
        and body.permission_mode is None
        and automation_launch_options is None
    )
    needs_effort_from_spec = reasoning_effort is None and sub_spec is None
    needs_speed_from_spec = sub_spec is None and SPEED_TIER_LABEL_KEY not in (body.labels or {})
    if (
        (needs_launch_args_from_spec or needs_effort_from_spec or needs_speed_from_spec)
        and agent_cache is not None
        and agent.bundle_location is not None
    ):
        try:
            own_loaded = await asyncio.to_thread(
                agent_cache.load,
                agent.id,
                agent.bundle_location,
                expand_env=agent.operator_authored,
            )
            own_spec = own_loaded.spec if own_loaded is not None else None
        except (OSError, ValueError, RuntimeError, KeyError, AttributeError, ImportError):
            _logger.warning(
                "create: spec load for spec-seeded defaults failed "
                "(agent=%s); session starts with no spec-level effort or launch args",
                agent.id,
                exc_info=True,
            )

    if (
        needs_launch_args_from_spec
        and own_spec is not None
        and _spec_harness(own_spec) == selected_harness
    ):
        try:
            validated_launch_args = _derive_terminal_launch_args_from_spec(
                own_spec, headless_defaults=False
            )
        except ValueError as exc:
            raise OmnigentError(
                f"invalid terminal_launch_args in agent spec: {exc}",
                code=ErrorCode.INVALID_INPUT,
            ) from exc
    # A sub-agent nothing above configured starts in its parent's current mode.
    if needs_launch_args_from_spec and validated_launch_args is None:
        validated_launch_args = await asyncio.to_thread(
            _inherited_parent_permission_launch_args,
            _parent_for_routing,
            selected_harness,
            own_spec,
        )

    if explicit_permission_application is not None and explicit_permission_application.args:
        try:
            validated_launch_args = _validate_terminal_launch_args(
                [*(validated_launch_args or []), *explicit_permission_application.args]
            )
        except ValueError as exc:
            raise OmnigentError(
                f"invalid terminal_launch_args with permission mode: {exc}",
                code=ErrorCode.INVALID_INPUT,
            ) from exc

    if body.sub_agent_name is None and (
        project_resolution.speed is not None or project_resolution.permission is not None
    ):
        resolved_harness = await asyncio.to_thread(
            _create_resolved_harness, agent, harness_override, agent_cache
        )
        permission = project_resolution.permission
        if permission is not None:
            from omnigent.server.routes._session_create_validation import (
                cached_acp_permission_options,
            )

            acp_options = await cached_acp_permission_options(
                request, permission_host_id, resolved_harness
            )
            if permission not in mode_values(
                resolved_harness, "permission", "default", acp_options
            ):
                _logger.warning(
                    "Ignoring unsupported permission default %r for %s",
                    permission,
                    resolved_harness,
                )
            elif (
                body.permission_mode is None
                and body.approval_mode is None
                and CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY not in (body.labels or {})
                and not _launch_args_set_permission(validated_launch_args, resolved_harness)
            ):
                application = apply_mode(
                    resolved_harness,
                    "permission",
                    permission,
                    context="default",
                    acp_options=acp_options,
                )
                sdk_permission_labels.update(application.labels)
                if application.args:
                    try:
                        validated_launch_args = _validate_terminal_launch_args(
                            [*(validated_launch_args or []), *application.args]
                        )
                    except ValueError as exc:
                        raise OmnigentError(
                            f"invalid terminal_launch_args with permission default: {exc}",
                            code=ErrorCode.INVALID_INPUT,
                        ) from exc
        speed = project_resolution.speed
        if speed is not None:
            speed_context: Literal["default", "create"] = (
                "create" if SPEED_TIER_LABEL_KEY in (body.labels or {}) else "default"
            )
            if not valid_mode(speed, resolved_harness, "speed", speed_context):
                _logger.warning(
                    "Ignoring unsupported speed default %r for %s", speed, resolved_harness
                )
            else:
                application = apply_mode(resolved_harness, "speed", speed, context=speed_context)
                sdk_permission_labels.update(application.labels)
                if application.args:
                    try:
                        validated_launch_args = _validate_terminal_launch_args(
                            [*(validated_launch_args or []), *application.args]
                        )
                    except ValueError as exc:
                        raise OmnigentError(
                            f"invalid terminal_launch_args with speed default: {exc}",
                            code=ErrorCode.INVALID_INPUT,
                        ) from exc

    # Inherit the creator's mode only when the request, automation, project and
    # readable spec select none.
    creator_permission_labels: dict[str, str] = {}
    if (
        needs_launch_args_from_spec
        and validated_launch_args is None
        and created_by is not None
        and body.permission_tier is None
        and not (sdk_permission_labels.keys() - {SPEED_TIER_LABEL_KEY})
        and CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY not in (body.labels or {})
        and _spec_leaves_permission_mode_open(own_spec)
    ):
        creator_launch_options = await asyncio.to_thread(
            _creator_permission_launch_options,
            created_by,
            body,
            harness=selected_harness,
            conversation_store=conversation_store,
            agent_store=agent_store,
            agent_cache=agent_cache,
        )
        if creator_launch_options is not None:
            validated_launch_args, creator_permission_labels = creator_launch_options

    if reasoning_effort is None:
        effort_spec: AgentSpec | None = sub_spec if sub_spec is not None else own_spec
        spec_effort = effort_spec.executor.reasoning_effort if effort_spec is not None else None
        if spec_effort is not None:
            _, reasoning_effort = validate_session_model_metadata(
                model_override=None,
                reasoning_effort=spec_effort,
                harness=_spec_harness(effort_spec) if effort_spec is not None else None,
            )

    selected_spec = sub_spec if sub_spec is not None else own_spec
    spec_speed = selected_spec.executor.config.get("service_tier") if selected_spec else None
    if (
        spec_speed is not None
        and project_resolution.speed is None
        and SPEED_TIER_LABEL_KEY not in (body.labels or {})
    ):
        spec_harness = selected_spec.executor.harness_kind if selected_spec else None
        if valid_speed_tier(spec_speed, spec_harness):
            application = apply_mode(spec_harness, "speed", spec_speed, context="default")
            sdk_permission_labels.update(application.labels)
            if application.args:
                try:
                    validated_launch_args = _validate_terminal_launch_args(
                        [*(validated_launch_args or []), *application.args]
                    )
                except ValueError as exc:
                    raise OmnigentError(
                        f"invalid terminal_launch_args with spec speed: {exc}",
                        code=ErrorCode.INVALID_INPUT,
                    ) from exc

    native_agent = native_coding_agent_for_agent_name(agent.name)
    initial_labels = dict(body.labels) if body.labels else {}
    if host_load_hold:
        initial_labels["omnigent.startup.host_load"] = f"queued@{host_load_hold.host_id}"
    client_surface = resolve_session_surface(
        request.headers,
        parent_labels=_parent_for_routing.labels if _parent_for_routing is not None else None,
        source_labels=created_by.labels if created_by is not None else None,
        requested_labels=initial_labels,
    )
    initial_labels[CLIENT_SURFACE_LABEL_KEY] = client_surface
    if created_by_session_id is not None:
        initial_labels[CREATED_BY_SESSION_LABEL_KEY] = created_by_session_id
    if launched_by_scheduled_task_id is not None:
        initial_labels[SCHEDULED_TASK_LAUNCH_LABEL_KEY] = launched_by_scheduled_task_id
    initial_labels.update(inherited_mcp_labels or mcp_selection.labels)
    initial_labels.update(automation_permission_labels)
    initial_labels.update(creator_permission_labels)
    if defer_host_preparation and inherited_runner_id is None:
        from omnigent.server.startup_registration import (
            STARTUP_CREATE_PREPARATION_LABEL_KEY,
            STARTUP_CREATE_PREPARATION_PENDING,
        )

        initial_labels[STARTUP_CREATE_PREPARATION_LABEL_KEY] = STARTUP_CREATE_PREPARATION_PENDING
    if body.parent_session_id is not None and _registration_pending:
        from omnigent.server.startup_registration import (
            STARTUP_REGISTRATION_LABEL_KEY,
            STARTUP_REGISTRATION_PENDING,
        )

        initial_labels[STARTUP_REGISTRATION_LABEL_KEY] = STARTUP_REGISTRATION_PENDING
    if canonical_worktree_root is not None:
        from omnigent.server.routes._host_worktree import (
            WORKTREE_ROOT_LABEL_KEY,
            worktree_root_fingerprint,
        )

        initial_labels[WORKTREE_ROOT_LABEL_KEY] = worktree_root_fingerprint(
            canonical_worktree_root
        )
    if native_agent is not None:
        initial_labels.update(native_agent.presentation_labels)
    elif (
        body.sub_agent_name
        and sub_spec is not None
        and not _force_auto_for_child
        and (_subagent_labels := _native_subagent_wrapper_labels_from_spec(sub_spec))
    ):
        initial_labels.update(_subagent_labels)
    elif (
        body.sub_agent_name is None
        and native_coding_agent_for_harness(selected_harness) is not None
    ):
        initial_labels[_CLAUDE_NATIVE_UI_LABEL_KEY] = _CLAUDE_NATIVE_UI_LABEL_VALUE
    elif body.sub_agent_name is None and body.host_id is not None:
        repl_labels = await asyncio.to_thread(
            _repl_terminal_ui_labels,
            agent=agent,
            agent_cache=agent_cache,
            harness_override=harness_override,
        )
        if repl_labels:
            initial_labels.update(repl_labels)

    if harness_override == "auto" or _native_smart_routing:
        from omnigent.runner.subagent_routing import AUTO_HARNESS_LABEL_KEY

        initial_labels[AUTO_HARNESS_LABEL_KEY] = "1"
    # A managed create's chosen sandbox host id is born with the row: the caller
    # routes the session by it until the host binds, and a sidebar list read
    # racing the create must never return the row without it.
    if body.host_type == "managed" and body.requested_host_id is not None:
        initial_labels[REQUESTED_HOST_ID_LABEL_KEY] = body.requested_host_id

    if sdk_permission_labels:
        initial_labels.update(sdk_permission_labels)

    create_harness = selected_harness
    permission_source = parent_conv
    permission_source_id = body.parent_session_id or created_by_session_id
    if agent_create and permission_source_id is not None:
        permission_source = await asyncio.to_thread(
            conversation_store.get_conversation, permission_source_id
        )
        if permission_source is None:
            raise OmnigentError("Source session not found", code=ErrorCode.NOT_FOUND)
    default_tier = project_resolution.permission if body.sub_agent_name is None else None
    acp_tier_enabled = False
    if is_acp_permission_harness(create_harness):
        from omnigent.models.model_catalog import spec_harness as declared_spec_harness
        from omnigent.session_default_modes import parse_acp_host_tier

        effective_spec = sub_spec or selection_spec
        if harness_override:
            acp_harness = harness_override
        elif effective_spec is not None:
            acp_harness = declared_spec_harness(effective_spec)
        else:
            acp_harness = await asyncio.to_thread(
                _create_resolved_harness, agent, harness_override, agent_cache
            )
        if permission_host_id is None and parent_conv is not None:
            permission_host_id = await asyncio.to_thread(
                effective_host_id, conversation_store, parent_conv
            )
        host_registry = getattr(request.app.state, "host_registry", None)
        raw_calling_perm = (
            project_resolution.permission
            if body.sub_agent_name is None and body.permission_mode is None
            else None
        )
        calling_default_tier = parse_acp_host_tier(raw_calling_perm)
        configured_default_tier = configured_acp_default_tier(
            host_registry, permission_host_id, acp_harness
        )
        acp_supported = configured_default_tier is not None or supports_delegated_acp_tier(
            host_registry, permission_host_id, acp_harness, effective_spec
        )
        default_tier = (
            calling_default_tier if calling_default_tier is not None else configured_default_tier
        )
        acp_tier_enabled = (
            body.permission_tier is not None or default_tier is not None or acp_supported
        )
    resolved_permission_tier: str | None = None
    if (
        create_harness in TIER_HARNESSES
        or create_harness == "antigravity-native"
        or acp_tier_enabled
    ):
        assert create_harness is not None
        from omnigent.server.permission_tiers import (
            ConfirmedPermissionState,
            creation_permission_tier,
        )

        inherited_tier = (
            await session_creation_source_tier(request, permission_source, require_ready=False)
            if permission_source is not None
            else None
        )
        tier = creation_permission_tier(
            harness=create_harness,
            explicit=(
                body.permission_tier
                if body.permission_tier is not None
                else explicit_permission_application.tier
                if explicit_permission_application is not None
                else None
            ),
            default=default_tier,
            inherited=inherited_tier,
        )
        resolved_permission_tier = tier
        if create_harness == "antigravity-native":
            validated_launch_args = _stamp_antigravity_permission_tier(
                initial_labels, validated_launch_args, tier=tier
            )
        else:
            initial_labels.update(
                ConfirmedPermissionState(tier, 1, "ready").labels(create_harness)
            )
    resolved_permission_tier_source: Literal["explicit", "link", "host_default"] | None = None
    if choice_admission is not None:
        if (
            choice_admission.permission_tier_source == "explicit"
            or explicit_permission_application is not None
        ):
            resolved_permission_tier_source = "explicit"
        elif choice_admission.permission_tier_source == "link":
            resolved_permission_tier_source = "link"
        else:
            resolved_permission_tier_source = "host_default"
        choice_admission.choice = replace(
            choice_admission.choice,
            warnings=(*choice_admission.choice.warnings, *calling_warnings),
            permission_tier=resolved_permission_tier,
            permission_tier_source=resolved_permission_tier_source,
        )
        initial_labels.update(
            choice_admission.labels(time.time(), host_load_held=host_load_hold is not None)
        )
    elif resolved_permission_tier is not None:
        resolved_permission_tier_source = (
            "explicit"
            if body.permission_tier is not None or explicit_permission_application is not None
            else "host_default"
        )

    snapshot_kwargs: dict[str, Any] = (
        {"inference_snapshot": inference_snapshot} if inference_snapshot is not None else {}
    )
    from omnigent.stores.conversation_store.overrides import encode_session_overrides

    # A new session from another user's agent runs on the caller's own copy, so
    # that user can never change code running here. A child reusing its parent's
    # agent stays on it: collaborators act in the owner's session. A failed create
    # below keeps the copy: it is listed to its owner from the start, so another of
    # their requests may already be using it.
    if _parent_for_routing is None or _parent_for_routing.agent_id != agent.id:
        agent = await asyncio.to_thread(
            agent_for_user, agent_store, artifact_store, agent, user_id
        )

    try:
        # Include spec-seeded defaults before create; overflow must not leave a session.
        encode_session_overrides(
            {
                "reasoning_effort": reasoning_effort,
                "model_override": model_override,
                "cost_control_mode_override": cost_control_mode_override,
                "subagent_routing_override": subagent_routing_override,
                "harness_override": harness_override,
            }
        )
        with creation_stage("create_persistence_ms"):
            project_owner_kwargs: dict[str, Any] = (
                {"project_owner_user_id": user_id} if "omni_project" in initial_labels else {}
            )
            conv = await _retry_host_admission_lease(
                conversation_store.create_conversation,
                # Keep persistence synchronous inside the child-cap admission lock.
                run_in_thread=False,
                conversation_id=conversation_id,
                agent_id=agent.id,
                title=_created_session_title(body, workflow),
                parent_conversation_id=body.parent_session_id,
                runner_id=inherited_runner_id,
                kind="sub_agent" if body.parent_session_id else "default",
                sub_agent_name=body.sub_agent_name,
                host_id=body.host_id,
                workspace=workspace,
                worktree=worktree,
                git_branch=git_branch,
                terminal_launch_args=validated_launch_args,
                session_prompt=body.session_prompt,
                project_id=project_id or child_project_id,
                project_admission="reject"
                if "project_id" in request_fields_set or explicit_project_label
                else "inherit",
                **project_owner_kwargs,
                labels=initial_labels or None,
                model_override=model_override,
                reasoning_effort=reasoning_effort,
                cost_control_mode_override=cost_control_mode_override,
                subagent_routing_override=subagent_routing_override,
                harness_override=harness_override,
                **snapshot_kwargs,
            )
            if workflow is not None:
                try:
                    await initialize_workflow_plan(
                        conversation_store, conv, workflow, user_id=user_id
                    )
                except Exception:
                    await conversation_store.delete_conversation(conv.id)
                    raise
            if body.sibling_source_id is not None:
                from omnigent.server.session_families import complete_sibling_creation

                await complete_sibling_creation(
                    conversation_store,
                    body.sibling_source_id,
                    conv.id,
                    user_id=user_id,
                )
                conv = (
                    await asyncio.to_thread(conversation_store.get_conversation, conv.id)
                ) or conv
            await record_profile(request, conv.id, sandbox_profile, conversation_store)
    except NameAlreadyExistsError as exc:
        if (
            created_worktree_path is not None
            and body.host_id is not None
            and git_branch is not None
        ):
            await _remove_session_worktree_best_effort(
                host_id=body.host_id,
                worktree_path=created_worktree_path,
                branch=git_branch,
                # A recreated worktree checked out a pre-existing branch —
                # remove the directory but keep the user's branch (and its
                # unpushed commits).
                delete_branch=body.git is None or not body.git.existing_branch,
                host_registry=getattr(request.app.state, "host_registry", None),
                reason="create-rollback",
            )
        raise OmnigentError(str(exc), code=ErrorCode.CONFLICT) from exc
    except Exception:
        # Broad catch is intentional: ANY create_conversation failure
        # (integrity error, name clash, ...) must trigger orphan-worktree
        # cleanup before the error propagates. We re-raise unchanged
        # below, so nothing is swallowed. Gate on created_worktree_path,
        # NOT git_branch: only a worktree Omnigent created here may be
        # force-removed. An existing worktree bound via workspace_branch
        # also sets git_branch but is the user's — never destroy it.
        if (
            created_worktree_path is not None
            and body.host_id is not None
            and git_branch is not None
        ):
            await _remove_session_worktree_best_effort(
                host_id=body.host_id,
                worktree_path=created_worktree_path,
                branch=git_branch,
                # Same branch-preservation rule as the NameAlreadyExists
                # rollback above: never -D a pre-existing branch.
                delete_branch=body.git is None or not body.git.existing_branch,
                host_registry=getattr(request.app.state, "host_registry", None),
                reason="create-rollback",
            )
        raise

    # The create request has no conv id in its URL, so the path-based
    # FastAPI hook can't tag it — stamp the minted id so the create span
    # joins the session's session.id group.
    if choice_admission is not None:
        await choice_admission.persisted(request.app, conv)

    from omnigent.runtime import telemetry

    session_created(
        conv.id,
        conv.runner_id,
        parent_session_id=body.parent_session_id,
        agent_id=conv.agent_id,
        harness=selected_harness,
        created_by_session_id=created_by_session_id,
    )
    telemetry.set_session_id(conv.id)

    if _native_smart_routing:
        # Surface the create-time pick as a transcript card, so the user sees
        # which native harness + model was chosen (or why it fell back).
        _routed_native = native_coding_agent_for_agent_name(agent.name)
        if _native_routed_model is not None and _native_routing_verdict is not None:
            await _emit_server_routing_decision(
                conv.id,
                conversation_store,
                _native_routed_model,
                _native_routing_verdict,
                scope="session",
                harness=_routed_native.harness if _routed_native is not None else None,
            )
            # The same prompt is submitted again inside the harness, where the
            # first-prompt hook would score it a second time for the verdict
            # this session is already pinned to. Fingerprint what was routed so
            # that hook reuses this decision — and an edited prompt still
            # routes on its own.
            conv = await _record_create_route_prompt(
                conv, conversation_store, body.smart_routing_message
            )
        elif _native_routing_error is not None:
            await _emit_server_routing_decision(
                conv.id,
                conversation_store,
                "unavailable",
                {"rationale": _native_routing_error, "applied": False},
                scope="session",
            )
    elif _fixed_native_harness is not None:
        # Same card for a create that routed only the model. The decision label
        # records what pinned the row's model, the way a routed turn does.
        if _fixed_routed_model is not None and _fixed_routing_verdict is not None:
            _fixed_decision_id = await _emit_server_routing_decision(
                conv.id,
                conversation_store,
                _fixed_routed_model,
                _fixed_routing_verdict,
                scope="session",
                harness=_fixed_native_harness,
            )
            await _stamp_routing_decision_label(conv.id, conversation_store, _fixed_decision_id)
            if _fixed_decision_id is not None:
                conv.labels[ROUTING_DECISION_LABEL_KEY] = _fixed_decision_id
        elif _fixed_routing_error is not None:
            await _emit_server_routing_decision(
                conv.id,
                conversation_store,
                "unavailable",
                {"rationale": _fixed_routing_error, "applied": False},
                scope="session",
                harness=_fixed_native_harness,
            )

    # Emit session.created exactly once at creation time.
    # Best-effort: skip if the host opted out via HostHelloFrame.
    try:
        _hr: HostRegistry | None = getattr(request.app.state, "host_registry", None)
        _host_opted_out = (
            _hr is not None
            and conv.host_id is not None
            and _hr.is_host_telemetry_opted_out(conv.host_id)
        )
        if not _host_opted_out:
            _install_id = _get_installation_id()
            _anon_uid = _tel_anon_user_id(user_id, _install_id)
            _host_install_id: str | None = None
            if _hr is not None and conv.host_id is not None:
                _host_install_id = _hr.get_host_installation_id(conv.host_id)
            # Resolve harness directly from the in-scope agent + cache so
            # the result is independent of _globals._agent_store (which is
            # only set when the server is started via the CLI).
            _tel_harness: str | None
            if native_agent is not None:
                _tel_harness = native_agent.harness
            elif conv.harness_override:
                _tel_harness = conv.harness_override
            elif agent_cache is not None:
                _tel_loaded = await asyncio.to_thread(
                    agent_cache.load,
                    agent.id,
                    agent.bundle_location,
                    expand_env=agent.operator_authored,
                )
                _tel_harness = _spec_harness(_tel_loaded.spec)
            else:
                _tel_harness = None
            # Only log agent name for known built-in orchestrators to avoid
            # leaking user-defined agent names.
            _NAMED_AGENTS = {"polly", "debby"}
            _tel_agent_name = agent.name if agent.name in _NAMED_AGENTS else None
            # Routing state at creation time.
            _tel_routing_on = conv.cost_control_mode_override == "on"
            _tel_emit(
                _TelSessionCreatedEvent(
                    session_id=conv.id,
                    agent_id=agent.id,
                    harness=_tel_harness,
                    surface=client_surface,
                    installation_id=_install_id,
                    anon_user_id=_anon_uid,
                    host_installation_id=_host_install_id,
                    is_fork=body.parent_session_id is not None,
                    is_sub_agent=body.sub_agent_name is not None,
                    agent_name=_tel_agent_name,
                    routing_enabled=_tel_routing_on,
                )
            )
    except Exception:  # noqa: BLE001
        pass

    if conv.parent_conversation_id is not None and body.initial_items:
        for index, item in enumerate(body.initial_items):
            if item.type == "message" and item.data.get("role", "user") == "user":
                body.initial_items[index] = await asyncio.to_thread(
                    request.app.state.standing_approval_service.first_message, conv, item
                )
                break
    choice_held = choice_admission is not None and choice_admission.choice.outcome == "hold"
    if (host_load_hold or choice_held) and body.initial_items:
        for index, item in enumerate(body.initial_items):
            await request.app.state.host_load_inputs.enqueue(
                conv.id, item, user_id=user_id, headers=request.headers, first=index == 0
            )
    if body.initial_items and not defer_initial_items and not host_load_hold and not choice_held:
        runner_client = await _get_runner_client(
            conv.id,
            runner_router,
            conversation=conv,
        )
        if runner_client is None:
            # No runner bound — persist initial items as history-only
            # seed via the conversation store. No execution fires; the
            # caller is responsible for binding a runner and posting a
            # follow-up event if they want the agent to react.
            # SessionEventInput carries no response_id; this is a
            # pre-execution history seed, so tag all items with a
            # synthetic ``"seed"`` response id. The runner overwrites
            # this on first turn via a normal append path.
            new_items = [
                _build_new_item(item, "seed", created_by=_attribution_user(user_id))
                for item in body.initial_items
            ]
            await asyncio.to_thread(conversation_store.append, conv.id, new_items)
        else:
            # Initialize before dispatching the kickoff: a native session's
            # terminal launches from the first dispatch, so without this the
            # terminal is built before the init envelope that carries the global
            # instructions, the worktree startup line, and the feature flags
            # reaches the runner.
            try:
                native_terminal_ready = await _ensure_runner_session_initialized(
                    conv.id,
                    conv,
                    runner_client,
                    conversation_store,
                    initializer=getattr(request.app.state, "runner_session_initializer", None),
                    suppress_recovery_turn=True,
                )
            except Exception:  # noqa: BLE001
                # Best effort: a create must not fail because the runner did
                # not finish its handshake — dispatch continues unready.
                _logger.warning(
                    "Session-init handshake failed for new session %s; "
                    "dispatching the initial items without a ready native terminal",
                    conv.id,
                    exc_info=True,
                    extra={"session_id": conv.id},
                )
                native_terminal_ready = False
            await _ensure_runner_relay_ready(
                conv.id,
                conv.runner_id,
                runner_client,
                conversation_store,
                conversation=conv,
            )
            # Dispatch (not a plain forward) so native-terminal sessions take the
            # single-writer bypass — otherwise the forwarder's echo duplicates the kickoff.
            for item in body.initial_items:
                pending_background_title = prepare_background_session_title(
                    coordinator=background_title_coordinator,
                    conversation=conv,
                    event=item,
                    enabled=background_session_titles_enabled(request.headers),
                )
                await _dispatch_session_event_to_runner(
                    conv.id,
                    conv,
                    item,
                    conversation_store,
                    runner_client,
                    agent_name=agent.name,
                    file_store=file_store,
                    artifact_store=artifact_store,
                    created_by=_attribution_user(user_id),
                    runner_router=runner_router,
                    native_terminal_ready=native_terminal_ready,
                    host_store=getattr(request.app.state, "host_store", None),
                    background_titles_enabled=background_session_titles_enabled(request.headers),
                    agent_revision=mcp_selection_revision(agent.bundle_location, conv.labels),
                )
                if pending_background_title is not None:
                    pending_background_title.schedule(expected_seed_title=conv.title)
        with creation_stage("create_persistence_ms"):
            refreshed = await asyncio.to_thread(conversation_store.get_conversation, conv.id)
        if refreshed is None:
            raise OmnigentError(
                f"Session {conv.id!r} disappeared after persisting initial items",
                code=ErrorCode.INTERNAL_ERROR,
            )
        conv = refreshed
    # ``allow_host_fill=False``: the create route's host launch (and its
    # revocation admission) runs after this response, so the response must
    # not start a host fill.
    from omnigent.server.model_resolution import notes_from_labels, resolve_app_session_model

    conv = await resolve_app_session_model(request.app, conv)
    response = await _get_session_snapshot(
        conversation_store,
        conv.id,
        agent_store=agent_store,
        agent_cache=agent_cache,
        liveness_lookup=liveness_lookup,
        conversation=conv,
        request=request,
        allow_host_fill=False,
    )
    from omnigent.server.routes._session_create_validation import (
        session_acp_harness,
        session_prompt_warnings,
    )

    response.warnings = await session_prompt_warnings(
        request, conv, session_acp_harness(conv, agent_store=agent_store, agent_cache=agent_cache)
    )
    response.warnings.extend(calling_warnings)
    response.notes = notes_from_labels(conv.labels)
    if resolved_permission_tier_source is not None:
        response.permission_tier_source = resolved_permission_tier_source
    if choice_admission is not None and choice_admission.committed_drain:
        assert response.session_choice is not None
        response.session_choice["reason"] = choice_admission.choice.reason
    return response, conv, body


def _create_session_from_bundle(
    conversation_store: ConversationStore,
    artifact_store: ArtifactStore,
    metadata: SessionCreateMetadata,
    bundle_bytes: bytes,
    runner_id: str | None = None,
    spec: AgentSpec | None = None,
    inference_snapshot: dict[str, Any] | None = None,
    inference_model: str | None = None,
    git_branch: str | None = None,
    created_by: str | None = None,
    worktree: str | None = None,
    agent_store: AgentStore | None = None,
    project_admission: Literal["reject", "inherit"] = "reject",
    parent: Conversation | None = None,
) -> CreatedSessionResponse:
    """
    Validate, store, and persist a bundled session request.

    Top-level uploads reuse the uploader's row with the same name and bundle
    contents (:func:`~omnigent.server.bundles.uploaded_agent_for`), never a row
    matched by name alone. Child uploads receive separate rows.

    :param conversation_store: Store that owns the atomic
        conversation-plus-agent transaction.
    :param artifact_store: Store for uploaded bundle bytes.
    :param metadata: Validated session metadata. When
        ``metadata.parent_session_id`` is set (already authorized by
        the caller), the session is created as a sub-agent
        child of that conversation.
    :param bundle_bytes: Raw uploaded ``.tar.gz`` agent bundle.
    :param runner_id: Optional runner binding inherited from the
        parent session (caller-resolved, ownership-checked),
        e.g. ``"runner_abc123"``. ``None`` leaves the session
        unbound.
    :param spec: Optional pre-validated spec for *bundle_bytes*. The
        multipart route validates the bundle once up front (it needs
        ``os_env.cwd`` for workspace validation before any row
        exists) and passes the result here so the tarball isn't
        extracted twice. ``None`` validates in this function.
    :param created_by: Identity of the creating user, recorded on the
        new session-scoped agent so its code can only be mutated by the
        owner. ``None`` in single-user mode.
    :param worktree: Optional working tree recorded at placement, e.g.
        a worktree placed inside the project entry. ``None`` for sessions
        whose launch directory is their working tree.
    :param agent_store: Store holding the uploader's agents. ``None``
        gives every upload its own row.
    :param parent: The authorized parent session row of a child upload. A
        child whose spec sets no launch args starts in its current mode.
    :returns: Response with the new session id.
    :raises OmnigentError: If bundle validation or agent insert
        integrity checks fail, or the parent session vanished
        between authorization and insert.
    :raises SQLAlchemyError: If the database transaction fails for
        any non-integrity reason.
    """
    if spec is None:
        # Loopback requests can originate from agents as well as the operator.
        spec = validate_agent_bundle(
            bundle_bytes,
            enforce_handler_allowlist=True,
        )
    assert spec.name is not None

    from omnigent.server.permission_tiers import (
        ConfirmedPermissionState,
        creation_permission_tier,
        is_acp_permission_harness,
        supports_delegated_acp_tier,
    )

    harness = _spec_harness(spec)
    if not is_acp_permission_harness(harness):
        metadata = metadata.model_copy(update={"model_override": None})

    from omnigent.server.routes.sandbox_inference import configured_snapshot

    if is_acp_permission_harness(harness) and not configured_snapshot(inference_snapshot):
        _validate_acp_spec_models(spec, inference_model)

    effort = metadata.reasoning_effort
    if "reasoning_effort" not in metadata.model_fields_set:
        effort = spec.executor.reasoning_effort
    _, seeded_effort = validate_session_model_metadata(
        model_override=metadata.model_override,
        reasoning_effort=effort,
        harness=spec.executor.harness_kind,
    )
    if seeded_effort != metadata.reasoning_effort:
        metadata = metadata.model_copy(update={"reasoning_effort": seeded_effort})

    if metadata.parent_session_id is not None:
        try:
            terminal_launch_args = _derive_terminal_launch_args_from_spec(spec)
        except ValueError as exc:
            raise OmnigentError(
                f"invalid terminal_launch_args in bundled child spec: {exc}",
                code=ErrorCode.INVALID_INPUT,
            ) from exc
        if terminal_launch_args is None:
            terminal_launch_args = _inherited_parent_permission_launch_args(
                parent, _spec_harness(spec), spec
            )
        metadata = metadata.model_copy(update={"terminal_launch_args": terminal_launch_args})
    elif metadata.terminal_launch_args is None:
        # Top-level bundle create (the ``omnigent run <dir>`` shape): honor the
        # spec's explicit bypass opt-ins (e.g. codex-native ``yolo: true``);
        # an interactive session never inherits the headless default bypass.
        try:
            terminal_launch_args = _derive_terminal_launch_args_from_spec(
                spec, headless_defaults=False
            )
        except ValueError as exc:
            raise OmnigentError(
                f"invalid terminal_launch_args in bundled spec: {exc}",
                code=ErrorCode.INVALID_INPUT,
            ) from exc
        if terminal_launch_args is not None:
            metadata = metadata.model_copy(update={"terminal_launch_args": terminal_launch_args})

    if harness in {"pi", "pi-native"} or (
        is_acp_permission_harness(harness)
        and (
            harness == "ag-acp"
            or metadata.permission_tier is not None
            or supports_delegated_acp_tier(None, None, harness, spec)
        )
    ):
        labels = dict(metadata.labels or {})
        tier = creation_permission_tier(harness=harness, explicit=metadata.permission_tier)
        labels.update(ConfirmedPermissionState(tier, 1, "ready").labels(harness))
        metadata = metadata.model_copy(update={"labels": labels})
    elif harness == "antigravity-native":
        labels = dict(metadata.labels or {})
        tier = creation_permission_tier(harness=harness, explicit=metadata.permission_tier)
        launch_args = _stamp_antigravity_permission_tier(
            labels, metadata.terminal_launch_args, tier=tier
        )
        metadata = metadata.model_copy(
            update={"labels": labels, "terminal_launch_args": launch_args}
        )

    if agent_store is not None and metadata.parent_session_id is None:
        agent = uploaded_agent_for(
            agent_store,
            artifact_store,
            owner=created_by,
            spec=spec,
            bundle_bytes=bundle_bytes,
        )
        if agent is not None:
            return _persist_session_for_uploaded_agent(
                conversation_store,
                metadata,
                agent,
                runner_id=runner_id,
                inference_snapshot=inference_snapshot,
                inference_model=inference_model,
                worktree=worktree,
                git_branch=git_branch,
                project_owner_user_id=created_by,
            )

    agent_id = generate_agent_id()
    agent_bundle_location = bundle_location(agent_id, bundle_bytes)
    try:
        artifact_store.put(agent_bundle_location, bundle_bytes)
    except Exception:
        _delete_stored_session_bundle_after_failure(
            artifact_store,
            agent_bundle_location,
        )
        raise
    return _persist_stored_session_bundle(
        conversation_store,
        artifact_store,
        metadata,
        agent_id=agent_id,
        agent_name=spec.name,
        agent_bundle_location=agent_bundle_location,
        agent_description=spec.description,
        runner_id=runner_id,
        inference_snapshot=inference_snapshot,
        inference_model=inference_model,
        git_branch=git_branch,
        created_by=created_by,
        worktree=worktree,
        project_admission=project_admission,
    )


async def _child_session_summaries_from_conversations(
    children: list[Conversation],
    parent_session_id: str,
    conv_store: ConversationStore,
    app_state: Any | None = None,
    *,
    parent_ids: Mapping[str, str] | None = None,
) -> list[ChildSessionSummary]:
    """
    Build child summaries with one batched message-preview lookup.

    ``ChildSessionSummary.last_message_preview`` needs the latest visible
    message per child. Loading those by calling ``list_items`` once per
    child blocks the event loop and creates N+1 database traffic. One
    worker-thread pass reads newest message items for all child ids,
    resolves the parent's inherited placement once, and resolves each
    child's agent name / harness, then builds every summary in memory.

    :param children: Child conversation rows from
        ``list_conversations(kind="sub_agent")``.
    :param parent_session_id: Parent session id, e.g. ``"conv_parent987"``.
    :param conv_store: Conversation store used for the batched message read
        and the placement ancestor walk.
    :param app_state: The owning app's ``.state``; when it carries a
        keep-warm sweeper each summary's pill honours its agent's
        cold-after setting. ``None`` keeps the per-family rule.
    :param parent_ids: Parent id per child id, for children of different
        parents (a whole subtree); a child missing from it gets
        *parent_session_id*.
    :returns: One :class:`ChildSessionSummary` per input child, preserving
        input order.
    """
    if not children:
        return []
    child_ids = [child.id for child in children]
    sweeper = getattr(app_state, "child_keep_warm", None)
    preferences_store = getattr(app_state, "user_preferences_store", None)

    def _build_summaries() -> list[ChildSessionSummary]:
        message_items_by_child = conv_store.list_latest_message_items_for_conversations(
            child_ids,
            10,
        )
        inherited_by_parent = {
            parent_session_id: _inherited_placement(conv_store, parent_session_id)
        }
        from omnigent.runtime._globals import _agent_store

        cold_after_by_session: Mapping[str, int | None] = (
            sweeper.cold_after_for_many(children, preferences_store) if sweeper is not None else {}
        )
        memo: dict[str, Agent | None] = {}
        summaries: list[ChildSessionSummary] = []
        for child in children:
            child_parent_id = (parent_ids or {}).get(child.id, parent_session_id)
            if child_parent_id not in inherited_by_parent:
                inherited_by_parent[child_parent_id] = _inherited_placement(
                    conv_store, child_parent_id
                )
            agent_name, harness = _child_summary_identity(child, _agent_store, memo)
            summaries.append(
                _child_session_summary_from_conversation(
                    child,
                    child_parent_id,
                    _latest_message_preview(message_items_by_child.get(child.id, [])),
                    inherited=inherited_by_parent[child_parent_id],
                    agent_name=agent_name,
                    harness=harness,
                    cold_after_s=cold_after_by_session.get(child.id),
                )
            )
        return summaries

    return await asyncio.to_thread(_build_summaries)


async def _handle_mcp_tools_call(
    rpc_id: int | str | None,
    session_id: str,
    params: dict[str, Any],
    conversation_store: ConversationStore,
    agent_store: AgentStore,
    runner_router: RunnerRouter | None,
    *,
    actor: dict[str, str] | None = None,
    request: Request | None = None,
    execute_tool: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]] | None = None,
    credential_user: str | None = None,
) -> Response:
    """
    Handle a ``tools/call`` JSON-RPC request for the MCP proxy endpoint.

    Steps:

    1. Validate the tool name (namespaced like ``github__search`` for MCP
       tools, or bare like ``sys_os_read`` for runner-local tools).
    2. Load session → agent → spec for policy evaluation.
    3. On first call: evaluate TOOL_CALL policy.  On DENY, return error.
       On ASK, emit a ``response.elicitation_request`` SSE event and
       return an MCP ``InputRequiredResult`` so the runner can park for
       user approval and retry per the MRTR spec.
    4. On retry (``requestState`` present in ``params``): verify the
       state, check the user's ``inputResponses``, and proceed if
       approved.
    5. Delegate execution to the runner's ``POST
       /v1/sessions/{id}/mcp/execute`` endpoint via the WS tunnel so
       that stdio MCP subprocesses and runner-local tools execute on the
       runner's machine (correct ``cwd``, environment, and tooling).
    6. Evaluate the TOOL_RESULT policy phase on the returned output;
       replace with a redaction notice on DENY.
    7. Return the result in MCP ``content`` format.

    :param rpc_id: The JSON-RPC request id, e.g. ``1``.
    :param session_id: The session id, e.g. ``"conv_abc123"``.
    :param params: The JSON-RPC ``params`` object.  On first call,
        contains ``"name"`` and ``"arguments"``.  On retry, also
        contains ``"requestState"`` (opaque blob from the server) and
        ``"inputResponses"`` (user's approval decision), e.g.
        ``{"name": "sys_os_shell", "arguments": {}, "requestState": "...",
        "inputResponses": {"elicit_abc": {"action": "accept"}}}``.
    :param conversation_store: Store for session and label state.
    :param agent_store: Store for agent lookup.
    :param runner_router: Router used to get a tunneled client pointed at
        the session's runner. ``None`` returns an error response.
    :param actor: Policy principal: initiating user for a verified runner,
        authenticated caller for direct calls, or ``None`` when unknown.
    :param credential_user: Authenticated caller whose registry grant is used;
        independent of the initiating policy actor.
    :returns: A JSON-RPC 2.0 response carrying the tool result as MCP
        ``content`` blocks, an ``InputRequiredResult`` on ASK, or an
        error response when the call is denied, the runner is
        unavailable, or the underlying MCP call fails.
    """

    namespaced_name = params.get("name", "")
    arguments: dict[str, Any] = params.get("arguments") or {}
    request_state_str: str | None = params.get("requestState")
    input_responses: dict[str, Any] = params.get("inputResponses") or {}
    operation_id_value = params.get(MCP_OPERATION_ID_PARAM)
    if operation_id_value is not None and not (
        isinstance(operation_id_value, str) and 1 <= len(operation_id_value) <= 128
    ):
        return _mcp_error_response(rpc_id, -32000, "Invalid runner MCP operation id")
    operation_id = cast("str | None", operation_id_value)
    pi_continuation = params.get("_omnigent_pi_origin_receipt") is not None
    if pi_continuation and operation_id is None:
        return _mcp_error_response(rpc_id, -32000, "Pi MCP execution operation is missing")
    is_retry = request_state_str is not None
    permission_execution_binding: dict[str, object] | None = None

    def _runner_execute_body(
        execute_params: dict[str, Any],
        *,
        step: str,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"method": "tools/call", "params": execute_params}
        if permission_execution_binding is not None:
            body["_omnigent_permission"] = permission_execution_binding
        if operation_id is not None:
            body["_omnigent_operation"] = {
                "id": operation_id,
                "step": "pi-mcp:" + step if pi_continuation else step,
            }
        return body

    _logger.debug(
        "MCP tools/call: session=%r tool=%r is_retry=%r",
        session_id,
        namespaced_name,
        is_retry,
        extra={"session_id": session_id},
    )

    if not isinstance(namespaced_name, str) or not namespaced_name:
        return _mcp_error_response(rpc_id, -32000, "Missing tool name in tools/call params")

    # Session → agent → spec (needed for policy evaluation on both paths).
    # All three reads — conversation row, agent row, and the cold-cache
    # bundle fetch + spec parse — are blocking IO. Run them off the event
    # loop so an MCP tool call doesn't stall the single-worker server and
    # serialize concurrent requests behind it.
    conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
    if conv is None or conv.agent_id is None:
        return _mcp_error_response(
            rpc_id, -32000, f"Session not found or has no agent: {session_id!r}"
        )

    spec = await asyncio.to_thread(_load_agent_spec_for_session, conv, agent_store)
    if spec is None:
        return _mcp_error_response(rpc_id, -32000, f"Agent not found: {conv.agent_id!r}")
    server_search = (
        execute_tool is None
        and namespaced_name == "search_conversations"
        and any(tool.name == namespaced_name for tool in spec.tools.builtins)
    )

    from omnigent.permission_tiers import Verdict
    from omnigent.server.permission_gate import (
        authorize_permission_call,
        finish_permission_call,
        inspect_permission_call,
    )
    from omnigent.server.permission_tiers import TIER_HARNESSES
    from omnigent.server.registry_gateway import resolve_selected_registry_tool

    permission_harness = await asyncio.to_thread(_resolve_harness, conv, agent_store=agent_store)
    permission_call_id = params.get("_omnigent_permission_call_id") or operation_id
    if permission_call_id is None:
        permission_call_id = "mcp:" + uuid.uuid4().hex
    registry_available = (
        request is not None and getattr(request.app.state, "mcp_registry", None) is not None
    )
    registry_namespace = (permission_harness in TIER_HARNESSES or registry_available) and any(
        config.transport == "registry" and namespaced_name.startswith(config.name + "__")
        for config in spec.mcp_servers
    )
    registry_match = resolve_selected_registry_tool(request, spec, namespaced_name)
    registry_config = registry_match[0] if registry_match is not None else None
    tier_local_execution = permission_harness not in TIER_HARNESSES or (
        execute_tool is None and not registry_namespace
    )
    # The per-service gateway's explicit target must agree with the flat-name resolution.
    registry_tool = (
        not tier_local_execution
        and registry_config is not None
        and (
            execute_tool is None
            or (
                request is not None
                and request.path_params.get("service_id") == registry_config.name
            )
        )
    )
    tier_inspection = await inspect_permission_call(
        conv,
        harness=permission_harness,
        name=namespaced_name,
        arguments=arguments,
        call_id=permission_call_id,
        runner_router=runner_router,
        local_execution=tier_local_execution,
        origin_receipt=params.get("_omnigent_pi_origin_receipt"),
        execution_operation_id=operation_id if pi_continuation else None,
        registry_tool=registry_tool,
    )
    if tier_inspection.decision.action == Verdict.DENY:
        return _mcp_error_response(rpc_id, -32000, tier_inspection.decision.reason)
    if (
        execute_tool is None
        and registry_namespace
        and registry_config is None
        and registry_available
    ):
        return _mcp_error_response(
            rpc_id, -32000, "Registry MCP tool is not uniquely approved for this session"
        )

    if is_retry:
        # ── Retry path: user has responded to the elicitation ────────
        # Verify the opaque requestState.
        try:
            state = json.loads(request_state_str)  # type: ignore[arg-type]
        except Exception:  # noqa: BLE001
            return _mcp_error_response(rpc_id, -32000, "Invalid requestState: not valid JSON")
        if not isinstance(state, dict):
            return _mcp_error_response(rpc_id, -32000, "Invalid requestState")
        if state.get("session_id") != session_id:
            # Reject cross-session replay.
            return _mcp_error_response(rpc_id, -32000, "requestState session mismatch")

        elicitation_id_from_state = state.get("elicitation_id")
        if not isinstance(elicitation_id_from_state, str):
            return _mcp_error_response(rpc_id, -32000, "Invalid elicitation id")
        pending = _pending_policy_ask_writes.get(elicitation_id_from_state)
        if pending is None:
            return _mcp_error_response(rpc_id, -32000, "Elicitation not found or already resolved")
        identity = (session_id, namespaced_name, (actor or {}).get("run_as"), credential_user)
        if not pending.from_mcp or pending.mcp_call_identity != identity:
            return _mcp_error_response(rpc_id, -32000, "Approval does not match this call")
        if pending.reviewed_arguments is None or arguments != pending.reviewed_arguments:
            return _mcp_error_response(
                rpc_id, -32000, "Retry arguments do not match the approved request"
            )
        approval = input_responses.get(elicitation_id_from_state) or {}
        if approval.get("action") != "accept":
            return _mcp_error_response(rpc_id, -32000, "Tool call denied by user")

        # Re-evaluate policy on every retry; approval cannot override a denial.
        retry_ctx = EvaluationContext(
            phase=Phase.TOOL_CALL,
            content={"name": namespaced_name, "arguments": arguments},
            tool_name=namespaced_name,
            actor=actor,
        )
        engine, retry_result = await _evaluate_policy_with_fresh_engine(
            session_id, spec, conversation_store, conv, retry_ctx
        )

        _logger.debug(
            "MCP tools/call retry TOOL_CALL policy: session=%r tool=%r action=%r reason=%r",
            session_id,
            namespaced_name,
            retry_result.action,
            retry_result.reason,
            extra={"session_id": session_id},
        )

        if retry_result.action == PolicyAction.DENY:
            return _mcp_error_response(
                rpc_id,
                -32000,
                f"Denied by policy: {retry_result.reason or 'no reason given'}",
            )

        # These application cards record a separate owner verdict.
        try:
            if namespaced_name == "sys_host_restart":
                from omnigent.server.host_restart_approval import require_restart_card_approval

                require_restart_card_approval(session_id, elicitation_id_from_state)
            elif namespaced_name == "sys_terminal_request_access":
                from omnigent.server.terminal_agent_access import require_terminal_card_approval

                require_terminal_card_approval(session_id, elicitation_id_from_state)
        except OmnigentError as exc:
            return _mcp_error_response(rpc_id, -32000, exc.message)

        # Recheck after policy evaluation yields: another retry may have consumed it.
        if _pending_policy_ask_writes.get(elicitation_id_from_state) is not pending:
            return _mcp_error_response(rpc_id, -32000, "Elicitation not found or already resolved")
        _pending_policy_ask_writes.pop(elicitation_id_from_state)
        # Approval never overrides transforms required by the current policy.
        if retry_result.data is not None:
            arguments = cast("dict[str, object]", retry_result.data)
        if retry_result.action == PolicyAction.ASK:
            # Apply the deciding policy's deferred writes now that the user
            # approved (POLICIES.md §7.2: only on accept).
            if pending.set_labels:
                await asyncio.to_thread(engine.apply_label_writes, pending.set_labels)
            if pending.state_updates:
                with contextlib.suppress(ConversationNotFoundError):
                    await asyncio.to_thread(
                        engine.apply_state_updates, pending.state_updates, approved=True
                    )
        # Fall through to execution.
    else:
        # ── First call: evaluate TOOL_CALL policy ────────────────────
        call_ctx = EvaluationContext(
            phase=Phase.TOOL_CALL,
            content={"name": namespaced_name, "arguments": arguments},
            tool_name=namespaced_name,
            actor=actor,
        )
        engine, call_result = await _evaluate_policy_with_fresh_engine(
            session_id, spec, conversation_store, conv, call_ctx
        )

        _logger.debug(
            "MCP tools/call TOOL_CALL policy: session=%r tool=%r action=%r reason=%r",
            session_id,
            namespaced_name,
            call_result.action,
            call_result.reason,
            extra={"session_id": session_id},
        )

        if call_result.action == PolicyAction.DENY:
            if call_result.set_labels:
                await asyncio.to_thread(engine.apply_label_writes, call_result.set_labels)
            return _mcp_error_response(
                rpc_id,
                -32000,
                f"Denied by policy: {call_result.reason or 'no reason given'}",
            )

        if call_result.action == PolicyAction.ASK:
            # Emit elicitation SSE event (for REPL approval UI) and return
            # InputRequiredResult per the MCP MRTR spec so the runner can
            # park on the approval Future and retry when the user decides.
            try:
                elicitation_id = await _register_policy_elicitation(
                    session_id,
                    call_result,
                    json.dumps(arguments)[:1024],
                    conversation_store,
                    tool_name=namespaced_name,
                    tool_input=arguments,
                    ask_timeout_s=float(resolve_ask_timeout(engine, call_result)),
                )
            except OmnigentError as exc:
                return _mcp_error_response(rpc_id, -32000, exc.message)
            # Keep the reviewed call and deferred writes together until approval.
            _pending_policy_ask_writes[elicitation_id] = _PendingPolicyAskWrites(
                state_updates=call_result.state_updates,
                set_labels=call_result.set_labels,
                from_mcp=True,
                reviewed_arguments=arguments,
                transformed_arguments=cast("dict[str, object] | None", call_result.data),
                mcp_call_identity=(
                    session_id,
                    namespaced_name,
                    (actor or {}).get("run_as"),
                    credential_user,
                ),
            )
            # The client carries identifiers; reviewed arguments stay on the server.
            request_state_payload: dict[str, Any] = {
                "elicitation_id": elicitation_id,
                "session_id": session_id,
            }
            request_state = json.dumps(request_state_payload)
            return _mcp_input_required_response(
                rpc_id,
                elicitation_id=elicitation_id,
                message=call_result.reason or "Approval required to run this tool",
                request_state=request_state,
                session_id=session_id,
            )
        # ALLOW — apply labels now that we know the action is not ASK.
        if call_result.set_labels:
            await asyncio.to_thread(engine.apply_label_writes, call_result.set_labels)
        # If the policy returned transformed arguments (e.g.
        # PII-redacted args), use them instead of the originals.
        if call_result.data is not None:
            arguments = cast("dict[str, object]", call_result.data)

    # Policies may transform arguments; inspect the exact execution input again.
    if tier_inspection.binding is not None:
        tier_inspection = await inspect_permission_call(
            conv,
            harness=permission_harness,
            name=namespaced_name,
            arguments=arguments,
            call_id=permission_call_id,
            runner_router=runner_router,
            local_execution=tier_local_execution,
            origin_receipt=params.get("_omnigent_pi_origin_receipt"),
            execution_operation_id=operation_id if pi_continuation else None,
            registry_tool=registry_tool,
        )
    tier_decision = await authorize_permission_call(
        tier_inspection,
        request=request,
        harness=permission_harness,
        arguments=arguments,
        conversation_store=conversation_store,
        runner_router=runner_router,
    )
    if tier_decision.action != Verdict.ALLOW:
        return _mcp_error_response(rpc_id, -32000, tier_decision.reason)
    permission_execution_binding = tier_inspection.execution_binding()

    server_advisor = namespaced_name in (
        "sys_advise_models",
        "mcp__omnigent__sys_advise_models",
    )
    if pi_continuation and (
        server_advisor or server_search or execute_tool is not None or registry_config is not None
    ):
        # These branches bypass the runner's retained MCP execution cache.
        binding = tier_inspection.binding
        if binding is None:
            return _mcp_error_response(rpc_id, -32000, "Pi MCP execution binding is missing")
        try:
            client = await _get_runner_client(session_id, runner_router, conversation=conv)
            if client is None:
                raise ValueError("Execution host unavailable")
            consumed = await client.post(
                f"/v1/sessions/{session_id}/events",
                json={
                    "type": "permission_tier_execute",
                    "call_id": binding.call_id,
                    "expected_revision": binding.tier_revision,
                    "arguments_digest": binding.arguments_digest,
                    "name": namespaced_name,
                    "arguments": arguments,
                    "operation_id": operation_id,
                    "step": "pi-mcp:initial",
                    "pi_origin_receipt": tier_inspection.origin_receipt,
                },
                timeout=10.0,
            )
            consumed.raise_for_status()
            if consumed.json().get("executed") is not True:
                raise ValueError("Execution step rejected")
        except Exception:  # noqa: BLE001 - unconfirmed consumption cannot execute
            return _mcp_error_response(rpc_id, -32000, "Pi MCP execution step rejected")

    async def finish_server_execution() -> None:
        if tier_inspection.binding is not None and not pi_continuation:
            await finish_permission_call(
                conv,
                call_id=tier_inspection.binding.call_id,
                revision=tier_inspection.binding.tier_revision,
                runner_router=runner_router,
                origin_receipt=tier_inspection.origin_receipt,
            )

    # ── Server-side sys_advise_models intercept ──────────────────────────
    # After policy evaluation (DENY/ASK handled above); arguments may have
    # been transformed. The advisor runs server-side where routing_client lives.
    if server_advisor:
        try:
            return await _handle_advise_models_mcp(
                rpc_id,
                conv,
                arguments,
                agent_store,
                session_id=session_id,
                runner_router=runner_router,
            )
        finally:
            await finish_server_execution()

    from omnigent.runner.tool_dispatch import MCP_PROXY_FORWARD_TIMEOUT_S

    runner_client: httpx.AsyncClient | None = None
    exec_data: dict[str, Any]
    if execute_tool is not None:
        try:
            exec_data = await execute_tool(arguments)
        finally:
            await finish_server_execution()
    elif server_search:
        from omnigent.tools.base import ToolContext
        from omnigent.tools.builtins.search_conversations import SearchConversationsTool

        try:
            output = await asyncio.to_thread(
                SearchConversationsTool(conversation_store).invoke,
                json.dumps(arguments),
                ToolContext(
                    task_id=session_id,
                    agent_id=conv.agent_id,
                    conversation_id=session_id,
                    caller_user_id=(actor or {}).get("run_as"),
                ),
            )
            exec_data = {"result": {"output": output}}
        finally:
            await finish_server_execution()
    elif registry_config is not None:
        from omnigent.server.registry_gateway import execute_registry_tool

        try:
            exec_data = await execute_registry_tool(
                request,
                conv,
                registry_config,
                namespaced_name,
                arguments,
                credential_user,
            )
        finally:
            await finish_server_execution()
    else:
        # ── Execute on the runner via WS tunnel ──────────────────────────
        # The runner owns stdio subprocess spawning (correct machine, cwd,
        # and env). We call its /mcp/execute endpoint through the same WS
        # tunnel the runner already opened to the Omnigent server at startup.
        runner_client = await _get_runner_client(session_id, runner_router)
        if runner_client is None:
            from omnigent.runtime import get_runner_client

            runner_client = cast("httpx.AsyncClient | None", get_runner_client())
        if runner_client is None:
            await finish_server_execution()
            return _mcp_error_response(
                rpc_id, -32000, f"No runner bound for session {session_id!r}"
            )
        try:
            exec_resp = await runner_client.post(
                f"/v1/sessions/{session_id}/mcp/execute",
                json=_runner_execute_body(
                    {"name": namespaced_name, "arguments": arguments},
                    step="initial",
                ),
                # ``sys_session_send`` returns a launch handle immediately; this
                # timeout now protects ordinary runner proxy hangs.
                timeout=MCP_PROXY_FORWARD_TIMEOUT_S,
            )
            exec_resp.raise_for_status()
            exec_data = exec_resp.json()
        except ConnectionError as exc:
            _logger.warning("Runner MCP execute detached: %s", exc, exc_info=True)
            if operation_id is not None:
                return _mcp_error_response(
                    rpc_id,
                    RUNNER_MCP_EXECUTION_DETACHED_CODE,
                    RUNNER_MCP_EXECUTION_DETACHED_MESSAGE,
                )
            return _mcp_error_response(rpc_id, -32000, "Runner MCP execute failed.")
        except Exception as exc:  # noqa: BLE001
            _logger.warning("Runner MCP execute failed: %s", exc, exc_info=True)
            return _mcp_error_response(rpc_id, -32000, "Runner MCP execute failed.")
    if "error" in exec_data:
        err = exec_data["error"]
        return _mcp_error_response(
            rpc_id, err.get("code", -32000), err.get("message", "unknown error")
        )

    # ── MRTR: external MCP server needs user input ───────────────
    # The runner returns ``{"result": {"input_required": {...}}}``
    # when the external MCP server sent an ``InputRequiredResult``.
    # Surface each elicitation to the user via the existing SSE
    # infrastructure, gather responses, then retry on the runner.
    mcp_input_required = exec_data.get("result", {}).get("input_required")
    if mcp_input_required is not None:
        if request is None:
            return _mcp_error_response(
                rpc_id, -32000, "MCP server requires elicitation but no request context available"
            )
        input_requests: dict[str, Any] = mcp_input_required.get("inputRequests") or {}
        mcp_request_state: str = mcp_input_required.get("requestState", "")

        # Gather user responses for each inputRequest.
        elicitation_responses: dict[str, Any] = {}
        for eid, req_entry in input_requests.items():
            req_params = req_entry.get("params", {}) if isinstance(req_entry, dict) else {}
            elicit_params = ElicitationRequestParams(
                mode=cast(Literal["form", "url"], req_params.get("mode", "form")),
                message=req_params.get("message", "Approval required"),
                requestedSchema=cast(
                    Mapping[str, Any] | None,
                    req_params.get("requestedSchema"),
                ),
            )
            elicit_result = await _publish_and_wait_for_harness_elicitation(
                request,
                session_id=session_id,
                params=elicit_params,
                timeout_s=300.0,
                conversation_store=conversation_store,
            )
            if elicit_result is None:
                elicitation_responses[eid] = {"action": "decline"}
            else:
                resp_entry: dict[str, Any] = {"action": elicit_result.action}
                if elicit_result.content is not None:
                    resp_entry["content"] = elicit_result.content
                elicitation_responses[eid] = resp_entry

        if runner_client is None:
            return _mcp_error_response(rpc_id, -32000, "Registry MCP elicitation is not supported")

        if pi_continuation:
            continuation_ctx = EvaluationContext(
                phase=Phase.TOOL_CALL,
                content={"name": namespaced_name, "arguments": arguments},
                tool_name=namespaced_name,
                actor=actor,
            )
            engine, continuation_policy = await _evaluate_policy_with_fresh_engine(
                session_id, spec, conversation_store, conv, continuation_ctx
            )
            if continuation_policy.set_labels and continuation_policy.action != PolicyAction.ASK:
                await asyncio.to_thread(engine.apply_label_writes, continuation_policy.set_labels)
            # MCP input approval cannot approve a new server-policy ASK.
            if continuation_policy.action != PolicyAction.ALLOW:
                return _mcp_error_response(
                    rpc_id,
                    -32000,
                    "MCP continuation denied by policy: "
                    f"{continuation_policy.reason or 'approval required'}",
                )
            if continuation_policy.data is not None:
                arguments = cast("dict[str, object]", continuation_policy.data)

        # Retry on the runner with the user's inputResponses.
        if tier_inspection.binding is not None:
            tier_inspection = await inspect_permission_call(
                conv,
                harness=permission_harness,
                name=namespaced_name,
                arguments=arguments,
                call_id=(
                    permission_call_id
                    if pi_continuation
                    else str(permission_call_id) + ":elicitation-response"
                ),
                runner_router=runner_router,
                local_execution=tier_local_execution,
                origin_receipt=params.get("_omnigent_pi_origin_receipt"),
                execution_operation_id=operation_id if pi_continuation else None,
                registry_tool=registry_tool,
            )
            retry_permission = await authorize_permission_call(
                tier_inspection,
                request=request,
                harness=permission_harness,
                arguments=arguments,
                conversation_store=conversation_store,
                runner_router=runner_router,
            )
            if retry_permission.action != Verdict.ALLOW:
                return _mcp_error_response(rpc_id, -32000, retry_permission.reason)
            permission_execution_binding = tier_inspection.execution_binding()
        try:
            retry_resp = await runner_client.post(
                f"/v1/sessions/{session_id}/mcp/execute",
                json=_runner_execute_body(
                    {
                        "name": namespaced_name,
                        "arguments": arguments,
                        "inputResponses": elicitation_responses,
                        "requestState": mcp_request_state,
                    },
                    step="elicitation-response",
                ),
                timeout=MCP_PROXY_FORWARD_TIMEOUT_S,
            )
            retry_resp.raise_for_status()
            exec_data = retry_resp.json()
        except ConnectionError as exc:
            _logger.warning("Runner MCP retry detached: %s", exc, exc_info=True)
            if operation_id is not None:
                return _mcp_error_response(
                    rpc_id,
                    RUNNER_MCP_EXECUTION_DETACHED_CODE,
                    RUNNER_MCP_EXECUTION_DETACHED_MESSAGE,
                )
            return _mcp_error_response(rpc_id, -32000, "Runner MCP retry failed.")
        except Exception as exc:  # noqa: BLE001
            _logger.warning("Runner MCP retry failed: %s", exc, exc_info=True)
            return _mcp_error_response(rpc_id, -32000, "Runner MCP retry failed.")
        if "error" in exec_data:
            err = exec_data["error"]
            return _mcp_error_response(
                rpc_id, err.get("code", -32000), err.get("message", "unknown error")
            )
        # Multi-round MRTR: the server returned yet another
        # InputRequiredResult on the retry. Return an error rather
        # than looping indefinitely — the user can retry the tool.
        if exec_data.get("result", {}).get("input_required") is not None:
            return _mcp_error_response(
                rpc_id,
                -32000,
                "MCP server requires additional elicitation rounds (not yet supported)",
            )

    output: str = exec_data.get("result", {}).get("output", "")
    _logger.debug(
        "MCP tools/call execute: session=%r tool=%r output_len=%d",
        session_id,
        namespaced_name,
        len(output),
        extra={"session_id": session_id},
    )

    # ── TOOL_RESULT policy ───────────────────────────────────────────
    result_ctx = EvaluationContext(
        phase=Phase.TOOL_RESULT,
        content={"result": output},
        tool_name=namespaced_name,
        request_data={"name": namespaced_name, "arguments": arguments},
        actor=actor,
    )
    engine, result_policy = await _evaluate_policy_with_fresh_engine(
        session_id, spec, conversation_store, conv, result_ctx
    )

    if result_policy.set_labels and result_policy.action != PolicyAction.ASK:
        await asyncio.to_thread(engine.apply_label_writes, result_policy.set_labels)

    _logger.debug(
        "MCP tools/call TOOL_RESULT policy: session=%r tool=%r action=%r reason=%r",
        session_id,
        namespaced_name,
        result_policy.action,
        result_policy.reason,
        extra={"session_id": session_id},
    )

    if result_policy.action == PolicyAction.ASK and (
        execute_tool is not None or registry_config is not None or server_search
    ):
        output = "[Result withheld: MCP gateway result-review approval is not supported]"
    elif result_policy.action == PolicyAction.DENY:
        output = f"[Result suppressed by policy: {result_policy.reason or 'no reason given'}]"
    elif result_policy.data is not None:
        # Policy returned transformed output (e.g. PII-redacted content).
        # The TOOL_RESULT phase contract requires data to be a str; coerce
        # and warn rather than dropping the result if a policy author returns
        # the wrong type (common mistake: returning the full content dict).
        if not isinstance(result_policy.data, str):
            _logger.warning(
                "TOOL_RESULT policy data must be str; got %s — coercing via str()",
                type(result_policy.data).__name__,
            )
        output = (
            result_policy.data if isinstance(result_policy.data, str) else str(result_policy.data)
        )

    html = exec_data.get("mcp_app_html")
    if (
        registry_config is not None
        and isinstance(html, str)
        and result_policy.action == PolicyAction.ALLOW
        and result_policy.data is None
    ):
        try:
            _, app_policy = await _evaluate_policy_with_fresh_engine(
                session_id,
                spec,
                conversation_store,
                conv,
                EvaluationContext(
                    phase=Phase.TOOL_RESULT,
                    content={"result": html},
                    tool_name=namespaced_name,
                    request_data={"name": namespaced_name, "arguments": arguments},
                    actor=actor,
                ),
            )
            if (
                app_policy.action == PolicyAction.ALLOW
                and app_policy.data is None
                and not app_policy.set_labels
            ):
                (view,) = await asyncio.to_thread(
                    conversation_store.append,
                    session_id,
                    [
                        NewConversationItem(
                            type="resource_event",
                            response_id=session_id,
                            data=ResourceEventData(
                                event_type="session.resource.created",
                                resource_id="mcp-app-" + uuid.uuid4().hex,
                                resource_type="mcp_app",
                                resource={"tool": namespaced_name, "html": html},
                            ),
                        )
                    ],
                )
                _publish_external_conversation_item(session_id, view)
        except Exception:  # noqa: BLE001 — the app must never suppress a completed tool result
            _logger.warning("MCP Apps view omitted for session=%s", session_id)

    result: dict[str, Any] = {"content": [{"type": "text", "text": output}]}
    if "isError" in exec_data:
        result["isError"] = exec_data["isError"]
    return _mcp_ok_response(rpc_id, result)


def _clear_pi_model_observation(session_id: str) -> None:
    """Keep the last available choices after the runner confirms Pi is stopped."""
    previous = _model_options_cache.get(session_id, [])
    visible = [
        {key: value for key, value in row.items() if key not in ("piSettings", "isActive")}
        for row in previous
    ]
    if visible != previous:
        _model_options_cache[session_id] = visible
        _publish_model_options(session_id)


def _pi_options_for_inference_catalog(
    configured: list[dict[str, Any]], advertised: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Keep the inference binding's identities and project Pi's model capabilities."""
    if not any(row.get("piSettings") for row in advertised):
        return configured
    result = []
    for row in configured:
        model = row["id"]
        exact = [option for option in advertised if option["id"] == model]
        matches = exact or [
            option for option in advertised if option["id"].partition("/")[2] == model
        ]
        runtime_fields = (
            {
                key: matches[0][key]
                for key in ("efforts", "isActive", "piSettings")
                if key in matches[0]
            }
            if len(matches) == 1
            else {}
        )
        result.append({**row, **runtime_fields})
    return result


async def _fetch_model_options(
    runner_client: httpx.AsyncClient | None,
    session_id: str,
    conv: Conversation,
    agent_store: AgentStore | None = None,
    agent: Agent | None = None,
    *,
    conversation_store: ConversationStore | None = None,
    harness: str | _UnresolvedHarness | None = _UNRESOLVED_HARNESS,
    agent_cache: AgentCache | None = None,
    allow_host_fill: bool = True,
    host_id: str | None = None,
) -> list[dict[str, Any]]:
    """
    Resolve the Web UI model-picker options for a session.

    Catalog sources:

    * **codex-native / cursor-native / kiro-native** — a *live* catalog only
      the bound runner can read from the installed CLI. This stays
      off the snapshot hot path: the first snapshot kicks a background fetch
      and returns ``[]``; subsequent snapshots serve the cache. The cache
      outlives the runner: with no runner bound (asleep session) it keeps
      serving, and a stale-marked entry serves while a live re-fetch replaces
      it.
    * **claude-native** — the provider-neutral aliases from the exact launch
      config, refreshed from Databricks before each new terminal starts.
      With no runner bound and a cold cache (server restart while the
      session slept), the session's host resolves a pre-launch preview
      instead — the same source the new-session picker uses.
    * **claude-sdk / codex** — the session's host resolves the catalog;
      SDK runners do not serve model options.
    * **acp** — the deployment's curated provider ``models:`` shortlist from
      the session's explicit provider (provider default first). Local to the
      server, so a cold cache re-resolves inline with no runner round trip.
      Served only when the deployment actually curated a set (2+ models); a
      session configured without one shows no picker, matching pi-native's
      no-scope-when-uncurated rule.

    :param runner_client: HTTP client pointed at the bound runner, or
        ``None`` when no runner is bound.
    :param session_id: Session/conversation identifier,
        e.g. ``"conv_abc123"``.
    :param conv: Conversation row whose labels identify the wrapper.
    :param agent_store: Optional store for the ACP spec lookup; resolves
        from the runtime globals when ``None``.
    :param allow_host_fill: When ``False``, never start the background
        SDK host fill. The session-create response passes ``False``: its
        host launch runs afterwards and may still be refused by the
        revocation admission, so that response must not push a host frame.
        Ordinary snapshots keep the fill.
    :param harness: The session harness when the caller already resolved it,
        e.g. ``"acp"``; resolved here for sessions without a native wrapper
        otherwise.
    :param agent_cache: Cache the harness was resolved with, reused for the
        ACP spec load; the runtime global cache when ``None``.
    :param agent: The bound agent row when the caller already read it, so the
        harness check does not read it again.
    :param conversation_store: Store for resolving a child's inherited host in the background.
    :returns: Model options, or ``[]`` when the session has no model picker or
        the runner-owned options are not yet available.
    """
    from omnigent.acp_cli_harnesses import is_acp_harness
    from omnigent.harness_aliases import canonicalize_harness

    from .common import _bind_model_catalog, _model_catalog_attempt_at, _model_catalog_fetched_at

    wrapper = conv.labels.get(_CLAUDE_NATIVE_WRAPPER_LABEL_KEY)
    if isinstance(harness, _UnresolvedHarness):
        harness = (
            await asyncio.to_thread(
                _resolve_harness,
                conv,
                agent_store=agent_store,
                agent_cache=agent_cache,
                agent=agent,
            )
            if wrapper is None
            else None
        )
    resolved_harness = canonicalize_harness(harness)
    catalog_host_id = host_id or conv.host_id
    _bind_model_catalog(
        session_id,
        (
            catalog_host_id,
            wrapper or resolved_harness,
            conv.agent_id,
            conv.sub_agent_name,
            repr(conv.inference_snapshot),
        ),
    )
    if wrapper == _PI_NATIVE_WRAPPER_LABEL_VALUE:
        # The extension's live registry is authoritative, including models
        # authenticated through Pi's own login rather than Omnigent.
        pushed = _pushed_model_options_cache.get(session_id)
        if pushed is not None:
            return pushed
        # After server restart, refill from the host so a paused session can
        # select a model before its extension wakes and pushes a fresh catalog.
        if allow_host_fill and session_id not in _model_options_inflight:

            async def _load_pi_host_options() -> None:
                host_id = catalog_host_id
                if host_id is None and conversation_store is not None:
                    host_id = await asyncio.to_thread(routing_host_id, conv, conversation_store)
                if host_id is not None:
                    await _load_model_options_from_host(session_id, host_id, "pi-native")

            task = asyncio.create_task(_load_pi_host_options())
            _model_options_inflight[session_id] = task

            def _clear_pi_host_options_inflight(_task: asyncio.Task[None]) -> None:
                _model_options_inflight.pop(session_id, None)

            task.add_done_callback(_clear_pi_host_options_inflight)
        return []
    endpoint = _MODEL_OPTIONS_ENDPOINT_BY_WRAPPER.get(wrapper or "")
    if endpoint is None:
        # Generic ACP sessions carry no native wrapper label; their picker
        # serves the deployment's curated provider ``models:`` shortlist
        # resolved from the spec instead of a runner-owned catalog.
        if is_acp_harness(resolved_harness):
            curated = await _load_acp_model_options(
                session_id, conv, agent_store, agent=agent, agent_cache=agent_cache
            )
            if runner_client is not None and session_id not in _model_options_inflight:
                task = asyncio.create_task(
                    _load_model_options(
                        runner_client,
                        session_id,
                        f"/v1/sessions/{session_id}/model-options",
                        publish_on_change_only=True,
                        accept_empty=resolved_harness != "ag-acp",
                        acp_effort_only=True,
                    )
                )
                _model_options_inflight[session_id] = task
                task.add_done_callback(lambda _task: _model_options_inflight.pop(session_id, None))
            return _acp_model_options_with_effort(
                curated,
                _acp_effort_options_cache.get(session_id, []),
                advertised_only=resolved_harness == "ag-acp",
            )
        if resolved_harness == "pi":
            cached = _model_options_cache.get(session_id)
            if (
                allow_host_fill
                and (runner_client is not None or (catalog_host_id and not cached))
                and session_id not in _model_options_inflight
                and time.time() - _model_catalog_attempt_at.get(session_id, 0) >= 5
            ):
                from .common import _model_catalog_scope
                from .helpers import _model_options_from_wire

                scope = _model_catalog_scope.get(session_id)
                _model_catalog_attempt_at[session_id] = time.time()

                async def load_pi_options() -> None:
                    if runner_client is not None:
                        try:
                            reply = await runner_client.get(
                                f"/v1/sessions/{session_id}/model-options", timeout=15.0
                            )
                            if reply.status_code != 404:
                                reply.raise_for_status()
                                rows = _model_options_from_wire(reply.json().get("models"))
                                if _model_catalog_scope.get(session_id) == scope:
                                    previous = _model_options_cache.get(session_id, [])
                                    if rows:
                                        _model_options_cache[session_id] = rows
                                        _model_catalog_fetched_at[session_id] = time.time()
                                        if rows != previous:
                                            _publish_model_options(session_id)
                                        return
                                    _clear_pi_model_observation(session_id)
                        except (httpx.HTTPError, ValueError, AttributeError):
                            if cached:
                                return
                    if (
                        catalog_host_id
                        and _model_catalog_scope.get(session_id) == scope
                        and not _model_options_cache.get(session_id)
                    ):
                        await _load_model_options_from_host(session_id, catalog_host_id, "pi")

                task = asyncio.create_task(load_pi_options())
                _model_options_inflight[session_id] = task

                def clear_pi_inflight(finished: asyncio.Task[None]) -> None:
                    if _model_options_inflight.get(session_id) is finished:
                        _model_options_inflight.pop(session_id, None)

                task.add_done_callback(clear_pi_inflight)
            return cached or []
        if resolved_harness in {"claude-sdk", "codex"}:
            cached = _model_options_cache.get(session_id)
            if cached and time.time() - _model_catalog_fetched_at.get(session_id, 0) < 300:
                return cached
            if time.time() - _model_catalog_attempt_at.get(session_id, 0) < 5:
                return cached or []
            if allow_host_fill and catalog_host_id and session_id not in _model_options_inflight:
                _model_catalog_attempt_at[session_id] = time.time()
                task = asyncio.create_task(
                    _load_model_options_from_host(session_id, catalog_host_id, resolved_harness)
                )
                _model_options_inflight[session_id] = task

                def _clear_sdk_options_inflight(_task: asyncio.Task[None]) -> None:
                    if _model_options_inflight.get(session_id) is _task:
                        _model_options_inflight.pop(session_id, None)

                task.add_done_callback(_clear_sdk_options_inflight)
            return cached or []
        return []
    cached = _model_options_cache.get(session_id)
    if runner_client is None:
        # No runner to ask (asleep / stranded): serve the last-fetched
        # catalog so the picker stays usable for offline model changes.
        if cached:
            return cached
        # Cold cache too (e.g. the server restarted while the session
        # slept). claude-native's catalog is also resolvable by the
        # session's host — the same pre-launch source the new-session
        # picker uses — so fill it from there in the background.
        if (
            wrapper == _CLAUDE_NATIVE_WRAPPER_LABEL_VALUE
            and conv.host_id is not None
            and session_id not in _model_options_inflight
            and time.time() - _model_catalog_attempt_at.get(session_id, 0) >= 5
        ):
            _model_catalog_attempt_at[session_id] = time.time()
            task = asyncio.create_task(
                _load_model_options_from_host(session_id, conv.host_id, "claude-native")
            )
            _model_options_inflight[session_id] = task

            def _clear_host_options_inflight(_task: asyncio.Task[None]) -> None:
                if _model_options_inflight.get(session_id) is _task:
                    _model_options_inflight.pop(session_id, None)

            task.add_done_callback(_clear_host_options_inflight)
        return []
    if cached and session_id not in _model_options_stale:
        return cached
    if session_id not in _model_options_inflight:
        # Unified route first; the harness-named route is the fallback for
        # an older runner (deprecated aliases, removed in 0.11.0).
        task = asyncio.create_task(
            _load_model_options(
                runner_client,
                session_id,
                f"/v1/sessions/{session_id}/model-options",
                fallback_path=f"/v1/sessions/{session_id}/{endpoint}",
            )
        )
        _model_options_inflight[session_id] = task

        def _clear_runner_options_inflight(_task: asyncio.Task[None]) -> None:
            if _model_options_inflight.get(session_id) is _task:
                _model_options_inflight.pop(session_id, None)

        task.add_done_callback(_clear_runner_options_inflight)
    # A stale catalog serves while the re-fetch runs; success publishes
    # ``session.model_options`` so open clients re-read the snapshot.
    return cached or []


def _resolve_harness_impl_is_acp(
    conv: Conversation, agent_store: AgentStore | None, agent: Agent | None = None
) -> bool:
    """Return whether *conv* uses the ACP executor.

    :param conv: Conversation row the session snapshot was built from.
    :param agent_store: Optional store for the harness lookup; ``None`` lets
        :func:`_resolve_harness` fall back to the runtime global.
    :param agent: The bound agent row when the caller already read it.
    :returns: Whether the configured or builtin harness uses ACP.
    """
    from omnigent.acp_cli_harnesses import is_acp_harness

    harness = _resolve_harness(conv, agent_store=agent_store, agent=agent)
    return is_acp_harness(harness)


def _validate_acp_spec_models(
    spec: AgentSpec, model_override: str | None = None, harness_override: str | None = None
) -> None:
    """Validate portable model choices; the runner validates its local ACP default.

    :param spec: Resolved agent or sub-agent spec.
    :param model_override: Explicit session model, if supplied.
    :param harness_override: Session harness selection, if supplied.
    """
    from dataclasses import replace

    from omnigent.models.model_catalog import validate_acp_model

    if harness_override:
        spec = replace(
            spec,
            executor=replace(
                spec.executor, config={**spec.executor.config, "harness": harness_override}
            ),
        )
    default_model = spec.executor.model
    if not default_model:
        embedded = spec.executor.config.get("acp_agent")
        if isinstance(embedded, dict):
            default_model = embedded.get("model")
    validate_acp_model(spec, default_model)
    validate_acp_model(spec, model_override)


def _validate_session_model_selection(
    conv: Conversation, model: str | None, agent_store: AgentStore
) -> None:
    """Validate a model mutation against the resolved harness and current provider config.

    :param conv: The conversation whose model is changing.
    :param model: Requested model id, or ``None`` to restore the configured default.
    :param agent_store: Store for loading the conversation's bound agent spec.
    :raises OmnigentError: If the harness cannot be resolved or its model policy rejects the pick.
    """
    from omnigent.acp_cli_harnesses import is_acp_harness
    from omnigent.harness_aliases import canonicalize_harness
    from omnigent.harnesses.codex_native.side_chat import is_side_chat_child
    from omnigent.runtime.workflow import _find_spec_by_name

    if _is_codex_native_subagent(conv) and is_side_chat_child(conv.labels):
        return

    harness = canonicalize_harness(conv.harness_override)
    if harness and not is_acp_harness(harness):
        return
    if not harness and native_coding_agent_for_wrapper_label(
        conv.labels.get(_CLAUDE_NATIVE_WRAPPER_LABEL_KEY)
    ):
        return
    try:
        root_spec = _load_agent_spec_for_session(conv, agent_store)
        selection_spec = root_spec
        if root_spec is not None and conv.sub_agent_name:
            selection_spec = _find_spec_by_name(root_spec, conv.sub_agent_name)
        if root_spec is None or selection_spec is None:
            raise OmnigentError(
                "Cannot resolve the session's agent spec to validate model selection.",
                code=ErrorCode.INVALID_INPUT,
            )
        harness = harness or canonicalize_harness(
            selection_spec.executor.config.get("harness")
            or root_spec.executor.config.get("harness")
            or selection_spec.executor.type
        )
    except OmnigentError:
        raise
    except Exception as exc:
        raise OmnigentError(
            "Cannot load the session's agent spec to validate model selection.",
            code=ErrorCode.INVALID_INPUT,
        ) from exc
    if not harness or harness == "omnigent":
        raise OmnigentError(
            "Cannot resolve the session's harness to validate model selection.",
            code=ErrorCode.INVALID_INPUT,
        )
    if is_acp_harness(harness):
        _validate_acp_spec_models(selection_spec, model, conv.harness_override)


def _acp_model_options_with_effort(
    curated: list[dict[str, Any]],
    live: list[dict[str, Any]],
    *,
    advertised_only: bool = False,
) -> list[dict[str, Any]]:
    """Keep a curated shortlist; otherwise serve the agent's own advertisement."""
    effort_fields = (
        "efforts",
        "start_efforts",
        "supportedReasoningEfforts",
        "defaultReasoningEffort",
        "isActive",
    )
    if len(curated) < 2:
        return live
    by_id = {row["id"]: row for row in live}
    return [
        {
            **row,
            "efforts": [],
            "isActive": False,
            **{
                key: by_id.get(row["id"], {})[key]
                for key in effort_fields
                if key in by_id.get(row["id"], {})
            },
        }
        for row in curated
        if not advertised_only or row["id"] in by_id
    ]


async def _load_acp_model_options(
    session_id: str,
    conv: Conversation,
    agent_store: AgentStore | None,
    agent: Agent | None = None,
    *,
    agent_cache: AgentCache | None = None,
) -> list[dict[str, Any]]:
    """Resolve the curated picker options for a generic ACP session.

    Serves the explicitly selected provider's verified shortlist in provider
    order. The default row restores the agent's configured launch model.
    The resolved options, including an empty catalog, stay cached while the
    session sleeps without needing a runner round trip. Spec and provider
    configuration reads run off the event loop.

    Fewer than two curated models returns ``[]`` so callers use the agent's catalog.

    :param session_id: Session/conversation identifier, e.g. ``"conv_abc"``.
    :param conv: Conversation row the options are resolved for.
    :param agent_store: Store for the bound-agent spec load; ``None`` falls
        back to the runtime global store.
    :param agent_cache: Cache for the bundle load; ``None`` falls back to the
        runtime global cache.
    :param agent: The bound agent row when the caller already read it, so the
        spec load does not read it again.
    :returns: Option dicts (``id`` / ``displayName`` / ``isDefault``), or
        ``[]`` when nothing was curated.
    """
    cached = _model_options_cache.get(session_id)
    if cached is not None:
        return cached
    if agent_store is None:
        from omnigent.runtime._globals import _agent_store

        agent_store = _agent_store
    if agent_store is None:
        return []
    # Preserve the loader's call shape for callers without prefetched state.
    loader_kwargs: dict[str, Agent | AgentCache] = {}
    if agent is not None:
        loader_kwargs["agent"] = agent
    if agent_cache is not None:
        loader_kwargs["agent_cache"] = agent_cache
    spec = await asyncio.to_thread(
        _load_agent_spec_for_session, conv, agent_store, **loader_kwargs
    )
    if spec is None:
        return []
    from omnigent.models.model_catalog import _acp_launch_model, acp_curated_models
    from omnigent.runtime.workflow import _find_spec_by_name

    def resolve_options() -> list[dict[str, Any]]:
        resolved_spec = spec
        if conv.sub_agent_name:
            resolved_spec = _find_spec_by_name(spec, conv.sub_agent_name) or spec
        curated = acp_curated_models(resolved_spec)
        if len(curated) < 2:
            return []
        default_model = _acp_launch_model(resolved_spec)
        return [
            {"id": model_id, "displayName": model_id, "isDefault": model_id == default_model}
            for model_id in curated
        ]

    options = await asyncio.to_thread(resolve_options)
    _model_options_cache[session_id] = options
    _model_options_stale.discard(session_id)
    _publish_model_options(session_id)
    return options


# The tunnel transport does not enforce httpx timeouts, so the runner status
# probe below is bounded here. Healthy runners answer from memory (99.85% of
# production probes finish inside 5 s), and the runner's own launch-config
# read of this snapshot has a 10 s budget the bound must leave room for.
_RUNNER_STATUS_PROBE_TIMEOUT_S: float = 5.0
# A non-200 that arrives within this is a prompt answer from a responsive
# runner (a freshly bound one answers 404 until session init lands) and is
# asked again next snapshot; a slower one counts as a slow probe.
_RUNNER_STATUS_PROBE_SLOW_S: float = 1.0
# After a slow probe the session's probe is skipped for a window that doubles
# per consecutive slow probe up to the cap, so a runner stalled for hours
# costs a probe every few minutes instead of every window. A prompt answer
# resets the streak.
_RUNNER_STATUS_PROBE_BACKOFF_S: float = 30.0
_RUNNER_STATUS_PROBE_BACKOFF_CAP_S: float = 300.0


def _runner_status_probe_window_s(failures: int) -> float:
    """
    Return the skip window after *failures* consecutive slow probes.

    :param failures: Consecutive slow probes so far, e.g. ``1`` after the first.
    :returns: Seconds to skip the probe, e.g. ``30.0`` then ``60.0``, capped.
    """
    return min(
        _RUNNER_STATUS_PROBE_BACKOFF_S * (2 ** (failures - 1)),
        _RUNNER_STATUS_PROBE_BACKOFF_CAP_S,
    )


async def _probe_runner_live_status(
    runner_client: httpx.AsyncClient, session_id: str, runner_id: str | None = None
) -> str | None:
    """
    Ask a session's bound runner for its live status, bounded, shared, and backed off.

    Concurrent snapshots of one session await the same in-flight probe. A 200
    fills ``_session_status_cache`` only if no live event has filled it meanwhile.
    A timeout, transport failure, or slow reply without a status puts the session
    in a skip window that doubles per consecutive slow probe.

    :param runner_client: HTTP client pointed at the session's runner.
    :param session_id: Session/conversation identifier, e.g. ``"conv_abc123"``.
    :param runner_id: The session's bound runner, e.g.
        ``"runner_0123456789abcdef"``. A skip window recorded against a
        different runner is discarded so a rebound session is probed at once.
    :returns: The newer cached status or the runner's raw status, e.g.
        ``"running"``, or ``None`` when the probe is in backoff, timed out,
        failed, or returned a non-200.
    """
    probe = _runner_status_probe_inflight.get(session_id)
    if probe is None:
        backoff = _runner_status_probe_backoff.get(session_id)
        if backoff is not None and backoff.runner_id != runner_id:
            _runner_status_probe_backoff.pop(session_id, None)
        elif backoff is not None and time.monotonic() < backoff.skip_until:
            return None
        probe = asyncio.create_task(_run_runner_status_probe(runner_client, session_id, runner_id))
        _runner_status_probe_inflight[session_id] = probe
    # Shielded so one cancelled snapshot request does not abort the probe the
    # other waiters share.
    return await asyncio.shield(probe)


async def _run_runner_status_probe(
    runner_client: httpx.AsyncClient, session_id: str, runner_id: str | None
) -> str | None:
    """
    Run one bounded runner status probe and record its outcome.

    :param runner_client: HTTP client pointed at the session's runner.
    :param session_id: Session/conversation identifier, e.g. ``"conv_abc123"``.
    :param runner_id: The session's bound runner, recorded with any skip window.
    :returns: The newer cached status or the runner's raw status on a 200,
        else ``None``.
    """
    started = time.monotonic()
    try:
        try:
            resp = await asyncio.wait_for(
                runner_client.get(
                    f"/v1/sessions/{session_id}", timeout=_RUNNER_STATUS_PROBE_TIMEOUT_S
                ),
                timeout=_RUNNER_STATUS_PROBE_TIMEOUT_S,
            )
        except TimeoutError:
            failure = f"no answer within {_RUNNER_STATUS_PROBE_TIMEOUT_S:g}s"
        except (httpx.HTTPError, ConnectionError) as exc:
            failure = f"{type(exc).__name__}: {exc}"
        else:
            elapsed = time.monotonic() - started
            if resp.status_code == 200:
                try:
                    payload = resp.json()
                except ValueError:
                    payload = None
                if isinstance(payload, dict):
                    # Probes fill a cold cache; a turn edge received while the
                    # request waited takes precedence over its sampled status.
                    published_status = _session_status_cache.get(session_id)
                    if published_status is not None:
                        _runner_status_probe_backoff.pop(session_id, None)
                        return published_status
                    raw = str(payload.get("status", "idle"))
                    previous = _session_status_cache.get(session_id)
                    _note_running_edge(session_id, previous, raw)
                    _session_status_cache[session_id] = raw
                    if raw in ("idle", "running", "waiting", "failed"):
                        session_live_state.persist_live_status(
                            session_id,
                            raw,
                            check_real_turn_settle=(
                                raw == "idle" and previous in (None, "running", "waiting")
                            ),
                        )
                        _publish_child_status_to_parent(session_id, raw)
                    _runner_status_probe_backoff.pop(session_id, None)
                    return raw
                failure = "HTTP 200 with a malformed body"
            elif elapsed < _RUNNER_STATUS_PROBE_SLOW_S:
                _runner_status_probe_backoff.pop(session_id, None)
                _logger.debug(
                    "Runner status probe for session=%s answered HTTP %s",
                    session_id,
                    resp.status_code,
                    extra={"session_id": session_id},
                )
                return None
            else:
                failure = f"HTTP {resp.status_code} after {elapsed:.1f}s"
        previous = _runner_status_probe_backoff.get(session_id)
        failures = (previous.failures if previous is not None else 0) + 1
        window = _runner_status_probe_window_s(failures)
        _runner_status_probe_backoff[session_id] = _RunnerStatusProbeBackoff(
            skip_until=time.monotonic() + window, failures=failures, runner_id=runner_id
        )
        _logger.warning(
            "Runner status probe for session=%s failed (%s); skipping it for %.0fs",
            session_id,
            failure,
            window,
            extra={"session_id": session_id},
        )
        return None
    finally:
        _runner_status_probe_inflight.pop(session_id, None)


async def _get_session_snapshot(
    conv_store: ConversationStore,
    session_id: str,
    permission_level: int | None = None,
    agent_store: AgentStore | None = None,
    agent_cache: AgentCache | None = None,
    conversation: Conversation | None = None,
    liveness_lookup: Callable[[list[str]], dict[str, SessionLiveness]] | None = None,
    include_items: bool = True,
    include_live_status: bool = True,
    runner_exit_reports: RunnerExitReports | None = None,
    refresh_state: bool = False,
    host_store: HostStore | None = None,
    sandbox_config: ManagedSandboxDeployment | None = None,
    viewer_id: str | None = None,
    request: Request | None = None,
    include_usage: bool = True,
    allow_host_fill: bool = True,
    agent: Agent | None = None,
    harness: str | _UnresolvedHarness | None = _UNRESOLVED_HARNESS,
) -> SessionResponse:
    """
    Read a full session snapshot from the store.

    Centralizes the create/get response building so both endpoints
    return identical projections. The lifecycle ``status`` is
    derived from the relay-fed ``_session_status_cache``, falling back to
    the persisted relay status after a server recycle (the tasks table is gone).

    :param conv_store: The conversation store to read from.
    :param session_id: Session/conversation identifier,
        e.g. ``"conv_abc123"``.
    :param permission_level: The requesting user's numeric level
        on this session, or ``None`` when permissions are disabled.
    :param agent_store: Optional agent store used to look up the
        bound agent's bundle location. ``None`` in legacy call sites
        that don't yet pass it.
    :param agent_cache: Optional agent cache used to load the parsed
        spec from the bundle (provides ``llm_model`` and
        ``context_window``). ``None`` in legacy call sites.
    :param conversation: The already-fetched conversation row to reuse,
        skipping the ``get_conversation`` read. Pass it when the caller
        just authorized the session (which fetched the same row) so the
        snapshot doesn't re-read it. ``None`` reads it here as before.
    :param liveness_lookup: Bulk session-liveness lookup (the server's
        ``_bulk_session_liveness``) used to populate ``runner_online``
        and ``host_online`` on the snapshot. ``None`` (e.g. focused
        tests) leaves both fields ``None`` so the client falls back to
        its ``/health`` poll.
    :param include_items: When ``False``, skip the committed-items read
        and return ``items=[]``. Callers that hydrate the transcript
        through ``GET /sessions/{id}/items`` (the web chat surface)
        pass ``False`` to avoid a redundant history read and serialization.
    :param include_live_status: When ``False``, skip the live-status probe
        of the session's bound runner on a status-cache miss and report
        ``status`` from the cached or persisted value. Runner-owned reads
        pass ``False`` — the probe targets the very runner waiting on this
        response.
    :param include_usage: When ``False``, skip subtree usage aggregation and
        return unknown usage with ``usage_included=False``. Launch metadata
        does not need usage; display clients can fetch it separately.
    :param refresh_state: When ``True``, clear runner-backed snapshot
        overlays for this session before building the response. Browser
        reloads use this so a refresh re-reads current live-session
        capabilities instead of serving stale AP-process caches.
    :param allow_host_fill: When ``False``, the snapshot starts no
        background SDK host catalog fill (see
        :func:`_fetch_model_options`). The session-create response passes
        ``False`` because its host launch still has to pass the
        revocation admission after this snapshot is built.
    :param agent: The already-fetched bound agent row to reuse, skipping the
        ``agent_store.get`` read here and in the harness resolutions below.
        ``None`` reads it here as before.
    :returns: The fully populated :class:`SessionResponse`.
    :raises OmnigentError: 404 if no session exists, 500 if the
        underlying conversation has no agent binding
        (see :func:`_build_session_response`).
    """
    conv = conversation
    if conv is None:
        conv = await asyncio.to_thread(conv_store.get_conversation, session_id)
    if conv is None:
        raise _session_not_found()
    # Return the most recent committed items while preserving the
    # SessionResponse contract that ``items`` is chronological. The
    # store's default page is the oldest 100 (``order="asc"``), which
    # makes long-session reconnects appear stale in clients that use the
    # snapshot directly.
    items: list[ConversationItem] = []
    if include_items:
        items_page = await asyncio.to_thread(
            conv_store.list_items,
            conversation_id=session_id,
            limit=100,
            order="desc",
        )
        items = list(reversed(items_page.data))
    # Resolve the bound runner client once — used for live status (on a
    # status-cache miss) and for native model options below.
    #
    # Prefer the router (multi-runner deployments wire only
    # ``set_runner_router``; the legacy ``get_runner_client`` singleton
    # stays ``None`` there). Fall back to the legacy singleton for
    # single-runner / in-process tests.
    from omnigent.runtime import get_runner_client, get_runner_router

    runner_client: httpx.AsyncClient | None = None
    runner_router = get_runner_router()
    if runner_router is not None:
        try:
            # Pass the authorized row: the router's own point read would be a
            # second read of the conversation this snapshot already holds, and on
            # a split-DB deployment that is one round trip per backend.
            routed = await asyncio.to_thread(
                runner_router.client_for_session_resources, session_id, conversation=conv
            )
            runner_client = routed.client
        except (LookupError, httpx.HTTPError, OmnigentError):
            _logger.debug(
                "No runner bound for session=%s on snapshot build",
                session_id,
                extra={"session_id": session_id},
            )
    if runner_client is None:
        runner_client = get_runner_client()

    if refresh_state:
        wrapper = conv.labels.get(_CLAUDE_NATIVE_WRAPPER_LABEL_KEY)
        # Cursor effort/model changes refresh snapshots; keep its previous
        # options visible until the asynchronous CLI re-fetch replaces them.
        # Other live catalogs retain their existing drop-on-refresh contract.
        _invalidate_runner_backed_snapshot_state(
            session_id,
            cancel_inflight=False,
            drop_model_options=(
                runner_client is not None and wrapper != _CURSOR_NATIVE_WRAPPER_LABEL_VALUE
            ),
        )

    # Native runners inject a prompt and return before the CLI turn ends.
    # Their generic GET status can therefore be idle while the persisted
    # status-file/hook signal is still running. Preserve that signal on restart.
    activity_unverified = conv.labels.get(_SUBAGENT_ACTIVITY_UNVERIFIED_LABEL_KEY) == "true"
    if activity_unverified:
        _session_status_cache[session_id] = "activity_unverified"
        status = "idle"
    else:
        status = _session_status_from_cache(session_id, conv.live_status)
    if status == "idle" and not activity_unverified:
        # Cache miss (or truly idle): either the server restarted, or the
        # relay has not yet published the first ``"running"`` event for a
        # freshly bound session (the relay's GET /stream is still in its
        # tunnel handshake). Ask the runner for live status so we don't
        # synthesize a stale ``"idle"`` while a turn is actually in flight.
        # ``_session_status_from_cache`` already collapses the fine-grained
        # relay values (``"waiting"`` → ``"running"``), so the raw cache value
        # is only needed here when it is actually missing (None).
        if (
            include_live_status
            and _session_status_cache.get(session_id) is None
            and runner_client is not None
        ):
            await _probe_runner_live_status(runner_client, session_id, conv.runner_id)
            status = _session_status_from_cache(session_id, conv.live_status)
    # last_total_tokens and last_task_error come from the context-tokens
    # label written by the forwarder (tasks table has been removed).
    last_total_tokens: int | None = None
    last_task_error: dict[str, str] | None = None
    raw_label = conv.labels.get(_LAST_CONTEXT_TOKENS_LABEL_KEY)
    if isinstance(raw_label, str) and raw_label.isdigit():
        last_total_tokens = int(raw_label)
    last_task_error = _last_task_error_from_labels(conv.labels)
    # Runner-crash durability: when the bound runner reported an unexpected exit,
    # surface its cause as last_task_error so a reload still renders the error
    # banner. The report is keyed by the current runner_id, so a relaunch stops matching.
    if runner_exit_reports is not None and conv.runner_id is not None:
        exit_error = runner_exit_reports.get(conv.runner_id)
        runner_ran = (
            runner_exit_reports.was_connected(conv.runner_id)
            or session_live_state.last_liveness_stamp(conv.runner_id) is not None
        )
        # A cause recorded by a previous runner attempt is stale once a new
        # runner is bound; surface that runner's exit instead of hiding it.
        cause_runner = _last_task_error_runner_id_from_labels(conv.labels)
        stale_cause = (
            last_task_error is not None
            and cause_runner is not None
            and cause_runner != conv.runner_id
        )
        if (
            exit_error is not None
            and (status != "idle" or not runner_ran)
            and (status != "failed" or last_task_error is None or stale_cause)
        ):
            last_task_error = {
                "code": RUNNER_PROCESS_CRASH if runner_ran else "runner_failed_to_start",
                "message": exit_error,
            }
            status = "failed"
    # The start of the current running period as the server observed it: the
    # in-memory stamp on the tunnel-holding replica first, the persisted label
    # as the restart / other-replica fallback. Only meaningful while running.
    running_since: int | None = None
    if status == "running":
        running_since = _session_running_since_cache.get(session_id)
        if running_since is None:
            raw_running_since = conv.labels.get(_RUNNING_SINCE_LABEL_KEY)
            if isinstance(raw_running_since, str) and raw_running_since.isdigit():
                running_since = int(raw_running_since)
    llm_model: str | None = None
    context_window: int | None = None
    agent_name: str | None = None
    harness_owns_model = False
    if agent_store is not None and agent_cache is not None and conv.agent_id is not None:
        try:
            if agent is None or agent.id != conv.agent_id:
                agent = await asyncio.to_thread(agent_store.get, conv.agent_id)
            if agent is not None:
                agent_name = agent.name
                if agent.bundle_location is not None:
                    # Offload to a worker thread: on a cold cache this fetches
                    # the bundle from the artifact store and parses the spec —
                    # blocking IO that would otherwise stall the single-worker
                    # event loop on every page-load snapshot.
                    loaded = await asyncio.to_thread(
                        agent_cache.load,
                        agent.id,
                        agent.bundle_location,
                        expand_env=agent.operator_authored,
                    )
                    resolved_spec: AgentSpec | None = loaded.spec
                    if conv.sub_agent_name:
                        _sub_spec = _find_spec_by_name(loaded.spec, conv.sub_agent_name)
                        if _sub_spec is None:
                            # Unresolvable sub_agent_name — fall back to parent spec. A native
                            # sub-agent (e.g. Claude Code's general-purpose) is named by the
                            # CLI and never appears in the spec, so only warn for spec names.
                            wrapper = conv.labels.get(_CLAUDE_NATIVE_WRAPPER_LABEL_KEY, "")
                            if not wrapper.endswith("-subagent"):
                                _logger.warning(
                                    "Sub-agent %r for session %s did not resolve in the parent "
                                    "spec; snapshot reports the parent's identity. Likely a "
                                    "renamed/removed sub-agent or stale session metadata.",
                                    conv.sub_agent_name,
                                    session_id,
                                    extra={"session_id": session_id},
                                )
                        else:
                            resolved_spec = _sub_spec
                    if resolved_spec is not None:
                        # A self-authenticated harness (own-auth ACP) picks its
                        # own model: the spec's pin is not what the session
                        # runs, so claim neither it nor its context window.
                        effective_harness = conv.harness_override or _spec_harness(resolved_spec)
                        harness_owns_model = harness_owns_its_credential(effective_harness)
                        # Prefer the spec's name over the agent row's: a
                        # switch-created session-scoped clone is named
                        # "<builtin> (switch ag_…)" for row disambiguation,
                        # but clients display agent_name verbatim — the spec
                        # carries the clean identity (e.g. "claude-native-ui").
                        if resolved_spec.name:
                            agent_name = resolved_spec.name
                        llm_model = None if harness_owns_model else resolved_spec.executor.model

                        # Offload: may fetch a provider catalog (blocking IO).
                        context_window = await asyncio.to_thread(
                            resolve_effective_context_window,
                            None if harness_owns_model else resolved_spec.executor.context_window,
                            llm_model,
                            model_override=conv.model_override,
                        )
        except Exception:  # noqa: BLE001
            pass
    # The harness's own report is the display authority: when a session has
    # a verbatim ``reported_model``, it supersedes the spec-derived value on
    # the wire's ``llm_model`` field (the web renders and highlights only
    # from this).
    if reported_model := concrete_reported_model(conv.reported_model):
        llm_model = reported_model
    # Codex model options are also runner-owned: they come from the
    # session's live Codex app-server ``model/list`` response. Best-effort
    # and cache-backed so a snapshot poll cannot wedge the
    # runner while a turn is active.
    from omnigent.acp_cli_harnesses import is_acp_harness
    from omnigent.harness_aliases import canonicalize_harness
    from omnigent.server.routes.sandbox_inference import configured_snapshot, inference_service

    inference_configured = configured_snapshot(conv.inference_snapshot)
    inference_error = None
    catalog_host_id: str | None = None
    sdk_catalog_scope: tuple[object, ...] | None = None
    # Resolved once, off the event loop: the model picker and the response
    # both need it, and resolving reads the agent row and its bundle.
    if isinstance(harness, _UnresolvedHarness):
        harness = await asyncio.to_thread(
            _resolve_harness, conv, agent_store=agent_store, agent_cache=agent_cache, agent=agent
        )
    if inference_configured and conv.inference_snapshot is not None:
        catalog = (
            await inference_service(request).catalog(conv.inference_snapshot)
            if request is not None
            else conv.inference_snapshot["catalog"]
        )
        model_options = catalog["models"]
        if harness == "pi":
            pi_rows = await _fetch_model_options(
                runner_client,
                session_id,
                conv,
                agent_store,
                agent=agent,
                harness=harness,
                allow_host_fill=allow_host_fill,
                host_id=await asyncio.to_thread(effective_host_id, conv_store, conv),
            )
            model_options = _pi_options_for_inference_catalog(model_options, pi_rows)
        inference_error = catalog.get("error")
        if not conv.reported_model:
            llm_model = conv.model_override or catalog.get("default_model")
    else:
        catalog_host_id = await asyncio.to_thread(effective_host_id, conv_store, conv)
        model_options = await _fetch_model_options(
            runner_client,
            session_id,
            conv,
            agent_store,
            agent=agent,
            conversation_store=conv_store,
            harness=harness,
            agent_cache=agent_cache,
            allow_host_fill=allow_host_fill,
            host_id=catalog_host_id,
        )
        catalog_harness = canonicalize_harness(harness)
        if not model_options and allow_host_fill and catalog_harness == "codex":
            sdk_catalog_scope = _model_catalog_scope.get(session_id)
        if not conv.reported_model and is_acp_harness(harness):
            live_options = _acp_effort_options_cache.get(session_id) or model_options
            active = next((row.get("id") for row in live_options if row.get("isActive")), None)
            if active and active != "__default__":
                llm_model = active
    # Dynamic override from the forwarder (real Claude Code window).
    # Only present after the first statusLine tick; before that the
    # spec default applies.
    raw_window_label = conv.labels.get(_LAST_CONTEXT_WINDOW_LABEL_KEY)
    if isinstance(raw_window_label, str) and raw_window_label.isdigit():
        observed = int(raw_window_label)
        if observed > 0:
            context_window = observed
    permission_store = (
        getattr(request.app.state, "permission_store", None) if request is not None else None
    )

    def _read_overlays() -> tuple[
        dict[str, SessionLiveness] | None,
        dict[str, Any],
        Host | None,
        list[dict[str, Any]],
        dict[str, SessionFamily] | None,
    ]:
        # Independent reads share one worker-thread hop: each hop waits in the
        # default executor's queue, which dominates latency on a busy replica.
        # Liveness hits the conversations + hosts tables; left None when no
        # lookup is wired (focused tests).
        liveness = liveness_lookup([session_id]) if liveness_lookup is not None else None
        # Display costs include descendants. Empty usage marks a skipped aggregate;
        # None would fall back to the parent's own spend and under-report it.
        usage = (
            load_session_usage(conv.id, conv_store, root_conversation_id=conv.root_conversation_id)
            if include_usage
            else {}
        )
        # Static signal telling the open view a host-bound, host-down session is a
        # resumable managed host it can wake by sending a message, vs a terminal
        # host_offline dead-end. Computed independently of liveness_lookup (the web
        # chat passes include_liveness=False, so host_online is None here and
        # liveness arrives via the poll/stream). One indexed host read, gated to
        # host-bound sessions.
        host = (
            host_store.get_host(conv.host_id)
            if host_store is not None and sandbox_config is not None and conv.host_id is not None
            else None
        )
        pending = _pending_elicitation_snapshot_for_session(conv_store, conv)
        families = None
        if request is not None:
            from omnigent.server.session_families import project_families

            _, families = project_families(conv_store, permission_store, [conv], viewer_id)
        return liveness, usage, host, pending, families

    liveness, subtree_usage, host_for_resume, pending_events, families = await asyncio.to_thread(
        _read_overlays
    )
    runner_online: bool | None = None
    host_online: bool | None = None
    if liveness is not None:
        result = liveness.get(session_id)
        if result is not None:
            runner_online = result.runner_online
            host_online = result.host_online
    host_resumable = False
    if host_for_resume is not None and sandbox_config is not None:
        host_resumable = host_resume_supported(host_for_resume, sandbox_config)
    # A claude-native turn waiting on its background agent keeps the collapsed
    # ``running`` status: released headless ``-p`` clients stop polling on any
    # other value and would return before the agent's result. The agents ride
    # alongside, and clients that know the field read the session as waiting.
    background_agents = (
        _session_background_agents_cache.get(session_id)
        if status == "running" and _session_status_cache.get(session_id) == "waiting"
        else None
    )
    # The sweeper owns the per-agent cold-after read (owner resolution +
    # preferences). Without one — focused tests, or a request-free caller —
    # the response keeps the per-family rule.
    cold_after_s: int | None = None
    if request is not None:
        sweeper = getattr(request.app.state, "child_keep_warm", None)
        if sweeper is not None:
            cold_after_s = await asyncio.to_thread(
                sweeper.cold_after_for,
                conv,
                getattr(request.app.state, "user_preferences_store", None),
            )
    response = await asyncio.to_thread(
        _build_session_response,
        conv,
        items,
        status,
        permission_level,
        background_agents=background_agents,
        background_task_count=_session_background_task_count_cache.get(session_id),
        background_tasks=_session_background_tasks_cache.get(session_id),
        llm_model=llm_model,
        context_window=context_window,
        last_total_tokens=last_total_tokens,
        last_task_error=last_task_error,
        agent_name=agent_name,
        model_options=model_options,
        runner_online=runner_online,
        host_online=host_online,
        host_resumable=host_resumable,
        pending_elicitation_events=pending_events,
        subtree_usage=subtree_usage,
        viewer_id=viewer_id,
        agent_store=agent_store,
        agent_cache=agent_cache,
        conv_store=conv_store,
        cold_after_s=cold_after_s,
        harness=harness,
        agent=agent,
    )
    if families is not None:
        response.family = families.get(conv.id)
        if (
            response.family
            and response.family.pinned
            and response.family.representative_id == conv.id
        ):
            response.labels[PINNED_LABEL_KEY] = response.family.pinned_at or "1"
    response.side_chat_settings_supported = await _runner_supports_side_chat_settings(
        conv, conv_store, getattr(request.app.state, "tunnel_registry", None) if request else None
    )
    from omnigent.harnesses.codex_native.side_chat import is_side_chat_child

    if (
        _is_codex_native_subagent(conv)
        and is_side_chat_child(conv.labels)
        and conv.parent_conversation_id is not None
    ):
        parent = await asyncio.to_thread(conv_store.get_conversation, conv.parent_conversation_id)
        side_chat_router = getattr(request.app.state, "runner_router", None) if request else None
        supported = _codex_side_chat_resume_capability(
            parent,
            side_chat_router,
            getattr(request.app.state, "host_registry", None) if request else None,
        )
        resume_label = "omnigent.codex_native.side_chat_resume"
        if supported is None:
            response.labels.pop(resume_label, None)
        else:
            response.labels[resume_label] = "true" if supported else "false"
        if (
            supported is False
            and parent is not None
            and parent.runner_id
            and conv.runner_id
            and parent.runner_id != conv.runner_id
            and side_chat_router is not None
            and side_chat_router.runner_is_online(parent.runner_id)
            and not side_chat_router.runner_is_online(conv.runner_id)
        ):
            # A connected legacy replacement cannot access the old thread.
            # Keep the inferred close in the snapshot so an upgrade can recover it.
            response.labels[CLOSED_LABEL_KEY] = CLOSED_LABEL_VALUE
    response.inference_configured = inference_configured
    response.inference_error = inference_error
    if is_acp_harness(harness) and runner_client is not None:
        active = next(
            (
                row.get("acpSettings")
                for row in _acp_effort_options_cache.get(session_id, [])
                if row.get("isActive") is True
            ),
            None,
        )
        if isinstance(active, dict):
            with contextlib.suppress(ValidationError):
                response.acp_settings = AcpSessionSettingsReadback.model_validate(
                    {**active, "state": "observed"}
                )
    if harness == "pi" and runner_client is not None:
        pi_observation = next(
            (row.get("piSettings") for row in model_options if row.get("isActive") is True),
            None,
        )
        if isinstance(pi_observation, dict):
            with contextlib.suppress(ValidationError):
                response.pi_settings = PiSessionSettingsReadback.model_validate(pi_observation)
    if (
        harness == "pi"
        and response.pi_settings is None
        and conv.labels.get(PI_SETTINGS_DEFERRED_LABEL) == "true"
    ):
        response.pi_settings = PiSessionSettingsReadback(state="deferred")
    response.usage_included = include_usage
    response.running_since = running_since
    from omnigent.server.host_load_queue import presentation

    response.startup_hold = presentation(conv)
    startup_store = (
        getattr(request.app.state, "startup_store", None) if request is not None else None
    )
    if startup_store is not None:
        from omnigent.entities.session_startup import SessionStartupStatus

        response.startup = await asyncio.to_thread(startup_store.presentation, session_id)
        if (
            isinstance(response.startup, SessionStartupStatus)
            and permission_level is not None
            and permission_level < 4
        ):
            response.startup.can_cancel = False
    startup = getattr(request.app.state, "startup_inputs", None) if request is not None else None
    if startup is not None and STARTUP_LABEL in conv.labels:
        queued, response.failed_inputs = await startup.snapshot(session_id)
        known = {item["pending_id"] for item in response.pending_inputs}
        response.pending_inputs.extend(item for item in queued if item["pending_id"] not in known)
    if response.startup_hold is not None and request is not None:
        queued, failed = await request.app.state.host_load_inputs.snapshot(session_id)
        known = {item["pending_id"] for item in response.pending_inputs}
        response.pending_inputs.extend(item for item in queued if item["pending_id"] not in known)
        known_failed = {item["pending_id"] for item in response.failed_inputs}
        response.failed_inputs.extend(
            item for item in failed if item["pending_id"] not in known_failed
        )
    # Read last so a catalog published while building the snapshot wins.
    if sdk_catalog_scope is not None:
        options = await _cached_codex_sdk_model_options(
            request, conv, catalog_host_id, "codex", sdk_catalog_scope
        )
        response.model_options = [NativeModelOption.model_validate(option) for option in options]
    return response


def _read_session_snapshot_inputs(
    user_id: str | None,
    session_id: str,
    permission_store: PermissionStore | None,
    conversation_store: ConversationStore,
    agent_store: AgentStore,
) -> tuple[SessionAccess, Conversation, Agent | None]:
    """Authorize a snapshot read and fetch its store inputs over one checkout.

    Read authorization and snapshot inputs synchronously (for
    :func:`asyncio.to_thread`) in one :func:`shared_read_scope`; the scope is
    released before the snapshot's network lookups.

    :returns: The access result, the conversation (read here when the access
        check did not), and the bound agent row, or ``None`` when the session
        has no agent binding, the row is gone, or its read failed.
    :raises OmnigentError: 401 / 403 / 404 from the access check, or 404 when
        the conversation does not exist.
    """
    with shared_read_scope():
        access = require_access_and_level_sync(
            user_id, session_id, LEVEL_READ, permission_store, conversation_store
        )
        conv = access.conversation
        if conv is None:
            conv = conversation_store.get_conversation(session_id)
        if conv is None:
            raise _session_not_found()
        agent: Agent | None = None
        if conv.agent_id is not None:
            try:
                agent = agent_store.get(conv.agent_id)
            except Exception:  # noqa: BLE001 - enrichment only; the snapshot retries best-effort
                # Clear the failed transaction before subsequent shared reads.
                rollback_shared_reads()
                _logger.warning(
                    "Agent row read failed on snapshot build for session=%s",
                    session_id,
                    exc_info=True,
                    extra={"session_id": session_id},
                )
    return access, conv, agent


__all__ = [
    "_ARCHIVE_IDLE_MAX_WAIT_S",
    "_ARCHIVE_IDLE_POLL_S",
    "_ARCHIVE_IDLE_SETTLE_S",
    "SteerRefusedError",
    "_accumulate_session_usage",
    "_archive_idle_deferred",
    "_archive_stop",
    "_best_effort_stop",
    "_bind_and_launch_managed_runner",
    "_build_native_terminal_message_event",
    "_build_session_list_item",
    "_build_session_response",
    "_cancel_pending_archive_stop",
    "_cancel_runner_relays",
    "_child_session_summaries_from_conversations",
    "_create_session_from_bundle",
    "_create_session_from_existing_agent",
    "_deliver_with_retry",
    "_detached_stop_tasks",
    "_dispatch_session_event_to_runner",
    "_drive_terminal_resolved_elicitation",
    "_drive_terminal_resolved_elicitation_from_store",
    "_enrich_terminal_status_with_subagent_output",
    "_ensure_native_terminal_ready",
    "_ensure_runner_relay",
    "_ensure_runner_relay_ready",
    "_ensure_runner_session_initialized",
    "_evaluate_input_policy",
    "_evaluate_tool_call_policy",
    "_fetch_model_options",
    "_forward_event_to_runner",
    "_forward_native_subagent_terminal_failure",
    "_forward_native_terminal_message",
    "_gateway_backed",
    "_get_session_snapshot",
    "_handle_mcp_tools_call",
    "_heal_subagent_runner_binding_via_parent",
    "_hold_native_ask_gate",
    "_is_native_terminal_session",
    "_kick_managed_relaunch",
    "_kick_managed_wake",
    "_labels_for_viewer",
    "_maybe_relaunch_managed_sandbox",
    "_maybe_wake_stale_resumable_managed_sandbox",
    "_native_subagent_wrapper_labels",
    "_native_terminal_runtime",
    "_persist_external_antigravity_subagent_start",
    "_persist_external_codex_subagent_start",
    "_persist_external_conversation_item",
    "_persist_external_conversation_items",
    "_persist_external_devin_subagent_start",
    "_persist_external_session_usage",
    "_persist_host_launch_failure_turn",
    "_persist_model_change_note",
    "_persist_native_cumulative_usage",
    "_persist_native_terminal_failure",
    "_persist_session_event",
    "_persist_unlisted_model_notice",
    "_post_system_message",
    "_publish_and_wait_for_harness_elicitation",
    "_publish_runner_recovered_status",
    "_publish_subtree_cost_to_ancestors",
    "_raise_if_managed_wake_misses_host_tunnel",
    "_read_session_snapshot_inputs",
    "_recover_subagent_status_forward_via_parent",
    "_register_policy_elicitation",
    "_relay_runner_stream",
    "_resolve_elicitation",
    "_run_managed_launch",
    "_run_managed_wake",
    "_runner_reject_detail",
    "_schedule_deferred_elicitation_clear",
    "_spawn_archive_fence",
    "_spawn_archive_stop",
    "_spawn_gateway_backed",
    "_spawn_native_approval_popup_forward",
    "_spawn_native_blocked_notice_forward",
    "_stop_host_runner_intentionally",
    "_wait_for_archive_idle",
    "_wait_for_host_bound_runner_client",
    "_wait_for_host_reconnect",
    "_wake_parent_for_blocked_child",
    "cancel_detached_elicitation_tasks",
    "configure_subagent_block_notifier",
    "ensure_runner_connected",
    "start_detached_elicitation",
]
