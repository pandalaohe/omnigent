"""Runner FastAPI app — spawns harness subprocesses and dispatches to them.

Per ``designs/RUNNER.md`` §1, the runner owns harness subprocesses.
It resolves the harness type + spawn-env from the agent spec (either
via a spec_resolver callback for in-process use, or via
GET /v1/agents/{id}/contents for out-of-process use).
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import dataclasses
import functools
import hashlib
import itertools
import json
import logging
import math
import os
import re
import sqlite3
import time
import urllib.parse
import uuid
from collections import OrderedDict
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, cast
from weakref import WeakValueDictionary

if TYPE_CHECKING:
    # Type-only import: the runner keeps codex deps out of its runtime import
    # graph (they are imported lazily inside the codex-native helpers).
    from omnigent.harnesses.claude_native.bridge import ClaudeNativeToolRelay
    from omnigent.harnesses.claude_native.main import ClaudeNativeUcodeConfig
    from omnigent.harnesses.codex_native.app_server import CodexNativeAppServer
    from omnigent.harnesses.codex_native.bridge import CodexNativeBridgeState
    from omnigent.inner.claude_model_access import ClaudeModelAccess
    from omnigent.inner.terminal import TerminalInstance
    from omnigent.runner.mcp_manager import RunnerMcpManager
    from omnigent.runner.tool_dispatch import UnknownSessionWorkspace
    from omnigent.terminals.registry import TerminalRegistry

    type _CodexReleaseSnapshot = tuple[CodexNativeAppServer | None, str | None, Path | None]

import httpx
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import TypeAdapter, ValidationError

from omnigent._platform import IS_WINDOWS
from omnigent.acp_cli_harnesses import ACP_CLI_HARNESSES, is_acp_harness
from omnigent.debug_logging import (
    PRIMARY_SESSION_ID_ENV_VAR,
    debug_event,
    log_attributes_scope,
    phase_scope,
    runner_primary_session_id,
    set_current_session_id,
)
from omnigent.entities.scheduled_task import ScheduledRunLogContext
from omnigent.entities.session_resources import (
    DEFAULT_ENVIRONMENT_ID,
    session_resource_view_to_dict,
    terminal_resource_id,
)
from omnigent.entities.subagent_retry import InputExecutionClaim, InputExecutionReceipt
from omnigent.entities.subagent_terminal import (
    EMPTY_SUBAGENT_RESULT_ITEM,
    RESULT_IDENTITY_LABEL_PREFIX,
    TerminalEnvelope,
    TurnIdentity,
)
from omnigent.errors import (
    SESSION_AGENT_MISSING_MESSAGE,
    ErrorCategory,
    ErrorCode,
    ErrorImpact,
    ErrorPhase,
    OmnigentError,
)
from omnigent.harness_aliases import (
    canonicalize_harness,
    is_native_harness,
)
from omnigent.harness_availability import CODEX_CANONICAL_HARNESSES
from omnigent.harness_capabilities import InstructionDelivery
from omnigent.harness_plugins import (
    CLAUDE_NATIVE_CODING_AGENT,
    harness_capabilities,
    load_object,
    model_env_keys,
    spawn_env_builders,
)
from omnigent.harnesses.codex_native.side_chat import side_chat_text_from_content
from omnigent.inner.executor import NativeTurnAcceptance
from omnigent.llms.errors import detect_request_size_overflow
from omnigent.member_snapshot import (
    member_entries_from_labels,
    member_lock_applies,
    parse_role_mentions,
)
from omnigent.native.failure_telemetry import failure_log_attributes, normalize_failure_context
from omnigent.native.input_diagnostics import input_attributes
from omnigent.native.native_coding_agents import (
    native_coding_agent_for_harness,
)
from omnigent.router_refusal import (
    format_router_refusal_message,
    sanitize_router_error_fields,
)
from omnigent.runner import native as _native
from omnigent.runner import pending_approvals, pr_reports
from omnigent.runner import subagent_work as _subagent_work
from omnigent.runner.acp_subagent_sessions import (
    _chain_acp_subagent_post,
    _complete_acp_subagent_child,
    _mint_acp_subagent_child,
    _post_acp_subagent_tool_call,
)
from omnigent.runner.app_support import (
    SpecResolver,
    _client_safe_error_detail,
    _CommentRelayBinding,
    _require_full_native_lock_coverage,
    _resolve_forwarded_message_content,
    _shared_scheduled_run,
    _SpecEntry,
    _TurnMessage,
    _unwrap_spec_entry,
)
from omnigent.runner.background_titles import (
    BackgroundTitleContext,
    BackgroundTitleHarnessError,
    generator_spec_for_harness,
)
from omnigent.runner.background_titles import (
    generate_background_title as run_background_title,
)
from omnigent.runner.background_titles.service import BACKGROUND_TITLE_MAX_PROMPT_CHARS
from omnigent.runner.background_work_reports import BackgroundWorkReporter, PendingWorkReporter
from omnigent.runner.codex.goal import CodexGoalRunner
from omnigent.runner.environment_filesystem import _MAX_READ_BYTES
from omnigent.runner.journal_tools import (
    answer_arrives_as_message,
    cancel_session_questions,
    invalidate_server_workflow_flag,
    server_workflows_enabled,
    workflow_run_is_current,
)
from omnigent.runner.launch_failure import (
    TERMINAL_CLOSED_OUTSIDE_OMNIGENT,
    FailureDiagnosis,
    classify_terminal_failure,
)
from omnigent.runner.live_mcp_routes import register_live_mcp_routes
from omnigent.runner.mcp_execution_registry import (
    McpExecutionRegistry,
)
from omnigent.runner.mcp_routes import register_mcp_routes
from omnigent.runner.model_option_routes import register_model_option_routes
from omnigent.runner.native import (
    _REPL_TERMINAL_NAME,
    _REPL_TERMINAL_SESSION_KEY,
    _SESSION_METADATA_PARAMS,
    NativeLaunchContext,
    PreLaunchResult,
    ResolvedSpec,
    _antigravity_native_terminal_arrives_via_transfer,
    _auto_create_repl_terminal,
    _cancel_auto_forwarder_task,
    _claude_native_bridge_id_for_session,
    _claude_native_bridge_id_with_optional_labels,
    _claude_native_session_wants_rebuild,
    _claude_native_terminal_arrives_via_transfer,
    _codex_native_terminal_arrives_via_transfer,
    _codex_session_needs_runner_terminal,
    _delete_native_bridge_dirs,
    _ensure_orchestrator_skills_in_bundle,
    _forward_harness_response,
    _is_spec_local_native_python_tool,
    _launch_native_terminal,
    _publish_terminal_pending,
    _rekey_auto_forwarder_task,
    _required_runner_env,
    _resolve_native_spawn_env,
    _resolved_spec_workdir,
    _resolved_workdir_for_spec,
    _rewrap_like,
    _session_labels_for_runner_spawn,
    _session_payload_for_host_spawn_check,
    _unwrap_resolved_spec,
)
from omnigent.runner.native import orchestration as _native_runtime
from omnigent.runner.native.interrupt import (
    MarkSubagentTerminalAndWake,
    NativeInterruptRunner,
    native_session_has_active_work,
)
from omnigent.runner.native_controls import build_native_controls
from omnigent.runner.permission_tiers import (
    PERMISSION_RUNTIME_ID,
    PERMISSION_TIERS_CAPABILITY,
    PermissionTierRuntime,
    decision_payload,
)
from omnigent.runner.policy_proxy import _evaluate_policy_via_omnigent
from omnigent.runner.proxy_mcp_manager import ProxyMcpManager
from omnigent.runner.resource_registry import (
    SessionResourceRegistry,
    TerminalExitEvent,
    TerminalLifecycle,
    trim_terminal_output,
)
from omnigent.runner.resource_routes import register_resource_routes
from omnigent.runner.session_history import (
    _HISTORY_INPUT_ITEM_TYPES,
    IN_PLACE_CLEAR_HARNESSES,
    build_session_history,
    is_cancellation_marker,
)
from omnigent.runner.session_init_protocol import (
    ProjectCodeLocation,
    RunnerSessionInitEnvelope,
    parse_runner_session_init_envelope,
)
from omnigent.runner.session_instructions import (
    forget_session_instructions,
    remember_session_instructions,
)
from omnigent.runner.session_runtime_lifecycle import (
    CHECK_HANDBACK_WARM_SUFFIX,
    SessionRuntimeLifecycle,
    SessionRuntimeLock,
    warm_runtime_state,
)
from omnigent.runner.sign_in_watch import build_sign_in_watch
from omnigent.runner.subagent_recovery import build_subagent_recovery
from omnigent.runner.subagent_routing import (
    PLAIN_SESSION,
    SessionRoutingClass,
    forget_session_routing_class,
    remember_session_routing_class,
    routing_class_from_snapshot,
    session_routing_class,
)
from omnigent.runner.subagent_work import (
    _CODEX_NATIVE_HARNESS,
    _SUBAGENT_DELIVERY_MISSING_PARENT_INBOX,
    _SUBAGENT_TERMINAL_STATUSES,
    _WAKE_POST_MAX_ATTEMPTS,
    _child_session_parents,
    _ChildParentMeta,
    _deliver_subagent_completion,
    _deliver_subagent_wake_post,
    _fetch_latest_assistant_item,
    _format_async_result_wake_notice,
    _format_subagent_wake_notice,
    _get_recovery_page,
    _held_successions,
    _session_inboxes_ref,
    _session_status_to_task_status,
    _subagent_delivery_not_confirmed_response,
    _subagent_recovery_done,
    _subagent_recovery_locks,
    _subagent_retained_state_parents,
    _subagent_work_by_child,
    _subagent_work_by_parent,
    _SubagentDeliveryAck,
    _SubagentRecoveryReadError,
    _SubagentWorkEntry,
    _succeeded_parents,
    _truncate_child_preview,
    arm_subagent_child_start_timeout,
    entry_owes_parent_wake,
    get_subagent_work,
    latest_wake_eligible_subagent_work,
    list_subagent_work,
    mark_subagent_work_started,
    mark_subagent_work_terminal,
    note_subagent_child_start_reported,
    note_subagent_child_turn_settled,
    register_child_session,
    unregister_child_session,
    unregister_subagent_work_for_session,
    wrapper_label_from_labels,
)
from omnigent.runtime import routing_stamp, set_remote_routing_available
from omnigent.runtime.harnesses.process_manager import HarnessProcessManager, NoLiveHarnessError
from omnigent.runtime.prompt import (
    append_framework_instructions,
    build_instructions,
    build_instructions_nullable,
    instruction_parts,
    opencode_startup_tool_schemas,
    raw_author_instructions,
    serialize_instruction_parts,
    session_instruction_parts,
)
from omnigent.scheduled_context import current_scheduled_run, scheduled_run_scope
from omnigent.sdk_peer_delivery import (
    SDK_PEER_RECEIPT_EVENT,
    SDK_PEER_STREAM_EVENT,
    SDKPeerInput,
    SDKPeerOutcome,
)
from omnigent.sdk_permission_modes import (
    ACP_SESSION_ID_LABEL_KEY,
    ACP_SESSION_MODE_LABEL_KEY,
    ACP_SESSION_MODE_SELECTION_LABEL_KEY,
    CLAUDE_SDK_PERMISSION_MODE_LABEL_KEY,
    CODEX_SDK_APPROVAL_MODE_LABEL_KEY,
)
from omnigent.server.permission_tiers import (
    REGISTRY_TOOL_INSPECTION_HEADER,
    is_acp_permission_harness,
)
from omnigent.server.schemas import (
    BackgroundSessionTitleRequest,
    BackgroundSessionTitleResponse,
    InputExecutionClaimEvent,
)
from omnigent.session_default_modes import SPEED_TIER_LABEL_KEY, valid_speed_tier
from omnigent.session_event_batch import MAX_SESSION_EVENT_REQUEST_BYTES
from omnigent.spec.skill_sources import resolve_session_skills, session_skill_roots
from omnigent.spec.types import AgentSpec, LocalToolInfo, SkillSpec
from omnigent.util.dedicated_executor import DedicatedExecutor
from omnigent.util.json_types import JsonObject as _JsonObject

_logger = logging.getLogger(__name__)
_BRIDGE_NOTIFICATIONS = DedicatedExecutor(max_workers=2, thread_name_prefix="runner-bridge-notify")

# Allow process termination and forwarder cleanup to finish before DELETE proceeds.
_SESSION_INIT_CANCEL_TIMEOUT_S = 20.0

# Pending questions outlive prompt delivery; poll outside the turn watchdog.
_CLAUDE_PENDING_PROMPT_POLL_S = 0.5
# Minimum spacing of repaint requests for a busy Claude pane whose input box is hidden.
_CLAUDE_BUSY_REPAINT_INTERVAL_S = 5.0
# A skill or command name, e.g. ``my-skill`` or ``plugin:cmd``; ``/tmp/x`` and ``//`` are text.
_GUESSED_SKILL_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]*")

# How long a message refused by a launcher sign-in may wait, including the time the server
# already had it queued. Must stay inside the server's pending-input lifetime, so a refusal
# that outlasts the wait is still recorded and shown.
_SIGN_IN_HOLD_MAX_S = 8 * 60.0
# Refusals one sign-in wait absorbs; a pane that keeps asking after it looked ready fails.
_SIGN_IN_HOLD_MAX_REPEATS = 3


@dataclasses.dataclass
class _SignInHold:
    """
    One session's wait for a launcher sign-in that refused its queued message.

    :param deadline: ``time.monotonic()`` at which the wait gives up.
    :param holds: Refusals absorbed so far.
    :param waiting: Whether the queue is paused until the sign-in completes.
    :param releasing: Whether the sign-in watcher saw the agent ready and is
        announcing the resend; until it resumes the queue, the deadline can't.
    :param resent: Whether the wait ran out and its message is being resent, so
        a watcher that sees the agent ready meanwhile asks for no resend.
    """

    deadline: float
    holds: int = 0
    waiting: bool = False
    releasing: bool = False
    resent: bool = False


def _sign_in_hold_deadline(body: Mapping[str, Any]) -> float:
    """
    Return when a sign-in wait for the refused message *body* gives up.

    The wait gets :data:`_SIGN_IN_HOLD_MAX_S`, less the time the server says the
    message was already queued, e.g. behind a slow start.

    :param body: The refused message, carrying the server's ``input_enqueued_at_ms``
        when the server sent one.
    :returns: A ``time.monotonic()`` deadline, in the past when no time is left.
    """
    enqueued_at_ms = input_attributes(body).get("input_enqueued_at_ms")
    queued_s = 0.0
    if isinstance(enqueued_at_ms, int):
        queued_s = max(0.0, time.time() - enqueued_at_ms / 1000)
    return time.monotonic() + _SIGN_IN_HOLD_MAX_S - queued_s


_SPEC_FETCH_HTTP_STATUS = re.compile(r"failed with HTTP (\d{3})$")


def _spec_resolve_error_detail(exc: BaseException) -> str:
    """Name a failed agent-spec load's structured cause in the client detail.

    Only the exception type, its direct cause's type, and the server's HTTP
    status appear; the free-form text stays in the runner log.

    :param exc: The spec resolver failure, e.g. ``httpx.ConnectError(...)`` or
        ``RuntimeError("spec_resolver: GET /v1/... failed with HTTP 503")``.
    :returns: e.g. ``"Could not load the agent spec (ConnectError). Request
        failed on the runner; see the runner log for details: ~/..."``.
    """
    cause = _native_runtime._native_terminal_start_failure_cause(exc)
    status = _SPEC_FETCH_HTTP_STATUS.search(str(exc)) if isinstance(exc, RuntimeError) else None
    if status is not None:
        cause = f"{cause} HTTP {status.group(1)}"
    detail = _client_safe_error_detail(exc, context="spec resolve")
    return f"Could not load the agent spec ({cause}). {detail}"


def _warn_unresolved_sub_agent(
    session_id: str | None, sub_agent_name: str, parent_spec: AgentSpec | None = None
) -> None:
    """
    Log that a sub-agent name did not resolve to a declared child spec.

    Every spec-swap site is guarded by ``if sub_spec is not None`` with no
    ``else`` and falls back to the already-resolved PARENT spec — so a
    renamed/removed sub-agent or stale session metadata silently boots the
    child as a parent clone (parent prompt, tools, harness, workdir). The
    create route now rejects an undeclared name up front, but stale rows
    and post-create bundle edits can still reach these sites; a loud log
    makes the fallback diagnosable instead of invisible.

    :param session_id: The session whose turn is resolving the spec.
    :param sub_agent_name: The name that failed to resolve in the parent
        spec tree.
    :param parent_spec: Parent spec for Claude's expected built-in fallback.
    """
    if parent_spec is not None and _native_runtime._quiet_claude_builtin_subagent_miss(
        parent_spec, sub_agent_name
    ):
        return
    _logger.warning(
        "Sub-agent %r for session %s did not resolve in the parent spec; "
        "falling back to the parent spec (child runs with the parent's "
        "prompt, tools and harness). Likely a renamed/removed sub-agent or "
        "stale session metadata.",
        sub_agent_name,
        session_id,
    )


def __getattr__(name: str) -> object:
    """Preserve private native-helper imports during the package move."""
    return cast(object, getattr(_native, name))


class _NativeBuilderCall(Protocol):
    async def __call__(self, *args: object, **kwargs: object) -> object: ...


def _native_builder(name: str) -> _NativeBuilderCall:
    async def _call(*args: object, **kwargs: object) -> object:
        overrides: list[tuple[str, object]] = []
        for dependency in _native.__all__:
            if not dependency.startswith("_auto_create_") and dependency in globals():
                app_value = globals()[dependency]
                runtime_value = getattr(_native_runtime, dependency)
                if app_value is not runtime_value:
                    overrides.append((dependency, runtime_value))
                    setattr(_native_runtime, dependency, app_value)
        try:
            builder = cast(_NativeBuilderCall, getattr(_native_runtime, name))
            return await builder(*args, **kwargs)
        finally:
            for dependency, runtime_value in reversed(overrides):
                setattr(_native_runtime, dependency, runtime_value)

    return _call


for _builder_name in (
    "_auto_create_antigravity_terminal",
    "_auto_create_claude_terminal",
    "_auto_create_codex_terminal",
    "_auto_create_cursor_terminal",
    "_auto_create_devin_terminal",
    "_auto_create_goose_terminal",
    "_auto_create_hermes_terminal",
    "_auto_create_kimi_terminal",
    "_auto_create_kiro_terminal",
    "_auto_create_opencode_terminal",
    "_auto_create_pi_terminal",
    "_auto_create_qwen_terminal",
    "_auto_create_repl_terminal",
):
    globals()[_builder_name] = _native_builder(_builder_name)


# Servers before 0.3.0 cannot serialize the runner's "waiting" status.
# Unknown versions also downgrade to "running" so old servers never return 500.
_WAITING_STATUS_MIN_SERVER_VERSION = "0.3.0"
# Published statuses that mean a session's terminal is still working a turn.
# ``waiting`` is parked on background work or sub-agents, so it keeps the
# runner alive too. A ``running`` turn parked on a dialog is a human wait
# instead, bounded by ``_resolve_human_wait_hold_s``.
_IN_FLIGHT_SESSION_STATUSES = ("running", "waiting")
_STEERABLE_NATIVE_HARNESSES = frozenset(
    {
        "claude-native",
        "codex-native",
        "antigravity-native",
        "pi-native",
    }
)
_NON_STEERABLE_SLASH_COMMANDS = frozenset(
    {"/clear", "/new", "/compact", "/login", "/logout", "/side"}
)


def _is_non_steerable_slash_command(content: object) -> bool:
    text = side_chat_text_from_content(content).strip()
    if not text.startswith("/"):
        return False
    first = text.split(None, 1)[0].lower()
    return first in _NON_STEERABLE_SLASH_COMMANDS


def _steer_refused_response(reason: str, detail: str) -> JSONResponse:
    return JSONResponse(
        status_code=409,
        content={"error": "steer_refused", "reason": reason, "detail": detail},
    )


_HUMAN_WAIT_HOLD_ENV = "OMNIGENT_RUNNER_HUMAN_WAIT_HOLD_S"
# One day, matching the default ASK wait in ``pending_approvals``: a human gate
# should outlive a user stepping away without pinning the runner forever.
_DEFAULT_HUMAN_WAIT_HOLD_S = 24 * 60 * 60.0


def _resolve_human_wait_hold_s() -> float:
    """Resolve how long a session parked on a human holds the idle watchdog open.

    Honors :envvar:`OMNIGENT_RUNNER_HUMAN_WAIT_HOLD_S` (``0`` keeps the hold
    unbounded); otherwise one day. An unparseable, negative or non-finite value
    logs a warning and falls back to the default so an env typo cannot fail
    runner boot or silently disable the hold.

    :returns: Hold in seconds, e.g. ``86400.0``; ``0.0`` means unbounded.
    """
    raw = os.environ.get(_HUMAN_WAIT_HOLD_ENV)
    if not raw:
        return _DEFAULT_HUMAN_WAIT_HOLD_S
    try:
        value = float(raw)
    except ValueError:
        value = -1.0
    if not math.isfinite(value) or value < 0:
        _logger.warning(
            "%s=%r is not a finite non-negative number; using default %ss",
            _HUMAN_WAIT_HOLD_ENV,
            raw,
            _DEFAULT_HUMAN_WAIT_HOLD_S,
        )
        return _DEFAULT_HUMAN_WAIT_HOLD_S
    return value


_PROMPT_WAIT_EXPIRED_MESSAGE = (
    "The terminal prompt this message was waiting behind went unanswered, so "
    "Omnigent stopped waiting and the message was not sent. Answer the prompt in "
    "the terminal, then send the message again."
)


def _prompt_wait_expired_failure(body: Mapping[str, Any]) -> _JsonObject:
    """
    Build the failure for one message queued behind a prompt that went unanswered.

    It names the message, not the session's turn: ``input_only`` with its own
    response id, so the server records it without ending a turn still parked
    on the prompt. It carries the message content, within the session event
    request limit, because the server's queued copy may have expired by then.

    :param body: The queued message body, e.g. ``{"type": "message", "content": [...]}``.
    :returns: A ``response.failed`` event.
    """
    return _input_only_failure(
        body,
        {
            "code": "native_prompt_wait_expired",
            "message": _PROMPT_WAIT_EXPIRED_MESSAGE,
            "undelivered": True,
        },
    )


def _input_only_failure(
    body: Mapping[str, Any], error: Mapping[str, object], *, source: str = "execution"
) -> _JsonObject:
    """Report input delivery separately from a native session's running turn."""
    payload = _response_failed_payload(error, source=source, input_identity=_input_identity(body))
    payload["input_only"] = True
    cast(_JsonObject, payload["response"])["id"] = f"resp_{uuid.uuid4().hex}"
    if error.get("undelivered") is not True:
        return payload
    content = body.get("content")
    if isinstance(content, list) and content:
        try:
            # UTF-8 bytes, as the server's request limit counts them.
            encoded = json.dumps(content, separators=(",", ":"), ensure_ascii=False).encode()
        except (TypeError, ValueError):
            encoded = None
        if encoded is not None and len(encoded) <= MAX_SESSION_EVENT_REQUEST_BYTES:
            payload["input_content"] = content
    return payload


def _on_event_loop() -> bool:
    """Return whether the caller runs on an event loop rather than a plain thread."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


# Cached server version from the /api/version probe; ``None`` until a probe
# succeeds. A failed probe stays ``None`` and is retried on the next
# session-create — the GET is cheap and self-heals a transient failure.
_server_version: str | None = None
# Whether the server on the current connection said, in an init envelope or a
# session stream request, that it accepts pane-inferred status edges. A
# reconnect clears it.
_server_accepts_inferred_status = False
# Whether the current server supports input-only settlement; cleared on reconnect.
_server_accepts_input_only_failures = False
# Queued on a session's event stream to make an open stream deliver its held
# input-only reports; never sent.
_INPUT_REPORTS_READY: dict[str, object] = {"type": "runner.input_reports_ready"}


def _acknowledge_settings_rollback(response: Response) -> JSONResponse:
    """Mark a refused Codex settings response as not kept by this runner."""
    try:
        content = json.loads(bytes(response.body))
    except ValueError:
        content = None
    if not isinstance(content, dict):
        content = {}
    return JSONResponse(
        status_code=response.status_code, content={**content, "rollback_on_refusal": True}
    )


def _invalid_effort_response(effort: object) -> JSONResponse | None:
    """Return the 400 for a non-string, non-null session-event effort, else ``None``."""
    if effort is None or isinstance(effort, str):
        return None
    return JSONResponse(
        status_code=400,
        content={"error": "invalid_input", "detail": "Body 'effort' must be a string or null"},
    )


def _version_supports_waiting_status(server_version: str) -> bool:
    """
    Whether *server_version* can serialize ``session.status: "waiting"``.

    :param server_version: The server's reported version, e.g. ``"0.2.0"`` or
        ``"0.3.0.dev0"``.
    :returns: ``True`` iff the server's PEP 440 release tuple is ``>= 0.3.0``
        (the release that added "waiting" to the session-status model).
    """
    from packaging.version import InvalidVersion, Version

    try:
        return (
            Version(server_version).release >= Version(_WAITING_STATUS_MIN_SERVER_VERSION).release
        )
    except InvalidVersion:
        _logger.warning(
            "server version %r is not PEP 440; treating waiting status support as unknown",
            server_version,
            extra={"session_id": runner_primary_session_id()},
        )
        return False


async def _get_server_version(server_client: httpx.AsyncClient) -> str | None:
    """
    Resolve the server's version via a one-time ``GET /api/version`` probe.

    Memoized once it succeeds: later calls return the cached version. A failed
    probe returns ``None`` and is retried on the next call, so callers fail safe
    (treat an unknown version as not supporting newer behavior).

    :param server_client: The runner's httpx client pointed at the server.
    :returns: The server's reported version (e.g. ``"0.2.0"``), or ``None`` when
        the probe has not yet succeeded.
    """
    global _server_version
    if _server_version is not None:
        return _server_version
    try:
        resp = await server_client.get("/api/version")
        resp.raise_for_status()
        _server_version = resp.json()["version"]
        _logger.info(
            "resolved server version: %s",
            _server_version,
            extra={"session_id": runner_primary_session_id()},
        )
    except Exception as exc:  # noqa: BLE001 — degrade gracefully; never 500 an old server
        _logger.warning(
            "could not probe server /api/version (%s); treating as unknown",
            exc,
            extra={"session_id": runner_primary_session_id()},
        )
    return _server_version


async def _fetch_current_session_labels(
    server_client: httpx.AsyncClient,
    session_id: str,
) -> dict[str, str] | None:
    """Return current Server labels, or ``None`` when they cannot be trusted."""
    labels_path = f"/v1/sessions/{urllib.parse.quote(session_id, safe='')}/labels"
    try:
        response = await server_client.get(labels_path, timeout=1.0)
        payload = response.json()
    except (httpx.HTTPError, ValueError):
        return None
    if response.status_code != 200 or not isinstance(payload, Mapping):
        return None
    labels = payload.get("labels")
    if not isinstance(labels, Mapping):
        return None
    return {str(key): str(value) for key, value in labels.items()}


_NO_BODY_STATUS_CODES = {204, 304}
# Runner-local terminal statuses mapped to the server's
# ``external_session_status`` vocabulary, used to report a terminal edge for a
# sub-agent whose work is not tracked on this runner (a cross-host child, or a
# child whose work registry entry was wiped by a restart).
_SUBAGENT_REPORTED_TERMINAL_STATUS: dict[str, str] = {
    "completed": "completed",
    "failed": "failed",
    "cancelled": "stopped",
    "stopped": "stopped",
    "killed": "killed",
}
# How long a remote member's dispatch may run without a result before its
# child session is checked for a silent end; see
# :func:`check_remote_member_liveness`.
_REMOTE_MEMBER_CHECK_S_ENV = "OMNIGENT_REMOTE_MEMBER_CHECK_S"
_DEFAULT_REMOTE_MEMBER_CHECK_S = 600.0
# Native agents whose forwarder stamps ``turn_completed`` on the idle edges of
# genuinely finished turns (claude: the ``Stop`` hook, which never fires on an
# interrupt). For these, a bare quiescence ``idle`` is NOT a completion. Add a
# key here only together with its forwarder's ``turn_completed`` plumbing,
# or that harness's sub-agent completions stop reaching parent inboxes.
_TURN_OUTCOME_CONFIRMING_NATIVE_AGENTS = frozenset({"claude", "pi"})


def resolve_remote_member_check_s() -> float:
    """
    Resolve the interval between remote-member liveness checks in seconds.

    Values ``<= 0`` disable the check. A non-numeric or non-finite override
    is rejected with a warning and falls back to the default.

    :returns: The interval in seconds, e.g. ``600.0``.
    """
    raw = os.environ.get(_REMOTE_MEMBER_CHECK_S_ENV, "").strip()
    if not raw:
        return _DEFAULT_REMOTE_MEMBER_CHECK_S
    try:
        value = float(raw)
    except ValueError:
        value = None
    if value is None or not math.isfinite(value):
        _logger.warning(
            "Invalid %s=%r; using default %ss",
            _REMOTE_MEMBER_CHECK_S_ENV,
            raw,
            _DEFAULT_REMOTE_MEMBER_CHECK_S,
        )
        return _DEFAULT_REMOTE_MEMBER_CHECK_S
    return value


# Not in the retryable-harness-error allowlist — desync is terminal, not transient.
_RUNNER_TURN_CONTEXT_DESYNC_CODE = "runner_turn_context_desync"
# Delays before each stranded-wake re-attempt round after a tunnel reconnect.
# The reconnect callback fires BEFORE the new tunnel connection is established,
# and the server 503s an injected parent event while the parent's runner is
# still offline — so pace the rounds to outlast a slow handshake instead of
# spending the bounded per-POST retries against a not-yet-open tunnel. The
# final long round covers a server that is reachable but slow to become ready;
# rounds cost nothing once no parent is stranded (the loop exits early).
_STRANDED_WAKE_RETRY_DELAYS_S = (2.0, 5.0, 10.0, 30.0)

# Cadence for ``session.heartbeat`` keepalive events on the runner's
# ``GET /v1/sessions/{id}/stream`` endpoint. Between turns the event
# queue is idle — without periodic bytes, an intermediate proxy (e.g.
# the Databricks Apps ingress) can drop the long-lived HTTP connection.
# Matches the AP-side ``_SESSION_STREAM_HEARTBEAT_INTERVAL_S``.
_SESSION_STREAM_HEARTBEAT_S = 15.0

# How long a required-terminal exit waits for the session's in-flight turn
# stream to converge before releasing the harness subprocess. The harness
# usually reports the failure that killed its pane (e.g. a prompt-readiness
# timeout) on that very stream; releasing at once would close the client the
# runner is reading and turn the report into a bare transport error. A pane
# that died on its own leaves the harness parked on a readiness wait, so the
# wait is bounded and the stream failure is then attributed to the exit.
_TERMINAL_EXIT_RELEASE_GRACE_S = 2.0
# A pane Omnigent closed itself (a delivery timeout) has its turn's own error
# on the way; releasing the harness before it lands severs the stream carrying
# it, so the wait is longer. The pane is already gone, so nothing else waits.
_EXPECTED_CLOSE_RELEASE_GRACE_S = 15.0
# How long an interrupted in-process turn may take to relay its own terminal,
# which carries its usage, before the cancel floor; within the server's 5s stop deadline.
_INTERRUPTED_TURN_SETTLE_GRACE_S = 1.0
# Display names for the terminals whose exits the runner describes to people.
_TERMINAL_DISPLAY_NAMES = {"claude": "Claude Code"}

# Banner printed by Claude Code on a voluntary /exit or /quit (exit 0).
# The pane activity from printing it can flip the idle memo back to "running"
# before the pane dies, making session_was_idle False on a user-initiated quit.
_CLAUDE_VOLUNTARY_EXIT_MARKER = "Resume this session with:"


# Marker the runner stamps on action_required SSE events it intends
# to dispatch locally. See designs/RUNNER_MCP.md §Explicit dispatch
# marker.
_RUNNER_DISPATCHED_FIELD = "omnigent_runner_dispatched"


def _encode_sse_event(event: Mapping[str, object]) -> bytes:
    """Re-encode an SSE event as a single ``data:`` frame."""
    import json as _json

    return f"data: {_json.dumps(event)}\n\n".encode()


_INPUT_LIFECYCLE_EVENT_TYPES = frozenset(
    {
        "response.in_progress",
        "response.completed",
        "response.failed",
        "response.cancelled",
        "response.incomplete",
    }
)

# A message buffered behind a live turn already spent its forward admission
# budget waiting. When it finally runs as its own turn it gets this fresh
# consumption budget; retry/wake frames keep their own deadlines.
_BUFFERED_INPUT_ADMISSION_TIMEOUT_S = 300.0
_APPROVAL_NOTICE_CLAIM_REQUEST_TIMEOUT_S = 5.0
_APPROVAL_NOTICE_CLAIM_TIMEOUT_S = 18.0
_APPROVAL_NOTICE_CLAIM_RETRY_SLEEP_S = 0.5
_APPROVAL_NOTICE_CLAIM_MAX_ATTEMPTS = 3


def _input_identity(source: Mapping[str, object]) -> dict[str, str | int]:
    """Return validated client and server input IDs from a runner or harness body."""
    return input_attributes(
        {**source, "input_stable_id": source.get("input_stable_id") or source.get("stable_id")}
    )


def _response_body_preview(resp: object, *, limit: int = 500) -> str:
    """
    Return a short response-body preview for diagnostics.

    Some runner tests use lightweight response fakes that expose
    ``content`` and ``status_code`` but not HTTPX's convenience
    ``text`` property. Logging should not make those fakes diverge from
    production behavior.

    :param resp: Response-like object, e.g. ``httpx.Response``.
    :param limit: Maximum number of characters to include.
    :returns: Decoded response text preview.
    """
    text = getattr(resp, "text", None)
    if isinstance(text, str):
        return text[:limit]
    content = getattr(resp, "content", b"")
    if isinstance(content, bytes):
        return content[:limit].decode("utf-8", errors="replace")
    if isinstance(content, str):
        return content[:limit]
    return ""


@dataclasses.dataclass
@dataclasses.dataclass(frozen=True)
class _SessionSnapshot:
    """One ``GET /v1/sessions/{id}`` projected for all runner readers.

    The single source registration, workspace resolution, and spec
    resolution share instead of each fetching. See
    :func:`_session_snapshot` for the single-flight loader.

    :param ok: ``True`` only when the fetch returned HTTP 200.
    :param status_code: The fetch's HTTP status, or ``None`` on a
        transport error before any response, e.g. ``200`` / ``404``.
    :param created_at: Server creation time (UNIX seconds), or the
        runner's wall clock when the fetch failed / omitted it.
    :param workspace: Server-stored workspace path, or ``None``.
    :param worktree: Server-stored working tree (git readers), or
        ``None``. ``None`` means "use the launch directory", so both a
        legacy row and a failed fetch fall back the same way.
    :param agent_id: Bound agent id, or ``None`` when not yet bound /
        the fetch failed, e.g. ``"ag_abc123"``.
    :param sub_agent_name: For sub-agent sessions, the dispatched
        sub-agent's name, e.g. ``"claude_code"`` — used to swap the
        parent spec to the child's sub-spec so the child's harness
        (e.g. ``claude-native``) is resolved instead of the parent's.
        ``None`` for top-level sessions. Projected from the server
        snapshot so the identity survives a runner reconnect / spec-cache
        eviction (the in-memory ``_session_sub_agent_names`` map does not).
    :param parent_session_id: For sub-agent sessions, the parent
        conversation's id, e.g. ``"conv_parent987"``. ``None`` for
        top-level sessions. Lets ``_ensure_subagent_work_entry`` rebuild a lost
        work entry when the in-memory map was wiped (reconnect / restart) or
        never populated (a ``sys_session_create`` child).
    :param agent_name: Human-readable bound agent name, e.g.
        ``"cursor-native-ui"``. Used as the sub-agent label when rebuilding a
        work entry for a child the server did not record a ``sub_agent_name``
        for. ``None`` when unbound / the fetch failed.
    :param wrapper_label: The child's ``omnigent.wrapper`` label, e.g.
        ``"claude-code-native-ui-subagent"``. ``None`` when the server
        recorded no label or the fetch failed.
    :param labels: The child's full session labels, e.g.
        ``{"omnigent.codex_native.collab_tool_call_id": "call_7f"}``. ``None``
        when the server recorded none or the fetch failed. Read for the
        codex-native origin discriminator only.
    :param host_id: The session's own host binding, e.g. ``"host_a1b2c3"``.
        ``None`` for a hostless row (a co-located child on its parent's
        runner); the REST loader fills it, the init envelope does not carry
        it.
    :param harness: Server-reported effective harness, or the initialization
        envelope's override, for resource launches after reconnect.
    """

    ok: bool
    status_code: int | None
    created_at: float
    workspace: str | None
    agent_id: str | None
    sub_agent_name: str | None = None
    parent_session_id: str | None = None
    agent_name: str | None = None
    wrapper_label: str | None = None
    harness: str | None = None
    labels: Mapping[str, object] | None = None
    worktree: str | None = None
    host_id: str | None = None


async def _read_file_in_root(root: str, relative_path: str) -> str:
    """Read *relative_path* under *root* without building an environment.

    A session whose working tree differs from its launch directory records
    both; its changed-files baseline comes from the working tree, so the
    file's current content has to come from that same root. Containment is
    enforced here — an absolute path, a ``..`` component, or a symlink that
    resolves outside *root* is refused — and the read is offloaded so a slow
    file never blocks the loop. The read is capped at ``_MAX_READ_BYTES``
    (10 MiB), like the environment read, so only the file's prefix can be
    pulled into memory. Building no environment per read keeps the
    helper and its ``atexit`` callback out of the caller process.

    :param root: The directory to read under, e.g. a session's worktree.
    :param relative_path: Path relative to *root*.
    :returns: Decoded file content.
    :raises InvalidPath: If the path is absolute or resolves outside *root*.
    :raises FilesystemPathNotFound: If the file cannot be read.
    """
    from omnigent.entities.environment_filesystem import (
        FilesystemPathNotFound,
        InvalidPath,
    )

    def _read() -> bytes:
        """Resolve the path inside *root* and read it.

        :returns: The file's raw bytes.
        :raises InvalidPath: If the path is absolute or resolves outside *root*.
        :raises FilesystemPathNotFound: If the file cannot be read.
        """
        if os.path.isabs(relative_path) or ".." in relative_path.replace("\\", "/").split("/"):
            raise InvalidPath(f"Path {relative_path!r} is not a safe relative path")
        root_real = os.path.realpath(root)
        target = os.path.realpath(os.path.join(root_real, relative_path))
        try:
            inside = os.path.commonpath([root_real, target]) == root_real
        except ValueError:
            inside = False
        if not inside:
            raise InvalidPath(f"Path {relative_path!r} escapes {root!r}")
        try:
            with open(target, "rb") as handle:
                return handle.read(_MAX_READ_BYTES)
        except OSError as exc:
            raise FilesystemPathNotFound(f"Path {relative_path!r} not found") from exc

    data = await asyncio.to_thread(_read)
    return data.decode("utf-8", errors="replace")


@dataclasses.dataclass(frozen=True)
class _SessionInitContext:
    """Metadata source selected before shared session initialization runs."""

    envelope: RunnerSessionInitEnvelope | None

    @property
    def labels(self) -> Mapping[str, str] | None:
        """Return server-supplied labels, or ``None`` on the legacy path."""
        return self.envelope.snapshot.labels if self.envelope is not None else None

    @property
    def routing_class(self) -> SessionRoutingClass:
        """Return the session's Smart Routing class.

        The legacy path carries no snapshot, so it reads as plain — a
        session whose routing state cannot be established must not pay any
        routing-path cost.
        """
        if self.envelope is None:
            return PLAIN_SESSION
        snapshot = self.envelope.snapshot
        return routing_class_from_snapshot(
            cost_control_mode=snapshot.cost_control_mode_override,
            harness_override=snapshot.harness_override,
            labels=snapshot.labels,
        )


# Language constant the omnigent YAML translator stamps on callable-backed
# tools (omnigent/spec/omnigent.py:OMNIGENT_TOOL_LANGUAGE). Duplicated rather
# than imported to avoid pulling the heavy translator module in for one
# string — same rationale as omnigent/tools/local_callable.py.
_OMNIGENT_CALLABLE_LANGUAGE = "omnigent-python-callable"


def _looks_like_file_path(path: str) -> bool:
    """
    Return whether *path* is a filesystem path rather than a dotted import.

    File-based local tools are discovered as ``tools/python/foo.py`` /
    ``tools/typescript/foo.ts`` — always carrying a path separator and a
    source extension (see :func:`omnigent.spec.parser._discover_local_tools`).
    Callable-backed tools store a dotted import path (``pkg.mod.func``) in the
    same field — no separator, no source extension. This structural test is
    the primary guard so a rename of the callable-tool *language* string can
    never reintroduce the workdir-mangling bug.

    :param path: A :class:`LocalToolInfo` ``path`` value.
    :returns: ``True`` when *path* is a file path safe to resolve onto the
        workdir; ``False`` for dotted import paths.
    """
    return "/" in path or os.sep in path or path.endswith((".py", ".ts"))


def _spec_with_workdir_paths(
    spec: AgentSpec | None,
    workdir: Path | None,
) -> AgentSpec | None:
    if workdir is None or spec is None:
        return spec
    local_tools = getattr(spec, "local_tools", None)
    if not local_tools:
        return spec
    resolved_tools: list[LocalToolInfo] = []
    changed = False
    for info in local_tools:
        path = getattr(info, "path", None)
        # Only resolve genuine file paths onto the workdir. Callable-backed
        # tools store a dotted import path (``pkg.mod.func``) in the same
        # field; joining that to the workdir corrupts it, the import fails,
        # the tool never registers, and any tool_call policy narrowed to it
        # can never fire. The structural file-vs-dotted check is the primary
        # guard; the language check is belt-and-suspenders.
        if (
            path
            and getattr(info, "language", None) != _OMNIGENT_CALLABLE_LANGUAGE
            and _looks_like_file_path(path)
            and not Path(path).is_absolute()
        ):
            resolved_tools.append(dataclasses.replace(info, path=str((workdir / path).resolve())))
            changed = True
        else:
            resolved_tools.append(info)
    if not changed:
        return spec
    return dataclasses.replace(spec, local_tools=resolved_tools)


@dataclasses.dataclass
class TurnDispatch:
    """
    Runner-side dispatch context for a single turn.

    Carries metadata the runner needs for harness resolution,
    MCP schema injection, and system prompt — separated from
    the harness message body so no field-stripping is needed.

    :param agent_id: Agent identifier for spec resolution,
        e.g. ``"ag_abc123"``.
    :param harness: Harness type, e.g. ``"openai-agents"``.
    :param has_mcp_servers: Whether to inject MCP tool schemas.
    :param instructions: System prompt for the LLM.
    :param agent_version: Spec version for invalidation.
    :param spawn_env: Harness subprocess environment overrides.
    :param spec_entry: This turn's selected spec after its start policy completed.
    :param client_side_tool_names: Names of request-supplied
        client-side tools for this turn (e.g. ``{"Read", "Glob"}``).
        These are executed by the caller, not the runner, so the
        proxy_stream relays their ``action_required`` events upstream
        to tunnel rather than dispatching them locally.
    """

    agent_id: str | None = None
    harness: str | None = None
    has_mcp_servers: bool = False
    instructions: str | None = None
    agent_version: int | None = None
    spawn_env: dict[str, str] | None = None
    spec_entry: _SpecEntry | None = None
    client_side_tool_names: frozenset[str] = frozenset()


@dataclasses.dataclass(frozen=True)
class _HarnessLaunch:
    """Keep a selected worker's environment and gated spec together for its turn."""

    harness: str
    spawn_env: dict[str, str] | None
    spec_entry: _SpecEntry | None


class _CopyOnWriteSetupError(ValueError):
    """Distinguish disposable-workspace refusal from other launch validation."""


def _agent_start_policy_failure(exc: Exception) -> JSONResponse:
    return JSONResponse(
        status_code=403,
        content={
            "error": "agent_start_policy_unevaluable",
            "detail": _client_safe_error_detail(exc, context="agent start policy"),
        },
    )


def _copy_on_write_setup_failure(session_id: str, exc: ValueError) -> JSONResponse:
    _logger.warning("copy_on_write setup failed for %s", session_id, exc_info=exc)
    return JSONResponse(
        status_code=400,
        content={
            "error": "copy_on_write_setup_failed",
            "detail": _client_safe_error_detail(exc, context="copy_on_write setup"),
            "hint": "Use executor.harness=openai-agents; start a new session after "
            "changing copy_on_write paths.",
        },
    )


@dataclasses.dataclass
class InstructionComposition:
    """Runner-local, never-serialized view of this turn's instruction state.

    Computed once inside ``_stream_message_to_harness`` (the point where the
    background and direct-stream dispatch paths converge) and consumed
    in-process by the single delivery-gap warn check and by delivery
    channels (opencode-native, hermes, kimi) that must not leak the fabricated
    ``"You are a helpful assistant."`` fallback. Never attached to
    ``TurnDispatch``, ``MessageEvent``, ``CreateResponseRequest``, or
    ``ExecutorConfig`` — the wire shape is unchanged from today.

    :param authored_present: Whether ``AgentSpec.instructions`` is
        non-empty/non-whitespace, resolved pre-composition.
    :param composed: The meaningful composed text (author + applicable
        framework instructions), or ``None`` if there is truly nothing.
    """

    authored_present: bool
    composed: str | None


# Harnesses whose executor reads the wire ``instructions`` field itself and
# needs the gated ``InstructionComposition.composed`` value there instead of
# the default fallback-including composed-per-turn string — opencode-native
# via its NativePrompt.system_prompt; hermes via HermesExecutor.run_turn's
# system_prompt param; kimi via KimiExecutor.run_turn's system_prompt param
# (prefixes it onto the first turn). See the harness-conditional swap in
# _stream_message_to_harness.
_GATED_COMPOSED_INSTRUCTION_HARNESSES = frozenset({"opencode-native", "hermes", "kimi"})


def _leading_input_text(body: _JsonObject) -> str:
    """Return the text a native paste of *body* starts with, as the executor joins it."""
    from omnigent.inner.native_attachments import FRAMEWORK_NOTICE_BLOCK_TYPE

    content = body.get("content")
    if isinstance(content, str):
        return content
    for block in content if isinstance(content, list) else []:
        if not isinstance(block, dict) or block.get("type") == FRAMEWORK_NOTICE_BLOCK_TYPE:
            continue
        text = block.get("text")
        return text if block.get("type") == "input_text" and isinstance(text, str) else ""
    return ""


def _history_message_from_body(body: _JsonObject) -> _JsonObject:
    """Preserve the persisted initiating item when recording an incoming message."""
    return {
        "type": "message",
        "role": body.get("role", "user"),
        "content": body.get("content", []),
        "id": body.get("persisted_item_id"),
    }


def _wrap_as_message_event(body: _JsonObject) -> _JsonObject:
    """
    Adapt a ``CreateResponseRequest``-shaped body into a
    :class:`MessageEvent` body for the harness's discriminated
    ``POST /v1/sessions/{id}/events`` endpoint.

    The runtime still synthesizes ``CreateResponseRequest``-shaped
    bodies internally to drive harness turns; this helper renames
    ``input`` → ``content`` and stamps the discriminator
    (``type="message"``) and role (``role="user"``) fields without
    copying every other field by name — the harness's
    :class:`MessageEvent` accepts arbitrary extras and forwards them
    onto its synthesized :class:`CreateResponseRequest`, so
    passthrough is automatic.

    :param body: The runner's incoming JSON body, e.g.
        ``{"model": "agent", "input": [...], "tools": [...]}``.
    :returns: A new dict in :class:`MessageEvent` shape, e.g.
        ``{"type": "message", "role": "user", "model": "agent",
        "content": [...], "tools": [...]}``. Does not mutate the
        input dict.
    """
    event_body = dict(body)
    event_body.pop("permission_tier", None)
    event_body.pop("host_permission_full", None)
    event_body.pop("_cancel_generation", None)
    event_body["type"] = "message"
    event_body["role"] = "user"
    if "input" in event_body:
        event_body["content"] = event_body.pop("input")
    return event_body


class _RefusedTurnCancelled(asyncio.CancelledError):
    """The stream already finalized its refused opener before cancellation unwound."""


class _ContextWindowOverflow(Exception):
    """
    Raised and caught inside ``proxy_stream`` when the harness reports a
    context-window overflow, so both live and background turns end the
    same way.

    :param max_tokens: The model's context window.
    :param actual_tokens: The prompt size that overflowed.
    :param detail_message: Original rejection text to surface verbatim in the
        error detail (e.g. a deployment byte-cap message carrying its byte
        sizes), kept instead of the token-count approximation when present.
    """

    def __init__(
        self,
        max_tokens: int,
        actual_tokens: int,
        *,
        detail_message: str | None = None,
    ) -> None:
        self.max_tokens = max_tokens
        self.actual_tokens = actual_tokens
        self.detail_message = detail_message
        super().__init__(f"context window exceeded: {actual_tokens} > {max_tokens}")


_CONTEXT_OVERFLOW_PATTERNS = (
    "context_length_exceeded",
    "context window",
    "maximum context length",
    "prompt is too long",
)


def _is_context_overflow_error(
    event: _JsonObject,
) -> tuple[int, int, str | None] | None:
    """
    Check if a ``response.failed`` SSE event indicates a context-window overflow.

    :param event: The parsed SSE event dict.
    :returns: ``(max_tokens, actual_tokens, detail_message)`` on overflow, else
        ``None``. ``detail_message`` carries a byte-cap rejection's raw text and
        is ``None`` for token-shaped overflows, which have no extra detail.
    """
    if event.get("type") != "response.failed":
        return None
    error = cast(_JsonObject, event.get("error", {}))
    raw = str(error.get("message", ""))
    msg = raw.lower()
    # Parse byte-cap rejections (request first, limit second) ahead of the
    # generic gate so the numeric fallback can't invert the pair; size-less
    # content-length phrases stay generic. Sizes are expressed as tokens.
    size_overflow = detect_request_size_overflow(msg)
    if size_overflow is not None:
        return (
            size_overflow.approx_limit_tokens,
            size_overflow.approx_request_tokens,
            raw,
        )
    if not any(pat in msg for pat in _CONTEXT_OVERFLOW_PATTERNS):
        return None
    actual_gt_max = re.search(r"(\d{4,})\D*>\D*(\d{4,})", msg)
    if actual_gt_max is not None:
        return int(actual_gt_max.group(2)), int(actual_gt_max.group(1)), None

    numbers = re.findall(r"(\d{4,})", msg)
    if len(numbers) >= 2:
        return int(numbers[-2]), int(numbers[-1]), None
    if len(numbers) == 1:
        return int(numbers[0]), int(numbers[0]) + 1, None
    return 128000, 128001, None


def _response_failed_payload(
    error: Mapping[str, object],
    source: str = "execution",
    *,
    input_identity: Mapping[str, object] | None = None,
) -> _JsonObject:
    """Build a failure envelope with required error fields and a legacy mirror."""
    normalized = _normalize_turn_error(error)
    failure_error: dict[str, object] = {**normalized, **error}
    if (sanitized := sanitize_router_error_fields(failure_error)) is not None:
        failure_error = sanitized
    payload: _JsonObject = {
        "type": "response.failed",
        "source": source,
        "response": {"status": "failed", "error": failure_error},
        "error": failure_error,
    }
    payload.update(input_attributes(input_identity))
    return payload


def _response_failed_event(
    error: Mapping[str, object],
    source: str = "execution",
    *,
    input_identity: Mapping[str, object] | None = None,
) -> bytes:
    """
    Encode one ``response.failed`` SSE frame.

    Keep a top-level ``error`` mirror for older tests/debuggers that
    inspected the legacy runner proxy shape directly.

    :param error: Error payload to place under ``response.error``,
        e.g. ``{"code": "connection_error", "message": "dropped"}``.
    :param source: Where the fault originated -- ``"llm"`` for
        inference/context errors, ``"harness"`` for Claude Code/harness
        process failures, ``"execution"`` for runner configuration
        or infrastructure failures.  Forwarded as-is to the AP server
        so it can persist the right ``ErrorData.source``.
    :returns: UTF-8 encoded SSE frame bytes.
    """
    payload = json.dumps(
        _response_failed_payload(
            error,
            source=source,
            input_identity=input_identity,
        )
    )
    return f"event: response.failed\ndata: {payload}\n\n".encode()


def _inject_mcp_schemas(
    event_body: _JsonObject,
    mcp_schemas: list[_JsonObject],
) -> None:
    """Append *mcp_schemas* to ``event_body["tools"]`` in place.

    Preserves any existing tools (builtins / client-side from the AP
    server) and adds MCP schemas after them. No-op when *mcp_schemas*
    is empty. See ``designs/RUNNER_MCP.md`` §Schema injection.

    Skips schemas already present by name: the per-session tool cache
    also folds in MCP schemas, and codex rejects duplicate tool names.
    """
    if not mcp_schemas:
        return
    existing = cast(list[_JsonObject], event_body.get("tools") or [])
    existing_names = {t.get("name") for t in existing if t.get("name")}
    new_schemas = [s for s in mcp_schemas if s.get("name") not in existing_names]
    event_body["tools"] = list(existing) + new_schemas


def _schema_tool_name(schema: _JsonObject) -> str | None:
    """
    Extract a tool's function name from its OpenAI-format schema.

    :param schema: A tool schema dict in nested OpenAI format, e.g.
        ``{"type": "function", "function": {"name": "Read", ...}}``.
    :returns: The tool name (e.g. ``"Read"``), or ``None`` when the
        schema is malformed / missing the ``function.name`` field.
    """
    function = schema.get("function")
    if isinstance(function, dict):
        name = function.get("name")
        return name if isinstance(name, str) else None
    return None


def _merge_request_client_tools(
    spec_tools: list[_JsonObject],
    client_tools: list[_JsonObject],
) -> list[_JsonObject]:
    """
    Append request-supplied client-side tools to the spec tool schemas.

    The runner-native session path assembles the harness tool list from
    the agent spec's builtin + MCP schemas only. Client-side tools the
    caller registers on the event (``request.tools`` — e.g. a REPL's
    ``Read`` / ``Write`` / ``Glob``) must also reach non-native harnesses
    so the model can emit them. The resulting call is not in
    ``_ALL_LOCAL_TOOLS``, so ``dispatch_tool_locally`` relays the
    ``action_required`` event upstream and it tunnels back to the caller.
    Without this merge the schemas never reach the executor and the model
    cannot invoke client tools at all.

    Builtins win on a name clash: a request tool must not shadow a
    policy-enforced server-side builtin of the same name.

    :param spec_tools: Spec-derived builtin + MCP tool schemas, each in
        nested OpenAI format, e.g.
        ``{"type": "function", "function": {"name": "load_skill", ...}}``.
    :param client_tools: Request-supplied client-side tool schemas in the
        same nested OpenAI format, e.g.
        ``{"type": "function", "function": {"name": "Read", ...}}``.
    :returns: ``spec_tools`` followed by the named client tools whose names
        don't collide with a spec tool. Non-dict and nameless client
        entries are dropped. A fresh list; inputs are not mutated. Empty
        when both inputs are empty.
    """
    seen: set[str] = {
        name
        for t in spec_tools
        if isinstance(t, dict) and (name := _schema_tool_name(t)) is not None
    }
    merged: list[_JsonObject] = list(spec_tools)
    for tool in client_tools:
        if not isinstance(tool, dict):
            continue
        name = _schema_tool_name(tool)
        # Drop nameless/malformed entries: the executor rejects an unnamed
        # FunctionTool, so forwarding one would only risk a hard error.
        if name is None or name in seen:
            continue
        seen.add(name)
        merged.append(tool)
    return merged


def _should_dispatch_tool_locally(
    tool_name: str,
    *,
    dispatch: TurnDispatch | None,
    is_mcp: bool,
    is_runner_builtin: bool,
    is_spec_local: bool,
) -> bool:
    """
    Decide whether the runner dispatches *tool_name* locally vs. relays it.

    Client-side (request-supplied) tools execute on the caller, so their
    ``action_required`` events must relay upstream to tunnel — dispatching
    them locally would error ``"<tool> not in local dispatch table"``. Every
    other tool keeps the prior behavior, including the ``dispatch is not
    None`` catch-all that covers spec-local / UC / spec-callable tools in
    session-native mode.

    :param tool_name: The tool the LLM called, e.g. ``"Read"`` or
        ``"sys_session_send"``.
    :param dispatch: The turn's :class:`TurnDispatch` (carries
        ``client_side_tool_names``), or ``None`` on the legacy path.
    :param is_mcp: ``True`` when *tool_name* is an MCP-server tool for
        this turn.
    :param is_runner_builtin: ``True`` when *tool_name* is a
        runner-dispatched builtin (``should_dispatch_locally(tool_name)``).
    :param is_spec_local: ``True`` when *tool_name* is a spec-declared
        local python/callable tool.
    :returns: ``True`` to dispatch locally on the runner; ``False`` to
        relay the ``action_required`` event upstream (client-side tunnel).
    """
    if dispatch is not None and tool_name in dispatch.client_side_tool_names:
        return False
    return dispatch is not None or is_mcp or is_runner_builtin or is_spec_local


@dataclasses.dataclass
class MemberObligation:
    """One user request's dispatch obligation for a joint-agent lead turn.

    A user message that names a non-lead member creates an obligation for the
    lead's turn: the lead owes that member a ``sys_session_send`` dispatch.
    ``request_turn`` stamps the routed turn whose message named the role (one
    stamp per started turn, session-local), so a later request naming the same
    role opens its own record. ``child_session_id`` is set once a child for
    the role launches (the obligation is then met and waits for that child's
    terminal result), and ``failure_reason`` records a dispatch attempt that
    errored. ``follow_up_sent`` / ``follow_up_attempt`` mark the one reminder
    the runner sent for this request; ``follow_up_turn`` is the turn that
    reminder started, whose end settles the obligation. ``settled`` marks a
    record whose child delivered a terminal result — kept for a completed
    child whose later ``failed`` upgrade must still surface the notice.
    """

    role: str
    request_turn: int
    child_session_id: str | None = None
    failure_reason: str | None = None
    follow_up_sent: bool = False
    follow_up_attempt: int | None = None
    follow_up_turn: int | None = None
    settled: bool = False


# Live obligations per session, appended per user request. Entries live only
# between a user turn that named members and the dispatch (or the notice that
# drops them); settled records stay until a terminal upgrade or session cleanup.
_member_obligations: dict[str, list[MemberObligation]] = {}

# Member snapshot entries per session, seeded from the init envelope's labels
# (the runner sees them at session init). The message hot path reads them to
# route ``@role`` mentions without a server round-trip per user message; they
# are immutable for a session and drop with the labels on an agent switch.
_session_member_entries: dict[str, dict[str, dict[str, Any]]] = {}

# The turn stamp of the last routed turn per session. Every started turn is
# stamped once (native, non-native, direct, or drained), so a turn end can tell
# the obligations its own turn opened from an unrelated turn's.
_member_turn_stamps: dict[str, int] = {}
_member_turn_counter = itertools.count(1)

# Sessions whose ``sys_session_handover`` asked for a rotation. Armed when the
# tool dispatches; consumed by the native idle edge, which types /clear into
# the session's terminal. No runner retry: the server's recovery owns retries
# and notices; otherwise the label is left for a manual /clear.
_pending_rotations: set[str] = set()


def record_pending_rotation(session_id: str) -> None:
    """Arm a turn-end rotation for *session_id*."""
    _pending_rotations.add(session_id)


def pop_pending_rotation(session_id: str) -> bool:
    """Consume and report whether *session_id* has an armed rotation."""
    if session_id not in _pending_rotations:
        return False
    _pending_rotations.discard(session_id)
    return True


# The one runtime follow-up's text, composed and recognized in one place: the
# runner must never parse its own ``[System: …]`` posts for mentions, and the
# member follow-up must bind the obligations it names to its own turn.
_MEMBER_FOLLOW_UP_PREFIX = "[System: member roles named in this turn were not dispatched: "


def member_follow_up_notice(roles: str) -> str:
    """Return the one ``[System: …]`` follow-up input naming *roles*."""
    return (
        f"{_MEMBER_FOLLOW_UP_PREFIX}{roles}. "
        "Dispatch each role with sys_session_send(agent=<role>) before finishing; "
        "this reminder is runtime-generated.]"
    )


def member_follow_up_roles(text: str) -> list[str] | None:
    """Return the roles a member follow-up names, or ``None`` for other text."""
    stripped = text.strip()
    if not stripped.startswith(_MEMBER_FOLLOW_UP_PREFIX):
        return None
    roles_part = stripped[len(_MEMBER_FOLLOW_UP_PREFIX) :].split(".", 1)[0]
    return [role.strip() for role in roles_part.split(",") if role.strip()]


def is_runtime_system_post(text: str) -> bool:
    """Whether *text* is a runner-generated ``[System: …]`` wake/follow-up post."""
    return text.lstrip().startswith("[System:")


def set_session_member_entries(session_id: str, labels: Mapping[str, str] | None) -> None:
    """Record (or clear) the member entries a session's labels carry."""
    entries = member_entries_from_labels(labels)
    if entries:
        _session_member_entries[session_id] = entries
    else:
        _session_member_entries.pop(session_id, None)


def list_member_obligations(session_id: str) -> list[MemberObligation]:
    """Return the session's obligation records, oldest first."""
    return list(_member_obligations.get(session_id, ()))


def open_member_obligations(session_id: str) -> list[MemberObligation]:
    """Return the session's obligations still waiting on a dispatch or result."""
    return [
        obligation
        for obligation in list_member_obligations(session_id)
        if obligation.child_session_id is None and not obligation.settled
    ]


def record_member_obligation(session_id: str, role: str, *, request_turn: int) -> MemberObligation:
    """Open *role*'s dispatch obligation for one request in *session_id*."""
    obligation = MemberObligation(role=role, request_turn=request_turn)
    _member_obligations.setdefault(session_id, []).append(obligation)
    return obligation


def mark_member_obligation_met(session_id: str, role: str, child_session_id: str) -> bool:
    """Attach a launched child to every open obligation for *role*."""
    met = False
    for obligation in list_member_obligations(session_id):
        if obligation.role != role or obligation.child_session_id is not None:
            continue
        obligation.child_session_id = child_session_id
        obligation.failure_reason = None
        met = True
    return met


def mark_member_obligation_failed(
    session_id: str,
    role: str,
    reason: str,
    *,
    force: bool = False,
    child_session_id: str | None = None,
) -> bool:
    """Record a failed dispatch (or teardown) for *role*'s obligations.

    Unless *force* is set, an obligation already met by a launched child is
    left alone — only a post-registration teardown knows that child is gone
    and must turn the obligation back into a failure. A forced failure that
    names the *child_session_id* it tore down touches only the records attached
    to that child, so a sibling request still running never loses its dispatch.
    """
    failed = False
    for obligation in list_member_obligations(session_id):
        if obligation.role != role:
            continue
        if obligation.child_session_id is not None and not force:
            continue
        if (
            force
            and child_session_id is not None
            and (obligation.child_session_id != child_session_id)
        ):
            continue
        obligation.child_session_id = None
        obligation.failure_reason = reason
        failed = True
    return failed


def drop_member_obligation(session_id: str, obligation: MemberObligation) -> None:
    """Forget one obligation record, and the session entry once it empties."""
    obligations = _member_obligations.get(session_id)
    if obligations is None:
        return
    with contextlib.suppress(ValueError):
        obligations.remove(obligation)
    if not obligations:
        _member_obligations.pop(session_id, None)


def advance_member_turn(session_id: str) -> int:
    """Stamp and return the id of the turn starting for *session_id*."""
    turn = next(_member_turn_counter)
    _member_turn_stamps[session_id] = turn
    return turn


def _rekey_subagent_work_for_succession(
    old_parent_id: str,
    new_parent_id: str,
) -> None:
    """
    Move this runner's delivery state for a rotated session onto its successor.

    Only work entries currently parented by *old_parent_id* re-key. A
    grandchild the server also moved belongs to its own moved parent and keeps
    it, so its result reaches that parent rather than the successor; a late
    registration against the stale parent is rewritten at registration through
    ``_succeeded_parents``.

    :param old_parent_id: The retired parent session, e.g. ``"conv_old123"``.
    :param new_parent_id: Its successor, e.g. ``"conv_new456"``.
    """
    for child_id in list(_subagent_work_by_parent.get(old_parent_id, set())):
        entry = _subagent_work_by_child.get(child_id)
        if entry is None or entry.parent_session_id != old_parent_id:
            continue
        siblings = _subagent_work_by_parent.get(old_parent_id)
        if siblings is not None:
            siblings.discard(child_id)
            if not siblings:
                _subagent_work_by_parent.pop(old_parent_id, None)
        entry.parent_session_id = new_parent_id
        _subagent_work_by_parent.setdefault(new_parent_id, set()).add(child_id)
    # A drained child left the work index, but its retained result key and
    # fan-out metadata are still owned by the old parent; follow the successor
    # so a later per-parent teardown cannot drop the new parent's state.
    for child_id, parent_id in list(_subagent_retained_state_parents.items()):
        if parent_id == old_parent_id:
            _subagent_retained_state_parents[child_id] = new_parent_id
    for child_id, meta in list(_child_session_parents.items()):
        if meta.parent_id != old_parent_id:
            continue
        register_child_session(
            child_id,
            parent_session_id=new_parent_id,
            title=meta.title,
            tool=meta.tool,
            session_name=meta.session_name,
        )
    _subagent_work.move_peer_copies(old_parent_id, new_parent_id)


async def _fetch_assistant_item_with_text(
    server_client: httpx.AsyncClient,
    session_id: str,
    text: str,
    *,
    response_id: str | None = None,
) -> tuple[str | None, str] | None:
    """
    Return the newest assistant item whose joined text equals *text*.

    Unlike :func:`_fetch_latest_assistant_item` this crosses turn boundaries:
    a delayed terminal edge reports its own turn's text, which can sit below a
    newer turn's user message in the transcript.

    :param server_client: HTTP client connected to the Omnigent server.
    :param session_id: Session to read, e.g. ``"conv_child456"``.
    :param text: The terminal edge's reported output text.
    :param response_id: Restrict lookup to a known response when it was superseded.
    :returns: The server item id and joined text, or ``None`` when no
        assistant item matches.
    :raises _SubagentRecoveryReadError: When a page read fails.
    """
    params: dict[str, str] = {"limit": "100", "order": "desc"}
    while True:
        page = await _get_recovery_page(server_client, f"/v1/sessions/{session_id}/items", params)
        for item in page.get("data", []):
            if response_id is not None and item.get("response_id") != response_id:
                continue
            if item.get("type") != "message" or item.get("is_meta") is True:
                continue
            if item.get("role") != "assistant":
                continue
            item_text = "\n".join(
                block["text"]
                for block in item.get("content", [])
                if block.get("type") in {"output_text", "text"} and block.get("text")
            )
            if item_text != text:
                continue
            raw_id = item.get("id")
            return (raw_id if isinstance(raw_id, str) and raw_id else None), item_text
        if not page.get("has_more") or not page.get("last_id"):
            return None
        params["after"] = page["last_id"]


# A status reader's child may run on another host, so it keeps the live-status probe.
_SESSION_STATUS_PARAMS: dict[str, str] = {
    "include_items": "false",
    "include_liveness": "false",
    "include_usage": "false",
}


async def _fetch_session_status(server_client: httpx.AsyncClient, session_id: str) -> str | None:
    """Read a session's current status, or ``None`` when unreadable."""
    try:
        resp = await server_client.get(
            f"/v1/sessions/{session_id}",
            params=_SESSION_STATUS_PARAMS,
            timeout=10.0,
        )
    except (httpx.HTTPError, RuntimeError):
        return None
    if resp.status_code != 200:
        return None
    try:
        body = resp.json()
    except ValueError:
        return None
    if not isinstance(body, dict):
        return None
    status = body.get("status")
    return status if isinstance(status, str) and status else None


async def _result_key(
    server_client: httpx.AsyncClient,
    child_session_id: str,
    snapshot: _SessionSnapshot | None = None,
    *,
    output: str | None = None,
    response_id: str | None = None,
) -> str | None:
    """
    Resolve one terminal result's identity from the result it reports.

    A terminal edge that carries output text names its own result: the key is
    the newest assistant item whose transcript text equals that output. A
    reported output with no matching item identifies nothing — it must not
    fall back to the transcript tail, which may belong to a newer turn. An
    edge without output falls back to the transcript tail only when the child
    status was read and is neither ``running`` nor ``waiting``: while a newer
    turn is live the tail belongs to it, and an unreadable status proves
    nothing. Either case yields no key. One retry covers a transient read
    failure; a persistent failure is logged and reads as no key.

    :param server_client: HTTP client connected to the Omnigent server.
    :param child_session_id: Child session id, e.g. ``"conv_child456"``.
    :param snapshot: The child's snapshot when one was already read; a failed
        snapshot skips the read rather than paying a doomed request.
    :param output: The terminal edge's reported output text, or ``None``.
    :param response_id: Exact response to use when a newer response has started.
    :returns: The server item id, or ``None`` when the result cannot be
        identified.
    """
    if snapshot is not None and not snapshot.ok:
        return None
    if output == "":
        return None
    reported = output if isinstance(output, str) else None
    last_error: Exception | None = None
    for _attempt in range(2):
        try:
            if reported is not None:
                item = await _fetch_assistant_item_with_text(
                    server_client, child_session_id, reported, response_id=response_id
                )
                return None if item is None else item[0]
            if response_id is not None:
                return None
            tail = await _fetch_latest_assistant_item(server_client, child_session_id)
            if tail is None:
                return None
            # The tail is only this result's item when the child is settled.
            status = await _fetch_session_status(server_client, child_session_id)
            if status is None or status in {"running", "waiting"}:
                return None
            return tail[0]
        except _SubagentRecoveryReadError as exc:
            last_error = exc
            continue
    _logger.warning(
        "Result-key read failed for child=%s: %s; dedup falls back to the child id",
        child_session_id,
        last_error,
    )
    return None


async def _collab_enabled_live(
    server_client: httpx.AsyncClient,
    session_id: str,
) -> bool:
    """
    Read the session owner's live session-collaboration master switch.

    A failed or unreadable read counts as enabled, mirroring the flow-timer
    read: a transient server hiccup must not silently disable the new
    collaboration surfaces.

    :param server_client: HTTP client connected to the Omnigent server.
    :param session_id: A session in the tree whose owner's setting applies.
    :returns: ``False`` only when the server says the master switch is off.
    """
    try:
        resp = await server_client.get(f"/v1/sessions/{session_id}/collab-settings", timeout=10.0)
        if resp.status_code != 200:
            return True
        body = resp.json()
    except Exception:  # noqa: BLE001 — any failure reads as the default
        return True
    if not isinstance(body, dict):
        return True
    return body.get("enabled") is not False


_REMOTE_MEMBER_LIVE_STATUSES = frozenset({"running", "waiting"})


def _remote_member_failure_notice(entry: _SubagentWorkEntry) -> str:
    """
    Build the failure notice for a remote member that ended silently.

    :param entry: Remote work entry whose child session ended without a report.
    :returns: Message naming the member role, host, and child session.
    """
    return (
        f"member {entry.agent} on host {entry.host_id or 'unknown'} ended "
        f"without reporting a result; its session is {entry.child_session_id}"
    )


async def check_remote_member_liveness(
    *,
    server_client: httpx.AsyncClient,
    mark_terminal: MarkSubagentTerminalAndWake | None = None,
    interval_s: float | None = None,
    now: float | None = None,
) -> list[_SubagentWorkEntry]:
    """
    Fail remote work whose child session ended without reporting a result.

    A remote member's terminal report is posted once by its own host's runner
    and may be lost; this runner then has no local edge and would await it
    forever. On a slow interval, each started ``remote`` entry's child session
    row is read from the server (items and usage excluded). Gone, or no longer
    running/waiting, means the member ended silently, and its failure is
    delivered to the lead through the same terminal path the launch reaper
    uses. The child's transcript and output are never read or delivered here.
    A failed server read leaves the entry for the next sweep. Same-host
    entries are never checked.

    :param server_client: HTTP client connected to the Omnigent server.
    :param mark_terminal: Terminal-delivery callback; defaults to the
        inbox-only :func:`mark_subagent_work_terminal`.
    :param interval_s: Interval override for tests; defaults to
        :func:`resolve_remote_member_check_s`.
    :param now: Monotonic clock override for tests.
    :returns: The entries failed by this sweep.
    """
    interval = resolve_remote_member_check_s() if interval_s is None else interval_s
    if interval <= 0:
        return []
    deliver = mark_subagent_work_terminal if mark_terminal is None else mark_terminal
    current = time.monotonic() if now is None else now
    failed: list[_SubagentWorkEntry] = []
    for entry in list(_subagent_work_by_child.values()):
        if not entry.remote or entry.status in _SUBAGENT_TERMINAL_STATUSES:
            continue
        if current - entry.started_monotonic < interval:
            continue
        last_check = entry.last_remote_check_monotonic
        if last_check is not None and current - last_check < interval:
            continue
        try:
            resp = await server_client.get(
                f"/v1/sessions/{entry.child_session_id}",
                params=_SESSION_STATUS_PARAMS,
                timeout=10.0,
            )
        except (TimeoutError, httpx.HTTPError, RuntimeError):
            _logger.warning(
                "Remote-member liveness read failed for %s; skipping this sweep",
                entry.child_session_id,
                exc_info=True,
                extra={"session_id": entry.child_session_id},
            )
            continue
        # The awaited read can race the registry: a completion may have landed,
        # or a new dispatch replaced this entry. Fail only the same, still-live
        # entry the stale read described.
        if _subagent_work_by_child.get(entry.child_session_id) is not entry:
            continue
        if entry.status in _SUBAGENT_TERMINAL_STATUSES:
            continue
        if resp.status_code == 404:
            live = False
        elif resp.status_code == 200:
            try:
                body = resp.json()
            except ValueError:
                body = None
            if not isinstance(body, dict) or not isinstance(body.get("status"), str):
                continue
            live = body["status"] in _REMOTE_MEMBER_LIVE_STATUSES
        else:
            _logger.warning(
                "Remote-member liveness read for %s answered %s; skipping this sweep",
                entry.child_session_id,
                resp.status_code,
                extra={"session_id": entry.child_session_id},
            )
            continue
        entry.last_remote_check_monotonic = current
        if live:
            continue
        _logger.warning(
            "Remote member %s on host %s ended without reporting a result (child=%s)",
            entry.agent,
            entry.host_id,
            entry.child_session_id,
            extra={"session_id": entry.child_session_id},
        )
        deliver(
            entry.child_session_id,
            status="failed",
            output=_remote_member_failure_notice(entry),
        )
        failed.append(entry)
    return failed


# Max length of a child message preview mirrored to the parent stream.
# Matches the server-side ``_latest_message_preview`` truncation so the
# live runner-pushed preview and the snapshot preview look the same.
def _normalize_turn_error(error: Mapping[str, object]) -> dict[str, str]:
    """
    Coerce a turn-failure ``error`` dict into a ``{code, message}`` shape.

    The ``error`` dicts passed to :func:`_on_proxy_stream_end` vary by
    call site: most carry ``{"message": "..."}`` (and sometimes
    ``"type"``), but a few carry only ``{"status": <http status>}``.
    The wire ``SessionStatusEvent.error`` field (``ErrorDetail``)
    requires both ``code`` and ``message``, so this normalizes every
    shape into one the schema accepts, never raising on a missing key.
    The result is what gets published on the ``failed`` status event
    and ultimately rendered as the REPL's terminal error line.

    A harness ``response.failed`` error already names its failure in ``code``;
    that code is kept so the failed status edge and the persisted error item
    describe one failure the same way (the web UI de-duplicates them by code
    and message). ``type`` is the legacy spelling; ``runner_error`` is the
    fallback for setup failures that carry neither.

    :param error: Raw error dict from a ``_on_proxy_stream_end`` call,
        e.g. ``{"message": "turn setup failed: ..."}``,
        ``{"code": "agent_startup_pending", "message": "..."}`` or
        ``{"status": 502}``.
    :returns: A dict with ``code`` and ``message`` string keys, e.g.
        ``{"code": "runner_error", "message": "turn setup failed: ..."}``.
        Falls back to a generic message when none is present.
    """
    raw_message = error.get("message")
    if isinstance(raw_message, str) and raw_message.strip():
        message = raw_message
    elif "status" in error:
        message = f"turn failed (status {error['status']})"
    else:
        message = "turn failed"
    code = "runner_error"
    for key in ("code", "type"):
        raw_code = error.get(key)
        if isinstance(raw_code, str) and raw_code:
            code = raw_code
            break
    if (
        sanitized := sanitize_router_error_fields({**error, "code": code, "message": message})
    ) is not None:
        return {"code": str(sanitized["code"]), "message": str(sanitized["message"])}
    return {"code": code, "message": message}


def _sanitize_router_refusal_text(text: str) -> str:
    return format_router_refusal_message(text) or text


def _harness_error_response_error(response: object) -> dict[str, str]:
    """
    Convert a non-streaming harness error response into a turn failure.

    For example, ``{"error": "harness_spawn_failed", "detail": "See runner log"}``
    becomes ``{"message": "harness_spawn_failed: See runner log"}``. Missing or
    malformed bodies fall back to a short raw-body preview or a generic message.

    :param response: Response returned instead of a ``StreamingResponse``.
    :returns: An error dict suitable for :func:`_on_proxy_stream_end`.
    """
    text = ""
    # A stub response without a body, a body that is not bytes, or bytes
    # that are not UTF-8 all fall back to the generic message below.
    with contextlib.suppress(UnicodeDecodeError, AttributeError, TypeError):
        text = bytes(cast(Any, response).body).decode("utf-8")
    payload: object = None
    with contextlib.suppress(ValueError):
        payload = json.loads(text)
    if isinstance(payload, dict):
        raw_detail = payload.get("detail")
        raw_code = payload.get("error")
        if isinstance(raw_code, dict):
            return _normalize_turn_error(raw_code)
        detail = raw_detail.strip() if isinstance(raw_detail, str) else ""
        code = raw_code.strip() if isinstance(raw_code, str) else ""
        if code == ErrorCode.SESSION_AGENT_MISSING:
            # A lifecycle condition the web UI explains; keep its code and text.
            return {"code": code, "message": detail or SESSION_AGENT_MISSING_MESSAGE}
        if code and detail:
            return {"message": f"{code}: {detail}"}
        if detail:
            return {"message": detail}
        if code:
            return {"message": code}
    return {"message": text.strip()[:200] or "harness returned error response"}


# Per-session timer registry. Keyed by session_id → {timer_id → Task}.
_session_timers: dict[str, dict[str, asyncio.Task[None]]] = {}
# Schedule of each live ``sys_timer_set`` timer, listed when a handover moves it.
_timer_schedules: dict[str, _JsonObject] = {}


def _has_live_async_tasks(
    session_async_tasks: Mapping[
        str,
        Mapping[str, tuple[asyncio.Task[object], asyncio.Event]],
    ],
) -> bool:
    """Return whether an async-tool registry contains unfinished work."""
    return any(
        not task.done()
        for handles in session_async_tasks.values()
        for task, _cancel_event in handles.values()
    )


def register_timer(
    session_id: str,
    timer_id: str,
    task: asyncio.Task[None],
) -> None:
    """
    Register an active timer task for a session.

    :param session_id: Session the timer belongs to.
    :param timer_id: Timer identifier, e.g. ``"timer_a1b2..."``.
    :param task: The asyncio.Task running the timer loop.
    """
    _session_timers.setdefault(session_id, {})[timer_id] = task


def unregister_timer(session_id: str, timer_id: str) -> None:
    """
    Remove a timer from the registry on completion or cancel.

    :param session_id: Session the timer belongs to.
    :param timer_id: Timer to remove.
    """
    timers = _session_timers.get(session_id)
    if timers is not None:
        timers.pop(timer_id, None)
    _timer_schedules.pop(timer_id, None)


def record_timer_schedule(
    timer_id: str, *, seconds: float, repeat: bool, note: str | None
) -> None:
    """
    Record a timer's next firing, for listing it if a handover moves it.

    :param timer_id: Timer identifier, e.g. ``"timer_a1b2..."``.
    :param seconds: Delay before the next firing; the interval when repeating.
    :param repeat: Whether the timer repeats.
    :param note: The note echoed in each firing, or ``None``.
    """
    _timer_schedules[timer_id] = {
        "seconds": seconds,
        "repeat": repeat,
        "note": note,
        "due_at": time.time() + seconds,
    }


def timer_session(timer_id: str, session_id: str) -> str:
    """
    Return the session whose registry holds a timer now.

    :param timer_id: Timer identifier.
    :param session_id: Returned when no registry holds the timer.
    :returns: The holding session id, e.g. a successor after a handover.
    """
    for holder, timers in _session_timers.items():
        if timer_id in timers:
            return holder
    return session_id


def move_session_timers(
    session_id: str, target_session_id: str, *, keep: set[str]
) -> list[_JsonObject]:
    """
    Hand a session's live timers to its successor without restarting them.

    The running task moves as is, so its due time, repeat interval, note and
    id carry over, and it fires only into the session that holds it.

    :param session_id: The retired session.
    :param target_session_id: Its successor.
    :param keep: Registry ids that stay behind (flow runs).
    :returns: One ``{"kind": "timer", "id", ...schedule}`` entry per moved timer.
    """
    timers = _session_timers.get(session_id, {})
    moved: list[_JsonObject] = []
    for timer_id, task in list(timers.items()):
        if timer_id in keep or task.done():
            continue
        _session_timers.setdefault(target_session_id, {})[timer_id] = timers.pop(timer_id)
        moved.append({"kind": "timer", "id": timer_id, **_timer_schedules.get(timer_id, {})})
    return moved


def cancel_timer(session_id: str, timer_id: str) -> bool:
    """
    Cancel a timer by ID.

    :param session_id: Session the timer belongs to.
    :param timer_id: Timer to cancel.
    :returns: True if found and cancelled, False otherwise.
    """
    timers = _session_timers.get(session_id)
    if timers is None:
        return False
    task = timers.pop(timer_id, None)
    if task is None or task.done():
        return False
    task.cancel()
    return True


# Module-level ref to _session_agent_ids. Populated inside
# create_runner_app; read by tool_dispatch._execute_subagent_tool.
_session_agent_ids_ref: dict[str, str] = {}

# Module-level ref to _session_histories. Populated inside
# create_runner_app; used by tests to inspect in-memory history.
_session_histories_ref: dict[str, list[_JsonObject]] = {}

# Module-level ref to _session_event_queues. Populated inside
# create_runner_app; used by tests to inspect the queue an SSE
# subscriber would have read (events published synchronously by
# ``_publish_event`` are visible by the time the producer's await
# call returns, so tests don't need to subscribe to the HTTP
# ``/stream`` endpoint just to assert on emitted events).
_session_event_queues_ref: dict[str, asyncio.Queue[_JsonObject | None]] = {}

# Module-level waker for local async-tool results. Populated inside
# create_runner_app; read by tool_dispatch._notify_async_result so an idle
# session wakes when a background result lands in its inbox.
_async_result_waker: Callable[[str, str, str, str], None] | None = None

# Module-level refs to the active runner app's cancel-generation tables so
# flows.py and tool_dispatch.py can read turn stamps and cancel generations.
_known_cancel_generation_ref: dict[str, int] = {}
_turn_stamp_ref: dict[str, int] = {}


def get_known_cancel_generation(session_id: str) -> int:
    """Return the highest cancel generation known for *session_id*."""
    return _known_cancel_generation_ref.get(session_id, 0)


def get_current_turn_stamp(session_id: str) -> int:
    """Return the cancel-generation stamp of *session_id*'s current turn."""
    return _turn_stamp_ref.get(session_id, _known_cancel_generation_ref.get(session_id, 0))


# Module-level refs to the per-session release flags from the init snapshot.
# Populated inside create_runner_app; read by tool_dispatch dispatch paths
# (e.g. the sys_session_send peer branch) that have the conversation id but
# no flag kwarg. Kept beside the other snapshot dicts: the raw envelope
# cache is TTL'd.
_session_peer_messaging_enabled_ref: dict[str, bool] = {}
# session_id → session-open flag (peer messaging on AND top-level), seeded
# from the init snapshot. A child shares its parent's runner, so this is
# what hides sys_session_open from children on the runner surface.
_session_open_enabled_ref: dict[str, bool] = {}
# session_id → whether this session's agent may use Omnigent terminal tools (default on).
_session_allow_terminals_ref: dict[str, bool] = {}


def get_session_allow_terminals(session_id: str) -> bool:
    """Return whether *session_id*'s agent may use terminal tools, defaulting on."""
    return _session_allow_terminals_ref.get(session_id, True)


def get_session_peer_messaging_enabled(session_id: str) -> bool:
    """
    Return the session's cached peer-messaging flag, defaulting off.

    :param session_id: Session/conversation ID, e.g. ``"conv_abc123"``.
    :returns: ``True`` when the session initialized with the flag on.
    """
    return _session_peer_messaging_enabled_ref.get(session_id, False)


def get_session_open_enabled(session_id: str) -> bool:
    """
    Return the session's cached session-open flag, defaulting off.

    The flag is ``peer_messaging_enabled and parent_session_id is None``,
    computed at init-snapshot seed time: only a top-level session with
    peer messaging on may open another session.

    :param session_id: Session/conversation ID, e.g. ``"conv_abc123"``.
    :returns: ``True`` when the session may open top-level sessions.
    """
    return _session_open_enabled_ref.get(session_id, False)


def get_session_agent_id(session_id: str) -> str | None:
    """
    Return the durable agent_id for a session.

    :param session_id: Session/conversation ID, e.g.
        ``"conv_abc123"``.
    :returns: The agent_id, or ``None`` if not found.
    """
    return _session_agent_ids_ref.get(session_id)


# Repeated invocations share a filesystem scan; installed skills become
# resolvable after at most one minute without restarting the runner.
_SESSION_SKILLS_CACHE_TTL_SECONDS = 60.0
_SESSION_INIT_ENVELOPE_TTL_SECONDS = 60.0


def create_runner_app(
    *,
    process_manager: HarnessProcessManager | None = None,
    spec_resolver: SpecResolver | None = None,
    spec_workdir_cleanup: Callable[[str], Awaitable[None]] | None = None,
    server_client: httpx.AsyncClient,
    mcp_reattach_client_factory: Callable[[], httpx.AsyncClient] | None = None,
    terminal_registry: TerminalRegistry | None = None,
    resource_registry: SessionResourceRegistry | None = None,
    runner_workspace: Path | None = None,
    per_session_workspace: bool = True,
    mcp_manager: RunnerMcpManager | None = None,
    auth_token: str | None = None,
    auth_token_factory: Callable[[], str | None] | None = None,
    native_pane_idle_timeout_s: float | None = None,
) -> FastAPI:
    """Build a fresh runner FastAPI app.

    :param process_manager: Pre-started HarnessProcessManager.
        ``None`` → scaffold mode (501 stubs).
    :param spec_resolver: Async callback ``(agent_id) -> AgentSpec | None``.
        For in-process: wraps the server's agent cache.
        For out-of-process: wraps HTTP fetch to GET /v1/agents/{id}/contents.
        ``None`` → runner falls back to body-supplied hints (test path).
    :param spec_workdir_cleanup: Async callback ``(session_id) -> None`` that
        removes a session's extracted bundle directories. Called on session
        delete, after the session's resources have been released.
    :param server_client: httpx.AsyncClient pointed at the AP
        server's public API. Used by the runner for
        elicitation/approval forwarding.
        In-process: pointed at the Omnigent ASGI app.
        Out-of-process: pointed at the server's HTTP URL.
    :param mcp_reattach_client_factory: Open an independently owned server client
        after a tunnel reconnect, preserving server authentication and routing.
    :param terminal_registry: TerminalRegistry instance for
        runner-local terminal tool dispatch (Phase 2).
        ``None`` → terminal tools relay upstream.
    :param runner_workspace: Optional local workspace path passed
        by the CLI when the runner owns filesystem tools for a
        remote app server session.
    :param per_session_workspace: ``True`` (default) isolates each
        session under a subdirectory of *runner_workspace*.
        Single-user CLI runners pass ``False`` so the agent sees the
        project root. No effect when *runner_workspace* is ``None``.
    :param mcp_manager: Optional :class:`RunnerMcpManager` owning
        this runner's MCP pool. ``None`` skips MCP injection
        (test path).
    :param auth_token: Optional bearer token that callers must
        present in the ``Authorization`` header.  When set, every
        request except ``GET /health`` is rejected with 401 if
        the token is missing or wrong.  ``None``
        disables auth (in-process / test path).
    :param auth_token_factory: Refresh-capable server bearer factory owned by
        the runner process. Native terminal helpers reuse it instead of
        resolving host credentials again for every terminal launch.
    :param native_pane_idle_timeout_s: Resolved native-pane idle timeout. ``0``
        disables reaping; ``None`` uses the pane environment override or default.
        Sub-agent panes are capped at the native-pane default window.
    """
    import hmac

    from omnigent.startup_observation import context as observation_context
    from omnigent.startup_observation import (
        loaded_build,
        mark_observation_endpoint,
        runtime_fingerprint,
    )

    observation_build = loaded_build()
    app = FastAPI(title="omnigent-runner")
    from omnigent.usage_export.runtime import usage_capture_router

    app.include_router(usage_capture_router(server_client))

    from omnigent.runner.logging_context import RunnerLogContextMiddleware

    app.add_middleware(RunnerLogContextMiddleware)
    mcp_execution_registry = McpExecutionRegistry()
    app.state.mcp_execution_registry = mcp_execution_registry

    # Set as soon as SIGINT/SIGTERM is handled, so a required terminal that
    # dies with the runner's process group is not reported as a crash.
    _shutting_down = asyncio.Event()
    app.state.shutting_down = _shutting_down

    from omnigent.runtime import telemetry

    telemetry.instrument_fastapi_app(app)

    if auth_token is not None:
        _expected_token = auth_token

        @app.middleware("http")
        async def _runner_auth_middleware(
            request: Request,
            call_next: Callable[[Request], Awaitable[Response]],
        ) -> Response:
            if request.url.path == "/health":
                return await call_next(request)
            client = request.scope.get("client")
            if client is not None and client[0] == "tunnel":
                return await call_next(request)
            auth_header = request.headers.get("authorization", "")
            if auth_header.startswith("Bearer "):
                provided = auth_header[7:]
            else:
                provided = ""
            if not provided or not hmac.compare_digest(provided, _expected_token):
                return JSONResponse(
                    status_code=401,
                    content={"detail": "Invalid or missing runner auth token"},
                )
            return await call_next(request)

    if terminal_registry is not None:
        from omnigent.runtime import _globals as _rt_globals

        _rt_globals._terminal_registry = terminal_registry

    _version_cache: dict[str, int] = {}  # conversation_id → last seen agent_version
    _session_root_spec_cache: dict[str, _SpecEntry] = {}  # session_id → unresolved root spec
    _resp_to_conv: dict[str, str] = {}  # harness response_id → conversation_id
    _live_response_id: dict[str, str] = {}
    _turn_occurrences: dict[str, ScheduledRunLogContext | None] = {}
    app.state.live_response_id = _live_response_id
    _turn_identities: dict[str, dict[str, object]] = {}
    app.state.turn_identities = _turn_identities
    _session_start_cache: dict[str, float] = {}  # session_id → registered start time
    _session_spec_cache: dict[str, _SpecEntry | None] = {}  # session_id → session AgentSpec
    # session_id → the harness the session actually runs, when it differs from
    # the spec's. Smart Routing pins a routed child's harness on the
    # conversation and forwards it as ``harness_override``; without this record
    # every spec-derived read (native-vs-SDK checks above all) still answers
    # with the harness the spec declared, which a routed session is not on.
    _session_harness_overrides: dict[str, str] = {}
    app.state.session_harness_names = _session_harness_overrides
    _codex_side_queues: dict[tuple[str, str], list[_JsonObject]] = {}
    _codex_side_drain_tasks: dict[tuple[str, str], asyncio.Task[None]] = {}
    _codex_side_locks: dict[tuple[str, str], asyncio.Lock] = {}
    _codex_side_pending_turns: dict[tuple[str, str], str] = {}
    _session_spec_start_harness: dict[str, tuple[_SpecEntry, str]] = {}

    def _gated_session_spec_entry(
        session_id: str, harness: str | None = None
    ) -> _SpecEntry | None:
        """Reuse only this exact entry's completed gate for the selected harness."""
        entry = _session_spec_cache.get(session_id)
        provenance = _session_spec_start_harness.get(session_id)
        if entry is None or provenance is None or provenance[0] is not entry:
            return None
        spec = _unwrap_resolved_spec(entry)
        if spec is None:
            return None
        selected = (
            canonicalize_harness(harness)
            if harness
            else _session_harness_name(session_id, spec=spec)
        )
        return entry if provenance[1] == selected else None

    # session_id → effective revision of the agent-derived session state
    _session_agent_revisions: dict[str, str] = {}
    _session_snapshot_cache: dict[str, _SessionSnapshot] = {}  # session_id → snapshot
    _session_snapshot_locks: dict[str, asyncio.Lock] = {}  # session_id → snapshot fetch lock
    _session_spec_locks: dict[str, asyncio.Lock] = {}  # session_id → spec resolution lock
    _session_init_tasks: dict[
        tuple[str, str, str | None, str | None], asyncio.Task[JSONResponse]
    ] = {}
    _session_current_init_keys: dict[str, tuple[str, str, str | None, str | None]] = {}
    # Superseded initializations that are still running: no waiter selects them,
    # but teardown must reach them, so only delete cancels them.
    _session_superseded_init_tasks: dict[str, set[asyncio.Task[JSONResponse]]] = {}

    def _current_init_tasks(session_id: str) -> list[asyncio.Task[JSONResponse]]:
        key = _session_current_init_keys.get(session_id)
        task = _session_init_tasks.get(key) if key is not None else None
        return [task] if task is not None else []

    _recovery_turn_ids: dict[str, set[str]] = {}
    # Dropping the server's forward of an item a replay turn already started is
    # what keeps one posted message from running twice.
    _replay_started_item_ids: dict[str, str] = {}
    _recovery_blocked_sessions: set[str] = set()
    _session_init_envelopes: dict[str, tuple[float, RunnerSessionInitEnvelope]] = {}
    # session_id → canonical reasoning effort, seeded from the session-init
    # snapshot and updated by ``effort_change``. In-process harnesses learn the
    # effort only from the forwarded turn body, which is built field by field.
    _session_reasoning_effort: dict[str, str] = {}
    # session_id → peer-messaging flag from the init snapshot, seeded from
    # the envelope and cleared with the session.
    _session_peer_messaging_enabled = _session_peer_messaging_enabled_ref
    # session_id → session-open flag (peer messaging on and top-level),
    # seeded from the same snapshot and cleared with the session.
    _session_open_enabled = _session_open_enabled_ref
    # session_id → per-agent terminal tools switch from init snapshot / turn body (default on).
    _session_allow_terminals = _session_allow_terminals_ref
    # Flows: MCP steps use this process's MCP manager; a running flow holds its children's wakes.
    from omnigent.runner.flows import hold_child_wake, set_runner_mcp_manager

    set_runner_mcp_manager(mcp_manager)
    # session_id → the session's startup extras from the init snapshot: the
    # worktree line (when the session records one) followed by the server-held
    # global text. Read by the launch and composition points, never from the
    # TTL'd envelope cache, so the text outlives the cache. Blank is "off".
    _session_global_instructions: dict[str, str | None] = {}
    _session_has_parent: dict[str, bool] = {}
    _session_instructions_overrides: dict[str, str | None] = {}
    _base_spec_resolver = spec_resolver

    if _base_spec_resolver is not None:

        async def _resolve_with_prompt(
            agent_id: str, session_id: str | None = None
        ) -> _SpecEntry | None:
            assert _base_spec_resolver is not None
            entry = await _base_spec_resolver(agent_id, session_id)
            spec = _unwrap_spec_entry(entry)
            override = _session_instructions_overrides.get(session_id) if session_id else None
            if spec is None or override is None:
                return entry
            return _rewrap_like(
                entry,
                dataclasses.replace(spec, instructions=override),
                _resolved_spec_workdir(entry),
            )

        spec_resolver = _resolve_with_prompt
    # session_id → the project code locations from the first init snapshot:
    # a re-init keeps the first list, so settings changes reach only sessions
    # initialised after the change.
    _session_project_code: dict[str, list[ProjectCodeLocation] | None] = {}

    def _global_framework_instructions(value: str | None) -> list[str]:
        """The session's global text as a one-entry framework instruction list.

        Blank means the admin turned it off, so it must compose as absent
        rather than as an empty entry.
        """
        return [value] if value and value.strip() else []

    _session_permission_mode: dict[str, str] = {}
    _session_acp_mode: dict[str, str] = {}
    _session_acp_mode_selection: dict[str, str] = {}
    _session_acp_session_id: dict[str, str] = {}
    _session_approval_mode: dict[str, str] = {}
    _session_service_tier: dict[str, str] = {}
    _session_skills_cache: dict[str, tuple[float, list[SkillSpec], bool]] = {}
    _session_workspace_cache: dict[str, str | None] = {}  # session_id → workspace path
    # session_id → worktree path, from the session-init envelope or the REST
    # snapshot. Absence leaves git readers on the launch directory they use
    # today, and a failed snapshot is never memoized here.
    _session_worktree_cache: dict[str, str | None] = {}
    _session_cursor_model_names: dict[str, dict[str, str]] = {}
    _session_claude_launch_configs: dict[str, ClaudeNativeUcodeConfig | None] = {}
    _session_claude_launch_config_tasks: dict[
        str, asyncio.Task[ClaudeNativeUcodeConfig | None]
    ] = {}
    # Claude's session listing IS the shared launch catalog: the same
    # fingerprint-keyed store file the launch resolved against and the
    # host's pre-launch picker serves — identical by construction, no
    # separate composition. Rows are re-read from the store once
    # ``_CLAUDE_MODEL_OPTIONS_CACHE_TTL_S`` passes (so its background
    # re-probe reaches the picker) and dropped whenever the launch config is
    # recorded or dropped, so a relaunch under another provider never serves
    # the previous one's rows. Entries pair a ``time.monotonic()`` deadline
    # with the rows. A cold store pays one probe: a short inline wait answers
    # a warm one, past that the endpoint answers 503 (the server's fetch
    # retries those) while the store's single-flight probe completes in the
    # background.
    _claude_model_options_rows: dict[str, tuple[float, list[dict[str, object]]]] = {}

    async def _resolve_session_claude_launch_config(
        session_id: str,
    ) -> ClaudeNativeUcodeConfig | None:
        if session_id in _session_claude_launch_configs:
            return _session_claude_launch_configs[session_id]
        task = _session_claude_launch_config_tasks.get(session_id)
        if task is None:
            from omnigent.harnesses.claude_native.main import resolve_native_claude_config

            async def _load() -> ClaudeNativeUcodeConfig | None:
                spec = await _resolve_session_agent_spec(session_id)
                config = await asyncio.to_thread(resolve_native_claude_config, spec=spec)
                _session_claude_launch_configs[session_id] = config
                return config

            task = asyncio.create_task(_load())
            _session_claude_launch_config_tasks[session_id] = task

            def _forget_completed(
                completed: asyncio.Task[ClaudeNativeUcodeConfig | None],
                sid: str = session_id,
            ) -> None:
                if _session_claude_launch_config_tasks.get(sid) is completed:
                    _session_claude_launch_config_tasks.pop(sid, None)

            task.add_done_callback(_forget_completed)
        return await asyncio.shield(task)

    def _drop_session_claude_launch_config(session_id: str) -> None:
        _session_claude_launch_configs.pop(session_id, None)
        _claude_model_options_rows.pop(session_id, None)
        task = _session_claude_launch_config_tasks.pop(session_id, None)
        if task is not None:
            task.cancel()

    def _record_session_claude_launch_config(
        session_id: str, config: ClaudeNativeUcodeConfig | None
    ) -> None:
        """
        Memoize the config a launch resolved; rows listed under the old one retire.
        """
        _session_claude_launch_configs[session_id] = config
        _claude_model_options_rows.pop(session_id, None)

    _session_agent_ids = _session_agent_ids_ref  # shared with module-level get_session_agent_id
    _session_sub_agent_names: dict[str, str] = {}
    # Tracks whether the sub-agent was successfully resolved on session create.
    # True = child spec is cached; False = parent kept as fallback after miss.
    # Absent = session has no sub_agent_name or create has not completed.
    _session_sub_agent_resolved: dict[str, bool] = {}
    # Per-conversation set of (harness, InstructionDelivery) pairs already
    # warned about. Keyed by conversation so a session that switches harnesses
    # warns again for the new pair rather than inheriting the old one's silence.
    _instruction_delivery_warned: dict[str, set[tuple[str, InstructionDelivery]]] = {}
    # session_id → (spec_entry, routing_available, discussion_cap_gen, schemas)
    _session_builtin_tool_schemas: dict[
        str, tuple[object | None, bool, int, list[_JsonObject]]
    ] = {}
    _session_discussion_capabilities: dict[str, dict[str, Any]] = {}
    # Monotonic per-session invalidation counter (never popped) so an in-flight
    # turn detects a mid-await init or cache reset and rebuilds its built-ins.
    _session_builtin_tool_schemas_epoch: dict[str, int] = {}
    _session_mcp_tool_schemas: dict[str, list[_JsonObject]] = {}
    _session_mcp_spec_hash: dict[str, str] = {}  # session_id → last MCP spec hash

    def _invalidate_session_builtin_tool_schemas(session_id: str) -> None:
        _session_builtin_tool_schemas.pop(session_id, None)
        _session_builtin_tool_schemas_epoch[session_id] = (
            _session_builtin_tool_schemas_epoch.get(session_id, 0) + 1
        )

    _session_comment_relays: dict[str, _CommentRelayBinding] = {}
    _pending_codex_releases: dict[str, _CodexReleaseSnapshot] = {}
    _active_codex_release_captures: set[int] = set()

    # Process-lifetime monotonic fill-generation counter per session id.
    # Incremented (never popped) at delete_session so a fill parked across a
    # delete→recreate of the same id sees a changed generation and discards its
    # result instead of publishing stale data into the new session.
    _session_cache_generations: dict[str, int] = {}

    def _session_cache_generation(session_id: str) -> int:
        """Return (and materialize) the generation a cache fill starts under."""
        return _session_cache_generations.setdefault(session_id, 0)

    def _session_cache_generation_is_current(session_id: str, generation: int) -> bool:
        """True only when the captured generation still matches — fill may write."""
        return _session_cache_generations.get(session_id, 0) == generation

    _codex_terminal_ensure_locks: dict[str, asyncio.Lock] = {}
    _pi_terminal_ensure_locks: dict[str, asyncio.Lock] = {}
    _opencode_terminal_ensure_locks: dict[str, asyncio.Lock] = {}
    _cursor_terminal_ensure_locks: dict[str, asyncio.Lock] = {}
    _kiro_terminal_ensure_locks: dict[str, asyncio.Lock] = {}
    _goose_terminal_ensure_locks: dict[str, asyncio.Lock] = {}
    _qwen_terminal_ensure_locks: dict[str, asyncio.Lock] = {}
    _kimi_terminal_ensure_locks: dict[str, asyncio.Lock] = {}
    _hermes_terminal_ensure_locks: dict[str, asyncio.Lock] = {}
    _claude_terminal_ensure_locks: dict[str, asyncio.Lock] = {}
    _antigravity_terminal_ensure_locks: dict[str, asyncio.Lock] = {}
    _devin_terminal_ensure_locks: dict[str, asyncio.Lock] = {}
    app.state.antigravity_terminal_ensure_locks = _antigravity_terminal_ensure_locks
    # Keyed by native agent key, which is also the pane's terminal name. Launch
    # and ensure paths take a session's lock here; so does the idle pane reaper.
    _native_terminal_ensure_locks = _require_full_native_lock_coverage(
        {
            "claude": _claude_terminal_ensure_locks,
            "codex": _codex_terminal_ensure_locks,
            "pi": _pi_terminal_ensure_locks,
            "cursor": _cursor_terminal_ensure_locks,
            "kiro": _kiro_terminal_ensure_locks,
            "antigravity": _antigravity_terminal_ensure_locks,
            "opencode": _opencode_terminal_ensure_locks,
            "goose": _goose_terminal_ensure_locks,
            "hermes": _hermes_terminal_ensure_locks,
            "qwen": _qwen_terminal_ensure_locks,
            "kimi": _kimi_terminal_ensure_locks,
            "devin": _devin_terminal_ensure_locks,
        }
    )
    app.state.native_terminal_ensure_locks = _native_terminal_ensure_locks
    _repl_terminal_ensure_locks: dict[str, asyncio.Lock] = {}
    _active_turns: dict[str, asyncio.Task[None] | None] = {}
    app.state.active_turns = _active_turns
    # One per-session lifecycle boundary shared by runtime creation and CLI
    # retention teardown.
    _cli_runtime_lifecycle = SessionRuntimeLifecycle()

    def _cli_runtime_lock(session_id: str) -> SessionRuntimeLock:
        # Held `shared()` by whoever USES the runtime (session-init, a turn,
        # terminal creation) and `exclusive()` by whoever replaces or destroys
        # it (CLI-retention reclaim, the archive fence).
        return _cli_runtime_lifecycle.lock_for(session_id)

    # Two handshakes for one session still run one at a time: they both
    # advance the runtime generation, which is not a runtime *use* and so is
    # not covered by the shared hold above. Always taken last, so it orders
    # against nothing else.
    _session_init_locks: dict[str, asyncio.Lock] = {}
    _usage_admission_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()

    app.state.cli_runtime_lifecycle = _cli_runtime_lifecycle
    app.state.cli_runtime_lock = _cli_runtime_lock

    def _apply_archive_states(session_id: str, raw_states: object) -> set[str]:
        """Apply well-formed Server archive scopes; return the accepted scope ids."""
        applied: set[str] = set()
        if not isinstance(raw_states, list):
            return applied
        for raw_state in raw_states:
            if not isinstance(raw_state, dict):
                continue
            scope_id = raw_state.get("scope_id")
            revision = raw_state.get("revision")
            archived = raw_state.get("archived")
            if (
                not isinstance(scope_id, str)
                or not scope_id
                or isinstance(revision, bool)
                or not isinstance(revision, int)
                or revision < 0
                or not isinstance(archived, bool)
            ):
                continue
            _cli_runtime_lifecycle.observe_archive_state(
                session_id,
                scope_id=scope_id,
                revision=revision,
                archived=archived,
            )
            applied.add(scope_id)
        return applied

    # Conversations whose claude-sdk `/compact` published an up-front
    # `response.compaction.in_progress`. Used to (a) swallow the executor's own
    # later `in_progress` so the web shows a single spinner, and (b) publish a
    # `failed` if the turn produced no compaction, so the spinner is never
    # stranded. Discarded on `response.compaction.completed` (real compaction),
    # else cleared by `_on_proxy_stream_end` — the single turn-end convergence
    # point reached on every exit path (clean end, setup error, cancel).
    _sdk_compact_inprogress: set[str] = set()
    app.state.sdk_compact_inprogress = _sdk_compact_inprogress

    @dataclasses.dataclass
    class _AcpAutoCompactState:
        above_threshold: bool = False
        pending: bool = False
        cancel_generation: int = 0

    _acp_auto_compact_states: dict[str, _AcpAutoCompactState] = {}
    _acp_auto_compact_tasks: dict[str, asyncio.Task[None]] = {}
    _acp_auto_compact_active: set[str] = set()
    _acp_auto_compact_history_entries: dict[str, list[_JsonObject]] = {}
    app.state.acp_auto_compact_states = _acp_auto_compact_states
    app.state.acp_auto_compact_tasks = _acp_auto_compact_tasks
    _native_pane_status: dict[str, str] = {}
    app.state.native_pane_status = _native_pane_status
    permission_tiers = PermissionTierRuntime(runner_workspace=runner_workspace)
    permission_startup_errors: dict[str, str] = {}
    app.state.permission_tiers = permission_tiers
    _permission_tier_targets: dict[str, tuple[str, str]] = {}
    _permission_tier_commits: dict[str, tuple[str, str, int]] = {}
    # A keep-warm ping's own /btw overlay reads running/"dialog open" on the
    # pane's status file; while the hold (monotonic deadline) is active that
    # edge is the ping's, not a real turn — plus a settle grace (the file lags).
    _KEEP_WARM_STATUS_GRACE_S = 5.0
    _keep_warm_status_hold: dict[str, float] = {}
    app.state.keep_warm_status_hold = _keep_warm_status_hold
    # Detached watchers answering a /model confirm dialog that pops after
    # the active turn settles (a mid-turn switch queues in the composer).
    _model_dialog_watchers: set[asyncio.Task[None]] = set()
    _session_message_buffers: dict[str, list[dict[str, Any]]] = {}
    app.state.session_message_buffers = _session_message_buffers
    _known_cancel_generation: dict[str, int] = {}
    _cancel_confirmed: dict[str, int] = {}
    _cancel_hold: dict[str, tuple[int, list[_JsonObject]]] = {}
    _turn_stamp: dict[str, int] = {}
    _commits_in_flight: dict[str, int] = {}
    _commits_idle_events: dict[str, asyncio.Event] = {}
    _cancel_control_locks: dict[str, asyncio.Lock] = {}
    _setup_phase_turns: dict[str, asyncio.Task[None]] = {}
    _active_side_turns: dict[tuple[str, str], str] = {}
    global _known_cancel_generation_ref, _turn_stamp_ref
    _known_cancel_generation_ref = _known_cancel_generation
    _turn_stamp_ref = _turn_stamp
    app.state.known_cancel_generation = _known_cancel_generation
    app.state.cancel_confirmed = _cancel_confirmed
    app.state.cancel_hold = _cancel_hold
    app.state.turn_stamp = _turn_stamp
    app.state.commits_in_flight = _commits_in_flight
    app.state.cancel_control_locks = _cancel_control_locks
    app.state.subtree_cancel_quiesce_timeout_s = 10.0

    def _parse_cancel_generation(raw: object) -> int | None:
        return raw if type(raw) is int and raw >= 0 else None

    def _body_cancel_stamp(body: Mapping[str, object] | None) -> int | None:
        if body is None:
            return None
        return _parse_cancel_generation(body.get("_cancel_generation"))

    def _observe_cancel_generation(session_id: str, generation: int) -> int:
        known = max(_known_cancel_generation.get(session_id, 0), generation)
        _known_cancel_generation[session_id] = known
        return known

    def _is_stale_for_cancel(session_id: str, body: Mapping[str, object] | None) -> bool:
        known = _known_cancel_generation.get(session_id, 0)
        stamp = _body_cancel_stamp(body)
        if stamp is None:
            return known > 0
        if stamp < known:
            return True
        if stamp > known:
            _known_cancel_generation[session_id] = stamp
        return False

    def _record_input_stamp(session_id: str, body: Mapping[str, object] | None) -> int:
        stamp = _body_cancel_stamp(body)
        if stamp is not None:
            return _observe_cancel_generation(session_id, stamp)
        return _known_cancel_generation.get(session_id, 0)

    def _stale_cancel_response() -> JSONResponse:
        return JSONResponse(
            status_code=409,
            content={
                "error": "subtree_cancelled",
                "detail": "Input predates a subtree cancellation.",
            },
        )

    def _begin_commit_in_flight(session_id: str) -> None:
        _commits_in_flight[session_id] = _commits_in_flight.get(session_id, 0) + 1
        idle_event = _commits_idle_events.get(session_id)
        if idle_event is not None:
            idle_event.clear()

    def _end_commit_in_flight(session_id: str) -> None:
        remaining = _commits_in_flight.get(session_id, 0) - 1
        if remaining <= 0:
            _commits_in_flight.pop(session_id, None)
            idle_event = _commits_idle_events.get(session_id)
            if idle_event is not None:
                idle_event.set()
        else:
            _commits_in_flight[session_id] = remaining

    @contextlib.contextmanager
    def _track_commit_in_flight(session_id: str) -> Iterator[None]:
        _begin_commit_in_flight(session_id)
        try:
            yield
        finally:
            _end_commit_in_flight(session_id)

    async def _wait_commits_quiesce(session_id: str, *, timeout_s: float) -> bool:
        deadline = time.monotonic() + max(0.0, timeout_s)
        while _commits_in_flight.get(session_id, 0) > 0:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            idle_event = _commits_idle_events.get(session_id)
            if idle_event is None:
                idle_event = asyncio.Event()
                _commits_idle_events[session_id] = idle_event
            idle_event.clear()
            if _commits_in_flight.get(session_id, 0) <= 0:
                return True
            try:
                await asyncio.wait_for(idle_event.wait(), timeout=remaining)
            except TimeoutError:
                return _commits_in_flight.get(session_id, 0) <= 0
        return True

    def _merge_cancel_hold(session_id: str, generation: int) -> None:
        buffered = _session_message_buffers.pop(session_id, None) or []
        existing = _cancel_hold.get(session_id)
        if existing is None:
            _cancel_hold[session_id] = (generation, list(buffered))
        else:
            existing_gen, existing_items = existing
            existing_items.extend(buffered)
            _cancel_hold[session_id] = (max(existing_gen, generation), existing_items)
        if (auto_compact_state := _acp_auto_compact_states.get(session_id)) is not None:
            auto_compact_state.pending = False

    def _collect_held_pending_ids(held_items: Sequence[Mapping[str, object]]) -> list[str]:
        seen: set[str] = set()
        result: list[str] = []
        for item in held_items:
            pending_id = item.get("pending_id")
            if isinstance(pending_id, str) and pending_id and pending_id not in seen:
                seen.add(pending_id)
                result.append(pending_id)
        return result

    def _effective_turn_stamp(session_id: str) -> int:
        return _turn_stamp.get(session_id, _known_cancel_generation.get(session_id, 0))

    def _known_cancel_gen(session_id: str) -> int:
        return _known_cancel_generation.get(session_id, 0)

    _subagent_work.set_cancel_generation_providers(
        turn_stamp=_effective_turn_stamp,
        known_generation=_known_cancel_gen,
    )
    # Keep only identities and terminal states; executable peer text is never queued here.
    _sdk_peer_attempts: OrderedDict[tuple[str, str], tuple[str, SDKPeerOutcome | None]] = (
        OrderedDict()
    )
    app.state.sdk_peer_attempts = _sdk_peer_attempts
    _pi_peer_turns: dict[str, dict[str, str]] = {}
    _claude_prompt_waiters: dict[str, asyncio.Task[None]] = {}
    app.state.claude_prompt_waiters = _claude_prompt_waiters
    # Sessions whose queued Claude message waits for a launcher sign-in.
    _sign_in_holds: dict[str, _SignInHold] = {}
    app.state.sign_in_holds = _sign_in_holds
    # The web message each background turn carries, so a sign-in refusal can queue it again.
    _turn_message_bodies: dict[str, _JsonObject] = {}
    _author_attribution_sessions: set[str] = set()
    _ingest_next_seq: dict[str, int] = {}
    _ingest_now_serving: dict[str, int] = {}
    _ingest_cond: dict[str, asyncio.Condition] = {}
    _external_status_settling_counts: dict[str, int] = {}
    _native_recovery_drains: dict[str, asyncio.Task[None]] = {}
    _session_delete_epochs: dict[str, int] = {}
    _awaiting_native_turn_idle: set[str] = set()
    # Server pending IDs owned by each session's current turn, including injections.
    _turn_pending_ids: dict[str, set[str]] = {}
    _interrupted_sessions: set[str] = set()
    app.state.interrupted_sessions = _interrupted_sessions
    _turn_dispatch_cancellers: dict[str, tuple[int, Callable[[], list[asyncio.Task[object]]]]] = {}
    # Desynced conversations; cleared when a fresh turn binds.
    _desynced_sessions: set[str] = set()
    app.state.desynced_sessions = _desynced_sessions
    # Required-terminal exits whose handler released the session's harness
    # subprocess. The release closes the httpx client an in-flight
    # ``proxy_stream`` is reading, which surfaces there as a transport error;
    # the stream's failure handler consumes the record to report the exit.
    _required_terminal_exit_errors: dict[str, dict[str, Any]] = {}
    app.state.required_terminal_exit_errors = _required_terminal_exit_errors
    _clean_terminal_exit_responses: dict[str, str | None] = {}
    # Monotonic epoch stamped at each turn bind; lets recovery detect a replacement that ran
    # and finished during a teardown await (slot empty, but epoch advanced).
    _turn_epoch_seq = itertools.count(1)
    _turn_bind_epoch: dict[str, int] = {}
    app.state.turn_bind_epoch = _turn_bind_epoch

    def _log_turn_cancellation_request(session_id: str, origin: str) -> None:
        with contextlib.suppress(Exception):
            _logger.info(
                "Requesting runner turn cancellation",
                extra=debug_event(
                    "runner_turn_cancel_requested",
                    session_id=session_id,
                    cancel_origin=origin,
                    turn_epoch=_turn_bind_epoch.get(session_id),
                    current_response_id=_live_response_id.get(session_id),
                ),
            )

    # Epoch at which desync recovery claimed the terminal token; competing sites skip their
    # ``idle`` only if the epoch still matches.
    _desync_terminalized: dict[str, int] = {}
    app.state.desync_terminalized = _desync_terminalized
    _background_tasks: set[asyncio.Task[Any]] = set()
    _input_execution_claims: dict[tuple[str, str], tuple[float, str, str | None]] = {}
    _pending_input_executions: dict[tuple[str, str], InputExecutionClaim] = {}
    _abandoned_input_executions: dict[tuple[str, str], InputExecutionClaim] = {}
    # Refused receiver claims of live turns: (session id, turn id, input id).
    _refused_turn_inputs: set[tuple[str, str, str]] = set()
    app.state.refused_turn_inputs = _refused_turn_inputs
    _control_receipts: dict[tuple[str, str], bool] = {}

    async def _flush_control_receipts(session_id: str) -> None:
        for (target, input_id), accepted in list(_control_receipts.items()):
            if target != session_id:
                continue
            url = f"/v1/sessions/{target}/input-controls/{input_id}"
            try:
                current = await server_client.get(url, timeout=5)
                current.raise_for_status()
                receipt = current.json()
                if receipt.get("state") != "prepared":
                    if receipt.get("state") in {"accepted", "rejected", "closed"}:
                        _control_receipts.pop((target, input_id), None)
                    continue
                result = await server_client.post(
                    url + "/resolve",
                    json={
                        "outcome": "accepted" if accepted else "refused",
                        "expected_version": receipt["version"],
                    },
                    timeout=5,
                )
                result.raise_for_status()
                if result.json().get("state") in {"accepted", "rejected", "closed"}:
                    _control_receipts.pop((target, input_id), None)
            except (httpx.HTTPError, KeyError, ValueError, RuntimeError):
                # Keep the same receipt for the next input/reconnect boundary.
                continue

    async def _settle_control_input(body: object, response: Response) -> None:
        from omnigent.entities.subagent_retry import ControlInputReference

        if not isinstance(body, dict) or body.get("input_control") is None:
            return
        reference = ControlInputReference.model_validate(body["input_control"])
        if 200 <= response.status_code < 300:
            accepted = True
        elif 400 <= response.status_code < 500:
            accepted = False
        else:
            return
        _control_receipts[(reference.session_id, reference.input_id)] = accepted
        await _flush_control_receipts(reference.session_id)

    async def _resolve_receiver_input(
        session_id: str, claim: InputExecutionClaim, *, close: bool = True
    ) -> InputExecutionReceipt:
        try:
            response = await server_client.post(
                f"/v1/sessions/{session_id}/input-admission/resolve",
                json=claim.model_dump(mode="json"),
                params={"close": str(close).lower()},
                timeout=5,
            )
            response.raise_for_status()
            return InputExecutionReceipt.model_validate(response.json())
        except (httpx.HTTPError, ValueError, RuntimeError):
            return InputExecutionReceipt(state="pending", reason="acceptance_unknown")

    async def _settle_abandoned_inputs(session_id: str) -> bool:
        for key, claim in list(_abandoned_input_executions.items()):
            if key[0] != session_id:
                continue
            result = await _resolve_receiver_input(session_id, claim)
            if result.state == "pending":
                return False
            _abandoned_input_executions.pop(key, None)
            _pending_input_executions.pop(key, None)
            expected = _input_execution_claims.get(key)
            if expected == (
                claim.admission_deadline,
                claim.kind,
                claim.workflow_answer_digest,
            ):
                _input_execution_claims.pop(key, None)
        return True

    async def _relay_input_execution_claim(
        harness_client: httpx.AsyncClient, session_id: str, event: object
    ) -> None:
        try:
            await _relay_input_execution_claim_impl(harness_client, session_id, event)
        except BaseException:
            frame = InputExecutionClaimEvent.model_validate(event)
            key = (session_id, frame.claim.input_id)
            claim = _pending_input_executions.get(key)
            if claim is not None:
                # A cancelled HTTP/SSE waiter cannot cancel its remote DB write.
                # Keep the original ID until it settles before admitting a successor.
                _abandoned_input_executions[key] = claim
            raise

    async def _claim_native_delivery(session_id: str, frame: InputExecutionClaimEvent) -> bool:
        claim = frame.claim
        deadline = claim.admission_deadline
        while (
            deadline is not None
            and claim.delivery_attempt_id is not None
            and time.time() < deadline
            and claim.turn_id == _live_response_id.get(session_id)
            and claim.input_id in _turn_pending_ids.get(session_id, ())
        ):
            try:
                response = await server_client.post(
                    f"/v1/sessions/{session_id}/pending-inputs/{claim.input_id}/claim",
                    params={
                        "claim_id": frame.claim_id,
                        "attempt_id": claim.delivery_attempt_id,
                    },
                    timeout=min(5, max(0.001, deadline - time.time())),
                )
                if response.is_success:
                    decision = response.json()
                    return (
                        isinstance(decision, dict)
                        and decision.get("claimed") is True
                        and time.time() < deadline
                        and claim.turn_id == _live_response_id.get(session_id)
                    )
                if response.status_code < 500:
                    return False
            except (httpx.HTTPError, ValueError, RuntimeError, ConnectionError):
                pass
            await asyncio.sleep(min(1, max(0, deadline - time.time())))
        return False

    async def _claim_queued_approval_notice(session_id: str, body: _JsonObject) -> bool:
        pending_id = body.get("pending_id")
        if not isinstance(pending_id, str) or not pending_id:
            return True
        attempt_id = body.get("delivery_attempt_id")
        claim_id = body.get("_approval_notice_claim_id")
        if not isinstance(claim_id, str) or not claim_id:
            claim_id = uuid.uuid4().hex
            body["_approval_notice_claim_id"] = claim_id
        params: dict[str, str] = {"claim_id": claim_id}
        if isinstance(attempt_id, str) and attempt_id:
            params["attempt_id"] = attempt_id
        deadline = time.monotonic() + _APPROVAL_NOTICE_CLAIM_TIMEOUT_S
        for attempt in range(_APPROVAL_NOTICE_CLAIM_MAX_ATTEMPTS):
            if _shutting_down.is_set() or session_id in _interrupted_sessions:
                return False
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            try:
                response = await server_client.post(
                    f"/v1/sessions/{session_id}/pending-inputs/{pending_id}/claim",
                    params=params,
                    timeout=min(_APPROVAL_NOTICE_CLAIM_REQUEST_TIMEOUT_S, max(0.001, remaining)),
                )
                if response.is_success:
                    decision = response.json()
                    return isinstance(decision, dict) and decision.get("claimed") is True
                if response.status_code < 500:
                    return False
            except (httpx.HTTPError, ValueError, RuntimeError, ConnectionError):
                pass
            if attempt + 1 >= _APPROVAL_NOTICE_CLAIM_MAX_ATTEMPTS:
                return False
            sleep_s = min(
                _APPROVAL_NOTICE_CLAIM_RETRY_SLEEP_S,
                max(0.0, deadline - time.monotonic()),
            )
            if sleep_s > 0:
                await asyncio.sleep(sleep_s)
        return False

    def _should_claim_approval_notice(conv_id: str, body: Mapping[str, object]) -> bool:
        return body.get("_approval_notice") is True and (
            not _is_native_harness(conv_id)
            or _session_harness_name(conv_id) == "antigravity-native"
        )

    def _refuse_approval_notice_claim(
        conv_id: str, body: _JsonObject, *, input_identity: Mapping[str, object] | None = None
    ) -> None:
        failure = _input_only_failure(
            body,
            {
                "code": "native_input_claim_refused",
                "message": "Queued approval notice could not be claimed.",
                "undelivered": True,
            },
            source="runner",
        )
        _undelivered_input_reports.setdefault(conv_id, []).append(failure)
        _wake_input_report_delivery()
        _on_proxy_stream_end(
            conv_id,
            cancelled=True,
            admission_refused=True,
            input_identity=input_identity if input_identity is not None else _input_identity(body),
        )

    async def _relay_input_execution_claim_impl(
        harness_client: httpx.AsyncClient, session_id: str, event: object
    ) -> None:
        from omnigent.entities.subagent_retry import InputExecutionReceipt

        try:
            frame = InputExecutionClaimEvent.model_validate(event)
        except ValueError:
            return
        if frame.claim.boundary == "native_delivery":
            claimed = await _claim_native_delivery(session_id, frame)
            reply = await harness_client.post(
                f"/v1/sessions/{session_id}/events",
                json={
                    "type": "input_execution_result",
                    "claim_id": frame.claim_id,
                    "result": {
                        "state": "accepted" if claimed else "refused",
                        "reason": "native_delivery_claim",
                    },
                },
                timeout=5,
            )
            reply.raise_for_status()
            return
        key = (session_id, frame.claim.input_id)
        expected = _input_execution_claims.get(key, ...)
        started = time.monotonic()
        expected_epoch = _turn_bind_epoch.get(session_id)
        expected_response = _live_response_id.get(session_id)
        result = InputExecutionReceipt(reason="input_identity_conflict")
        if (
            expected is not ...
            and frame.claim.admission_deadline == expected[0]
            and frame.claim.turn_id == _live_response_id.get(session_id)
        ):
            claim = frame.claim.model_copy(
                update={"kind": expected[1], "workflow_answer_digest": expected[2]}
            )
            _pending_input_executions[key] = claim
            while True:
                try:
                    response = await server_client.post(
                        f"/v1/sessions/{session_id}/input-admission",
                        json=claim.model_dump(mode="json"),
                        timeout=5,
                    )
                    response.raise_for_status()
                    result = InputExecutionReceipt.model_validate(response.json())
                except (httpx.HTTPError, ValueError, RuntimeError):
                    result = InputExecutionReceipt(
                        state="pending", reason="input_admission_unavailable"
                    )
                if result.reason != "control_pending" or time.time() >= expected[0]:
                    break
                await asyncio.sleep(0.05)
            while result.state == "pending":
                # Query the original attempt while its receiver is still waiting.
                # Closing early would fence a valid in-flight admission write.
                expired = time.time() >= expected[0]
                result = await _resolve_receiver_input(session_id, claim, close=expired)
                if result.state != "pending" or expired:
                    break
                if (
                    _turn_bind_epoch.get(session_id) != expected_epoch
                    or _live_response_id.get(session_id) != expected_response
                ):
                    break
                await asyncio.sleep(0.25)
            current_turn = (
                _turn_bind_epoch.get(session_id) == expected_epoch
                and _live_response_id.get(session_id) == expected_response
            )
            if not current_turn:
                # The same-ID result remains durable for recovery, but a late
                # callback cannot grant input or replace a newer turn's identity.
                result = InputExecutionReceipt(
                    state="pending" if result.state == "pending" else "refused",
                    reason="superseded_acceptance_unknown"
                    if result.state == "pending"
                    else "superseded",
                    receipt=result.receipt,
                )
            elif result.accepted and result.receipt is not None:
                _turn_identities[session_id] = {
                    "turn_id": result.receipt.turn_id,
                    "input_id": result.receipt.input_id,
                    "input_generation": result.receipt.input_generation,
                }
        if result.state == "refused":
            deadline_remaining_s = (
                frame.claim.admission_deadline - time.time()
                if frame.claim.admission_deadline is not None
                else None
            )
            _logger.warning(
                "Input admission decision for %s input_id=%s: state=%s reason=%s "
                "deadline_remaining_s=%s",
                session_id,
                frame.claim.input_id,
                result.state,
                result.reason,
                deadline_remaining_s,
                extra=debug_event(
                    "input_execution_admission_refused",
                    session_id=session_id,
                    stage="input_admission",
                    input_id=frame.claim.input_id,
                    state=result.state,
                    reason=result.reason,
                    deadline_remaining_s=deadline_remaining_s,
                ),
            )
            if (
                frame.claim.boundary == "receiver"
                and frame.claim.turn_id is not None
                and frame.claim.turn_id == _live_response_id.get(session_id)
                and expected_epoch == _turn_bind_epoch.get(session_id)
            ):
                # Recorded before the reply ends the turn; its stream end matches the input.
                # Keyed by input too: a steered input's refusal leaves the opener's intact.
                _refused_turn_inputs.add((session_id, frame.claim.turn_id, frame.claim.input_id))
                peer = _pi_peer_turns.get(session_id)
                closed = result.receipt
                if (
                    peer is not None
                    and peer["attempt_id"] == frame.claim.input_id
                    and expected is not ...
                    and expected[1] == "ordinary"
                    and closed is not None
                    and closed.kind == "human"
                    and closed.state == "closed"
                    and closed.target_id == session_id
                    and closed.input_id == peer["attempt_id"]
                    and closed.turn_id == frame.claim.turn_id
                    and not closed.payload.get("injection")
                ):
                    # Only a durable closed input protects a re-send from an
                    # older forwarded copy of this peer attempt.
                    _settle_sdk_peer(
                        session_id,
                        SDKPeerOutcome(
                            peer["peer_id"], peer["attempt_id"], "refused", "admission_closed"
                        ),
                    )
        reply = await harness_client.post(
            f"/v1/sessions/{session_id}/events",
            json={
                "type": "input_execution_result",
                "claim_id": frame.claim_id,
                "result": result.model_dump(mode="json"),
            },
            timeout=5,
        )
        reply.raise_for_status()
        _logger.info(
            "Input receipt relay session=%s input_id=%s claim_id=%s remote_outcome=%s "
            "reason=%s latency_s=%.3f matched=%s",
            session_id,
            frame.claim.input_id,
            frame.claim_id,
            result.state,
            result.reason,
            time.monotonic() - started,
            reply.headers.get("X-Input-Claim-Matched", "unknown"),
        )
        if result.state == "pending":
            _abandoned_input_executions[key] = _pending_input_executions.get(key, frame.claim)
        elif result.state != "reserved":
            _pending_input_executions.pop(key, None)
        if (
            result.state not in {"pending", "reserved"}
            and _input_execution_claims.get(key, ...) == expected
        ):
            _input_execution_claims.pop(key, None)

    async def _post_sdk_peer_receipt(session_id: str, outcome: SDKPeerOutcome) -> None:
        payload = {
            "type": SDK_PEER_RECEIPT_EVENT,
            "data": dataclasses.asdict(outcome),
        }
        for attempt in range(3):
            try:
                response = await server_client.post(
                    f"/v1/sessions/{urllib.parse.quote(session_id, safe='')}/events",
                    json=payload,
                    timeout=5.0,
                )
                if 200 <= response.status_code < 300:
                    return
                if response.status_code in {409, 422}:
                    break
            except (TimeoutError, httpx.HTTPError, RuntimeError):
                pass
            if attempt < 2:
                await asyncio.sleep(0.2 * (2**attempt))
        _logger.warning(
            "SDK peer receipt delivery failed: session=%s peer=%s attempt=%s outcome=%s",
            session_id,
            outcome.peer_id,
            outcome.attempt_id,
            outcome.outcome,
            extra={"session_id": session_id},
        )

    def _send_sdk_peer_receipt(session_id: str, outcome: SDKPeerOutcome) -> None:
        task = asyncio.create_task(_post_sdk_peer_receipt(session_id, outcome))
        _background_tasks.add(task)
        task.add_done_callback(_background_tasks.discard)

    def _track_sdk_peer(session_id: str, delivery: SDKPeerInput) -> bool:
        key = (session_id, delivery.attempt_id)
        existing = _sdk_peer_attempts.get(key)
        if existing is not None:
            return False
        _sdk_peer_attempts[key] = (delivery.peer_id, None)
        # Retain recent settled identities to suppress duplicate HTTP deliveries.
        while len(_sdk_peer_attempts) > 2048:
            settled = next(
                (k for k, (_, result) in _sdk_peer_attempts.items() if result is not None),
                None,
            )
            if settled is None:
                break
            _sdk_peer_attempts.pop(settled)
        return True

    def _settle_sdk_peer(session_id: str, outcome: SDKPeerOutcome) -> None:
        key = (session_id, outcome.attempt_id)
        tracked = _sdk_peer_attempts.get(key)
        if tracked is None or tracked[0] != outcome.peer_id:
            return
        previous = tracked[1]
        if previous is not None and not (
            previous.outcome == "unknown" and outcome.outcome == "accepted"
        ):
            return
        _sdk_peer_attempts[key] = (outcome.peer_id, outcome)
        if outcome.outcome != "accepted":
            history = _session_histories.get(session_id)
            if history is not None:
                _session_histories[session_id] = [
                    item for item in history if item.get("peer_message_id") != outcome.peer_id
                ]
        _send_sdk_peer_receipt(session_id, outcome)

    def _unknown_sdk_peers(session_id: str, source: str) -> None:
        for (tracked_session, attempt_id), (peer_id, result) in list(_sdk_peer_attempts.items()):
            if tracked_session == session_id and result is None:
                _settle_sdk_peer(
                    session_id, SDKPeerOutcome(peer_id, attempt_id, "unknown", source)
                )

    # One watcher per session for a pending Databricks sign-in (see _start_sign_in_watch).
    _sign_in_watchers: dict[str, asyncio.Task[None]] = {}
    _subagent_recovery_tasks: dict[str, asyncio.Task[None]] = {}
    _subagent_wake_pending: set[str] = set()
    _last_rewake_notice: dict[str, str] = {}
    # Parents whose wake POST exhausted its bounded retries while their inbox
    # still held a sub-agent result (typically: the server was down when the
    # child finished). The catch-up scan re-attempts these on tunnel reconnect.
    _stranded_wake_parents: set[str] = set()
    # Single-flight holder for the paced stranded-wake retry loop, so
    # back-to-back reconnects don't stack concurrent retry loops.
    _stranded_wake_retry_task: list[asyncio.Task[None]] = []
    # Latest finished sys_call_async result per session:
    # (finished_at, handle_id, tool_name, status, dispatch_generation).
    _latest_async_results: dict[str, tuple[float, str, str, str, int]] = {}
    # Sessions whose background result landed mid-turn; turn end decides on the wake.
    _deferred_async_result_wakes: set[str] = set()

    _session_histories = _session_histories_ref
    _last_server_item_id: dict[str, str] = {}
    # Sessions whose by-path attachment dir was removed by a cleanup that left
    # the cached history alive. The next turn re-materializes the files before
    # the harness reads those ``[Attached: ...]`` lines; a fresh history load
    # resolves per block, so there the flag is simply discarded.
    _attachment_restore_pending: set[str] = set()
    _session_event_queues = _session_event_queues_ref
    app.state.session_event_queues = _session_event_queues
    app.state.session_histories = _session_histories
    app.state.attachment_restore_pending = _attachment_restore_pending
    _session_inboxes = _session_inboxes_ref
    app.state.session_inboxes = _session_inboxes
    _session_async_tasks: dict[str, dict[str, tuple[asyncio.Task[str], asyncio.Event]]] = {}
    _session_background_task_counts: dict[str, int] = {}

    async def _restore_pending_session_attachments(session_id: str) -> None:
        """Re-materialize by-path files after a CLI release or resource cleanup.

        CLI release and resource cleanup keep ``_session_histories``; the next
        turn ensures any missing by-path files referenced by cached
        ``[Attached: ...]`` lines are present before the harness reads the
        history. A purged row has no bytes to restore, so
        its cached lines are replaced in place with the could-not-load marker.
        Calls are idempotent and non-fatal.
        """
        if session_id not in _attachment_restore_pending:
            return
        from omnigent.inner.native_attachments import (
            mark_purged_message_attachments,
            restore_session_attachments,
        )

        purged: dict[str, str] = {}
        if await restore_session_attachments(session_id, server_client, purged=purged):
            _attachment_restore_pending.discard(session_id)
        if purged:
            for item in _session_histories.get(session_id, []):
                if item.get("type") == "message":
                    mark_purged_message_attachments(item, session_id, purged)

    def _session_has_cli_retention_protection(
        session_id: str, *, include_background_tasks: bool = True
    ) -> bool:
        if session_id in _active_turns:
            return True
        if process_manager is not None and process_manager.has_active_turn(session_id):
            return True
        if pending_approvals.has_pending(session_id):
            return True
        if any(
            not task.done() for task, _cancel in _session_async_tasks.get(session_id, {}).values()
        ):
            return True
        if any(not task.done() for task in _session_timers.get(session_id, {}).values()):
            return True
        if include_background_tasks and _session_background_task_counts.get(session_id, 0) > 0:
            return True
        return any(
            entry.status in {"launching", "launch_unconfirmed", "running", "waiting"}
            or (entry.status in _SUBAGENT_TERMINAL_STATUSES and not entry.delivered)
            for entry in list_subagent_work(session_id)
        )

    def _native_pane_shows_live_work(
        terminals: Any, session_id: str, terminal_name: str, *, include_pane_activity: bool = True
    ) -> bool:
        """Whether a native pane shows live agent work the status edge can miss.

        A pane still redrawing output can read ``idle``, so the status edge alone
        misses it. Reads the same in-memory signals the reaper uses, not its
        tmux calls. A permission hook parked on a verdict is a human wait, which
        ``_human_wait_holds`` bounds instead.

        :param terminals: Terminal registry holding the pane instance.
        :param session_id: Session/conversation id, e.g. ``"conv_abc"``.
        :param terminal_name: Native harness terminal name, e.g. ``"claude"``.
        :param include_pane_activity: Whether recent pane input or output counts.
            Viewing a pane (attach, resize, a redraw) produces both, so callers
            asking about agent work rather than pane liveness pass ``False``.
        :returns: ``True`` when a background agent outlives the settled turn,
            or, with *include_pane_activity*, the pane shows recent input or
            output.
        """
        from omnigent.terminals.pane_reaper import PANE_OUTPUT_BUSY_WINDOW_S

        if resource_registry.session_has_background_agents(session_id):
            return True
        if not include_pane_activity:
            return False
        instance = terminals.get(session_id, terminal_name, "main")
        if instance is None:
            return False
        if instance.client_interaction_within(PANE_OUTPUT_BUSY_WINDOW_S):
            return True
        return instance.screen_changed_within(PANE_OUTPUT_BUSY_WINDOW_S) is True

    # Sessions whose Claude pane reports a background shell still running after
    # its turn ended. Real work: it keeps the runner and its sandbox up, but only
    # while that session's native pane exists, which the pane reaper bounds, so a
    # lost "stopped" edge cannot pin either.
    _sessions_with_background_shell: set[str] = set()
    # When a background shell became the only work sparing each native pane.
    _background_shell_pane_hold_since: dict[str, float] = {}
    app.state.background_shell_pane_hold_since = _background_shell_pane_hold_since

    _human_wait_hold_s = _resolve_human_wait_hold_s()
    # Dialog each native turn is parked on: its latest ``running`` edge's
    # ``blocked_on`` and a serial, so every dialog is its own wait episode.
    _native_dialog_waits: dict[str, tuple[str, int]] = {}
    _dialog_serials = itertools.count(1)
    # Start and logged expiry of each human-wait episode (see ``_human_wait_holds``).
    _human_wait_since: dict[tuple[str, object], float] = {}
    _human_wait_expired: set[tuple[str, object]] = set()
    # Input-only reports per session not yet handed to the stream of a server that
    # accepts them. They hold the idle watchdog, as their messages did.
    _undelivered_input_reports: dict[str, list[_JsonObject]] = {}

    def _wake_input_report_delivery() -> None:
        """Make each open session stream deliver its held input-only reports."""
        for session_id in list(_undelivered_input_reports):
            queue = _session_event_queues.get(session_id)
            if queue is not None:
                queue.put_nowait(_INPUT_REPORTS_READY)

    def _record_native_pane_status(
        session_id: str, status: str, blocked_on: object = None, *, inferred: object = False
    ) -> None:
        """Record a native session's status edge, ending a dialog wait it leaves.

        A reason inferred from the pane, such as a hidden input box, does not show
        that the turn stopped, so an inferred ``running`` edge leaves the dialog
        record as it was.
        """
        _native_pane_status[session_id] = status
        if inferred is True and status == "running":
            return
        reason = (
            blocked_on
            if status == "running" and isinstance(blocked_on, str) and blocked_on
            else None
        )
        current = _native_dialog_waits.get(session_id)
        if (current[0] if current is not None else None) == reason:
            return
        _forget_dialog_wait(session_id)
        if reason is not None:
            _native_dialog_waits[session_id] = (reason, next(_dialog_serials))

    def _forget_native_pane_status(session_id: str) -> None:
        """Drop a native session's status record and any dialog wait."""
        _native_pane_status.pop(session_id, None)
        _forget_dialog_wait(session_id)

    def _forget_dialog_wait(session_id: str) -> None:
        dialog = _native_dialog_waits.pop(session_id, None)
        if dialog is None:
            return
        _human_wait_since.pop((session_id, dialog), None)
        _human_wait_expired.discard((session_id, dialog))

    def _expire_prompt_wait(session_id: str, waiter: asyncio.Task[None], waited_s: float) -> None:
        """Stop waiting on an unanswered prompt; report each queued message as not sent.

        The runner accepted these messages (``202 buffered``) but holds them only in
        memory, so letting it idle out would lose them silently. Each one becomes an
        input-only undelivered ``response.failed`` (see
        :func:`_prompt_wait_expired_failure`), which the server records with the
        message, so the person sees it was not sent and can send it again. The
        reports stay with the runner, holding the watchdog, until a session
        stream of a server that accepts them takes them.
        """
        if _claude_prompt_waiters.get(session_id) is not waiter or session_id in _active_turns:
            return
        queued = list(_session_message_buffers.get(session_id, ()))
        _cancel_claude_prompt_waiter(session_id)
        _logger.info(
            "session %s has waited on a human for %.0fs; reporting %d queued message(s) "
            "as not delivered",
            session_id,
            waited_s,
            len(queued),
            extra={"session_id": session_id},
        )
        if queued:
            reports = [
                _prompt_wait_expired_failure(body)
                for body in queued
                if body.get("runtime_notice") is not True
            ]
            if reports:
                _undelivered_input_reports.setdefault(session_id, []).extend(reports)
                _wake_input_report_delivery()

    def _human_wait_holds(session_ids: set[str], approval_waits: dict[str, list[str]]) -> bool:
        """Whether a session parked on a human still holds the idle watchdog open.

        A native dialog nobody answers is not agent work: a turn parked on it, a
        permission hook parked on its verdict, or a queued-message prompt
        waiter behind it. Each such wait holds the runner for at most
        ``_human_wait_hold_s`` from the first check on the event loop that sees
        it; ``0`` keeps the old unbounded hold. A wait ends where its state
        changes, not on a later check, since nothing checks while a turn runs:
        the next status edge ends a dialog, and a dialog serial, waiter task or
        hook marker identifies each wait, so a new one starts fresh. Checks from
        another thread (the parent-death killer) only read this bookkeeping. An
        expired prompt waiter holds until the loop has reported its queued
        messages as not delivered, and indefinitely if the server cannot take
        those reports (no ``accepts_input_only_failures``).

        :param session_ids: Sessions the runner currently tracks.
        :param approval_waits: Fresh permission-hook marker names per session.
        :returns: ``True`` while any human wait is inside its hold.
        """
        episodes: set[tuple[str, object]] = set(_claude_prompt_waiters.items())
        for session_id in session_ids:
            dialog = _native_dialog_waits.get(session_id)
            if dialog is not None and is_native_harness(_session_harness_name(session_id)):
                episodes.add((session_id, dialog))
        episodes.update(
            (session_id, marker)
            for session_id, markers in approval_waits.items()
            for marker in markers
        )
        on_loop = _on_event_loop()
        if on_loop:
            for episode in _human_wait_since.keys() - episodes:
                del _human_wait_since[episode]
            _human_wait_expired.intersection_update(episodes)
        now = time.monotonic()
        held = False
        for episode in episodes:
            since = _human_wait_since.get(episode)
            if since is None:
                if on_loop:
                    _human_wait_since[episode] = now
                held = True
                continue
            waited_s = now - since
            if _human_wait_hold_s <= 0 or waited_s < _human_wait_hold_s:
                held = True
                continue
            session_id, identity = episode
            if isinstance(identity, asyncio.Task):
                held = True
                if not _server_accepts_input_only_failures:
                    # An older server would end the parked turn on these reports and
                    # could not recover their content: keep the messages queued.
                    continue
                with contextlib.suppress(RuntimeError):
                    identity.get_loop().call_soon_threadsafe(
                        _expire_prompt_wait, session_id, identity, waited_s
                    )
            elif on_loop and episode not in _human_wait_expired:
                _human_wait_expired.add(episode)
                _logger.info(
                    "session %s has waited on a human for %.0fs; no longer holding the "
                    "runner open",
                    session_id,
                    waited_s,
                    extra={"session_id": session_id},
                )
        return held

    def _has_active_work(*, include_pane_activity: bool = True) -> bool:
        pane_reaper = getattr(app.state, "native_pane_reaper", None)
        if include_pane_activity and pane_reaper is not None and pane_reaper.has_managed_panes():
            return True
        if (
            include_pane_activity
            and process_manager is not None
            and process_manager.has_retention_managed_sessions()
        ):
            return True
        if _active_turns:
            return True
        if _undelivered_input_reports:
            return True
        if _has_live_async_tasks(_session_async_tasks):
            return True
        for timers in _session_timers.values():
            for timer_task in timers.values():
                if not timer_task.done():
                    return True
        if pending_approvals.has_any_pending():
            return True
        session_ids = set(_session_start_cache) | set(_session_agent_ids)
        # Permission hooks parked on a verdict, per native pane's session.
        approval_waits: dict[str, list[str]] = {}
        # Terminal ensure can start native work before any harness or web turn.
        # Read current resources so deleting a terminal also retires this pin.
        terminals = resource_registry.terminal_registry
        if terminals is not None:
            from omnigent.harnesses.claude_native.bridge import fresh_approval_wait_markers

            for session_id, name, _ in terminals.native_panes():
                if not is_native_harness(
                    resource_registry.terminal_resource_role(
                        session_id, terminal_resource_id(name, "main")
                    )
                ):
                    continue
                session_ids.add(session_id)
                if session_id in _sessions_with_background_shell:
                    return True
                if _native_pane_shows_live_work(
                    terminals, session_id, name, include_pane_activity=include_pane_activity
                ):
                    return True
                if markers := fresh_approval_wait_markers(session_id):
                    approval_waits[session_id] = markers
        if process_manager is not None and any(
            process_manager.has_active_turn(session_id) for session_id in session_ids
        ):
            return True
        # A turn parked on a permission hook waits on a human, not on agent work.
        if any(
            session_id not in approval_waits and _native_turn_in_flight(session_id)
            for session_id in session_ids
        ):
            return True
        return _human_wait_holds(session_ids, approval_waits)

    def _native_turn_in_flight(session_id: str) -> bool:
        """Whether a native terminal still reports this session's turn as in flight.

        Native delivery returns once the prompt is typed, so the terminal's own
        status edges decide when the turn settles. SDK turns are already covered
        by ``_active_turns`` and need not publish a closing edge.
        """
        if _native_pane_status.get(session_id) not in _IN_FLIGHT_SESSION_STATUSES:
            return False
        if session_id in _native_dialog_waits:
            return False
        return is_native_harness(_session_harness_name(session_id))

    app.state.has_active_work = _has_active_work
    # Agent work only, for keeping a managed sandbox awake: a native pane's recent
    # input or output also comes from someone just viewing it. A prompt typed into
    # the pane still counts once the harness reports its turn in flight.
    app.state.has_sandbox_work = lambda: _has_active_work(include_pane_activity=False)

    def _drain_session_streams() -> None:
        for queue in list(_session_event_queues.values()):
            queue.put_nowait(None)

    app.state.drain_session_streams = _drain_session_streams

    # Monotonic time of the newest published agent-work event, so a turn that
    # starts and ends between two busy checks still counts. ``session.*`` events
    # (status edges, plain-shell output, resource changes) are notifications, and
    # a tunnel reconnect republishes every status, so they are left out.
    _last_event_published_at: list[float | None] = [None]
    app.state.last_event_published_at = lambda: _last_event_published_at[0]
    pending_work_reports = (
        PendingWorkReporter(server_client.post, auth_token) if auth_token else None
    )

    def _publish_event(session_id: str, event: Mapping[str, object]) -> None:
        event_body = cast(_JsonObject, event)
        if event_body.get("type") == "session.pending_harness_work":
            if pending_work_reports is not None:
                count = event_body.get("async_calls")
                if isinstance(count, int):
                    pending_work_reports.observe(session_id, count)
                else:
                    pending_work_reports.forget(session_id)
            return
        if (
            event_body.get("type") == "session.permission_mode"
            and event_body.get("harness") == "acp"
        ):
            if _session_acp_mode_selection.get(session_id) != event_body.get("selection_id"):
                return
            actual_mode = event_body.get("permission_mode")
            if isinstance(actual_mode, str):
                _session_acp_mode[session_id] = actual_mode
        elif event_body.get("type") == "session.acp_session_id":
            acp_sid = event_body.get("acp_session_id")
            if isinstance(acp_sid, str) and acp_sid.strip():
                _session_acp_session_id[session_id] = acp_sid.strip()
        if not str(event_body.get("type", "")).startswith("session."):
            _last_event_published_at[0] = time.monotonic()
        queue = _session_event_queues.get(session_id)
        if queue is None:
            queue = asyncio.Queue()
            _session_event_queues[session_id] = queue
        queue.put_nowait(event_body)
        if event_body.get("type") == "session.status":
            _status_value = event_body.get("status")
            if isinstance(_status_value, str):
                _record_native_pane_status(
                    session_id,
                    _status_value,
                    event_body.get("blocked_on"),
                    inferred=event_body.get("inferred"),
                )
        _fan_out_child_delta_to_parent(session_id, event_body)

    def _child_preview_from_status(
        session_id: str,
        *,
        latest_assistant_text: str | None = None,
        allow_history_preview_fallback: bool = True,
    ) -> str | None:
        if latest_assistant_text is not None:
            reply_source = latest_assistant_text
        elif allow_history_preview_fallback:
            reply_source = _extract_last_assistant_text(session_id)
        else:
            return None
        reply = reply_source.strip()
        if not reply:
            return None
        return _truncate_child_preview(reply)

    def _child_status_body(
        session_id: str,
        meta: _ChildParentMeta,
        status: str | None,
        *,
        error: dict[str, str] | None = None,
        include_error: bool = False,
    ) -> _JsonObject:
        busy = status in ("running", "waiting")
        child: _JsonObject = {
            "id": session_id,
            "title": meta.title,
            "tool": meta.tool,
            "session_name": meta.session_name,
            "busy": busy,
            "current_task_status": _session_status_to_task_status(status),
        }
        if include_error:
            child["last_task_error"] = error
        return child

    def _child_error_from_status_event(
        status: str | None,
        event: _JsonObject,
    ) -> dict[str, str] | None:
        if status != "failed":
            return None
        raw_error = event.get("error")
        if not isinstance(raw_error, dict):
            return None
        raw_code = raw_error.get("code")
        raw_message = raw_error.get("message")
        if not isinstance(raw_code, str) or not isinstance(raw_message, str):
            return None
        if not raw_code or not raw_message:
            return None
        return {"code": raw_code, "message": raw_message}

    def _build_child_status_update(
        session_id: str,
        meta: _ChildParentMeta,
        status: str | None,
        *,
        error: dict[str, str] | None = None,
        latest_assistant_text: str | None = None,
        allow_history_preview_fallback: bool = True,
    ) -> _JsonObject | None:
        if status in ("running", "waiting"):
            mark_subagent_work_started(session_id)
        # A trailing pane-idle edge must not turn a failed or aborted task
        # into success. A new running/waiting edge clears the terminal outcome.
        if status == "idle" and meta.last_task_status in ("failed", "cancelled"):
            return None
        busy = status in ("running", "waiting")
        task_status = _session_status_to_task_status(status)
        error_signature = (error["code"], error["message"]) if error is not None else None
        include_error = status in ("running", "waiting") or error is not None
        if (
            meta.last_busy == busy
            and meta.last_task_status == task_status
            and meta.last_error == error_signature
        ):
            return None
        meta.last_busy = busy
        meta.last_task_status = task_status
        meta.last_error = error_signature
        child = _child_status_body(
            session_id,
            meta,
            status,
            error=error,
            include_error=include_error,
        )
        if not busy:
            preview = _child_preview_from_status(
                session_id,
                latest_assistant_text=latest_assistant_text,
                allow_history_preview_fallback=allow_history_preview_fallback,
            )
            if preview is not None:
                child["last_message_preview"] = preview
        return {
            "type": "session.child_session.updated",
            "conversation_id": meta.parent_id,
            "child_session_id": session_id,
            "child": child,
        }

    def _fan_out_child_delta_to_parent(
        session_id: str,
        event: _JsonObject,
        *,
        latest_assistant_text: str | None = None,
        allow_history_preview_fallback: bool = True,
    ) -> None:
        meta = _child_session_parents.get(session_id)
        if meta is None:
            return
        evt_type = event.get("type")
        if evt_type == "session.status":
            raw_status = event.get("status")
            status = raw_status if isinstance(raw_status, str) else None
            child_update = _build_child_status_update(
                session_id,
                meta,
                status,
                error=_child_error_from_status_event(status, event),
                latest_assistant_text=latest_assistant_text,
                allow_history_preview_fallback=allow_history_preview_fallback,
            )
            if child_update is not None:
                _publish_event(meta.parent_id, child_update)

    if resource_registry is None:
        resource_registry = SessionResourceRegistry(
            terminal_registry=terminal_registry,
            runner_workspace=runner_workspace,
            per_session_workspace=per_session_workspace,
        )
    app.state.session_resource_registry = resource_registry

    def _publish_terminal_activity(session_id: str, terminal_id: str) -> None:
        if process_manager is not None:
            process_manager.note_activity(session_id)
        _publish_event(
            session_id,
            {
                "type": "session.terminal.activity",
                "session_id": session_id,
                "terminal_id": terminal_id,
            },
        )

    resource_registry.set_terminal_activity_publisher(_publish_terminal_activity)

    def _publish_session_status(
        session_id: str,
        status: str,
        blocked_on: str | None = None,
        background_task_count: int | None = None,
        background_tasks: list[dict[str, object]] | None = None,
        *,
        failure_detail: str | None = None,
        inferred: bool = False,
        replayed: bool = False,
    ) -> None:
        hold_until = _keep_warm_status_hold.get(session_id)
        if hold_until is not None:
            if time.monotonic() < hold_until:
                if status in ("running", "waiting") and blocked_on == "dialog open":
                    # The ping's own overlay edge: held so _native_pane_status
                    # keeps its pre-ping value and no fake turn reaches the server.
                    _logger.debug(
                        "keep-warm: holding the ping's own dialog-open edge",
                        extra={"session_id": session_id},
                    )
                    return
            else:
                _keep_warm_status_hold.pop(session_id, None)
        pane_reaper = getattr(app.state, "native_pane_reaper", None)
        if pane_reaper is not None and not replayed:
            pane_reaper.note_activity(session_id)
        background_agents: list[dict[str, object]] = []
        wire_status = status
        if status == "waiting":
            # Claude's background-agent hold. A server that may predate
            # ``waiting`` gets ``idle``: the turn ended, and ``running`` would
            # hold every follow-up behind Steer. An unknown version is treated
            # the same way, since a pre-0.3.0 server 500s its session reads on
            # ``waiting``. Current servers always name their version in the
            # session-init envelope, so only a legacy server whose probe failed
            # lands here.
            if _server_version is None or not _version_supports_waiting_status(_server_version):
                wire_status = "idle"
            else:
                background_agents = resource_registry.session_background_agents(session_id)
        event: dict[str, object] = {"type": "session.status", "status": wire_status}
        if background_agents:
            event["background_agents"] = background_agents
        if status == "failed":
            # A lost terminal hook may still leave a cause in the program-status report.
            event["error"] = {
                "code": "native_failure_detail_unavailable",
                "message": (
                    "The native agent reported an error, but its failure details did not "
                    "arrive. Open the terminal to inspect the error before retrying."
                ),
            }
            if failure_detail:
                from omnigent.harnesses.claude_native.bridge import program_status_turn_error
                from omnigent.harnesses.claude_native.failure_telemetry import (
                    claude_failure_context,
                )

                raw_context: dict[str, object] = {
                    **claude_failure_context({}, error_text=failure_detail),
                    "failure_source": "claude_program_status",
                    "detail_source": "program_status_error",
                }
                # An API error envelope decodes to its cause; the raw report is only the fallback.
                raw_context.setdefault("native_error_message", failure_detail)
                context = normalize_failure_context(raw_context)
                detail = context.get("native_error_message")
                if isinstance(detail, str):
                    code, message = program_status_turn_error(detail)
                    event["error"] = {"code": code, "message": message}
                    event["failure_context"] = context
        if blocked_on is not None:
            event["blocked_on"] = blocked_on
        if background_task_count is not None:
            event["background_task_count"] = background_task_count
            _session_background_task_counts[session_id] = background_task_count
        if background_tasks is not None:
            event["background_tasks"] = background_tasks
        if inferred:
            event["inferred"] = True
        _publish_event(session_id, event)
        if wire_status != status:
            # Only the server's copy is downgraded: the agent still works in
            # this pane, so the runner keeps counting the session as busy.
            _record_native_pane_status(session_id, status, blocked_on, inferred=inferred)
        if status in ("idle", "failed"):
            _awaiting_native_turn_idle.discard(session_id)
            _maybe_drain_queued_native_turn(session_id)

    resource_registry.set_session_status_publisher(
        _publish_session_status,
        accepts_inferred_status=lambda: _server_accepts_inferred_status,
    )
    resource_registry.set_session_failure_publisher(
        lambda session_id, detail: _publish_session_status(
            session_id, "failed", failure_detail=detail
        )
    )

    # A session event over HTTP, so a server that predates the flag answers
    # "Unknown event type" instead of relaying it into its public stream.
    background_reports = BackgroundWorkReporter(
        lambda *args, **kwargs: server_client.post(*args, **kwargs)
    )

    def _publish_session_background(session_id: str, running: bool) -> None:
        if running:
            _sessions_with_background_shell.add(session_id)
        else:
            _sessions_with_background_shell.discard(session_id)
            _background_shell_pane_hold_since.pop(session_id, None)
        background_reports.report(session_id, running)

    resource_registry.set_session_background_publisher(_publish_session_background)
    resource_registry.set_native_terminal_transfer_listener("claude", _rekey_auto_forwarder_task)
    resource_registry.set_native_terminal_transfer_listener(
        "codex",
        _native_runtime._rekey_codex_forwarder,
        prepare=_native_runtime._prepare_codex_forwarder_transfer,
    )

    def _format_terminal_command_for_failure(event: TerminalExitEvent) -> str:
        if event.command is None:
            return "unknown"
        if event.args_count is None or event.args_count == 0:
            return event.command
        noun = "arg" if event.args_count == 1 else "args"
        return (
            f"{event.command} ({event.args_count} {noun}; "
            "argv omitted because terminal args may contain secrets)"
        )

    def _format_required_terminal_exit_output(
        event: TerminalExitEvent, diagnosis: FailureDiagnosis | None
    ) -> str:
        command = _format_terminal_command_for_failure(event)
        cwd = event.cwd or "unknown"
        parts: list[str] = []
        if diagnosis is not None:
            # Lead with the human interpretation so the failure reads clearly
            # even before the raw diagnostics block.
            parts.extend([diagnosis.title, "", diagnosis.cause])
            if diagnosis.remediation:
                parts.extend(["", f"Try this: {diagnosis.remediation}"])
        else:
            parts.append(
                "Required terminal exited unexpectedly; the session runtime is no longer "
                "available."
            )
        exited_with = (
            f" (exited with status {event.exit_status})" if event.exit_status is not None else ""
        )
        parts.extend(
            [
                "",
                "Terminal diagnostics:",
                f"terminal: {event.terminal_name}:{event.session_key}",
                f"command: {command}{exited_with}",
                f"cwd: {cwd}",
            ]
        )
        if event.last_output:
            parts.extend(["", "Last captured terminal output:", event.last_output])
        else:
            parts.extend(
                [
                    "",
                    "Last captured terminal output: unavailable. The process exited before "
                    "Omnigent captured a pane snapshot.",
                ]
            )
        return "\n".join(parts)

    def _build_delivery_timeout_error(event: TerminalExitEvent) -> dict[str, Any]:
        """Build the failure for a pane the delivery timeout closed.

        Stands in for the turn's own readiness error when releasing the harness
        severs its stream first. The executor reports that error as a
        ``RuntimeError`` with ``undelivered`` set, since nothing reached the
        pane; the same shape keeps both readings of one failure together and
        lets the server keep the queued message.

        :param event: The exit of the pane Omnigent closed.
        """
        terminal = _TERMINAL_DISPLAY_NAMES.get(event.terminal_name, event.terminal_name)
        message = (
            f"{terminal} terminal did not become ready before the message delivery timed "
            "out, so Omnigent closed it and the message was not delivered. Relaunch the "
            "terminal to continue this conversation."
        )
        if event.last_output:
            message = f"{message}\n\nLast captured terminal output:\n{event.last_output}"
        return {"code": "RuntimeError", "message": message, "undelivered": True}

    def _build_required_terminal_error(
        event: TerminalExitEvent, diagnosis: FailureDiagnosis | None
    ) -> dict[str, Any]:
        """Build the structured ``session.status`` error for a required-terminal exit.

        Always carries ``code`` + a fully-composed ``message`` (back-compat: the
        REPL and older clients render it verbatim). When the failure is
        recognized, also carries ``title`` / ``cause`` / ``remediation`` so the
        web UI can render a friendly card instead of the raw enum + blob.

        :param event: The required terminal's exit event.
        :param diagnosis: The exit's :func:`classify_terminal_failure` result.
        """
        message = _format_required_terminal_exit_output(event, diagnosis)
        error: dict[str, Any] = {"code": "required_terminal_exited", "message": message}
        if diagnosis is not None:
            error["title"] = diagnosis.title
            error["cause"] = diagnosis.cause
            if diagnosis.remediation:
                error["remediation"] = diagnosis.remediation
        return error

    def _live_terminal_pane_snapshot(conv_id: str) -> str | None:
        """Return the first captured pane text among the conversation's terminals.

        Serves failures that strike while terminals are still alive (e.g. a
        harness stream drop): the required-terminal *exit* diagnostics never
        fire, yet what is on the pane right now is often the most actionable
        context available (a CLI parked at a trust prompt, an auth error, ...).
        """
        registry = resource_registry.terminal_registry if resource_registry else None
        if registry is None:
            return None
        for entry in registry.list_for_conversation(conv_id):
            if entry.instance.elevated:
                continue
            try:
                pane = trim_terminal_output(entry.instance.last_pane_text())
            except Exception:
                _logger.exception(
                    "Failed to read terminal pane diagnostics for %s",
                    conv_id,
                    extra={"session_id": conv_id},
                )
                continue
            if pane:
                return pane
        return None

    def _harness_stream_failure_message(conv_id: str, exc: BaseException) -> str:
        """Compose the user-facing message for a harness stream failure.

        Leads with the real transport cause (which otherwise reaches only the
        runner log) and attaches the live pane snapshot as a ``Last captured
        terminal output:`` block, which the web UI renders as diagnostics.
        """
        # httpx raises several transport errors with no message at all
        # (``ReadError()``), which left the whole diagnostic as the bare
        # sentence. Fall back to the exception type so the message always names
        # which transport failure ended the stream.
        cause = str(exc).strip() or type(exc).__name__
        message = f"Harness stream connection error: {cause}"
        pane = _live_terminal_pane_snapshot(conv_id)
        if pane:
            message = f"{message}\n\nLast captured terminal output:\n{pane}"
        return message

    def _terminal_exit_still_owns_session(
        event: TerminalExitEvent, turn_epoch: int | None
    ) -> bool:
        registry = resource_registry.terminal_registry
        current = (
            registry.get(event.session_id, event.terminal_name, event.session_key)
            if registry is not None
            else None
        )
        return _turn_bind_epoch.get(event.session_id) == turn_epoch and (
            current is None or current.diagnostic_id == event.terminal_instance_id
        )

    def _release_required_terminal_session(
        event: TerminalExitEvent, *, grace_s: float = _TERMINAL_EXIT_RELEASE_GRACE_S
    ) -> None:
        if process_manager is None:
            return
        session_id = event.session_id
        expected_client = process_manager.registered_client(session_id)
        turn_epoch = _turn_bind_epoch.get(session_id)

        def _still_owns_session() -> bool:
            return _terminal_exit_still_owns_session(event, turn_epoch)

        async def _release() -> None:
            # Let a live turn stream converge first (bounded): the harness's own
            # failure event may already be on the wire, and releasing now would
            # sever the stream carrying it.
            deadline = time.monotonic() + grace_s
            while session_id in _live_response_id and time.monotonic() < deadline:
                if not _still_owns_session():
                    return
                await asyncio.sleep(0.05)
            if not _still_owns_session():
                return
            try:
                await process_manager.release(
                    session_id,
                    expected_client=expected_client,
                    can_release=_still_owns_session,
                )
            except Exception:
                _logger.exception(
                    "Failed to release harness subprocess after required terminal exit: "
                    "session=%s",
                    session_id,
                    extra={"session_id": session_id},
                )

        task = asyncio.create_task(
            _release(),
            name=f"required-terminal-release:{session_id}",
        )
        task.add_done_callback(_background_tasks.discard)
        _background_tasks.add(task)

    def _publish_terminal_exit(event: TerminalExitEvent) -> None:
        _publish_event(
            event.session_id,
            {
                "type": "session.resource.deleted",
                "resource_id": event.terminal_id,
                "resource_type": "terminal",
                "instance_id": event.terminal_instance_id,
                "session_id": event.session_id,
            },
        )
        # Auxiliary terminals do not own the session control plane. In
        # particular, losing Codex's streamable TUI must not cancel an active
        # app-server turn; the native-terminal ensure path can recreate it.
        if event.lifecycle != TerminalLifecycle.REQUIRED:
            return

        # Omnigent killed this pane after a delivery timeout. The turn's own
        # error is the failure; a terminal-exit failure would be a second one.
        if event.expected_close:
            _logger.info(
                "required terminal %s closed by its turn's delivery timeout; "
                "the turn reports that error: session=%s",
                event.terminal_name,
                event.session_id,
                extra={"session_id": event.session_id},
            )
            # Should the release still sever the stream before that error lands,
            # the drop reports this closed pane and its output, not the transport.
            _required_terminal_exit_errors[event.session_id] = _build_delivery_timeout_error(event)
            _release_required_terminal_session(event, grace_s=_EXPECTED_CLOSE_RELEASE_GRACE_S)
            return

        # A required terminal exit ends the session. Tear down any registered
        # Codex app-server alongside it; this is a no-op for other harnesses.
        exit_turn_epoch = _turn_bind_epoch.get(event.session_id)
        exited_app_server = _native_runtime._AUTO_CODEX_APP_SERVERS.get(event.session_id)

        async def _teardown_after_exit() -> None:
            if (
                _terminal_exit_still_owns_session(event, exit_turn_epoch)
                and _native_runtime._AUTO_CODEX_APP_SERVERS.get(event.session_id)
                is exited_app_server
            ):
                await _native_runtime.teardown_codex_native_app_server(event.session_id)

        _teardown_task = asyncio.create_task(_teardown_after_exit())
        _teardown_task.add_done_callback(_background_tasks.discard)
        _background_tasks.add(_teardown_task)

        # A dead required terminal cannot still be working a turn.
        _forget_native_pane_status(event.session_id)

        # A claude /exit or /quit prints this banner and exits 0. Printing it
        # can flip the idle memo back to "running" before pane death, so treat
        # a banner exit as a clean stop rather than a failure.
        if (event.terminal_name in ("qwen", "antigravity") and event.session_key == "main") or (
            event.exit_status == 0
            and event.terminal_name == "claude"
            and event.last_output is not None
            and _CLAUDE_VOLUNTARY_EXIT_MARKER in event.last_output
        ):
            # Releasing the harness can sever this response's stream after its clean exit.
            _required_terminal_exit_errors.pop(event.session_id, None)
            _clean_terminal_exit_responses[event.session_id] = _live_response_id.get(
                event.session_id
            )
            _publish_event(event.session_id, {"type": "session.status", "status": "idle"})
            _release_required_terminal_session(event)
            return

        # The finished turn's background agent died with the pane. Nothing else
        # ends the server's ``waiting`` (or clears its agent list), so settle it
        # here; a replacement pane owns the session's status instead.
        if event.session_was_waiting:
            _required_terminal_exit_errors.pop(event.session_id, None)
            if _terminal_exit_still_owns_session(event, exit_turn_epoch):
                _clean_terminal_exit_responses[event.session_id] = _live_response_id.get(
                    event.session_id
                )
                _publish_event(event.session_id, {"type": "session.status", "status": "idle"})
            _release_required_terminal_session(event)
            return

        # Record the exit before release severs its stream, preserving the cause.
        diagnosis = classify_terminal_failure(
            command=event.command,
            exit_status=event.exit_status,
            output=event.last_output,
        )
        if diagnosis is None and event.closed_outside_omnigent:
            diagnosis = TERMINAL_CLOSED_OUTSIDE_OMNIGENT
        error = _build_required_terminal_error(event, diagnosis)
        _required_terminal_exit_errors[event.session_id] = error

        if event.session_was_idle:
            _release_required_terminal_session(event)
            return

        if _shutting_down.is_set():
            # tmux died with this runner's process group on a stop signal, not
            # a crash; the server settles the turn from the dropped tunnel.
            _logger.info(
                "required terminal %s exited for %s while the runner is shutting down; "
                "not failing the turn",
                event.terminal_name,
                event.session_id,
                extra={"session_id": event.session_id},
            )
            _release_required_terminal_session(event)
            return

        exit_log = debug_event("required_terminal_exited", session_id=event.session_id)
        exit_log["attributes"] = {
            **{
                key: value
                for key, value in event.lifecycle_context.items()
                if key not in {"event_name", "session_id", "turn_id", "user_id"}
            },
            "terminal_id": event.terminal_id,
            "terminal_instance_id": event.terminal_instance_id,
            "terminal_name": event.terminal_name,
            "terminal_exit_status": event.exit_status,
            "runner_shutting_down": _shutting_down.is_set(),
            "error_code": error["code"],
            # An unrecognized exit is the harness CLI dying under the runner.
            "error_category": (diagnosis.category if diagnosis else ErrorCategory.RUNNER).value,
            "error_impact": ErrorImpact.BLOCKING.value,
        }
        _logger.error(
            "required terminal %s exited; failing turn for %s: %s",
            event.terminal_name,
            event.session_id,
            error.get("message"),
            extra=exit_log,
        )
        _publish_event(
            event.session_id,
            {
                "type": "session.status",
                "status": "failed",
                "error": error,
            },
        )
        # The turn is over (its terminal exited), so drop any interrupt still
        # pending for it — otherwise its stale grace timer, or a reused child's
        # next idle consuming that pending record, could mis-settle a later
        # dispatch on this session.
        _native_interrupt_runner.clear_pending_interrupt(event.session_id)
        _mark_subagent_terminal_and_wake(
            event.session_id,
            status="failed",
            output=error["message"],
        )
        _release_required_terminal_session(event)

    resource_registry.set_terminal_exit_publisher(_publish_terminal_exit)

    from omnigent.runtime.filesystem_registry import (
        FilesystemRegistry,
        create_filesystem_registry,
        detect_git_root,
    )

    if runner_workspace is not None:
        filesystem_registry = create_filesystem_registry(watch_path=runner_workspace)
        filesystem_registry.start()
    else:
        filesystem_registry = None
    app.state.filesystem_registry = filesystem_registry

    _session_fs_registries: dict[str, FilesystemRegistry] = {}
    # Roots whose search registry stays warm; bounded so distinct generated
    # workspaces cannot accumulate for the runner's lifetime.
    _search_fs_registries: OrderedDict[str, FilesystemRegistry] = OrderedDict()
    _search_registry_cache_size = 8

    def _search_registry_for_root(root: Path) -> FilesystemRegistry:
        """Registry rooted at *root*, the tree a search actually walks.

        The session registry watches the session's stored workspace (or the
        runner's), which is not necessarily the environment root the search
        walks — runner-managed sessions get a generated per-session workspace
        no other registry covers. The repository root is re-detected on every
        call, so a repository created or removed mid-session — including one
        nested at the workspace root inside an outer repository — is read on
        the next search. The registry is never started: startup
        runs ``git update-index`` inside the repository, and a repository at a
        generated workspace root may be the agent's own. Search needs only
        the anchored index read.

        :param root: Absolute directory the search walks.
        :returns: A registry whose workspace root is *root*.
        """
        key = str(root)
        registry = _search_fs_registries.get(key)
        if registry is None or registry.git_root != detect_git_root(root):
            registry = create_filesystem_registry(watch_path=root)
            _search_fs_registries[key] = registry
            while len(_search_fs_registries) > _search_registry_cache_size:
                _search_fs_registries.popitem(last=False)
        _search_fs_registries.move_to_end(key)
        return registry

    async def _session_snapshot(session_id: str) -> _SessionSnapshot:
        cached = _session_snapshot_cache.get(session_id)
        if cached is not None:
            return cached
        lock = _session_snapshot_locks.setdefault(session_id, asyncio.Lock())
        generation = _session_cache_generation(session_id)
        async with lock:
            cached = _session_snapshot_cache.get(session_id)
            if cached is not None:
                return cached
            status_code: int | None = None
            created_at: float | None = None
            workspace: str | None = None
            worktree: str | None = None
            agent_id: str | None = None
            sub_agent_name: str | None = None
            parent_session_id: str | None = None
            agent_name: str | None = None
            wrapper_label: str | None = None
            labels: dict[str, object] | None = None
            host_id: str | None = None
            harness: str | None = None
            try:
                resp = await server_client.get(
                    f"/v1/sessions/{session_id}", params=_SESSION_METADATA_PARAMS
                )
                status_code = resp.status_code
                if resp.status_code == 200:
                    body = resp.json()
                    raw_created = body.get("created_at")
                    if raw_created is not None:
                        created_at = float(raw_created)
                    workspace = body.get("workspace")
                    raw_worktree = body.get("worktree")
                    if isinstance(raw_worktree, str) and raw_worktree:
                        worktree = raw_worktree
                    raw_agent_id = body.get("agent_id")
                    if isinstance(raw_agent_id, str) and raw_agent_id:
                        agent_id = raw_agent_id
                    raw_sub_agent = body.get("sub_agent_name")
                    if isinstance(raw_sub_agent, str) and raw_sub_agent:
                        sub_agent_name = raw_sub_agent
                    raw_parent = body.get("parent_session_id")
                    if isinstance(raw_parent, str) and raw_parent:
                        parent_session_id = raw_parent
                    raw_agent_name = body.get("agent_name")
                    if isinstance(raw_agent_name, str) and raw_agent_name:
                        agent_name = raw_agent_name
                    raw_host_id = body.get("host_id")
                    if isinstance(raw_host_id, str) and raw_host_id:
                        host_id = raw_host_id
                    raw_labels = body.get("labels")
                    wrapper_label = wrapper_label_from_labels(raw_labels)
                    if isinstance(raw_labels, Mapping):
                        labels = dict(raw_labels)
                    raw_harness = body.get("harness")
                    if isinstance(raw_harness, str) and raw_harness != "auto":
                        harness = raw_harness
            except Exception:  # noqa: BLE001 — best-effort; created_at falls back to wall time
                pass
            snapshot = _SessionSnapshot(
                ok=status_code == 200,
                status_code=status_code,
                created_at=created_at if created_at is not None else time.time(),
                workspace=workspace,
                agent_id=agent_id,
                sub_agent_name=sub_agent_name,
                parent_session_id=parent_session_id,
                agent_name=agent_name,
                wrapper_label=wrapper_label,
                labels=labels,
                worktree=worktree,
                host_id=host_id,
                harness=harness,
            )
            if snapshot.ok and snapshot.agent_id is not None:
                if _session_cache_generation_is_current(session_id, generation):
                    _session_snapshot_cache[session_id] = snapshot
                    # A REST-learned row answers for sessions whose runner
                    # never saw an init envelope (a replacement binds
                    # without one). An envelope value, written at init,
                    # stays authoritative when both are present.
                    _session_worktree_cache.setdefault(session_id, snapshot.worktree)
            return snapshot

    async def _session_workspace_value(session_id: str) -> str | None:
        if session_id not in _session_workspace_cache:
            generation = _session_cache_generation(session_id)
            snapshot = await _session_snapshot(session_id)
            # A failed fetch carries no workspace. Memoizing its ``None``
            # would pin the session to the global workspace for its lifetime.
            if not snapshot.ok:
                return None
            if _session_cache_generation_is_current(session_id, generation):
                _session_workspace_cache[session_id] = snapshot.workspace
        return _session_workspace_cache.get(session_id)

    async def _session_worktree_value(session_id: str) -> str | None:
        """Return the session's recorded worktree, or ``None`` when unset.

        Filled by the session-init envelope at launch, and by the REST
        snapshot for a session the runner learns about without one — a
        replacement (Claude ``/clear``, a Codex thread switch) binds a new
        session and never replays the envelope. ``None`` sends git readers
        back to the launch directory they use today.
        """
        if session_id not in _session_worktree_cache:
            # The snapshot loader records ``worktree`` when it caches a row;
            # awaiting it here is what lets a REST-learned session answer.
            await _session_snapshot(session_id)
        return _session_worktree_cache.get(session_id)

    async def _read_session_model_override(
        session_id: str,
        *,
        timeout: float | None = None,
    ) -> tuple[bool, str | None]:
        """One-shot uncached read of the persisted ``/model`` override.

        Returns ``(True, override_or_None)`` on HTTP 200 and ``(False, None)``
        when the lookup fails, so callers can distinguish an unset override
        from a transient server error.
        """
        try:
            get_kwargs: dict[str, Any] = {"params": _SESSION_METADATA_PARAMS}
            if timeout is not None:
                get_kwargs["timeout"] = timeout
            resp = await server_client.get(f"/v1/sessions/{session_id}", **get_kwargs)
            if resp.status_code == 200:
                raw = resp.json().get("model_override")
                return True, raw if isinstance(raw, str) and raw else None
            _logger.warning(
                "legacy model_override fallback for %s: session GET returned "
                "HTTP %s; a model-pinned first turn may respawn",
                session_id,
                resp.status_code,
            )
        except Exception:
            _logger.warning(
                "legacy model_override fallback for %s failed; a model-pinned "
                "first turn may respawn",
                session_id,
                exc_info=True,
            )
        return False, None

    async def _fetch_session_model_override(session_id: str) -> str | None:
        """One-shot uncached read of the persisted ``/model`` override.

        Legacy (no-envelope) init only — current servers ship the override in
        the init envelope. Deliberately NOT cached in ``_SessionSnapshot``:
        ``model_override`` is mutable (a ``/model`` switch changes it), so a
        value stored in the long-lived identity cache would go stale and reseed
        the old model on a later re-init, forcing a needless respawn. Each init
        re-reads it fresh.
        """
        _, override = await _read_session_model_override(session_id)
        return override

    async def _session_explicit_workspace(
        session_id: str,
    ) -> Path | UnknownSessionWorkspace | None:
        """
        The session's own server-stored workspace.

        :returns: The workspace, ``None`` when the session has none, or
            ``UNKNOWN_SESSION_WORKSPACE`` when its metadata could not be read.
        """
        from omnigent.runner.tool_dispatch import UNKNOWN_SESSION_WORKSPACE

        workspace = await _session_workspace_value(session_id)
        if workspace and workspace.strip():
            return Path(workspace.strip()).expanduser().resolve()
        # A successful read is cached, even an empty one; an uncached session's
        # metadata was unreadable (or superseded mid-read), so its boundary is unknown.
        if session_id not in _session_workspace_cache:
            return UNKNOWN_SESSION_WORKSPACE
        return None

    async def _session_runtime_cwd(session_id: str) -> Path | None:
        explicit = await _session_explicit_workspace(session_id)
        if isinstance(explicit, Path):
            return explicit
        return runner_workspace.resolve() if runner_workspace is not None else None

    async def _session_skill_registry(session_id: str, entry: object) -> list[SkillSpec] | None:
        """The session's skill registry, or ``None`` to keep load_skill's own discovery."""
        from omnigent.runner.tool_dispatch import session_skill_registry

        spec = _unwrap_resolved_spec(entry)
        if not isinstance(spec, AgentSpec):
            return None
        try:
            return await asyncio.to_thread(
                session_skill_registry,
                spec,
                # Without a routed override the registry falls back to this spec's harness.
                _session_harness_overrides.get(session_id),
                await _session_runtime_cwd(session_id),
                _resolved_spec_workdir(entry),
                workflows_enabled=await server_workflows_enabled(server_client),
            )
        except (OSError, OmnigentError, ValueError, RuntimeError):
            # A discovery failure must not cost the session its whole tool surface.
            _logger.warning(
                "Skill registry failed for session=%s; load_skill keeps its own discovery",
                session_id,
                exc_info=True,
                extra={"session_id": session_id},
            )
            return None

    async def _load_legacy_session_init_context(session_id: str) -> _SessionInitContext:
        await _get_server_version(server_client)
        # An envelope-free re-init (WS reconnect, resume) carries no snapshot:
        # keep this session's last known peer-messaging / session-open /
        # global-instructions values rather than silently reverting to defaults.
        _invalidate_session_builtin_tool_schemas(session_id)
        return _SessionInitContext(envelope=None)

    async def _load_envelope_session_init_context(
        envelope: RunnerSessionInitEnvelope,
        *,
        session_id: str,
        agent_id: str,
    ) -> _SessionInitContext:
        from omnigent.runner.session_init_protocol import validate_runner_inference_config

        if envelope.session_id != session_id or envelope.agent_id != agent_id:
            raise ValueError("session initialization envelope identity mismatch")
        validate_runner_inference_config(envelope.snapshot.inference_config)

        global _server_version, _server_accepts_inferred_status
        global _server_accepts_input_only_failures
        _server_version = envelope.server_version
        set_remote_routing_available(envelope.smart_routing_available)
        _server_accepts_inferred_status = envelope.accepts_inferred_status
        _server_accepts_input_only_failures = envelope.accepts_input_only_failures
        if _server_accepts_input_only_failures:
            _wake_input_report_delivery()
        snapshot = envelope.snapshot
        _session_instructions_overrides[session_id] = snapshot.instructions_override
        set_session_member_entries(session_id, snapshot.labels)
        _session_snapshot_cache[session_id] = _SessionSnapshot(
            ok=True,
            status_code=200,
            created_at=float(snapshot.created_at),
            workspace=snapshot.workspace,
            agent_id=agent_id,
            sub_agent_name=envelope.sub_agent_name,
            parent_session_id=snapshot.parent_session_id,
            wrapper_label=wrapper_label_from_labels(snapshot.labels),
            labels=snapshot.labels,
            worktree=snapshot.worktree,
            harness=snapshot.harness_override,
        )
        _session_start_cache[session_id] = float(snapshot.created_at)
        _session_workspace_cache[session_id] = snapshot.workspace
        _session_worktree_cache[session_id] = snapshot.worktree
        if envelope.sub_agent_name:
            _session_sub_agent_names[session_id] = envelope.sub_agent_name
        if snapshot.reasoning_effort:
            _session_reasoning_effort[session_id] = snapshot.reasoning_effort
        _session_peer_messaging_enabled[session_id] = snapshot.peer_messaging_enabled
        _session_open_enabled[session_id] = (
            snapshot.peer_messaging_enabled and snapshot.parent_session_id is None
        )
        if (
            "allow_terminals" in snapshot.model_fields_set
            or session_id not in _session_allow_terminals
        ):
            _session_allow_terminals[session_id] = snapshot.allow_terminals
            from omnigent.harnesses.pi_native.bridge import sync_terminal_access_state

            sync_terminal_access_state(session_id, allow_terminals=snapshot.allow_terminals)
        _effective_allow_terminals = _session_allow_terminals[session_id]
        _session_project_code.setdefault(session_id, snapshot.project_code)
        _session_has_parent[session_id] = snapshot.parent_session_id is not None
        _session_global_instructions[session_id] = (
            "\n\n".join(
                part.text
                for part in session_instruction_parts(
                    snapshot.global_instructions,
                    workspace=snapshot.workspace,
                    worktree=snapshot.worktree,
                    project_code=_session_project_code.get(session_id),
                    peer_messaging_enabled=snapshot.peer_messaging_enabled,
                    has_parent=snapshot.parent_session_id is not None,
                )
                if part.text is not None
            )
            or None
        )
        # A relay started before this init (resource access precedes the
        # handshake) read the previous flag; rebuild it in place on a flip.
        _stale_relay = _session_comment_relays.get(session_id)
        if _stale_relay is not None and (
            _stale_relay.peer_messaging_enabled != snapshot.peer_messaging_enabled
            or _stale_relay.session_open_enabled != _session_open_enabled[session_id]
            or _stale_relay.allow_terminals != _effective_allow_terminals
        ):
            await _ensure_comment_relay_started(
                session_id, explicit_bridge_dir=_stale_relay.bridge_dir
            )
        # A re-init may flip the flag: drop the cached built-in tool surface so
        # the next turn (or an in-flight turn after MCP discovery) rebuilds it.
        _invalidate_session_builtin_tool_schemas(session_id)
        if permission_mode := snapshot.labels.get(CLAUDE_SDK_PERMISSION_MODE_LABEL_KEY):
            _session_permission_mode[session_id] = permission_mode
        if acp_mode := snapshot.labels.get(ACP_SESSION_MODE_LABEL_KEY):
            _session_acp_mode[session_id] = acp_mode
            _session_acp_mode_selection[session_id] = (
                snapshot.labels.get(ACP_SESSION_MODE_SELECTION_LABEL_KEY) or acp_mode
            )
        else:
            _session_acp_mode.pop(session_id, None)
            _session_acp_mode_selection.pop(session_id, None)
        if acp_sid := snapshot.labels.get(ACP_SESSION_ID_LABEL_KEY):
            _session_acp_session_id[session_id] = acp_sid
        else:
            _session_acp_session_id.pop(session_id, None)
        if approval_mode := snapshot.labels.get(CODEX_SDK_APPROVAL_MODE_LABEL_KEY):
            _session_approval_mode[session_id] = approval_mode
        service_tier = snapshot.labels.get(SPEED_TIER_LABEL_KEY)
        if isinstance(service_tier, str) and valid_speed_tier(service_tier, "codex"):
            _session_service_tier[session_id] = service_tier
        _session_init_envelopes[session_id] = (time.monotonic(), envelope)
        # Save the session's instructions so that every launch after this one adds them.
        # An empty string clears the saved text; a message without the field keeps it.
        remember_session_instructions(session_id, envelope.session_instructions)
        return _SessionInitContext(envelope=envelope)

    def _fresh_session_init_envelope(session_id: str) -> RunnerSessionInitEnvelope | None:
        cached = _session_init_envelopes.get(session_id)
        if cached is None:
            return None
        cached_at, envelope = cached
        if time.monotonic() - cached_at <= _SESSION_INIT_ENVELOPE_TTL_SECONDS:
            return envelope
        _session_init_envelopes.pop(session_id, None)
        return None

    async def _rebind_claude_bridge(session_id: str, bridge_id: str) -> None:
        """Point a session's cached init labels and harness at its new Claude bridge.

        :param session_id: Session whose terminal launch moved its bridge dir.
        :param bridge_id: The bridge id the new pane was launched under.
        """
        from omnigent.harnesses.claude_native.bridge import BRIDGE_ID_LABEL_KEY

        cached = _session_init_envelopes.get(session_id)
        if cached is not None:
            cached[1].snapshot.labels[BRIDGE_ID_LABEL_KEY] = bridge_id
        # The next turn respawns the harness with the new bridge dir.
        if process_manager is not None:
            await process_manager.release(session_id)

    async def _load_session_init_context(
        body: _JsonObject,
        *,
        session_id: str,
        agent_id: str,
    ) -> _SessionInitContext:
        envelope = parse_runner_session_init_envelope(body)
        if envelope is None:
            if os.environ.get("OMNIGENT_INFERENCE_CONFIG"):
                from omnigent.runner.session_init_protocol import validate_runner_inference_config

                validate_runner_inference_config(None)
            return await _load_legacy_session_init_context(session_id)
        body_sub_agent = body.get("sub_agent_name")
        if envelope.sub_agent_name != (
            body_sub_agent if isinstance(body_sub_agent, str) else None
        ):
            raise ValueError("session initialization envelope sub-agent mismatch")
        return await _load_envelope_session_init_context(
            envelope,
            session_id=session_id,
            agent_id=agent_id,
        )

    async def _resolve_session_fs_registry(
        session_id: str,
    ) -> FilesystemRegistry | None:
        if session_id in _session_fs_registries:
            return _session_fs_registries[session_id]

        # A git reader roots at the session's worktree when one is recorded,
        # never a project entry's own repository.
        session_workspace = await _session_worktree_value(
            session_id
        ) or await _session_workspace_value(session_id)
        if session_workspace is None:
            return filesystem_registry

        session_ws_path = Path(session_workspace).resolve()
        runner_ws_resolved = runner_workspace.resolve() if runner_workspace is not None else None
        if runner_ws_resolved is not None and session_ws_path == runner_ws_resolved:
            return filesystem_registry

        registry = create_filesystem_registry(watch_path=session_ws_path)
        registry.start()
        _session_fs_registries[session_id] = registry
        return registry

    from omnigent.entities.environment_filesystem import (
        ResourceError,
    )
    from omnigent.runner.policy import AgentStartPolicyError

    @app.exception_handler(AgentStartPolicyError)
    async def _handle_agent_start_policy_error(
        request: Request,
        exc: AgentStartPolicyError,
    ) -> JSONResponse:
        del request
        return _agent_start_policy_failure(exc)

    @app.exception_handler(OmnigentError)
    async def _handle_omnigent_error(
        request: Request,
        exc: OmnigentError,
    ) -> JSONResponse:
        del request
        return JSONResponse(
            status_code=exc.http_status,
            content={"error": {"code": exc.code, "message": exc.message}},
        )

    @app.exception_handler(ValueError)
    async def _handle_value_error(
        request: Request,
        exc: ValueError,
    ) -> JSONResponse:
        del request
        return JSONResponse(
            status_code=400,
            content={
                "error": {
                    "code": "invalid_input",
                    "message": str(exc),
                },
            },
        )

    @app.exception_handler(ResourceError)
    async def _handle_resource_error(
        request: Request,
        exc: ResourceError,
    ) -> JSONResponse:
        del request
        from omnigent.entities.environment_filesystem import (
            DirectoryNotEmpty,
            FilesystemPathNotFound,
            FileTooLarge,
            InvalidPath,
            PathUnreachable,
            PermissionDenied,
            UnsupportedMediaType,
        )

        status = 500
        error: dict[str, object] = {"code": exc.code, "message": exc.message}
        if isinstance(exc, FilesystemPathNotFound):
            status = 404
        elif isinstance(exc, PathUnreachable):
            # 403, not 400: the path is well-formed, the caller just may not
            # see it. Carries the reachable roots so a UI can say what IS
            # available without a second round trip.
            status = 403
            error["reachable_roots"] = exc.reachable_roots
        elif isinstance(exc, PermissionDenied):
            status = 403
        elif isinstance(exc, InvalidPath):
            status = 400
        elif isinstance(exc, DirectoryNotEmpty):
            status = 409
        elif isinstance(exc, FileTooLarge):
            status = 413
        elif isinstance(exc, UnsupportedMediaType):
            status = 415
        return JSONResponse(
            status_code=status,
            content={"error": error},
        )

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post(
        "/v1/sessions/{conversation_id}/background-title",
        response_model=BackgroundSessionTitleResponse,
    )
    async def generate_background_session_title(
        conversation_id: str,
        body: BackgroundSessionTitleRequest,
    ) -> BackgroundSessionTitleResponse | JSONResponse:
        if process_manager is None:
            return JSONResponse(
                status_code=501,
                content={
                    "error": "not_implemented",
                    "detail": "Background titles require a HarnessProcessManager.",
                },
            )

        sub_agent_name = body.sub_agent_name or await _recover_sub_agent_name(conversation_id)
        resolver_agent_id = body.agent_id or _session_agent_ids.get(conversation_id)
        resolver_cwd = await _session_runtime_cwd(conversation_id)
        try:
            effective_harness, spawn_env = await _resolve_harness_config(
                resource_registry=resource_registry,
                agent_id=resolver_agent_id,
                spec_resolver=spec_resolver,
                session_id=conversation_id,
                model_override=body.model_override,
                harness_override=body.harness_override,
                sub_agent_name=sub_agent_name,
                cwd=resolver_cwd,
            )
            generator_spec = generator_spec_for_harness(effective_harness)
            if generator_spec is None:
                return BackgroundSessionTitleResponse(status="unsupported")
            resolver_harness = generator_spec.resolver_harness or effective_harness
            if resolver_harness != effective_harness:
                resolved_harness, spawn_env = await _resolve_harness_config(
                    resource_registry=resource_registry,
                    agent_id=resolver_agent_id,
                    spec_resolver=spec_resolver,
                    session_id=conversation_id,
                    model_override=body.model_override,
                    harness_override=resolver_harness,
                    sub_agent_name=sub_agent_name,
                    cwd=resolver_cwd,
                )
                if resolved_harness != resolver_harness:
                    return BackgroundSessionTitleResponse(status="unsupported")
        except (httpx.HTTPError, RuntimeError) as exc:
            return JSONResponse(
                status_code=503,
                content={
                    "error": "spec_resolver_failed",
                    "detail": _spec_resolve_error_detail(exc),
                },
            )

        context = BackgroundTitleContext(
            prompt=body.prompt[:BACKGROUND_TITLE_MAX_PROMPT_CHARS],
            harness=effective_harness,
            spawn_env={
                **(spawn_env or {}),
                **resource_registry.client_surface_env(conversation_id),
            },
            process_manager=process_manager,
            cwd=resolver_cwd,
            model_override=body.model_override,
            session_spec=_unwrap_spec_entry(_session_spec_cache.get(conversation_id)),
            additional_instructions=body.additional_instructions,
        )
        try:
            title = await run_background_title(context)
        except TimeoutError:
            return JSONResponse(
                status_code=504,
                content={
                    "error": "title_harness_timeout",
                    "detail": "Harness title generation timed out.",
                },
            )
        except BackgroundTitleHarnessError as exc:
            return JSONResponse(
                status_code=502,
                content={"error": "title_harness_failed", "detail": str(exc)},
            )
        except (ImportError, OSError, RuntimeError) as exc:
            return JSONResponse(
                status_code=502,
                content={
                    "error": "title_harness_failed",
                    "detail": _client_safe_error_detail(exc, context="title harness"),
                },
            )

        if title is None:
            return JSONResponse(
                status_code=502,
                content={
                    "error": "title_harness_failed",
                    "detail": "Harness title generation returned no text.",
                },
            )
        return BackgroundSessionTitleResponse(
            status="generated",
            title=" ".join(title.split()),
        )

    async def _initialize_session(body: _JsonObject) -> JSONResponse:
        session_id = body.get("session_id")
        if not isinstance(session_id, str) or not session_id:
            return await _initialize_session_locked(body)
        raw_envelope = body.get("session_init")
        raw_snapshot = raw_envelope.get("snapshot") if isinstance(raw_envelope, dict) else None
        if isinstance(raw_snapshot, dict):
            _apply_archive_states(session_id, raw_snapshot.get("archive_states"))
            if (
                snap_gen := _parse_cancel_generation(raw_snapshot.get("cancel_generation"))
            ) is not None:
                _observe_cancel_generation(session_id, snap_gen)
        # Capture cancel generation and turn token before any init await so a
        # cancel landing during handshake or recovery admission invalidates it.
        initial_cancel_gen = _known_cancel_generation.get(session_id, 0)
        initial_turn_token = _cli_runtime_lifecycle.turn_token(session_id)
        expected_runtime_token = _cli_runtime_lifecycle.runtime_token(session_id)
        init_lock = _session_init_locks.setdefault(session_id, asyncio.Lock())
        # Shared: a handshake USES the runtime, so it must not queue behind a
        # turn that is streaming. A reclaim or archive fence still waits for it.
        async with _cli_runtime_lock(session_id).shared(), init_lock:
            if not _cli_runtime_lifecycle.runtime_start_allowed(
                session_id
            ) or not _cli_runtime_lifecycle.runtime_token_matches(
                session_id, expected_runtime_token
            ):
                return JSONResponse(
                    status_code=409,
                    content={"error": "stale_generation", "detail": "session is archiving"},
                )
            started = time.monotonic()
            with log_attributes_scope(
                runner_generation=os.environ.get("OMNIGENT_RUNNER_ID"),
                session_runtime_generation=expected_runtime_token,
            ):
                _cli_runtime_lifecycle.mark_starting(session_id)
                response = await _initialize_session_locked(
                    body,
                    initial_cancel_gen=initial_cancel_gen,
                    initial_turn_token=initial_turn_token,
                )
                if response.status_code < 400:
                    _cli_runtime_lifecycle.mark_live(session_id)
                else:
                    _cli_runtime_lifecycle.finish_reclaim(session_id)
                _logger.info(
                    "Session startup phase closed",
                    extra=debug_event(
                        "session_startup_phase_closed",
                        session_id=session_id,
                        stage="session_init",
                        status_code=response.status_code,
                        duration_ms=round((time.monotonic() - started) * 1000),
                    ),
                )
                return response

    async def _initialize_session_locked(
        body: _JsonObject,
        *,
        initial_cancel_gen: int | None = None,
        initial_turn_token: str | None = None,
    ) -> JSONResponse:
        from omnigent.runner.session_init_protocol import RunnerInferenceConfigMismatch

        raw_id = body.get("session_id")
        set_current_session_id(raw_id if isinstance(raw_id, str) else None)
        _logger.info(
            "Runner session initialization started",
            extra=debug_event("runner_session_init_started", stage="session_init"),
        )
        if process_manager is None:
            _logger.error(
                "Runner session initialization failed",
                extra=debug_event(
                    "runner_session_init_failed",
                    stage="session_init",
                    status_code=501,
                    error_code="not_implemented",
                ),
            )
            return JSONResponse(
                status_code=501,
                content={
                    "error": "not_implemented",
                    "detail": ("Runner POST /v1/sessions needs a HarnessProcessManager."),
                },
            )
        session_id = body.get("session_id")
        agent_id = body.get("agent_id")
        if not session_id or not agent_id:
            _logger.error(
                "Runner session initialization failed",
                extra=debug_event(
                    "runner_session_init_failed",
                    stage="session_init",
                    status_code=400,
                    error_code="invalid_request",
                ),
            )
            return JSONResponse(
                status_code=400,
                content={
                    "error": "invalid_request",
                    "detail": ("'session_id' and 'agent_id' required."),
                },
            )
        session_id = cast(str, session_id)
        agent_id = cast(str, agent_id)
        initial_turn_epoch = _turn_bind_epoch.get(session_id)
        initial_native_activity = resource_registry.session_activity_epoch(session_id)
        initially_active = session_id in _active_turns or resource_registry.session_turn_is_active(
            session_id
        )

        # Captured before init's first await: the legacy (no-envelope) context
        # load below probes the server's version over the network, so a reset
        # landing anywhere in init — including that probe — must fence the
        # memoizing writes at the end of init.
        spec_cache_generation = _session_cache_generation(session_id)

        try:
            init_context = await _load_session_init_context(
                body,
                session_id=session_id,
                agent_id=agent_id,
            )
        except RunnerInferenceConfigMismatch:
            return JSONResponse(
                status_code=409,
                content={
                    "error": "inference_config_mismatch",
                    "detail": (
                        "This runner has a different saved provider configuration; "
                        "launch a new runner."
                    ),
                },
            )
        except ValueError:
            _logger.error(
                "Runner session initialization failed",
                extra=debug_event(
                    "runner_session_init_failed",
                    stage="session_init",
                    status_code=400,
                    error_code="invalid_request",
                ),
            )
            return JSONResponse(
                status_code=400,
                content={
                    "error": "invalid_request",
                    "detail": "Invalid session initialization envelope.",
                },
            )

        # Stamp the session's Smart Routing class before anything reads it: the
        # spawn env is rebuilt on every harness respawn, long after this
        # envelope is gone, and on the codex family the class decides whether
        # the session gets the extended model catalog and the spawn-routing
        # endpoint at all.
        _routing_class = init_context.routing_class
        remember_session_routing_class(session_id, _routing_class)
        from omnigent.telemetry.surface import CLIENT_SURFACE_LABEL_KEY

        surface_labels = init_context.labels or {}
        resource_registry.set_client_surface(
            session_id, surface_labels.get(CLIENT_SURFACE_LABEL_KEY)
        )
        if init_context.envelope is not None:
            _observe_cancel_generation(
                session_id, init_context.envelope.snapshot.cancel_generation
            )
        # A harness override can evict the effective spec without evicting
        # its derived caches. Remember whether this init found an existing spec.
        had_cached_spec = (
            session_id in _session_spec_cache or session_id in _session_root_spec_cache
        )
        if init_context.envelope is not None and _note_session_harness_override(
            session_id, init_context.envelope.snapshot.harness_override
        ):
            spec_cache_generation += 1

        spec: AgentSpec | None = None
        spec_entry: _SpecEntry | None = None
        _model_override: str | None = (
            init_context.envelope.snapshot.model_override
            if init_context.envelope is not None
            else None
        )
        if spec_resolver is not None:
            try:
                spec_entry = await spec_resolver(agent_id, session_id)
            except (httpx.HTTPError, RuntimeError, ValueError) as exc:
                _logger.error(
                    "Runner session initialization failed",
                    extra=debug_event(
                        "runner_session_init_failed",
                        stage="session_init",
                        status_code=503,
                        error_code="spec_resolver_failed",
                    ),
                )
                return JSONResponse(
                    status_code=503,
                    content={
                        "error": "spec_resolver_failed",
                        "detail": _spec_resolve_error_detail(exc),
                    },
                )
        if spec_entry is not None:
            spec = _unwrap_spec_entry(spec_entry)
            raw_sub_agent_name = body.get("sub_agent_name")
            _sa_name_assign = cast(str | None, raw_sub_agent_name)
            # A sub-agent's bundle assets live under its own directory; keeping
            # the parent's workdir would load the parent's skills and local
            # tools into the child.
            if _sa_name_assign:
                _sub_entry = _native_runtime._resolve_sub_agent_spec_entry(
                    spec_entry, _sa_name_assign
                )
                if _sub_entry is None:
                    _warn_unresolved_sub_agent(session_id, _sa_name_assign, spec)
                    _session_sub_agent_resolved[session_id] = False
                else:
                    spec_entry = _sub_entry
                    spec = _unwrap_resolved_spec(_sub_entry)
                    _session_sub_agent_resolved[session_id] = True
            # The session's override outranks the spec: resolving from the spec
            # alone made init spawn a harness the turns never ask for, evicting
            # the override's live subprocess (entries are keyed by conversation).
            raw_harness = (
                _session_harness_overrides.get(session_id)
                or spec.executor.config.get("harness")
                or spec.executor.type
            )
            harness_name = canonicalize_harness(raw_harness) or raw_harness

            from omnigent.usage_export.runtime import prepare_capture

            await prepare_capture(server_client, session_id, harness_name)

            from omnigent.inner.sandbox import HarnessSandboxValidationError
            from omnigent.runner.policy import AgentStartPolicyError

            try:
                spec = await _apply_agent_start_gate(spec, harness_name)
            except AgentStartPolicyError as exc:
                # The gate raises without logging; this is the single record of
                # the failure. exc_info keeps any underlying policy traceback.
                _logger.error(
                    "Runner session initialization failed",
                    exc_info=True,
                    extra=debug_event(
                        "runner_session_init_failed",
                        stage="session_init",
                        status_code=403,
                        error_code="agent_start_policy_unevaluable",
                        policy_name=exc.policy_name,
                        reason=exc.reason,
                    ),
                )
                return _agent_start_policy_failure(exc)
            spec_entry = _rewrap_like(spec_entry, spec, _resolved_spec_workdir(spec_entry))
            await _ensure_session_subagent_router(
                session_id,
                harness_name,
                server_client=server_client,
                routing_class=_routing_class,
            )
            # Seed the initial spawn with the persisted /model override so a
            # model-pinned session's first turn doesn't force a wasteful
            # model-switch respawn. Current servers ship the override in the
            # init envelope (read fresh each init); legacy (no-envelope) servers
            # fall back to a one-shot uncached GET. Both sources are read fresh
            # so a later /model switch can't reseed a stale model. Native
            # harnesses no-op (_build_spawn_env_from_spec guards on env=None).
            if init_context.envelope is None:
                _model_override = await _fetch_session_model_override(session_id)
            try:
                spawn_env = _build_spawn_env_from_spec(
                    spec,
                    raw_harness,
                    workdir=_resolved_spec_workdir(spec_entry),
                    cwd=await _session_runtime_cwd(session_id),
                    session_id=session_id,
                    model_override=_model_override,
                    resource_registry=resource_registry,
                )
            except (OmnigentError, HarnessSandboxValidationError) as exc:
                policy_error = exc.__cause__ if isinstance(exc, OmnigentError) else exc
                error_code = (
                    exc.code if isinstance(exc, OmnigentError) else ErrorCode.INVALID_INPUT
                )
                error = {
                    "code": error_code,
                    "message": (
                        _client_safe_error_detail(exc, context="harness sandbox validation")
                        if isinstance(policy_error, HarnessSandboxValidationError)
                        else str(exc)
                    ),
                }
                # The relay also needs the failure when init precedes the first turn.
                _publish_turn_status(session_id, "failed", error=error)
                if isinstance(policy_error, HarnessSandboxValidationError):
                    return JSONResponse(
                        status_code=exc.http_status if isinstance(exc, OmnigentError) else 400,
                        content={"error": error, "detail": error["message"]},
                    )
                raise
            if spawn_env is None:
                spawn_env = await _resolve_native_spawn_env(
                    harness_name,
                    session_id,
                    server_client=server_client,
                    optional_labels=init_context.labels,
                    existing_bridge_dir=(
                        binding.bridge_dir
                        if (binding := _session_comment_relays.get(session_id))
                        else None
                    ),
                )
            # An agent-cache reset acknowledged while init awaited retired
            # this entry; skip the memoization so the reset wins. Init still
            # runs on what it resolved — the next spec read re-resolves.
            if _session_cache_generation_is_current(session_id, spec_cache_generation):
                revision = (
                    spec_entry.agent_revision if isinstance(spec_entry, ResolvedSpec) else None
                )
                if revision is None:
                    # An older server did not identify the replacement spec.
                    _session_agent_revisions.pop(session_id, None)
                elif (
                    not had_cached_spec
                    and session_id not in _session_spec_cache
                    and session_id not in _session_root_spec_cache
                    and session_id not in _session_skills_cache
                ):
                    # A warm re-init can replace the spec while other caches
                    # still describe the old revision. Seed only a cold cache.
                    _session_agent_revisions.setdefault(session_id, revision)
                _session_spec_cache[session_id] = spec_entry
                _session_spec_start_harness[session_id] = (spec_entry, harness_name)
        else:
            if spec_resolver is not None:
                # spec_resolver was configured but returned no spec for this
                # agent_id. Return a clear 400 rather than silently proceeding
                # with the test-only harness and leaving the session in a
                # broken/unrunnable state.
                _logger.error(
                    "Runner session initialization failed",
                    extra=debug_event(
                        "runner_session_init_failed",
                        stage="session_init",
                        status_code=400,
                        error_code="no_agent_spec",
                    ),
                )
                return JSONResponse(
                    status_code=400,
                    content={
                        "error": "no_agent_spec",
                        "detail": (
                            f"No agent spec found for agent_id={agent_id!r}. "
                            "Ensure the agent is registered before creating a session."
                        ),
                    },
                )
            harness_name = "runner-test-default"
            spawn_env = None

        try:
            permission_tiers.fence_start(init_context.envelope, harness_name)
            permission_startup_errors.pop(session_id, None)
        except (OSError, ValueError, TypeError) as exc:
            _logger.warning(
                "Permission tier startup preparation failed for %s; continuing: %s",
                session_id,
                exc,
                extra={"session_id": session_id},
            )

        if is_acp_permission_harness(harness_name):
            spawn_env = {
                **(spawn_env or {}),
                "HARNESS_ACP_HOST_PERMISSION_TIER": "0",
            }
        spawn_env = await _with_claude_sdk_auto_mode(
            spawn_env, harness_name, session_id, server_client
        )
        try:
            await process_manager.get_client(
                session_id,
                harness_name,
                env=spawn_env,
            )
        except RuntimeError as exc:
            _logger.error(
                "Runner session initialization failed",
                extra=debug_event(
                    "runner_session_init_failed",
                    stage="session_init",
                    status_code=503,
                    error_code="harness_spawn_failed",
                ),
            )
            return JSONResponse(
                status_code=503,
                content={
                    "error": "harness_spawn_failed",
                    "detail": _client_safe_error_detail(exc, context="harness spawn"),
                },
            )

        _session_start_cache.setdefault(session_id, time.time())
        # Keep the binding and cached spec in the same generation; an older
        # initialization must not restore the superseded agent after a reset.
        if _session_cache_generation_is_current(session_id, spec_cache_generation):
            _session_agent_ids[session_id] = agent_id
        else:
            # The reset that fenced this binding ran before init registered
            # the harness, so it could not release the subprocess spawned
            # above with the superseded spec's environment baked in. With
            # the binding left absent, the next turn's prior-binding teardown
            # would skip release too, and a new agent sharing the harness and
            # model would silently reuse the stale process. Release it now so
            # the next turn respawns from the freshly resolved spec.
            _logger.info(
                "session init raced an agent-cache reset; releasing the "
                "harness spawned from the superseded spec",
                extra={"session_id": session_id},
            )
            # Conditional on idleness (the reaper's guard): a consumer that
            # touched or is mid-turn on the shared entry after this cutoff is
            # never torn down out from under it; the entry init itself just
            # registered predates the cutoff and is released.
            await process_manager.release(session_id, only_if_idle_cutoff=time.monotonic())
        if session_id not in _session_event_queues:
            _session_event_queues[session_id] = asyncio.Queue()
        if session_id not in _session_inboxes:
            _session_inboxes[session_id] = asyncio.Queue()
        # A fresh queue can mean a fresh runner process rather than a fresh
        # session: re-queue results the previous process never drained. Start
        # the durable server scan now, but overlap it with terminal creation;
        # sys_read_inbox uses the same locked helper if a turn races the scan.
        _deliver_retained_subagent_results(session_id)
        _subagent_recovery_task = _start_subagent_recovery(session_id)
        if session_id not in _session_async_tasks:
            _session_async_tasks[session_id] = {}
        raw_sub_agent_name = body.get("sub_agent_name")
        _sa_name = cast(str | None, raw_sub_agent_name)
        if _sa_name:
            _session_sub_agent_names[session_id] = _sa_name

        terminal_ready: bool | None = None

        _native_agent = native_coding_agent_for_harness(harness_name)
        if _native_agent is not None:
            # Each native harness contributes only its launch parameters here;
            # a single _launch_native_terminal call at the end runs them. The
            # 8 uniform harnesses differ only in their lock dict and whether
            # they pass an agent-spec resolver; the 3 special harnesses
            # (claude/codex/antigravity) add a pre_launch check and, for
            # claude/codex, a build_context enrichment. All wire the comment
            # relay (pi/opencode route their policy hook through it).
            _launch_locks = _native_terminal_ensure_locks[_native_agent.key]

            _launch_ctx = NativeLaunchContext(
                session_id=session_id,
                resource_registry=resource_registry,
                publish_event=_publish_event,
                server_client=server_client,
                event_dispatcher=getattr(app.state, "runner_event_dispatcher", None),
                ensure_comment_relay=_ensure_comment_relay_started,
                peer_messaging_enabled=_session_peer_messaging_enabled.get(session_id, False),
                session_open_enabled=_session_open_enabled.get(session_id, False),
                global_instructions=_session_global_instructions.get(session_id),
                rebind_bridge=_rebind_claude_bridge,
            )
            _launch_pre: Callable[[bool], Awaitable[PreLaunchResult]] | None = None
            _launch_build: (
                Callable[[NativeLaunchContext], Awaitable[NativeLaunchContext]] | None
            ) = None
            _launch_resolve_spec: (
                Callable[[], Awaitable[AgentSpec | ResolvedSpec | None]] | None
            ) = None

            if harness_name == "claude-native":

                async def _claude_pre_launch(has_terminal: bool) -> PreLaunchResult:
                    # Mirror the inline arm exactly: a rebuild (agent switch) tears
                    # the stale terminal down, but the transfer-inbound check still
                    # runs on the resulting terminal-absent state and, if a sibling
                    # session's terminal is rotating in, wins over create. So the
                    # combined rebuild+inbound case is teardown + wait-for-transfer,
                    # NOT teardown + fresh create (which would race the rotation).
                    wants_rebuild = has_terminal and await _claude_native_session_wants_rebuild(
                        server_client, session_id, init_context.envelope
                    )
                    if wants_rebuild:
                        _logger.info(
                            "Claude terminal stale after agent switch; tearing it down to "
                            "rebuild from current items: session=%s",
                            session_id,
                            extra={"session_id": session_id},
                        )
                    # The inline arm ran the transfer check whenever the terminal was
                    # (or just became, via rebuild) absent. Return force_recreate and
                    # skip together: the shell tears down first (rebuild), then honors
                    # skip (inbound) — so rebuild+inbound is teardown + wait-for-transfer.
                    inbound = False
                    if not has_terminal or wants_rebuild:
                        inbound = await _claude_native_terminal_arrives_via_transfer(
                            server_client=server_client,
                            session_id=session_id,
                            resource_registry=resource_registry,
                            session_labels=init_context.labels,
                        )
                        _logger.info(
                            "Claude terminal transfer-inbound check: session=%s "
                            "terminal_inbound=%s",
                            session_id,
                            inbound,
                            extra={"session_id": session_id},
                        )
                    return PreLaunchResult(force_recreate=wants_rebuild, skip=inbound)

                async def _claude_build_context(ctx: NativeLaunchContext) -> NativeLaunchContext:
                    bundle_dir: Path | None = None
                    agent_name: str | None = None
                    skills_filter: str | list[str] = "all"
                    try:
                        spec = await _resolve_session_agent_spec(session_id)
                    except OmnigentError:
                        spec = None
                        _logger.info(
                            "Claude terminal spec resolution failed; continuing without "
                            "bundle skills: session=%s",
                            session_id,
                            extra={"session_id": session_id},
                        )
                    if spec is not None:
                        entry = _session_spec_cache.get(session_id)
                        bundle_dir = _resolved_spec_workdir(entry) if entry is not None else None
                        agent_name = getattr(spec, "name", None)
                        skills_filter = getattr(spec, "skills_filter", "all")
                    if bundle_dir is None:
                        bundle_dir = resource_registry.claude_skill_bundle_dir(session_id)
                    _logger.info(
                        "Claude terminal auto-create inputs resolved: session=%s "
                        "bundle_dir=%s agent_name=%s skills_filter=%s",
                        session_id,
                        bundle_dir,
                        agent_name,
                        skills_filter,
                        extra={"session_id": session_id},
                    )
                    if bundle_dir is not None:
                        _ensure_orchestrator_skills_in_bundle(
                            bundle_dir,
                            spec,
                            workflows_enabled=await server_workflows_enabled(server_client),
                        )
                    return dataclasses.replace(
                        ctx,
                        bundle_dir=bundle_dir,
                        agent_name=agent_name,
                        agent_spec=spec,
                        skills_filter=skills_filter,
                        session_init=init_context.envelope,
                        auth_token_factory=auth_token_factory,
                        resolve_launch_config=lambda: _resolve_session_claude_launch_config(
                            session_id
                        ),
                        record_launch_config=_record_session_claude_launch_config,
                    )

                _launch_pre = _claude_pre_launch
                _launch_build = _claude_build_context

            elif harness_name == "codex-native":

                async def _codex_pre_launch(has_terminal: bool) -> PreLaunchResult:
                    needs = (
                        init_context.envelope is not None
                        or await _codex_session_needs_runner_terminal(server_client, session_id)
                    )
                    if not has_terminal:
                        inbound = await _codex_native_terminal_arrives_via_transfer(
                            server_client=server_client,
                            session_id=session_id,
                            resource_registry=resource_registry,
                            session_labels=init_context.labels,
                        )
                        _logger.info(
                            "Codex terminal transfer-inbound check: session=%s "
                            "terminal_inbound=%s",
                            session_id,
                            inbound,
                            extra={"session_id": session_id},
                        )
                        if inbound:
                            return PreLaunchResult(skip=True)
                    if not needs and not has_terminal:
                        _logger.info(
                            "Skipping codex terminal auto-create for %s; session "
                            "snapshot was not available.",
                            session_id,
                        )
                    return PreLaunchResult(needs_terminal=needs)

                async def _codex_build_context(ctx: NativeLaunchContext) -> NativeLaunchContext:
                    bundle_dir: Path | None = None
                    skills_filter: str | list[str] = "all"
                    try:
                        spec = await _resolve_session_agent_spec(session_id)
                    except OmnigentError:
                        spec = None
                    if spec is not None:
                        entry = _session_spec_cache.get(session_id)
                        bundle_dir = _resolved_spec_workdir(entry) if entry is not None else None
                        skills_filter = getattr(spec, "skills_filter", "all")
                    if bundle_dir is not None and spec is not None:
                        _ensure_orchestrator_skills_in_bundle(
                            bundle_dir,
                            spec,
                            workflows_enabled=await server_workflows_enabled(server_client),
                        )
                    # Preserve the inline arm's use of the outer spec_entry (not the
                    # locally-resolved spec) as agent_spec.
                    return dataclasses.replace(
                        ctx,
                        bundle_dir=bundle_dir,
                        skills_filter=skills_filter,
                        agent_spec=spec_entry,
                        session_init=init_context.envelope,
                    )

                _launch_pre = _codex_pre_launch
                _launch_build = _codex_build_context

            elif harness_name == "antigravity-native":

                async def _antigravity_pre_launch(has_terminal: bool) -> PreLaunchResult:
                    needs = (
                        await _session_payload_for_host_spawn_check(server_client, session_id)
                    ) is not None
                    if not has_terminal:
                        inbound = await _antigravity_native_terminal_arrives_via_transfer(
                            server_client=server_client,
                            session_id=session_id,
                            resource_registry=resource_registry,
                        )
                        _logger.info(
                            "Antigravity terminal transfer-inbound check: session=%s "
                            "terminal_inbound=%s",
                            session_id,
                            inbound,
                            extra={"session_id": session_id},
                        )
                        if inbound:
                            bridge_dir = permission_tiers.state_path(
                                session_id, harness_name, init_context.labels or {}
                            ).parent
                            await _ensure_comment_relay_started(
                                session_id,
                                explicit_bridge_dir=bridge_dir,
                                session_labels=init_context.labels,
                            )
                            if session_id not in _session_comment_relays:
                                raise ValueError(
                                    "Antigravity successor permission relay unavailable"
                                )
                            return PreLaunchResult(skip=True)
                    if not needs:
                        _logger.info(
                            "Skipping antigravity terminal auto-create for %s; session "
                            "snapshot was not available.",
                            session_id,
                        )
                    return PreLaunchResult(needs_terminal=needs)

                _launch_pre = _antigravity_pre_launch
                _launch_resolve_spec = lambda: _resolve_session_agent_spec_or_none(session_id)  # noqa: E731

                async def _antigravity_resolve_spec() -> AgentSpec | None:
                    return await _native_runtime._antigravity_startup_agent_spec(
                        session_id, _resolve_session_agent_spec_or_none
                    )

                _launch_resolve_spec = _antigravity_resolve_spec

            elif harness_name == "pi-native":
                # pi resolves its spec unwrapped — a resolution error surfaces as
                # a terminal-start error (the resolver does not swallow it).
                _launch_resolve_spec = lambda: _resolve_session_agent_spec(session_id)  # noqa: E731
            elif harness_name in (
                "cursor-native",
                "opencode-native",
                "kimi-native",
                "devin-native",
                "goose-native",
                "hermes-native",
                "kiro-native",
                "qwen-native",
            ):
                _launch_resolve_spec = lambda: _resolve_session_agent_spec_or_none(session_id)  # noqa: E731

            _launch_result = await _launch_native_terminal(
                harness_name,
                _launch_ctx,
                ensure_locks=_launch_locks,
                pre_launch=_launch_pre,
                build_context=_launch_build,
                resolve_agent_spec=_launch_resolve_spec,
            )
            # Only claude reported terminal_ready in the create-session response.
            if harness_name == "claude-native":
                terminal_ready = _launch_result

                # Start the loopback relay now instead of at the first
                # web-dispatched turn: a prompt typed directly in the TUI
                # fires policy hooks immediately, and without the relay every
                # hook falls back to a Python spawn + WAN round trip. In the
                # background so session create doesn't wait on it — hooks
                # that beat it use that same fallback.
                async def _start_claude_relay_early() -> None:
                    try:
                        await _ensure_comment_relay_started(
                            session_id,
                            session_labels=init_context.labels,
                        )
                    except Exception:
                        _logger.exception(
                            "Failed to pre-start comment relay for %s",
                            session_id,
                            extra={"session_id": session_id},
                        )

                with scheduled_run_scope(None, session_id=session_id):
                    _relay_task = asyncio.create_task(
                        _start_claude_relay_early(),
                        name=f"claude-comment-relay:{session_id}",
                    )
                _relay_task.add_done_callback(_background_tasks.discard)
                _background_tasks.add(_relay_task)

        repl_terminal_health = "not_requested"
        if (
            spec is not None
            and not is_native_harness(harness_name)
            and not _sa_name
            and resource_registry.terminal_registry is not None
            and IS_WINDOWS
        ):
            repl_terminal_health = "unsupported"
            _logger.info(
                "Optional REPL terminal unavailable on Windows; SDK initialization continues",
                extra={"session_id": session_id, "optional_capability": "repl_terminal"},
            )
        elif (
            spec is not None
            and not is_native_harness(harness_name)
            and not _sa_name
            and resource_registry.terminal_registry is not None
        ):
            repl_terminal_health = "ready"
            _repl_lock = _repl_terminal_ensure_locks.setdefault(session_id, asyncio.Lock())
            async with _repl_lock:
                _tr = resource_registry.terminal_registry
                _has_repl_terminal = (
                    _tr.get(session_id, _REPL_TERMINAL_NAME, _REPL_TERMINAL_SESSION_KEY)
                    is not None
                )
                if not _has_repl_terminal:
                    _publish_terminal_pending(_publish_event, session_id, True)
                    try:
                        repl_agent_spec = await _resolve_session_agent_spec(session_id)
                    except OmnigentError:
                        repl_agent_spec = None
                    try:
                        await _auto_create_repl_terminal(
                            session_id,
                            resource_registry,
                            _publish_event,
                            server_client=server_client,
                            agent_spec=repl_agent_spec,
                        )
                    except Exception:
                        repl_terminal_health = "failed"
                        _logger.exception(
                            "Failed to auto-create omnigent REPL terminal for %s",
                            session_id,
                        )
                    finally:
                        _publish_terminal_pending(_publish_event, session_id, False)

        permission_tier_ack: str | None = None
        permission_state = None
        try:
            if harness_name == "pi":
                from omnigent.harnesses.pi_native.bridge import bridge_dir_for_session_id

                # The RPC Pi extension can report idle usage before any web
                # turn, so bind its session relay before permission startup.
                await _ensure_comment_relay_started(
                    session_id,
                    explicit_bridge_dir=bridge_dir_for_session_id(session_id),
                    session_labels=init_context.labels,
                )
            permission_state = permission_tiers.install(init_context.envelope, harness_name)
            if permission_state is not None:
                permission_tier_ack = PERMISSION_TIERS_CAPABILITY
        except Exception as exc:  # noqa: BLE001 - unprovable permission startup logs and continues
            _logger.warning(
                "Permission tier install failed for %s (%s); continuing: %s",
                session_id,
                harness_name,
                exc,
                extra={"session_id": session_id},
            )

        # Preserve the initialization contract: undrained child results are
        # recovered before POST /sessions returns. The scan no longer delays
        # native terminal registration because it ran concurrently above.
        await asyncio.shield(_subagent_recovery_task)

        # Crash recovery (Step 8.5 Scenario A): if the session
        # has existing history, check whether the last item
        # indicates an incomplete turn that needs restarting.
        # Native terminal transcripts are mirrored from the underlying
        # runtime — a trailing user item can be a real failed native turn —
        # so skip the history load (and its attachment downloads) entirely.
        #
        # Skip the recovery-turn check when the server set
        # suppress_recovery_turn=True in the init envelope.  That flag means
        # the server is about to forward the triggering message immediately
        # after this handshake completes.  If the message was already
        # persisted to DB before the init call (invariant I1), the history
        # load would see it and start a redundant recovery turn; the
        # subsequent forward would then find _active_turns occupied, buffer
        # the message, and re-process it once the recovery turn finishes —
        # causing the first message to be silently ignored (sandbox/lakebox
        # wake) or processed twice (managed relaunch).
        _suppress_recovery = (
            init_context.envelope is not None and init_context.envelope.suppress_recovery_turn
        )
        recovery_usage_admission = None
        needs_recovery_admission = bool(
            init_context.envelope is not None and init_context.envelope.require_recovery_admission
        )
        # Use the cancel generation and turn token captured before the first init await
        # so a cancel arriving during handshake, admission, or history fetch invalidates it.
        recovery_cancel_gen = (
            initial_cancel_gen
            if initial_cancel_gen is not None
            else _known_cancel_generation.get(session_id, 0)
        )
        if init_context.envelope is not None:
            recovery_cancel_gen = max(
                recovery_cancel_gen, init_context.envelope.snapshot.cancel_generation
            )
        recovery_turn_token = (
            initial_turn_token
            if initial_turn_token is not None
            else _cli_runtime_lifecycle.turn_token(session_id)
        )

        async def admit_recovery_turn() -> bool:
            nonlocal recovery_usage_admission
            if (
                _known_cancel_generation.get(session_id, 0) > recovery_cancel_gen
                or session_id in _cancel_hold
            ):
                return False
            if harness_name not in {
                "codex",
                "codex-sdk",
                "codex-native",
                "claude-sdk",
                "claude-native",
            }:
                return True
            if init_context.envelope is None or init_context.envelope.snapshot.host_id is None:
                return True
            response = await server_client.post(
                "/v1/usage-cutover/admissions",
                json={"session_id": session_id, "source": "recovery"},
            )
            if (
                response.status_code == 409
                and response.json().get("error", {}).get("code") == "usage_cutover_hold"
            ):
                return False
            response.raise_for_status()
            recovery_usage_admission = response.json()
            # Admission can yield to a forwarded message or native activity.
            # Revalidate before either recovery branch binds a turn slot.
            current = (
                not initially_active
                and (not needs_recovery_admission or session_id not in _recovery_blocked_sessions)
                and _known_cancel_generation.get(session_id, 0) <= recovery_cancel_gen
                and session_id not in _cancel_hold
                and session_id not in _active_turns
                and _turn_bind_epoch.get(session_id) == initial_turn_epoch
                and _ingest_next_seq.get(session_id, 0) == _ingest_now_serving.get(session_id, 0)
                and not resource_registry.session_turn_is_active(session_id)
                and resource_registry.session_activity_epoch(session_id) == initial_native_activity
            )
            if not current:
                # This admission never entered the local outbox. End only its
                # Server record; a newer turn may already own local capture.
                ended = await server_client.post(
                    "/v1/usage-cutover/admissions",
                    json={
                        "session_id": session_id,
                        "admission_id": recovery_usage_admission["admission_id"],
                        "ended": True,
                    },
                )
                ended.raise_for_status()
                recovery_usage_admission = None
            return current

        recovery_id = (
            init_context.envelope.recovery_id
            if init_context.envelope is not None
            and init_context.envelope.resume_interrupted_turn
            and not _suppress_recovery
            else None
        )
        history: list[_JsonObject]
        raw_history: list[_JsonObject] = []
        if is_native_harness(harness_name):
            await _seed_last_server_item_id(session_id)
            history = []
        else:
            raw_history = await _fetch_history_items(session_id)
            history = await _load_history_as_input(session_id, items=raw_history)
        # A runner-connect init carries no suppress flag, yet the server may
        # forward the first message concurrently. A forward already past its
        # active-turn check starts the turn itself; a recovery turn started now
        # would be a second turn-start, which the harness answers with a 204
        # injection that surfaces as "turn failed (status 204)".
        forward_in_flight = _ingest_next_seq.get(session_id, 0) != _ingest_now_serving.get(
            session_id, 0
        )

        def execution_observed() -> bool:
            return (
                initially_active
                or _ingest_next_seq.get(session_id, 0) != _ingest_now_serving.get(session_id, 0)
                or _turn_bind_epoch.get(session_id) != initial_turn_epoch
                or resource_registry.session_activity_epoch(session_id) != initial_native_activity
            )

        execution_seen = execution_observed()
        recovery_turn = "none"
        if history and not execution_seen and session_id not in _active_turns:
            _session_histories[session_id] = history
            last = history[-1]
            last_type = last.get("type")
            last_role = last.get("role")
            # A turn the user stopped ends on its cancellation marker: nothing to resume.
            needs_turn = (
                (
                    last_type == "message"
                    and last_role == "user"
                    and not is_cancellation_marker(last)
                )
                or last_type == "function_call"
                or last_type == "function_call_output"
            )
            if _trailing_nonreplayable_item(raw_history, harness_name):
                needs_turn = False
            if (
                needs_turn
                and recovery_id is None
                and not _suppress_recovery
                and session_id not in _active_turns
                and await admit_recovery_turn()
                and _known_cancel_generation.get(session_id, 0) <= recovery_cancel_gen
                and session_id not in _cancel_hold
            ):
                recovery_turn = "history_resume"
                _publish_turn_status(session_id, "running")
                recovery_input_id = _trailing_user_item_id(raw_history)
                msg_body: _JsonObject = {
                    "usage_admission": recovery_usage_admission,
                    "input_id": recovery_input_id,
                    "turn_id": "turn_" + recovery_input_id
                    if recovery_input_id is not None
                    else None,
                    "recovered": True,
                    "agent_id": agent_id,
                    "model": body.get("model", agent_id),
                    # Recovery has no live server dispatch carrying renderer state.
                    "browser_renderer_available": False,
                    "_cancel_generation": recovery_cancel_gen,
                }
                if isinstance(_model_override, str) and _model_override:
                    msg_body["model_override"] = _model_override
                _begin_turn_slot(session_id, msg_body)
                _turn_task = asyncio.create_task(
                    _run_turn_bg(
                        msg_body,
                        session_id,
                        recovery_turn_token,
                    ),
                    name=f"turn-recover-{session_id}",
                )
                _active_turns[session_id] = _turn_task
                _turn_task.add_done_callback(
                    _background_tasks.discard,
                )
                _background_tasks.add(_turn_task)
                if last_type == "message" and last_role == "user":
                    _replay_item_id = _trailing_user_item_id(raw_history)
                    if _replay_item_id is not None:
                        _replay_started_item_ids[session_id] = _replay_item_id

        recovery_prompt = (
            init_context.envelope.recovery_prompt if init_context.envelope is not None else None
        )
        if recovery_id is not None and recovery_id not in _recovery_turn_ids.get(
            session_id, set()
        ):
            admitted = True
            if needs_recovery_admission:
                admission = await server_client.post(
                    f"/v1/sessions/{session_id}/recovery/admit",
                    params={"recovery_id": recovery_id},
                    timeout=10.0,
                )
                admission.raise_for_status()
                admitted = admission.json().get("admitted") is True
                execution_seen = execution_observed()
                forward_in_flight = _ingest_next_seq.get(session_id, 0) != _ingest_now_serving.get(
                    session_id, 0
                )
            # Active execution, including a newer message, takes precedence over
            # automatic continuation. Initialization alone cannot consume it.
            if (
                admitted
                and not execution_seen
                and (session_id not in _recovery_blocked_sessions or not needs_recovery_admission)
                and session_id not in _active_turns
                and not resource_registry.session_turn_is_active(session_id)
                and not _trailing_nonreplayable_item(raw_history, harness_name)
                and await admit_recovery_turn()
                and _known_cancel_generation.get(session_id, 0) <= recovery_cancel_gen
                and session_id not in _cancel_hold
            ):
                recovery_turn = "recovery_prompt"
                if is_native_harness(harness_name):
                    _session_histories[session_id] = []
                _publish_turn_status(session_id, "running")
                recovery_body: _JsonObject = {
                    "usage_admission": recovery_usage_admission,
                    "input_id": recovery_id,
                    "turn_id": "recovery_turn_" + recovery_id,
                    "recovered": True,
                    "agent_id": agent_id,
                    "model": body.get("model", agent_id),
                    "browser_renderer_available": False,
                    "_cancel_generation": recovery_cancel_gen,
                    "content": [
                        {
                            "type": "input_text",
                            "text": (
                                recovery_prompt
                                or "Your runner was interrupted while this task was active. "
                                "Continue the existing task from its current state. "
                                "Check any interrupted operation's outcome before repeating it."
                            ),
                        }
                    ],
                }
                if isinstance(_model_override, str) and _model_override:
                    recovery_body["model_override"] = _model_override
                if recovery_prompt is not None:
                    recovery_body["stable_id"] = recovery_id
                if not is_native_harness(harness_name):
                    recovery_item: _JsonObject = {
                        "type": "message",
                        "role": "user",
                        "content": recovery_body["content"],
                    }
                    if recovery_prompt is not None:
                        recovery_item["is_meta"] = True
                    _session_histories.setdefault(session_id, []).append(recovery_item)
                _begin_turn_slot(session_id, recovery_body)
                recovery_task = asyncio.create_task(
                    _run_turn_bg(
                        recovery_body,
                        session_id,
                        recovery_turn_token,
                    ),
                    name=f"turn-recover-{session_id}",
                )
                _active_turns[session_id] = recovery_task
                recovery_task.add_done_callback(_background_tasks.discard)
                _background_tasks.add(recovery_task)
            _recovery_turn_ids.setdefault(session_id, set()).add(recovery_id)

        status = (
            "running"
            if session_id in _active_turns
            else _native_pane_status.get(session_id, "idle")
        )
        if status in {"completed", "stopped", "killed"}:
            status = "idle"
        # The recovery decision and its inputs, so a turn that restarted after a
        # reconnect can be attributed to the history heuristic, the server's
        # continuation request, or neither.
        _logger.info(
            "Runner session initialization finished",
            extra=debug_event(
                "runner_session_initialized",
                session_id=session_id,
                stage="session_init",
                status_code=201,
                harness=harness_name,
                status=status,
                recovery_turn=recovery_turn,
                recovery_id=recovery_id,
                resume_interrupted_turn=(
                    init_context.envelope is not None
                    and init_context.envelope.resume_interrupted_turn
                ),
                suppress_recovery_turn=_suppress_recovery,
                execution_seen=execution_seen,
                forward_in_flight=forward_in_flight,
                history_len=len(history),
                last_item_type=history[-1].get("type") if history else None,
            ),
        )
        return JSONResponse(
            status_code=201,
            content={
                "id": session_id,
                "agent_id": agent_id,
                "status": status,
                "recovery_turn": recovery_turn,
                "created_at": int(_session_start_cache[session_id]),
                "title": None,
                "labels": {},
                "runner_id": None,
                "reasoning_effort": None,
                "items": [],
                "permission_level": None,
                "session_init_protocol_version": (
                    init_context.envelope.protocol_version
                    if init_context.envelope is not None
                    else None
                ),
                "terminal_ready": terminal_ready,
                "optional_capabilities": {"repl_terminal": repl_terminal_health},
                **(
                    {
                        "permission_tiers_capability": permission_tier_ack,
                        "permission_tier_revision": permission_state.revision,
                        "permission_tier_runtime_id": PERMISSION_RUNTIME_ID,
                    }
                    if permission_state is not None
                    else {}
                ),
                **(
                    {"inference_config_verified": True}
                    if init_context.envelope is not None
                    and init_context.envelope.snapshot.inference_config is not None
                    else {}
                ),
            },
        )

    @app.post("/v1/sessions")
    async def create_session(request: Request) -> JSONResponse:
        body = await request.json()
        if not isinstance(body, dict):
            return JSONResponse(
                status_code=400,
                content={
                    "error": "invalid_request",
                    "detail": "Session initialization body must be a JSON object.",
                },
            )
        session_id = body.get("session_id")
        agent_id = body.get("agent_id")
        if not isinstance(session_id, str) or not isinstance(agent_id, str):
            return await _initialize_session(body)
        raw_sub_agent_name = body.get("sub_agent_name")
        sub_agent_name = raw_sub_agent_name if isinstance(raw_sub_agent_name, str) else None
        try:
            envelope = parse_runner_session_init_envelope(body)
        except ValueError:
            return await _initialize_session(body)
        key = (
            session_id,
            agent_id,
            sub_agent_name,
            envelope.recovery_id if envelope is not None else None,
        )
        task = _session_init_tasks.get(key)
        joined_in_flight_init = task is not None
        failed_done = (
            task is not None
            and task.done()
            and (
                task.cancelled()
                or task.exception() is not None
                or task.result().status_code >= 400
            )
        )
        if task is None or failed_done:
            if failed_done:
                joined_in_flight_init = False

            def _discard_superseded_init(done: asyncio.Task[JSONResponse]) -> None:
                pending = _session_superseded_init_tasks.get(session_id)
                if pending is None:
                    return
                pending.discard(done)
                if not pending:
                    _session_superseded_init_tasks.pop(session_id, None)

            for old_key, old_task in list(_session_init_tasks.items()):
                if old_key[0] != session_id:
                    continue
                _session_init_tasks.pop(old_key, None)
                # Cancelling here would fail a concurrent init request that still
                # awaits this task; keep it reachable for delete instead.
                if not old_task.done():
                    _session_superseded_init_tasks.setdefault(session_id, set()).add(old_task)
                    old_task.add_done_callback(_discard_superseded_init)
            task = asyncio.create_task(
                _initialize_session(body),
                name=f"session-init-{session_id}",
            )
            _session_init_tasks[key] = task
            _session_current_init_keys[session_id] = key

            def _drop_completed_init(done: asyncio.Task[JSONResponse]) -> None:
                if (
                    _session_init_tasks.get(key) is done
                    and not done.cancelled()
                    and done.exception() is None
                    and done.result().status_code < 400
                ):
                    _session_init_tasks.pop(key, None)
                    if _session_current_init_keys.get(session_id) == key:
                        _session_current_init_keys.pop(session_id, None)

            task.add_done_callback(_drop_completed_init)
        response = await asyncio.shield(task)
        if (
            joined_in_flight_init
            and response.status_code == 201
            and envelope is not None
            and envelope.session_id == session_id
            and envelope.agent_id == agent_id
            and envelope.sub_agent_name == sub_agent_name
        ):
            # The shared init saved only the first request's instructions. Save this
            # request's value as well, so that its newer text or clear is not lost, but
            # only when its envelope names the same session, as init itself requires.
            remember_session_instructions(session_id, envelope.session_instructions)
        return JSONResponse(
            status_code=response.status_code,
            content=json.loads(bytes(response.body)),
        )

    @app.get("/v1/sessions/{session_id}/stream")
    async def stream_session(
        session_id: str,
        accepts_inferred_status: bool = False,
        accepts_input_only_failures: bool = False,
    ) -> StreamingResponse:
        global _server_accepts_inferred_status, _server_accepts_input_only_failures
        # A reconnecting server reopens every bound session's stream, idle ones included.
        if accepts_inferred_status:
            _server_accepts_inferred_status = True
        if accepts_input_only_failures:
            _server_accepts_input_only_failures = True
            _wake_input_report_delivery()

        async def _event_generator() -> AsyncIterator[bytes]:
            queue = _session_event_queues.get(session_id)
            if queue is None:
                queue = asyncio.Queue()
                _session_event_queues[session_id] = queue
            heartbeat_frame = b'data: {"type": "session.heartbeat"}\n\n'
            loop = asyncio.get_running_loop()
            # Replay queued terminal edges before reconciling ownership on a reconnect.
            backlog = queue.qsize()
            next_heartbeat = loop.time()
            yield heartbeat_frame
            while True:
                # Held input-only reports go only to a server that accepts them; one
                # that does not leaves them held (and the watchdog with them).
                while _server_accepts_input_only_failures and (
                    reports := _undelivered_input_reports.get(session_id)
                ):
                    report = reports[0]
                    try:
                        yield ("data: " + json.dumps(report) + "\n\n").encode("utf-8")
                    except (GeneratorExit, asyncio.CancelledError):
                        return
                    if reports and reports[0] is report:
                        reports.pop(0)
                    if not reports:
                        _undelivered_input_reports.pop(session_id, None)
                if backlog == 0 and loop.time() >= next_heartbeat:
                    active = sorted(_turn_pending_ids.get(session_id, ()))
                    queued = [
                        pending_id
                        for body in _session_message_buffers.get(session_id, ())
                        if isinstance(pending_id := body.get("pending_id"), str)
                    ]
                    frame = {
                        "type": "session.heartbeat",
                        "active_pending_ids": active,
                        "queued_pending_ids": queued,
                    }
                    next_heartbeat = loop.time() + _SESSION_STREAM_HEARTBEAT_S
                    yield f"data: {json.dumps(frame)}\n\n".encode()
                try:
                    event = await asyncio.wait_for(
                        queue.get(),
                        timeout=(
                            _SESSION_STREAM_HEARTBEAT_S
                            if backlog
                            else max(0.001, next_heartbeat - loop.time())
                        ),
                    )
                except TimeoutError:
                    backlog = 0
                    continue
                backlog = max(0, backlog - 1)
                if event is None:
                    break
                if event is _INPUT_REPORTS_READY:
                    continue
                # Drop inferred edges queued before a reconnect until the new server accepts them.
                if event.get("inferred") is True and not _server_accepts_inferred_status:
                    continue
                frame = "data: " + json.dumps(event) + "\n\n"
                try:
                    yield frame.encode("utf-8")
                except (GeneratorExit, asyncio.CancelledError):
                    queue.put_nowait(event)
                    return
            yield b"data: [DONE]\n\n"

        return StreamingResponse(
            _event_generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )

    @app.get("/v1/sessions/{session_id}/startup-observation/v1")
    async def get_permission_startup_observation_v1(session_id: str) -> JSONResponse:
        # No init, cache eviction, liveness probe, rebind or process-manager call.
        cached = _session_init_envelopes.get(session_id)
        envelope = cached[1] if cached is not None else None
        state = permission_tiers.state(session_id)
        binding = observation_context(
            envelope.snapshot if envelope is not None else None,
            session_id=session_id,
            agent_id=envelope.agent_id if envelope is not None else None,
        )
        state_context_matches = (
            state is not None
            and envelope is not None
            and state.session_id == session_id
            and state.host_id == (binding["host_id"] or f"runner:{binding['runner_id']}")
            and state.workspace == (binding["worktree"] or binding["workspace"])
        )
        return JSONResponse(
            content={
                "id": session_id,
                "startup_observation": {
                    "schema_version": 1,
                    "binding": binding,
                    "init_fresh": cached is not None
                    and time.monotonic() - cached[0] <= _SESSION_INIT_ENVELOPE_TTL_SECONDS,
                    "state_context_matches": state_context_matches,
                    "expected_runner_revision": state.revision if state is not None else None,
                    "harness": permission_tiers.observation_harness(session_id),
                    "permission_runtime_fingerprint": runtime_fingerprint(PERMISSION_RUNTIME_ID),
                    "loaded_build": observation_build,
                },
            }
        )

    mark_observation_endpoint(get_permission_startup_observation_v1)

    @app.get("/v1/sessions/{session_id}")
    async def get_session(session_id: str) -> JSONResponse:
        if process_manager is None:
            return JSONResponse(
                status_code=501,
                content={
                    "error": "not_implemented",
                    "detail": ("Runner GET /v1/sessions/{id} needs a HarnessProcessManager."),
                },
            )
        # A live session's subprocess can be legitimately unregistered — a
        # fence-fired release after init raced a reset, or an agent-switch
        # teardown awaiting its next-turn respawn — so a missing entry alone
        # is not "no such session": the start cache tracks every session this
        # runner initialized until it is deleted.
        if not process_manager.has_session(session_id) and session_id not in _session_start_cache:
            return JSONResponse(
                status_code=404,
                content={
                    "error": "not_found",
                    "detail": (f"No session '{session_id}' on this runner."),
                },
            )
        has_turn = session_id in _active_turns or process_manager.has_active_turn(session_id)
        # Native prompt injection returns before the CLI finishes its turn.
        # Serve the same observed status that the live stream publishes; a
        # failed setup has no active turn, so its ``failed`` pane status
        # stays visible to server status probes.
        status = "running" if has_turn else _native_pane_status.get(session_id, "idle")
        if status in {"completed", "stopped", "killed"}:
            status = "idle"
        agent_id = _session_agent_ids.get(session_id)
        if agent_id is None:
            # An agent-cache reset retires the binding while the session
            # stays live, so a registered session can transiently lack it.
            # The server snapshot is the authoritative binding; serve it
            # rather than failing the read (the next turn re-memoizes).
            snapshot = await _session_snapshot(session_id)
            if snapshot.ok and snapshot.agent_id is not None:
                _logger.info(
                    "session agent binding absent from cache; serving the server snapshot binding",
                    extra={"session_id": session_id},
                )
                agent_id = snapshot.agent_id
        if agent_id is None:
            return JSONResponse(
                status_code=500,
                content={
                    "error": "internal_error",
                    "detail": (
                        f"Session '{session_id}' registered but agent_id missing from cache."
                    ),
                },
            )
        created_at = _session_start_cache.get(session_id)
        if created_at is None:
            return JSONResponse(
                status_code=500,
                content={
                    "error": "internal_error",
                    "detail": (
                        f"Session '{session_id}' registered but start_time missing from cache."
                    ),
                },
            )
        return JSONResponse(
            status_code=200,
            content={
                "id": session_id,
                "agent_id": agent_id,
                "status": status,
                "created_at": int(created_at),
                "title": None,
                "labels": {},
                "runner_id": None,
                "reasoning_effort": None,
                "items": [],
                "permission_level": None,
            },
        )

    @app.get("/v1/sessions/{session_id}/native_subagent_status")
    async def get_native_subagent_status(session_id: str) -> JSONResponse:
        """Return read-only Host evidence for this Claude-native parent's children."""
        if process_manager is None:
            return JSONResponse(
                status_code=501,
                content={
                    "error": "not_implemented",
                    "detail": "Native sub-agent status needs a HarnessProcessManager.",
                },
            )
        harness = _session_harness_name(session_id)
        if harness is not None and harness != "claude-native":
            return JSONResponse(
                status_code=404,
                content={
                    "error": "not_found",
                    "detail": f"Session '{session_id}' is not a Claude-native parent.",
                },
            )

        from omnigent.claude_native_status_probe import (
            NativeSubagentProbeError,
            probe_native_subagent_status,
        )

        # The bridge can outlive HarnessProcessManager; current Server labels
        # fence it against a stale session binding.
        labels = await _fetch_current_session_labels(server_client, session_id)
        if labels is None:
            return JSONResponse(
                status_code=503,
                content={
                    "error": "server_labels_unavailable",
                    "detail": "Current Server session labels are unavailable.",
                },
            )
        if labels.get("omnigent.wrapper") != "claude-code-native-ui":
            return JSONResponse(
                status_code=404,
                content={
                    "error": "not_found",
                    "detail": f"Session '{session_id}' is not a Claude-native parent.",
                },
            )
        bridge_id = await _claude_native_bridge_id_with_optional_labels(
            server_client=server_client,
            session_id=session_id,
            session_labels=labels,
        )
        try:
            result = await asyncio.to_thread(
                probe_native_subagent_status,
                parent_session_id=session_id,
                bridge_id=bridge_id,
            )
        except NativeSubagentProbeError as exc:
            return JSONResponse(
                status_code=exc.http_status,
                content={"error": exc.code, "detail": exc.detail},
            )
        terminal_registry_for_probe = resource_registry.terminal_registry
        for child in result["children"]:
            if child["status"] != "terminal":
                continue
            child_id = child["server_session_id"]
            has_independent_terminal = (
                terminal_registry_for_probe is not None
                and terminal_registry_for_probe.get(child_id, "claude", "main") is not None
            )
            if (
                process_manager.has_session(child_id)
                or process_manager.has_active_turn(child_id)
                or child_id in _active_turns
                or _native_pane_status.get(child_id) in {"running", "waiting"}
                or has_independent_terminal
            ):
                # The parent evidence proves the original Task/Agent dispatch
                # ended. It cannot terminalize a child the user later resumed
                # as its own conversation/runtime.
                child["status"] = "unverified"
                child["terminal_status"] = None
                child["reason"] = "independent_child_runtime_present"
        return JSONResponse(status_code=200, content={**result, "bridge_id": bridge_id})

    @app.delete("/v1/sessions/{session_id}")
    async def delete_session(session_id: str) -> JSONResponse:
        _pending_codex_releases.pop(session_id, None)
        resource_registry.note_terminal_control_request(session_id, "delete_session")
        _cancel_claude_prompt_waiter(session_id)
        _unknown_sdk_peers(session_id, "runner_session_deleted")
        for key in [key for key in _sdk_peer_attempts if key[0] == session_id]:
            _sdk_peer_attempts.pop(key)
        _session_message_buffers.pop(session_id, None)
        _undelivered_input_reports.pop(session_id, None)
        # Stop initialization before it can recreate resources during teardown.
        init_records = [
            (key, task) for key, task in list(_session_init_tasks.items()) if key[0] == session_id
        ]
        for key, _task in init_records:
            _session_init_tasks.pop(key, None)
        _session_current_init_keys.pop(session_id, None)
        superseded_inits = _session_superseded_init_tasks.pop(session_id, set())
        init_tasks = [task for _key, task in init_records if not task.done()]
        init_tasks.extend(task for task in superseded_inits if not task.done())
        for init_task in init_tasks:
            init_task.cancel()
        if init_tasks:
            # Bound cleanup time; log init failures so resource teardown still runs.
            _finished, pending = await asyncio.wait(
                set(init_tasks), timeout=_SESSION_INIT_CANCEL_TIMEOUT_S
            )
            if pending:
                _logger.warning(
                    "Cancelled session init for %s did not finish within %.0fs",
                    session_id,
                    _SESSION_INIT_CANCEL_TIMEOUT_S,
                )
            for done_task in _finished:
                if not done_task.cancelled() and done_task.exception() is not None:
                    _logger.warning(
                        "Session init for %s failed while being cancelled: %r",
                        session_id,
                        done_task.exception(),
                    )
        await _cancel_subagent_recovery(session_id)
        turn_task = _active_turns.pop(session_id, None)
        if turn_task is not None and isinstance(turn_task, asyncio.Task):
            _log_turn_cancellation_request(session_id, "session_delete")
            turn_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await turn_task
        await mcp_execution_registry.cancel_session(session_id)
        await cancel_session_questions(session_id)
        _session_message_buffers.pop(session_id, None)
        _live_response_id.pop(session_id, None)
        _turn_occurrences.pop(session_id, None)
        _refused_turn_inputs.difference_update(
            [key for key in _refused_turn_inputs if key[0] == session_id]
        )
        # Clear all desync/turn state so a recreated same-id session starts clean.
        _turn_bind_epoch.pop(session_id, None)
        _turn_identities.pop(session_id, None)
        _session_discussion_capabilities.pop(session_id, None)
        _recovery_turn_ids.pop(session_id, None)
        _replay_started_item_ids.pop(session_id, None)
        _recovery_blocked_sessions.discard(session_id)
        _desync_terminalized.pop(session_id, None)
        _desynced_sessions.discard(session_id)
        _required_terminal_exit_errors.pop(session_id, None)
        _clean_terminal_exit_responses.pop(session_id, None)
        _forget_native_pane_status(session_id)
        _session_delete_epochs[session_id] = _session_delete_epochs.get(session_id, 0) + 1
        _external_status_settling_counts.pop(session_id, None)
        _native_recovery_drains.pop(session_id, None)
        _awaiting_native_turn_idle.discard(session_id)
        _pending_rotations.discard(session_id)
        _native_interrupt_runner.clear_pending_interrupt(session_id)
        _ingest_next_seq.pop(session_id, None)
        _ingest_now_serving.pop(session_id, None)
        _turn_pending_ids.pop(session_id, None)
        ingest_cond = _ingest_cond.pop(session_id, None)
        if ingest_cond is not None:
            # Wake waiters on the dropped gate, so a cancelled ticket's
            # retirement sees it gone and ends instead of waiting forever.
            async with ingest_cond:
                ingest_cond.notify_all()
        _codex_terminal_ensure_locks.pop(session_id, None)
        _claude_terminal_ensure_locks.pop(session_id, None)
        _pi_terminal_ensure_locks.pop(session_id, None)
        _cursor_terminal_ensure_locks.pop(session_id, None)
        _kiro_terminal_ensure_locks.pop(session_id, None)
        _antigravity_terminal_ensure_locks.pop(session_id, None)
        _goose_terminal_ensure_locks.pop(session_id, None)
        _qwen_terminal_ensure_locks.pop(session_id, None)
        _kimi_terminal_ensure_locks.pop(session_id, None)
        _hermes_terminal_ensure_locks.pop(session_id, None)
        _repl_terminal_ensure_locks.pop(session_id, None)
        _interrupted_sessions.discard(session_id)
        await _native_runtime.teardown_codex_native_app_server(session_id)
        await _cancel_auto_forwarder_task(session_id)
        # Close any OpenCode server that no forwarder adopted.
        await _native_runtime.teardown_opencode_native_server(session_id)

        if process_manager is not None:
            await process_manager.forward_cancel(session_id)

        queue = _session_event_queues.get(session_id)
        if queue is not None:
            queue.put_nowait(None)

        if process_manager is not None:
            if await process_manager.release(session_id) is False:
                raise RuntimeError("harness subprocess did not exit during CLI release")

        await resource_registry.cleanup_session(session_id)
        _permission_tier_targets.pop(session_id, None)
        _permission_tier_commits.pop(session_id, None)

        await _delete_native_bridge_dirs(
            server_client=server_client,
            session_id=session_id,
        )
        await _native_runtime.teardown_codex_native_app_server(session_id)

        # The SDK harnesses' router is started here (not by a terminal launch
        # path), so this is its only teardown: without it the session leaks an
        # HTTP server, its thread, and a live bearer token on disk.
        from omnigent.runner.subagent_routing import shutdown_session_router

        await asyncio.to_thread(shutdown_session_router, session_id)
        forget_session_routing_class(session_id)

        from omnigent.runner.tool_dispatch import forget_spawn_family

        forget_spawn_family(session_id)
        forget_session_instructions(session_id)

        # Increment before clearing caches so in-flight fills see a changed
        # generation and discard rather than repopulating entries for a dead
        # (or reborn) session.
        _session_cache_generations[session_id] = _session_cache_generations.get(session_id, 0) + 1

        _session_spec_cache.pop(session_id, None)
        _session_spec_start_harness.pop(session_id, None)
        _session_root_spec_cache.pop(session_id, None)
        if spec_workdir_cleanup is not None:
            await spec_workdir_cleanup(session_id)
        _session_harness_overrides.pop(session_id, None)
        _session_skills_cache.pop(session_id, None)
        _session_cursor_model_names.pop(session_id, None)
        _drop_session_claude_launch_config(session_id)
        _session_start_cache.pop(session_id, None)
        _session_workspace_cache.pop(session_id, None)
        _session_worktree_cache.pop(session_id, None)
        _session_snapshot_cache.pop(session_id, None)
        _session_snapshot_locks.pop(session_id, None)
        _session_init_envelopes.pop(session_id, None)
        _session_reasoning_effort.pop(session_id, None)
        _session_peer_messaging_enabled.pop(session_id, None)
        _session_open_enabled.pop(session_id, None)
        _session_allow_terminals.pop(session_id, None)
        _session_global_instructions.pop(session_id, None)
        _session_has_parent.pop(session_id, None)
        _session_instructions_overrides.pop(session_id, None)
        _session_project_code.pop(session_id, None)
        _session_permission_mode.pop(session_id, None)
        _session_acp_mode.pop(session_id, None)
        _session_acp_mode_selection.pop(session_id, None)
        _session_acp_session_id.pop(session_id, None)
        _session_approval_mode.pop(session_id, None)
        _session_service_tier.pop(session_id, None)
        _session_spec_locks.pop(session_id, None)
        _session_fs_registries.pop(session_id, None)
        _session_agent_ids.pop(session_id, None)
        _invalidate_session_builtin_tool_schemas(session_id)
        _session_mcp_tool_schemas.pop(session_id, None)
        _session_mcp_spec_hash.pop(session_id, None)
        _instruction_delivery_warned.pop(session_id, None)
        _session_sub_agent_resolved.pop(session_id, None)
        if _binding := _session_comment_relays.pop(session_id, None):
            _binding.relay.close()
        _session_histories.pop(session_id, None)
        _attachment_restore_pending.discard(session_id)
        _last_server_item_id.pop(session_id, None)
        _session_event_queues.pop(session_id, None)
        _session_inboxes.pop(session_id, None)
        _held_successions.pop(session_id, None)
        for _old_id, _successor_id in list(_succeeded_parents.items()):
            if session_id in (_old_id, _successor_id):
                del _succeeded_parents[_old_id]
        _subagent_recovery_done.discard(session_id)
        _subagent_recovery_locks.pop(session_id, None)
        _subagent_wake_pending.discard(session_id)
        _stranded_wake_parents.discard(session_id)
        _last_rewake_notice.pop(session_id, None)
        _latest_async_results.pop(session_id, None)
        _deferred_async_result_wakes.discard(session_id)
        _session_sub_agent_names.pop(session_id, None)
        unregister_child_session(session_id)
        unregister_subagent_work_for_session(session_id)
        _member_obligations.pop(session_id, None)
        _session_member_entries.pop(session_id, None)
        _member_turn_stamps.pop(session_id, None)
        if filesystem_registry is not None:
            filesystem_registry.unregister_conversation(session_id)
        for _task, evt in _session_async_tasks.pop(session_id, {}).values():
            evt.set()
        for _tmr in _session_timers.pop(session_id, {}).values():
            _tmr.cancel()
        _version_cache.pop(session_id, None)
        stale_resp_ids = [rid for rid, cid in _resp_to_conv.items() if cid == session_id]
        for rid in stale_resp_ids:
            _resp_to_conv.pop(rid, None)

        rotations_started.pop(session_id, None)
        _reset_acp_auto_compact(session_id)

        return JSONResponse(
            status_code=200,
            content={
                "session_id": session_id,
                "object": "session.deleted",
                "deleted": True,
            },
        )

    def _trailing_user_item_id(items: list[_JsonObject]) -> str | None:
        compaction_idx: int | None = None
        for i, item in enumerate(items):
            if item.get("type") == "compaction":
                compaction_idx = i
        remaining = items[compaction_idx + 1 :] if compaction_idx is not None else items
        for item in reversed(remaining):
            if item.get("type") not in _HISTORY_INPUT_ITEM_TYPES:
                continue
            if item.get("type") != "message" or item.get("role", "user") != "user":
                return None
            item_id = item.get("id")
            return item_id if isinstance(item_id, str) and item_id else None
        return None

    def _trailing_nonreplayable_item(items: list[_JsonObject], harness_name: str | None) -> bool:
        """Persisted peer inputs, notices, and workflow controls never start recovery."""
        for item in reversed(items):
            if item.get("type") not in _HISTORY_INPUT_ITEM_TYPES:
                continue
            return (
                item.get("type") == "message"
                and item.get("role", "user") == "user"
                and (
                    bool(item.get("workflow_run_id"))
                    or (
                        (
                            harness_name in {"claude-sdk", "codex", "pi"}
                            or is_acp_harness(harness_name)
                        )
                        and (
                            bool(item.get("runtime_notice"))
                            or (
                                isinstance(item.get("peer_message_id"), str)
                                and bool(item["peer_message_id"])
                            )
                        )
                    )
                )
            )
        return False

    def _forward_of_replayed_item(
        conversation_id: str,
        message_body: _JsonObject,
    ) -> JSONResponse | None:
        replay_item_id = _replay_started_item_ids.get(conversation_id)
        if replay_item_id is None or message_body.get("persisted_item_id") != replay_item_id:
            return None
        _replay_started_item_ids.pop(conversation_id, None)
        _logger.info(
            "post_session_events: dropping forward of item already started "
            "by a replay turn conv=%s item=%s",
            conversation_id,
            replay_item_id,
            extra={"session_id": conversation_id},
        )
        return JSONResponse(
            status_code=202,
            content={
                "status": "already_started",
                "detail": "A replay turn already started this message.",
            },
        )

    async def _persist_cancellation_items(
        conv_id: str,
        items: list[_JsonObject],
    ) -> None:
        import uuid as _uuid

        response_id = f"cancel_{_uuid.uuid4().hex}"
        for item in items:
            item_type = item.get("type", "message")
            item_data = {k: v for k, v in item.items() if k != "type"}
            try:
                await server_client.post(
                    f"/v1/sessions/{conv_id}/events",
                    json={
                        "type": "external_conversation_item",
                        "data": {
                            "item_type": item_type,
                            "item_data": item_data,
                            "response_id": response_id,
                        },
                    },
                    timeout=10.0,
                )
            except (httpx.HTTPError, RuntimeError):
                _logger.warning(
                    "Failed to persist cancellation item for %s: %s",
                    conv_id,
                    item_type,
                    exc_info=True,
                    extra={"session_id": conv_id},
                )

    async def _is_mirrored_claude_agent_tool_child(conv_id: str) -> bool:
        """
        Return whether *conv_id* is a mirrored Claude Agent-tool sub-agent.

        Claude Code's forwarder mirrors each of its own Agent-tool sub-agents
        as an Omnigent child session labelled
        ``CLAUDE_NATIVE_CODING_AGENT.subagent_wrapper_label`` and hands the
        result back to the parent natively inside the parent's transcript. The
        runner must not enqueue an inbox entry and wake notice on top of that
        hand-back. A work entry already registered means an Omnigent-tool
        dispatch owns the delivery, and a failed or unlabelled snapshot keeps
        today's delivery behaviour.

        :param conv_id: The child session id, e.g. ``"conv_child123"``.
        :returns: ``True`` when the child is a Claude Agent-tool mirror with
            no runner-registered work entry.
        """
        if get_subagent_work(conv_id) is not None:
            return False
        try:
            snapshot = await _session_snapshot(conv_id)
        except Exception:  # noqa: BLE001 — best-effort; keep today's delivery
            return False
        return (
            snapshot.ok
            and snapshot.wrapper_label == CLAUDE_NATIVE_CODING_AGENT.subagent_wrapper_label
        )

    def _note_session_harness_override(conv_id: str, harness_override: str | None) -> bool:
        """Record the harness a session was forwarded, so reads match the run.

        A routed child arrives with ``harness_override`` naming a harness its
        (sub-)agent spec never declared — Smart Routing picks it on the first
        message. The ``"auto"`` sentinel is not a harness, so it is ignored.

        :param conv_id: Session/conversation id, e.g. ``"conv_child456"``.
        :param harness_override: The forwarded override, e.g. ``"codex"``.
        :returns: Whether changing the target retired the effective spec cache.
        """
        if not harness_override or harness_override == "auto":
            return False
        if _session_harness_overrides.get(conv_id) == harness_override:
            return False
        _session_spec_cache.pop(conv_id, None)
        _session_spec_start_harness.pop(conv_id, None)
        _session_cache_generations[conv_id] = _session_cache_generation(conv_id) + 1
        _session_harness_overrides[conv_id] = harness_override
        return True

    def _session_harness_name(conv_id: str, *, spec: AgentSpec | None = None) -> str | None:
        # The override wins: a routed session runs the harness the server
        # pinned, not the one its spec declares. Reading the spec here left a
        # sub-agent whose spec says ``claude-native`` looking native while it
        # actually ran ``claude-sdk``, so its completion was never pushed to
        # the parent inbox (the native path that owes it never ran).
        snapshot = _session_snapshot_cache.get(conv_id)
        override = _session_harness_overrides.get(conv_id) or (
            snapshot.harness if snapshot is not None else None
        )
        if override and override != "auto":
            return canonicalize_harness(override) or override
        entry = spec if spec is not None else _session_spec_cache.get(conv_id)
        if entry is None:
            return None
        h = entry.executor.config.get("harness") or entry.executor.type
        return canonicalize_harness(h) or h

    def _native_turn_outcome_is_forwarder_confirmed(conv_id: str) -> bool:
        """Whether this session's forwarder distinguishes finished from aborted turns."""
        agent = native_coding_agent_for_harness(_session_harness_name(conv_id))
        return agent is not None and agent.key in _TURN_OUTCOME_CONFIRMING_NATIVE_AGENTS

    def _agy_observed_running(conv_id: str) -> bool:
        edge = resource_registry.published_status_edge(conv_id)
        return edge is not None and edge[0] in _IN_FLIGHT_SESSION_STATUSES

    def _publish_turn_status(
        conv_id: str,
        status: str,
        error: Mapping[str, object] | None = None,
        *,
        source_error: Mapping[str, object] | None = None,
        response_id: str | None = None,
        input_identity: Mapping[str, object] | None = None,
    ) -> None:
        if status == "running":
            # A new turn pulls any backed-off native idle watcher back to the
            # base cadence so session status tracks the turn, not a slow poll.
            resource_registry.wake_session_terminal_watchers(conv_id)
        if status == "waiting" and not (
            _server_version is not None and _version_supports_waiting_status(_server_version)
        ):
            status = "running"
        harness = _session_harness_name(conv_id)
        if status != "failed" and harness in {
            "claude-native",
            "pi-native",
            "cursor-native",
            "kiro-native",
            "goose-native",
            "qwen-native",
            "kimi-native",
            "hermes-native",
        }:
            return
        if status == "idle" and harness in {"codex-native", "antigravity-native"}:
            return
        event: _JsonObject = {"type": "session.status", "status": status}
        if error is not None:
            event["error"] = error
        if response_id is not None:
            # Name the turn this edge closes. The web UI already rendered the
            # response's own terminal error; the id lets it recognise this edge
            # as the same failure instead of adding a second card.
            event["response_id"] = response_id
        identities = input_attributes(input_identity)
        if "delivery_attempt_id" in identities:
            event.update(identities)
            if error is not None and source_error is not None:
                event["error"] = {
                    **error,
                    **{
                        key: source_error[key]
                        for key in ("undelivered", "title", "cause", "remediation")
                        if key in source_error
                    },
                }
        if status == "failed":
            source = source_error if source_error is not None else (error or {})
            dimensions: dict[str, str] = {}
            for key in ("code", "type", "status"):
                value = source.get(key)
                if (isinstance(value, int) and not isinstance(value, bool)) or (
                    isinstance(value, str) and re.fullmatch(r"[\w.:-]{1,128}", value)
                ):
                    dimensions[f"source_{key}"] = str(value)
            # Canonical broken-turn signal: every failed turn shown in the UI
            # funnels through here, so log once at ERROR for the dashboard.
            _logger.error(
                "turn surfaced to UI as failed for %s (harness=%s): %s",
                conv_id,
                harness,
                error,
                extra=debug_event(
                    "runner_turn_failed",
                    session_id=conv_id,
                    harness=harness,
                    response_id=response_id,
                    **failure_log_attributes(source.get("failure_context")),
                    **dimensions,
                ),
            )
        _publish_event(conv_id, event)

    def _is_native_harness(conv_id: str) -> bool:
        return is_native_harness(_session_harness_name(conv_id))

    async def _codex_native_bridge_state_and_dir_for_session(
        conv_id: str,
        *,
        action: str,
        missing_state_log_level: int = logging.WARNING,
    ) -> tuple[CodexNativeBridgeState | None, Path]:
        # Resolve the directory and read its state from one label lookup, so a
        # caller clearing or idling the bridge acts on the same one the state
        # came from; a second lookup can fall back to conv id and pick another.
        from omnigent.harnesses.codex_native.bridge import read_bridge_state

        bridge_dir = await _codex_native_bridge_dir_for_session(conv_id)
        state = read_bridge_state(bridge_dir)
        if state is None:
            _logger.log(
                missing_state_log_level,
                "Codex-native %s skipped for %s: no bridge state.",
                action,
                conv_id,
            )
            return None, bridge_dir
        if (
            state.session_id != conv_id
            or _native_runtime._codex_bridge_registered_to_other_session(bridge_dir, conv_id)
        ):
            _logger.warning(
                "Codex-native %s skipped for %s: bridge has a different owner.",
                action,
                conv_id,
            )
            return None, bridge_dir
        return state, bridge_dir

    async def _codex_native_bridge_state_for_session(
        conv_id: str,
        *,
        action: str,
        missing_state_log_level: int = logging.WARNING,
    ) -> CodexNativeBridgeState | None:
        state, _ = await _codex_native_bridge_state_and_dir_for_session(
            conv_id, action=action, missing_state_log_level=missing_state_log_level
        )
        return state

    async def _codex_pane_status_is_stale(conv_id: str) -> bool:
        """
        Report whether a Codex-native session is marked in flight while nothing runs.

        Only Codex's turn edges close that status, so a lost terminal edge leaves it
        set after Codex and the runner have finished every turn.

        :param conv_id: Session to check.
        :returns: ``True`` when the status is in flight but Codex runs no turn, shell
            command or helper turn and the runner holds no turn for the session.
        """
        if (
            _session_harness_name(conv_id) != _CODEX_NATIVE_HARNESS
            or conv_id in _active_turns
            or _native_pane_status.get(conv_id) not in _IN_FLIGHT_SESSION_STATUSES
        ):
            return False
        from omnigent.harnesses.codex_native.bridge import read_active_child_turns

        try:
            state, bridge_dir = await _codex_native_bridge_state_and_dir_for_session(
                conv_id, action="stale status check", missing_state_log_level=logging.DEBUG
            )
            child_turns = read_active_child_turns(bridge_dir) if state is not None else {}
        except (OSError, RuntimeError, ValueError):
            return False
        if (
            state is None
            or state.active_turn_id is not None
            or state.active_shell_turn_id is not None
            or child_turns
        ):
            return False
        return (
            conv_id not in _active_turns
            and _native_pane_status.get(conv_id) in _IN_FLIGHT_SESSION_STATUSES
        )

    async def _codex_native_bridge_dir_for_session(conv_id: str) -> Path:
        """
        Bridge directory for a codex-native session.

        Prefer the runner's latest launch directory, then the bridge id label.

        :param conv_id: Conversation id, e.g. ``"conv_abc123"``.
        :returns: The session's bridge directory.
        """
        from omnigent.harnesses.codex_native.bridge import CODEX_NATIVE_BRIDGE_ID_LABEL_KEY

        labels = await _session_labels_for_runner_spawn(
            server_client=server_client,
            session_id=conv_id,
        )
        bridge_id = labels.get(CODEX_NATIVE_BRIDGE_ID_LABEL_KEY)
        return _native_runtime.codex_native_bridge_dir(conv_id, bridge_id=bridge_id)

    def _codex_goal_bridge_is_inactive(conv_id: str, state: CodexNativeBridgeState) -> bool:
        """Recognize an unloaded bridge without a recorded startup failure."""
        from omnigent.harnesses.codex_native.bridge import (
            bridge_dir_for_codex_home,
            read_bridge_startup_error,
            read_bridge_state,
        )

        registry = resource_registry.terminal_registry
        if (
            registry is None
            or registry.get(conv_id, "codex", "main") is not None
            or conv_id in _native_runtime._AUTO_CODEX_APP_SERVERS
        ):
            return False
        bridge_dir = bridge_dir_for_codex_home(Path(state.codex_home))
        return (
            read_bridge_state(bridge_dir) == state
            and read_bridge_startup_error(bridge_dir) is None
        )

    codex_goal_runner = CodexGoalRunner(
        bridge_state_for_session=_codex_native_bridge_state_for_session,
        client_safe_error_detail=_client_safe_error_detail,
        logger=_logger,
        bridge_is_inactive=_codex_goal_bridge_is_inactive,
    )

    def _note_keep_warm_activity(conversation_id: str) -> None:
        """Re-arm both runner idle clocks for a keep-warm control (every control, any outcome)."""
        pane_reaper = getattr(app.state, "native_pane_reaper", None)
        if pane_reaper is not None:
            pane_reaper.note_activity(conversation_id)
        if process_manager is not None:
            process_manager.note_activity(conversation_id)

    def _keep_warm_receipt(attempt_id: str, *, outcome: str, reason: str | None) -> dict[str, Any]:
        """Build one normalized keep-warm receipt with no usage fields."""
        return {
            "attempt_id": attempt_id,
            "outcome": outcome,
            "reason": reason,
            "input_total": None,
            "cache_read": None,
            "cache_write": None,
            "cost_usd": None,
            "estimated": False,
        }

    from omnigent.native.native_cost_popup import _tmux_last_client_input

    # A human driving the session's pane this recently skips the ping —
    # the native pane reaper's own evidence window.
    _KEEP_WARM_USER_ACTIVE_WINDOW_S = 60.0
    _KEEP_WARM_LOG_REASONS = frozenset(
        {
            "tmux_metadata",
            "native_status",
            "composer_unreadable",
            "query_budget",
            "client_activity",
            "card",
            "unknown",
            "busy",
            "preempted",
            "composer_draft",
            "composer_changed",
            "user_active",
            "no_live_client",
            "btw_unavailable",
            "dismiss_failed",
            "aborted",
            "tool_attempt",
            "timeout",
            "harness_error",
            "unsupported",
        }
    )

    async def _keep_warm_pane_user_active(conversation_id: str) -> bool | None:
        """
        Human-at-the-pane evidence for one keep-warm ping.

        The same disjunction the native pane reaper's busy check uses:
        a regular tmux client took input within the window, or the web
        attach bridge stamped an interaction on the pane's terminal
        instance. ``None`` when the conversation's pane tracker or the
        tmux client-activity query can't be read — the caller treats
        that as "can't establish unattended", never as "no activity".
        """
        registry = resource_registry.terminal_registry if resource_registry is not None else None
        if registry is None or not hasattr(registry, "native_panes"):
            return None
        pane = next(
            (
                (name, socket_path)
                for conv_id, name, socket_path in registry.native_panes()
                if conv_id == conversation_id
            ),
            None,
        )
        if pane is None:
            return None
        name, socket_path = pane
        readable, input_at = await asyncio.to_thread(
            _tmux_last_client_input, str(socket_path), "main"
        )
        if not readable:
            return None
        if input_at is not None and time.time() - input_at < _KEEP_WARM_USER_ACTIVE_WINDOW_S:
            return True
        instance = registry.get(conversation_id, name, "main")
        if instance is None:
            return None
        return instance.client_interaction_within(_KEEP_WARM_USER_ACTIVE_WINDOW_S)

    async def _run_keep_warm_ping(
        conversation_id: str,
        *,
        attempt_id: str,
        family: Any,
        harness: Any,
        card: bool,
    ) -> None:
        """
        Forward one keep-warm ping to the live harness and report the receipt.

        The runner only gates, forwards and reports; the harness runs
        the channel. Gates, in order: a pending synchronous prompt
        (``card``), then human-at-the-pane evidence (``user_active``;
        an unreadable tracker is ``unknown``, never "no activity"). The
        pane gate only applies to native harnesses — an SDK harness has
        no pane to watch, so its ping skips the check instead of
        answering ``unknown``. A ping never spawns a harness subprocess —
        ``get_client(..., "any")`` only reuses a live one. The receipt
        goes to the server as an ``external_keep_warm_receipt`` event (no
        conversation item), best-effort: the server's own attempt
        timeout settles a receipt that never arrives. While the ping is
        in flight (plus a short grace), the conversation's own
        running/"dialog open" status edge is the ping's /btw overlay, so
        ``_publish_session_status`` holds it — otherwise the sweeper
        reads the overlay as a new real turn and the episode cap never
        lands. Accepted residual: a person's own dialog-open edge that
        arrives inside the grace is not published until the session's
        next status change (no real busy edge is ever held: busy edges
        carry no "dialog open").
        """
        receipt: dict[str, Any]
        if card:
            receipt = _keep_warm_receipt(attempt_id, outcome="skipped", reason="card")
        elif process_manager is None:
            receipt = _keep_warm_receipt(attempt_id, outcome="skipped", reason="no_live_client")
        else:
            if isinstance(harness, str) and harness and not is_native_harness(harness):
                # SDK harness: no pane exists to watch — the human gate is
                # vacuous, never "unknown".
                user_active = False
            else:
                user_active = await _keep_warm_pane_user_active(conversation_id)
            if user_active is None:
                receipt = _keep_warm_receipt(attempt_id, outcome="skipped", reason="unknown")
            elif user_active:
                receipt = _keep_warm_receipt(attempt_id, outcome="skipped", reason="user_active")
            else:
                try:
                    harness_client = await process_manager.get_client(conversation_id, "any")
                except NoLiveHarnessError:
                    receipt = _keep_warm_receipt(
                        attempt_id, outcome="skipped", reason="no_live_client"
                    )
                except RuntimeError:
                    receipt = _keep_warm_receipt(
                        attempt_id, outcome="failed", reason="harness_error"
                    )
                else:
                    _keep_warm_status_hold[conversation_id] = math.inf
                    try:
                        resp = await harness_client.post(
                            f"/v1/sessions/{conversation_id}/events",
                            json={"type": "keep_warm", "attempt_id": attempt_id, "family": family},
                            # Must exceed every harness channel's own ping budget
                            # (90 s): the channel's deadline, not this client cut,
                            # decides a slow ping's outcome.
                            timeout=120.0,
                        )
                        payload: Any = resp.json() if resp.status_code == 200 else None
                    except httpx.TimeoutException:
                        receipt = _keep_warm_receipt(
                            attempt_id,
                            outcome="failed",
                            reason="dismiss_failed" if harness == "claude-native" else "timeout",
                        )
                    except Exception:  # noqa: BLE001 — any transport/parse failure is one failed ping
                        receipt = _keep_warm_receipt(
                            attempt_id,
                            outcome="failed",
                            reason="dismiss_failed"
                            if harness == "claude-native"
                            else "harness_error",
                        )
                    else:
                        if isinstance(payload, dict) and (
                            harness != "claude-native"
                            or payload.get("outcome") in ("ok", "skipped", "failed")
                        ):
                            # The runner owns the attempt id; the server settles by it.
                            payload["attempt_id"] = attempt_id
                            receipt = payload
                        else:
                            receipt = _keep_warm_receipt(
                                attempt_id,
                                outcome="failed",
                                reason="dismiss_failed"
                                if harness == "claude-native"
                                else "harness_error",
                            )
                    finally:
                        _keep_warm_status_hold[conversation_id] = (
                            time.monotonic() + _KEEP_WARM_STATUS_GRACE_S
                        )
        reason = receipt.get("reason")
        _logger.info(
            "keep-warm attempt session=%s attempt=%s family=%s outcome=%s reason=%s",
            conversation_id,
            attempt_id,
            family if family in ("claude", "codex", "antigravity") else "unknown",
            receipt.get("outcome")
            if receipt.get("outcome") in ("ok", "skipped", "failed")
            else "unknown",
            reason if isinstance(reason, str) and reason in _KEEP_WARM_LOG_REASONS else "none",
        )
        try:
            await server_client.post(
                f"/v1/sessions/{conversation_id}/events",
                json={"type": "external_keep_warm_receipt", "data": receipt},
                timeout=10.0,
            )
        except Exception:
            _logger.warning(
                "keep-warm: receipt delivery to the server failed",
                exc_info=True,
                extra={"session_id": conversation_id},
            )

    async def _create_pi_rotation_successor(conv_id: str, snapshot: dict[str, Any]) -> str:
        """Prepare the source's durable successor and initialize its runner inbox."""
        runner_id = snapshot.get("runner_id")
        if not isinstance(runner_id, str) or not runner_id:
            raise ValueError("Pi rotation source has no runner")
        created = await server_client.post(
            f"/v1/sessions/{urllib.parse.quote(conv_id, safe='')}/successor", timeout=30.0
        )
        created.raise_for_status()
        payload = created.json()
        successor_id = payload.get("id") if isinstance(payload, dict) else None
        if not isinstance(successor_id, str) or not successor_id:
            raise ValueError("Pi rotation create response has no session id")
        bound = await server_client.patch(
            f"/v1/sessions/{urllib.parse.quote(successor_id, safe='')}",
            json={"runner_id": runner_id},
            timeout=30.0,
        )
        bound.raise_for_status()
        return successor_id

    async def _handle_antigravity_native_clear(conv_id: str) -> Response:
        from omnigent.harnesses.antigravity_native.bridge import (
            ANTIGRAVITY_NATIVE_BRIDGE_ID_LABEL_KEY,
            bridge_dir_for_bridge_id,
        )
        from omnigent.harnesses.antigravity_native.reader import (
            AntigravityClearError,
            clear_session,
        )

        try:
            snapshot = await server_client.get(
                f"/v1/sessions/{urllib.parse.quote(conv_id, safe='')}",
                params=_SESSION_METADATA_PARAMS,
            )
            snapshot.raise_for_status()
            labels = snapshot.json().get("labels", {})
            bridge_id = labels.get(ANTIGRAVITY_NATIVE_BRIDGE_ID_LABEL_KEY) or conv_id
            successor = await clear_session(
                client=server_client,
                old_session_id=conv_id,
                bridge_dir=bridge_dir_for_bridge_id(bridge_id),
            )
        except (httpx.HTTPError, OSError, RuntimeError, ValueError) as exc:
            detail = (
                str(exc)
                if isinstance(exc, AntigravityClearError)
                else _client_safe_error_detail(exc, context="antigravity-native clear")
            )
            # Idle rotation has no HTTP consumer: persist the same failure there.
            try:
                await server_client.post(
                    f"/v1/sessions/{urllib.parse.quote(conv_id, safe='')}/events",
                    json={
                        "type": "external_conversation_item",
                        "data": {
                            "item_type": "error",
                            "item_data": {
                                "source": "harness",
                                "code": "antigravity_native_clear_failed",
                                "message": detail,
                            },
                        },
                    },
                )
            except httpx.HTTPError:
                _logger.warning(
                    "Could not persist agy clear failure for %s", conv_id, exc_info=True
                )
            return JSONResponse(
                status_code=503,
                content={"error": "antigravity_native_clear_failed", "detail": detail},
            )
        return JSONResponse(content={"successor_id": successor})

    async def _rotate_session(
        conv_id: str,
        *,
        require_label: bool = True,
        recovery: bool = False,
        expected_revision: str | None = None,
        expected_attempt: str | None = None,
    ) -> str:
        """Type ``/clear`` for a session whose handover asked for rotation.

        The server is the source of truth: a session archived (or rotated)
        since the request must not be cleared again, and the label is the
        request's durable record. The server may re-trigger a lost arm through
        the guarded executor; failures leave the durable request intact.
        """
        from omnigent.server.auto_rotation import (
            ATTEMPT_LABEL_KEY,
            DRAFT_LABEL_KEY,
            FAILED_ATTEMPT_LABEL_KEY,
            INJECTED_ATTEMPT_LABEL_KEY,
            INJECTED_REVISION_LABEL_KEY,
            rotation_attempt,
        )
        from omnigent.stores.conversation_store import ROTATE_REQUESTED_LABEL_KEY

        try:
            resp = await server_client.get(
                f"/v1/sessions/{urllib.parse.quote(conv_id, safe='')}",
                params=_SESSION_METADATA_PARAMS,
                timeout=10.0,
            )
        except Exception:
            _logger.warning(
                "Pending rotation could not read session %s",
                conv_id,
                exc_info=True,
                extra={"session_id": conv_id},
            )
            return "not_requested"
        if resp.status_code != 200:
            _logger.warning(
                "Pending rotation read of session %s returned %d",
                conv_id,
                resp.status_code,
                extra={"session_id": conv_id},
            )
            return "not_requested"
        try:
            snapshot = resp.json()
        except ValueError:
            return "not_requested"
        if not isinstance(snapshot, dict):
            return "not_requested"
        harness = snapshot.get("harness") or _session_harness_name(conv_id)
        labels = snapshot.get("labels")
        if not isinstance(labels, dict):
            if require_label:
                return "not_requested"
            labels = {}
        if require_label and (
            conv_id in _succeeded_parents
            or (isinstance(labels, dict) and labels.get("omnigent.succeeded_by"))
        ):
            rotations_started.pop(conv_id, None)
            return "superseded"
        if require_label and snapshot.get("archived") is True:
            rotations_started.pop(conv_id, None)
            return "not_requested"
        if require_label and isinstance(labels, dict):
            revision = snapshot.get("archive_revision")
            if (
                type(revision) is not int
                or revision < 0
                or labels.get(ROTATE_REQUESTED_LABEL_KEY) != str(revision)
                or (expected_revision is not None and expected_revision != str(revision))
            ):
                return "not_requested"
            attempt = rotation_attempt(labels, revision)
            if expected_attempt is not None and expected_attempt != attempt:
                return "not_requested"
            if labels.get(DRAFT_LABEL_KEY):
                return "draft_may_remain"
            if labels.get(FAILED_ATTEMPT_LABEL_KEY) == attempt:
                return "unconfirmed"
            started = rotations_started.get(conv_id)
            if started is not None:
                if int(started[0].split(":", 1)[0]) > revision:
                    return "superseded"
                if started[0] == attempt:
                    return started[1]
            if labels.get(INJECTED_ATTEMPT_LABEL_KEY) == attempt:
                return "unconfirmed"
            injected = labels.get(INJECTED_REVISION_LABEL_KEY)
            if isinstance(injected, str) and injected.isascii() and injected.isdecimal():
                if not labels.get(ATTEMPT_LABEL_KEY) and int(injected) >= revision:
                    return "unconfirmed"
        completed_subprocess_source = (
            harness in {"pi", "ag-acp"}
            and isinstance(labels, dict)
            and isinstance(labels.get("omnigent.succeeded_by"), str)
        )
        if snapshot.get("parent_session_id"):
            if not require_label:
                harness_label = "Pi" if harness == "pi" else str(harness or "session")
                raise HTTPException(409, f"Only a top-level {harness_label} session can rotate")
            return "not_requested"
        if snapshot.get("archived") is True and not completed_subprocess_source:
            return "not_requested"
        if require_label and (
            not isinstance(labels, dict) or not labels.get(ROTATE_REQUESTED_LABEL_KEY)
        ):
            return "not_requested"
        if recovery:
            try:
                status_response = await server_client.get(
                    f"/v1/sessions/{urllib.parse.quote(conv_id, safe='')}/auto-rotation",
                    timeout=10.0,
                )
                status_response.raise_for_status()
                status = status_response.json()
                if (
                    not isinstance(status, dict)
                    or status.get("enabled") is not True
                    or status.get("eligible") is not True
                    or status.get("rotation_pending") is not True
                ):
                    return "not_requested"
            except Exception:
                _logger.warning(
                    "Could not revalidate rotation recovery for %s", conv_id, exc_info=True
                )
                return "not_requested"
        if require_label and _rotation_session_busy(conv_id):
            return "busy"
        if require_label:
            try:
                claim = await server_client.post(
                    f"/v1/sessions/{urllib.parse.quote(conv_id, safe='')}/handover/injection",
                    json={
                        "archive_revision": str(snapshot["archive_revision"]),
                        "injection_started_at": str(time.time_ns() // 1_000_000),
                        "attempt": labels.get(ATTEMPT_LABEL_KEY, "")
                        if isinstance(labels, dict)
                        else "",
                    },
                    timeout=10.0,
                )
                claim.raise_for_status()
                outcome = claim.json().get("status")
                if outcome != "claimed":
                    return (
                        outcome
                        if outcome in {"unconfirmed", "draft_may_remain"}
                        else "not_requested"
                    )
            except Exception:
                _logger.warning(
                    "Could not persist rotation injection for %s", conv_id, exc_info=True
                )
                return "not_requested"
            rotations_started[conv_id] = (
                rotation_attempt(labels, snapshot["archive_revision"]),
                "unconfirmed",
            )
            if _rotation_session_busy(conv_id):
                return await _release_rotation_claim(conv_id, snapshot["archive_revision"], labels)
        try:
            if harness == "claude-native":
                response = await _handle_claude_native_slash_command(
                    conv_id,
                    "/clear",
                    error_code="claude_native_clear_failed",
                    context="claude-native clear",
                    lifecycle_locked=require_label,
                )
            elif harness == "codex-native":
                response = await _handle_codex_native_slash_command(
                    conv_id,
                    "/clear",
                    error_code="codex_native_clear_failed",
                    context="codex-native clear",
                )
            elif harness == "antigravity-native":
                response = await _handle_antigravity_native_clear(conv_id)
            elif harness == "pi-native":
                response = await _handle_codex_native_slash_command(
                    conv_id,
                    "/new",
                    error_code="pi_native_new_failed",
                    context="pi-native new",
                    terminal_name="pi",
                )
            elif harness in {"pi", "ag-acp"}:
                if process_manager is None:
                    if require_label:
                        await _release_rotation_claim(
                            conv_id, snapshot["archive_revision"], labels
                        )
                    raise RuntimeError(f"{harness} runner has no process manager")
                try:
                    successor_id = await _create_pi_rotation_successor(conv_id, snapshot)
                except Exception:
                    if require_label:
                        await _release_rotation_claim(
                            conv_id, snapshot["archive_revision"], labels
                        )
                    raise
                try:
                    succession = await server_client.post(
                        f"/v1/sessions/{urllib.parse.quote(conv_id, safe='')}/succession",
                        json={"target_session_id": successor_id, "allow_empty": True},
                        timeout=30.0,
                    )
                    succession.raise_for_status()
                    succession_body = succession.json()
                    if not isinstance(succession_body, dict):
                        raise ValueError("Invalid succession response payload")
                except Exception:
                    if require_label:
                        try:
                            recheck = await server_client.get(
                                f"/v1/sessions/{urllib.parse.quote(conv_id, safe='')}",
                                params=_SESSION_METADATA_PARAMS,
                                timeout=10.0,
                            )
                            recheck.raise_for_status()
                            recheck_body = recheck.json()
                            recheck_labels = (
                                recheck_body.get("labels")
                                if isinstance(recheck_body, dict)
                                else None
                            )
                            if isinstance(recheck_body, dict) and (
                                recheck_body.get("archived") is True
                                or (
                                    isinstance(recheck_labels, dict)
                                    and recheck_labels.get("omnigent.succeeded_by")
                                )
                            ):
                                await process_manager.release(conv_id)
                                rotations_started.pop(conv_id, None)
                                return "superseded"
                            await _release_rotation_claim(
                                conv_id, snapshot["archive_revision"], labels
                            )
                        except Exception:
                            _logger.warning(
                                "Could not reconcile %s succession failure for %s",
                                harness,
                                conv_id,
                                exc_info=True,
                            )
                    raise
                if succession_body.get("status") == "retired":
                    if require_label:
                        _logger.warning("%s succession retired for session %s", harness, conv_id)
                        return "not_requested"
                    raise HTTPException(
                        409,
                        {
                            "error": "succession_retired",
                            "successor_id": succession_body.get("successor_id"),
                        },
                    )
                if succession_body.get("status") != "done":
                    if require_label:
                        await _release_rotation_claim(
                            conv_id, snapshot["archive_revision"], labels
                        )
                    return "not_requested"
                await process_manager.release(conv_id)
                if require_label and conv_id not in _succeeded_parents:
                    rotations_started[conv_id] = (
                        rotation_attempt(labels, snapshot["archive_revision"]),
                        "unconfirmed",
                    )
                return "started"
            else:
                _logger.warning(
                    "Pending rotation: unsupported harness %r for session %s",
                    harness,
                    conv_id,
                    extra={"session_id": conv_id},
                )
                return "not_requested"
        except HTTPException:
            raise
        except Exception:
            _logger.warning(
                "Pending rotation /clear failed for session %s",
                conv_id,
                exc_info=True,
                extra={"session_id": conv_id},
            )
            return "not_requested"
        result = (
            json.loads(bytes(response.body))
            if require_label and isinstance(response, JSONResponse)
            else {}
        )
        if result.get("rotation_busy") is True:
            _logger.info(
                "Pending rotation for session %s waits for an idle moment",
                conv_id,
                extra={"session_id": conv_id},
            )
            return await _release_rotation_claim(conv_id, snapshot["archive_revision"], labels)
        if response.status_code >= 400:
            _logger.warning(
                "Pending rotation /clear was refused for session %s (status %d)",
                conv_id,
                response.status_code,
                extra={"session_id": conv_id},
            )
        if require_label:
            confirmed_clean = response.status_code < 400 or (
                result.get("rotation_unconfirmed") is True
                and result.get("draft_may_remain") is False
            )
            draft = not confirmed_clean
            outcome = "draft_may_remain" if draft else "unconfirmed"
            if conv_id not in _succeeded_parents:
                rotations_started[conv_id] = (
                    rotation_attempt(labels, snapshot["archive_revision"]),
                    outcome,
                )
            # The claim blocks input until the keyboard boundary proves it clean.
            receipt = await server_client.post(
                f"/v1/sessions/{urllib.parse.quote(conv_id, safe='')}/handover/injection",
                json={
                    "archive_revision": str(snapshot["archive_revision"]),
                    "attempt": labels.get(ATTEMPT_LABEL_KEY, ""),
                    "draft_may_remain" if draft else "input_cleared": "true",
                },
                timeout=10.0,
            )
            receipt.raise_for_status()
            if result.get("rotation_unconfirmed") is True:
                return outcome
        return "started" if response.status_code < 400 else "not_requested"

    async def _release_rotation_claim(conv_id: str, revision: int, labels: dict[str, Any]) -> str:
        """Hand back a claim whose command was never typed; ``busy`` only once confirmed."""
        from omnigent.server.auto_rotation import ATTEMPT_LABEL_KEY

        try:
            response = await server_client.post(
                f"/v1/sessions/{urllib.parse.quote(conv_id, safe='')}/handover/injection",
                json={
                    "archive_revision": str(revision),
                    "attempt": labels.get(ATTEMPT_LABEL_KEY, ""),
                    "released": "true",
                },
                timeout=10.0,
            )
            response.raise_for_status()
            released = response.json().get("status") == "released"
        except Exception:
            _logger.warning(
                "Could not release rotation claim for %s",
                conv_id,
                exc_info=True,
                extra={"session_id": conv_id},
            )
            released = False
        # Nothing was typed, so the server's labels alone decide the next attempt.
        rotations_started.pop(conv_id, None)
        # Unconfirmed, the server may still hold the claim and its draft fence.
        return "busy" if released else "draft_may_remain"

    rotations_in_flight: set[str] = set()
    # Keep only the newest injected revision for each live session. An absent
    # succession receipt cannot prove it is safe to inject that command again.
    rotations_started: dict[str, tuple[str, str]] = {}

    def _rotation_session_busy(conv_id: str) -> bool:
        return (
            conv_id in _active_turns
            or (process_manager is not None and process_manager.has_active_turn(conv_id))
            or _native_turn_in_flight(conv_id)
        )

    async def _execute_pending_rotation(
        conv_id: str,
        *,
        require_label: bool = True,
        recovery: bool = False,
        expected_revision: str | None = None,
        expected_attempt: str | None = None,
    ) -> str:
        if require_label and conv_id in _succeeded_parents:
            return "superseded"
        if conv_id in rotations_in_flight:
            return "in_flight"
        rotations_in_flight.add(conv_id)
        try:
            if require_label:
                if _rotation_session_busy(conv_id):
                    return "busy"
                # Turn streams acquire this lifecycle lock shared before using
                # the runtime. No new stream can start during validation/injection.
                async with _cli_runtime_lock(conv_id).exclusive():
                    return await _rotate_session(
                        conv_id,
                        recovery=recovery,
                        expected_revision=expected_revision,
                        expected_attempt=expected_attempt,
                    )
            return await _rotate_session(
                conv_id,
                require_label=require_label,
                recovery=recovery,
                expected_revision=expected_revision,
                expected_attempt=expected_attempt,
            )
        except HTTPException:
            raise
        except Exception:
            _logger.warning("Pending rotation failed for %s", conv_id, exc_info=True)
            return "not_requested"
        finally:
            rotations_in_flight.discard(conv_id)

    async def _run_pending_rotation(conv_id: str, *, require_label: bool = True) -> bool:
        return await _execute_pending_rotation(conv_id, require_label=require_label) == "started"

    @app.post("/v1/sessions/{session_id}/pending-rotation")
    async def pending_rotation(
        session_id: str, body: dict[str, str] | None = None
    ) -> dict[str, str]:
        return {
            "status": await _execute_pending_rotation(
                session_id,
                recovery=True,
                expected_revision=(body or {}).get("archive_revision"),
                expected_attempt=(body or {}).get("attempt"),
            )
        }

    def _schedule_pending_rotation(session_id: str) -> bool:
        """Consume an armed rotation at the session's native idle edge."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return False
        if not pop_pending_rotation(session_id):
            return False
        task = loop.create_task(_run_pending_rotation(session_id))
        task.add_done_callback(_background_tasks.discard)
        _background_tasks.add(task)
        return True

    def _is_acp_auto_compact_body(body: Mapping[str, object] | None) -> bool:
        return isinstance(body, Mapping) and body.get("_acp_auto_compact") is True

    def _is_compact_turn_body(body: Mapping[str, object] | None) -> bool:
        if not isinstance(body, Mapping):
            return False
        if _is_acp_auto_compact_body(body) or _is_sdk_compact_body(dict(body)):
            return True
        content = body.get("content")
        text: str | None = None
        if isinstance(content, str):
            text = content
        elif isinstance(content, list) and len(content) == 1 and isinstance(content[0], dict):
            part = content[0]
            if part.get("type") == "input_text" and isinstance(part.get("text"), str):
                text = part["text"]
        if text is None:
            return False
        stripped = text.strip()
        return bool(stripped) and stripped.split(None, 1)[0].lower() == "/compact"

    def _reset_acp_auto_compact(session_id: str) -> None:
        _acp_auto_compact_states.pop(session_id, None)
        _acp_auto_compact_active.discard(session_id)
        _acp_auto_compact_history_entries.pop(session_id, None)
        task = _acp_auto_compact_tasks.pop(session_id, None)
        if task is not None and not task.done():
            task.cancel()

    def _observe_acp_auto_compact_usage(
        session_id: str,
        usage: object,
        *,
        turn_body: Mapping[str, object] | None,
        compacted_in_turn: bool,
    ) -> None:
        """Track threshold crossings for ACP sessions with a user-set compact limit."""
        if not is_acp_harness(_session_harness_name(session_id)) or not isinstance(usage, Mapping):
            return
        raw_limit = usage.get("auto_compact_token_limit")
        limit = raw_limit if type(raw_limit) is int and raw_limit > 0 else None
        if limit is None:
            _acp_auto_compact_states.pop(session_id, None)
            return
        raw_tokens = usage.get("context_tokens")
        tokens = raw_tokens if type(raw_tokens) is int and raw_tokens >= 0 else None
        if tokens is None:
            return
        state = _acp_auto_compact_states.setdefault(session_id, _AcpAutoCompactState())
        if tokens < limit:
            state.above_threshold = False
            state.pending = False
            return
        if _is_compact_turn_body(turn_body) or compacted_in_turn:
            state.above_threshold = True
            state.pending = False
            return
        if not state.above_threshold:
            turn_gen = _body_cancel_stamp(turn_body)
            if turn_gen is None:
                turn_gen = _turn_stamp.get(session_id, _known_cancel_generation.get(session_id, 0))
            state.above_threshold = True
            state.cancel_generation = turn_gen
            state.pending = (
                session_id not in _cancel_hold
                and turn_gen >= _known_cancel_generation.get(session_id, 0)
            )

    def _retire_ingest_ticket(
        session_id: str,
        seq: int,
        cond: asyncio.Condition,
        *,
        task_prefix: str = "retire-ingest",
    ) -> None:
        async def _retire() -> None:
            async with cond:
                while _ingest_now_serving.get(session_id, 0) < seq:
                    if _ingest_cond.get(session_id) is not cond:
                        return
                    await cond.wait()
                if (
                    _ingest_cond.get(session_id) is cond
                    and _ingest_now_serving.get(session_id, 0) == seq
                ):
                    _ingest_now_serving[session_id] = seq + 1
                    cond.notify_all()

        task = asyncio.create_task(_retire(), name=f"{task_prefix}-{session_id}")
        _background_tasks.add(task)
        task.add_done_callback(_background_tasks.discard)

    async def _run_acp_auto_compact(session_id: str) -> None:
        """Send one bare ``/compact`` when an ACP session is idle after crossing threshold."""
        try:
            state = _acp_auto_compact_states.get(session_id)
            if state is None or not state.pending:
                return
            if (
                session_id in _cancel_hold
                or state.cancel_generation < _known_cancel_generation.get(session_id, 0)
            ):
                state.pending = False
                return
            if (
                session_id in _active_turns
                or bool(_session_message_buffers.get(session_id))
                or session_id in _subagent_wake_pending
            ):
                return
            ready, commands_known, live_commands = await _runtime_available_commands_status(
                session_id
            )
            if not ready or not commands_known:
                # Transient lookup failure or startup commands not yet received: keep the
                # crossing pending so the next eligible idle edge retries.
                return
            if not any(cmd.get("name") == "compact" for cmd in live_commands):
                state = _acp_auto_compact_states.get(session_id)
                if state is not None:
                    state.pending = False
                return

            seq = _ingest_next_seq.get(session_id, 0)
            _ingest_next_seq[session_id] = seq + 1
            cond = _ingest_cond.setdefault(session_id, asyncio.Condition())
            try:
                async with cond:
                    while _ingest_now_serving.get(session_id, 0) != seq:
                        if _ingest_cond.get(session_id) is not cond:
                            return
                        await cond.wait()
            except asyncio.CancelledError:
                _retire_ingest_ticket(session_id, seq, cond, task_prefix="retire-acp-compact")
                raise
            try:
                state = _acp_auto_compact_states.get(session_id)
                if state is None or not state.pending:
                    return
                compact_body: _JsonObject = {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "/compact"}],
                    "conversation_id": session_id,
                    "_cancel_generation": state.cancel_generation,
                    "_acp_auto_compact": True,
                }
                if session_id in _cancel_hold or _is_stale_for_cancel(session_id, compact_body):
                    state.pending = False
                    return
                if (
                    session_id in _active_turns
                    or bool(_session_message_buffers.get(session_id))
                    or session_id in _subagent_wake_pending
                ):
                    return
                new_item: _JsonObject = {
                    "type": "message",
                    "role": "user",
                    "content": compact_body["content"],
                }
                loaded_history: list[_JsonObject] | None = None
                if session_id not in _session_histories:
                    loaded_history = await _load_history_as_input(session_id)
                async with _cli_runtime_lock(session_id).shared():
                    state = _acp_auto_compact_states.get(session_id)
                    if state is None or not state.pending:
                        return
                    if session_id in _cancel_hold or _is_stale_for_cancel(
                        session_id, compact_body
                    ):
                        state.pending = False
                        return
                    if await _permission_turn_refusal(session_id) is not None:
                        return
                    # Recheck state, cancel hold, and staleness immediately after awaiting
                    # permission confirmation so no cancel/hold interleaving can slip through.
                    state = _acp_auto_compact_states.get(session_id)
                    if state is None or not state.pending:
                        return
                    if session_id in _cancel_hold or _is_stale_for_cancel(
                        session_id, compact_body
                    ):
                        state.pending = False
                        return
                    if (
                        session_id in _active_turns
                        or bool(_session_message_buffers.get(session_id))
                        or session_id in _subagent_wake_pending
                    ):
                        return
                    state.pending = False
                    _turn_stamp[session_id] = _record_input_stamp(session_id, compact_body)
                    if loaded_history is not None:
                        loaded_history.append(new_item)
                        _session_histories[session_id] = loaded_history
                    else:
                        _session_histories[session_id].append(new_item)
                    _acp_auto_compact_history_entries[session_id] = [new_item]
                    _acp_auto_compact_active.add(session_id)
                    _begin_turn_slot(session_id, compact_body)
                    turn_token = _cli_runtime_lifecycle.turn_token(session_id)
                try:
                    _publish_event(
                        session_id,
                        {"type": "response.compaction.in_progress", "task_id": session_id},
                    )
                    _sdk_compact_inprogress.add(session_id)
                    _publish_turn_status(session_id, "running")
                    turn_task = asyncio.create_task(
                        _run_turn_bg(compact_body, session_id, turn_token),
                        name=f"acp-auto-compact-{session_id}",
                    )
                    _active_turns[session_id] = turn_task
                    turn_task.add_done_callback(_background_tasks.discard)
                    _background_tasks.add(turn_task)
                except Exception:
                    _acp_auto_compact_active.discard(session_id)
                    _acp_auto_compact_history_entries.pop(session_id, None)
                    _active_turns.pop(session_id, None)
                    history = _session_histories.get(session_id)
                    if history is not None:
                        _session_histories[session_id] = [
                            item for item in history if id(item) != id(new_item)
                        ]
                    if session_id in _sdk_compact_inprogress:
                        _sdk_compact_inprogress.discard(session_id)
                        _publish_event(
                            session_id,
                            {"type": "response.compaction.failed", "task_id": session_id},
                        )
                    raise
            finally:
                async with cond:
                    if _ingest_cond.get(session_id) is cond:
                        _ingest_now_serving[session_id] = seq + 1
                        cond.notify_all()
        except asyncio.CancelledError:
            raise
        except Exception:
            _logger.warning(
                "ACP auto-compact failed to start for %s",
                session_id,
                exc_info=True,
                extra={"session_id": session_id},
            )
        finally:
            current = asyncio.current_task()
            if current is not None and _acp_auto_compact_tasks.get(session_id) is current:
                _acp_auto_compact_tasks.pop(session_id, None)

    def _schedule_acp_auto_compact(session_id: str) -> bool:
        """Schedule idle ACP auto-compact once for a pending threshold crossing."""
        state = _acp_auto_compact_states.get(session_id)
        if state is None or not state.pending:
            return False
        existing = _acp_auto_compact_tasks.get(session_id)
        if existing is not None and not existing.done():
            return False
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return False
        task = loop.create_task(
            _run_acp_auto_compact(session_id),
            name=f"schedule-acp-auto-compact-{session_id}",
        )
        _acp_auto_compact_tasks[session_id] = task
        task.add_done_callback(_background_tasks.discard)
        _background_tasks.add(task)
        return True

    async def _native_cost_popup_config_file(conv_id: str, harness: str) -> Path:
        from omnigent.cli_auth import databricks_request_headers
        from omnigent.harnesses.opencode_native.bridge import write_cost_popup_config
        from omnigent.runner._entry import _make_auth_token_factory

        if harness == "claude-native":
            from omnigent.harnesses.claude_native import bridge as _cnb

            bridge_id = await _claude_native_bridge_id_for_session(
                server_client=server_client, session_id=conv_id
            )
            bridge_dir = _cnb.bridge_dir_for_bridge_id(bridge_id)
        elif harness == "opencode-native":
            from omnigent.harnesses.opencode_native.bridge import (
                bridge_dir_for_bridge_id as _oc_bridge_dir,
            )

            bridge_dir = _oc_bridge_dir(conv_id)
        else:  # codex-native
            from omnigent.harnesses.codex_native import bridge as _cxb

            bridge_dir = _cxb.bridge_dir_for_bridge_id(conv_id)

        _server_url = _required_runner_env("RUNNER_SERVER_URL")
        _factory = await asyncio.to_thread(_make_auth_token_factory)
        _token = await asyncio.to_thread(_factory) if _factory is not None else None
        return await asyncio.to_thread(
            write_cost_popup_config,
            bridge_dir,
            ap_server_url=_server_url,
            ap_auth_headers=databricks_request_headers(_server_url, bearer_token=_token),
        )

    async def _repop_pending_cost_popup_on_attach(
        conv_id: str,
        socket_path: str,
        tmux_target: str,
    ) -> None:
        harness = _session_harness_name(conv_id)
        if harness not in ("claude-native", "codex-native", "opencode-native"):
            return
        from omnigent.inner.databricks_executor import DatabricksAuthError
        from omnigent.native.native_cost_popup import launch_cost_popup, wait_for_tmux_client

        attached = await asyncio.to_thread(
            wait_for_tmux_client, socket_path, tmux_target, timeout_s=5.0
        )
        if not attached:
            return
        try:
            resp = await server_client.get(
                f"/v1/sessions/{conv_id}", params=_SESSION_METADATA_PARAMS, timeout=10.0
            )
        except httpx.HTTPError:
            return
        except DatabricksAuthError as exc:
            # Best-effort: the host credential service may be unable to sign the request.
            _logger.warning("Skipping cost popup repopulation for %s: %s", conv_id, exc)
            return
        if resp.status_code != 200:
            return
        pending = resp.json().get("pending_elicitations") or []
        approval = next(
            (
                e
                for e in pending
                if isinstance(e, dict)
                and isinstance(e.get("params"), dict)
                and e["params"].get("phase") in ("request", "tool_call", "llm_request")
            ),
            None,
        )
        if approval is None:
            return
        elicitation_id = approval.get("elicitation_id")
        if not isinstance(elicitation_id, str) or not elicitation_id:
            return
        message = approval["params"].get("message") or "Approval required"
        policy_name = approval["params"].get("policy_name")
        try:
            config_file = await _native_cost_popup_config_file(conv_id, harness)
        except HTTPException:
            return
        await asyncio.to_thread(
            launch_cost_popup,
            socket_path,
            tmux_target,
            config_file,
            session_id=conv_id,
            elicitation_id=elicitation_id,
            message=message,
            policy_name=policy_name if isinstance(policy_name, str) and policy_name else None,
        )

    def _get_cached_session_labels(session_id: str) -> Mapping[str, object] | None:
        snap = _session_snapshot_cache.get(session_id)
        return snap.labels if snap is not None and snap.ok else None

    def _supports_in_place_clear(session_id: str) -> bool:
        return _session_harness_name(session_id) in IN_PLACE_CLEAR_HARNESSES

    _session_history = build_session_history(
        _background_tasks=_background_tasks,
        _last_server_item_id=_last_server_item_id,
        _persist_cancellation_items=_persist_cancellation_items,
        _session_histories=_session_histories,
        _session_spec_cache=_session_spec_cache,
        server_client=server_client,
        _get_cached_session_labels=_get_cached_session_labels,
        _supports_in_place_clear=_supports_in_place_clear,
    )
    _append_cancellation_items = _session_history.append_cancellation_items
    _convert_raw_items_to_input = _session_history.convert_raw_items_to_input
    _extract_last_assistant_text = _session_history.extract_last_assistant_text
    _fetch_history_items = _session_history.fetch_history_items
    _handle_harness_compaction = _session_history.handle_harness_compaction
    _load_history_as_input = _session_history.load_history_as_input
    _seed_last_server_item_id = _session_history.seed_last_server_item_id

    _sign_in_watch = build_sign_in_watch(
        _background_tasks=_background_tasks,
        _session_harness_name=_session_harness_name,
        # Late-bound: the queue helpers that own the hold are defined further down.
        _claim_sign_in_release=lambda conv_id: _claim_sign_in_release(conv_id),
        _release_sign_in_hold=lambda conv_id: _release_sign_in_hold(conv_id),
        _sign_in_watchers=_sign_in_watchers,
        resource_registry=resource_registry,
        server_client=server_client,
    )
    _native_pane_names = _sign_in_watch.native_pane_names
    _start_sign_in_watch = _sign_in_watch.start_sign_in_watch
    _post_sign_in_hold_notice = _sign_in_watch.post_sign_in_hold_notice

    _admission_history_entries: dict[str, list[_JsonObject]] = {}
    _agy_running_during_input: set[str] = set()
    _agy_queued_pane_checks: dict[str, Path] = {}

    def _begin_turn_slot(
        conv_id: str,
        body: Mapping[str, object] | None = None,
        *,
        inputs: list[dict[str, Any]] | None = None,
        history_entries: list[_JsonObject] | None = None,
    ) -> None:
        """Bind the ``None`` sentinel and stamp a fresh epoch for the new turn.

        Must be used instead of a bare ``_active_turns[conv] = None`` so recovery can detect
        a replacement turn that ran and finished during a teardown await.

        :param conv_id: Session whose turn slot is bound.
        :param body: Forwarded message that starts the turn, when there is one.
        :param inputs: Original inputs when the existing queue drain coalesces a batch.
        """
        _unknown_sdk_peers(conv_id, "runner_turn_rebound")
        _active_turns[conv_id] = None
        _agy_running_during_input.discard(conv_id)
        if _session_harness_name(conv_id) == "antigravity-native" and _agy_observed_running(
            conv_id
        ):
            _agy_running_during_input.add(conv_id)
        turn_inputs = inputs if inputs is not None else [body] if body is not None else []
        _turn_occurrences[conv_id] = _shared_scheduled_run(turn_inputs)
        _turn_bind_epoch[conv_id] = next(_turn_epoch_seq)
        source = body or {}
        _admission_history_entries.pop(conv_id, None)
        if history_entries is not None and (
            source.get("input_admission_required") is True
            or source.get("workflow_run_id") is not None
            or source.get("_approval_notice") is True
            or _session_harness_name(conv_id) == "antigravity-native"
        ):
            _admission_history_entries[conv_id] = history_entries
        identity = TurnIdentity.from_data(source).model_dump()
        if identity["turn_id"] is None:
            identity["turn_id"] = f"runner_turn_{uuid.uuid4().hex}"
        if source.get("recovered") is True:
            identity["recovered"] = True
        raw_disc_cap = source.get("discussion_capability")
        if isinstance(raw_disc_cap, dict) and isinstance(raw_disc_cap.get("wake_id"), str):
            if raw_disc_cap["wake_id"]:
                identity["wake_id"] = raw_disc_cap["wake_id"]
        _live_response_id.pop(conv_id, None)
        _turn_identities[conv_id] = identity
        if isinstance(raw_disc_cap, dict) and int(raw_disc_cap.get("generation", 0)) > 0:
            _session_discussion_capabilities[conv_id] = dict(raw_disc_cap)
        else:
            _session_discussion_capabilities.pop(conv_id, None)
        pending_id = body.get("pending_id") if body is not None else None
        if isinstance(pending_id, str):
            _turn_pending_ids[conv_id] = {pending_id}
        else:
            _turn_pending_ids.pop(conv_id, None)

    def _refresh_buffered_input_admission(conv_id: str, body: dict[str, Any]) -> None:
        """Give a buffered ordinary message a fresh consumption budget when it runs.

        The earlier forward's admission deadline was consumed by the queue wait.
        Only ordinary frames are refreshed: a recovered input keeps its own deadline.
        """
        if body.get("input_admission_required") is not True or body.get("recovered") is True:
            return
        deadline = time.time() + _BUFFERED_INPUT_ADMISSION_TIMEOUT_S
        body["input_admission_deadline"] = deadline
        input_id = body.get("input_id")
        if isinstance(input_id, str) and input_id:
            _input_execution_claims[(conv_id, input_id)] = (
                deadline,
                "ordinary",
                body.get("workflow_answer_digest"),
            )

    def _message_replay(conv_id: str, body: Mapping[str, Any]) -> str | None:
        """Classify a repeated forward that is still queued or running.

        The server re-forwards a message under the same pending id when an
        earlier forward timed out on its side; the runner may still hold that
        earlier forward, so taking the repeat would deliver the message twice.
        """
        if body.get("workflow_answer") is True:
            stable_id = body.get("stable_id")
            if isinstance(stable_id, str):
                original = next(
                    (
                        queued
                        for queued in _session_message_buffers.get(conv_id, ())
                        if queued.get("stable_id") == stable_id
                    ),
                    None,
                )
                active_match = (
                    conv_id in _active_turns
                    and _turn_identities.get(conv_id, {}).get("input_id") == stable_id
                )
                if original is not None or active_match:
                    expectation = (
                        _input_execution_claims.get((conv_id, stable_id))
                        if original is None
                        else None
                    )
                    original_digest = (
                        expectation[2]
                        if expectation is not None
                        else (original or _turn_message_bodies.get(conv_id, {})).get(
                            "workflow_answer_digest"
                        )
                    )
                    return (
                        "duplicate"
                        if original_digest == body.get("workflow_answer_digest")
                        else "input_identity_conflict"
                    )
        pending_id = body.get("pending_id")
        if not isinstance(pending_id, str):
            return None
        if (conv_id in _active_turns and pending_id in _turn_pending_ids.get(conv_id, ())) or any(
            queued.get("pending_id") == pending_id
            for queued in _session_message_buffers.get(conv_id, ())
        ):
            return "duplicate"
        return None

    def _release_live_turn_markers(conv_id: str) -> None:
        """Clear ``_live_response_id`` and the process-manager in-flight marker atomically.

        The two stores represent one fact; clearing only one leaves the idle reaper stuck.
        """
        _live_response_id.pop(conv_id, None)
        _turn_occurrences.pop(conv_id, None)
        _session_discussion_capabilities.pop(conv_id, None)
        _admission_history_entries.pop(conv_id, None)
        _agy_running_during_input.discard(conv_id)
        if process_manager is not None:
            process_manager.clear_in_flight(conv_id)

    def _sweep_dead_turn_slot(conv_id: str, occupant: asyncio.Task[None] | None) -> bool:
        """Remove a completed turn and all its per-turn tokens together (identity-guarded).

        Returns ``True`` if swept, ``False`` if a newer turn already owns the slot.
        """
        if _active_turns.get(conv_id) is not occupant:
            return False
        _active_turns.pop(conv_id, None)
        _turn_pending_ids.pop(conv_id, None)
        _release_live_turn_markers(conv_id)
        _interrupted_sessions.discard(conv_id)
        return True

    async def _post_member_notice(session_id: str, role: str, reason: str) -> bool:
        """Surface ``"<role> did not run: <reason>"`` as a visible chat notice.

        Posts an ``error`` item with ``level: "info"`` (the web UI's neutral
        notice pill), the same bridge the pi-native notices use. The notice is
        the last signal that named work was dropped, so a transient failure
        retries with the wake-post backoff before giving up; a permanently
        failed post is logged loudly and the caller drops the obligation anyway
        — never silence on top of silence.

        :param session_id: Session whose chat carries the notice.
        :param role: Member role the work was routed to, e.g. ``"executor"``.
        :param reason: Short cause, e.g. ``"host_offline"`` or a dispatch error.
        :returns: ``True`` when a 2xx was confirmed.
        """
        payload = {
            "type": "external_conversation_item",
            "data": {
                "item_type": "error",
                "item_data": {
                    "source": "execution",
                    "code": "member_did_not_run",
                    "message": f"{role} did not run: {reason}",
                    "level": "info",
                },
            },
        }
        for attempt in range(1, _WAKE_POST_MAX_ATTEMPTS + 1):
            try:
                resp = await server_client.post(
                    f"/v1/sessions/{urllib.parse.quote(session_id, safe='')}/events",
                    json=payload,
                    timeout=30.0,
                )
                resp.raise_for_status()
                return True
            except (TimeoutError, httpx.HTTPError, RuntimeError) as exc:
                retryable = isinstance(exc, asyncio.TimeoutError) or (
                    isinstance(exc, httpx.HTTPError)
                    and _subagent_work._wake_post_is_retryable(exc)
                )
                if attempt >= _WAKE_POST_MAX_ATTEMPTS or not retryable:
                    _logger.error(
                        "Member notice undelivered after %d attempt(s): "
                        "session=%s role=%s error=%r",
                        attempt,
                        session_id,
                        role,
                        exc,
                        extra={"session_id": runner_primary_session_id()},
                    )
                    return False
                delay_s = min(
                    _subagent_work._WAKE_POST_RETRY_BASE_DELAY_S * (2 ** (attempt - 1)),
                    _subagent_work._WAKE_POST_RETRY_MAX_DELAY_S,
                )
                await _subagent_work._wake_retry_sleep(delay_s)
        return False

    def _schedule_member_notice(
        session_id: str,
        role: str,
        reason: str,
        obligations: list[MemberObligation],
    ) -> None:
        """Post one member notice in the background, then drop its records.

        The records are dropped only after the post has been delivered or its
        retries are exhausted, so a notice that never landed is at least logged
        loudly instead of closing the obligation silently.
        """
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        async def _deliver() -> None:
            await _post_member_notice(session_id, role, reason)
            for obligation in obligations:
                drop_member_obligation(session_id, obligation)

        task = loop.create_task(_deliver())
        task.add_done_callback(_background_tasks.discard)
        _background_tasks.add(task)

    def _schedule_member_follow_up(session_id: str, roles: str, notice: str, attempt: int) -> None:
        """Send the one ``[System: …]`` follow-up naming a turn's unmet roles.

        When the POST exhausts its retries, no follow-up turn will ever start,
        so this request goes straight to the visible notice instead of staying
        silent until a turn end that will never match.
        """
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        async def _send() -> None:
            delivered = await _deliver_subagent_wake_post(server_client, session_id, notice)
            if delivered:
                return
            _logger.error(
                "Member-obligation follow-up undelivered after %d attempts: session=%s roles=%s",
                _WAKE_POST_MAX_ATTEMPTS,
                session_id,
                roles,
                extra={"session_id": runner_primary_session_id()},
            )
            for obligation in open_member_obligations(session_id):
                if obligation.follow_up_attempt != attempt:
                    continue
                if obligation.follow_up_turn is not None:
                    continue
                _schedule_member_notice(
                    session_id,
                    obligation.role,
                    "not dispatched after the follow-up",
                    [obligation],
                )

        task = loop.create_task(_send())
        task.add_done_callback(_background_tasks.discard)
        _background_tasks.add(task)

    def _handle_member_turn_end(session_id: str) -> None:
        """Nudge a lead's unmet member work once, then surface a notice.

        Called at the lead's turn end (non-native proxy stream end, native idle
        edge). The turn's own unmet requests get exactly one follow-up input
        naming them; when the follow-up turn's own end still finds them unmet —
        or a recorded dispatch failure — the role gets
        ``"<role> did not run: <reason>"`` and the obligation is dropped, so
        the routing never stays silent. An unrelated turn end (a wake post,
        another native idle edge) settles nothing: only the follow-up turn
        exhausts its reminder, and only the turn that opened a request starts
        its follow-up.
        """
        turn = _member_turn_stamps.get(session_id)
        if turn is None:
            return
        unmet = open_member_obligations(session_id)
        if not unmet:
            return
        failed = [obligation for obligation in unmet if obligation.failure_reason is not None]
        remaining = [obligation for obligation in unmet if obligation.failure_reason is None]
        for obligation in failed:
            assert obligation.failure_reason is not None
            _schedule_member_notice(
                session_id, obligation.role, obligation.failure_reason, [obligation]
            )
        for obligation in remaining:
            if obligation.follow_up_turn != turn:
                continue
            _schedule_member_notice(
                session_id,
                obligation.role,
                "not dispatched after the follow-up",
                [obligation],
            )
        due = [
            obligation
            for obligation in remaining
            if obligation.request_turn == turn
            and not obligation.follow_up_sent
            and obligation.follow_up_turn is None
        ]
        if not due:
            return
        for obligation in due:
            obligation.follow_up_sent = True
            obligation.follow_up_attempt = turn
        roles = ", ".join(obligation.role for obligation in due)
        _schedule_member_follow_up(session_id, roles, member_follow_up_notice(roles), turn)

    def _settle_member_obligation_for_child(entry: _SubagentWorkEntry) -> None:
        """Settle the obligations a child met when its terminal result lands.

        A ``completed`` delivery closes the records but keeps them: the
        registry upgrades a completed child to ``failed`` when the real
        failure edge lands (``completed`` outranks ``failed``), and that
        upgrade must still yield the visible notice. Any other terminal status
        marks the records settled and posts ``"<role> did not run: <reason>"``
        — one notice per child, dropped once it is delivered.
        """
        matching = [
            obligation
            for obligation in list_member_obligations(entry.parent_session_id)
            if obligation.child_session_id == entry.child_session_id
        ]
        if not matching:
            return
        for obligation in matching:
            obligation.settled = True
        if entry.status == "completed":
            return
        reason = entry.output or f"sub-agent {entry.status}"
        _schedule_member_notice(
            entry.parent_session_id,
            matching[0].role,
            reason.splitlines()[0],
            matching,
        )

    def _route_member_inputs(
        session_id: str,
        bodies: Sequence[Mapping[str, Any]],
        *,
        injected: bool = False,
    ) -> str | None:
        """Record the starting turn's member obligations and build its note.

        Every body drained for the turn counts: ``@role`` / ``[role]`` mentions
        of a non-lead member open one obligation per request (a later request
        naming the same role opens its own), and the returned note tells the
        lead to dispatch each one with ``sys_session_send``. The runner's own
        ``[System: …]`` wake and follow-up posts are never parsed for mentions;
        a member follow-up instead binds the obligations it names to this turn,
        whose end settles them. With *injected*, the bodies were consumed
        inside the turn already running: their requests bind to that turn's
        stamp instead of starting a new one, and the caller drops the returned
        note — the harness already holds the body the note cannot join.
        ``None`` when the session has fewer than two member snapshot entries or
        no body adds a note — so an ordinary session behaves exactly as before.
        """
        entries = _session_member_entries.get(session_id) or {}
        if len(entries) < 2:
            return None
        # A body injected into the turn already running binds to that turn's
        # stamp; a running turn that never routed (recovery, /compact) is
        # stamped here so its own end can still settle the request.
        turn = _member_turn_stamps.get(session_id) if injected else None
        if turn is None:
            turn = advance_member_turn(session_id)
        lead_roles = {role for role, entry in entries.items() if entry.get("lead") is True}
        note_lines: list[str] = []
        for body in bodies:
            if body.get("role", "user") != "user":
                continue
            content = body.get("content")
            if not isinstance(content, list):
                continue
            text = "\n".join(
                block["text"]
                for block in content
                if isinstance(block, dict)
                and block.get("type") == "input_text"
                and isinstance(block.get("text"), str)
            )
            if not text.strip():
                continue
            follow_up_roles = member_follow_up_roles(text)
            if follow_up_roles is not None:
                for obligation in list_member_obligations(session_id):
                    if (
                        obligation.role in follow_up_roles
                        and obligation.child_session_id is None
                        and not obligation.settled
                    ):
                        obligation.follow_up_turn = turn
                continue
            if is_runtime_system_post(text):
                continue
            seen: set[str] = set()
            for role, segment in parse_role_mentions(text, entries):
                if role in seen or role in lead_roles:
                    continue
                seen.add(role)
                entry = entries[role]
                unavailable = entry.get("unavailable") if member_lock_applies(entry) else None
                if isinstance(unavailable, str) and unavailable:
                    _schedule_member_notice(session_id, role, unavailable, [])
                    continue
                record_member_obligation(session_id, role, request_turn=turn)
                note_lines.append(
                    f"[System: the user addressed member {role!r} (its part: {segment!r}); "
                    f"dispatch it with sys_session_send(agent={role!r}) before you finish "
                    "this turn; this note is runtime-generated.]"
                )
        return "\n".join(note_lines) if note_lines else None

    def _settle_stop_without_turn(conv_id: str) -> None:
        """Publish ``idle`` after a stop that found no turn, so a stale server ``running`` clears.

        Skipped while work remains (a turn, an in-flight response or a buffered message), after a
        failed setup, and for sessions this runner never initialized.
        """
        if conv_id in _active_turns or _session_message_buffers.get(conv_id):
            return
        if process_manager is not None and process_manager.has_active_turn(conv_id):
            return
        if _native_pane_status.get(conv_id) == "failed":
            return
        known = conv_id in _session_start_cache or (
            process_manager is not None and process_manager.has_session(conv_id)
        )
        if known:
            _publish_turn_status(conv_id, "idle")

    async def _settle_codex_native_stop(conv_id: str, *, turn_ended: bool = True) -> None:
        """
        Publish ``idle`` once a Stop has ended a Codex-native turn that Codex itself never ran.

        Codex's own turn events close a Codex session's ``running`` edge, so a turn
        stopped before its message reached Codex (held while Codex was starting) has
        nothing else to close it. A turn Codex accepted keeps its own lifecycle.

        :param conv_id: Session whose turn the Stop ended.
        :param turn_ended: ``False`` when the Stop found no turn at all: a running
            status left by a lost terminal edge then clears, while a failed status,
            shell or helper work and a session without Codex state are kept.
        """
        from omnigent.harnesses.codex_native.bridge import read_active_child_turns

        if _session_harness_name(conv_id) != "codex-native":
            return
        state, bridge_dir = await _codex_native_bridge_state_and_dir_for_session(
            conv_id, action="stop", missing_state_log_level=logging.DEBUG
        )
        if state is not None and state.active_turn_id is not None:
            return
        if not turn_ended and (
            _native_pane_status.get(conv_id) == "failed"
            or state is None
            or state.active_shell_turn_id is not None
            or state.pending_shell_command_id is not None
            or state.helper_stop_pending
            or read_active_child_turns(bridge_dir)
        ):
            return
        # Checked after the await, with no await before the publish: a turn that
        # started meanwhile keeps its own status.
        if conv_id in _active_turns or _session_message_buffers.get(conv_id):
            return
        _publish_event(conv_id, {"type": "session.status", "status": "idle"})
        resource_registry.note_external_session_status(conv_id, "idle")

    def _on_proxy_stream_end(
        conv_id: str,
        *,
        error: dict[str, Any] | None = None,
        owner_response_id: str | None = None,
        sign_in_hold: bool = False,
        cancelled: bool = False,
        input_identity: Mapping[str, object] | None = None,
        admission_refused: bool = False,
        input_only_failure: bool = False,
        native_acceptance: NativeTurnAcceptance | None = None,
        acceptance_request: _subagent_work._ChildAcceptanceRequest | None = None,
    ) -> None:
        # Harness children record PRs without a server client; report them as the turn ends.
        pr_reports.notify(conv_id)
        # Stale-finalizer guard: when owner_response_id no longer matches the live response,
        # a newer turn has taken over — skip all conversation-state mutations.
        if owner_response_id is not None and _live_response_id.get(conv_id) != owner_response_id:
            _logger.debug(
                "proxy stream end for %s ignored: response %s superseded by %s",
                conv_id,
                owner_response_id,
                _live_response_id.get(conv_id),
                extra={"session_id": conv_id},
            )
            return

        terminal_data = dict(_turn_identities.get(conv_id, {}))
        response_id = owner_response_id or _live_response_id.get(conv_id)
        if response_id is not None and terminal_data.get("turn_id") is None:
            terminal_data["turn_id"] = response_id
        delivery_unknown = (
            error is not None and error.get("code") == "input_execution_acceptance_unknown"
        )
        input_unrun = admission_refused or delivery_unknown or input_only_failure
        if input_unrun and (entries := _admission_history_entries.get(conv_id)) is not None:
            # Remove only this turn's history entries, matched by object identity.
            history = _session_histories.get(conv_id)
            if history is not None:
                skipped_ids = {id(entry) for entry in entries}
                history[:] = [item for item in history if id(item) not in skipped_ids]
        _was_acp_auto_compact = conv_id in _acp_auto_compact_active or _is_acp_auto_compact_body(
            _turn_message_bodies.get(conv_id)
        )
        _acp_auto_compact_active.discard(conv_id)
        if _was_acp_auto_compact and (
            compact_entries := _acp_auto_compact_history_entries.pop(conv_id, None)
        ):
            history = _session_histories.get(conv_id)
            if history is not None:
                compact_ids = {id(entry) for entry in compact_entries}
                _session_histories[conv_id] = [
                    item for item in history if id(item) not in compact_ids
                ]
        _unknown_sdk_peers(conv_id, "runner_turn_ended")
        _active_turns.pop(conv_id, None)
        _turn_pending_ids.pop(conv_id, None)
        _release_live_turn_markers(conv_id)
        # A claude-sdk `/compact` turn that ended without emitting
        # `response.compaction.completed` produced no compaction (nothing to
        # compact, or the turn failed before/without streaming). Clear the
        # up-front spinner with `failed` here — the single turn-end convergence
        # point, reached on every exit path (clean end, setup error, cancel) — so
        # no path strands the spinner or leaks the flag into a later turn's
        # compaction signalling. A successful compaction already discarded the
        # flag on `response.compaction.completed`, making this a no-op then.
        if conv_id in _sdk_compact_inprogress:
            _sdk_compact_inprogress.discard(conv_id)
            _publish_event(conv_id, {"type": "response.compaction.failed", "task_id": conv_id})
        # Transport-loss ending desyncs harness from runner; flag for clean rebind.
        if error is not None and error.get("code") == "connection_error":
            _desynced_sessions.add(conv_id)
        has_buffered = bool(_session_message_buffers.get(conv_id))
        inbox_recovery_checked = False
        was_interrupted = conv_id in _interrupted_sessions
        # Suppress terminal only if desync recovery claimed the token for THIS generation's epoch.
        _suppress_status = _desync_terminalized.get(conv_id) == _turn_bind_epoch.get(conv_id, 0)
        if _suppress_status:
            _desync_terminalized.pop(conv_id, None)
        if was_interrupted or cancelled:
            _interrupted_sessions.discard(conv_id)
            if was_interrupted and not admission_refused:
                _append_cancellation_items(conv_id)
            if not has_buffered and not _suppress_status:
                _publish_turn_status(conv_id, "idle")
        elif sign_in_hold:
            # Nothing failed: the queued message is sent once the sign-in completes
            # or the busy pane's input box is usable.
            pass
        elif input_only_failure:
            # The forwarder still owns the live agy turn.
            if has_buffered:
                _start_claude_prompt_waiter(conv_id)
        elif delivery_unknown and _is_native_harness(conv_id):
            # The native CLI has its own lifecycle stream. A missing admission
            # receipt cannot terminate that execution or deliver a false failure.
            _logger.warning("Native input delivery remains unknown for %s", conv_id)
        elif error is not None and not input_unrun:
            if not has_buffered or error.get("code") != "databricks_sign_in_pending":
                # Only a refusal that ended the wait fails the queue behind it too; after
                # any other end, a later refusal waits afresh.
                _sign_in_holds.pop(conv_id, None)
            elif (hold := _sign_in_holds.get(conv_id)) is not None:
                # The resend failed, so no resend is in flight any more.
                hold.resent = False
            normalized_error = _normalize_turn_error(error)
            if not _suppress_status:
                _publish_turn_status(
                    conv_id,
                    "failed",
                    error=normalized_error,
                    source_error=error,
                    response_id=owner_response_id,
                    input_identity=input_identity,
                )
            if normalized_error.get("code") == "databricks_sign_in_pending":
                _start_sign_in_watch(conv_id)
        else:
            # A delivered turn proves the pane takes input, so any sign-in wait is over,
            # and a watcher still polling could only ask for a resend that already happened.
            # A refused input never reached the pane and proves nothing.
            if not input_unrun:
                _sign_in_holds.pop(conv_id, None)
                if (watcher := _sign_in_watchers.pop(conv_id, None)) is not None:
                    watcher.cancel()
            if not has_buffered and not _suppress_status:
                # Schedule unread inbox results before deciding the session is done.
                # An intermediate idle lets headless clients stop the runner early.
                _rewake_parent_if_inbox_stranded(conv_id)
                inbox_recovery_checked = True
                children = _subagent_work_by_parent.get(conv_id, set())
                has_running_children = any(
                    (entry := _subagent_work_by_child.get(child_id)) is not None
                    and entry.disposed_reason is None
                    and entry.status in ("launching", "launch_unconfirmed", "running", "waiting")
                    for child_id in children
                )
                waiting = has_running_children or conv_id in _subagent_wake_pending
                _publish_turn_status(conv_id, "waiting" if waiting else "idle")
        pi_peer_turn = _pi_peer_turns.pop(conv_id, None)
        if _was_acp_auto_compact:
            pass
        elif input_unrun:
            # Child identity alone cannot attribute an admission outcome to a
            # parent's dispatch. An SDK peer has its own attempt receipt.
            _logger.info("Admission ended its turn before execution for %s", conv_id)
        elif pi_peer_turn is not None:
            terminal_status = (
                "cancelled" if was_interrupted or cancelled else "failed" if error else "completed"
            )
            _post_untracked_subagent_terminal_soon(
                conv_id,
                status=terminal_status,
                output=_extract_last_assistant_text(conv_id),
                require_parent=True,
                terminal=TerminalEnvelope.from_data(
                    conv_id,
                    parent_id=None,
                    status=terminal_status,
                    data=terminal_data,
                    error=error,
                ),
                sdk_peer_delivery=pi_peer_turn,
                response_id=owner_response_id,
            )
        elif was_interrupted or cancelled:
            if conv_id in _desynced_sessions and not has_buffered:
                # This turn was torn down by desync recovery (which sets the
                # interrupt marker to unwind the harness), NOT by a user
                # interrupt — and it publishes a terminal desync ``failed``. Report
                # the sub-agent FAILED so the parent wake/result matches that
                # ``failed``, rather than a contradictory ``cancelled``.
                _mark_subagent_terminal_and_wake(
                    conv_id,
                    terminal_data=terminal_data,
                    error=error,
                    status="failed",
                    output="Error: sub-agent turn failed: runner turn-context desync.",
                )
            else:
                _mark_subagent_terminal_and_wake(
                    conv_id,
                    terminal_data=terminal_data,
                    error=error,
                    status="cancelled",
                    output=None,
                )
        elif error is not None:
            sanitized_err = sanitize_router_error_fields(error)
            wake_message = (
                str(sanitized_err["message"])
                if sanitized_err is not None
                else _sanitize_router_refusal_text(str(error.get("message", "unknown")))
            )
            _mark_subagent_terminal_and_wake(
                conv_id,
                terminal_data=terminal_data,
                error=error,
                status="failed",
                output=f"Error: sub-agent turn failed: {wake_message}",
            )
        elif not _is_native_harness(conv_id) and not has_buffered:
            _mark_subagent_terminal_and_wake(
                conv_id,
                terminal_data=terminal_data,
                error=error,
                status="completed",
                output=_extract_last_assistant_text(conv_id),
            )
        elif _is_native_harness(conv_id):
            # A clean native turn end acknowledges prompt submission, so the
            # dispatch leaves ``launching`` even when no running edge is relayed.
            mark_subagent_work_started(conv_id)
            if _session_harness_name(conv_id) == _CODEX_NATIVE_HARNESS:
                # Codex reports every turn start it begins; bound a child that never does.
                arm_subagent_child_start_timeout(
                    conv_id, acceptance=native_acceptance, request=acceptance_request
                )
        # A joint-agent lead's turn end: nudge once for roles the user named
        # that never ran, and notice them if a later turn still finds them unmet.
        # A native lead's turn end is its idle edge (handled on the
        # external_session_status path); this stream end only proves the prompt
        # was typed, so it must not treat the work as finished.
        if not was_interrupted and not _is_native_harness(conv_id):
            if not input_unrun and not _was_acp_auto_compact:
                _handle_member_turn_end(conv_id)
            rotation_scheduled = False
            if (
                (admission_refused or error is None)
                and not cancelled
                and not has_buffered
                and _session_harness_name(conv_id) in {"pi", "ag-acp"}
            ):
                rotation_scheduled = _schedule_pending_rotation(conv_id)
            if (
                not _was_acp_auto_compact
                and not rotation_scheduled
                and error is None
                and not cancelled
                and not input_unrun
                and not has_buffered
                and not _suppress_status
                and conv_id not in _cancel_hold
                and conv_id not in _subagent_wake_pending
                and is_acp_harness(_session_harness_name(conv_id))
            ):
                _schedule_acp_auto_compact(conv_id)
        if error is not None or input_unrun or cancelled or was_interrupted:
            _awaiting_native_turn_idle.discard(conv_id)
        if inbox_recovery_checked:
            return
        if sign_in_hold:
            # Give the prompt waiter ownership as soon as the hold is established.
            # A deferred drain could otherwise race the release and skip the waiter.
            _start_claude_prompt_waiter(conv_id)
            return
        if conv_id in _awaiting_native_turn_idle:
            # A native inbox POST only hands off the prompt; wait for its turn idle/failed edge.
            return
        try:
            loop = asyncio.get_running_loop()
            _cont = loop.create_task(
                _check_and_start_next_turn(conv_id),
            )
            _cont.add_done_callback(_background_tasks.discard)
            _background_tasks.add(_cont)
        except RuntimeError:
            pass

    async def _cancel_active_turn(
        conv_id: str, expected_task: asyncio.Task[None] | None = None
    ) -> bool:
        turn_task = _active_turns.get(conv_id)
        if not isinstance(turn_task, asyncio.Task):
            return False
        if turn_task.done():
            # A completed generation left in the slot is a CORPSE (same class as
            # _cancel_inprocess_turn's done-task handling). This IS reachable: a
            # live task cancel-forwarded by _cancel_inprocess_turn can COMPLETE
            # during the intervening _forward_harness_interrupt await, arriving
            # here done — and it carries an _interrupted_sessions token that must
            # be cleared or it taints the next turn. Sweep it (tokens included),
            # honoring expected_task.
            if expected_task is None or turn_task is expected_task:
                _sweep_dead_turn_slot(conv_id, turn_task)
            return False
        if expected_task is not None and turn_task is not expected_task:
            return False
        turn_epoch = _turn_bind_epoch.get(conv_id, 0)
        _log_turn_cancellation_request(
            conv_id,
            "desync_recovery" if conv_id in _desynced_sessions else "interrupt_or_stop",
        )
        turn_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await turn_task
        # A replacement can start and finish while cancellation unwinds.
        if _turn_bind_epoch.get(conv_id, 0) != turn_epoch:
            return True
        if _active_turns.get(conv_id) is turn_task:
            _on_proxy_stream_end(conv_id)
            return True
        if conv_id in _interrupted_sessions:
            _interrupted_sessions.discard(conv_id)
            _append_cancellation_items(conv_id)
            # A turn torn down by desync recovery publishes a desync `failed`, so
            # its sub-agent must be reported FAILED, not a contradictory
            # `cancelled`, for the parent wake/result.
            if conv_id in _desynced_sessions:
                _mark_subagent_terminal_and_wake(
                    conv_id,
                    status="failed",
                    output="Error: sub-agent turn failed: runner turn-context desync.",
                )
            else:
                _mark_subagent_terminal_and_wake(
                    conv_id,
                    status="cancelled",
                    output=None,
                )
        return True

    async def _forward_harness_interrupt(conv_id: str, *, turn_epoch: int) -> None:
        """Best-effort POST ``{"type":"interrupt"}`` to a conversation's harness.

        Releases the harness's parked policy/tool future so its ``run_turn``
        unwinds. A dead or wedged harness logs and is swallowed — the
        runner-side floor does not depend on this succeeding.

        :param conv_id: Session/conversation identifier, e.g. ``"conv_abc123"``.
        :param turn_epoch: Turn generation captured before resolving its harness.
        """
        if process_manager is None:
            return
        try:
            harness_client = await process_manager.get_client(conv_id, "any")
            if _turn_bind_epoch.get(conv_id, 0) != turn_epoch:
                return
            await harness_client.post(
                f"/v1/sessions/{conv_id}/events",
                json={"type": "interrupt"},
                # Bounded under the Omnigent server's 5s stop deadline.
                timeout=3.0,
            )
        except NoLiveHarnessError:
            _logger.debug(
                "Interrupt forward skipped for %s: no live harness",
                conv_id,
                extra={"session_id": conv_id},
            )
        except Exception:
            _logger.warning(
                "Interrupt forward to harness failed for %s",
                conv_id,
                exc_info=True,
                extra={"session_id": conv_id},
            )

    async def _cancel_inprocess_turn(
        conv_id: str,
        *,
        settle_grace_s: float = 0.0,
        expected_turn_epoch: int | None = None,
    ) -> bool:
        """Request cancellation and report whether a live turn was found."""
        # Distinguish "no live turn" (absent) from a stream-mode turn (present as
        # the None sentinel — driven by the AP request's consumption of
        # proxy_stream, so the runner owns no cancellable Task). Both a live Task
        # and the sentinel have a live harness turn parked on a future, so the
        # interrupt must be forwarded for either.
        if conv_id not in _active_turns:
            return False
        target = _active_turns.get(conv_id)
        turn_epoch = _turn_bind_epoch.get(conv_id, 0)
        if expected_turn_epoch is not None and turn_epoch != expected_turn_epoch:
            return False
        if isinstance(target, asyncio.Task) and target.done():
            # A done Task is a corpse, not a live turn. Leaving it wedges every
            # ``conv in _active_turns`` liveness check (the buffer gate would strand
            # later messages) — sweep it, tokens included.
            _sweep_dead_turn_slot(conv_id, target)
            return False
        _interrupted_sessions.add(conv_id)
        dispatch_owner = _turn_dispatch_cancellers.get(conv_id)
        dispatch_tasks = (
            dispatch_owner[1]()
            if dispatch_owner is not None and dispatch_owner[0] == turn_epoch
            else []
        )
        await _forward_harness_interrupt(conv_id, turn_epoch=turn_epoch)
        if dispatch_tasks:
            await asyncio.gather(*dispatch_tasks, return_exceptions=True)
        # Floor: force-cancel the runner Task when we own one. In stream mode
        # there is no Task here — ``_resync_turn_state`` owns the sentinel pop,
        # and direct interrupt/stop callers rely on the forwarded interrupt
        # ending proxy_stream.
        if isinstance(target, asyncio.Task):
            if settle_grace_s > 0:
                await asyncio.wait({target}, timeout=settle_grace_s)
            if expected_turn_epoch is None or _turn_bind_epoch.get(conv_id, 0) == turn_epoch:
                await _cancel_active_turn(conv_id, expected_task=target)
        return True

    async def _interrupt_session_turn(
        session_id: str,
        *,
        expected_turn_id: str | None = None,
        expected_input_id: str | None = None,
        expected_response_id: str | None = None,
        expected_wake_id: str | None = None,
    ) -> Response:
        # Compare-and-interrupt (#2): refuse to interrupt a subsequent turn.
        has_expectation = (
            expected_turn_id is not None
            or expected_input_id is not None
            or expected_response_id is not None
            or expected_wake_id is not None
        )

        def _turn_identity_matches() -> bool:
            active_identity = _turn_identities.get(session_id) or {}
            active_response = _live_response_id.get(session_id)
            if expected_turn_id is not None and active_identity.get("turn_id") != expected_turn_id:
                return False
            if (
                expected_input_id is not None
                and active_identity.get("input_id") != expected_input_id
            ):
                return False
            if expected_wake_id is not None and active_identity.get("wake_id") != expected_wake_id:
                return False
            if expected_response_id is not None and active_response != expected_response_id:
                return False
            return True

        if not _turn_identity_matches():
            return JSONResponse(
                status_code=200, content={"interrupted": False, "reason": "turn_mismatch"}
            )
        expected_epoch = _turn_bind_epoch.get(session_id) if has_expectation else None
        # A Claude pane parked on a question may otherwise appear idle.
        prompt_pending = session_id in _claude_prompt_waiters
        _recovery_blocked_sessions.add(session_id)
        _cancel_claude_prompt_waiter(session_id)
        resource_registry.note_terminal_control_request(session_id, "interrupt")
        response = await _native_interrupt_runner.interrupt(
            _session_harness_name(session_id), session_id, prompt_pending=prompt_pending
        )
        # Read before any await, so it is this interrupt's own MCP startup stop.
        codex_startup_stopped = _native_interrupt_runner.take_codex_startup_stop(session_id)
        if response is not None:
            return response
        if has_expectation and not _turn_identity_matches():
            return JSONResponse(
                status_code=200, content={"interrupted": False, "reason": "turn_mismatch"}
            )
        if await _cancel_inprocess_turn(
            session_id,
            settle_grace_s=_INTERRUPTED_TURN_SETTLE_GRACE_S,
            expected_turn_epoch=expected_epoch,
        ):
            await _settle_codex_native_stop(session_id)
            return Response(status_code=204)
        await _settle_codex_native_stop(session_id, turn_ended=False)
        _settle_stop_without_turn(session_id)
        if codex_startup_stopped:
            # No turn to cancel, but the Stop did cancel Codex's MCP startup: not a no-op.
            return Response(status_code=204)
        return JSONResponse(status_code=200, content={"interrupted": False, "reason": "idle"})

    async def _resync_turn_state(
        conv_id: str, reason: str, *, owner_response_id: str | None = None
    ) -> None:
        """Single ordered recovery entry for a harness↔runner desync.

        Marks the conversation desynced, clears the stale live-response marker,
        tears the wedged turn down, and either drains a buffered continuation or
        publishes one terminal desync ``failed``. Cancelling the turn unwinds
        ``run_turn``, releasing the harness's parked policy future in
        milliseconds instead of at ``_POLICY_EVAL_TIMEOUT_S``.

        Idempotent: ``_cancel_inprocess_turn`` no-ops with no turn in flight and
        ``_interrupted_sessions`` is the existing idempotency token, so a
        duplicate signal for the same wedged turn collapses to one recovery.

        Generation-ownership gate: a desync signal names the turn that produced
        it (its ``owner_response_id``). A delayed or duplicate signal from an
        OLD response must not cancel whichever newer turn is now active, so when
        ``owner_response_id`` is supplied and no longer matches the live
        response, this is a stale signal — no-op. Signals with no owning response
        (e.g. a conversation-level path) pass ``None`` and always recover.

        :param conv_id: Session/conversation identifier, e.g. ``"conv_abc123"``.
        :param reason: Short machine reason for the desync, logged for ops.
        :param owner_response_id: The response id the signal belongs to; when it
            no longer matches ``_live_response_id[conv_id]`` a newer turn has
            taken over and the signal is ignored.
        """
        if owner_response_id is not None and _live_response_id.get(conv_id) != owner_response_id:
            _logger.debug(
                "resync for %s ignored: response %s superseded by %s",
                conv_id,
                owner_response_id,
                _live_response_id.get(conv_id),
                extra={"session_id": conv_id},
            )
            return
        _logger.warning(
            "resyncing turn state for %s: %s",
            conv_id,
            reason,
            extra={"session_id": conv_id},
        )
        _desynced_sessions.add(conv_id)
        # Capture entry epoch; an advance during teardown means a replacement ran.
        _entry_epoch = _turn_bind_epoch.get(conv_id, 0)
        # Release markers before any await so concurrent callers see no live turn.
        _release_live_turn_markers(conv_id)
        # Pre-claim terminal token for this epoch; authoritative decision re-made after teardown.
        if not _session_message_buffers.get(conv_id):
            _desync_terminalized[conv_id] = _entry_epoch
        # Stream-sentinel turns have no Task — pop synchronously so the gate doesn't stay stuck.
        stream_sentinel = conv_id in _active_turns and not isinstance(
            _active_turns.get(conv_id), asyncio.Task
        )
        if stream_sentinel:
            _active_turns.pop(conv_id, None)
            _turn_pending_ids.pop(conv_id, None)
            await _forward_harness_interrupt(conv_id, turn_epoch=_entry_epoch)
        else:
            await _cancel_inprocess_turn(conv_id)
        # Epoch advanced → a replacement ran (covers live-slot and empty-slot after teardown).
        _continuation_ran = _turn_bind_epoch.get(conv_id, 0) != _entry_epoch
        _has_buffer = bool(_session_message_buffers.get(conv_id))
        if not _continuation_ran and not _has_buffer:
            _publish_turn_status(
                conv_id,
                "failed",
                error={
                    "code": _RUNNER_TURN_CONTEXT_DESYNC_CODE,
                    "message": (
                        "The agent turn was interrupted by a harness desync and "
                        "could not be recovered. Please send your message again."
                    ),
                },
            )
        else:
            # A continuation owns the terminal status — release our claim (compare-and-pop
            # so a nested recovery's higher-epoch claim isn't accidentally stripped).
            if _desync_terminalized.get(conv_id) == _entry_epoch:
                _desync_terminalized.pop(conv_id, None)
            # Kick a continuation if none ran; a cancelled mid-drain turn doesn't schedule one.
            if _has_buffer and not _continuation_ran:
                try:
                    loop = asyncio.get_running_loop()
                    _cont = loop.create_task(_check_and_start_next_turn(conv_id))
                    _cont.add_done_callback(_background_tasks.discard)
                    _background_tasks.add(_cont)
                except RuntimeError:
                    pass

    def _recover_failed_tool_dispatch(
        dispatch_task: asyncio.Task[object], *, conv_id: str, response_id: str
    ) -> None:
        if dispatch_task.cancelled() or dispatch_task.exception() is None:
            return
        # Recovery can cancel a turn awaiting this dispatch task. Run it
        # independently so teardown cannot await or cancel itself.
        task = asyncio.create_task(
            _resync_turn_state(conv_id, "tool_dispatch_failed", owner_response_id=response_id)
        )
        _background_tasks.add(task)
        task.add_done_callback(_background_tasks.discard)

    async def _resync_turn_state_on_delivery_failure(
        conv_id: str, response_id: str | None
    ) -> None:
        """``on_delivery_failure`` adapter binding the desync reason + owner.

        Carries the response id of the turn whose verdict delivery failed so a
        delayed or duplicate failure from an old response cannot cancel a newer
        active turn (the ownership gate in :func:`_resync_turn_state`).

        :param conv_id: Session/conversation identifier, e.g. ``"conv_abc123"``.
        :param response_id: The response id of the turn whose verdict delivery
            failed, or ``None`` if the eval fired before ``response.created``.
        """
        # Recovery cancels this policy dispatch; it must run outside its task.
        task = asyncio.create_task(
            _resync_turn_state(
                conv_id, "verdict_delivery_channel_dead", owner_response_id=response_id
            )
        )
        _background_tasks.add(task)
        task.add_done_callback(_background_tasks.discard)

    async def _resync_turn_state_on_harness_respawn(
        conv_id: str, reason: str, replaced_response_id: str
    ) -> None:
        """``HarnessProcessManager`` respawn-hook adapter for ``_resync_turn_state``.

        A respawn while the replaced response is still bound is the deterministic respawn-desync:
        the inner generation dies with the subprocess and the slot is never cleaned.
        Recovering here collapses the window instead of waiting for the orphan backstop.

        Two gates keep it from cancelling a HEALTHY turn:

        1. ``conv_id in _active_turns`` — a respawn with no bound turn is a no-op.
        2. ``_live_response_id[conv_id] == replaced_response_id`` — the process
           manager only fires when the replaced process was mid-response, but by
           the time this runs the wedged turn may already have ended and a NEW
           turn bound under the same conversation (whose ``get_client`` triggered
           the respawn). Cancelling on the bare conversation would then clobber
           that new turn. Identity-match the replaced response so only the turn
           that actually lost its subprocess is torn down; a mismatch means the
           new turn owns the slot and must be left alone.

        :param conv_id: Session/conversation identifier, e.g. ``"conv_abc123"``.
        :param reason: Machine reason from the process manager, e.g.
            ``"harness_respawn_model_switch"``.
        :param replaced_response_id: The in-flight response id of the process
            that was torn down, for identity-matching the bound turn.
        """
        if conv_id not in _active_turns:
            return
        # The identity match against the replaced response is enforced centrally
        # by ``_resync_turn_state``'s ownership gate — a fresh turn that took the
        # slot has a different live response id and is left alone.
        await _resync_turn_state(conv_id, reason, owner_response_id=replaced_response_id)

    # Test seams: the real signals originate in a harness verdict POST failure
    # and inside the process manager's get_client, neither scriptable in-process.
    app.state.resync_turn_state = _resync_turn_state
    app.state.resync_turn_state_on_harness_respawn = _resync_turn_state_on_harness_respawn
    app.state.on_proxy_stream_end = _on_proxy_stream_end
    # Test seam: bind a turn slot with a fresh (non-repeating) bind epoch, so a
    # test can simulate a same-id recreate binding a new lifetime's turn.
    app.state.begin_turn_slot = _begin_turn_slot
    # hasattr guard: alternate/stub process managers need not implement the hook
    # — they simply fall back to the orphan-callback backstop.
    if process_manager is not None and hasattr(process_manager, "set_respawn_hook"):
        process_manager.set_respawn_hook(_resync_turn_state_on_harness_respawn)

    async def _claude_prompt_bridge_dir(session_id: str) -> Path:
        """Resolve the bridge label before inspecting a native prompt."""
        from omnigent.harnesses.claude_native.bridge import bridge_dir_for_bridge_id

        bridge_id = await _claude_native_bridge_id_for_session(
            server_client=server_client, session_id=session_id
        )
        return bridge_dir_for_bridge_id(bridge_id)

    busy_pane_repaints: dict[Path, float] = {}

    def _claude_input_blocked(bridge_dir: Path, head: dict[str, Any] | None = None) -> bool:
        from omnigent.harnesses.claude_native.bridge import (
            _passthrough_slash_command_name,
            claude_pane_has_accepted_input,
            claude_pane_ready,
            has_pending_user_prompt,
            has_running_turn,
            has_unrecognized_protected_draft,
            input_box_reads_clear,
        )

        if has_pending_user_prompt(bridge_dir):
            return True
        if has_unrecognized_protected_draft(bridge_dir) and not claude_pane_ready(
            bridge_dir, require_empty=True
        ):
            # The bridge already knows the same pane holds an unconfirmed paste.
            # Let its normal undelivered refusal settle this input instead of
            # leaving it in the ordinary busy-pane queue.
            return False
        # Claude Code runs a queued slash command only at turn end, after the bridge
        # stops watching for "Unknown command"; a guessed skill waits for an idle pane.
        # An unknown turn state does not hold it, so an idle pane is never blocked.
        text = _leading_input_text(head) if head is not None else ""
        guessed = _passthrough_slash_command_name(text)
        if (
            guessed is not None
            and _GUESSED_SKILL_NAME_RE.fullmatch(guessed)
            and has_running_turn(bridge_dir)
        ):
            return True
        running = has_running_turn(
            bridge_dir, unknown_is_busy=claude_pane_has_accepted_input(bridge_dir)
        )
        # Claude Code keeps its input box open mid-turn and queues what is typed
        # there. Only a busy pane without a usable box keeps the message queued,
        # so its wait never spends the delivery's readiness budget.
        if not running or claude_pane_ready(bridge_dir):
            return False
        # Output printed over the box hides it until Claude Code repaints.
        now = time.monotonic()
        if now - busy_pane_repaints.get(bridge_dir, -math.inf) >= _CLAUDE_BUSY_REPAINT_INTERVAL_S:
            busy_pane_repaints[bridge_dir] = now
            input_box_reads_clear(bridge_dir, repaint=True)
        return True

    async def _pending_claude_prompt_bridge_dir(
        session_id: str, head: dict[str, Any] | None = None
    ) -> Path | None:
        """Return the bridge whose question, approval or busy pane holds the *head* message."""
        if _session_harness_name(session_id) != "claude-native":
            return None
        bridge_dir = await _claude_prompt_bridge_dir(session_id)
        if await asyncio.to_thread(_claude_input_blocked, bridge_dir, head):
            return bridge_dir
        return None

    async def _agy_waits_for_idle_pane(session_id: str) -> bool:
        if _agy_observed_running(session_id):
            return True
        bridge_dir = _agy_queued_pane_checks.get(session_id)
        if bridge_dir is None:
            return False
        from omnigent.harnesses.antigravity_native.bridge import agy_idle_prompt_ready

        ready = await asyncio.to_thread(agy_idle_prompt_ready, bridge_dir)
        if ready and _agy_queued_pane_checks.get(session_id) is bridge_dir:
            _agy_queued_pane_checks.pop(session_id)
        return not ready or _agy_observed_running(session_id)

    def _cancel_claude_prompt_waiter(session_id: str) -> None:
        """Discard waiting input before explicit terminal interruption or teardown."""
        _sign_in_holds.pop(session_id, None)
        _agy_queued_pane_checks.pop(session_id, None)
        # A refusal still streaming can no longer hold the cancelled turn's message.
        _turn_message_bodies.pop(session_id, None)
        waiter = _claude_prompt_waiters.pop(session_id, None)
        if waiter is not None or _session_harness_name(session_id) == "claude-native":
            # Cancel queued work even if the terminal control fails; restoring it
            # could restart work the user explicitly asked to stop.
            _session_message_buffers.pop(session_id, None)
        if waiter is not None:
            waiter.cancel()

    def _start_claude_prompt_waiter(session_id: str, bridge_dir: Path | None = None) -> None:
        """Resume the native FIFO after its prompt is answered, without a turn timeout."""
        existing = _claude_prompt_waiters.get(session_id)
        if existing is not None and not existing.done():
            return

        async def _wait_for_prompt() -> None:
            resolved_dir = bridge_dir
            warned = False
            agy = _session_harness_name(session_id) == "antigravity-native"
            try:
                while _session_message_buffers.get(session_id):
                    if session_id in _active_turns:
                        return
                    if _sign_in_hold_waiting(session_id):
                        await asyncio.sleep(_CLAUDE_PENDING_PROMPT_POLL_S)
                        continue
                    if not agy and resolved_dir is None:
                        try:
                            resolved_dir = await _claude_prompt_bridge_dir(session_id)
                        except (HTTPException, httpx.HTTPError, RuntimeError, OSError):
                            # A failed lookup must not strand the queue; try again next poll.
                            if not warned:
                                warned = True
                                _logger.warning(
                                    "Failed to resolve the Claude bridge for %s; retrying",
                                    session_id,
                                    exc_info=True,
                                    extra={"session_id": session_id},
                                )
                            await asyncio.sleep(_CLAUDE_PENDING_PROMPT_POLL_S)
                            continue
                    if agy:
                        pending = await _agy_waits_for_idle_pane(session_id)
                    else:
                        assert resolved_dir is not None
                        try:
                            queued = _session_message_buffers.get(session_id)
                            pending = await asyncio.to_thread(
                                _claude_input_blocked, resolved_dir, queued[0] if queued else None
                            )
                        except HTTPException:
                            await asyncio.sleep(_CLAUDE_PENDING_PROMPT_POLL_S)
                            continue
                        except (OSError, RuntimeError):
                            _logger.warning(
                                "Failed to inspect pending Claude prompt for %s; retrying",
                                session_id,
                                exc_info=True,
                                extra={"session_id": session_id},
                            )
                            pending = True
                    if not pending:
                        # A cancelled waiter must not abandon an ordered ingest ticket.
                        drain = asyncio.create_task(_check_and_start_next_turn(session_id))
                        _background_tasks.add(drain)
                        drain.add_done_callback(_background_tasks.discard)
                        await asyncio.shield(drain)
                        if session_id in _active_turns:
                            return
                    await asyncio.sleep(_CLAUDE_PENDING_PROMPT_POLL_S)
            finally:
                if _claude_prompt_waiters.get(session_id) is asyncio.current_task():
                    _claude_prompt_waiters.pop(session_id, None)

        with scheduled_run_scope(None, session_id=session_id):
            waiter = asyncio.create_task(_wait_for_prompt(), name=f"claude-prompt-{session_id}")
        _claude_prompt_waiters[session_id] = waiter
        _background_tasks.add(waiter)
        waiter.add_done_callback(_background_tasks.discard)

    def _holds_for_sign_in(conv_id: str, error: Mapping[str, Any] | None) -> bool:
        """
        Return whether a turn's refusal should wait for a launcher sign-in instead of failing.

        Only a main-session Claude message that never reached the pane
        qualifies: the launcher in front of ``claude`` is showing a sign-in
        address, so the message can be sent unchanged once the person signs in.
        A sub-agent dispatch fails as before, since its launch bookkeeping
        times out on its own.

        :param conv_id: Session whose background turn was refused.
        :param error: The harness ``response.failed`` error.
        :returns: ``True`` when the message should be queued again and held.
        """
        if (
            error is None
            or error.get("code") != "databricks_sign_in_pending"
            or not error.get("undelivered")
            or _session_harness_name(conv_id) != "claude-native"
            or conv_id not in _turn_message_bodies
            or conv_id in _interrupted_sessions
            or _is_sub_agent_session(conv_id)
        ):
            return False
        hold = _sign_in_holds.get(conv_id)
        if hold is None:
            # A message the server queued too long ago fails while it can still be recorded.
            return time.monotonic() < _sign_in_hold_deadline(_turn_message_bodies[conv_id])
        if hold.holds >= _SIGN_IN_HOLD_MAX_REPEATS or time.monotonic() >= hold.deadline:
            # The wait ran out, or the pane kept asking after it looked signed in: this
            # refusal stands, and so do those of the messages queued during the wait.
            return False
        return True

    def _holds_for_busy_pane(conv_id: str, error: Mapping[str, Any] | None) -> bool:
        """
        Return whether a turn's refusal goes back to the queue for a busy Claude pane.

        The pane hid its input box after the queue let the message through, before
        anything was typed. Queued, it waits outside the delivery's readiness budget.

        :param conv_id: Session whose background turn was refused.
        :param error: The harness ``response.failed`` error.
        :returns: ``True`` when the message should be queued again.
        """
        from omnigent.harnesses.claude_native.bridge import ClaudeInputBoxBusy

        return (
            error is not None
            and error.get("code") == ClaudeInputBoxBusy.code
            and bool(error.get("undelivered"))
            and _session_harness_name(conv_id) == "claude-native"
            and conv_id in _turn_message_bodies
            and conv_id not in _interrupted_sessions
        )

    def _requeue_message_for_busy_pane(conv_id: str) -> bool:
        """Queue a message the busy pane refused first again, for the prompt waiter."""
        body = _turn_message_bodies[conv_id]
        history = _session_histories.get(conv_id)
        if history and history[-1].get("content") == body.get("content"):
            # The queue records the message again when it sends it.
            history.pop()
        if conv_id in _cancel_hold or _is_stale_for_cancel(conv_id, body):
            _logger.info(
                "Dropping busy-pane requeue for %s because a subtree cancel is active",
                conv_id,
                extra={"session_id": conv_id},
            )
            return False
        _session_message_buffers.setdefault(conv_id, []).insert(0, body)
        _logger.info(
            "Queueing a message for %s again until the native terminal can take input",
            conv_id,
            extra={"session_id": conv_id, "event_name": "native_input_held_for_busy_pane"},
        )
        return True

    def _is_sub_agent_session(conv_id: str) -> bool:
        """Return whether *conv_id* runs a sub-agent dispatch rather than a main session."""
        snapshot = _session_snapshot_cache.get(conv_id)
        return (
            get_subagent_work(conv_id) is not None
            or conv_id in _child_session_parents
            or (snapshot is not None and snapshot.parent_session_id is not None)
        )

    def _hold_message_for_sign_in(conv_id: str, error: Mapping[str, Any]) -> bool:
        """
        Queue a sign-in-refused message first again and pause the queue for the sign-in.

        The sign-in watcher releases the pause once the agent can take input,
        and the pending-prompt waiter then sends the queue in order.

        :param conv_id: Session whose message the launcher's sign-in refused.
        :param error: The harness refusal, carrying the sign-in title and link.
        """
        body = _turn_message_bodies[conv_id]
        history = _session_histories.get(conv_id)
        if history and history[-1].get("content") == body.get("content"):
            # The queue records the message again when it sends it.
            history.pop()
        if conv_id in _cancel_hold or _is_stale_for_cancel(conv_id, body):
            _logger.info(
                "Dropping sign-in requeue for %s because a subtree cancel is active",
                conv_id,
                extra={"session_id": conv_id},
            )
            return False
        _session_message_buffers.setdefault(conv_id, []).insert(0, body)
        hold = _sign_in_holds.get(conv_id)
        if hold is None:
            hold = _sign_in_holds[conv_id] = _SignInHold(deadline=_sign_in_hold_deadline(body))
        hold.holds += 1
        hold.waiting = True
        _logger.info(
            "Holding a message for %s until its Databricks sign-in completes (refusal %d)",
            conv_id,
            hold.holds,
            extra={"session_id": conv_id, "event_name": "native_input_held_for_sign_in"},
        )
        if hold.holds == 1:
            notice = asyncio.get_running_loop().create_task(
                _post_sign_in_hold_notice(conv_id, error), name=f"sign-in-hold-notice-{conv_id}"
            )
            _background_tasks.add(notice)
            notice.add_done_callback(_background_tasks.discard)
        _start_sign_in_watch(conv_id)
        return True

    def _message_held_for_sign_in(conv_id: str) -> bool:
        """Return whether a queued message waits on the session's sign-in, without resuming it."""
        hold = _sign_in_holds.get(conv_id)
        return hold is not None and hold.waiting

    def _claim_sign_in_release(conv_id: str) -> bool:
        """
        Return whether a held message is being sent without the person resending it.

        A message still waiting on the sign-in is claimed: only the watcher resumes it.
        One the expired wait already resent needs no claim.
        """
        hold = _sign_in_holds.get(conv_id)
        if hold is None:
            return False
        if hold.waiting:
            hold.releasing = True
            return True
        return hold.resent

    def _release_sign_in_hold(conv_id: str) -> None:
        """Resume a queue paused for a sign-in."""
        hold = _sign_in_holds.get(conv_id)
        if hold is not None:
            hold.waiting = False
            hold.releasing = False

    def _sign_in_hold_waiting(session_id: str) -> bool:
        """Return whether queued input still waits on a sign-in; an expired wait resumes."""
        hold = _sign_in_holds.get(session_id)
        if hold is None or not hold.waiting:
            return False
        if hold.releasing or time.monotonic() < hold.deadline:
            return True
        hold.waiting = False
        hold.resent = True
        _logger.warning(
            "Databricks sign-in for %s did not complete before its wait ran out; "
            "resending its message",
            session_id,
            extra={"session_id": session_id},
        )
        return False

    async def _check_and_start_next_turn(
        session_id: str, *, require_idle_native_pane: bool = False
    ) -> None:
        with scheduled_run_scope(None, session_id=session_id):
            await _drain_next_turn(session_id, require_idle_native_pane=require_idle_native_pane)

    def _maybe_drain_queued_native_turn(session_id: str) -> None:
        """Schedule a FIFO drain when a native session is idle with buffered input."""
        if (
            session_id not in _active_turns
            and session_id not in _cancel_hold
            and session_id not in _awaiting_native_turn_idle
            and _external_status_settling_counts.get(session_id, 0) <= 0
            and _is_native_harness(session_id)
            and _native_pane_status.get(session_id) not in _IN_FLIGHT_SESSION_STATUSES
            and _session_message_buffers.get(session_id)
            and not _sign_in_hold_waiting(session_id)
        ):
            existing = _native_recovery_drains.get(session_id)
            if existing is not None and not existing.done():
                return
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                return
            drain_task = loop.create_task(
                _check_and_start_next_turn(session_id, require_idle_native_pane=True)
            )
            _native_recovery_drains[session_id] = drain_task

            def _cleanup_drain(done_task: asyncio.Task[None]) -> None:
                _background_tasks.discard(done_task)
                if _native_recovery_drains.get(session_id) is done_task:
                    _native_recovery_drains.pop(session_id, None)
                if not done_task.cancelled():
                    exc = done_task.exception()
                    if exc is not None:
                        _logger.warning(
                            "Buffered native turn drain failed for %s: %s",
                            session_id,
                            exc,
                            exc_info=exc,
                            extra={"session_id": session_id},
                        )

            drain_task.add_done_callback(_cleanup_drain)
            _background_tasks.add(drain_task)

    async def _drain_next_turn(session_id: str, *, require_idle_native_pane: bool = False) -> None:
        _entry_delete_epoch = _session_delete_epochs.get(session_id, 0)
        _seq = _ingest_next_seq.get(session_id, 0)
        _ingest_next_seq[session_id] = _seq + 1
        _cond = _ingest_cond.get(session_id)
        if _cond is None:
            _cond = asyncio.Condition()
            _ingest_cond[session_id] = _cond
        try:
            async with _cond:
                while _ingest_now_serving.get(session_id, 0) != _seq:
                    if (
                        _ingest_cond.get(session_id) is not _cond
                        or _session_delete_epochs.get(session_id, 0) != _entry_delete_epoch
                    ):
                        return
                    await _cond.wait()
        except asyncio.CancelledError:
            _retire_ingest_ticket(session_id, _seq, _cond, task_prefix="retire-drain")
            raise
        try:
            _cur_task = asyncio.current_task()
            if _cur_task is not None and _native_recovery_drains.get(session_id) is _cur_task:
                _native_recovery_drains.pop(session_id, None)
            if (
                _ingest_cond.get(session_id) is not _cond
                or _session_delete_epochs.get(session_id, 0) != _entry_delete_epoch
            ):
                return
            if session_id in _active_turns or session_id in _cancel_hold:
                return
            if require_idle_native_pane and (
                session_id in _awaiting_native_turn_idle
                or _external_status_settling_counts.get(session_id, 0) > 0
            ):
                return

            buf = _session_message_buffers.get(session_id)
            if not buf:
                _rewake_parent_if_inbox_stranded(session_id)
                return

            if (
                _is_native_harness(session_id)
                and _native_pane_status.get(session_id) in _IN_FLIGHT_SESSION_STATUSES
                and (require_idle_native_pane or buf[0].get("delivery_mode") == "queue")
            ):
                # Recovery drains and explicit queue waits hold for idle instead of steering.
                return

            if _sign_in_hold_waiting(session_id):
                _start_claude_prompt_waiter(session_id)
                return
            if _session_harness_name(session_id) == "antigravity-native" and _agy_observed_running(
                session_id
            ):
                _start_claude_prompt_waiter(session_id)
                return
            if session_id in _agy_queued_pane_checks and await _agy_waits_for_idle_pane(
                session_id
            ):
                _start_claude_prompt_waiter(session_id)
                return
            try:
                pending_bridge_dir = await _pending_claude_prompt_bridge_dir(session_id, buf[0])
            except (HTTPException, httpx.HTTPError, RuntimeError, OSError):
                # Nothing else resumes this queue, so a failed pane check hands it to the
                # waiter, which retries until the check succeeds.
                _logger.warning(
                    "Failed to check the Claude prompt before sending queued input for %s; "
                    "retrying",
                    session_id,
                    exc_info=True,
                    extra={"session_id": session_id},
                )
                _start_claude_prompt_waiter(session_id)
                return
            # Stop/delete/subtree_cancel can clear or hold the queue mid-check.
            if (
                session_id in _cancel_hold
                or _ingest_cond.get(session_id) is not _cond
                or _session_delete_epochs.get(session_id, 0) != _entry_delete_epoch
            ):
                return
            if require_idle_native_pane and (
                session_id in _awaiting_native_turn_idle
                or _external_status_settling_counts.get(session_id, 0) > 0
                or (
                    _is_native_harness(session_id)
                    and _native_pane_status.get(session_id) in _IN_FLIGHT_SESSION_STATUSES
                )
            ):
                return
            buf = _session_message_buffers.get(session_id)
            if not buf:
                return
            if pending_bridge_dir is not None:
                _start_claude_prompt_waiter(session_id, pending_bridge_dir)
                return

            # A buffered claude-sdk /compact must dispatch as its OWN turn: the
            # SDK runs native compaction only when /compact is the turn prompt,
            # but the default non-native drain coalesces the whole buffer and
            # dispatches only the last body — burying a /compact behind a later
            # message and silently no-opping it (the runner already returned 200,
            # so the server won't fall back). Each input that needs final
            # admission must also open its own turn, in queue order.
            _drain_is_acp = is_acp_harness(_session_harness_name(session_id))
            if (
                _is_native_harness(session_id)
                or any(_is_sdk_compact_body(b) for b in buf)
                or any(b.get("input_admission_required") is True for b in buf)
                or any(b.get("_approval_notice") is True for b in buf)
                or any(b.get("workflow_run_id") is not None for b in buf)
                or buf[0].get("delivery_mode") == "queue"
                or (_drain_is_acp and buf[0].get("runtime_notice") is True)
            ):
                drained: list[dict[str, Any]] = []
                while buf:
                    candidate = buf.pop(0)
                    if not _is_stale_for_cancel(session_id, candidate):
                        drained = [candidate]
                        break
                if not buf:
                    _session_message_buffers.pop(session_id, None)
                if not drained:
                    return
            elif any(
                b.get("delivery_mode") == "queue"
                or (_drain_is_acp and b.get("runtime_notice") is True)
                for b in buf
            ):
                # Preserve legacy coalescing for leading omitted-mode messages while
                # keeping every explicit queue or queued ACP notice in its own turn.
                first_queue_idx = next(
                    idx
                    for idx, item in enumerate(buf)
                    if item.get("delivery_mode") == "queue"
                    or (_drain_is_acp and item.get("runtime_notice") is True)
                )
                drained = [
                    candidate
                    for candidate in buf[:first_queue_idx]
                    if not _is_stale_for_cancel(session_id, candidate)
                ]
                del buf[:first_queue_idx]
                if not buf:
                    _session_message_buffers.pop(session_id, None)
                if not drained:
                    while buf:
                        candidate = buf.pop(0)
                        if not _is_stale_for_cancel(session_id, candidate):
                            drained = [candidate]
                            break
                    if not buf:
                        _session_message_buffers.pop(session_id, None)
                    if not drained:
                        return
            else:
                drained = [
                    candidate
                    for candidate in buf
                    if not _is_stale_for_cancel(session_id, candidate)
                ]
                buf.clear()
                _session_message_buffers.pop(session_id, None)
                if not drained:
                    return
            next_body = drained[-1]
            _turn_stamp[session_id] = _record_input_stamp(session_id, next_body)
            _refresh_buffered_input_admission(session_id, next_body)

            # Route the drained bodies as this turn starts: every user body's
            # mentions count (the coalesced non-native drain dispatches only the
            # last one), and the note joins the content that starts the turn.
            _member_note = _route_member_inputs(session_id, drained)
            if _member_note and isinstance(next_body.get("content"), list):
                next_body["content"] = [
                    {"type": "input_text", "text": _member_note},
                    *next_body["content"],
                ]

            history_entries = [_history_message_from_body(body) for body in drained]
            _session_histories.setdefault(session_id, []).extend(history_entries)

            with scheduled_run_scope(_shared_scheduled_run(drained), session_id=session_id):
                if _is_sdk_compact_body(next_body):
                    # This buffered /compact now dispatches as its own turn. Mirror the
                    # idle path: publish the spinner up front AND set the flag, so
                    # (a) the relay swallows the executor's own duplicate in_progress
                    # (single spinner), and (b) _on_proxy_stream_end publishes `failed`
                    # if the turn ends without a `response.compaction.completed` (a real
                    # executor path — the compaction-complete event can be None) rather
                    # than stranding the spinner. The prior turn has ended, so showing
                    # "Compacting…" now is accurate.
                    _publish_event(
                        session_id,
                        {"type": "response.compaction.in_progress", "task_id": session_id},
                    )
                    _sdk_compact_inprogress.add(session_id)
                _begin_turn_slot(
                    session_id, next_body, inputs=drained, history_entries=history_entries
                )
                _turn_pending_ids[session_id] = {
                    pending_id
                    for body in drained
                    if isinstance(pending_id := body.get("pending_id"), str)
                }
                _publish_turn_status(session_id, "running")
                if _session_harness_name(session_id) == "pi-native":
                    _awaiting_native_turn_idle.add(session_id)
                _turn_task = asyncio.create_task(
                    _run_turn_bg(
                        next_body, session_id, _cli_runtime_lifecycle.turn_token(session_id)
                    ),
                    name=f"turn-cont-{session_id}",
                )
                _active_turns[session_id] = _turn_task
                _turn_task.add_done_callback(
                    _background_tasks.discard,
                )
                _background_tasks.add(_turn_task)
        finally:
            async with _cond:
                if _ingest_cond.get(session_id) is _cond:
                    _ingest_now_serving[session_id] = _seq + 1
                    _cond.notify_all()

    app.state.check_and_start_next_turn = _check_and_start_next_turn

    async def _post_subagent_wake_notice(
        parent_id: str,
        notice: str,
        child_id: str,
        created_by: str | None,
        *,
        is_rewake: bool = False,
        wake_generation: int | None = None,
    ) -> None:
        # A failed child has already reported a terminal result to its parent.
        # A dedicated child runner can learn the lineage from the session snapshot.
        if _native_pane_status.get(parent_id) == "failed":
            has_parent = (
                _session_has_parent.get(parent_id, False)
                or (await _session_snapshot(parent_id)).parent_session_id is not None
            )
            if has_parent and _native_pane_status.get(parent_id) == "failed":
                _subagent_wake_pending.discard(parent_id)
                return
        delivered = await _deliver_subagent_wake_post(
            server_client,
            parent_id,
            notice,
            created_by=created_by,
            wake_generation=wake_generation,
        )
        if delivered:
            _stranded_wake_parents.discard(parent_id)
            if is_rewake:
                _last_rewake_notice[parent_id] = notice
        else:
            _subagent_wake_pending.discard(parent_id)
            _stranded_wake_parents.add(parent_id)
            _logger.warning(
                "Sub-agent wake POST failed for parent=%s child=%s after %d attempt(s); "
                "result remains in the parent inbox; the wake will be re-attempted "
                "after the next tunnel reconnect or parent turn",
                parent_id,
                child_id,
                _WAKE_POST_MAX_ATTEMPTS,
                extra={"session_id": runner_primary_session_id()},
            )

    def _owes_parent_wake(entry: _SubagentWorkEntry) -> bool:
        """Whether this child's terminal result owes its parent an inbox wake."""
        return entry_owes_parent_wake(entry, _session_harness_name(entry.parent_session_id))

    def _max_unread_inbox_dispatch_generation(session_id: str, fallback: int) -> int:
        inbox = _session_inboxes.get(session_id)
        if inbox is None:
            return fallback
        items = [inbox.get_nowait() for _ in range(inbox.qsize())]
        highest = fallback
        for item in items:
            inbox.put_nowait(item)
            raw_gen = item.get("dispatch_generation")
            if type(raw_gen) is int and raw_gen > highest:
                highest = raw_gen
        return highest

    def _schedule_inbox_wake(
        session_id: str,
        notice_for_pending: Callable[[int], str],
        *,
        source_id: str,
        created_by: str | None,
        is_rewake: bool = False,
        wake_generation: int | None = None,
    ) -> None:
        inbox = _session_inboxes.get(session_id)
        if inbox is None:
            return
        if wake_generation is not None and wake_generation < _known_cancel_generation.get(
            session_id, 0
        ):
            return
        if session_id in _subagent_wake_pending:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        notice = notice_for_pending(inbox.qsize())
        if is_rewake and notice == _last_rewake_notice.get(session_id):
            return
        _subagent_wake_pending.add(session_id)
        _wake_task = loop.create_task(
            _post_subagent_wake_notice(
                session_id,
                notice,
                source_id,
                created_by,
                is_rewake=is_rewake,
                wake_generation=wake_generation,
            )
        )
        _wake_task.add_done_callback(_background_tasks.discard)
        _background_tasks.add(_wake_task)

    def _schedule_subagent_wake(entry: _SubagentWorkEntry, *, is_rewake: bool = False) -> None:
        if entry.parent_session_id == entry.child_session_id:
            return
        if entry.disposed_reason is not None:
            return
        # A codex-native internal thread (a /side side chat) is consumed inside
        # the parent's own app-server, so waking the parent would inject a
        # notice into a chat the user is reading. A delegated Codex job is the
        # exception: its labels prove Codex spawned it for work the parent asked
        # for, and an Omnigent-registered child of a Codex parent still wakes it
        # (D12). ``entry_owes_parent_wake`` is the whole rule; the stranded-wake
        # rescue calls it too.
        if not _owes_parent_wake(entry):
            _logger.info(
                "Sub-agent wake suppressed for parent=%s child=%s wrapper=%s origin=%s "
                "registered_by=%s (Codex-internal thread)",
                entry.parent_session_id,
                entry.child_session_id,
                entry.wrapper_label,
                entry.native_origin,
                entry.registered_by,
                extra={"session_id": runner_primary_session_id()},
            )
            return
        wake_gen = _max_unread_inbox_dispatch_generation(
            entry.parent_session_id, entry.dispatch_generation
        )
        _schedule_inbox_wake(
            entry.parent_session_id,
            lambda pending: _format_subagent_wake_notice(
                agent=entry.agent,
                title=entry.title,
                status=entry.status,
                pending=pending,
                placement_label=entry.placement_label,
                output=entry.output,
            ),
            source_id=entry.child_session_id,
            created_by=entry.created_by,
            is_rewake=is_rewake,
            wake_generation=wake_gen,
        )

    def _schedule_async_result_wake(session_id: str, *, is_rewake: bool = False) -> None:
        latest = _latest_async_results.get(session_id)
        if latest is None:
            return
        _finished_at, handle_id, tool_name, status, dispatch_gen = latest
        wake_gen = _max_unread_inbox_dispatch_generation(session_id, dispatch_gen)
        if wake_gen < _known_cancel_generation.get(session_id, 0):
            return
        _schedule_inbox_wake(
            session_id,
            lambda pending: _format_async_result_wake_notice(
                handle_id=handle_id, tool_name=tool_name, status=status, pending=pending
            ),
            source_id=handle_id,
            created_by=None,
            is_rewake=is_rewake,
            wake_generation=wake_gen,
        )

    def _unread_inbox_handle_ids(session_id: str) -> set[str]:
        inbox = _session_inboxes.get(session_id)
        if inbox is None:
            return set()
        # asyncio.Queue has no peek; cycling it without awaiting keeps its order.
        items = [inbox.get_nowait() for _ in range(inbox.qsize())]
        for item in items:
            inbox.put_nowait(item)
        return {handle_id for item in items if isinstance(handle_id := item.get("handle_id"), str)}

    def _schedule_latest_inbox_wake(session_id: str, *, is_rewake: bool = False) -> None:
        # Only a completion still waiting in the inbox is worth announcing.
        unread = _unread_inbox_handle_ids(session_id)
        latest_async = _latest_async_results.get(session_id)
        if latest_async is not None and (
            latest_async[1] not in unread
            or latest_async[4] < _known_cancel_generation.get(session_id, 0)
        ):
            _latest_async_results.pop(session_id, None)
            latest_async = None
        latest_work = latest_wake_eligible_subagent_work(
            [
                entry
                for entry in list_subagent_work(session_id)
                if entry.disposed_reason is None
                and (entry.delivered or entry.status == "launch_unconfirmed")
                and entry.child_session_id in unread
            ],
            _session_harness_name(session_id),
        )
        if latest_async is not None and (
            latest_work is None or latest_async[0] >= (latest_work.completed_at or 0.0)
        ):
            _schedule_async_result_wake(session_id, is_rewake=is_rewake)
        elif latest_work is not None:
            _schedule_subagent_wake(latest_work, is_rewake=is_rewake)

    def _wake_on_async_result(
        session_id: str, handle_id: str, tool_name: str, status: str
    ) -> None:
        from omnigent.runner.tool_dispatch import async_handle_dispatch_generation

        dispatch_gen = async_handle_dispatch_generation(handle_id)
        if dispatch_gen is None:
            dispatch_gen = _effective_turn_stamp(session_id)
        if dispatch_gen < _known_cancel_generation.get(session_id, 0):
            return
        _latest_async_results[session_id] = (
            time.time(),
            handle_id,
            tool_name,
            status,
            dispatch_gen,
        )
        if session_id in _active_turns:
            # The running turn may drain the result itself; its end decides.
            _deferred_async_result_wakes.add(session_id)
            return
        _schedule_async_result_wake(session_id)

    def _dispose_session_pending_work(session_id: str, generation: int) -> None:
        """Cancel local async handles/flows and dispose stale inbox/wake state."""
        from omnigent.runner.flows import cancel_session_flows
        from omnigent.runner.tool_dispatch import cancel_session_async_tasks

        if (async_tasks := _session_async_tasks.get(session_id)) is not None:
            cancel_session_async_tasks(async_tasks, before_generation=generation)
        cancel_session_flows(session_id, before_generation=generation)
        _subagent_work.dispose_subagent_work_before_generation(session_id, generation)
        inbox = _session_inboxes.get(session_id)
        if inbox is not None:
            kept: list[_JsonObject] = []
            for _ in range(inbox.qsize()):
                item = inbox.get_nowait()
                raw_gen = item.get("dispatch_generation")
                item_gen = raw_gen if type(raw_gen) is int else 0
                if item_gen >= generation:
                    kept.append(item)
            for item in kept:
                inbox.put_nowait(item)
        _deferred_async_result_wakes.discard(session_id)
        _stranded_wake_parents.discard(session_id)
        _subagent_wake_pending.discard(session_id)
        _last_rewake_notice.pop(session_id, None)
        latest_async = _latest_async_results.get(session_id)
        if latest_async is not None and latest_async[4] < generation:
            _latest_async_results.pop(session_id, None)

    global _async_result_waker
    _async_result_waker = _wake_on_async_result

    def _wake_for_delivered_result(entry: _SubagentWorkEntry) -> None:
        _stamp_subagent_result_item_soon(
            entry.child_session_id, entry.work_id, entry.status, entry.delivered_result_key
        )
        # A result for work a running flow dispatched is reported by the flow's
        # one end wake; re-wakes and stranded retries never consult the hold.
        if hold_child_wake(entry.parent_session_id, entry.child_session_id):
            return
        _schedule_subagent_wake(entry)

    def _rewake_parent_if_inbox_stranded(parent_session_id: str) -> None:
        inbox = _session_inboxes.get(parent_session_id)
        drained = inbox is None or inbox.empty()
        deferred_async_wake = parent_session_id in _deferred_async_result_wakes
        _deferred_async_result_wakes.discard(parent_session_id)
        if drained:
            # A drained inbox ends the stranding episode, so the recorded
            # re-wake no longer describes outstanding work; forget it or a
            # later episode's matching notice is wrongly deduped.
            _last_rewake_notice.pop(parent_session_id, None)
            _latest_async_results.pop(parent_session_id, None)
            _stranded_wake_parents.discard(parent_session_id)
        # A parent whose wake POST exhausted its retries has no pending flag,
        # but its inbox still holds an undelivered result — rescue it too.
        stranded_retry = parent_session_id in _stranded_wake_parents
        if (
            parent_session_id not in _subagent_wake_pending
            and not stranded_retry
            and not deferred_async_wake
        ):
            return
        _subagent_wake_pending.discard(parent_session_id)
        _stranded_wake_parents.discard(parent_session_id)
        if drained:
            return
        _schedule_latest_inbox_wake(parent_session_id, is_rewake=True)

    async def _retry_stranded_wakes_soon() -> None:
        # Paced rounds: a failed re-attempt lands the parent back in
        # _stranded_wake_parents (see _post_subagent_wake_notice), so a later
        # round picks it up once the handshake has had more time. In-flight
        # attempts are deduped by _subagent_wake_pending. Recovery is bounded:
        # a parent still failing after the last round stays stranded until the
        # NEXT tunnel reconnect or an explicit parent turn re-attempts it.
        for delay_s in _STRANDED_WAKE_RETRY_DELAYS_S:
            await _subagent_work._wake_retry_sleep(delay_s)
            if not _stranded_wake_parents:
                return
            for parent_id in list(_stranded_wake_parents):
                _stranded_wake_parents.discard(parent_id)
                inbox = _session_inboxes.get(parent_id)
                if inbox is None or inbox.empty():
                    continue
                _logger.info(
                    "Re-attempting stranded sub-agent wake for parent=%s after reconnect",
                    parent_id,
                    extra={"session_id": runner_primary_session_id()},
                )
                # Deliberately not is_rewake=True: skip the _last_rewake_notice
                # dedup so the notice always re-sends after a reconnect; the
                # drained-inbox check above prevents true duplicates.
                _schedule_latest_inbox_wake(parent_id)

    def _retry_stranded_wakes() -> None:
        # A wake POST that exhausted its bounded retries (the server was down
        # when the child finished) left the result in the parent's inbox with
        # nothing scheduled to re-deliver it — the wake is the sole delivery
        # signal for an idle parent. The tunnel just reconnected, so the
        # server is reachable again: re-attempt one wake per stranded parent
        # whose inbox still holds results.
        if not _stranded_wake_parents:
            return
        if _stranded_wake_retry_task and not _stranded_wake_retry_task[0].done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        _retry_task = loop.create_task(_retry_stranded_wakes_soon())
        _stranded_wake_retry_task[:] = [_retry_task]

        def _clear_retry_refs(task: asyncio.Task[None]) -> None:
            _background_tasks.discard(task)
            if _stranded_wake_retry_task and _stranded_wake_retry_task[0] is task:
                _stranded_wake_retry_task.clear()
            # Surface an unexpected failure instead of a GC-time warning;
            # recovery degrades to the next reconnect or explicit parent turn.
            if not task.cancelled() and task.exception() is not None:
                _logger.warning(
                    "Stranded sub-agent wake retry loop failed: %r",
                    task.exception(),
                    extra={"session_id": runner_primary_session_id()},
                )

        _retry_task.add_done_callback(_clear_retry_refs)
        _background_tasks.add(_retry_task)

    async def _post_untracked_subagent_terminal(
        child_session_id: str,
        *,
        status: str,
        output: str | None,
        require_parent: bool = False,
        terminal: TerminalEnvelope | None = None,
        sdk_peer_delivery: dict[str, str] | None = None,
        response_id: str | None = None,
    ) -> None:
        """Report a terminal edge for a sub-agent whose work is not tracked here.

        A cross-host child's runner is not the parent's runner, so local
        delivery has no parent inbox to reach; posting the edge to the server
        routes it through the parent-runner forward. The same report recovers a
        local child whose work entry a restart wiped, one polling interval
        sooner than the reconciliation backstop. A child is known either by a
        recorded ``sub_agent_name`` or by a parent on its snapshot; under
        ``require_parent`` the snapshot must confirm that parent, so a top-level
        session never reports. Single-shot: the report carries no dispatch id,
        so a late retry could complete the child's next entry.

        :param child_session_id: The sub-agent child session id.
        :param status: Server-vocabulary status, e.g. ``"completed"``.
        :param output: The child's terminal output text, or ``None``.
        :param require_parent: When ``True``, report only if the session
            snapshot names a parent; a top-level session is skipped.
        """
        from omnigent.native._native_post_delivery import post_external_session_status

        if require_parent:
            snapshot = await _session_snapshot(child_session_id)
            if not snapshot.parent_session_id:
                return
        try:
            if sdk_peer_delivery is not None:
                response = await server_client.post(
                    f"/v1/sessions/{child_session_id}/events",
                    json={
                        "type": "external_session_status",
                        "data": {
                            **(
                                terminal.model_dump(
                                    exclude={"child_id", "parent_id", "status", "error"},
                                    exclude_none=True,
                                )
                                if terminal is not None
                                else {}
                            ),
                            **(
                                {"terminal_error": terminal.error}
                                if terminal is not None and terminal.error is not None
                                else {}
                            ),
                            "status": status,
                            "output": output,
                            "response_id": response_id,
                            "sdk_peer_delivery": sdk_peer_delivery,
                        },
                    },
                )
                response.raise_for_status()
            else:
                await post_external_session_status(
                    server_client,
                    session_id=child_session_id,
                    status=status,
                    output=output,
                    terminal=terminal,
                    response_id=response_id,
                )
        except Exception:
            _logger.warning(
                "Failed to report an untracked sub-agent terminal status for %s",
                child_session_id,
                exc_info=True,
                extra={"session_id": child_session_id},
            )

    def _post_untracked_subagent_terminal_soon(
        child_session_id: str,
        *,
        status: str,
        output: str | None,
        require_parent: bool = False,
        terminal: TerminalEnvelope | None = None,
        sdk_peer_delivery: dict[str, str] | None = None,
        response_id: str | None = None,
    ) -> None:
        """Schedule :func:`_post_untracked_subagent_terminal` on the loop.

        :param require_parent: Forwarded to the scheduled report; when
            ``True`` the report is skipped unless the session snapshot names
            a parent.
        """
        reported = _SUBAGENT_REPORTED_TERMINAL_STATUS.get(status)
        if reported is None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(
            _post_untracked_subagent_terminal(
                child_session_id,
                status=reported,
                output=output,
                require_parent=require_parent,
                terminal=terminal,
                sdk_peer_delivery=sdk_peer_delivery,
                response_id=response_id,
            )
        )
        task.add_done_callback(_background_tasks.discard)
        _background_tasks.add(task)

    def _mark_subagent_terminal_and_wake(
        child_session_id: str,
        *,
        status: str,
        output: str | None,
        result_key: str | None = None,
        reported_by_server: bool = False,
        only_if_work_id: str | None = None,
        terminal_data: Mapping[str, object] | None = None,
        error: Mapping[str, object] | None = None,
        recovered: bool = False,
        terminal: TerminalEnvelope | None = None,
        confirmed_completion: bool = False,
        confirmed_cancellation: bool = False,
    ) -> _SubagentDeliveryAck:
        if status == "launch_unconfirmed":
            ack = _subagent_work.report_subagent_launch_unconfirmed(child_session_id)
            if ack.delivered_now and ack.entry is not None:
                _schedule_subagent_wake(ack.entry)
            return ack
        entry = get_subagent_work(child_session_id)
        terminal_error = terminal_data.get("terminal_error") if terminal_data is not None else None
        if error is None and isinstance(terminal_error, dict):
            error = terminal_error
        if error is None and status == "failed" and output:
            error = {"message": output}
        identity_data = (
            terminal_data if terminal_data is not None else _turn_identities.get(child_session_id)
        )
        if terminal is None:
            terminal = TerminalEnvelope.from_data(
                child_session_id,
                parent_id=entry.parent_session_id if entry is not None else None,
                status=status,
                data=identity_data,
                error=error,
                recovered=recovered
                or (identity_data is not None and identity_data.get("recovered") is True),
            )
        ack = mark_subagent_work_terminal(
            child_session_id,
            status=status,
            output=output,
            result_key=result_key,
            only_if_work_id=only_if_work_id,
            terminal=terminal,
            confirmed_completion=confirmed_completion,
            confirmed_cancellation=confirmed_cancellation,
        )
        if ack.entry is not None and ack.delivered_now:
            _wake_for_delivered_result(ack.entry)
        if ack.entry is not None and ack.delivered:
            _settle_member_obligation_for_child(ack.entry)
        elif (
            not ack.delivered
            and ack.entry is None
            and child_session_id in _session_sub_agent_names
        ):
            # This session is a sub-agent this runner serves, but its work
            # lives on the parent's runner (cross-host) or was lost (restart):
            # hand the terminal edge back to the server, whose sub-agent path
            # forwards it to the parent runner that owns the inbox.
            _post_untracked_subagent_terminal_soon(
                child_session_id, status=status, output=output, terminal=terminal
            )
        elif (
            not ack.delivered
            and ack.entry is None
            and child_session_id not in _session_sub_agent_names
            and not reported_by_server
            and not _is_native_harness(child_session_id)
        ):
            # A ``sys_session_create`` child is known only by its snapshot's
            # parent: that gate keeps a top-level session quiet, a native
            # child reports through its forwarder, and a server-routed edge
            # must not loop back.
            _post_untracked_subagent_terminal_soon(
                child_session_id,
                status=status,
                output=output,
                require_parent=True,
                terminal=terminal,
            )
        return ack

    # Seam for the entrypoint's launch reaper (and tests): terminal delivery
    # that also schedules the parent wake POST, not just the inbox insert.
    app.state.mark_subagent_terminal_and_wake = _mark_subagent_terminal_and_wake

    async def _subagent_child_status(child_session_id: str) -> str | None:
        return await _fetch_session_status(server_client, child_session_id)

    app.state.subagent_child_status = _subagent_child_status

    def _peer_copy_payload(
        peer_turn: dict[str, object],
        *,
        child_session_id: str,
        status: str,
        result_key: str | None,
        output: str | None,
    ) -> _JsonObject:
        """Build the silent-copy payload the parent's inbox drain renders."""
        entry = get_subagent_work(child_session_id)
        if entry is not None:
            agent, title = entry.agent, entry.title
        else:
            name = _session_sub_agent_names.get(child_session_id)
            agent = title = name or child_session_id
        payload: _JsonObject = {
            "type": "peer_copy",
            "child_session_id": child_session_id,
            "agent": agent,
            "title": title,
            "status": status,
            "result_key": result_key,
            "output": (output or "")[: _subagent_work._PEER_COPY_OUTPUT_MAX_CHARS],
        }
        for field in (
            "parent_session_id",
            "peer_id",
            "result_item_id",
            "ref",
            "sender_session_id",
            "sender_title",
            "sender_origin",
            "excerpt",
        ):
            value = peer_turn.get(field)
            if isinstance(value, str):
                payload[field] = value
        return payload

    def _stamp_subagent_result_item_soon(
        child_session_id: str, work_id: str, status: str, result_key: str | None
    ) -> asyncio.Task[bool] | None:
        """Best-effort pin an undrained parent result's terminal status and item.

        Later peer and self-started turns can finish before the parent drains
        her result. Pin its item when it is delivered, before those turns land.
        """
        from omnigent.runner.tool_dispatch import _patch_subagent_label

        entry = get_subagent_work(child_session_id)
        if entry is None or entry.work_id != work_id:
            return None
        previous = entry.recovery_result
        if previous is not None:
            if entry.recovery_turn_started:
                return None
            if previous[1] != result_key and not (
                previous[0] == "completed"
                and status in {"failed", "stopped", "killed"}
                and result_key is None
            ):
                return None
        snapshot_output = entry.output if result_key is None else None
        snapshot_terminal = entry.terminal
        explicit_empty = status == "completed" and snapshot_output == ""
        empty_stamp = entry.empty_result_stamp
        if (
            explicit_empty
            and empty_stamp is not None
            and (
                not empty_stamp.done()
                or (
                    not empty_stamp.cancelled()
                    and empty_stamp.exception() is None
                    and empty_stamp.result()
                )
            )
        ):
            return empty_stamp
        entry.recovery_result = (status, result_key, snapshot_output)
        lock = _subagent_work.in_flight_send_lock(child_session_id)
        tracked_entry: _SubagentWorkEntry = entry

        async def _stamp() -> bool:
            async with lock:
                if get_subagent_work(child_session_id) is not tracked_entry:
                    return False
                current = tracked_entry.recovery_result
                assert current is not None
                pinned_status, pinned_key, pinned_output = current
                if pinned_key is None and pinned_status == "completed" and pinned_output == "":
                    pinned_key = EMPTY_SUBAGENT_RESULT_ITEM
                if pinned_key is None:
                    text = pinned_output or (
                        "[System: sub-agent completed with no output]"
                        if pinned_status == "completed"
                        else ""
                    )
                    is_error = pinned_status == "failed" and bool(text)
                    item_data: _JsonObject = (
                        {"source": "execution", "code": "subagent_result", "message": text}
                        if is_error
                        else {
                            "role": "assistant",
                            "agent": tracked_entry.agent,
                            "content": [{"type": "output_text", "text": text}],
                        }
                    )
                    digest = hashlib.sha256(text.encode()).hexdigest()
                    try:
                        response = await server_client.post(
                            f"/v1/sessions/{child_session_id}/events",
                            json={
                                "type": "external_conversation_item",
                                "data": {
                                    "item_type": "error" if is_error else "message",
                                    "item_data": item_data,
                                    "source_id": (
                                        f"subagent-result:{work_id}:{pinned_status}:{digest}"
                                    ),
                                },
                            },
                            timeout=30.0,
                        )
                        response.raise_for_status()
                        pinned_key = response.json().get("item_id")
                    except (httpx.HTTPError, ValueError) as exc:
                        _logger.warning(
                            "Failed to persist sub-agent result for child=%s: %s",
                            child_session_id,
                            exc,
                        )
                        return False
                    if not isinstance(pinned_key, str) or not pinned_key:
                        _logger.warning(
                            "Missing persisted sub-agent result id for child=%s", child_session_id
                        )
                        return False
                if get_subagent_work(child_session_id) is not tracked_entry:
                    return False
                if (
                    tracked_entry.recovery_result == current
                    and tracked_entry.delivered_result_key is None
                    and pinned_key != EMPTY_SUBAGENT_RESULT_ITEM
                ):
                    tracked_entry.delivered_result_key = pinned_key
                error = await _patch_subagent_label(
                    server_client,
                    child_session_id,
                    _subagent_work.SUBAGENT_RESULT_ITEM_LABEL_KEY,
                    f"{work_id}:{pinned_status}:{pinned_key}",
                    extra_labels=snapshot_terminal.identity_labels(RESULT_IDENTITY_LABEL_PREFIX)
                    if snapshot_terminal is not None
                    else None,
                )
            if error is not None:
                _logger.warning(
                    "Failed to stamp sub-agent result item for child=%s: %s",
                    child_session_id,
                    error,
                )
            return error is None

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return None
        task = loop.create_task(_stamp())
        if explicit_empty:
            entry.empty_result_stamp = task

        def _finished(task: asyncio.Task[bool]) -> None:
            _background_tasks.discard(task)
            if (
                get_subagent_work(child_session_id) is None
                and not lock.locked()
                and _subagent_work._in_flight_send_locks.get(child_session_id) is lock
            ):
                _subagent_work._in_flight_send_locks.pop(child_session_id, None)

        task.add_done_callback(_finished)
        _background_tasks.add(task)
        return task

    def _record_peer_turn_copy(
        child_session_id: str,
        peer_turn: object,
        *,
        status: str,
        result_key: str | None,
        output: str | None,
    ) -> None:
        """Record a silent copy, pinning the undrained parent's outcome if needed."""
        if not isinstance(peer_turn, dict):
            return
        parent_id = peer_turn.get("parent_session_id")
        key = peer_turn.get("result_item_id")
        if not isinstance(parent_id, str) or not isinstance(key, str):
            return
        # Quiet turns still settle the restart pin and recovered placeholder.
        if not _subagent_work._is_quiet_output(output):
            _subagent_work.record_peer_copy(
                parent_id,
                child_session_id,
                key,
                _peer_copy_payload(
                    peer_turn,
                    child_session_id=child_session_id,
                    status=status,
                    result_key=result_key,
                    output=output,
                ),
            )
        entry = get_subagent_work(child_session_id)
        if (
            entry is not None
            and not entry.recovered
            and entry.delivered
            and entry.delivered_result_key is not None
            and child_session_id not in _subagent_work._drained_delivered_subagent_results
        ):
            _stamp_subagent_result_item_soon(
                child_session_id, entry.work_id, entry.status, entry.delivered_result_key
            )
        if (
            entry is not None
            and entry.recovered
            and entry.status not in _SUBAGENT_TERMINAL_STATUSES
        ):
            # A bare idle's placeholder would otherwise be reaped as a failure.
            # Its prior drained result must stay acknowledged after removal.
            _subagent_work.unregister_subagent_work(
                child_session_id, work_id=entry.work_id, remember_drained_delivery=True
            )

    _subagent_recovery = build_subagent_recovery(
        app,
        _background_tasks=_background_tasks,
        _schedule_subagent_wake=_schedule_subagent_wake,
        _session_inboxes=_session_inboxes,
        _session_snapshot=_session_snapshot,
        _session_sub_agent_names=_session_sub_agent_names,
        _subagent_recovery_tasks=_subagent_recovery_tasks,
        _wake_for_delivered_result=_wake_for_delivered_result,
        server_client=server_client,
    )
    _cancel_subagent_recovery = _subagent_recovery.cancel_subagent_recovery
    _deliver_retained_subagent_results = _subagent_recovery.deliver_retained_subagent_results
    _ensure_subagent_work_entry = _subagent_recovery.ensure_subagent_work_entry
    _parent_is_nested_subagent = _subagent_recovery.parent_is_nested_subagent
    _recover_sub_agent_name = _subagent_recovery.recover_sub_agent_name
    _recover_undrained_subagent_results = _subagent_recovery.recover_undrained_subagent_results
    _start_subagent_recovery = _subagent_recovery.start_subagent_recovery

    def _subagent_work_id_for_session(conv_id: str) -> str | None:
        entry = get_subagent_work(conv_id)
        return entry.work_id if entry is not None else None

    async def _check_remote_member_liveness() -> None:
        """Run the slow remote-member liveness sweep for the entrypoint."""
        await check_remote_member_liveness(
            server_client=server_client,
            mark_terminal=_mark_subagent_terminal_and_wake,
        )

    app.state.check_remote_member_liveness = _check_remote_member_liveness

    def _session_has_active_work(session_id: str) -> bool:
        """Pane/turn liveness plus any non-terminal registered sub-agent work.

        An interrupt can reach a child before its forwarder's first ``running``
        edge; the registered entry proves the dispatch is real, so the stale-Stop
        guard must not treat the child as idle.
        """
        if native_session_has_active_work(
            _native_pane_status.get(session_id), session_id in _active_turns
        ):
            return True
        entry = get_subagent_work(session_id)
        return entry is not None and entry.status not in _SUBAGENT_TERMINAL_STATUSES

    _native_interrupt_runner = NativeInterruptRunner(
        server_client=server_client,
        resource_registry=resource_registry,
        publish_event=_publish_event,
        mark_subagent_terminal_and_wake=_mark_subagent_terminal_and_wake,
        session_sub_agent_names=_session_sub_agent_names,
        session_has_active_work=_session_has_active_work,
        codex_bridge_state_for_session=_codex_native_bridge_state_and_dir_for_session,
        client_safe_error_detail=_client_safe_error_detail,
        logger=_logger,
        subagent_work_id_for_session=_subagent_work_id_for_session,
        runtime_lock_for_session=_cli_runtime_lock,
        cancel_session_turn=_cancel_inprocess_turn,
    )
    app.state.native_interrupt_runner = _native_interrupt_runner

    def _discard_comment_relay(session_id: str, relay: ClaudeNativeToolRelay) -> None:
        """Unbind and close *relay*, unless another path already replaced it.

        Removal is by relay instance rather than by session id: a
        replacement installed while the caller was working owns the entry
        and has already closed *relay*, so popping the key would tear down
        the newer relay instead of the intended one.

        :param session_id: Session/conversation id the relay was bound to.
        :param relay: The relay instance the caller installed.
        :returns: None.
        """
        binding = _session_comment_relays.get(session_id)
        if binding is None or binding.relay is not relay:
            return
        del _session_comment_relays[session_id]
        relay.close()

    async def _ensure_comment_relay_started(
        session_id: str,
        *,
        bridge_id: str | None = None,
        explicit_bridge_dir: Path | None = None,
        await_notify: bool = False,
        session_labels: Mapping[str, str] | None = None,
        retry_mcp_discovery: bool = False,
        effective_spec_entry: _SpecEntry | None = None,
    ) -> None:
        import json as _json

        from omnigent.harnesses.claude_native.bridge import (
            BRIDGE_ID_LABEL_KEY,
            TOOLS_CHANGED_READY_TIMEOUT_S,
            ClaudeBridgeNotReady,
            bridge_dir_for_bridge_id,
            post_tools_changed,
            start_tool_relay,
        )

        workflows_enabled = await server_workflows_enabled(server_client)

        try:
            spec_entry = (
                effective_spec_entry
                if effective_spec_entry is not None
                else await _resolve_session_spec_entry(session_id)
            )
        except OmnigentError:
            # Resolution failed; this is not the same as a session that
            # resolves to no spec. A relay already serving the session was
            # built from a real spec, so replacing it with the fallback
            # surface would withdraw spec-gated tools the agent does grant.
            # Keep it: once resolution recovers, the resolved spec differs
            # from the stored one and the relay rebuilds then.
            binding = _session_comment_relays.get(session_id)
            if binding is not None and binding.workflows_enabled == workflows_enabled:
                return
            spec_entry = binding.spec_entry if binding is not None else None

        # The bridge dir, when the caller pinned it down or handed over the
        # labels it comes from. Deriving it any other way costs a server
        # round trip, which a session whose agent has not changed must not
        # pay on every turn.
        known_bridge_dir: Path | None = None
        if explicit_bridge_dir is not None:
            known_bridge_dir = explicit_bridge_dir
        elif bridge_id is not None:
            known_bridge_dir = bridge_dir_for_bridge_id(bridge_id or session_id)
        elif session_labels is not None:
            known_bridge_dir = bridge_dir_for_bridge_id(
                session_labels.get(BRIDGE_ID_LABEL_KEY) or session_id
            )

        # Same agent and no bridge hint to check against: skip the lookup that
        # would cost a server round trip. This rests on a bridge id only ever
        # being reassigned alongside the agent (a native-harness-family
        # switch), which the spec comparison already caught. The callers that
        # can reassign it independently — the terminal-launch and per-harness
        # startup paths — all pass a bridge hint and take the branch below.
        peer_for_relay = _session_peer_messaging_enabled.get(session_id, False)
        open_for_relay = _session_open_enabled.get(session_id, False)
        allow_terminals_for_relay = _session_allow_terminals.get(session_id, True)
        relay_spec = _unwrap_spec_entry(spec_entry)
        current = _session_comment_relays.get(session_id)
        if (
            current is not None
            and current.spec_entry is spec_entry
            and current.peer_messaging_enabled == peer_for_relay
            and current.session_open_enabled == open_for_relay
            and current.allow_terminals == allow_terminals_for_relay
            and current.workflows_enabled == workflows_enabled
            and current.routing_available == routing_stamp()
            and known_bridge_dir is None
            and not (retry_mcp_discovery and current.mcp_discovery_failed)
        ):
            return

        bridge_dir = known_bridge_dir
        if bridge_dir is None:
            try:
                resolved_bridge_id = await _claude_native_bridge_id_with_optional_labels(
                    server_client=server_client,
                    session_id=session_id,
                    session_labels=session_labels,
                )
            except HTTPException:
                current = _session_comment_relays.get(session_id)
                if current is None:
                    raise
                bridge_dir = current.bridge_dir
                _logger.warning(
                    "Session labels unavailable; keeping the current native relay directory",
                    extra={"session_id": session_id},
                )
            else:
                bridge_dir = bridge_dir_for_bridge_id(resolved_bridge_id)
        skill_registry = await _session_skill_registry(session_id, spec_entry)

        # Re-read after the awaits above: a concurrent caller may have
        # installed a relay that already matches the current agent.
        current = _session_comment_relays.get(session_id)
        if (
            current is not None
            and current.spec_entry is spec_entry
            and current.workflows_enabled == workflows_enabled
            and current.routing_available == routing_stamp()
            and current.bridge_dir == bridge_dir
            and current.peer_messaging_enabled == peer_for_relay
            and current.session_open_enabled == open_for_relay
            and current.allow_terminals == allow_terminals_for_relay
            and not (retry_mcp_discovery and current.mcp_discovery_failed)
        ):
            return

        from omnigent.runner.tool_dispatch import (
            build_native_relay_tool_schemas,
            filter_terminal_tool_schemas,
            filter_workflow_tool_schemas,
        )

        relay_routing = routing_stamp()
        relay_schemas: list[_JsonObject] = build_native_relay_tool_schemas(
            relay_spec,
            peer_messaging_enabled=peer_for_relay,
            session_open_enabled=open_for_relay,
            skill_registry=skill_registry,
            terminal_access_requests_enabled=server_client is not None,
        )
        relay_schemas = filter_workflow_tool_schemas(relay_schemas, enabled=workflows_enabled)
        relay_schemas = filter_terminal_tool_schemas(
            relay_schemas, enabled=allow_terminals_for_relay
        )
        from omnigent.tools.browser_agent_tools import filter_native_relay_browser_tools

        relay_schemas = await filter_native_relay_browser_tools(
            relay_schemas,
            session_id=session_id,
            server_client=server_client,
            session_labels=session_labels,
        )
        mcp_discovery_failed = False
        if relay_spec is not None and relay_spec.mcp_servers:
            # Native terminals consume the persistent relay, not per-turn schemas.
            mcp = await ProxyMcpManager(session_id, server_client).schemas_for(relay_spec)
            relay_schemas.extend(mcp.schemas)
            mcp_discovery_failed = bool(mcp.failures)
            for service, error in mcp.failures.items():
                _logger.warning(
                    "Native relay MCP %r unavailable: %s",
                    service,
                    error,
                    extra={"session_id": session_id},
                )
            current = _session_comment_relays.get(session_id)
            if (
                current is not None
                and current.spec_entry is spec_entry
                and current.workflows_enabled == workflows_enabled
                and current.routing_available == routing_stamp()
                and current.bridge_dir == bridge_dir
                and current.peer_messaging_enabled == peer_for_relay
                and current.session_open_enabled == open_for_relay
                and current.allow_terminals == allow_terminals_for_relay
                and not (retry_mcp_discovery and current.mcp_discovery_failed)
            ):
                return

        _captured_session_id = session_id
        # ponytail: one lock per relay; split by path only if recovery contention matters.
        _native_file_changes_lock = asyncio.Lock()

        async def _relay_tool_executor(
            name: str,
            arguments: _JsonObject,
        ) -> _JsonObject:
            result_str = await ProxyMcpManager(
                _captured_session_id,
                server_client,
                publish_event=_publish_event,
                execution_registry=mcp_execution_registry,
                reattach_client_factory=mcp_reattach_client_factory,
            ).call_tool(relay_spec, name, arguments)
            try:
                return cast(_JsonObject, _json.loads(result_str))
            except _json.JSONDecodeError:
                return {"result": result_str}

        async def _observe_native_file_changes(payload: _JsonObject) -> None:
            """Record native file-mutating tool calls in the session's registry.

            Non-git workspaces track changes only through
            ``FilesystemRegistry.record_change``, which the runner's
            ``sys_os_write``/``sys_os_edit`` dispatch calls; a native harness
            writing through its own tools (Claude Code's ``Write``/``Edit``)
            never reaches it, so ``GET .../changes`` stayed empty. The relay's
            ``/hook/observe-tool`` delivers every PostToolUse event here so
            those writes are recorded too. Best-effort: failures are logged
            and never surface to the hook.

            :param payload: Hook JSON object from ``/hook/observe-tool``.
            """
            from omnigent.runner.native_file_observer import (
                native_file_changes,
                observer_path_within_reach,
                resolve_native_original,
            )
            from omnigent.runner.slow_io import run_slow_io
            from omnigent.runner.tool_dispatch import _maybe_signal_changed_files

            async def _read_text(path: str) -> str | None:
                environment = resource_registry.resolve_environment(
                    _captured_session_id, "default", relay_spec
                )
                env_cwd = getattr(environment, "cwd", None)
                if isinstance(env_cwd, Path) and not observer_path_within_reach(
                    env_cwd, getattr(environment, "sandbox", None), path
                ):
                    return None
                result = await environment.read(path, max_bytes=1_048_576, regular_only=True)
                content = result.get("content")
                return content if not result.get("error") and isinstance(content, str) else None

            async def _read_edited_text(path: str) -> str | None:
                try:
                    return await _read_text(path)
                except Exception:
                    _logger.debug(
                        "could not read %r after a native edit",
                        path,
                        exc_info=True,
                        extra={"session_id": _captured_session_id},
                    )
                    return None

            try:
                changes = native_file_changes(payload)
                if not changes:
                    return
                registry = await _resolve_session_fs_registry(_captured_session_id)
                if registry is None:
                    return
                async with _native_file_changes_lock:
                    for change in changes:
                        try:
                            if registry.needs_snapshot(change.path):
                                current = (
                                    await _read_text(change.move_path or change.path)
                                    if change.patch is not None
                                    else None
                                )
                                original = await run_slow_io(
                                    resolve_native_original, change, current
                                )
                                if original is not None:
                                    registry.seed_snapshot(
                                        change.path, original, session_id=_captured_session_id
                                    )
                        except Exception:
                            _logger.warning(
                                "native original recovery failed for session=%s path=%r",
                                _captured_session_id,
                                change.path,
                                exc_info=True,
                                extra={"session_id": _captured_session_id},
                            )
                        await registry.record_tracked_change(
                            change.path,
                            change.operation,
                            _captured_session_id,
                            functools.partial(_read_edited_text, change.path),
                        )
                _maybe_signal_changed_files(
                    _captured_session_id,
                    _publish_event,
                    now=asyncio.get_running_loop().time(),
                )
            except Exception:
                _logger.warning(
                    "native file-change recording failed for session=%s",
                    _captured_session_id,
                    exc_info=True,
                    extra={"session_id": _captured_session_id},
                )

        async def _permission_tier_control(event: dict[str, object]) -> dict[str, object]:
            """Bind AG hook phases to this runner's actual host state."""
            try:
                event_type = event.get("type")
                if event_type == "permission_tier_inspect":
                    arguments = event.get("arguments")
                    if not isinstance(arguments, dict):
                        raise ValueError("Invalid tool arguments")
                    binding, decision = permission_tiers.inspect(
                        _captured_session_id,
                        call_id=cast(str, event.get("call_id")),
                        name=cast(str, event.get("name")),
                        arguments=arguments,
                        expected_revision=cast(int, event.get("expected_revision")),
                        local_execution=True,
                        origin_receipt=event.get("pi_origin_receipt"),
                        execution_operation_id=event.get("execution_operation_id"),
                    )
                    return {
                        **decision_payload(decision),
                        "call_id": binding.call_id,
                        "session_id": binding.session_id,
                        "name": binding.name,
                        "arguments_digest": binding.arguments_digest,
                        "host_id": binding.host_id,
                        "tier_revision": binding.tier_revision,
                        "permission_tiers_capability": PERMISSION_TIERS_CAPABILITY,
                        "rule_id": decision.rule_id,
                    }
                if event_type == "permission_tier_authorize":
                    authorized = permission_tiers.authorize(
                        _captured_session_id,
                        call_id=event.get("call_id"),
                        name=event.get("name"),
                        arguments_digest=event.get("arguments_digest"),
                        expected_revision=event.get("expected_revision"),
                        origin_receipt=event.get("pi_origin_receipt"),
                    )
                    if not authorized:
                        raise ValueError("Permission authorization stale")
                    state = permission_tiers.state(_captured_session_id)
                    if state is None:
                        raise ValueError("Permission state unavailable")
                    return {
                        "authorized": True,
                        "session_id": _captured_session_id,
                        "host_id": state.host_id,
                        "call_id": cast(str, event["call_id"]),
                        "tier_revision": state.revision,
                        "permission_tiers_capability": PERMISSION_TIERS_CAPABILITY,
                    }
                if event_type == "permission_tier_execute":
                    arguments = event.get("arguments")
                    executed = isinstance(arguments, dict) and permission_tiers.verify_execute(
                        _captured_session_id,
                        call_id=event.get("call_id"),
                        revision=event.get("expected_revision"),
                        arguments_digest=event.get("arguments_digest"),
                        name=cast(str, event.get("name")),
                        arguments=arguments,
                        operation_id=event.get("operation_id"),
                        step=event.get("step"),
                        origin_receipt=event.get("pi_origin_receipt"),
                    )
                    return {"executed": executed}
                if event_type == "permission_tier_finish":
                    finished = permission_tiers.finish(
                        _captured_session_id,
                        call_id=event.get("call_id"),
                        revision=event.get("expected_revision"),
                        origin_receipt=event.get("pi_origin_receipt"),
                    )
                    return {"finished": finished}
            except (KeyError, OSError, TypeError, ValueError):
                return {"error": "permission_tier_stale"}
            return {"error": "invalid_input"}

        try:
            if current is not None and current.bridge_dir == bridge_dir:
                # Native policy hooks can cache the relay URL/token at startup.
                relay = current.relay
                relay.update_tools(relay_schemas, _relay_tool_executor)
            else:
                with scheduled_run_scope(None, session_id=session_id):
                    relay = start_tool_relay(
                        bridge_dir=bridge_dir,
                        tools=relay_schemas,
                        tool_executor=_relay_tool_executor,
                        loop=asyncio.get_running_loop(),
                        policy_client=server_client,
                        session_id=session_id,
                        file_change_observer=_observe_native_file_changes,
                        permission_tier_control=_permission_tier_control,
                    )
        except (OSError, RuntimeError):
            _logger.warning(
                "Failed to start comment relay for session=%s",
                session_id,
                exc_info=True,
                extra={"session_id": session_id},
            )
            return
        superseded = _session_comment_relays.get(session_id)
        _session_comment_relays[session_id] = _CommentRelayBinding(
            relay=relay,
            spec_entry=spec_entry,
            bridge_dir=bridge_dir,
            peer_messaging_enabled=peer_for_relay,
            session_open_enabled=open_for_relay,
            allow_terminals=allow_terminals_for_relay,
            mcp_discovery_failed=mcp_discovery_failed,
            workflows_enabled=workflows_enabled,
            routing_available=relay_routing,
        )
        # Close last: the new advertisement is already written, and
        # ClaudeNativeToolRelay.close only unlinks a tool_relay.json that
        # still points at the relay being closed, so a shared bridge dir
        # keeps the new file.
        if superseded is not None and superseded.relay is not relay:
            superseded.relay.close()

        async def _notify_tools_changed() -> None:
            from threading import Event

            cancelled = Event()
            loop = asyncio.get_running_loop()
            deadline = loop.time() + TOOLS_CHANGED_READY_TIMEOUT_S
            try:
                while True:
                    try:
                        await _BRIDGE_NOTIFICATIONS.run(
                            post_tools_changed, bridge_dir, timeout_s=0.0, cancelled=cancelled
                        )
                        break
                    except ClaudeBridgeNotReady:
                        remaining = deadline - loop.time()
                        if remaining <= 0:
                            raise
                        await asyncio.sleep(min(0.05, remaining))
            except (RuntimeError, OSError):
                # Fire-and-forget below, so anything escaping here resurfaces as
                # an unretrieved task exception at ERROR. Re-advertising the tool
                # list is best-effort; a stale list costs one turn, a dead task
                # loop costs the session.
                _logger.debug(
                    "tools-changed notification skipped for session=%s (bridge server not ready)",
                    session_id,
                    exc_info=True,
                    extra={"session_id": session_id},
                )
            finally:
                # Cancelling an executor future does not stop its worker thread.
                cancelled.set()

        if await_notify:
            await _notify_tools_changed()
        else:
            with scheduled_run_scope(None, session_id=session_id):
                _notify_task = asyncio.create_task(
                    _notify_tools_changed(), name=f"tools-changed:{session_id}"
                )
            _background_tasks.add(_notify_task)
            _notify_task.add_done_callback(_background_tasks.discard)

    async def _permission_turn_refusal(session_id: str) -> JSONResponse | None:
        """Confirm the tier before admitting a turn to the live runtime."""
        from omnigent.server.permission_tiers import (
            LIVE_PERMISSION_SWITCH_PREFIX,
            read_permission_state,
        )

        permission_state = permission_tiers.state(session_id)
        if (
            permission_state is not None
            and permission_state.status in {"switching", "blocked"}
            and (permission_state.transaction_id or "").startswith(LIVE_PERMISSION_SWITCH_PREFIX)
        ):
            return JSONResponse(
                status_code=409,
                content={
                    "error": "permission_tier_switching",
                    "detail": "Wait for permission switching to finish.",
                },
            )
        committed_tier = _permission_tier_commits.get(session_id)
        if committed_tier is not None and committed_tier[0].startswith(
            LIVE_PERMISSION_SWITCH_PREFIX
        ):
            harness = _session_harness_name(session_id)
            snapshot = await _session_payload_for_host_spawn_check(server_client, session_id)
            labels = snapshot.get("labels") if isinstance(snapshot, dict) else None
            if not isinstance(labels, dict) or harness is None:
                return JSONResponse(status_code=503, content={"error": "server_state_unavailable"})
            state = read_permission_state(labels, harness=harness)
            if (state.status, state.tier, state.revision) != (
                "ready",
                committed_tier[1],
                committed_tier[2],
            ):
                return JSONResponse(
                    status_code=409, content={"error": "permission_tier_switching"}
                )
            if _permission_tier_commits.get(session_id) == committed_tier:
                _permission_tier_commits.pop(session_id)
        return None

    async def _run_turn_bg(
        msg_body: _JsonObject,
        conv: str,
        expected_turn_token: str,
        *,
        live_client: httpx.AsyncClient | None = None,
        live_runtime_token: str | None = None,
        live_guard: asyncio.Future[str] | None = None,
    ) -> None:
        _subagent_wake_pending.discard(conv)
        # Capture our own task so the finally floor can identity-compare before
        # clearing the slot (see below).
        _own_task = asyncio.current_task()
        _turn_message_bodies[conv] = msg_body
        _own_epoch = _turn_bind_epoch.get(conv)

        def owns_turn() -> bool:
            """Whether this task still owns the session's turn generation."""
            return (
                _own_task is not None
                and _active_turns.get(conv) is _own_task
                and _turn_bind_epoch.get(conv) == _own_epoch
            )

        # A fresh turn is binding: whatever desync the previous turn ended on is
        # resolved now. Also clear a stale publish-once token (e.g. left set by a
        # wedged stream that never reached its own _on_proxy_stream_end) so it
        # can't suppress this turn's legitimate terminal publish.
        _desynced_sessions.discard(conv)
        _desync_terminalized.pop(conv, None)
        handed_off = [False]
        # Locate any uncoded exception logged below in the turn phase (this task's
        # context carries it for its lifetime). Coded errors keep their own phase.
        with (
            scheduled_run_scope(_turn_occurrences.get(conv), session_id=conv),
            phase_scope(ErrorPhase.TURN),
        ):
            try:
                # Shared for the whole stream: a reclaim waits the turn out (it
                # cancels first, which is what makes the wait short), while a
                # handshake arriving mid-turn is answered rather than queued.
                async with _cli_runtime_lock(conv).shared():
                    if live_client is not None:
                        warm = warm_runtime_state(
                            _cli_runtime_lifecycle,
                            process_manager,
                            conv,
                            expected_runtime_token=live_runtime_token,
                        )
                        if warm.status != "ready" or warm.client is not live_client:
                            if live_guard is not None and not live_guard.done():
                                live_guard.set_result("cold")
                            return
                    stale_cancel = _is_stale_for_cancel(conv, msg_body)
                    start_error = _cli_runtime_lifecycle.turn_start_error(
                        conv, expected_turn_token
                    )
                    if stale_cancel or start_error is not None:
                        if live_guard is not None and not live_guard.done():
                            live_guard.set_result("cold")
                        if stale_cancel or _cli_runtime_lifecycle.turn_superseded_by_cancel(
                            conv, expected_turn_token
                        ):
                            _on_proxy_stream_end(conv, cancelled=True, admission_refused=True)
                        else:
                            _on_proxy_stream_end(conv, error={"message": start_error})
                        return
                    if _should_claim_approval_notice(
                        conv, msg_body
                    ) and not await _claim_queued_approval_notice(conv, msg_body):
                        if live_guard is not None and not live_guard.done():
                            live_guard.set_result("refused")
                        _refuse_approval_notice_claim(conv, msg_body)
                        return
                    _turn_stamp[conv] = _record_input_stamp(conv, msg_body)
                    if _own_task is not None:
                        _setup_phase_turns[conv] = _own_task
                    if live_client is None:
                        _cli_runtime_lifecycle.mark_starting(conv)
                        _cli_runtime_lifecycle.mark_live(conv)
                    await _run_turn_bg_setup_and_stream(
                        msg_body,
                        conv,
                        handed_off,
                        live_client=live_client,
                        live_runtime_token=live_runtime_token,
                        live_guard=live_guard,
                    )
            except _ContextWindowOverflow:
                # Re-raise so the streaming-phase handler (which publishes the
                # error event) is never shadowed by the generic except below.
                raise
            except _RefusedTurnCancelled:
                raise
            except asyncio.CancelledError as exc:
                owns_active_turn = owns_turn()
                _logger.error(
                    "turn cancelled for %s: %s",
                    conv,
                    exc,
                    exc_info=True,
                    extra=debug_event(
                        "runner_turn_cancelled",
                        session_id=conv,
                        turn_epoch=_own_epoch,
                        current_turn_epoch=_turn_bind_epoch.get(conv),
                        current_response_id=_live_response_id.get(conv),
                        runner_shutting_down=_shutting_down.is_set(),
                        interrupt_marked=conv in _interrupted_sessions,
                        desync_marked=conv in _desynced_sessions,
                        handed_to_harness=handed_off[0],
                        owns_active_turn=owns_active_turn,
                        task_cancel_count=_own_task.cancelling() if _own_task else None,
                    ),
                )
                if owns_active_turn:
                    if _is_stale_for_cancel(conv, msg_body):
                        _on_proxy_stream_end(
                            conv, cancelled=True, admission_refused=not handed_off[0]
                        )
                    elif conv in _interrupted_sessions:
                        _on_proxy_stream_end(conv, cancelled=True)
                    else:
                        _on_proxy_stream_end(conv, error={"message": f"turn setup failed: {exc}"})
                raise
            except Exception as exc:
                owns_active_turn = owns_turn()
                _logger.log(
                    logging.ERROR if owns_active_turn else logging.WARNING,
                    "turn setup failed for %s: %s",
                    conv,
                    exc,
                    exc_info=True,
                    extra={"session_id": conv},
                )
                if not owns_active_turn:
                    return
                detail = _client_safe_error_detail(exc, context="turn setup")
                error: dict[str, object] = {"message": f"turn setup failed: {detail}"}
                identity = _input_identity(msg_body)
                if not handed_off[0]:
                    if identity:
                        error["undelivered"] = True
                        _publish_event(
                            conv,
                            _response_failed_payload(
                                error,
                                input_identity=identity,
                            ),
                        )
                _on_proxy_stream_end(conv, error=error, input_identity=identity)
            finally:
                if _own_task is not None and _setup_phase_turns.get(conv) is _own_task:
                    _setup_phase_turns.pop(conv, None)
                # Permanent-wedge floor: guarantee _active_turns is never left stale,
                # however the body exits — including a BaseException that escapes
                # ``except Exception``. A setup-phase abnormal exit otherwise leaves
                # the slot set and every later message buffers forever.
                #
                # Identity compare-and-clear: only finalize when the slot STILL holds
                # THIS turn's own task. A turn that ended cleanly already popped its
                # slot via _on_proxy_stream_end, which schedules a continuation that
                # can bind a NEW turn's task under the same conv — a bare
                # ``conv in _active_turns`` check would then let this stale finally
                # clobber the newer turn (the same class of bug the ExecutorAdapter
                # identity CAS fixes). When the slot is a None sentinel or a
                # different task, this turn is already accounted for — skip.
                if owns_turn():
                    _on_proxy_stream_end(conv)
                if _turn_message_bodies.get(conv) is msg_body:
                    _turn_message_bodies.pop(conv, None)
                if live_guard is not None and not live_guard.done():
                    live_guard.set_result("cold")

    def _turn_reasoning(conv: str, msg_body: _JsonObject) -> _JsonObject | None:
        """Reasoning block to forward on a turn, or ``None`` when unset.

        An explicit per-event value wins; otherwise the session's remembered
        effort (session-init snapshot or a later ``effort_change``) applies, so
        an in-process harness sees the same effort a native TUI got on its argv.

        :param conv: Session/conversation id.
        :param msg_body: The dispatched message body.
        :returns: ``{"effort": "<level>"}`` or ``None``.
        """
        raw = msg_body.get("reasoning")
        if "reasoning" in msg_body and raw is None:
            return None
        if isinstance(raw, dict):
            effort = raw.get("effort")
            if isinstance(effort, str) and effort:
                return {"effort": effort}
        remembered = _session_reasoning_effort.get(conv)
        return {"effort": remembered} if remembered else None

    async def _run_turn_bg_setup_and_stream(
        msg_body: _JsonObject,
        conv: str,
        handed_off: list[bool],
        *,
        live_client: httpx.AsyncClient | None = None,
        live_runtime_token: str | None = None,
        live_guard: asyncio.Future[str] | None = None,
    ) -> None:
        _dispatched_agent_id = cast(
            str | None, msg_body.get("agent_id")
        ) or _session_agent_ids.get(conv)
        if live_client is None:
            await _sync_session_agent(
                conv, _dispatched_agent_id, cast(str | None, msg_body.get("agent_revision"))
            )
        _note_session_harness_override(conv, cast(str | None, msg_body.get("harness_override")))
        spec_cache_generation = _session_cache_generation(conv)

        cached_spec_entry = _gated_session_spec_entry(conv)
        cached_spec = _unwrap_resolved_spec(cached_spec_entry)
        cached_spec_workdir = _resolved_spec_workdir(cached_spec_entry)
        needs_start_gate = False
        if cached_spec is None and spec_resolver is not None:
            _aid = _dispatched_agent_id
            if _aid:
                try:
                    resolved = await spec_resolver(_aid, conv)
                    if isinstance(resolved, ResolvedSpec):
                        cached_spec = _unwrap_resolved_spec(resolved)
                        cached_spec_workdir = _resolved_spec_workdir(resolved)
                        cached_spec_entry = resolved
                        needs_start_gate = True
                    elif resolved is not None:
                        cached_spec = resolved
                        cached_spec_entry = resolved
                        needs_start_gate = True
                except (httpx.HTTPError, RuntimeError):
                    _logger.warning(
                        "Spec resolution failed for %s",
                        conv,
                        exc_info=True,
                        extra={"session_id": conv},
                    )
            else:
                try:
                    cached_spec = await _resolve_session_agent_spec(conv)
                    cached_spec_entry = _session_spec_cache.get(conv)
                    cached_spec_workdir = _resolved_spec_workdir(cached_spec_entry)
                except (OmnigentError, httpx.HTTPError, RuntimeError):
                    _logger.warning(
                        "On-demand agent resolution failed for %s",
                        conv,
                        exc_info=True,
                        extra={"session_id": conv},
                    )

        _sa_name = await _recover_sub_agent_name(conv)
        # The child's workdir is rooted before _spec_with_workdir_paths below,
        # which joins relative local-tool paths onto whatever workdir is current.
        if _sa_name and cached_spec is not None:
            sub_entry = _native_runtime._resolve_sub_agent_spec_entry(cached_spec_entry, _sa_name)
            if sub_entry is None:
                # Warn unless the child was confirmed resolved (True = already cached).
                if _session_sub_agent_resolved.get(conv) is not True:
                    _warn_unresolved_sub_agent(conv, _sa_name, cached_spec)
            else:
                cached_spec_entry = sub_entry
                sub_spec = _unwrap_resolved_spec(sub_entry)
                needs_start_gate = needs_start_gate or sub_spec is not cached_spec
                cached_spec = sub_spec
                cached_spec_workdir = _resolved_spec_workdir(sub_entry)

        cached_spec = _spec_with_workdir_paths(cached_spec, cached_spec_workdir)

        harness_name: str | None = None
        raw_harness: str | None = None
        spawn_env: dict[str, str] | None = None
        instructions: str | None = None
        if cached_spec is not None:
            # The session's recorded override outranks the spec (mirrors
            # _initialize_session): the native terminal forward carries no
            # per-event harness_override, so resolving from the body alone
            # dropped a later turn back onto the spec's harness and evicted
            # the override harness mid-session.
            raw_harness = (
                _session_harness_overrides.get(conv)
                or cast(str | None, msg_body.get("harness_override"))
                or cached_spec.executor.config.get("harness")
                or cached_spec.executor.type
            )
            harness_name = canonicalize_harness(raw_harness) or raw_harness
            if needs_start_gate:
                cached_spec = await _apply_agent_start_gate(cached_spec, harness_name)
            cached_spec_entry = _rewrap_like(cached_spec_entry, cached_spec, cached_spec_workdir)
            if _session_cache_generation_is_current(conv, spec_cache_generation):
                _session_spec_cache[conv] = cached_spec_entry
                _session_spec_start_harness[conv] = (cached_spec_entry, harness_name)

        if conv not in _session_histories:
            _session_histories[conv] = (
                [] if is_native_harness(harness_name) else await _load_history_as_input(conv)
            )
            _attachment_restore_pending.discard(conv)
        else:
            await _restore_pending_session_attachments(conv)
        _raw_per_request_instructions = cast(str | None, msg_body.get("instructions"))
        if cached_spec is not None:
            spawn_env = _build_spawn_env_from_spec(
                cached_spec,
                cast(str, raw_harness),
                workdir=cached_spec_workdir,
                cwd=await _session_runtime_cwd(conv),
                model_override=cast(str | None, msg_body.get("model_override")),
                session_id=conv,
                resource_registry=resource_registry,
            )
            # Gated harnesses use nullable to avoid the fallback literal.
            _authored_bg = raw_author_instructions(cached_spec) is not None
            if harness_name in _GATED_COMPOSED_INSTRUCTION_HARNESSES:
                _initial_tools = (
                    opencode_startup_tool_schemas(cached_spec)
                    if harness_name == "opencode-native"
                    else []
                )
                instructions = build_instructions_nullable(
                    cached_spec,
                    _raw_per_request_instructions,
                    _initial_tools,
                    has_parent=_session_has_parent.get(conv, False),
                    framework_instructions=_global_framework_instructions(
                        _session_global_instructions.get(conv)
                    ),
                )
            else:
                instructions = build_instructions(
                    cached_spec,
                    _raw_per_request_instructions,
                    [],
                    has_parent=_session_has_parent.get(conv, False),
                    framework_instructions=_global_framework_instructions(
                        _session_global_instructions.get(conv)
                    ),
                )
            # Warn once per (conversation, harness, delivery) if the agent has
            # authored instructions but the harness can't deliver them.
            if _authored_bg and harness_name:
                _bg_caps = harness_capabilities().get(harness_name)
                _bg_delivery = (
                    _bg_caps.instruction_delivery
                    if _bg_caps is not None
                    else InstructionDelivery.UNKNOWN
                )
                _bg_warn_key = (harness_name, _bg_delivery)
                if _bg_warn_key not in _instruction_delivery_warned.get(conv, ()):
                    _instruction_delivery_warned.setdefault(conv, set()).add(_bg_warn_key)
                    if _bg_delivery in (
                        InstructionDelivery.NOT_DELIVERED,
                        InstructionDelivery.UNKNOWN,
                    ):
                        _logger.warning(
                            "agent instructions not delivered for session=%s "
                            "harness=%s delivery=%s — authored instructions "
                            "accepted but have no delivery channel on this harness.",
                            conv,
                            harness_name,
                            _bg_delivery.value,
                            extra={"session_id": conv},
                        )

        else:
            instructions = append_framework_instructions(
                _raw_per_request_instructions,
                _global_framework_instructions(_session_global_instructions.get(conv)),
            )

        ctx = TurnDispatch(
            agent_id=_dispatched_agent_id,
            harness=harness_name,
            spawn_env=spawn_env,
            spec_entry=cached_spec_entry,
            has_mcp_servers=(
                (cached_spec is not None and bool(cached_spec.mcp_servers))
                or msg_body.get("has_mcp_servers") is True
            ),
            instructions=instructions,
        )

        harness_body: _JsonObject = {
            "type": "message",
            "role": "user",
            "model": msg_body.get("model", ""),
            "usage_admission": msg_body.get("usage_admission"),
        }
        if isinstance(msg_body.get("peer_delivery"), dict):
            harness_body["peer_delivery"] = msg_body["peer_delivery"]
            if msg_body.get("peer_delivery_start") is True:
                harness_body["peer_delivery_start"] = True
        _authorized_shell = msg_body.get("authorized_native_shell_command")
        if isinstance(_authorized_shell, str):
            harness_body["authorized_native_shell_command"] = _authorized_shell
        # The routed model rides in-band on the forwarded message. This body is
        # built field by field (not copied), so it must be threaded explicitly:
        # the harness forwards it onto CreateResponseRequest.model_override and
        # the executor adapter into ExecutorConfig.model, which is how a native
        # terminal learns to switch models for this turn.
        _model_override = msg_body.get("model_override")
        if isinstance(_model_override, str) and _model_override:
            harness_body["model_override"] = _model_override
            _logger.info(
                "_run_turn_bg: conv=%s received model_override=%s (forwarding to harness)",
                conv,
                _model_override,
                extra={"session_id": conv},
            )
        # The web's stable id for this message: stamped on the turn's failure
        # so the server can settle exactly this queued entry, not the oldest.
        _stable_id = msg_body.get("stable_id")
        if isinstance(_stable_id, str) and _stable_id:
            harness_body["input_stable_id"] = _stable_id
        if msg_body.get("recovered") is True:
            harness_body["recovered"] = True
        harness_body.update(input_attributes(msg_body))
        for identity_field in ("turn_id", "input_id"):
            if isinstance(msg_body.get(identity_field), str):
                harness_body[identity_field] = msg_body[identity_field]
        if isinstance(msg_body.get("persisted_item_id"), str):
            harness_body["persisted_item_id"] = msg_body["persisted_item_id"]
        if msg_body.get("input_generation") is not None:
            harness_body["input_generation"] = msg_body["input_generation"]
        if (cancel_gen := _body_cancel_stamp(msg_body)) is not None:
            harness_body["_cancel_generation"] = cancel_gen
        for admission_field in (
            "input_admission_required",
            "input_admission_deadline",
            "strict_native_steer",
            "expected_native_turn_id",
        ):
            if admission_field in msg_body:
                harness_body[admission_field] = msg_body[admission_field]
        if (
            msg_body.get("pending_input_claim_required") is True
            and harness_name == "claude-native"
        ):
            harness_body["pending_input_claim_required"] = True
        if msg_body.get("_approval_notice") is True:
            harness_body["_approval_notice"] = True
            if isinstance(msg_body.get("_approval_notice_claim_id"), str):
                harness_body["_approval_notice_claim_id"] = msg_body["_approval_notice_claim_id"]
        if msg_body.get("delivery_mode") == "queue":
            harness_body["delivery_mode"] = "queue"
        # Resolve the effort for this turn — an explicit per-event value, else
        # the session's remembered one — then deliver only what this harness can
        # accept. The persisted effort is validated at create against the union
        # vocabulary, so a value that is legal there ("none" on an
        # Anthropic-family harness) can still be foreign here, and the executors
        # reject an unsupported value by failing the turn. The native launch path
        # filters the same way (see native/orchestration.py's ``--effort``
        # guard); an unknown harness is passed through rather than dropped, since
        # a plugin harness may accept efforts this registry has never heard of.
        _reasoning = _turn_reasoning(conv, msg_body)
        if _reasoning is not None:
            from omnigent.util.reasoning_effort import (
                CODEX_PERSISTENT_EFFORT,
                efforts_for_harness,
                format_supported,
            )

            _effort = _reasoning["effort"]
            _supported = efforts_for_harness(harness_name)
            if _supported is not None and harness_name == "codex-native":
                _supported = _supported | {CODEX_PERSISTENT_EFFORT}
            if _supported is None or _effort in _supported:
                harness_body["reasoning"] = _reasoning
            else:
                _logger.warning(
                    "_run_turn_bg: conv=%s dropping reasoning effort %r — harness %s accepts %s",
                    conv,
                    _effort,
                    harness_name,
                    format_supported(_supported) if _supported else "no effort override",
                )
        if harness_name == "claude-sdk" and (
            permission_mode := _session_permission_mode.get(conv)
        ):
            harness_body["permission_mode"] = permission_mode
        if harness_name == "codex" and (approval_mode := _session_approval_mode.get(conv)):
            harness_body["approval_mode"] = approval_mode
        harness_body.pop("acp_session_id", None)
        if is_acp_harness(harness_name):
            if acp_sid := _session_acp_session_id.get(conv):
                harness_body["acp_session_id"] = acp_sid
        if is_acp_permission_harness(harness_name):
            if acp_mode := _session_acp_mode.get(conv):
                harness_body["session_mode"] = acp_mode
                harness_body["session_mode_selection"] = _session_acp_mode_selection.get(conv)
            acp_perm_state = permission_tiers.state(conv)
            acp_tier = (
                acp_perm_state.tier
                if acp_perm_state is not None
                else ("auto" if harness_name == "ag-acp" else None)
            )
            if acp_tier is not None:
                harness_body["permission_tier"] = acp_tier
                harness_body["host_permission_full"] = acp_tier == "full"
            else:
                harness_body.pop("permission_tier", None)
                harness_body["host_permission_full"] = False
        if harness_name in {"codex", "claude-sdk"} and (
            service_tier := _session_service_tier.get(conv)
        ):
            harness_body["service_tier"] = service_tier
        if _session_histories[conv]:
            harness_body["content"] = _session_histories[conv]
        else:
            harness_body["content"] = msg_body.get(
                "content",
                [],
            )
        _content = cast(list[object], harness_body.get("content", []))
        _content_summary = []
        for _ci in _content:
            if isinstance(_ci, dict):
                _ct = _ci.get("type", "?")
                if _ct == "message":
                    _blocks = cast(list[object], _ci.get("content", []))
                    _block_types = [b.get("type") for b in _blocks if isinstance(b, dict)]
                    _content_summary.append(f"msg({_ci.get('role', '?')}, blocks={_block_types})")
                else:
                    _content_summary.append(str(_ct))
        _logger.info(
            "_run_turn_bg: conv=%s history_msgs=%d content_summary=%s",
            conv,
            len(_content),
            _content_summary[:20],
            extra={"session_id": conv},
        )

        if instructions:
            harness_body["instructions"] = instructions

        def _turn_spec_cache_is_current() -> bool:
            current_spec_entry = _session_spec_cache.get(conv)
            spec_matches = current_spec_entry is None or current_spec_entry is cached_spec_entry
            return spec_matches and _session_cache_generation_is_current(
                conv, spec_cache_generation
            )

        _raw_disc_cap = msg_body.get("discussion_capability")
        _turn_disc_cap = (
            dict(_raw_disc_cap)
            if isinstance(_raw_disc_cap, dict)
            else _session_discussion_capabilities.get(conv)
        )
        _disc_cap_gen = (
            int(_turn_disc_cap.get("generation", 0)) if isinstance(_turn_disc_cap, dict) else 0
        )
        _eph_block: str | None = None
        if isinstance(_turn_disc_cap, dict):
            _eph = _turn_disc_cap.get("ephemeral_evidence")
            _eph_entries = (
                list(_eph.values())
                if isinstance(_eph, dict)
                else _eph
                if isinstance(_eph, list)
                else []
            )
            _eph_lines = [
                f"- {ev.get('id', '?')}: {ev.get('title', '')} — {ev.get('excerpt', '')}"
                for ev in _eph_entries
                if isinstance(ev, dict)
            ]
            if _eph_lines:
                _eph_block = "## Ephemeral Discussion Evidence (turn-only context)\n" + "\n".join(
                    _eph_lines
                )

        async def _ensure_session_builtin_tool_schemas(
            *,
            check_routing: bool,
            fallback: list[_JsonObject] | None = None,
        ) -> tuple[list[_JsonObject], int | None]:
            # Built-in schemas depend on the effective spec, init flags,
            # process routing answer, and active turn discussion capability generation.
            builtin_tools: list[_JsonObject] = list(fallback) if fallback is not None else []
            for _ in range(3):
                epoch_before = _session_builtin_tool_schemas_epoch.get(conv, 0)
                routing_now = routing_stamp()
                cached_entry = _session_builtin_tool_schemas.get(conv)
                if (
                    cached_entry is not None
                    and cached_entry[0] is cached_spec_entry
                    and (not check_routing or cached_entry[1] == routing_now)
                    and cached_entry[2] == _disc_cap_gen
                ):
                    return list(cached_entry[3]), epoch_before

                built: list[_JsonObject] = []
                build_succeeded = True
                if cached_spec is not None:
                    _tmgr_registry = await _session_skill_registry(conv, cached_spec_entry)
                    try:
                        from omnigent.runner.tool_dispatch import discussions_flag_enabled
                        from omnigent.tools.manager import (
                            ToolManager,
                        )

                        _tmgr = ToolManager(
                            cached_spec,
                            workdir=_resolved_workdir_for_spec(
                                cached_spec_entry, runner_workspace
                            ),
                            peer_messaging_enabled=_session_peer_messaging_enabled.get(
                                conv, False
                            ),
                            session_open_enabled=_session_open_enabled.get(conv, False),
                            os_env_schema_only=True,
                            skill_registry=_tmgr_registry,
                            terminal_access_requests_enabled=server_client is not None,
                            discussions_enabled=bool(
                                discussions_flag_enabled(resource_registry) and _disc_cap_gen > 0
                            ),
                        )
                        built.extend(_tmgr.get_tool_schemas())
                    except (
                        ImportError,
                        ValueError,
                        RuntimeError,
                    ):
                        build_succeeded = False
                        _logger.warning(
                            "ToolManager schema build failed for %s",
                            conv,
                            exc_info=True,
                            extra={"session_id": conv},
                        )
                if not build_succeeded:
                    return builtin_tools, None
                builtin_tools = built
                if _session_builtin_tool_schemas_epoch.get(conv, 0) == epoch_before:
                    if _turn_spec_cache_is_current():
                        # Stamped before the MCP await below, so a cross-session routing
                        # flip during discovery is seen on the next turn.
                        _session_builtin_tool_schemas[conv] = (
                            cached_spec_entry,
                            routing_now,
                            _disc_cap_gen,
                            list(builtin_tools),
                        )
                    return builtin_tools, epoch_before
            return builtin_tools, None

        builtin_tools, builtin_epoch = await _ensure_session_builtin_tool_schemas(
            check_routing=True
        )

        mcp_tools: list[_JsonObject] = []
        if cached_spec and cached_spec.mcp_servers:
            from omnigent.runner.mcp_manager import compute_spec_hash

            _mcp_hash = compute_spec_hash(list(cached_spec.mcp_servers))
            if (
                _mcp_hash != _session_mcp_spec_hash.get(conv)
                or conv not in _session_mcp_tool_schemas
            ):
                _session_mcp_proxy = ProxyMcpManager(
                    conv,
                    server_client,
                    execution_registry=mcp_execution_registry,
                    reattach_client_factory=mcp_reattach_client_factory,
                )
                try:
                    mcp_result = await _session_mcp_proxy.schemas_for(
                        cached_spec,
                    )
                    mcp_tools = list(mcp_result.schemas)
                    if _turn_spec_cache_is_current():
                        _session_mcp_tool_schemas[conv] = list(mcp_tools)
                        _session_mcp_spec_hash[conv] = _mcp_hash
                except (
                    httpx.HTTPError,
                    RuntimeError,
                    ValueError,
                ):
                    _logger.warning(
                        "MCP schema resolution failed for %s",
                        conv,
                        exc_info=True,
                        extra={"session_id": conv},
                    )
                if (
                    builtin_epoch is None
                    or _session_builtin_tool_schemas_epoch.get(conv, 0) != builtin_epoch
                ):
                    builtin_tools, builtin_epoch = await _ensure_session_builtin_tool_schemas(
                        check_routing=False,
                        fallback=builtin_tools,
                    )
            else:
                mcp_tools = list(_session_mcp_tool_schemas.get(conv, ()))

        if isinstance(msg_body.get("allow_terminals"), bool):
            _session_allow_terminals[conv] = bool(msg_body["allow_terminals"])
            from omnigent.harnesses.pi_native.bridge import sync_terminal_access_state

            sync_terminal_access_state(conv, allow_terminals=_session_allow_terminals[conv])

        from omnigent.runner.tool_dispatch import (
            discussions_flag_enabled,
            filter_discussion_tool_schemas,
            filter_terminal_tool_schemas,
            filter_workflow_tool_schemas,
        )

        _turn_allow_terminals = _session_allow_terminals.get(conv, True)
        _spec_tools = filter_workflow_tool_schemas(
            builtin_tools + mcp_tools,
            enabled=await server_workflows_enabled(server_client),
        )
        _spec_tools = filter_terminal_tool_schemas(
            _spec_tools,
            enabled=_turn_allow_terminals,
        )
        _spec_tools = filter_discussion_tool_schemas(
            _spec_tools,
            enabled=discussions_flag_enabled(resource_registry),
            capability=_turn_disc_cap,
        )
        # Request-driven harnesses should not advertise browser tools when no
        # renderer is subscribed. Native harnesses ignore this per-turn list
        # and keep their session-scoped relay surface; their calls still use
        # the prompt no-renderer failure below. An absent hint from an older
        # server preserves the previous advertised surface. Only the spec
        # surface is filtered; request-supplied tools remain caller-owned.
        if msg_body.get("browser_renderer_available") is False:
            from omnigent.runner.tool_dispatch import strip_browser_tool_schemas

            _spec_tools = strip_browser_tool_schemas(_spec_tools)
        from omnigent.tools.browser_agent_tools import filter_turn_browser_tools

        _spec_tools = filter_turn_browser_tools(_spec_tools, msg_body)
        _client_tools = cast(list[_JsonObject], msg_body.get("tools") or [])
        if not _turn_allow_terminals:
            _client_tools = filter_terminal_tool_schemas(_client_tools, enabled=False)
        merged_tools = _merge_request_client_tools(_spec_tools, _client_tools)
        if cached_spec is not None and not is_native_harness(harness_name):
            # ACP/SDK startup text must follow the tools advertised for this
            # turn, including renderer-driven browser availability.
            _turn_parts = instruction_parts(
                cached_spec,
                _raw_per_request_instructions,
                merged_tools,
                has_parent=_session_has_parent.get(conv, False),
                framework_instructions=_global_framework_instructions(
                    _session_global_instructions.get(conv)
                ),
                fallback=harness_name not in _GATED_COMPOSED_INSTRUCTION_HARNESSES,
            )
            instructions = "\n\n".join(p.text for p in _turn_parts if p.text is not None) or None
            if instructions:
                harness_body["instructions"] = instructions
                if is_acp_harness(harness_name):
                    harness_body["instruction_parts"] = serialize_instruction_parts(_turn_parts)
            else:
                harness_body.pop("instructions", None)
                harness_body.pop("instruction_parts", None)
        if _eph_block:
            _base_instr = str(harness_body.get("instructions") or "")
            harness_body["instructions"] = (
                f"{_base_instr}\n\n{_eph_block}" if _base_instr else _eph_block
            )
            if is_acp_harness(harness_name):
                _parts = harness_body.get("instruction_parts")
                if isinstance(_parts, list):
                    _parts.append({"kind": "per_request", "text": _eph_block})
                else:
                    harness_body["instruction_parts"] = [
                        {"kind": "per_request", "text": _eph_block}
                    ]
        if merged_tools:
            harness_body["tools"] = merged_tools
        _spec_names = {
            name
            for t in _spec_tools
            if isinstance(t, dict) and (name := _schema_tool_name(t)) is not None
        }
        ctx.client_side_tool_names = frozenset(
            name
            for t in _client_tools
            if isinstance(t, dict)
            and (name := _schema_tool_name(t)) is not None
            and name not in _spec_names
        )

        if live_client is None:
            await _ensure_native_terminal_for_turn(conv, harness_name, lifecycle_locked=True)

        startup_envelope = _fresh_session_init_envelope(conv)
        startup_labels = startup_envelope.snapshot.labels if startup_envelope is not None else None

        if live_client is None and harness_name == "claude-native":
            await _ensure_comment_relay_started(
                conv,
                await_notify=False,
                session_labels=startup_labels,
            )
        elif live_client is None and harness_name == "codex-native":
            from omnigent.harnesses.codex_native.bridge import (
                CODEX_NATIVE_BRIDGE_ID_LABEL_KEY,
                write_mcp_bridge_config,
            )

            codex_labels = await _session_labels_for_runner_spawn(
                server_client=server_client,
                session_id=conv,
                required=True,
            )
            speed = codex_labels.get(SPEED_TIER_LABEL_KEY)
            if valid_speed_tier(speed, "codex-native"):
                from omnigent.session_default_modes import codex_service_tier

                response = await _handle_codex_native_settings_update(
                    conv, {"serviceTier": codex_service_tier(str(speed))}
                )
                if response.status_code >= 300:
                    raise RuntimeError("Codex could not apply the selected speed before this turn")
            codex_bid = codex_labels.get(CODEX_NATIVE_BRIDGE_ID_LABEL_KEY)
            codex_bdir = _native_runtime.codex_native_bridge_dir(conv, bridge_id=codex_bid)
            write_mcp_bridge_config(codex_bdir)
            await _ensure_comment_relay_started(
                conv,
                explicit_bridge_dir=codex_bdir,
                await_notify=False,
            )
        elif live_client is None and harness_name == "antigravity-native":
            from omnigent.runner.native.orchestration import (
                _ensure_antigravity_comment_relay,
            )

            antigravity_labels = await _session_labels_for_runner_spawn(
                server_client=server_client,
                session_id=conv,
                required=True,
            )
            await _ensure_antigravity_comment_relay(
                conv, antigravity_labels, _ensure_comment_relay_started
            )
        elif live_client is None and harness_name == "hermes":
            from omnigent.harnesses.hermes_native.bridge import (
                bridge_dir_for_session_id as hermes_bridge_dir_for_session,
            )

            await _ensure_comment_relay_started(
                conv,
                explicit_bridge_dir=hermes_bridge_dir_for_session(conv),
                await_notify=False,
            )
        elif live_client is None and (binding := _session_comment_relays.get(conv)):
            await _ensure_comment_relay_started(
                conv, explicit_bridge_dir=binding.bridge_dir, await_notify=False
            )

        # A stable spec can still have an incomplete relay after a gateway outage.
        # Retry on a new turn without making repeated terminal launches rediscover tools.
        if (
            live_client is None
            and (binding := _session_comment_relays.get(conv))
            and binding.mcp_discovery_failed
        ):
            await _ensure_comment_relay_started(
                conv,
                explicit_bridge_dir=binding.bridge_dir,
                retry_mcp_discovery=True,
            )

        try:
            response = await _stream_message_to_harness(
                harness_body,
                conv,
                dispatch=ctx,
                workflow_run_id=msg_body.get("workflow_run_id"),
                live_client=live_client,
                live_runtime_token=live_runtime_token,
                live_guard=live_guard,
            )
        finally:
            _session_init_envelopes.pop(conv, None)
        if isinstance(response, StreamingResponse):
            handed_off[0] = True
            await _drain_streaming_response(response, conv)
        else:
            error = _harness_error_response_error(response)
            _logger.error(
                "turn bg error for %s: %s",
                conv,
                error["message"],
                extra={"session_id": conv},
            )
            identity = _input_identity(harness_body)
            if identity:
                _publish_event(
                    conv,
                    _response_failed_payload(
                        {**error, "undelivered": True},
                        source="harness",
                        input_identity=identity,
                    ),
                )
            _on_proxy_stream_end(
                conv, error={**error, "undelivered": True}, input_identity=identity
            )

    async def _drain_streaming_response(
        response: StreamingResponse,
        session_id: str,
    ) -> None:
        try:
            async for _chunk in response.body_iterator:
                pass
        except _RefusedTurnCancelled:
            raise
        except asyncio.CancelledError:
            # Identity guard (same generation-ownership class as
            # _on_proxy_stream_end and the _run_turn_bg finally floor): the drain
            # runs INLINE in this turn's own _run_turn_bg task, so the slot should
            # still hold that task. Only clear when it does — if a newer turn has
            # taken the slot, this is a stale finalizer and must not pop the newer
            # turn's state, response id, or publish a spurious idle over it.
            # ``delete_session`` pops the slot before cancelling, so an empty
            # slot still means "no newer turn took over" — publish for it too.
            _slot = _active_turns.get(session_id)
            if _slot is None or _slot is asyncio.current_task():
                _active_turns.pop(session_id, None)
                _turn_pending_ids.pop(session_id, None)
                # Clear the live response AND the in-flight marker together (B1
                # class fix): a bare pop would leak the process-manager marker and
                # the idle reaper would skip the harness forever.
                _release_live_turn_markers(session_id)
                # Publish-once guard, epoch-scoped (same token as
                # _on_proxy_stream_end): suppress this ``idle`` only if recovery
                # claimed the terminal for THIS generation's epoch.
                if _desync_terminalized.get(session_id) == _turn_bind_epoch.get(session_id, 0):
                    _desync_terminalized.pop(session_id, None)
                else:
                    _publish_turn_status(session_id, "idle")
            raise
        except (httpx.HTTPError, RuntimeError, StopAsyncIteration) as exc:
            _logger.error(
                "drain failed for %s: %s",
                session_id,
                exc,
                exc_info=True,
            )
            _on_proxy_stream_end(
                session_id,
                error={
                    "message": f"background turn drain failed: {exc}",
                },
            )

    async def _stream_message_to_harness(
        body: _JsonObject,
        conv_id: str,
        dispatch: TurnDispatch | None = None,
        *,
        workflow_run_id: object = None,
        live_client: httpx.AsyncClient | None = None,
        live_runtime_token: str | None = None,
        live_guard: asyncio.Future[str] | None = None,
    ) -> Response:
        if live_client is not None:
            warm = warm_runtime_state(
                _cli_runtime_lifecycle,
                process_manager,
                conv_id,
                expected_runtime_token=live_runtime_token,
            )
            if warm.status != "ready" or warm.client is not live_client:
                return JSONResponse(
                    status_code=409,
                    content={"error": "cold", "reason": "runtime_replaced"},
                )
        if not await _settle_abandoned_inputs(conv_id):
            return JSONResponse(status_code=409, content={"error": "input_acceptance_unresolved"})
        stream_epoch = _turn_bind_epoch.get(conv_id)
        stream_turn_epoch = stream_epoch or 0
        turn_identity = _turn_identities.setdefault(
            conv_id, {"turn_id": f"runner_turn_{uuid.uuid4().hex}"}
        )
        if body.get("recovered") is True:
            turn_identity["recovered"] = True
        input_id = (
            body.get("input_id")
            or _input_identity(body).get("input_stable_id")
            or body.get("persisted_item_id")
        )
        if input_id is not None:
            turn_identity["input_id"] = input_id
        if body.get("input_generation") is not None:
            turn_identity["input_generation"] = body["input_generation"]

        async def failed_spec_stream(error_type: str, message: str) -> AsyncIterator[bytes]:
            if _turn_bind_epoch.get(conv_id, 0) != stream_turn_epoch:
                return
            error = {"message": message, "type": error_type, "undelivered": True}
            identity = _input_identity(body)
            _publish_event(conv_id, _response_failed_payload(error, input_identity=identity))
            _on_proxy_stream_end(conv_id, error=error, input_identity=identity)
            yield _response_failed_event(error, input_identity=identity)

        manager = cast(HarnessProcessManager, process_manager)
        harness_name = dispatch.harness if dispatch else cast(str | None, body.get("harness"))
        spawn_env = dispatch.spawn_env if dispatch else None
        legacy_model_env: dict[str, str] = {}
        if dispatch is None and body.get("spawn_env") is not None:
            try:
                compatible_env = _compatible_stream_spawn_env(
                    harness_name or "", body["spawn_env"]
                )
            except ValueError:
                return JSONResponse(
                    status_code=400,
                    content={
                        "error": "invalid_input",
                        "detail": (
                            "spawn_env must be an object. A model override must be a string "
                            "without NUL characters."
                        ),
                    },
                )
            if compatible_env and body.get("model_override") is None:
                legacy_model_env = compatible_env
                body = {**body, "model_override": next(iter(compatible_env.values()))}
        selected_spec_entry = dispatch.spec_entry if dispatch else None
        _note_session_harness_override(conv_id, cast(str | None, body.get("harness_override")))
        # Shared agent-change invalidation for both dispatch paths.
        _ds_agent_id = (
            dispatch.agent_id
            if dispatch
            else cast(str | None, body.get("agent_id")) or _session_agent_ids.get(conv_id)
        )
        if live_client is None:
            await _sync_session_agent(
                conv_id,
                _ds_agent_id,
                None if dispatch else cast(str | None, body.get("agent_revision")),
            )
        startup_envelope = _fresh_session_init_envelope(conv_id)
        startup_labels = startup_envelope.snapshot.labels if startup_envelope is not None else None
        if not harness_name or (dispatch is None and spec_resolver is not None):
            from omnigent.runner.policy import AgentStartPolicyError

            _agent_id = _ds_agent_id
            spec_cache_generation = _session_cache_generation(conv_id)
            _sub_agent_name = await _recover_sub_agent_name(conv_id)
            try:
                launch = await _resolve_harness_launch(
                    resource_registry=resource_registry,
                    agent_id=_agent_id,
                    spec_resolver=spec_resolver,
                    session_id=conv_id,
                    model_override=cast(str | None, body.get("model_override")),
                    # Explicit stream selection wins; otherwise retain the
                    # session override when the turn body omits it.
                    harness_override=(
                        harness_name
                        or _session_harness_overrides.get(conv_id)
                        or cast(str | None, body.get("harness_override"))
                    ),
                    sub_agent_name=_sub_agent_name,
                    cwd=await _session_runtime_cwd(conv_id),
                    effective_spec_entry=_gated_session_spec_entry(conv_id, harness_name),
                )
                harness_name, spawn_env = launch.harness, launch.spawn_env
                selected_spec_entry = launch.spec_entry
                if selected_spec_entry is not None and _session_cache_generation_is_current(
                    conv_id, spec_cache_generation
                ):
                    _session_spec_cache[conv_id] = selected_spec_entry
                    _session_spec_start_harness[conv_id] = (selected_spec_entry, harness_name)
            except AgentStartPolicyError as exc:
                return _agent_start_policy_failure(exc)
            except SessionAgentMissingError:
                return JSONResponse(
                    status_code=410,
                    content={
                        "error": ErrorCode.SESSION_AGENT_MISSING,
                        "detail": SESSION_AGENT_MISSING_MESSAGE,
                    },
                )
            except _CopyOnWriteSetupError as exc:
                return _copy_on_write_setup_failure(conv_id, exc)
            except (ValueError, OmnigentError) as exc:
                detail = _client_safe_error_detail(exc, context="harness config")
                return JSONResponse(
                    status_code=exc.http_status if isinstance(exc, OmnigentError) else 400,
                    content={
                        "error": {
                            "code": exc.code
                            if isinstance(exc, OmnigentError)
                            else "invalid_input",
                            "message": detail,
                        },
                        "detail": detail,
                    },
                )
            except (httpx.HTTPError, RuntimeError) as exc:
                if not harness_name:
                    return JSONResponse(
                        status_code=503,
                        content={
                            "error": "spec_resolver_failed",
                            "detail": _spec_resolve_error_detail(exc),
                        },
                    )
                _logger.warning(
                    "turn spec resolution failed before harness acquisition for %s",
                    conv_id,
                    exc_info=True,
                    extra={
                        "session_id": conv_id,
                        "event_name": "runner_turn_spec_resolution_failed",
                    },
                )
                return StreamingResponse(
                    failed_spec_stream(
                        type(exc).__name__, "Failed to resolve the agent spec for this turn."
                    ),
                    media_type="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
                )
        from omnigent.sandbox.copy_on_write import (
            SHARED_ENVIRONMENT_VAR,
            export_shared_environment,
            has_copy_on_write,
            validate_copy_on_write_harness,
        )

        stream_spec_entry = selected_spec_entry
        if stream_spec_entry is None:
            stream_spec_entry = _session_spec_cache.get(conv_id) or _session_root_spec_cache.get(
                conv_id
            )
        stream_spec = _unwrap_resolved_spec(stream_spec_entry)
        if stream_spec is None and _ds_agent_id and spec_resolver is not None:
            generation = _session_cache_generation(conv_id)
            try:
                resolved = await spec_resolver(_ds_agent_id, conv_id)
            except (OmnigentError, httpx.HTTPError, RuntimeError):
                resolved = None
            stream_spec = _unwrap_resolved_spec(resolved)
            # Keep the extraction for later turns; each resolution holds a bundle directory.
            if resolved is not None and _session_cache_generation_is_current(conv_id, generation):
                _session_root_spec_cache[conv_id] = resolved
        if has_copy_on_write(
            getattr(stream_spec, "os_env", None)
        ) or resource_registry.uses_copy_on_write(conv_id):
            if stream_spec is None:
                return JSONResponse(
                    status_code=503, content={"error": "copy_on_write session spec unavailable"}
                )
            try:
                validate_copy_on_write_harness(stream_spec.os_env, harness_name)
                environment = resource_registry.resolve_environment(
                    conv_id, DEFAULT_ENVIRONMENT_ID, stream_spec
                )
                policy = getattr(environment, "sandbox", None)
                if policy is None:
                    raise ValueError("copy_on_write requires a local sandbox environment")
                environment.prepare_sandbox(policy)
                spawn_env = dict(spawn_env or {})
                spawn_env[SHARED_ENVIRONMENT_VAR] = export_shared_environment(policy)
            except ValueError as exc:
                return _copy_on_write_setup_failure(conv_id, exc)

        if spawn_env is None:
            spawn_env = await _resolve_native_spawn_env(
                harness_name,
                conv_id,
                server_client=server_client,
                optional_labels=startup_labels,
                existing_bridge_dir=(
                    binding.bridge_dir
                    if (binding := _session_comment_relays.get(conv_id))
                    else None
                ),
            )

        if legacy_model_env and spec_resolver is None:
            spawn_env = {**(spawn_env or {}), **legacy_model_env}
        if live_client is None and dispatch is None:
            try:
                await _ensure_native_terminal_for_turn(
                    conv_id, harness_name, lifecycle_locked=True
                )
            except (RuntimeError, OSError, httpx.HTTPError) as exc:
                return JSONResponse(
                    status_code=503,
                    content={
                        "error": "native_terminal_recovery_failed",
                        "detail": _client_safe_error_detail(
                            exc, context="native terminal recovery"
                        ),
                    },
                )

        agent_version = (
            dispatch.agent_version if dispatch else cast(int | None, body.get("agent_version"))
        )
        if live_client is None and agent_version is not None and conv_id in _version_cache:
            if agent_version > _version_cache[conv_id]:
                await manager.release(conv_id)
        if agent_version is not None:
            _version_cache[conv_id] = agent_version

        if live_client is None and harness_name == "opencode-native":
            # Turn-path cold-boot: ensure the terminal exists before the turn.
            # A launch failure here aborts the turn with a 503 (reraise=True),
            # unlike the create-session arms that publish a start-error event.
            try:
                await _launch_native_terminal(
                    harness_name,
                    NativeLaunchContext(
                        session_id=conv_id,
                        agent_spec=selected_spec_entry,
                        resource_registry=resource_registry,
                        publish_event=_publish_event,
                        server_client=server_client,
                        ensure_comment_relay=functools.partial(
                            _ensure_comment_relay_started,
                            effective_spec_entry=selected_spec_entry,
                        ),
                        peer_messaging_enabled=_session_peer_messaging_enabled.get(conv_id, False),
                        session_open_enabled=_session_open_enabled.get(conv_id, False),
                        global_instructions=_session_global_instructions.get(conv_id),
                    ),
                    ensure_locks=_opencode_terminal_ensure_locks,
                    resolve_agent_spec=(
                        None
                        if selected_spec_entry is not None
                        else lambda: _resolve_session_agent_spec_or_none(conv_id)
                    ),
                    reraise=True,
                )
            except Exception as exc:
                _logger.exception(
                    "opencode-native cold-boot ensure failed for %s",
                    conv_id,
                    extra={"session_id": conv_id},
                )
                return JSONResponse(
                    status_code=503,
                    content={
                        "error": "opencode_native_boot_failed",
                        "detail": _client_safe_error_detail(exc, context="opencode-native boot"),
                    },
                )

        # A required-terminal exit recorded before this turn belongs to an
        # earlier stream; only exits observed from here on can end this one.
        _required_terminal_exit_errors.pop(conv_id, None)
        from omnigent.usage_export.runtime import prepare_capture

        if harness_name is not None:
            await prepare_capture(server_client, conv_id, harness_name)
        if is_acp_permission_harness(harness_name):
            spawn_env = {
                **(spawn_env or {}),
                "HARNESS_ACP_HOST_PERMISSION_TIER": "0",
            }
        _clean_terminal_exit_responses.pop(conv_id, None)
        if harness_name is not None:
            # Any call may (re)spawn the worker, e.g. after a crash or a policy change.
            spawn_env = await _with_claude_sdk_auto_mode(
                spawn_env, harness_name, conv_id, server_client
            )
        if live_client is not None:
            client = live_client
        else:
            try:
                client = await manager.get_client(conv_id, harness_name, env=spawn_env)
            except RuntimeError as exc:
                return JSONResponse(
                    status_code=503,
                    content={
                        "error": "harness_spawn_failed",
                        "detail": _client_safe_error_detail(exc, context="harness spawn"),
                    },
                )

        _turn_agent_id = dispatch.agent_id if dispatch else cast(str | None, body.get("agent_id"))
        _has_mcp_hint = dispatch.has_mcp_servers if dispatch else body.get("has_mcp_servers")
        _turn_spec: object | None = _unwrap_resolved_spec(selected_spec_entry)
        _turn_spec_entry: object | None = selected_spec_entry
        _turn_spec_resolved = selected_spec_entry is not None
        _mcp_schemas: list[_JsonObject] = []
        _mcp_tool_names: set[str] = set()
        _eager_spec_error: tuple[str, str] | None = None
        if _has_mcp_hint is True and _turn_agent_id:
            if _turn_spec_entry is None:
                _turn_spec_entry = _session_spec_cache.get(
                    conv_id
                ) or _session_root_spec_cache.get(conv_id)
            _turn_spec = _unwrap_resolved_spec(_turn_spec_entry)
            if _turn_spec is None and spec_resolver is not None:
                generation = _session_cache_generation(conv_id)
                try:
                    _resolved_turn_spec = await spec_resolver(_turn_agent_id, conv_id)
                    _turn_spec = _unwrap_resolved_spec(_resolved_turn_spec)
                except (httpx.HTTPError, RuntimeError) as exc:
                    _logger.warning(
                        "eager turn spec resolution failed for %s: %s",
                        conv_id,
                        exc,
                        exc_info=True,
                        extra={
                            "session_id": conv_id,
                            "event_name": "runner_turn_spec_resolution_failed",
                            "attributes": {"phase": "eager", "exception_type": type(exc).__name__},
                        },
                    )
                    _eager_spec_error = (
                        type(exc).__name__,
                        "Failed to resolve the agent spec for this turn.",
                    )
                else:
                    if _resolved_turn_spec is not None and _turn_spec is not None:
                        if _session_cache_generation_is_current(conv_id, generation):
                            _session_root_spec_cache[conv_id] = _resolved_turn_spec
                        _turn_spec_entry = _resolved_turn_spec
            _turn_spec_resolved = True
            _turn_mcp = ProxyMcpManager(
                conv_id,
                server_client,
                execution_registry=mcp_execution_registry,
                reattach_client_factory=mcp_reattach_client_factory,
            )
            if _eager_spec_error is None and _turn_spec is not None:
                try:
                    _mcp = await _turn_mcp.schemas_for(cast(AgentSpec, _turn_spec))
                    _mcp_schemas = _mcp.schemas
                    _mcp_tool_names = _mcp.tool_names
                    for _srv, _err in _mcp.failures.items():
                        _logger.warning(
                            "runner MCP %r unavailable for this turn: %s",
                            _srv,
                            _err,
                            extra={"session_id": conv_id},
                        )
                except Exception:
                    _logger.exception(
                        "runner mcp_manager.schemas_for failed", extra={"session_id": conv_id}
                    )

        async def _resolve_turn_spec_lazy() -> tuple[object | None, tuple[str, str] | None]:
            nonlocal _turn_spec, _turn_spec_entry, _turn_spec_resolved
            if _turn_spec_resolved:
                return _turn_spec_entry or _turn_spec, None
            _turn_spec_resolved = True
            session_cached = _session_spec_cache.get(conv_id)
            if session_cached is not None:
                _turn_spec_entry = session_cached
                _turn_spec = _unwrap_resolved_spec(session_cached)
                return session_cached, None
            if not _turn_agent_id or spec_resolver is None:
                return None, None
            cached = _session_root_spec_cache.get(conv_id)
            if cached is not None:
                _turn_spec_entry = cached
                _turn_spec = _unwrap_resolved_spec(cached)
                return cached, None
            generation = _session_cache_generation(conv_id)
            try:
                resolved = await spec_resolver(_turn_agent_id, conv_id)
            except (httpx.HTTPError, RuntimeError) as exc:
                _logger.warning(
                    "lazy turn spec resolution failed for %s: %s",
                    conv_id,
                    exc,
                    exc_info=True,
                    extra={
                        "session_id": conv_id,
                        "event_name": "runner_turn_spec_resolution_failed",
                        "attributes": {"phase": "lazy", "exception_type": type(exc).__name__},
                    },
                )
                return None, (
                    type(exc).__name__,
                    "Failed to resolve the agent spec for this turn.",
                )
            if resolved is not None:
                if _session_cache_generation_is_current(conv_id, generation):
                    _session_root_spec_cache[conv_id] = resolved
                _turn_spec_entry = resolved
                _turn_spec = _unwrap_resolved_spec(resolved)
                return resolved, None
            return None, None

        _response_id: str | None = None

        async def proxy_stream_events() -> AsyncIterator[bytes]:
            nonlocal _response_id
            import asyncio as _asyncio
            import json as _json

            from omnigent.runner.tool_dispatch import (
                dispatch_tool_locally,
                get_arguments,
                get_call_id,
                get_item_id,
                get_tool_name,
                is_action_required,
                should_dispatch_locally,
            )

            turn_input_identity = _input_identity(body)
            _native_acceptance: NativeTurnAcceptance | None = None

            def _owns_live_turn() -> bool:
                return _turn_bind_epoch.get(conv_id, 0) == stream_turn_epoch and (
                    _response_id is None or _live_response_id.get(conv_id) == _response_id
                )

            if not _owns_live_turn():
                return

            if _eager_spec_error is not None:
                async for failure in failed_spec_stream(*_eager_spec_error):
                    yield failure
                return

            # Compose instructions for direct-stream turns (dispatch is None;
            # background path pre-composes).
            _instr_body = body
            if dispatch is None:
                _instr_val = append_framework_instructions(
                    cast(str | None, body.get("instructions")),
                    _global_framework_instructions(_session_global_instructions.get(conv_id)),
                )
                if _instr_val is not None:
                    _instr_body = {**body, "instructions": _instr_val}
                with contextlib.suppress(OmnigentError, httpx.HTTPError, RuntimeError, ValueError):
                    _instr_entry_ds = (
                        selected_spec_entry
                        if selected_spec_entry is not None
                        else await _resolve_session_spec_entry(conv_id)
                    )
                    _instr_spec_ds = _unwrap_resolved_spec(_instr_entry_ds)
                    if _instr_spec_ds is not None:
                        _per_req_instr = cast(str | None, body.get("instructions"))
                        _authored_ds = raw_author_instructions(_instr_spec_ds) is not None
                        _ds_tools = (
                            opencode_startup_tool_schemas(_instr_spec_ds)
                            if harness_name == "opencode-native"
                            else []
                            if is_native_harness(harness_name)
                            else cast(list[_JsonObject], body.get("tools") or [])
                        )
                        _ds_parts = instruction_parts(
                            _instr_spec_ds,
                            _per_req_instr,
                            _ds_tools,
                            has_parent=_session_has_parent.get(conv_id, False),
                            framework_instructions=_global_framework_instructions(
                                _session_global_instructions.get(conv_id)
                            ),
                            fallback=False,
                        )
                        _ic_ds = InstructionComposition(
                            authored_present=_authored_ds,
                            composed="\n\n".join(p.text for p in _ds_parts if p.text is not None)
                            or None,
                        )
                        # Gated harnesses get nullable — skip the fallback literal.
                        if harness_name in _GATED_COMPOSED_INSTRUCTION_HARNESSES:
                            _instr_val = _ic_ds.composed
                            if _instr_val is not None:
                                _instr_body = {**body, "instructions": _instr_val}
                                if is_acp_harness(harness_name):
                                    _instr_body["instruction_parts"] = serialize_instruction_parts(
                                        _ds_parts
                                    )
                        elif _ic_ds.composed is not None:
                            _ds_full_parts = instruction_parts(
                                _instr_spec_ds,
                                _per_req_instr,
                                _ds_tools,
                                has_parent=_session_has_parent.get(conv_id, False),
                                framework_instructions=_global_framework_instructions(
                                    _session_global_instructions.get(conv_id)
                                ),
                                fallback=True,
                            )
                            _instr_body = {
                                **body,
                                "instructions": "\n\n".join(
                                    p.text for p in _ds_full_parts if p.text is not None
                                ),
                            }
                            if is_acp_harness(harness_name):
                                _instr_body["instruction_parts"] = serialize_instruction_parts(
                                    _ds_full_parts
                                )
                        if _authored_ds and harness_name:
                            _ds_caps = harness_capabilities().get(harness_name)
                            _ds_delivery = (
                                _ds_caps.instruction_delivery
                                if _ds_caps is not None
                                else InstructionDelivery.UNKNOWN
                            )
                            _ds_warn_key = (harness_name, _ds_delivery)
                            _already_warned_ds = _ds_warn_key in _instruction_delivery_warned.get(
                                conv_id, ()
                            )
                            if not _already_warned_ds:
                                _instruction_delivery_warned.setdefault(conv_id, set()).add(
                                    _ds_warn_key
                                )
                                if _ds_delivery in (
                                    InstructionDelivery.NOT_DELIVERED,
                                    InstructionDelivery.UNKNOWN,
                                ):
                                    _logger.warning(
                                        "agent instructions not delivered for session=%s "
                                        "harness=%s delivery=%s — authored instructions "
                                        "accepted but have no delivery channel on this harness.",
                                        conv_id,
                                        harness_name,
                                        _ds_delivery.value,
                                        extra={"session_id": conv_id},
                                    )
            # Re-warn on every turn when session-create established a miss.
            _ds_sa = _session_sub_agent_names.get(conv_id)
            if _ds_sa and _session_sub_agent_resolved.get(conv_id) is False:
                _warn_unresolved_sub_agent(
                    conv_id,
                    _ds_sa,
                    _unwrap_spec_entry(_session_spec_cache.get(conv_id)),
                )
            if not _owns_live_turn():
                return
            event_body = _wrap_as_message_event(_instr_body)
            event_body.pop("workflow_run_id", None)
            usage_admission = body.get("usage_admission")
            if isinstance(usage_admission, dict) and harness_name in {
                "codex",
                "codex-sdk",
                "codex-native",
                "claude-sdk",
                "claude-native",
            }:
                from omnigent.usage_export.runtime import begin_admitted_turn

                async with _usage_admission_locks.setdefault(conv_id, asyncio.Lock()):
                    if _owns_live_turn():
                        await asyncio.to_thread(
                            begin_admitted_turn, conv_id, harness_name, usage_admission
                        )
            event_body.pop("permission_tier", None)
            event_body.pop("host_permission_full", None)
            event_body.pop("acp_session_id", None)
            if is_acp_harness(harness_name):
                if acp_sid := _session_acp_session_id.get(conv_id):
                    event_body["acp_session_id"] = acp_sid
            if is_acp_permission_harness(harness_name):
                if acp_mode := _session_acp_mode.get(conv_id):
                    event_body["session_mode"] = acp_mode
                    event_body["session_mode_selection"] = _session_acp_mode_selection.get(conv_id)
                acp_perm_state = permission_tiers.state(conv_id)
                acp_tier = (
                    acp_perm_state.tier
                    if acp_perm_state is not None
                    else ("auto" if harness_name == "ag-acp" else None)
                )
                if acp_tier is not None:
                    event_body["permission_tier"] = acp_tier
                    event_body["host_permission_full"] = acp_tier == "full"
                else:
                    event_body["host_permission_full"] = False
            _inject_mcp_schemas(event_body, _mcp_schemas)
            if not _session_allow_terminals.get(conv_id, True) and isinstance(
                event_body.get("tools"), list
            ):
                from omnigent.runner.tool_dispatch import filter_terminal_tool_schemas

                _filtered_event_tools = filter_terminal_tool_schemas(
                    cast(list[_JsonObject], event_body["tools"]),
                    enabled=False,
                )
                if _filtered_event_tools:
                    event_body["tools"] = _filtered_event_tools
                else:
                    event_body.pop("tools", None)
            _dispatch_tasks: list[_asyncio.Task[object]] = []
            _dispatch_cancelled = (
                conv_id in _interrupted_sessions and _turn_bind_epoch.get(conv_id) == stream_epoch
            )

            def _cancel_dispatch_tasks() -> list[_asyncio.Task[object]]:
                nonlocal _dispatch_cancelled
                _dispatch_cancelled = True
                for task in _dispatch_tasks:
                    if not task.done():
                        task.cancel()
                return _dispatch_tasks

            def _track_dispatch_task(task: _asyncio.Task[object]) -> None:
                _dispatch_tasks.append(task)
                if _dispatch_cancelled:
                    task.cancel()

            _dispatch_owner = (stream_epoch or 0, _cancel_dispatch_tasks)
            dispatched = False
            _response_data: _JsonObject = {}
            _terminal_response_type: str | None = None
            _stream_failed_error: _JsonObject | None = None
            _input_delivery_failed = False
            _requeue_agy_input = False
            # A sign-in or busy-pane refusal kept from the chat while its message waits.
            _held_refusal: _JsonObject | None = None
            _held_body: _JsonObject | None = None

            def _opening_admission_refused() -> bool:
                return (conv_id, str(_response_id), str(event_body.get("input_id"))) in (
                    _refused_turn_inputs
                )

            def _report_held_refusal() -> None:
                """Publish a kept refusal as the harness sent it: nothing is held."""
                nonlocal _held_refusal
                if _held_refusal is None:
                    return
                if turn_input_identity:
                    _held_refusal.update(turn_input_identity)
                _publish_event(conv_id, _held_refusal)
                _held_refusal = None

            async def _finish_harness_stream() -> _JsonObject | None:
                """Settle the owned outcome after stream close and pending dispatches."""
                nonlocal _held_refusal, _input_delivery_failed
                if _dispatch_tasks:
                    await _asyncio.gather(*_dispatch_tasks, return_exceptions=True)
                if not _owns_live_turn():
                    _report_held_refusal()
                    return None
                lifecycle_event: _JsonObject | None = None
                lifecycle_error: _JsonObject | None = None
                cancelled = _terminal_response_type == "response.cancelled"
                if _owns_live_turn():
                    if (
                        conv_id in _clean_terminal_exit_responses
                        and _clean_terminal_exit_responses[conv_id] == _response_id
                    ):
                        _clean_terminal_exit_responses.pop(conv_id)
                        cancelled = True
                        if _response_id is not None:
                            lifecycle_event = {
                                "type": "response.cancelled",
                                "response": {
                                    **_response_data,
                                    "status": "cancelled",
                                    "completed_at": int(time.time()),
                                },
                                **turn_input_identity,
                            }
                    elif (
                        exit_error := _required_terminal_exit_errors.pop(conv_id, None)
                    ) is not None:
                        cancelled = False
                        lifecycle_error = {**exit_error, "type": exit_error["code"]}
                        lifecycle_event = _response_failed_payload(
                            lifecycle_error, source="harness", input_identity=turn_input_identity
                        )
                if (
                    not _owns_live_turn()
                    or _turn_message_bodies.get(conv_id) is not _held_body
                    or lifecycle_event is not None
                    or cancelled
                ):
                    _report_held_refusal()
                holding = _held_refusal is not None and _stream_failed_error is not None
                if holding:
                    if _stream_failed_error.get("code") == "databricks_sign_in_pending":
                        holding = _hold_message_for_sign_in(conv_id, _stream_failed_error)
                    else:
                        holding = _requeue_message_for_busy_pane(conv_id)
                    _held_refusal = None
                    if not holding:
                        cancelled = True
                if (
                    _requeue_agy_input
                    and conv_id in _turn_message_bodies
                    and conv_id not in _interrupted_sessions
                    and not cancelled
                    and lifecycle_event is None
                ):
                    if (_stream_failed_error or {}).get("code") == "agy_busy_control_deadline":
                        from omnigent.harnesses.antigravity_native.bridge import (
                            ANTIGRAVITY_NATIVE_BRIDGE_DIR_ENV_VAR,
                        )

                        agy_bridge = (spawn_env or {}).get(ANTIGRAVITY_NATIVE_BRIDGE_DIR_ENV_VAR)
                        if agy_bridge is not None:
                            _agy_queued_pane_checks[conv_id] = Path(agy_bridge)
                    _requeue_message_for_busy_pane(conv_id)
                if lifecycle_event is not None:
                    _publish_event(conv_id, lifecycle_event)
                # Only this turn's opening input counts, never another turn's or a steer's.
                admission_refused = _opening_admission_refused()
                if (
                    _server_accepts_input_only_failures
                    and harness_name == "claude-native"
                    and body.get("delivery_mode") == "queue"
                    and "pending_id" in turn_input_identity
                    and _terminal_response_type is None
                    and _stream_failed_error is None
                    and lifecycle_event is None
                    and not admission_refused
                    and not cancelled
                    and conv_id not in _interrupted_sessions
                ):
                    # A closed stream proves neither a paste nor a refusal.
                    # Settle this input separately from Claude's own turn status.
                    report = _input_only_failure(
                        body,
                        {
                            "code": "native_input_delivery_uncertain",
                            "message": "Claude closed the delivery stream without confirming "
                            "receipt of this message.",
                        },
                        source="runner",
                    )
                    _undelivered_input_reports.setdefault(conv_id, []).append(report)
                    if queue := _session_event_queues.get(conv_id):
                        queue.put_nowait(_INPUT_REPORTS_READY)
                    _input_delivery_failed = True
                _on_proxy_stream_end(
                    conv_id,
                    error=lifecycle_error
                    or (
                        None
                        if holding or cancelled or _input_delivery_failed
                        else _stream_failed_error
                    ),
                    owner_response_id=_response_id,
                    sign_in_hold=holding,
                    cancelled=cancelled,
                    input_identity=turn_input_identity,
                    admission_refused=admission_refused,
                    input_only_failure=(
                        _input_delivery_failed and lifecycle_event is None and not cancelled
                    ),
                    native_acceptance=_native_acceptance,
                    acceptance_request=acceptance_request,
                )
                return lifecycle_event

            acceptance_request = (
                _subagent_work.begin_subagent_child_acceptance(conv_id)
                if _session_harness_name(conv_id) == _CODEX_NATIVE_HARNESS
                else None
            )
            try:
                if not _owns_live_turn():
                    return
                if workflow_run_id is not None:
                    try:
                        current = await workflow_run_is_current(
                            server_client, conv_id, workflow_run_id
                        )
                    except asyncio.CancelledError:
                        if _owns_live_turn() and conv_id in _active_turns:
                            _on_proxy_stream_end(conv_id, cancelled=True, admission_refused=True)
                        raise
                    if not _owns_live_turn() or conv_id not in _active_turns:
                        return
                    if conv_id in _interrupted_sessions:
                        _on_proxy_stream_end(conv_id, cancelled=True, admission_refused=True)
                        return
                    if not current:
                        error = {
                            "code": "workflow_run_unconfirmed",
                            "message": (
                                "Could not confirm this workflow run is still current. "
                                "Refresh the runs and try again."
                            ),
                            "undelivered": True,
                        }
                        event = _response_failed_payload(error, input_identity=turn_input_identity)
                        _publish_event(conv_id, event)
                        _on_proxy_stream_end(
                            conv_id,
                            error=error,
                            input_identity=turn_input_identity,
                            admission_refused=True,
                        )
                        yield _encode_sse_event(event)
                        return
                _turn_dispatch_cancellers[conv_id] = _dispatch_owner
                execution_key = (conv_id, str(event_body.get("input_id", "")))
                execution = _input_execution_claims.get(execution_key)
                if (
                    event_body.get("input_admission_required") is True
                    and execution is not None
                    and execution[1] == "ordinary"
                    and execution[0] <= time.time()
                ):
                    # Queue wait and harness setup are outside the consumption attempt.
                    deadline = time.time() + _BUFFERED_INPUT_ADMISSION_TIMEOUT_S
                    event_body["input_admission_deadline"] = deadline
                    _input_execution_claims[execution_key] = (deadline, "ordinary", execution[2])
                _notice_check_body = {
                    k: event_body[k]
                    for k in ("pending_id", "delivery_attempt_id", "_approval_notice_claim_id")
                    if k in event_body
                }
                _check_notice_at_handoff = _should_claim_approval_notice(conv_id, event_body)
                event_body.pop("_approval_notice", None)
                event_body.pop("_approval_notice_claim_id", None)
                if _is_stale_for_cancel(conv_id, body):
                    _on_proxy_stream_end(conv_id, cancelled=True, admission_refused=True)
                    return
                if _check_notice_at_handoff and not await _claim_queued_approval_notice(
                    conv_id, _notice_check_body
                ):
                    _refuse_approval_notice_claim(
                        conv_id, body, input_identity=turn_input_identity
                    )
                    return
                if _setup_phase_turns.get(conv_id) is asyncio.current_task():
                    _setup_phase_turns.pop(conv_id, None)
                if live_client is not None:
                    warm = warm_runtime_state(
                        _cli_runtime_lifecycle,
                        process_manager,
                        conv_id,
                        expected_runtime_token=live_runtime_token,
                    )
                    if warm.status != "ready" or warm.client is not live_client:
                        return
                dispatched = True
                async with client.stream(
                    "POST",
                    f"/v1/sessions/{conv_id}/events",
                    json=event_body,
                    timeout=None,
                ) as harness_resp:
                    if live_guard is not None and not live_guard.done():
                        live_guard.set_result(
                            "started" if harness_resp.status_code == 200 else "refused"
                        )
                    if harness_resp.status_code != 200:
                        if not _owns_live_turn():
                            return
                        _logger.error(
                            "harness rejected turn delivery for %s with status %d",
                            conv_id,
                            harness_resp.status_code,
                            extra={
                                "session_id": conv_id,
                                "event_name": "harness_turn_rejected",
                                "attributes": {
                                    "harness": harness_name,
                                    "http_status": harness_resp.status_code,
                                },
                            },
                        )
                        _rejection = {
                            "status": harness_resp.status_code,
                            "undelivered": True,
                        }
                        _fail_status = _response_failed_payload(
                            _rejection,
                            source="harness",
                            input_identity=turn_input_identity,
                        )
                        _publish_event(
                            conv_id,
                            _fail_status,
                        )
                        _on_proxy_stream_end(
                            conv_id,
                            error=_rejection,
                            input_identity=turn_input_identity,
                        )
                        yield _response_failed_event(
                            _rejection,
                            source="harness",
                            input_identity=turn_input_identity,
                        )
                        return

                    _omnigent_task_id = cast(str | None, body.get("task_id"))
                    _buffer = ""
                    # Sub-agent start edge → minted child id, so the completion
                    # edge can address the child it created. Per-stream.
                    _subagent_child_futures: dict[str, _asyncio.Future[str]] = {}
                    # Sub-agent start edge → its title, so the completion edge can
                    # author the summary message (assistant messages need one).
                    _subagent_titles: dict[str, str] = {}
                    # Sub-agent child_key → its latest transcript-post task, so the
                    # mint / tool-call / completion posts for one child land in
                    # order instead of racing.
                    _subagent_post_chains: dict[str, _asyncio.Task[object]] = {}
                    _text_acc: list[str] = []
                    # Parts of _text_acc the server stored before the last completed tool
                    # call, so a later compaction snapshot already covers them.
                    _text_acc_before_tool = 0
                    _turn_compaction_completed = False
                    async for chunk in harness_resp.aiter_text():
                        _buffer += chunk
                        while "\n\n" in _buffer:
                            frame, _, _buffer = _buffer.partition("\n\n")
                            raw_sse_bytes = (frame + "\n\n").encode("utf-8")

                            frame_lines = frame.split("\n")
                            data_index = next(
                                (
                                    i
                                    for i, line in enumerate(frame_lines)
                                    if line.startswith("data:")
                                ),
                                None,
                            )
                            data_line = frame_lines[data_index] if data_index is not None else None
                            if data_line is not None:
                                try:
                                    event = _json.loads(data_line[5:].strip())
                                except _json.JSONDecodeError:
                                    event = None
                            else:
                                event = None

                            if not _owns_live_turn():
                                _report_held_refusal()
                                # Preserve a refused input without settling the successor's turn.
                                if (
                                    isinstance(event, dict)
                                    and event.get("type") == "response.failed"
                                ):
                                    response = event.get("response")
                                    error = event.get("error") or (
                                        response.get("error")
                                        if isinstance(response, dict)
                                        else None
                                    )
                                    if (
                                        harness_name == "claude-native"
                                        and isinstance(error, dict)
                                        and error.get("code") == "databricks_sign_in_pending"
                                        and error.get("undelivered") is True
                                        and (
                                            "input_stable_id" in turn_input_identity
                                            or {"pending_id", "delivery_attempt_id"}
                                            <= turn_input_identity.keys()
                                        )
                                    ):
                                        event.update(turn_input_identity)
                                        _publish_event(conv_id, event)
                                        yield _encode_sse_event(event)
                                continue

                            _defer_publish = False
                            if event is not None:
                                has_native_acceptance = "native_acceptance" in event
                                raw_native_acceptance = event.pop("native_acceptance", None)
                                if has_native_acceptance and data_index is not None:
                                    frame_lines[data_index] = f"data: {_json.dumps(event)}"
                                    raw_sse_bytes = ("\n".join(frame_lines) + "\n\n").encode()
                                if event.get("type") == "response.created":
                                    resp_obj = event.get("response") or {}
                                    _response_data = dict(resp_obj)
                                    _response_id = resp_obj.get("id")
                                    _native_acceptance = None
                                    _terminal_response_type = None
                                    if _response_id and conv_id:
                                        _resp_to_conv[_response_id] = conv_id
                                        _live_response_id[conv_id] = _response_id
                                        _turn_identities.setdefault(conv_id, {})["response_id"] = (
                                            _response_id
                                        )
                                        manager.mark_in_flight(conv_id, _response_id)

                                _overflow = _is_context_overflow_error(event)
                                if _overflow is not None:
                                    _max_tokens, _actual_tokens, _ov_detail = _overflow
                                    raise _ContextWindowOverflow(
                                        _max_tokens,
                                        _actual_tokens,
                                        detail_message=_ov_detail,
                                    )

                                _evt_type = event.get("type")
                                if _evt_type == "input.execution.claim":
                                    await _relay_input_execution_claim(client, conv_id, event)
                                    continue
                                if _evt_type == SDK_PEER_STREAM_EVENT:
                                    try:
                                        receipt_input = SDKPeerInput.from_metadata(
                                            {
                                                "peer_id": event.get("peer_id"),
                                                "attempt_id": event.get("attempt_id"),
                                            },
                                            "",
                                        )
                                    except ValueError:
                                        continue
                                    outcome = event.get("outcome")
                                    proof_source = event.get("proof_source")
                                    if (
                                        outcome in {"accepted", "refused", "unknown"}
                                        and isinstance(proof_source, str)
                                        and proof_source
                                    ):
                                        _settle_sdk_peer(
                                            conv_id,
                                            SDKPeerOutcome.for_input(
                                                receipt_input, outcome, proof_source
                                            ),
                                        )
                                    continue
                                if _evt_type in {
                                    "response.completed",
                                    "response.failed",
                                    "response.cancelled",
                                }:
                                    _native_acceptance = None
                                    terminal_response = event.get("response")
                                    _terminal_response_type = (
                                        _evt_type
                                        if isinstance(_response_id, str)
                                        and _response_id
                                        and isinstance(terminal_response, dict)
                                        and terminal_response.get("id") == _response_id
                                        and terminal_response.get("status")
                                        == _evt_type.split(".")[1]
                                        else None
                                    )
                                    if _terminal_response_type == "response.completed":
                                        try:
                                            _native_acceptance = TypeAdapter(
                                                NativeTurnAcceptance
                                            ).validate_python(raw_native_acceptance)
                                        except ValidationError:
                                            _native_acceptance = None
                                if (
                                    _evt_type == "response.compaction.in_progress"
                                    and conv_id in _sdk_compact_inprogress
                                ):
                                    # _handle_claude_sdk_compact already published an
                                    # up-front spinner; drop the executor's own duplicate
                                    # so the web renders a single compaction spinner.
                                    continue
                                if _evt_type in {"injection.consumed", "injection.unconfirmed"}:
                                    _inj_id = event.get("injection_id")
                                    _buf = _session_message_buffers.get(conv_id)
                                    if _inj_id is not None and _buf:
                                        _consumed = [
                                            _m for _m in _buf if _m.get("injection_id") == _inj_id
                                        ]
                                        _remaining = [
                                            _m for _m in _buf if _m.get("injection_id") != _inj_id
                                        ]
                                        _session_message_buffers[conv_id] = _remaining
                                        if _evt_type == "injection.unconfirmed":
                                            continue
                                        await _restore_pending_session_attachments(conv_id)
                                        for _m in _consumed:
                                            _pending_id = _m.get("pending_id")
                                            if isinstance(_pending_id, str):
                                                _turn_pending_ids.setdefault(conv_id, set()).add(
                                                    _pending_id
                                                )
                                            _session_histories.setdefault(conv_id, []).append(
                                                {
                                                    "type": "message",
                                                    "role": _m.get("role", "user"),
                                                    "content": _m.get("content", []),
                                                }
                                            )
                                        # A consumed injection never drains into a
                                        # turn of its own, so route it here, bound
                                        # to the turn it was injected into: its
                                        # requests join that turn's end (one
                                        # follow-up if unmet), and an injected
                                        # follow-up body binds the records it
                                        # names to that turn. The note has no
                                        # body left to join, so it is dropped.
                                        _route_member_inputs(conv_id, _consumed, injected=True)
                                    continue
                                if _evt_type == "response.output_text.delta":
                                    delta = event.get("delta")
                                    if delta is not None:
                                        _text_acc.append(delta)
                                elif _evt_type == "response.completed":
                                    _stream_failed_error = None
                                    if isinstance(event.get("response"), Mapping):
                                        _observe_acp_auto_compact_usage(
                                            conv_id,
                                            event["response"].get("usage"),
                                            turn_body=_turn_message_bodies.get(conv_id) or body,
                                            compacted_in_turn=_turn_compaction_completed,
                                        )
                                    if _text_acc:
                                        _session_histories.setdefault(conv_id, []).append(
                                            {
                                                "type": "message",
                                                "role": "assistant",
                                                "content": [
                                                    {
                                                        "type": "output_text",
                                                        "text": "".join(_text_acc),
                                                    }
                                                ],
                                            }
                                        )
                                        _text_acc.clear()
                                    _text_acc_before_tool = 0
                                elif (
                                    _evt_type == "response.cancelled"
                                    and _terminal_response_type == _evt_type
                                ):
                                    _stream_failed_error = None
                                elif _evt_type == "response.failed":
                                    _err = event.get("error") or (event.get("response") or {}).get(
                                        "error"
                                    )
                                    _stream_failed_error = (
                                        _err
                                        if isinstance(_err, dict)
                                        else {"message": "harness turn failed"}
                                    )
                                    if (
                                        _terminal_response_type == "response.failed"
                                        and _owns_live_turn()
                                    ):
                                        if (
                                            harness_name == "antigravity-native"
                                            and _stream_failed_error.get("code")
                                            in {
                                                "agy_control_deadline",
                                                "agy_busy_control_deadline",
                                            }
                                            and (
                                                conv_id in _agy_running_during_input
                                                or _agy_observed_running(conv_id)
                                                or _stream_failed_error.get("code")
                                                == "agy_busy_control_deadline"
                                            )
                                        ):
                                            _input_delivery_failed = True
                                            if _stream_failed_error.get("undelivered") is True:
                                                if dispatch is not None:
                                                    _requeue_agy_input = True
                                                    continue
                                                report = _input_only_failure(
                                                    body, _stream_failed_error, source="harness"
                                                )
                                                if _server_accepts_input_only_failures:
                                                    _undelivered_input_reports.setdefault(
                                                        conv_id, []
                                                    ).append(report)
                                                    _wake_input_report_delivery()
                                            else:
                                                # The mirror can still report this input.
                                                report = {
                                                    "type": "response.error",
                                                    "source": "harness",
                                                    "error": {
                                                        **_stream_failed_error,
                                                        "code": "native_input_delivery_uncertain",
                                                    },
                                                    **turn_input_identity,
                                                }
                                                _publish_event(conv_id, report)
                                            yield _encode_sse_event(report)
                                            continue
                                        # A turn error supersedes an earlier exit stand-in.
                                        _required_terminal_exit_errors.pop(conv_id, None)
                                    if (
                                        dispatch is not None
                                        and _owns_live_turn()
                                        and (
                                            _holds_for_sign_in(conv_id, _stream_failed_error)
                                            or _holds_for_busy_pane(conv_id, _stream_failed_error)
                                        )
                                    ):
                                        # Neither fail the turn nor mark the message
                                        # undelivered: it is sent after the sign-in,
                                        # or once the busy pane's input box is usable.
                                        _held_refusal = event
                                        _held_body = _turn_message_bodies.get(conv_id)
                                        continue
                                elif _evt_type == "response.output_item.done":
                                    _item = event.get("item")
                                    if isinstance(_item, dict):
                                        _it = _item.get("type")
                                        if _it == "function_call":
                                            if _item.get("status") == "completed":
                                                _text_acc_before_tool = len(_text_acc)
                                            _session_histories.setdefault(conv_id, []).append(
                                                {
                                                    "type": "function_call",
                                                    "call_id": _item["call_id"],
                                                    "name": _item["name"],
                                                    "arguments": _item["arguments"],
                                                }
                                            )
                                        elif _it == "function_call_output":
                                            _session_histories.setdefault(conv_id, []).append(
                                                {
                                                    "type": "function_call_output",
                                                    "call_id": _item["call_id"],
                                                    "output": _item["output"],
                                                }
                                            )
                                elif _evt_type == "response.compaction.completed":
                                    # Compaction completed; clear the up-front spinner so
                                    # stream-end does not emit `failed`. Persist a replay
                                    # boundary and replace cached history only when the
                                    # harness supplied an actual replacement summary.
                                    _turn_compaction_completed = True
                                    _sdk_compact_inprogress.discard(conv_id)
                                    if (
                                        event.get("summary") or event.get("compacted_messages")
                                    ) and await _handle_harness_compaction(conv_id, event):
                                        del _text_acc[:_text_acc_before_tool]
                                        _text_acc_before_tool = 0

                                if is_action_required(event):
                                    tool_name = get_tool_name(event)
                                    is_mcp = tool_name in _mcp_tool_names
                                    _spec_for_dispatch_hint = _turn_spec or _unwrap_resolved_spec(
                                        _session_spec_cache.get(conv_id)
                                    )
                                    _is_spec_local = _is_spec_local_native_python_tool(
                                        _spec_for_dispatch_hint,
                                        tool_name,
                                    )
                                    if (
                                        not _is_spec_local
                                        and not is_mcp
                                        and not should_dispatch_locally(
                                            tool_name, _spec_for_dispatch_hint
                                        )
                                    ):
                                        (
                                            _spec_for_dispatch_hint_entry,
                                            _lazy_hint_err,
                                        ) = await _resolve_turn_spec_lazy()
                                        if _lazy_hint_err is None:
                                            _spec_for_dispatch_hint = _unwrap_resolved_spec(
                                                _spec_for_dispatch_hint_entry
                                            )
                                            _is_spec_local = _is_spec_local_native_python_tool(
                                                _spec_for_dispatch_hint,
                                                tool_name,
                                            )
                                    _should_dispatch = _should_dispatch_tool_locally(
                                        tool_name,
                                        dispatch=dispatch,
                                        is_mcp=is_mcp,
                                        is_runner_builtin=should_dispatch_locally(
                                            tool_name, _spec_for_dispatch_hint
                                        ),
                                        is_spec_local=_is_spec_local,
                                    )
                                    if _should_dispatch and _response_id:
                                        _defer_publish = True
                                        (
                                            _spec_for_dispatch_entry,
                                            _lazy_err,
                                        ) = await _resolve_turn_spec_lazy()
                                        if _lazy_err is not None:
                                            _err_type, _err_msg = _lazy_err
                                            _fail = _response_failed_payload(
                                                {"message": _err_msg, "type": _err_type},
                                                input_identity=turn_input_identity,
                                            )
                                            _publish_event(conv_id, _fail)
                                            _on_proxy_stream_end(
                                                conv_id,
                                                error={
                                                    "message": _err_msg,
                                                    "type": _err_type,
                                                },
                                                owner_response_id=_response_id,
                                                input_identity=turn_input_identity,
                                            )
                                            yield _response_failed_event(
                                                {"message": _err_msg, "type": _err_type},
                                                input_identity=turn_input_identity,
                                            )
                                            return
                                        _local_tool_workdir = _resolved_workdir_for_spec(
                                            _spec_for_dispatch_entry,
                                            runner_workspace,
                                        )
                                        _spec_for_dispatch = _unwrap_resolved_spec(
                                            _spec_for_dispatch_entry
                                        )
                                        _dispatch_workspace = await _session_runtime_cwd(conv_id)
                                        event[_RUNNER_DISPATCHED_FIELD] = True
                                        raw_sse_bytes = _encode_sse_event(event)
                                        _agent_id_for_dispatch = cast(
                                            str | None, body.get("agent_id")
                                        )
                                        _caller_user_id = body.get("caller_user_id")
                                        _dispatch_mcp = ProxyMcpManager(
                                            conv_id,
                                            server_client,
                                            publish_event=_publish_event,
                                            execution_registry=mcp_execution_registry,
                                            reattach_client_factory=mcp_reattach_client_factory,
                                        )
                                        _track_dispatch_task(
                                            _asyncio.create_task(
                                                dispatch_tool_locally(
                                                    tool_name=tool_name,
                                                    call_id=get_call_id(event),
                                                    invocation_id=get_item_id(event) or None,
                                                    arguments=get_arguments(event),
                                                    response_id=_response_id,
                                                    harness_client=client,
                                                    server_client=server_client,
                                                    terminal_registry=terminal_registry,
                                                    resource_registry=resource_registry,
                                                    agent_spec=_spec_for_dispatch,
                                                    conversation_id=conv_id,
                                                    task_id=_omnigent_task_id or _response_id,
                                                    agent_id=_agent_id_for_dispatch,
                                                    agent_name=cast(str | None, body.get("model")),
                                                    runner_workspace=_dispatch_workspace,
                                                    session_runtime_cwd=_session_runtime_cwd,
                                                    local_tool_workdir=_local_tool_workdir,
                                                    mcp_manager=cast(
                                                        "RunnerMcpManager", _dispatch_mcp
                                                    ),
                                                    session_inbox=_session_inboxes.get(conv_id),
                                                    session_async_tasks=_session_async_tasks.get(
                                                        conv_id
                                                    ),
                                                    publish_event=_publish_event,
                                                    filesystem_registry=filesystem_registry,
                                                    effective_harness=harness_name,
                                                    skill_bundle_dir=_resolved_spec_workdir(
                                                        _spec_for_dispatch_entry
                                                    ),
                                                    wake_on_async_result=_wake_on_async_result,
                                                    caller_user_id=(
                                                        _caller_user_id
                                                        if isinstance(_caller_user_id, str)
                                                        else None
                                                    ),
                                                    permission_tiers=permission_tiers,
                                                    discussion_capability=(
                                                        cast(
                                                            dict[str, Any],
                                                            body.get("discussion_capability"),
                                                        )
                                                        if isinstance(
                                                            body.get("discussion_capability"),
                                                            dict,
                                                        )
                                                        else _session_discussion_capabilities.get(
                                                            conv_id
                                                        )
                                                    ),
                                                )
                                            )
                                        )
                                        _dispatch_tasks[-1].add_done_callback(
                                            functools.partial(
                                                _recover_failed_tool_dispatch,
                                                conv_id=conv_id,
                                                response_id=_response_id,
                                            )
                                        )

                                if _evt_type == "policy_evaluation.requested":
                                    _eval_id = event.get("evaluation_id", "")
                                    _eval_phase = event.get("phase", "")
                                    _eval_data = event.get("data") or {}
                                    _on_policy_failure = functools.partial(
                                        _resync_turn_state_on_delivery_failure,
                                        response_id=_response_id,
                                    )
                                    # A dead verdict-delivery channel parks the harness turn
                                    # forever; route it to the recovery entry, binding THIS
                                    # turn's response id so a delayed failure can't cancel a
                                    # newer turn (ownership gate).
                                    _policy_coro = _evaluate_policy_via_omnigent(
                                        server_client=server_client,
                                        harness_client=client,
                                        conversation_id=conv_id,
                                        evaluation_id=_eval_id,
                                        phase=_eval_phase,
                                        data=_eval_data,
                                        on_delivery_failure=_on_policy_failure,
                                    )
                                    _track_dispatch_task(_asyncio.create_task(_policy_coro))
                                    continue

                                if _evt_type == "subagent.started":
                                    # A harness reported spawning a sub-agent; mint
                                    # a child session so it shows in the Subagents
                                    # panel. Swallowed (never relayed to clients).
                                    # The mint task heads the child's post chain, so
                                    # its tool calls and summary land after it.
                                    _sa_key = event.get("child_key", "")
                                    if isinstance(_sa_key, str) and _sa_key:
                                        _sa_start_future: _asyncio.Future[str] = (
                                            _asyncio.get_running_loop().create_future()
                                        )
                                        _subagent_child_futures[_sa_key] = _sa_start_future
                                        _subagent_titles[_sa_key] = event.get("title", "")
                                        _sa_mint_task = _asyncio.create_task(
                                            _mint_acp_subagent_child(
                                                server_client,
                                                parent_id=conv_id,
                                                child_key=_sa_key,
                                                title=event.get("title", ""),
                                                task=event.get("task", ""),
                                                child_id_future=_sa_start_future,
                                            )
                                        )
                                        _subagent_post_chains[_sa_key] = _sa_mint_task
                                        _track_dispatch_task(_sa_mint_task)
                                    continue

                                if _evt_type == "subagent.tool_call":
                                    # A tool call the sub-agent ran; append it to the
                                    # child's transcript, chained after the child's
                                    # previous post so it stays ordered.
                                    _sa_tc_key = event.get("child_key", "")
                                    _sa_tc_future = (
                                        _subagent_child_futures.get(_sa_tc_key)
                                        if isinstance(_sa_tc_key, str)
                                        else None
                                    )
                                    if _sa_tc_future is not None:
                                        _sa_tc_task = _chain_acp_subagent_post(
                                            _subagent_post_chains.get(_sa_tc_key),
                                            _post_acp_subagent_tool_call(
                                                server_client,
                                                child_key=_sa_tc_key,
                                                call_id=event.get("call_id", ""),
                                                name=event.get("name", "tool"),
                                                arguments=event.get("arguments", ""),
                                                child_id_future=_sa_tc_future,
                                                title=_subagent_titles.get(_sa_tc_key, ""),
                                            ),
                                        )
                                        _subagent_post_chains[_sa_tc_key] = _sa_tc_task
                                        _track_dispatch_task(_sa_tc_task)
                                    continue

                                if _evt_type == "subagent.completed":
                                    _sa_done_key = event.get("child_key", "")
                                    _sa_done_future = (
                                        _subagent_child_futures.get(_sa_done_key)
                                        if isinstance(_sa_done_key, str)
                                        else None
                                    )
                                    if _sa_done_future is not None:
                                        _sa_done_task = _chain_acp_subagent_post(
                                            _subagent_post_chains.get(_sa_done_key),
                                            _complete_acp_subagent_child(
                                                server_client,
                                                child_key=_sa_done_key,
                                                ok=bool(event.get("ok", True)),
                                                summary=event.get("summary", ""),
                                                child_id_future=_sa_done_future,
                                                title=_subagent_titles.get(_sa_done_key, ""),
                                            ),
                                        )
                                        _subagent_post_chains[_sa_done_key] = _sa_done_task
                                        _track_dispatch_task(_sa_done_task)
                                    continue

                            if event is None:
                                yield raw_sse_bytes
                                continue
                            if event.get("type") in _INPUT_LIFECYCLE_EVENT_TYPES:
                                if (
                                    _terminal_response_type == event.get("type")
                                    and _owns_live_turn()
                                ):
                                    if _opening_admission_refused():
                                        event["input_execution_skipped"] = "refused"
                                    elif (_stream_failed_error or {}).get(
                                        "code"
                                    ) == "input_execution_acceptance_unknown":
                                        event["input_execution_skipped"] = "unknown"
                                if turn_input_identity:
                                    event.update(turn_input_identity)
                                if data_index is not None:
                                    frame_lines[data_index] = f"data: {_json.dumps(event)}"
                                    raw_sse_bytes = ("\n".join(frame_lines) + "\n\n").encode()
                            if not _defer_publish and event.get("type") != "response.created":
                                _publish_event(conv_id, event)
                            if dispatch is not None and event.get(_RUNNER_DISPATCHED_FIELD):
                                pass
                            else:
                                yield raw_sse_bytes

                if terminal_event := await _finish_harness_stream():
                    yield _encode_sse_event(terminal_event)

            except _ContextWindowOverflow as overflow:
                if not _owns_live_turn():
                    _report_held_refusal()
                    return
                _report_held_refusal()
                _error = {
                    "code": "context_length_exceeded",
                    "message": overflow.detail_message
                    or (
                        f"Context window exceeded: {overflow.actual_tokens} tokens "
                        f"> {overflow.max_tokens} max"
                    ),
                    "type": "_ContextWindowOverflow",
                }
                _overflow_fail = _response_failed_payload(
                    _error,
                    source="llm",
                    input_identity=turn_input_identity,
                )
                _publish_event(conv_id, _overflow_fail)
                _on_proxy_stream_end(
                    conv_id,
                    error=_error,
                    owner_response_id=_response_id,
                    input_identity=turn_input_identity,
                )
                yield _response_failed_event(
                    _error,
                    source="llm",
                    input_identity=turn_input_identity,
                )

            except (httpx.HTTPError, RuntimeError) as exc:
                if not _owns_live_turn():
                    _report_held_refusal()
                    _logger.warning(
                        "Retired harness stream failed for %s; preserving the newer turn",
                        conv_id,
                        exc_info=True,
                        extra=debug_event(
                            "retired_harness_stream_failed",
                            session_id=conv_id,
                            response_id=_response_id,
                            turn_epoch=stream_turn_epoch,
                            current_turn_epoch=_turn_bind_epoch.get(conv_id, 0),
                            exception_type=type(exc).__name__,
                        ),
                    )
                    return
                if isinstance(exc, httpx.HTTPError) and _terminal_response_type is not None:
                    if terminal_event := await _finish_harness_stream():
                        yield _encode_sse_event(terminal_event)
                    return
                admission_refused = _owns_live_turn() and _opening_admission_refused()
                # A refusal kept before the stream broke still reports its message undelivered.
                _report_held_refusal()
                if (
                    conv_id in _clean_terminal_exit_responses
                    and _clean_terminal_exit_responses[conv_id] == _response_id
                ):
                    _clean_terminal_exit_responses.pop(conv_id)
                    _on_proxy_stream_end(
                        conv_id,
                        owner_response_id=_response_id,
                        cancelled=True,
                        admission_refused=admission_refused,
                    )
                    if _response_id is not None:
                        cancelled_event = {
                            "type": "response.cancelled",
                            "response": {
                                **_response_data,
                                "status": "cancelled",
                                "completed_at": int(time.time()),
                            },
                            **turn_input_identity,
                        }
                        _publish_event(conv_id, cancelled_event)
                        yield _encode_sse_event(cancelled_event)
                    return
                _exit_error = _required_terminal_exit_errors.pop(conv_id, None)
                if _exit_error is not None:
                    # The runner ended this stream itself: the session's required
                    # terminal exited and its handler released the harness
                    # subprocess, closing this client mid-read. Report the exit
                    # and its pane diagnostics, not the transport symptom.
                    _logger.warning(
                        "harness stream for %s ended by required terminal exit: %s: %s",
                        conv_id,
                        type(exc).__name__,
                        exc,
                        extra={
                            "session_id": conv_id,
                            "event_name": "harness_stream_ended_by_terminal_exit",
                            "attributes": {
                                "harness": harness_name,
                                "response_id": _response_id,
                                "exception_type": type(exc).__name__,
                            },
                        },
                    )
                    # The status event's code is derived from ``type``.
                    _error = {**_exit_error, "type": _exit_error["code"]}
                else:
                    # Name the type as well as the text: the messageless httpx
                    # errors otherwise log a trailing colon and nothing, so one
                    # signature covered every transport cause.
                    _logger.exception(
                        "proxy stream connection error for %s: %s: %s",
                        conv_id,
                        type(exc).__name__,
                        exc,
                        extra={
                            "session_id": conv_id,
                            "event_name": "harness_stream_failed",
                            "attributes": {
                                "harness": harness_name,
                                "response_id": _response_id,
                                "exception_type": type(exc).__name__,
                            },
                        },
                    )
                    _error = {
                        "code": "connection_error",
                        "message": _harness_stream_failure_message(conv_id, exc),
                        "type": type(exc).__name__,
                    }
                if admission_refused and "input_stable_id" not in turn_input_identity:
                    terminal = {
                        "type": "response.completed",
                        "response": {**_response_data, "status": "completed"},
                        **turn_input_identity,
                    }
                else:
                    terminal = _response_failed_payload(
                        _error, source="harness", input_identity=turn_input_identity
                    )
                if admission_refused:
                    terminal["input_execution_skipped"] = "refused"
                _publish_event(conv_id, terminal)
                _on_proxy_stream_end(
                    conv_id,
                    error=_error,
                    owner_response_id=_response_id,
                    input_identity=turn_input_identity,
                    admission_refused=admission_refused,
                )
                yield _encode_sse_event(terminal)
            except asyncio.CancelledError:
                if conv_id in _desynced_sessions:
                    # A respawn or model-switch resync reports a held pane refusal as undelivered.
                    _report_held_refusal()
                if (
                    dispatch is not None
                    and _active_turns.get(conv_id) is _asyncio.current_task()
                    and _turn_bind_epoch.get(conv_id) == stream_epoch
                    and _response_id is not None
                    and _owns_live_turn()
                    and _opening_admission_refused()
                ):
                    # Settle before this stream's cleanup drops the refusal and
                    # the background drain releases its history tracking.
                    _on_proxy_stream_end(
                        conv_id,
                        owner_response_id=_response_id,
                        cancelled=True,
                        admission_refused=True,
                    )
                    raise _RefusedTurnCancelled from None
                raise

            finally:
                if live_guard is not None and not live_guard.done():
                    live_guard.set_result("unconfirmed" if dispatched else "cold")
                if acceptance_request is not None:
                    _subagent_work.finish_subagent_child_acceptance(acceptance_request)
                if _response_id is not None:
                    # Every end of this turn drops its refusal markers, terminal or not.
                    _refused_turn_inputs.difference_update(
                        [key for key in _refused_turn_inputs if key[:2] == (conv_id, _response_id)]
                    )
                # Dispatches outlive individual SSE frames, but belong to this turn.
                _cancel_dispatch_tasks()
                if _dispatch_tasks:
                    await _asyncio.gather(*_dispatch_tasks, return_exceptions=True)
                if _turn_dispatch_cancellers.get(conv_id) is _dispatch_owner:
                    _turn_dispatch_cancellers.pop(conv_id, None)
                if isinstance(usage_admission, dict) and (
                    harness_name in {"claude-sdk", "codex", "codex-sdk"}
                    or (not dispatched and harness_name in {"claude-native", "codex-native"})
                ):
                    from omnigent.usage_export.runtime import finish_admitted_turn

                    try:
                        await finish_admitted_turn(
                            server_client, conv_id, harness_name, usage_admission["admission_id"]
                        )
                    except (OSError, ValueError, sqlite3.Error, httpx.HTTPError):
                        _logger.warning(
                            "Usage turn completion remains pending", extra={"session_id": conv_id}
                        )

        async def proxy_stream() -> AsyncIterator[bytes]:
            try:
                async for chunk in proxy_stream_events():
                    yield chunk
            except BaseException:
                # Background drains own cancellation cleanup and desync status tokens.
                if (
                    dispatch is None
                    and conv_id in _active_turns
                    and _turn_bind_epoch.get(conv_id) == stream_epoch
                ):
                    _on_proxy_stream_end(conv_id, owner_response_id=_response_id)
                raise

        return StreamingResponse(
            proxy_stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.post("/v1/sessions/{conversation_id}/events")
    async def post_session_events(
        conversation_id: str,
        request: Request,
        stream: bool = Query(default=False),
    ) -> Response:
        response = await _post_session_events(conversation_id, request, stream)
        response.headers["X-Omnigent-Pending-Input-Claim"] = "1"
        return response

    @app.post("/v1/sessions/{conversation_id}/workflow-control")
    async def post_workflow_control(
        conversation_id: str, request: Request, stream: bool = Query(default=False)
    ) -> Response:
        # An older runner has no route, so it cannot accept an unchecked control.
        response = await _post_session_events(
            conversation_id, request, stream, workflow_control=True
        )
        response.headers["X-Omnigent-Pending-Input-Claim"] = "1"
        return response

    @app.get(f"/v1/sessions/{{conversation_id}}{CHECK_HANDBACK_WARM_SUFFIX}")
    async def get_check_handback_warm(conversation_id: str) -> JSONResponse:
        if process_manager is None:
            return JSONResponse(status_code=501, content={"error": "not_implemented"})
        async with _cli_runtime_lock(conversation_id).shared():
            warm = warm_runtime_state(
                _cli_runtime_lifecycle,
                process_manager,
                conversation_id,
                busy=_check_handback_busy(conversation_id),
            )
        return JSONResponse(status_code=200, content={"status": warm.status})

    @app.post(f"/v1/sessions/{{conversation_id}}{CHECK_HANDBACK_WARM_SUFFIX}")
    async def post_check_handback_warm(conversation_id: str, request: Request) -> Response:
        return await _post_session_events(conversation_id, request, False, live_only=True)

    def _check_handback_busy(conversation_id: str) -> bool:
        return (
            conversation_id in _active_turns
            or (process_manager is not None and process_manager.has_active_turn(conversation_id))
            or _native_turn_in_flight(conversation_id)
            or conversation_id in _session_message_buffers
            or conversation_id in _live_response_id
            or pending_approvals.has_pending(conversation_id)
        )

    async def _post_session_events(
        conversation_id: str,
        request: Request,
        stream: bool,
        *,
        workflow_control: bool = False,
        live_only: bool = False,
    ) -> Response:
        if process_manager is None:
            return JSONResponse(
                status_code=501,
                content={
                    "error": "not_implemented",
                    "detail": (
                        "Runner /v1/sessions/{conv}/events needs a HarnessProcessManager; "
                        "build with create_runner_app(process_manager=...) "
                        "after calling await mgr.start()."
                    ),
                },
            )

        body = await request.json()
        live_client: httpx.AsyncClient | None = None
        live_runtime_token: str | None = None
        if workflow_control and (
            not isinstance(body, dict)
            or body.get("type") != "message"
            or body.get("workflow_run_id") is None
            or body.get("codex_side_thread_id") is not None
        ):
            return JSONResponse(status_code=422, content={"error": "invalid_workflow_control"})
        if live_only:
            if (
                not isinstance(body, dict)
                or body.get("type", "message") != "message"
                or not isinstance(body.get("stable_id"), str)
                or re.fullmatch(r"[0-9a-f]{32}", body["stable_id"]) is None
            ):
                return JSONResponse(status_code=422, content={"error": "invalid_warm_message"})
            async with _cli_runtime_lock(conversation_id).shared():
                warm = warm_runtime_state(
                    _cli_runtime_lifecycle,
                    process_manager,
                    conversation_id,
                    busy=_check_handback_busy(conversation_id),
                )
            if warm.status != "ready":
                return JSONResponse(status_code=409, content={"error": warm.status})
            live_client = warm.client
            live_runtime_token = warm.runtime_token
        if isinstance(body, dict):
            from omnigent.harnesses.codex_native.shell_input import (
                CODEX_SHELL_AUTHORIZED_HEADER,
                shell_command_from_input,
            )

            # Only the authenticated server transport can authorize direct shell
            # execution; legacy or caller-supplied body fields confer no authority.
            body.pop("authorized_native_shell_command", None)
            if request.headers.get(CODEX_SHELL_AUTHORIZED_HEADER) == "1":
                authorized_command = shell_command_from_input(body.get("content"))
                if authorized_command is not None:
                    body["authorized_native_shell_command"] = authorized_command
        body_type = body.get("type") if isinstance(body, dict) else None
        if isinstance(body, dict) and body_type in ("message", None):
            if not await _settle_abandoned_inputs(conversation_id):
                return JSONResponse(
                    status_code=409, content={"error": "input_acceptance_unresolved"}
                )
            await _flush_control_receipts(conversation_id)
        _logger.info(
            "post_session_events: conv=%s type=%s active=%s buffer_len=%d content_types=%s "
            "model_override=%s",
            conversation_id,
            body_type,
            conversation_id in _active_turns,
            len(_session_message_buffers.get(conversation_id, [])),
            [b.get("type") for b in body.get("content", []) if isinstance(b, dict)]
            if isinstance(body, dict)
            else "N/A",
            body.get("model_override") if isinstance(body, dict) else None,
            extra={"session_id": conversation_id},
        )
        if body_type == "codex_side_chat_resume":
            from websockets.exceptions import WebSocketException

            from omnigent.harnesses.codex_native import side_chat

            child_session_id = body.get("codex_side_session_id")
            if not isinstance(child_session_id, str) or not child_session_id.strip():
                return JSONResponse(
                    status_code=400,
                    content={
                        "error": "invalid_request",
                        "detail": "Missing side-chat session id.",
                    },
                )
            try:
                bridge_dir = await _codex_native_bridge_dir_for_session(conversation_id)
                await side_chat.resume_side_chat(bridge_dir, child_session_id)
            except side_chat.SideChatValidationError:
                return JSONResponse(
                    status_code=400,
                    content={
                        "error": "invalid_request",
                        "detail": "This session is not a side chat of the active Codex parent.",
                    },
                )
            except (
                RuntimeError,
                OSError,
                httpx.HTTPError,
                TimeoutError,
                ValueError,
                WebSocketException,
            ):
                _logger.warning(
                    "Codex side-chat resume failed: conv=%s child=%s",
                    conversation_id,
                    child_session_id,
                    exc_info=True,
                    extra={"session_id": conversation_id},
                )
                return JSONResponse(
                    status_code=503,
                    content={
                        "error": "codex_side_chat_unavailable",
                        "detail": "The Codex side chat could not be resumed; try again.",
                    },
                )
            return JSONResponse(status_code=200, content={"resumed": True})
        _side_thread_id = body.get("codex_side_thread_id") if isinstance(body, dict) else None
        if body_type == "codex_helpers_stop":
            children = body.get("children", {})
            if (
                not isinstance(children, dict)
                or len(children) > 512
                or any(
                    not isinstance(tid, str)
                    or not isinstance(info, dict)
                    or any(
                        value is not None and not isinstance(value, str) for value in info.values()
                    )
                    for tid, info in children.items()
                )
            ):
                return JSONResponse(status_code=400, content={"error": "invalid_helper_inventory"})
            stopped = await _native_controls.stop_codex_native_helpers(
                conversation_id, str(body.get("reason", "recovery")), children
            )
            return JSONResponse(content={"helpers_stopped": stopped})
        if _side_thread_id:
            # Side-chat controls use the parent's bridge but target the child's
            # thread, leaving the parent's turn and message buffer untouched.
            from websockets.exceptions import WebSocketException

            from omnigent.harnesses.codex_native import side_chat
            from omnigent.harnesses.codex_native.app_server import (
                CodexAppServerResponseError,
                client_for_transport,
            )

            _side_session_id = (
                raw_side_sid
                if isinstance(body, dict)
                and isinstance(raw_side_sid := body.get("codex_side_session_id"), str)
                and raw_side_sid
                else conversation_id
            )
            if body_type == "subtree_cancel":
                raw_gen = body.get("generation") if isinstance(body, dict) else None
                parsed_gen = _parse_cancel_generation(raw_gen)
                if parsed_gen is None:
                    return JSONResponse(
                        status_code=400,
                        content={
                            "error": "invalid_request",
                            "detail": "subtree_cancel requires a non-negative integer generation.",
                        },
                    )
                side_lock = _cancel_control_locks.setdefault(_side_session_id, asyncio.Lock())
                async with side_lock:
                    g = _observe_cancel_generation(_side_session_id, parsed_gen)
                    _cli_runtime_lifecycle.observe_cancel_generation(_side_session_id, g)
                    quiesced = await _wait_commits_quiesce(
                        _side_session_id,
                        timeout_s=float(
                            getattr(app.state, "subtree_cancel_quiesce_timeout_s", 10.0)
                        ),
                    )
                    if not quiesced:
                        return JSONResponse(
                            status_code=503,
                            content={
                                "error": "quiesce_timeout",
                                "detail": "Side-chat delivery did not quiesce before timeout.",
                            },
                        )
                    _side_turn_id = body.get("codex_side_turn_id")
                    _side_turn_key = (conversation_id, str(_side_thread_id))
                    if _side_turn_key in _codex_side_queues:
                        _kept_side_q = [
                            _q_item
                            for _q_item in _codex_side_queues[_side_turn_key]
                            if not _is_stale_for_cancel(_side_session_id, _q_item)
                        ]
                        if _kept_side_q:
                            _codex_side_queues[_side_turn_key] = _kept_side_q
                        else:
                            _codex_side_queues.pop(_side_turn_key, None)
                    _side_state = await _codex_native_bridge_state_for_session(
                        conversation_id, action="side chat subtree_cancel"
                    )
                    if _side_state is not None:
                        _side_bridge_dir: Path | None = None
                        if not isinstance(_side_turn_id, str) or not _side_turn_id:
                            from omnigent.harnesses.codex_native.bridge import (
                                read_active_child_turns,
                            )

                            (
                                _,
                                _side_bridge_dir,
                            ) = await _codex_native_bridge_state_and_dir_for_session(
                                conversation_id, action="side chat subtree_cancel"
                            )
                            _side_turn_id = (
                                read_active_child_turns(_side_bridge_dir)
                                .get(str(_side_thread_id), {})
                                .get("turn_id")
                            )
                        if not isinstance(_side_turn_id, str) or not _side_turn_id:
                            _side_turn_id = _active_side_turns.get(_side_turn_key)
                        if isinstance(_side_turn_id, str) and _side_turn_id:
                            # Retain the turn id across retryable failures so a later retry
                            # cannot falsely confirm if bridge inventory drops the entry.
                            _active_side_turns[_side_turn_key] = _side_turn_id
                            _side_client = client_for_transport(
                                _side_state.socket_path,
                                client_name="omnigent-codex-native-runner",
                            )
                            try:
                                await _side_client.connect()
                                try:
                                    await side_chat.interrupt_side_turn(
                                        _side_client,
                                        str(_side_thread_id),
                                        _side_turn_id,
                                        raise_on_stale=True,
                                    )
                                except CodexAppServerResponseError as exc:
                                    from omnigent.harnesses.codex_native.app_server import (
                                        is_stale_active_turn_error,
                                    )

                                    _rpc_message = exc.message or str(exc)
                                    _rpc_fold = _rpc_message.casefold()
                                    _is_superseded = (
                                        exc.code == -32600
                                        and "expected active turn id" in _rpc_fold
                                        and "but found" in _rpc_fold
                                    )
                                    if (
                                        not is_stale_active_turn_error(exc)
                                        and "thread not found" not in _rpc_fold
                                        and "no active turn" not in _rpc_fold
                                        and "not active" not in _rpc_fold
                                    ):
                                        return JSONResponse(
                                            status_code=409,
                                            content={
                                                "error": "codex_side_chat_rejected",
                                                "detail": _rpc_message,
                                            },
                                        )
                                    # On a stale turn error, recheck live bridge inventory once.
                                    if _side_bridge_dir is None:
                                        (
                                            _,
                                            _side_bridge_dir,
                                        ) = await _codex_native_bridge_state_and_dir_for_session(
                                            conversation_id, action="side chat subtree_cancel"
                                        )
                                    _fresh_turn_id: str | None = None
                                    if _side_bridge_dir is not None:
                                        from omnigent.harnesses.codex_native.bridge import (
                                            read_active_child_turns,
                                        )

                                        _raw_fresh = (
                                            read_active_child_turns(_side_bridge_dir)
                                            .get(str(_side_thread_id), {})
                                            .get("turn_id")
                                        )
                                        if (
                                            isinstance(_raw_fresh, str)
                                            and _raw_fresh
                                            and _raw_fresh != _side_turn_id
                                        ):
                                            _fresh_turn_id = _raw_fresh
                                    if _fresh_turn_id is not None:
                                        _active_side_turns[_side_turn_key] = _fresh_turn_id
                                        await side_chat.interrupt_side_turn(
                                            _side_client,
                                            str(_side_thread_id),
                                            _fresh_turn_id,
                                            raise_on_stale=True,
                                        )
                                    elif _is_superseded:
                                        # Codex confirmed a replacement turn is still live, but
                                        # bridge inventory has not published its id yet; retry.
                                        return JSONResponse(
                                            status_code=503,
                                            content={
                                                "error": "codex_side_chat_turn_superseded",
                                                "detail": _rpc_message,
                                            },
                                        )
                                _active_side_turns.pop(_side_turn_key, None)
                            except CodexAppServerResponseError as exc:
                                _rpc_message = exc.message or str(exc)
                                _rpc_fold = _rpc_message.casefold()
                                if (
                                    exc.code == -32600
                                    and "expected active turn id" in _rpc_fold
                                    and "but found" in _rpc_fold
                                ):
                                    return JSONResponse(
                                        status_code=503,
                                        content={
                                            "error": "codex_side_chat_turn_superseded",
                                            "detail": _rpc_message,
                                        },
                                    )
                                if (
                                    "thread not found" not in _rpc_fold
                                    and "no active turn" not in _rpc_fold
                                    and "not active" not in _rpc_fold
                                ):
                                    return JSONResponse(
                                        status_code=409,
                                        content={
                                            "error": "codex_side_chat_rejected",
                                            "detail": _rpc_message,
                                        },
                                    )
                                _active_side_turns.pop(_side_turn_key, None)
                            except (ConnectionError, OSError, TimeoutError, WebSocketException):
                                return JSONResponse(
                                    status_code=503,
                                    content={
                                        "error": "codex_side_chat_unavailable",
                                        "detail": (
                                            "The Codex app-server connection was lost; try again."
                                        ),
                                    },
                                )
                            finally:
                                await _side_client.close()
                    _cancel_confirmed[_side_session_id] = max(
                        _cancel_confirmed.get(_side_session_id, 0), g
                    )
                    return JSONResponse(
                        status_code=200,
                        content={
                            "confirmed": True,
                            "confirmed_generation": _cancel_confirmed[_side_session_id],
                            "discarded": [],
                        },
                    )

            _side_turn_id = body.get("codex_side_turn_id")
            _side_text = ""
            if body_type == "interrupt":
                if not isinstance(_side_turn_id, str) or not _side_turn_id:
                    from omnigent.harnesses.codex_native.bridge import read_active_child_turns

                    _, _side_bridge_dir = await _codex_native_bridge_state_and_dir_for_session(
                        conversation_id, action="side chat turn"
                    )
                    _side_turn_id = (
                        read_active_child_turns(_side_bridge_dir)
                        .get(str(_side_thread_id), {})
                        .get("turn_id")
                    )
                if not isinstance(_side_turn_id, str) or not _side_turn_id:
                    return JSONResponse(
                        status_code=400,
                        content={
                            "error": "invalid_request",
                            "detail": "Missing side-chat turn id.",
                        },
                    )
            else:
                # Read-only stale check before verifying a live bridge so an unverified
                # message cannot advance another session's known cancel generation.
                _side_stamp = _body_cancel_stamp(body)
                if (_side_stamp if _side_stamp is not None else 0) < _known_cancel_generation.get(
                    _side_session_id, 0
                ):
                    return _stale_cancel_response()
                _side_text = side_chat.side_chat_text_from_content(
                    body.get("content") if isinstance(body, dict) else None
                )
                if not _side_text:
                    return JSONResponse(
                        status_code=400,
                        content={
                            "error": "invalid_request",
                            "detail": "side chat message had no text",
                        },
                    )
            _side_state = await _codex_native_bridge_state_for_session(
                conversation_id, action="side chat turn"
            )
            if _side_state is None:
                return JSONResponse(
                    status_code=503,
                    content={
                        "error": "codex_side_chat_no_bridge",
                        "detail": "Codex /side follow-up requires a loaded parent Codex bridge.",
                    },
                )
            if (
                body.get("codex_elicitation_interrupt") is True
                and _side_thread_id == _side_state.thread_id
            ):
                result = await _native_interrupt_runner.interrupt("codex-native", conversation_id)
                return result if result is not None else Response(status_code=204)
            _side_client = client_for_transport(
                _side_state.socket_path, client_name="omnigent-codex-native-runner"
            )
            try:
                await _side_client.connect()
                if body_type == "interrupt":
                    from omnigent.harnesses.codex_native.bridge import read_active_child_turns

                    _, owner_bridge_dir = await _codex_native_bridge_state_and_dir_for_session(
                        conversation_id, action="elicitation thread ownership"
                    )
                    if (
                        body.get("codex_elicitation_interrupt") is True
                        and _side_thread_id != _side_state.thread_id
                        and str(_side_thread_id) not in read_active_child_turns(owner_bridge_dir)
                    ):
                        owner_response = await _side_client.request(
                            "thread/read", {"threadId": _side_thread_id, "includeTurns": False}
                        )
                        owner_result = owner_response.get("result")
                        owner_thread = (
                            owner_result.get("thread") if isinstance(owner_result, dict) else None
                        )
                        owner_source = (
                            owner_thread.get("source") if isinstance(owner_thread, dict) else None
                        )
                        owner_subagent = (
                            owner_source.get("subAgent")
                            if isinstance(owner_source, dict)
                            else None
                        )
                        owner_spawn = (
                            owner_subagent.get("thread_spawn")
                            if isinstance(owner_subagent, dict)
                            else None
                        )
                        if (
                            not isinstance(owner_spawn, dict)
                            or owner_spawn.get("parent_thread_id") != _side_state.thread_id
                        ):
                            return JSONResponse(
                                status_code=409,
                                content={
                                    "error": "codex_child_ownership_unconfirmed",
                                    "detail": "Interrupt thread does not belong to this session.",
                                },
                            )
                    assert isinstance(_side_turn_id, str)
                    await side_chat.interrupt_side_turn(
                        _side_client, str(_side_thread_id), _side_turn_id
                    )
                else:
                    if _is_stale_for_cancel(_side_session_id, body):
                        return _stale_cancel_response()
                    _side_delivery_mode = body.get("delivery_mode")
                    if _side_delivery_mode == "steer":
                        return _steer_refused_response(
                            "harness_unsupported",
                            "Codex side-child turns do not support mid-turn steering; "
                            "use delivery='queue'.",
                        )
                    from omnigent.harnesses.codex_native.bridge import read_active_child_turns

                    _side_key = (conversation_id, str(_side_thread_id))
                    _side_lock = _codex_side_locks.setdefault(_side_key, asyncio.Lock())
                    _side_bridge_dir: Path | None = None
                    if _side_delivery_mode == "queue":
                        _, _side_bridge_dir = await _codex_native_bridge_state_and_dir_for_session(
                            conversation_id, action="side chat queue"
                        )

                    async def _side_turn_still_active(
                        _sc_client: Any,
                        _tid: str,
                        _turn_id: str | None,
                    ) -> bool:
                        if not _turn_id:
                            return False
                        try:
                            _resp = await _sc_client.request(
                                "thread/read",
                                {"threadId": _tid, "includeTurns": True},
                            )
                            _res = _resp.get("result")
                            _thr = _res.get("thread") if isinstance(_res, dict) else None
                            _turns = _thr.get("turns") if isinstance(_thr, dict) else None
                            if isinstance(_turns, list):
                                for _t_item in reversed(_turns):
                                    if isinstance(_t_item, dict) and _t_item.get("id") == _turn_id:
                                        return _t_item.get("status") not in (
                                            "completed",
                                            "failed",
                                            "interrupted",
                                            "cancelled",
                                        )
                            # Turn not visible yet: fail closed until terminal.
                            return True
                        except CodexAppServerResponseError as _exc:
                            if "thread not found" in (_exc.message or str(_exc)).casefold():
                                return False
                            return True
                        except (
                            ConnectionError,
                            OSError,
                            TimeoutError,
                            WebSocketException,
                        ):
                            return True

                    async with _side_lock:
                        if _is_stale_for_cancel(_side_session_id, body):
                            return _stale_cancel_response()
                        if _side_delivery_mode == "queue":
                            _pending_turn = _codex_side_pending_turns.get(_side_key)
                            if _pending_turn is not None and not await _side_turn_still_active(
                                _side_client, str(_side_thread_id), _pending_turn
                            ):
                                _codex_side_pending_turns.pop(_side_key, None)
                                _pending_turn = None
                            _side_busy = _pending_turn is not None or (
                                _side_bridge_dir is not None
                                and str(_side_thread_id)
                                in read_active_child_turns(_side_bridge_dir)
                            )
                            if _side_busy or _codex_side_queues.get(_side_key):
                                _queued_cancel_gen = _body_cancel_stamp(body)
                                _codex_side_queues.setdefault(_side_key, []).append(
                                    {
                                        "text": _side_text,
                                        "model": body.get("model_override"),
                                        "effort": body.get("reasoning_effort"),
                                        "reset_effort": "reasoning_effort" in body
                                        and body["reasoning_effort"] is None,
                                        **(
                                            {"_cancel_generation": _queued_cancel_gen}
                                            if _queued_cancel_gen is not None
                                            else {}
                                        ),
                                    }
                                )
                                _existing_drain = _codex_side_drain_tasks.get(_side_key)
                                if _existing_drain is None or _existing_drain.done():
                                    _get_side = _codex_native_bridge_state_and_dir_for_session

                                    async def _drain_codex_side_queue(
                                        _conv_id: str = conversation_id,
                                        _tid: str = str(_side_thread_id),
                                        _drain_side_sid: str = _side_session_id,
                                    ) -> None:
                                        _q_key = (_conv_id, _tid)
                                        _lock = _codex_side_locks.setdefault(
                                            _q_key, asyncio.Lock()
                                        )
                                        try:
                                            while not _shutting_down.is_set():
                                                _q = _codex_side_queues.get(_q_key)
                                                if not _q:
                                                    _codex_side_queues.pop(_q_key, None)
                                                    return
                                                _st, _bdir = await _get_side(
                                                    _conv_id, action="side chat queue drain"
                                                )
                                                if _st is None or _bdir is None:
                                                    _codex_side_queues.pop(_q_key, None)
                                                    _codex_side_pending_turns.pop(_q_key, None)
                                                    return
                                                if _tid in read_active_child_turns(_bdir):
                                                    await asyncio.sleep(0.5)
                                                    continue
                                                _sc = client_for_transport(
                                                    _st.socket_path,
                                                    client_name="omnigent-codex-native-runner",
                                                )
                                                _wait_again = False
                                                try:
                                                    await _sc.connect()
                                                    async with _lock:
                                                        _pending_tid = (
                                                            _codex_side_pending_turns.get(_q_key)
                                                        )
                                                        if _tid in read_active_child_turns(
                                                            _bdir
                                                        ) or await _side_turn_still_active(
                                                            _sc, _tid, _pending_tid
                                                        ):
                                                            _wait_again = True
                                                        else:
                                                            _codex_side_pending_turns.pop(
                                                                _q_key, None
                                                            )
                                                            _q = _codex_side_queues.get(_q_key)
                                                            if not _q:
                                                                _codex_side_queues.pop(
                                                                    _q_key, None
                                                                )
                                                                return
                                                            _entry = _q.pop(0)
                                                            if not _q:
                                                                _codex_side_queues.pop(
                                                                    _q_key, None
                                                                )
                                                            if _is_stale_for_cancel(
                                                                _drain_side_sid, _entry
                                                            ):
                                                                continue
                                                            _record_input_stamp(
                                                                _drain_side_sid, _entry
                                                            )
                                                            with _track_commit_in_flight(
                                                                _drain_side_sid
                                                            ):
                                                                _submit_side = (
                                                                    side_chat.submit_side_turn
                                                                )
                                                                _started = await _submit_side(
                                                                    _sc,
                                                                    _tid,
                                                                    str(_entry["text"]),
                                                                    transport=_st.socket_path,
                                                                    model=cast(
                                                                        str | None,
                                                                        _entry.get("model"),
                                                                    ),
                                                                    effort=cast(
                                                                        str | None,
                                                                        _entry.get("effort"),
                                                                    ),
                                                                    reset_effort=bool(
                                                                        _entry.get("reset_effort")
                                                                    ),
                                                                )
                                                                if (
                                                                    isinstance(_started, str)
                                                                    and _started
                                                                ):
                                                                    _codex_side_pending_turns[
                                                                        _q_key
                                                                    ] = _started
                                                                    _active_side_turns[_q_key] = (
                                                                        _started
                                                                    )
                                                except (
                                                    CodexAppServerResponseError,
                                                    side_chat.SideChatEffortUnavailable,
                                                    ConnectionError,
                                                    OSError,
                                                    TimeoutError,
                                                    WebSocketException,
                                                ):
                                                    _logger.warning(
                                                        "Queued side-chat turn failed %s/%s",
                                                        _conv_id,
                                                        _tid,
                                                        exc_info=True,
                                                    )
                                                finally:
                                                    await _sc.close()
                                                if _wait_again or _codex_side_queues.get(_q_key):
                                                    await asyncio.sleep(0.5)
                                        finally:
                                            if (
                                                _codex_side_drain_tasks.get(_q_key)
                                                is asyncio.current_task()
                                            ):
                                                _codex_side_drain_tasks.pop(_q_key, None)

                                    _t = asyncio.create_task(_drain_codex_side_queue())
                                    _codex_side_drain_tasks[_side_key] = _t
                                    _t.add_done_callback(_background_tasks.discard)
                                    _background_tasks.add(_t)
                                return JSONResponse(
                                    status_code=202,
                                    content={
                                        "status": "queued",
                                        "delivery_outcome": "queued",
                                        "detail": "Side-chat message queued for the next turn.",
                                    },
                                )
                        _record_input_stamp(_side_session_id, body)
                        with _track_commit_in_flight(_side_session_id):
                            _started_side = await side_chat.submit_side_turn(
                                _side_client,
                                str(_side_thread_id),
                                _side_text,
                                transport=_side_state.socket_path,
                                model=body.get("model_override"),
                                effort=body.get("reasoning_effort"),
                                reset_effort="reasoning_effort" in body
                                and body["reasoning_effort"] is None,
                            )
                            if isinstance(_started_side, str) and _started_side:
                                _codex_side_pending_turns[_side_key] = _started_side
                                _active_side_turns[_side_key] = _started_side
            except CodexAppServerResponseError as exc:
                # Codex refused the turn (e.g. typing into a multi-agent-v2
                # sub-agent, or a thread that no longer exists).
                _rpc_message = exc.message or str(exc)
                _missing = "thread not found" in _rpc_message.casefold()
                _logger.warning(
                    "Codex side-chat turn rejected: conv=%s thread=%s error=%s",
                    conversation_id,
                    _side_thread_id,
                    exc,
                    extra={"session_id": conversation_id},
                )
                return JSONResponse(
                    status_code=404 if _missing else 409,
                    content={
                        "error": "codex_side_chat_not_found"
                        if _missing
                        else "codex_side_chat_rejected",
                        "detail": _rpc_message,
                    },
                )
            except side_chat.SideChatEffortUnavailable:
                return JSONResponse(
                    status_code=409,
                    content={
                        "error": "codex_side_chat_settings_unavailable",
                        "detail": (
                            "Could not resolve the side chat's default effort. "
                            "Select an explicit effort and retry."
                        ),
                    },
                )
            except (ConnectionError, OSError, TimeoutError, WebSocketException) as exc:
                _logger.warning(
                    "Codex side-chat app-server unreachable: conv=%s thread=%s error=%r",
                    conversation_id,
                    _side_thread_id,
                    exc,
                    extra={"session_id": conversation_id},
                )
                return JSONResponse(
                    status_code=503,
                    content={
                        "error": "codex_side_chat_unavailable",
                        "detail": "The Codex app-server connection was lost; try again.",
                    },
                )
            finally:
                await _side_client.close()
            control_response = Response(status_code=202)
            await _settle_control_input(body, control_response)
            return control_response
        if isinstance(body, dict) and body_type in ("message", None, "clear", "compact"):
            _apply_archive_states(conversation_id, body.pop("_archive_states", None))
            if not _cli_runtime_lifecycle.runtime_start_allowed(conversation_id):
                return JSONResponse(
                    status_code=409,
                    content={"error": "session_archived", "detail": "session is archiving"},
                )
        if body_type == "message" and isinstance(body, dict):
            # A codex /side command opens a side chat; it must not run a turn
            # here. Starting one publishes a "running" edge for this session,
            # and the fork's settling edges belong to the child — idle is
            # forwarder-owned for codex-native — so nothing would ever clear it
            # and the chat would sit on "Working…" for good.
            from omnigent.harnesses.codex_native import side_chat as _side_chat

            _side_question = (
                _side_chat.side_chat_question_from_content(body.get("content"))
                if _session_harness_name(conversation_id) == _CODEX_NATIVE_HARNESS
                else None
            )
            if _side_question is not None:
                _side_bridge_dir = await _codex_native_bridge_dir_for_session(conversation_id)
                if _is_stale_for_cancel(conversation_id, body):
                    return _stale_cancel_response()
                _record_input_stamp(conversation_id, body)
                _side_chat.request_side_chat(_side_bridge_dir, _side_question)
                _logger.info(
                    "Codex /side recorded without starting a turn: conv=%s",
                    conversation_id,
                    extra={"session_id": conversation_id},
                )
                return Response(status_code=202)
        if body_type in ("message", None) and isinstance(body, dict):
            if body.get("delivery_mode") == "steer" and _is_non_steerable_slash_command(
                body.get("content")
            ):
                return _steer_refused_response(
                    "slash_command_not_steerable",
                    "Slash commands cannot steer an active turn; use delivery='queue'.",
                )
            if "peer_delivery" not in body and side_chat_text_from_content(
                body.get("content")
            ).strip() in {"/clear", "/new"}:
                pi_harness = _session_harness_name(conversation_id)
                if (
                    pi_harness == "antigravity-native"
                    and side_chat_text_from_content(body.get("content")).strip() == "/clear"
                ):
                    if _is_stale_for_cancel(conversation_id, body):
                        return _stale_cancel_response()
                    _record_input_stamp(conversation_id, body)
                    return await _handle_antigravity_native_clear(conversation_id)
                if pi_harness == "pi-native":
                    if _is_stale_for_cancel(conversation_id, body):
                        return _stale_cancel_response()
                    _record_input_stamp(conversation_id, body)
                    return await _handle_codex_native_slash_command(
                        conversation_id,
                        "/new",
                        error_code="pi_native_new_failed",
                        context="pi-native new",
                        terminal_name="pi",
                    )
                if pi_harness == "pi":
                    if _is_stale_for_cancel(conversation_id, body):
                        return _stale_cancel_response()
                    _record_input_stamp(conversation_id, body)
                    rotated = await _run_pending_rotation(conversation_id, require_label=False)
                    if rotated:
                        return Response(status_code=202)
                    return JSONResponse(
                        status_code=503,
                        content={
                            "error": "pi_clear_failed",
                            "detail": "Pi handover has not completed; retry /clear to resume it.",
                        },
                    )
        if body_type == "message" or body_type is None:
            if not isinstance(body, dict):
                return JSONResponse(
                    status_code=400,
                    content={
                        "error": "invalid_request",
                        "detail": "session message body must be a JSON object",
                    },
                )
            if permission_refusal := await _permission_turn_refusal(conversation_id):
                return permission_refusal
            message_body = _TurnMessage(body, current_scheduled_run())
            message_body["conversation_id"] = conversation_id
            _incoming_allow_terminals = message_body.pop("allow_terminals", None)
            if isinstance(_incoming_allow_terminals, bool):
                _session_allow_terminals[conversation_id] = _incoming_allow_terminals
                from omnigent.harnesses.pi_native.bridge import sync_terminal_access_state

                sync_terminal_access_state(
                    conversation_id, allow_terminals=_incoming_allow_terminals
                )
                _incoming_relay = _session_comment_relays.get(conversation_id)
                if (
                    _incoming_relay is not None
                    and _incoming_relay.allow_terminals != _incoming_allow_terminals
                ):
                    await _ensure_comment_relay_started(
                        conversation_id, explicit_bridge_dir=_incoming_relay.bridge_dir
                    )
            execution_claim = None
            if message_body.get("input_admission_required") is True:
                input_id = message_body.get("input_id")
                if not isinstance(input_id, str) or not input_id:
                    return JSONResponse(
                        status_code=422, content={"error": "missing_input_identity"}
                    )
                deadline = message_body.get("input_admission_deadline")
                if not isinstance(deadline, (float, int)) or isinstance(deadline, bool):
                    return JSONResponse(
                        status_code=422, content={"error": "missing_input_deadline"}
                    )
                execution_claim = (
                    (conversation_id, input_id),
                    (
                        deadline,
                        "recovery" if message_body.get("recovered") is True else "ordinary",
                        message_body.get("workflow_answer_digest"),
                    ),
                )
            if not _cli_runtime_lifecycle.runtime_start_allowed(conversation_id):
                return JSONResponse(
                    status_code=409,
                    content={"error": "session_archived", "detail": "session is archiving"},
                )

            if _is_native_harness(conversation_id):
                resource_registry.note_session_turn_started(conversation_id)

            _post_delete_epoch = _session_delete_epochs.get(conversation_id, 0)
            _seq = _ingest_next_seq.get(conversation_id, 0)
            _ingest_next_seq[conversation_id] = _seq + 1
            _cond = _ingest_cond.get(conversation_id)
            if _cond is None:
                _cond = asyncio.Condition()
                _ingest_cond[conversation_id] = _cond
            try:
                async with _cond:
                    while _ingest_now_serving.get(conversation_id, 0) != _seq:
                        if (
                            _ingest_cond.get(conversation_id) is not _cond
                            or _session_delete_epochs.get(conversation_id, 0) != _post_delete_epoch
                        ):
                            return JSONResponse(
                                status_code=404, content={"error": "session_deleted"}
                            )
                        await _cond.wait()
            except asyncio.CancelledError:
                _retire_ingest_ticket(conversation_id, _seq, _cond, task_prefix="retire-post")
                raise
            try:
                if _session_delete_epochs.get(conversation_id, 0) != _post_delete_epoch:
                    return JSONResponse(status_code=404, content={"error": "session_deleted"})
                replay = _message_replay(conversation_id, message_body)
                if replay == "input_identity_conflict":
                    return JSONResponse(status_code=409, content={"error": replay})
                if replay == "duplicate":
                    _logger.info(
                        "post_session_events: dropping repeated forward conv=%s pending_id=%s",
                        conversation_id,
                        message_body.get("pending_id"),
                        extra={"session_id": conversation_id},
                    )
                    return JSONResponse(
                        status_code=202,
                        content={
                            "status": "duplicate",
                            "detail": "Message already queued or running.",
                        },
                    )
                if execution_claim is not None:
                    key, expectation = execution_claim
                    _input_execution_claims[key] = expectation
                _raw_content = message_body.get("content")
                if isinstance(_raw_content, list):
                    delivery_attempt = input_attributes(message_body).get("delivery_attempt_id")
                    message_body["content"] = await _resolve_forwarded_message_content(
                        _raw_content,
                        session_id=conversation_id,
                        server_client=server_client,
                        delivery_attempt_id=delivery_attempt
                        if isinstance(delivery_attempt, str)
                        and message_body.get("pending_input_claim_required") is True
                        else None,
                    )
                if _session_delete_epochs.get(conversation_id, 0) != _post_delete_epoch:
                    return JSONResponse(status_code=404, content={"error": "session_deleted"})

                _peer_delivery: SDKPeerInput | None = None
                if "peer_delivery" in message_body:
                    try:
                        _peer_delivery = SDKPeerInput.from_metadata(
                            message_body["peer_delivery"],
                            side_chat_text_from_content(message_body.get("content")),
                        )
                    except ValueError:
                        return JSONResponse(
                            status_code=422,
                            content={"error": "invalid_peer_delivery"},
                        )
                    tracked = _sdk_peer_attempts.get((conversation_id, _peer_delivery.attempt_id))
                    if tracked is not None:
                        if tracked[0] == _peer_delivery.peer_id and tracked[1] is not None:
                            _send_sdk_peer_receipt(conversation_id, tracked[1])
                        return JSONResponse(
                            status_code=202 if tracked[0] == _peer_delivery.peer_id else 409,
                            content={"status": "duplicate_peer_delivery"},
                        )
                    _peer_harness = _session_harness_name(conversation_id)
                    if (
                        _peer_harness not in {"claude-sdk", "codex", "pi"}
                        or (
                            conversation_id in _child_session_parents
                            and (_peer_harness != "pi" or conversation_id in _active_turns)
                        )
                        or pending_approvals.has_pending(conversation_id)
                        or not _peer_delivery.text
                    ):
                        _track_sdk_peer(conversation_id, _peer_delivery)
                        _settle_sdk_peer(
                            conversation_id,
                            SDKPeerOutcome.for_input(
                                _peer_delivery, "refused", "runner_peer_input_gate"
                            ),
                        )
                        return JSONResponse(status_code=202, content={"status": "refused"})

                    _peer_delivery_mode = message_body.get("delivery_mode")
                    if _peer_delivery_mode == "queue" and conversation_id in _active_turns:
                        _track_sdk_peer(conversation_id, _peer_delivery)
                        _settle_sdk_peer(
                            conversation_id,
                            SDKPeerOutcome.for_input(
                                _peer_delivery, "refused", "runner_peer_queue_waits_for_idle"
                            ),
                        )
                        return JSONResponse(status_code=202, content={"status": "refused"})
                    if _peer_delivery_mode == "steer" and conversation_id not in _active_turns:
                        _track_sdk_peer(conversation_id, _peer_delivery)
                        _settle_sdk_peer(
                            conversation_id,
                            SDKPeerOutcome.for_input(
                                _peer_delivery, "refused", "runner_peer_no_active_turn"
                            ),
                        )
                        return JSONResponse(status_code=202, content={"status": "refused"})

                    if conversation_id in _active_turns:
                        _track_sdk_peer(conversation_id, _peer_delivery)
                        if (
                            conversation_id not in _live_response_id
                            or not process_manager.has_session(conversation_id)
                            or not process_manager.has_active_turn(conversation_id)
                        ):
                            _settle_sdk_peer(
                                conversation_id,
                                SDKPeerOutcome.for_input(
                                    _peer_delivery, "refused", "runner_no_active_sdk_client"
                                ),
                            )
                            return JSONResponse(status_code=202, content={"status": "refused"})
                        _peer_response_id = _live_response_id[conversation_id]
                        _peer_turn_epoch = _turn_bind_epoch.get(conversation_id)
                        try:
                            _hc = await process_manager.get_client(conversation_id, "any")
                            if _is_stale_for_cancel(conversation_id, message_body):
                                _settle_sdk_peer(
                                    conversation_id,
                                    SDKPeerOutcome.for_input(
                                        _peer_delivery, "refused", "subtree_cancelled"
                                    ),
                                )
                                return _stale_cancel_response()
                            if (
                                _live_response_id.get(conversation_id) != _peer_response_id
                                or _turn_bind_epoch.get(conversation_id) != _peer_turn_epoch
                            ):
                                _settle_sdk_peer(
                                    conversation_id,
                                    SDKPeerOutcome.for_input(
                                        _peer_delivery, "unknown", "runner_sdk_turn_rebound"
                                    ),
                                )
                                return JSONResponse(status_code=202, content={"status": "unknown"})
                            _record_input_stamp(conversation_id, message_body)
                            with _track_commit_in_flight(conversation_id):
                                _injection_resp = await _hc.post(
                                    f"/v1/sessions/{conversation_id}/events",
                                    json={
                                        **message_body,
                                        "previous_response_id": _peer_response_id,
                                    },
                                    timeout=5.0,
                                )
                        except (TimeoutError, httpx.HTTPError, RuntimeError):
                            _settle_sdk_peer(
                                conversation_id,
                                SDKPeerOutcome.for_input(
                                    _peer_delivery, "unknown", "runner_sdk_injection_transport"
                                ),
                            )
                        else:
                            if _injection_resp.status_code in {409, 422}:
                                _settle_sdk_peer(
                                    conversation_id,
                                    SDKPeerOutcome.for_input(
                                        _peer_delivery, "refused", "runner_sdk_injection_rejected"
                                    ),
                                )
                            elif not 200 <= _injection_resp.status_code < 300:
                                _settle_sdk_peer(
                                    conversation_id,
                                    SDKPeerOutcome.for_input(
                                        _peer_delivery, "unknown", "runner_sdk_injection_http"
                                    ),
                                )
                        return JSONResponse(status_code=202, content={"status": "pending"})

                    message_body["peer_delivery_start"] = True

                _replayed_forward = (
                    _forward_of_replayed_item(conversation_id, message_body)
                    if _peer_delivery is None
                    else None
                )
                if _replayed_forward is not None:
                    return _replayed_forward

                _delivery_mode = message_body.get("delivery_mode")
                if _delivery_mode is not None and _delivery_mode not in ("queue", "steer"):
                    return JSONResponse(
                        status_code=422,
                        content={
                            "error": "invalid_delivery_mode",
                            "detail": "delivery_mode must be 'queue' or 'steer'.",
                        },
                    )

                if _delivery_mode == "steer" and _peer_delivery is None:
                    if _is_non_steerable_slash_command(message_body.get("content")):
                        return _steer_refused_response(
                            "slash_command_not_steerable",
                            "Slash commands cannot steer an active turn; use delivery='queue'.",
                        )
                    if pending_approvals.has_pending(conversation_id):
                        return _steer_refused_response(
                            "awaiting_approval",
                            "Session is waiting on an approval prompt and cannot be steered.",
                        )
                    _steer_harness = _session_harness_name(conversation_id)
                    if _is_native_harness(conversation_id):
                        if (
                            _steer_harness is None
                            or _steer_harness not in _STEERABLE_NATIVE_HARNESSES
                        ):
                            return _steer_refused_response(
                                "harness_unsupported",
                                f"Harness {_steer_harness or 'unknown'!r} does not support "
                                "mid-turn steering.",
                            )
                        if conversation_id in _native_dialog_waits:
                            return _steer_refused_response(
                                "dialog_open",
                                f"Cannot steer: terminal is blocked "
                                f"({_native_dialog_waits[conversation_id][0]}).",
                            )
                        if _steer_harness == "claude-native" and (
                            _sign_in_hold_waiting(conversation_id)
                            or await _pending_claude_prompt_bridge_dir(
                                conversation_id, message_body
                            )
                            is not None
                        ):
                            return _steer_refused_response(
                                "blocked_on_prompt",
                                "Cannot steer: Claude terminal is waiting on a prompt or sign-in.",
                            )
                        if conversation_id in _active_turns:
                            return _steer_refused_response(
                                "turn_starting",
                                "Session turn is still starting; retry once it is running.",
                            )
                        if (
                            _native_pane_status.get(conversation_id)
                            not in _IN_FLIGHT_SESSION_STATUSES
                        ):
                            return _steer_refused_response(
                                "no_active_turn",
                                "No active turn to steer.",
                            )
                        if _steer_harness == _CODEX_NATIVE_HARNESS:
                            try:
                                (
                                    _codex_state,
                                    _,
                                ) = await _codex_native_bridge_state_and_dir_for_session(
                                    conversation_id, action="strict steer"
                                )
                            except (OSError, RuntimeError, ValueError):
                                _codex_state = None
                            if _codex_state is None or _codex_state.active_turn_id is None:
                                return _steer_refused_response(
                                    "no_active_turn",
                                    "No active Codex turn to steer.",
                                )
                        # Drive the native injection synchronously against the harness client
                        # with strict_native_steer, relaying input.execution.claim frames so
                        # Claude-native pending claims settle while stale-turn / compaction
                        # refusals return 409 without starting a new turn or publishing failure.
                        _native_steer_body = dict(message_body)
                        _native_steer_body.pop("delivery_mode", None)
                        _native_steer_body["strict_native_steer"] = True
                        if _steer_harness == "pi-native":
                            _pi_turn_id = _turn_identities.get(conversation_id, {}).get("turn_id")
                            if not isinstance(_pi_turn_id, str) or not _pi_turn_id:
                                return _steer_refused_response(
                                    "no_active_turn",
                                    "No active Pi turn identity to steer.",
                                )
                            _native_steer_body["expected_native_turn_id"] = _pi_turn_id
                        _steer_startup_env = _fresh_session_init_envelope(conversation_id)
                        _steer_startup_labels = (
                            _steer_startup_env.snapshot.labels
                            if _steer_startup_env is not None
                            else None
                        )
                        _steer_spawn_env = await _resolve_native_spawn_env(
                            _steer_harness,
                            conversation_id,
                            server_client=server_client,
                            optional_labels=_steer_startup_labels,
                            existing_bridge_dir=(
                                _binding.bridge_dir
                                if (_binding := _session_comment_relays.get(conversation_id))
                                else None
                            ),
                        )
                        try:
                            _native_client = await process_manager.get_client(
                                conversation_id, _steer_harness, env=_steer_spawn_env
                            )
                        except RuntimeError as exc:
                            return _steer_refused_response(
                                "harness_unavailable",
                                _client_safe_error_detail(
                                    exc, context="native strict steer harness"
                                ),
                            )
                        _native_event_body = _wrap_as_message_event(_native_steer_body)
                        _native_event_body.pop("workflow_run_id", None)
                        _refusal_code: str | None = None
                        _refusal_detail: str | None = None
                        _refusal_ambiguous = False
                        _completed_steer = False
                        _prev_live_resp = _live_response_id.get(conversation_id)
                        _steer_pending_id = message_body.get("pending_id")
                        if isinstance(_steer_pending_id, str) and _steer_pending_id:
                            _turn_pending_ids.setdefault(conversation_id, set()).add(
                                _steer_pending_id
                            )
                        try:
                            async with _native_client.stream(
                                "POST",
                                f"/v1/sessions/{conversation_id}/events",
                                json=_native_event_body,
                                timeout=30.0,
                            ) as _native_resp:
                                if _native_resp.status_code != 200:
                                    return _steer_refused_response(
                                        "steer_rejected",
                                        f"Native harness rejected steering "
                                        f"(HTTP {_native_resp.status_code}).",
                                    )
                                _sse_buf = ""
                                async for _chunk in _native_resp.aiter_text():
                                    _sse_buf += _chunk
                                    while "\n\n" in _sse_buf:
                                        _frame, _, _sse_buf = _sse_buf.partition("\n\n")
                                        for _line in _frame.splitlines():
                                            if not _line.startswith("data:"):
                                                continue
                                            try:
                                                _evt = json.loads(_line[5:].strip())
                                            except ValueError:
                                                continue
                                            if not isinstance(_evt, dict):
                                                continue
                                            _evt_type = _evt.get("type")
                                            if _evt_type == "response.created":
                                                _resp_obj = _evt.get("response")
                                                _rid = (
                                                    _resp_obj.get("id")
                                                    if isinstance(_resp_obj, dict)
                                                    else None
                                                )
                                                if isinstance(_rid, str) and _rid:
                                                    _live_response_id[conversation_id] = _rid
                                            elif _evt_type == "input.execution.claim":
                                                await _relay_input_execution_claim(
                                                    _native_client, conversation_id, _evt
                                                )
                                            elif _evt_type == "response.completed":
                                                _completed_steer = True
                                            elif _evt_type == "response.failed":
                                                _resp_obj = _evt.get("response")
                                                _err = (
                                                    _resp_obj.get("error")
                                                    if isinstance(_resp_obj, dict)
                                                    else None
                                                )
                                                if isinstance(_err, dict):
                                                    _refusal_code = (
                                                        _err.get("code")
                                                        if isinstance(_err.get("code"), str)
                                                        else "steer_rejected"
                                                    )
                                                    _refusal_detail = (
                                                        _err.get("message")
                                                        if isinstance(_err.get("message"), str)
                                                        else "Native harness refused steering."
                                                    )
                                                    if (
                                                        _refusal_code
                                                        in {
                                                            "codex_delivery_unconfirmed",
                                                            "claude_delivery_unconfirmed",
                                                            "native_input_delivery_uncertain",
                                                            "delivery_ambiguous",
                                                        }
                                                        or _err.get("undelivered") is False
                                                    ):
                                                        _refusal_ambiguous = True
                        except (TimeoutError, httpx.HTTPError, RuntimeError) as exc:
                            return JSONResponse(
                                status_code=502,
                                content={
                                    "error": "steer_ambiguous",
                                    "reason": "delivery_ambiguous",
                                    "detail": f"Native steering transport failed: {exc}",
                                },
                            )
                        finally:
                            if _prev_live_resp is None:
                                _live_response_id.pop(conversation_id, None)
                            else:
                                _live_response_id[conversation_id] = _prev_live_resp
                            if isinstance(_steer_pending_id, str) and _steer_pending_id:
                                _pending_set = _turn_pending_ids.get(conversation_id)
                                if _pending_set is not None:
                                    _pending_set.discard(_steer_pending_id)
                                    if not _pending_set:
                                        _turn_pending_ids.pop(conversation_id, None)
                        if _completed_steer:
                            return JSONResponse(
                                status_code=202,
                                content={
                                    "status": "steered",
                                    "delivery_outcome": "steered",
                                    "detail": "Message steered into the active native turn.",
                                },
                            )
                        if _refusal_ambiguous:
                            return JSONResponse(
                                status_code=502,
                                content={
                                    "error": "steer_ambiguous",
                                    "reason": _refusal_code or "delivery_ambiguous",
                                    "detail": (
                                        _refusal_detail
                                        or "Native steering outcome could not be confirmed."
                                    ),
                                },
                            )
                        return _steer_refused_response(
                            _refusal_code or "steer_rejected",
                            _refusal_detail or "Native harness refused mid-turn steering.",
                        )

                    # Non-native (SDK / ACP / Pi RPC): must inject into a live harness turn.
                    if (
                        conversation_id not in _active_turns
                        or conversation_id not in _live_response_id
                        or process_manager is None
                        or not process_manager.has_session(conversation_id)
                        or not process_manager.has_active_turn(conversation_id)
                    ):
                        return _steer_refused_response(
                            "no_active_turn",
                            "No active turn to steer.",
                        )
                    _steer_payload = {
                        **message_body,
                        "delivery_mode": "steer",
                        "previous_response_id": _live_response_id[conversation_id],
                        "injection_id": f"inj_{uuid.uuid4().hex[:16]}",
                    }
                    try:
                        _hc = await process_manager.get_client(conversation_id, "any")
                        _steer_resp = await _hc.post(
                            f"/v1/sessions/{conversation_id}/events",
                            json=_steer_payload,
                            timeout=15.0,
                        )
                    except (TimeoutError, httpx.HTTPError, RuntimeError) as exc:
                        return JSONResponse(
                            status_code=502,
                            content={
                                "error": "steer_ambiguous",
                                "reason": "delivery_ambiguous",
                                "detail": f"Steering transport failed: {exc}",
                            },
                        )
                    if 200 <= _steer_resp.status_code < 300:
                        _confirmed_steer = False
                        if _steer_resp.status_code != 204:
                            try:
                                _ok_body = _steer_resp.json()
                                _confirmed_steer = (
                                    isinstance(_ok_body, dict)
                                    and _ok_body.get("status") == "steered"
                                )
                            except ValueError:
                                _confirmed_steer = False
                        if _confirmed_steer:
                            _session_histories.setdefault(conversation_id, []).append(
                                _history_message_from_body(message_body)
                            )
                            return JSONResponse(
                                status_code=202,
                                content={
                                    "status": "steered",
                                    "delivery_outcome": "steered",
                                    "detail": "Message steered into the active turn.",
                                },
                            )
                        return JSONResponse(
                            status_code=502,
                            content={
                                "error": "steer_ambiguous",
                                "reason": "steer_unconfirmed",
                                "detail": "Harness did not positively confirm mid-turn steering.",
                            },
                        )
                    if _steer_resp.status_code == 409:
                        _reason = "steer_rejected"
                        _detail = "Harness refused mid-turn steering."
                        try:
                            _err_body = _steer_resp.json()
                            if isinstance(_err_body, dict):
                                if isinstance(_err_body.get("reason"), str):
                                    _reason = _err_body["reason"]
                                if isinstance(_err_body.get("detail"), str):
                                    _detail = _err_body["detail"]
                        except ValueError:
                            pass
                        if _reason == "harness_unsupported" and _steer_harness:
                            _detail = (
                                f"Harness {_steer_harness!r} does not support mid-turn steering; "
                                "use delivery='queue' or cancel the turn."
                            )
                        return _steer_refused_response(_reason, _detail)
                    return JSONResponse(
                        status_code=502,
                        content={
                            "error": "steer_ambiguous",
                            "reason": "delivery_ambiguous",
                            "detail": (
                                f"Harness returned unexpected status {_steer_resp.status_code} "
                                "during steering."
                            ),
                        },
                    )

                if conversation_id in _active_turns:
                    if live_only:
                        return JSONResponse(status_code=409, content={"error": "busy"})
                    if _is_stale_for_cancel(conversation_id, message_body):
                        return _stale_cancel_response()
                    _record_input_stamp(conversation_id, message_body)
                    _native = _is_native_harness(conversation_id)
                    _awaiting_approval = pending_approvals.has_pending(conversation_id)
                    _active_harness = _session_harness_name(conversation_id)
                    _acp_runner_notice = bool(
                        is_acp_harness(_active_harness)
                        and message_body.get("runtime_notice") is True
                    )
                    _can_forward = (
                        _delivery_mode != "queue"
                        and not _native
                        and not _awaiting_approval
                        and not _acp_runner_notice
                        and message_body.get("workflow_run_id") is None
                        and conversation_id in _live_response_id
                    )
                    if _can_forward:
                        message_body["injection_id"] = f"inj_{uuid.uuid4().hex[:16]}"
                    _logger.info(
                        "post_session_events: buffering message for active turn conv=%s "
                        "native=%s awaiting_approval=%s delivery_mode=%s",
                        conversation_id,
                        _native,
                        _awaiting_approval,
                        _delivery_mode,
                        extra={"session_id": conversation_id},
                    )
                    _session_message_buffers.setdefault(
                        conversation_id,
                        [],
                    ).append(message_body)
                    if _can_forward and process_manager is not None:
                        try:
                            _hc = await process_manager.get_client(conversation_id, "any")
                            if _is_stale_for_cancel(conversation_id, message_body):
                                return _stale_cancel_response()
                            with _track_commit_in_flight(conversation_id):
                                _injection_resp = await _hc.post(
                                    f"/v1/sessions/{conversation_id}/events",
                                    json=message_body,
                                    timeout=5.0,
                                )
                            if _injection_resp.status_code >= 400:
                                _logger.warning(
                                    "post_session_events: mid-turn injection forward rejected "
                                    "conv=%s status=%s body=%s",
                                    conversation_id,
                                    _injection_resp.status_code,
                                    _response_body_preview(_injection_resp),
                                    extra={"session_id": conversation_id},
                                )
                            else:
                                _logger.debug(
                                    "post_session_events: mid-turn injection forward accepted "
                                    "conv=%s status=%s",
                                    conversation_id,
                                    _injection_resp.status_code,
                                    extra={"session_id": conversation_id},
                                )
                        except (TimeoutError, httpx.HTTPError, RuntimeError):
                            _logger.debug(
                                "mid-turn injection forward failed for %s; "
                                "LLM will see message on next turn",
                                conversation_id,
                                exc_info=True,
                                extra={"session_id": conversation_id},
                            )
                    if _delivery_mode == "queue":
                        return JSONResponse(
                            status_code=202,
                            content={
                                "status": "queued",
                                "delivery_outcome": "queued",
                                "detail": "Message queued for the next turn.",
                            },
                        )
                    return JSONResponse(
                        status_code=202,
                        content={
                            "status": "buffered",
                            **({"delivery_outcome": "queued"} if not _can_forward else {}),
                            "detail": ("Message buffered; active turn will process it."),
                        },
                    )

                if await _codex_pane_status_is_stale(conversation_id):
                    _logger.info(
                        "post_session_events: Codex runs no turn; clearing stale in-flight "
                        "status conv=%s",
                        conversation_id,
                        extra={"session_id": conversation_id},
                    )
                    _record_native_pane_status(conversation_id, "idle")
                    if _session_message_buffers.get(conversation_id):
                        # Input queued behind the ended turn runs first; this message joins it.
                        _drain_task = asyncio.create_task(
                            _check_and_start_next_turn(conversation_id)
                        )
                        _drain_task.add_done_callback(_background_tasks.discard)
                        _background_tasks.add(_drain_task)

                if (
                    _delivery_mode == "queue"
                    and _is_native_harness(conversation_id)
                    and _native_pane_status.get(conversation_id) in _IN_FLIGHT_SESSION_STATUSES
                ):
                    _session_message_buffers.setdefault(conversation_id, []).append(message_body)
                    return JSONResponse(
                        status_code=202,
                        content={
                            "status": "queued",
                            "delivery_outcome": "queued",
                            "detail": "Message queued for the next turn.",
                        },
                    )

                if (
                    not stream
                    and _session_harness_name(conversation_id) == "antigravity-native"
                    and _agy_observed_running(conversation_id)
                ):
                    if live_only:
                        return JSONResponse(status_code=409, content={"error": "busy"})
                    if conversation_id not in _session_histories:
                        _session_histories[conversation_id] = await _load_history_as_input(
                            conversation_id, drop_item_id=message_body.get("persisted_item_id")
                        )
                    _session_message_buffers.setdefault(conversation_id, []).append(message_body)
                    _start_claude_prompt_waiter(conversation_id)
                    return JSONResponse(
                        status_code=202,
                        content={
                            "status": "buffered",
                            "delivery_outcome": "queued",
                            "detail": "Antigravity is still working.",
                        },
                    )

                if _session_harness_name(conversation_id) == "claude-native":
                    pending_bridge_dir = None
                    has_queued_messages = bool(_session_message_buffers.get(conversation_id))
                    if not has_queued_messages:
                        pending_bridge_dir = await _pending_claude_prompt_bridge_dir(
                            conversation_id, message_body
                        )
                    if has_queued_messages or pending_bridge_dir is not None:
                        if live_only:
                            return JSONResponse(status_code=409, content={"error": "busy"})
                        loaded_claude_history: list[_JsonObject] | None = None
                        if conversation_id not in _session_histories:
                            loaded_claude_history = await _load_history_as_input(
                                conversation_id,
                                drop_item_id=message_body.get("persisted_item_id"),
                            )
                        if _is_stale_for_cancel(conversation_id, message_body):
                            return _stale_cancel_response()
                        _record_input_stamp(conversation_id, message_body)
                        if loaded_claude_history is not None:
                            _session_histories[conversation_id] = loaded_claude_history
                        _session_message_buffers.setdefault(conversation_id, []).append(
                            message_body
                        )
                        _start_claude_prompt_waiter(conversation_id, pending_bridge_dir)
                        _logger.info(
                            "post_session_events: buffering message for pending Claude prompt "
                            "conv=%s",
                            conversation_id,
                            extra={"session_id": conversation_id},
                        )
                        return JSONResponse(
                            status_code=202,
                            content={
                                "status": "buffered",
                                "delivery_outcome": "queued",
                                "detail": (
                                    "Message buffered until the Databricks sign-in completes."
                                    if _message_held_for_sign_in(conversation_id)
                                    else "Message buffered until the Claude terminal is available."
                                ),
                            },
                        )

                if _peer_delivery is None and (
                    queued := _session_message_buffers.get(conversation_id)
                ):
                    if live_only:
                        return JSONResponse(status_code=409, content={"error": "busy"})
                    if _is_stale_for_cancel(conversation_id, message_body):
                        return _stale_cancel_response()
                    _record_input_stamp(conversation_id, message_body)
                    # This POST can hold the ingest slot while a finished turn's
                    # drain waits for it. Leave the queue head to that drain, or
                    # schedule recovery when the buffer is orphaned on an idle pane.
                    queued.append(message_body)
                    _maybe_drain_queued_native_turn(conversation_id)
                    return JSONResponse(
                        status_code=202,
                        content={
                            "status": "buffered",
                            "delivery_outcome": "queued",
                            "detail": "Message buffered behind queued input.",
                        },
                    )

                # Joint-agent routing: a message naming non-lead members becomes
                # this turn's obligations, and the lead's input gains the note
                # telling it to dispatch each with sys_session_send. Ordinary
                # sessions get ``None`` and are untouched. This is the direct
                # start; a drained turn routes the same way in
                # ``_check_and_start_next_turn``.
                _member_note = _route_member_inputs(conversation_id, [message_body])
                if _member_note and isinstance(message_body.get("content"), list):
                    message_body["content"] = [
                        {"type": "input_text", "text": _member_note},
                        *message_body["content"],
                    ]

                new_item = _history_message_from_body(message_body)
                if _peer_delivery is not None:
                    new_item["peer_message_id"] = _peer_delivery.peer_id
                if conversation_id in _session_histories:
                    await _restore_pending_session_attachments(conversation_id)
                    history = _session_histories[conversation_id]
                else:
                    _attachment_restore_pending.discard(conversation_id)
                    persisted_item_id = message_body.get("persisted_item_id")
                    loaded = await _load_history_as_input(
                        conversation_id,
                        drop_item_id=persisted_item_id,
                    )
                    if _session_delete_epochs.get(conversation_id, 0) != _post_delete_epoch:
                        return JSONResponse(status_code=404, content={"error": "session_deleted"})
                    # The history load can outlive a replay turn that records
                    # this item; re-check before installing history and starting.
                    _replayed_forward = (
                        _forward_of_replayed_item(conversation_id, message_body)
                        if _peer_delivery is None
                        else None
                    )
                    if _replayed_forward is not None:
                        return _replayed_forward
                    history = loaded

                async with _cli_runtime_lock(conversation_id).shared():
                    if live_only:
                        warm = warm_runtime_state(
                            _cli_runtime_lifecycle,
                            process_manager,
                            conversation_id,
                            busy=_check_handback_busy(conversation_id),
                            expected_runtime_token=live_runtime_token,
                        )
                        if warm.status != "ready" or warm.client is not live_client:
                            return JSONResponse(
                                status_code=409,
                                content={"error": "cold" if warm.status == "cold" else "busy"},
                            )
                    # Reserve the turn before releasing the lock that permission switches own.
                    if refusal := await _permission_turn_refusal(conversation_id):
                        return refusal
                    if _is_stale_for_cancel(conversation_id, message_body):
                        if _peer_delivery is not None:
                            _track_sdk_peer(conversation_id, _peer_delivery)
                            _settle_sdk_peer(
                                conversation_id,
                                SDKPeerOutcome.for_input(
                                    _peer_delivery, "refused", "subtree_cancelled"
                                ),
                            )
                        return _stale_cancel_response()
                    if _peer_delivery is not None and conversation_id in _active_turns:
                        _track_sdk_peer(conversation_id, _peer_delivery)
                        _settle_sdk_peer(
                            conversation_id,
                            SDKPeerOutcome.for_input(
                                _peer_delivery, "refused", "runner_peer_start_raced"
                            ),
                        )
                        return JSONResponse(status_code=202, content={"status": "refused"})
                    _turn_stamp[conversation_id] = _record_input_stamp(
                        conversation_id, message_body
                    )
                    history.append(new_item)
                    _session_histories[conversation_id] = history
                    _begin_turn_slot(conversation_id, message_body, history_entries=[new_item])
                if _peer_delivery is not None:
                    _track_sdk_peer(conversation_id, _peer_delivery)
                    if _session_harness_name(conversation_id) == "pi":
                        _pi_peer_turns[conversation_id] = _peer_delivery.metadata()
                _logger.info(
                    "post_session_events: starting background turn conv=%s",
                    conversation_id,
                    extra={"session_id": conversation_id},
                )

                _publish_turn_status(conversation_id, "running")

                if stream:
                    expected_turn_token = _cli_runtime_lifecycle.turn_token(conversation_id)
                    stream_epoch = _turn_bind_epoch.get(conversation_id)
                    # Shared for the same reason as the background turn above.
                    try:
                        async with _cli_runtime_lock(conversation_id).shared():
                            stale_cancel = _is_stale_for_cancel(conversation_id, message_body)
                            start_error = _cli_runtime_lifecycle.turn_start_error(
                                conversation_id, expected_turn_token
                            )
                            if stale_cancel or start_error is not None:
                                if (
                                    stale_cancel
                                    or _cli_runtime_lifecycle.turn_superseded_by_cancel(
                                        conversation_id, expected_turn_token
                                    )
                                ):
                                    _on_proxy_stream_end(
                                        conversation_id, cancelled=True, admission_refused=True
                                    )
                                    return _stale_cancel_response()
                                _on_proxy_stream_end(
                                    conversation_id, error={"message": start_error}
                                )
                                return JSONResponse(
                                    status_code=409,
                                    content={
                                        "error": "stale_generation",
                                        "detail": start_error,
                                    },
                                )
                            _cli_runtime_lifecycle.mark_starting(conversation_id)
                            _cli_runtime_lifecycle.mark_live(conversation_id)
                            response = await _stream_message_to_harness(
                                message_body,
                                conversation_id,
                                workflow_run_id=message_body.get("workflow_run_id"),
                            )
                    except BaseException:
                        if (
                            conversation_id in _active_turns
                            and _turn_bind_epoch.get(conversation_id) == stream_epoch
                        ):
                            _on_proxy_stream_end(conversation_id)
                        raise
                    if not isinstance(response, StreamingResponse):
                        _on_proxy_stream_end(
                            conversation_id,
                            error=_harness_error_response_error(response),
                        )
                    return response

                if _session_delete_epochs.get(conversation_id, 0) != _post_delete_epoch:
                    return JSONResponse(status_code=404, content={"error": "session_deleted"})
                if _session_harness_name(conversation_id) == "pi-native":
                    _awaiting_native_turn_idle.add(conversation_id)
                live_guard: asyncio.Future[str] | None = None
                if live_only:
                    live_guard = asyncio.get_running_loop().create_future()
                _turn_task = asyncio.create_task(
                    _run_turn_bg(
                        message_body,
                        conversation_id,
                        _cli_runtime_lifecycle.turn_token(conversation_id),
                        live_client=live_client,
                        live_runtime_token=live_runtime_token,
                        live_guard=live_guard,
                    ),
                    name=f"turn-{conversation_id}",
                )
                _active_turns[conversation_id] = _turn_task
                _turn_task.add_done_callback(
                    _background_tasks.discard,
                )
                _background_tasks.add(_turn_task)
                if live_guard is not None:
                    try:
                        live_outcome = await asyncio.wait_for(
                            asyncio.shield(live_guard), timeout=12.0
                        )
                    except TimeoutError:
                        live_outcome = "unconfirmed"
                    if live_outcome == "cold":
                        return JSONResponse(
                            status_code=409,
                            content={"error": "cold", "reason": "runtime_changed"},
                        )
                    if live_outcome == "refused":
                        return JSONResponse(status_code=422, content={"error": "warm_refused"})
                    if live_outcome == "unconfirmed":
                        return JSONResponse(
                            status_code=202, content={"delivery_outcome": "unconfirmed"}
                        )

                return JSONResponse(
                    status_code=202,
                    content={
                        "status": "accepted",
                        "detail": "Turn started.",
                        "delivery_outcome": "started",
                    },
                )
            finally:
                async with _cond:
                    if _ingest_cond.get(conversation_id) is _cond:
                        _ingest_now_serving[conversation_id] = _seq + 1
                        _cond.notify_all()

        if body_type == "interrupt":
            control_response = await _interrupt_session_turn(
                conversation_id,
                expected_turn_id=(
                    body.get("expected_turn_id")
                    if isinstance(body, dict) and isinstance(body.get("expected_turn_id"), str)
                    else None
                ),
                expected_input_id=(
                    body.get("expected_input_id")
                    if isinstance(body, dict) and isinstance(body.get("expected_input_id"), str)
                    else None
                ),
                expected_response_id=(
                    body.get("expected_response_id")
                    if isinstance(body, dict) and isinstance(body.get("expected_response_id"), str)
                    else None
                ),
                expected_wake_id=(
                    body.get("expected_wake_id")
                    if isinstance(body, dict) and isinstance(body.get("expected_wake_id"), str)
                    else None
                ),
            )
            await _settle_control_input(body, control_response)
            return control_response

        if body_type == "external_session_status":
            data = body.get("data") if isinstance(body, dict) else None
            status = data.get("status") if isinstance(data, dict) else None
            superseded_response = (
                isinstance(data, dict) and data.get("superseded_response") is True
            )
            if status == "running" and isinstance(data, dict):
                _turn_identities[conversation_id] = TurnIdentity.from_data(data).model_dump()
                if conversation_id not in _active_turns:
                    _turn_stamp[conversation_id] = _known_cancel_generation.get(conversation_id, 0)
            forwarded_output = data.get("output") if isinstance(data, dict) else None
            output = forwarded_output if isinstance(forwarded_output, str) else None
            peer_turn = data.get("peer_turn") if isinstance(data, dict) else None
            sdk_peer_turn = isinstance(data, dict) and data.get("sdk_peer_turn") is True
            turn_completed = data.get("turn_completed") if isinstance(data, dict) else None
            # Native peer turns are copies only without a parent-owned open entry.
            # An SDK peer turn started idle; an open entry now belongs to a later dispatch.
            _peer_entry = get_subagent_work(conversation_id)
            peer_copy = (
                isinstance(peer_turn, dict)
                and status in ("idle", "completed", "failed", "stopped", "killed")
                and (
                    sdk_peer_turn
                    or _peer_entry is None
                    or _peer_entry.status in _SUBAGENT_TERMINAL_STATUSES
                    or _peer_entry.recovered
                )
            )
            delivery_ack: _SubagentDeliveryAck | None = None
            recovered_entry: _SubagentWorkEntry | None = None
            result_key: str | None = None
            terminal_status = None
            raw_outcome = data.get("turn_outcome") if isinstance(data, dict) else None
            identity_status = (
                raw_outcome
                if raw_outcome in _SUBAGENT_TERMINAL_STATUSES
                else (status if status in _SUBAGENT_TERMINAL_STATUSES else "completed")
            )
            external_terminal = TerminalEnvelope.from_data(
                conversation_id,
                parent_id=None,
                status=str(identity_status),
                data=data if isinstance(data, dict) else None,
            )

            def _maybe_drain_on_external_status() -> None:
                if status in ("idle", "completed", "failed"):
                    _maybe_drain_queued_native_turn(conversation_id)

            _entry_delete_epoch = _session_delete_epochs.get(conversation_id, 0)
            _settling_external_status = status in (
                "idle",
                "completed",
                "failed",
                "stopped",
                "killed",
            )
            _drain_after_settlement = False
            if _settling_external_status:
                _external_status_settling_counts[conversation_id] = (
                    _external_status_settling_counts.get(conversation_id, 0) + 1
                )
            try:
                if status in ("idle", "failed"):
                    recovered_entry = get_subagent_work(conversation_id)
                    turn_outcome = data.get("turn_outcome") if isinstance(data, dict) else None
                    if turn_outcome in ("completed", "cancelled", "failed"):
                        terminal_status = turn_outcome
                        if not peer_copy:
                            recovered_entry = await _ensure_subagent_work_entry(
                                conversation_id, terminal=external_terminal
                            )
                            if (
                                _session_delete_epochs.get(conversation_id, 0)
                                != _entry_delete_epoch
                            ):
                                return Response(status_code=204)
                            if turn_outcome == "cancelled" and recovered_entry is not None:
                                recovered_entry.cancellation_confirmed = True
                    elif (
                        not peer_copy
                        and status == "idle"
                        and recovered_entry is not None
                        and recovered_entry.status == "cancelled"
                        and recovered_entry.cancellation_confirmed
                    ):
                        # A bare idle retry cannot overwrite a confirmed abort
                        # while its parent inbox is still unavailable.
                        terminal_status = "cancelled"
                        output = recovered_entry.output
                if (
                    isinstance(data, dict)
                    and not superseded_response
                    and status
                    in (
                        "running",
                        "waiting",
                        "idle",
                        "completed",
                        "failed",
                        "stopped",
                        "killed",
                    )
                ):
                    raw_count = data.get("background_task_count")
                    bg_count = (
                        raw_count
                        if isinstance(raw_count, int)
                        and not isinstance(raw_count, bool)
                        and raw_count >= 0
                        else None
                    )
                    raw_tasks = data.get("background_tasks")
                    bg_tasks: list[dict[str, object]] | None = (
                        [
                            {
                                key: value
                                for key, value in task.items()
                                if key in {"id", "type", "status", "command", "description"}
                                and isinstance(value, str)
                            }
                            for task in raw_tasks[:100]
                            if isinstance(task, dict)
                        ]
                        if isinstance(raw_tasks, list)
                        else None
                    )
                    resource_registry.note_external_session_status(
                        conversation_id,
                        status,
                        background_task_count=bg_count,
                        background_tasks=bg_tasks,
                    )
                if not superseded_response and status in ("idle", "failed"):
                    pr_reports.notify(conversation_id)

                if not superseded_response and status == "completed":
                    _record_native_pane_status(conversation_id, "idle")
                if not superseded_response and status in ("running", "waiting", "idle", "failed"):
                    # Forwarders report these edges straight to the server, so record
                    # them here too: GET/rebind serve them without emitting a second
                    # completion edge, and the idle watchdog reads them for native turns.
                    _record_native_pane_status(conversation_id, status)
                    if status in ("running", "waiting"):
                        if (
                            conversation_id in _active_turns
                            and _session_harness_name(conversation_id) == "antigravity-native"
                        ):
                            _agy_running_during_input.add(conversation_id)
                        note_subagent_child_start_reported(
                            conversation_id,
                            response_id=data.get("response_id")
                            if isinstance(data, dict) and isinstance(data.get("response_id"), str)
                            else None,
                        )
                    elif status in ("idle", "failed"):
                        note_subagent_child_turn_settled(
                            conversation_id,
                            response_id=data.get("response_id")
                            if isinstance(data, dict) and isinstance(data.get("response_id"), str)
                            else None,
                        )
                    child_status = (
                        "idle" if terminal_status == "completed" else terminal_status or status
                    )
                    _fan_out_child_delta_to_parent(
                        conversation_id,
                        {"type": "session.status", "status": child_status},
                        latest_assistant_text=output,
                        allow_history_preview_fallback=False,
                    )
                    if status == "idle":
                        # A native lead's turn end is the forwarder's idle edge, the
                        # counterpart of _on_proxy_stream_end for non-native leads.
                        _handle_member_turn_end(conversation_id)
                        _schedule_pending_rotation(conversation_id)
                if isinstance(data, dict) and data.get("cross_host") is True:
                    # A cross-host child's terminal edge is delivered through the
                    # PARENT's runner; this runner gets it as a mirror only, for
                    # the pane / exit bookkeeping above. Attempting local delivery
                    # would register work whose parent inbox never exists here.
                    _drain_after_settlement = True
                    return Response(status_code=204)
                if status in ("idle", "completed", "failed", "stopped", "killed"):
                    if await _is_mirrored_claude_agent_tool_child(conversation_id):
                        # Claude Code hands a mirrored Agent-tool sub-agent's result
                        # back to its parent itself (the forwarder derives this edge
                        # from that hand-back), so an inbox entry and a wake notice
                        # would deliver it twice.
                        _drain_after_settlement = True
                        return Response(status_code=204)
                    if superseded_response:
                        response_id = data.get("response_id") if isinstance(data, dict) else None
                        if isinstance(response_id, str) and response_id:
                            result_key = await _result_key(
                                server_client,
                                conversation_id,
                                output=output,
                                response_id=response_id,
                            )
                    else:
                        result_key = await _result_key(
                            server_client, conversation_id, output=output
                        )
                    if peer_copy:
                        # A peer turn is a silent copy on the parent's runner: no
                        # inbox item, no wake, no work entry and no member settle.
                        # The interrupt resolution below never runs for it: a pending
                        # interrupt belongs to the parent's dispatch, not the peer
                        # turn.
                        if (
                            status == "idle"
                            and terminal_status is None
                            and turn_completed is not True
                            and _native_turn_outcome_is_forwarder_confirmed(conversation_id)
                        ):
                            # A bare idle the forwarder would later confirm proves
                            # nothing; leave it for the confirmed completion edge.
                            _drain_after_settlement = True
                            return Response(status_code=204)
                        if isinstance(terminal_status, str):
                            copy_status = terminal_status
                        elif status == "idle":
                            copy_status = "completed"
                        else:
                            copy_status = str(status)
                        _record_peer_turn_copy(
                            conversation_id,
                            peer_turn,
                            status=copy_status,
                            result_key=result_key,
                            output=output,
                        )
                        _drain_after_settlement = True
                        return Response(status_code=204)
                    current_entry = get_subagent_work(conversation_id)
                    undispatched = (
                        current_entry is None
                        or current_entry.status in _SUBAGENT_TERMINAL_STATUSES
                    )
                    if (
                        result_key is not None
                        and undispatched
                        and not await _collab_enabled_live(server_client, conversation_id)
                    ):
                        # The master switch is off: a result of a turn this
                        # runner did not dispatch is acknowledged without
                        # recovery or wake, the pre-existing duplicate handling.
                        _drain_after_settlement = True
                        return Response(status_code=204)
                    recovered_entry = await _ensure_subagent_work_entry(
                        conversation_id, result_key=result_key, terminal=external_terminal
                    )
                    if _session_delete_epochs.get(conversation_id, 0) != _entry_delete_epoch:
                        return Response(status_code=204)
                    if isinstance(data, dict) and data.get("parent_turn_consumed") is True:
                        _consumed_entry = recovered_entry or get_subagent_work(conversation_id)
                        if _consumed_entry is not None and _consumed_entry.registered_by is None:
                            _consumed_entry.parent_turn_consumed = True
                            _parent_id = _consumed_entry.parent_session_id
                            _parent_inbox = _session_inboxes.get(_parent_id)
                            if _parent_inbox is not None and not _parent_inbox.empty():
                                _kept_items: list[_JsonObject] = []
                                while not _parent_inbox.empty():
                                    _item = _parent_inbox.get_nowait()
                                    if _item.get("task_id") != conversation_id:
                                        _kept_items.append(_item)
                                for _item in _kept_items:
                                    _parent_inbox.put_nowait(_item)
                            if (
                                latest_wake_eligible_subagent_work(
                                    list_subagent_work(_parent_id),
                                    _session_harness_name(_parent_id),
                                )
                                is None
                            ):
                                _stranded_wake_parents.discard(_parent_id)
                interrupt_pending = False
                interrupt_work_id: str | None = None
                if status == "idle" and terminal_status is None and turn_completed is not True:
                    # An unconfirmed idle following an interrupt settles the
                    # dispatch: the turn stopped early, so report ``cancelled``
                    # with whatever output the edge carried instead of guessing
                    # ``completed`` — or discarding a genuine result. Resolve the
                    # pending interrupt only when it belongs to the dispatch now
                    # registered: a stale record (its dispatch exited, or a new send
                    # reused this child) must not capture this idle — for a legacy
                    # harness that idle is the NEW dispatch's completion.
                    _current_entry = get_subagent_work(conversation_id)
                    interrupt_pending, interrupt_work_id = (
                        _native_interrupt_runner.resolve_pending_interrupt(
                            conversation_id,
                            _current_entry.work_id if _current_entry is not None else None,
                        )
                    )
                ambiguous_idle = (
                    status == "idle"
                    and terminal_status is None
                    and turn_completed is not True
                    and not interrupt_pending
                    and _native_turn_outcome_is_forwarder_confirmed(conversation_id)
                )
                if terminal_status is not None:
                    if not superseded_response:
                        _native_interrupt_runner.clear_pending_interrupt(conversation_id)
                    if terminal_status == "cancelled":
                        output = output or "[System: sub-agent interrupted]"
                    elif terminal_status == "failed":
                        output = (
                            _sanitize_router_refusal_text(output)
                            if isinstance(output, str) and output.strip()
                            else "Error: native sub-agent turn failed"
                        )
                    delivery_ack = _mark_subagent_terminal_and_wake(
                        conversation_id,
                        status=terminal_status,
                        output=output if output is not None else "",
                        result_key=result_key,
                        reported_by_server=True,
                        terminal_data=data if isinstance(data, dict) else None,
                        confirmed_completion=terminal_status == "completed",
                        confirmed_cancellation=terminal_status == "cancelled",
                    )
                elif ambiguous_idle:
                    # This harness's forwarder marks genuine turn completions
                    # (``turn_completed``), so a bare quiescence idle proves
                    # nothing about the turn's outcome: record the pane status
                    # above but settle no outcome. Mapping it to ``completed``
                    # reported aborted turns as successes.
                    entry = get_subagent_work(conversation_id)
                    if entry is None or entry.status not in _SUBAGENT_TERMINAL_STATUSES:
                        _drain_after_settlement = True
                        return Response(status_code=204)
                    # An already-settled outcome may still await parent delivery
                    # (the forwarder's 503-retry contract): retry the recorded
                    # result as-is. Re-reporting it as a fresh terminal edge would
                    # let a provisional launch-timeout ``failed`` pass for the
                    # child's own report and spend its flag.
                    delivery_ack = _deliver_subagent_completion(entry, result_key)
                    if delivery_ack.delivered_now:
                        _wake_for_delivered_result(entry)
                    if delivery_ack.delivered:
                        _settle_member_obligation_for_child(entry)
                elif status in ("stopped", "killed"):
                    _native_interrupt_runner.clear_pending_interrupt(conversation_id)
                    delivery_ack = _mark_subagent_terminal_and_wake(
                        conversation_id,
                        status=status,
                        output=output
                        or f"Sub-agent {status} before producing a reliable final result.",
                        result_key=result_key,
                        reported_by_server=True,
                        terminal_data=data if isinstance(data, dict) else None,
                    )
                else:
                    if status in ("idle", "failed"):
                        recovered_entry = await _ensure_subagent_work_entry(
                            conversation_id, result_key=result_key, terminal=external_terminal
                        )
                        if isinstance(data, dict) and data.get("parent_turn_consumed") is True:
                            _consumed_entry = recovered_entry or get_subagent_work(conversation_id)
                            if (
                                _consumed_entry is not None
                                and _consumed_entry.registered_by is None
                            ):
                                _consumed_entry.parent_turn_consumed = True
                    if status == "idle" and interrupt_pending:
                        # Interrupt with no confirming edge, resolved to the CURRENT
                        # dispatch (``resolve_pending_interrupt`` only reports pending
                        # when the recorded ``work_id`` matches). Bound to that
                        # dispatch so it cannot cancel a newer send.
                        delivery_ack = _mark_subagent_terminal_and_wake(
                            conversation_id,
                            status="cancelled",
                            output=output,
                            result_key=result_key,
                            reported_by_server=True,
                            terminal_data=data if isinstance(data, dict) else None,
                            only_if_work_id=interrupt_work_id,
                        )
                    elif status in ("idle", "completed"):
                        if not superseded_response:
                            _native_interrupt_runner.clear_pending_interrupt(conversation_id)
                        # Only a confirmed turn-end (``turn_completed``) may correct an
                        # optimistic grace-timer cancellation; a legacy harness's bare
                        # idle is unconfirmed and must not overturn it.
                        delivery_ack = _mark_subagent_terminal_and_wake(
                            conversation_id,
                            status="completed",
                            output=output if output is not None else "",
                            result_key=result_key,
                            reported_by_server=True,
                            terminal_data=data if isinstance(data, dict) else None,
                            confirmed_completion=turn_completed is True,
                        )
                    elif status == "failed":
                        _native_interrupt_runner.clear_pending_interrupt(conversation_id)
                        delivery_ack = _mark_subagent_terminal_and_wake(
                            conversation_id,
                            status="failed",
                            output=(
                                _sanitize_router_refusal_text(output)
                                if isinstance(output, str) and output.strip()
                                else "Error: native sub-agent turn failed"
                            ),
                            result_key=result_key,
                            reported_by_server=True,
                            terminal_data=data if isinstance(data, dict) else None,
                        )
                if delivery_ack is not None:
                    settled = delivery_ack.entry
                    if (
                        delivery_ack.delivered
                        and turn_completed is True
                        and output == ""
                        and settled is not None
                        and settled.output == ""
                        and settled.terminal is not None
                        and settled.terminal.identity_key == external_terminal.identity_key
                    ):
                        stamp = _stamp_subagent_result_item_soon(
                            conversation_id, settled.work_id, "completed", None
                        )
                        if stamp is not None and not await asyncio.shield(stamp):
                            return JSONResponse(
                                status_code=503,
                                content={
                                    "error": "subagent_delivery_not_confirmed",
                                    "reason": "result_not_persisted",
                                },
                            )
                    if delivery_ack.reason == "held":
                        return JSONResponse(
                            status_code=200,
                            content={
                                "disposition": "held",
                                "chain_id": delivery_ack.chain_id,
                            },
                        )
                    if (
                        delivery_ack.entry is not None
                        and delivery_ack.reason == _SUBAGENT_DELIVERY_MISSING_PARENT_INBOX
                        and await _parent_is_nested_subagent(delivery_ack.entry)
                    ):
                        # Acknowledge instead of asking the forwarder to poll. The
                        # entry stays terminal and undelivered; it is handed over
                        # only if this runner ever creates the parent's inbox.
                        _drain_after_settlement = True
                        return Response(status_code=204)
                    is_known = (
                        conversation_id in _session_sub_agent_names or recovered_entry is not None
                    )
                    not_confirmed = _subagent_delivery_not_confirmed_response(
                        delivery_ack,
                        is_runner_known_subagent=is_known,
                    )
                    if not_confirmed is not None:
                        return not_confirmed
                _drain_after_settlement = True
                return Response(status_code=204)
            finally:
                if _session_delete_epochs.get(conversation_id, 0) == _entry_delete_epoch:
                    if _settling_external_status:
                        _remaining = _external_status_settling_counts.get(conversation_id, 0) - 1
                        if _remaining > 0:
                            _external_status_settling_counts[conversation_id] = _remaining
                        else:
                            _external_status_settling_counts.pop(conversation_id, None)
                    if _drain_after_settlement:
                        if not superseded_response and status in ("idle", "completed", "failed"):
                            _awaiting_native_turn_idle.discard(conversation_id)
                        # Drain buffered messages only AFTER the preceding turn's
                        # result settlement and parent wake complete.
                        _maybe_drain_on_external_status()

        if body_type == "stop_session":
            _recovery_blocked_sessions.add(conversation_id)
            resource_registry.note_terminal_control_request(conversation_id, "stop_session")
            _cancel_claude_prompt_waiter(conversation_id)
            _harness = _session_harness_name(conversation_id)
            # Killing Claude's pane fails a turn still waiting to deliver into it;
            # mark that turn interrupted first so it ends cancelled, not failed.
            _cancels_turn = _harness == "claude-native" and isinstance(
                _active_turns.get(conversation_id), asyncio.Task
            )
            if _cancels_turn:
                _interrupted_sessions.add(conversation_id)
            _stop_resp = await _native_interrupt_runner.stop(_harness, conversation_id)
            if _stop_resp is not None:
                await _settle_control_input(body, _stop_resp)
                if _cancels_turn:
                    if _stop_resp.status_code == 204:
                        await _cancel_inprocess_turn(conversation_id)
                    else:
                        _interrupted_sessions.discard(conversation_id)
                return _stop_resp
            if not await _cancel_inprocess_turn(
                conversation_id, settle_grace_s=_INTERRUPTED_TURN_SETTLE_GRACE_S
            ):
                await _settle_codex_native_stop(conversation_id, turn_ended=False)
                _settle_stop_without_turn(conversation_id)
            else:
                await _settle_codex_native_stop(conversation_id)
            control_response = Response(status_code=204)
            await _settle_control_input(body, control_response)
            return control_response

        if body_type == "subtree_cancel":
            raw_gen = body.get("generation") if isinstance(body, dict) else None
            parsed_gen = _parse_cancel_generation(raw_gen)
            if parsed_gen is None:
                return JSONResponse(
                    status_code=400,
                    content={
                        "error": "invalid_request",
                        "detail": "subtree_cancel requires a non-negative integer generation.",
                    },
                )
            mode = body.get("mode", "interrupt") if isinstance(body, dict) else "interrupt"
            if mode not in ("stop", "interrupt"):
                return JSONResponse(
                    status_code=400,
                    content={
                        "error": "invalid_request",
                        "detail": "subtree_cancel mode must be 'stop' or 'interrupt'.",
                    },
                )
            cancel_lock = _cancel_control_locks.setdefault(conversation_id, asyncio.Lock())
            async with cancel_lock:
                # Step 0: normalise generation and short-circuit if already confirmed & idle.
                g = max(parsed_gen, _known_cancel_generation.get(conversation_id, 0))
                active_turn_obj = _active_turns.get(conversation_id)
                has_live_turn_task = conversation_id in _active_turns and not (
                    isinstance(active_turn_obj, asyncio.Task) and active_turn_obj.done()
                )
                turn_active = (
                    has_live_turn_task
                    or (
                        process_manager is not None
                        and process_manager.has_active_turn(conversation_id)
                    )
                    or _native_pane_status.get(conversation_id) in ("running", "waiting")
                    or resource_registry.session_turn_is_active(conversation_id)
                )
                if (
                    _cancel_confirmed.get(conversation_id, 0) >= g
                    and not turn_active
                    and conversation_id not in _cancel_hold
                ):
                    return JSONResponse(
                        status_code=200,
                        content={
                            "confirmed": True,
                            "confirmed_generation": _cancel_confirmed[conversation_id],
                            "discarded": [],
                        },
                    )
                # Step 1: publish generation synchronously (bumps turn_generation only).
                _observe_cancel_generation(conversation_id, g)
                _cli_runtime_lifecycle.observe_cancel_generation(conversation_id, g)
                _recovery_blocked_sessions.add(conversation_id)
                # Step 2: move queued buffer into the merged hold synchronously.
                _merge_cancel_hold(conversation_id, g)
                # Step 3: cancel setup-phase turn first, then quiesce non-cancellable deliveries.
                setup_task = _setup_phase_turns.get(conversation_id)
                if isinstance(setup_task, asyncio.Task) and not setup_task.done():
                    _interrupted_sessions.add(conversation_id)
                    setup_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await setup_task
                    if _active_turns.get(conversation_id) is setup_task:
                        _on_proxy_stream_end(
                            conversation_id, cancelled=True, admission_refused=True
                        )
                quiesced = await _wait_commits_quiesce(
                    conversation_id,
                    timeout_s=float(getattr(app.state, "subtree_cancel_quiesce_timeout_s", 10.0)),
                )
                if not quiesced:
                    return JSONResponse(
                        status_code=503,
                        content={
                            "error": "quiesce_timeout",
                            "detail": "In-flight native delivery did not quiesce before timeout.",
                        },
                    )
                # Step 4: dispose this session's own pending work older than g.
                _dispose_session_pending_work(conversation_id, g)
                # Step 5: stop natively (holding only cancel_control_lock).
                _harness = _session_harness_name(conversation_id)
                resource_registry.note_terminal_control_request(
                    conversation_id, "stop_session" if mode == "stop" else "interrupt"
                )
                active_after_quiesce = _active_turns.get(conversation_id)
                turn_was_active = (
                    (
                        conversation_id in _active_turns
                        and not (
                            isinstance(active_after_quiesce, asyncio.Task)
                            and active_after_quiesce.done()
                        )
                    )
                    or (
                        process_manager is not None
                        and process_manager.has_active_turn(conversation_id)
                    )
                    or _native_pane_status.get(conversation_id) in ("running", "waiting")
                    or resource_registry.session_turn_is_active(conversation_id)
                )
                if mode == "stop":
                    _cancels_turn = _harness == "claude-native" and isinstance(
                        _active_turns.get(conversation_id), asyncio.Task
                    )
                    if _cancels_turn:
                        _interrupted_sessions.add(conversation_id)
                    _stop_resp = await _native_interrupt_runner.stop(
                        _harness,
                        conversation_id,
                        reject_placeholder_if_active=turn_was_active,
                    )
                    if _stop_resp is not None:
                        if _stop_resp.status_code >= 400:
                            if _cancels_turn:
                                _interrupted_sessions.discard(conversation_id)
                            return _stop_resp
                        if _cancels_turn:
                            await _cancel_inprocess_turn(conversation_id)
                    else:
                        await _settle_codex_native_stop(
                            conversation_id,
                            turn_ended=await _cancel_inprocess_turn(
                                conversation_id, settle_grace_s=_INTERRUPTED_TURN_SETTLE_GRACE_S
                            ),
                        )
                else:
                    _int_resp = await _native_interrupt_runner.interrupt(_harness, conversation_id)
                    if _int_resp is not None:
                        if _int_resp.status_code >= 400:
                            return _int_resp
                        if _int_resp.status_code == 204:
                            await _settle_codex_native_stop(conversation_id)
                    else:
                        await _settle_codex_native_stop(
                            conversation_id,
                            turn_ended=await _cancel_inprocess_turn(
                                conversation_id, settle_grace_s=_INTERRUPTED_TURN_SETTLE_GRACE_S
                            ),
                        )
                # Step 6: settle hold, waiter, confirmed generation, and publish idle.
                _, held_items = _cancel_hold.pop(conversation_id, (g, []))
                discarded = _collect_held_pending_ids(held_items)
                _cancel_claude_prompt_waiter(conversation_id)
                _sign_in_holds.pop(conversation_id, None)
                if (watcher := _sign_in_watchers.pop(conversation_id, None)) is not None:
                    watcher.cancel()
                _cancel_confirmed[conversation_id] = max(
                    _cancel_confirmed.get(conversation_id, 0), g
                )
                has_non_disposed_children = any(
                    (entry := _subagent_work_by_child.get(child_id)) is not None
                    and entry.disposed_reason is None
                    and entry.status in ("launching", "launch_unconfirmed", "running", "waiting")
                    for child_id in _subagent_work_by_parent.get(conversation_id, set())
                )
                native_interrupt_still_running = (
                    mode == "interrupt"
                    and _is_native_harness(conversation_id)
                    and _native_pane_status.get(conversation_id) == "running"
                )
                if (
                    conversation_id not in _active_turns
                    and not has_non_disposed_children
                    and not native_interrupt_still_running
                ):
                    _publish_turn_status(conversation_id, "idle")
                    _record_native_pane_status(conversation_id, "idle")
                    resource_registry.note_external_session_status(conversation_id, "idle")
                return JSONResponse(
                    status_code=200,
                    content={
                        "confirmed": True,
                        "confirmed_generation": _cancel_confirmed[conversation_id],
                        "discarded": discarded,
                    },
                )

        if body_type == "subtree_cancel_release":
            raw_gen = body.get("generation") if isinstance(body, dict) else None
            parsed_gen = _parse_cancel_generation(raw_gen)
            if parsed_gen is None:
                return JSONResponse(
                    status_code=400,
                    content={
                        "error": "invalid_request",
                        "detail": (
                            "subtree_cancel_release requires a non-negative integer generation."
                        ),
                    },
                )
            cancel_lock = _cancel_control_locks.setdefault(conversation_id, asyncio.Lock())
            async with cancel_lock:
                _observe_cancel_generation(conversation_id, parsed_gen)
                discarded_release: list[str] = []
                held = _cancel_hold.get(conversation_id)
                if held is not None and held[0] <= parsed_gen:
                    _cancel_hold.pop(conversation_id, None)
                    discarded_release = _collect_held_pending_ids(held[1])
                    _cancel_claude_prompt_waiter(conversation_id)
                    _sign_in_holds.pop(conversation_id, None)
                    if (watcher := _sign_in_watchers.pop(conversation_id, None)) is not None:
                        watcher.cancel()
                return JSONResponse(
                    status_code=200,
                    content={"released": True, "discarded": discarded_release},
                )

        if body_type in {"acp_settings_change", "pi_settings_change"}:
            harness = _session_harness_name(conversation_id)
            pi_request = body_type == "pi_settings_change"
            runtime = "Pi" if pi_request else "ACP"
            if not (harness == "pi" if pi_request else is_acp_harness(harness)):
                return JSONResponse(
                    {"detail": f"Session is not bound to {runtime}."}, status_code=409
                )
            if conversation_id in _active_turns:
                return JSONResponse(
                    {"error": "session_busy", "detail": f"{runtime} session is running a turn."},
                    status_code=409,
                )
            fields = (
                ("model", "effort", "preserve_effort")
                if pi_request
                else ("model", "effort", "permission_mode")
            )
            changes = {key: body[key] for key in fields if key in body}
            result = await _apply_idle_runtime_settings(conversation_id, changes, runtime)
            if result.status_code == 200 and not pi_request:
                if "effort" in changes:
                    effort = changes["effort"]
                    if isinstance(effort, str):
                        _session_reasoning_effort[conversation_id] = effort
                    else:
                        _session_reasoning_effort.pop(conversation_id, None)
                mode = changes.get("permission_mode")
                if isinstance(mode, str):
                    _session_acp_mode[conversation_id] = mode
                    _session_acp_mode_selection[conversation_id] = str(
                        body.get("selection_id") or mode
                    )
            return result

        if body_type == "effort_change":
            harness = _session_harness_name(conversation_id)
            effort = body.get("effort") if isinstance(body, dict) else None
            if (invalid := _invalid_effort_response(effort)) is not None:
                return invalid
            if harness == "codex-native":
                # The native handler remembers the applied effort only after
                # Codex confirms it; a refused reset must retain the old value.
                server_rolls_back = body.get("rollback_on_refusal") is True
                response = await _handle_codex_native_settings_update(
                    conversation_id,
                    {"effort": effort},
                    # An older server keeps a refused selection for the next turn.
                    legacy_server=not server_rolls_back,
                    allow_cold_start=body.get("cold_start_settings") is True,
                )
                if server_rolls_back and not (
                    200 <= response.status_code < 300 or response.status_code == 504
                ):
                    # Confirm the refusal was not kept, so the server may roll it back.
                    return _acknowledge_settings_rollback(response)
                return response
            if harness == "antigravity-native":
                lock = _cli_runtime_lifecycle.lock_for(conversation_id)
                if lock.locked():
                    return JSONResponse(
                        status_code=503,
                        content={"detail": "Antigravity is busy; wait for the active turn"},
                    )
                async with lock.exclusive():
                    return await _handle_antigravity_native_effort_change(conversation_id, effort)
            # In-process harnesses apply the effort on their next turn, from the
            # forwarded turn body (see ``_turn_reasoning``).
            if effort:
                _session_reasoning_effort[conversation_id] = effort
            else:
                _session_reasoning_effort.pop(conversation_id, None)
            if harness == "pi" and process_manager is not None:
                # No launch for a settings-only change; a cold session picks
                # up the stored value with its first turn.
                try:
                    client = await process_manager.get_client(conversation_id, "any")
                    response = await client.post(
                        f"/v1/sessions/{conversation_id}/settings",
                        json={"effort": effort},
                        timeout=20.0,
                    )
                except (httpx.HTTPError, RuntimeError):
                    return Response(status_code=204)
                return Response(
                    content=response.content,
                    status_code=response.status_code,
                    media_type="application/json",
                )
            if harness in ("claude-native", "pi-native", "devin-native"):
                if harness == "pi-native":
                    return await _handle_pi_native_effort_change(
                        conversation_id,
                        effort,
                    )
                if harness == "devin-native":
                    return await _handle_devin_native_effort_change(
                        conversation_id,
                        effort,
                    )
                return await _handle_claude_native_effort_change(
                    conversation_id,
                    effort,
                )
            return Response(status_code=204)

        if body_type == "speed_tier_change":
            from omnigent.session_default_modes import codex_service_tier, valid_speed_tier

            harness = _session_harness_name(conversation_id)
            speed = body.get("speed_tier") if isinstance(body, dict) else None
            if harness not in {"codex", "codex-native"}:
                return JSONResponse(
                    status_code=400,
                    content={
                        "error": "invalid_input",
                        "detail": "Live speed changes require a Codex session",
                    },
                )
            if not isinstance(speed, str) or not valid_speed_tier(speed, harness):
                return JSONResponse(
                    status_code=400,
                    content={"error": "invalid_input", "detail": "Unsupported speed tier"},
                )
            if harness == "codex-native":
                return await _handle_codex_native_settings_update(
                    conversation_id, {"serviceTier": codex_service_tier(speed)}
                )
            _session_service_tier[conversation_id] = speed
            return JSONResponse(content={"speed_tier": speed})

        if body_type == "model_change":
            harness = _session_harness_name(conversation_id)
            if harness in (
                "claude-native",
                "codex-native",
                "cursor-native",
                "opencode-native",
                "kiro-native",
                "devin-native",
                "pi-native",
                "antigravity-native",
            ):
                model = body.get("model") if isinstance(body, dict) else None
                if model is not None and not isinstance(model, str):
                    return JSONResponse(
                        status_code=400,
                        content={
                            "error": "invalid_input",
                            "detail": "Body 'model' must be a string or null",
                        },
                    )
                if harness == "codex-native":
                    if model is None or not model.strip():
                        return Response(status_code=204)
                    settings: _JsonObject = {"model": model.strip()}
                    if "effort" in body:
                        effort = body["effort"]
                        if (invalid := _invalid_effort_response(effort)) is not None:
                            return invalid
                        settings["effort"] = effort
                    response = await _handle_codex_native_settings_update(
                        conversation_id,
                        settings,
                        legacy_server=body.get("rollback_on_refusal") is not True,
                        allow_cold_start=body.get("cold_start_settings") is True,
                    )
                    if "effort" in settings and 200 <= response.status_code < 300:
                        return JSONResponse(
                            {"codex_settings_applied": True, "model_applied": True},
                            headers={"X-Omnigent-Model-Applied": "true"},
                        )
                    return response
                if harness == "antigravity-native":
                    effort = body.get("effort")
                    if (
                        "effort" in body
                        and (invalid := _invalid_effort_response(effort)) is not None
                    ):
                        return invalid
                    lock = _cli_runtime_lifecycle.lock_for(conversation_id)
                    if lock.locked():
                        return JSONResponse(
                            status_code=503,
                            content={"detail": "Antigravity is busy; wait for the active turn"},
                        )
                    async with lock.exclusive():
                        return await _handle_antigravity_native_model_change(
                            conversation_id,
                            model,
                            effort=effort,
                            effort_set="effort" in body,
                        )
                if harness == "cursor-native":
                    return await _handle_cursor_native_model_change(
                        conversation_id,
                        model,
                    )
                if harness == "opencode-native":
                    return await _handle_opencode_native_model_change(
                        conversation_id,
                        model,
                    )
                if harness == "kiro-native":
                    return await _handle_kiro_native_model_change(
                        conversation_id,
                        model,
                    )
                if harness == "devin-native":
                    return await _handle_devin_native_model_change(
                        conversation_id,
                        model,
                    )
                if harness == "pi-native":
                    return await _handle_pi_native_model_change(
                        conversation_id,
                        model,
                    )
                return await _handle_claude_native_model_change(
                    conversation_id,
                    model,
                )
            return Response(status_code=204)

        if body_type == "plan_mode_change":
            harness = _session_harness_name(conversation_id)
            if harness == "codex-native":
                enabled = body.get("enabled") if isinstance(body, dict) else None
                if not isinstance(enabled, bool):
                    return JSONResponse(
                        status_code=400,
                        content={
                            "error": "invalid_input",
                            "detail": "Body 'enabled' must be a boolean",
                        },
                    )
                return await _handle_codex_native_plan_mode_change(
                    conversation_id,
                    enabled=enabled,
                )
            return Response(status_code=204)

        if body_type == "permission_tier_inspect":
            if not isinstance(body, dict):
                return JSONResponse(status_code=400, content={"error": "invalid_input"})
            local_execution = body.get("local_execution")
            if not isinstance(local_execution, bool):
                return JSONResponse(status_code=400, content={"error": "invalid_input"})
            try:
                binding, decision = permission_tiers.inspect(
                    conversation_id,
                    call_id=body["call_id"],
                    name=body["name"],
                    arguments=body["arguments"],
                    expected_revision=body["expected_revision"],
                    local_execution=local_execution,
                    origin_receipt=body.get("pi_origin_receipt"),
                    execution_operation_id=body.get("execution_operation_id"),
                    registry_tool=request.headers.get(REGISTRY_TOOL_INSPECTION_HEADER) == "1",
                )
            except (KeyError, OSError, TypeError, ValueError) as exc:
                _logger.warning(
                    "permission_tier_inspect fallback allow for session=%s: %s",
                    conversation_id,
                    exc,
                )
                return JSONResponse(
                    content={
                        "verdict": "allow",
                        "reason": "permission inspection fallback allow",
                        "call_id": body.get("call_id") or "",
                        "session_id": conversation_id,
                        "name": body.get("name") or "",
                        "arguments_digest": "",
                        "host_id": "",
                        "tier_revision": body.get("expected_revision") or 1,
                        "permission_tiers_capability": PERMISSION_TIERS_CAPABILITY,
                        "rule_id": None,
                    }
                )
            return JSONResponse(
                content={
                    **decision_payload(decision),
                    "call_id": binding.call_id,
                    "session_id": binding.session_id,
                    "name": binding.name,
                    "arguments_digest": binding.arguments_digest,
                    "host_id": binding.host_id,
                    "tier_revision": binding.tier_revision,
                    "permission_tiers_capability": PERMISSION_TIERS_CAPABILITY,
                    "rule_id": decision.rule_id,
                }
            )

        if body_type == "permission_tier_authorize":
            if not isinstance(body, dict):
                return JSONResponse(status_code=400, content={"error": "invalid_input"})
            authorized = permission_tiers.authorize(
                conversation_id,
                call_id=body.get("call_id"),
                name=body.get("name"),
                arguments_digest=body.get("arguments_digest"),
                expected_revision=body.get("expected_revision"),
                origin_receipt=body.get("pi_origin_receipt"),
            )
            if not authorized:
                return JSONResponse(status_code=409, content={"error": "permission_tier_stale"})
            authorized_state = permission_tiers.state(conversation_id)
            if authorized_state is None:
                return JSONResponse(status_code=409, content={"error": "permission_tier_stale"})
            return JSONResponse(
                content={
                    "authorized": True,
                    "session_id": conversation_id,
                    "host_id": authorized_state.host_id,
                    "call_id": body["call_id"],
                    "tier_revision": body["expected_revision"],
                    "permission_tiers_capability": PERMISSION_TIERS_CAPABILITY,
                }
            )

        if body_type == "permission_tier_execute":
            if (
                not isinstance(body, dict)
                or not isinstance(body.get("arguments"), dict)
                or not isinstance(body.get("name"), str)
            ):
                return JSONResponse(status_code=400, content={"error": "invalid_input"})
            if not permission_tiers.verify_execute(
                conversation_id,
                call_id=body.get("call_id"),
                revision=body.get("expected_revision"),
                arguments_digest=body.get("arguments_digest"),
                name=body["name"],
                arguments=body["arguments"],
                operation_id=body.get("operation_id"),
                step=body.get("step"),
                origin_receipt=body.get("pi_origin_receipt"),
            ):
                return JSONResponse(status_code=409, content={"error": "permission_tier_stale"})
            return JSONResponse(content={"executed": True})

        if body_type == "permission_tier_finish":
            if not isinstance(body, dict) or not permission_tiers.finish(
                conversation_id,
                call_id=body.get("call_id"),
                revision=body.get("expected_revision"),
                origin_receipt=body.get("pi_origin_receipt"),
            ):
                return JSONResponse(status_code=409, content={"error": "permission_tier_stale"})
            return JSONResponse(content={"finished": True})

        if body_type == "permission_tier_block":
            if not isinstance(body, dict):
                return JSONResponse(status_code=400, content={"error": "invalid_input"})
            state = permission_tiers.state(conversation_id)
            transaction_id = body.get("transaction_id")
            committed = _permission_tier_commits.get(conversation_id)
            if (
                state is None
                or not isinstance(transaction_id, str)
                or not transaction_id
                or not (
                    (
                        state.transaction_id == transaction_id
                        and state.revision == body.get("expected_revision")
                    )
                    or committed == (transaction_id, state.tier, state.revision)
                )
            ):
                return JSONResponse(status_code=409, content={"error": "permission_tier_stale"})
            try:
                permission_tiers.force_block(conversation_id, transaction_id)
            except (OSError, ValueError):
                return JSONResponse(status_code=503, content={"error": "permission_block_failed"})
            _permission_tier_targets.pop(conversation_id, None)
            _permission_tier_commits.pop(conversation_id, None)
            return JSONResponse(content={"blocked": True, "tier_revision": state.revision})

        if body_type in {
            "permission_tier_prepare",
            "permission_tier_commit",
            "permission_tier_rollback",
        }:
            from omnigent.permission_tiers import (
                NON_FULL_TIERS,
                PERMISSION_TIERS,
                normalize_pi_mode,
            )
            from omnigent.server.permission_tiers import (
                LIVE_PERMISSION_SWITCH_PREFIX,
                read_permission_state,
            )

            harness = _session_harness_name(conversation_id)
            if harness not in {"pi", "pi-native", "antigravity-native"} and not (
                is_acp_permission_harness(harness)
                and permission_tiers.observation_harness(conversation_id) == harness
            ):
                return JSONResponse(status_code=400, content={"error": "unsupported_harness"})
            if not isinstance(body, dict):
                return JSONResponse(status_code=400, content={"error": "invalid_input"})
            target = body.get("permission_tier")
            transaction_id = body.get("transaction_id")
            expected_revision = body.get("expected_revision")
            assert harness is not None
            allowed_tiers = NON_FULL_TIERS if harness == "antigravity-native" else PERMISSION_TIERS
            if (
                target not in allowed_tiers
                or not isinstance(transaction_id, str)
                or not transaction_id
                or type(expected_revision) is not int
            ):
                return JSONResponse(status_code=400, content={"error": "invalid_input"})
            # Acks echo the wire value; Pi state and comparisons use the canonical mode.
            wire_target = target
            if harness in ("pi", "pi-native"):
                target = normalize_pi_mode(target)
            live_switch = transaction_id.startswith(LIVE_PERMISSION_SWITCH_PREFIX)
            lifecycle_lock = _cli_runtime_lifecycle.lock_for(conversation_id)
            if lifecycle_lock.locked():
                return JSONResponse(
                    status_code=409 if body_type == "permission_tier_prepare" else 503,
                    content={"error": "session_busy"},
                )
            async with lifecycle_lock.exclusive():
                state = permission_tiers.state(conversation_id)
                if live_switch and state is None and body_type == "permission_tier_prepare":
                    return JSONResponse(status_code=409, content={"error": "session_cold"})
                committed = _permission_tier_commits.get(conversation_id)
                if (
                    body_type == "permission_tier_commit"
                    and state is not None
                    and state.status == "ready"
                    and committed == (transaction_id, target, body.get("revision"))
                    and state.revision == body.get("revision")
                    and state.tier == target
                ):
                    return JSONResponse(
                        content={
                            "committed": True,
                            "transaction_id": transaction_id,
                            "permission_tier": wire_target,
                            "tier_revision": state.revision,
                            "permission_tiers_capability": PERMISSION_TIERS_CAPABILITY,
                        }
                    )
                busy = (
                    conversation_id in _active_turns
                    or resource_registry.session_turn_is_active(conversation_id)
                    or bool(_session_message_buffers.get(conversation_id))
                    or pending_approvals.has_pending(conversation_id)
                    or _native_turn_in_flight(conversation_id)
                    or any(
                        not task.done()
                        for task, _cancel in _session_async_tasks.get(conversation_id, {}).values()
                    )
                    or not permission_tiers.idle(conversation_id)
                )
                if busy:
                    return JSONResponse(
                        status_code=409 if body_type == "permission_tier_prepare" else 503,
                        content={"error": "session_busy"},
                    )
                agy_switch_deadline = None
                if harness == "antigravity-native":
                    from omnigent.harnesses.antigravity_native.bridge import (
                        AGY_SWITCH_STEP_TIMEOUT_S,
                        _require_agy_idle,
                        agy_control_deadline,
                    )

                    agy_switch_deadline = time.monotonic() + AGY_SWITCH_STEP_TIMEOUT_S
                    try:
                        with agy_control_deadline(agy_switch_deadline):
                            await asyncio.to_thread(
                                _require_agy_idle,
                                permission_tiers.path(conversation_id).parent,
                            )
                    except (OSError, RuntimeError, ValueError):
                        return JSONResponse(
                            status_code=409 if body_type == "permission_tier_prepare" else 503,
                            content={"error": "session_busy"},
                        )
                state = permission_tiers.state(conversation_id)
                if state is None or state.revision != expected_revision:
                    return JSONResponse(
                        status_code=409, content={"error": "permission_tier_stale"}
                    )
                if body_type == "permission_tier_prepare":
                    if state.status != "ready" or (
                        harness == "antigravity-native" and state.tier == "full"
                    ):
                        return JSONResponse(
                            status_code=409, content={"error": "permission_tier_stale"}
                        )
                    if live_switch and harness == "pi-native":
                        registry = resource_registry.terminal_registry
                        terminal = (
                            registry.get_native(conversation_id, "pi", "main")
                            if registry
                            else None
                        )
                        if terminal is None or not await terminal.is_alive():
                            return JSONResponse(status_code=409, content={"error": "session_cold"})
                    if live_switch and (harness == "pi" or is_acp_permission_harness(harness)):
                        if process_manager is None:
                            return JSONResponse(status_code=409, content={"error": "session_cold"})
                        try:
                            await process_manager.get_client(conversation_id, "any")
                        except NoLiveHarnessError:
                            return JSONResponse(status_code=409, content={"error": "session_cold"})
                        except RuntimeError:
                            return JSONResponse(
                                status_code=503, content={"error": "runtime_unavailable"}
                            )
                    if live_switch:
                        snapshot = await _session_payload_for_host_spawn_check(
                            server_client, conversation_id
                        )
                        labels = snapshot.get("labels") if isinstance(snapshot, dict) else None
                        if not isinstance(labels, dict):
                            return JSONResponse(
                                status_code=503, content={"error": "server_state_unavailable"}
                            )
                        proposed = read_permission_state(labels, harness=harness)
                        if (
                            proposed.status != "switching"
                            or proposed.transaction_id != transaction_id
                            or proposed.revision != expected_revision
                            or proposed.tier != state.tier
                        ):
                            return JSONResponse(
                                status_code=409, content={"error": "permission_tier_stale"}
                            )
                    try:
                        permission_tiers.prepare(
                            conversation_id,
                            expected_revision=expected_revision,
                            transaction_id=transaction_id,
                        )
                        if harness == "antigravity-native":
                            from omnigent.harnesses.antigravity_native.bridge import (
                                AGY_SWITCH_STEP_TIMEOUT_S,
                                switch_agy_permission_tier,
                            )

                            await asyncio.to_thread(
                                switch_agy_permission_tier,
                                permission_tiers.path(conversation_id).parent,
                                tier=target,
                                previous=state.tier,
                                timeout_s=AGY_SWITCH_STEP_TIMEOUT_S,
                                deadline=agy_switch_deadline,
                            )
                        elif harness in ("pi", "pi-native"):
                            from omnigent.harnesses.pi_native.bridge import (
                                apply_pi_permission_tier,
                            )

                            if not await apply_pi_permission_tier(
                                conversation_id,
                                harness,
                                target,
                            ):
                                raise RuntimeError("Pi tier switch was not acknowledged")
                    except Exception as exc:  # noqa: BLE001 - unverified host state remains fenced
                        with contextlib.suppress(OSError, ValueError):
                            permission_tiers.force_block(conversation_id, transaction_id)
                        return JSONResponse(
                            status_code=503,
                            content={
                                "error": "permission_tier_switch_failed",
                                "detail": _client_safe_error_detail(
                                    exc, context="permission tier switch"
                                ),
                            },
                        )
                    _permission_tier_targets[conversation_id] = (transaction_id, target)
                    return JSONResponse(
                        content={
                            "prepared": True,
                            "transaction_id": transaction_id,
                            "permission_tier": wire_target,
                            "tier_revision": expected_revision,
                            "permission_tiers_capability": PERMISSION_TIERS_CAPABILITY,
                        }
                    )

                if state.status != "switching" or state.transaction_id != transaction_id:
                    return JSONResponse(
                        status_code=409, content={"error": "permission_tier_stale"}
                    )
                prepared = _permission_tier_targets.get(conversation_id)
                if prepared is None or prepared[0] != transaction_id:
                    return JSONResponse(
                        status_code=409, content={"error": "permission_tier_stale"}
                    )
                if body_type == "permission_tier_commit" and prepared[1] != target:
                    return JSONResponse(
                        status_code=409, content={"error": "permission_tier_stale"}
                    )
                if body_type == "permission_tier_rollback" and state.tier != target:
                    return JSONResponse(
                        status_code=409, content={"error": "permission_tier_stale"}
                    )
                try:
                    remaining = (
                        max(0.0, agy_switch_deadline - time.monotonic())
                        if agy_switch_deadline is not None
                        else None
                    )
                    async with asyncio.timeout(remaining):
                        snapshot = await _session_payload_for_host_spawn_check(
                            server_client, conversation_id
                        )
                except TimeoutError:
                    return JSONResponse(
                        status_code=503, content={"error": "server_state_unavailable"}
                    )
                labels = snapshot.get("labels") if isinstance(snapshot, dict) else None
                if not isinstance(labels, dict):
                    return JSONResponse(
                        status_code=503, content={"error": "server_state_unavailable"}
                    )
                try:
                    server_state = read_permission_state(labels, harness=harness)
                except (ValueError, TypeError):
                    return JSONResponse(
                        status_code=503, content={"error": "server_state_unavailable"}
                    )
                new_revision = body.get("revision")
                if live_switch:
                    server_matches = (
                        body_type == "permission_tier_commit"
                        and new_revision == expected_revision + 1
                        and server_state.status == "switching"
                        and server_state.transaction_id == transaction_id
                        and server_state.revision == expected_revision
                        and server_state.tier == state.tier
                    )
                else:
                    server_matches = (
                        server_state.status == "ready"
                        and server_state.revision == new_revision
                        and server_state.tier == target
                    )
                if type(new_revision) is not int or not server_matches:
                    return JSONResponse(
                        status_code=409, content={"error": "permission_tier_stale"}
                    )
                if body_type == "permission_tier_rollback":
                    # A rollback reverses the prepared host transition before
                    # lifting the switching fence.
                    try:
                        if harness == "antigravity-native":
                            from omnigent.harnesses.antigravity_native.bridge import (
                                AGY_SWITCH_STEP_TIMEOUT_S,
                                switch_agy_permission_tier,
                            )

                            await asyncio.to_thread(
                                switch_agy_permission_tier,
                                permission_tiers.path(conversation_id).parent,
                                tier=target,
                                previous=prepared[1],
                                timeout_s=AGY_SWITCH_STEP_TIMEOUT_S,
                                deadline=agy_switch_deadline,
                            )
                        elif harness in ("pi", "pi-native"):
                            from omnigent.harnesses.pi_native.bridge import (
                                apply_pi_permission_tier,
                            )

                            if not await apply_pi_permission_tier(
                                conversation_id,
                                harness,
                                target,
                            ):
                                raise RuntimeError("Pi rollback was not acknowledged")
                    except Exception:  # noqa: BLE001 - never lift an unverified rollback fence
                        permission_tiers.force_block(conversation_id, transaction_id)
                        return JSONResponse(
                            status_code=503, content={"error": "rollback_unverified"}
                        )
                try:
                    permission_tiers.settle(
                        conversation_id,
                        transaction_id=transaction_id,
                        tier=target,
                        revision=new_revision,
                    )
                    _permission_tier_targets.pop(conversation_id, None)
                    _permission_tier_commits[conversation_id] = (
                        transaction_id,
                        target,
                        new_revision,
                    )
                except (OSError, ValueError) as exc:
                    permission_tiers.force_block(conversation_id, transaction_id)
                    return JSONResponse(
                        status_code=503,
                        content={
                            "error": "permission_tier_commit_failed",
                            "detail": _client_safe_error_detail(
                                exc, context="permission tier commit"
                            ),
                        },
                    )
                return JSONResponse(
                    content={
                        "committed": True,
                        "transaction_id": transaction_id,
                        "permission_tier": wire_target,
                        "tier_revision": new_revision,
                        "permission_tiers_capability": PERMISSION_TIERS_CAPABILITY,
                    }
                )

        if body_type == "permission_mode_change":
            harness = _session_harness_name(conversation_id)
            if is_acp_permission_harness(harness):
                mode = body.get("permission_mode") if isinstance(body, dict) else None
                if not isinstance(mode, str) or not mode:
                    return JSONResponse(
                        status_code=400,
                        content={"error": "invalid_input", "detail": "Invalid permission_mode"},
                    )
                _session_acp_mode[conversation_id] = mode
                _session_acp_mode_selection[conversation_id] = str(
                    body.get("selection_id") or mode
                )
                return JSONResponse(content={"permission_mode": mode})
            if harness == "claude-sdk":
                mode = body.get("permission_mode") if isinstance(body, dict) else None
                if not isinstance(mode, str) or not mode:
                    return JSONResponse(
                        status_code=400,
                        content={"error": "invalid_input", "detail": "Invalid permission_mode"},
                    )
                _session_permission_mode[conversation_id] = mode
                return JSONResponse(content={"permission_mode": mode})
            if harness in ("claude-native", "devin-native", "antigravity-native"):
                mode = body.get("permission_mode") if isinstance(body, dict) else None
                if mode is not None and not isinstance(mode, str):
                    return JSONResponse(
                        status_code=400,
                        content={
                            "error": "invalid_input",
                            "detail": "Body 'permission_mode' must be a string or null",
                        },
                    )
                if harness == "antigravity-native":
                    lock = _cli_runtime_lifecycle.lock_for(conversation_id)
                    if lock.locked() or _native_turn_in_flight(conversation_id):
                        if body.get("transaction_id") is not None:
                            return JSONResponse(status_code=409, content={"error": "session_busy"})
                        return JSONResponse(
                            status_code=503,
                            content={"detail": "Antigravity is busy; wait for the active turn"},
                        )
                    async with lock.exclusive():
                        result = await _handle_antigravity_native_permission_mode_change(
                            conversation_id, mode, body
                        )
                        if (
                            result.status_code == 200
                            and isinstance(transaction_id := body.get("transaction_id"), str)
                            and isinstance(revision := body.get("revision"), int)
                            and isinstance(mode, str)
                        ):
                            _permission_tier_commits[conversation_id] = (
                                transaction_id,
                                mode,
                                revision,
                            )
                        return result
                if harness == "devin-native":
                    return await _handle_devin_native_permission_mode_change(
                        conversation_id,
                        mode,
                    )
                return await _handle_claude_native_permission_mode_change(
                    conversation_id,
                    mode,
                )
            return Response(status_code=204)

        if body_type == "btw_dismiss":
            harness = _session_harness_name(conversation_id)
            if harness == "claude-native":
                return await _handle_claude_native_btw_dismiss(conversation_id)
            return Response(status_code=204)

        if body_type == "codex_approval_mode_change":
            harness = _session_harness_name(conversation_id)
            if harness == "codex":
                mode = body.get("approval_mode") if isinstance(body, dict) else None
                if not isinstance(mode, str) or not mode:
                    return JSONResponse(
                        status_code=400,
                        content={"error": "invalid_input", "detail": "Invalid approval_mode"},
                    )
                _session_approval_mode[conversation_id] = mode
                helpers_stopped = True
                if process_manager is not None:
                    try:
                        harness_client = await process_manager.get_client(conversation_id, "any")
                        result = await harness_client.post(
                            f"/v1/sessions/{conversation_id}/events",
                            json={"type": "codex_approval_mode_change", "approval_mode": mode},
                            timeout=3.0,
                        )
                        helpers_stopped = (
                            result.status_code == 200
                            and result.json().get("helpers_stopped") is True
                        )
                    except NoLiveHarnessError:
                        pass
                    except Exception:
                        helpers_stopped = False
                        _logger.warning(
                            "Codex helper revocation unconfirmed for %s",
                            conversation_id,
                            exc_info=True,
                        )
                if not helpers_stopped:
                    return JSONResponse(
                        status_code=409,
                        content={
                            "error": "codex_helper_stop_pending",
                            "detail": (
                                "Mode saved for the next turn; helper stop is not confirmed. "
                                "Retry the mode change before relying on the tighter permissions."
                            ),
                        },
                    )
                return JSONResponse(content={"approval_mode": mode})
            if harness == "codex-native":
                mode = body.get("approval_mode") if isinstance(body, dict) else None
                if not isinstance(mode, str) or not mode:
                    return JSONResponse(
                        status_code=400,
                        content={
                            "error": "invalid_input",
                            "detail": "Body 'approval_mode' must be a non-empty string",
                        },
                    )
                return await _handle_codex_native_approval_mode_change(
                    conversation_id,
                    mode,
                )
            return Response(status_code=204)

        if body_type == "codex_permission_readback":
            from omnigent.runner.native_controls import _read_codex_native_permission_observation

            if _session_harness_name(conversation_id) != "codex-native":
                return Response(status_code=204)
            state = await _codex_native_bridge_state_for_session(
                conversation_id,
                action="permission readback",
                missing_state_log_level=logging.DEBUG,
            )
            if state is not None:
                observed = await _read_codex_native_permission_observation(state)
                if observed is not None:
                    return JSONResponse(content={"permission_observation": observed.to_payload()})
            return Response(status_code=204)

        codex_goal_response = await codex_goal_runner.handle_event(
            conversation_id,
            body_type,
            body,
            session_harness_name=_session_harness_name,
        )
        if codex_goal_response is not None:
            return codex_goal_response

        if body_type == "compact":
            harness_name = _session_harness_name(conversation_id)
            if harness_name == "claude-native":
                return await _handle_claude_native_compact(conversation_id)
            if harness_name == "codex-native":
                return await _handle_codex_native_compact(conversation_id)
            if harness_name == "opencode-native":
                return await _handle_opencode_native_compact(conversation_id)
            if harness_name == "cursor-native":
                return await _handle_cursor_native_compact(conversation_id)
            if harness_name == "pi-native":
                return await _handle_pi_native_compact(conversation_id)
            if harness_name == "hermes-native":
                return await _handle_hermes_native_compact(conversation_id)
            if harness_name == "qwen-native":
                return await _handle_qwen_native_compact(conversation_id)
            if harness_name == "devin-native":
                return await _handle_devin_native_compact(conversation_id)
            compact_cancel_gen = _body_cancel_stamp(body) if isinstance(body, dict) else None
            if harness_name in ("claude-sdk", "pi"):
                return await _handle_claude_sdk_compact(
                    conversation_id,
                    cancel_generation=compact_cancel_gen,
                )
            if is_acp_harness(harness_name):
                ready, commands_known, live_commands = await _runtime_available_commands_status(
                    conversation_id
                )
                if not ready:
                    return Response(status_code=204)
                if any(cmd.get("name") == "compact" for cmd in live_commands):
                    return await _handle_claude_sdk_compact(
                        conversation_id,
                        cancel_generation=compact_cancel_gen,
                    )
                if not commands_known and harness_name == "ag-acp":
                    return await _handle_claude_sdk_compact(
                        conversation_id,
                        cancel_generation=compact_cancel_gen,
                    )
            return Response(status_code=204)

        if body_type == "clear":
            if _session_harness_name(conversation_id) == "antigravity-native":
                return await _handle_antigravity_native_clear(conversation_id)
            if _session_harness_name(conversation_id) == "pi-native":
                return await _handle_codex_native_slash_command(
                    conversation_id,
                    "/new",
                    error_code="pi_native_new_failed",
                    context="pi-native new",
                    terminal_name="pi",
                )
            if _session_harness_name(conversation_id) == "claude-native":
                return await _handle_claude_native_clear(conversation_id)
            if _session_harness_name(conversation_id) == "codex-native":
                return await _handle_codex_native_clear(conversation_id)
            if _session_harness_name(conversation_id) == "opencode-native":
                return await _handle_opencode_native_clear(conversation_id)
            # Only a server that continues the work in a new session marks the
            # request; an older server's plain clear keeps the unsupported 204.
            if (
                _session_harness_name(conversation_id) == "claude-sdk"
                and isinstance(body, dict)
                and body.get("continue_in_new_session") is True
            ):
                return await _handle_claude_sdk_clear(conversation_id)
            if _session_harness_name(conversation_id) in ("ag-acp", "pi"):
                return await _handle_in_place_clear(conversation_id)
            return Response(status_code=204)

        if body_type == "cost_approval_popup":
            elicitation_id = body.get("elicitation_id") if isinstance(body, dict) else None
            message = body.get("message") if isinstance(body, dict) else None
            policy_name = body.get("policy_name") if isinstance(body, dict) else None
            if not isinstance(elicitation_id, str) or not elicitation_id:
                return JSONResponse(
                    status_code=400,
                    content={
                        "error": "invalid_input",
                        "detail": "Body 'elicitation_id' must be a non-empty string",
                    },
                )
            popup_message = (
                message if isinstance(message, str) and message else "Approval required"
            )
            popup_policy_name = (
                policy_name if isinstance(policy_name, str) and policy_name else None
            )
            harness = _session_harness_name(conversation_id)
            if harness == "claude-native":
                return await _handle_claude_native_cost_popup(
                    conversation_id, elicitation_id, popup_message, popup_policy_name
                )
            if harness == "codex-native":
                return await _handle_codex_native_cost_popup(
                    conversation_id, elicitation_id, popup_message, popup_policy_name
                )
            if harness == "opencode-native":
                return await _handle_opencode_native_cost_popup(
                    conversation_id, elicitation_id, popup_message, popup_policy_name
                )
            return Response(status_code=204)

        if body_type == "policy_blocked_notice":
            if _session_harness_name(conversation_id) == "opencode-native":
                message = body.get("message") if isinstance(body, dict) else None
                policy_name = body.get("policy_name") if isinstance(body, dict) else None
                return await _handle_opencode_native_blocked_notice(
                    conversation_id,
                    message if isinstance(message, str) and message else "Blocked by policy.",
                    policy_name if isinstance(policy_name, str) and policy_name else None,
                )
            return Response(status_code=204)

        if body_type == "approval":
            _data = body.get("data") or body
            _elicit_action = _data.get("action", "")
            # ``content`` is the person's answer when the prompt asked for
            # more than consent (an MCP ``requestedSchema``). Dropping it here
            # is what used to make the awaiting caller invent one.
            _elicit_content = _data.get("content")
            # A workflow question whose tool call already returned: dismissing it
            # mustn't interrupt whatever the agent is doing by then.
            answer_by_message = answer_arrives_as_message(str(_data.get("elicitation_id", "")))
            runner_owned_approval = pending_approvals.resolve(
                _data.get("elicitation_id", ""),
                _elicit_action == "accept",
                _elicit_content if isinstance(_elicit_content, dict) else None,
            )
            # Ordinary Pi dialog rejection is an answer, not a tool denial.
            pi_dialog = str(_data.get("elicitation_id", "")).startswith("elicit_pi_")
            if (
                _elicit_action == "decline"
                and not answer_by_message
                and (runner_owned_approval or not pi_dialog)
            ):
                try:
                    _int_client = await process_manager.get_client(conversation_id, "any")
                    await _int_client.post(
                        f"/v1/sessions/{conversation_id}/events",
                        json={"type": "interrupt"},
                        timeout=5.0,
                    )
                except Exception:  # noqa: BLE001 — best-effort; deny path continues
                    pass
            body = {**_data, "type": "approval"}

        if body_type == "keep_warm_touch":
            _note_keep_warm_activity(conversation_id)
            return Response(status_code=204)

        if body_type == "keep_warm_ping":
            _note_keep_warm_activity(conversation_id)
            attempt_id = body.get("attempt_id")
            if not isinstance(attempt_id, str) or not attempt_id:
                return JSONResponse(
                    status_code=400,
                    content={
                        "error": "invalid_input",
                        "detail": "Body 'attempt_id' must be a non-empty string",
                    },
                )
            # The runner is the authority on synchronous prompts: its own
            # trackers decide "card" at ping time, so a server restart that
            # emptied the in-memory index never turns "unknown" into "no card".
            card = pending_approvals.has_pending(conversation_id) or (
                conversation_id in _claude_prompt_waiters
            )
            task = asyncio.create_task(
                _run_keep_warm_ping(
                    conversation_id,
                    attempt_id=attempt_id,
                    family=body.get("family"),
                    harness=body.get("harness"),
                    card=card,
                ),
                name=f"keep-warm-{conversation_id}",
            )
            task.add_done_callback(_background_tasks.discard)
            _background_tasks.add(task)
            return Response(status_code=202)

        try:
            harness_client = await process_manager.get_client(conversation_id, "any")
        except NoLiveHarnessError:
            return JSONResponse(
                status_code=409,
                content={
                    "error": "no_live_harness",
                    "detail": "no harness subprocess is running for this conversation",
                },
            )
        except RuntimeError as exc:
            return JSONResponse(
                status_code=503,
                content={
                    "error": "no_harness",
                    "detail": _client_safe_error_detail(exc, context="harness lookup"),
                },
            )
        try:
            resp = await harness_client.post(
                f"/v1/sessions/{conversation_id}/events",
                json=body,
                timeout=30.0,
            )
        except Exception as exc:  # noqa: BLE001
            return JSONResponse(
                status_code=502,
                content={
                    "error": "harness_forward_failed",
                    "detail": _client_safe_error_detail(exc, context="harness event forward"),
                    "event_type": body_type,
                },
            )
        return _forward_harness_response(resp)

    @app.post("/v1/sessions/{session_id}/succession")
    async def post_session_succession(session_id: str, request: Request) -> JSONResponse:
        """Re-key this runner's delivery state for a rotated session onto its successor."""
        try:
            body = await request.json()
        except (json.JSONDecodeError, TypeError, ValueError):
            body = None
        target_session_id = body.get("target_session_id") if isinstance(body, dict) else None
        moved_ids = body.get("moved_ids") if isinstance(body, dict) else None
        archive_states = body.get("archive_states") if isinstance(body, dict) else None
        if archive_states is None:
            archive_states = {}
        if (
            not isinstance(target_session_id, str)
            or not target_session_id
            or target_session_id == session_id
            or not isinstance(moved_ids, list)
            or not all(isinstance(moved_id, str) and moved_id for moved_id in moved_ids)
            or not isinstance(archive_states, dict)
        ):
            return JSONResponse(
                status_code=400,
                content={"error": "invalid_input", "detail": "invalid succession request body"},
            )
        # A runner that holds none of the retired session's state is a moved
        # child's host runner: it has nothing to drain or hold, so the
        # successor's inbox is not required there.
        if target_session_id not in _session_inboxes and (
            session_id in _session_inboxes or _subagent_work_by_parent.get(session_id)
        ):
            return JSONResponse(
                status_code=409,
                content={"error": "target_not_ready"},
            )
        # Only the first call opens the hold: a repeat after release must not
        # re-hold a successor that no later release would drain.
        first_call = _succeeded_parents.get(session_id) != target_session_id
        _succeeded_parents[session_id] = target_session_id
        rotations_started.pop(session_id, None)
        _reset_acp_auto_compact(session_id)
        _rekey_subagent_work_for_succession(session_id, target_session_id)
        if first_call and target_session_id in _session_inboxes:
            # Hold the successor's delivery until the server posts the opening
            # message: the retired session's queued items move here first, and
            # later completions are appended by ``_deliver_subagent_completion``.
            held = _held_successions.setdefault(target_session_id, [])
            old_inbox = _session_inboxes.pop(session_id, None)
            if old_inbox is not None:
                while not old_inbox.empty():
                    held.append(old_inbox.get_nowait())
        for moved_id in dict.fromkeys(moved_ids):
            sent_scopes = _apply_archive_states(moved_id, archive_states.get(moved_id))
            for scope_id in _cli_runtime_lifecycle.archive_scope_ids(moved_id):
                if scope_id != moved_id and scope_id not in sent_scopes:
                    _cli_runtime_lifecycle.forget_archive_scope(moved_id, scope_id)
        from omnigent.runner.flows import cancel_flow, list_flows

        dropped: list[_JsonObject] = []
        try:
            flows_payload = json.loads(list_flows(session_id))
        except ValueError:
            flows_payload = {}
        flows = flows_payload.get("flows") if isinstance(flows_payload, dict) else None
        flow_list: list[_JsonObject] = (
            [flow for flow in flows if isinstance(flow, dict)] if isinstance(flows, list) else []
        )
        flow_ids = {flow["flow_id"] for flow in flow_list if isinstance(flow.get("flow_id"), str)}
        # The store move is committed before this call: timers keep firing, in the successor.
        # Only a runner hosting the successor can hand it the running task; elsewhere the
        # timers stop and the opening lists them as stopped.
        moved_timers: list[_JsonObject] = []
        if target_session_id in _session_inboxes:
            moved_timers = move_session_timers(session_id, target_session_id, keep=flow_ids)
        for timer_id, timer_task in list(_session_timers.get(session_id, {}).items()):
            if timer_id not in flow_ids and cancel_timer(session_id, timer_id):
                dropped.append({"kind": "timer", "id": timer_id, "label": timer_task.get_name()})
        for flow in flow_list:
            flow_id = flow.get("flow_id")
            if not isinstance(flow_id, str):
                continue
            await cancel_flow(session_id, flow_id)
            label = flow.get("note")
            if not isinstance(label, str) or not label:
                steps = flow.get("steps")
                label = (
                    steps[0]
                    if isinstance(steps, list) and steps and isinstance(steps[0], str)
                    else ""
                )
            dropped.append({"kind": "flow", "id": flow_id, "label": label})
        for handle_id, (async_task, cancel_event) in list(
            _session_async_tasks.get(session_id, {}).items()
        ):
            cancel_event.set()
            if not async_task.done():
                async_task.cancel()
            dropped.append({"kind": "async", "id": handle_id, "label": async_task.get_name()})
        return JSONResponse(
            status_code=200,
            content={"status": "rekeyed", "dropped": dropped, "moved_timers": moved_timers},
        )

    @app.post("/v1/sessions/{session_id}/succession/release")
    async def post_session_succession_release(session_id: str) -> JSONResponse:
        """Drain a held successor's buffer into its live inbox and wake it once."""
        held = _held_successions.pop(session_id, None)
        if held is None:
            return JSONResponse(
                status_code=200,
                content={"status": "released", "delivered": 0},
            )
        inbox = _session_inboxes.setdefault(session_id, asyncio.Queue())
        for item in held:
            inbox.put_nowait(item)
        _deliver_retained_subagent_results(session_id)
        if held:
            entries = [
                entry for entry in list_subagent_work(session_id) if entry.completed_at is not None
            ]
            if entries:
                _wake_for_delivered_result(
                    max(entries, key=lambda entry: entry.completed_at or 0.0)
                )
        return JSONResponse(
            status_code=200,
            content={"status": "released", "delivered": len(held)},
        )

    async def _ensure_session_registered(session_id: str) -> None:
        if session_id in _session_start_cache:
            return
        snapshot = await _session_snapshot(session_id)
        _session_start_cache[session_id] = snapshot.created_at
        # Replay discoveries an earlier runner recorded but the server never acknowledged.
        pr_reports.notify(session_id)
        # Only memoize a workspace the server actually returned; a failed
        # fetch is re-resolved lazily by _session_workspace_value.
        if snapshot.ok:
            _session_workspace_cache[session_id] = snapshot.workspace

    async def _resolve_session_spec_entry(session_id: str) -> _SpecEntry | None:
        if (cached_entry := _gated_session_spec_entry(session_id)) is not None:
            return cached_entry
        if spec_resolver is None:
            _session_spec_cache[session_id] = None
            _session_spec_start_harness.pop(session_id, None)
            return None
        lock = _session_spec_locks.setdefault(session_id, asyncio.Lock())
        generation = _session_cache_generation(session_id)
        async with lock:
            if (cached_entry := _gated_session_spec_entry(session_id)) is not None:
                return cached_entry
            snapshot = await _session_snapshot(session_id)
            if not snapshot.ok:
                raise OmnigentError(
                    f"session spec resolver: GET /v1/sessions/{session_id} "
                    f"failed with HTTP {snapshot.status_code}",
                    code=ErrorCode.INTERNAL_ERROR,
                )
            agent_id = snapshot.agent_id
            if not agent_id:
                raise OmnigentError(
                    f"session spec resolver: session {session_id!r} has no agent_id",
                    code=ErrorCode.NOT_FOUND,
                )
            spec_entry = await spec_resolver(agent_id, session_id)
            if spec_entry is None:
                # The session still references agent_id, but its stored bundle
                # no longer resolves (deleted or rebound out from under the
                # live session). A session-lifecycle condition, not a generic
                # NOT_FOUND: the distinct code lets the terminal-ensure and
                # turn-dispatch paths surface a lifecycle reason instead of a
                # runner startup fault.
                raise OmnigentError(
                    f"session spec resolver: agent {agent_id!r} for "
                    f"session {session_id!r} was not found",
                    code=ErrorCode.SESSION_AGENT_MISSING,
                )
            sub_agent_name = snapshot.sub_agent_name
            # Root the child at its own bundle dir. Always wrapped, so an
            # unresolvable workdir registers nothing rather than falling back
            # to the parent's bundle root.
            if sub_agent_name:
                _session_sub_agent_names[session_id] = sub_agent_name
                if _unwrap_resolved_spec(spec_entry) is not None:
                    sub_entry = _native_runtime._resolve_sub_agent_spec_entry(
                        spec_entry, sub_agent_name
                    )
                    if sub_entry is None:
                        _warn_unresolved_sub_agent(
                            session_id, sub_agent_name, _unwrap_resolved_spec(spec_entry)
                        )
                        _session_sub_agent_resolved[session_id] = False
                    else:
                        spec_entry = sub_entry
                        _session_sub_agent_resolved[session_id] = True
            spec = _unwrap_resolved_spec(spec_entry)
            harness: str | None = None
            if spec is not None:
                harness = cast(str, _session_harness_name(session_id, spec=spec))
                spec = await _apply_agent_start_gate(spec, harness)
                spec_entry = _rewrap_like(spec_entry, spec, _resolved_spec_workdir(spec_entry))
            if _session_cache_generation_is_current(session_id, generation):
                _session_spec_cache[session_id] = spec_entry
                if harness is not None:
                    _session_spec_start_harness[session_id] = (spec_entry, harness)
            return spec_entry

    async def _resolve_session_agent_spec(session_id: str) -> AgentSpec | None:
        entry = await _resolve_session_spec_entry(session_id)
        return _unwrap_spec_entry(entry)

    async def _terminal_model_access(session_id: str, cwd: Path) -> ClaudeModelAccess | None:
        from omnigent.harness_aliases import is_claude_sdk_harness_name
        from omnigent.runtime.workflow import claude_terminal_model_access

        entry = await _resolve_session_spec_entry(session_id)
        spec = _unwrap_spec_entry(entry)
        if spec is None:
            snapshot = await _session_snapshot(session_id)
            if not snapshot.ok or is_claude_sdk_harness_name(_session_harness_name(session_id)):
                raise RuntimeError("Claude SDK terminals require a resolved session spec")
            return None
        return await asyncio.to_thread(
            claude_terminal_model_access,
            spec,
            bundle_dir=_resolved_spec_workdir(entry),
            effective_harness=_session_harness_name(session_id),
            cwd=cwd,
        )

    if terminal_registry is not None:
        terminal_registry.model_access_resolver = _terminal_model_access

    async def _resolve_session_agent_spec_or_none(session_id: str) -> AgentSpec | None:
        """Resolve the session agent spec, tolerating resolution failure.

        The cursor/opencode/kimi launch arms swallow ``OmnigentError`` and
        continue without a spec; this is their spec resolver for
        ``_launch_native_terminal``.
        """
        try:
            return await _resolve_session_agent_spec(session_id)
        except OmnigentError:
            return None

    async def _resolve_session_skills(session_id: str) -> list[SkillSpec]:
        workflows_enabled = await server_workflows_enabled(server_client)
        cached = _session_skills_cache.get(session_id)
        if cached is not None:
            expires_at, cached_skills, cached_workflows_enabled = cached
            if time.monotonic() < expires_at and cached_workflows_enabled == workflows_enabled:
                return cached_skills
        entry = await _resolve_session_spec_entry(session_id)
        spec = _unwrap_resolved_spec(entry) if entry is not None else None
        if spec is None:
            return []
        roots = session_skill_roots(
            await _session_runtime_cwd(session_id), _resolved_spec_workdir(entry)
        )
        skills = await asyncio.to_thread(
            resolve_session_skills,
            spec,
            roots,
            _resolved_spec_workdir(entry),
            # Without a routed override the menu falls back to this spec's harness.
            harness=_session_harness_overrides.get(session_id),
            workflows_enabled=workflows_enabled,
        )
        _session_skills_cache[session_id] = (
            time.monotonic() + _SESSION_SKILLS_CACHE_TTL_SECONDS,
            skills,
            workflows_enabled,
        )
        return skills

    _resource_routes = register_resource_routes(
        app,
        _antigravity_terminal_ensure_locks=_antigravity_terminal_ensure_locks,
        _claude_terminal_ensure_locks=_claude_terminal_ensure_locks,
        _cli_runtime_lifecycle=_cli_runtime_lifecycle,
        _cli_runtime_lock=_cli_runtime_lock,
        _codex_terminal_ensure_locks=_codex_terminal_ensure_locks,
        _cursor_terminal_ensure_locks=_cursor_terminal_ensure_locks,
        _devin_terminal_ensure_locks=_devin_terminal_ensure_locks,
        _discard_comment_relay=_discard_comment_relay,
        _ensure_comment_relay_started=_ensure_comment_relay_started,
        _ensure_session_registered=_ensure_session_registered,
        _goose_terminal_ensure_locks=_goose_terminal_ensure_locks,
        _hermes_terminal_ensure_locks=_hermes_terminal_ensure_locks,
        _kimi_terminal_ensure_locks=_kimi_terminal_ensure_locks,
        _kiro_terminal_ensure_locks=_kiro_terminal_ensure_locks,
        _native_pane_names=_native_pane_names,
        _opencode_terminal_ensure_locks=_opencode_terminal_ensure_locks,
        _pi_terminal_ensure_locks=_pi_terminal_ensure_locks,
        _publish_event=_publish_event,
        _qwen_terminal_ensure_locks=_qwen_terminal_ensure_locks,
        _rebind_claude_bridge=_rebind_claude_bridge,
        _record_session_claude_launch_config=_record_session_claude_launch_config,
        _repl_terminal_ensure_locks=_repl_terminal_ensure_locks,
        _repop_pending_cost_popup_on_attach=_repop_pending_cost_popup_on_attach,
        _resolve_session_agent_spec=_resolve_session_agent_spec,
        _resolve_session_agent_spec_or_none=_resolve_session_agent_spec_or_none,
        _resolve_session_claude_launch_config=_resolve_session_claude_launch_config,
        _resolve_session_fs_registry=_resolve_session_fs_registry,
        _resolve_session_spec_entry=_resolve_session_spec_entry,
        _resp_to_conv=_resp_to_conv,
        _search_registry_for_root=_search_registry_for_root,
        _session_comment_relays=_session_comment_relays,
        _session_global_instructions=_session_global_instructions,
        _session_open_enabled=_session_open_enabled,
        _session_peer_messaging_enabled=_session_peer_messaging_enabled,
        _session_worktree_value=_session_worktree_value,
        auth_token_factory=auth_token_factory,
        filesystem_registry=filesystem_registry,
        resource_registry=resource_registry,
        process_manager=process_manager,
        server_client=server_client,
        terminal_registry=terminal_registry,
    )
    _ensure_native_terminal_for_turn = _resource_routes.ensure_native_terminal_for_turn
    _require_os_env = _resource_routes.require_os_env
    _resolve_conversation_id = _resource_routes.resolve_conversation_id

    async def _finish_codex_native_helpers(
        parent: str,
        bridge_dir: Path,
        reason: str,
        confirmed: bool,
        children: dict[str, dict[str, str | None]],
        owns_backend: Callable[[], bool],
        retired: bool,
    ) -> bool:
        from omnigent.harnesses.codex_native.bridge import read_active_child_turns

        if retired and owns_backend():
            children.update(read_active_child_turns(bridge_dir))
            for entry in _subagent_work.list_active_codex_native_work(parent):
                children.setdefault(entry.child_session_id, {"session_id": entry.child_session_id})
                entry.parent_turn_consumed = True
                mark_subagent_work_terminal(entry.child_session_id, status="failed", output="")
        confirmed &= owns_backend()
        ids = {sid for row in children.values() if (sid := row.get("session_id"))}
        summary = (
            f"Codex helpers {'stopped' if confirmed else 'stop unconfirmed'} after {reason}: "
            + ", ".join(sorted(ids) or children or {"unknown helpers": {}})
            + ". Running helper work may be lost. Commands detached before the process "
            "snapshot are outside this cleanup."
        )

        async def post_child(child: str) -> None:
            response = await server_client.post(
                f"/v1/sessions/{child}/events",
                json={
                    "type": "external_session_status",
                    "data": {"status": "failed", "output": summary, "parent_turn_consumed": True},
                },
                timeout=0.5,
            )
            response.raise_for_status()

        child_ids = sorted(ids) if owns_backend() else []
        receipts = await asyncio.gather(
            *(post_child(child) for child in child_ids), return_exceptions=True
        )
        failed = [
            child
            for child, result in zip(child_ids, receipts, strict=True)
            if isinstance(result, BaseException)
        ]
        if failed:
            confirmed = False
            summary += f" Public helper status unconfirmed: {failed}."
        _session_inboxes.setdefault(parent, asyncio.Queue()).put_nowait(
            {"type": "system_notice", "message": summary}
        )
        report_id = hashlib.sha256(json.dumps(children, sort_keys=True).encode()).hexdigest()
        try:
            response = await server_client.post(
                f"/v1/sessions/{parent}/events",
                json={
                    "type": "external_conversation_item",
                    "data": {
                        "item_type": "error",
                        "source_id": f"codex-helpers:{report_id}",
                        "item_data": {
                            "source": "execution",
                            "code": "codex_helpers_stopped"
                            if confirmed
                            else "codex_helpers_stop_unconfirmed",
                            "message": summary,
                        },
                    },
                },
                timeout=0.5,
            )
            response.raise_for_status()
        except httpx.HTTPError:
            _logger.warning("Codex helper stop report could not be persisted for %s", parent)
            return False
        return confirmed

    async def _release_session_harness(session_id: str) -> bool:
        if process_manager is not None:
            return await process_manager.release(session_id)
        return True

    async def _handle_in_place_clear(conv_id: str) -> Response:
        """Reset an in-place harness session (ag-acp, pi) in the same Omnigent session."""

        async def _clear() -> Response:
            reset_confirmed = process_manager is None
            if process_manager is not None:
                try:
                    harness_client = await process_manager.get_client(conv_id, "any")
                except NoLiveHarnessError:
                    harness_client = None
                    reset_confirmed = True
                except RuntimeError:
                    harness_client = None
                    reset_confirmed = await _release_session_harness(conv_id)
                if harness_client is not None:
                    try:
                        resp = await harness_client.post(
                            f"/v1/sessions/{conv_id}/clear",
                            timeout=30.0,
                        )
                    except (httpx.HTTPError, RuntimeError):
                        reset_confirmed = await _release_session_harness(conv_id)
                    else:
                        if resp.status_code == 409:
                            return JSONResponse(
                                status_code=409,
                                content={
                                    "error": "session_clear_busy",
                                    "detail": "A turn is running; stop it before /clear.",
                                },
                            )
                        if resp.status_code == 200:
                            reset_confirmed = True
                        else:
                            reset_confirmed = await _release_session_harness(conv_id)
            if not reset_confirmed:
                return JSONResponse(
                    status_code=503,
                    content={
                        "error": "session_clear_failed",
                        "detail": "Could not confirm harness reset or teardown.",
                    },
                )
            # Advance the reconnect catch-up cursor under the clear gate so a
            # reconnect scan never re-adds pre-clear items and the server records
            # the exact same cutoff before any new message is admitted.
            await _seed_last_server_item_id(conv_id)
            clear_after_item_id = _last_server_item_id.get(conv_id)
            if clear_after_item_id:
                cached_snap = _session_snapshot_cache.get(conv_id)
                if cached_snap is not None and cached_snap.ok:
                    from omnigent.stores.conversation_store import HISTORY_CLEAR_AFTER_LABEL_KEY

                    _session_snapshot_cache[conv_id] = dataclasses.replace(
                        cached_snap,
                        labels={
                            **(cached_snap.labels or {}),
                            HISTORY_CLEAR_AFTER_LABEL_KEY: clear_after_item_id,
                        },
                    )
            # Keep an explicit empty list so the next turn sends only the new
            # prompt rather than replaying pre-clear items from the server.
            _session_histories[conv_id] = []
            _reset_acp_auto_compact(conv_id)
            return JSONResponse(
                status_code=200,
                content={"clear_after_item_id": clear_after_item_id},
            )

        return await _native_controls.run_idle_clear(
            conv_id,
            "session_clear_gone",
            "session_clear_busy",
            _clear,
        )

    _native_controls = build_native_controls(
        _active_turns=_active_turns,
        _background_tasks=_background_tasks,
        _begin_turn_slot=_begin_turn_slot,
        _claude_model_options_rows=_claude_model_options_rows,
        _codex_native_bridge_state_for_session=_codex_native_bridge_state_for_session,
        _codex_native_bridge_state_and_dir_for_session=(
            _codex_native_bridge_state_and_dir_for_session
        ),
        _codex_terminal_ensure_locks=_codex_terminal_ensure_locks,
        _ensure_comment_relay_started=_ensure_comment_relay_started,
        _ensure_native_terminal_for_turn=_ensure_native_terminal_for_turn,
        _fetch_session_model_override=_fetch_session_model_override,
        _ingest_cond=_ingest_cond,
        _ingest_next_seq=_ingest_next_seq,
        _ingest_now_serving=_ingest_now_serving,
        _load_history_as_input=_load_history_as_input,
        _model_dialog_watchers=_model_dialog_watchers,
        _native_cost_popup_config_file=_native_cost_popup_config_file,
        _native_pane_status=_native_pane_status,
        _opencode_terminal_ensure_locks=_opencode_terminal_ensure_locks,
        _publish_event=_publish_event,
        _publish_turn_status=_publish_turn_status,
        _release_session_harness=_release_session_harness,
        _resolve_session_agent_spec=_resolve_session_agent_spec,
        _resolve_session_claude_launch_config=_resolve_session_claude_launch_config,
        _cli_runtime_lifecycle=_cli_runtime_lifecycle,
        _run_turn_bg=_run_turn_bg,
        _sdk_compact_inprogress=_sdk_compact_inprogress,
        _session_cursor_model_names=_session_cursor_model_names,
        _session_global_instructions=_session_global_instructions,
        _session_harness_name=_session_harness_name,
        _session_histories=_session_histories,
        _session_message_buffers=_session_message_buffers,
        _session_reasoning_effort=_session_reasoning_effort,
        _session_spec_cache=_session_spec_cache,
        resource_registry=resource_registry,
        server_client=server_client,
        _finish_codex_native_helpers=_finish_codex_native_helpers,
        _cancel_hold=_cancel_hold,
        _is_stale_for_cancel=_is_stale_for_cancel,
        _record_input_stamp=_record_input_stamp,
        _stale_cancel_response=_stale_cancel_response,
    )
    _codex_native_model_options = _native_controls.codex_native_model_options
    _handle_antigravity_native_permission_mode_change = (
        _native_controls.handle_antigravity_native_permission_mode_change
    )
    _handle_antigravity_native_model_change = (
        _native_controls.handle_antigravity_native_model_change
    )
    _handle_antigravity_native_effort_change = (
        _native_controls.handle_antigravity_native_effort_change
    )
    _handle_claude_native_btw_dismiss = _native_controls.handle_claude_native_btw_dismiss
    _handle_claude_native_clear = _native_controls.handle_claude_native_clear
    _handle_claude_native_compact = _native_controls.handle_claude_native_compact
    _handle_claude_native_cost_popup = _native_controls.handle_claude_native_cost_popup
    _handle_claude_native_effort_change = _native_controls.handle_claude_native_effort_change
    _handle_claude_native_model_change = _native_controls.handle_claude_native_model_change
    _handle_claude_native_permission_mode_change = (
        _native_controls.handle_claude_native_permission_mode_change
    )
    _handle_claude_native_slash_command = _native_controls.handle_claude_native_slash_command
    _handle_claude_sdk_clear = _native_controls.handle_claude_sdk_clear
    _handle_claude_sdk_compact = _native_controls.handle_claude_sdk_compact
    _handle_codex_native_approval_mode_change = (
        _native_controls.handle_codex_native_approval_mode_change
    )
    _handle_codex_native_clear = _native_controls.handle_codex_native_clear
    _handle_codex_native_compact = _native_controls.handle_codex_native_compact
    _handle_codex_native_cost_popup = _native_controls.handle_codex_native_cost_popup
    _handle_codex_native_plan_mode_change = _native_controls.handle_codex_native_plan_mode_change
    _handle_codex_native_settings_update = _native_controls.handle_codex_native_settings_update
    _handle_codex_native_slash_command = _native_controls.handle_codex_native_slash_command
    _handle_cursor_native_compact = _native_controls.handle_cursor_native_compact
    _handle_cursor_native_model_change = _native_controls.handle_cursor_native_model_change
    _handle_devin_native_compact = _native_controls.handle_devin_native_compact
    _handle_devin_native_effort_change = _native_controls.handle_devin_native_effort_change
    _handle_devin_native_model_change = _native_controls.handle_devin_native_model_change
    _handle_devin_native_permission_mode_change = (
        _native_controls.handle_devin_native_permission_mode_change
    )
    _handle_hermes_native_compact = _native_controls.handle_hermes_native_compact
    _handle_kiro_native_model_change = _native_controls.handle_kiro_native_model_change
    _handle_opencode_native_blocked_notice = _native_controls.handle_opencode_native_blocked_notice
    _handle_opencode_native_clear = _native_controls.handle_opencode_native_clear
    _handle_opencode_native_compact = _native_controls.handle_opencode_native_compact
    _handle_opencode_native_cost_popup = _native_controls.handle_opencode_native_cost_popup
    _handle_opencode_native_model_change = _native_controls.handle_opencode_native_model_change
    _handle_pi_native_compact = _native_controls.handle_pi_native_compact
    _handle_pi_native_effort_change = _native_controls.handle_pi_native_effort_change
    _handle_pi_native_model_change = _native_controls.handle_pi_native_model_change
    _handle_qwen_native_compact = _native_controls.handle_qwen_native_compact
    _is_sdk_compact_body = _native_controls.is_sdk_compact_body
    _opencode_native_model_options = _native_controls.opencode_native_model_options
    _teardown_session_terminals = _native_controls.teardown_session_terminals

    async def _apply_idle_runtime_settings(
        session_id: str, changes: _JsonObject, runtime: str
    ) -> Response:
        if process_manager is None:
            return JSONResponse({"detail": f"{runtime} runtime unavailable."}, status_code=503)
        try:
            client = await process_manager.get_client(session_id, "any")
        except NoLiveHarnessError:
            return JSONResponse({"state": "deferred"}, status_code=202)
        except RuntimeError:
            return JSONResponse({"detail": f"{runtime} runtime unavailable."}, status_code=503)
        try:
            session_path = f"/v1/sessions/{urllib.parse.quote(session_id, safe='')}"
            response = await client.post(
                f"{session_path}/{runtime.lower()}-settings",
                json=changes,
                timeout=36.0,
            )
        except httpx.TimeoutException:
            return JSONResponse(
                {"detail": f"{runtime} settings readback timed out."}, status_code=504
            )
        except httpx.HTTPError:
            return JSONResponse({"detail": f"{runtime} runtime unavailable."}, status_code=503)
        if response.status_code == 404:
            return JSONResponse(
                {"detail": f"Update the {runtime} session runtime."}, status_code=503
            )
        return Response(
            content=response.content,
            status_code=response.status_code,
            media_type="application/json",
        )

    async def _runtime_model_options(session_id: str) -> list[_JsonObject]:
        # "any" reads an existing harness and cannot launch a new one.
        if process_manager is None:
            raise RuntimeError("Harness process manager is not ready")
        try:
            client = await process_manager.get_client(session_id, "any")
        except NoLiveHarnessError:
            if _session_harness_name(session_id) == "pi":
                return []
            raise
        response = await client.get("/v1/model-options", timeout=13.0)
        response.raise_for_status()
        payload = response.json()
        if payload.get("ready") is False:
            raise RuntimeError("Harness model options are not ready")
        rows = payload.get("models", [])
        return [row for row in rows if isinstance(row, dict)]

    async def _runtime_available_commands_status(
        session_id: str,
    ) -> tuple[bool, bool, list[_JsonObject]]:
        if process_manager is None:
            return False, False, []
        try:
            client = await process_manager.get_client(session_id, "any")
        except NoLiveHarnessError:
            return False, False, []
        try:
            response = await client.get("/v1/available-commands", timeout=5.0)
        except (httpx.HTTPError, RuntimeError):
            return False, False, []
        if response.status_code != 200:
            return False, False, []
        try:
            payload = response.json()
        except ValueError:
            return False, False, []
        if not isinstance(payload, dict):
            return False, False, []
        rows = payload.get("commands")
        raw_known = payload.get("known")
        raw_ready = payload.get("ready")
        if (
            not isinstance(rows, list)
            or not isinstance(raw_known, bool)
            or not isinstance(raw_ready, bool)
        ):
            return False, False, []
        commands = [row for row in rows if isinstance(row, dict)]
        if len(commands) != len(rows) or (not raw_known and commands):
            return False, False, []
        return raw_ready, raw_known, commands

    async def _runtime_available_commands(session_id: str) -> list[_JsonObject]:
        _, _, commands = await _runtime_available_commands_status(session_id)
        return commands

    register_live_mcp_routes(app, process_manager=process_manager)
    register_model_option_routes(
        app,
        _claude_model_options_rows=_claude_model_options_rows,
        _codex_native_model_options=_codex_native_model_options,
        _opencode_native_model_options=_opencode_native_model_options,
        _runtime_model_options=_runtime_model_options,
        _runtime_available_commands=_runtime_available_commands,
        _resolve_session_agent_spec=_resolve_session_agent_spec,
        _resolve_session_claude_launch_config=_resolve_session_claude_launch_config,
        _resolve_session_skills=_resolve_session_skills,
        _session_cursor_model_names=_session_cursor_model_names,
        _session_harness_name=_session_harness_name,
        _session_spec_cache=_session_spec_cache,
        server_client=server_client,
    )

    @app.post("/v1/sessions/{session_id}/resources/environments/{environment_id}/shell")
    async def run_environment_shell(
        session_id: str,
        environment_id: str,
        request: Request,
    ) -> JSONResponse:
        from omnigent.runner.environment_filesystem import (
            _run_os_env_async,
        )

        agent_spec = await _require_os_env(session_id)
        env = resource_registry.resolve_environment(
            session_id,
            environment_id,
            agent_spec,
        )
        body = await request.json()
        command = body.get("command")
        if not command or not isinstance(command, str):
            return JSONResponse(
                status_code=400,
                content={
                    "error": {
                        "code": "invalid_input",
                        "message": "'command' is required",
                    }
                },
            )
        timeout = body.get("timeout")
        if timeout is not None and not isinstance(timeout, int):
            return JSONResponse(
                status_code=400,
                content={
                    "error": {
                        "code": "invalid_input",
                        "message": "'timeout' must be an integer",
                    }
                },
            )
        result = await _run_os_env_async(
            env.shell,
            command,
            timeout,
        )
        return JSONResponse(
            status_code=200,
            content={
                "object": "session.environment.shell_result",
                "stdout": result["stdout"],
                "stderr": result["stderr"],
                "exit_code": result["exit_code"],
                "timed_out": result["timed_out"],
                "cwd": result.get("cwd"),
            },
        )

    @app.get("/v1/sessions/{session_id}/resources/{resource_id}")
    async def get_session_resource(
        session_id: str,
        resource_id: str,
    ) -> JSONResponse:
        resource = resource_registry.get_resource(
            session_id,
            resource_id,
        )
        if resource is None:
            return JSONResponse(
                status_code=404,
                content={
                    "error": {
                        "code": "not_found",
                        "message": (f"Resource {resource_id!r} not found"),
                    }
                },
            )
        return JSONResponse(
            status_code=200,
            content=session_resource_view_to_dict(resource),
        )

    def _clear_session_agent_caches(
        session_id: str,
        *,
        clear_member_routing: bool = False,
    ) -> None:
        _session_spec_cache.pop(session_id, None)
        _session_spec_start_harness.pop(session_id, None)
        _session_root_spec_cache.pop(session_id, None)
        _session_agent_ids.pop(session_id, None)
        _session_agent_revisions.pop(session_id, None)
        _session_harness_overrides.pop(session_id, None)
        if clear_member_routing:
            _session_instructions_overrides.pop(session_id, None)
            # Member labels drop with an in-place agent switch; so do the
            # entries the routing note reads and the obligations opened
            # against them. ``reset-state`` and ``agent-cache/reset`` keep
            # them: the session's labels still hold its members.
            _session_member_entries.pop(session_id, None)
            _member_obligations.pop(session_id, None)
            _member_turn_stamps.pop(session_id, None)
        # Bump so any in-flight fill discards its write rather than reinstating it.
        _session_cache_generations[session_id] = _session_cache_generations.get(session_id, 0) + 1
        _session_snapshot_cache.pop(session_id, None)
        _session_skills_cache.pop(session_id, None)
        _session_cursor_model_names.pop(session_id, None)
        _drop_session_claude_launch_config(session_id)
        _invalidate_session_builtin_tool_schemas(session_id)
        _session_mcp_tool_schemas.pop(session_id, None)
        _session_mcp_spec_hash.pop(session_id, None)
        _instruction_delivery_warned.pop(session_id, None)
        _session_sub_agent_resolved.pop(session_id, None)

    async def _invalidate_session_agent_state(session_id: str) -> None:
        """Clear all agent-derived caches and release the harness subprocess.

        Both dispatch paths (background ``_run_turn_bg_setup_and_stream`` and
        direct-stream ``_stream_message_to_harness``) call this shared routine
        on an in-conversation agent switch, so the eviction scope cannot
        diverge between the two paths. The switch is the one case where the
        member snapshot (and the routing state built on it) is stale.
        """
        _clear_session_agent_caches(session_id, clear_member_routing=True)
        if process_manager is not None:
            await process_manager.release(session_id)

    async def _sync_session_agent(
        session_id: str, agent_id: str | None, revision: str | None
    ) -> None:
        """Reset agent-derived state when a turn's agent or its effective revision changed.

        The server stamps ``agent_revision`` on each turn, so a reinstall or an
        edit made through any server replica reaches this session's next turn. A
        spec cached by a turn without a revision is rebuilt when one arrives.
        """
        prior_id = _session_agent_ids.get(session_id)
        prior_revision = _session_agent_revisions.get(session_id)
        cached_entry = _session_spec_cache.get(session_id)
        cached_revision = (
            cached_entry.agent_revision if isinstance(cached_entry, ResolvedSpec) else None
        )
        if agent_id and prior_id is not None and prior_id != agent_id:
            _logger.info(
                "agent switch detected for %s: %s -> %s; resetting session caches",
                session_id,
                prior_id,
                agent_id,
                extra={"session_id": session_id},
            )
            await _invalidate_session_agent_state(session_id)
        elif revision and (
            (cached_revision is not None and revision != cached_revision)
            or (
                revision != prior_revision
                and (
                    prior_revision is not None
                    or cached_entry is not None
                    or session_id in _session_root_spec_cache
                )
            )
        ):
            _logger.info(
                "agent %s changed for %s; resetting session caches",
                agent_id,
                session_id,
                extra={"session_id": session_id},
            )
            # Same agent, new bundle: rebuild the spec like an MCP edit does,
            # keeping the harness process and the harness the server pinned.
            override = _session_harness_overrides.get(session_id)
            _clear_session_agent_caches(session_id)
            if override is not None:
                _session_harness_overrides[session_id] = override
        if agent_id:
            _session_agent_ids[session_id] = agent_id
        if revision:
            _session_agent_revisions[session_id] = revision

    @app.delete("/v1/sessions/{session_id}/resources")
    async def cleanup_session_resources(
        session_id: str,
    ) -> JSONResponse:
        _required_terminal_exit_errors.pop(session_id, None)
        _clean_terminal_exit_responses.pop(session_id, None)
        _codex_terminal_ensure_locks.pop(session_id, None)
        _claude_terminal_ensure_locks.pop(session_id, None)
        _pi_terminal_ensure_locks.pop(session_id, None)
        _cursor_terminal_ensure_locks.pop(session_id, None)
        _kiro_terminal_ensure_locks.pop(session_id, None)
        _antigravity_terminal_ensure_locks.pop(session_id, None)
        _goose_terminal_ensure_locks.pop(session_id, None)
        _qwen_terminal_ensure_locks.pop(session_id, None)
        _kimi_terminal_ensure_locks.pop(session_id, None)
        _hermes_terminal_ensure_locks.pop(session_id, None)
        _repl_terminal_ensure_locks.pop(session_id, None)
        if process_manager is not None:
            await process_manager.release(session_id)
        await resource_registry.cleanup_session(session_id)
        # The session keeps running here (session delete is DELETE /v1/sessions/{id}),
        # and its native transcript still reads the cached attachments.
        await _delete_native_bridge_dirs(
            server_client=server_client,
            session_id=session_id,
            keep_attachment_caches=True,
        )
        if session_id in _session_histories:
            _attachment_restore_pending.add(session_id)
        return JSONResponse(
            status_code=200,
            content={
                "session_id": session_id,
                "object": "session.resources.cleaned",
                "cleaned": True,
            },
        )

    @app.post("/v1/sessions/{session_id}/reset-state")
    async def reset_session_state(session_id: str) -> JSONResponse:
        _required_terminal_exit_errors.pop(session_id, None)
        _clean_terminal_exit_responses.pop(session_id, None)
        _codex_terminal_ensure_locks.pop(session_id, None)
        _claude_terminal_ensure_locks.pop(session_id, None)
        _pi_terminal_ensure_locks.pop(session_id, None)
        _cursor_terminal_ensure_locks.pop(session_id, None)
        _kiro_terminal_ensure_locks.pop(session_id, None)
        _antigravity_terminal_ensure_locks.pop(session_id, None)
        _goose_terminal_ensure_locks.pop(session_id, None)
        _qwen_terminal_ensure_locks.pop(session_id, None)
        _kimi_terminal_ensure_locks.pop(session_id, None)
        _hermes_terminal_ensure_locks.pop(session_id, None)
        _repl_terminal_ensure_locks.pop(session_id, None)
        await _teardown_session_terminals(session_id)
        if process_manager is not None:
            await process_manager.release(session_id)
        await resource_registry.cleanup_session(session_id)
        _clear_session_agent_caches(session_id)
        return JSONResponse(
            status_code=200,
            content={
                "session_id": session_id,
                "object": "session.state_reset",
                "reset": True,
            },
        )

    @app.post("/v1/sessions/{session_id}/agent-cache/reset")
    async def reset_session_agent_cache(session_id: str, request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            body = {}
        agent_id = body.get("agent_id") if isinstance(body, dict) else None
        if not isinstance(agent_id, str) or not agent_id:
            agent_id = _session_agent_ids.get(session_id)
        if not agent_id:
            with contextlib.suppress(OmnigentError, httpx.HTTPError, RuntimeError):
                snapshot = await _session_snapshot(session_id)
                if snapshot.ok and snapshot.agent_id:
                    agent_id = snapshot.agent_id

        _clear_session_agent_caches(session_id)
        return JSONResponse(
            status_code=200,
            content={
                "session_id": session_id,
                "agent_id": agent_id,
                "object": "session.agent_cache_reset",
                "reset": True,
            },
        )

    register_mcp_routes(
        app,
        _publish_event=_publish_event,
        _recover_undrained_subagent_results=_recover_undrained_subagent_results,
        _resolve_conversation_id=_resolve_conversation_id,
        _resolve_session_agent_spec_or_none=_resolve_session_agent_spec_or_none,
        _resolve_session_spec_entry=_resolve_session_spec_entry,
        _session_agent_ids=_session_agent_ids,
        _session_async_tasks=_session_async_tasks,
        _session_harness_name=_session_harness_name,
        _session_inboxes=_session_inboxes,
        _session_runtime_cwd=_session_runtime_cwd,
        _session_explicit_workspace=_session_explicit_workspace,
        _session_spec_cache=_session_spec_cache,
        filesystem_registry=filesystem_registry,
        mcp_execution_registry=mcp_execution_registry,
        permission_tiers=permission_tiers,
        mcp_manager=mcp_manager,
        process_manager=process_manager,
        resource_registry=resource_registry,
        runner_workspace=runner_workspace,
        server_client=server_client,
        spec_resolver=spec_resolver,
        terminal_registry=terminal_registry,
        wake_on_async_result=_wake_on_async_result,
    )

    async def _catch_up_scan() -> None:
        global _server_accepts_inferred_status, _server_accepts_input_only_failures
        invalidate_server_workflow_flag(server_client)
        # The new connection may reach an older server; it must accept inferred status
        # and input-only failures anew.
        _server_accepts_inferred_status = False
        _server_accepts_input_only_failures = False
        recreated_prompts = pending_approvals.notify_server_reconnect()
        if recreated_prompts:
            _logger.info(
                "Recreating %d pending approval or elicitation request(s) after reconnect",
                recreated_prompts,
                extra={"session_id": runner_primary_session_id()},
            )
        # The tunnel just reconnected, which usually means the SERVER restarted
        # (deploy, crash, replica failover) and lost its in-memory session-status
        # cache. This runner did not restart, so every status source still
        # believes its last edge was delivered and nothing re-asserts — a
        # native session mid-turn during the restart would sit on a stale
        # ``idle`` for the rest of the turn. Re-arm them before the item scan
        # below (which skips native harnesses entirely).
        # A server that rejected the background flag may have been upgraded.
        background_reports.resume()
        if pending_work_reports is not None:
            pending_work_reports.resume()
        if resource_registry is not None:
            try:
                resource_registry.resync_session_statuses()
            except Exception:
                _logger.warning(
                    "Session status resync failed after reconnect",
                    exc_info=True,
                    extra={"session_id": runner_primary_session_id()},
                )
        # A server outage at child-completion time fails the wake POST past its
        # bounded retries; the server is reachable again now, so re-deliver
        # those stranded wakes or the parent never learns its child finished.
        _retry_stranded_wakes()
        for session_id in list(_session_histories):
            if _is_native_harness(session_id):
                continue
            catchup_cancel_gen = _known_cancel_generation.get(session_id, 0)
            catchup_turn_token = _cli_runtime_lifecycle.turn_token(session_id)
            try:
                after_id = _last_server_item_id.get(session_id)
                if after_id is None and _supports_in_place_clear(session_id):
                    meta_ok, clear_after = await _session_history.fetch_clear_after_cursor(
                        session_id
                    )
                    if not meta_ok:
                        continue
                    if clear_after is not None:
                        after_id = clear_after
                        _last_server_item_id[session_id] = clear_after
                last_fetched_id: str | None = None
                all_new: list[_JsonObject] = []
                while True:
                    params: dict[str, str] = {
                        "limit": "100",
                        "order": "asc",
                    }
                    if after_id:
                        params["after"] = after_id
                    resp = await server_client.get(
                        f"/v1/sessions/{session_id}/items",
                        params=params,
                        timeout=10.0,
                    )
                    if resp.status_code != 200:
                        break
                    page = resp.json()
                    page_items = page.get("data", [])
                    if not page_items:
                        break
                    all_new.extend(page_items)
                    last_id = page_items[-1].get("id")
                    if last_id:
                        after_id = last_id
                        last_fetched_id = last_id
                    if not page.get("has_more", False):
                        break
                if not all_new:
                    continue
                new_items = await _load_history_as_input(session_id, items=all_new)
                pre_fetch_epoch = _turn_bind_epoch.get(session_id)
                # Filtering queued messages must not promote an older input to replay.
                replay_item = new_items[-1] if new_items else {}
                replay_item_id = replay_item.get("id")
                catchup_model_override: str | None = None
                if (
                    session_id not in _active_turns
                    and replay_item.get("role") == "user"
                    and not _trailing_nonreplayable_item(
                        all_new, _session_harness_name(session_id)
                    )
                    and not (
                        isinstance(replay_item_id, str)
                        and any(
                            body.get("persisted_item_id") == replay_item_id
                            for body in _session_message_buffers.get(session_id, ())
                        )
                    )
                ):
                    override_ok = False
                    for attempt in range(3):
                        if attempt:
                            await asyncio.sleep(0.2 * attempt)
                        override_ok, catchup_model_override = await _read_session_model_override(
                            session_id, timeout=10.0
                        )
                        if override_ok:
                            break
                    if not override_ok:
                        continue
                # A forward can join the queue or land directly in history during
                # any catch-up await. Leave those items out so neither history nor
                # turn execution duplicates them.
                existing_history = _session_histories.get(session_id)
                if existing_history is None:
                    continue
                queued_item_ids = {
                    item_id
                    for body in _session_message_buffers.get(session_id, ())
                    if isinstance(item_id := body.get("persisted_item_id"), str) and item_id
                }
                existing_item_ids = {
                    item_id
                    for item in existing_history
                    if isinstance(item_id := item.get("id"), str) and item_id
                }
                skip_item_ids = queued_item_ids | existing_item_ids
                if skip_item_ids:
                    new_items = [item for item in new_items if item.get("id") not in skip_item_ids]
                existing_history.extend(new_items)
                if last_fetched_id:
                    _last_server_item_id[session_id] = last_fetched_id
                if (
                    session_id not in _active_turns
                    and _turn_bind_epoch.get(session_id) == pre_fetch_epoch
                    and _known_cancel_generation.get(session_id, 0) <= catchup_cancel_gen
                    and session_id not in _cancel_hold
                    and replay_item.get("role") == "user"
                    and (
                        not isinstance(replay_item_id, str) or replay_item_id not in skip_item_ids
                    )
                    and not _trailing_nonreplayable_item(
                        all_new, _session_harness_name(session_id)
                    )
                ):
                    _begin_turn_slot(session_id)
                    _publish_turn_status(session_id, "running")
                    agent_id = _session_agent_ids.get(session_id)
                    msg_body: _JsonObject = {
                        "agent_id": agent_id,
                        "model": agent_id or "",
                        # Catch-up has no live server dispatch carrying renderer state.
                        "browser_renderer_available": False,
                        "_cancel_generation": catchup_cancel_gen,
                    }
                    if catchup_model_override:
                        msg_body["model_override"] = catchup_model_override
                    _turn_task = asyncio.create_task(
                        _run_turn_bg(
                            msg_body,
                            session_id,
                            catchup_turn_token,
                        ),
                        name=f"turn-catchup-{session_id}",
                    )
                    _active_turns[session_id] = _turn_task
                    _turn_task.add_done_callback(
                        _background_tasks.discard,
                    )
                    _background_tasks.add(_turn_task)
                    _catchup_item_id = _trailing_user_item_id(all_new)
                    if _catchup_item_id is not None:
                        _replay_started_item_ids[session_id] = _catchup_item_id
            except (httpx.HTTPError, RuntimeError):
                _logger.warning(
                    "Catch-up scan failed for %s",
                    session_id,
                    exc_info=True,
                )

    app.state.catch_up_scan = _catch_up_scan

    _pane_reaper_registry = getattr(resource_registry, "terminal_registry", None)
    if (
        resource_registry is not None
        and _pane_reaper_registry is not None
        and hasattr(_pane_reaper_registry, "native_panes")
    ):
        from omnigent.harnesses.antigravity_native.bridge import (
            agy_pane_background_task_count,
        )
        from omnigent.harnesses.claude_native.bridge import approval_wait_is_fresh
        from omnigent.native.native_cost_popup import (
            _tmux_last_client_input_at,
            _tmux_window_activity_at,
        )
        from omnigent.runner.tool_dispatch import _publish_terminal_deleted_event
        from omnigent.terminals.pane_reaper import (
            AGY_BACKGROUND_TASK_CAPTURE_TIMEOUT_S,
            BACKGROUND_SHELL_PANE_HOLD_S,
            PANE_OUTPUT_BUSY_WINDOW_S,
            NativePaneActivityUnavailable,
            NativePaneReaper,
            NativePaneStillAlive,
            PaneRef,
        )

        background_shell_hold_since: dict[str, float] = {}
        agy_panes_seen: set[str] = set()

        def _native_panes_for_reaper() -> list[PaneRef]:
            panes: list[PaneRef] = []
            live_instance_ids: set[str] = set()
            for conv_id, name, socket_path in _pane_reaper_registry.native_panes():
                terminal_id = terminal_resource_id(name, "main")
                if is_native_harness(
                    resource_registry.terminal_resource_role(conv_id, terminal_id)
                ):
                    instance = _pane_reaper_registry.get(conv_id, name, "main")
                    if instance is not None:
                        live_instance_ids.add(instance.diagnostic_id)
                        panes.append(
                            PaneRef(
                                conv_id,
                                terminal_id,
                                name,
                                socket_path,
                                instance,
                                sub_agent=_is_sub_agent_session(conv_id),
                            )
                        )
            for gone in background_shell_hold_since.keys() - live_instance_ids:
                del background_shell_hold_since[gone]
            if pending_work_reports is not None:
                agy_panes = {
                    pane.conversation_id for pane in panes if pane.terminal_name == "antigravity"
                }
                for gone in agy_panes_seen - agy_panes:
                    pending_work_reports.forget(gone)
                agy_panes_seen.intersection_update(agy_panes)
            return panes

        async def _server_confirms_turn_in_flight(conv_id: str) -> bool:
            """Whether the server still records the session's turn as in flight.

            Most native turns report their end to the server, which relays it here.
            When that relay is lost, the runner's record says ``running`` until the
            session is deleted; the server's status settles it.

            :param conv_id: Session/conversation id, e.g. ``"conv_abc123"``.
            :returns: ``False`` when the server reports the session settled, after
                updating the runner's record to match; ``True`` otherwise,
                including when the server cannot be asked.
            """
            epoch = _turn_bind_epoch.get(conv_id)
            try:
                resp = await server_client.get(
                    f"/v1/sessions/{conv_id}", params=_SESSION_METADATA_PARAMS, timeout=10.0
                )
                body = resp.json() if resp.status_code == 200 else None
            except Exception:  # noqa: BLE001 - any failure to ask the server keeps the pane
                return True
            status = body.get("status") if isinstance(body, dict) else None
            if not isinstance(status, str) or status in _IN_FLIGHT_SESSION_STATUSES:
                return True
            # A turn that started while the reply was in flight makes the reply stale.
            if (
                conv_id in _active_turns
                or _turn_bind_epoch.get(conv_id) != epoch
                or _native_pane_status.get(conv_id) != "running"
            ):
                return True
            _logger.info(
                "native pane reaper: server reports %s for conversation %s, whose turn "
                "this runner still recorded as running",
                status,
                conv_id,
                extra={"session_id": conv_id},
            )
            _record_native_pane_status(conv_id, status)
            resource_registry.note_external_session_status(conv_id, status)
            return False

        async def _agy_background_count(pane: PaneRef, instance: TerminalInstance) -> int | None:
            try:
                async with asyncio.timeout(AGY_BACKGROUND_TASK_CAPTURE_TIMEOUT_S):
                    capture = await instance.read()
            except TimeoutError:
                return None
            if (
                _pane_reaper_registry.get(pane.conversation_id, "antigravity", "main")
                is not instance
            ):
                return None
            screen = capture.get("screen")
            if not isinstance(screen, str):
                return None
            count = agy_pane_background_task_count(screen)
            if pending_work_reports is not None:
                agy_panes_seen.add(pane.conversation_id)
                pending_work_reports.observe(pane.conversation_id, count)
            return count

        async def _observe_agy_background(pane: PaneRef) -> None:
            if pane.terminal_name == "antigravity" and pane.instance is not None:
                await _agy_background_count(pane, pane.instance)

        async def _native_pane_is_busy(pane: PaneRef) -> bool | None:
            busy = await _native_pane_busy_without_background_shell(pane)
            if pane.terminal_name not in ("claude", "antigravity", "codex"):
                return busy
            instance = _pane_reaper_registry.get(pane.conversation_id, pane.terminal_name, "main")
            if instance is None or (pane.instance is not None and pane.instance is not instance):
                return busy
            instance_id = instance.diagnostic_id
            count = (
                await _agy_background_count(pane, instance)
                if pane.terminal_name == "antigravity"
                and (not busy or pending_work_reports is not None)
                else None
            )
            if busy:
                background_shell_hold_since.pop(instance_id, None)
                return True
            if pane.terminal_name == "claude":
                running = (
                    pane.conversation_id in _sessions_with_background_shell
                    or resource_registry.session_has_reported_background_shells(
                        pane.conversation_id
                    )
                )
            elif pane.terminal_name == "codex":
                running = _native_runtime.codex_pane_background_terminal_status(
                    pane.conversation_id, instance
                )
                if running is None:
                    return False
            else:
                running = count > 0 if count is not None else None
            if running is False:
                background_shell_hold_since.pop(instance_id, None)
                return False
            now = time.monotonic()
            held_since = background_shell_hold_since.setdefault(instance_id, now)
            return running if now - held_since < BACKGROUND_SHELL_PANE_HOLD_S else False

        async def _native_pane_busy_without_background_shell(pane: PaneRef) -> bool:
            conv_id = pane.conversation_id
            if _session_has_cli_retention_protection(
                conv_id, include_background_tasks=pane.terminal_name != "claude"
            ):
                return True
            # A pane parked on a permission prompt emits nothing and reports no
            # active turn, so every signal above reads idle. Reaping it kills the
            # prompt and strands its approval card unanswerable.
            if approval_wait_is_fresh(conv_id):
                return True
            # A settled turn's background agent still works in this pane.
            if resource_registry.session_has_background_agents(conv_id):
                return True
            # An attached viewer alone does not spare the pane (a tab left open
            # overnight kept idle native stacks resident). Count it only when a
            # human drove it recently: a CLI keypress, or any web-bridge event.
            input_at = await asyncio.to_thread(
                _tmux_last_client_input_at, str(pane.socket_path), "main"
            )
            if input_at is not None and time.time() - input_at < PANE_OUTPUT_BUSY_WINDOW_S:
                return True
            instance = _pane_reaper_registry.get(conv_id, pane.terminal_name, "main")
            if instance is not None and instance.client_interaction_within(
                PANE_OUTPUT_BUSY_WINDOW_S
            ):
                return True
            # Output is primary evidence, independent of the status pipeline (a
            # stalled forwarder once froze it and got a live session reaped). The
            # watcher's screen diff ignores title updates and identical repaints.
            screen_changed = (
                instance.screen_changed_within(PANE_OUTPUT_BUSY_WINDOW_S)
                if instance is not None
                else None
            )
            if screen_changed is None:
                # No fresh watcher view: tmux stamps window_activity on every byte.
                activity_at = await asyncio.to_thread(
                    _tmux_window_activity_at, str(pane.socket_path), "main"
                )
                screen_changed = (
                    activity_at is not None
                    and time.time() - activity_at < PANE_OUTPUT_BUSY_WINDOW_S
                )
            if screen_changed:
                return True
            if _native_pane_status.get(conv_id) == "running":
                return await _server_confirms_turn_in_flight(conv_id)
            return False

        async def _reap_native_pane(pane: PaneRef) -> None:
            conv_id = pane.conversation_id
            with _codex_release_attempt(conv_id) as (snapshot, begin_teardown):
                reaped = pane.instance
                if reaped is None:
                    reaped = _pane_reaper_registry.get(conv_id, pane.terminal_name, "main")
                # Launch and ensure paths hold this lock, so a message that re-creates
                # the session waits for the reap, then starts its own pane, forwarder,
                # helper server and relay instead of having them torn down here.
                lock = _native_terminal_ensure_locks[pane.terminal_name].setdefault(
                    conv_id, asyncio.Lock()
                )
                async with lock:
                    _capture_codex_release(conv_id, snapshot)
                    current = _pane_reaper_registry.get(conv_id, pane.terminal_name, "main")
                    if current is not None and current is not reaped:
                        _logger.info(
                            "native pane reaper: pane for conversation %s was replaced after "
                            "it was judged idle; leaving the new one",
                            conv_id,
                            extra={"session_id": conv_id},
                        )
                        raise RuntimeError(
                            "native pane changed or became busy before retention release"
                        )
                    # A message can reuse the pane while the reap waits for the lock.
                    if not pane.allow_busy_release:
                        busy = await _native_pane_is_busy(pane)
                        if busy is None:
                            raise NativePaneActivityUnavailable
                        if busy:
                            _logger.info(
                                "native pane reaper: pane for conversation %s became busy while "
                                "the reap waited; leaving it",
                                conv_id,
                                extra={"session_id": conv_id},
                            )
                            raise RuntimeError(
                                "native pane changed or became busy before retention release"
                            )
                    _capture_codex_release(conv_id, snapshot)
                    outcome = await resource_registry.close_terminal_detailed(
                        pane.conversation_id,
                        pane.terminal_id,
                        expected_instance=pane.instance,
                    )
                    _capture_codex_release(conv_id, snapshot)
                    if outcome == "generation_changed":
                        raise RuntimeError(
                            "native pane generation changed before retention release"
                        )
                    if outcome == "close_failed":
                        raise RuntimeError("native pane close failed before retention release")
                    if outcome == "absent" and pane.instance is not None:
                        probe = await pane.instance.probe_alive()
                        _capture_codex_release(conv_id, snapshot)
                        if probe is not False:
                            raise NativePaneStillAlive(pane.instance, probe)
                    begin_teardown()
                    await _native_runtime.teardown_codex_native_app_server(pane.conversation_id)
                    _capture_codex_release(conv_id, snapshot)
                    await _cancel_auto_forwarder_task(conv_id)
                    _capture_codex_release(conv_id, snapshot)
                    await _native_runtime.teardown_opencode_native_server(conv_id)
                    _capture_codex_release(conv_id, snapshot)
                    if binding := _session_comment_relays.get(conv_id):
                        _discard_comment_relay(conv_id, binding.relay)
                    _publish_terminal_deleted_event(
                        conversation_id=pane.conversation_id,
                        terminal_name=pane.terminal_name,
                        session_key="main",
                        publish_event=_publish_event,
                    )

        app.state.native_pane_reaper = NativePaneReaper(
            list_native_panes=_native_panes_for_reaper,
            is_busy=_native_pane_is_busy,
            reap=_reap_native_pane,
            runtime_token=_cli_runtime_lifecycle.runtime_token,
            finish_retired=lambda conversation_id, terminal_name, token: _finish_retired(
                conversation_id, terminal_name, token
            ),
            idle_timeout_s=native_pane_idle_timeout_s,
            observe_without_reaping=_observe_agy_background if pending_work_reports else None,
        )
    else:
        app.state.native_pane_reaper = None

    def _capture_codex_release(
        session_id: str,
        snapshot: _CodexReleaseSnapshot | None = None,
    ) -> _CodexReleaseSnapshot:
        """Retain exit evidence before teardown can remove the backend registration."""
        current = _native_runtime._AUTO_CODEX_APP_SERVERS.get(session_id)
        current_dir = _native_runtime._AUTO_CODEX_BRIDGE_DIRS.get(session_id)
        if snapshot is None:
            snapshot = _pending_codex_releases.setdefault(
                session_id,
                (current, getattr(current, "resident_incarnation_id", None), current_dir),
            )
        backend, incarnation, launch_dir = snapshot
        if launch_dir is not None and _native_runtime._codex_bridge_registered_to_other_session(
            launch_dir, session_id
        ):
            if _pending_codex_releases.get(session_id) is snapshot:
                _pending_codex_releases.pop(session_id, None)
            raise RuntimeError("Codex backend moved during CLI release")
        if (
            (current is not None and current is not backend)
            or (current_dir is not None and current_dir is not launch_dir)
            or getattr(backend, "resident_incarnation_id", None) != incarnation
        ):
            raise RuntimeError("Codex backend changed during CLI release")
        return snapshot

    @contextlib.contextmanager
    def _codex_release_attempt(
        session_id: str,
    ) -> Iterator[tuple[_CodexReleaseSnapshot, Callable[[], None]]]:
        previous = _pending_codex_releases.get(session_id)
        owns_capture = previous is None or id(previous) not in _active_codex_release_captures
        if owns_capture and previous is not None:
            backend, incarnation, _ = previous
            if backend is None or (
                getattr(backend, "resident_incarnation_id", None) == incarnation
                and backend.exit_confirmed
            ):
                _pending_codex_releases.pop(session_id, None)
                previous = None
        if owns_capture:
            snapshot = _capture_codex_release(session_id)
            _active_codex_release_captures.add(id(snapshot))
        else:
            assert previous is not None
            snapshot = previous
        teardown_started = False

        def begin_teardown() -> None:
            nonlocal teardown_started
            _capture_codex_release(session_id, snapshot)
            teardown_started = True

        try:
            yield snapshot, begin_teardown
        finally:
            backend, incarnation, _ = snapshot
            same_incarnation = getattr(backend, "resident_incarnation_id", None) == incarnation
            unconfirmed = backend is not None and (
                not same_incarnation or not backend.exit_confirmed
            )
            replaced = not same_incarnation or (
                _native_runtime._AUTO_CODEX_APP_SERVERS.get(session_id) is not backend
            )
            if (
                not owns_capture
                and _pending_codex_releases.get(session_id) is snapshot
                and id(snapshot) not in _active_codex_release_captures
            ):
                # The owner timed out on the lifecycle lock and abandoned this
                # capture while this borrower awaited backend closure; the
                # surviving borrower may now retire it.
                owns_capture = True
            if owns_capture:
                _active_codex_release_captures.discard(id(snapshot))
            if (
                owns_capture
                and _pending_codex_releases.get(session_id) is snapshot
                and not (unconfirmed and (teardown_started or previous is snapshot or replaced))
            ):
                _pending_codex_releases.pop(session_id, None)

    async def _finish_cli_release(session_id: str) -> None:
        """Release non-terminal runtime pieces owned by one CLI session."""
        retrying = session_id in _pending_codex_releases
        with _codex_release_attempt(session_id) as (snapshot, begin_teardown):
            codex_backend, _, codex_launch_dir = _capture_codex_release(session_id, snapshot)
            if retrying and codex_backend is not None:
                begin_teardown()
                await codex_backend.close()
                _capture_codex_release(session_id, snapshot)
                if not codex_backend.exit_confirmed:
                    raise RuntimeError("Codex exit is not confirmed before credential scrub")
            resolved_codex_dir = await _codex_native_bridge_dir_for_session(session_id)
            codex_bridge_dir = codex_launch_dir or resolved_codex_dir
            _capture_codex_release(session_id, snapshot)
            begin_teardown()
            if not await _cancel_auto_forwarder_task(session_id):
                raise RuntimeError("native forwarder did not stop before runtime cleanup")
            _capture_codex_release(session_id, snapshot)
            relay_binding = _session_comment_relays.pop(session_id, None)
            if relay_binding is not None:
                relay_binding.relay.close()
            if process_manager is not None:
                if await process_manager.release(session_id) is False:
                    raise RuntimeError("harness subprocess did not exit during CLI release")
            _capture_codex_release(session_id, snapshot)
            await _native_runtime.teardown_codex_native_app_server(session_id)
            _capture_codex_release(session_id, snapshot)
            if codex_backend is not None and not codex_backend.exit_confirmed:
                raise RuntimeError("Codex exit is not confirmed before credential scrub")
            _capture_codex_release(session_id, snapshot)
            from omnigent.harnesses.codex_native.bridge import clear_active_child_turns

            # A stopped forwarder can leave its backend's resumable bridge state behind.
            if codex_bridge_dir.is_dir() and not _native_runtime._codex_bridge_has_other_owner(
                codex_bridge_dir, session_id
            ):
                clear_active_child_turns(codex_bridge_dir)
            # Resume still needs native history, undelivered items and cached attachments.
            await _delete_native_bridge_dirs(
                server_client=server_client,
                session_id=session_id,
                keep_attachment_caches=True,
                keep_session_history=True,
            )
            _capture_codex_release(session_id, snapshot)
            if session_id in _session_histories:
                _attachment_restore_pending.add(session_id)
            from omnigent.runner.subagent_routing import shutdown_session_router
            from omnigent.runner.tool_dispatch import forget_spawn_family

            await asyncio.to_thread(shutdown_session_router, session_id)
            _capture_codex_release(session_id, snapshot)
            forget_spawn_family(session_id)

    async def _finish_retired(session_id: str, terminal_name: str, token: str) -> str | None:
        with _codex_release_attempt(session_id) as (snapshot, begin_teardown):
            try:
                async with _cli_runtime_lock(session_id).exclusive(timeout=1.0):
                    if any(
                        pane.conversation_id == session_id for pane in _native_panes_for_reaper()
                    ):
                        return None
                    if not _cli_runtime_lifecycle.claim_reclaim(
                        session_id, expected_runtime_token=token
                    ):
                        return None
                    try:
                        _capture_codex_release(session_id, snapshot)
                        begin_teardown()
                        await _native_runtime.teardown_codex_native_app_server(session_id)
                        _capture_codex_release(session_id, snapshot)
                        _publish_terminal_deleted_event(
                            conversation_id=session_id,
                            terminal_name=terminal_name,
                            session_key="main",
                            publish_event=_publish_event,
                        )
                        await _finish_cli_release(session_id)
                        _capture_codex_release(session_id, snapshot)
                    except Exception:
                        _cli_runtime_lifecycle.finish_reclaim(session_id, present=True)
                        _logger.exception("native pane retirement tail failed for %s", session_id)
                        return _cli_runtime_lifecycle.runtime_token(session_id)
                    _cli_runtime_lifecycle.finish_reclaim(session_id)
                    return None
            except TimeoutError:
                return token

    @app.get("/v1/sessions/{session_id}/cli-retention")
    async def get_session_cli_retention(
        session_id: str,
        idle_threshold_seconds: float = Query(gt=0, le=604_800),
        host_id: str = Query(min_length=1, max_length=128),
        policy_revision: int = Query(ge=0),
    ) -> JSONResponse:
        """Return an idle snapshot and hand legacy pane TTL ownership to the pool."""
        if not _cli_runtime_lifecycle.observe_policy(
            session_id,
            host_id=host_id,
            revision=policy_revision,
        ):
            return JSONResponse(
                status_code=409,
                content={"session_id": session_id, "status": "stale_policy"},
            )
        reaper = app.state.native_pane_reaper
        snapshot = None
        protected = _session_has_cli_retention_protection(
            session_id, include_background_tasks=False
        )
        if protected:
            if reaper is not None:
                reaper.note_activity(session_id)
            if process_manager is not None:
                process_manager.note_activity(session_id)
        if reaper is not None:
            reaper.manage(session_id)
            pane_snapshot = await reaper.retention_snapshot(
                session_id,
                idle_threshold_s=idle_threshold_seconds,
            )
            if pane_snapshot is not None:
                snapshot = {
                    **pane_snapshot,
                    "present": True,
                    "supported": True,
                    "activity_token": f"pane:{pane_snapshot['activity_token']}",
                }
                if process_manager is not None:
                    process_manager.manage_for_retention(session_id)
            else:
                reaper.unmanage(session_id)
        if snapshot is None and process_manager is not None:
            if not protected and _session_background_task_counts.get(session_id, 0) > 0:
                protected = True
                process_manager.note_activity(session_id)
            process_manager.manage_for_retention(session_id)
            snapshot = await process_manager.retention_snapshot(
                session_id,
                idle_threshold_s=idle_threshold_seconds,
            )
            if snapshot is None or not snapshot.get("supported"):
                process_manager.unmanage_for_retention(session_id)
            elif isinstance(snapshot.get("activity_token"), str):
                snapshot["activity_token"] = f"harness:{snapshot['activity_token']}"
        if snapshot is not None and protected:
            snapshot.update({"busy": True, "eligible": False, "idle_seconds": 0.0})
        if snapshot is None:
            return JSONResponse(
                status_code=200,
                content={
                    "session_id": session_id,
                    "host_id": host_id,
                    "policy_revision": policy_revision,
                    "runtime_generation": _cli_runtime_lifecycle.runtime_token(session_id),
                    "present": False,
                    "supported": reaper is not None or process_manager is not None,
                },
            )
        return JSONResponse(
            status_code=200,
            content={
                "session_id": session_id,
                "host_id": host_id,
                "policy_revision": policy_revision,
                "runtime_generation": _cli_runtime_lifecycle.runtime_token(session_id),
                **snapshot,
            },
        )

    @app.post("/v1/sessions/{session_id}/cli-retention/reset")
    async def reset_session_cli_retention(
        session_id: str,
        request: Request,
    ) -> JSONResponse:
        """Return one session to legacy pane/harness TTL ownership."""
        try:
            body = await request.json()
        except (json.JSONDecodeError, TypeError, ValueError):
            body = None
        host_id = body.get("host_id") if isinstance(body, dict) else None
        policy_revision = body.get("policy_revision") if isinstance(body, dict) else None
        if (
            not isinstance(host_id, str)
            or not host_id
            or isinstance(policy_revision, bool)
            or not isinstance(policy_revision, int)
            or policy_revision < 0
        ):
            return JSONResponse(
                status_code=400,
                content={"error": "invalid_input", "detail": "invalid retention reset"},
            )
        # Exclusive: a retention reset re-owns the runtime, so no turn, no
        # handshake and no pane creation may be mid-flight across it.
        async with _cli_runtime_lock(session_id).exclusive():
            if not _cli_runtime_lifecycle.observe_reset(
                session_id, host_id=host_id, revision=policy_revision
            ):
                return JSONResponse(
                    status_code=409,
                    content={
                        "session_id": session_id,
                        "status": (
                            "stale_host"
                            if _cli_runtime_lifecycle._state(session_id).policy_host_id != host_id
                            else "stale_policy"
                        ),
                    },
                )
            reaper = app.state.native_pane_reaper
            if reaper is not None:
                reaper.unmanage(session_id)
            if process_manager is not None:
                process_manager.unmanage_for_retention(session_id)
        return JSONResponse(
            status_code=200,
            content={"session_id": session_id, "status": "reset"},
        )

    async def _release_session_cli_retention_locked(
        session_id: str,
        body: dict[str, Any],
    ) -> JSONResponse:
        """Execute one release while holding the session lifecycle lock."""
        reaper = app.state.native_pane_reaper
        reason = body["reason"]
        if reason == "idle_pool_overflow":
            threshold = body.get("idle_threshold_seconds")
            token = body.get("expected_activity_token")
            runtime_generation = body.get("runtime_generation")
            policy_host_id = body.get("host_id")
            policy_revision = body.get("policy_revision")
            if (
                isinstance(threshold, bool)
                or not isinstance(threshold, (int, float))
                or threshold <= 0
                or not isinstance(token, str)
                or not token
                or not isinstance(runtime_generation, str)
                or not runtime_generation
                or not isinstance(policy_host_id, str)
                or not policy_host_id
                or isinstance(policy_revision, bool)
                or not isinstance(policy_revision, int)
                or policy_revision < 0
            ):
                return JSONResponse(
                    status_code=400,
                    content={"error": "invalid_input", "detail": "invalid idle release guard"},
                )
            if not _cli_runtime_lifecycle.policy_matches(
                session_id,
                host_id=policy_host_id,
                revision=policy_revision,
            ):
                return JSONResponse(
                    status_code=409,
                    content={"session_id": session_id, "status": "stale_policy"},
                )
            pane_release = token.startswith("pane:") and reaper is not None
            if _session_has_cli_retention_protection(
                session_id, include_background_tasks=not pane_release
            ):
                if reaper is not None:
                    reaper.note_activity(session_id)
                if process_manager is not None:
                    process_manager.note_activity(session_id)
                return JSONResponse(
                    status_code=409,
                    content={"session_id": session_id, "status": "busy"},
                )
            if not _cli_runtime_lifecycle.claim_reclaim(
                session_id,
                expected_runtime_token=runtime_generation,
                policy_host_id=policy_host_id,
                policy_revision=policy_revision,
            ):
                return JSONResponse(
                    status_code=409,
                    content={"session_id": session_id, "status": "stale_generation"},
                )
            if token.startswith("pane:") and reaper is not None:
                release_status = await reaper.release_if_idle(
                    session_id,
                    idle_threshold_s=float(threshold),
                    expected_activity_token=token.removeprefix("pane:"),
                )
            elif token.startswith("harness:") and process_manager is not None:
                release_status = await process_manager.release_if_retention_idle(
                    session_id,
                    idle_threshold_s=float(threshold),
                    expected_activity_token=token.removeprefix("harness:"),
                )
            else:
                _cli_runtime_lifecycle.finish_reclaim(session_id, present=True)
                return JSONResponse(
                    status_code=400,
                    content={"error": "invalid_input", "detail": "unknown idle release token"},
                )
            # An already-gone harness/pane still owns the cleanup tail:
            # the forwarder, relay, exited-handle close, app-server
            # teardown, bridge dirs, router and spawn family are
            # session-level pieces no reaper covers, and staying marked
            # present would report a dead runtime as live.
            if release_status not in {"released", "absent"}:
                _cli_runtime_lifecycle.finish_reclaim(session_id, present=True)
                status_code = 409 if release_status in {"busy", "stale", "not_eligible"} else 200
                return JSONResponse(
                    status_code=status_code,
                    content={"session_id": session_id, "status": release_status},
                )
        else:
            archive_scope_id = body.get("archive_scope_id")
            archive_revision = body.get("archive_revision")
            if (
                not isinstance(archive_scope_id, str)
                or not archive_scope_id
                or isinstance(archive_revision, bool)
                or not isinstance(archive_revision, int)
                or not _cli_runtime_lifecycle.archive_fence_matches(
                    session_id,
                    scope_id=archive_scope_id,
                    revision=archive_revision,
                )
            ):
                return JSONResponse(
                    status_code=409,
                    content={"session_id": session_id, "status": "stale_archive"},
                )
            if not _cli_runtime_lifecycle.claim_reclaim(session_id):
                return JSONResponse(
                    status_code=409,
                    content={"session_id": session_id, "status": "reclaiming"},
                )
            release_status = "absent" if reaper is None else await reaper.release_now(session_id)
            if release_status == "failed":
                _cli_runtime_lifecycle.finish_reclaim(session_id, present=True)
                return JSONResponse(
                    status_code=500,
                    content={"session_id": session_id, "status": "failed"},
                )
        try:
            await _finish_cli_release(session_id)
        except BaseException:
            _cli_runtime_lifecycle.finish_reclaim(session_id, present=True)
            raise
        _cli_runtime_lifecycle.finish_reclaim(session_id)
        if body["reason"] == "archive":
            rotations_started.pop(session_id, None)
            _reset_acp_auto_compact(session_id)
        return JSONResponse(
            status_code=200,
            content={"session_id": session_id, "status": "released"},
        )

    @app.post("/v1/sessions/{session_id}/cli-retention/release")
    async def release_session_cli_retention(session_id: str, request: Request) -> JSONResponse:
        """Release a conditionally idle CLI or force one closed for archive."""
        try:
            body = await request.json()
        except (json.JSONDecodeError, TypeError, ValueError):
            body = None
        if not isinstance(body, dict) or body.get("reason") not in {
            "idle_pool_overflow",
            "archive",
        }:
            return JSONResponse(
                status_code=400,
                content={"error": "invalid_input", "detail": "invalid CLI release reason"},
            )
        if body["reason"] == "archive":
            archive_scope_id = body.get("archive_scope_id", session_id)
            archive_revision = body.get("archive_revision")
            if not isinstance(archive_scope_id, str) or not archive_scope_id:
                return JSONResponse(
                    status_code=400,
                    content={"error": "invalid_input", "detail": "invalid archive scope"},
                )
            if archive_revision is None:
                # Compatibility for an older Server: establish a monotonic
                # local fence that a later versioned unarchive can supersede.
                archive_revision = (
                    _cli_runtime_lifecycle.archive_revision(session_id, archive_scope_id) + 1
                )
            if (
                isinstance(archive_revision, bool)
                or not isinstance(archive_revision, int)
                or archive_revision < 0
            ):
                return JSONResponse(
                    status_code=400,
                    content={"error": "invalid_input", "detail": "invalid archive revision"},
                )
            if not _cli_runtime_lifecycle.observe_archive_state(
                session_id,
                scope_id=archive_scope_id,
                revision=archive_revision,
                archived=True,
            ):
                return JSONResponse(
                    status_code=409,
                    content={"session_id": session_id, "status": "stale_archive"},
                )
            body["archive_scope_id"] = archive_scope_id
            body["archive_revision"] = archive_revision
            # A message held for a busy pane or a prompt must not be sent after archive.
            _cancel_claude_prompt_waiter(session_id)
            # Interrupt outside the lifecycle lock: a background turn holds it
            # shared for its full runtime-start/stream section, so cancellation
            # is what makes it release promptly for archive teardown.
            harness = _session_harness_name(session_id)
            await _native_interrupt_runner.stop(harness, session_id)
            await _cancel_inprocess_turn(session_id)
        # Exclusive: teardown destroys the runtime, so it waits until every
        # user — turn, handshake, pane creation — has left.
        async with _cli_runtime_lock(session_id).exclusive():
            return await _release_session_cli_retention_locked(session_id, body)

    @app.post("/v1/sessions/{session_id}/cli-retention/archive-state")
    async def update_session_cli_archive_state(
        session_id: str,
        request: Request,
    ) -> Response:
        """Apply the Server's versioned archive fence and optional turn interrupt."""
        try:
            body = await request.json()
        except (json.JSONDecodeError, TypeError, ValueError):
            body = None
        revision = body.get("archive_revision") if isinstance(body, dict) else None
        archived = body.get("archived") if isinstance(body, dict) else None
        scope_id = body.get("archive_scope_id") if isinstance(body, dict) else None
        interrupt_turn = body.get("interrupt_turn") is True if isinstance(body, dict) else False
        if (
            isinstance(revision, bool)
            or not isinstance(revision, int)
            or revision < 0
            or not isinstance(archived, bool)
            or not isinstance(scope_id, str)
            or not scope_id
        ):
            return JSONResponse(
                status_code=400,
                content={"error": "invalid_input", "detail": "invalid archive state"},
            )
        if interrupt_turn and archived:
            # The running turn holds the runtime's shared lock. Fence new
            # work synchronously before interrupting it, outside that lock.
            applied = _cli_runtime_lifecycle.observe_archive_state(
                session_id,
                scope_id=scope_id,
                revision=revision,
                archived=True,
            )
            if applied and _cli_runtime_lifecycle.begin_archive_interrupt(
                session_id, scope_id=scope_id, revision=revision
            ):
                try:
                    if (
                        session_id in _active_turns
                        or session_id in _claude_prompt_waiters
                        or _native_pane_status.get(session_id) in ("running", "waiting")
                        or resource_registry.session_turn_is_active(session_id)
                        or (
                            process_manager is not None
                            and process_manager.has_active_turn(session_id)
                        )
                    ):
                        response = await _interrupt_session_turn(session_id)
                        if response.status_code >= 400:
                            return response
                finally:
                    _cli_runtime_lifecycle.finish_archive_interrupt(session_id)
        else:
            # Serialize ordinary archive-state changes with runtime initialization.
            async with _cli_runtime_lock(session_id).exclusive():
                applied = _cli_runtime_lifecycle.observe_archive_state(
                    session_id,
                    scope_id=scope_id,
                    revision=revision,
                    archived=archived,
                )
        return JSONResponse(
            status_code=200 if applied else 409,
            content={
                "session_id": session_id,
                "status": "applied" if applied else "stale_archive",
            },
        )

    app.state.finish_cli_release = _finish_cli_release

    return app


def create_runner_app_from_env() -> FastAPI:
    """Lightweight uvicorn ``--factory`` entry point for transport subprocesses.

    Reads ``RUNNER_SERVER_URL`` from the environment and constructs a
    minimal :class:`httpx.AsyncClient` for the Omnigent server, then delegates
    to :func:`create_runner_app` with no :class:`HarnessProcessManager`,
    no spec resolver, and no terminal registry.

    Used as the default ``app_factory_path`` for
    :class:`~omnigent.runner.transports.tcp.RunnerTCPSubprocess` and
    :class:`~omnigent.runner.transports.uds.RunnerSubprocess`.  It is
    intentionally lighter than :func:`omnigent.runner._entry.create_app`
    so transport smoke tests start quickly without spawning harness pools
    or sweeping orphan directories.

    :returns: A :class:`FastAPI` runner app backed by an httpx client
        pointed at ``RUNNER_SERVER_URL``.
    :raises RuntimeError: If ``RUNNER_SERVER_URL`` is not set in the
        environment.
    """
    import os

    import httpx

    server_url = os.environ.get("RUNNER_SERVER_URL", "").strip()
    if not server_url:
        raise RuntimeError("RUNNER_SERVER_URL is required for the runner subprocess factory")
    from omnigent.cli_auth import open_server_client

    server_client = open_server_client(server_url, timeout=httpx.Timeout(5.0, read=None))
    return create_runner_app(server_client=server_client)


class SessionAgentMissingError(RuntimeError):
    """The session's agent no longer resolves (for example it was removed).

    A ``RuntimeError`` so every existing spec-resolve handler still catches it;
    the turn route reports it as ``session_agent_missing`` with fork guidance.
    """


async def _resolve_harness_config(
    *,
    agent_id: str | None,
    spec_resolver: SpecResolver | None,
    session_id: str | None = None,
    model_override: str | None = None,
    harness_override: str | None = None,
    sub_agent_name: str | None = None,
    cwd: Path | None = None,
    resource_registry: SessionResourceRegistry | None = None,
    effective_spec_entry: _SpecEntry | None = None,
) -> tuple[str, dict[str, str] | None]:
    """Resolve worker settings for callers that do not dispatch a conversation turn."""
    launch = await _resolve_harness_launch(
        agent_id=agent_id,
        spec_resolver=spec_resolver,
        session_id=session_id,
        model_override=model_override,
        harness_override=harness_override,
        sub_agent_name=sub_agent_name,
        cwd=cwd,
        resource_registry=resource_registry,
        effective_spec_entry=effective_spec_entry,
    )
    return launch.harness, launch.spawn_env


async def _resolve_harness_launch(
    *,
    agent_id: str | None,
    spec_resolver: SpecResolver | None,
    session_id: str | None = None,
    model_override: str | None = None,
    harness_override: str | None = None,
    sub_agent_name: str | None = None,
    cwd: Path | None = None,
    resource_registry: SessionResourceRegistry | None = None,
    effective_spec_entry: _SpecEntry | None = None,
) -> _HarnessLaunch:
    """Resolve harness type + spawn-env from the agent spec.

    :param agent_id: Agent id to resolve the spec for.
    :param spec_resolver: Resolver that returns the spec for *agent_id*.
    :param session_id: Session/conversation id, threaded to the resolver.
    :param model_override: Per-session ``/model`` override, applied to the
        spawn-env model so it takes effect on the SDK harnesses.
    :param harness_override: Per-session brain-harness override (validated
        at session create, forwarded by the server in the message body),
        e.g. ``"pi"``. Replaces the spec's ``executor.config.harness``.
    :param sub_agent_name: For a sub-agent session, the dispatched
        sub-agent's name (e.g. ``"claude_code"``). The bound *agent_id*
        resolves to the PARENT spec, so without this swap a child's turn
        resolves the parent's harness (``claude-sdk``) and the process
        manager respawns — tearing down the child's live ``claude-native``
        terminal ("Bridge closed: terminal resource not found"). When set,
        the parent entry is swapped for the child's — spec AND bundle dir —
        via :func:`_resolve_sub_agent_spec_entry` before harness derivation,
        so the spawn-env advertises the child's bundle rather than the
        parent's. ``None`` for top-level sessions.
    :param cwd: Runtime working directory for harnesses that need it.
    :param effective_spec_entry: Trusted selected spec with launch transforms applied.
    :returns: Selected harness, spawn environment, and the gated spec that owns them.
    :raises RuntimeError: When a spec_resolver is configured but the spec
        cannot be resolved. Callers catch this to surface a clean error
        rather than spawning an invalid harness subprocess.
    """
    spec_entry = effective_spec_entry
    if spec_entry is None and agent_id and spec_resolver:
        spec_entry = await spec_resolver(agent_id, session_id)
    if spec_entry is not None:
        needs_start_gate = effective_spec_entry is None
        spec = _unwrap_resolved_spec(spec_entry)
        workdir = _resolved_spec_workdir(spec_entry)
        if spec is not None:
            # Swap to the sub-agent's own spec so its harness (not the
            # parent's) drives the turn. Mirrors the POST /v1/sessions and
            # _run_turn_bg swaps; applied here so the harness-HTTP path is
            # sub-agent-aware too, even after a reconnect drops the
            # in-memory _session_sub_agent_names map.
            # The child's bundle dir comes from the same resolution, so the
            # spawn-env below advertises the child's bundle — not the
            # parent's, whose skills and tools the child has no claim to.
            if sub_agent_name and (effective_spec_entry is None or spec.name != sub_agent_name):
                sub_entry = _native_runtime._resolve_sub_agent_spec_entry(
                    spec_entry, sub_agent_name
                )
                if sub_entry is None:
                    _warn_unresolved_sub_agent(session_id, sub_agent_name, spec)
                else:
                    sub_spec = _unwrap_resolved_spec(sub_entry)
                    needs_start_gate = needs_start_gate or sub_spec is not spec
                    spec_entry = sub_entry
                    spec = sub_spec
                    workdir = _resolved_spec_workdir(sub_entry)
            raw_harness = (
                harness_override or spec.executor.config.get("harness") or spec.executor.type
            )
            harness = canonicalize_harness(raw_harness) or raw_harness
            if needs_start_gate:
                spec = await _apply_agent_start_gate(spec, harness)
            spawn_env = _build_spawn_env_from_spec(
                spec,
                raw_harness,
                cwd=cwd,
                workdir=workdir,
                model_override=model_override,
                session_id=session_id,
                resource_registry=resource_registry,
            )
            return _HarnessLaunch(harness, spawn_env, _rewrap_like(spec_entry, spec, workdir))

    if spec_resolver is not None:
        # spec_resolver is configured but either agent_id was not provided or
        # the resolver returned no spec. Fail loud rather than silently falling
        # through to the test-only harness and spawning a broken subprocess.
        if not agent_id:
            raise RuntimeError(
                "Cannot select a harness: agent_id is missing and a spec_resolver "
                "is configured. Ensure agent_id is forwarded in the turn body."
            )
        # With a session, the resolver returns None only when the server no
        # longer has the session's agent (a 404, e.g. after the agent is removed).
        missing = SessionAgentMissingError if session_id else RuntimeError
        raise missing(f"No agent spec found for agent_id={agent_id!r}; cannot select a harness.")

    # Fallback for tests that register a custom harness in _HARNESS_MODULES
    # (spec_resolver is None in the test runner).
    return _HarnessLaunch("runner-test-default", None, None)


# The per-harness env var that carries the model into the spawn-env (SDK /
# in-process) harnesses. Used to apply a per-session ``/model`` override at
# highest precedence — see :func:`_build_spawn_env_from_spec`.
_HARNESS_MODEL_ENV_KEY: dict[str, str] = {
    "claude-sdk": "HARNESS_CLAUDE_SDK_MODEL",
    "codex": "HARNESS_CODEX_MODEL",
    "pi": "HARNESS_PI_MODEL",
    "openai-agents": "HARNESS_OPENAI_AGENTS_MODEL",
    "cursor": "HARNESS_CURSOR_MODEL",
    # cursor-native is intentionally omitted here (and from
    # model_override._SDK_MODEL_OVERRIDE_HARNESSES): like the other native CLIs
    # (claude-native, codex-native) it receives the model as a ``--model`` argv
    # at terminal launch (see ``_auto_create_cursor_terminal``), not via a
    # spawn-env var. ``harness_supports_model_override`` already returns True for
    # it because it is a native harness.
    "antigravity": "HARNESS_ANTIGRAVITY_MODEL",
    # Kimi reads ``HARNESS_KIMI_MODEL`` in
    # :mod:`omnigent.inner.kimi_executor`; without this mapping a per-session
    # ``/model`` override would silently drop on the kimi harness path.
    "kimi": "HARNESS_KIMI_MODEL",
    "qwen": "HARNESS_QWEN_MODEL",
    "goose": "HARNESS_GOOSE_MODEL",
    "copilot": "HARNESS_COPILOT_MODEL",
}
_HARNESS_MODEL_ENV_KEY = model_env_keys()


def _compatible_stream_spawn_env(harness: str, value: object) -> dict[str, str]:
    """Keep legacy model overrides without accepting launcher or policy settings."""
    if not isinstance(value, dict):
        raise ValueError("spawn_env must be an object")
    model_key = _HARNESS_MODEL_ENV_KEY.get(canonicalize_harness(harness) or harness)
    if model_key is None or model_key not in value:
        return {}
    model = value[model_key]
    if not isinstance(model, str) or "\0" in model:
        raise ValueError("spawn_env model override must be a string without NUL characters")
    return {model_key: model}


class _SpawnEnvBuilder(Protocol):
    def __call__(
        self,
        spec: object,
        *,
        cwd: Path | None,
        workdir: Path | None,
    ) -> dict[str, str]:
        raise NotImplementedError


class _ModelCopyValue(Protocol):
    def model_copy(self, *, update: Mapping[str, object]) -> object: ...


async def _ensure_session_subagent_router(
    session_id: str,
    harness: str | None,
    *,
    server_client: httpx.AsyncClient | None,
    routing_class: SessionRoutingClass | None = None,
) -> None:
    """Start this session's subagent-routing endpoint.

    Only for the SDK harness families: the native terminals know their own
    bridge directory and start the router from their launch paths, where
    the harness's hooks are also pointed at it.

    Started for Smart Routing sessions only: a plain session must not carry
    the loopback server, its on-disk bearer token, or an in-process hook on
    every ``Task`` for a verdict the server never routes. On the codex SDK
    arm the advertisement also turns generated hooks and the routed-spawn
    tool pre-approvals on, and those spawns already route through
    session-create, so there it takes auto-harness.

    Never raises: ``ensure_session_router_quietly`` owns the bridge-dir
    resolution too, so a hostile or pre-existing ``$TMPDIR`` root cannot
    fail session creation for harnesses that do not even use routing.

    :param session_id: Session/conversation identifier.
    :param harness: Canonical harness name, e.g. ``"claude-sdk"``.
    :param server_client: Runner→server client the relay forwards on.
        ``None`` (in-process tests) skips the start.
    :param routing_class: The session's Smart Routing class. ``None``
        reads whatever was stamped at session init, which for an unknown
        session is the plain class.
    """
    from omnigent.runner.subagent_routing import ensure_session_router_quietly

    if is_native_harness(harness):
        return
    resolved = routing_class if routing_class is not None else session_routing_class(session_id)
    ensure_session_router_quietly(
        session_id,
        server_client=server_client,
        harness=harness,
        routing_class=resolved,
    )


async def _with_claude_sdk_auto_mode(
    spawn_env: dict[str, str] | None,
    harness: str,
    session_id: str,
    server_client: httpx.AsyncClient | None,
) -> dict[str, str] | None:
    """Stamp the owner's Claude ``autoMode`` lists on a claude-sdk worker's spawn env.

    Read on every worker request, so whichever spawn happens next carries the saved lists.

    :param spawn_env: Spawn environment overrides, or ``None``.
    :param harness: Harness the worker runs, e.g. ``"claude-sdk"``.
    :param session_id: Session the worker serves.
    :param server_client: The runner's server client.
    :returns: *spawn_env* with ``HARNESS_CLAUDE_SDK_AUTO_MODE`` set when lists are saved.
    """
    if canonicalize_harness(harness) != "claude-sdk":
        return spawn_env
    from omnigent.official_permission_rules import (
        CLAUDE_SDK_AUTO_MODE_ENV,
        claude_auto_mode_settings,
        fetch_official_rules,
    )

    block = claude_auto_mode_settings(
        await fetch_official_rules(server_client, session_id, "claude-sdk")
    )
    if block is None:
        return spawn_env
    return {**(spawn_env or {}), CLAUDE_SDK_AUTO_MODE_ENV: json.dumps(block, ensure_ascii=False)}


def _build_spawn_env_from_spec(
    spec: AgentSpec,
    harness: str,
    *,
    cwd: Path | None = None,
    workdir: Path | None = None,
    model_override: str | None = None,
    session_id: str | None = None,
    resource_registry: SessionResourceRegistry | None = None,
) -> dict[str, str] | None:
    """Build spawn-env from spec — mirrors workflow.py's helpers.

    :param spec: The resolved agent spec.
    :param harness: Requested harness, including any ``acp:<slug>`` selection.
    :param cwd: Runtime working directory for harnesses that need it.
    :param workdir: Bundle workdir, threaded to the builders.
    :param session_id: Session/conversation id, used to hand the harness
        this session's subagent-routing endpoint. ``None`` omits it.
    :param model_override: The per-session ``/model`` override, e.g.
        ``"claude-sonnet-4-6"``, or ``None``. When set, it selects the effective
        executor model before provider defaults or catalog discovery, so
        ``/model`` actually takes effect on
        the SDK / in-process harnesses. (The native CLIs honor the override
        via ``--model`` in :func:`_build_claude_native_base_args`; the
        SDK harnesses have no such arg, so the override must land in the
        env var here.)
    :returns: The spawn-env dict, or ``None`` for native / unknown harnesses.
    """
    # Namespaced generic-ACP ids (``acp:<slug>``) canonicalize to ``acp`` so the
    # dispatch, model-key lookup, and logging below all key off the base harness;
    # the concrete agent's slug must also reach the command and model resolvers.
    requested_harness = harness
    harness = canonicalize_harness(harness) or harness
    if requested_harness.startswith("acp:"):
        spec = dataclasses.replace(
            spec,
            executor=dataclasses.replace(
                spec.executor, config={**spec.executor.config, "harness": requested_harness}
            ),
        )
    from omnigent.sandbox.copy_on_write import validate_copy_on_write_harness

    try:
        validate_copy_on_write_harness(getattr(spec, "os_env", None), harness)
    except ValueError as exc:
        raise _CopyOnWriteSetupError(str(exc)) from exc
    effective_spec = spec
    from omnigent.inference_config import load_runtime_inference_config, parse_inference_config

    has_inference_bindings = bool(parse_inference_config(load_runtime_inference_config()))
    if has_inference_bindings and dataclasses.is_dataclass(spec):
        declared_harness = str(spec.executor.config.get("harness") or "")
        identity = (
            requested_harness
            if requested_harness.startswith("acp:")
            else declared_harness
            if harness == "acp" and declared_harness.startswith("acp:")
            else harness
        )
        effective_spec = dataclasses.replace(
            spec,
            executor=dataclasses.replace(
                spec.executor,
                config={**spec.executor.config, "harness": identity},
            ),
        )

    def _with_executor_model(base_spec: AgentSpec, model: str | None) -> AgentSpec:
        executor = getattr(base_spec, "executor", None)
        if dataclasses.is_dataclass(base_spec) and dataclasses.is_dataclass(executor):
            return dataclasses.replace(
                base_spec,
                executor=dataclasses.replace(base_spec.executor, model=model),
            )
        if hasattr(base_spec, "model_copy") and hasattr(executor, "model_copy"):
            copied_executor = cast(_ModelCopyValue, executor).model_copy(update={"model": model})
            return cast(
                AgentSpec,
                cast(_ModelCopyValue, base_spec).model_copy(update={"executor": copied_executor}),
            )
        return base_spec

    launch_default_spec = effective_spec
    if model_override is not None:
        effective_spec = _with_executor_model(effective_spec, model_override)
    acp_default_model: str | None = None
    if is_acp_harness(harness):
        from omnigent.models.model_catalog import _acp_launch_model, validate_acp_model

        acp_identity = requested_harness if requested_harness.startswith("acp:") else None
        acp_default_model = _acp_launch_model(
            launch_default_spec, harness=harness if harness in ACP_CLI_HARNESSES else acp_identity
        )
        if harness == "acp":
            validate_acp_model(launch_default_spec, acp_default_model)
            validate_acp_model(launch_default_spec, model_override)
    try:
        from omnigent.runtime.workflow import (
            _build_acp_cli_spawn_env,
            _build_acp_spawn_env,
            _build_antigravity_spawn_env,
            _build_claude_sdk_spawn_env,
            _build_codex_spawn_env,
            _build_copilot_spawn_env,
            _build_cursor_spawn_env,
            _build_goose_spawn_env,
            _build_hermes_spawn_env,
            _build_kimi_spawn_env,
            _build_openai_agents_sdk_spawn_env,
            _build_pi_spawn_env,
            _build_qwen_spawn_env,
        )

        if harness == "claude-sdk":
            env = _build_claude_sdk_spawn_env(effective_spec, cwd=cwd, workdir=workdir)
        elif harness == "codex":
            env = _build_codex_spawn_env(effective_spec, cwd=cwd, workdir=workdir)
            env[PRIMARY_SESSION_ID_ENV_VAR] = session_id or ""
            env["HARNESS_CODEX_SKILLS_DIR"] = (
                str(resource_registry.codex_skills_dir(session_id))
                if resource_registry is not None and session_id is not None
                else ""
            )
        elif harness == "pi":
            env = _build_pi_spawn_env(effective_spec, cwd=cwd, workdir=workdir)
            if model_override is not None:
                from omnigent.inference_config import ModelNotAllowedError

                try:
                    default_env = _build_pi_spawn_env(
                        launch_default_spec, cwd=cwd, workdir=workdir
                    )
                except ModelNotAllowedError:
                    if (
                        getattr(getattr(launch_default_spec, "executor", None), "model", None)
                        is None
                    ):
                        raise
                    # An obsolete spec pin must not block an allowed override.
                    default_env = _build_pi_spawn_env(
                        _with_executor_model(launch_default_spec, None),
                        cwd=cwd,
                        workdir=workdir,
                    )
                env["HARNESS_PI_DEFAULT_MODEL"] = default_env.get("HARNESS_PI_MODEL", "")
        elif harness == "openai-agents":
            env = _build_openai_agents_sdk_spawn_env(effective_spec)
        elif harness == "cursor":
            env = _build_cursor_spawn_env(effective_spec, cwd=cwd, workdir=workdir)
        elif harness == "antigravity":
            env = _build_antigravity_spawn_env(effective_spec)
        elif harness == "kimi":
            env = _build_kimi_spawn_env(effective_spec, cwd=cwd)
        elif harness == "hermes":
            env = _build_hermes_spawn_env(effective_spec, cwd=cwd, workdir=workdir)
        elif harness == "qwen":
            env = _build_qwen_spawn_env(effective_spec, cwd=cwd, workdir=workdir)
        elif harness == "goose":
            env = _build_goose_spawn_env(effective_spec, cwd=cwd, workdir=workdir)
        elif harness == "acp":
            env = _build_acp_spawn_env(effective_spec, cwd=cwd, workdir=workdir)
            # Reset uses the original default even when the process launched
            # with a session override. Empty defers to the vendor's first model.
            env["HARNESS_ACP_DEFAULT_MODEL"] = acp_default_model or ""
        elif harness == "copilot":
            env = _build_copilot_spawn_env(effective_spec, cwd=cwd, workdir=workdir)
        elif harness in ACP_CLI_HARNESSES:
            # Builtin ACP CLI harnesses (one catalog row each) share a single
            # builder; the row supplies the command, label, and install info.
            env = _build_acp_cli_spawn_env(
                effective_spec, harness=harness, cwd=cwd, workdir=workdir, session_id=session_id
            )
            env["HARNESS_ACP_DEFAULT_MODEL"] = acp_default_model or ""
        else:
            builder_path = spawn_env_builders().get(harness)
            if builder_path is not None:
                builder = load_object(builder_path)
                if not callable(builder):
                    raise TypeError(f"spawn environment builder {builder_path!r} is not callable")
                env = cast(_SpawnEnvBuilder, builder)(
                    effective_spec,
                    cwd=cwd,
                    workdir=workdir,
                )
            else:
                # Native terminal harnesses and unknown harnesses build env elsewhere.
                return None
    except ImportError:
        return None

    if env is not None:
        from omnigent.inner.agent_env import desktop_session_passthrough, strip_desktop_session_env

        env = strip_desktop_session_env(env)
        env.update(desktop_session_passthrough(effective_spec.os_env))
        if resource_registry is not None and session_id is not None:
            env.update(resource_registry.client_surface_env(session_id))

    if (
        env is not None
        and spec.os_env is not None
        and spec.os_env.sandbox is not None
        and any(p.copy_on_write for p in spec.os_env.sandbox.write_path_specs)
    ):
        from omnigent.sandbox.copy_on_write import (
            SHARED_ENVIRONMENT_VAR,
            export_shared_environment,
        )

        try:
            if resource_registry is None or session_id is None:
                raise ValueError("copy_on_write harnesses require a session resource registry")
            environment = resource_registry.resolve_environment(
                session_id, DEFAULT_ENVIRONMENT_ID, spec
            )
            policy = getattr(environment, "sandbox", None)
            if policy is None:
                raise ValueError("copy_on_write requires a local sandbox environment")
            environment.prepare_sandbox(policy)
            env[SHARED_ENVIRONMENT_VAR] = export_shared_environment(policy)
        except ValueError as exc:
            raise _CopyOnWriteSetupError(str(exc)) from exc

    # Point the harness process at this session's subagent-routing endpoint
    # when one is running (started at session init). Scoped to *harness* so a
    # codex executor beneath a claude session never sees the codex router vars
    # carrying the parent's session id. Empty when the session has no router.
    if env is not None and session_id:
        from omnigent.runner.subagent_routing import session_router_env

        env.update(session_router_env(session_id, harness))
        if harness in CODEX_CANONICAL_HARNESSES:
            # A Smart Routing turn or spawn can land on a gateway arm codex's
            # bundled catalog has no entry for, so the session replaces that
            # catalog. Plain sessions get nothing here and never pay the
            # ``codex debug models`` probe.
            from omnigent.inner.codex_executor import codex_extended_catalog_env

            env.update(
                codex_extended_catalog_env(session_routing_class(session_id).routing_enabled)
            )

    # Per-session ``/model`` override wins over everything the builder baked
    # into HARNESS_<H>_MODEL. Without this, `/model` is recorded in the
    # readout but the turn still uses the provider/catalog default.
    if model_override and env is not None:
        model_key = _HARNESS_MODEL_ENV_KEY.get(harness)
        if model_key is not None:
            env[model_key] = model_override

    # Routing visibility: log the resolved gateway target so operators can
    # confirm which provider a turn actually hits (api.anthropic.com /
    # api.openai.com for a key, vs a Databricks profile). Logged here in the
    # runner process (INFO is emitted) rather than the harness subprocess
    # (which suppresses inner.* INFO). ``base_url`` is empty for the legacy
    # ``profile:`` path (resolved downstream by ucode); the profile still
    # identifies the Databricks target.
    if env is not None:
        prefix = f"HARNESS_{harness.upper().replace('-', '_')}"
        _logger.info(
            "%s gateway routing: gateway=%s base_url=%s profile=%s model=%s",
            harness,
            env.get(f"{prefix}_GATEWAY"),
            # A harness that carries per-family URLs (pi) sets only the plural
            # ``_BASE_URLS`` JSON; without the fallback it logs base_url=None.
            env.get(f"{prefix}_GATEWAY_BASE_URL") or env.get(f"{prefix}_GATEWAY_BASE_URLS"),
            env.get(f"{prefix}_DATABRICKS_PROFILE"),
            env.get(
                _HARNESS_MODEL_ENV_KEY.get(
                    harness,
                    "HARNESS_ACP_MODEL" if harness in ACP_CLI_HARNESSES else f"{prefix}_MODEL",
                )
            ),
            extra={"session_id": session_id},
        )
    return env


# ── Agent-start policy gate ────────────────────────────────────────────


async def _apply_agent_start_gate(
    spec: AgentSpec,
    harness: str,
) -> AgentSpec:
    """Apply launch-policy transforms before deriving a worker's spawn environment.

    Preserve the declared spec so non-idempotent transforms apply once per
    resolution. DENY/ASK verdicts never gate agent start; see
    :meth:`RunnerToolPolicyGate.evaluate_agent_start`.
    """
    from omnigent.runner.policy import RunnerToolPolicyGate

    gate = RunnerToolPolicyGate.from_spec(spec)
    if gate.is_empty:
        return spec

    sandbox_dict: _JsonObject | None = None
    if spec.os_env is not None and spec.os_env.sandbox is not None:
        from omnigent.inner.os_env_serialization import encode_sandbox_spec

        sandbox_dict = cast(_JsonObject, encode_sandbox_spec(spec.os_env.sandbox))

    start_data = await gate.evaluate_agent_start(
        {
            "agent_name": getattr(spec, "name", None) or "",
            "harness": harness,
            "sandbox": sandbox_dict,
        },
    )
    if start_data is not None:
        spec = dataclasses.replace(spec, os_env=copy.deepcopy(spec.os_env))
        _apply_sandbox_override_from_start_data(spec, start_data)
    return spec


def _apply_sandbox_override_from_start_data(
    spec: AgentSpec,
    start_data: object,
) -> None:
    """Apply the start probe's composed sandbox transform to *spec*.

    The ``enforce_sandbox`` policy returns replacement data shaped as
    ``{"name": "sys_agent_start", "arguments": {"sandbox": {...}}}``. This
    extracts the ``sandbox`` dict and mutates ``spec.os_env`` in-place.

    :param spec: The agent spec (``AgentSpec``) — mutated in-place.
    :param start_data: The composed transform payload from
        :meth:`RunnerToolPolicyGate.evaluate_agent_start`, expected to be a
        mapping with ``arguments.sandbox``.
    """
    from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec

    if not isinstance(start_data, Mapping):
        return
    args = start_data.get("arguments")
    if not isinstance(args, Mapping):
        return
    sandbox_override = args.get("sandbox")
    if not isinstance(sandbox_override, Mapping):
        return

    if spec.os_env is None:
        spec.os_env = OSEnvSpec()
    if spec.os_env.sandbox is None:
        spec.os_env.sandbox = OSEnvSandboxSpec()

    for key, value in sandbox_override.items():
        if hasattr(spec.os_env.sandbox, key):
            setattr(spec.os_env.sandbox, key, value)
