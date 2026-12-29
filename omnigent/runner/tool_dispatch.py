"""Runner-local tool dispatch for intercepted action_required events.

Per designs/RUNNER_TOOL_DISPATCH.md, the runner dispatches most tools
locally and relays action_required events upstream UNCHANGED for
visibility (the executor emits ToolCallInProgress/ToolCallObserved for
the REPL but doesn't dispatch itself — it checks should_dispatch_locally
and skips).

Tool categories:
- _OS_ENV_TOOLS: execute through a runner-local OSEnvironment (sys_os_*)
- _REST_TOOLS: call server REST APIs (sys_call_async, sys_cancel_async)
- _FILE_TOOLS: call server file APIs (sys_files_upload, sys_files_list, sys_files_download)
- _TERMINAL_TOOLS: runner-local TerminalRegistry
- MCP tools: spec-defined; dispatched via RunnerMcpManager passed
  in by proxy_stream (designs/RUNNER_MCP.md). Not in the static
  allow-list because names vary per spec.
- Client-side tools: tunneled via REPL (deferred)
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import dataclasses
import hashlib
import io
import json
import logging
import math
import mimetypes
import os
import re
import stat
import tarfile
import tempfile
import time
import uuid
import weakref
from collections.abc import Awaitable, Callable, Iterator, Mapping
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO, Literal, Protocol, cast

from omnigent.stores.conversation_store import CREATED_BY_SESSION_LABEL_KEY
from omnigent.util.json_serialization import json_dumps_transport_safe
from omnigent.util.json_types import JsonObject as _JsonObject

if TYPE_CHECKING:
    from omnigent.inner.datamodel import OSEnvSpec
    from omnigent.inner.os_env import OSEnvironment
    from omnigent.permission_tiers import PermissionTier
    from omnigent.runner.mcp_manager import RunnerMcpManager
    from omnigent.runner.permission_tiers import PermissionTierRuntime
    from omnigent.runner.resource_registry import SessionResourceRegistry, ToolEnvironmentLease
    from omnigent.runtime.filesystem_registry import FilesystemRegistry
    from omnigent.spec.types import AgentSpec, SkillSpec
    from omnigent.terminals.registry import TerminalRegistry

import httpx
import psutil

from omnigent.debug_logging import runner_primary_session_id
from omnigent.entities.session_journal import (
    IDEMPOTENCY_KEY_MAX_CHARS,
    InvalidJournalEntryError,
    normalize_step_id,
)
from omnigent.harness_aliases import (
    canonicalize_harness,
    is_native_harness,
    native_terminal_name,
)
from omnigent.inner._subprocess_lifecycle import await_cleanup_task
from omnigent.inner.async_utils import run_sync_cleanup
from omnigent.inner.executor import ToolCallStatus, classify_tool_result
from omnigent.member_snapshot import member_entries_from_labels, member_lock_applies
from omnigent.models.model_override import (
    harness_supports_model_override,
    model_family_mismatch,
    normalize_model_for_provider,
    validate_model_override,
)
from omnigent.native.input_diagnostics import log_native_input_timing, native_input_timing_start
from omnigent.native.native_coding_agents import public_agent_name
from omnigent.policies.builtins.safety import scheduled_task_review_error
from omnigent.runner import flows
from omnigent.runner.flows import FLOW_TOOL_NAMES
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.runner.journal_tools import (
    JOURNAL_TOOL_NAMES,
    execute_journal_tool,
    record_plan_step_dispatch,
    record_plan_step_dispatch_result,
    record_plan_step_wait_dispatch,
    server_workflows_enabled,
)
from omnigent.runner.session_requests import remember_session_host
from omnigent.runner.space_tools import SPACE_TOOL_NAMES, execute_space_tool
from omnigent.runner.task_board_tools import (
    execute_attention_tool,
    execute_digest_tool,
    execute_task_tool,
)
from omnigent.runtime.mcp_tool_result import encode_mcp_image_result, native_image_payload
from omnigent.server.session_open_rate import (
    CREATE_ORIGIN_AGENT,
    CREATE_ORIGIN_HEADER,
)
from omnigent.shell_timeouts import MAX_SHELL_DISPATCH_TIMEOUT_S
from omnigent.spec.types import MEMORY_TOOL_NAMES
from omnigent.tools import ToolManager
from omnigent.tools.base import Tool, ToolContext
from omnigent.tools.browser_agent_tools import ADVANCED_BROWSER_TOOL_NAMES
from omnigent.tools.builtins._arguments import parse_json_object_arguments
from omnigent.tools.builtins.ask_user import AskUserAsyncTool
from omnigent.tools.builtins.async_inbox import (
    SysCallAsyncTool,
    SysCancelAsyncTool,
    SysCancelTaskTool,
    SysReadInboxTool,
)
from omnigent.tools.builtins.browser import BROWSER_TOOL_NAMES
from omnigent.tools.builtins.digest import SysDigestTool
from omnigent.tools.builtins.download_file import DownloadFileTool
from omnigent.tools.builtins.flow import validate_flow_start_args
from omnigent.tools.builtins.list_comments import ListCommentsTool
from omnigent.tools.builtins.list_files import ListFilesTool
from omnigent.tools.builtins.list_models import (
    HOST_CATALOG_NEEDS_SERVER,
    requests_host_catalog,
)
from omnigent.tools.builtins.os_env import (
    OS_ENV_TOOL_TYPES,
    SysOsEditTool,
    SysOsReadTool,
    SysOsShellTool,
    SysOsWriteTool,
)
from omnigent.tools.builtins.panel import OpenInPanelTool
from omnigent.tools.builtins.request_secret import RequestSecretTool
from omnigent.tools.builtins.scheduled_tasks import (
    reminder_name,
    reminder_prompt,
    reminder_rrule,
    resolve_reminder_time,
)
from omnigent.tools.builtins.session_archive import SysSessionArchiveTool, SysSessionUnarchiveTool
from omnigent.tools.builtins.session_handover import SysSessionHandoverTool
from omnigent.tools.builtins.session_message import (
    LEGACY_SESSION_MESSAGE_MAX_CHARS,
    SESSION_MESSAGE_MAX_CHARS,
    SysSessionMessageTool,
    peer_session_messaging_enabled,
)
from omnigent.tools.builtins.session_projects import (
    SysProjectListTool,
    SysProjectUpdateTool,
    SysSessionLinkPrTool,
    SysSessionUpdateTool,
)
from omnigent.tools.builtins.session_rename import SysSessionRenameTool
from omnigent.tools.builtins.session_wait import SysSessionWaitTool
from omnigent.tools.builtins.spawn import (
    # Shared contract values with the in-process sys_session_* tools. Imported
    # (not duplicated) so the runner's REST-backed peek clamps to the same
    # bounds the LLM-facing tool schema advertises and tombstones with the
    # same marker the in-process close writes.
    _ACTIVITY_MAX_CHARS,
    _CLOSED_TITLE_INFIX,
    _HISTORY_DEFAULT_TAIL,
    _HISTORY_MAX_TOTAL_CHARS,
    SysSessionCreateTool,
    _budget_history_response,
    _clamp_history_content_chars,
    _clamp_history_offset_chars,
    _clamp_tail_items,
    _ProjectedHistoryItem,
    _slice_window,
)
from omnigent.tools.builtins.sys_terminal import (
    SysTerminalCloseTool,
    SysTerminalLaunchTool,
    SysTerminalListTool,
    SysTerminalReadTool,
    SysTerminalRequestAccessTool,
    SysTerminalSendTool,
)
from omnigent.tools.builtins.task_board import (
    TASK_BOARD_TOOL_NAMES,
    SysAttentionTool,
    SysTaskTool,
)
from omnigent.tools.builtins.timer import (
    # Shared with the in-process tool and the server's timer route, so every
    # surface rejects the same arguments and honors one delay ceiling.
    DURABLE_TIMER_MIN_SECONDS,
    validate_timer_set_args,
)
from omnigent.tools.builtins.ui import OpenFileRequest, UiOpenFileTool
from omnigent.tools.builtins.update_comment import UpdateCommentTool
from omnigent.tools.builtins.upload_file import (
    _OPEN_BENEATH_SUPPORTED,
    UploadFileTool,
    safe_open,
    safe_resolve,
)
from omnigent.util.reasoning_effort import validate_effort_for_harness
from omnigent.util.session_lifecycle import (
    CLOSED_LABEL_KEY,
    CLOSED_LABEL_VALUE,
    is_session_closed,
    title_without_closed_marker,
)

_logger = logging.getLogger(__name__)

_EventPublisher = Callable[[str, _JsonObject], None]
# (session_id, handle_id, tool_name, status) once a background result is in the inbox.
AsyncResultWake = Callable[[str, str, str, str], None]


class _UnsetLocalToolWorkdir:
    """Sentinel distinguishing legacy fallback from an explicit no-bundle root."""


_UNSET_LOCAL_TOOL_WORKDIR = _UnsetLocalToolWorkdir()


class UnknownSessionWorkspace:
    """Sentinel for a session whose workspace could not be read from the server."""


UNKNOWN_SESSION_WORKSPACE = UnknownSessionWorkspace()


class _DynamicCallable(Protocol):
    """Callable loaded from an agent spec's dotted Python path."""

    def __call__(self, **kwargs: object) -> object:
        raise NotImplementedError


class _AsyncDynamicCallable(Protocol):
    """Async callable loaded from an agent spec's dotted Python path."""

    def __call__(self, **kwargs: object) -> Awaitable[object]:
        raise NotImplementedError


def _string_object_dict(value: object) -> _JsonObject | None:
    """Return *value* as a string-keyed object mapping when valid."""
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        return None
    return cast("_JsonObject", value)


def _route_identifier(value: object, kind: str) -> str:
    """Keep one identifier in one URL segment, including legacy prefixed IDs."""
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value):
        raise ValueError(f"{kind} id must contain only letters, digits, underscores or hyphens")
    return value


def _session_url(session_id: object) -> str:
    """Build a session URL from one identifier, retaining legacy prefixed ids."""
    return f"/v1/sessions/{_route_identifier(session_id, 'Session')}"


def _optional_string(value: object) -> str | None:
    """Return *value* when it is a string, otherwise ``None``."""
    return value if isinstance(value, str) else None


def _json_object_list(value: object) -> list[_JsonObject]:
    """Return the object entries from a JSON array."""
    if not isinstance(value, list):
        return []
    objects: list[_JsonObject] = []
    for entry in value:
        parsed = _string_object_dict(entry)
        if parsed is not None:
            objects.append(parsed)
    return objects


def _string_mapping(value: object) -> dict[str, str] | None:
    """Return the string entries from a mapping-like JSON object."""
    if not isinstance(value, dict):
        return None
    return {
        key: item for key, item in value.items() if isinstance(key, str) and isinstance(item, str)
    }


_INBOX_OUTPUT_MAX_CHARS = 12000
_RUNNER_EXECUTION_TIMEOUT_S = MAX_SHELL_DISPATCH_TIMEOUT_S
_SUBAGENT_POLICY_STATUSES = frozenset({"completed", "failed", "stopped", "killed"})
_SUBAGENT_INBOX_TERMINAL_STATUSES = frozenset(
    {"completed", "failed", "cancelled", "stopped", "killed"}
)
_SUBAGENT_POLICY_FAILURE_OUTPUT = "[Result suppressed by policy: policy evaluation failed]"
_SESSION_WRAPPER_LABEL_KEY = "omnigent.wrapper"
# Read budget for runner→server message-send POSTs that are gated at the
# recipient's REQUEST phase, which can PARK behind a human-approval ASK gate
# (e.g. session_cost_budget) for the deciding policy's ``ask_timeout``. Held at
# one day (86400s) — matching that default — so the send WAITS for the verdict
# instead of severing the parked gate at a short read timeout (a 30s cut
# previously fail-closed to DENY). Fast connect (30s) so an unreachable server
# still fails out promptly. Guarded by tests/test_ask_timeout_infinite.py.
_ASK_GATE_DELIVERY_READ_TIMEOUT_S: float = 86400.0
_ASK_GATE_DELIVERY_TIMEOUT = httpx.Timeout(_ASK_GATE_DELIVERY_READ_TIMEOUT_S, connect=30.0)
# A busy server can take over 30s to create a session, and giving up first may
# strand it with no safe retry. The read matches the five-minute child startup
# budget below (_SESSION_CREATE_FINALIZE_TIMEOUT_S).
_SESSION_CREATE_READ_TIMEOUT_S = 300.0
_SESSION_CREATE_TIMEOUT = httpx.Timeout(60.0, read=_SESSION_CREATE_READ_TIMEOUT_S)

# Read timeouts for the two MCP-proxy hops that carry a tool call back to the
# runner (runner → Omnigent server → runner). ``sys_os_shell`` accepts caller-provided
# timeouts, so these must sit above the runner's execution timeout rather than
# only above the default shell budget. Keep the outer hop larger so the
# AP→runner leg fails first with the more specific error when the proxy wedges.
MCP_PROXY_FORWARD_TIMEOUT_S = _RUNNER_EXECUTION_TIMEOUT_S + 30.0
MCP_PROXY_CALL_TIMEOUT_S = _RUNNER_EXECUTION_TIMEOUT_S + 60.0


@dataclass(frozen=True)
class _CancelAsyncToolResult:
    """
    Internal result for local async-task cancellation.

    :param output: Tool output string to return to the LLM.
    :param try_subagent_cancel: Whether no local async task matched,
        so ``sys_cancel_task`` should try the sub-agent work registry
        next.
    """

    output: str
    try_subagent_cancel: bool = False


@dataclass(frozen=True)
class _SubagentInboxEvaluation:
    """
    Result of delayed sub-agent output policy evaluation.

    :param payload: Payload safe to format for ``sys_read_inbox``.
        On fail-closed paths this contains a policy-failure sentinel
        instead of the raw child output.
    :param retry_original: Whether policy evaluation failed before
        producing a terminal verdict, so the original payload should
        be requeued for a future drain attempt.
    """

    payload: _JsonObject
    retry_original: bool = False


# ── Tool sets (Phase 0 reorganization) ─────────────────────
# Use class .name() methods where available for single-source-of-truth.

# Priority 5a: OS env tools — runner-local OSEnvironment-backed execution.
_OS_ENV_TOOLS = frozenset(tool_cls.name() for tool_cls in OS_ENV_TOOL_TYPES)

# Priority 5b: REST-backed tools — runner calls server REST APIs.
# (sys_call_async / sys_cancel_async moved to _ASYNC_INBOX_TOOLS)
_REST_TOOLS: frozenset[str] = frozenset()

# Priority 5c: File tools — runner calls the server's session file APIs.
_FILE_TOOLS = frozenset({UploadFileTool.name(), ListFilesTool.name(), DownloadFileTool.name()})

# Priority 5d: Terminal tools — runner-local TerminalRegistry.
_TERMINAL_TOOLS = frozenset(
    {
        SysTerminalLaunchTool.name(),
        SysTerminalSendTool.name(),
        SysTerminalReadTool.name(),
        SysTerminalListTool.name(),
        SysTerminalCloseTool.name(),
        SysTerminalRequestAccessTool.name(),
    }
)

# Priority 5e: Async inbox tools — runner-local, backed by
# per-session asyncio queues (SESSION_REARCHITECTURE Step 7).
_ASYNC_INBOX_TOOLS = frozenset(
    {
        SysCallAsyncTool.name(),
        SysReadInboxTool.name(),
        SysCancelAsyncTool.name(),
    }
)

# Priority 5f: Sub-agent tools. ``sys_session_send`` creates or
# continues child sessions. The read-only observability helpers
# (peek/list/close) dispatch via ``_SESSION_QUERY_TOOLS`` below.
_SUBAGENT_TOOLS = frozenset({"sys_session_send"})
_TURN_ACTOR_LABEL = "omnigent.turn_actor"

# Priority 5f.0a: Session-create write. ``sys_session_create`` spawns a
# child session (parent forced to the caller) from an existing agent_id
# via the JSON POST /v1/sessions create — same server-permission posture
# as _execute_subagent_tool.
_SESSION_CREATE_TOOLS = frozenset({"sys_session_create"})
_CHILD_CAP_TOOLS = frozenset({"sys_child_cap"})
_CHILD_CHECKIN_TOOLS = frozenset({"sys_child_checkin"})
_SESSION_WAIT_TOOLS = frozenset({SysSessionWaitTool.name()})
_SCHEDULE_TOOLS = frozenset({"sys_schedule"})
_HOST_LOAD_TOOLS = frozenset({"sys_host_load"})
_SKILL_INVENTORY_TOOLS = frozenset({"sys_skill_inventory_list"})
_HOST_RESTART_TOOLS = frozenset({"sys_host_restart"})

# Both sys_session_create create shapes (JSON and config_path multipart)
# carry the agent-origin marker: the server charges the owner's open-rate
# window only for creates that present it, so web UI creates do not spend
# the agent's budget.
_AGENT_CREATE_HEADERS = {CREATE_ORIGIN_HEADER: CREATE_ORIGIN_AGENT}
# The relay leaves response headroom above this five-minute startup budget.
_SESSION_CREATE_TOOL_TIMEOUT_S = 305.0
_SESSION_CREATE_FINALIZE_TIMEOUT_S = 300.0
_SESSION_START_DEADLINE: ContextVar[float | None] = ContextVar(
    "session_start_deadline", default=None
)
_INITIAL_MESSAGE_LABEL = "omnigent.initial_message"
_INITIAL_INPUT_ID_LABEL = "omnigent.initial_input_id"
_CREATE_ATTEMPT_LABEL = "omnigent.create_attempt"
_INITIAL_MESSAGE_LABEL_RETRY_DELAY_S = 0.5
_SESSION_CREATE_DELIVERIES: set[asyncio.Task[str]] = set()


@dataclass
class _SessionCreateProgress:
    data: _JsonObject | None = None


_KNOWN_CHOICE_409_CODES = frozenset(
    {
        "session_choice_ask",
        "agent_busy",
        "agent_exhausted",
        "agent_paused",
        "agent_stopped",
        "agent_reserved",
        "agent_excluded",
        "pool_unavailable",
        "cooldown",
        "work_type_required",
        "unknown_work_type",
        "work_type_unavailable",
        "work_type_unsupported",
        "session_choice_off",
        "session_choice_pinned",
        "named_choice_conflict",
        "session_choice_unavailable",
        "session_choice_configuration",
    }
)
_F1_LEGACY_PASSTHROUGH_CHOICE_409_CODES = frozenset(
    {"agent_stopped", "agent_reserved", "agent_excluded"}
)
_CHOICE_READ_ALLOWED_ARGS = frozenset({"target_host", "project", "profile", "summary_only"})


def _optional_receipt_fields(data: Mapping[str, object]) -> dict[str, object]:
    """Return non-null startup, host_load, and paused receipt fields when present."""
    from omnigent.entities.session_startup import public_startup_receipt

    fields: dict[str, object] = {}
    startup = public_startup_receipt(data.get("startup"))
    if startup is not None:
        fields["startup"] = startup
    for key in ("startup_hold", "host_load", "paused"):
        if data.get(key) is not None:
            fields[key] = data[key]
    return fields


def _normalized_choice_refusal(detail: Mapping[str, object]) -> dict[str, object]:
    """Return a structured choice refusal payload preserving paused flags."""
    code = detail["code"]
    normalized: dict[str, object] = {"error": code, **detail}
    skipped = normalized.get("skipped")
    if (
        isinstance(skipped, list)
        and skipped
        and all(isinstance(item, dict) and item.get("why") == "paused" for item in skipped)
    ):
        normalized.setdefault("paused", True)
    return normalized


def _choice_409_detail(resp: httpx.Response) -> dict[str, object] | None:
    """Extract a known structured choice-refusal detail payload from a 409 response."""
    try:
        payload = resp.json()
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    detail = payload.get("detail")
    if isinstance(detail, dict) and detail.get("code") in _KNOWN_CHOICE_409_CODES:
        return detail
    return None


def _is_known_create_409(resp: httpx.Response) -> bool:
    """Return whether a 409 response carries a known structured project/choice refusal code."""
    if _choice_409_detail(resp) is not None:
        return True
    try:
        payload = resp.json()
    except ValueError:
        return False
    if not isinstance(payload, dict):
        return False
    err = payload.get("error")
    return isinstance(err, dict) and err.get("code") == "agent_blocked_for_project"


def _pending_created_session(
    data: _JsonObject,
    args: _JsonObject,
    reason: str | None = None,
) -> str:
    detail = (
        "First-message delivery is still in flight, for example awaiting approval. "
        "It must not be resent. Check sys_session_get_info later with this conversation_id; "
        "never re-create the session."
        if args.get("message")
        else "Session setup is still in flight. Check sys_session_get_info with this "
        "conversation_id; never re-create the session."
    )
    if reason is not None:
        detail += f" Latest delivery response: {reason}"
    return json.dumps(
        {
            **{
                key: data.get(key)
                for key in (
                    "agent_name",
                    "project_id",
                    "host_id",
                    "host_name",
                    "workspace",
                    "worktree",
                    "git_branch",
                    "harness",
                )
            },
            **_optional_receipt_fields(data),
            "conversation_id": data["id"],
            "kind": "sub_agent",
            "agent_id": data.get("agent_id") or args.get("agent_id"),
            "title": args.get("title") if isinstance(args.get("title"), str) else None,
            "status": data.get("status") or "created",
            "detail": detail,
            **(
                {"initial_message": {"status": "pending", "detail": detail}}
                if args.get("message")
                else {}
            ),
        }
    )


# Priority 5f.0b: Session-open write. ``sys_session_open`` opens a plain
# top-level session on any host / project / agent of the caller's user.
# Advertised only to top-level sessions with peer messaging on; the
# server refuses a child sender regardless.
_SESSION_OPEN_TOOLS = frozenset({"sys_session_open"})

# Priority 5f.0: Session query tools — peek/list/close/get_info/share. The
# runner has no in-process ConversationStore, so these read/mutate session
# state via the Omnigent server's existing REST endpoints (GET /items, GET
# /child_sessions, GET /sessions/{id}, PATCH /sessions/{id}, PUT
# /sessions/{id}/permissions) over server_client — same channel and security
# posture as _execute_subagent_tool / _execute_comment_tool.
_SESSION_QUERY_TOOLS = frozenset(
    {
        "sys_session_get_history",
        "sys_session_list",
        "sys_session_search",
        "sys_session_close",
        "sys_session_get_info",
        "sys_session_get_startup_observation_v1",
        "sys_session_share",
    }
)

_SESSION_SELF_WRITE_TOOLS = frozenset({SysSessionRenameTool.name(), SysSessionHandoverTool.name()})

# Priority 5f.0b: Archive / unarchive any session the user owns, over the same
# owner-gated PATCH /v1/sessions/{id} the web archive uses.
_SESSION_ARCHIVE_TOOLS = frozenset({SysSessionArchiveTool.name(), SysSessionUnarchiveTool.name()})
# Project and session organizing proxy the sidebar's owner-gated REST endpoints.
_PROJECT_TOOLS = frozenset(
    {
        SysProjectListTool.name(),
        SysSessionLinkPrTool.name(),
        SysSessionUpdateTool.name(),
        SysProjectUpdateTool.name(),
    }
)
_UI_TOOLS = frozenset({UiOpenFileTool.name()})

# The title bound the rename tool advertises to the LLM — read once from the
# tool schema so the dispatcher can never drift from the published contract.
_SESSION_RENAME_TITLE_MAX_CHARS: int = SysSessionRenameTool().get_schema()["function"][
    "parameters"
]["properties"]["title"]["maxLength"]

# Grantee sentinel for public link access. Mirrors the
# server's RESERVED_USER_PUBLIC; only specs with
# ``agent_session_sharing: public`` may grant it (enforced in
# _session_share_via_rest — the server can't see the agent's sharing
# policy, so the runner is the gate).
_PUBLIC_USER_SENTINEL = "__public__"

# Spec ``agent_session_sharing:`` policy values
# (omnigent.spec.types.SharePolicy) that enable the sys_session_share
# tool. Compared as plain strings since SharePolicy is a str-enum;
# anything else (incl. "none"/absent) is off.
_SHARE_ENABLED_POLICIES = frozenset({"non-public", "public"})
_SHARE_PUBLIC_POLICY = "public"

# Peer sends poll the record every 2 s; the reply wait never exceeds 600 s
# so harness tool timeouts are not reached.
_PEER_REPLY_POLL_S = 2.0
_PEER_REPLY_WAIT_MAX_S = 600

# Priority 5f.1: web_fetch — translates the LLM-facing query/url
# arguments into a sys_session_send call against the built-in
# ``__web_researcher`` sub-agent, then reuses
# ``_execute_subagent_tool``.
_WEB_FETCH_TOOLS = frozenset({"web_fetch"})

# Priority 5f.1b: web_search — the first-party search builtin. Runner-local
# so non-OpenAI-harness web_search calls resolve to the spec's configured
# backend (google / perplexity / nimble) via WebSearchTool.invoke.
# (OpenAI Responses-compatible harnesses use the native web_search_preview
# passthrough and never reach this path.) Without this entry the call fell
# through to the spec-callable branch and errored "tool unavailable".
_WEB_SEARCH_TOOLS = frozenset({"web_search"})

# web_read — the bot-resistant single-URL fetch builtin. Runner-local (like
# web_search) so a wrapped harness's web_read call resolves to the spec's
# configured backend (nimble / firecrawl / jina) via WebReadTool.invoke.
_WEB_READ_TOOLS = frozenset({"web_read"})

# nimble_research — Nimble Agent API v2 research runs (start → poll → result).
# Runner-local so a non-OpenAI model's nimble_research call resolves to
# NimbleResearchTool.invoke, the same posture as web_search.
_NIMBLE_RESEARCH_TOOLS = frozenset({"nimble_research"})

# nimble_extract — Nimble Extract Templates (template run → structured JSON).
# Runner-local for the same reason.
_NIMBLE_EXTRACT_TOOLS = frozenset({"nimble_extract"})

# Hindsight long-term memory builtins. Runner-local (like web_search) so that a
# wrapped harness's (claude-sdk / codex / cursor / pi) tool call resolves to the
# spec-configured Hindsight tool via its ``invoke``. Without this entry the call
# falls through to the harness, which has no such tool, and silently no-ops.
_HINDSIGHT_TOOLS = frozenset({"hindsight_retain", "hindsight_recall", "hindsight_reflect"})

# Priority 5f.2: sys_list_models — runner-local because provider resolution
# reads the runner host's config/credentials, same as the spawn paths.
_LIST_MODELS_TOOLS = frozenset({"sys_list_models"})

# Priority 5g: Timer tools — saved and fired by the server as scheduled tasks.
_TIMER_TOOLS = frozenset({"sys_timer_set", "sys_timer_cancel"})

# Priority 5g.1: Flow tools — runner-local flows (time composed with tool
# calls, one wake at the end). Gated with the timer tools on ``timers:``.
_FLOW_TOOLS = FLOW_TOOL_NAMES

# Priority 5f.3: sys_advise_models — server-side via MCP intercept;
# included in the tool surface only when smart routing is enabled.
_ADVISE_MODELS_TOOLS = frozenset({"sys_advise_models"})

# Priority 5h: Task lifecycle tools — runner-local sys_cancel_task.
# The only cancellable task ids visible to the LLM are async dispatches
# and sub-agent handles; observation happens through sys_read_inbox.
_TASK_LIFECYCLE_TOOLS = frozenset(
    {
        SysCancelTaskTool.name(),
    }
)

# Priority 5i: Skill tools — load_skill and read_skill_file.
# Dispatched locally in the runner so harness subprocesses can
# call them via the action_required → dispatch_tool_locally path.
_SKILL_TOOLS = frozenset({"load_skill", "read_skill_file"})

# Priority 5j: Comment tools — list_comments and update_comment.
# Auto-registered by ToolManager. The runner has no in-process
# CommentStore, so _execute_comment_tool uses server_client REST
# calls (GET/PATCH /v1/sessions/{id}/comments) instead.
_COMMENT_TOOLS = frozenset(
    {
        ListCommentsTool.name(),
        UpdateCommentTool.name(),
    }
)

# Priority 5k: Agent-management tools — sys_agent_get / sys_agent_download /
# sys_agent_list. The runner has no in-process AgentStore/ArtifactStore, so
# these proxy the Omnigent server's REST endpoints (GET /v1/sessions/{id}/agent,
# .../agent/contents, GET /v1/agents, GET /v1/sessions) over server_client.
# sys_agent_download returns a redacted bundle for READ callers and writes it into the
# agent's local os_env cwd so sys_os_* can read it; sys_agent_list also
# scans that cwd for locally-authored configs.
_AGENT_TOOLS = frozenset({"sys_agent_get", "sys_agent_download", "sys_agent_list"})

# Priority 5l: Policy management — sys_add_policy.
# The runner proxies the Omnigent server's session policy REST endpoint.
_POLICY_TOOLS = frozenset({"sys_add_policy", "sys_policy_registry"})
_INSTRUCTION_LAYER_TOOLS = frozenset(
    {"sys_instruction_layers_read", "sys_instruction_layer_update"}
)
_PROJECT_SETTINGS_TOOLS = frozenset(
    {
        "sys_project_settings_read",
        "sys_project_settings_update",
        "sys_calling_defaults_read",
        "sys_calling_defaults_update",
        "sys_model_overrides_read",
        "sys_model_overrides_clear",
    }
)
_SESSION_CHOICE_TOOLS = frozenset(
    {"sys_session_choice_read", "sys_session_choice_update", "sys_quota_floor"}
)
_KEEP_WARM_TOOLS = frozenset({"sys_keep_warm_read", "sys_keep_warm_update"})
_MCP_SERVICE_TOOLS = frozenset(
    {
        "sys_mcp_service_list",
        "sys_mcp_service_get",
        "sys_mcp_service_test",
        "sys_mcp_service_upsert",
        "sys_mcp_service_delete",
    }
)
_STANDING_APPROVAL_TOOLS = frozenset(
    {"sys_standing_approval", "sys_standing_pass", "sys_standing_approval_read"}
)
_APPROVAL_ANSWER_TOOLS = frozenset({"sys_approval_answer"})

# Priority 5l.1: Scheduled-task management — the runner proxies the Omnigent
# server's /v1/scheduled-tasks REST endpoints (same posture as _POLICY_TOOLS).
# sys_reminder_set creates a one-time task that continues the calling session.
_SCHEDULED_TASK_TOOLS = frozenset(
    {
        "sys_scheduled_task_create",
        "sys_scheduled_task_list",
        "sys_scheduled_task_update",
        "sys_scheduled_task_delete",
        "sys_reminder_set",
    }
)

# Priority 5l.2: The session journal — the runner proxies the server's
# /v1/sessions/{id}/journal routes (see omnigent/runner/journal_tools.py).
_JOURNAL_TOOLS = JOURNAL_TOOL_NAMES
# Spaces: the runner proxies the server's /v1/spaces routes
# (see omnigent/runner/space_tools.py). Registered when the server enables spaces.
_SPACE_TOOLS = SPACE_TOOL_NAMES
# Priority 5l.2: Owner Inbox — the runner proxies /v1/inbox/items. Registered
# only for agents that opt into ``tool_groups.user_inbox``.
_USER_INBOX_TOOLS = frozenset({"sys_user_inbox_post", "sys_user_inbox_list"})
_TASK_BOARD_TOOLS = TASK_BOARD_TOOL_NAMES | frozenset({SysDigestTool.name()})
_DISCUSSION_TOOLS = frozenset({"sys_discussion_contribute", "sys_discussion_moderate"})

# Priority 5l.3: Long-term memory — proxied to the server's /v1/memory routes, which
# decide whose memory it is. Proxy them only for memory-enabled specs; otherwise
# an agent's own tool may use these names.
_MEMORY_TOOLS = MEMORY_TOOL_NAMES


def _memory_tool_on(agent_spec: object, tool_name: str) -> bool:
    """Whether *tool_name* is one of *agent_spec*'s memory tools, so the name means memory."""
    if not getattr(getattr(agent_spec, "tool_groups", None), "memory", False):
        return False
    return tool_name != "memory_search" or bool(
        getattr(agent_spec, "memory_search_available", True)
    )


# Priority 5m: Embedded-browser tools.
# Runner dispatch POSTs a blocking action request to the server, which parks a
# Future + publishes ``browser.action_request`` on the session stream; the
# Omnigent desktop renderer claims and executes the action, then POSTs the
# result back. Execution lives HERE (not in Tool.invoke) because the browser
# protocol needs the runner's ``server_client`` and ``ToolContext`` carries
# none. See omnigent/tools/builtins/browser.py and browser_agent_tools.py.
_BROWSER_TOOLS = BROWSER_TOOL_NAMES | ADVANCED_BROWSER_TOOL_NAMES

# Priority 5n: open_in_panel — the artifact-relay panel tool.
# Runner dispatch POSTs to the server's artifacts/open route, which publishes
# ``artifact.open_request`` on the session stream. Execution lives HERE (not in
# Tool.invoke) for the same reason as browser_*: ToolContext carries no
# server_client. See omnigent/tools/builtins/panel.py for the schema class.
_PANEL_TOOLS = frozenset({OpenInPanelTool.name()})

# Priority 5o: ask_user_async — the detached question card. Runner dispatch
# POSTs to the server's async-questions route, which parks the elicitation
# and returns at once; the answer arrives later as a system message. Same
# schema-only / server_client posture as the panel tool.
_ASK_USER_TOOLS = frozenset({AskUserAsyncTool.name()})
_BLIND_CREDENTIAL_TOOLS = frozenset({RequestSecretTool.name()})

# Runner-side outer HTTP read timeout for a browser action POST. The read
# budget (60s) MUST exceed the server-side browser-action await (30s) so the
# runner never severs the still-open POST before the server returns either the
# action result JSON or the clean timeout-error JSON. Fast connect (30s) so an
# unreachable server still fails promptly.
_BROWSER_ACTION_TIMEOUT = httpx.Timeout(60.0, connect=30.0)

# Returned as the tool output (HTTP 200 body, not an exception) when the server
# browser-action await elapses with no renderer result — a clear
# "is the session open?" message so the LLM gets a clean, actionable error.
_BROWSER_TIMEOUT_ERROR = (
    '{"error": "browser action timed out — is the session open in the Omnigent desktop app?"}'
)

# Builtin tools the claude-native / codex-native relay advertises to the
# real CLI, beyond the always-relayed ``sys_os_*`` family. Native harnesses
# ignore the harness ``tools`` list, so the relay is their ONLY tool
# surface; this set is the runner-/server-proxied builtin surface that
# rides through the Omnigent ``/mcp`` endpoint (comment, session read/write,
# async inbox, task lifecycle, agent-discovery, file, and terminal families —
# the same dispatch posture non-native harnesses get via
# ``request.tools``). ``sys_terminal_*`` inherits the spec gate for
# free: the relay only advertises names that ``ToolManager(spec)``
# actually registered, and terminal tools register only when the spec
# declares a non-empty ``terminals:`` block.
# ``sys_os_*`` is intentionally excluded: every native harness has its own
# shell and file tools, and a relayed copy would be a second route to the
# workspace that a same-uid caller holding the relay token could use.
_NATIVE_RELAY_BUILTIN_TOOLS = (
    {SysSessionMessageTool.name()}
    | _COMMENT_TOOLS
    | _SESSION_QUERY_TOOLS
    | _SESSION_SELF_WRITE_TOOLS
    | _SESSION_ARCHIVE_TOOLS
    | _PROJECT_TOOLS
    | _UI_TOOLS
    | _ASYNC_INBOX_TOOLS
    | _SUBAGENT_TOOLS
    | _LIST_MODELS_TOOLS
    | _ADVISE_MODELS_TOOLS
    | _SESSION_CREATE_TOOLS
    | _CHILD_CAP_TOOLS
    | _CHILD_CHECKIN_TOOLS
    | _SESSION_WAIT_TOOLS
    | _SCHEDULE_TOOLS
    | _HOST_LOAD_TOOLS
    | _SKILL_INVENTORY_TOOLS
    | _HOST_RESTART_TOOLS
    | _SESSION_OPEN_TOOLS
    | _TASK_LIFECYCLE_TOOLS
    | _AGENT_TOOLS
    | _POLICY_TOOLS
    | _INSTRUCTION_LAYER_TOOLS
    | _PROJECT_SETTINGS_TOOLS
    | _SESSION_CHOICE_TOOLS
    | _KEEP_WARM_TOOLS
    | _MCP_SERVICE_TOOLS
    | _STANDING_APPROVAL_TOOLS
    | _APPROVAL_ANSWER_TOOLS
    | _SCHEDULED_TASK_TOOLS
    | _JOURNAL_TOOLS
    | _SPACE_TOOLS
    | _USER_INBOX_TOOLS
    | _TASK_BOARD_TOOLS
    | _MEMORY_TOOLS
    | _TERMINAL_TOOLS
    # A timer's wake reaches a native session as a message does, and a saved one
    # outlives the CLI's own background waits.
    | _TIMER_TOOLS
    # ``browser_*`` must ride the native relay: the Omnigent desktop app
    # runs native (claude/codex/pi) sessions, which ignore ``request.tools``
    # and see ONLY this relay surface — without this union member the
    # feature is dead for its real target. The relay filters ToolManager's
    # schemas, so they appear unless the spec sets ``tool_groups.browser: false``.
    | _BROWSER_TOOLS
    # ``open_in_panel`` rides the relay for the same reason as ``browser_*``:
    # native sessions see only this surface, and ToolManager auto-registers
    # the framework-owned schema for every spec.
    | _PANEL_TOOLS
    # ``ask_user_async`` rides the relay for the same reason, but the relay
    # drops it for codex-native sessions, which have their own async question
    # tool (see the codex-native relay assembly in runner/app.py).
    | _ASK_USER_TOOLS
    | _BLIND_CREDENTIAL_TOOLS
    # Memory builtins are relayed to native harnesses too — unlike web_search,
    # native harnesses have no built-in long-term memory of their own.
    | _HINDSIGHT_TOOLS
    # Skills ride the relay for the same reason memory does: ``load_skill`` is
    # what discovers host-scope skills (``.agents/skills`` and friends), and a
    # native session's only tool surface is this relay.
    | _SKILL_TOOLS
    # Timers and flows: a native session is woken only by a server event, so
    # the runner-side wake tools must ride the relay (ToolManager gates them).
    | _TIMER_TOOLS
    | _FLOW_TOOLS
    # Session file tools reach only this session's file store, and uploads
    # only read files inside the session workspace.
    | _FILE_TOOLS
)


def strip_browser_tool_schemas(schemas: list[_JsonObject]) -> list[_JsonObject]:
    """Drop the ``browser_*`` tool schemas from a tool-schema list.

    Used for request-driven harnesses when the turn's dispatch says no
    renderer is subscribed to the session stream. Native harnesses use a
    session-scoped relay surface instead of the per-turn schema list, so they
    retain the browser tools and rely on the server's prompt failure path.
    Handles both the nested OpenAI shape
    (``{"function": {"name": ...}}``) and the flat relay shape
    (``{"name": ...}``).

    :param schemas: Tool schemas in either supported shape.
    :returns: The same list minus any ``browser_*`` entries.
    """
    return _strip_tool_schemas(schemas, _BROWSER_TOOLS)


def filter_workflow_tool_schemas(
    schemas: list[_JsonObject], *, enabled: bool
) -> list[_JsonObject]:
    """Hide journal and workflow tools unless the server enables workflows."""
    return schemas if enabled else _strip_tool_schemas(schemas, _JOURNAL_TOOLS)


def filter_terminal_tool_schemas(
    schemas: list[_JsonObject], *, enabled: bool
) -> list[_JsonObject]:
    """Hide Omnigent terminal tools when disabled for the session's agent."""
    return schemas if enabled else _strip_tool_schemas(schemas, _TERMINAL_TOOLS)


def _positive_cap_generation(capability: _JsonObject | None) -> bool:
    if not isinstance(capability, dict):
        return False
    gen = capability.get("generation")
    return isinstance(gen, int) and not isinstance(gen, bool) and gen > 0


def discussions_flag_enabled(resource_registry: SessionResourceRegistry | None) -> bool:
    """Resolve ``Feature.DISCUSSIONS`` safely when a stub registry omits ``_feature_flags``."""
    from omnigent.server.feature_flags import Feature, resolve_feature_flags

    feat_flags = (
        getattr(resource_registry, "_feature_flags", None)
        if resource_registry is not None
        else None
    )
    if feat_flags is not None:
        return bool(feat_flags.enabled(Feature.DISCUSSIONS))
    return resolve_feature_flags().enabled(Feature.DISCUSSIONS)


def filter_discussion_tool_schemas(
    schemas: list[_JsonObject],
    *,
    enabled: bool,
    capability: _JsonObject | None,
) -> list[_JsonObject]:
    """Expose only the discussion tool allowed by ``Feature.DISCUSSIONS`` and the active wake."""
    if not enabled or not _positive_cap_generation(capability):
        return _strip_tool_schemas(schemas, _DISCUSSION_TOOLS)
    assert capability is not None
    phase = capability.get("turn_phase")
    if phase in ("synthesis", "closing"):
        return _strip_tool_schemas(schemas, frozenset({"sys_discussion_contribute"}))
    if phase in ("member", "interject"):
        return _strip_tool_schemas(schemas, frozenset({"sys_discussion_moderate"}))
    return _strip_tool_schemas(schemas, _DISCUSSION_TOOLS)


def _strip_tool_schemas(
    schemas: list[_JsonObject], names: set[str] | frozenset[str]
) -> list[_JsonObject]:
    kept: list[_JsonObject] = []
    for schema in schemas:
        if not isinstance(schema, dict):
            kept.append(schema)
            continue
        top_name: object = schema.get("name")
        function = _string_object_dict(schema.get("function"))
        fn_name: object = function.get("name") if function is not None else None
        if (isinstance(top_name, str) and top_name in names) or (
            isinstance(fn_name, str) and fn_name in names
        ):
            continue
        kept.append(schema)
    return kept


def build_native_relay_tool_schemas(
    spec: AgentSpec | None,
    *,
    peer_messaging_enabled: bool = False,
    session_open_enabled: bool = False,
    skill_registry: list[SkillSpec] | None = None,
    terminal_access_requests_enabled: bool = False,
) -> list[_JsonObject]:
    """Build the flat Omnigent tool surface for native harness bridges.

    Returns the same tool set the claude-native / codex-native relay advertises
    and that pi-native registers via ``pi.registerTool``: the spec-gated builtin
    surface (``_NATIVE_RELAY_BUILTIN_TOOLS`` — comment, session read/write,
    agent-discovery, policy, file, and terminal families). It never includes
    ``sys_os_*``: native harnesses use their own shell and file tools.

    Each entry is a flat ``{"name", "description", "parameters"}`` dict (the
    ``"function"`` sub-dict of an OpenAI tool schema), which is exactly what
    ``pi.registerTool`` and the claude-native relay both consume.

    :param spec: The session's resolved agent spec. ``None`` falls back to the
        always-on read/discovery surface, never opt-in tools such as the spawn
        writes or the session file tools, whose gates can't be evaluated
        without the spec. This mirrors the relay.
    :param peer_messaging_enabled: When ``True`` a no-spawn spec still
        registers ``sys_session_send`` in by-id mode for peer sends.
    :param session_open_enabled: When ``True`` (peer messaging on and the
        session top-level) the session also advertises
        ``sys_session_open``.
    :param skill_registry: A precomputed session skill registry the relayed
        ``load_skill`` advertises; ``None`` keeps the manager's own discovery.
    :returns: Flat tool schemas for native bridges.
    """
    from omnigent.tools.builtins.agents import (
        SysAgentDownloadTool,
        SysAgentGetTool,
        SysAgentListTool,
    )
    from omnigent.tools.builtins.ask_user import AskUserAsyncTool
    from omnigent.tools.builtins.list_comments import ListCommentsTool
    from omnigent.tools.builtins.spawn import (
        SysSessionGetHistoryTool,
        SysSessionGetInfoTool,
        SysSessionGetStartupObservationV1Tool,
        SysSessionListTool,
    )
    from omnigent.tools.builtins.update_comment import UpdateCommentTool

    schemas: list[_JsonObject] = []

    def _append(function_dict: _JsonObject) -> None:
        name = function_dict.get("name")
        if not isinstance(name, str):
            return
        description = function_dict.get("description")
        parameters = _string_object_dict(function_dict.get("parameters")) or {
            "type": "object",
            "properties": {},
        }
        schemas.append(
            {
                "name": name,
                "description": description if isinstance(description, str) else "",
                "parameters": parameters,
            }
        )

    if spec is not None:
        from omnigent.tools.manager import ToolManager

        for schema in ToolManager(
            spec,
            peer_messaging_enabled=peer_messaging_enabled,
            session_open_enabled=session_open_enabled,
            os_env_schema_only=True,
            skill_registry=skill_registry,
            terminal_access_requests_enabled=terminal_access_requests_enabled,
        ).get_tool_schemas():
            function = _string_object_dict(schema.get("function"))
            if function is None:
                continue
            name = function.get("name")
            if (
                isinstance(name, str)
                and name in _NATIVE_RELAY_BUILTIN_TOOLS
                and (name not in _MEMORY_TOOLS or _memory_tool_on(spec, name))
            ):
                _append(function)
    else:
        from omnigent.tools.builtins.policy import SysAddPolicyTool, SysPolicyRegistryTool

        for _cls in (
            ListCommentsTool,
            UpdateCommentTool,
            SysSessionListTool,
            SysSessionGetHistoryTool,
            SysSessionGetInfoTool,
            SysSessionGetStartupObservationV1Tool,
            SysSessionRenameTool,
            SysSessionWaitTool,
            SysSessionHandoverTool,
            SysSessionMessageTool,
            SysProjectListTool,
            SysSessionLinkPrTool,
            SysSessionUpdateTool,
            SysProjectUpdateTool,
            UiOpenFileTool,
            SysAgentGetTool,
            SysAgentListTool,
            SysAgentDownloadTool,
            SysAddPolicyTool,
            SysPolicyRegistryTool,
            OpenInPanelTool,
            AskUserAsyncTool,
            RequestSecretTool,
            SysTaskTool,
            SysAttentionTool,
            SysDigestTool,
        ):
            if _cls is SysSessionMessageTool and not peer_session_messaging_enabled():
                continue
            fallback_schema = _string_object_dict(_cls().get_schema())
            if fallback_schema is None:
                continue
            function = _string_object_dict(fallback_schema.get("function"))
            if function is not None:
                _append(function)
        if peer_messaging_enabled:
            # No-spec fallback mirrors the manager's flag rule: by-id send
            # only, so spec-less native sessions stay peer senders.
            from omnigent.tools.builtins.spawn import SysSessionSendTool

            fallback_schema = _string_object_dict(
                SysSessionSendTool(sub_specs={}, peer_enabled=True).get_schema()
            )
            if fallback_schema is not None:
                function = _string_object_dict(fallback_schema.get("function"))
                if function is not None:
                    _append(function)
        if session_open_enabled:
            # Top-level native sessions open peers on other hosts; the
            # session-open surface is spec-independent in the fallback.
            from omnigent.tools.builtins.session_open import SysSessionOpenTool

            fallback_schema = _string_object_dict(SysSessionOpenTool().get_schema())
            if fallback_schema is not None:
                function = _string_object_dict(fallback_schema.get("function"))
                if function is not None:
                    _append(function)
        from omnigent.tools.builtins.schedule import SysScheduleTool
        from omnigent.tools.builtins.timer import SysTimerCancelTool, SysTimerSetTool

        for timer_cls in (SysTimerSetTool, SysTimerCancelTool, SysScheduleTool):
            function = _string_object_dict(timer_cls().get_schema().get("function"))
            if function is not None:
                _append(function)
        if peer_messaging_enabled:
            from omnigent.tools.builtins.flow import (
                SysFlowCancelTool,
                SysFlowListTool,
                SysFlowStartTool,
            )

            for timed_cls in (
                SysSessionArchiveTool,
                SysSessionUnarchiveTool,
                SysFlowStartTool,
                SysFlowListTool,
                SysFlowCancelTool,
            ):
                function = _string_object_dict(timed_cls().get_schema().get("function"))
                if function is not None:
                    _append(function)

    return schemas


# sys_agent_list: locally-authored agent config YAMLs live under this
# subdirectory of the agent's os_env cwd, so the list tool can find them
# and the agent can read/edit them via sys_os_* (configs are authored with
# sys_os_write, e.g. following the ``build-omnigent`` skill).
_AGENT_CONFIG_SUBDIR = ".omnigent/agent-configs"

# Broad internal page size for discovery fan-out reads.
_AGENT_LIST_PAGE_LIMIT = 1000
# ``false`` is the widest JSON value ``runner_online`` can take, so sizing pages
# with it keeps the output budget valid after real values are filled in.
_RUNNER_ONLINE_SIZING_PLACEHOLDER = False
# Max concurrent ``GET /v1/runners/{id}/status`` lookups per ``sys_session_list``.
_RUNNER_STATUS_CONCURRENCY = 8
# ``sys_session_list`` ownership scopes, forwarded as ``GET /v1/sessions``'s
# ``visibility``. The default matches the UI sidebar: an agent reasoning over
# "its" sessions must not pick up sessions other users shared with the caller.
_SESSION_LIST_DEFAULT_VISIBILITY = "mine"
# Newest sessions ``sys_session_list`` returns when the agent passes no ``limit``.
_SESSION_LIST_DEFAULT_LIMIT = 50
# Most sessions one ``created_by_this_session`` call scans before it returns a cursor.
_CREATED_SESSIONS_SCAN_LIMIT = 5 * _AGENT_LIST_PAGE_LIMIT
_SESSION_LIST_VISIBILITIES = ("mine", "shared", "all")

_DISCOVERY_LIST_MAX_LIMIT = 100
# Match the existing default ceiling for ``sys_os_shell`` output. Discovery
# tools stay below the same Omnigent-owned budget instead of guessing a
# harness-specific limit.
_DISCOVERY_LIST_OUTPUT_MAX_CHARS = 100_000
_DISCOVERY_CURSOR_MAX_CHARS = 40_000
_DISCOVERY_START = "start"
_DISCOVERY_AT = "at"
_DISCOVERY_END = "end"
_DiscoveryState = tuple[str, str | None]


def _discovery_list_window(
    args: _JsonObject,
    tool_name: str,
    page_sections: tuple[str, ...],
    filters: _JsonObject,
) -> tuple[int | None, dict[str, _DiscoveryState], bool] | str:
    """Validate discovery pagination and decode its opaque continuation cursor."""
    limit = args.get("limit")
    if "limit" in args and (
        not isinstance(limit, int)
        or isinstance(limit, bool)
        or not 1 <= limit <= _DISCOVERY_LIST_MAX_LIMIT
    ):
        return json.dumps(
            {
                "error": (
                    f"{tool_name}: 'limit' must be an integer between 1 and "
                    f"{_DISCOVERY_LIST_MAX_LIMIT}"
                )
            }
        )
    cursor = args.get("cursor")
    state: dict[str, _DiscoveryState] = dict.fromkeys(page_sections, (_DISCOVERY_START, None))
    if cursor is None:
        return cast(int | None, limit), state, False
    if not isinstance(cursor, str) or not cursor:
        return json.dumps({"error": f"{tool_name}: 'cursor' must be a non-empty string"})
    if len(cursor) > _DISCOVERY_CURSOR_MAX_CHARS:
        return json.dumps({"error": f"{tool_name}: pagination cursor is too long"})
    try:
        padding = "=" * (-len(cursor) % 4)
        raw = base64.b64decode(cursor + padding, altchars=b"-_", validate=True)
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, json.JSONDecodeError):
        return json.dumps({"error": f"{tool_name}: invalid pagination cursor"})
    if not isinstance(payload, dict) or set(payload) != {"v", "tool", "filters", "sections"}:
        return json.dumps({"error": f"{tool_name}: invalid pagination cursor"})
    if payload.get("v") != 1:
        return json.dumps({"error": f"{tool_name}: invalid pagination cursor"})
    if payload.get("tool") != tool_name:
        return json.dumps({"error": f"{tool_name}: cursor was minted by a different tool"})
    if payload.get("filters") != filters:
        return json.dumps({"error": f"{tool_name}: cursor uses different filter arguments"})
    sections = payload.get("sections")
    if not isinstance(sections, dict) or set(sections) != set(page_sections):
        return json.dumps({"error": f"{tool_name}: invalid pagination cursor"})
    for name in state:
        value = sections.get(name)
        if not isinstance(value, list) or len(value) != 2:
            return json.dumps({"error": f"{tool_name}: invalid pagination cursor"})
        tag, position = value
        if tag in {_DISCOVERY_START, _DISCOVERY_END}:
            if position is not None:
                return json.dumps({"error": f"{tool_name}: invalid pagination cursor"})
        elif tag == _DISCOVERY_AT:
            if not isinstance(position, str) or not position:
                return json.dumps({"error": f"{tool_name}: invalid pagination cursor"})
        else:
            return json.dumps({"error": f"{tool_name}: invalid pagination cursor"})
        state[name] = (tag, cast(str | None, position))
    return cast(int | None, limit), state, True


def _encode_discovery_cursor(
    tool_name: str,
    filters: _JsonObject,
    state: dict[str, _DiscoveryState],
) -> str | None:
    """Serialize a discovery continuation cursor without exposing its shape."""
    payload = json.dumps(
        {
            "v": 1,
            "tool": tool_name,
            "filters": filters,
            "sections": {name: list(value) for name, value in state.items()},
        },
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    cursor = base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")
    return cursor if len(cursor) <= _DISCOVERY_CURSOR_MAX_CHARS else None


@dataclass(frozen=True)
class _DiscoveryPage:
    """Rows and continuation state from one discovery source."""

    rows: list[_JsonObject]
    has_more: bool
    next_after: str | None = None
    failed: bool = False
    # Whether a row id is a valid server cursor, so a trimmed page can resume
    # mid-page. Servers may issue opaque page tokens instead.
    row_cursors: bool = False


def _parse_discovery_page(body: object) -> _DiscoveryPage:
    """Validate the server envelope before trusting its continuation state."""
    if not isinstance(body, dict):
        return _DiscoveryPage([], False, failed=True)
    data = body.get("data")
    if not isinstance(data, list):
        return _DiscoveryPage([], False, failed=True)
    rows: list[_JsonObject] = []
    for row in data:
        if not isinstance(row, dict):
            return _DiscoveryPage([], False, failed=True)
        row_id = row.get("id")
        if not isinstance(row_id, str) or not row_id:
            return _DiscoveryPage([], False, failed=True)
        rows.append(row)
    has_more = body.get("has_more", False)
    last_id = body.get("last_id")
    if not isinstance(has_more, bool):
        return _DiscoveryPage([], False, failed=True)
    if last_id is not None and (not isinstance(last_id, str) or not last_id):
        return _DiscoveryPage([], False, failed=True)
    if has_more and last_id is None:
        return _DiscoveryPage([], False, failed=True)
    return _DiscoveryPage(rows, has_more, cast(str | None, last_id))


def _bounded_discovery_result(
    sections: dict[str, list[_JsonObject]],
    *,
    limit: int | None,
    cursor_state: dict[str, _DiscoveryState],
    continued: bool,
    source_pages: dict[str, _DiscoveryPage],
    page_sections: tuple[str, ...] | None = None,
    default_limit: int | None = None,
    tool_name: str,
    filters: _JsonObject,
) -> str:
    """Keep a small legacy result intact, otherwise return a fitting page.

    ``default_limit`` caps paged rows when the caller passes no ``limit``.
    """
    paged = page_sections or tuple(sections)
    complete = json.dumps(sections)
    if (
        limit is None
        and not continued
        and not any(page.failed for page in source_pages.values())
        and not any(page.has_more for page in source_pages.values())
        and (default_limit is None or all(len(sections[name]) <= default_limit for name in paged))
        and len(complete) <= _DISCOVERY_LIST_OUTPUT_MAX_CHARS
    ):
        return complete

    requested_limit = limit or default_limit or _DISCOVERY_LIST_MAX_LIMIT

    def _candidate(candidate_limit: int) -> str | None:
        page = dict(sections)
        has_more: dict[str, bool] = {}
        next_state = dict(cursor_state)
        for name in paged:
            rows = sections[name]
            page_rows = rows[:candidate_limit]
            page[name] = page_rows
            source_page = source_pages[name]
            if source_page.failed:
                # A failed read proves neither progress nor exhaustion. Keep
                # the incoming position so the continuation retries it.
                has_more[name] = True
                continue
            has_more[name] = len(rows) > candidate_limit or source_page.has_more
            if not has_more[name]:
                next_state[name] = (_DISCOVERY_END, None)
            elif page_rows and (
                name == "local_configs" or (source_page.row_cursors and len(page_rows) < len(rows))
            ):
                if name == "local_configs":
                    position = _optional_string(page_rows[-1].get("path"))
                else:
                    identifier = "agent_id" if name == "builtins" else "session_id"
                    position = _optional_string(page_rows[-1].get(identifier))
                if position is not None:
                    next_state[name] = (_DISCOVERY_AT, position)
            elif source_page.next_after is not None:
                # The server's own cursor; it may be an opaque page token.
                next_state[name] = (_DISCOVERY_AT, source_page.next_after)
        metadata: dict[str, object] = {
            "limit": candidate_limit,
            "has_more": has_more,
        }
        errors = {
            name: {"reason": "source_unavailable", "retryable": True}
            for name, source in source_pages.items()
            if source.failed
        }
        if errors:
            metadata["source_errors"] = errors
        if any(has_more.values()):
            cursor = _encode_discovery_cursor(tool_name, filters, next_state)
            if cursor is None:
                return None
            metadata["next_cursor"] = cursor
        return json.dumps({**page, "page": metadata})

    # Cursor size depends on the last returned row, so serialized page size is
    # not monotonic in the row limit. Check the bounded public range directly.
    for candidate_limit in range(requested_limit, 0, -1):
        candidate = _candidate(candidate_limit)
        if candidate is not None and len(candidate) <= _DISCOVERY_LIST_OUTPUT_MAX_CHARS:
            return candidate

    empty_page = _candidate(0)
    if empty_page is None:
        return json.dumps(
            {
                "error": (
                    f"Discovery continuation exceeds the {_DISCOVERY_CURSOR_MAX_CHARS}-character "
                    "cursor limit."
                )
            }
        )
    if len(empty_page) > _DISCOVERY_LIST_OUTPUT_MAX_CHARS:
        kind = "fixed_section"
        oversized_sections = [
            name for name, rows in sections.items() if name not in paged and rows
        ]
    else:
        kind = "paginated_row"
        oversized_sections = [name for name in paged if sections[name]]
    return json.dumps(
        {
            "error": (
                f"Discovery result exceeds the {_DISCOVERY_LIST_OUTPUT_MAX_CHARS}-character "
                "output limit even at the smallest page."
            ),
            "page": {"has_more": {name: source_pages[name].has_more for name in paged}},
            "oversized": {"kind": kind, "sections": oversized_sections},
        }
    )


_DiscoveryFetch = Callable[
    [int | None],
    Awaitable[tuple[dict[str, list[_JsonObject]], dict[str, _DiscoveryPage]]],
]


async def _fitted_discovery_result(
    fetch: _DiscoveryFetch,
    *,
    limit: int | None,
    cursor_state: dict[str, _DiscoveryState],
    continued: bool,
    tool_name: str,
    filters: _JsonObject,
    page_sections: tuple[str, ...] | None = None,
    default_limit: int | None = None,
) -> str:
    """
    Build :func:`_bounded_discovery_result`, refetching server pages it trims.

    A server cursor marks the end of the page it was issued with. When the
    output budget keeps only part of a page whose rows are not valid cursors,
    the sources are read again at the kept size so the continuation can resume
    from the server's cursor without skipping rows.

    :param fetch: Reads every source, given a per-source row limit or ``None``
        for the caller's default, and returns ``(sections, source_pages)``.
    :param limit: The caller's ``limit`` argument, if any.
    :param cursor_state: Continuation positions decoded from the caller's cursor.
    :param continued: Whether the caller passed a cursor.
    :param tool_name: The tool the cursor belongs to, e.g. ``"sys_session_list"``.
    :param filters: The filter arguments the cursor is bound to.
    :param page_sections: The sections that page; every section when omitted.
    :param default_limit: Row cap when the caller passes no ``limit``.
    :returns: The serialized tool result.
    """
    source_limit: int | None = None
    while True:
        sections, source_pages = await fetch(source_limit)
        result = _bounded_discovery_result(
            sections,
            # A refetched page keeps the size it was read at.
            limit=limit if source_limit is None else source_limit,
            cursor_state=cursor_state,
            continued=continued,
            source_pages=source_pages,
            page_sections=page_sections,
            default_limit=default_limit,
            tool_name=tool_name,
            filters=filters,
        )
        page = json.loads(result).get("page")
        kept = page.get("limit") if isinstance(page, dict) else None
        if not isinstance(kept, int) or not any(
            len(sections[name]) > kept
            for name, source_page in source_pages.items()
            if not source_page.row_cursors and not source_page.failed
        ):
            return result
        if source_limit is not None and kept >= source_limit:
            # The server ignored the smaller limit, so its cursor can't follow the kept rows.
            return json.dumps(
                {"error": f"{tool_name}: the server returned more rows than requested"}
            )
        source_limit = kept


# Union of all locally-dispatched tools.
_ALL_LOCAL_TOOLS = (
    {SysSessionMessageTool.name()}
    | _OS_ENV_TOOLS
    | _REST_TOOLS
    | _FILE_TOOLS
    | _TERMINAL_TOOLS
    | _ASYNC_INBOX_TOOLS
    | _SUBAGENT_TOOLS
    | _LIST_MODELS_TOOLS
    | _ADVISE_MODELS_TOOLS
    | _SESSION_CREATE_TOOLS
    | _CHILD_CAP_TOOLS
    | _CHILD_CHECKIN_TOOLS
    | _SESSION_WAIT_TOOLS
    | _SCHEDULE_TOOLS
    | _HOST_LOAD_TOOLS
    | _SKILL_INVENTORY_TOOLS
    | _HOST_RESTART_TOOLS
    | _SESSION_OPEN_TOOLS
    | _SESSION_QUERY_TOOLS
    | _SESSION_SELF_WRITE_TOOLS
    | _SESSION_ARCHIVE_TOOLS
    | _PROJECT_TOOLS
    | _UI_TOOLS
    | _WEB_FETCH_TOOLS
    | _WEB_SEARCH_TOOLS
    | _WEB_READ_TOOLS
    | _NIMBLE_RESEARCH_TOOLS
    | _NIMBLE_EXTRACT_TOOLS
    | _HINDSIGHT_TOOLS
    | _TIMER_TOOLS
    | _FLOW_TOOLS
    | _TASK_LIFECYCLE_TOOLS
    | _SKILL_TOOLS
    | _COMMENT_TOOLS
    | _AGENT_TOOLS
    | _POLICY_TOOLS
    | _INSTRUCTION_LAYER_TOOLS
    | _PROJECT_SETTINGS_TOOLS
    | _SESSION_CHOICE_TOOLS
    | _KEEP_WARM_TOOLS
    | _MCP_SERVICE_TOOLS
    | _STANDING_APPROVAL_TOOLS
    | _APPROVAL_ANSWER_TOOLS
    | _SCHEDULED_TASK_TOOLS
    # The panel tool executes HERE, including on the ``dispatch=None`` path;
    # relaying it upstream would skip the artifacts/open POST.
    | _PANEL_TOOLS
    # Same for the async question tool: the runner owns the POST that parks
    # the elicitation, so the call must never be relayed upstream.
    | _ASK_USER_TOOLS
    | _BLIND_CREDENTIAL_TOOLS
    | _JOURNAL_TOOLS
    | _SPACE_TOOLS
    | _USER_INBOX_TOOLS
    | _TASK_BOARD_TOOLS
    | _MEMORY_TOOLS
    | _DISCUSSION_TOOLS
)
_PLACEHOLDER_CWDS = (None, "", ".", "./")


def _event_item(event: _JsonObject) -> _JsonObject:
    """Return an event's item object, or an empty object when malformed."""
    return _string_object_dict(event.get("item")) or {}


def is_action_required(event: _JsonObject) -> bool:
    """Check if an SSE event is an action_required tool call."""
    if event.get("type") != "response.output_item.done":
        return False
    item = _event_item(event)
    return item.get("type") == "function_call" and item.get("status") == "action_required"


def get_tool_name(event: _JsonObject) -> str:
    """Extract the tool name from an action_required event."""
    name = _event_item(event).get("name")
    return name if isinstance(name, str) else ""


def get_call_id(event: _JsonObject) -> str:
    """Extract the call_id from an action_required event."""
    call_id = _event_item(event).get("call_id")
    return call_id if isinstance(call_id, str) else ""


def get_item_id(event: _JsonObject) -> str:
    """Extract the output item ID of an action_required event, ``""`` when it has none.

    The harness mints it once per tool invocation, so it tells apart two invocations
    that share a call ID (a harness can derive call IDs from the call's content), while a
    redelivered event keeps it.
    """
    item_id = _event_item(event).get("id")
    return item_id if isinstance(item_id, str) else ""


def get_arguments(event: _JsonObject) -> str:
    """Extract the arguments JSON string from an action_required event."""
    arguments = _event_item(event).get("arguments")
    return arguments if isinstance(arguments, str) else "{}"


def should_dispatch_locally(tool_name: str, agent_spec: object = None) -> bool:
    """Return True if this tool should be dispatched by the runner locally.

    Used by BOTH the runner's proxy_stream (to decide whether to
    dispatch) AND the server-side executor (to skip its own dispatch
    for tools the runner already handled). The executor imports this
    function directly — Phase 5 of RUNNER_TOOL_DISPATCH.md.

    :param tool_name: The tool the model called.
    :param agent_spec: The session's spec, if known. The memory tool names
        count only when it has memory on.
    """
    if tool_name in _MEMORY_TOOLS:
        return _memory_tool_on(agent_spec, tool_name)
    return tool_name in _ALL_LOCAL_TOOLS


@dataclass(frozen=True)
class _GrantedToolSurface:
    names: frozenset[str]
    parameters: dict[str, _JsonObject]


# Granted tool metadata per live AgentSpec + effective harness, keyed by
# ``id(spec)`` because AgentSpec is an unhashable dataclass. The weakref
# guards against id reuse after the spec is garbage-collected. The session
# release flag is part of the key: the same spec advertises a different
# surface under each flag.
_granted_tool_surface_cache: dict[
    tuple[int, str | None, bool, bool, bool, bool | None],
    tuple[weakref.ref[AgentSpec], _GrantedToolSurface],
] = {}
_GRANTED_TOOL_NAMES_CACHE_MAX = 256


def _effective_harness_name(agent_spec: AgentSpec, effective_harness: str | None) -> str | None:
    """Return the canonical harness a session actually runs.

    The session's override outranks the spec: a spec declaring ``claude-sdk``
    can run ``claude-native`` (and the reverse) when the server pinned a
    harness at session create or Smart Routing picked one.

    :param agent_spec: The session's resolved agent spec.
    :param effective_harness: The session's harness override, or ``None`` when
        the caller doesn't know it and the spec's declaration stands.
    :returns: Canonical harness id, e.g. ``"claude-native"``, or ``None``.
    """
    raw = (
        effective_harness or agent_spec.executor.config.get("harness") or agent_spec.executor.type
    )
    if not isinstance(raw, str) or not raw:
        return None
    return canonicalize_harness(raw) or raw


def _granted_tool_names(
    agent_spec: AgentSpec,
    harness: str | None = None,
    *,
    peer_messaging_enabled: bool = False,
    session_open_enabled: bool = False,
    terminal_access_requests_enabled: bool = False,
) -> frozenset[str]:
    """Return the names in the session's cached, advertised tool surface."""
    return _granted_tool_surface(
        agent_spec,
        harness,
        peer_messaging_enabled=peer_messaging_enabled,
        session_open_enabled=session_open_enabled,
        terminal_access_requests_enabled=terminal_access_requests_enabled,
    ).names


def _granted_tool_surface(
    agent_spec: AgentSpec,
    harness: str | None = None,
    *,
    peer_messaging_enabled: bool = False,
    session_open_enabled: bool = False,
    terminal_access_requests_enabled: bool = False,
) -> _GrantedToolSurface:
    """Return the non-MCP tool metadata advertised for *agent_spec* on *harness*.

    Mirrors advertisement: the names ``ToolManager`` registers and spec-local
    tools by declared name (no workdir load needed). A native harness gets no
    ``sys_os_*`` even when the spec declares ``os_env``, matching its relay (see
    :func:`build_native_relay_tool_schemas`), so ``sys_call_async`` or
    ``execute_tool`` can't reach a shell the relay withholds. MCP tools are
    runner-owned and resolved by the MCP manager, never by this set.

    :param agent_spec: The session's resolved agent spec.
    :param harness: Canonical harness the session runs, from
        :func:`_effective_harness_name`. Only the native/non-native split
        matters here.
    :param peer_messaging_enabled: The session's cached peer-messaging flag;
        ``True`` adds the by-id ``sys_session_send`` a no-spawn spec registers,
        mirroring the turn surface.
    :param session_open_enabled: The session's cached open flag (peer
        messaging on and the session top-level); ``True`` adds
        ``sys_session_open``.
    :raises Exception: Propagates ``ToolManager`` construction failures so
        callers can fail closed instead of guessing at the surface.
    """
    from omnigent.runtime import routing_stamp

    cache_key = (
        id(agent_spec),
        harness,
        peer_messaging_enabled,
        session_open_enabled,
        terminal_access_requests_enabled,
        routing_stamp(),
    )
    cached = _granted_tool_surface_cache.get(cache_key)
    if cached is not None and cached[0]() is agent_spec:
        return cached[1]
    manager = ToolManager(
        agent_spec,
        peer_messaging_enabled=peer_messaging_enabled,
        session_open_enabled=session_open_enabled,
        terminal_access_requests_enabled=terminal_access_requests_enabled,
        os_env_schema_only=True,
        # Keep skill discovery out of the per-call metadata check.
        skill_registry=[],
    )
    try:
        names = set(manager.get_tool_names())
        parameters: dict[str, _JsonObject] = {}
        for name in names:
            tool = manager.get_tool(name)
            if name.startswith("sys_") and tool is not None:
                parameters[name] = tool.get_schema()["function"]["parameters"]
    finally:
        manager.shutdown()
    # read_skill_file only reads inside skills load_skill already serves;
    # its registration depends on discovery, not on the spec.
    if "load_skill" in names:
        names.add("read_skill_file")
    names.update(info.name for info in agent_spec.local_tools)
    if is_native_harness(harness):
        names.difference_update(_OS_ENV_TOOLS)
        for name in _OS_ENV_TOOLS:
            parameters.pop(name, None)
    granted = _GrantedToolSurface(frozenset(names), parameters)
    if len(_granted_tool_surface_cache) >= _GRANTED_TOOL_NAMES_CACHE_MAX:
        _granted_tool_surface_cache.clear()
    _granted_tool_surface_cache[cache_key] = (weakref.ref(agent_spec), granted)
    return granted


def _unknown_tool_argument_reason(
    tool_name: str, args: _JsonObject, parameters: _JsonObject
) -> str | None:
    """Enforce closed top-level argument objects without changing value validation."""
    if parameters.get("additionalProperties") is not False:
        return None
    properties = _string_object_dict(parameters.get("properties")) or {}
    patterns = _string_object_dict(parameters.get("patternProperties")) or {}
    unknown = sorted(
        key
        for key in args
        if key not in properties and not any(re.search(p, key) for p in patterns)
    )
    if not unknown:
        return None
    accepted = ", ".join(sorted(properties)) or "(none; this tool takes no arguments)"
    return (
        f"{tool_name}: unknown argument(s): {', '.join(unknown)}. Accepted arguments: {accepted}."
    )


def _ungranted_tool_reason(
    tool_name: str,
    agent_spec: AgentSpec | None,
    effective_harness: str | None = None,
    *,
    peer_messaging_enabled: bool = False,
    session_open_enabled: bool = False,
    terminal_access_requests_enabled: bool = False,
    arguments: _JsonObject | None = None,
) -> str | None:
    """Return why *tool_name* is refused for *agent_spec*, or ``None`` if allowed.

    Membership is unchecked without a real :class:`AgentSpec`; create's
    static argument schema still applies in that case. Fails closed when
    the granted surface exists but cannot be computed.
    File tools require an explicit opt-in in the available spec.

    :param tool_name: Tool the caller wants to dispatch, e.g. ``"sys_os_shell"``.
    :param agent_spec: The session's resolved agent spec, or ``None``.
    :param effective_harness: The session's harness override, so a session
        running a harness its spec never declared is judged on the surface it
        was actually advertised. ``None`` falls back to the spec.
    :param peer_messaging_enabled: The session's cached peer-messaging flag,
        so the judged surface matches the one the session advertised.
    :param session_open_enabled: The session's cached open flag, so the
        judged surface matches the one the session advertised.
    :param arguments: When provided, also reject unknown system-tool keys
        against that tool's advertised parameter schema.
    """
    from omnigent.spec.types import AgentSpec as _AgentSpec

    if tool_name == "sys_standing_pass":
        tool_name = "sys_standing_approval"
    if agent_spec is None and tool_name in _FILE_TOOLS:
        return (
            f"tool {tool_name!r} is not enabled: the agent spec is unavailable, "
            "so its tool_groups.files setting can't be checked"
        )
    if not isinstance(agent_spec, _AgentSpec):
        if tool_name == SysSessionCreateTool.name() and arguments is not None:
            return _unknown_tool_argument_reason(
                tool_name, arguments, SysSessionCreateTool().get_schema()["function"]["parameters"]
            )
        return None
    if tool_name in _SESSION_OPEN_TOOLS and not session_open_enabled:
        return "sys_session_open is available only to top-level sessions"
    try:
        granted = _granted_tool_surface(
            agent_spec,
            _effective_harness_name(agent_spec, effective_harness),
            peer_messaging_enabled=peer_messaging_enabled,
            session_open_enabled=session_open_enabled,
            terminal_access_requests_enabled=terminal_access_requests_enabled,
        )
    except Exception as exc:
        _logger.exception("granted tool surface unavailable for %s", tool_name)
        return (
            f"tool {tool_name!r} is not enabled: the agent's granted tool surface "
            f"could not be resolved ({type(exc).__name__}: {exc})"
        )
    if tool_name in granted.names:
        if arguments is not None and tool_name in granted.parameters:
            return _unknown_tool_argument_reason(
                tool_name, arguments, granted.parameters[tool_name]
            )
        return None
    return (
        f"tool {tool_name!r} is not enabled for this agent "
        f"(not in the agent spec's registered tool surface)"
    )


def _is_spec_local_python_tool(tool_name: str, agent_spec: AgentSpec | None) -> bool:
    local_tools = agent_spec.local_tools if agent_spec is not None else []
    return any(
        getattr(info, "name", None) == tool_name
        and getattr(info, "language", None) == "python"
        and getattr(info, "path", None)
        for info in local_tools
    )


async def _execute_local_python_tool(
    tool_name: str,
    args: str,
    *,
    agent_spec: AgentSpec | None,
    conversation_id: str | None,
    task_id: str | None,
    agent_id: str | None,
    runner_workspace: Path | None,
    local_tool_workdir: Path | None,
    caller_user_id: str | None,
) -> str:
    if agent_spec is None:
        return f"Error: {tool_name} not in local dispatch table (no agent spec)"
    manager = ToolManager(agent_spec, workdir=local_tool_workdir)
    try:
        ctx = ToolContext(
            task_id=task_id or conversation_id or "runner-local-tool",
            agent_id=agent_id or agent_spec.name or "runner-agent",
            workspace=runner_workspace,
            conversation_id=conversation_id,
            caller_user_id=caller_user_id,
        )
        return await asyncio.to_thread(manager.call_tool, tool_name, args, ctx)
    except Exception as exc:
        _logger.exception(
            "runner local Python tool dispatch failed for %s",
            tool_name,
            extra={"session_id": conversation_id},
        )
        return f"Error: {type(exc).__name__}: {exc}"
    finally:
        manager.shutdown()


# Cache of resolved callables keyed by dotted path. Avoids
# re-importing on every invocation of the same tool.
_callable_cache: dict[str, _DynamicCallable] = {}


def _resolve_spec_callable(
    tool_name: str,
    agent_spec: AgentSpec | None,
) -> _DynamicCallable | str:
    """
    Look up a custom callable tool in the agent spec and resolve it.

    Returns the callable on success, or an error string on failure.
    Caches resolved callables in :data:`_callable_cache` so
    repeated invocations of the same tool skip the import.

    :param tool_name: Tool name from the LLM, e.g. ``"echo"``.
    :param agent_spec: The session's :class:`AgentSpec`. ``None``
        when no spec is available.
    :returns: The resolved callable, or an error string if the
        tool is not found or the import fails.
    """
    import importlib

    if agent_spec is None:
        return f"Error: {tool_name} not in local dispatch table (no agent spec)"
    local_tools = agent_spec.local_tools or []
    tool_info = next((lt for lt in local_tools if lt.name == tool_name), None)
    if tool_info is None or not tool_info.path:
        return f"Error: {tool_name} not in local dispatch table"
    dotted_path = tool_info.path
    cached = _callable_cache.get(dotted_path)
    if cached is not None:
        return cached
    module_name, _, attr_name = dotted_path.rpartition(".")
    if not module_name or not attr_name:
        return f"Error: {tool_name} has invalid callable path {dotted_path!r}"
    mod = importlib.import_module(module_name)
    fn = getattr(mod, attr_name, None)
    if not callable(fn):
        return f"Error: {tool_name}: module {module_name!r} has no attribute {attr_name!r}"
    resolved = cast("_DynamicCallable", fn)
    _callable_cache[dotted_path] = resolved
    return resolved


async def _execute_spec_callable_tool(
    tool_name: str,
    args: _JsonObject,
    *,
    agent_spec: AgentSpec | None = None,
) -> str:
    """
    Execute a custom callable tool defined in the agent spec YAML.

    Resolves the dotted Python path via :func:`_resolve_spec_callable`,
    then calls the function with the LLM's arguments as kwargs.
    Sync callables run in a worker thread via ``asyncio.to_thread``
    to avoid blocking the event loop.

    :param tool_name: Tool name from the LLM, e.g. ``"echo"``.
    :param args: Parsed argument dict from the LLM.
    :param agent_spec: The session's :class:`AgentSpec`. ``None``
        when no spec is available (returns an error string).
    :returns: Tool output as a string, or an error message.
    """
    resolved = _resolve_spec_callable(tool_name, agent_spec)
    if isinstance(resolved, str):
        return resolved
    if asyncio.iscoroutinefunction(resolved):
        async_callable = cast("_AsyncDynamicCallable", resolved)
        result = await async_callable(**args)
    else:
        result = await asyncio.to_thread(resolved, **args)
    return str(result) if result is not None else ""


# ── Unity Catalog function dispatch ───────────────────────────
#
# UC function tools are declared with ``catalog_path:`` in the YAML
# and executed via the Databricks SQL Statement Execution API.


def _is_uc_function_tool(
    tool_name: str,
    agent_spec: AgentSpec | None,
) -> bool:
    """
    Check whether *tool_name* is a UC function tool in the spec.

    :param tool_name: Tool name from the LLM, e.g.
        ``"classify_text"``.
    :param agent_spec: The session's :class:`AgentSpec`. ``None``
        when no spec is available.
    :returns: ``True`` if the tool is a
        :attr:`ToolRuntime.UC_FUNCTION` tool.
    """
    if agent_spec is None:
        return False
    local_tools = agent_spec.local_tools
    from omnigent.spec.types import ToolRuntime

    return any(
        lt.name == tool_name and lt.runtime == ToolRuntime.UC_FUNCTION for lt in local_tools
    )


def _resolve_uc_profile(agent_spec: AgentSpec) -> str | None:
    """
    Extract the Databricks profile from the agent spec's executor
    auth configuration.

    Checks ``executor.auth`` (preferred) then falls back to
    ``executor.profile`` (deprecated) and finally
    ``executor.config["profile"]`` (compat bridge).

    :param agent_spec: The session's :class:`AgentSpec`.
    :returns: The profile name, e.g. ``"oss"``, or ``None`` for
        SDK default resolution.
    """
    executor = agent_spec.executor
    # Preferred: executor.auth.profile (DatabricksAuth).
    auth = executor.auth
    auth_profile = getattr(auth, "profile", None)
    if isinstance(auth_profile, str) and auth_profile:
        return auth_profile
    # Deprecated: executor.profile.
    if executor.profile:
        return executor.profile
    # Compat bridge: executor.config["profile"].
    config = _string_object_dict(getattr(executor, "config", None))
    if config is None:
        return None
    profile = config.get("profile")
    return profile if isinstance(profile, str) and profile else None


async def _execute_uc_function_tool(
    tool_name: str,
    args: _JsonObject,
    *,
    agent_spec: AgentSpec | None = None,
) -> str:
    """
    Execute a Unity Catalog function tool and return the output
    string.

    Resolves the ``catalog_path`` from the spec's ``local_tools``,
    extracts the Databricks profile and warehouse ID from the
    executor config, then delegates to
    :func:`omnigent.runner.uc_function.execute_uc_function`.

    :param tool_name: Tool name from the LLM, e.g.
        ``"classify_text"``.
    :param args: Parsed argument dict from the LLM.
    :param agent_spec: The session's :class:`AgentSpec`. Must not
        be ``None`` (caller checks via :func:`_is_uc_function_tool`
        first).
    :returns: Tool output as a string, or an error message.
    """
    from omnigent.runner.uc_function import execute_uc_function

    if agent_spec is None:
        return f"Error: {tool_name} is not a UC function tool"
    local_tools = agent_spec.local_tools
    tool_info = next((lt for lt in local_tools if lt.name == tool_name), None)
    if tool_info is None or tool_info.catalog_path is None:
        return f"Error: {tool_name} is not a UC function tool"

    profile = _resolve_uc_profile(agent_spec)
    warehouse_id = getattr(tool_info, "warehouse_id", None)

    return await execute_uc_function(
        catalog_path=tool_info.catalog_path,
        args=args,
        profile=profile,
        warehouse_id=warehouse_id,
    )


@dataclass(frozen=True)
class _SubagentLabel:
    """
    Human-facing identity fields for a child session.

    :param agent: Sub-agent tool name, e.g. ``"claude"``. ``None`` means the
        server row did not include a valid tool name.
    :param title: Child session title, e.g. ``"issue-1756"``. ``None`` means
        the server row did not include a valid session title.
    """

    agent: str | None
    title: str | None


def _subagent_label(child: _JsonObject) -> _SubagentLabel:
    """
    Extract child identity fields from a child-session summary.

    :param child: One object from
        ``GET /v1/sessions/{parent}/child_sessions``, e.g.
        ``{"tool": "claude", "session_name": "issue-1"}``.
    :returns: Named child identity fields.
    """
    agent = child.get("tool")
    title = child.get("session_name")
    return _SubagentLabel(
        agent=agent if isinstance(agent, str) and agent else None,
        title=title if isinstance(title, str) and title else None,
    )


def _session_wrapper_label(session_payload: _JsonObject) -> str | None:
    """
    Extract the native terminal wrapper label from a session payload.

    :param session_payload: Session or child-session payload, e.g.
        ``{"labels": {"omnigent.wrapper": "codex-native-ui"}}``.
    :returns: Wrapper label value, or ``None`` when absent.
    """
    labels = _string_object_dict(session_payload.get("labels"))
    if labels is None:
        return None
    wrapper = labels.get(_SESSION_WRAPPER_LABEL_KEY)
    return wrapper if isinstance(wrapper, str) and wrapper else None


def _publish_child_launching_update(
    *,
    parent_session_id: str,
    child_session_id: str,
    title: str,
    tool: str,
    session_name: str,
    publish_event: _EventPublisher | None,
) -> None:
    """
    Publish the honest pre-start child state to the parent stream.

    The child session exists at this point, but no child runtime has emitted
    a busy edge yet. Surfacing ``launching`` prevents the UI/orchestrator from
    mistaking session bookkeeping for a running worker.
    """
    event: _JsonObject = {
        "type": "session.child_session.updated",
        "conversation_id": parent_session_id,
        "child_session_id": child_session_id,
        "child": {
            "id": child_session_id,
            "title": title,
            "tool": tool,
            "session_name": session_name,
            "busy": False,
            "current_task_status": "launching",
        },
    }
    if publish_event is not None:
        publish_event(parent_session_id, event)
        return
    from omnigent.runtime import session_stream

    session_stream.publish(parent_session_id, event)


async def _list_child_sessions(
    *,
    server_client: httpx.AsyncClient,
    conversation_id: str,
    limit: int = 100,
    tool: str | None = None,
    session_name: str | None = None,
    include_archived: bool = False,
) -> list[_JsonObject] | str:
    """
    Fetch child-session summaries for a parent session.

    :param server_client: Omnigent server client.
    :param conversation_id: Parent session id, e.g. ``"conv_parent123"``.
    :param limit: Maximum child rows to request, e.g. ``100``.
    :param tool: When set alongside ``session_name``, filter to
        children whose title is ``"{tool}:{session_name}"``
        server-side.
    :param session_name: See ``tool``.
    :param include_archived: When ``True``, archived children are
        returned too (each row carries ``archived``).
    :returns: List of child summary dicts, or an error string.
    """
    params: dict[str, str | int] = {"limit": limit, "order": "desc"}
    if tool and session_name:
        params["tool"] = tool
        params["session_name"] = session_name
    if include_archived:
        params["include_archived"] = "true"
    resp = await server_client.get(
        f"{_session_url(conversation_id)}/child_sessions",
        params=params,
        timeout=30.0,
    )
    if resp.status_code >= 400:
        return f"Error: failed to list child sessions: {resp.status_code} {resp.text[:200]}"
    decoded: object = resp.json()
    payload = _string_object_dict(decoded)
    data = payload.get("data") if payload is not None else None
    if not isinstance(data, list):
        return "Error: server child_sessions response missing data list"
    return [item for raw in data if (item := _string_object_dict(raw)) is not None]


async def _find_existing_child_session(
    *,
    server_client: httpx.AsyncClient,
    conversation_id: str,
    agent: str,
    title: str,
) -> _JsonObject | str | None:
    """
    Find an existing child session by ``(agent, title)``.

    ``sys_session_send`` promises that repeated sends to the same
    pair continue the existing child. The runner must therefore look
    up the row before trying to create a new one; otherwise the
    server's unique child-title constraint turns a continuation into
    a duplicate-create failure.

    :param server_client: Omnigent server client.
    :param conversation_id: Parent session id, e.g. ``"conv_parent123"``.
    :param agent: Sub-agent name, e.g. ``"claude"``.
    :param title: Caller-chosen child title, e.g. ``"issue-1756"``.
    :returns: Matching child summary, ``None`` when absent, or an error
        string when the server lookup failed or the matching child is
        archived (its name is taken but cannot be woken).
    """
    children = await _list_child_sessions(
        server_client=server_client,
        conversation_id=conversation_id,
        limit=1,
        tool=agent,
        session_name=title,
        include_archived=True,
    )
    if isinstance(children, str):
        return children
    for child in children:
        raw_labels = _string_object_dict(child.get("labels"))
        labels = (
            {key: value for key, value in raw_labels.items() if isinstance(value, str)}
            if raw_labels is not None
            else None
        )
        title_value = child.get("title")
        session_title = title_value if isinstance(title_value, str) else None
        if is_session_closed(labels, session_title):
            continue
        if child.get("archived") is True:
            return json.dumps(
                {
                    "error": "session_archived",
                    "conversation_id": child.get("id"),
                    "message": (
                        "this (agent, title) sub-agent session is archived; "
                        "unarchive it with sys_session_unarchive to continue, "
                        "or sys_session_close it to free the name. "
                        "If the session restriction setting prevents recovery, "
                        "open a new session with a handover; if you are a sub-agent, "
                        "report this need to your parent in your final output."
                    ),
                }
            )
        return child
    return None


def _subagent_message_from_args(args: _JsonObject) -> str | None:
    """
    Extract the user message from ``sys_session_send`` arguments.

    The public ``SysSessionSendTool`` contract accepts ``args`` as a plain
    string. polly also sends an object with ``input`` plus metadata such as
    ``purpose`` so its guardrail can classify headless helper usage.

    :param args: Parsed ``sys_session_send`` arguments, e.g.
        ``{"args": "review this"}`` or
        ``{"args": {"input": "review this", "purpose": "review"}}``.
    :returns: Message text, or ``None`` when the payload is malformed.
    """
    raw_message = args.get("args")
    if isinstance(raw_message, dict):
        raw_input = raw_message.get("input")
        return raw_input if isinstance(raw_input, str) else None
    if isinstance(raw_message, str):
        return raw_message
    return None


async def _get_session_metadata(
    server_client: httpx.AsyncClient,
    session_id: str,
    *,
    timeout: float,
    include_items: bool = False,
    include_usage: bool = False,
    include_liveness: bool = False,
    include_live_status: bool = False,
    include_preview: bool = False,
) -> httpx.Response:
    """
    Read a session snapshot via ``GET /v1/sessions/{id}``, light by default.

    The defaults skip every costly optional part of the snapshot: the
    transcript page, the spawn-tree usage aggregate, the runner/host
    liveness lookup, and the live-status probe of the bound runner (so
    ``status`` comes from the server's cached or persisted value). Opt in
    only to the parts the caller reads.

    :param server_client: HTTP client pointed at the Omnigent server.
    :param session_id: Session to read, e.g. ``"conv_abc123"``.
    :param timeout: Request timeout in seconds.
    :param include_items: Return the latest committed ``items``.
    :param include_usage: Return ``total_cost_usd`` / ``usage_by_model``.
    :param include_liveness: Return ``runner_online`` / ``host_online``.
    :param include_live_status: Probe the bound runner for ``status`` on a
        server status-cache miss.
    :param include_preview: Return the latest visible and assistant message excerpts.
    :returns: The raw server response; callers map its status code.
    """
    flags = {
        "include_items": include_items,
        "include_usage": include_usage,
        "include_liveness": include_liveness,
        "include_live_status": include_live_status,
    }
    if include_preview:
        flags["include_preview"] = True
    return await server_client.get(
        _session_url(session_id),
        params={name: "true" if enabled else "false" for name, enabled in flags.items()},
        timeout=timeout,
    )


async def _session_turn_actor(
    *,
    server_client: httpx.AsyncClient,
    conversation_id: str,
) -> str | None:
    """Return the parent turn actor label for runner-originated callbacks."""
    try:
        resp = await _get_session_metadata(server_client, conversation_id, timeout=10.0)
    except (httpx.HTTPError, ValueError, RuntimeError):
        return None
    if resp.status_code != 200:
        return None
    decoded: object = resp.json()
    payload = _string_object_dict(decoded)
    labels = _string_object_dict(payload.get("labels")) if payload is not None else None
    if labels is None:
        return None
    actor = labels.get(_TURN_ACTOR_LABEL)
    return actor if isinstance(actor, str) and actor else None


async def _patch_subagent_label(
    server_client: httpx.AsyncClient,
    child_session_id: str,
    key: str,
    value: str,
    *,
    extra_labels: dict[str, str] | None = None,
) -> str | None:
    """
    Write one runner-owned sub-agent label on a child session.

    :param server_client: HTTP client pointed at the Omnigent server.
    :param child_session_id: Child session id, e.g. ``"conv_abc123"``.
    :param key: Label key, e.g. ``"omnigent.subagent.dispatch_id"``.
    :param value: Label value, e.g. ``"subagent_a1b2c3d4e5f6"``.
    :param extra_labels: Optional companion labels to write in the same patch.
    :returns: A short failure description, or ``None`` on success.
    """
    try:
        resp = await server_client.patch(
            f"{_session_url(child_session_id)}",
            json={"labels": {**(extra_labels or {}), key: value}},
            timeout=30.0,
        )
    except (httpx.HTTPError, ValueError) as exc:
        return f"{type(exc).__name__}: {exc}"
    if resp.status_code >= 400:
        return f"{resp.status_code} {resp.text}"
    return None


async def _record_subagent_receipt(
    server_client: httpx.AsyncClient, child_session_id: str, work_id: str
) -> None:
    """
    Mark a dispatch id as one that will never be delivered as a new result.

    Written when the parent drains the turn's result, and when a continued
    turn was stamped but its send failed. Best effort: a lost receipt costs
    one duplicate delivery after a runner restart, whereas a lost result
    would never reach the parent.

    :param server_client: HTTP client pointed at the Omnigent server.
    :param child_session_id: Child session id, e.g. ``"conv_abc123"``.
    :param work_id: Dispatch id, e.g. ``"subagent_a1b2c3d4e5f6"``.
    :returns: None.
    """
    from omnigent.runner import subagent_work as _subagent_work

    error = await _patch_subagent_label(
        server_client, child_session_id, _subagent_work.SUBAGENT_DELIVERED_ID_LABEL_KEY, work_id
    )
    if error is not None:
        _logger.warning(
            "Failed to record sub-agent delivery receipt for child=%s: %s",
            child_session_id,
            error,
        )


async def _prepare_child_dispatch(
    server_client: httpx.AsyncClient, child_session_id: str, work_id: str
) -> tuple[str | None, str | None]:
    """Read the preceding result before stamping a continued child's new dispatch."""
    from omnigent.runner import subagent_work

    try:
        prior_result = await subagent_work._fetch_latest_assistant_item(
            server_client, child_session_id
        )
    except subagent_work._SubagentRecoveryReadError as exc:
        return None, f"failed to read preceding child result: {exc}"
    error = await _patch_subagent_label(
        server_client,
        child_session_id,
        subagent_work.SUBAGENT_DISPATCH_ID_LABEL_KEY,
        work_id,
        extra_labels=subagent_work.SUBAGENT_DISPATCH_RESET_LABELS,
    )
    return prior_result[0] if prior_result is not None else None, error


async def _post_child_message_event(
    server_client: httpx.AsyncClient,
    session_id: str,
    *,
    content: list[_JsonObject],
    created_by: str | None,
    input_id: str | None = None,
    delivery_mode: Literal["queue", "steer"] | None = None,
) -> httpx.Response:
    """Post a child message, retrying once without best-effort attribution."""
    from omnigent.server.session_collab import AGENT_SESSION_HEADER

    input_id = input_id or uuid.uuid4().hex

    def _payload(actor: str | None) -> _JsonObject:
        data: _JsonObject = {
            "role": "user",
            "content": content,
            "stable_id": input_id,
        }
        if delivery_mode is not None:
            data["delivery_mode"] = delivery_mode
        return {
            "type": "message",
            "data": data,
            **({"created_by": actor} if actor is not None else {}),
        }

    async def post(actor: str | None) -> httpx.Response:
        try:
            return await server_client.post(
                f"{_session_url(session_id)}/events",
                json=_payload(actor),
                headers={AGENT_SESSION_HEADER: "agent"},
                # REQUEST policy may park for a human verdict; keep its existing
                # transport lifetime rather than timing out and resending.
                timeout=_ASK_GATE_DELIVERY_TIMEOUT,
            )
        except httpx.TransportError as exc:
            raise _ChildMessageDeliveryUnknown(session_id, input_id) from exc

    resp = await post(created_by)
    if created_by is None or resp.status_code != 403:
        return resp

    _logger.debug(
        "Child message POST attribution rejected for session=%s; retrying without actor",
        session_id,
    )
    return await post(None)


def _delivery_mode_from_args(args: _JsonObject) -> Literal["queue", "steer"] | None:
    """Validate optional top-level ``delivery`` argument for ``sys_session_send``."""
    raw = args.get("delivery")
    if raw is None:
        return None
    if isinstance(raw, str) and raw == "queue":
        return "queue"
    if isinstance(raw, str) and raw == "steer":
        return "steer"
    raise ValueError("must be 'queue' or 'steer'")


def _steer_refused_json(
    reason: str,
    message: str,
    *,
    conversation_id: str | None = None,
) -> str:
    payload: _JsonObject = {
        "error": "steer_refused",
        "reason": reason,
        "delivery": "steer",
        "message": message,
    }
    if conversation_id is not None:
        payload["conversation_id"] = conversation_id
    return json.dumps(payload)


def _steer_ambiguous_json(
    reason: str,
    detail: str,
    *,
    conversation_id: str | None = None,
) -> str:
    payload: _JsonObject = {
        "status": "steer_ambiguous",
        "delivery": "steer",
        "delivery_outcome": "ambiguous",
        "reason": reason,
        "detail": detail,
        "message": (
            f"Steering outcome ambiguous ({reason}): {detail}. "
            "Check the target session before retrying to avoid duplicate work."
        ),
    }
    if conversation_id is not None:
        payload["conversation_id"] = conversation_id
    return json.dumps(payload)


def _parse_steer_refused_http(
    resp: httpx.Response,
    *,
    conversation_id: str | None = None,
) -> str | None:
    """Extract structured steer refusal (409) or ambiguous (502) JSON, if present."""
    if resp.status_code not in (409, 502):
        return None
    try:
        body = resp.json()
    except ValueError:
        return None
    if not isinstance(body, dict):
        return None
    inner = body.get("detail") if isinstance(body.get("detail"), dict) else body
    if not isinstance(inner, dict):
        return None
    err = inner.get("error")
    reason = inner.get("reason")
    detail = inner.get("detail")
    if resp.status_code == 409 and err == "steer_refused":
        return _steer_refused_json(
            reason if isinstance(reason, str) and reason else "steer_rejected",
            detail if isinstance(detail, str) and detail else "Steering was refused.",
            conversation_id=conversation_id,
        )
    if resp.status_code == 502 and err == "steer_ambiguous":
        return _steer_ambiguous_json(
            reason if isinstance(reason, str) and reason else "delivery_ambiguous",
            detail
            if isinstance(detail, str) and detail
            else "Steering delivery outcome could not be confirmed.",
            conversation_id=conversation_id,
        )
    return None


def _response_delivery_state(resp: httpx.Response) -> tuple[str | None, bool]:
    try:
        body = resp.json()
    except ValueError:
        return None, False
    if not isinstance(body, dict):
        return None, False
    raw_outcome = body.get("delivery_outcome")
    outcome = raw_outcome if isinstance(raw_outcome, str) and raw_outcome else None
    has_envelope = "forwarded" in body or outcome is not None
    return outcome, has_envelope


def _response_delivery_outcome(resp: httpx.Response) -> str | None:
    return _response_delivery_state(resp)[0]


async def _send_to_in_flight_child(
    child_session_id: str,
    message: str,
    *,
    server_client: httpx.AsyncClient,
    conversation_id: str,
    agent: str,
    title: str,
    child_display_title: str,
    wrapper_label: str | None,
    created_by: str | None = None,
    remote: bool = False,
    host_id: str | None = None,
    placement_label: str | None = None,
    delivery: Literal["queue", "steer"] | None = None,
) -> str:
    """Send a message to a child believed to be in flight.

    The message is **posted first**; work tracking is decided only *after* the
    post succeeds, from the child's post-settled work state, under a per-child
    lock. Live completion delivery is keyed by child id (the dispatch-id label
    is read only on restart recovery), so the classify/register step is what
    governs delivery:

    * post fails — nothing was registered or stamped, so the still-running
      turn's tracking is untouched and there is nothing to roll back (the child
      is never torn down);
    * post succeeds and the child's tracked turn is **still active** — reuse
      its existing work entry so its completion still arrives through it;
    * post succeeds and no tracked turn is active — the old turn already ended
      and the server started a new one, or the child was in-flight but untracked
      locally (e.g. after a runner restart). Either way a fresh entry is
      registered in ``running`` (not ``launching``, so the launch-timeout reaper
      leaves it alone) so the new/pre-existing turn's completion is delivered
      rather than dropped against a drained entry.

    Why the post→classify order is loss-safe: the completion path
    ``_on_proxy_stream_end`` is synchronous — it frees the turn slot and marks
    the work entry terminal in one run, with no ``await`` between. On the single
    event loop the runner shares with its sub-agent turns, that makes those two
    inseparable, so a turn that had ended by the time we classify is already
    terminal in the registry — we register fresh for the new turn and never
    reuse a drained entry. The tool's reply follows the runner's delivery
    outcome independently of the work entry used to track completion.

    Concurrent sends to one child are serialized by the per-child lock so they
    can't install divergent entries; the lock is cleaned up with the child's
    work registry (see ``in_flight_send_lock`` /
    ``unregister_subagent_work_for_session``).

    :param child_session_id: The in-flight child session id.
    :param message: Steering message text to inject.
    :param server_client: HTTP client pointed at the Omnigent server.
    :param conversation_id: The parent session id.
    :param agent: Sub-agent name, echoed in the handle.
    :param title: Sub-agent instance title, echoed in the handle.
    :param child_display_title: Display title for the fan-out registration.
    :param wrapper_label: Optional child ``omnigent.wrapper`` label.
    :param created_by: Human actor that sent the nudge, if known.
    :param remote: Whether the child runs on another host (its completion
        then reaches this runner only through the server).
    :param host_id: Host running the child when ``remote``, e.g.
        ``"host_a1b2c3"``.
    :param placement_label: Where the child runs, e.g.
        ``"fn · ~/projects/app"``; recorded on a freshly registered entry.
    :returns: A JSON handle on success; a descriptive error string otherwise.
    """
    from omnigent.runner import subagent_work as _subagent_work

    # A flow step owns the steered turn before the child can complete it; the
    # agent's own steer releases the child only once its post has landed.
    flows.note_child_dispatch(conversation_id, child_session_id, release=False)
    # Post first — before any register/stamp — so a failure leaves the live
    # turn's tracking untouched (nothing to roll back, never a teardown).
    try:
        msg_resp = await _post_child_message_recovering(
            server_client,
            child_session_id,
            content=[{"type": "input_text", "text": message}],
            created_by=created_by,
            delivery_mode=delivery,
        )
    except _ChildMessageDeliveryUnknown as exc:
        return exc.handle()
    except httpx.HTTPError as exc:
        return (
            f"Error: failed to steer in-flight sub-agent {agent!r} title {title!r}: "
            f"{type(exc).__name__}: {exc}"
        )
    if delivery == "steer":
        refused = _parse_steer_refused_http(msg_resp, conversation_id=child_session_id)
        if refused is not None:
            return refused
        if not _message_post_accepted(msg_resp):
            if _message_post_needs_runner_wait(msg_resp):
                return _steer_refused_json(
                    "runner_offline",
                    "Cannot steer: child session runner is offline.",
                    conversation_id=child_session_id,
                )
            return _steer_refused_json(
                "steer_rejected",
                _undelivered_child_message_error(msg_resp),
                conversation_id=child_session_id,
            )
    if not _message_post_accepted(msg_resp):
        return (
            f"Error: failed to steer in-flight sub-agent {agent!r} title {title!r}: "
            f"{_undelivered_child_message_error(msg_resp)}"
        )

    delivery_outcome = _response_delivery_outcome(msg_resp)
    flows.note_child_dispatch(conversation_id, child_session_id)
    async with _subagent_work.in_flight_send_lock(child_session_id):
        entry = _subagent_work.get_subagent_work(child_session_id)
        if entry is not None and entry.status in ("running", "waiting"):
            # The tracked turn is still active, so the post was buffered into it.
            # Reuse the one entry so its single completion delivers under it;
            # re-stamping/replacing here is what would orphan that completion.
            work_id = entry.work_id
        else:
            # No active tracked turn: the old turn ended and a fresh one started,
            # or the in-flight turn was untracked locally (post-restart). Track
            # it freshly so the completion is delivered, directly as "running"
            # (never "launching") to stay clear of the launch-timeout reaper.
            work_id = _subagent_work.new_subagent_work_id()
            _subagent_work.register_child_session(
                child_session_id,
                parent_session_id=conversation_id,
                title=child_display_title,
                tool=agent,
                session_name=title,
            )
            fresh = _subagent_work.register_subagent_work(
                parent_session_id=conversation_id,
                child_session_id=child_session_id,
                agent=agent,
                title=title,
                wrapper_label=wrapper_label,
                created_by=created_by,
                work_id=work_id,
                remote=remote,
                host_id=host_id,
                placement_label=placement_label,
                registered_by="sys_session_send",
            )
            fresh.status = "running"
            _subagent_work.apply_child_start_evidence(fresh)
            # Best-effort dispatch-id stamp for restart recovery only; the
            # in-memory entry above already makes the completion deliverable, so
            # a stamp failure degrades recovery but never live delivery.
            stamp_error = await _patch_subagent_label(
                server_client,
                child_session_id,
                _subagent_work.SUBAGENT_DISPATCH_ID_LABEL_KEY,
                work_id,
                extra_labels=_subagent_work.SUBAGENT_DISPATCH_RESET_LABELS,
            )
            if stamp_error is not None:
                _logger.warning(
                    "steered sub-agent %s: dispatch-id stamp failed (%s); live "
                    "delivery is unaffected, restart recovery for this turn is degraded",
                    child_session_id,
                    stamp_error,
                )

    if delivery == "steer" and delivery_outcome != "steered":
        return _steer_ambiguous_json(
            "steer_unconfirmed",
            "Server did not positively confirm mid-turn steering.",
            conversation_id=child_session_id,
        )
    child = f"sub-agent {agent!r} title {title!r}"
    queued_result = (
        f"Queued for the next turn of {child}."
        if delivery == "queue"
        else f"The runner queued the message for {child}."
    )
    handle_payload: _JsonObject = {
        "task_id": child_session_id,
        "handle_id": child_session_id,
        "conversation_id": child_session_id,
        "kind": "sub_agent",
        "agent": agent,
        "title": title,
    }
    _apply_child_delivery_outcome(
        handle_payload,
        msg_resp,
        delivery=delivery,
        started_status="running",
        started_message=(
            f"The runner accepted the message to start a new turn of {child}. "
            "Use sys_read_inbox for the result."
        ),
        steered_message=(
            f"Steered the in-flight turn of {child}. Use sys_read_inbox for the result."
        ),
        queued_message=f"{queued_result} Use sys_read_inbox for the result.",
        unconfirmed_message=(
            f"The runner accepted the message for {child}. Turn delivery is unconfirmed. "
            "Use sys_read_inbox for the result."
        ),
    )
    return json.dumps(handle_payload)


def _plan_step_from_args(args: _JsonObject) -> str | None:
    """Validate optional ``plan_step`` on ``sys_session_create`` / ``sys_session_send``."""
    raw = args.get("plan_step")
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ValueError("plan_step must be a string")
    try:
        return normalize_step_id(raw)
    except InvalidJournalEntryError as exc:
        raise ValueError(str(exc)) from exc


def _extract_dispatched_session_id(output: str, caller_session_id: str) -> str | None:
    """Return the dispatched session ID when *output* represents a created/sent session."""
    if output.startswith("Error:"):
        return None
    try:
        payload = json.loads(output)
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    if "error" in payload and payload.get("status") != "unknown":
        return None
    if payload.get("peer") is True and payload.get("disposition") in (
        "refused",
        "failed",
        "expired",
    ):
        return None
    sid = payload.get("conversation_id")
    if not isinstance(sid, str) or not sid or sid == caller_session_id:
        return None
    return sid


def _dispatch_link_idempotency_key(
    call_id: str | None, conversation_id: str, step: str, target_sid: str
) -> str:
    raw = (
        f"dispatch:{call_id}"
        if call_id
        else f"dispatch:{conversation_id}:{step}:{target_sid}:{uuid.uuid4().hex[:12]}"
    )
    if len(raw) > IDEMPOTENCY_KEY_MAX_CHARS or not raw.isascii():
        return f"dispatch:sha256:{hashlib.sha256(raw.encode()).hexdigest()}"
    return raw


async def _attach_plan_step_dispatch(
    output: str,
    *,
    plan_step: str | None,
    server_client: httpx.AsyncClient | None,
    conversation_id: str | None,
    publish_event: Callable[[str, _JsonObject], None] | None,
    call_id: str | None,
    await_reply: bool = True,
) -> str:
    """Record a ``dispatch`` journal entry when *output* succeeded and *plan_step* is set."""
    if plan_step is None or server_client is None or conversation_id is None:
        return output
    if output.startswith("Error:"):
        return output
    try:
        payload = json.loads(output)
    except ValueError:
        return output
    if not isinstance(payload, dict):
        return output
    if payload.get("peer") is True:
        if payload.get("disposition") not in ("delivered", "queued", "pending", "held"):
            return output
        if not await_reply:
            return output
        peer_id = payload.get("peer_id")
        receiver_sid = payload.get("conversation_id")
        if (
            not isinstance(peer_id, str)
            or not peer_id
            or not isinstance(receiver_sid, str)
            or not receiver_sid
            or receiver_sid == conversation_id
        ):
            return output
        idem_raw = f"dispatch:peer:{peer_id}"
        idem = (
            idem_raw
            if len(idem_raw) <= IDEMPOTENCY_KEY_MAX_CHARS and idem_raw.isascii()
            else f"dispatch:sha256:{hashlib.sha256(idem_raw.encode()).hexdigest()}"
        )
        try:
            entry, warn = await record_plan_step_wait_dispatch(
                server_client,
                conversation_id=conversation_id,
                step=plan_step,
                content={
                    "wait_kind": "peer_message",
                    "peer_id": peer_id,
                    "receiver_session_id": receiver_sid,
                },
                idempotency_key=idem,
                publish_event=publish_event,
            )
        except Exception as exc:
            _logger.warning(
                "Unexpected failure recording peer wait for %s[%s] -> %s: %s",
                conversation_id,
                plan_step,
                receiver_sid,
                exc,
                exc_info=True,
            )
            entry, warn = None, str(exc)
        if entry is not None:
            payload["plan_step"] = plan_step
        if warn is not None:
            payload["plan_step_link_warning"] = warn
        return json.dumps(payload)
    target_sid = _extract_dispatched_session_id(output, conversation_id)
    if target_sid is None:
        return output
    idem = _dispatch_link_idempotency_key(call_id, conversation_id, plan_step, target_sid)
    try:
        entry, warn = await record_plan_step_dispatch(
            server_client,
            conversation_id=conversation_id,
            step=plan_step,
            target_session_id=target_sid,
            idempotency_key=idem,
            publish_event=publish_event,
        )
    except Exception as exc:
        _logger.warning(
            "Unexpected failure recording dispatch link for %s[%s] -> %s: %s",
            conversation_id,
            plan_step,
            target_sid,
            exc,
            exc_info=True,
        )
        entry, warn = None, str(exc)
    if entry is not None:
        payload["plan_step"] = plan_step
    if warn is not None:
        payload["plan_step_link_warning"] = warn
    return json.dumps(payload)


def _subagent_model_from_args(args: _JsonObject) -> str | None:
    """
    Extract and validate the per-dispatch model from ``sys_session_send`` args.

    The optional ``model`` field lives inside the object form of
    ``args`` (``{"input": ..., "model": ...}``). Malformed values fail
    loud instead of being silently dropped — the value later crosses
    the harness spawn boundary as a ``--model`` argv element.

    :param args: Parsed ``sys_session_send`` arguments, e.g.
        ``{"args": {"input": "fix the bug", "model": "claude-sonnet-4-6"}}``.
    :returns: The validated model id, or ``None`` when absent.
    :raises ValueError: If ``model`` is present but not a string, or
        fails :func:`validate_model_override`.
    """
    raw_message = args.get("args")
    if not isinstance(raw_message, dict):
        return None
    raw_model = raw_message.get("model")
    if raw_model is None:
        return None
    if not isinstance(raw_model, str):
        raise ValueError("'model' must be a string when provided")
    return validate_model_override(raw_model)


async def _session_snapshot(
    server_client: httpx.AsyncClient,
    conversation_id: str,
    *,
    metadata_only: bool = False,
) -> _JsonObject | None:
    """Read one session's JSON snapshot, or ``None`` when unreadable.

    Shared by the dispatch's calling-defaults lookup and parent-model
    inheritance so one dispatch costs at most one session read.
    """
    params = _SESSION_METADATA_PARAMS if metadata_only else None
    try:
        resp = await server_client.get(_session_url(conversation_id), params=params, timeout=10.0)
    except (httpx.HTTPError, ValueError, RuntimeError):
        return None
    if resp.status_code != 200:
        return None
    try:
        payload = resp.json()
    except ValueError:
        return None
    return _string_object_dict(payload)


# Stored metadata avoids probing the runner that is waiting for the response.
_SESSION_METADATA_PARAMS: dict[str, str] = {
    "include_items": "false",
    "include_liveness": "false",
    "include_usage": "false",
    "include_live_status": "false",
}

# Host-name lookups are stable for a runner process; cache the successes so a
# wake/recovery path never re-reads the same host.
_HOST_NAME_CACHE: dict[str, str] = {}

# How long a remote create waits for the child's runner to come online when
# the first message POST is refused, and how often it rechecks. Tests patch
# these to stay fast.
_REMOTE_CHILD_READY_TIMEOUT_S = 300.0
_REMOTE_CHILD_READY_POLL_S = 3.0

# How long a by-id send to an existing child waits for its runner after the
# message POST was refused, and the budget for the retry_session POST that
# relaunches the runner server-side (host-bound grace + launch +
# _HOST_RELAUNCH_RUNNER_CONNECT_TIMEOUT_S + session init). Tests patch the
# wait to stay fast.
_BY_ID_CHILD_READY_TIMEOUT_S = 30.0
_RETRY_SESSION_TIMEOUT = httpx.Timeout(120.0, connect=30.0)

# Must cover the server relaunching an offline receiver:
# grace + launch + _HOST_RELAUNCH_RUNNER_CONNECT_TIMEOUT_S + init.
_PEER_SEND_TIMEOUT_S = 120.0


async def _fetch_session_metadata(
    server_client: httpx.AsyncClient,
    session_id: str,
    *,
    include_liveness: bool = False,
) -> _JsonObject | None:
    """Read one session's metadata-only snapshot, or ``None`` when unreadable.

    :param include_liveness: Request the runner/host liveness lookup. The
        server returns ``runner_online`` as ``None`` without it, so only the
        readiness poll opts in.
    """
    params = dict(_SESSION_METADATA_PARAMS)
    if include_liveness:
        params["include_liveness"] = "true"
    try:
        resp = await server_client.get(
            f"/v1/sessions/{session_id}",
            params=params,
            timeout=10.0,
        )
    except (httpx.HTTPError, RuntimeError):
        return None
    if resp.status_code != 200:
        return None
    try:
        payload = resp.json()
    except ValueError:
        return None
    return _string_object_dict(payload)


async def _effective_host_id(
    server_client: httpx.AsyncClient,
    session_id: str,
    *,
    snapshot: _JsonObject | None = None,
    metadata_only: bool = False,
) -> str | None:
    """Return the first non-null host id at or above *session_id*.

    A child row usually carries no host binding of its own; it runs on the
    runner its nearest host-bound ancestor is pinned to. The walk reads
    metadata-only snapshots and stops at the root or on a cycle.

    :param server_client: HTTP client pointed at the Omnigent server.
    :param session_id: Session to resolve, e.g. ``"conv_child123"``.
    :param snapshot: The session's already-read snapshot, or ``None`` to
        fetch it.
    :param metadata_only: Request only metadata when fetching the initial session.
    :returns: The effective host id, or ``None`` when no host is bound.
    """
    seen = {session_id}
    current = snapshot
    if current is None:
        current = await _session_snapshot(server_client, session_id, metadata_only=metadata_only)
    while current is not None:
        host_id = _optional_string(current.get("host_id"))
        if host_id:
            return host_id
        parent_id = _optional_string(current.get("parent_session_id"))
        if not parent_id or parent_id in seen:
            return None
        seen.add(parent_id)
        current = await _fetch_session_metadata(server_client, parent_id)
    return None


async def _host_name_for(
    server_client: httpx.AsyncClient,
    host_id: str,
) -> str | None:
    """Resolve a host's display name, cached per host id.

    :param server_client: HTTP client pointed at the Omnigent server.
    :param host_id: Host id, e.g. ``"host_a1b2c3"``.
    :returns: The host name, or ``None`` when the lookup fails. Failures are
        not cached, so a later call can recover.
    """
    cached = _HOST_NAME_CACHE.get(host_id)
    if cached is not None:
        return cached
    try:
        resp = await server_client.get(f"/v1/hosts/{host_id}", timeout=30.0)
    except httpx.HTTPError:
        return None
    if resp.status_code != 200:
        return None
    payload = _string_object_dict(resp.json())
    name = payload.get("name") if payload is not None else None
    if isinstance(name, str) and name:
        _HOST_NAME_CACHE[host_id] = name
        return name
    return None


async def _resolve_host(
    server_client: httpx.AsyncClient,
    host: str,
) -> tuple[tuple[str, str] | None, str | None]:
    """Resolve a host id or exact name to ``(host_id, host_name)``.

    Names are matched case-insensitively against the caller's registered
    hosts; a miss reports the known names so the model can correct itself.

    :param server_client: HTTP client pointed at the Omnigent server.
    :param host: Caller-supplied host id or name.
    :returns: ``((host_id, name), None)`` on success, or ``(None, reason)``.
    """
    try:
        resp = await server_client.get("/v1/hosts", timeout=30.0)
    except httpx.HTTPError as exc:
        return None, f"host lookup failed: {type(exc).__name__}: {exc}"
    if resp.status_code != 200:
        return None, f"host lookup returned {resp.status_code}"
    payload = _string_object_dict(resp.json())
    rows = payload.get("hosts") if payload is not None else None
    if not isinstance(rows, list):
        return None, "host lookup returned no hosts"
    return _match_host(rows, host)


def _match_host(rows: list[object], host: str) -> tuple[tuple[str, str] | None, str | None]:
    """Match a host id, or an exact name case-insensitively, among ``/v1/hosts`` rows.

    :param rows: The ``hosts`` array of a ``/v1/hosts`` response.
    :param host: Caller-supplied host id or name.
    :returns: ``((host_id, name), None)`` on a match, else ``(None, reason)``
        naming the known hosts.
    """
    hosts = [row for raw in rows if (row := _string_object_dict(raw)) is not None]
    names = sorted(name for row in hosts if isinstance(name := row.get("name"), str) and name)
    for row in hosts:
        if row.get("host_id") == host:
            name = row.get("name")
            return (host, name if isinstance(name, str) and name else host), None
    lowered = host.casefold()
    for row in hosts:
        name = row.get("name")
        host_id = row.get("host_id")
        if isinstance(name, str) and name.casefold() == lowered and isinstance(host_id, str):
            return (host_id, name), None
    known = ", ".join(names) if names else "(none)"
    return None, f"no registered host matches {host!r}; known hosts: {known}"


def _short_cwd(cwd: str) -> str:
    """Collapse a path for a placement label.

    The path under the home directory reads ``~/…``; anything else keeps its
    last two components.

    :param cwd: Absolute directory path, e.g. ``"/opt/work/projects/app"``.
    :returns: The shortened form, e.g. ``"~/projects/app"`` or ``"b/c"``.
    """
    normalized = cwd.rstrip("/")
    home = str(Path.home()).rstrip("/")
    if home and (normalized == home or normalized.startswith(home + "/")):
        relative = normalized[len(home) :].lstrip("/")
        return "~" if not relative else f"~/{relative}"
    parts = [part for part in normalized.split("/") if part]
    return "/".join(parts[-2:]) if parts else cwd


def _placement_label(host_name: str | None, cwd: str | None) -> str | None:
    """Build ``"<host> · <cwd short>"``, omitting unknown pieces."""
    parts = []
    if host_name:
        parts.append(host_name)
    if cwd:
        parts.append(_short_cwd(cwd))
    return " · ".join(parts) if parts else None


async def _placement_label_for(
    server_client: httpx.AsyncClient,
    *,
    host_id: str | None,
    workspace: str | None,
) -> str | None:
    """Resolve a child's placement label from its host id and cwd."""
    host_name = await _host_name_for(server_client, host_id) if host_id else None
    return _placement_label(host_name, workspace)


async def _fetch_dispatch_calling(
    *,
    server_client: httpx.AsyncClient,
    snapshot: _JsonObject | None,
    agent: str,
    harness: str | None,
    want_model: bool,
    want_effort: bool,
) -> tuple[str | None, str | None]:
    """Read the calling-defaults chain for one built-in member dispatch.

    The server resolves the session's project / host defaults for the child's
    harness; the runner cannot read the project config or the owner's master
    table itself. Best-effort: a transport error, non-200, or malformed body
    is logged and resolves to ``(None, None)`` so the dispatch falls back to
    parent-model inheritance / the sub-agent spec effort rather than failing.

    :param server_client: HTTP client pointed at the Omnigent server.
    :param snapshot: The parent session's already-read snapshot, or ``None``;
        its ``project_id`` / ``host_id`` scope the chain.
    :param agent: The sub-agent's name, sent as the explicit agent.
    :param harness: The child's resolved harness, or ``None``.
    :param want_model: Whether the caller uses the chain's model; ``False``
        (an explicit / pinned value already won) drops it from the result.
    :param want_effort: Whether the caller uses the chain's effort.
    :returns: ``(model, effort)`` from the chain; each is ``None`` when
        unwanted or unresolved.
    """
    snapshot = snapshot or {}
    params: dict[str, str] = {}
    project_id = _optional_string(snapshot.get("project_id"))
    host_id = _optional_string(snapshot.get("host_id"))
    if project_id:
        params["project_id"] = project_id
    if host_id:
        params["host_id"] = host_id
    params["agent_id"] = agent
    if harness:
        params["harness"] = harness
    try:
        resp = await server_client.get("/v1/calling-defaults/resolve", params=params, timeout=10.0)
    except (httpx.HTTPError, RuntimeError) as exc:
        _logger.warning(
            "sys_session_send: calling-defaults lookup failed for sub-agent %r "
            "(%s); falling back to parent-model inheritance / the spec effort",
            agent,
            type(exc).__name__,
            extra={"session_id": runner_primary_session_id()},
        )
        return None, None
    if resp.status_code != 200:
        _logger.warning(
            "sys_session_send: calling-defaults lookup for sub-agent %r returned "
            "%s; falling back to parent-model inheritance / the spec effort",
            agent,
            resp.status_code,
            extra={"session_id": runner_primary_session_id()},
        )
        return None, None
    try:
        payload = _string_object_dict(resp.json())
    except ValueError:
        payload = None
    if payload is None:
        _logger.warning(
            "sys_session_send: calling-defaults lookup for sub-agent %r returned "
            "a malformed body; falling back to parent-model inheritance / the "
            "spec effort",
            agent,
            extra={"session_id": runner_primary_session_id()},
        )
        return None, None
    model = _optional_string(payload.get("model"))
    effort = _optional_string(payload.get("effort"))
    return (model if want_model else None, effort if want_effort else None)


async def _inherited_parent_model(
    *,
    server_client: httpx.AsyncClient,
    conversation_id: str,
    sub_agent_name: str,
    agent_spec: AgentSpec | None,
    child_harness: str | None,
    snapshot: _JsonObject | None = None,
) -> str | None:
    """
    Resolve the parent session's model for a dispatch that names none.

    A user who selects a model for a session expects the whole session —
    including the sub-agents it fans out to — to run on it; without
    inheritance a dispatch that omits ``args.model`` silently lands on the
    worker/provider default. Inheritance is best-effort and skips quietly
    (unlike the explicit ``args.model`` path, which fails loud) because the
    caller asked for nothing:

    - a sub-agent spec that pins its own ``executor.model`` keeps it — the
      worker's author chose that model deliberately;
    - a child harness without model-override plumbing runs its default;
    - a parent model outside the child harness's family (e.g. a Claude
      selection dispatched to a codex worker) is not forced across vendors;
    - a child on a *different harness vendor* than the parent runs its own
      default unless an inference binding validates the id (see
      :func:`_child_is_foreign_harness` and
      :func:`_harness_has_inference_binding`). The parent's model belongs to the
      parent harness's provider vocabulary, so a foreign harness resolves it
      against its own provider where it may not be servable.

    :param server_client: HTTP client pointed at the Omnigent server.
    :param conversation_id: The parent session id.
    :param sub_agent_name: Name of the sub-agent being dispatched.
    :param agent_spec: Parent agent's spec.
    :param child_harness: The child's resolved harness, e.g. ``"claude-sdk"``.
    :param snapshot: The parent session snapshot already read for this
        dispatch to reuse, or ``None`` to read it here.
    :returns: The parent's effective model to inherit, or ``None`` when
        inheritance does not apply.
    """
    sub_spec = _find_subagent_spec(sub_agent_name, agent_spec)
    spec_model = getattr(getattr(sub_spec, "executor", None), "model", None)
    if isinstance(spec_model, str) and spec_model:
        return None
    if not harness_supports_model_override(child_harness):
        return None
    if snapshot is None:
        snapshot = await _session_snapshot(server_client, conversation_id, metadata_only=True)
    if snapshot is None:
        return None
    # Effective selection: an explicit per-session override wins over the
    # spec/CLI-resolved model; both may be absent.
    raw_model = snapshot.get("model_override") or snapshot.get("llm_model")
    if not isinstance(raw_model, str) or not raw_model:
        return None
    try:
        parent_model = validate_model_override(raw_model)
    except ValueError:
        return None
    if child_harness is not None and _dispatch_model_mismatch(child_harness, parent_model):
        _logger.info(
            "sys_session_send: not inheriting parent model %r for sub-agent %r "
            "(family mismatch with harness %s); child runs its default",
            parent_model,
            sub_agent_name,
            child_harness,
            extra={"session_id": runner_primary_session_id()},
        )
        return None
    if (
        child_harness is not None
        and not _harness_has_inference_binding(child_harness)
        and _child_is_foreign_harness(child_harness, snapshot.get("harness"))
    ):
        _logger.info(
            "sys_session_send: not inheriting parent model %r for sub-agent %r "
            "(child harness %s differs from the parent harness %r); child runs "
            "its default",
            parent_model,
            sub_agent_name,
            child_harness,
            snapshot.get("harness"),
            extra={"session_id": runner_primary_session_id()},
        )
        return None
    return parent_model


def _subagent_reasoning_effort_from_args(args: _JsonObject) -> str | None:
    """
    Extract the optional ``reasoning_effort`` from
    ``sys_session_send`` args.

    :param args: Decoded tool arguments, e.g.
        ``{"args": {"input": "fix the bug", "reasoning_effort": "high"}}``.
    :returns: The requested effort, or ``None`` when absent.
    :raises ValueError: If ``reasoning_effort`` is present but is not a
        non-empty string.
    """
    raw_message = args.get("args")
    if not isinstance(raw_message, dict):
        return None
    raw_effort = raw_message.get("reasoning_effort")
    if raw_effort is None:
        return None
    if not isinstance(raw_effort, str) or not raw_effort:
        raise ValueError("'reasoning_effort' must be a non-empty string when provided")
    return raw_effort


def _subagent_file_ids_from_args(args: _JsonObject) -> list[str]:
    """
    Extract the optional ``file_ids`` from ``sys_session_send`` args.

    ``file_ids`` lives only in the object form of ``args``
    (``{"input": ..., "file_ids": [...]}``); the plain-string form
    carries no files. A present-but-malformed value fails loud rather
    than being silently dropped — the ids later drive a parent→child
    file copy whose failure must surface to the caller.

    :param args: Parsed ``sys_session_send`` arguments, e.g.
        ``{"args": {"input": "review", "file_ids": ["file_abc"]}}``.
    :returns: The requested file ids in order, or ``[]`` when absent.
    :raises ValueError: If ``file_ids`` is present but is not a non-empty
        list of unique non-empty strings.
    """
    raw_message = args.get("args")
    if not isinstance(raw_message, dict):
        return []
    raw_ids = raw_message.get("file_ids")
    if raw_ids is None:
        return []
    if not isinstance(raw_ids, list) or not all(isinstance(fid, str) and fid for fid in raw_ids):
        raise ValueError("'file_ids' must be a list of non-empty strings when provided")
    if not raw_ids:
        raise ValueError("'file_ids' must contain at least one file id when provided")
    if len(set(raw_ids)) != len(raw_ids):
        raise ValueError("'file_ids' must not contain duplicate file ids")
    return list(raw_ids)


async def _teardown_failed_child(
    server_client: httpx.AsyncClient,
    child_session_id: str,
    *,
    created_child: bool,
    expected_work_id: str | None = None,
) -> str | None:
    """Undo a failed named-send spawn so it leaves no phantom behind.

    Unregisters the runner-local child/work mappings and, when this send
    just created the server child session, deletes it. Deleting the child
    also reclaims any files copied into it before the failure — leaving an
    empty child behind would poison a retry with the same ``(agent, title)``
    (the next send would attach to the phantom instead of spawning clean)
    and orphan the copied file rows. A continued child keeps its session,
    so its already-stamped dispatch id gets a delivery receipt instead;
    otherwise a runner restart would replay the previous turn's result as
    this turn's. Used on both the copy/content failure and the
    message-post failure paths so they tear down identically.

    :returns: ``None`` when no server cleanup was needed or cleanup
        succeeded, otherwise a parent-visible warning string.
    """
    from omnigent.runner import subagent_work as _subagent_work

    entry = _subagent_work.get_subagent_work(child_session_id)
    if expected_work_id is not None and (entry is None or entry.work_id != expected_work_id):
        return None
    _subagent_work.unregister_child_session(child_session_id)
    _subagent_work.unregister_subagent_work(child_session_id, work_id=expected_work_id)
    if not created_child:
        if entry is not None:
            await _record_subagent_receipt(server_client, child_session_id, entry.work_id)
        return None

    last_error = ""
    for attempt in range(2):
        try:
            resp = await server_client.delete(
                f"{_session_url(child_session_id)}",
                timeout=30.0,
            )
        except (httpx.HTTPError, ValueError) as exc:
            last_error = f"{type(exc).__name__}: {exc}"
        else:
            if resp.status_code < 400:
                return None
            last_error = f"{resp.status_code} {resp.text[:200]}"
            if resp.status_code < 500:
                break
        if attempt == 0:
            await asyncio.sleep(0.1)

    _logger.warning(
        "Failed to delete child session after failed spawn: session=%s error=%s",
        child_session_id,
        last_error,
    )
    return (
        "Warning: failed to delete newly-created child session "
        f"{child_session_id!r}; retrying the same named send may attach "
        f"to that orphaned session. Delete error: {last_error}"
    )


@dataclass(frozen=True)
class CopyResult:
    """
    Outcome of building a subagent's first-turn content.

    Exactly one field is set: ``content`` on success, ``error`` on failure.
    Replaces the earlier ``(value, error)`` tuple union — the dispatch path
    branches on ``error is not None`` to tear down the child and surface the
    message to the parent agent.

    :param content: The first-turn content blocks, or ``None`` on failure.
    :param error: A human-readable error string, or ``None`` on success.
    """

    content: list[_JsonObject] | None = None
    error: str | None = None


async def _build_subagent_message_content(
    message: str,
    file_ids: list[str],
    *,
    child_session_id: str,
    parent_session_id: str,
    server_client: httpx.AsyncClient,
) -> CopyResult:
    """
    Build the child's first-turn content, copying parent files first.

    With no ``file_ids`` this returns the single ``input_text`` block the
    text-only path has always sent (byte-for-byte unchanged). With
    ``file_ids`` it copies those files from the parent into the child via
    the lineage-scoped copy endpoint, then appends one file block per
    original id (in order) referencing the MAPPED child-scoped id.

    The block type mirrors ``_resolve_forwarded_message_content``: an
    ``image/*`` content type yields ``input_image``; everything else
    yields ``input_file``. The content type comes straight from the copy
    response (preserved from the source row), so no per-file metadata
    fetch is needed; when the source had no recorded type, the filename is
    the fallback signal.

    :param message: The user message text.
    :param file_ids: Parent-owned source file ids to forward, in order.
    :param child_session_id: Destination (child) session id.
    :param parent_session_id: Source session id (the dispatching runner's
        own session), passed as the copy ``source_session_id``.
    :param server_client: Authenticated Omnigent server client.
    :returns: A :class:`CopyResult` — ``content`` set on success, ``error``
        set when the copy fails (surfaced to the parent agent).
    """
    content: list[_JsonObject] = [{"type": "input_text", "text": str(message)}]
    if not file_ids:
        return CopyResult(content=content)

    try:
        copy_resp = await server_client.post(
            f"{_session_url(child_session_id)}/resources/files:copy",
            json={"source_session_id": parent_session_id, "file_ids": file_ids},
            timeout=30.0,
        )
    except (httpx.HTTPError, ValueError) as exc:
        return CopyResult(
            error=f"Error: failed to copy files to child: {type(exc).__name__}: {exc}"
        )
    if copy_resp.status_code >= 400:
        return CopyResult(
            error=(
                f"Error: failed to copy files to child: "
                f"{copy_resp.status_code} {copy_resp.text[:200]}"
            )
        )

    decoded: object = copy_resp.json()
    payload = _string_object_dict(decoded)
    mapping = _string_object_dict(payload.get("mapping")) if payload is not None else None
    if mapping is None:
        return CopyResult(error="Error: file copy response missing 'mapping'")

    for old_id in file_ids:
        entry = _string_object_dict(mapping.get(old_id))
        if entry is None:
            return CopyResult(error=f"Error: file copy mapping missing entry for {old_id!r}")
        new_id = entry.get("new_id")
        if not isinstance(new_id, str) or not new_id:
            return CopyResult(error=f"Error: file copy mapping missing new id for {old_id!r}")
        # The copy response preserves the source's content_type, so the
        # image-vs-file split uses the true type — no per-file metadata GET.
        # Fall back to a filename guess only when the source had none.
        raw_content_type = entry.get("content_type")
        content_type = raw_content_type if isinstance(raw_content_type, str) else ""
        if not content_type:
            filename = entry.get("filename")
            guessed, _ = (
                mimetypes.guess_type(filename) if isinstance(filename, str) else (None, None)
            )
            content_type = guessed or ""
        block_type = "input_image" if content_type.startswith("image/") else "input_file"
        content.append({"type": block_type, "file_id": new_id})

    return CopyResult(content=content)


def _find_subagent_spec(sub_agent_name: str, agent_spec: AgentSpec | None) -> AgentSpec | None:
    """
    Look up a named sub-agent's spec in the parent's ``sub_agents`` list.

    :param sub_agent_name: Name of the sub-agent, e.g. ``"claude_code"``.
    :param agent_spec: Parent agent's spec. ``None`` when no spec is
        available.
    :returns: The sub-agent's spec (an :class:`AgentSpec` or structural
        equivalent), or ``None`` when absent.
    """
    if agent_spec is None:
        return None
    # Defensive access: resolvers hand us legacy / test spec objects that are
    # only structurally AgentSpec-shaped, and ``_has_subagent`` routes its
    # existence check through here, so a stub without ``sub_agents`` must miss
    # rather than raise.
    for sub_agent in getattr(agent_spec, "sub_agents", None) or []:
        if getattr(sub_agent, "name", None) == sub_agent_name:
            return sub_agent
    # Built-in web_fetch researcher: ``WebFetchTool.__init__`` appends
    # ``__web_researcher`` to the owner's live ``sub_agents`` in memory but
    # never serializes it, so it is absent from the runner's re-parsed spec.
    # Reconstruct it deterministically -- the same pure builder the
    # child-boot resolver (``workflow.py::_find_spec_by_name``) uses -- so
    # this lookup and the dispatch gate agree the sub-agent exists. Without
    # it, ``_has_subagent`` returns True while ``_subagent_harness`` /
    # ``_subagent_allowed_harnesses`` (both routed through here) return
    # ``None``, i.e. the gate and the spec lookup disagree about the same
    # name. Reconstruction is gated inside the helper on the tree actually
    # declaring ``web_fetch``, so a caller-supplied name cannot coerce an
    # arbitrary parent into a shell-capable researcher.
    from omnigent.tools.builtins.web_fetch import (
        RESEARCHER_NAME,
        reconstruct_researcher_spec,
    )

    if sub_agent_name == RESEARCHER_NAME:
        return reconstruct_researcher_spec(agent_spec)
    return None


def _subagent_harness(sub_agent_name: str, agent_spec: AgentSpec | None) -> str | None:
    """
    Resolve the declared harness for a named sub-agent.

    Mirrors the harness derivation in the runner's
    ``_resolve_harness_config`` (``executor.config["harness"]`` falling
    back to ``executor.type``) for the AP-style ``sub_agents`` spec
    shape. Returns ``None`` when the sub-spec or its executor cannot be
    resolved — callers treat that as "unknown harness" and fail loud.

    :param sub_agent_name: Name of the sub-agent, e.g. ``"claude_code"``.
    :param agent_spec: Parent agent's spec. ``None`` when no spec is
        available.
    :returns: Harness id, e.g. ``"codex-native"``, or ``None``.
    """
    from omnigent.models.model_catalog import spec_harness

    sub_spec = _find_subagent_spec(sub_agent_name, agent_spec)
    return spec_harness(sub_spec) if sub_spec is not None else None


def _subagent_harness_override_from_args(args: _JsonObject) -> str | None:
    """
    Extract a per-dispatch harness override from ``sys_session_send`` args.

    The optional ``harness`` field lives in the object form of ``args``
    (``{"input": ..., "harness": "opencode-native"}``). Returned raw (not
    yet canonicalized) so the caller can validate it against the sub-agent
    allowlist and quote the original spelling in errors.

    :param args: Parsed ``sys_session_send`` arguments.
    :returns: The raw harness override, or ``None`` when absent.
    :raises ValueError: If ``harness`` is present but not a string.
    """
    raw_message = args.get("args")
    if not isinstance(raw_message, dict):
        return None
    raw_harness = raw_message.get("harness")
    if raw_harness is None:
        return None
    if not isinstance(raw_harness, str) or not raw_harness:
        raise ValueError("'harness' must be a non-empty string when provided")
    return raw_harness


def _subagent_cost_budget_from_args(
    args: _JsonObject,
) -> _JsonObject | None:
    """
    Extract and validate the per-dispatch cost budget from ``sys_session_send`` args.

    The optional ``cost_budget`` field is an object with max_cost_usd
    (hard limit) and/or ask_thresholds_usd (soft checkpoints). At least
    one must be present.

    :param args: Parsed ``sys_session_send`` arguments.
    :returns: A dict with max_cost_usd and/or ask_thresholds_usd, or
        ``None`` when absent.
    :raises ValueError: If cost_budget is malformed or values are invalid.
    """
    raw_args = args.get("args")
    if isinstance(raw_args, dict):
        budget = raw_args.get("cost_budget")
        if budget is None:
            return None

        if not isinstance(budget, dict):
            raise ValueError("cost_budget must be an object")

        result: _JsonObject = {}
        max_cost_value: float | None = None

        # Extract and validate max_cost_usd if present.
        if "max_cost_usd" in budget:
            max_cost = budget["max_cost_usd"]
            if max_cost is not None:
                if not isinstance(max_cost, str | int | float):
                    raise ValueError("cost_budget.max_cost_usd must be numeric")
                max_cost_value = float(max_cost)
                if max_cost_value <= 0:
                    raise ValueError("cost_budget.max_cost_usd must be > 0")
                result["max_cost_usd"] = max_cost_value

        # Extract and validate ask_thresholds_usd if present.
        if "ask_thresholds_usd" in budget:
            thresholds = budget["ask_thresholds_usd"]
            if thresholds is not None:
                if not isinstance(thresholds, list):
                    raise ValueError("cost_budget.ask_thresholds_usd must be an array")
                if not all(isinstance(threshold, str | int | float) for threshold in thresholds):
                    raise ValueError("cost_budget.ask_thresholds_usd values must be numeric")
                threshold_values = [float(threshold) for threshold in thresholds]
                if not all(threshold > 0 for threshold in threshold_values):
                    raise ValueError("cost_budget.ask_thresholds_usd values must be > 0")
                # Check that thresholds are less than max if both are set.
                if max_cost_value is not None:
                    if any(threshold >= max_cost_value for threshold in threshold_values):
                        raise ValueError("ask_thresholds_usd values must be < max_cost_usd")
                result["ask_thresholds_usd"] = threshold_values

        # At least one must be present.
        if not result:
            raise ValueError("cost_budget must include max_cost_usd and/or ask_thresholds_usd")
        return result

    return None


def _subagent_allowed_harnesses(
    sub_agent_name: str, agent_spec: AgentSpec | None
) -> frozenset[str]:
    """
    Resolve the canonical harness allowlist a sub-agent opts into.

    Reads ``executor.config.allowed_harnesses`` from the named sub-agent's
    spec — the explicit opt-in that gates ``args.harness``. Each entry is
    canonicalized so a user-facing alias still matches.

    :param sub_agent_name: Name of the sub-agent, e.g. ``"opencode"``.
    :param agent_spec: Parent agent's spec.
    :returns: Canonical allowlisted harness ids (empty when none declared).
    """
    sub_spec = _find_subagent_spec(sub_agent_name, agent_spec)
    if sub_spec is None:
        return frozenset()
    raw_allowed: object = sub_spec.executor.config.get("allowed_harnesses")
    if not isinstance(raw_allowed, (list, tuple, set, frozenset)):
        return frozenset()
    return frozenset(
        canonicalize_harness(str(entry)) or str(entry)
        for entry in raw_allowed
        if isinstance(entry, str) and entry
    )


def _dispatch_model_mismatch(harness: str, model: str) -> str | None:
    """Treat configured model IDs as opaque; legacy sessions retain family checks."""
    from omnigent.errors import OmnigentError
    from omnigent.inference_config import (
        binding_for_harness,
        load_runtime_inference_config,
        resolve_bound_model,
    )

    config = load_runtime_inference_config()
    if binding_for_harness(config, harness) is not None:
        try:
            resolve_bound_model(config, harness, model)
        except OmnigentError as exc:
            return str(exc)
        return None
    return model_family_mismatch(harness, model)


@dataclass
class _PeerSendOpts:
    """Validated peer-only options from ``sys_session_send`` arguments."""

    correlation_id: str | None = None
    in_reply_to: str | None = None
    wait_seconds: int = 0
    wait_for_reply_seconds: int = 0
    present: bool = False


def _allow_terminals_for(conversation_id: str | None) -> bool:
    """Return the session's cached allow-terminals flag, defaulting on."""
    if not conversation_id:
        return True
    try:
        import omnigent.runner.app as _runner_app_mod

        get_flag = getattr(_runner_app_mod, "get_session_allow_terminals", None)
        if callable(get_flag):
            return bool(get_flag(conversation_id))
    except ImportError:  # pragma: no cover — runner always present in prod
        return True
    return True


def _peer_messaging_enabled_for(conversation_id: str | None) -> bool:
    """Return the session's cached peer-messaging flag, defaulting off.

    Reads the runner's per-session init snapshot cache (seeded from the
    server's session-init envelope). Importing the runner app
    module is lazy so unit tests can exercise dispatch standalone.

    :param conversation_id: The caller's session id, or ``None``.
    :returns: ``True`` when the session initialized with the flag on.
    """
    if not conversation_id:
        return False
    try:
        import omnigent.runner.app as _runner_app_mod

        get_flag = getattr(_runner_app_mod, "get_session_peer_messaging_enabled", None)
        if callable(get_flag):
            return bool(get_flag(conversation_id))
    except ImportError:  # pragma: no cover — runner always present in prod
        return False
    return False


def _session_open_enabled_for(conversation_id: str | None) -> bool:
    """Return the session's cached session-open flag, defaulting off.

    Reads the runner's per-session init snapshot cache (seeded from the
    server's session-init envelope). Importing the runner app module is
    lazy so unit tests can exercise dispatch standalone.

    :param conversation_id: The caller's session id, or ``None``.
    :returns: ``True`` when the session is top-level with peer messaging on.
    """
    if not conversation_id:
        return False
    try:
        import omnigent.runner.app as _runner_app_mod

        get_flag = getattr(_runner_app_mod, "get_session_open_enabled", None)
        if callable(get_flag):
            return bool(get_flag(conversation_id))
    except ImportError:  # pragma: no cover — runner always present in prod
        return False
    return False


def _peer_send_opts_from_args(args: _JsonObject) -> _PeerSendOpts:
    """Extract and validate the peer-only ``sys_session_send`` options.

    ``correlation_id`` (≤ 64 chars), ``wait_seconds`` (≥ 0, capped by the
    owner's undelivered-message lifetime on the server) and
    ``wait_for_reply_seconds`` (0–600) ride top-level alongside
    ``session_id``; named (agent, title) sends reject them and child
    sends reject them once the peer branch is out of reach.

    :param args: Parsed ``sys_session_send`` arguments.
    :returns: The validated options (all defaults when absent).
    :raises ValueError: If any present option is out of range or mistyped.
    """
    opts = _PeerSendOpts()
    raw_correlation = args.get("correlation_id")
    if raw_correlation is not None:
        opts.present = True
        if not isinstance(raw_correlation, str) or not raw_correlation:
            raise ValueError("'correlation_id' must be a non-empty string when provided")
        if len(raw_correlation) > 64:
            raise ValueError("'correlation_id' must be at most 64 characters")
        opts.correlation_id = raw_correlation
    original = args.get("in_reply_to")
    if original is not None:
        if not isinstance(original, str) or not re.fullmatch(r"[0-9a-f]{32}", original):
            raise ValueError("'in_reply_to' must be an original peer message id")
        opts.present = True
        opts.in_reply_to = original
    raw_wait = args.get("wait_seconds")
    if raw_wait is not None:
        opts.present = True
        if isinstance(raw_wait, bool) or not isinstance(raw_wait, int):
            raise ValueError("'wait_seconds' must be an integer when provided")
        if raw_wait < 0:
            raise ValueError("'wait_seconds' must be a non-negative integer")
        opts.wait_seconds = raw_wait
    raw_reply_wait = args.get("wait_for_reply_seconds")
    if raw_reply_wait is not None:
        opts.present = True
        if isinstance(raw_reply_wait, bool) or not isinstance(raw_reply_wait, int):
            raise ValueError("'wait_for_reply_seconds' must be an integer when provided")
        if raw_reply_wait < 0 or raw_reply_wait > 600:
            raise ValueError("'wait_for_reply_seconds' must be between 0 and 600")
        opts.wait_for_reply_seconds = raw_reply_wait
    return opts


def _harness_has_inference_binding(harness: str) -> bool:
    """Whether an inference binding owns *harness*'s model namespace.

    A bound harness resolves ids through ``resolve_bound_model`` at launch
    (see the opencode/claude launch paths in :mod:`omnigent.runner.app`), so a
    binding-validated bare id needs no ``provider/`` prefix or Databricks
    profile; ``_dispatch_model_mismatch`` has already vetted the id against
    the binding's allowlist by the time inheritance consults this.

    :param harness: The child's resolved harness, e.g. ``"opencode-native"``.
    :returns: ``True`` when a binding is configured for the harness.
    """
    from omnigent.inference_config import binding_for_harness, load_runtime_inference_config

    return binding_for_harness(load_runtime_inference_config(), harness) is not None


def _harness_vendor_key(canon: str) -> str:
    """Return a vendor key that unifies a harness's native/SDK spellings.

    Single-vendor harnesses key on their ``ModelFamily`` (claude / gpt / gemini),
    so ``claude-native``, ``claude-sdk`` and ``claude_sdk`` all collapse to
    ``"claude"`` and ``codex`` / ``codex-native`` to ``"gpt"``. Multi-model
    harnesses have no single family, so they key on the base name with
    ``-native`` dropped (``pi`` ↔ ``pi-native``, ``opencode`` ↔
    ``opencode-native``). The ``_``→``-`` fold lets the executor-type spelling
    ``claude_sdk`` resolve to the ``claude-sdk`` capability row.

    :param canon: A canonical harness id, e.g. ``"claude-sdk"``.
    :returns: The vendor key, e.g. ``"claude"``.
    """
    from omnigent.harness_capabilities import ModelFamily
    from omnigent.harness_plugins import harness_capabilities

    caps = harness_capabilities()
    cap = caps.get(canon) or caps.get(canon.replace("_", "-"))
    if cap is not None and cap.model_family is not ModelFamily.MULTI:
        return cap.model_family.value
    return native_terminal_name(canon) or canon


def _child_is_foreign_harness(child_harness: str, parent_harness: object) -> bool:
    """
    Report whether *child_harness* is a different harness vendor than the parent.

    The parent's model belongs to the parent harness's provider vocabulary, so a
    child on a different harness resolves it against its own provider where it
    may not be servable — inheritance should skip and let the child use its own
    default. Vendor identity is :func:`_harness_vendor_key`, which folds a
    vendor's native/SDK spellings together (``claude-native`` ↔ ``claude-sdk``,
    ``pi`` ↔ ``pi-native``) so same-vendor children inherit while genuinely
    different vendors (claude vs gpt vs pi vs opencode) skip. A child whose
    inference binding validated the id is exempted upstream by
    :func:`_harness_has_inference_binding`.

    :param child_harness: The child's resolved harness, alias or canonical.
    :param parent_harness: The parent session's ``harness`` field from its
        snapshot; a non-string (missing) is treated as "differs".
    :returns: ``True`` when inheritance should be skipped for this child.
    """
    child_canon = canonicalize_harness(child_harness)
    if child_canon is None:
        return False
    parent_canon = (
        canonicalize_harness(parent_harness) if isinstance(parent_harness, str) else None
    )
    if parent_canon is None:
        return True
    return _harness_vendor_key(parent_canon) != _harness_vendor_key(child_canon)


def _normalize_subagent_model(
    model: str,
    *,
    sub_agent_name: str,
    agent_spec: AgentSpec | None,
    harness: str | None,
) -> str:
    """
    Localize a per-dispatch model id for the child's resolved provider.

    Runs after the family guard (see
    :func:`omnigent.models.model_override.normalize_model_for_provider` for
    the ordering rationale): a canonical vendor id is prefixed with
    ``databricks-`` when the child routes through the Databricks
    gateway, and the prefix is stripped for a vendor-direct child. When
    the child's provider cannot be determined, the id passes through
    unchanged — the existing fail-loud harness error stays the net.

    :param model: The validated requested model id, e.g.
        ``"claude-sonnet-4-6"``.
    :param sub_agent_name: Name of the sub-agent being dispatched.
    :param agent_spec: Parent agent's spec. ``None`` skips normalization.
    :param harness: The child's declared harness, e.g. ``"claude-native"``.
    :returns: The id to persist as ``model_override``.
    """
    from omnigent.inference_config import binding_for_harness, load_runtime_inference_config
    from omnigent.models.model_catalog import resolve_model_provider

    # ACP commands own their model namespace, even when provider credentials are shared.
    if canonicalize_harness(harness) == "acp" or (
        harness is not None
        and binding_for_harness(load_runtime_inference_config(), harness) is not None
    ):
        return model
    sub_spec = _find_subagent_spec(sub_agent_name, agent_spec)
    if sub_spec is None or harness is None:
        return model
    # resolve_model_provider is total — undeterminable providers come
    # back as kind "none", which normalize passes through.
    provider = resolve_model_provider(sub_spec, harness)
    normalized = normalize_model_for_provider(model, provider.kind)
    if normalized != model:
        _logger.info(
            "sys_session_send: localized model %r -> %r for sub-agent %r "
            "(harness %s, provider kind %s)",
            model,
            normalized,
            sub_agent_name,
            harness,
            provider.kind,
            extra={"session_id": runner_primary_session_id()},
        )
    return normalized


async def _execute_list_models_tool(
    args: _JsonObject,
    *,
    agent_spec: AgentSpec | None,
    server_client: httpx.AsyncClient | None,
) -> str:
    """
    Dispatch ``sys_list_models``: per-worker model availability.

    Runs the enumeration off the event loop — provider resolution reads
    config files and the listing fetches hit provider HTTP APIs (TTL-
    cached in :mod:`omnigent.models.model_catalog`). A call naming
    ``host`` / ``agent_id`` lists that host's launch catalog instead.

    :param args: Parsed tool arguments; empty for the worker listing.
    :param agent_spec: The calling session's agent spec; its
        ``sub_agents`` define the worker rows.
    :param server_client: HTTP client for the host-catalog read, if any.
    :returns: JSON mapping of worker name (plus ``"self"``) to its
        ``{source, verified, models, note}`` row, or an error string.
    """
    if requests_host_catalog(args):
        return await _list_host_catalog(args, server_client)
    if agent_spec is None:
        return "Error: sys_list_models requires an agent spec"
    from omnigent.models.model_catalog import catalog_for_spec

    catalog = await asyncio.to_thread(catalog_for_spec, agent_spec)
    return json.dumps(catalog)


async def _request_server_object(
    server_client: httpx.AsyncClient,
    path: str,
    params: dict[str, str] | None = None,
    *,
    post_body: dict[str, str] | None = None,
) -> tuple[_JsonObject | None, str | None]:
    """Return a JSON response from the server, or the reason the request failed."""
    try:
        if post_body is None:
            resp = await server_client.get(path, params=params, timeout=30.0)
        else:
            # Allow the server's longer forced catalog probes to finish.
            resp = await server_client.post(path, json=post_body, timeout=210.0)
    except httpx.HTTPError as exc:
        return None, f"{path} failed: {type(exc).__name__}: {exc}"
    if resp.status_code != 200:
        return None, f"{path} returned {resp.status_code}"
    try:
        payload = _string_object_dict(resp.json())
    except ValueError:
        payload = None
    if payload is None:
        return None, f"{path} returned a malformed body"
    return payload, None


async def _list_host_catalog(args: _JsonObject, server_client: httpx.AsyncClient | None) -> str:
    """
    List one host's launch catalog for an agent's harness.

    The server maps the agent to its harness as a session create would
    (``/v1/calling-defaults/resolve``); the rows come from the same catalog
    the new-session picker reads (``/v1/calling-defaults/catalogs``).

    :param args: Tool arguments carrying ``host`` (id or exact name),
        ``agent_id`` and optional ``refresh``.
    :param server_client: HTTP client pointed at the Omnigent server.
    :returns: JSON with the host, harness, ``fetched_at``, ``stale`` and
        the model rows, or a JSON ``{"error", "message"}`` object.
    """
    host_arg = _optional_string(args.get("host"))
    agent_id = _optional_string(args.get("agent_id"))
    refresh = args.get("refresh", False)
    if not host_arg or not agent_id:
        return json.dumps(
            {
                "error": "invalid_arguments",
                "message": "pass 'host' and 'agent_id' together, both non-empty strings",
            }
        )
    if not isinstance(refresh, bool):
        return json.dumps({"error": "invalid_arguments", "message": "'refresh' must be a boolean"})
    if server_client is None:
        return json.dumps({"error": "server_unavailable", "message": HOST_CATALOG_NEEDS_SERVER})
    host_list, error = await _request_server_object(server_client, "/v1/hosts")
    host_rows = host_list.get("hosts") if host_list is not None else None
    if not isinstance(host_rows, list):
        return json.dumps(
            {"error": "catalog_lookup_failed", "message": error or "/v1/hosts returned no hosts"}
        )
    resolved, host_error = _match_host(host_rows, host_arg)
    if resolved is None:
        return json.dumps({"error": "host_not_found", "host": host_arg, "message": host_error})
    host_id, host_name = resolved
    resolution, error = await _request_server_object(
        server_client,
        "/v1/calling-defaults/resolve",
        {"host_id": host_id, "agent_id": agent_id},
    )
    if resolution is None:
        return json.dumps({"error": "catalog_lookup_failed", "message": error})
    harness = _optional_string(resolution.get("harness"))
    if not harness:
        return json.dumps(
            {
                "error": "agent_not_resolved",
                "agent_id": agent_id,
                "message": (
                    f"agent {agent_id!r} did not resolve to a harness; "
                    "use an agent id from sys_agent_list"
                ),
            }
        )
    filters = {"host_id": host_id, "harness": harness}
    if refresh:
        catalogs, error = await _request_server_object(
            server_client, "/v1/calling-defaults/sync", post_body=filters
        )
    else:
        catalogs, error = await _request_server_object(
            server_client, "/v1/calling-defaults/catalogs", filters
        )
    if catalogs is None:
        return json.dumps({"error": "catalog_lookup_failed", "message": error})
    record = next(
        (
            row
            for row in _json_object_list(catalogs.get("rows"))
            if row.get("host_id") == host_id and row.get("harness") == harness
        ),
        None,
    )
    if record is None:
        return json.dumps(
            {
                "error": "catalog_not_cached",
                "host": host_name,
                "host_id": host_id,
                "harness": harness,
                "message": f"host {host_name!r} has no cached model catalog for {harness!r}",
            }
        )
    from omnigent.models.model_reference import split_model_id

    # A row's ``id`` may be only its key; a launch takes ``model ?? id``,
    # as session creation and the picker do.
    models = [
        {
            "id": model_id,
            "provider": split_model_id(model_id)[0],
            "displayName": _optional_string(row.get("displayName")),
            "isDefault": row.get("isDefault") is True,
            "hidden": row.get("hidden") is True,
        }
        for row in _json_object_list(record.get("models"))
        if (model_id := _optional_string(row.get("model")) or _optional_string(row.get("id")))
    ]
    return json.dumps(
        {
            "host": host_name,
            "host_id": host_id,
            "agent_id": agent_id,
            "harness": harness,
            "source": "host_catalog",
            "fetched_at": record.get("fetched_at"),
            "stale": record.get("stale") is True,
            "error": _optional_string(record.get("error")),
            "models": models,
        }
    )


def _subagent_launching_message(agent: str, title: object, task_id: str) -> str:
    """
    Tool-result text for a sub-agent dispatch whose turn is still running.

    Pre-announces the wake notice on the tool-result channel so the model
    recognises it as runtime-originated when it later arrives as a message.

    :param agent: Sub-agent name, e.g. ``"researcher"``.
    :param title: Child instance title supplied at dispatch.
    :param task_id: The child session id, doubling as the task handle.
    :returns: A one-line ``[System: ...]`` status string.
    """
    return (
        f"[System: sub-agent {agent} title {title!r} launching as task "
        f"{task_id}. Result will appear in your inbox; call sys_read_inbox to "
        "check or sys_cancel_task to interrupt it. When it finishes, the "
        "runtime posts a `[System: sub-agent ... finished ...]` wake notice "
        "into this session; that notice comes from the runtime, not from a "
        "person.]"
    )


def _subagent_started_message(agent: str, title: object, task_id: str) -> str:
    """Tool-result text for a sub-agent dispatch accepted by the runner to start a turn."""
    return (
        f"[System: runner accepted the message to start a turn for sub-agent {agent} "
        f"title {title!r} (task {task_id}). Result will appear in your inbox; call "
        "sys_read_inbox to check or sys_cancel_task to interrupt it. When it finishes, "
        "the runtime posts a `[System: sub-agent ... finished ...]` wake notice "
        "into this session; that notice comes from the runtime, not from a person.]"
    )


def _subagent_queued_message(agent: str, title: object, task_id: str) -> str:
    """Tool-result text for a sub-agent dispatch buffered in the runner queue."""
    return (
        f"[System: sub-agent {agent} title {title!r} queued for the next turn as task "
        f"{task_id}. Result will appear in your inbox; call sys_read_inbox to "
        "check or sys_cancel_task to interrupt it. When it finishes, the "
        "runtime posts a `[System: sub-agent ... finished ...]` wake notice "
        "into this session; that notice comes from the runtime, not from a "
        "person.]"
    )


def _subagent_unconfirmed_message(agent: str, title: object, task_id: str) -> str:
    """Tool-result text for a sub-agent dispatch whose turn delivery is unconfirmed."""
    return (
        f"[System: message for sub-agent {agent} title {title!r} (task {task_id}) "
        "was accepted by the server, but turn delivery is unconfirmed; call "
        "sys_read_inbox or check session status before relying on it. If it runs "
        "and finishes, the runtime posts a `[System: sub-agent ... finished ...]` "
        "wake notice into this session; that notice comes from the runtime, not "
        "from a person.]"
    )


def _apply_child_delivery_outcome(
    handle: _JsonObject,
    msg_resp: httpx.Response,
    *,
    delivery: Literal["queue", "steer"] | None,
    started_status: str,
    queued_message: str,
    unconfirmed_message: str,
    started_message: str | None = None,
    steered_message: str | None = None,
    bare_legacy_status: str | None = None,
) -> None:
    """Resolve delivery outcome and align handle status, outcome, and message."""
    outcome, has_envelope = _response_delivery_state(msg_resp)
    if delivery is not None:
        handle["delivery"] = delivery
    if (
        outcome is None
        and not has_envelope
        and delivery is None
        and bare_legacy_status is not None
    ):
        handle["status"] = bare_legacy_status
        return
    resolved = outcome or "unconfirmed"
    handle["delivery_outcome"] = resolved
    if resolved == "queued":
        handle["status"] = "queued"
        handle["message"] = queued_message
    elif resolved == "steered":
        handle["status"] = "running"
        if steered_message is not None:
            handle["message"] = steered_message
    elif resolved == "started":
        handle["status"] = started_status
        if started_message is not None:
            handle["message"] = started_message
    else:
        handle["status"] = "unconfirmed"
        handle["message"] = unconfirmed_message


_SERVER_CONFIRMED_RUNNING_STATUSES = frozenset({"running", "waiting", "in_progress"})
_SERVER_PENDING_START_STATUSES = frozenset({"launching", "queued"})
_STARTUP_HOLD_LABEL_KEYS = ("omnigent.startup.host_load", "omnigent.startup.session_choice")
_STARTUP_HOLD_MARKER_PREFIXES = ("queued@", "releasing@")


def _server_snapshot_pending_start(snapshot: Mapping[str, object]) -> bool:
    """Return whether *snapshot* reports an unstarted launch or queued start."""
    if (
        snapshot.get("status") in _SERVER_PENDING_START_STATUSES
        or snapshot.get("current_task_status") in _SERVER_PENDING_START_STATUSES
    ):
        return True
    hold = snapshot.get("startup_hold")
    has_hold = isinstance(hold, Mapping) and bool(hold)
    if not has_hold:
        labels = snapshot.get("labels")
        has_hold = isinstance(labels, Mapping) and any(
            isinstance(value, str) and value.startswith(_STARTUP_HOLD_MARKER_PREFIXES)
            for key in _STARTUP_HOLD_LABEL_KEYS
            if (value := labels.get(key)) is not None
        )
    if not has_hold:
        return False
    return (
        snapshot.get("busy") is not True
        and snapshot.get("status") not in _SERVER_CONFIRMED_RUNNING_STATUSES
        and snapshot.get("current_task_status") not in _SERVER_CONFIRMED_RUNNING_STATUSES
    )


def _server_snapshot_in_flight(snapshot: Mapping[str, object]) -> bool:
    """Return whether *snapshot* indicates a confirmed active turn."""
    if _server_snapshot_pending_start(snapshot):
        return False
    if snapshot.get("busy") is True:
        return True
    if snapshot.get("status") in _SERVER_CONFIRMED_RUNNING_STATUSES:
        return True
    return snapshot.get("current_task_status") in _SERVER_CONFIRMED_RUNNING_STATUSES


def _server_snapshot_confirms_not_in_flight(snapshot: Mapping[str, object]) -> bool:
    """Return whether *snapshot* affirmatively shows the child is idle or terminal."""
    from omnigent.runner.subagent_work import _SUBAGENT_TERMINAL_STATUSES

    if _server_snapshot_in_flight(snapshot) or _server_snapshot_pending_start(snapshot):
        return False
    terminal_or_idle = _SUBAGENT_TERMINAL_STATUSES | {"idle"}
    return (
        snapshot.get("busy") is False
        or snapshot.get("status") in terminal_or_idle
        or snapshot.get("current_task_status") in terminal_or_idle
    )


@dataclasses.dataclass(frozen=True)
class _ContinuedChildDispatch:
    """Result of checking and reserving a continued child dispatch under its send lock."""

    response: str | None = None
    use_in_flight: bool = False
    work_id: str | None = None
    prior_result_key: str | None = None


async def _retire_failed_dispatch_preparation(
    server_client: httpx.AsyncClient,
    child_session_id: str,
    *,
    attempted_work_id: str,
    expired_work_id: str | None,
) -> None:
    """Retire whichever dispatch ID actually persisted when preparation failed ambiguously."""
    from omnigent.runner import subagent_work as _subagent_work

    persisted_id: str | None = None
    try:
        meta = await _get_session_metadata(server_client, child_session_id, timeout=10.0)
        if meta.status_code == 200:
            labels = meta.json().get("labels")
            if isinstance(labels, Mapping):
                raw_id = labels.get(_subagent_work.SUBAGENT_DISPATCH_ID_LABEL_KEY)
                if isinstance(raw_id, str) and raw_id:
                    persisted_id = raw_id
    except (httpx.HTTPError, ValueError, RuntimeError):
        persisted_id = None

    if persisted_id == attempted_work_id:
        await _record_subagent_receipt(server_client, child_session_id, attempted_work_id)
    elif expired_work_id is not None:
        await _record_subagent_receipt(server_client, child_session_id, expired_work_id)
    if expired_work_id is not None:
        _subagent_work.retire_expired_unconfirmed_launch(child_session_id, work_id=expired_work_id)


async def _reserve_continued_child_dispatch(
    server_client: httpx.AsyncClient,
    *,
    parent_session_id: str | None,
    child_session_id: str,
    server_snapshot: Mapping[str, object],
    delivery: Literal["queue", "steer"] | None,
    starting_message: str,
    agent: str,
    title: str,
    child_display_title: str,
    wrapper_label: str | None,
    created_by: str | None,
    remote: bool,
    host_id: str | None,
    placement_label: str | None,
) -> _ContinuedChildDispatch:
    """Guard, expire stale pending launches, and reserve a continued dispatch atomically."""
    from omnigent.runner import subagent_work as _subagent_work

    server_in_flight = _server_snapshot_in_flight(server_snapshot)
    server_not_in_flight = _server_snapshot_confirms_not_in_flight(server_snapshot)
    server_pending_start = _server_snapshot_pending_start(server_snapshot)

    async with _subagent_work.in_flight_send_lock(child_session_id):
        existing_work, expired_work_id = _subagent_work.resolve_pending_launch_before_send(
            child_session_id,
            server_in_flight=server_in_flight,
            server_not_in_flight=server_not_in_flight,
        )
        if (
            existing_work is not None
            and existing_work.status in {"launching", "launch_unconfirmed"}
        ) or server_pending_start:
            if delivery == "steer":
                return _ContinuedChildDispatch(
                    response=_steer_refused_json(
                        "turn_starting",
                        f"Cannot steer session {child_session_id!r}: its turn is still starting.",
                        conversation_id=child_session_id,
                    )
                )
            return _ContinuedChildDispatch(response=starting_message)

        if (
            existing_work is not None and existing_work.status in ("running", "waiting")
        ) or server_in_flight:
            return _ContinuedChildDispatch(use_in_flight=True)

        if delivery == "steer":
            if expired_work_id is not None:
                await _record_subagent_receipt(server_client, child_session_id, expired_work_id)
                _subagent_work.retire_expired_unconfirmed_launch(
                    child_session_id, work_id=expired_work_id
                )
            return _ContinuedChildDispatch(
                response=_steer_refused_json(
                    "no_active_turn",
                    f"Cannot steer session {child_session_id!r}: no active turn is running.",
                    conversation_id=child_session_id,
                )
            )

        work_id = _subagent_work.new_subagent_work_id()
        prior_result_key, stamp_error = await _prepare_child_dispatch(
            server_client, child_session_id, work_id
        )
        if stamp_error is not None:
            await _retire_failed_dispatch_preparation(
                server_client,
                child_session_id,
                attempted_work_id=work_id,
                expired_work_id=expired_work_id,
            )
            return _ContinuedChildDispatch(
                response=f"Error: failed to record sub-agent dispatch: {stamp_error}"
            )
        if expired_work_id is not None:
            _subagent_work.retire_expired_unconfirmed_launch(
                child_session_id, work_id=expired_work_id
            )
        if parent_session_id is not None:
            _subagent_work.register_child_session(
                child_session_id,
                parent_session_id=parent_session_id,
                title=child_display_title,
                tool=agent,
                session_name=title,
            )
            _subagent_work.register_subagent_work(
                parent_session_id=parent_session_id,
                child_session_id=child_session_id,
                agent=agent,
                title=title,
                wrapper_label=wrapper_label,
                created_by=created_by,
                work_id=work_id,
                remote=remote,
                host_id=host_id,
                placement_label=placement_label,
                registered_by="sys_session_send",
                prior_result_key=prior_result_key,
            )
        return _ContinuedChildDispatch(work_id=work_id, prior_result_key=prior_result_key)


def _apply_child_launch_delivery_outcome(
    handle: _JsonObject,
    msg_resp: httpx.Response,
    *,
    agent: str,
    title: object,
    task_id: str,
    delivery: Literal["queue", "steer"] | None,
) -> None:
    """Propagate an explicit or missing runner delivery outcome onto a child handle."""
    _apply_child_delivery_outcome(
        handle,
        msg_resp,
        delivery=delivery,
        started_status="launching",
        started_message=_subagent_started_message(agent, title, task_id),
        queued_message=_subagent_queued_message(agent, title, task_id),
        unconfirmed_message=_subagent_unconfirmed_message(agent, title, task_id),
        bare_legacy_status="launching",
    )


def _member_harness_name(harness: object) -> str | None:
    """Canonicalize a member snapshot / override harness spelling for comparison."""
    if not isinstance(harness, str) or not harness:
        return None
    return canonicalize_harness(harness) or harness


def _member_dispatch_lock_error(
    role: str,
    member: _JsonObject,
    *,
    model: str | None,
    reasoning_effort: str | None,
    harness_override: str | None,
) -> str | None:
    """
    Return the tool error locking *role* to its session member snapshot.

    The session froze the member's harness / model / effort at create, so an
    explicit per-dispatch value that differs is rejected instead of silently
    changing the member, and a member the server marked unavailable refuses
    the dispatch outright. Explicit values equal to the snapshot pass through
    to the normal creation path.

    :param role: The named sub-agent role, e.g. ``"researcher"``.
    :param member: The role's parsed snapshot entry.
    :param model: Explicit ``args.model`` from the dispatch, or ``None``.
    :param reasoning_effort: Explicit ``args.reasoning_effort``, or ``None``.
    :param harness_override: Explicit ``args.harness`` (raw), or ``None``.
    :returns: An error string when the member is unavailable or an explicit
        argument differs; ``None`` when the dispatch may proceed.
    """
    unavailable = member.get("unavailable")
    if isinstance(unavailable, str) and unavailable:
        return (
            f"Error: member {role!r} is unavailable for this session "
            f"({unavailable}); work cannot be routed to it"
        )
    checks: tuple[tuple[str, str | None, object], ...] = (
        ("harness", harness_override, member.get("harness")),
        ("model", model, member.get("model")),
        ("reasoning_effort", reasoning_effort, member.get("effort")),
    )
    for field, requested, locked in checks:
        if requested is None:
            continue
        if field == "harness":
            matches = _member_harness_name(requested) == _member_harness_name(locked)
        else:
            matches = requested == locked
        if matches:
            continue
        display = locked if isinstance(locked, str) and locked else "default"
        return (
            f"Error: member {role!r} is locked to {display!r} for this session; "
            f"sys_session_send '{field}' cannot change it"
        )
    return None


def _note_member_dispatch_failure(
    conversation_id: str | None,
    role: object,
    error: str,
    *,
    force: bool = False,
    child_session_id: str | None = None,
) -> None:
    """Record a dispatch failure against the turn's member obligations.

    A ``sys_session_send`` naming a role the user addressed meets that role's
    obligation at child registration (inside ``_execute_subagent_tool``), so
    this only records failures: a dispatch that errored before registration,
    or a post-registration teardown (*force*, scoped to the *child_session_id*
    that was torn down) whose spawned child is gone. The turn-end handling
    quotes the first error line. A role with no obligation (or a by-id send)
    is left alone.
    """
    from omnigent.runner import app as _runner_app

    if conversation_id is None or not isinstance(role, str) or not role:
        return
    if not any(
        obligation.role == role
        for obligation in _runner_app.list_member_obligations(conversation_id)
    ):
        return
    reason = error.splitlines()[0].removeprefix("Error:").strip() or "dispatch failed"
    _runner_app.mark_member_obligation_failed(
        conversation_id, role, reason, force=force, child_session_id=child_session_id
    )


def _member_dispatch_unavailable_error(role: str, host_id: str, reason: str) -> str:
    """Return the tool error for a member that cannot run on its host (D-M9).

    :param role: The named sub-agent role, e.g. ``"researcher"``.
    :param host_id: The member's target host id.
    :param reason: Why the member cannot run there, e.g. ``"the host is
        offline"``.
    :returns: An error string naming role, host, and reason.
    """
    return f"Error: member {role!r} cannot run on host {host_id!r}: {reason}"


async def _member_remote_host(
    member_entry: _JsonObject | None,
    *,
    server_client: httpx.AsyncClient,
    conversation_id: str,
) -> str | None:
    """
    Return the member's host when it differs from the lead session's host.

    A member snapshot whose ``host`` is unset runs on the lead's host — the
    existing local path. When it is set, the lead session's own ``host_id``
    decides: equal means the same host (unchanged), anything else is a remote
    dispatch. An unreadable lead session counts as a different host so the
    member's target-host checks are never skipped on a lookup hiccup.

    :param member_entry: The role's parsed member snapshot entry, or ``None``.
    :param server_client: HTTP client pointed at the Omnigent server.
    :param conversation_id: The lead session id.
    :returns: The remote host id, or ``None`` for a same-host member.
    """
    if member_entry is None:
        return None
    member_host = member_entry.get("host")
    if not isinstance(member_host, str) or not member_host:
        return None
    lead_host: str | None = None
    try:
        resp = await server_client.get(f"/v1/sessions/{conversation_id}", timeout=10.0)
        if resp.status_code == 200:
            lead_host = _optional_string(resp.json().get("host_id"))
    except (httpx.HTTPError, RuntimeError):
        lead_host = None
    return None if lead_host == member_host else member_host


async def _child_on_another_host(
    child_host: str | None,
    *,
    server_client: httpx.AsyncClient,
    conversation_id: str,
) -> bool:
    """
    Whether a child on *child_host* runs on another host than the caller's.

    Used by the by-session-id send path, whose target can be any direct child
    (named sends know a member's host from the frozen snapshot instead). A
    child with no recorded host is local by definition; an unreadable caller
    session counts as another host, mirroring ``_member_remote_host``, so the
    dispatch is tracked as remote rather than treated as local on a hiccup.

    :param child_host: The child session's ``host_id``, or ``None``.
    :param server_client: HTTP client pointed at the Omnigent server.
    :param conversation_id: The calling session id.
    :returns: ``True`` when the child runs on a different host.
    """
    if not child_host:
        return False
    lead_host: str | None = None
    try:
        resp = await server_client.get(f"/v1/sessions/{conversation_id}", timeout=10.0)
        if resp.status_code == 200:
            lead_host = _optional_string(resp.json().get("host_id"))
    except (httpx.HTTPError, RuntimeError):
        lead_host = None
    return lead_host != child_host


async def _host_readiness(
    host_id: str,
    *,
    server_client: httpx.AsyncClient,
    harness: str | None = None,
) -> tuple[str | None, str | None]:
    """
    Read a target host's current readiness and display name.

    The snapshot's ``unavailable`` reason covers create-time facts; this reads
    the host's current status through the server so a host that went offline
    (or lost the harness) is refused at dispatch. A readiness map that says
    nothing about the member harness does not block, mirroring the snapshot
    writer's rule.

    :param host_id: The target host id.
    :param server_client: HTTP client pointed at the Omnigent server.
    :param harness: A harness to check for readiness, or ``None`` to skip it.
    :returns: ``(reason, name)`` — a human reason when the host cannot run
        work, else ``None``; ``name`` is the host's display name when known.
    """
    try:
        resp = await server_client.get(f"/v1/hosts/{host_id}", timeout=30.0)
    except httpx.HTTPError as exc:
        return f"host lookup failed: {type(exc).__name__}: {exc}", None
    if resp.status_code == 404:
        return "the host is not registered", None
    if resp.status_code in (401, 403):
        return "the host is not accessible to this session's owner", None
    if resp.status_code != 200:
        return f"host lookup returned {resp.status_code}", None
    body = resp.json()
    raw_name = body.get("name")
    name = raw_name if isinstance(raw_name, str) and raw_name else None
    if body.get("status") != "online":
        return "the host is offline", name
    readiness = body.get("configured_harnesses")
    if harness and isinstance(readiness, dict):
        reported = readiness.get(harness)
        if reported is not None and reported is not True:
            reason = reported if isinstance(reported, str) and reported else "not configured"
            return f"harness {harness!r} is not ready there ({reason})", name
    return None, name


async def _member_workspace_on_host(
    server_client: httpx.AsyncClient,
    conversation_id: str,
    host_id: str,
) -> tuple[str | None, str | None]:
    """
    Resolve the lead session's branch worktree on the member's host.

    Calls the server's member-worktree route, which maps the lead's project
    repository to *host_id* and matches the lead's recorded branch against the
    host's worktrees.

    :param server_client: HTTP client pointed at the Omnigent server.
    :param conversation_id: The lead session id.
    :param host_id: The member's target host id.
    :returns: ``(workspace, error)`` — the worktree path, or a reason string
        naming the missing fact.
    """
    try:
        resp = await server_client.get(
            f"/v1/sessions/{conversation_id}/member-worktree",
            params={"host_id": host_id},
            timeout=30.0,
        )
    except httpx.HTTPError as exc:
        return None, f"worktree lookup failed: {type(exc).__name__}: {exc}"
    if resp.status_code != 200:
        detail = _omnigent_error_message(resp) or f"worktree lookup returned {resp.status_code}"
        return None, detail
    workspace = _optional_string(resp.json().get("workspace"))
    if not workspace:
        return None, "worktree lookup returned no workspace"
    return workspace, None


async def _execute_subagent_tool(
    args: _JsonObject,
    *,
    server_client: httpx.AsyncClient | None = None,
    conversation_id: str | None = None,
    agent_spec: AgentSpec | None = None,
    publish_event: Callable[[str, _JsonObject], None] | None = None,
    session_inbox: asyncio.Queue[_JsonObject] | None = None,
    call_id: str | None = None,
) -> str:
    try:
        plan_step = _plan_step_from_args(args)
    except ValueError as exc:
        return f"Error: sys_session_send invalid 'plan_step': {exc}"
    await_reply = args.get("await_reply", True)
    if not isinstance(await_reply, bool):
        return "Error: sys_session_send invalid 'await_reply': await_reply must be a boolean"
    output = await _execute_subagent_tool_impl(
        args,
        server_client=server_client,
        conversation_id=conversation_id,
        agent_spec=agent_spec,
        publish_event=publish_event,
        session_inbox=session_inbox,
    )
    return await _attach_plan_step_dispatch(
        output,
        plan_step=plan_step,
        server_client=server_client,
        conversation_id=conversation_id,
        publish_event=publish_event,
        call_id=call_id,
        await_reply=await_reply,
    )


async def _execute_subagent_tool_impl(
    args: _JsonObject,
    *,
    server_client: httpx.AsyncClient | None = None,
    conversation_id: str | None = None,
    agent_spec: AgentSpec | None = None,
    publish_event: Callable[[str, _JsonObject], None] | None = None,
    session_inbox: asyncio.Queue[_JsonObject] | None = None,
) -> str:
    """
    Dispatch a sub-agent tool call (``sys_session_send``).

    Creates or reuses a child session on the server, registers a
    runner-local launch entry, posts the child message, and returns a
    launching handle immediately. The child work becomes ``running`` only
    after the child runtime emits a real busy status. When it completes,
    runner turn-end bookkeeping pushes a completion payload into the
    parent's ``sys_read_inbox`` queue.

    :param args: Parsed arguments from the LLM. Expected keys:
        ``agent`` (sub-agent name, e.g. ``"researcher"``),
        ``args`` (user message text, or an object with ``input`` plus
        optional ``purpose`` / ``model`` dispatch metadata),
        ``title`` (instance label).
    :param server_client: httpx client pointed at the Omnigent server.
    :param conversation_id: Parent session/conversation ID,
        e.g. ``"conv_abc123"``.
    :param agent_spec: Parent agent's :class:`AgentSpec`. Used
        to resolve sub-agent name to ``agent_id``.
    :param publish_event: Optional callback for publishing child-session
        discovery events to the parent stream.
    :param session_inbox: Parent session's inbox queue for async
        completion delivery.
    :returns: JSON child-session handle, or an error string.
    """
    # Lazy import to avoid circular dependency at module load.
    from omnigent.runner import app as _runner_app
    from omnigent.runner import subagent_work as _subagent_work

    message = _subagent_message_from_args(args)
    if message is None or not message.strip():
        return "Error: sys_session_send requires non-empty args string or args.input string"
    if server_client is None:
        return "Error: sys_session_send requires server_client"
    if conversation_id is None:
        return "Error: sys_session_send requires conversation_id"
    if session_inbox is not None:
        _subagent_work._session_inboxes_ref.setdefault(conversation_id, session_inbox)
    elif conversation_id not in _subagent_work._session_inboxes_ref:
        return "Error: sys_session_send requires parent session inbox"

    try:
        model = _subagent_model_from_args(args)
    except ValueError as exc:
        return f"Error: sys_session_send invalid 'model': {exc}"

    try:
        reasoning_effort = _subagent_reasoning_effort_from_args(args)
    except ValueError as exc:
        return f"Error: sys_session_send invalid 'reasoning_effort': {exc}"

    try:
        file_ids = _subagent_file_ids_from_args(args)
    except ValueError as exc:
        return f"Error: sys_session_send invalid 'file_ids': {exc}"

    try:
        harness_override = _subagent_harness_override_from_args(args)
    except ValueError as exc:
        return f"Error: sys_session_send invalid 'harness': {exc}"

    try:
        cost_budget = _subagent_cost_budget_from_args(args)
    except (ValueError, TypeError) as exc:
        return f"Error: sys_session_send invalid 'cost_budget': {exc}"

    try:
        peer_opts = _peer_send_opts_from_args(args)
    except ValueError as exc:
        return f"Error: sys_session_send invalid peer option: {exc}"

    try:
        delivery = _delivery_mode_from_args(args)
    except ValueError as exc:
        return f"Error: sys_session_send invalid 'delivery': {exc}"

    # By-session-id mode: post to an existing direct child instead of
    # spawning/continuing a named (agent, title) sub-agent.
    target_session_id = args.get("session_id")
    if isinstance(target_session_id, str) and target_session_id:
        # Fail loud on a double-addressed send. The two modes can point at
        # different children, so silently letting session_id win would
        # misroute the message with no signal to the caller.
        if args.get("agent") or args.get("title"):
            return (
                "Error: sys_session_send received both 'session_id' and "
                "'agent'/'title' — supply exactly one addressing mode"
            )
        if model is not None:
            return (
                "Error: sys_session_send 'model' applies only when a "
                "sub-agent session is first created; it cannot change an "
                "existing session. Re-send without 'model' to continue "
                f"session {target_session_id!r}."
            )
        if file_ids:
            return (
                "Error: sys_session_send 'file_ids' is supported only when "
                "addressing a sub-agent by 'agent'/'title'; it cannot be "
                f"forwarded to an existing session by id ({target_session_id!r})."
            )
        if harness_override is not None:
            return (
                "Error: sys_session_send 'harness' applies only when a "
                "sub-agent session is first created; it cannot change an "
                "existing session. Re-send without 'harness' to continue "
                f"session {target_session_id!r}."
            )
        if reasoning_effort is not None:
            return (
                "Error: sys_session_send 'reasoning_effort' applies only when a "
                "sub-agent session is first created; it cannot change an existing "
                f"session {target_session_id!r}."
            )
        if cost_budget is not None:
            return (
                "Error: sys_session_send 'cost_budget' applies only when a "
                "sub-agent session is first created; it cannot change an "
                "existing session. Re-send without 'cost_budget' to continue "
                f"session {target_session_id!r}."
            )
        dispatch_created_by = await _session_turn_actor(
            server_client=server_client,
            conversation_id=conversation_id,
        )
        return await _send_to_existing_session(
            target_session_id,
            message,
            server_client=server_client,
            conversation_id=conversation_id,
            publish_event=publish_event,
            created_by=dispatch_created_by,
            peer_messaging_enabled=_peer_messaging_enabled_for(conversation_id),
            correlation_id=peer_opts.correlation_id,
            in_reply_to=peer_opts.in_reply_to,
            wait_seconds=peer_opts.wait_seconds,
            wait_for_reply_seconds=peer_opts.wait_for_reply_seconds,
            delivery=delivery,
        )

    # Named mode: (agent, title) spawn-or-continue.
    sub_agent_name = args.get("agent")
    llm_title_hint = args.get("title")
    if not isinstance(sub_agent_name, str) or not sub_agent_name:
        return "Error: sys_session_send requires 'agent' (or 'session_id')"
    if peer_opts.present:
        return (
            "Error: sys_session_send 'correlation_id'/'wait_seconds'/"
            "'wait_for_reply_seconds' apply only to peer sends by 'session_id'; "
            "named (agent, title) sends do not accept them."
        )
    if llm_title_hint is not None and not isinstance(llm_title_hint, str):
        llm_title_hint = None

    # When the LLM provides a title that matches an existing child's
    # session_name (e.g. the structured name from a prior handle), use
    # it for spawn-or-continue. Otherwise auto-generate a structured
    # name below.
    session_name: str | None = llm_title_hint if llm_title_hint else None

    # Verify the sub-agent exists in the parent spec.
    if not _has_subagent(sub_agent_name, agent_spec):
        return f"Error: sub-agent {sub_agent_name!r} not found in agent spec"

    # Only a member snapshot written for a session launched from a saved library agent locks;
    # other sessions keep per-dispatch choice and parent-model inheritance.
    member_entry: _JsonObject | None = None
    session_labels = await _runner_app._fetch_current_session_labels(
        server_client, conversation_id
    )
    entry = member_entries_from_labels(session_labels).get(str(sub_agent_name))
    if entry is not None and member_lock_applies(entry):
        member_entry = entry
    if member_entry is not None:
        lock_error = _member_dispatch_lock_error(
            str(sub_agent_name),
            member_entry,
            model=model,
            reasoning_effort=reasoning_effort,
            harness_override=harness_override,
        )
        if lock_error is not None:
            return lock_error

    dispatch_created_by = await _session_turn_actor(
        server_client=server_client,
        conversation_id=conversation_id,
    )

    # Use the PARENT's agent_id — inline sub-agents are part of
    # the same bundle, not separately registered. The runner
    # resolves the sub-agent spec from the parent's sub_agents
    # list when it starts the child turn.
    # Try runner-local cache first, then fall back to server query.
    parent_agent_id = _runner_app.get_session_agent_id(conversation_id)
    if parent_agent_id is None:
        try:
            sess_resp = await _get_session_metadata(server_client, conversation_id, timeout=10.0)
            if sess_resp.status_code == 200:
                parent_agent_id = sess_resp.json().get("agent_id")
        except (httpx.HTTPError, RuntimeError):
            pass
    if parent_agent_id is None:
        return "Error: cannot resolve parent agent_id for sub-agent dispatch"

    # If the LLM provided a title, try to find an existing child.
    existing: _JsonObject | str | None = None
    if session_name:
        existing = await _find_existing_child_session(
            server_client=server_client,
            conversation_id=conversation_id,
            agent=str(sub_agent_name),
            title=session_name,
        )
        if isinstance(existing, str):
            return existing
    assert not isinstance(existing, str)
    created_child = False
    remote_child_bound = False
    child_wrapper_label: str | None = None
    work_id = _subagent_work.new_subagent_work_id()
    # F2b: a snapshot member saved on another host runs THERE, whether this
    # dispatch creates its child or continues an idle one. The target host
    # re-checks readiness at create (the snapshot's ``unavailable`` covers
    # create-time facts) and supplies the worktree; the child's status edges
    # stay on its own host's runner, so this runner needs the fact to mark
    # the work started.
    remote_host = await _member_remote_host(
        member_entry,
        server_client=server_client,
        conversation_id=conversation_id,
    )
    remote_child = remote_host is not None
    remote_workspace: str | None = None
    member_host_name: str | None = None
    if existing is not None:
        child_session_id = existing.get("id")
        if not isinstance(child_session_id, str) or not child_session_id:
            return "Error: existing child session is missing id"
        if model is not None:
            # A native child bakes --model in at terminal launch, so a
            # mid-conversation override would be silently ignored there.
            return (
                f"Error: sys_session_send 'model' applies only when a "
                f"sub-agent session is first created; {sub_agent_name!r} "
                f"title {session_name!r} already exists as "
                f"{child_session_id}. Re-send without 'model' to continue "
                "it, or sys_session_close it first to spawn a fresh "
                "session on the requested model."
            )
        if file_ids:
            return (
                f"Error: sys_session_send 'file_ids' applies only when a "
                f"sub-agent session is first created; {sub_agent_name!r} "
                f"title {session_name!r} already exists as "
                f"{child_session_id}. Re-send without 'file_ids' to "
                "continue it, or sys_session_close it first to spawn a "
                "fresh session with the requested files."
            )
        if reasoning_effort is not None:
            return (
                f"Error: sys_session_send 'reasoning_effort' applies only when a "
                f"sub-agent session is first created; {sub_agent_name!r} title "
                f"{session_name!r} already exists as {child_session_id}. Re-send "
                "without 'reasoning_effort' to continue it, or "
                "sys_session_close it first to spawn a fresh session."
            )
        if cost_budget is not None:
            return (
                f"Error: sys_session_send 'cost_budget' applies only when a "
                f"sub-agent session is first created; {sub_agent_name!r} "
                f"title {session_name!r} already exists as "
                f"{child_session_id}. Re-send without 'cost_budget' to "
                "continue it, or sys_session_close it first to spawn a "
                "fresh session with the requested budget."
            )
        child_wrapper_label = _session_wrapper_label(existing)
        assert session_name is not None
        named_placement = _placement_label(
            member_host_name, _optional_string(existing.get("workspace"))
        )
        reservation = await _reserve_continued_child_dispatch(
            server_client,
            parent_session_id=conversation_id,
            child_session_id=child_session_id,
            server_snapshot=existing,
            delivery=delivery,
            starting_message=(
                f"Error: sub-agent {sub_agent_name!r} title {session_name!r} "
                "is still starting its turn; retry the send in a moment, or use "
                "a distinct task-based title for independent parallel work."
            ),
            agent=str(sub_agent_name),
            title=str(session_name),
            child_display_title=f"{sub_agent_name}:{session_name}",
            wrapper_label=child_wrapper_label,
            created_by=dispatch_created_by,
            remote=remote_child,
            host_id=remote_host,
            placement_label=named_placement,
        )
        if reservation.response is not None:
            return reservation.response
        if reservation.use_in_flight:
            return await _send_to_in_flight_child(
                child_session_id,
                message,
                server_client=server_client,
                conversation_id=conversation_id,
                agent=str(sub_agent_name),
                title=str(session_name),
                child_display_title=f"{sub_agent_name}:{session_name}",
                wrapper_label=child_wrapper_label,
                created_by=dispatch_created_by,
                remote=remote_child,
                host_id=remote_host,
                placement_label=named_placement,
                delivery=delivery,
            )
        assert reservation.work_id is not None
        work_id = reservation.work_id
    else:
        if delivery == "steer":
            return _steer_refused_json(
                "no_active_turn",
                f"Cannot steer sub-agent {sub_agent_name!r} title "
                f"{session_name or '(new)'!r}: no active session or running turn exists.",
            )
        _auto_ordinal = False
        if not session_name:
            # No title hint — auto-generate a structured session name
            # (e.g. "researcher-1"). Recover ordinals from existing
            # children on first spawn after runner restart to avoid
            # duplicates.
            _all_children = await _list_child_sessions(
                server_client=server_client,
                conversation_id=conversation_id,
                tool=str(sub_agent_name),
            )
            if isinstance(_all_children, str):
                return (
                    f"Error: cannot allocate sub-agent name for "
                    f"{sub_agent_name!r}: failed to list existing "
                    f"children — {_all_children}"
                )
            _subagent_work.recover_subagent_ordinals(
                conversation_id,
                str(sub_agent_name),
                _all_children,
            )
            ordinal = _subagent_work.next_subagent_ordinal(
                conversation_id,
                str(sub_agent_name),
            )
            session_name = f"{sub_agent_name}-{ordinal}"
            _auto_ordinal = True
        child_harness = _subagent_harness(str(sub_agent_name), agent_spec)
        remote_workspace = None
        if remote_host is not None:
            member_harness = _member_harness_name(
                member_entry.get("harness") if member_entry is not None else None
            )
            host_reason, member_host_name = await _host_readiness(
                remote_host,
                server_client=server_client,
                harness=member_harness or child_harness,
            )
            if host_reason is not None:
                return _member_dispatch_unavailable_error(
                    str(sub_agent_name), remote_host, host_reason
                )
            remote_workspace, workspace_error = await _member_workspace_on_host(
                server_client, conversation_id, remote_host
            )
            if workspace_error is not None:
                return _member_dispatch_unavailable_error(
                    str(sub_agent_name), remote_host, workspace_error
                )
        # Apply an allowlisted per-dispatch harness override. The sub-agent
        # spec must explicitly opt in via executor.config.allowed_harnesses,
        # and the requested harness must canonicalize into OMNIGENT_HARNESSES.
        # NOTE: the server create route (``_validated_harness_override`` in
        # server/routes/sessions.py) independently re-validates a session-create
        # override against the GLOBAL ``OMNIGENT_HARNESSES`` (plus the omnigent
        # executor-type rule), but it does NOT re-check the per-spec
        # ``allowed_harnesses`` allowlist. So this orchestrator-dispatch check is
        # the sole enforcement of that per-spec allowlist; a direct
        # ``POST /v1/sessions`` harness_override is bounded only by the global
        # allowlist.
        harness_override_canonical: str | None = None
        # A snapshot member's explicit harness that equals its frozen entry is a
        # no-op — the lock above already rejected a differing one — so treat the
        # argument as absent and skip the override allowlist, which a frozen
        # member never needs to opt into.
        locked_harness = (
            _member_harness_name(member_entry.get("harness")) if member_entry is not None else None
        )
        snapshot_harness_matches = (
            harness_override is not None
            and _member_harness_name(harness_override) == locked_harness
        )
        if harness_override is not None and not snapshot_harness_matches:
            from omnigent.spec._omnigent_compat import OMNIGENT_HARNESSES

            canonical = canonicalize_harness(harness_override) or harness_override
            allowed = _subagent_allowed_harnesses(str(sub_agent_name), agent_spec)
            if not allowed:
                return (
                    f"Error: sys_session_send 'harness' override is not "
                    f"permitted for sub-agent {sub_agent_name!r}: its spec "
                    "declares no executor.config.allowed_harnesses allowlist."
                )
            if canonical not in allowed:
                return (
                    f"Error: sys_session_send 'harness' {harness_override!r} is "
                    f"not allowlisted for sub-agent {sub_agent_name!r}: allowed "
                    f"harnesses are {sorted(allowed)}."
                )
            if canonical not in OMNIGENT_HARNESSES:
                return (
                    f"Error: sys_session_send 'harness' {harness_override!r} is "
                    f"not a known harness; must be one of {sorted(OMNIGENT_HARNESSES)}."
                )
            harness_override_canonical = canonical
            child_harness = canonical
        # Fail loud at dispatch when the child's harness needs a CLI binary
        # that isn't on PATH. Otherwise a missing CLI surfaces only as a lazy
        # first-turn failure (e.g. the pi harness raises ImportError, which the
        # parent sees as a generic "turn failed" inbox item that hides the
        # cause), and the orchestrator may re-dispatch into the same wall. The
        # which-probe here reads the same PATH the harness boot uses, so the
        # verdict can't disagree with the real launch. A remote member's
        # harness runs on its own host — the target-host readiness check above
        # is the only probe that can judge it.
        from omnigent.onboarding.harness_install import missing_harness_cli

        if child_harness is not None and remote_host is None:
            missing_cli = missing_harness_cli(child_harness)
            if missing_cli is not None:
                # Non-npm CLIs (e.g. cursor-agent) carry an ``install_hint``
                # instead of a ``package``; using the hint avoids an
                # ``npm install -g None`` instruction.
                install = (
                    f"npm install -g {missing_cli.package}"
                    if missing_cli.package
                    else (missing_cli.install_hint or "see the harness's install docs")
                )
                return (
                    f"Error: sub-agent {sub_agent_name!r} can't start on this "
                    f"machine: harness {child_harness!r} needs the "
                    f"{missing_cli.binary!r} CLI on PATH and on a supported "
                    f"version, but it is missing or outdated. "
                    f"Install/upgrade it with: {install} "
                    f"(or don't dispatch to {sub_agent_name!r} here)."
                )
        # Create child session on the server (no initial items —
        # those go via a separate POST so the server forwards them
        # to the runner and triggers a turn).
        create_body: _JsonObject = {
            "agent_id": parent_agent_id,
            "parent_session_id": conversation_id,
            "title": f"{sub_agent_name}:{session_name}",
            "sub_agent_name": sub_agent_name,
            "labels": {_subagent_work.SUBAGENT_DISPATCH_ID_LABEL_KEY: work_id},
        }
        if harness_override_canonical is not None:
            create_body["harness_override"] = harness_override_canonical
        if remote_host is not None:
            # The child is created on the member's host in the resolved
            # worktree; with no inherited runner, the server's JSON-create host
            # launch starts a runner there (F2b).
            create_body["host_id"] = remote_host
            create_body["workspace"] = remote_workspace
        # A dispatch with no member snapshot (built-in joint agents) takes an
        # unset model / effort from the calling-defaults chain for the
        # session's project / host before parent-model inheritance and the
        # sub-agent spec fallbacks. A pinned spec value keeps its field out of
        # the chain; the one session read serves the chain and inheritance.
        chain_model: str | None = None
        chain_effort: str | None = None
        session_snapshot: _JsonObject | None = None
        if member_entry is None:
            sub_executor = getattr(
                _find_subagent_spec(str(sub_agent_name), agent_spec), "executor", None
            )
            pinned_model = getattr(sub_executor, "model", None)
            pinned_effort = getattr(sub_executor, "reasoning_effort", None)
            want_model = model is None and not (isinstance(pinned_model, str) and pinned_model)
            want_effort = reasoning_effort is None and not (
                isinstance(pinned_effort, str) and pinned_effort
            )
            if want_model or want_effort:
                session_snapshot = await _session_snapshot(server_client, conversation_id)
                chain_model, chain_effort = await _fetch_dispatch_calling(
                    server_client=server_client,
                    snapshot=session_snapshot,
                    agent=str(sub_agent_name),
                    harness=child_harness,
                    want_model=want_model,
                    want_effort=want_effort,
                )
        if model is not None:
            # Reject up front when the child harness would silently
            # ignore the persisted override — no silent drops.
            if not harness_supports_model_override(child_harness):
                return (
                    f"Error: sys_session_send 'model' is not supported for "
                    f"sub-agent {sub_agent_name!r}: harness "
                    f"{child_harness or 'unknown'!r} has no model-override "
                    "plumbing. Omit 'model' to use the harness default."
                )
            if remote_host is None:
                mismatch = (
                    _dispatch_model_mismatch(child_harness, model) if child_harness else None
                )
                if mismatch is not None:
                    return (
                        f"Error: sys_session_send 'model' rejected for sub-agent "
                        f"{sub_agent_name!r}: {mismatch}"
                    )
            # Family guard first (on the requested id, so the error
            # quotes what the caller sent), then mechanical
            # canonical<->gateway-local normalization. The normalized
            # id is what the server persists as model_override. A remote
            # member's frozen model is already the target host's spelling
            # (the lock above only ever passes the snapshot value), so it
            # is used as is.
            create_body["model_override"] = (
                model
                if remote_host is not None
                else _normalize_subagent_model(
                    model,
                    sub_agent_name=str(sub_agent_name),
                    agent_spec=agent_spec,
                    harness=child_harness,
                )
            )
        else:
            # No explicit per-dispatch model. A snapshot member runs the
            # session's frozen model — parent inheritance never applies to it;
            # otherwise the calling-defaults chain, then the parent session's
            # selection, so the user's chosen defaults govern the whole session
            # tree. Best-effort — skipped when the sub-agent spec pins its own
            # model, the harness has no override plumbing, or the parent model's
            # family cannot run on the child harness.
            snapshot_model = (
                member_entry.get("model")
                if member_entry is not None
                and isinstance(member_entry.get("model"), str)
                and member_entry.get("model")
                else None
            )
            if snapshot_model is not None:
                if harness_supports_model_override(child_harness):
                    # A remote member's frozen model is the target host's
                    # spelling; only a same-host member is normalized here.
                    create_body["model_override"] = (
                        snapshot_model
                        if remote_host is not None
                        else _normalize_subagent_model(
                            snapshot_model,
                            sub_agent_name=str(sub_agent_name),
                            agent_spec=agent_spec,
                            harness=child_harness,
                        )
                    )
            elif member_entry is None:
                if chain_model is not None:
                    if harness_supports_model_override(child_harness):
                        create_body["model_override"] = _normalize_subagent_model(
                            chain_model,
                            sub_agent_name=str(sub_agent_name),
                            agent_spec=agent_spec,
                            harness=child_harness,
                        )
                else:
                    inherited = await _inherited_parent_model(
                        server_client=server_client,
                        conversation_id=conversation_id,
                        sub_agent_name=str(sub_agent_name),
                        agent_spec=agent_spec,
                        child_harness=child_harness,
                        snapshot=session_snapshot,
                    )
                    if inherited is not None:
                        create_body["model_override"] = _normalize_subagent_model(
                            inherited,
                            sub_agent_name=str(sub_agent_name),
                            agent_spec=agent_spec,
                            harness=child_harness,
                        )
        # A dispatch that names no effort takes the calling-defaults chain for
        # a session without a member snapshot, else the sub-agent spec's
        # ``executor.reasoning_effort``, so a worker's default is declared once
        # in its config instead of depending on the orchestrator remembering to
        # pass it on every dispatch. A snapshot member's effort is the
        # session's frozen value instead.
        effective_effort = reasoning_effort
        effort_source = "sys_session_send"
        if effective_effort is None and member_entry is not None:
            snapshot_effort = member_entry.get("effort")
            if isinstance(snapshot_effort, str) and snapshot_effort:
                effective_effort = snapshot_effort
                effort_source = f"member {sub_agent_name!r} snapshot"
        if effective_effort is None and chain_effort is not None:
            effective_effort = chain_effort
            effort_source = "calling defaults"
        if effective_effort is None:
            sub_spec = _find_subagent_spec(sub_agent_name, agent_spec)
            # ``getattr``: sub-specs also arrive as structural stubs that
            # carry only the fields a caller needed.
            spec_effort = getattr(getattr(sub_spec, "executor", None), "reasoning_effort", None)
            if isinstance(spec_effort, str) and spec_effort:
                effective_effort = spec_effort
                effort_source = f"sub-agent {sub_agent_name!r} spec"
        if effective_effort is not None:
            try:
                create_body["reasoning_effort"] = validate_effort_for_harness(
                    effective_effort,
                    child_harness,
                    allow_codex_persistent=(
                        reasoning_effort is not None and effective_effort == reasoning_effort
                    ),
                )
            except ValueError as exc:
                return f"Error: invalid 'reasoning_effort' from {effort_source}: {exc}"

        # Best-effort retry for auto-ordinal name collisions: a 409 means
        # another runner (or a restart race) already created a child with
        # this ordinal. Bump and retry. Not watertight — the server's
        # (parent, title) check is SELECT-then-INSERT with no DB unique
        # constraint, so truly concurrent creates can still race past it.
        _max_ordinal_retries = 5 if _auto_ordinal else 0
        _create_timeout_exc: httpx.ReadTimeout | None = None
        resp: httpx.Response | None = None
        try:
            for _ordinal_attempt in range(_max_ordinal_retries + 1):
                resp = await server_client.post(
                    "/v1/sessions",
                    json=create_body,
                    timeout=30.0,
                )
                if (
                    resp.status_code == 409
                    and _auto_ordinal
                    and _ordinal_attempt < _max_ordinal_retries
                ):
                    ordinal = _subagent_work.next_subagent_ordinal(
                        conversation_id,
                        str(sub_agent_name),
                    )
                    session_name = f"{sub_agent_name}-{ordinal}"
                    create_body["title"] = f"{sub_agent_name}:{session_name}"
                    continue
                break
        except httpx.ReadTimeout as _exc:
            _create_timeout_exc = _exc
        if _create_timeout_exc is not None:
            # The read deadline elapsed after the server may have committed the
            # child session — child_session_id is unknown to us, but the
            # (parent, agent, title) triple is. Reconcile: look up the created
            # child by its expected title so we can reap its process cluster.
            # Guard the entire reconcile path against further transport errors
            # (the server may still be wedged) so any failure still returns
            # the descriptive string instead of propagating.
            _reap_warning: str = ""
            try:
                _leaked = await _find_existing_child_session(
                    server_client=server_client,
                    conversation_id=conversation_id,
                    agent=str(sub_agent_name),
                    title=str(session_name),
                )
                if isinstance(_leaked, dict):
                    _leaked_id = _leaked.get("id") or _leaked.get("session_id")
                    if isinstance(_leaked_id, str) and _leaked_id:
                        _reap_warning = (
                            await _teardown_failed_child(
                                server_client,
                                _leaked_id,
                                created_child=True,
                            )
                            or ""
                        )
            except Exception:  # noqa: BLE001 — reconcile is best-effort; any transport error still returns the descriptive string
                pass
            _suffix = f" {_reap_warning}" if _reap_warning else ""
            return (
                f"Error: timed out waiting for child session create response "
                f"({sub_agent_name!r} / {session_name!r}); the server may have "
                f"committed the session — reaping any orphaned cluster.{_suffix} "
                "Retry the same send to continue in a fresh child."
            )
        if resp is None or resp.status_code >= 400:
            status = resp.status_code if resp is not None else 0
            detail = _omnigent_error_message(resp) if resp is not None else None
            text = detail or (resp.text[:200] if resp is not None else "(no response)")
            return f"Error: failed to create child session: {status} {text}"
        child_data = _string_object_dict(resp.json())
        if child_data is None:
            return "Error: server returned malformed child session data"
        child_session_id = child_data.get("session_id") or child_data.get("id")
        if not isinstance(child_session_id, str) or not child_session_id:
            return "Error: server did not return child session_id"
        remember_session_host(child_session_id, _optional_string(child_data.get("host_id")))
        child_wrapper_label = _session_wrapper_label(child_data)
        created_child = True
        # The create bound a runner on the member's host: the closest local
        # proof of a live remote launch (its first ``running`` edge stays on
        # that host). Without it the launch reaper would fail a remote child
        # that is already working.
        remote_child_bound = remote_host is not None and bool(child_data.get("runner_id"))

        # Attach a subagent_cost_budget policy to the child when requested.
        # Non-fatal: the child session is still usable without the budget.
        if cost_budget is not None:
            policy_body = {
                "name": "__subagent_cost_budget",
                "type": "python",
                "handler": "omnigent.policies.builtins.cost.subagent_cost_budget",
                "factory_params": cost_budget,  # Dict with max_cost_usd and/or ask_thresholds_usd
                "enabled": True,
            }
            try:
                pol_resp = await server_client.post(
                    f"{_session_url(child_session_id)}/policies",
                    json=policy_body,
                    timeout=10.0,
                )
                if pol_resp.status_code >= 400:
                    _logger.warning(
                        "failed to set subagent_cost_budget policy on child %s: %s %s",
                        child_session_id,
                        pol_resp.status_code,
                        pol_resp.text[:200],
                    )
            except httpx.HTTPError:
                _logger.warning(
                    "failed to set subagent_cost_budget policy on child %s",
                    child_session_id,
                    exc_info=True,
                )

    # Publish session.created on the parent's SSE stream so the
    # REPL debug panel and any client subscribers discover the
    # child session. SSE-only (transient); durability comes from
    # the conversation_store row written by the server above.
    if not parent_agent_id:
        return f"Error: missing parent agent_id for child session {child_session_id}"
    from omnigent.server.schemas import SessionCreatedEvent

    if created_child:
        _evt = SessionCreatedEvent(
            type="session.created",
            conversation_id=conversation_id,
            child_session_id=child_session_id,
            agent_id=parent_agent_id,
            parent_session_id=conversation_id,
        )
        # Route through the runner's per-session queue, NOT session_stream
        # directly: in the out-of-process (--server) runner, session_stream
        # has no subscribers (they live in the Omnigent server), so a direct
        # publish here is silently dropped. ``publish_event`` enqueues onto
        # the parent's queue, which the Omnigent server's relay republishes onto
        # session_stream — the same channel terminals use. Falls back
        # to a direct publish only for in-process callers without a queue.
        if publish_event is not None:
            publish_event(conversation_id, _evt.model_dump())
        else:
            from omnigent.runtime import session_stream

            session_stream.publish(conversation_id, _evt.model_dump())

    assert session_name is not None
    # Register the child→parent mapping so the runner can fan out the
    # child's status/preview deltas onto the PARENT's stream (the child's
    # own relay isn't running when only the parent is being viewed). The
    # title/tool/session_name are known here (we set the title above), so
    # even a cold status update carries a display name. Cleaned up when
    # the child session ends.
    if created_child:
        _subagent_work.register_child_session(
            child_session_id,
            parent_session_id=conversation_id,
            title=f"{sub_agent_name}:{session_name}",
            tool=sub_agent_name,
            session_name=session_name,
        )
        _subagent_work.register_subagent_work(
            parent_session_id=conversation_id,
            child_session_id=child_session_id,
            agent=str(sub_agent_name),
            title=session_name,
            wrapper_label=child_wrapper_label,
            created_by=dispatch_created_by,
            work_id=work_id,
            remote=remote_child,
            host_id=remote_host,
            placement_label=_placement_label(member_host_name, remote_workspace),
            registered_by="sys_session_send",
            prior_result_key=None,
        )
    if remote_child_bound:
        # A new remote child's ``running`` edge is emitted on its own host's
        # runner and never reaches this launch entry: the create host binding
        # is the start proof this runner has, so the 180 s launch reaper must
        # not fail a child that is already working.
        _subagent_work.mark_subagent_work_started(child_session_id)
    # Meet the member obligation here, at registration — before the awaited
    # file copy / first-message POST — so a child whose terminal status lands
    # during that window still finds its record; the teardown paths below turn
    # it back into a failure.
    if conversation_id is not None:
        _runner_app.mark_member_obligation_met(
            conversation_id, str(sub_agent_name), child_session_id
        )
    _publish_child_launching_update(
        parent_session_id=conversation_id,
        child_session_id=child_session_id,
        title=f"{sub_agent_name}:{session_name}",
        tool=str(sub_agent_name),
        session_name=session_name,
        publish_event=publish_event,
    )

    # Copy any forwarded parent files into the child and build the
    # first-turn content (input_text plus a file block per copied id).
    # On copy failure we surface the error to the parent and post no
    # event — but first undo the registrations made above so a failed
    # spawn doesn't leak a phantom child.
    copy_result = await _build_subagent_message_content(
        message,
        file_ids,
        child_session_id=child_session_id,
        parent_session_id=conversation_id,
        server_client=server_client,
    )
    if copy_result.error is not None:
        teardown_warning = await _teardown_failed_child(
            server_client,
            child_session_id,
            created_child=created_child,
            expected_work_id=work_id,
        )
        _note_member_dispatch_failure(
            conversation_id,
            sub_agent_name,
            copy_result.error,
            force=True,
            child_session_id=child_session_id,
        )
        if teardown_warning is not None:
            return f"{copy_result.error}\n{teardown_warning}"
        return copy_result.error
    message_content = copy_result.content
    assert message_content is not None

    # Send the user message as a separate event so the server's
    # post_event forwards it to the runner and starts the child
    # turn.
    _subagent_work.set_subagent_post_in_flight(child_session_id, work_id, True)
    try:
        msg_resp = await _post_child_message_event(
            server_client,
            child_session_id,
            content=message_content,
            created_by=dispatch_created_by,
            delivery_mode=delivery,
        )
    except _ChildMessageDeliveryUnknown as exc:
        return exc.handle()
    except httpx.HTTPError as exc:
        _subagent_work.set_subagent_post_in_flight(child_session_id, work_id, False)
        teardown_warning = await _teardown_failed_child(
            server_client,
            child_session_id,
            created_child=created_child,
            expected_work_id=work_id,
        )
        error = f"Error: failed to send message to child: {type(exc).__name__}: {exc}"
        _note_member_dispatch_failure(
            conversation_id, sub_agent_name, error, force=True, child_session_id=child_session_id
        )
        if teardown_warning is not None:
            return f"{error}\n{teardown_warning}"
        return error
    finally:
        _subagent_work.set_subagent_post_in_flight(child_session_id, work_id, False)
    if not _message_post_accepted(msg_resp):
        teardown_warning = await _teardown_failed_child(
            server_client,
            child_session_id,
            created_child=created_child,
            expected_work_id=work_id,
        )
        error = (
            f"Error: failed to send message to child: {_undelivered_child_message_error(msg_resp)}"
        )
        _note_member_dispatch_failure(
            conversation_id, sub_agent_name, error, force=True, child_session_id=child_session_id
        )
        if teardown_warning is not None:
            return f"{error}\n{teardown_warning}"
        return error

    if existing is not None and remote_child:
        # A continued remote child's next turn runs on its own host; the start
        # proof this runner has is the accepted message POST, so marking the
        # work started before it would treat an unsent dispatch as running.
        _subagent_work.mark_subagent_work_started(child_session_id)

    # Return the structured handle mirrored from ``spawn.py``. The debug panel
    # parses this to discover child sessions in the sidebar.
    fresh_handle: _JsonObject = {
        "task_id": child_session_id,
        "handle_id": child_session_id,
        "conversation_id": child_session_id,
        "kind": "sub_agent",
        "agent": sub_agent_name,
        "title": session_name,
        "status": "launching",
        "message": _subagent_launching_message(sub_agent_name, session_name, child_session_id),
    }
    _apply_child_launch_delivery_outcome(
        fresh_handle,
        msg_resp,
        agent=str(sub_agent_name),
        title=session_name,
        task_id=child_session_id,
        delivery=delivery,
    )
    return json.dumps(fresh_handle)


async def _send_peer_message(
    target_session_id: str,
    message: str,
    *,
    server_client: httpx.AsyncClient,
    conversation_id: str,
    correlation_id: str | None = None,
    in_reply_to: str | None = None,
    wait_seconds: int = 0,
    wait_for_reply_seconds: int = 0,
    delivery: Literal["queue", "steer"] | None = None,
) -> str:
    """Send a chat-style message to a non-child session via the peer route.

    POSTs ``/v1/sessions/{target}/peer-messages`` (120 s budget covering the
    server relaunching an offline receiver) and maps the route's disposition
    to the peer tool result. The route owns guard, ownership and true-state
    truth; this branch only translates its answer into the tool contract.
    ``wait_for_reply_seconds`` polls the record for a reply without holding
    any dispatch lock.

    :param target_session_id: The receiving session id.
    :param message: The user message text to post.
    :param server_client: HTTP client pointed at the Omnigent server.
    :param conversation_id: The caller's own session id (the sender).
    :param correlation_id: Optional id echoed in the peer envelope.
    :param wait_seconds: How long the record may wait for an offline receiver.
    :param wait_for_reply_seconds: How long to poll for a receiver reply.
    :returns: JSON peer tool result (``{"peer": true, ...}``) or a JSON error.
    """
    body: _JsonObject = {
        "sender_session_id": conversation_id,
        "text": message,
        "wait_seconds": wait_seconds,
    }
    if correlation_id is not None:
        body["correlation_id"] = correlation_id
    if in_reply_to is not None:
        body["in_reply_to"] = in_reply_to
    if delivery is not None:
        body["delivery"] = delivery
    try:
        resp = await server_client.post(
            f"/v1/sessions/{target_session_id}/peer-messages",
            json=body,
            timeout=_PEER_SEND_TIMEOUT_S,
        )
    except Exception as exc:  # noqa: BLE001
        return json.dumps(
            {
                "error": "peer_send_failed",
                "conversation_id": target_session_id,
                "status": None,
                "message": f"peer send failed: {exc}",
            }
        )
    if resp.status_code == 401:
        return json.dumps(
            {
                "error": "peer_unauthorized",
                "conversation_id": target_session_id,
                "message": "the runner is not authorized to send as this session.",
            }
        )
    if resp.status_code == 404:
        return json.dumps({"error": "session_not_found", "conversation_id": target_session_id})
    if resp.status_code == 422:
        detail = resp.text[:200]
        try:
            payload = resp.json()
            if isinstance(payload, dict):
                raw_detail = payload.get("detail") or payload.get("message")
                if isinstance(raw_detail, str) and raw_detail:
                    detail = raw_detail[:200]
        except (ValueError, json.JSONDecodeError):
            pass
        return json.dumps(
            {
                "error": "peer_send_failed",
                "conversation_id": target_session_id,
                "status": 422,
                "message": detail,
            }
        )
    if resp.status_code >= 400:
        detail = resp.text[:200]
        try:
            payload = resp.json()
            if isinstance(payload, dict):
                raw_detail = payload.get("detail") or payload.get("message")
                if isinstance(raw_detail, str) and raw_detail:
                    detail = raw_detail[:200]
        except (ValueError, json.JSONDecodeError):
            pass
        return json.dumps(
            {
                "error": "peer_send_failed",
                "conversation_id": target_session_id,
                "status": resp.status_code,
                "message": detail,
            }
        )
    try:
        payload = resp.json()
    except (ValueError, json.JSONDecodeError) as exc:
        return json.dumps(
            {
                "error": "peer_send_failed",
                "conversation_id": target_session_id,
                "status": resp.status_code,
                "message": f"peer send returned invalid JSON: {exc}",
            }
        )
    if not isinstance(payload, dict):
        return json.dumps(
            {
                "error": "peer_send_failed",
                "conversation_id": target_session_id,
                "status": resp.status_code,
                "message": "peer send returned a non-object response",
            }
        )
    disposition = payload.get("disposition")
    if not isinstance(disposition, str) or not disposition:
        return json.dumps(
            {
                "error": "peer_send_failed",
                "conversation_id": target_session_id,
                "status": resp.status_code,
                "message": "peer send response omitted the disposition",
            }
        )
    reason = payload.get("reason")
    reason_text = reason if isinstance(reason, str) and reason else None
    if disposition == "refused" and reason_text == "feature_disabled":
        return json.dumps(
            {
                "error": "peer_messaging_disabled",
                "conversation_id": target_session_id,
                "message": (
                    "sys_session_send by session_id is child-only on this server; "
                    "peer messaging is off."
                ),
            }
        )
    redirected_to = payload.get("redirected_to")
    redirected_id = redirected_to if isinstance(redirected_to, str) and redirected_to else None
    receiver = _string_object_dict(payload.get("receiver")) or {}
    result: _JsonObject = {
        "peer": True,
        "peer_id": payload.get("peer_id"),
        "conversation_id": redirected_id or target_session_id,
        "title": receiver.get("title"),
        "agent": receiver.get("agent_name"),
        "disposition": disposition,
        "ref": payload.get("ref"),
        "receiver_state": {
            "status": receiver.get("status"),
            "runner_online": receiver.get("runner_online"),
        },
    }
    if redirected_id is not None:
        result["redirected_to"] = redirected_id
    if reason_text is not None:
        result["reason"] = reason_text
    reply_to = payload.get("reply_to")
    if isinstance(reply_to, str) and reply_to:
        result["reply_to"] = reply_to
    peer_id = payload.get("peer_id")
    if (
        wait_for_reply_seconds > 0
        and isinstance(peer_id, str)
        and peer_id
        and disposition in ("delivered", "queued", "pending", "held")
    ):
        result["reply"] = await _poll_peer_reply(
            server_client,
            peer_id,
            wait_for_reply_seconds,
        )
    return json.dumps(result)


async def _poll_peer_reply(
    server_client: httpx.AsyncClient,
    peer_id: str,
    wait_for_reply_seconds: int,
) -> _JsonObject | None:
    """Poll one peer record until it carries a reply or the wait elapses.

    Reads the original record and its confirmed answer together. A terminal
    ``failed`` / ``expired`` / ``refused_by_user`` state returns that
    state; an exhausted budget returns a ``timed_out`` marker. The wait
    is capped at 600 s.

    :param server_client: HTTP client pointed at the Omnigent server.
    :param peer_id: The sent record's id.
    :param wait_for_reply_seconds: Poll budget in seconds.
    :returns: ``{"peer_id", "text"}``, a terminal-state dict, or ``None``
        with a ``reply_wait: timed_out`` marker handled by the caller.
    """
    import time as _time

    budget = min(max(wait_for_reply_seconds, 0), _PEER_REPLY_WAIT_MAX_S)
    deadline = _time.monotonic() + budget
    first_poll = True
    while True:
        remaining = deadline - _time.monotonic()
        if remaining <= 0:
            return {"reply": None, "reply_wait": "timed_out"}
        headers = {"X-Omnigent-Reply-Wait-Seconds": str(remaining)}
        if first_poll:
            headers["X-Omnigent-Reply-Wait-Start"] = "1"
        try:
            resp = await server_client.get(
                f"/v1/peer-messages/{peer_id}?wait_for_reply=true",
                timeout=min(30.0, remaining),
                headers=headers,
            )
        except Exception:  # noqa: BLE001
            pass
        else:
            if resp.status_code == 200:
                first_poll = False
                try:
                    body = resp.json()
                except (ValueError, json.JSONDecodeError):
                    body = None
                if isinstance(body, dict):
                    reply = body.get("confirmed_reply")
                    if isinstance(reply, dict) and isinstance(reply.get("text"), str):
                        return {"peer_id": reply.get("peer_id"), "text": reply["text"]}
                    state = body.get("state")
                    if state in ("failed", "expired", "refused_by_user"):
                        out: _JsonObject = {"state": state}
                        reason = body.get("reason")
                        if isinstance(reason, str) and reason:
                            out["reason"] = reason
                        return out
        remaining = deadline - _time.monotonic()
        if remaining <= 0:
            return {"reply": None, "reply_wait": "timed_out"}
        await asyncio.sleep(min(_PEER_REPLY_POLL_S, remaining))


async def _is_descendant(
    server_client: httpx.AsyncClient,
    caller_id: str,
    target_snapshot: _JsonObject,
) -> bool:
    """Whether the target session is a descendant of the caller (D1).

    The target's root must match the caller's root (when both name one), then
    the target's parent chain is walked with metadata-only GETs until the
    caller is found, the root is reached, or a session repeats. There is no
    hop cap: the tree is finite and the walk stops at the root.

    :param server_client: HTTP client pointed at the Omnigent server.
    :param caller_id: The calling session id.
    :param target_snapshot: The target session's snapshot.
    :returns: ``True`` when the target is strictly below the caller.
    """
    caller = await _session_snapshot(server_client, caller_id, metadata_only=True)
    if caller is None:
        return False
    target_root = _optional_string(target_snapshot.get("root_conversation_id"))
    caller_root = _optional_string(caller.get("root_conversation_id")) or caller_id
    if target_root is not None and target_root != caller_root:
        return False
    seen: set[str] = set()
    parent_id = _optional_string(target_snapshot.get("parent_session_id"))
    while parent_id is not None and parent_id not in seen:
        if parent_id == caller_id:
            return True
        seen.add(parent_id)
        parent = await _fetch_session_metadata(server_client, parent_id)
        if parent is None:
            return False
        parent_id = _optional_string(parent.get("parent_session_id"))
    return False


async def _send_to_descendant_session(
    target_session_id: str,
    message: str,
    *,
    server_client: httpx.AsyncClient,
    snap_data: _JsonObject,
    created_by: str | None,
    delivery: Literal["queue", "steer"] | None = None,
) -> str:
    """Post to a descendant without tracking it on the caller (D1).

    The result returns to the target's direct parent, so the caller gets no
    work entry (one entry per child id would steal the middle session's) and
    no flow note.

    :param target_session_id: The descendant session id.
    :param message: The message text to post.
    :param server_client: HTTP client pointed at the Omnigent server.
    :param snap_data: The target's snapshot.
    :param created_by: Human actor, if known.
    :returns: A JSON handle naming the direct parent the result returns to.
    """
    raw_labels = snap_data.get("labels")
    raw_title = snap_data.get("title")
    closed_labels = (
        {key: value for key, value in raw_labels.items() if isinstance(key, str)}
        if isinstance(raw_labels, dict)
        else None
    )
    if is_session_closed(closed_labels, raw_title if isinstance(raw_title, str) else None):
        return json.dumps(
            {
                "error": "session_closed",
                "conversation_id": target_session_id,
                "message": "target sub-agent session is closed; create a new session to continue.",
            }
        )
    display_title = title_without_closed_marker(_optional_string(snap_data.get("title")))
    parsed = _parse_session_title(display_title)
    agent_label = (
        parsed.agent
        or _optional_string(snap_data.get("sub_agent_name"))
        or _optional_string(snap_data.get("agent_name"))
        or "agent"
    )
    instance_title = parsed.title if parsed.title is not None else (display_title or "")
    parent_id = _optional_string(snap_data.get("parent_session_id")) or "unknown"
    if delivery == "steer" and snap_data.get("status") not in ("running", "waiting"):
        return _steer_refused_json(
            "no_active_turn",
            f"Cannot steer descendant session {target_session_id!r}: no active turn is running.",
            conversation_id=target_session_id,
        )
    try:
        msg_resp = await _post_child_message_recovering(
            server_client,
            target_session_id,
            content=[{"type": "input_text", "text": message}],
            created_by=created_by,
            delivery_mode=delivery,
        )
    except _ChildMessageDeliveryUnknown as exc:
        return exc.handle()
    except httpx.HTTPError as exc:
        return (
            f"Error: sys_session_send failed to send message to descendant "
            f"{target_session_id!r}: {type(exc).__name__}: {exc}"
        )
    if delivery == "steer":
        refused = _parse_steer_refused_http(msg_resp, conversation_id=target_session_id)
        if refused is not None:
            return refused
        if not _message_post_accepted(msg_resp):
            return _steer_refused_json(
                "runner_offline"
                if _message_post_needs_runner_wait(msg_resp)
                else "steer_rejected",
                _undelivered_child_message_error(msg_resp),
                conversation_id=target_session_id,
            )
    if not _message_post_accepted(msg_resp):
        return (
            f"Error: sys_session_send failed to send message to descendant "
            f"{target_session_id!r}: {_undelivered_child_message_error(msg_resp)}"
        )
    desc_payload: _JsonObject = {
        "task_id": target_session_id,
        "handle_id": target_session_id,
        "conversation_id": target_session_id,
        "kind": "sub_agent",
        "agent": agent_label,
        "title": instance_title,
        "status": "running",
        "parent_session_id": parent_id,
        "message": (
            f"Message sent to descendant sub-agent {agent_label} title "
            f"{instance_title!r} ({target_session_id}); the result returns to "
            f"its parent {parent_id}, not to you. Read that session to collect it."
        ),
    }
    if delivery == "steer" and _response_delivery_outcome(msg_resp) != "steered":
        return _steer_ambiguous_json(
            "steer_unconfirmed",
            "Server did not positively confirm mid-turn steering.",
            conversation_id=target_session_id,
        )
    _apply_child_delivery_outcome(
        desc_payload,
        msg_resp,
        delivery=delivery,
        started_status="running",
        queued_message=(
            f"Message queued for the next turn of descendant sub-agent {agent_label} "
            f"title {instance_title!r} ({target_session_id}); the result returns to "
            f"its parent {parent_id}, not to you. Read that session to collect it."
        ),
        unconfirmed_message=(
            f"Message for descendant sub-agent {agent_label} title {instance_title!r} "
            f"({target_session_id}) was accepted, but turn delivery is unconfirmed; "
            f"the result returns to its parent {parent_id}, not to you."
        ),
        bare_legacy_status="running",
    )
    return json.dumps(desc_payload)


async def _send_to_existing_session(
    target_session_id: str,
    message: str,
    *,
    server_client: httpx.AsyncClient,
    conversation_id: str,
    publish_event: Callable[[str, _JsonObject], None] | None = None,
    created_by: str | None = None,
    peer_messaging_enabled: bool = False,
    correlation_id: str | None = None,
    in_reply_to: str | None = None,
    wait_seconds: int = 0,
    wait_for_reply_seconds: int = 0,
    delivery: Literal["queue", "steer"] | None = None,
) -> str:
    """
    Post a message to an existing direct-child session, return a handle.

    The by-session-id mode of ``sys_session_send``. **Tree-only**: the
    target must be a direct child of the caller (its
    ``parent_session_id`` equals ``conversation_id``) or, with the live
    collaboration switch on, a descendant reachable by walking the target's
    parent chain up to the caller. A descendant post is untracked — its
    result returns to its own parent — while a sibling or unrelated session
    is still refused. Looks the target up to verify the relationship (404 →
    ``session_not_found``; out of tree → ``session_out_of_tree``), registers
    the child→parent fan-out and work mappings for a direct child, posts the
    message, and returns a ``running`` handle immediately — the completion
    lands in the parent's ``sys_read_inbox`` queue, matching named-mode send.

    The child's ``(agent, title)`` identity, carried by the handle, the
    launching tool result, and the completion wake notice, comes from
    the ``"<agent>:<title>"`` title when it has one, and otherwise from
    the snapshot's ``sub_agent_name`` / ``agent_name`` with the verbatim
    title, so a ``sys_session_create`` child is named like a named one.

    :param target_session_id: The existing child session id, e.g.
        ``"conv_abc123"``.
    :param message: The user message text to post.
    :param server_client: HTTP client pointed at the Omnigent server.
    :param conversation_id: The caller's own session id — the required
        parent of the target.
    :param peer_messaging_enabled: When ``True`` a target outside the
        caller's subtree is sent as a peer message via the server route
        instead of failing ``session_out_of_tree``.
    :param correlation_id: Peer-only id echoed in the peer envelope.
    :param wait_seconds: Peer-only wait budget for an offline receiver.
    :param wait_for_reply_seconds: Peer-only poll budget for a reply.
    :returns: JSON handle on success; a JSON/text error otherwise.
    """
    from omnigent.runner import app as _runner_app
    from omnigent.runner import subagent_work as _subagent_work

    try:
        snap = await _get_session_metadata(
            server_client,
            target_session_id,
            timeout=30.0,
            include_live_status=(delivery == "steer"),
        )
    except Exception as exc:  # noqa: BLE001
        return f"Error: sys_session_send failed to look up session: {exc}"
    if snap.status_code == 404:
        return json.dumps({"error": "session_not_found", "conversation_id": target_session_id})
    if snap.status_code in (401, 403):
        return json.dumps({"error": "session_out_of_tree", "conversation_id": target_session_id})
    if snap.status_code != 200:
        return f"Error: sys_session_send lookup returned {snap.status_code}"
    snap_data = snap.json()
    if snap_data.get("parent_session_id") != conversation_id:
        # A descendant is reachable before the peer / out-of-tree branch: the
        # parent drives any session in its own tree, but never a sibling
        # (D1). The live master switch gates the new surface.
        if await _runner_app._collab_enabled_live(
            server_client, conversation_id
        ) and await _is_descendant(server_client, conversation_id, snap_data):
            if in_reply_to is not None:
                return "Error: 'in_reply_to' applies only to peer messages."
            return await _send_to_descendant_session(
                target_session_id,
                message,
                server_client=server_client,
                snap_data=snap_data,
                created_by=created_by,
                delivery=delivery,
            )
        if peer_messaging_enabled:
            return await _send_peer_message(
                target_session_id,
                message,
                server_client=server_client,
                conversation_id=conversation_id,
                correlation_id=correlation_id,
                in_reply_to=in_reply_to,
                wait_seconds=wait_seconds,
                wait_for_reply_seconds=wait_for_reply_seconds,
                delivery=delivery,
            )
        return json.dumps(
            {
                "error": "session_out_of_tree",
                "conversation_id": target_session_id,
                "message": (
                    "target is not a direct child or descendant of the calling "
                    "session; sys_session_send by session_id is tree-only."
                ),
            }
        )
    if (
        in_reply_to is not None
        or correlation_id is not None
        or wait_seconds
        or wait_for_reply_seconds
    ):
        # Only a direct child reaches here; the peer-only options are
        # meaningful solely on the peer route taken above.
        return (
            "Error: sys_session_send 'correlation_id'/'wait_seconds'/"
            "'wait_for_reply_seconds' apply only to peer sends; they cannot "
            f"change an existing child session {target_session_id!r}."
        )
    if is_session_closed(snap_data.get("labels"), snap_data.get("title")):
        return json.dumps(
            {
                "error": "session_closed",
                "conversation_id": target_session_id,
                "message": "target sub-agent session is closed; create a new session to continue.",
            }
        )
    display_title = title_without_closed_marker(_optional_string(snap_data.get("title")))
    parsed = _parse_session_title(display_title)
    # A sys_session_create child keeps its verbatim title and has no
    # sub_agent_name, so when the title does not parse as "<agent>:<title>"
    # the identity comes from the snapshot's agent fields instead.
    agent_label = (
        parsed.agent
        or _optional_string(snap_data.get("sub_agent_name"))
        or _optional_string(snap_data.get("agent_name"))
        or "agent"
    )
    instance_title = parsed.title if parsed.title is not None else (display_title or "")
    # A direct child may itself be a cross-host member; its status edges are
    # owned by its own host's runner, so a continuation there needs the same
    # start acknowledgment as a named dispatch.
    child_host = _optional_string(snap_data.get("host_id"))
    remote_child = await _child_on_another_host(
        child_host,
        server_client=server_client,
        conversation_id=conversation_id,
    )
    child_placement = await _placement_label_for(
        server_client,
        host_id=child_host,
        workspace=_optional_string(snap_data.get("workspace")),
    )
    reservation = await _reserve_continued_child_dispatch(
        server_client,
        parent_session_id=conversation_id,
        child_session_id=target_session_id,
        server_snapshot=snap_data,
        delivery=delivery,
        starting_message=(
            f"Error: session {target_session_id!r} is still starting its turn; "
            "retry the send in a moment"
        ),
        agent=agent_label,
        title=instance_title,
        child_display_title=display_title or "",
        wrapper_label=_session_wrapper_label(snap_data),
        created_by=created_by,
        remote=remote_child,
        host_id=child_host if remote_child else None,
        placement_label=child_placement,
    )
    if reservation.response is not None:
        return reservation.response
    if reservation.use_in_flight:
        return await _send_to_in_flight_child(
            target_session_id,
            message,
            server_client=server_client,
            conversation_id=conversation_id,
            agent=agent_label,
            title=instance_title,
            child_display_title=display_title or "",
            wrapper_label=_session_wrapper_label(snap_data),
            created_by=created_by,
            remote=remote_child,
            host_id=child_host if remote_child else None,
            placement_label=child_placement,
            delivery=delivery,
        )
    assert reservation.work_id is not None
    by_id_work_id = reservation.work_id
    _publish_child_launching_update(
        parent_session_id=conversation_id,
        child_session_id=target_session_id,
        title=display_title or "",
        tool=agent_label,
        session_name=instance_title,
        publish_event=publish_event,
    )

    _subagent_work.set_subagent_post_in_flight(target_session_id, by_id_work_id, True)
    try:
        msg_resp = await _post_child_message_recovering(
            server_client,
            target_session_id,
            content=[{"type": "input_text", "text": message}],
            created_by=created_by,
            delivery_mode=delivery,
        )
    except _ChildMessageDeliveryUnknown as exc:
        return exc.handle()
    except httpx.HTTPError as exc:
        _subagent_work.set_subagent_post_in_flight(target_session_id, by_id_work_id, False)
        await _teardown_failed_child(
            server_client,
            target_session_id,
            created_child=False,
            expected_work_id=by_id_work_id,
        )
        return f"Error: failed to send message to child: {type(exc).__name__}: {exc}"
    finally:
        _subagent_work.set_subagent_post_in_flight(target_session_id, by_id_work_id, False)
    if not _message_post_accepted(msg_resp):
        await _teardown_failed_child(
            server_client,
            target_session_id,
            created_child=False,
            expected_work_id=by_id_work_id,
        )
        return (
            f"Error: failed to send message to child: {_undelivered_child_message_error(msg_resp)}"
        )

    if remote_child:
        # The continued turn's running edge stays on the child's host; the
        # start proof this runner has is the accepted message POST, so marking
        # the work started before it would treat an unsent dispatch as running.
        _subagent_work.mark_subagent_work_started(target_session_id)

    idle_handle: _JsonObject = {
        "task_id": target_session_id,
        "handle_id": target_session_id,
        "conversation_id": target_session_id,
        "kind": "sub_agent",
        "agent": agent_label,
        "title": instance_title,
        "status": "launching",
        "message": _subagent_launching_message(agent_label, instance_title, target_session_id),
    }
    _apply_child_launch_delivery_outcome(
        idle_handle,
        msg_resp,
        agent=agent_label,
        title=instance_title,
        task_id=target_session_id,
        delivery=delivery,
    )
    return json.dumps(idle_handle)


@dataclasses.dataclass(frozen=True)
class _CreatePlacement:
    """Resolved placement for one ``sys_session_create`` (D14).

    :param host_id: Host the child is placed on when a placement field is in
        play, or ``None`` for today's inherit.
    :param host_name: Display name of that host when known, e.g. ``"fn"``.
    :param workspace: Absolute workspace to send, or ``None``.
    :param git: Wire ``git`` options (``branch_name`` / ``base_branch``).
    :param project_id: Explicit project, or ``None`` for the parent's.
    :param caller_host_id: The caller's effective host; decides same-host
        placement (no placement fields needed) and the remote start mark.
    """

    host_id: str | None = None
    host_name: str | None = None
    workspace: str | None = None
    git: _JsonObject | None = None
    project_id: str | None = None
    caller_host_id: str | None = None


def _worktree_options(worktree: object) -> tuple[_JsonObject | None, str | None]:
    """Validate a ``worktree`` argument into ``SessionGitOptions`` wire fields.

    ``existing: true`` binds the child to the worktree already at the
    workspace (or the caller's cwd) instead of cutting a new one; ``base``
    cannot be combined with it (an existing worktree has no base to fork).

    :param worktree: The raw argument, e.g.
        ``{"branch": "fix-auth", "base": "main"}``.
    :returns: ``(git_body, error)``; ``git_body`` is ``None`` when absent.
    """
    if worktree is None:
        return None, None
    if not isinstance(worktree, dict):
        return None, "'worktree' must be an object with a non-empty 'branch'"
    extra = sorted(set(worktree) - {"branch", "base", "existing"})
    if extra:
        return None, f"unexpected 'worktree' field: {extra[0]}"
    branch = worktree.get("branch")
    if not isinstance(branch, str) or not branch.strip():
        return None, "'worktree.branch' must be a non-empty string"
    existing = worktree.get("existing")
    if existing is not None and not isinstance(existing, bool):
        return None, "'worktree.existing' must be a boolean"
    base = worktree.get("base")
    if base is not None:
        if not isinstance(base, str) or not base.strip():
            return None, "'worktree.base' must be a non-empty string"
    if existing:
        if base is not None:
            return None, "'worktree.base' cannot be combined with 'worktree.existing'"
        return {"branch_name": branch.strip(), "existing_worktree": True}, None
    git: _JsonObject = {"branch_name": branch.strip()}
    if base is not None:
        git["base_branch"] = base.strip()
    return git, None


async def _caller_cwd(
    server_client: httpx.AsyncClient,
    conversation_id: str,
    caller_snapshot: _JsonObject | None,
    runner_workspace: Path | None,
) -> str | None:
    """Return the caller's working directory: its workspace, else the runner's."""
    snapshot = caller_snapshot
    if snapshot is None:
        snapshot = await _session_snapshot(server_client, conversation_id, metadata_only=True)
    workspace = _optional_string(snapshot.get("workspace")) if snapshot is not None else None
    if workspace:
        return workspace
    if runner_workspace is not None:
        return str(runner_workspace)
    return None


async def _resolve_create_placement(
    args: _JsonObject,
    *,
    server_client: httpx.AsyncClient,
    conversation_id: str,
    caller_snapshot: _JsonObject | None,
    runner_workspace: Path | None,
) -> tuple[_CreatePlacement | None, str | None]:
    """Resolve ``sys_session_create`` placement per the combination rules.

    ``nothing`` and ``host`` equal to the caller's effective host inherit
    today's behaviour (no placement fields sent). A workspace or worktree
    with no explicit host is placed on the caller's effective host; a
    different host requires a workspace or worktree and is pre-checked for
    host readiness.

    :param args: Parsed tool arguments.
    :param server_client: HTTP client pointed at the Omnigent server.
    :param conversation_id: The calling session id.
    :param caller_snapshot: The caller's already-read snapshot, or ``None``.
    :param runner_workspace: The runner workspace, the cwd fallback.
    :returns: ``(placement, None)`` on success, ``(None, error)`` on refusal.
    """
    for name in ("host", "workspace", "project_id"):
        value = args.get(name)
        if value is not None and (not isinstance(value, str) or not value):
            return None, json.dumps(
                {
                    "error": "invalid_placement",
                    "message": f"'{name}' must be a non-empty string",
                }
            )
    raw_host = args.get("host")
    raw_workspace = args.get("workspace")
    raw_project = args.get("project_id")
    host_arg = raw_host if isinstance(raw_host, str) else None
    workspace_arg = raw_workspace if isinstance(raw_workspace, str) else None
    project_id = raw_project if isinstance(raw_project, str) else None
    git, worktree_error = _worktree_options(args.get("worktree"))
    if worktree_error is not None:
        return None, json.dumps({"error": "invalid_placement", "message": worktree_error})

    caller_host = await _effective_host_id(
        server_client, conversation_id, snapshot=caller_snapshot, metadata_only=True
    )
    placement = _CreatePlacement(project_id=project_id, caller_host_id=caller_host)
    target_host_id = caller_host
    target_host_name: str | None = None
    if host_arg is not None:
        resolved, host_error = await _resolve_host(server_client, host_arg)
        if resolved is None:
            return None, json.dumps(
                {"error": "host_not_found", "host": host_arg, "message": host_error}
            )
        target_host_id, target_host_name = resolved

    if git is not None and target_host_id is None:
        # The server cannot cut a worktree without a host to cut it on.
        return None, json.dumps(
            {
                "error": "worktree_requires_host",
                "message": "a worktree needs a host; this session has none — pass 'host'",
            }
        )

    same_host = host_arg is None or target_host_id == caller_host
    workspace_out = workspace_arg
    if workspace_out is None and git is not None:
        # A worktree is cut from the caller's working directory (the repo).
        workspace_out = await _caller_cwd(
            server_client, conversation_id, caller_snapshot, runner_workspace
        )
    if host_arg is not None and not same_host and workspace_out is None:
        return None, json.dumps(
            {
                "error": "workspace_required_on_other_host",
                "host": target_host_id,
                "message": (
                    "placing a child on another host requires 'workspace' (or "
                    "'worktree') so the child has a directory there"
                ),
            }
        )
    if not same_host:
        # The named-send path's target-host pre-check: registered, online,
        # harness ready. The child's harness is resolved server-side, so the
        # harness check is skipped here; the same read names the host.
        # Not same_host implies an explicit host resolved above.
        assert target_host_id is not None
        host_reason, readiness_name = await _host_readiness(
            target_host_id, server_client=server_client
        )
        if host_reason is not None:
            return None, _member_dispatch_unavailable_error(
                str(args.get("title") or "child session"), target_host_id, host_reason
            )
        if target_host_name is None:
            target_host_name = readiness_name
    if same_host and workspace_out is None and git is None:
        # Explicit host equal to the caller's own, nothing else to place:
        # exactly today's inherit — no placement fields sent.
        return dataclasses.replace(placement, host_name=target_host_name), None
    if workspace_out is None and git is None:
        return placement, None
    return dataclasses.replace(
        placement,
        host_id=target_host_id,
        host_name=target_host_name,
        workspace=workspace_out,
        git=git,
    ), None


def _message_post_accepted(resp: httpx.Response) -> bool:
    """Whether a child message POST actually reached a runner.

    The server answers a native-terminal child whose runner is offline with
    202 ``{"queued": true, "forwarded": false}``: the message is history only
    and no turn runs, so it counts as refused.
    """
    if resp.status_code >= 400:
        return False
    try:
        payload = resp.json()
    except ValueError:
        return True
    return not (isinstance(payload, dict) and payload.get("forwarded") is False)


def _message_post_needs_runner_wait(resp: httpx.Response) -> bool:
    """Whether a refused message POST may succeed once the runner connects."""
    if resp.status_code == 503:
        return True
    if resp.status_code >= 400:
        return False
    try:
        payload = resp.json()
    except ValueError:
        return False
    return isinstance(payload, dict) and payload.get("forwarded") is False


def _undelivered_child_message_error(resp: httpx.Response) -> str:
    """Render why a child message POST never reached a runner.

    :param resp: The final message POST response.
    :returns: The stored-but-undelivered description for a 2xx refusal,
        otherwise the status and a short body preview.
    """
    if resp.status_code < 400:
        return "the message was stored but not delivered: the session's runner did not come online"
    return f"{resp.status_code} {resp.text[:200]}"


async def _wait_for_runner_online(
    server_client: httpx.AsyncClient,
    child_session_id: str,
    *,
    timeout_s: float | None = None,
) -> bool:
    """Poll a child's snapshot until its runner is online or the budget ends.

    :param server_client: HTTP client pointed at the Omnigent server.
    :param child_session_id: The cross-host child session id.
    :param timeout_s: Budget override; defaults to 300 s.
    :returns: ``True`` when the child's ``runner_online`` became true.
    """
    timeout = _REMOTE_CHILD_READY_TIMEOUT_S if timeout_s is None else timeout_s
    chain_deadline = _SESSION_START_DEADLINE.get()
    if chain_deadline is not None:
        timeout = min(timeout, max(0.0, chain_deadline - time.time()))
    deadline = time.monotonic() + timeout
    while True:
        remaining = max(0.0, deadline - time.monotonic())
        if remaining <= 0:
            return False
        try:
            async with asyncio.timeout(remaining):
                snapshot = await _fetch_session_metadata(
                    server_client, child_session_id, include_liveness=True
                )
        except TimeoutError:
            return False
        if snapshot is not None and snapshot.get("runner_online") is True:
            return True
        if time.monotonic() >= deadline:
            return False
        await asyncio.sleep(min(_REMOTE_CHILD_READY_POLL_S, max(0.0, deadline - time.monotonic())))


async def _post_created_child_message(
    server_client: httpx.AsyncClient,
    child_session_id: str,
    message: str,
    *,
    remote: bool,
    input_id: str | None = None,
    record_timing: Callable[[str], None] | None = None,
    post_payload: _JsonObject | None = None,
) -> str | None:
    """Post a newly created child's first message, waiting out a remote launch.

    The create itself never carries the message: on another host the server
    stores ``initial_items`` as history only, so the first turn runs only
    when the message reaches the child's own runner. When the POST is
    refused because that runner is not online yet, poll within the shared startup budget and
    post once more.

    :param server_client: HTTP client pointed at the Omnigent server.
    :param child_session_id: The new child session id.
    :param message: The first user message text.
    :param remote: Whether the child runs on another host.
    :returns: ``None`` on success; a short error description otherwise.
    """
    content: list[_JsonObject] = [{"type": "input_text", "text": message}]
    input_id = input_id or uuid.uuid4().hex
    if record_timing is not None:
        record_timing("post_started")
    try:
        resp = await _post_child_message_event(
            server_client,
            child_session_id,
            content=content,
            created_by=None,
            input_id=input_id,
        )
    except _ChildMessageDeliveryUnknown:
        raise
    except httpx.TimeoutException:
        raise
    except httpx.HTTPError as exc:
        return f"{type(exc).__name__}: {exc}"
    if _message_post_accepted(resp):
        if post_payload is not None:
            with contextlib.suppress(ValueError):
                parsed = resp.json()
                if isinstance(parsed, dict):
                    post_payload.update(parsed)
        return None
    if remote and _message_post_needs_runner_wait(resp):
        if await _wait_for_runner_online(server_client, child_session_id):
            try:
                resp = await _post_child_message_event(
                    server_client,
                    child_session_id,
                    content=content,
                    created_by=None,
                    input_id=input_id,
                )
            except _ChildMessageDeliveryUnknown:
                raise
            except httpx.TimeoutException:
                raise
            except httpx.HTTPError as exc:
                return f"{type(exc).__name__}: {exc}"
            if _message_post_accepted(resp):
                if post_payload is not None:
                    with contextlib.suppress(ValueError):
                        parsed = resp.json()
                        if isinstance(parsed, dict):
                            post_payload.update(parsed)
                return None
    return f"{resp.status_code} {resp.text}"


_INPUT_DELIVERY_INSPECTION_GUIDANCE = (
    "Inspect conversation_id with sys_session_get_info (session_id, status, last_activity_at) "
    "and sys_session_get_history (persisted items[].id). For native sessions, input_id is only "
    "an attempt correlation ID; these reads cannot confirm this specific input. "
    "Do not match identical messages by text. Do not create a replacement; "
    "do not automatically resend the task."
)


class _ChildMessageDeliveryUnknown(httpx.HTTPError):
    """A lost response retains the original input identity for inspection."""

    def __init__(self, session_id: str, input_id: str) -> None:
        super().__init__("Child message delivery is unknown")
        self.session_id = session_id
        self.input_id = input_id

    def handle(self) -> str:
        return json.dumps(
            {
                "status": "delivery_unknown",
                "conversation_id": self.session_id,
                "handle_id": self.session_id,
                "input_id": self.input_id,
                "message": (
                    "The send response was lost; execution may have started. "
                    + _INPUT_DELIVERY_INSPECTION_GUIDANCE
                ),
            }
        )


async def _post_child_message_recovering(
    server_client: httpx.AsyncClient,
    session_id: str,
    *,
    content: list[_JsonObject],
    created_by: str | None,
    delivery_mode: Literal["queue", "steer"] | None = None,
) -> httpx.Response:
    """Post a child message, relaunching an offline runner and reposting once.

    The server refuses a native-terminal child whose runner is offline with a
    2xx ``{"queued": true, "forwarded": false}`` (history only, no turn) or a
    503. Both mean no runner consumed the message, so this posts the same
    ``retry_session`` event the web UI's "Resume session" action uses, waits
    for the relaunched runner, and reposts once. Any other rejection is
    returned untouched.

    :param server_client: HTTP client pointed at the Omnigent server.
    :param session_id: The existing child session id.
    :param content: The message content blocks.
    :param created_by: Human actor that sent the message, if known.
    :param delivery_mode: Optional explicit delivery mode (``"queue"`` or ``"steer"``).
    :returns: The accepted repost, or the last refused/error response.
    """
    input_id = uuid.uuid4().hex

    async def post() -> httpx.Response:
        try:
            return await _post_child_message_event(
                server_client,
                session_id,
                content=content,
                created_by=created_by,
                input_id=input_id,
                delivery_mode=delivery_mode,
            )
        except httpx.TransportError as exc:
            raise _ChildMessageDeliveryUnknown(session_id, input_id) from exc

    resp = await post()
    if delivery_mode == "steer":
        return resp
    if _message_post_accepted(resp) or not _message_post_needs_runner_wait(resp):
        return resp
    if await _wait_for_runner_online(
        server_client, session_id, timeout_s=_BY_ID_CHILD_READY_TIMEOUT_S
    ):
        return await post()
    retry = await server_client.post(
        f"/v1/sessions/{session_id}/events",
        json={"type": "retry_session", "data": {}},
        timeout=_RETRY_SESSION_TIMEOUT,
    )
    if retry.status_code >= 400:
        return retry
    return await post()


# The created session exists, and a transport error can hide whether its
# first task was accepted, so a blind retry could duplicate the work.
_UNCONFIRMED_FIRST_TASK_GUIDANCE = _INPUT_DELIVERY_INSPECTION_GUIDANCE

# sys_session_create argument -> session-create field, shared by the JSON
# (agent_id) and multipart (config_path) creates so neither drops one.
_SESSION_CREATE_FIELDS = (
    ("title", "title"),
    ("model", "model_override"),
    ("reasoning_effort", "reasoning_effort"),
    ("permission_mode", "permission_mode"),
)


def _session_create_fields(args: Mapping[str, object]) -> _JsonObject:
    """
    Map ``sys_session_create`` arguments to the per-session create fields.

    :param args: Tool arguments, e.g. ``{"model": "databricks-glm-5-2"}``.
    :returns: The non-empty string fields under their create names, e.g.
        ``{"model_override": "databricks-glm-5-2"}``.
    """
    fields: _JsonObject = {}
    for arg_name, field_name in _SESSION_CREATE_FIELDS:
        value = args.get(arg_name)
        if isinstance(value, str) and value:
            fields[field_name] = value
    return fields


async def _post_child_create(
    post: Callable[[], Awaitable[httpx.Response]],
    metadata: _JsonObject,
    *,
    server_client: httpx.AsyncClient,
    conversation_id: str,
    caller_snapshot: _JsonObject | None,
    required_identity_fields: tuple[str, ...],
    session_runtime_cwd: Callable[[str], Awaitable[Path | None]] | None = None,
) -> httpx.Response | str:
    """Recover a lost create response only through this request's fresh label."""
    attempt = uuid.uuid4().hex
    labels = _string_object_dict(metadata.get("labels")) or {}
    metadata["labels"] = {**labels, _CREATE_ATTEMPT_LABEL: attempt}
    failure_detail = "The create response did not contain a usable session identity."
    candidate_ids: list[str] = []

    def remember_candidate(value: object) -> None:
        if (
            isinstance(value, str)
            and value
            and len(value) <= 256
            and value not in candidate_ids
            and len(candidate_ids) < 5
        ):
            candidate_ids.append(value)

    def unknown(reason: str) -> str:
        inspection = (
            "Inspect these unverified candidate session ids with sys_session_get_info: "
            f"{json.dumps(candidate_ids)}. These reads do not expose the attempt marker; "
            "ask the operator to verify the attempt in server-side records before "
            "adopting a candidate or delivering input. "
            if candidate_ids
            else "No trustworthy session id is available for inspection with sys tools. "
            "Ask the operator to verify this attempt in server-side records before "
            "any further creation or task delivery. "
        )
        return json.dumps(
            {
                "status": "unknown",
                "detail": f"{failure_detail} Recovery not confirmed: {reason}.",
                "create_attempt": attempt,
                "initial_message": {"status": "not_sent"},
                "message": (
                    "Creation outcome unknown; the first task has not been sent. "
                    f"Attempt reference: {attempt}. {inspection}Do not automatically "
                    "retry creation or resend the task."
                ),
            }
        )

    try:
        response = await post()
        failure_detail = f"sys_session_create returned {response.status_code}: {response.text}"
        if response.status_code < 500 and response.status_code != 408:
            if response.status_code >= 400:
                return response
            data = _string_object_dict(response.json())
            if data is not None:
                if all(_optional_string(data.get(field)) for field in required_identity_fields):
                    return response
                for field in ("id", "session_id"):
                    remember_candidate(data.get(field))
            failure_detail = (
                "Malformed create success response; required nonempty string fields: "
                + ", ".join(required_identity_fields)
            )
    except (httpx.HTTPError, ValueError) as exc:
        failure_detail = f"sys_session_create: {type(exc).__name__}: {exc}"

    # Without a complete identity/placement baseline, a matching title is no proof.
    host = metadata.get("host_id") or (caller_snapshot or {}).get("host_id")
    workspace = metadata.get("workspace") or (caller_snapshot or {}).get("workspace")
    if not host or not workspace:
        return unknown("parent host/workspace baseline unavailable")
    if metadata.get("git"):
        return unknown("git worktree placement cannot be proven from the create request")
    deadline = _SESSION_START_DEADLINE.get()
    remaining = min(30.0, max(0.0, deadline - time.time())) if deadline else 30.0
    try:
        async with asyncio.timeout(remaining):
            response = await server_client.get(
                f"{_session_url(conversation_id)}/child_sessions",
                params={"limit": 100, "order": "desc", "include_archived": "true"},
                timeout=remaining,
            )
            response.raise_for_status()
            page = _string_object_dict(response.json())
            rows = page.get("data") if page else None
            if page is None or not isinstance(rows, list):
                return unknown("child listing is malformed")
            matches = [
                row
                for raw in rows
                if (row := _string_object_dict(raw)) is not None
                and (_string_object_dict(row.get("labels")) or {}).get(_CREATE_ATTEMPT_LABEL)
                == attempt
            ]
            for match in matches:
                remember_candidate(match.get("id"))
            if page.get("has_more") is not False:
                return unknown("child listing is incomplete")
            if not matches:
                return unknown("no child matches this create attempt")
            if len(matches) > 1:
                return unknown("multiple children match this create attempt")
            if len(matches) != 1 or not _optional_string(matches[0].get("id")):
                return unknown("matching child has no usable session id")
            child_id = str(matches[0]["id"])
            snapshot = await _session_snapshot(server_client, child_id)
            if snapshot is None:
                return unknown("candidate snapshot is unavailable")
            child_labels = {
                key: value
                for key, value in (_string_object_dict(snapshot.get("labels")) or {}).items()
                if isinstance(value, str)
            }
            if (
                snapshot.get("id") != child_id
                or snapshot.get("parent_session_id") != conversation_id
                or snapshot.get("agent_id") != matches[0].get("agent_id")
                or snapshot.get("archived") is not False
                or not _optional_string(snapshot.get("agent_id"))
                or (
                    metadata.get("agent_id") is not None
                    and snapshot.get("agent_id") != metadata["agent_id"]
                )
                or child_labels.get(_CREATE_ATTEMPT_LABEL) != attempt
                or _INITIAL_MESSAGE_LABEL in child_labels
                or is_session_closed(child_labels, _optional_string(snapshot.get("title")))
            ):
                return unknown(
                    "candidate identity, placement or lifecycle does not match, "
                    "or its first task is already tracked"
                )
            child_host = snapshot.get("host_id")
            child_workspace = snapshot.get("workspace")
            if child_host is None or child_workspace is None:
                # Default children can omit placement while sharing the parent's runner.
                # Explicit placement and an unproven runner binding cannot inherit it.
                runner_id = _optional_string(snapshot.get("runner_id"))
                if (
                    metadata.get("host_id") is not None
                    or metadata.get("workspace") is not None
                    or not runner_id
                    or runner_id != (caller_snapshot or {}).get("runner_id")
                ):
                    return unknown("candidate identity or inherited placement cannot be proven")
                parent = await _fetch_session_metadata(server_client, conversation_id)
                if (
                    parent is None
                    or parent.get("id") != conversation_id
                    or parent.get("runner_id") != runner_id
                    or parent.get("workspace") != (caller_snapshot or {}).get("workspace")
                    or parent.get("parent_session_id")
                    != (caller_snapshot or {}).get("parent_session_id")
                ):
                    return unknown("candidate identity or inherited placement cannot be proven")
                if child_host is None:
                    child_host = await _effective_host_id(
                        server_client, conversation_id, snapshot=parent
                    )
                if child_workspace is None:
                    if session_runtime_cwd is None:
                        return unknown("candidate runtime cwd resolver is unavailable")
                    try:
                        cwd = await session_runtime_cwd(child_id)
                    except Exception as exc:  # noqa: BLE001 — unreadable cwd cannot prove placement.
                        return unknown(
                            f"candidate runtime cwd lookup failed ({type(exc).__name__})"
                        )
                    if not isinstance(cwd, Path) or not cwd.is_absolute():
                        return unknown("candidate runtime cwd could not be proven")
                    child_workspace = str(cwd)
            if child_host != host or child_workspace != workspace:
                return unknown("candidate identity or placement does not match")
            return httpx.Response(200, json={**snapshot, "session_id": child_id})
    except (httpx.HTTPError, RuntimeError, ValueError, TimeoutError) as exc:
        return unknown(f"reconciliation read failed ({type(exc).__name__})")


def _build_session_create_body(
    agent_id: str | None,
    conversation_id: str,
    title: object,
    model: object = None,
    reasoning_effort: object = None,
    placement: _CreatePlacement | None = None,
    speed: object = None,
    permission_tier: str | None = None,
    permission_mode: object = None,
) -> _JsonObject:
    """
    Build the JSON ``POST /v1/sessions`` body for ``sys_session_create``.

    ``parent_session_id`` defaults to ``conversation_id``; independent
    placements remove it before using the gated endpoint. A non-empty ``title``, ``model``, and
    ``reasoning_effort`` are included when provided. The first user message
    is deliberately not part of the create: it is posted as a separate event
    after the work entry is registered, so a fast first turn cannot outrun
    its tracking.

    ``agent_id`` is included only when the caller named one: an omitted
    key (not an explicit ``null``) lets the server take the parent
    project's default agent for the child's host.

    ``model`` and ``reasoning_effort`` are passed through unvalidated:
    this path never resolves the child's harness (the agent is named by
    id and resolved server-side), so neither can be checked against the
    harness's capabilities here. The server validates both against their
    vocabularies at create.

    :param agent_id: The existing agent to launch, e.g. ``"ag_abc123"``,
        or ``None`` to let the server resolve the project default.
    :param conversation_id: The caller's session id — the forced parent.
    :param title: Optional session label; included only when a non-empty
        string.
    :param model: Optional model override, e.g. ``"databricks-glm-5-2"``;
        written as ``model_override`` on the session.
    :param reasoning_effort: Optional reasoning level, e.g. ``"high"``;
        written as ``reasoning_effort`` on the session.
    :param placement: Resolved placement; omitted fields are not sent.
    :param speed: Explicit session speed; the server validates the resolved harness.
    :param permission_mode: Optional native permission mode, e.g.
        ``"approve-for-me"``; the server maps it to the harness's launch args.
    :returns: The JSON request body.
    """
    body: _JsonObject = {
        "parent_session_id": conversation_id,
        **_session_create_fields(
            {
                "title": title,
                "model": model,
                "reasoning_effort": reasoning_effort,
                "permission_mode": permission_mode,
            }
        ),
    }
    if isinstance(agent_id, str) and agent_id:
        body["agent_id"] = agent_id
    if speed is not None:
        body["labels"] = {"omnigent.speed_tier": speed}
    if permission_tier is not None:
        body["permission_tier"] = permission_tier
    if placement is not None:
        if placement.host_id is not None:
            body["host_id"] = placement.host_id
        if placement.workspace is not None:
            body["workspace"] = placement.workspace
        if placement.project_id is not None:
            body["project_id"] = placement.project_id
        if placement.git is not None:
            body["git"] = placement.git
    return body


async def _record_initial_message_outcome(
    server_client: httpx.AsyncClient,
    child_id: str,
    outcome: _JsonObject,
) -> None:
    for attempt in range(3):
        if attempt:
            await asyncio.sleep(_INITIAL_MESSAGE_LABEL_RETRY_DELAY_S)
        try:
            error = await _patch_subagent_label(
                server_client,
                child_id,
                _INITIAL_MESSAGE_LABEL,
                json.dumps(outcome),
            )
        except RuntimeError as exc:
            error = f"{type(exc).__name__}: {exc}"
        if error is None:
            return
    _logger.warning(
        "Failed to record first-message outcome for child=%s status=%s after 3 attempts: %s",
        child_id,
        outcome.get("status"),
        error,
    )


def _project_argument_error(args: _JsonObject, placement: str) -> str | None:
    """
    Check the project a ``sys_session_create`` call names, before any request.

    :param args: Parsed tool arguments; a null ``project_name`` or ``project_id`` is absent.
    :param placement: The requested placement, e.g. ``"same_host"``.
    :returns: A JSON error, or ``None`` when the arguments are usable.
    """
    project_name = args.get("project_name")
    project_id = args.get("project_id")
    if project_name is not None and project_id is not None:
        return json.dumps({"error": "Provide only one of project_name or project_id"})
    for name, value in (("project_name", project_name), ("project_id", project_id)):
        if value is None:
            continue
        if placement == "child" and name == "project_name":
            return json.dumps({"error": f"{name} requires an independent placement"})
        if not isinstance(value, str) or not value.strip():
            return json.dumps({"error": f"{name} must be a nonempty string"})
    return None


async def _add_named_project(
    body: _JsonObject,
    args: _JsonObject,
    server_client: httpx.AsyncClient,
    server_info: _JsonObject,
    headers: dict[str, str],
) -> str | None:
    """
    Add the requested project ID or resolve its name for an independent create.

    Preserve explicit placement options; otherwise null out workspace and git
    so project defaults do not change the requested placement.

    :param body: The orchestrated create body to update.
    :param args: Arguments that passed :func:`_project_argument_error`.
    :param server_client: HTTP client pointed at the Omnigent server.
    :param server_info: The server's ``GET /v1/info`` payload.
    :param headers: The create's headers, sent on a project create so the server checks the caller.
    :returns: A JSON error when the project name can't be used, else ``None``.
    """
    project_name = args.get("project_name")
    project_id = args.get("project_id")
    if project_name is None and project_id is None:
        return None
    # An older nested server refuses another project; refuse before a project is created.
    if (
        server_info.get("sibling_sessions") is True
        and server_info.get("sibling_other_project_standalone") is not True
    ):
        return json.dumps(
            {
                "error": "This server keeps nested agents in this session's project, so it "
                "does not accept project_name; omit it. No session was created."
            }
        )
    try:
        if project_id is None:
            project_id = await _project_id_for_name(
                server_client, str(project_name), headers=headers
            )
    except (httpx.HTTPError, ValueError) as exc:
        return json.dumps(
            {"error": f"Could not resolve project_name: {type(exc).__name__}: {exc}"}
        )
    body["project_id"] = project_id
    body.setdefault("workspace", None)
    body.setdefault("git", None)
    return None


async def _finalize_created_session(
    data: _JsonObject,
    *,
    server_client: httpx.AsyncClient,
    conversation_id: str,
    agent_id: str | None,
    title: object,
    publish_event: Callable[[str, _JsonObject], None] | None,
    message: object = None,
    placement: _CreatePlacement | None = None,
    inherited_host_id: str | None = None,
    timing_started_ns: int | None = None,
) -> str:
    initial_input_id = uuid.uuid4().hex

    def record_timing(stage: str) -> None:
        log_native_input_timing(
            _logger,
            "child_first_input_submit",
            str(data.get("id", "")),
            initial_input_id,
            timing_started_ns,
            stage,
        )

    record_timing("finalization_started")

    async def deliver() -> str:
        try:
            if isinstance(message, str) and message:
                await _patch_subagent_label(
                    server_client,
                    str(data["id"]),
                    _INITIAL_MESSAGE_LABEL,
                    json.dumps({"status": "pending"}),
                    extra_labels={_INITIAL_INPUT_ID_LABEL: initial_input_id},
                )
                record_timing("pending_stamp_finished")
            result = await _complete_created_session(
                data,
                server_client=server_client,
                conversation_id=conversation_id,
                agent_id=agent_id,
                title=title,
                publish_event=publish_event,
                message=message,
                placement=placement,
                inherited_host_id=inherited_host_id,
                initial_input_id=initial_input_id,
                record_timing=record_timing if timing_started_ns is not None else None,
            )
        except Exception as exc:  # noqa: BLE001 - creation succeeded; retain its handle.
            _logger.warning("Created child finalization unsettled: %s", type(exc).__name__)
            result = pending(f"{type(exc).__name__}: {exc}")
        outcome = _string_object_dict(json.loads(result).get("initial_message"))
        if outcome is not None:
            await _record_initial_message_outcome(server_client, str(data["id"]), outcome)
        return result

    def pending(reason: str | None = None) -> str:
        return _pending_created_session(
            data,
            {"agent_id": agent_id, "title": title, "message": message},
            reason,
        )

    task = asyncio.create_task(deliver(), name=f"create-message-{data['id']}")
    _SESSION_CREATE_DELIVERIES.add(task)
    task.add_done_callback(_SESSION_CREATE_DELIVERIES.discard)
    # Caller interruption detaches; delivery retains the message request's lifetime.
    deadline = _SESSION_START_DEADLINE.get()
    remaining = _SESSION_CREATE_FINALIZE_TIMEOUT_S
    if deadline is not None:
        remaining = min(remaining, max(0.0, deadline - time.time()))
    done, _ = await asyncio.wait({task}, timeout=remaining)
    return task.result() if done else pending()


async def _complete_created_session(
    data: _JsonObject,
    *,
    server_client: httpx.AsyncClient,
    conversation_id: str,
    agent_id: str | None,
    title: object,
    publish_event: Callable[[str, _JsonObject], None] | None,
    message: object = None,
    placement: _CreatePlacement | None = None,
    inherited_host_id: str | None = None,
    initial_input_id: str | None = None,
    record_timing: Callable[[str], None] | None = None,
) -> str:
    """
    Register the created child, post its first message, and build the handle.

    Every create that carries a message runs create → register → post: the
    work entry exists before the child can run, so a fast first turn cannot
    race its tracking. A remote child is marked started only after the POST
    is accepted; a failed POST marks the entry failed and is reported
    separately from the successful creation. The handle reports where the child runs (D24):
    ``host_id`` / ``host_name`` / ``workspace`` / ``worktree`` /
    ``git_branch`` / ``harness``.

    :param data: The :class:`SessionResponse` JSON from the create call.
    :param server_client: HTTP client pointed at the Omnigent server.
    :param conversation_id: The caller (parent) session id.
    :param agent_id: The launched agent id, e.g. ``"ag_abc123"``, or the
        server-resolved default.
    :param title: The caller-supplied title (or non-str when absent).
    :param message: The caller-supplied first message (or non-str when absent).
    :param server_client: HTTP client pointed at the Omnigent server.
    :param publish_event: Callback that enqueues an SSE event on the
        caller's outbound queue; ``None`` for in-process callers.
    :param message: Optional first user message to post.
    :param placement: Resolved placement, or ``None`` for the config-path
        create (which keeps the parent's runner).
    :param inherited_host_id: Effective host inherited from the caller,
        used when the child row carries no host of its own.
    :returns: JSON handle with a separate first-message delivery outcome.
    """
    from omnigent.runner import subagent_work as _subagent_work
    from omnigent.server.schemas import SessionCreatedEvent

    child_id = data.get("id")
    if not isinstance(child_id, str) or not child_id:
        return json.dumps({"error": "server did not return child session id"})
    agent_name = data.get("agent_name")
    agent_label = agent_name if isinstance(agent_name, str) and agent_name else "agent"
    label = title if isinstance(title, str) else ""
    _subagent_work.register_child_session(
        child_id,
        parent_session_id=conversation_id,
        title=label,
        tool=agent_label,
        session_name=label,
    )

    meta = await _fetch_session_metadata(server_client, child_id)
    if record_timing is not None:
        record_timing("metadata_read_finished")
    meta_host = _optional_string(meta.get("host_id")) if meta is not None else None
    workspace = _optional_string(meta.get("workspace")) if meta is not None else None
    if workspace is None and placement is not None:
        workspace = placement.workspace
    host_id = (
        meta_host or (placement.host_id if placement is not None else None) or inherited_host_id
    )
    host_name = placement.host_name if placement is not None else None
    if host_name is None and host_id is not None:
        host_name = await _host_name_for(server_client, host_id)
    if record_timing is not None:
        record_timing("host_lookup_finished")
    placement_label = _placement_label(host_name, workspace)
    remote = (
        placement is not None
        and placement.host_id is not None
        and placement.host_id != placement.caller_host_id
    )

    initial_message: _JsonObject | None = None
    if isinstance(message, str) and message:
        # Stamp the dispatch id before the first turn runs, mirroring the
        # by-id send path: restart recovery finds an undrained create-
        # dispatched turn through this label. A failed stamp fails closed:
        # the session exists but nothing was sent, so there is no turn to
        # recover and the caller retries with sys_session_send.
        work_id = _subagent_work.new_subagent_work_id()
        initial_input_id = initial_input_id or uuid.uuid4().hex
        stamp_error = await _patch_subagent_label(
            server_client,
            child_id,
            _subagent_work.SUBAGENT_DISPATCH_ID_LABEL_KEY,
            work_id,
            extra_labels={
                _subagent_work.SUBAGENT_FIRST_INPUT_LABEL_KEY: f"{work_id}:{initial_input_id}"
            },
        )
        if record_timing is not None:
            record_timing("dispatch_stamp_finished")
        if stamp_error is not None:
            initial_message = {
                "status": "failed",
                "error": "dispatch_stamp_failed",
                "detail": stamp_error,
            }
        else:
            _subagent_work.register_subagent_work(
                parent_session_id=conversation_id,
                child_session_id=child_id,
                agent=agent_label,
                title=label,
                work_id=work_id,
                remote=remote,
                host_id=host_id if remote else None,
                placement_label=placement_label,
                registered_by="sys_session_create",
            )
            if record_timing is not None:
                record_timing("registration_finished")
            delivery_unknown = None
            post_payload: _JsonObject = {}
            try:
                post_error = await _post_created_child_message(
                    server_client,
                    child_id,
                    message,
                    remote=remote,
                    input_id=initial_input_id,
                    record_timing=record_timing,
                    post_payload=post_payload,
                )
            except _ChildMessageDeliveryUnknown as exc:
                delivery_unknown = exc
                post_error = None
            if delivery_unknown is not None:
                initial_message = {
                    "status": "pending",
                    "error": "delivery_unknown",
                    "input_id": delivery_unknown.input_id,
                }
            elif post_error is not None:
                from omnigent.entities.subagent_terminal import TerminalEnvelope

                _subagent_work.mark_subagent_work_terminal(
                    child_id,
                    status="failed",
                    output=(
                        f"Error: child session {child_id} was created but its first "
                        f"message could not be delivered: {post_error}"
                    ),
                    terminal=TerminalEnvelope(
                        child_id=child_id,
                        parent_id=conversation_id,
                        event_kind="dispatch_failed",
                        status="failed",
                        error={"code": "child_not_ready", "message": post_error},
                    ),
                )
                initial_message = {
                    "status": "failed",
                    "error": "child_not_ready",
                    "detail": post_error,
                }
            else:
                startup = _string_object_dict(data.get("startup"))
                post_held = post_payload.get("startup_held") is True or (
                    "startup_held" not in post_payload
                    and "forwarded" not in post_payload
                    and "delivery_outcome" not in post_payload
                )
                held = (
                    startup is not None
                    and startup.get("reason") in {"host_load", "pool_full"}
                    and startup.get("status") == "queued"
                    and post_held
                )
                initial_message = (
                    {"status": "queued", "reason": (startup or {}).get("reason")}
                    if held
                    else {"status": "sent"}
                )
                if held:
                    entry = _subagent_work.get_subagent_work(child_id)
                    if entry is not None:
                        entry.startup_hold_observed_at = time.time()
                elif remote:
                    _subagent_work.mark_subagent_work_started(child_id)

    if initial_message is not None and initial_message.get("status") in {"failed", "pending"}:
        initial_message["guidance"] = _UNCONFIRMED_FIRST_TASK_GUIDANCE

    evt = SessionCreatedEvent(
        type="session.created",
        conversation_id=conversation_id,
        child_session_id=child_id,
        agent_id=agent_id,
        parent_session_id=conversation_id,
    )
    if publish_event is not None:
        publish_event(conversation_id, evt.model_dump())
    return json.dumps(
        {
            "conversation_id": child_id,
            "kind": "sub_agent",
            "agent_id": agent_id,
            "agent_name": data.get("agent_name"),
            "title": title if isinstance(title, str) else None,
            "status": data.get("status") or "created",
            "project_id": data.get("project_id"),
            "host_id": host_id,
            "host_name": host_name,
            "workspace": workspace,
            "worktree": _optional_string(meta.get("worktree")) if meta is not None else None,
            "git_branch": _optional_string(meta.get("git_branch")) if meta is not None else None,
            "harness": _optional_string(meta.get("harness")) if meta is not None else None,
            **({"initial_message": initial_message} if initial_message is not None else {}),
            **({"host_load": data["host_load"]} if "host_load" in data else {}),
            **({"startup": data["startup"]} if "startup" in data else {}),
            **(
                {"permission_tier": data["permission_tier"]}
                if data.get("permission_tier") is not None
                else {}
            ),
            **(
                {"permission_tier_source": data["permission_tier_source"]}
                if data.get("permission_tier_source") is not None
                else {}
            ),
            **(
                {"startup_hold": data["startup_hold"]}
                if data.get("startup_hold") is not None
                else {}
            ),
            **({"paused": data["paused"]} if data.get("paused") is not None else {}),
            **({"session_choice": data["session_choice"]} if data.get("session_choice") else {}),
            **({"warnings": data["warnings"]} if data.get("warnings") else {}),
            **({"notes": data["notes"]} if data.get("notes") else {}),
        }
    )


_SESSION_OPEN_ALLOWED_ARGS = frozenset(
    {
        "project",
        "host",
        "agent",
        "model",
        "reasoning_effort",
        "speed",
        "message",
        "from_ref",
        "workspace",
        "branch",
        "wait_for_host",
        "title",
        "work_type",
        "user_named",
        "choice_reason",
        "exclude",
        "differ_from",
    }
)


async def _execute_session_open_tool(
    args: _JsonObject,
    *,
    server_client: httpx.AsyncClient | None,
    conversation_id: str | None,
) -> str:
    """Validate a session-open call and return the server's JSON view.

    The route runs the whole resolver chain (project / host / root / agent /
    directory / rate / create), so the runner only screens the argument
    names and required strings. Worktree creation can take a while, hence
    the longer timeout; the server's JSON — including refusal states — is
    passed through unchanged.

    :param args: Parsed ``sys_session_open`` arguments.
    :param server_client: Runner's server client, or ``None``.
    :param conversation_id: The calling (sender) session id, or ``None``.
    :returns: The server's response text, or a compact error JSON.
    """

    def invalid(message: str) -> str:
        return json.dumps(
            {"error": "invalid_session_open_args", "message": message},
            separators=(",", ":"),
        )

    if server_client is None or conversation_id is None:
        return invalid("session open requires server_client and conversation_id")
    extra = set(args) - _SESSION_OPEN_ALLOWED_ARGS
    if extra:
        return invalid(f"unexpected argument: {sorted(extra)[0]}")
    for key in ("project", "host"):
        value = args.get(key)
        if not isinstance(value, str) or not value:
            return invalid(f"'{key}' must be a non-empty string")
    wait = args.get("wait_for_host")
    if wait is not None and not isinstance(wait, bool):
        return invalid("'wait_for_host' must be a boolean")
    try:
        response = await server_client.post(
            f"/v1/sessions/{conversation_id}/open",
            json=dict(args),
            headers={"x-omnigent-session-choice": "1"},
            timeout=180.0,
        )
    except Exception as exc:  # noqa: BLE001
        return json.dumps(
            {"error": "session_open_failed", "detail": str(exc)}, separators=(",", ":")
        )
    if response.status_code == 409:
        try:
            payload = response.json()
        except ValueError:
            payload = None
        if isinstance(payload, dict) and isinstance(payload.get("detail"), dict):
            detail = payload["detail"]
            code = detail.get("code")
            if isinstance(code, str) and code in _KNOWN_CHOICE_409_CODES:
                return json.dumps(_normalized_choice_refusal(detail), separators=(",", ":"))
    return response.text


def _open_rate_error(resp: httpx.Response) -> str:
    """Render a server 429 refusal as an ``open_rate`` tool error.

    The create route answers a rate refusal with
    ``HTTPException(429, detail=<text>)``, so the human refusal lives under
    ``detail``; a non-JSON body falls back to its text.

    :param resp: The refused ``POST /v1/sessions`` response.
    :returns: A compact JSON error object for the orchestrator.
    """
    detail = resp.text
    try:
        payload = resp.json()
    except ValueError:
        payload = None
    if isinstance(payload, dict) and isinstance(payload.get("detail"), str):
        detail = payload["detail"]
    return json.dumps({"error": "open_rate", "detail": detail})


# Placement arguments accepted by ``sys_session_create``'s agent_id mode.
_PLACEMENT_ARG_KEYS = ("host", "workspace", "project_id", "worktree")


async def _child_session_create_refusal(
    server_client: httpx.AsyncClient,
    conversation_id: str,
    *,
    snapshot: _JsonObject | None = None,
) -> str | None:
    """Return the tool error when the calling session is itself a child (D2).

    Long-lived children are the parent session's job: a child that needs
    workers uses its harness's own sub-agents, or asks its parent with
    ``sys_session_send``. The check reads the caller's snapshot (one
    metadata-only GET when not already at hand) and runs before any create
    POST; nested named sends create through the server route directly, so
    they are unaffected.

    :param server_client: HTTP client pointed at the Omnigent server.
    :param conversation_id: The calling session id.
    :param snapshot: The caller's already-read snapshot, or ``None``.
    :returns: The refusal JSON, ``None`` when the caller is top-level, or a
        retryable ``caller_lookup_failed`` error when the snapshot is
        unreadable — unknown parentage must not grant a create.
    """
    if snapshot is None:
        snapshot = await _session_snapshot(server_client, conversation_id, metadata_only=True)
    if snapshot is None:
        return json.dumps(
            {
                "error": "caller_lookup_failed",
                "message": "could not read the calling session; retry",
            }
        )
    if not _optional_string(snapshot.get("parent_session_id")):
        return None
    return json.dumps(
        {
            "error": "child_session_create_refused",
            "message": (
                "a child session cannot open long-lived child sessions; ask "
                "your parent session (sys_session_send to your parent) — "
                "your own harness subagents are unaffected"
            ),
        }
    )


async def _execute_session_create(
    args: _JsonObject,
    *,
    server_client: httpx.AsyncClient | None,
    conversation_id: str | None,
    publish_event: Callable[[str, _JsonObject], None] | None,
    agent_spec: AgentSpec | None = None,
    runner_workspace: Path | None = None,
    session_runtime_cwd: Callable[[str], Awaitable[Path | None]] | None = None,
    call_id: str | None = None,
) -> str:
    try:
        plan_step = _plan_step_from_args(args)
    except ValueError as exc:
        return json.dumps({"error": f"invalid plan_step: {exc}"})
    progress = _SessionCreateProgress()
    token = _SESSION_START_DEADLINE.set(time.time() + min(300.0, _SESSION_CREATE_TOOL_TIMEOUT_S))
    try:
        async with asyncio.timeout(_SESSION_CREATE_TOOL_TIMEOUT_S):
            output = await _execute_session_create_impl(
                args,
                server_client=server_client,
                conversation_id=conversation_id,
                publish_event=publish_event,
                agent_spec=agent_spec,
                runner_workspace=runner_workspace,
                session_runtime_cwd=session_runtime_cwd,
                progress=progress,
            )
    except TimeoutError:
        if progress.data is not None:
            if args.get("placement", "child") != "child":
                output = json.dumps(
                    {
                        "conversation_id": progress.data.get("id"),
                        "status": "unknown",
                        **_optional_receipt_fields(progress.data),
                        "error": (
                            "Session created; first-task delivery could not be confirmed. "
                            "Inspect this session; do not automatically resend "
                            "or create a replacement."
                        ),
                    }
                )
            else:
                output = _pending_created_session(progress.data, args)
        else:
            output = json.dumps(
                {
                    "status": "unknown",
                    "detail": (
                        "Creation timed out before its id was received; the first task "
                        "was not sent by this call. Inspect sub_agents and use "
                        "sys_session_get_info with a discovered id. Do not automatically "
                        "retry creation or resend the task."
                    ),
                }
            )
    finally:
        _SESSION_START_DEADLINE.reset(token)
    return await _attach_plan_step_dispatch(
        output,
        plan_step=plan_step,
        server_client=server_client,
        conversation_id=conversation_id,
        publish_event=publish_event,
        call_id=call_id,
    )


async def _execute_session_create_impl(
    args: _JsonObject,
    *,
    server_client: httpx.AsyncClient | None,
    conversation_id: str | None,
    publish_event: Callable[[str, _JsonObject], None] | None,
    agent_spec: AgentSpec | None = None,
    runner_workspace: Path | None = None,
    progress: _SessionCreateProgress,
    session_runtime_cwd: Callable[[str], Awaitable[Path | None]] | None = None,
) -> str:
    """
    Create a child or an independent session (``sys_session_create``).

    Two optional modes, split on the provided argument (at most one):

    - ``agent_id`` — spawn from an existing agent via the JSON
      ``POST /v1/sessions`` create.
    - ``config_path`` — upload a NEW agent from local disk (an agent
      config YAML, agent directory, or pre-built ``.tar.gz`` bundle
      inside the caller's working directory) via the multipart
      ``POST /v1/sessions`` create.
    - neither — the JSON create carries no ``agent_id`` key, so the
      server takes the parent project's default agent for the child's
      host (and its model / effort).

    The default placement forces ``parent_session_id`` to the caller.
    Independent placements use the server's gated orchestration endpoint.
    A child inherits the caller's runner (server-side affinity), so an
    initial message starts a turn immediately; it is sent like a by-id
    ``sys_session_send``, so the child's completion reaches the caller's
    inbox and wakes it. Returns a handle
    the orchestrator can monitor (``sys_session_get_history`` /
    ``sys_session_get_info``) or drive (``sys_session_send`` by
    ``conversation_id``) — unlike named-mode send, it does NOT block on
    the child turn.

    Maps a 404 to ``agent_not_found`` and 401/403 to ``access_denied``.

    :param args: Parsed arguments; at most one of ``agent_id`` /
        ``config_path``, ``title`` / ``message`` optional. ``workflow_id`` applies
        to existing/default-agent starts.
    :param server_client: HTTP client pointed at the Omnigent server; ``None``
        returns an error string.
    :param conversation_id: The caller's session id — the forced parent;
        ``None`` returns an error string.
    :param publish_event: SSE publish callback for ``session.created``.
    :param agent_spec: The calling agent's spec, used (with
        ``conversation_id`` / ``runner_workspace``) to resolve the
        os_env cwd that ``config_path`` is read from.
    :param runner_workspace: The runner's workspace dir, authoritative
        for the os_env cwd when present.
    :returns: JSON handle on success; a JSON error object otherwise.
    """
    if server_client is None:
        return json.dumps({"error": "sys_session_create requires server access"})
    if conversation_id is None:
        return json.dumps({"error": "sys_session_create requires a session id"})
    speed = args.get("speed")
    if speed is not None and speed not in ("standard", "fast"):
        return json.dumps({"error": "speed must be standard or fast"})
    agent_id = args.get("agent_id")
    config_path = args.get("config_path")
    has_agent_id = isinstance(agent_id, str) and bool(agent_id)
    has_config_path = isinstance(config_path, str) and bool(config_path)
    if has_agent_id and has_config_path:
        # Fail loud on both: the two modes create different agents, so
        # silently preferring one would mislaunch. Neither is valid and
        # takes the parent project's default agent.
        return json.dumps(
            {
                "error": (
                    "sys_session_create takes at most one of 'agent_id' "
                    "(existing agent) or 'config_path' (new agent from a "
                    "local config); omit both to use the parent project's "
                    "default agent"
                )
            }
        )
    placement_mode = args.get("placement", "child")
    if placement_mode not in ("child", "same_host", "host", "managed"):
        return json.dumps({"error": "placement must be child, same_host, host or managed"})
    permission_tier = args.get("permission_tier")
    if permission_tier is not None:
        import re as _re

        from omnigent.permission_tiers import PERMISSION_TIERS

        valid_tier = isinstance(permission_tier, str) and (
            permission_tier in PERMISSION_TIERS
            or bool(_re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", permission_tier))
        )
        if not valid_tier:
            return json.dumps(
                {
                    "error": (
                        "permission_tier must be ask, plan, accept-edits, auto, omni-auto, or full"
                    )
                }
            )
        if placement_mode != "child" or has_config_path:
            return json.dumps(
                {"error": "permission_tier requires a registered or default child agent"}
            )
    if placement_mode != "child" and has_config_path:
        return json.dumps({"error": "Independent sessions require agent_id"})
    require_work_type = args.get("require_work_type", False)
    if not isinstance(require_work_type, bool):
        return json.dumps({"error": "require_work_type must be a boolean"})
    if require_work_type:
        if has_config_path:
            return json.dumps(
                {
                    "error": "work_type_unsupported",
                    "code": "work_type_unsupported",
                    "message": "require_work_type requires agent selection, not config_path.",
                }
            )
        if placement_mode != "child":
            return json.dumps(
                {
                    "error": "work_type_unsupported",
                    "code": "work_type_unsupported",
                    "message": "require_work_type is supported only for child placement.",
                }
            )
    explicit_placement = {
        key: args[key] for key in ("host_id", "workspace", "git") if args.get(key) is not None
    }
    if placement_mode == "child":
        explicit_placement.pop("workspace", None)
    if explicit_placement and placement_mode != "host":
        return json.dumps({"error": "host_id, workspace and git require placement='host'"})
    if placement_mode == "host":
        if any(
            not isinstance(args.get(key), str) or not str(args[key]).strip()
            for key in ("host_id", "workspace")
        ):
            return json.dumps({"error": "placement='host' requires host_id and workspace"})
        git = args.get("git")
        if git is not None and (
            not isinstance(git, dict)
            or not isinstance(git.get("branch_name"), str)
            or not git["branch_name"].strip()
            or set(git) - {"branch_name", "base_branch"}
            or (
                "base_branch" in git
                and (not isinstance(git["base_branch"], str) or not git["base_branch"].strip())
            )
        ):
            return json.dumps({"error": "git requires branch_name and an optional base_branch"})
    project_error = _project_argument_error(args, placement_mode)
    if project_error is not None:
        return project_error
    message = args.get("message")
    profile_fields = ("sandbox_provider", "sandbox_profile_id", "sandbox_profile_revision")
    selection = {key: args[key] for key in profile_fields if args.get(key) is not None}
    if selection and placement_mode != "managed":
        return json.dumps({"error": "Sandbox profile selection requires placement='managed'"})
    if any(not isinstance(value, str) or not value.strip() for value in selection.values()):
        return json.dumps({"error": "Sandbox selection fields must be nonempty strings"})
    if selection.get("sandbox_profile_revision") and not selection.get("sandbox_profile_id"):
        return json.dumps({"error": "sandbox_profile_revision requires sandbox_profile_id"})
    if placement_mode != "child" and message is not None:
        if (
            not isinstance(message, str)
            or not message.strip()
            or len(message) > SESSION_MESSAGE_MAX_CHARS
        ):
            return json.dumps(
                {
                    "error": "Provide an initial message of "
                    f"1–{SESSION_MESSAGE_MAX_CHARS} characters"
                }
            )
    permission_mode = args.get("permission_mode")
    if permission_mode is not None:
        if not isinstance(permission_mode, str) or not permission_mode.strip():
            return json.dumps({"error": "permission_mode must be a nonempty string"})
        if has_config_path:
            # A new agent's own config sets its permission mode.
            return json.dumps({"error": "permission_mode requires agent_id"})
    workflow_id = args.get("workflow_id")
    if workflow_id is not None:
        if not isinstance(workflow_id, str) or not workflow_id.strip():
            return json.dumps({"error": "workflow_id must be a nonempty string"})
        if has_config_path:
            # The bundled create doesn't copy a workflow's plan into the journal.
            return json.dumps({"error": "workflow_id requires agent_id"})
    if has_config_path:
        # Placement is an agent_id-mode feature: the multipart create carries
        # only the config bundle and keeps the parent's runner, and its
        # metadata schema forbids placement extras, so a placement argument
        # would be silently dropped. Refuse instead.
        placement_given = sorted(key for key in _PLACEMENT_ARG_KEYS if args.get(key) is not None)
        if placement_given:
            return json.dumps(
                {
                    "error": "placement_requires_agent_id",
                    "message": (
                        "sys_session_create placement arguments "
                        f"({', '.join(placement_given)}) are supported only with "
                        "'agent_id'; the 'config_path' create keeps the parent's "
                        "runner and cannot place the child."
                    ),
                }
            )
        if args.get("speed") is not None:
            return json.dumps({"error": "speed requires an existing or default agent"})
        return await _session_create_from_config_path(
            str(config_path),
            args,
            server_client=server_client,
            conversation_id=conversation_id,
            publish_event=publish_event,
            agent_spec=agent_spec,
            runner_workspace=runner_workspace,
            session_runtime_cwd=session_runtime_cwd,
            progress=progress,
        )
    caller_snapshot = await _session_snapshot(server_client, conversation_id, metadata_only=True)
    refusal = await _child_session_create_refusal(
        server_client, conversation_id, snapshot=caller_snapshot
    )
    if refusal is not None:
        return refusal
    if placement_mode == "child":
        placement, placement_error = await _resolve_create_placement(
            args,
            server_client=server_client,
            conversation_id=conversation_id,
            caller_snapshot=caller_snapshot,
            runner_workspace=runner_workspace,
        )
        if placement is None:
            assert placement_error is not None
            return placement_error
    else:
        if args.get("host") is not None or args.get("worktree") is not None:
            return json.dumps(
                {
                    "error": (
                        "Independent placement uses the source host/workspace "
                        "or a managed sandbox; "
                        "child placement fields are unavailable"
                    )
                }
            )
        placement = _CreatePlacement()
    body = _build_session_create_body(
        str(agent_id) if has_agent_id else None,
        conversation_id,
        args.get("title"),
        model=args.get("model"),
        reasoning_effort=args.get("reasoning_effort"),
        placement=placement,
        speed=args.get("speed"),
        permission_tier=cast(str | None, permission_tier),
        permission_mode=permission_mode,
    )
    if workflow_id is not None:
        body["workflow_id"] = workflow_id
    headers: dict[str, str] = dict(_AGENT_CREATE_HEADERS)
    from omnigent.server.permission_tiers import (
        PERMISSION_PROTOCOL_HEADER,
        PERMISSION_PROTOCOL_VERSION,
    )

    headers[PERMISSION_PROTOCOL_HEADER] = PERMISSION_PROTOCOL_VERSION
    headers["x-omnigent-session-choice"] = "1"
    for key in (
        "work_type",
        "require_work_type",
        "user_named",
        "choice_reason",
        "exclude",
        "differ_from",
    ):
        if key in args:
            body[key] = args[key]
    if placement_mode != "child":
        from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER

        body.pop("parent_session_id")
        body.update(explicit_placement)
        # The server validates placement against this bound source.
        headers[ORCHESTRATION_SOURCE_HEADER] = conversation_id
        if placement_mode == "managed":
            body["host_type"] = "managed"
            body.update(selection)
            if message is not None:
                body["initial_input"] = {
                    "type": "message",
                    "data": {"role": "user", "content": [{"type": "input_text", "text": message}]},
                }
        else:
            body.pop("initial_items", None)
    unconfirmed_creation = {
        "error": "Session creation could not be confirmed; "
        "inspect your sessions before creating another. Use sys_session_list's sessions "
        "results, then sys_session_get_info with a discovered session_id; "
        "do not automatically retry",
        "agent_id": agent_id,
        "title": args.get("title"),
    }
    create_requested = False
    try:
        endpoint = "/v1/sessions" if placement_mode == "child" else "/v1/sessions/orchestrated"
        if placement_mode == "host":
            endpoint += "/host"
        host_id = None
        info_data: _JsonObject = {}
        # Independent first tasks are delivered after creation, so check the server's
        # limit first rather than leave a session without its task.
        long_first_task = (
            placement_mode in ("same_host", "host")
            and isinstance(message, str)
            and len(message) > LEGACY_SESSION_MESSAGE_MAX_CHARS
        )
        if (
            placement_mode in ("managed", "host")
            or (placement_mode != "child" and args.get("project_id") is not None)
            or long_first_task
            or args.get("project_name") is not None
            or permission_mode is not None
            or workflow_id is not None
            or require_work_type
        ):
            info = await server_client.get("/v1/info", timeout=_SESSION_CREATE_TIMEOUT)
            info.raise_for_status()
            info_data = info.json()
        if long_first_task:
            server_max_chars = info_data.get("session_message_max_chars")
            if not isinstance(server_max_chars, int) or isinstance(server_max_chars, bool):
                server_max_chars = LEGACY_SESSION_MESSAGE_MAX_CHARS
            if len(str(message)) > server_max_chars:
                return json.dumps(
                    {
                        "error": "This server accepts initial messages of up to "
                        f"{server_max_chars} characters; no session was created"
                    }
                )
        if (
            placement_mode == "host"
            or (placement_mode != "child" and args.get("project_id") is not None)
        ) and info_data.get("scripted_sessions") is not True:
            return json.dumps(
                {
                    "error": "Scripted session options are unavailable on this server; "
                    "no session was created"
                }
            )
        if placement_mode == "host":
            host_id = str(args["host_id"])
            unconfirmed_creation["host_id"] = host_id
        # An older server ignores the field, so the session would quietly start in
        # its agent's default mode instead.
        if (
            permission_mode is not None
            and info_data.get("session_create_permission_modes") is not True
        ):
            return json.dumps(
                {
                    "error": "This Omnigent server can't set a new session's permission_mode; "
                    "no session was created. Omit permission_mode to use the agent's default."
                }
            )
        if workflow_id is not None:
            features = info_data.get("features")
            # With workflows off the server refuses the create as not found,
            # which would read as a missing agent.
            if not isinstance(features, dict) or features.get("workflows") is not True:
                return json.dumps(
                    {"error": "Workflows are disabled on this server; no session was created."}
                )
            # An older server ignores the field, so the session would start without the plan.
            if info_data.get("session_create_workflow_id") is not True:
                return json.dumps(
                    {
                        "error": "This Omnigent server can't start a session as a workflow "
                        "run; no session was created. Omit workflow_id and ask the session "
                        "to load the workflow itself."
                    }
                )
        if require_work_type and info_data.get("session_create_require_work_type") is not True:
            return json.dumps(
                {
                    "error": "work_type_unsupported",
                    "message": (
                        "This Omnigent server does not support require_work_type; "
                        "no session was created."
                    ),
                }
            )
        if placement_mode == "managed":
            if (
                info_data.get("sibling_sessions") is True
                and info_data.get("sibling_session_destinations") == "current_host"
            ):
                return json.dumps(
                    {
                        "error": "Server policy only allows Add nested agent on the current host; "
                        "no session was created."
                    }
                )
            if selection.get("sandbox_profile_id"):
                features = info_data.get("features") if isinstance(info_data, dict) else None
                if not isinstance(features, dict) or features.get("sandbox_profiles") is not True:
                    return json.dumps(
                        {
                            "error": "This server does not advertise sandbox profile support; "
                            "no session was created."
                        }
                    )
            # Sent only when /v1/info reports the server accepts host_id; older servers reject it.
            host_id = (
                uuid.uuid4().hex
                if info_data.get("request_managed_sandbox_host_id") is True
                else None
            )
            if host_id is not None:
                body["host_id"] = host_id
                unconfirmed_creation["host_id"] = host_id
        if placement_mode != "child":
            project_error = await _add_named_project(body, args, server_client, info_data, headers)
            if project_error is not None:
                return project_error
        create_requested = True
        if placement_mode in ("managed", "host"):
            from omnigent.runner.session_requests import post_on_host

            resp = await post_on_host(
                server_client,
                endpoint,
                host_id=host_id,
                json=body,
                headers=headers,
                timeout=_SESSION_CREATE_TIMEOUT,
            )
        else:

            async def post() -> httpx.Response:
                return await server_client.post(
                    endpoint, json=body, headers=headers, timeout=_SESSION_CREATE_TIMEOUT
                )

            if placement_mode == "child":
                created = await _post_child_create(
                    post,
                    body,
                    server_client=server_client,
                    conversation_id=conversation_id,
                    caller_snapshot=caller_snapshot,
                    required_identity_fields=("id",),
                    session_runtime_cwd=session_runtime_cwd,
                )
                if isinstance(created, str):
                    return created
                resp = created
            else:
                resp = await post()
    except Exception as exc:  # noqa: BLE001
        if placement_mode != "child" and create_requested:
            return json.dumps(unconfirmed_creation)
        if placement_mode != "child":
            return json.dumps({"error": f"sys_session_create failed: {exc}"})
        return json.dumps(
            {
                "status": "unknown",
                "detail": f"sys_session_create: {type(exc).__name__}: {exc}",
                "message": "Creation outcome unknown; check sub_agents before retrying.",
            }
        )
    if placement_mode != "child" and (resp.status_code >= 500 or resp.status_code in (408, 429)):
        return json.dumps(unconfirmed_creation)
    if placement_mode in ("same_host", "host"):
        from omnigent.runner.session_requests import is_wrong_replica

        # Host loss can be reported before persistence or during the later launch.
        if is_wrong_replica(resp) or (resp.status_code == 409 and not _is_known_create_409(resp)):
            return json.dumps(unconfirmed_creation)
        if resp.status_code == 409:
            choice_detail = _choice_409_detail(resp)
            if (
                choice_detail is not None
                and choice_detail.get("code") in _F1_LEGACY_PASSTHROUGH_CHOICE_409_CODES
            ):
                normalized = _normalized_choice_refusal(choice_detail)
                return json.dumps(
                    {
                        **{k: v for k, v in normalized.items() if k not in unconfirmed_creation},
                        "choice_refusal": normalized,
                        **unconfirmed_creation,
                    }
                )
    if placement_mode != "child" and resp.status_code in (404, 405):
        return json.dumps(
            {
                "error": "Independent session creation is unavailable on this server "
                "or the agent was not found",
            }
        )
    if resp.status_code == 404:
        return json.dumps({"error": "agent_not_found", "agent_id": agent_id, "detail": resp.text})
    if resp.status_code in (401, 403):
        return json.dumps({"error": "access_denied", "agent_id": agent_id, "detail": resp.text})
    if resp.status_code == 429:
        return _open_rate_error(resp)
    if resp.status_code == 409 and (cap_error := _child_cap_error(resp)) is not None:
        return cap_error
    if resp.status_code == 409:
        try:
            payload = resp.json()
        except ValueError:
            payload = None
        if isinstance(payload, dict):
            err = payload.get("error")
            if isinstance(err, dict) and err.get("code") == "agent_blocked_for_project":
                return json.dumps({"error": err["code"], "message": err.get("message", "")})
            detail = payload.get("detail")
            if isinstance(detail, dict) and detail.get("code") in _KNOWN_CHOICE_409_CODES:
                normalized = _normalized_choice_refusal(detail)
                if detail.get("code") in _F1_LEGACY_PASSTHROUGH_CHOICE_409_CODES:
                    return json.dumps(
                        {
                            **{
                                k: v for k, v in normalized.items() if k not in {"error", "detail"}
                            },
                            "choice_refusal": normalized,
                            "error": f"sys_session_create returned {resp.status_code}",
                            "detail": resp.text,
                        }
                    )
                return json.dumps(normalized)
    if resp.status_code >= 400:
        return json.dumps(
            {"error": f"sys_session_create returned {resp.status_code}", "detail": resp.text}
        )
    try:
        data = resp.json()
        if not isinstance(data, dict):
            raise ValueError("Expected a session object")
    except ValueError:
        if placement_mode != "child":
            return json.dumps(unconfirmed_creation)
        return json.dumps({"error": "server did not return a child session id"})
    if not isinstance(data.get("id"), str) or not data["id"]:
        if placement_mode != "child":
            return json.dumps(unconfirmed_creation)
        return json.dumps({"error": "server did not return a child session id"})
    timing_started_ns = (
        native_input_timing_start() if placement_mode == "child" and args.get("message") else None
    )
    progress.data = data
    # A managed create is addressed to host_id; the session stays there, so cache it now.
    remember_session_host(data["id"], _optional_string(data.get("host_id")) or host_id)
    if placement_mode != "child":
        handle: dict[str, object] = {
            "conversation_id": data["id"],
            "kind": "default",
            "family": data.get("family"),
            "status": data.get("status") or "created",
            "agent_id": data.get("agent_id") or agent_id,
            "title": data.get("title") or args.get("title"),
            **(
                {"permission_tier": data["permission_tier"]}
                if data.get("permission_tier") is not None
                else {}
            ),
            **(
                {"permission_tier_source": data["permission_tier_source"]}
                if data.get("permission_tier_source") is not None
                else {}
            ),
            **_optional_receipt_fields(data),
            **(
                {"choice_source": data["choice_source"]}
                if data.get("choice_source") is not None
                else {}
            ),
            **({"session_choice": data["session_choice"]} if data.get("session_choice") else {}),
            **({"warnings": data["warnings"]} if data.get("warnings") else {}),
            **({"notes": data["notes"]} if data.get("notes") else {}),
            "project_id": data.get("project_id"),
        }
        initial_message = data.get("initial_message")
        if placement_mode in ("same_host", "host") and args.get("message"):
            from omnigent.runner.session_message import execute_message_tool

            initial_message = json.loads(
                await execute_message_tool(
                    {"session_id": data["id"], "message": args["message"]},
                    server_client,
                    conversation_id,
                )
            )
        if isinstance(initial_message, dict):
            handle["initial_message"] = initial_message
            if initial_message.get("error"):
                handle["status"] = "created_initial_message_failed"
                handle["error"] = (
                    f"Session created, but its first task was refused or not confirmed "
                    f"({initial_message['error']}); {_UNCONFIRMED_FIRST_TASK_GUIDANCE}"
                )
        handle["project_name"] = await _project_name_or_none(
            _optional_string(data.get("project_id")), server_client
        )
        return json.dumps(handle)
    return await _finalize_created_session(
        data,
        server_client=server_client,
        conversation_id=conversation_id,
        # Neither-mode creates get the agent the server resolved.
        agent_id=str(agent_id) if has_agent_id else data.get("agent_id"),
        title=args.get("title"),
        message=args.get("message"),
        publish_event=publish_event,
        placement=placement,
        inherited_host_id=placement.caller_host_id,
        timing_started_ns=timing_started_ns,
    )


_BUNDLE_WALK_BENEATH_SUPPORTED = (
    all(fn in os.supports_dir_fd for fn in (os.open, os.stat, os.readlink))
    and os.listdir in os.supports_fd
    and hasattr(os, "O_NOFOLLOW")
    and hasattr(os, "O_DIRECTORY")
)
_BUNDLE_DIR_OPEN_FLAGS = (
    os.O_RDONLY
    | getattr(os, "O_DIRECTORY", 0)
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_CLOEXEC", 0)
)
# O_NONBLOCK keeps a FIFO swapped in after the lstat from hanging the open.
_BUNDLE_FILE_OPEN_FLAGS = (
    os.O_RDONLY
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_NONBLOCK", 0)
    | getattr(os, "O_CLOEXEC", 0)
)


def _bundle_local_agent_source(root: Path, source: Path) -> bytes:
    """
    Build gzipped agent-bundle bytes from a local source path.

    Handles the same source shapes as the CLI bundler: a standalone
    agent YAML file or an agent directory is tarred; any other file
    (e.g. a pre-built ``.tar.gz``) passes through as raw bytes for the
    server's bundle validation to accept or reject.

    Unlike the CLI bundler, no ``${VAR}`` env expansion is performed:
    expanding from the runner process environment would leak runner
    secrets into the uploaded bundle. Configs with unresolved env
    references fail loud in the server's spec validation instead.

    The source is agent-controlled, so no symlink is followed: nested
    links are packed as link members, which the server refuses, and a
    component swapped for a symlink after resolution fails the walk.
    Platforms without ``dir_fd`` traversal retain the legacy bundler and log
    the fallback, matching the fork's allow+log permission baseline.

    :param root: Resolved os_env cwd containing ``source``, e.g.
        ``Path("/work")``.
    :param source: Resolved local agent config YAML, agent directory,
        or bundle file under ``root``, e.g.
        ``Path("/work/.omnigent/agent-configs/helper.yaml")``.
    :returns: Gzipped tarball bytes for the multipart ``bundle`` part.
    :raises OSError: If a component is missing or was swapped for a symlink,
        or the source contains a special file such as a FIFO.
    """
    if not _BUNDLE_WALK_BENEATH_SUPPORTED:
        _logger.warning(
            "Safe directory traversal is unavailable; using legacy local agent bundling "
            "(allow+log permission baseline)"
        )
        return _bundle_local_agent_source_legacy(root, source)
    parts = source.relative_to(root).parts
    name = parts[-1] if parts else "."
    parent_fd = os.open(root, _BUNDLE_DIR_OPEN_FLAGS)
    try:
        for part in parts[:-1]:
            next_fd = os.open(part, _BUNDLE_DIR_OPEN_FLAGS, dir_fd=parent_fd)
            os.close(parent_fd)
            parent_fd = next_fd
        entry = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        if stat.S_ISREG(entry.st_mode) and source.suffix.lower() not in {".yaml", ".yml"}:
            with _open_bundle_file(name, parent_fd) as (handle, _):
                return handle.read()
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tf:
            _add_bundle_entry(
                tf, name, parent_fd, "" if stat.S_ISDIR(entry.st_mode) else source.name
            )
        return buf.getvalue()
    finally:
        os.close(parent_fd)


def _add_bundle_entry(tf: tarfile.TarFile, name: str, dir_fd: int, arcname: str) -> None:
    """
    Add one bundle-source entry to ``tf``, recursing into directories.

    :param tf: Open tarball being written.
    :param name: Entry name relative to ``dir_fd``.
    :param dir_fd: Descriptor of the already-opened parent directory.
    :param arcname: Bundle member name, ``""`` for the root directory,
        e.g. ``"skills/review/SKILL.md"``.
    """
    entry = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    if stat.S_ISLNK(entry.st_mode):
        link = tarfile.TarInfo(arcname)
        link.type = tarfile.SYMTYPE
        link.linkname = os.readlink(name, dir_fd=dir_fd)
        tf.addfile(link)
        return
    if stat.S_ISDIR(entry.st_mode):
        child_dir_fd = os.open(name, _BUNDLE_DIR_OPEN_FLAGS, dir_fd=dir_fd)
        try:
            for child in sorted(os.listdir(child_dir_fd)):
                child_arcname = f"{arcname}/{child}" if arcname else child
                _add_bundle_entry(tf, child, child_dir_fd, child_arcname)
        finally:
            os.close(child_dir_fd)
        return
    if not stat.S_ISREG(entry.st_mode):
        raise OSError(f"agent config contains an unsupported file type: {arcname}")
    with _open_bundle_file(name, dir_fd) as (handle, opened):
        member = tarfile.TarInfo(arcname)
        member.size = opened.st_size
        member.mtime = int(opened.st_mtime)
        member.mode = stat.S_IMODE(opened.st_mode)
        tf.addfile(member, handle)


@contextlib.contextmanager
def _open_bundle_file(name: str, dir_fd: int) -> Iterator[tuple[BinaryIO, os.stat_result]]:
    """
    Open a regular file without following a final symlink.

    :yields: The open file and its ``fstat``, so callers stream the
        verified descriptor instead of reopening the path.
    :raises OSError: If the file is a symlink or not a regular file.
    """
    fd = os.open(name, _BUNDLE_FILE_OPEN_FLAGS, dir_fd=dir_fd)
    with os.fdopen(fd, "rb") as handle:
        opened = os.fstat(handle.fileno())
        if not stat.S_ISREG(opened.st_mode):
            raise OSError(f"agent config contains an unsupported file type: {name}")
        yield handle, opened


def _path_is_link_or_junction(path: Path) -> bool:
    """Whether *path* is a link, junction, or another Windows reparse point."""
    if os.path.islink(path) or path.is_junction():
        return True
    attributes = getattr(os.lstat(path), "st_file_attributes", 0)
    reparse_point = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    return bool(reparse_point and attributes & reparse_point)


def _checked_legacy_entry(workspace: Path, path: Path) -> Path:
    """Resolve one legacy-fallback entry after proving link and workspace safety."""
    if _path_is_link_or_junction(path):
        raise OSError(f"local agent config contains a symlink or junction: {path}")
    resolved = path.resolve(strict=True)
    if not resolved.is_relative_to(workspace):
        raise OSError(f"local agent config escapes the workspace: {path}")
    # An entry can be replaced after these checks and before the subsequent open.
    # That residual race is accepted: the agent errs but is not hostile.
    return resolved


def _add_legacy_bundle_file(tf: tarfile.TarFile, source: Path, arcname: str) -> None:
    """Add one already-checked regular file to the legacy fallback tarball."""
    opened = source.stat()
    member = tarfile.TarInfo(arcname)
    member.size = opened.st_size
    member.mtime = int(opened.st_mtime)
    member.mode = stat.S_IMODE(opened.st_mode)
    with source.open("rb") as handle:
        tf.addfile(member, handle)


def _add_legacy_bundle_tree(
    tf: tarfile.TarFile, workspace: Path, source: Path, arc_root: str = ""
) -> None:
    """Walk a bundle tree without following links or copying through them."""
    for entry in sorted(source.iterdir(), key=lambda item: item.name):
        checked = _checked_legacy_entry(workspace, entry)
        arcname = f"{arc_root}/{entry.name}" if arc_root else entry.name
        if checked.is_dir():
            _add_legacy_bundle_tree(tf, workspace, entry, arcname)
        elif checked.is_file():
            _add_legacy_bundle_file(tf, checked, arcname)
        else:
            raise OSError(f"agent config contains an unsupported file type: {arcname}")


def _bundle_local_agent_source_legacy(root: Path, source: Path) -> bytes:
    """Bundle with explicit containment where descriptor traversal is unavailable."""
    workspace = root.resolve(strict=True)
    checked_source = _checked_legacy_entry(workspace, source)
    if checked_source.is_file() and source.suffix.lower() not in {".yaml", ".yml"}:
        return checked_source.read_bytes()
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        if checked_source.is_dir():
            _add_legacy_bundle_tree(tf, workspace, source)
        elif checked_source.is_file():
            _add_legacy_bundle_file(tf, checked_source, source.name)
        else:
            raise OSError(f"agent config contains an unsupported file type: {source}")
    return buf.getvalue()


async def _bundle_model_override_unsupported(server_client: httpx.AsyncClient) -> str | None:
    """
    Refuse a config_path ``model`` the server cannot store.

    Servers that predate ``session_bundle_model_override`` in ``GET /v1/info``
    reject the field with a bare 400; name the cause instead, and never drop
    the model, which would run the child on the bundle's own.

    :param server_client: HTTP client pointed at the Omnigent server.
    :returns: ``None`` when the server accepts the field; a JSON error otherwise.
    """
    try:
        info = await server_client.get("/v1/info", timeout=30.0)
        info.raise_for_status()
        supported = info.json().get("session_bundle_model_override") is True
    except (httpx.HTTPError, ValueError) as exc:
        return json.dumps({"error": f"sys_session_create could not check server support: {exc}"})
    if supported:
        return None
    return json.dumps(
        {
            "error": "server_too_old",
            "detail": (
                "This server cannot set 'model' on a config_path child. Set "
                "executor.model in the config, create the child by agent_id, "
                "or upgrade the server."
            ),
        }
    )


def _config_path_effort_for_harness(bundle_bytes: bytes, effort: str) -> str:
    """
    Check a config_path ``reasoning_effort`` against the bundled child's harness.

    A known harness with no effort plumbing, or an effort outside its
    vocabulary, is refused instead of stored and dropped at every turn;
    aliases fold to the harness's canonical value. A harness the registry
    cannot classify (e.g. the runtime default) passes through, and launch
    filters it. The check lives at the tool boundary, not the multipart
    endpoint, so direct HTTP creates keep their shared-vocabulary rules.

    :param bundle_bytes: The gzipped bundle about to be uploaded.
    :param effort: The requested effort, e.g. ``"high"``.
    :returns: The effort to send, e.g. ``"xhigh"`` for ``"ultra"`` on codex.
    :raises ValueError: If the bundle's harness cannot use the effort.
    """
    from omnigent.models.model_catalog import spec_harness
    from omnigent.spec import load
    from omnigent.util.reasoning_effort import efforts_for_harness

    try:
        with tempfile.TemporaryDirectory() as tmpdir:
            spec = load(
                bundle_bytes,
                dest=Path(tmpdir) / "agent",
                expand_env=False,
                enforce_handler_allowlist=True,
            )
    except Exception:  # noqa: BLE001 — the server reports an invalid bundle itself.
        return effort
    harness = spec_harness(spec)
    if efforts_for_harness(harness) is None:
        return effort
    return validate_effort_for_harness(effort, harness, allow_codex_persistent=True)


async def _upload_config_bundle(
    config_path: str,
    args: _JsonObject,
    *,
    server_client: httpx.AsyncClient,
    conversation_id: str,
    agent_spec: AgentSpec | None,
    runner_workspace: Path | None,
    session_runtime_cwd: Callable[[str], Awaitable[Path | None]] | None = None,
) -> _JsonObject | str:
    """
    Resolve, bundle, and upload a local agent config as a child session.

    Reads ``config_path`` from the caller's os_env working directory
    (containment-checked, mirroring the ``sys_agent_download`` write
    guard), bundles it, and proxies the multipart
    ``POST /v1/sessions`` create with ``parent_session_id`` forced to
    the caller.

    :param config_path: Caller-supplied path to the agent config YAML,
        agent directory, or ``.tar.gz`` bundle, relative to the os_env
        cwd, e.g. ``".omnigent/agent-configs/helper.yaml"``.
    :param args: Parsed tool arguments; optional ``title``, ``model``
        (sent as ``model_override``) and ``reasoning_effort``.
    :param server_client: HTTP client pointed at the Omnigent server.
    :param conversation_id: The caller's session id — the forced parent.
    :param agent_spec: The calling agent's spec, for os_env resolution.
    :param runner_workspace: The runner workspace, authoritative cwd.
    :returns: The parsed ``CreatedSessionResponse`` dict on success; a
        JSON error string otherwise.
    """
    os_spec = _effective_runner_os_env_spec(agent_spec, conversation_id, runner_workspace)
    assert os_spec.cwd is not None
    resolved_cwd = Path(os_spec.cwd).resolve()
    source = (resolved_cwd / config_path).resolve()
    if not source.is_relative_to(resolved_cwd):
        return json.dumps(
            {"error": "sys_session_create config_path escapes the working directory"}
        )
    if not source.exists():
        return json.dumps({"error": "config_not_found", "config_path": config_path})
    try:
        bundle_bytes = await asyncio.to_thread(_bundle_local_agent_source, resolved_cwd, source)
    except Exception as exc:  # noqa: BLE001 — disk/tar errors become a typed tool error.
        return json.dumps({"error": f"sys_session_create failed to bundle config: {exc}"})

    # A child caller is refused here, after the local path checks (so a bad
    # config_path never pays for a server read) and before the create POST.
    caller_snapshot = await _session_snapshot(server_client, conversation_id, metadata_only=True)
    refusal = await _child_session_create_refusal(
        server_client, conversation_id, snapshot=caller_snapshot
    )
    if refusal is not None:
        return refusal
    for arg_name in ("model", "reasoning_effort"):
        if args.get(arg_name) is not None and not isinstance(args.get(arg_name), str):
            return json.dumps({"error": f"sys_session_create '{arg_name}' must be a string"})
    metadata: _JsonObject = {
        "parent_session_id": conversation_id,
        **_session_create_fields(args),
    }
    effort = metadata.get("reasoning_effort")
    if isinstance(effort, str):
        try:
            metadata["reasoning_effort"] = await asyncio.to_thread(
                _config_path_effort_for_harness, bundle_bytes, effort
            )
        except ValueError as exc:
            return json.dumps({"error": f"sys_session_create invalid 'reasoning_effort': {exc}"})
    if "model_override" in metadata:
        unsupported = await _bundle_model_override_unsupported(server_client)
        if unsupported is not None:
            return unsupported

    from omnigent.server.permission_tiers import (
        PERMISSION_PROTOCOL_HEADER,
        PERMISSION_PROTOCOL_VERSION,
    )

    async def post() -> httpx.Response:
        return await server_client.post(
            "/v1/sessions",
            data={"metadata": json.dumps(metadata)},
            files={"bundle": (f"{source.name}.tar.gz", bundle_bytes, "application/gzip")},
            timeout=_SESSION_CREATE_TIMEOUT,
            headers={
                **_AGENT_CREATE_HEADERS,
                PERMISSION_PROTOCOL_HEADER: PERMISSION_PROTOCOL_VERSION,
            },
        )

    try:
        created = await _post_child_create(
            post,
            metadata,
            server_client=server_client,
            conversation_id=conversation_id,
            caller_snapshot=caller_snapshot,
            required_identity_fields=("session_id", "agent_id"),
            session_runtime_cwd=session_runtime_cwd,
        )
        if isinstance(created, str):
            return created
        resp = created
    except Exception as exc:  # noqa: BLE001
        return json.dumps(
            {
                "status": "unknown",
                "detail": f"sys_session_create: {type(exc).__name__}: {exc}",
                "message": "Creation outcome unknown; check sub_agents before retrying.",
            }
        )
    if resp.status_code in (401, 403):
        return json.dumps(
            {"error": "access_denied", "config_path": config_path, "detail": resp.text}
        )
    if resp.status_code == 429:
        return _open_rate_error(resp)
    if resp.status_code == 409 and (cap_error := _child_cap_error(resp)) is not None:
        return cap_error
    if resp.status_code >= 400:
        return json.dumps(
            {"error": f"sys_session_create returned {resp.status_code}", "detail": resp.text}
        )
    data: _JsonObject = resp.json()
    return data


async def _session_create_from_config_path(
    config_path: str,
    args: _JsonObject,
    *,
    server_client: httpx.AsyncClient,
    conversation_id: str,
    publish_event: Callable[[str, _JsonObject], None] | None,
    agent_spec: AgentSpec | None,
    runner_workspace: Path | None,
    progress: _SessionCreateProgress,
    session_runtime_cwd: Callable[[str], Awaitable[Path | None]] | None = None,
) -> str:
    """
    Bundle-mode ``sys_session_create``: upload a new agent and launch it.

    Delegates the resolve/bundle/upload pipeline to
    :func:`_upload_config_bundle`, validates the server's
    ``CreatedSessionResponse``, and hands the optional first ``message``
    to :func:`_finalize_created_session` (which registers the work entry
    before posting it), returning the orchestrator handle.

    :param config_path: Caller-supplied path to the agent config YAML,
        agent directory, or ``.tar.gz`` bundle, relative to the os_env
        cwd, e.g. ``".omnigent/agent-configs/helper.yaml"``.
    :param args: Parsed tool arguments; optional ``title``, ``message``,
        ``model`` and ``reasoning_effort``.
    :param server_client: HTTP client pointed at the Omnigent server.
    :param conversation_id: The caller's session id — the forced parent.
    :param publish_event: SSE publish callback for ``session.created``.
    :param agent_spec: The calling agent's spec, for os_env resolution.
    :param runner_workspace: The runner workspace, authoritative cwd.
    :returns: JSON handle on success; a JSON error object otherwise.
    """
    data = await _upload_config_bundle(
        config_path,
        args,
        server_client=server_client,
        conversation_id=conversation_id,
        agent_spec=agent_spec,
        runner_workspace=runner_workspace,
        session_runtime_cwd=session_runtime_cwd,
    )
    if isinstance(data, str):
        return data
    timing_started_ns = native_input_timing_start() if args.get("message") else None
    child_session_id = data.get("session_id")
    if not isinstance(child_session_id, str) or not child_session_id:
        return json.dumps({"error": "server did not return a child session id"})
    progress.data = {**data, "id": child_session_id}
    created_agent_id = data.get("agent_id")
    if not isinstance(created_agent_id, str) or not created_agent_id:
        # CreatedSessionResponse.agent_id is a required field — a
        # missing value is a server contract violation, not a
        # recoverable state.
        return json.dumps(
            {
                "error": "server did not return the created agent id",
                "conversation_id": child_session_id,
            }
        )

    return await _finalize_created_session(
        # Adapt the multipart CreatedSessionResponse shape to the
        # session-snapshot keys _finalize_created_session reads.
        {
            "id": child_session_id,
            "agent_name": data.get("agent_name"),
            "status": "created",
            "project_id": data.get("project_id"),
            "warnings": data.get("warnings", []),
            "notes": data.get("notes", []),
        },
        server_client=server_client,
        conversation_id=conversation_id,
        agent_id=created_agent_id,
        title=args.get("title"),
        message=args.get("message"),
        publish_event=publish_event,
        inherited_host_id=await _effective_host_id(
            server_client, conversation_id, metadata_only=True
        ),
        timing_started_ns=timing_started_ns,
    )


async def _execute_web_fetch_tool(
    args: _JsonObject,
    *,
    server_client: httpx.AsyncClient | None,
    conversation_id: str | None,
    agent_spec: AgentSpec | None,
    task_id: str | None,
    publish_event: Callable[[str, _JsonObject], None] | None = None,
    session_inbox: asyncio.Queue[_JsonObject] | None = None,
) -> str:
    """
    Dispatch a ``web_fetch`` tool call.

    Translates the user-facing ``query`` / ``url`` arguments into
    a ``sys_session_send`` invocation against the built-in
    ``__web_researcher`` sub-agent, then delegates to
    :func:`_execute_subagent_tool`. The session name embeds
    ``task_id`` so concurrent ``web_fetch`` calls from the same
    parent don't collide on the
    ``(parent_conversation_id, title)`` unique index that
    ``_execute_subagent_tool`` ultimately exercises via
    ``POST /v1/sessions``.

    :param args: Parsed LLM arguments — ``query`` (required) and
        optional ``url``.
    :param server_client: httpx client pointed at the Omnigent server.
    :param conversation_id: Parent session id,
        e.g. ``"conv_abc123"``.
    :param agent_spec: Parent agent's spec — used by the inner
        ``_execute_subagent_tool`` to resolve the sub-agent.
    :param task_id: Calling task id; used to discriminate parallel
        ``web_fetch`` invocations from the same parent.
    :param session_inbox: Parent inbox queue for delayed sub-agent
        completion delivery.
    :returns: The researcher's findings, or an error string.
    """
    from omnigent.tools.builtins.web_fetch import (
        RESEARCHER_NAME,
        build_web_fetch_prompt,
    )

    query = args.get("query")
    if not query:
        return "Error: 'query' parameter is required."
    url = args.get("url")
    prompt = build_web_fetch_prompt(str(query), str(url) if url else None)

    # Embed task_id so each web_fetch from the same parent gets a
    # distinct child conversation (the server enforces a partial
    # unique index on (parent_conversation_id, title) where
    # title="<tool>:<session>").
    session_name = f"web_fetch_{task_id or 'anon'}"

    return await _execute_subagent_tool(
        {
            "agent": RESEARCHER_NAME,
            "args": prompt,
            "title": session_name,
        },
        server_client=server_client,
        conversation_id=conversation_id,
        agent_spec=agent_spec,
        publish_event=publish_event,
        session_inbox=session_inbox,
    )


def _web_search_config_from_spec(agent_spec: AgentSpec | None) -> dict[str, str]:
    """
    Return the ``web_search`` builtin's config dict from the parent spec.

    Mirrors ``ToolManager._register_builtin_tools``: scans
    ``spec.tools.builtins`` for the entry named ``"web_search"`` and returns
    its ``config`` (``search_provider`` + credentials). Empty dict when the
    builtin is declared as a bare string or absent.

    :param agent_spec: Parent agent's spec, or ``None``.
    :returns: The web_search config dict, e.g.
        ``{"search_provider": "nimble", "api_key": "..."}``.
    """
    if agent_spec is None:
        return {}
    tools = getattr(agent_spec, "tools", None)
    builtins = getattr(tools, "builtins", None) or []
    for entry in builtins:
        if getattr(entry, "name", None) == "web_search":
            return getattr(entry, "config", None) or {}
    return {}


async def _execute_web_search_tool(
    args: _JsonObject,
    *,
    agent_spec: AgentSpec | None,
    conversation_id: str | None = None,
    task_id: str | None = None,
    agent_id: str | None = None,
) -> str:
    """
    Dispatch a ``web_search`` tool call to the spec's configured backend.

    Builds ``WebSearchTool`` from the spec's ``web_search`` builtin config and
    runs its synchronous ``invoke`` off the event loop (the backend makes a
    blocking HTTP call).

    ``llm_provider`` comes from the same helper session setup uses
    (:func:`~omnigent.llms.routing.web_search_native_passthrough_provider`),
    so dispatch preserves the session-setup invariants: on OpenAI
    Responses-compatible harnesses the native ``web_search_preview``
    passthrough is kept (``invoke()`` raises its fence if a function call
    ever reaches this path — defensive, the provider executes server-side);
    every other harness/model runs in function-tool mode.

    :param args: Parsed LLM arguments — ``query`` (required).
    :param agent_spec: Parent agent's spec; carries the web_search config + model.
    :param conversation_id: Parent session id, threaded into the context.
    :param task_id: Calling task id, threaded into the context.
    :param agent_id: Calling agent id, threaded into the context.
    :returns: The formatted search results, or an error string.
    """
    from omnigent.tools.base import ToolContext
    from omnigent.tools.builtins.web_search import WebSearchTool

    config = _web_search_config_from_spec(agent_spec)
    # Same helper as ToolManager._create_web_search, so dispatch and
    # session-setup advertisement cannot drift.
    from omnigent.llms.routing import web_search_native_passthrough_provider

    executor = getattr(agent_spec, "executor", None)
    llm_provider = web_search_native_passthrough_provider(
        getattr(executor, "model", None), getattr(executor, "harness_kind", None)
    )
    tool = WebSearchTool(config=config, llm_provider=llm_provider)
    ctx = ToolContext(
        task_id=task_id or "web_search",
        agent_id=agent_id or "web_search",
        conversation_id=conversation_id,
    )
    return await asyncio.to_thread(tool.invoke, json.dumps(args), ctx)


def _web_read_config_from_spec(agent_spec: AgentSpec | None) -> dict[str, str]:
    """
    Return the ``web_read`` builtin's config dict from the parent spec.

    Mirrors :func:`_web_search_config_from_spec`: scans ``spec.tools.builtins``
    for the entry named ``"web_read"`` and returns its ``config``
    (read_provider + credentials + optional driver). Empty dict when the
    builtin is a bare string or absent.

    :param agent_spec: Parent agent's spec, or ``None``.
    :returns: The web_read config dict, e.g.
        ``{"read_provider": "nimble", "api_key": "..."}``.
    """
    if agent_spec is None:
        return {}
    tools = getattr(agent_spec, "tools", None)
    builtins = getattr(tools, "builtins", None) or []
    for entry in builtins:
        if getattr(entry, "name", None) == "web_read":
            return getattr(entry, "config", None) or {}
    return {}


async def _execute_web_read_tool(
    args: _JsonObject,
    *,
    agent_spec: AgentSpec | None,
    conversation_id: str | None = None,
    task_id: str | None = None,
    agent_id: str | None = None,
) -> str:
    """
    Dispatch a ``web_read`` tool call to the spec's configured backend.

    Builds ``WebReadTool`` from the spec's ``web_read`` builtin config and
    runs its synchronous ``invoke`` off the event loop (the backend makes a
    blocking HTTP call), mirroring :func:`_execute_web_search_tool`.

    :param args: Parsed LLM arguments — ``url`` (required).
    :param agent_spec: Parent agent's spec; carries the web_read config.
    :param conversation_id: Parent session id, threaded into the context.
    :param task_id: Calling task id, threaded into the context.
    :param agent_id: Calling agent id, threaded into the context.
    :returns: The extracted page content, or an error string.
    """
    from omnigent.tools.base import ToolContext
    from omnigent.tools.builtins.web_read import WebReadTool

    config = _web_read_config_from_spec(agent_spec)
    tool = WebReadTool(config=config)
    ctx = ToolContext(
        task_id=task_id or "web_read",
        agent_id=agent_id or "web_read",
        conversation_id=conversation_id,
    )
    return await asyncio.to_thread(tool.invoke, json.dumps(args), ctx)


def _nimble_research_config_from_spec(agent_spec: AgentSpec | None) -> dict[str, str]:
    """
    Return the ``nimble_research`` builtin's config dict from the parent spec.

    Mirrors :func:`_web_search_config_from_spec`: scans ``spec.tools.builtins``
    for the entry named ``"nimble_research"`` and returns its ``config``
    (credentials + agent instance id + polling knobs). Empty dict when the
    builtin is a bare string or absent.

    :param agent_spec: Parent agent's spec, or ``None``.
    :returns: The nimble_research config dict, e.g.
        ``{"api_key": "...", "agent_id": "wsa_..."}``.
    """
    if agent_spec is None:
        return {}
    tools = getattr(agent_spec, "tools", None)
    builtins = getattr(tools, "builtins", None) or []
    for entry in builtins:
        if getattr(entry, "name", None) == "nimble_research":
            return getattr(entry, "config", None) or {}
    return {}


async def _execute_nimble_research_tool(
    args: _JsonObject,
    *,
    agent_spec: AgentSpec | None,
    conversation_id: str | None = None,
    task_id: str | None = None,
    agent_id: str | None = None,
) -> str:
    """
    Dispatch a ``nimble_research`` tool call to Nimble's Agent API v2.

    Builds ``NimbleResearchTool`` from the spec's ``nimble_research`` builtin config
    and runs its synchronous ``invoke`` off the event loop (the backend blocks
    on the start → poll → result lifecycle), mirroring
    :func:`_execute_web_search_tool`.

    :param args: Parsed LLM arguments — ``task`` (required), ``effort`` (optional).
    :param agent_spec: Parent agent's spec; carries the nimble_research config.
    :param conversation_id: Parent session id, threaded into the context.
    :param task_id: Calling task id, threaded into the context.
    :param agent_id: Calling agent id, threaded into the context.
    :returns: The JSON envelope, or an error string.
    """
    from omnigent.tools.base import ToolContext
    from omnigent.tools.builtins.nimble_research import NimbleResearchTool

    config = _nimble_research_config_from_spec(agent_spec)
    tool = NimbleResearchTool(config=config)
    ctx = ToolContext(
        task_id=task_id or "nimble_research",
        agent_id=agent_id or "nimble_research",
        conversation_id=conversation_id,
    )
    return await asyncio.to_thread(tool.invoke, json.dumps(args), ctx)


def _nimble_extract_config_from_spec(agent_spec: AgentSpec | None) -> dict[str, str]:
    """
    Return the ``nimble_extract`` builtin's config dict from the parent spec.

    Mirrors :func:`_nimble_research_config_from_spec`: scans
    ``spec.tools.builtins`` for the entry named ``"nimble_extract"`` and
    returns its ``config`` (credentials + optional template/timeout). Empty
    dict when the builtin is a bare string or absent.

    :param agent_spec: Parent agent's spec, or ``None``.
    :returns: The nimble_extract config dict, e.g.
        ``{"api_key": "...", "template": "google_search"}``.
    """
    if agent_spec is None:
        return {}
    tools = getattr(agent_spec, "tools", None)
    builtins = getattr(tools, "builtins", None) or []
    for entry in builtins:
        if getattr(entry, "name", None) == "nimble_extract":
            return getattr(entry, "config", None) or {}
    return {}


async def _execute_nimble_extract_tool(
    args: _JsonObject,
    *,
    agent_spec: AgentSpec | None,
    conversation_id: str | None = None,
    task_id: str | None = None,
    agent_id: str | None = None,
) -> str:
    """
    Dispatch a ``nimble_extract`` tool call to Nimble's Extract Templates run
    endpoint.

    Builds ``NimbleExtractTool`` from the spec's ``nimble_extract`` builtin
    config and runs its synchronous ``invoke`` off the event loop (the backend
    makes a blocking HTTP call), mirroring :func:`_execute_web_search_tool`.

    :param args: Parsed LLM arguments — ``params`` (required object).
    :param agent_spec: Parent agent's spec; carries the nimble_extract config.
    :param conversation_id: Parent session id, threaded into the context.
    :param task_id: Calling task id, threaded into the context.
    :param agent_id: Calling agent id, threaded into the context.
    :returns: The structured JSON, or an error string.
    """
    from omnigent.tools.base import ToolContext
    from omnigent.tools.builtins.nimble_extract import NimbleExtractTool

    config = _nimble_extract_config_from_spec(agent_spec)
    tool = NimbleExtractTool(config=config)
    ctx = ToolContext(
        task_id=task_id or "nimble_extract",
        agent_id=agent_id or "nimble_extract",
        conversation_id=conversation_id,
    )
    return await asyncio.to_thread(tool.invoke, json.dumps(args), ctx)


def _hindsight_config_from_spec(agent_spec: AgentSpec | None, tool_name: str) -> dict[str, str]:
    """
    Return a Hindsight builtin's config dict from the parent spec.

    Mirrors ``ToolManager._register_builtin_tools``: scans ``spec.tools.builtins``
    for the entry named *tool_name* (e.g. ``"hindsight_recall"``) and returns its
    ``config`` (api_key, bank_id, etc.). Empty dict when declared bare or absent.

    :param agent_spec: Parent agent's spec, or ``None``.
    :param tool_name: The Hindsight tool name to look up.
    :returns: The builtin's config dict.
    """
    if agent_spec is None:
        return {}
    tools = getattr(agent_spec, "tools", None)
    builtins = getattr(tools, "builtins", None) or []
    for entry in builtins:
        if getattr(entry, "name", None) == tool_name:
            return getattr(entry, "config", None) or {}
    return {}


async def _execute_hindsight_tool(
    args: _JsonObject,
    *,
    tool_name: str,
    agent_spec: AgentSpec | None,
    conversation_id: str | None = None,
    task_id: str | None = None,
    agent_id: str | None = None,
) -> str:
    """
    Dispatch a Hindsight memory tool call (retain / recall / reflect).

    Builds the tool from the spec's builtin config and runs its synchronous
    ``invoke`` off the event loop (it makes a blocking HTTP call to Hindsight).
    The bank is resolved inside the tool from ``config.bank_id`` → ``ctx.agent_id``
    → ``ctx.conversation_id``, so the real ``agent_id`` is threaded through here.

    :param args: Parsed LLM arguments (``content`` for retain, ``query`` otherwise).
    :param tool_name: The Hindsight tool name being dispatched.
    :param agent_spec: Parent agent's spec; carries the Hindsight builtin config.
    :param conversation_id: Parent session id, threaded into the context.
    :param task_id: Calling task id, threaded into the context.
    :param agent_id: Calling agent id — the default memory bank.
    :returns: The tool's string result, or an error string.
    """
    from omnigent.tools.base import ToolContext
    from omnigent.tools.builtins import get_builtin_tool

    config = _hindsight_config_from_spec(agent_spec, tool_name)
    tool = get_builtin_tool(tool_name, config)
    if tool is None:
        return f"Hindsight tool {tool_name!r} is not available."
    ctx = ToolContext(
        task_id=task_id or tool_name,
        agent_id=agent_id or tool_name,
        conversation_id=conversation_id,
    )
    return await asyncio.to_thread(tool.invoke, json.dumps(args), ctx)


def _has_subagent(
    sub_agent_name: str,
    agent_spec: AgentSpec | None,
) -> bool:
    """
    Check whether a sub-agent name exists in the parent spec.

    Searches both ``sub_agents`` (AP-style spec) and ``tools``
    dict (omnigent inner loader) for a matching name.

    :param sub_agent_name: Name of the sub-agent, e.g.
        ``"researcher"``.
    :param agent_spec: Parent agent's spec. ``None`` when no
        spec is available.
    :returns: ``True`` if the sub-agent is declared.
    """
    if agent_spec is None:
        return False
    # AP-style spec: sub_agents list, including the synthesized
    # ``__web_researcher``. Routed through the single resolver so the gate
    # and every downstream harness / allowlist lookup agree about whether a
    # name exists (see :func:`_find_subagent_spec`).
    if _find_subagent_spec(sub_agent_name, agent_spec) is not None:
        return True
    # Omnigent inner loader: tools dict with AgentTool entries
    tools = getattr(agent_spec, "tools", None)
    if isinstance(tools, dict) and sub_agent_name in tools:
        return True
    return False


# ── Timer dispatch ─────────────────────────────────────────────
# Long top-level timers are saved by the server, so they survive runner restarts; others
# stay in this runner's memory. Both check arguments with ``validate_timer_set_args``.


def _runner_timer_warning(reason: str) -> str:
    """The agent-facing caveat for a timer kept in this runner's memory, for *reason*."""
    return (
        f"This timer is kept only in this runner's memory: {reason}. It is lost if the "
        "runner stops or restarts before it fires (a crash or update, the host sleeping or "
        "rebooting, or the session moving to another runner), and a firing is skipped if "
        "the server can't be reached at that moment. Until it fires, it keeps the runner "
        "from shutting down when idle."
    )


async def _server_saves_timers(server_client: httpx.AsyncClient) -> bool:
    """Whether the server advertises durable timers; an unreachable one saves none."""
    try:
        info = await server_client.get("/v1/info", timeout=30.0)
        info.raise_for_status()
        return info.json().get("session_timers") is True
    except (httpx.HTTPError, ValueError):
        return False


def _parse_timer_fire_at(raw: object, seconds: float) -> int:
    """Parse an ISO-8601 or epoch ``fire_at`` value, falling back to ``now + seconds``."""
    if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0:
        return raw
    if isinstance(raw, float) and math.isfinite(raw) and raw >= 0:
        return math.ceil(raw)
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
            return max(0, math.ceil(parsed.timestamp()))
        except ValueError:
            pass
    return max(0, math.ceil(time.time() + seconds))


def _timer_dispatch_idempotency_key(call_id: str | None, timer_id: str, suffix: str = "") -> str:
    raw = (
        f"dispatch:timer:{timer_id}{suffix}"
        if not call_id
        else f"dispatch:timer:{call_id}:{timer_id}{suffix}"
    )
    if len(raw) > IDEMPOTENCY_KEY_MAX_CHARS or not raw.isascii():
        return f"dispatch:sha256:{hashlib.sha256(raw.encode()).hexdigest()}"
    return raw


async def _execute_timer_set(
    args: _JsonObject,
    *,
    server_client: httpx.AsyncClient | None = None,
    conversation_id: str | None = None,
    publish_event: Callable[[str, _JsonObject], None] | None = None,
    call_id: str | None = None,
) -> str:
    """
    Set a timer that wakes this session: on the server when it can save it, else here.

    :param args: Parsed arguments. Keys: ``seconds`` (number),
        ``repeat`` (bool, default False), ``note`` (optional str),
        ``plan_step`` (optional str).
    :param server_client: HTTP client pointed at the Omnigent server.
    :param conversation_id: Session the timer wakes, e.g. ``"conv_abc123"``.
    :returns: JSON with ``timer_id``, ``status`` and ``durable``, plus a ``warning`` for a
        timer kept in this runner, or ``{"error"}``.
    """
    validated = validate_timer_set_args(args)
    if isinstance(validated, str):
        return json.dumps({"error": validated})
    try:
        plan_step = _plan_step_from_args(args)
    except ValueError as exc:
        return json.dumps({"error": f"invalid plan_step: {exc}"})
    seconds, repeat, note = validated
    if server_client is None or conversation_id is None:
        return json.dumps({"error": "timer requires server_client and conversation_id"})
    if seconds < DURABLE_TIMER_MIN_SECONDS:
        minutes = DURABLE_TIMER_MIN_SECONDS // 60
        reason = f"timers under {minutes} minutes aren't saved on the server"
    elif not await _server_saves_timers(server_client):
        reason = "this server doesn't save timers, or couldn't be reached to save it"
    else:
        saved = await _save_server_timer(server_client, conversation_id, seconds, repeat, note)
        if "error" in saved:
            return json.dumps(saved)
        if saved.get("durable") is True:
            timer_id = saved.get("timer_id")
            if plan_step is not None and isinstance(timer_id, str) and timer_id:
                fire_at = _parse_timer_fire_at(saved.get("fire_at"), seconds)
                entry, warn = await record_plan_step_wait_dispatch(
                    server_client,
                    conversation_id=conversation_id,
                    step=plan_step,
                    content={
                        "wait_kind": "timer",
                        "timer_id": timer_id,
                        "fire_at": fire_at,
                        "repeat": repeat,
                        "durable": True,
                    },
                    idempotency_key=_timer_dispatch_idempotency_key(call_id, timer_id),
                    publish_event=publish_event,
                )
                if entry is not None:
                    saved["plan_step"] = plan_step
                if warn is not None:
                    saved["plan_step_link_warning"] = warn
            if "possible_duplicate_id" not in saved:
                if duplicate_id := _find_runner_timer_duplicate(
                    conversation_id, seconds, repeat, note
                ):
                    saved["possible_duplicate_id"] = duplicate_id
            return json.dumps(saved)
        reason = str(saved.get("reason") or "the server didn't save it")
    payload = _set_runner_timer(
        conversation_id,
        server_client,
        seconds,
        repeat,
        note,
        reason,
        plan_step=plan_step,
        publish_event=publish_event,
    )
    if (
        seconds < DURABLE_TIMER_MIN_SECONDS
        and note
        and note.strip()
        and "possible_duplicate_id" not in payload
    ):
        if duplicate_id := await _find_saved_timer_by_note(
            server_client, conversation_id, seconds, note
        ):
            payload["possible_duplicate_id"] = duplicate_id
    if plan_step is None:
        return json.dumps(payload)
    timer_id = payload.get("timer_id")
    if isinstance(timer_id, str) and timer_id:
        fire_at = max(0, math.ceil(time.time() + seconds))
        entry, warn = await record_plan_step_wait_dispatch(
            server_client,
            conversation_id=conversation_id,
            step=plan_step,
            content={
                "wait_kind": "timer",
                "timer_id": timer_id,
                "fire_at": fire_at,
                "repeat": repeat,
                "durable": False,
            },
            idempotency_key=_timer_dispatch_idempotency_key(call_id, timer_id),
            publish_event=publish_event,
        )
        if entry is not None:
            payload["plan_step"] = plan_step
        if warn is not None:
            payload["plan_step_link_warning"] = warn
    return json.dumps(payload)


async def _save_server_timer(
    server_client: httpx.AsyncClient,
    conversation_id: str,
    seconds: float,
    repeat: bool,
    note: str | None,
) -> _JsonObject:
    """
    Ask the server to save the timer.

    :returns: The server's reply: ``durable`` true with the saved timer, or ``durable``
        false with the ``reason`` it keeps none for this session; else ``{"error"}``.
    """
    try:
        resp = await server_client.post(
            f"{_session_url(conversation_id)}/timers",
            json={"seconds": seconds, "repeat": repeat, "note": note},
            timeout=30.0,
        )
        if resp.status_code < 400:
            return resp.json()
    except (httpx.HTTPError, ValueError) as exc:
        # The server may have saved the timer before its reply was lost.
        return {"error": f"sys_timer_set failed ({exc}); the timer may still have been set"}
    error = f"server returned {resp.status_code}"
    if resp.status_code >= 500:
        # A gateway can answer 502 or 504 after the server saved the timer.
        error += "; the timer may still have been set"
    return {"error": error, "details": resp.text[:1000]}


def _find_runner_timer_duplicate(
    conversation_id: str, seconds: float, repeat: bool, note: str | None
) -> str | None:
    from omnigent.runner import app as _app

    for timer_id, task in _app._session_timers.get(conversation_id, {}).items():
        schedule = _app._timer_schedules.get(timer_id)
        if (
            not task.done()
            and schedule is not None
            and (
                (note and note.strip() and schedule["note"] == note)
                or (schedule["seconds"] == seconds and schedule["repeat"] is repeat)
            )
        ):
            return timer_id
    return None


async def _find_saved_timer_by_note(
    server_client: httpx.AsyncClient, conversation_id: str, seconds: float, note: str
) -> str | None:
    """Check an advisory hint without making an older or offline server block the timer."""
    try:
        async with asyncio.timeout(1):
            response = await server_client.post(
                f"{_session_url(conversation_id)}/timers/duplicate-hint",
                json={"seconds": seconds, "note": note},
                timeout=1.0,
            )
            response.raise_for_status()
            payload = _string_object_dict(response.json())
    except (TimeoutError, httpx.HTTPError, ValueError):
        return None
    return _optional_string(payload.get("possible_duplicate_id")) if payload is not None else None


def _set_runner_timer(
    conversation_id: str,
    server_client: httpx.AsyncClient,
    seconds: float,
    repeat: bool,
    note: str | None,
    reason: str,
    *,
    plan_step: str | None = None,
    publish_event: Callable[[str, _JsonObject], None] | None = None,
) -> _JsonObject:
    """
    Start a timer in this runner's memory, which posts its wake to the session.

    :param reason: Why the server isn't keeping it, e.g. ``"this server doesn't save
        timers"``; the result's ``warning`` names it.
    :returns: Result with ``timer_id``, ``status``, ``durable`` false and the ``warning``.
    """
    from omnigent.runner import app as _app

    duplicate_id = _find_runner_timer_duplicate(conversation_id, seconds, repeat, note)
    timer_id = f"timer_{uuid.uuid4().hex}"
    if plan_step is not None:
        _app.record_timer_plan_step(timer_id, plan_step, conversation_id=conversation_id)
    task = asyncio.create_task(
        _timer_loop(
            timer_id=timer_id,
            conversation_id=conversation_id,
            seconds=seconds,
            repeat=repeat,
            note=note,
            server_client=server_client,
            plan_step=plan_step,
            publish_event=publish_event,
        ),
        name=f"timer-{timer_id}",
    )
    _app.register_timer(conversation_id, timer_id, task)
    # Two immediate tool calls can run before the first timer coroutine starts.
    _app.record_timer_schedule(timer_id, seconds=seconds, repeat=repeat, note=note)

    def discard_unstarted_timer(_task: asyncio.Task[None]) -> None:
        if timer_id in _app._timer_schedules:
            holder = _app.timer_session(timer_id, conversation_id)
            _app.unregister_timer(holder, timer_id)

    task.add_done_callback(discard_unstarted_timer)
    return {
        "timer_id": timer_id,
        "status": "scheduled",
        "durable": False,
        "warning": _runner_timer_warning(reason),
        "seconds": seconds,
        "repeat": repeat,
        "note": note,
        **({"possible_duplicate_id": duplicate_id} if duplicate_id is not None else {}),
    }


# Delays before each timer firing retry (4 retries after the first
# attempt). Only a request that never reached the server is retried: a
# refused connection (ConnectError, nothing sent). Every HTTP status is a
# server answer — a 502 in particular can be the server's native
# forwarding path reporting a runner response lost after acceptance — and
# so is a lost response (RemoteProtocolError), a timeout, or a 4xx; those
# may mean the firing already landed, so re-posting could double-fire it.
_TIMER_FIRE_RETRY_DELAYS_S: tuple[float, ...] = (2.0, 5.0, 10.0, 30.0)


async def _settle_timer_holder(
    timer_id: str,
    session_id: str,
    *,
    origin: str,
    server_client: httpx.AsyncClient,
) -> tuple[str, str]:
    """
    Settle which session a due timer fires into and that session's state.

    A committed handover can move the timer while a check is in flight, so a
    check counts only for the holder it asked about.

    :param timer_id: Timer identifier, e.g. ``"timer_a1b2..."``.
    :param session_id: The holder last fired into.
    :param origin: Session the timer was set in; only a moved timer reports
        a holder whose snapshot answers 404.
    :param server_client: httpx client for the archive check.
    :returns: ``(holder, state)``; state is ``"archived"``, ``"missing"`` or ``"ok"``.
    """
    from omnigent.runner import app as _app

    holder = _app.timer_session(timer_id, session_id)
    while True:
        archived = await flows.session_lineage_archived(
            server_client, holder, report_missing=holder != origin
        )
        current = _app.timer_session(timer_id, holder)
        if current == holder:
            if archived:
                return holder, "archived"
            return holder, "missing" if archived is None else "ok"
        holder = current


async def _timer_loop(
    *,
    timer_id: str,
    conversation_id: str,
    seconds: float,
    repeat: bool,
    note: str | None,
    server_client: httpx.AsyncClient,
    plan_step: str | None = None,
    publish_event: Callable[[str, _JsonObject], None] | None = None,
) -> None:
    """
    Background loop: sleep then fire timer notifications.

    :param timer_id: Unique timer id, e.g. ``"timer_a1b2..."``.
    :param conversation_id: Session the timer was set in; it fires into the
        session holding it, which a handover may change.
    :param seconds: Delay between firings.
    :param repeat: Loop indefinitely when True.
    :param note: Optional note echoed in firing text.
    :param server_client: httpx client for persistence.
    """
    from omnigent.runner import app as _app

    origin = conversation_id
    missing_holder: str | None = None
    deferred_fire = False
    settlement_outcome: str | None = None
    tick = 0
    refresh_interval_s = max(seconds, 10.0)
    next_refresh_at = time.monotonic() + refresh_interval_s
    try:
        while True:
            _app.record_timer_schedule(timer_id, seconds=seconds, repeat=repeat, note=note)
            if tick > 0 and repeat and not deferred_fire and plan_step is not None:
                now_mono = time.monotonic()
                if seconds >= 10.0 or now_mono >= next_refresh_at:
                    next_refresh_at = now_mono + refresh_interval_s
                    await record_plan_step_wait_dispatch(
                        server_client,
                        conversation_id=origin,
                        step=plan_step,
                        content={
                            "wait_kind": "timer",
                            "timer_id": timer_id,
                            "fire_at": max(0, math.ceil(time.time() + seconds)),
                            "repeat": True,
                            "durable": False,
                        },
                        idempotency_key=_timer_dispatch_idempotency_key(
                            None, timer_id, f":tick:{tick}"
                        ),
                        publish_event=publish_event,
                    )
            await asyncio.sleep(2.0 if deferred_fire else seconds)
            conversation_id, state = await _settle_timer_holder(
                timer_id, conversation_id, origin=origin, server_client=server_client
            )
            # D5: the session or an ancestor archived ends the schedule
            # before its next wake; the finally below drops the registry
            # entry.
            if state == "archived":
                settlement_outcome = "cancelled"
                break
            # A moved timer ends once its holder answers 404 on two ticks in a row.
            if state == "missing" and missing_holder == conversation_id:
                settlement_outcome = "cancelled"
                break
            missing_holder = conversation_id if state == "missing" else None
            deferred_fire = False
            text = f"[System: timer {timer_id} fired]"
            if note:
                text += f"\nnote: {note!r}"
            # Retry only requests that never reached the server — a refused
            # connection (ConnectError) — up to ``_TIMER_FIRE_RETRY_DELAYS_S``
            # waits. Every HTTP status (502/503 included: the server's own
            # forwarding can turn a lost-after-acceptance runner response
            # into one), a lost response, a timeout or a 4xx ends in the
            # warning below without a retry because the server may already
            # have accepted (or refused) the firing.
            for retry_delay_s in (*_TIMER_FIRE_RETRY_DELAYS_S, None):
                try:
                    resp = await server_client.post(
                        f"{_session_url(conversation_id)}/events",
                        json={
                            "type": "message",
                            "data": {
                                "role": "user",
                                "is_meta": True,
                                "content": [{"type": "input_text", "text": text}],
                            },
                        },
                        timeout=30.0,
                    )
                    # httpx does not raise on 4xx/5xx by default; any error
                    # status is a delivery failure below, never a retry.
                    resp.raise_for_status()
                    if resp.status_code == 202 and resp.headers.get("content-type", "").startswith(
                        "application/json"
                    ):
                        receipt = resp.json()
                        disposition = (
                            receipt.get("timer_delivery") if isinstance(receipt, dict) else None
                        )
                        if disposition == "dropped":
                            settlement_outcome = "cancelled"
                            return
                        # A held firing was explicitly refused before any delivery.
                        deferred_fire = disposition == "held"
                except httpx.ConnectError:
                    # No connection was established, so the firing
                    # certainly did not land and a retry cannot double it.
                    if retry_delay_s is not None:
                        await asyncio.sleep(retry_delay_s)
                        # Nothing was sent: a handover during the wait moves the retry.
                        holder = _app.timer_session(timer_id, conversation_id)
                        if holder != conversation_id:
                            conversation_id, state = await _settle_timer_holder(
                                timer_id, holder, origin=origin, server_client=server_client
                            )
                            if state == "archived":
                                settlement_outcome = "cancelled"
                                break
                            if state == "ok":
                                missing_holder = None
                        continue
                    _logger.warning(
                        "Timer %s firing persist failed for %s",
                        timer_id,
                        conversation_id,
                        exc_info=True,
                        extra={"session_id": conversation_id},
                    )
                except (httpx.HTTPError, ValueError, TimeoutError):
                    _logger.warning(
                        "Timer %s firing persist failed for %s",
                        timer_id,
                        conversation_id,
                        exc_info=True,
                        extra={"session_id": conversation_id},
                    )
                break
            if settlement_outcome is not None:
                break
            if not repeat and not deferred_fire:
                settlement_outcome = "fired"
                break
            tick += 1
    except asyncio.CancelledError:
        return
    finally:
        _app.unregister_timer(_app.timer_session(timer_id, conversation_id), timer_id)
        if plan_step is not None and settlement_outcome is not None:
            await record_plan_step_dispatch_result(
                server_client,
                conversation_id=origin,
                step=plan_step,
                timer_id=timer_id,
                outcome=settlement_outcome,
                idempotency_key=f"dispatch-result:timer:{timer_id}:{settlement_outcome}",
                publish_event=publish_event,
            )


async def _execute_flow_tool(
    tool_name: str,
    args: _JsonObject,
    *,
    server_client: httpx.AsyncClient | None,
    conversation_id: str | None,
    **context: object,
) -> str:
    """
    Dispatch ``sys_flow_start`` / ``sys_flow_list`` / ``sys_flow_cancel``.

    :param tool_name: One of :data:`_FLOW_TOOLS`.
    :param args: Parsed tool arguments.
    :param server_client: httpx client for settings reads, policy checks and
        the end wake.
    :param conversation_id: Calling session, e.g. ``"conv_abc123"``.
    :param context: The remaining ``execute_tool`` keyword arguments, captured
        into :class:`~omnigent.runner.flows.FlowContext` for the flow's steps.
    :returns: JSON tool output.
    """
    if conversation_id is None:
        return json.dumps({"error": f"{tool_name} requires a conversation context"})
    if tool_name == "sys_flow_list":
        return flows.list_flows(conversation_id)
    if tool_name == "sys_flow_cancel":
        flow_id = args.get("flow_id")
        if not isinstance(flow_id, str) or not flow_id:
            return json.dumps({"error": "flow_id is required"})
        return await flows.cancel_flow(conversation_id, flow_id)
    plan = validate_flow_start_args(args)
    if isinstance(plan, str):
        return json.dumps({"error": plan})
    if server_client is None:
        return json.dumps({"error": "sys_flow_start requires server_client"})
    ctx = flows.FlowContext(
        server_client=server_client,
        conversation_id=conversation_id,
        **context,  # type: ignore[arg-type]
    )
    return await flows.start_flow(plan, ctx)


async def _execute_timer_cancel(
    args: _JsonObject,
    *,
    server_client: httpx.AsyncClient | None = None,
    conversation_id: str | None = None,
    publish_event: Callable[[str, _JsonObject], None] | None = None,
    call_id: str | None = None,
) -> str:
    """
    Cancel one of this session's timers by ``timer_id``: this runner's own, or the server's.

    :param args: Parsed arguments with ``timer_id`` (string).
    :param server_client: HTTP client pointed at the Omnigent server.
    :param conversation_id: Session the timer belongs to.
    :returns: JSON with ``status`` ``"cancelled"`` or ``"not_found"``, or ``{"error"}``.
    """
    from omnigent.runner import app as _app

    del call_id
    timer_id = args.get("timer_id")
    if not isinstance(timer_id, str) or not timer_id:
        return json.dumps({"error": "timer_id is required"})
    if conversation_id is None:
        return json.dumps({"error": "timer_cancel requires conversation_id"})
    binding = _app.timer_plan_step_binding(timer_id)
    if _app.cancel_timer(conversation_id, timer_id):
        if binding is not None and server_client is not None:
            origin_session_id, plan_step = binding
            await record_plan_step_dispatch_result(
                server_client,
                conversation_id=origin_session_id,
                step=plan_step,
                timer_id=timer_id,
                outcome="cancelled",
                idempotency_key=f"dispatch-result:timer:{timer_id}:cancelled",
                publish_event=publish_event,
            )
        return json.dumps({"timer_id": timer_id, "status": "cancelled"})
    if server_client is None or not _SCHEDULED_TASK_ID_RE.fullmatch(timer_id):
        return json.dumps({"timer_id": timer_id, "status": "not_found"})
    try:
        resp = await server_client.delete(
            f"{_session_url(conversation_id)}/timers/{timer_id}", timeout=30.0
        )
    except httpx.HTTPError as exc:
        return json.dumps({"error": f"sys_timer_cancel failed: {exc}"})
    if resp.status_code == 404:
        return json.dumps({"timer_id": timer_id, "status": "not_found"})
    if resp.status_code >= 400:
        return json.dumps(
            {"error": f"server returned {resp.status_code}", "details": resp.text[:1000]}
        )
    return json.dumps(resp.json())


async def _execute_comment_tool(
    tool_name: str,
    arguments: str,
    *,
    conversation_id: str | None,
    server_client: httpx.AsyncClient | None,
) -> str:
    """
    Runner-local handler for ``list_comments`` and ``update_comment``.

    The runner is a separate subprocess from the Omnigent server and has no
    in-process ``CommentStore``. This handler uses ``server_client`` to
    call the Omnigent server's REST API (``GET/PATCH
    /v1/sessions/{id}/comments``), following the same pattern as the
    file tools.

    :param tool_name: ``"list_comments"`` or ``"update_comment"``.
    :param arguments: JSON-encoded arguments string from the LLM.
    :param conversation_id: Current session id, e.g.
        ``"conv_abc123"``. Required for per-session comment scoping.
    :param server_client: HTTP client pointed at the Omnigent server.
        ``None`` if unavailable (returns an error string).
    :returns: Tool output JSON string.
    """
    if server_client is None:
        return json.dumps({"error": f"{tool_name} requires server access"})
    if conversation_id is None:
        return json.dumps({"error": f"{tool_name} requires a session id"})

    try:
        args: _JsonObject = json.loads(arguments) if arguments.strip() else {}
    except json.JSONDecodeError:
        return json.dumps({"error": f"{tool_name}: malformed JSON arguments"})
    base = f"{_session_url(conversation_id)}/comments"

    if tool_name == ListCommentsTool.name():
        params: dict[str, str] = {}
        path = args.get("path")
        if isinstance(path, str) and path:
            params["path"] = path
        try:
            resp = await server_client.get(base, params=params, timeout=30.0)
            if resp.status_code != 200:
                return json.dumps({"error": f"list_comments returned {resp.status_code}"})
            all_comments: list[_JsonObject] = resp.json()
        except Exception as exc:  # noqa: BLE001
            return json.dumps({"error": f"list_comments failed: {exc}"})
        # The server's GET endpoint only supports ?path= filtering;
        # apply status filter client-side.
        status_filter = _optional_string(args.get("status"))
        if status_filter is not None:
            all_comments = [c for c in all_comments if c.get("status") == status_filter]
        return json.dumps({"comments": all_comments})

    # update_comment
    comment_id = _optional_string(args.get("comment_id"))
    status = _optional_string(args.get("status"))
    if not comment_id:
        return json.dumps({"error": "missing required argument: comment_id"})
    if not status:
        return json.dumps({"error": "missing required argument: status"})
    _valid_statuses = {"draft", "addressed"}
    if status not in _valid_statuses:
        return json.dumps(
            {"error": f"invalid status {status!r}; must be one of {sorted(_valid_statuses)}"}
        )
    try:
        resp = await server_client.patch(
            f"{base}/{_route_identifier(comment_id, 'Comment')}",
            json={"status": status},
            timeout=30.0,
        )
        if resp.status_code == 404:
            return json.dumps({"error": f"comment not found: {comment_id}"})
        if resp.status_code != 200:
            return json.dumps({"error": f"update_comment returned {resp.status_code}"})
        return json.dumps({"comment": resp.json()})
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"error": f"update_comment failed: {exc}"})


async def _execute_browser_tool(
    tool_name: str,
    args: _JsonObject,
    *,
    server_client: httpx.AsyncClient | None,
    conversation_id: str | None,
) -> str:
    """
    Runner-local handler for the ``browser_*`` embedded-browser tools.

    Does the blocking round-trip that drives the Omnigent desktop app's
    embedded browser: POST ``/v1/sessions/{conversation_id}/browser/
    action_request`` with ``{action, args}`` (where ``action`` is the
    tool name minus the ``browser_`` prefix) and return the server's JSON
    response as the tool output, preserving screenshots as native images.
    The server parks a Future,
    publishes ``browser.action_request`` on the session stream, and
    resolves the Future when the winning renderer POSTs the action
    result — so this POST stays open until the action completes or the
    server's 30s browser-action await elapses.

    Mirrors the ask-gate ``server_client.post`` pattern in
    ``_execute_subagent_tool`` (with a much shorter read budget — see
    ``_BROWSER_ACTION_TIMEOUT``). On the runner-side read timeout
    (should not fire before the server returns its own clean timeout JSON,
    since read(60) > server await(30)), returns the same timeout-error JSON
    so the LLM always sees a clean tool error rather than an exception.

    :param tool_name: The browser tool name, e.g. ``"browser_navigate"``.
    :param args: Parsed tool arguments from the LLM, e.g.
        ``{"url": "https://example.com"}``.
    :param server_client: HTTP client pointed at the Omnigent server.
    :param conversation_id: Current session id, e.g. ``"conv_abc123"``.
    :returns: The server action-result JSON string, or a timeout/error JSON.
    """
    if server_client is None:
        return json.dumps({"error": f"{tool_name} requires server access"})
    if conversation_id is None:
        return json.dumps({"error": f"{tool_name} requires a session id"})

    # Strip the ``browser_`` prefix so the wire ``action`` matches the
    # frozen contract (navigate / snapshot / click / type / screenshot).
    action = tool_name[len("browser_") :]
    try:
        resp = await server_client.post(
            f"{_session_url(conversation_id)}/browser/action_request",
            json={"action": action, "args": args},
            timeout=_BROWSER_ACTION_TIMEOUT,
        )
    except httpx.ReadTimeout:
        # The server should return its own clean timeout JSON well before this
        # fires (read(60) > server await(30)); this is the belt-and-suspenders
        # path if the server itself stalls.
        return _BROWSER_TIMEOUT_ERROR
    except (httpx.HTTPError, ValueError) as exc:
        return json.dumps({"error": f"{tool_name} failed: {type(exc).__name__}: {exc}"})
    if resp.status_code >= 400:
        return json.dumps({"error": f"{tool_name} returned {resp.status_code}: {resp.text[:200]}"})
    if tool_name == "browser_screenshot":
        return _browser_screenshot_output(resp.text)
    return resp.text


async def _open_in_panel_via_rest(
    args: _JsonObject,
    conversation_id: str | None,
    server_client: httpx.AsyncClient | None,
) -> str:
    """Ask the web UI to open a file in the preview panel.

    Posts to the server's artifacts/open route, which publishes
    ``artifact.open_request`` on the session stream and answers with the
    number of subscribed clients the event reached. Every failure becomes a
    tool-result envelope so a missing route or unavailable server cannot
    abort the harness session. The result carries no artifact URL — each
    client mints its own link with its own authorization.
    """
    if server_client is None:
        return json.dumps({"error": "open_in_panel requires server access"})
    if conversation_id is None:
        return json.dumps({"error": "open_in_panel requires a session id"})
    path = args.get("path")
    if not isinstance(path, str) or not path:
        return json.dumps({"error": "open_in_panel requires a string 'path'"})
    body: _JsonObject = {"path": path}
    if path.startswith("/"):
        # A leading slash marks an absolute host path. The wire form strips it
        # and names the base out of band, the same contract the mint route uses.
        body = {"path": path.lstrip("/"), "base": "host"}
    try:
        response = await server_client.post(
            f"/v1/sessions/{conversation_id}/artifacts/open",
            json=body,
            timeout=30.0,
        )
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"error": f"open_in_panel failed: {type(exc).__name__}: {exc}"})
    if response.status_code >= 400:
        return json.dumps(
            {
                "error": f"open_in_panel returned {response.status_code}",
                "detail": response.text[:200],
            }
        )
    try:
        payload = response.json()
    except ValueError as exc:
        return json.dumps({"error": f"open_in_panel returned invalid JSON: {exc}"})
    if not isinstance(payload, dict):
        return json.dumps({"error": "open_in_panel returned a non-object response"})
    viewers = payload.get("viewers")
    if not isinstance(viewers, int) or isinstance(viewers, bool) or viewers < 0:
        return json.dumps({"error": "open_in_panel response omitted the viewer count"})
    return json.dumps(
        {
            "status": "sent_unconfirmed" if viewers else "not_delivered",
            "path": path,
            "subscribers": viewers,
            "message": (
                "Open request sent to subscribed session streams; display is not confirmed. "
                "A connected stream may be in the background. Select the session to view "
                "a deferred request; navigation can be declined or file loading can fail."
                if viewers
                else "No session streams subscribed. The request was not delivered live "
                "and will not open automatically. On supported servers, check Files > "
                "Session documents. Retry with the session open only for immediate display."
            ),
        }
    )


async def _request_secret_via_rest(
    args: _JsonObject,
    conversation_id: str | None,
    server_client: httpx.AsyncClient | None,
    call_id: str | None,
    credential_turn: tuple[str, int, str | None] | None,
) -> str:
    """Wait for a browser-owned credential write and return only its status."""
    import secrets
    from contextlib import suppress

    if not conversation_id or server_client is None or credential_turn is None:
        return json.dumps({"error": "Blind credential entry is unavailable for this session."})
    timeout = args.get("timeout_seconds", 600)
    if type(timeout) is not int or not 60 <= timeout <= 3600:
        return json.dumps({"error": "Credential request timeout must be 60–3600 seconds."})
    input_id, generation, native_grant = credential_turn
    invocation = (
        hashlib.sha256(f"{input_id}:{call_id}".encode()).hexdigest()
        if call_id
        else secrets.token_hex(24)
    )
    path = f"{_session_url(conversation_id)}/blind-secrets"
    wait_path = f"{path}/status/{invocation}"
    body = {
        key: args[key]
        for key in ("service_id", "title", "url", "tools", "timeout_seconds")
        if key in args
    }
    body["invocation"] = invocation
    body["input_id"] = input_id
    body["cancel_generation"] = generation
    if native_grant is not None:
        body["native_grant"] = native_grant
    statuses = {"saved", "declined", "timed_out"}
    final = None
    try:
        async with asyncio.timeout(timeout + 15):
            submitted = False
            while final is None:
                try:
                    if submitted:
                        reply = await server_client.post(wait_path, timeout=10)
                    else:
                        reply = await server_client.post(path, json=body, timeout=10)
                    if reply.status_code == 200:
                        data = reply.json()
                        status = data.get("status") if isinstance(data, dict) else None
                        if isinstance(status, str) and status in statuses:
                            final = status
                            break
                        if status == "pending":
                            submitted = True
                        else:
                            break
                    elif reply.status_code < 500:
                        break
                except (httpx.HTTPError, ValueError):
                    pass
                await asyncio.sleep(3)
    except TimeoutError:
        final = "timed_out"
    finally:
        if final in (None, "timed_out"):
            with suppress(httpx.HTTPError, ValueError):
                reply = await server_client.delete(wait_path, timeout=3)
                if reply.status_code == 200:
                    data = reply.json()
                    status = data.get("status") if isinstance(data, dict) else None
                    if isinstance(status, str) and status in statuses:
                        final = status
    return json.dumps(
        {"status": final} if final else {"error": "The credential request is unavailable."}
    )


async def filter_blind_credential_schemas(
    schemas: list[_JsonObject], server_client: httpx.AsyncClient | None
) -> list[_JsonObject]:
    from omnigent.runner.journal_tools import server_blind_credentials_enabled

    if await server_blind_credentials_enabled(server_client):
        return schemas
    return _strip_tool_schemas(schemas, _BLIND_CREDENTIAL_TOOLS)


async def _ask_user_async_via_rest(
    args: _JsonObject,
    conversation_id: str | None,
    server_client: httpx.AsyncClient | None,
    call_id: str | None = None,
) -> str:
    """Post a non-blocking question card to the session's own stream.

    Posts to the server's ``async-questions`` route, which validates the
    shape, parks the elicitation detached from this call, and answers with
    the card's ids at once. The user's answer arrives later as a synthetic
    user message; every failure becomes a tool-result envelope so a bad
    payload cannot abort the harness session.
    """
    if server_client is None:
        return json.dumps({"error": "ask_user_async requires server access"})
    if conversation_id is None:
        return json.dumps({"error": "ask_user_async requires a session id"})
    questions = args.get("questions")
    if not isinstance(questions, list) or not questions:
        return json.dumps({"error": "ask_user_async requires a non-empty 'questions' list"})
    try:
        plan_step = _plan_step_from_args(args)
    except ValueError as exc:
        return json.dumps({"error": f"ask_user_async invalid 'plan_step': {exc}"})
    body: _JsonObject = {"questions": questions}
    context = args.get("context")
    if isinstance(context, str) and context:
        body["context"] = context
    if plan_step is not None:
        body["plan_step"] = plan_step
    headers: dict[str, str] = {}
    if isinstance(call_id, str) and call_id.strip():
        raw_idem = call_id.strip()
        if len(raw_idem) > 128 or not raw_idem.isascii():
            raw_idem = f"sha256:{hashlib.sha256(raw_idem.encode()).hexdigest()}"
        headers["Idempotency-Key"] = raw_idem
    try:
        response = await server_client.post(
            f"/v1/sessions/{conversation_id}/async-questions",
            json=body,
            headers=headers or None,
            timeout=30.0,
        )
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"error": f"ask_user_async failed: {type(exc).__name__}: {exc}"})
    if response.status_code >= 400:
        return json.dumps(
            {
                "error": f"ask_user_async returned {response.status_code}",
                "detail": response.text[:200],
            }
        )
    try:
        payload = response.json()
    except ValueError as exc:
        return json.dumps({"error": f"ask_user_async returned invalid JSON: {exc}"})
    if not isinstance(payload, dict):
        return json.dumps({"error": "ask_user_async returned a non-object response"})
    qid = payload.get("qid")
    if not isinstance(qid, str) or not qid:
        return json.dumps({"error": "ask_user_async response omitted the question id"})
    message = (
        f"Question card #{qid} posted; the answer will arrive later as a "
        "new user message. Continue your work."
    )
    if plan_step is not None and payload.get("plan_step_linked") is not True:
        warn = payload.get("plan_step_link_warning") or ("server did not confirm plan_step link")
        message += f" (plan_step_link_warning: {warn})"
    return message


async def _execute_discussion_tool(
    tool_name: str,
    args: _JsonObject,
    *,
    conversation_id: str | None,
    server_client: httpx.AsyncClient | None,
    resource_registry: SessionResourceRegistry | None,
    discussion_capability: _JsonObject | None,
) -> str:
    """Execute ``sys_discussion_contribute`` or ``sys_discussion_moderate`` with gate."""
    if not discussions_flag_enabled(resource_registry):
        return json.dumps({"error": f"{tool_name} is disabled by Feature.DISCUSSIONS"})
    if not _positive_cap_generation(discussion_capability):
        return json.dumps({"error": f"{tool_name} requires an active turn discussion_capability"})
    assert discussion_capability is not None
    if server_client is None or conversation_id is None:
        return json.dumps({"error": f"{tool_name} requires bound runner server access"})

    did = args.get("discussion_id")
    token = args.get("turn_token")
    if not isinstance(did, str) or not did or not isinstance(token, str) or not token:
        return json.dumps({"error": f"{tool_name} requires discussion_id and turn_token"})
    if did != discussion_capability.get("discussion_id") or token != discussion_capability.get(
        "turn_token"
    ):
        return json.dumps({"error": "discussion_capability mismatch for active turn"})

    phase = discussion_capability.get("turn_phase")
    if tool_name == "sys_discussion_contribute" and phase not in ("member", "interject"):
        return json.dumps(
            {"error": "sys_discussion_contribute not permitted in current wake phase"}
        )
    if tool_name == "sys_discussion_moderate":
        if phase not in ("synthesis", "closing") or args.get("phase") != phase:
            return json.dumps({"error": "sys_discussion_moderate phase mismatch"})

    endpoint = "contribute" if tool_name == "sys_discussion_contribute" else "moderate"
    payload: dict[str, object] = {**args, "session_id": conversation_id}
    if isinstance(discussion_capability.get("wake_id"), str):
        payload["wake_id"] = discussion_capability["wake_id"]
    try:
        response = await server_client.post(
            f"/v1/discussions/{_route_identifier(did, 'Discussion')}/{endpoint}",
            json=payload,
            timeout=30.0,
        )
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"error": f"{tool_name} failed: {type(exc).__name__}: {exc}"})
    if response.status_code >= 400:
        return json.dumps(
            {
                "error": f"{tool_name} returned {response.status_code}",
                "detail": response.text[:300],
            }
        )
    return response.text


def _browser_screenshot_output(output: str) -> str:
    """Carry a successful browser data URL through the shared image transport."""
    try:
        result = json.loads(output)
    except ValueError:
        return output
    if (
        not isinstance(result, dict)
        or result.get("ok") is not True
        or classify_tool_result(result).status != ToolCallStatus.SUCCESS
    ):
        return output
    data_url = result.get("data_url")
    if not isinstance(data_url, str):
        return output
    match = re.fullmatch(r"data:(image/[a-zA-Z0-9.+-]+);base64,([\s\S]+)", data_url)
    if match is None:
        return output
    media_type, data = match.groups()
    canonical = native_image_payload(data, media_type)
    if canonical is None:
        return output
    metadata = {key: value for key, value in result.items() if key != "data_url"}
    return encode_mcp_image_result(
        [
            {"type": "text", "text": json.dumps(metadata)},
            {"type": "image", "mimeType": media_type, "data": canonical},
        ],
        is_error=False,
    )


async def _uncertain_control_write(
    client: httpx.AsyncClient, url: str, expected_revision: object
) -> str:
    """Re-read a timed-out mutation; a lost response never authorizes replay."""
    result: _JsonObject = {
        "error": "write_outcome_unknown",
        "expected_revision": expected_revision,
        "next_step": "Compare the observed revision and values before a new guarded write.",
    }
    try:
        response = await client.get(url, timeout=60.0)
        response.raise_for_status()
        result["observed"] = response.json()
    except (httpx.HTTPError, ValueError):
        result["reread_reason"] = "unavailable"
    return json.dumps(result)


_SAFE_MCP_ADMIN_FIELDS = frozenset(
    {
        "id",
        "title",
        "description",
        "url",
        "auth",
        "header",
        "header_format",
        "secret",
        "clear_secret",
        "token_env",
        "oauth",
        "oauth.authorize_url",
        "oauth.token_url",
        "oauth.client_id",
        "oauth.client_secret",
        "oauth.clear_client_secret",
        "oauth.client_secret_env",
        "oauth.registration_url",
        "oauth.dynamic_registration",
        "oauth.scopes",
        "oauth.resource",
        "tools",
        "default",
        "timeout",
        "allow_http",
    }
)
_MCP_ADMIN_STATUS_CODES: dict[int, str] = {
    400: "invalid_request",
    403: "forbidden",
    404: "not_found",
    409: "conflict",
    422: "validation_failed",
    502: "upstream_failed",
    503: "storage_unavailable",
}


_MCP_SECRET_UI_GUIDANCE = (
    "Agent tools cannot accept raw API keys or OAuth client secrets. "
    "Ask the user to enter or replace the secret directly in Settings -> MCP."
)


def _sanitized_mcp_admin_error(resp: httpx.Response) -> str:
    """Return a credential-safe error payload for failed MCP admin REST calls.

    Never forwards arbitrary server message strings, raw response text, or
    rejected input values back into agent tool output.
    """
    code = _MCP_ADMIN_STATUS_CODES.get(resp.status_code, "request_failed")
    payload: dict[str, object] = {"error": code, "status": resp.status_code}
    try:
        body = resp.json()
    except ValueError:
        return json.dumps(payload)
    if isinstance(body, dict):
        detail = body.get("detail")
        invalid_fields: list[str] = []
        if isinstance(detail, dict) and isinstance(detail.get("field_errors"), dict):
            for key in detail["field_errors"]:
                if isinstance(key, str) and key in _SAFE_MCP_ADMIN_FIELDS:
                    invalid_fields.append(key)
        elif isinstance(detail, list):
            for item in detail:
                if not isinstance(item, dict):
                    continue
                loc = item.get("loc")
                if not isinstance(loc, list):
                    continue
                parts = [str(p) for p in loc if isinstance(p, str) and p != "body"]
                joined = ".".join(parts)
                if joined in _SAFE_MCP_ADMIN_FIELDS and joined not in invalid_fields:
                    invalid_fields.append(joined)
        if invalid_fields:
            deduped = sorted(dict.fromkeys(invalid_fields))
            payload["invalid_fields"] = deduped
            if any(field in {"secret", "oauth.client_secret"} for field in deduped):
                payload["next_step"] = _MCP_SECRET_UI_GUIDANCE
    return json.dumps(payload)


async def _execute_mcp_service_tool(
    tool_name: str,
    arguments: str,
    *,
    server_client: httpx.AsyncClient | None,
    conversation_id: str | None = None,
    credential_turn: tuple[str, int, str | None] | None = None,
    operation: str | None = None,
) -> str:
    """Proxy admin MCP service REST endpoints without exposing secret values."""
    if server_client is None:
        return json.dumps({"error": f"{tool_name} requires server access"})
    req_headers = {"X-Omnigent-Conversation-Id": conversation_id} if conversation_id else {}
    if conversation_id and credential_turn and credential_turn[2] is None:
        req_headers["X-Omnigent-MCP-Input"] = f"{credential_turn[1]}:{credential_turn[0]}"
        if operation:
            req_headers["X-Omnigent-MCP-Operation"] = operation
    try:
        args = json.loads(arguments) if arguments.strip() else {}
        if not isinstance(args, dict):
            raise ValueError("arguments must be an object")
        from urllib.parse import quote

        if tool_name == "sys_mcp_service_list":
            if args.keys() - {"include_env_names"}:
                raise ValueError("unexpected arguments for sys_mcp_service_list")
            resp = await server_client.get(
                "/v1/mcp-registry/admin/services", headers=req_headers, timeout=60.0
            )
            if resp.status_code != 200:
                return _sanitized_mcp_admin_error(resp)
            payload = resp.json()
            if args.get("include_env_names"):
                env_resp = await server_client.get(
                    "/v1/mcp-registry/admin/env-names", headers=req_headers, timeout=60.0
                )
                if env_resp.status_code == 200:
                    payload["env_names"] = env_resp.json().get("names", [])
            return json.dumps(payload)

        if tool_name == "sys_mcp_service_get":
            if args.keys() != {"service_id"}:
                raise ValueError("sys_mcp_service_get requires 'service_id'")
            service_id = args["service_id"]
            if not isinstance(service_id, str) or not service_id.strip():
                raise ValueError("service_id must be a non-empty string")
            resp = await server_client.get(
                f"/v1/mcp-registry/admin/services/{quote(service_id.strip(), safe='')}",
                headers=req_headers,
                timeout=60.0,
            )
            if resp.status_code != 200:
                return _sanitized_mcp_admin_error(resp)
            return json.dumps(resp.json())

        if tool_name == "sys_mcp_service_test":
            if "secret" in args:
                return json.dumps(
                    {
                        "error": "secret_not_allowed_in_tool",
                        "message": _MCP_SECRET_UI_GUIDANCE,
                    }
                )
            allowed_test = {
                "include_policy",
                "service_id",
                "url",
                "auth",
                "header",
                "header_format",
                "token_env",
                "timeout",
                "allow_http",
            }
            if args.keys() - allowed_test:
                raise ValueError("unexpected arguments for sys_mcp_service_test")
            body = dict(args)
            if "service_id" in body:
                body["id"] = body.pop("service_id")
            resp = await server_client.post(
                "/v1/mcp-registry/admin/services/test",
                json=body,
                headers=req_headers,
                timeout=310.0,
            )
            if resp.status_code != 200:
                return _sanitized_mcp_admin_error(resp)
            return json.dumps(resp.json())

        if tool_name == "sys_mcp_service_upsert":
            oauth_arg = args.get("oauth")
            if "secret" in args or (isinstance(oauth_arg, dict) and "client_secret" in oauth_arg):
                return json.dumps(
                    {
                        "error": "secret_not_allowed_in_tool",
                        "message": _MCP_SECRET_UI_GUIDANCE,
                    }
                )
            service_id = args.get("service_id")
            if not isinstance(service_id, str) or not service_id.strip():
                raise ValueError("sys_mcp_service_upsert requires 'service_id'")
            sid = service_id.strip()
            if args.get("takeover_file") is True:
                if args.keys() - {"service_id", "takeover_file"}:
                    raise ValueError("takeover_file cannot be combined with other service fields")
                resp = await server_client.post(
                    f"/v1/mcp-registry/admin/services/{quote(sid, safe='')}/takeover",
                    headers=req_headers,
                    timeout=60.0,
                )
            else:
                body = {k: v for k, v in args.items() if k not in {"service_id", "takeover_file"}}
                if "tools" not in body and "tool_mode" not in body and "revision" not in body:
                    body.update(tool_mode="automatic", if_absent=True)
                resp = await server_client.put(
                    f"/v1/mcp-registry/admin/services/{quote(sid, safe='')}",
                    json=body,
                    headers=req_headers,
                    timeout=60.0,
                )
            if resp.status_code != 200:
                return _sanitized_mcp_admin_error(resp)
            return json.dumps(resp.json())

        if tool_name == "sys_mcp_service_delete":
            if args.keys() != {"service_id"}:
                raise ValueError("sys_mcp_service_delete requires 'service_id'")
            service_id = args["service_id"]
            if not isinstance(service_id, str) or not service_id.strip():
                raise ValueError("service_id must be a non-empty string")
            resp = await server_client.delete(
                f"/v1/mcp-registry/admin/services/{quote(service_id.strip(), safe='')}",
                headers=req_headers,
                timeout=60.0,
            )
            if resp.status_code != 200:
                return _sanitized_mcp_admin_error(resp)
            return json.dumps(resp.json())

        raise ValueError(f"unsupported MCP service tool {tool_name!r}")
    except (ValueError, httpx.HTTPError) as exc:
        # Never echo raw arguments (may contain secrets) in error strings.
        return json.dumps({"error": f"{tool_name}: {type(exc).__name__}"})


async def _execute_instruction_layer_tool(
    tool_name: str,
    arguments: str,
    *,
    server_client: httpx.AsyncClient | None,
) -> str:
    """Proxy the authenticated settings API without accepting identity arguments."""
    if server_client is None:
        return json.dumps({"error": f"{tool_name} requires server access"})
    try:
        args = json.loads(arguments)
        if not isinstance(args, dict):
            raise ValueError("arguments must be an object")
        if tool_name == "sys_instruction_layer_update":
            if not {"scope", "text", "expected_revision_id"} <= args.keys():
                raise ValueError(
                    "scope, text and expected_revision_id are required; read the layer first"
                )
            fields = {"scope", "agent_key", "host_id", "text", "expected_revision_id"}
            if args.keys() - fields:
                raise ValueError("unexpected update arguments")
            try:
                response = await server_client.put(
                    "/v1/instruction-layers", json=args, timeout=60.0
                )
            except httpx.TimeoutException:
                return await _uncertain_control_write(
                    server_client, "/v1/instruction-layers", args.get("expected_revision_id")
                )
        else:
            mode = args.pop("mode", None)
            routes = {
                "layers": ("", set()),
                "revisions": ("/revisions", {"scope", "agent_key", "host_id", "limit"}),
                "preview": (
                    "/preview",
                    {"host_id", "agent_key", "session_id", "child", "spawn", "peer"},
                ),
            }
            if mode not in routes:
                raise ValueError("mode must be layers, revisions or preview")
            suffix, fields = routes[mode]
            if args.keys() - fields:
                raise ValueError("unexpected arguments for read mode")
            response = await server_client.get(
                "/v1/instruction-layers" + suffix, params=args, timeout=60.0
            )
        if response.status_code != 200:
            return json.dumps(
                {"error": f"server returned {response.status_code}", "details": response.text}
            )
        return json.dumps(response.json())
    except (ValueError, httpx.HTTPError) as exc:
        return json.dumps({"error": f"{tool_name}: {exc}"})


async def _execute_standing_approval_tool(
    arguments: str,
    *,
    conversation_id: str | None,
    server_client: httpx.AsyncClient | None,
    read_only: bool = False,
) -> str:
    if server_client is None or conversation_id is None:
        return json.dumps({"error": "sys_standing_approval requires server access and a session"})
    try:
        args = json.loads(arguments)
        if read_only:
            if args != {}:
                raise ValueError("sys_standing_approval_read takes no arguments")
            args = {"op": "read"}
        if not isinstance(args, dict) or args.keys() - {"op", "kinds", "source"}:
            raise ValueError("unexpected standing approval arguments")
        url = f"{_session_url(conversation_id)}/standing-approval"
        if args.get("op") == "read":
            response = await server_client.get(url, timeout=60.0)
        else:
            response = await server_client.post(url, json=args, timeout=None)
        if response.status_code != 200:
            return json.dumps(
                {"error": f"server returned {response.status_code}", "details": response.text}
            )
        return json.dumps(response.json())
    except (ValueError, httpx.HTTPError) as exc:
        return json.dumps({"error": f"sys_standing_approval: {exc}"})


def _safe_approval_error_details(response: httpx.Response) -> str:
    if response.status_code != 422:
        return response.text
    try:
        parsed = response.json()
    except ValueError:
        return "Validation failed."
    detail = parsed.get("detail") if isinstance(parsed, dict) else None
    if not isinstance(detail, list):
        return "Validation failed."
    safe_errors = [
        {
            "loc": err.get("loc"),
            "msg": err.get("msg"),
            "type": err.get("type"),
        }
        for err in detail
        if isinstance(err, dict)
    ]
    return json.dumps({"detail": safe_errors})


async def _execute_approval_answer_tool(
    arguments: str,
    *,
    conversation_id: str | None,
    server_client: httpx.AsyncClient | None,
) -> str:
    if server_client is None or conversation_id is None:
        return json.dumps({"error": "sys_approval_answer requires server access and a session"})
    try:
        args = json.loads(arguments)
        if not isinstance(args, dict) or args.keys() - {
            "session_id",
            "elicitation_id",
            "decision",
            "reason",
            "decline_reason",
            "next_step",
            "note",
            "recommend",
        }:
            raise ValueError("unexpected approval answer arguments")
        target_id, elicitation_id = args.pop("session_id"), args.pop("elicitation_id")
        target_id = _route_identifier(target_id, "Session")
        elicitation_id = _route_identifier(elicitation_id, "Elicitation")
        url = f"{_session_url(conversation_id)}/child-approvals/{target_id}/{elicitation_id}"
        response = await server_client.post(url, json=args, timeout=30.0)
        if response.status_code != 200:
            return json.dumps(
                {
                    "error": f"server returned {response.status_code}",
                    "details": _safe_approval_error_details(response),
                }
            )
        return json.dumps(response.json())
    except (KeyError, ValueError, httpx.HTTPError) as exc:
        return json.dumps({"error": f"sys_approval_answer: {exc}"})


async def _execute_project_settings_tool(
    tool_name: str,
    arguments: str,
    *,
    server_client: httpx.AsyncClient | None,
) -> str:
    """Forward one authenticated project settings request without caller identity fields."""
    if server_client is None:
        return json.dumps({"error": f"{tool_name} requires server access"})
    try:
        args = json.loads(arguments)
        if not isinstance(args, dict):
            raise ValueError("arguments must be an object")
        if tool_name in {"sys_model_overrides_read", "sys_model_overrides_clear"}:
            from omnigent.server.routes.model_overrides import (
                ModelOverrideClear,
                ModelOverrideSelection,
            )

            url = "/v1/calling-defaults/model-overrides"
            if tool_name.endswith("clear"):
                ModelOverrideClear.model_validate(args)
                response = await server_client.post(f"{url}/clear", json=args, timeout=60.0)
            elif "targets" in args:
                ModelOverrideSelection.model_validate(args)
                response = await server_client.post(f"{url}/preview", json=args, timeout=60.0)
            else:
                if args.keys() - {"after"}:
                    raise ValueError("Unexpected model override read arguments")
                response = await server_client.get(url, params=args, timeout=30.0)
            if response.status_code != 200:
                return json.dumps(
                    {"error": f"server returned {response.status_code}", "details": response.text}
                )
            return json.dumps(response.json())
        if tool_name in {"sys_calling_defaults_read", "sys_calling_defaults_update"}:
            url = "/v1/me/calling-defaults"
            if tool_name == "sys_calling_defaults_read":
                if args:
                    raise ValueError("sys_calling_defaults_read takes no arguments")
                response = await server_client.get(url, timeout=30.0)
            else:
                from omnigent.server.routes.account_calling_defaults import AccountDefaultsPatch

                AccountDefaultsPatch.model_validate(args)
                response = await server_client.patch(url, json=args, timeout=30.0)
            if response.status_code != 200:
                return json.dumps(
                    {"error": f"server returned {response.status_code}", "details": response.text}
                )
            return json.dumps(response.json())
        required = {"project_id"}
        fields = (
            {"project_id", "expected_revision", "project", "host", "orchestration"}
            if tool_name == "sys_project_settings_update"
            else {"project_id", "host_id", "harness"}
        )
        if tool_name == "sys_project_settings_update":
            required.add("expected_revision")
            if not isinstance(args.get("expected_revision"), str):
                raise ValueError("expected_revision must be the revision returned by read")
        if not required <= args.keys() or args.keys() - fields:
            raise ValueError("missing required or unexpected project settings arguments")
        project_id = args.pop("project_id")
        if not isinstance(project_id, str) or not project_id:
            raise ValueError("project_id must be a non-empty string")
        from urllib.parse import quote

        url = f"/v1/projects/{quote(project_id, safe='')}/settings"
        if tool_name == "sys_project_settings_update":
            response = await server_client.put(url, json=args, timeout=30.0)
        else:
            response = await server_client.get(url, params=args, timeout=30.0)
        if response.status_code != 200:
            return json.dumps(
                {"error": f"server returned {response.status_code}", "details": response.text}
            )
        return json.dumps(response.json())
    except (ValueError, httpx.HTTPError) as exc:
        return json.dumps({"error": f"{tool_name}: {exc}"})


async def _execute_session_choice_tool(
    tool_name: str,
    arguments: str,
    *,
    server_client: httpx.AsyncClient | None,
    conversation_id: str | None = None,
) -> str:
    if server_client is None:
        return json.dumps({"error": f"{tool_name} requires server access"})
    try:
        args = json.loads(arguments)
        if not isinstance(args, dict):
            raise ValueError("arguments must be an object")
        url = "/v1/me/session-choice"
        try:
            if tool_name == "sys_session_choice_update":
                from omnigent.server.session_choice import session_choice_update_error

                error = session_choice_update_error(args)
                if error is not None:
                    return json.dumps({"error": f"{tool_name}: {error}"})
                response = await server_client.put(url, json=args, timeout=60.0)
            elif tool_name == "sys_quota_floor":
                url += "/floor"
                response = await server_client.post(url, json=args, timeout=60.0)
            else:
                extra = set(args) - _CHOICE_READ_ALLOWED_ARGS
                if extra:
                    raise ValueError(f"unexpected read argument: {sorted(extra)[0]}")
                query: dict[str, str] = {}
                for key in ("target_host", "project", "profile"):
                    if key in args:
                        value = args[key]
                        if not isinstance(value, str) or not value.strip():
                            raise ValueError(f"{key} must be a non-empty string")
                        query[key] = value.strip()
                if "summary_only" in args:
                    summary_only = args["summary_only"]
                    if not isinstance(summary_only, bool):
                        raise ValueError("summary_only must be a boolean")
                    query["summary_only"] = "true" if summary_only else "false"
                if not query:
                    response = await server_client.get(url, timeout=60.0)
                else:
                    if isinstance(conversation_id, str) and conversation_id:
                        query["caller_id"] = conversation_id
                    response = await server_client.get(url, params=query, timeout=60.0)
        except httpx.TimeoutException:
            if tool_name in {"sys_session_choice_update", "sys_quota_floor"}:
                return await _uncertain_control_write(
                    server_client, url, args.get("expected_revision")
                )
            raise
        if response.status_code != 200:
            return json.dumps(
                {"error": f"server returned {response.status_code}", "details": response.text}
            )
        return json.dumps(response.json())
    except (ValueError, httpx.HTTPError) as exc:
        return json.dumps({"error": f"{tool_name}: {exc}"})


async def _execute_keep_warm_tool(
    tool_name: str,
    arguments: str,
    *,
    server_client: httpx.AsyncClient | None,
) -> str:
    if server_client is None:
        return json.dumps({"error": f"{tool_name} requires server access"})
    try:
        args = json.loads(arguments) if arguments.strip() else {}
        if not isinstance(args, dict):
            raise ValueError("arguments must be an object")
        url = "/v1/me/keep-warm"
        try:
            if tool_name == "sys_keep_warm_update":
                from omnigent.server.routes.keep_warm import keep_warm_update_error

                error = keep_warm_update_error(args)
                if error is not None:
                    return json.dumps({"error": f"{tool_name}: {error}"})
                response = await server_client.patch(url, json=args, timeout=60.0)
            else:
                if args:
                    raise ValueError("read takes no arguments")
                response = await server_client.get(url, timeout=60.0)
        except httpx.TimeoutException:
            if tool_name == "sys_keep_warm_update":
                return await _uncertain_control_write(
                    server_client, url, args.get("expected_revision")
                )
            raise
        if response.status_code != 200:
            return json.dumps(
                {"error": f"server returned {response.status_code}", "details": response.text}
            )
        return json.dumps(response.json())
    except (ValueError, httpx.HTTPError) as exc:
        return json.dumps({"error": f"{tool_name}: {exc}"})


async def _execute_policy_tool(
    tool_name: str,
    arguments: str,
    *,
    conversation_id: str | None,
    server_client: httpx.AsyncClient | None,
) -> str:
    """
    Runner-local handler for ``sys_add_policy`` and ``sys_policy_registry``.

    ``sys_policy_registry`` proxies ``GET /v1/policy-registry`` so the
    agent can browse available builtin policies before picking one.

    ``sys_add_policy`` proxies ``POST /v1/sessions/{id}/policies``.
    Two modes: (1) CEL expression — ``expression`` + ``reason`` are
    translated into the ``cel_policy`` builtin factory; (2) builtin —
    ``handler`` + ``factory_params`` are forwarded as-is.

    :param tool_name: ``"sys_add_policy"`` or ``"sys_policy_registry"``.
    :param arguments: JSON-encoded arguments string from the LLM.
    :param conversation_id: Current session id, e.g.
        ``"conv_abc123"``.
    :param server_client: HTTP client pointed at the Omnigent server.
    :returns: Tool output JSON string.
    """
    if server_client is None:
        return json.dumps({"error": f"{tool_name} requires server access"})

    if tool_name == "sys_policy_registry":
        return await _execute_list_policies(server_client)

    if conversation_id is None:
        return json.dumps({"error": f"{tool_name} requires a session id"})

    try:
        args: _JsonObject = json.loads(arguments) if arguments.strip() else {}
    except json.JSONDecodeError:
        return json.dumps({"error": f"{tool_name}: malformed JSON arguments"})

    return await _execute_add_policy(args, conversation_id, server_client)


async def _execute_list_policies(
    server_client: httpx.AsyncClient,
) -> str:
    """
    Proxy ``GET /v1/policy-registry`` and return the list.

    :param server_client: HTTP client pointed at the Omnigent server.
    :returns: JSON string with the policy registry entries.
    """
    try:
        resp = await server_client.get("/v1/policy-registry", timeout=30.0)
        if resp.status_code != 200:
            return json.dumps({"error": f"server returned {resp.status_code}"})
        data = resp.json().get("data", [])
        return json.dumps({"policies": data})
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"error": f"sys_policy_registry failed: {exc}"})


async def _execute_add_policy(
    args: _JsonObject,
    conversation_id: str,
    server_client: httpx.AsyncClient,
) -> str:
    """
    Proxy ``POST /v1/sessions/{id}/policies`` to create a policy.

    Forwards ``handler`` and ``factory_params`` from the tool
    arguments directly to the session policy API as
    ``type="python"``.

    :param args: Parsed tool arguments from the LLM.
    :param conversation_id: Current session id.
    :param server_client: HTTP client pointed at the Omnigent server.
    :returns: JSON string — created policy or error.
    """
    handler = args.get("handler")
    if not handler:
        return json.dumps(
            {"error": "sys_add_policy requires 'handler' (dotted path from sys_policy_registry)"}
        )
    payload: _JsonObject = {
        "name": args.get("name", ""),
        "type": "python",
        "handler": handler,
    }
    fp = args.get("factory_params")
    if fp is not None:
        payload["factory_params"] = fp

    try:
        resp = await server_client.post(
            f"{_session_url(conversation_id)}/policies",
            json=payload,
            timeout=30.0,
        )
        if resp.status_code not in (200, 201):
            body = resp.text[:500]
            return json.dumps(
                {
                    "error": f"server returned {resp.status_code}",
                    "details": body,
                }
            )
        result = resp.json()
        return json.dumps(
            {
                "policy_id": result.get("id"),
                "name": result.get("name"),
                "type": result.get("type"),
                "handler": result.get("handler"),
                "enabled": result.get("enabled"),
                "message": f"Policy '{result.get('name')}' created successfully.",
            }
        )
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"error": f"sys_add_policy failed: {exc}"})


# Fields the create tool forwards to POST /v1/scheduled-tasks.
_SCHEDULED_TASK_CREATE_FIELDS = (
    "name",
    "prompt",
    "rrule",
    "agent_id",
    "project_id",
    "timezone",
    "model_override",
    "reasoning_effort",
    "speed",
    "permission_mode",
    "max_cost_usd",
    "max_retries",
    "overlap_mode",
    "mcp_services",
    "session_mode",
    "run_placement",
    "session_id",
    "workspace",
    "host_id",
    "execution_target",
    "project_id",
    "workflow_id",
    "workflow_details",
)
# Fields the update tool forwards to PATCH /v1/scheduled-tasks/{id}.
_SCHEDULED_TASK_UPDATE_FIELDS = (
    "name",
    "prompt",
    "rrule",
    "agent_id",
    "timezone",
    "model_override",
    "reasoning_effort",
    "speed",
    "permission_mode",
    "mcp_services",
    "max_cost_usd",
    "max_retries",
    "overlap_mode",
    "session_mode",
    "run_placement",
    "session_id",
    "workspace",
    "host_id",
    "execution_target",
    "state",
    "project_id",
    "workflow_id",
    "workflow_details",
)
_SCHEDULED_TASK_UUID_RE = re.compile(r"^[0-9a-fA-F]{32}$")
# IDs a deployment allocates in another form, limited to characters safe in one path segment.
_SCHEDULED_TASK_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_RETRIES_TURNED_OFF = (
    "has automatic retries turned off; omit max_retries, or send 0, which on an update "
    "clears the number the task has saved"
)
# Optional fields an older server forbids, the ``/v1/info`` flag that admits
# them, and how to retry without them.
_SCHEDULED_TASK_GATED_FIELDS = (
    (
        ("run_placement",),
        "scheduled_task_run_placement",
        "does not support run_placement; omit it to use the server's existing placement",
    ),
    (
        ("session_mode", "session_id"),
        "scheduled_task_session_modes",
        "does not support session_mode or session_id; omit them to start a new "
        "session on every run",
    ),
    (
        ("mcp_services",),
        "scheduled_task_mcp_services",
        "does not support mcp_services; omit it to start runs without MCP services",
    ),
    (
        ("workflow_id", "workflow_details"),
        "scheduled_task_workflow_id",
        "does not support workflow_id; to run a saved workflow, retry with the prompt "
        "exactly '/workflow Run the saved workflow \"<name>\" (ID <id>).', optionally "
        "followed by a blank line and this run's details",
    ),
    (
        ("max_retries",),
        "scheduled_task_retries",
        "does not support max_retries; omit it: a new task then runs without automatic "
        "retries, and an update keeps the number the task has",
    ),
)


# Optional fields whose values an older server may not accept, and the ``/v1/info`` list
# of the values it does.
_SCHEDULED_TASK_GATED_VALUES = (("overlap_mode", "scheduled_task_overlap_modes"),)


async def _scheduled_task_session_fields_refusal(
    get_info: Callable[[], Awaitable[httpx.Response]],
    tool_name: str,
    payload: _JsonObject,
) -> str | None:
    """An error for optional fields this server would reject, or ``None`` to send them.

    An older server forbids unknown fields, so the payload would fail with a 422
    that does not say why. Asked only when the call carries one of the fields; an
    unreadable ``/v1/info`` counts as unsupported, as for task projects.
    """
    gated = [
        (capability, reason)
        for fields, capability, reason in _SCHEDULED_TASK_GATED_FIELDS
        if any(field in payload for field in fields)
    ]
    gated_values = [
        (field, capability)
        for field, capability in _SCHEDULED_TASK_GATED_VALUES
        if field in payload
    ]
    if not gated and not gated_values:
        return None
    info = await get_info()
    advertised = info.json() if info.status_code < 400 else {}
    for capability, reason in gated:
        if advertised.get(capability) is True:
            continue
        if capability == "scheduled_task_retries" and advertised.get(capability) is False:
            # The server knows the field and has retries turned off: it still takes 0,
            # which clears the number a task has saved.
            if type(payload.get("max_retries")) is int and payload["max_retries"] == 0:
                continue
            reason = _RETRIES_TURNED_OFF
        return json.dumps({"error": f"{tool_name}: this Omnigent server {reason}"})
    for field, capability in gated_values:
        accepted = advertised.get(capability)
        if not isinstance(accepted, list) or not accepted:
            return json.dumps(
                {"error": f"{tool_name}: this Omnigent server does not support {field}; omit it"}
            )
        if payload[field] not in accepted:
            return json.dumps(
                {
                    "error": f"{tool_name}: this Omnigent server does not support {field} "
                    f"{payload[field]!r}; it accepts {', '.join(map(repr, accepted))}"
                }
            )
    return None


def _scheduled_task_url(task_id: object) -> str | None:
    """Return a safe scheduled-task URL path for a task id, lowercasing a hex UUID."""
    if not isinstance(task_id, str) or not _SCHEDULED_TASK_ID_RE.fullmatch(task_id):
        return None
    if _SCHEDULED_TASK_UUID_RE.fullmatch(task_id):
        task_id = task_id.lower()
    return f"/v1/scheduled-tasks/{task_id}"


async def _project_id_for_name(
    server_client: httpx.AsyncClient, name: str, *, headers: dict[str, str] | None = None
) -> str:
    """
    Return the id of the caller's project named *name*, creating it if missing.

    :param server_client: HTTP client pointed at the Omnigent server.
    :param name: The project name, e.g. ``"nightly triage"``.
    :param headers: Extra headers for the create request, e.g. the orchestration source.
    :returns: The project id.
    :raises ValueError: If the name is blank or the project can't be resolved.
    """
    from omnigent.runner.session_projects import resolve_project_id

    project_id, _created = await resolve_project_id(server_client, name, headers=headers)
    return project_id


def _reminder_may_exist(tool_name: str, problem: str, *, details: str | None = None) -> str:
    """An error for a create that may have been saved, so a retry doesn't duplicate it."""
    error: dict[str, str] = {
        "error": f"{tool_name}: {problem}. It may still have been created: check "
        "sys_scheduled_task_list for a 'Reminder: ...' automation before setting it again."
    }
    if details is not None:
        error["details"] = details
    return json.dumps(error)


_REMINDER_SESSION_PARAMS = {
    "include_items": "false",
    "include_usage": "false",
    "include_liveness": "false",
    "include_live_status": "false",
}


async def _reminder_schedule_mismatch(
    server_client: httpx.AsyncClient, task: _JsonObject, when: datetime
) -> str | None:
    """
    An error for a reminder the server scheduled at another time, or ``None``.

    The server already refuses a mismatched ``first_run_at``; this guards against
    one that ignored it. The wrong task is deleted, and its id is reported if the
    delete fails, so a reminder never silently fires a year late.
    """
    raw_next = task.get("next_run_at")
    try:
        scheduled = datetime.fromisoformat(raw_next) if isinstance(raw_next, str) else None
    except ValueError:
        scheduled = None
    if scheduled is not None and scheduled == when:
        return None
    task_id = task.get("id")
    problem = (
        f"sys_reminder_set: the server scheduled the reminder for {raw_next}, "
        f"not {when.isoformat()}"
    )
    task_url = _scheduled_task_url(task_id)
    if task_url is None:
        return json.dumps({"error": f"{problem}; it returned no task id to delete"})
    try:
        deleted = await server_client.delete(task_url, timeout=30.0)
        removed = deleted.status_code < 400
    except Exception:  # noqa: BLE001
        removed = False
    if removed:
        return json.dumps({"error": f"{problem}, so it was deleted; set it again"})
    return json.dumps(
        {
            "error": f"{problem}, and deleting it failed; delete it with "
            "sys_scheduled_task_delete",
            "scheduled_task_id": task_id,
        }
    )


async def _execute_reminder_set(
    args: _JsonObject,
    *,
    server_client: httpx.AsyncClient,
    conversation_id: str | None,
) -> str:
    """
    Create a one-time scheduled task that sends a message into this session.

    The task continues the calling session with the session's own agent, so the
    reminder arrives as a new turn there. It needs a server whose scheduler counts
    ``COUNT`` from creation, which ``/v1/info`` advertises as
    ``scheduled_task_one_time``; elsewhere the call is refused before anything is
    created.

    :param args: Parsed ``sys_reminder_set`` arguments: ``message`` plus ``at`` or
        ``delay_seconds``.
    :param server_client: HTTP client pointed at the Omnigent server.
    :param conversation_id: The calling session, e.g. ``"conv_abc123"``.
    :returns: Tool output JSON with the new ``scheduled_task_id`` and fire time.
    """
    tool_name = "sys_reminder_set"
    if conversation_id is None:
        return json.dumps({"error": f"{tool_name} requires a session"})
    message = args.get("message")
    if not isinstance(message, str) or not message.strip():
        return json.dumps({"error": f"{tool_name}: message must be a non-empty string"})
    when = resolve_reminder_time(args, datetime.now(UTC))
    if isinstance(when, str):
        return json.dumps({"error": f"{tool_name}: {when}"})
    try:
        info = await server_client.get("/v1/info", timeout=30.0)
        if info.status_code >= 400 or info.json().get("scheduled_task_one_time") is not True:
            return json.dumps(
                {
                    "error": f"{tool_name}: this Omnigent server does not support one-time "
                    "reminders; use sys_timer_set if it is enabled, or a recurring "
                    "sys_scheduled_task_create task"
                }
            )
        # Only the agent id is needed, so skip the transcript, usage and live probes.
        session = await server_client.get(
            _session_url(conversation_id), params=_REMINDER_SESSION_PARAMS, timeout=30.0
        )
        if session.status_code >= 400:
            return json.dumps(
                {
                    "error": f"{tool_name}: could not read this session "
                    f"(server returned {session.status_code})",
                    "details": session.text[:1000],
                }
            )
        snapshot = _string_object_dict(session.json()) or {}
        agent_id = snapshot.get("agent_id")
        if not isinstance(agent_id, str) or not agent_id:
            return json.dumps({"error": f"{tool_name}: this session has no agent to remind"})
        if snapshot.get("side_chat_parent_id"):
            # A side chat runs on its source's runner, which a reminder can't wake
            # once it has stopped, so the reminder could fail unseen.
            return json.dumps(
                {
                    "error": f"{tool_name}: reminders can't be set from a side chat; "
                    "set it in the session the side chat belongs to"
                }
            )
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"error": f"{tool_name} failed: {exc}"})
    try:
        resp = await server_client.post(
            "/v1/scheduled-tasks",
            json={
                "name": reminder_name(message),
                "prompt": reminder_prompt(message, when),
                "rrule": reminder_rrule(when),
                "timezone": "UTC",
                "agent_id": agent_id,
                # A continued session keeps its own permission mode.
                "permission_mode": None,
                "session_mode": "continue",
                "session_id": conversation_id,
                "kind": "reminder",
                # The server refuses the task unless its first run is this minute,
                # so a request that arrives late can't move to next year's match.
                "first_run_at": int(when.timestamp()),
            },
            timeout=30.0,
            headers={
                ORCHESTRATION_SOURCE_HEADER: conversation_id,
                "x-omnigent-automation-source": "agent",
            },
        )
    except Exception as exc:  # noqa: BLE001
        # The server may have saved the reminder before its response was lost.
        return _reminder_may_exist(tool_name, f"the request to create the reminder failed ({exc})")
    if resp.status_code >= 500:
        # A gateway can answer 502 or 504 after the server saved the task.
        return _reminder_may_exist(
            tool_name, f"the server returned {resp.status_code}", details=resp.text[:1000]
        )
    if resp.status_code >= 400:
        return json.dumps(
            {"error": f"server returned {resp.status_code}", "details": resp.text[:1000]}
        )
    try:
        task = _string_object_dict(resp.json()) or {}
    except ValueError:
        # Accepted, but the body can't be read: the reminder likely exists.
        return _reminder_may_exist(tool_name, "the server's reply to the create was unreadable")
    mismatch = await _reminder_schedule_mismatch(server_client, task, when)
    if mismatch is not None:
        return mismatch
    duplicate_id = task.get("possible_duplicate_id")
    return json.dumps(
        {
            "status": "scheduled",
            "scheduled_task_id": task.get("id"),
            "fire_at": when.isoformat(),
            "next_run_at": task.get("next_run_at"),
            "message": message,
            "cancel_with": "sys_scheduled_task_delete",
            **({"possible_duplicate_id": duplicate_id} if isinstance(duplicate_id, str) else {}),
        }
    )


async def _execute_scheduled_task_tool(
    tool_name: str,
    arguments: str,
    *,
    server_client: httpx.AsyncClient | None,
    conversation_id: str | None = None,
) -> str:
    """
    Runner-local handler for the ``sys_scheduled_task_*`` family.

    The runner has no in-process ScheduledTaskStore, so these tools proxy the
    Omnigent server's ``/v1/scheduled-tasks`` REST endpoints over
    ``server_client`` — same posture as :func:`_execute_policy_tool` /
    :func:`_execute_session_query_tool`. Ownership + RRULE validation are
    enforced server-side.

    :param tool_name: One of the ``sys_scheduled_task_*`` names.
    :param arguments: JSON-encoded arguments string from the LLM.
    :param server_client: HTTP client pointed at the Omnigent server; ``None``
        returns an error string.
    :param conversation_id: The calling session id, sent as
        ``source_session_id`` with the agent-origin header as a legacy project hint.
    :returns: Tool output JSON string.
    """
    if server_client is None:
        return json.dumps({"error": f"{tool_name} requires server access"})
    try:
        args: _JsonObject = json.loads(arguments) if arguments.strip() else {}
    except json.JSONDecodeError:
        return json.dumps({"error": f"{tool_name}: malformed JSON arguments"})
    if not isinstance(args, dict):
        return json.dumps({"error": f"{tool_name}: arguments must be an object"})
    if tool_name == "sys_reminder_set":
        return await _execute_reminder_set(
            args, server_client=server_client, conversation_id=conversation_id
        )
    if tool_name in ("sys_scheduled_task_create", "sys_scheduled_task_update"):
        action = "create" if tool_name == "sys_scheduled_task_create" else "update"
        error = scheduled_task_review_error(args, action=action)
        if error:
            return json.dumps({"error": f"{tool_name}: {error}"})
    if "project_name" in args and "project_id" in args:
        return json.dumps({"error": f"{tool_name}: set project_id or project_name, not both"})
    raw_project_name = args.get("project_name")
    if "project_name" in args and not isinstance(raw_project_name, str):
        return json.dumps(
            {"error": f"{tool_name}: project_name must be a string; use project_id: null to clear"}
        )
    project_name = raw_project_name if isinstance(raw_project_name, str) else None
    wants_project = tool_name in ("sys_scheduled_task_create", "sys_scheduled_task_update") and (
        "project_name" in args or "project_id" in args
    )
    mutation_headers = (
        {ORCHESTRATION_SOURCE_HEADER: conversation_id} if conversation_id is not None else None
    )

    info: httpx.Response | None = None

    async def get_server_info() -> httpx.Response:
        nonlocal info
        if info is None:
            info = await server_client.get("/v1/info", timeout=30.0)
        return info

    try:
        if wants_project:
            # Older servers reject the field; refuse before creating a project for it.
            project_info = await get_server_info()
            if (
                project_info.status_code >= 400
                or project_info.json().get("scheduled_task_projects") is not True
            ):
                return json.dumps(
                    {
                        "error": f"{tool_name}: this server does not support automation "
                        "projects; retry without project_name or project_id"
                    }
                )
        if tool_name == "sys_scheduled_task_list":
            # Includes reminders, which the list leaves out by default, so an agent
            # can find one to cancel.
            resp = await server_client.get(
                "/v1/scheduled-tasks", params={"kind": "all"}, timeout=30.0
            )
        elif tool_name == "sys_scheduled_task_create":
            payload = {k: args[k] for k in _SCHEDULED_TASK_CREATE_FIELDS if k in args}
            if conversation_id is not None:
                payload["source_session_id"] = conversation_id
            refusal = await _scheduled_task_session_fields_refusal(
                get_server_info, tool_name, payload
            )
            if refusal is not None:
                return refusal
            if payload.get("timezone") is None:
                try:
                    timezone_info = await get_server_info()
                    advertised = timezone_info.json() if timezone_info.status_code < 400 else {}
                except (httpx.HTTPError, ValueError):
                    advertised = {}
                if (
                    isinstance(advertised, dict)
                    and advertised.get("scheduled_task_default_timezone") is True
                ):
                    payload["timezone"] = None
                else:
                    # Older servers reject null; retain their omitted-field UTC default.
                    payload.pop("timezone", None)
            if project_name is not None:
                payload["project_id"] = await _project_id_for_name(server_client, project_name)
            resp = await server_client.post(
                "/v1/scheduled-tasks",
                json=payload,
                timeout=30.0,
                headers={**(mutation_headers or {}), "x-omnigent-automation-source": "agent"},
            )
        elif tool_name in ("sys_scheduled_task_update", "sys_scheduled_task_delete"):
            task_id = args.get("scheduled_task_id")
            if not task_id:
                return json.dumps({"error": f"{tool_name} requires 'scheduled_task_id'"})
            task_url = _scheduled_task_url(task_id)
            if task_url is None:
                return json.dumps(
                    {
                        "error": f"{tool_name} requires a scheduled_task_id "
                        "from sys_scheduled_task_list"
                    }
                )
            if tool_name == "sys_scheduled_task_delete":
                resp = await server_client.delete(task_url, timeout=30.0)
            else:
                payload = {k: args[k] for k in _SCHEDULED_TASK_UPDATE_FIELDS if k in args}
                refusal = await _scheduled_task_session_fields_refusal(
                    get_server_info, tool_name, payload
                )
                if refusal is not None:
                    return refusal
                resp = None
                if project_name is not None:
                    # Confirm the task first so a bad id doesn't leave a new project behind.
                    existing = await server_client.get(task_url, timeout=30.0)
                    if existing.status_code >= 400:
                        resp = existing
                    else:
                        payload["project_id"] = await _project_id_for_name(
                            server_client, project_name
                        )
                if resp is None:
                    resp = await server_client.patch(
                        task_url, json=payload, headers=mutation_headers, timeout=30.0
                    )
        else:  # pragma: no cover — routing guarantees a known name
            return json.dumps({"error": f"unknown scheduled-task tool {tool_name!r}"})
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"error": f"{tool_name} failed: {exc}"})

    if resp.status_code >= 400:
        return json.dumps(
            {"error": f"server returned {resp.status_code}", "details": resp.text[:1000]}
        )
    return json.dumps(resp.json())


# Item fields sys_user_inbox_list returns; the full body stays in the Inbox.
_USER_INBOX_LIST_FIELDS = (
    "id",
    "created_at",
    "kind",
    "title",
    "topic",
    "links",
    "status",
    "resolution",
    "resolution_action",
    "feedback_text",
    "expires_at",
)
_USER_INBOX_BODY_PREVIEW_CHARS = 300
_USER_INBOX_LIST_PAGE = 100
_USER_INBOX_LIST_MAX_PAGES = 3


async def _execute_user_inbox_tool(
    tool_name: str,
    arguments: str,
    *,
    server_client: httpx.AsyncClient | None,
    conversation_id: str | None,
) -> str:
    """
    Runner-local handler for ``sys_user_inbox_post`` and ``sys_user_inbox_list``.

    Proxies the server's ``/v1/inbox/items`` endpoints. Posts carry the
    session as the orchestration source, which the server requires and
    checks against this runner.

    :param tool_name: ``"sys_user_inbox_post"`` or ``"sys_user_inbox_list"``.
    :param arguments: JSON-encoded arguments string from the LLM.
    :param server_client: HTTP client pointed at the Omnigent server; ``None``
        returns an error string.
    :param conversation_id: Session whose tool call is being dispatched.
    :returns: Tool output JSON string.
    """
    from omnigent.tools.builtins.user_inbox import USER_INBOX_LIST_WINDOW_DAYS

    if server_client is None:
        return json.dumps({"error": f"{tool_name} requires server access"})
    try:
        args: _JsonObject = json.loads(arguments) if arguments.strip() else {}
    except json.JSONDecodeError:
        return json.dumps({"error": f"{tool_name}: malformed JSON arguments"})
    if not isinstance(args, dict):
        return json.dumps({"error": f"{tool_name}: arguments must be an object"})

    def _server_error(resp: httpx.Response) -> str:
        if resp.status_code == 404:
            return json.dumps(
                {
                    "error": f"{tool_name}: this server does not support Inbox items "
                    "(the proactive_agent feature is off or the server is older)"
                }
            )
        return json.dumps(
            {"error": f"server returned {resp.status_code}", "details": resp.text[:500]}
        )

    try:
        if tool_name == "sys_user_inbox_post":
            if conversation_id is None:
                return json.dumps({"error": f"{tool_name} requires a session"})
            resp = await server_client.post(
                "/v1/inbox/items",
                json=args,
                headers={ORCHESTRATION_SOURCE_HEADER: conversation_id},
                timeout=30.0,
            )
            if resp.status_code >= 400:
                return _server_error(resp)
            return json.dumps(resp.json())
        created_after = int(time.time()) - USER_INBOX_LIST_WINDOW_DAYS * 86_400
        items: list[_JsonObject] = []
        cursor: str | None = None
        for _ in range(_USER_INBOX_LIST_MAX_PAGES):
            params: dict[str, str | int] = {
                "created_after": created_after,
                "limit": _USER_INBOX_LIST_PAGE,
            }
            if cursor is not None:
                params["after"] = cursor
            resp = await server_client.get(
                "/v1/inbox/items",
                params=params,
                headers={ORCHESTRATION_SOURCE_HEADER: conversation_id}
                if conversation_id is not None
                else None,
                timeout=30.0,
            )
            if resp.status_code >= 400:
                return _server_error(resp)
            page = resp.json()
            for item in page.get("data", []):
                summary = {field: item.get(field) for field in _USER_INBOX_LIST_FIELDS}
                summary["body_preview"] = str(item.get("body_md") or "")[
                    :_USER_INBOX_BODY_PREVIEW_CHARS
                ]
                summary["action_labels"] = [
                    action.get("label") for action in item.get("actions") or []
                ]
                items.append(summary)
            cursor = page.get("next_cursor")
            if not cursor:
                break
        return json.dumps(
            {
                "items": items,
                "window_days": USER_INBOX_LIST_WINDOW_DAYS,
                # More items exist than were read; the oldest are not listed.
                "truncated": bool(cursor),
            }
        )
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"error": f"{tool_name} failed: {exc}"})


# Servers (or tool calls) known to expose ``/v1/memory``, so a turn pays for the
# ``/v1/info`` probe once per connection rather than once per tool call.
_memory_capable_clients: weakref.WeakSet[httpx.AsyncClient] = weakref.WeakSet()
_MEMORY_UNAVAILABLE = (
    "long-term memory is not available on this server (it is disabled or too old); "
    "continue without it"
)


async def _server_has_memory(server_client: httpx.AsyncClient) -> bool:
    """
    Whether the server advertises ``memory`` in ``/v1/info``.

    :param server_client: HTTP client pointed at the Omnigent server.
    :returns: ``True`` when ``/v1/memory`` is mounted and enabled.
    """
    if server_client in _memory_capable_clients:
        return True
    info = await server_client.get("/v1/info", timeout=30.0)
    if info.status_code >= 400 or info.json().get("memory") is not True:
        return False
    _memory_capable_clients.add(server_client)
    return True


async def _execute_memory_tool(
    tool_name: str,
    arguments: str,
    *,
    server_client: httpx.AsyncClient | None,
    conversation_id: str | None = None,
) -> str:
    """
    Runner-local handler for the ``memory_*`` family.

    Proxies the Omnigent server's ``/v1/memory`` REST endpoints over
    ``server_client``. The calling session rides in the orchestration-source
    header so the server can check it is the owner's, private, and bound to this
    runner; the owner of the memory is derived there, never from the arguments.

    :param tool_name: One of the ``memory_*`` names.
    :param arguments: JSON-encoded arguments string from the LLM.
    :param server_client: HTTP client pointed at the Omnigent server; ``None``
        returns an error string.
    :param conversation_id: Session whose tool call is being dispatched.
    :returns: Tool output JSON string.
    """
    if server_client is None:
        return json.dumps({"error": f"{tool_name} requires server access"})
    try:
        args: _JsonObject = json.loads(arguments) if arguments.strip() else {}
    except json.JSONDecodeError:
        return json.dumps({"error": f"{tool_name}: malformed JSON arguments"})
    if not isinstance(args, dict):
        return json.dumps({"error": f"{tool_name}: arguments must be an object"})
    headers = {ORCHESTRATION_SOURCE_HEADER: conversation_id} if conversation_id else None
    raw_path = args.get("path")
    if tool_name in ("memory_get", "memory_write", "memory_delete") and not isinstance(
        raw_path, str
    ):
        return json.dumps({"error": f"{tool_name} requires a string 'path'"})
    path = raw_path if isinstance(raw_path, str) else ""
    try:
        if not await _server_has_memory(server_client):
            return json.dumps({"error": _MEMORY_UNAVAILABLE})
        if tool_name == "memory_search":
            payload = {k: args[k] for k in ("query", "path_prefix", "limit") if k in args}
            resp = await server_client.post(
                "/v1/memory/search", json=payload, headers=headers, timeout=30.0
            )
        elif tool_name == "memory_get":
            resp = await server_client.get(
                "/v1/memory/entry", params={"path": path}, headers=headers, timeout=30.0
            )
        elif tool_name == "memory_list":
            params: dict[str, str] = {}
            for arg, param in (("path_prefix", "prefix"), ("page_token", "page_token")):
                value = args.get(arg)
                if isinstance(value, str):
                    params[param] = value
            resp = await server_client.get(
                "/v1/memory/entries", params=params or None, headers=headers, timeout=30.0
            )
        elif tool_name == "memory_write":
            payload = {k: args[k] for k in ("path", "content", "description") if k in args}
            resp = await server_client.put(
                "/v1/memory/entry", json=payload, headers=headers, timeout=30.0
            )
        elif tool_name == "memory_delete":
            resp = await server_client.delete(
                "/v1/memory/entry", params={"path": path}, headers=headers, timeout=30.0
            )
        else:  # pragma: no cover — routing guarantees a known name
            return json.dumps({"error": f"unknown memory tool {tool_name!r}"})
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"error": f"{tool_name} failed: {exc}"})

    if resp.status_code >= 400:
        return json.dumps(
            {"error": f"server returned {resp.status_code}", "details": resp.text[:500]}
        )
    return json.dumps(_with_memory_dates(resp.json()))


def _with_memory_dates(value: object) -> object:
    """
    Show a memory result's Unix timestamps as UTC dates, e.g. ``"2026-11-15"``.

    A date tells the model how old a memory is; an epoch number does not.

    :param value: A decoded ``/v1/memory`` response.
    :returns: The same structure with ``created_at`` and ``updated_at`` as dates.
    """
    if isinstance(value, list):
        return [_with_memory_dates(item) for item in value]
    if not isinstance(value, dict):
        return value
    converted: dict[str, object] = {}
    for key, item in value.items():
        if key in ("created_at", "updated_at") and type(item) is int and item >= 0:
            try:
                converted[key] = datetime.fromtimestamp(item, UTC).strftime("%Y-%m-%d")
            except (OverflowError, OSError, ValueError):
                converted[key] = item
        else:
            converted[key] = _with_memory_dates(item)
    return converted


@dataclass
class _ParsedTitle:
    """
    A child-session title split into its agent + instance components.

    :param agent: The agent/tool segment, e.g. ``"researcher"`` or
        ``"claude-native-ui"``; ``None`` when the title has no colon
        (a top-level/legacy row that isn't a sub-agent).
    :param title: The instance label segment, e.g. ``"auth"`` or
        ``"1"``; ``None`` in the same no-colon case.
    """

    agent: str | None
    title: str | None


def _parse_session_title(raw_title: str | None) -> _ParsedTitle:
    """
    Split a child-session title into agent + instance label.

    Mirrors the server's ``_child_session_summary_from_conversation``
    parse: the canonical ``"<agent>:<title>"`` form written by
    ``sys_session_send``, plus the 3-segment ``"ui:<agent>:<label>"``
    form written by the Web UI "Add agent" flow. Legacy closed suffixes
    are stripped before parsing so display/tool output stays human
    readable. Returns both fields ``None`` when the title has no colon
    (a top-level conversation that is not a sub-agent).

    :param raw_title: The conversation ``title``, e.g.
        ``"researcher:auth"`` or ``"ui:claude-native-ui:1"``; may be
        ``None``.
    :returns: The parsed agent/title pair.
    """
    display_title = title_without_closed_marker(raw_title)
    if not display_title or ":" not in display_title:
        return _ParsedTitle(agent=None, title=None)
    head, _, tail = display_title.partition(":")
    if head == "ui" and ":" in tail:
        agent, _, label = tail.partition(":")
        return _ParsedTitle(agent=agent, title=label)
    return _ParsedTitle(agent=head, title=tail)


def _text_from_api_content(content: object) -> str:
    """
    Join the text blocks of an API message ``content`` array.

    :param content: The ``content`` field of an API message item — a
        list of blocks like ``{"type": "output_text", "text": "..."}``.
    :returns: The concatenated text, or ``""`` when there is none.
    """
    if not isinstance(content, list):
        return ""
    parts = [
        block["text"]
        for block in content
        if isinstance(block, dict) and isinstance(block.get("text"), str)
    ]
    return " ".join(parts)


def _project_api_item(
    item: _JsonObject,
    *,
    max_chars: int = _ACTIVITY_MAX_CHARS,
    offset_chars: int = 0,
) -> _ProjectedHistoryItem:
    """
    Project a REST API conversation item into the compact peek shape with
    truncation metadata.

    Mirrors :func:`omnigent.tools.builtins.spawn._project_activity_item`
    but reads the API item JSON returned by
    ``GET /v1/sessions/{id}/items`` (``ConversationItem.to_api_dict()``).
    """
    itype = _optional_string(item.get("type"))
    common: _JsonObject = {
        "id": _optional_string(item.get("id")),
        "created_at": item.get("created_at"),
    }
    if itype == "function_call":
        raw_args = _optional_string(item.get("arguments"))
        if raw_args is None:
            args_window: str | None = None
            truncated = False
            remaining = 0
        else:
            args_window, truncated, remaining = _slice_window(
                raw_args,
                max_chars=max_chars,
                offset_chars=offset_chars,
            )
        projected: _JsonObject = {
            "type": "function_call",
            "tool": _optional_string(item.get("name")),
            "args": args_window,
        }
        call_id = _optional_string(item.get("call_id"))
        if call_id is not None:
            projected["call_id"] = call_id
        return _ProjectedHistoryItem(
            item={**common, **projected},
            truncated=truncated,
            remaining_chars=remaining,
        )
    if itype == "function_call_output":
        output = item.get("output")
        rendered = output if isinstance(output, str) else json.dumps(output)
        output_window, truncated, remaining = _slice_window(
            rendered,
            max_chars=max_chars,
            offset_chars=offset_chars,
        )
        projected = {
            "type": "function_call_output",
            "output": output_window,
        }
        call_id = _optional_string(item.get("call_id"))
        if call_id is not None:
            projected["call_id"] = call_id
        tool = _optional_string(item.get("name"))
        if tool is not None:
            projected["tool"] = tool
        return _ProjectedHistoryItem(
            item={**common, **projected},
            truncated=truncated,
            remaining_chars=remaining,
        )
    if itype == "message":
        text_window, truncated, remaining = _slice_window(
            _text_from_api_content(item.get("content")),
            max_chars=max_chars,
            offset_chars=offset_chars,
        )
        return _ProjectedHistoryItem(
            item={
                **common,
                "type": "message",
                "role": _optional_string(item.get("role")),
                "text": text_window,
            },
            truncated=truncated,
            remaining_chars=remaining,
        )
    return _ProjectedHistoryItem(
        item={**common, "type": itype},
        truncated=False,
        remaining_chars=0,
    )


async def _execute_session_query_tool(
    tool_name: str,
    arguments: str,
    *,
    conversation_id: str | None,
    server_client: httpx.AsyncClient | None,
    agent_spec: AgentSpec | None = None,
) -> str:
    """
    Runner-local handler for ``sys_session_get_history`` / ``sys_session_list`` /
    ``sys_session_close``.

    The runner is a separate subprocess from the Omnigent server and has no
    in-process ``ConversationStore`` (same constraint as
    :func:`_execute_comment_tool`). These tools therefore dispatch to the
    Omnigent server's existing REST endpoints over ``server_client``:

    - ``sys_session_list`` → ``GET /v1/sessions/{caller}/child_sessions``
    - ``sys_session_get_history`` → ``GET /v1/sessions/{target}/items``
    - ``sys_session_get_info`` → ``GET /v1/sessions/{target}`` (plus
      best-effort runner connectivity and host readiness lookups)
    - ``sys_session_close`` → ``GET`` the target snapshot then ``PATCH
      /v1/sessions/{target}`` with a tombstoned title
    - ``sys_session_share`` → ``PUT /v1/sessions/{target}/permissions``
      with the grantee + numeric level

    Output shapes mirror the in-process tools in
    :mod:`omnigent.tools.builtins.spawn` so the LLM sees identical
    results regardless of executor. No new identity handling is
    introduced: access control is whatever the server already enforces
    on those endpoints for ``server_client`` — the same posture as
    :func:`_execute_subagent_tool`.

    :param tool_name: ``"sys_session_get_history"``, ``"sys_session_list"``,
        ``"sys_session_close"``, ``"sys_session_get_info"``, or
        ``"sys_session_share"``.
    :param arguments: JSON-encoded arguments string from the LLM, e.g.
        ``'{"conversation_id": "conv_abc123", "tail_items": 5}'``.
    :param conversation_id: The calling session id, e.g. ``"conv_root1"``;
        used as the parent for ``sys_session_list``.
    :param server_client: HTTP client pointed at the Omnigent server; ``None``
        if unavailable (returns an error string).
    :param agent_spec: The session's :class:`AgentSpec`. Used only by
        ``sys_session_share`` to read the spec's
        ``agent_session_sharing:`` policy (the server can't see it, so
        the runner is the gate). ``None`` when no spec is available —
        sharing then fails closed.
    :returns: Tool output JSON string matching the in-process tool shape.
    """
    if server_client is None:
        return json.dumps({"error": f"{tool_name} requires server access"})
    if conversation_id is None:
        return json.dumps({"error": f"{tool_name} requires a session id"})
    try:
        args: _JsonObject = json.loads(arguments) if arguments.strip() else {}
    except json.JSONDecodeError:
        return json.dumps({"error": f"{tool_name}: malformed JSON arguments"})

    if tool_name == "sys_session_list":
        project = args.get("project")
        if project is not None and not isinstance(project, str):
            return json.dumps({"error": "project must be a project name string"})
        agent_name = args.get("agent_name")
        include_archived = args.get("include_archived") is True
        archived = args.get("archived", "include" if include_archived else "exclude")
        if archived not in ("exclude", "include", "only"):
            return json.dumps(
                {"error": "sys_session_list 'archived' must be one of exclude, include, only"}
            )
        visibility = args.get("visibility", _SESSION_LIST_DEFAULT_VISIBILITY)
        if visibility not in _SESSION_LIST_VISIBILITIES:
            return json.dumps(
                {
                    "error": (
                        "sys_session_list: visibility must be one of "
                        + ", ".join(repr(v) for v in _SESSION_LIST_VISIBILITIES)
                    )
                }
            )
        include_archived = archived != "exclude"
        created_by_this_session = args.get("created_by_this_session") is True
        window = _discovery_list_window(
            args,
            tool_name,
            ("sessions",),
            _session_list_filters(
                agent_name,
                include_archived,
                visibility,
                archived=archived,
                project=project,
                created_by_this_session=created_by_this_session,
            ),
        )
        if isinstance(window, str):
            return window
        limit, cursor_state, continued = window
        return await _session_list_via_rest(
            conversation_id,
            server_client,
            agent_name,
            include_archived=include_archived,
            visibility=visibility,
            project=project,
            created_by_this_session=created_by_this_session,
            limit=limit,
            cursor_state=cursor_state,
            continued=continued,
            archived=archived,
        )
    if tool_name == "sys_session_search":
        return await _session_search_via_rest(args, server_client)
    if tool_name == "sys_session_get_history":
        return await _session_get_history_via_rest(args, server_client)
    if tool_name == "sys_session_get_startup_observation_v1":
        return await _session_startup_observation_v1_via_rest(args, conversation_id, server_client)
    if tool_name == "sys_session_get_info":
        return await _session_get_info_via_rest(args, conversation_id, server_client)
    if tool_name == "sys_session_share":
        return await _session_share_via_rest(args, conversation_id, server_client, agent_spec)
    return await _session_close_via_rest(args, conversation_id, server_client)


async def _session_startup_observation_v1_via_rest(
    args: _JsonObject,
    conversation_id: str,
    server_client: httpx.AsyncClient,
) -> str:
    """Negotiate the exact registered path before any diagnostic GET; no ordinary fallback."""
    from urllib.parse import quote

    target = args.get("session_id", conversation_id)
    if set(args) - {"session_id"} or not isinstance(target, str) or not target:
        return json.dumps({"error": "startup observation v1 accepts only a non-empty session_id"})
    path = f"/v1/sessions/{quote(target, safe='')}/startup-observation/v1"

    def unknown(reason: str) -> str:
        return json.dumps(
            {
                "session_id": target,
                "startup_observation": {
                    "schema_version": 1,
                    "status": "unknown",
                    "reason": reason,
                    "admission": "not_evaluated",
                },
            }
        )

    headers = {"X-Omnigent-Permission-Tiers": "1"}
    try:
        async with asyncio.timeout(2.0):
            negotiation = await server_client.options(
                path,
                headers=headers,
                follow_redirects=False,
                timeout=2.0,
            )
    except (TimeoutError, httpx.RequestError):
        return unknown("server_support_unknown")
    if negotiation.status_code in (401, 403):
        return json.dumps({"session_id": target, "error": "access_denied"})
    if negotiation.status_code == 404:
        # May be an old route table OR owner-scoped concealment: do not infer which.
        return unknown("server_support_unknown")
    if (
        negotiation.status_code != 200
        or negotiation.headers.get("X-Omnigent-Startup-Observation") != "1"
    ):
        return unknown("server_support_unknown")
    try:
        contract = negotiation.json()
    except ValueError:
        return unknown("server_support_unknown")
    if (
        not isinstance(contract, dict)
        or type(contract.get("version")) is not int
        or contract != {"protocol": "permission_startup_observation", "version": 1}
    ):
        return unknown("server_support_unknown")
    try:
        async with asyncio.timeout(2.0):
            response = await server_client.get(
                path,
                headers=headers,
                follow_redirects=False,
                timeout=2.0,
            )
    except (TimeoutError, httpx.RequestError):
        return unknown("server_observation_unavailable")
    if response.status_code in (401, 403):
        return json.dumps({"session_id": target, "error": "access_denied"})
    if response.status_code != 200:
        return unknown("server_observation_unavailable")
    try:
        payload = response.json()
    except ValueError:
        return unknown("server_observation_unavailable")
    raw = payload.get("startup_observation") if isinstance(payload, dict) else None
    if (
        not isinstance(payload, dict)
        or payload.get("id") != target
        or not isinstance(raw, dict)
        or type(raw.get("schema_version")) is not int
        or raw.get("schema_version") != 1
        or raw.get("admission") != "not_evaluated"
    ):
        return unknown("server_observation_unsupported")
    return json.dumps({"session_id": target, "startup_observation": raw})


async def _runner_online_or_none(
    runner_id: str | None,
    server_client: httpx.AsyncClient,
) -> bool | None:
    """
    Resolve a runner's live connectivity via ``GET /v1/runners/{id}/status``.

    Best-effort: returns ``None`` when no runner is bound or the status
    lookup fails, so ``sys_session_get_info`` degrades to "connectivity
    unknown" rather than erroring on a transient runner-status hiccup.

    :param runner_id: The session's bound runner id, or ``None``.
    :param server_client: HTTP client pointed at the Omnigent server.
    :returns: ``True``/``False`` from the status endpoint, or ``None``
        when unbound or the lookup is inconclusive.
    """
    if not runner_id:
        return None
    try:
        resp = await server_client.get(f"/v1/runners/{runner_id}/status", timeout=30.0)
    except Exception:  # noqa: BLE001
        return None
    if resp.status_code != 200:
        return None
    online = resp.json().get("online")
    return online if isinstance(online, bool) else None


async def _host_detail_or_none(
    host_id: str | None,
    server_client: httpx.AsyncClient,
    *,
    diagnostics: dict[str, str] | None = None,
) -> _JsonObject | None:
    """Return the bound host's ``GET /v1/hosts/{id}`` detail, best-effort."""
    if not host_id:
        return None
    try:
        resp = await server_client.get(f"/v1/hosts/{host_id}", timeout=30.0)
        resp.raise_for_status()
        detail = resp.json()
    except Exception:  # noqa: BLE001
        if diagnostics is not None:
            diagnostics["host_lookup_reason"] = "host_lookup_unavailable"
        return None
    if not isinstance(detail, dict) and diagnostics is not None:
        diagnostics["host_lookup_reason"] = "host_lookup_invalid_response"
    return detail if isinstance(detail, dict) else None


def _configured_harnesses(host: _JsonObject | None) -> _JsonObject | None:
    """Return a host detail's reported harness readiness map, if any."""
    readiness = host.get("configured_harnesses") if host is not None else None
    return readiness if isinstance(readiness, dict) else None


async def _host_harnesses_or_none(
    host_id: str | None,
    server_client: httpx.AsyncClient,
) -> _JsonObject | None:
    """Return the bound host's reported harness readiness, best-effort."""
    return _configured_harnesses(await _host_detail_or_none(host_id, server_client))


def _session_info_runner_state(
    runner_online: bool | None,
    host_id: str | None,
    host: _JsonObject | None,
    *,
    harness: str | None = None,
    host_resumable: bool = False,
    host_inherited: bool = False,
    closed: bool = False,
) -> tuple[str | None, str | None]:
    """
    Say whether a session can take its next turn, and why when it cannot.

    A host restart stops every runner on it; a child borrowing its parent's
    runner keeps the stopped binding until a message reaches it, and that
    message starts or reattaches a runner on the still-online host. A closed
    session accepts no message at all, and a host that cannot launch the
    session's harness starts no runner, so neither reads ``relaunchable``.

    :param runner_online: Bound runner connectivity; ``False`` for a stopped
        runner or a host session with no runner bound, ``None`` when unknown.
    :param host_id: The session's effective host — its own, else its nearest
        host-bound ancestor's — or ``None``.
    :param host: That host's detail, or ``None`` when not read.
    :param harness: The session's effective harness, when reported.
    :param host_resumable: Whether the bound host is a dormant managed host
        the server wakes in place on the next message.
    :param host_inherited: Whether only an ancestor is bound to the host;
        a message to this session cannot wake that ancestor's host.
    :param closed: Whether the session is closed to new input.
    :returns: ``(state, reason)`` — ``online``, ``relaunchable`` or
        ``offline`` with a reason for the last two; ``(None, None)`` when
        the runner or host state is unknown or there is no host.
    """
    if runner_online is True:
        return "online", None
    if runner_online is None or host_id is None or host is None:
        return None, None
    name = _optional_string(host.get("name")) or host_id
    status = host.get("status")
    if status == "online":
        from omnigent.harness_availability import harness_launch_availability

        available, unavailable_reason = harness_launch_availability(
            harness, _configured_harnesses(host)
        )
        if available is False:
            return "offline", (
                f"Host {name} is online but cannot launch harness {harness} "
                f"({unavailable_reason}); install or configure it on that host."
            )
    elif status == "offline":
        if host_inherited:
            return "offline", (
                f"Host {name} is offline; this session inherits its host and cannot wake it. "
                "Reconnect the host or wake it through a host-bound ancestor, then retry "
                "this session."
            )
        if not host_resumable:
            return "offline", (
                f"Host {name} is offline; the session cannot take a turn until "
                "that host reconnects."
            )
    else:
        return None, None
    if closed:
        return "offline", (
            "Session is closed; a new message is rejected, so no runner is started."
        )
    if status == "online":
        return "relaunchable", (
            f"Runner stopped (host restart or stop); host {name} is online, so the "
            "next message starts or reattaches it. No archive needed."
        )
    return "relaunchable", (
        f"Host {name} is asleep and resumable; the next message wakes it and "
        "starts its runner. No archive needed."
    )


# Cap on ``sys_session_get_info``'s ``session_ids`` fan-out; 20 parallel
# snapshot GETs (each plus best-effort runner/host lookups) is the bound.
_SESSION_INFO_MAX_IDS = 20

# Per-item transport-failure prefix. The single-session path rewrites it to
# the legacy ``sys_session_get_info failed: <exc>`` message.
_SESSION_INFO_LOOKUP_FAILED_PREFIX = "lookup_failed: "


async def _project_name_or_none(
    project_id: str | None,
    server_client: httpx.AsyncClient,
) -> str | None:
    """Return the name of the caller's project ``project_id``, best-effort."""
    if not project_id:
        return None
    try:
        resp = await server_client.get(
            f"/v1/projects/{_route_identifier(project_id, 'Project')}", timeout=30.0
        )
        if resp.status_code != 200:
            _logger.debug("Project %s name read returned HTTP %s", project_id, resp.status_code)
            return None
        return _optional_string(resp.json().get("name"))
    except Exception:
        _logger.debug("Project %s name read failed", project_id, exc_info=True)
        return None


_SESSION_USAGE_TOKEN_FIELDS = (
    "input_tokens",
    "output_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
    "total_tokens",
)


def _session_usage_projection(snap: _JsonObject) -> _JsonObject | None:
    """
    Project a usage-inclusive session snapshot into ``sys_session_get_info``'s ``usage``.

    Token totals sum the per-model buckets the server reports; a bucket no
    model recorded stays ``None`` rather than reading as zero.

    :param snap: ``GET /v1/sessions/{id}?include_usage=true`` body, e.g.
        ``{"total_cost_usd": 0.42, "usage_by_model": {"m": {"input_tokens": 12}}}``.
    :returns: ``{"total_cost_usd", "cost_hidden", <token totals>, "by_model"}``,
        or ``None`` when the server skipped the usage aggregate.
    """
    if snap.get("usage_included") is False:
        return None
    raw_by_model = snap.get("usage_by_model")
    by_model = (
        {model: usage for model, usage in raw_by_model.items() if isinstance(usage, dict)}
        if isinstance(raw_by_model, dict)
        else {}
    )
    token_totals: dict[str, int | None] = {}
    for field in _SESSION_USAGE_TOKEN_FIELDS:
        counts = [usage.get(field) for usage in by_model.values()]
        recorded = [
            count for count in counts if isinstance(count, int) and not isinstance(count, bool)
        ]
        token_totals[field] = sum(recorded) if recorded else None
    cost = snap.get("total_cost_usd")
    return {
        # Null means unpriced or hidden by the operator, never a priced $0.
        "total_cost_usd": (
            float(cost) if isinstance(cost, int | float) and not isinstance(cost, bool) else None
        ),
        "cost_hidden": snap.get("cost_hidden") is True,
        **token_totals,
        "by_model": by_model,
    }


async def _session_get_info_via_rest(
    args: _JsonObject,
    conversation_id: str,
    server_client: httpx.AsyncClient,
) -> str:
    """
    Return session metadata snapshots via ``GET /v1/sessions/{id}``.

    Single-session form: ``args["session_id"]`` (falling back to the caller's
    own ``conversation_id`` when omitted) describes one session as a flat
    object, unchanged from before. Multi-session form: ``args["session_ids"]``
    (1..:data:`_SESSION_INFO_MAX_IDS`, de-duplicated, input order kept)
    describes each target and always returns ``{"sessions": [...]}`` — even
    for one id. An inaccessible or unknown id yields its own
    ``{"session_id", "error"}`` item and never fails the whole call.

    Per item, projects the snapshot fields — status, title, agent binding,
    runner binding, host and its reported harness readiness, reasoning
    effort, effective model, server-resolved permission mode, parent linkage,
    workspace / git branch, project,
    persisted last-activity time, the outstanding approval prompts, and the
    snapshot's durations and runtime facts (session age, idle time, current
    running period, cost, context usage, last error, archive state / reason,
    keep-warm state, last-message excerpt). Durations are derived on the
    server's clock:
    ``as_of`` is the response's HTTP ``Date`` header (fallback: the runner's
    clock), and ``age_seconds`` / ``idle_seconds`` / ``running_seconds`` are
    ``as_of`` minus the corresponding server-stamped timestamp, floored at 0.

    Runner connectivity is resolved best-effort via
    ``GET /v1/runners/{id}/status`` (``runner_online`` is ``None`` when the
    lookup fails or no runner is bound); host readiness is likewise
    best-effort via ``GET /v1/hosts/{id}``, and per item only when
    ``args["include_host_readiness"]`` allows it (default ``True`` for the
    single-session form, ``False`` for the ``session_ids`` form, so a
    supervisor reading many children does not fan out one host-readiness
    GET per item). An item whose runner stopped also reads its host's status
    (the session's effective host: a hostless child borrows its nearest
    host-bound ancestor's) to report ``runner_state``: ``relaunchable`` when
    the host is online and can launch the session's harness, or when it is a
    dormant resumable managed host; ``offline`` when the host is offline and
    not resumable, cannot launch the harness, or the session is closed. The
    project name is read best-effort. Use ``sys_session_get_history`` for the
    full transcript.

    Maps a 404 to ``session_not_found`` and 401/403 to ``access_denied``
    (the server denied the read, so from the caller's vantage the target is
    one it may not see).

    With ``include_usage`` the snapshot also carries the spawn-tree usage
    aggregate, projected as ``usage``; it is opt-in because the aggregate
    reads every descendant session.

    :param args: Parsed tool arguments; optional ``session_id`` or
        ``session_ids`` (mutually exclusive), plus optional bool
        ``include_host_readiness`` and ``include_usage``.
    :param conversation_id: The caller's own session id, used as the default
        target when ``session_id`` is omitted.
    :param server_client: HTTP client pointed at the Omnigent server.
    :returns: JSON metadata object, or ``{"sessions": [item, ...]}``; a JSON
        error object on a bad argument combination.
    """
    if "elicitation_id" in args or "decision_ref" in args:
        return await _child_approval_status_via_rest(args, conversation_id, server_client)
    raw_single = args.get("session_id")
    raw_host_readiness = args.get("include_host_readiness")
    if raw_host_readiness is not None and not isinstance(raw_host_readiness, bool):
        return json.dumps(
            {"error": "sys_session_get_info 'include_host_readiness' must be a boolean"}
        )
    include_usage = args.get("include_usage") is True
    if "session_ids" not in args:
        include_host_readiness = True if raw_host_readiness is None else raw_host_readiness
        target = raw_single or conversation_id
        if not isinstance(target, str) or not target:
            return json.dumps(
                {"error": "sys_session_get_info requires a non-empty 'session_id' string"}
            )
        item = await _session_info_item(
            target,
            server_client,
            include_host_readiness=include_host_readiness,
            include_usage=include_usage,
        )
        error = item.get("error")
        if error is None:
            return json.dumps(item)
        if isinstance(error, str) and error.startswith(_SESSION_INFO_LOOKUP_FAILED_PREFIX):
            detail = error[len(_SESSION_INFO_LOOKUP_FAILED_PREFIX) :]
            return json.dumps({"error": f"sys_session_get_info failed: {detail}"})
        if isinstance(error, str) and error.startswith("sys_session_get_info returned "):
            return json.dumps({"error": error})
        return json.dumps({"error": error, "session_id": target})

    if raw_single:
        return json.dumps(
            {"error": "sys_session_get_info: pass session_id or session_ids, not both"}
        )
    raw_many = args.get("session_ids")
    include_host_readiness = False if raw_host_readiness is None else raw_host_readiness
    invalid_ids_rule = (
        "sys_session_get_info: 'session_ids' must be a non-empty list of "
        f"non-empty strings (max {_SESSION_INFO_MAX_IDS})"
    )
    if not isinstance(raw_many, list) or not raw_many:
        return json.dumps({"error": invalid_ids_rule})
    if len(raw_many) > _SESSION_INFO_MAX_IDS:
        return json.dumps(
            {
                "error": (
                    f"sys_session_get_info: 'session_ids' accepts at most "
                    f"{_SESSION_INFO_MAX_IDS} entries"
                )
            }
        )
    targets: list[str] = []
    for value in raw_many:
        if not isinstance(value, str) or not value:
            return json.dumps({"error": invalid_ids_rule})
        if value not in targets:
            targets.append(value)
    items = await asyncio.gather(
        *(
            _session_info_item(
                target,
                server_client,
                include_host_readiness=include_host_readiness,
                include_usage=include_usage,
            )
            for target in targets
        )
    )
    return json.dumps({"sessions": list(items)})


async def _child_approval_status_via_rest(
    args: _JsonObject, conversation_id: str, server_client: httpx.AsyncClient
) -> str:
    unavailable = json.dumps({"status": "unavailable"})
    if args.keys() != {"session_id", "elicitation_id", "decision_ref"}:
        return unavailable
    try:
        target_id = _route_identifier(args["session_id"], "Session")
        elicitation_id = _route_identifier(args["elicitation_id"], "Elicitation")
        decision_ref = args["decision_ref"]
        if not isinstance(decision_ref, str) or not re.fullmatch(r"[0-9a-f]{32}", decision_ref):
            return unavailable
        response = await server_client.get(
            f"{_session_url(conversation_id)}/child-approvals/{target_id}/{elicitation_id}",
            params={"decision_ref": decision_ref},
            timeout=8.0,
        )
        payload = _string_object_dict(response.json()) if response.status_code == 200 else None
        status = payload.get("status") if payload is not None else None
    except (ValueError, httpx.HTTPError):
        return unavailable
    if status == "blocked" and payload is not None and payload.get("reason") == "turn_failed":
        return json.dumps({"status": "blocked", "reason": "turn_failed"})
    if status in ("pending", "acknowledged", "uncertain", "undelivered", "continued"):
        return json.dumps({"status": status})
    return unavailable


def _session_info_duration(as_of: int, value: object) -> int | None:
    """
    Seconds between a server-stamped timestamp and the server's ``as_of``.

    :param as_of: Server clock (epoch seconds) at snapshot time.
    :param value: The stamped timestamp; non-integers (including ``bool``)
        yield ``None``.
    :returns: ``max(0, as_of - value)`` seconds, or ``None`` when *value* is
        not an int.
    """
    if isinstance(value, int) and not isinstance(value, bool):
        return max(0, as_of - value)
    return None


def _session_info_as_of(resp: httpx.Response) -> int:
    """
    Read the server clock from a snapshot response's HTTP ``Date`` header.

    :param resp: The ``GET /v1/sessions/{id}`` response.
    :returns: The header as epoch seconds; the runner's own clock when the
        header is absent or unparsable.
    """
    raw_date = resp.headers.get("date")
    if raw_date:
        try:
            return int(parsedate_to_datetime(raw_date).timestamp())
        except (TypeError, ValueError):
            pass
    return int(time.time())


def _session_info_context_fraction(tokens: object, window: object) -> float | None:
    """
    Token occupancy as a fraction of the model's context window.

    :param tokens: Snapshot ``last_total_tokens``.
    :param window: Snapshot ``context_window``.
    :returns: ``round(tokens / window, 3)`` (unclamped) when *tokens* is a
        non-negative int and *window* a positive int, else ``None``. Zero
        tokens is a valid reading (``0.0``), not a missing one.
    """
    if (
        isinstance(tokens, int)
        and not isinstance(tokens, bool)
        and tokens >= 0
        and isinstance(window, int)
        and not isinstance(window, bool)
        and window > 0
    ):
        return round(tokens / window, 3)
    return None


async def _session_info_item(
    target: str,
    server_client: httpx.AsyncClient,
    *,
    include_host_readiness: bool = True,
    include_usage: bool = False,
) -> _JsonObject:
    """
    Project one session's snapshot into a ``sys_session_get_info`` item.

    :param target: Session/conversation id to describe.
    :param server_client: HTTP client pointed at the Omnigent server.
    :param include_host_readiness: When ``True``, attach the bound host's
        ``configured_harnesses`` map; when ``False``, skip the host lookup
        entirely and omit the key.
    :returns: The metadata item, or an ``{"error", "session_id"}`` object
        (``session_not_found`` / ``access_denied`` / ``lookup_failed: …`` /
        non-200 status).
    """
    try:
        # ``status`` is projected, so keep the live-status probe on a cache miss.
        resp = await _get_session_metadata(
            server_client,
            target,
            timeout=30.0,
            include_usage=include_usage,
            include_live_status=True,
            include_preview=True,
        )
    except Exception as exc:  # noqa: BLE001
        return {
            "error": f"{_SESSION_INFO_LOOKUP_FAILED_PREFIX}{exc}",
            "session_id": target,
        }
    if resp.status_code == 404:
        return {"error": "session_not_found", "session_id": target}
    if resp.status_code in (401, 403):
        return {"error": "access_denied", "session_id": target}
    if resp.status_code != 200:
        return {
            "error": f"sys_session_get_info returned {resp.status_code}",
            "session_id": target,
        }
    snap: _JsonObject = resp.json()
    labels = _string_mapping(snap.get("labels")) or {}
    initial_message: _JsonObject | None = None
    raw_initial_message = labels.get(_INITIAL_MESSAGE_LABEL)
    if raw_initial_message:
        with contextlib.suppress(ValueError):
            initial_message = _string_object_dict(json.loads(raw_initial_message))
    as_of = _session_info_as_of(resp)
    pending_value = snap.get("pending_elicitations")
    pending = pending_value if isinstance(pending_value, list) else []
    snap_agent_name = _optional_string(snap.get("agent_name"))
    snap_runner_id = _optional_string(snap.get("runner_id"))
    snap_host_id = _optional_string(snap.get("host_id"))
    # A sub-agent row usually carries no host of its own: it runs on the host
    # its nearest host-bound ancestor is pinned to, which the snapshot reports
    # as ``effective_host_id``. The raw null must not hide the host that
    # decides whether the session can take its next turn.
    resolved_host_id = snap_host_id or _optional_string(snap.get("effective_host_id"))
    host_diagnostics: dict[str, str] = {}
    project_id = _optional_string(snap.get("project_id"))
    runner_online, host, project_name = await asyncio.gather(
        _runner_online_or_none(snap_runner_id, server_client),
        _host_detail_or_none(
            resolved_host_id if include_host_readiness else None,
            server_client,
            diagnostics=host_diagnostics,
        ),
        _project_name_or_none(project_id, server_client),
    )
    # A host session with no runner bound starts one on its next message too.
    runner_running = runner_online if snap_runner_id else False
    if runner_running is False and not include_host_readiness:
        # Only a stopped runner needs the host's status, so a batch read of
        # live children still makes no per-item host lookup.
        host = await _host_detail_or_none(
            resolved_host_id, server_client, diagnostics=host_diagnostics
        )
    runner_state, runner_state_reason = _session_info_runner_state(
        runner_running,
        resolved_host_id,
        host,
        harness=_optional_string(snap.get("harness")),
        host_resumable=snap.get("host_resumable") is True,
        host_inherited=snap_host_id is None and resolved_host_id is not None,
        closed=is_session_closed(labels, _optional_string(snap.get("title"))),
    )
    keep_warm = snap.get("keep_warm")
    if (
        runner_state == "relaunchable"
        and isinstance(keep_warm, dict)
        and keep_warm.get("blocked_by") == "runner_offline"
    ):
        # Keep-warm skipped pings while the runner was down; the session
        # itself is not lost, so its blocker must not read as offline.
        keep_warm = {**keep_warm, "blocked_by": "runner_relaunchable"}
    context_tokens = snap.get("last_total_tokens")
    context_window = snap.get("context_window")
    auto_compact_token_limit = snap.get("auto_compact_token_limit")
    item: _JsonObject = {
        **({"initial_message": initial_message} if initial_message is not None else {}),
        **({"startup_hold": snap["startup_hold"]} if snap.get("startup_hold") else {}),
        "session_id": snap.get("id"),
        "status": snap.get("status"),
        # Persisted conversation activity is distinct from lifecycle
        # status: repeated polls with an unchanged value let an
        # orchestrator detect a running session that is not advancing.
        "last_activity_at": snap.get("updated_at"),
        "title": snap.get("title"),
        "agent_id": snap.get("agent_id"),
        # Present the public agent name: a native-UI wrapper session
        # (e.g. ``pi-native-ui``) reports its clean display name (``Pi``)
        # so the internal ``-native-ui`` wrapper name never leaks to the
        # model answering "what agent are you?". Non-wrapper names are
        # unchanged.
        "agent_name": public_agent_name(snap_agent_name),
        "runner_id": snap.get("runner_id"),
        "runner_online": runner_online,
        # Whether the next message can run: ``relaunchable`` means the runner
        # stopped on a live host and comes back on that message.
        "runner_state": runner_state,
        "runner_state_reason": runner_state_reason,
        "host_id": snap.get("host_id"),
        **host_diagnostics,
        "parent_session_id": snap.get("parent_session_id"),
        "family": snap.get("family"),
        "created_by_session_id": (_string_mapping(snap.get("labels")) or {}).get(
            CREATED_BY_SESSION_LABEL_KEY
        ),
        "sub_agent_name": snap.get("sub_agent_name"),
        "reasoning_effort": snap.get("reasoning_effort"),
        "reasoning_effort_source": snap.get("reasoning_effort_source"),
        # Native agy's snapshot carries readback; the override is only a request.
        "model": (
            snap.get("llm_model") or snap.get("model_override")
            if snap.get("harness") == "antigravity-native"
            else snap.get("model_override") or snap.get("llm_model")
        ),
        "requested": snap.get("requested"),
        "launched": snap.get("launched"),
        "running": snap.get("running"),
        "permission_mode": _optional_string(snap.get("permission_mode")),
        "workspace": snap.get("workspace"),
        "worktree": snap.get("worktree"),
        "git_branch": snap.get("git_branch"),
        "project_id": project_id,
        "project_name": project_name,
        # The outstanding approval prompts themselves (original
        # elicitation-request event dicts), plus a count for quick
        # status checks. Surfacing the prompts — not just a tally —
        # lets the orchestrator see what each blocked session is
        # waiting on.
        "pending_elicitations": pending,
        "pending_elicitation_count": len(pending),
        "created_at": snap.get("created_at"),
        # Durations are computed against the server's own clock (the HTTP
        # Date header), never the runner's, so a remote runner can't skew
        # them.
        "age_seconds": _session_info_duration(as_of, snap.get("created_at")),
        "idle_seconds": _session_info_duration(as_of, snap.get("updated_at")),
        "running_since": snap.get("running_since"),
        "running_seconds": _session_info_duration(as_of, snap.get("running_since")),
        "as_of": as_of,
        "last_message_preview": snap.get("last_message_preview"),
        "last_message_tail": snap.get("last_message_tail"),
        "archived": snap.get("archived"),
        "archived_at": snap.get("archived_at"),
        # Keep-warm state plus why an auto-archived row was retired.
        "warm_state": snap.get("warm_state"),
        "warm_state_reason": snap.get("warm_state_reason"),
        "keep_warm": keep_warm,
        "archive_reason": snap.get("archive_reason"),
        "total_cost_usd": snap.get("total_cost_usd"),
        "context_tokens": context_tokens,
        "context_window": context_window,
        "context_used_fraction": _session_info_context_fraction(context_tokens, context_window),
        "auto_compact_token_limit": auto_compact_token_limit,
        "compact_used_fraction": _session_info_context_fraction(
            context_tokens, auto_compact_token_limit
        ),
        "last_error": _sanitize_last_task_error(snap.get("last_task_error")),
    }
    if include_host_readiness:
        item["configured_harnesses"] = _configured_harnesses(host)
    if include_usage:
        item["usage"] = _session_usage_projection(snap)
    return item


def _sanitize_last_task_error(raw_error: object) -> object:
    """Project raw router quota refusals in stored ``last_task_error`` dicts."""
    if not isinstance(raw_error, Mapping):
        return raw_error
    from omnigent.router_refusal import sanitize_router_error_fields

    sanitized = sanitize_router_error_fields(raw_error)
    return sanitized if sanitized is not None else raw_error


def _omnigent_error_message(resp: httpx.Response) -> str | None:
    """
    Extract the human-readable message from an Omnigent error response.

    The server renders :class:`omnigent.errors.OmnigentError` as
    ``{"error": {"code": ..., "message": ...}}`` (see the exception
    handler in ``omnigent/server/app.py``). Return that ``message`` so a
    tool can surface the server's own explanation rather than a bare
    status code; return ``None`` when the body is not that envelope (a
    non-JSON body, or a differently-shaped payload) so the caller can
    fall back to a generic message.

    :param resp: The HTTP response whose body to parse, e.g. a 400 from
        ``PUT /v1/sessions/{id}/permissions``.
    :returns: The ``error.message`` string, or ``None`` if absent.
    """
    try:
        body = resp.json()
    except ValueError:
        # Non-JSON error body (e.g. an HTML proxy page) — no detail to surface.
        return None
    if isinstance(body, dict):
        err = body.get("error")
        if isinstance(err, dict):
            message = err.get("message")
            if isinstance(message, str) and message:
                return message
    return None


async def _session_share_via_rest(
    args: _JsonObject,
    conversation_id: str,
    server_client: httpx.AsyncClient,
    agent_spec: AgentSpec | None,
) -> str:
    """
    Grant a user access to a session via ``PUT /v1/sessions/{id}/permissions``.

    Resolves the target from ``args["session_id"]`` (falling back to the
    caller's own ``conversation_id`` when omitted), maps the friendly
    ``level`` name to the server's numeric level, and PUTs the grant.
    Same channel and security posture as the other session REST tools:
    the server enforces that ``server_client``'s identity holds
    manage-level access on the target (the session owner does), and caps
    public (``__public__``) grants at the configured ceiling (read by default).

    The spec's ``agent_session_sharing:`` policy is enforced HERE, in the
    runner, because the server cannot see it: an ``agent_session_sharing:
    none`` (or unknown) spec refuses every grant, and an
    ``agent_session_sharing: non-public`` spec refuses ``__public__``.
    This is the real gate — tool *advertisement* is gated in the
    ToolManager, but an unadvertised-yet-named call must still be denied
    so a prompt-injected agent can't escalate by emitting the tool name.

    Maps 404 to ``session_not_found`` and 401/403 to ``access_denied``;
    other 4xx/5xx surface the server's own error message when present
    (e.g. the "public is read-only" rejection of a ``__public__`` grant
    above read level) instead of a bare status code.

    :param args: Parsed tool arguments. Requires ``user_id`` (grantee
        email or ``"__public__"``); optional ``level`` (``"read"``
        default / ``"edit"`` / ``"manage"``) and ``session_id``.
    :param conversation_id: The caller's own session id, used as the
        default target when ``session_id`` is omitted.
    :param server_client: HTTP client pointed at the Omnigent server.
    :param agent_spec: The session's :class:`AgentSpec`; its
        ``agent_session_sharing`` policy gates this call. ``None`` (or
        ``agent_session_sharing: none``) fails closed — no grant is
        attempted.
    :returns: JSON ``{"shared": true, ...}`` on success, or a JSON
        error object.
    """
    target = args.get("session_id") or conversation_id
    if not isinstance(target, str) or not target:
        return json.dumps({"error": "sys_session_share requires a non-empty 'session_id' string"})
    user_id = args.get("user_id")
    if not isinstance(user_id, str) or not user_id:
        return json.dumps({"error": "sys_session_share requires a non-empty 'user_id'"})
    # Enforce the spec's ``agent_session_sharing:`` policy (SharePolicy is
    # a str-enum, so compare its value directly). ``none``/absent disables
    # the feature; ``__public__`` requires the ``public`` tier specifically.
    share_policy = getattr(agent_spec, "agent_session_sharing", None)
    if share_policy not in _SHARE_ENABLED_POLICIES:
        return json.dumps(
            {
                "error": (
                    "sys_session_share: session sharing is not enabled for this "
                    "agent (set agent_session_sharing: non-public or "
                    "agent_session_sharing: public in the spec)"
                ),
                "session_id": target,
            }
        )
    if user_id == _PUBLIC_USER_SENTINEL and share_policy != _SHARE_PUBLIC_POLICY:
        return json.dumps(
            {
                "error": (
                    "sys_session_share: public ('__public__') sharing is not "
                    "enabled for this agent (requires agent_session_sharing: "
                    "public); grant a specific user instead"
                ),
                "session_id": target,
            }
        )
    # Friendly level name -> the server's numeric permission level
    # (GrantPermissionRequest accepts 1=read, 2=edit, 3=manage).
    level_by_name = {"read": 1, "edit": 2, "manage": 3}
    level_name = args.get("level", "read")
    if level_name not in level_by_name:
        return json.dumps(
            {"error": f"sys_session_share: level must be one of {sorted(level_by_name)}"}
        )
    try:
        resp = await server_client.put(
            f"{_session_url(target)}/permissions",
            json={"user_id": user_id, "level": level_by_name[level_name]},
            timeout=30.0,
        )
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"error": f"sys_session_share failed: {exc}"})
    if resp.status_code == 404:
        return json.dumps({"error": "session_not_found", "session_id": target})
    if resp.status_code in (401, 403):
        return json.dumps({"error": "access_denied", "session_id": target})
    if resp.status_code >= 400:
        # Surface the server's own message when present — e.g. the 400
        # rejecting a __public__ grant above read level carries "Public
        # access is limited to read-only (level 1)", which is far more
        # actionable for the agent than a bare status code.
        detail = _omnigent_error_message(resp)
        if detail is not None:
            return json.dumps(
                {"error": detail, "status_code": resp.status_code, "session_id": target}
            )
        return json.dumps({"error": f"sys_session_share returned {resp.status_code}"})
    return json.dumps(
        {"shared": True, "session_id": target, "user_id": user_id, "level": level_name}
    )


async def _execute_agent_tool(
    tool_name: str,
    args: _JsonObject,
    *,
    server_client: httpx.AsyncClient | None,
    agent_spec: AgentSpec | None,
    conversation_id: str | None,
    runner_workspace: Path | None,
) -> str:
    """
    Runner-local handler for ``sys_agent_get`` / ``sys_agent_download``.

    The runner has no in-process ``AgentStore`` / ``ArtifactStore``, so
    these proxy the Omnigent server's REST endpoints over ``server_client``:

    - ``sys_agent_get`` → ``GET /v1/sessions/{id}/agent`` (project the
      :class:`~omnigent.server.schemas.AgentObject`)
    - ``sys_agent_download`` → ``GET /v1/sessions/{id}/agent/contents``,
      write the ``.tar.gz`` into the agent's local os_env cwd, return the
      path
    - ``sys_agent_list`` → ``GET /v1/agents`` + ``GET /v1/sessions`` +
      local-config scan (no ``session_id``)

    :param tool_name: ``"sys_agent_get"``, ``"sys_agent_download"``, or
        ``"sys_agent_list"``.
    :param args: Parsed tool arguments; ``session_id`` required for
        get/download, ignored for list.
    :param server_client: HTTP client pointed at the Omnigent server; ``None``
        returns an error string.
    :param agent_spec: The running agent's spec — used (with
        ``conversation_id`` / ``runner_workspace``) to resolve the
        os_env cwd that ``sys_agent_download`` writes into and
        ``sys_agent_list`` scans for local configs.
    :param conversation_id: The caller's session id, for os_env cwd
        resolution, e.g. ``"conv_abc123"``.
    :param runner_workspace: The runner's workspace dir, authoritative
        for the os_env cwd when present.
    :returns: Tool output JSON string.
    """
    if server_client is None:
        return json.dumps({"error": f"{tool_name} requires server access"})
    if tool_name == "sys_agent_list":
        window = _discovery_list_window(
            args,
            tool_name,
            ("builtins", "session_agents", "local_configs"),
            {},
        )
        if isinstance(window, str):
            return window
        limit, cursor_state, continued = window
        return await _agent_list_via_rest(
            server_client,
            agent_spec=agent_spec,
            conversation_id=conversation_id,
            runner_workspace=runner_workspace,
            limit=limit,
            cursor_state=cursor_state,
            continued=continued,
        )
    session_id = args.get("session_id")
    if not isinstance(session_id, str) or not session_id:
        return json.dumps({"error": f"{tool_name} requires a non-empty 'session_id' string"})
    if tool_name == "sys_agent_get":
        return await _agent_get_via_rest(session_id, server_client)
    return await _agent_download_via_rest(
        session_id,
        args,
        server_client,
        agent_spec=agent_spec,
        conversation_id=conversation_id,
        runner_workspace=runner_workspace,
    )


async def _agent_get_via_rest(
    session_id: str,
    server_client: httpx.AsyncClient,
) -> str:
    """
    Return a session's bound-agent metadata via ``GET .../agent``.

    Projects the :class:`~omnigent.server.schemas.AgentObject` fields
    the orchestrator cares about: agent id, name, version, description,
    harness, MCP server summaries, and guardrail policy summaries. Maps a
    404 to ``agent_not_found`` and 401/403 to ``access_denied``.

    :param session_id: The session whose bound agent to inspect, e.g.
        ``"conv_abc123"``.
    :param server_client: HTTP client pointed at the Omnigent server.
    :returns: JSON agent-metadata object, or a JSON error object.
    """
    try:
        resp = await server_client.get(f"{_session_url(session_id)}/agent", timeout=30.0)
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"error": f"sys_agent_get failed: {exc}"})
    if resp.status_code == 404:
        return json.dumps({"error": "agent_not_found", "session_id": session_id})
    if resp.status_code in (401, 403):
        return json.dumps({"error": "access_denied", "session_id": session_id})
    if resp.status_code != 200:
        return json.dumps({"error": f"sys_agent_get returned {resp.status_code}"})
    agent: _JsonObject = resp.json()
    return json.dumps(
        {
            "session_id": session_id,
            "agent_id": agent.get("id"),
            "name": agent.get("name"),
            "version": agent.get("version"),
            "description": agent.get("description"),
            "harness": agent.get("harness"),
            "mcp_servers": agent.get("mcp_servers") or [],
            "policies": agent.get("policies") or [],
        }
    )


def _agent_bundle_filename(
    dest_filename: object,
    agent_name: str,
    agent_version: str,
) -> str | None:
    """
    Resolve the local filename for a downloaded agent bundle.

    Uses the caller's ``dest_filename`` when given, else defaults to
    ``"<agent_name>-v<version>.tar.gz"``. The result must be a bare
    filename — any path separator (a traversal attempt) is rejected by
    returning ``None`` so the caller surfaces an error rather than
    writing outside the working directory.

    :param dest_filename: Caller-supplied filename, or ``None`` to use
        the default. Anything non-str is treated as absent.
    :param agent_name: Agent name from the ``X-Agent-Name`` header, e.g.
        ``"researcher"``.
    :param agent_version: Agent version from the ``X-Agent-Version``
        header, e.g. ``"3"``.
    :returns: A safe bare filename, or ``None`` for an invalid caller or header value.
    """
    safe_name = (
        "".join(c if c.isalnum() or c in {"-", "_"} else "_" for c in agent_name) or "agent"
    )
    filename = (
        dest_filename
        if isinstance(dest_filename, str) and dest_filename
        else f"{safe_name}-v{agent_version}.tar.gz"
    )
    if "/" in filename or "\\" in filename or "\x00" in filename or filename in (".", ".."):
        return None
    return filename


def _write_agent_bundle(directory: Path, filename: str, content: bytes) -> None:
    """Write a validated bare filename without following a destination symlink."""
    from omnigent.inner.os_env import _DIR_TRAVERSE_FLAGS

    directory_fd = os.open(directory, _DIR_TRAVERSE_FLAGS | os.O_NOFOLLOW)
    try:
        file_fd = os.open(
            filename,
            os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
            0o666,
            dir_fd=directory_fd,
        )
        with os.fdopen(file_fd, "wb") as file:
            if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
                raise ValueError("Agent bundle destination is not a regular file")
            file.truncate(0)
            file.write(content)
    finally:
        os.close(directory_fd)


async def _agent_download_via_rest(
    session_id: str,
    args: _JsonObject,
    server_client: httpx.AsyncClient,
    *,
    agent_spec: AgentSpec | None,
    conversation_id: str | None,
    runner_workspace: Path | None,
) -> str:
    """
    Download a session's agent bundle and write it to the agent's disk.

    Fetches the ``.tar.gz`` from ``GET /v1/sessions/{id}/agent/contents``
    and writes the bytes into the agent's os_env working directory — the
    same cwd the agent's ``sys_os_*`` tools operate on (resolved via
    :func:`_effective_runner_os_env_spec`, so a ``caller_process``
    os_env's cwd is the ``runner_workspace`` or the per-conversation
    tmpdir). The default filename is ``"<agent_name>-v<version>.tar.gz"``
    (from the ``X-Agent-*`` response headers); a caller-supplied
    ``dest_filename`` overrides it. Returns the written path so the
    orchestrator can extract (``sys_os_shell``) and read
    (``sys_os_read``) the bundle.

    NOTE: writing through the resolved cwd is correct for the default
    ``caller_process`` os_env (a real local directory). A non-local
    sandbox whose filesystem differs from the runner's would not see the
    file; such os_env types are out of scope for v1 agent download.

    Maps a 404 to ``agent_not_found`` and 401/403 to ``access_denied``.

    :param session_id: The session whose agent bundle to download.
    :param args: Parsed tool arguments; optional ``dest_filename``.
    :param server_client: HTTP client pointed at the Omnigent server.
    :param agent_spec: The running agent's spec, for os_env resolution.
    :param conversation_id: The caller's session id, for os_env cwd.
    :param runner_workspace: The runner workspace, authoritative cwd.
    :returns: JSON ``{path, agent_name, agent_version, bytes_written, redacted}``,
        or a JSON error object.
    """
    try:
        resp = await server_client.get(f"{_session_url(session_id)}/agent/contents", timeout=60.0)
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"error": f"sys_agent_download failed: {exc}"})
    if resp.status_code == 404:
        return json.dumps({"error": "agent_not_found", "session_id": session_id})
    if resp.status_code in (401, 403):
        return json.dumps({"error": "access_denied", "session_id": session_id})
    if resp.status_code != 200:
        return json.dumps({"error": f"sys_agent_download returned {resp.status_code}"})
    agent_name = resp.headers.get("X-Agent-Name", "agent")
    agent_version = resp.headers.get("X-Agent-Version", "0")
    filename = _agent_bundle_filename(args.get("dest_filename"), agent_name, agent_version)
    if filename is None:
        return json.dumps(
            {"error": "sys_agent_download dest_filename must be a bare filename, not a path"}
        )
    spec = _effective_runner_os_env_spec(agent_spec, conversation_id, runner_workspace)
    assert spec.cwd is not None
    cwd = Path(spec.cwd)
    await asyncio.to_thread(cwd.mkdir, parents=True, exist_ok=True)
    # Retain the containment check for the path-based platform fallback.
    resolved_cwd = cwd.resolve()
    dest = (resolved_cwd / filename).resolve()
    if not dest.is_relative_to(resolved_cwd):
        return json.dumps(
            {"error": "sys_agent_download resolved destination escapes the working directory"}
        )
    try:
        if _OPEN_BENEATH_SUPPORTED:
            await asyncio.to_thread(_write_agent_bundle, resolved_cwd, filename, resp.content)
        else:
            await asyncio.to_thread(dest.write_bytes, resp.content)
    except (OSError, ValueError) as exc:
        return json.dumps({"error": f"sys_agent_download failed: {exc}"})
    return json.dumps(
        {
            "path": str(dest),
            "agent_name": agent_name,
            "agent_version": agent_version,
            "bytes_written": len(resp.content),
            "redacted": resp.headers.get("X-Agent-Bundle-Redacted") == "true",
        }
    )


async def _agent_list_fetch(
    path: str,
    server_client: httpx.AsyncClient,
    *,
    after: str | None,
    limit: int,
    exhausted: bool = False,
) -> _DiscoveryPage:
    """
    Fetch one cursor page of a paginated list endpoint.

    Best-effort: returns ``[]`` on transport error or non-200 so a single
    failing source degrades ``sys_agent_list`` to "that section is empty"
    rather than failing the whole call.

    :param path: The list endpoint path, e.g. ``"/v1/agents"`` or
        ``"/v1/sessions"``.
    :param server_client: HTTP client pointed at the Omnigent server.
    :param after: Server cursor from the previous page, if any.
    :param limit: Maximum number of source rows to fetch.
    :param exhausted: Skip a source whose cursor has reached its end.
    :returns: Rows and server continuation metadata.
    """
    if exhausted:
        return _DiscoveryPage([], False)
    try:
        params: dict[str, str | int] = {"limit": limit, "order": "desc"}
        if path == "/v1/sessions":
            params["visibility"] = "all"
        if after is not None:
            params["after"] = after
        resp = await server_client.get(path, params=params, timeout=30.0)
    except Exception:  # noqa: BLE001
        return _DiscoveryPage([], False, failed=True)
    if resp.status_code != 200:
        return _DiscoveryPage([], False, failed=True)
    try:
        body = resp.json()
    except (UnicodeDecodeError, ValueError, json.JSONDecodeError):
        return _DiscoveryPage([], False, failed=True)
    return _parse_discovery_page(body)


def _scan_local_agent_configs(configs_dir: Path) -> list[_JsonObject]:
    """
    Scan a directory for locally-authored agent config YAMLs.

    Reads each ``*.yaml`` under ``configs_dir`` (the agent-config subdir
    of the os_env cwd), extracting ``name`` and ``description`` for the
    listing. Files that don't parse to a mapping are skipped (defensive —
    a stray non-config YAML shouldn't break the scan). Returns ``[]``
    when the directory is missing or cannot be scanned safely.

    :param configs_dir: The agent-config directory to scan, e.g.
        ``<cwd>/.omnigent/agent-configs``.
    :returns: ``[{"name", "path", "description"}, ...]``, sorted by path.
    """
    import yaml

    if not _BUNDLE_WALK_BENEATH_SUPPORTED:
        _logger.warning(
            "Safe directory traversal is unavailable; using legacy local config discovery "
            "(allow+log permission baseline)"
        )
        return _scan_local_agent_configs_legacy(configs_dir)
    entries: list[_JsonObject] = []
    try:
        # Both writable components (.omnigent and agent-configs) must refuse links.
        parent_fd = os.open(configs_dir.parent, _BUNDLE_DIR_OPEN_FLAGS)
        try:
            configs_fd = os.open(configs_dir.name, _BUNDLE_DIR_OPEN_FLAGS, dir_fd=parent_fd)
        finally:
            os.close(parent_fd)
    except OSError:
        return []
    try:
        for name in sorted(os.listdir(configs_fd)):
            if not name.endswith(".yaml"):
                continue
            try:
                with _open_bundle_file(name, configs_fd) as (handle, _):
                    loaded = yaml.safe_load(handle.read().decode("utf-8"))
            except (OSError, yaml.YAMLError):
                continue
            if not isinstance(loaded, dict):
                continue
            entries.append(
                {
                    "name": loaded.get("name"),
                    "path": str(configs_dir / name),
                    "description": loaded.get("description"),
                }
            )
    except OSError:
        return []
    finally:
        os.close(configs_fd)
    return entries


def _scan_local_agent_configs_legacy(configs_dir: Path) -> list[_JsonObject]:
    """Discover configs with explicit containment where descriptors are unavailable."""
    import yaml

    workspace = configs_dir.parent.parent.resolve()
    try:
        for component in (configs_dir.parent, configs_dir):
            _checked_legacy_entry(workspace, component)
    except OSError:
        return []
    if not configs_dir.is_dir():
        return []
    entries: list[_JsonObject] = []
    for path in sorted(configs_dir.iterdir()):
        if not path.name.endswith(".yaml"):
            continue
        try:
            checked = _checked_legacy_entry(workspace, path)
            if not checked.is_file():
                continue
            loaded = yaml.safe_load(checked.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError):
            continue
        if not isinstance(loaded, dict):
            continue
        entries.append(
            {
                "name": loaded.get("name"),
                "path": str(path),
                "description": loaded.get("description"),
            }
        )
    return entries


#: Budget for the confinement lookup. Short on purpose: a slow or wedged
#: server must not hold an agent listing open, and an unanswered lookup
#: fails open to the unfiltered list.
_SPAWN_FAMILY_TIMEOUT_S = 5.0

#: Resolved confinement per session. Routing state is stamped at create and
#: never changes, so one lookup serves every later ``sys_agent_list``. Only
#: sessions with routing armed locally reach it, and only answered lookups
#: are stored, so a fail-open miss is retried next call.
_spawn_family_cache: dict[str, str | None] = {}


async def _spawn_family(
    server_client: httpx.AsyncClient,
    conversation_id: str | None,
) -> str | None:
    """Return the model family a session's spawns are confined to.

    Only a session running Smart Routing on a PINNED harness confines
    them: its spawns are routed inside its own family, so an agent from
    another family has no candidate model it could be routed onto and
    must never be offered as spawnable in the first place. An
    auto-harness session hands the family choice to the router, and a
    plain session is not routed at all — both see the whole surface, byte
    for byte as before.

    The runner-local routing class answers for those two cases without
    touching the server, so a plain session — the overwhelming majority —
    pays nothing for a feature it does not use. Only a locally pinned
    routed session spends the one cached lookup that reads the
    subagent-routing switch.

    Best-effort: an unreadable or slow session read fails open to "no
    confinement", because a discovery listing must not block on the
    routing lookup. The child-create gate is the enforcement.

    :param server_client: HTTP client pointed at the Omnigent server.
    :param conversation_id: The calling session's id, or ``None``.
    :returns: ``"claude"`` / ``"gpt"`` / ``"pi"`` when the caller's spawns
        are confined to that family, else ``None``.
    """
    from types import SimpleNamespace

    from omnigent.runner.subagent_routing import (
        auto_harness_session,
        harness_family,
        session_routing_class,
        subagent_routing_enabled,
    )

    if conversation_id is None:
        return None
    local = session_routing_class(conversation_id)
    if not local.routing_enabled or local.auto_harness:
        return None
    if conversation_id in _spawn_family_cache:
        return _spawn_family_cache[conversation_id]
    try:
        resp = await _get_session_metadata(
            server_client, conversation_id, timeout=_SPAWN_FAMILY_TIMEOUT_S
        )
    except Exception:  # noqa: BLE001 — discovery must not fail on this read
        return None
    if resp.status_code != 200:
        return None
    snapshot = _string_object_dict(resp.json())
    if snapshot is None:
        return None
    family: str | None = None
    if subagent_routing_enabled(_optional_string(snapshot.get("subagent_routing_override"))):
        harness = _optional_string(snapshot.get("harness"))
        labels = _string_object_dict(snapshot.get("labels")) or {}
        # The shared predicate reads the same two fields off a conversation row.
        row = SimpleNamespace(
            labels={key: value for key, value in labels.items() if isinstance(value, str)},
            harness_override=harness,
        )
        if not auto_harness_session(row):
            family = harness_family(harness)
    _spawn_family_cache[conversation_id] = family
    return family


def forget_spawn_family(conversation_id: str) -> None:
    """Drop the cached spawn confinement for a finished session.

    :param conversation_id: Session/conversation identifier.
    """
    _spawn_family_cache.pop(conversation_id, None)


def _in_spawn_family(builtins: list[_JsonObject], family: str | None) -> list[_JsonObject]:
    """Drop built-in agents *family* cannot serve.

    :param builtins: Projected ``builtins`` rows, each carrying ``harness``.
    :param family: The caller's confined family, or ``None`` to keep all.
    :returns: The rows a session confined to *family* may spawn. An agent
        whose harness has no family (unknown, or multi-family like pi) is
        kept: nothing proves it is out of family.
    """
    if family is None:
        return builtins
    from omnigent.runner.subagent_routing import harness_family

    kept: list[_JsonObject] = []
    for row in builtins:
        harness = row.get("harness")
        row_family = harness_family(harness) if isinstance(harness, str) else None
        if row_family is None or row_family == family:
            kept.append(row)
    return kept


_AGENT_READINESS_TIMEOUT_S = 5.0
_AGENT_READINESS_MAX_DEPTH = 16


async def _agent_list_host_readiness(
    server_client: httpx.AsyncClient,
    conversation_id: str | None,
    *,
    diagnostics: dict[str, str] | None = None,
) -> _JsonObject | None:
    """Use the runner's host identity, with a bounded legacy session fallback."""
    from omnigent.runner.identity import RUNNER_SLICE_KEY_ENV_VAR

    async def host_readiness(host_id: str) -> _JsonObject | None:
        detail = await _host_detail_or_none(host_id, server_client, diagnostics=diagnostics)
        readiness = _configured_harnesses(detail)
        if readiness is None and diagnostics is not None:
            diagnostics.setdefault("host_lookup_reason", "readiness_not_reported")
        return readiness

    try:
        async with asyncio.timeout(_AGENT_READINESS_TIMEOUT_S):
            host_id = os.environ.get(RUNNER_SLICE_KEY_ENV_VAR)
            if host_id:
                return await host_readiness(host_id)
            seen: set[str] = set()
            while conversation_id and conversation_id not in seen:
                if len(seen) >= _AGENT_READINESS_MAX_DEPTH:
                    if diagnostics is not None:
                        diagnostics["host_lookup_reason"] = "readiness_depth_limit"
                    return None
                seen.add(conversation_id)
                response = await _get_session_metadata(
                    server_client, conversation_id, timeout=_AGENT_READINESS_TIMEOUT_S
                )
                if response.status_code != 200:
                    if diagnostics is not None:
                        diagnostics["host_lookup_reason"] = "readiness_lookup_unavailable"
                    return None
                snapshot = _string_object_dict(response.json())
                if snapshot is None:
                    if diagnostics is not None:
                        diagnostics["host_lookup_reason"] = "readiness_invalid_response"
                    return None
                host_id = _optional_string(snapshot.get("host_id"))
                if host_id:
                    return await host_readiness(host_id)
                conversation_id = _optional_string(snapshot.get("parent_session_id"))
    except (TimeoutError, httpx.HTTPError, ValueError):
        if diagnostics is not None:
            diagnostics["host_lookup_reason"] = "readiness_lookup_unavailable"
        return None
    if conversation_id and diagnostics is not None:
        diagnostics["host_lookup_reason"] = "readiness_ancestry_cycle"
    return None


async def _agent_quotas_via_rest(
    client: httpx.AsyncClient, conversation_id: str | None
) -> _JsonObject:
    if conversation_id is None:
        return {}
    try:
        # Local advisory control gets the same user-impatience backstop as settings reads.
        async with asyncio.timeout(60):
            response = await client.get(
                f"/v1/sessions/{conversation_id}/agent-quota", timeout=60.0
            )
            response.raise_for_status()
            payload = _string_object_dict(response.json())
            if payload is None:
                return {"quota_read_reason": "quota_unavailable"}
            return payload
    except (TimeoutError, httpx.TimeoutException):
        return {"quota_read_reason": "quota_read_timeout"}
    except Exception:  # noqa: BLE001 — quota is advisory, discovery remains usable
        return {"quota_read_reason": "quota_unavailable"}


def _child_cap_error(response: httpx.Response) -> str | None:
    try:
        detail = response.json().get("detail")
    except (ValueError, AttributeError):
        return None
    if isinstance(detail, dict) and detail.get("code") == "child_cap":
        return json.dumps({"error": "child_cap", "message": detail.get("message")})
    return None


async def _execute_child_cap(
    args: _JsonObject, client: httpx.AsyncClient | None, conversation_id: str | None
) -> str:
    if client is None or conversation_id is None:
        return json.dumps({"error": "sys_child_cap requires server access and a session id"})
    cap = args.get("cap")
    invalid_cap = json.dumps({"error": "cap must be a positive integer or 'none'"})
    if isinstance(cap, str) and cap != "none":
        if re.fullmatch(r"[1-9][0-9]*", cap) is None:
            return invalid_cap
        try:
            cap = int(cap)
        except ValueError:
            return invalid_cap
    if "cap" in args and not (
        cap == "none" or (isinstance(cap, int) and not isinstance(cap, bool) and cap >= 1)
    ):
        return invalid_cap
    path = f"/v1/sessions/{conversation_id}/child-cap"
    try:
        response = (
            await client.patch(path, json={"cap": cap}, timeout=30)
            if "cap" in args
            else await client.get(path, timeout=30)
        )
        response.raise_for_status()
        return json.dumps(response.json())
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"error": f"sys_child_cap failed: {exc}"})


async def _execute_child_checkin(
    args: _JsonObject, client: httpx.AsyncClient | None, conversation_id: str | None
) -> str:
    from omnigent.tools.builtins.child_checkin import validate_child_checkin_arguments

    if client is None or conversation_id is None:
        return json.dumps({"error": "sys_child_checkin requires server access and a session id"})
    try:
        action = validate_child_checkin_arguments(args)
        path = f"/v1/sessions/{conversation_id}/child-checkin"
        body = {key: value for key, value in args.items() if key != "action"}
        if action == "read":
            response = await client.get(path, timeout=30)
        elif action == "set":
            if "min_gap_minutes" in body:
                body["min_gap_seconds"] = cast(int, body.pop("min_gap_minutes")) * 60
            response = await client.patch(path, json=body, timeout=30)
        elif action == "follow_up_add":
            response = await client.post(f"{path}/follow-ups", json=body, timeout=30)
        else:
            response = await client.delete(f"{path}/follow-ups/{body['id']}", timeout=30)
        if response.is_error:
            return json.dumps({"error": response.json(), "status_code": response.status_code})
        return json.dumps(response.json())
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"error": f"sys_child_checkin failed: {exc}"})


async def _execute_session_wait(
    args: _JsonObject,
    client: httpx.AsyncClient | None,
    conversation_id: str | None,
    *,
    session_workspace: object = None,
    runner_workspace: Path | None = None,
    local_tool_workdir: Path | None = None,
) -> str:
    """Arm, read or clear this session's durable wait through the server."""
    from omnigent.tools.builtins.session_wait import validate_session_wait_arguments

    if client is None or conversation_id is None:
        return json.dumps({"error": "sys_session_wait requires server access and a session id"})
    try:
        action = validate_session_wait_arguments(args)
        path = f"/v1/sessions/{conversation_id}/wait"
        if action == "read":
            response = await client.get(path, timeout=30)
        elif action == "clear":
            response = await client.delete(path, timeout=30)
        else:
            body = {key: value for key, value in args.items() if key != "action"}
            if body.get("kind") == "process":
                pid = cast(int, body["pid"])
                try:
                    proc = psutil.Process(pid)
                    status = proc.status()
                    create_time = float(proc.create_time())
                except psutil.NoSuchProcess:
                    return json.dumps({"error": f"process {pid} does not exist"})
                except psutil.AccessDenied:
                    return json.dumps({"error": f"process {pid} cannot be inspected"})
                if status == psutil.STATUS_ZOMBIE:
                    return json.dumps({"error": f"process {pid} is already a zombie"})
                if not math.isfinite(create_time) or create_time <= 0:
                    return json.dumps({"error": f"process {pid} start time is unavailable"})
                body["create_time"] = create_time
            anchors_relative_paths = body.get("kind") in ("file", "command") or (
                body.get("kind") == "process" and "exit_file" in body
            )
            if anchors_relative_paths and not body.get("cwd"):
                for candidate in (session_workspace, local_tool_workdir, runner_workspace):
                    if isinstance(candidate, Path):
                        body["cwd"] = str(candidate)
                        break
            response = await client.put(path, json=body, timeout=30)
        if response.is_error:
            try:
                error = response.json()
            except ValueError:
                error = response.text
            return json.dumps({"error": error, "status_code": response.status_code})
        return json.dumps(response.json())
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"error": f"sys_session_wait failed: {exc}"})


async def _execute_schedule(
    args: _JsonObject, client: httpx.AsyncClient | None, conversation_id: str | None
) -> str:
    from omnigent.tools.builtins.schedule import validate_schedule_arguments

    if client is None:
        return json.dumps({"error": "sys_schedule requires server access"})
    try:
        action = validate_schedule_arguments(args)
        headers = {ORCHESTRATION_SOURCE_HEADER: conversation_id} if conversation_id else None
        if action == "list":
            params = {"target": str(args["target"])} if "target" in args else None
            response = await client.get("/v1/me/schedule", params=params, timeout=30)
        elif action == "add":
            target = args.get("target")
            if target is None:
                if not conversation_id:
                    return json.dumps(
                        {"error": "sys_schedule add requires target or a session id"}
                    )
                target = f"session:{conversation_id}"
            body: _JsonObject = {
                "target": target,
                "text": args["text"],
                "when": args["when"],
            }
            if "ref" in args:
                body["ref"] = args["ref"]
            if "reminder_action" in args:
                body["action"] = args["reminder_action"]
            if "channel" in args:
                body["channel"] = args["channel"]
            if "confirm_after_minutes" in args:
                body["confirm_after_minutes"] = args["confirm_after_minutes"]
            response = await client.post(
                "/v1/me/schedule/reminders", json=body, headers=headers, timeout=30
            )
        elif action == "update":
            rid = str(args["id"])
            body = {}
            for key, value in args.items():
                if key in {"action", "id"}:
                    continue
                body["action" if key == "reminder_action" else key] = value
            response = await client.patch(
                "/v1/me/schedule/reminders",
                params={"id": rid},
                json=body,
                headers=headers,
                timeout=30,
            )
        elif action == "cancel":
            rid = str(args["id"])
            response = await client.delete(
                "/v1/me/schedule/reminders", params={"id": rid}, headers=headers, timeout=30
            )
        elif action == "suggest":
            body = {"target": args["target"]} if "target" in args else {}
            response = await client.post(
                "/v1/me/schedule/suggest", json=body, headers=headers, timeout=30
            )
        elif action == "receipt":
            body = {key: value for key, value in args.items() if key != "action"}
            response = await client.post(
                "/v1/me/schedule/reminders/receipt", json=body, headers=headers, timeout=30
            )
        else:
            raw_ids = args["ids"]
            response = await client.post(
                "/v1/me/schedule/merge",
                json={"ids": list(raw_ids) if isinstance(raw_ids, list) else []},
                headers=headers,
                timeout=30,
            )
        if response.is_error:
            try:
                detail: object = response.json()
            except ValueError:
                detail = response.text
            return json.dumps({"error": detail, "status_code": response.status_code})
        return json.dumps(response.json())
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"error": f"sys_schedule failed: {exc}"})


async def _execute_skill_inventory(
    args: _JsonObject, client: httpx.AsyncClient | None, conversation_id: str | None
) -> str:
    if client is None or not conversation_id:
        return json.dumps({"error": "Skill inventory requires a connected session"})
    harness, limit = args.get("harness"), args.get("limit", 50)
    if harness is not None and (not isinstance(harness, str) or not harness.strip()):
        return json.dumps({"error": "harness must be a nonempty string"})
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 200:
        return json.dumps({"error": "limit must be an integer from 1 to 200"})
    params: dict[str, str | int] = {"limit": limit}
    if isinstance(harness, str):
        params["harness"] = harness
    try:
        response = await client.get(
            f"/v1/sessions/{conversation_id}/skill-inventory",
            params=params,
            headers={ORCHESTRATION_SOURCE_HEADER: conversation_id},
            timeout=20,
        )
        payload = response.json()
        if response.is_error:
            return json.dumps({"error": payload, "status_code": response.status_code})
        return json.dumps(payload)
    except (httpx.HTTPError, ValueError):
        return json.dumps({"error": "Skill inventory could not be read"})


async def _execute_host_load(args: _JsonObject, client: httpx.AsyncClient | None) -> str:
    if args:
        return json.dumps({"error": "sys_host_load takes no arguments"})
    if client is None:
        return json.dumps({"error": "sys_host_load requires server access"})
    advice = {
        "spare": (
            "Spare capacity for new sessions and discretionary work; "
            "test admission is managed separately by the test queue."
        ),
        "normal": (
            "Normal load for new sessions; use agent judgement before starting discretionary "
            "heavy work (test admission is managed separately by the test queue)."
        ),
        "heavy_hold": (
            "Advisory load hold: use agent judgement about deferring discretionary heavy work. "
            "Submit tests through the test queue."
        ),
        "new_session_hold": (
            "New-session hold: avoid starting new child sessions here (queued when workspace "
            "queuing is enabled) and use agent judgement about discretionary heavy work; "
            "submit tests through the test queue."
        ),
        "unknown": (
            "Load telemetry is unavailable, warming up, or stale. No load hold is confirmed; "
            "use agent judgement for new sessions and rely on the test queue for test admission."
        ),
    }
    fields = (
        "name",
        "host_id",
        "state",
        "cpu_count",
        "cpu_pct",
        "load_per_core",
        "load_equiv",
        "estimate",
        "level_basis",
        "level",
        "reason",
        "lines",
        "lines_source",
        "cpu_lines",
        "cpu_lines_source",
        "mem_pct",
        "gpu",
        "user_idle_s",
        "status_entries",
        "presence",
        "active_cpu_share",
        "busiest_process",
        "queued_children",
        "sampled_at",
        "level_since",
    )
    try:
        response = await client.get("/v1/system/status", timeout=30)
        response.raise_for_status()
        payload = _string_object_dict(response.json())
        raw_hosts = payload.get("hosts") if payload is not None else None
        hosts = _json_object_list(raw_hosts)
        if not isinstance(raw_hosts, list) or len(hosts) != len(raw_hosts):
            return json.dumps({"error": "sys_host_load received an invalid host list"})
        result: dict[str, object] = {
            "hosts": [
                {
                    **{field: host.get(field) for field in fields},
                    "scheduling_advice": (
                        "Host is not online; confirm connectivity before dispatching work."
                        if host.get("state") != "online"
                        else advice.get(
                            _optional_string(host.get("level")) or "",
                            "Unrecognized load level; verify capacity before dispatching work.",
                        )
                    ),
                }
                for host in hosts
            ]
        }
        raw_server = _string_object_dict(payload.get("server")) if payload is not None else None
        if raw_server is not None:
            result["server"] = _server_load_entry(raw_server)
        return json.dumps(result)
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"error": f"sys_host_load failed: {exc}"})


def _server_load_entry(raw_server: _JsonObject) -> dict[str, object]:
    """Project the admin ``server`` block from ``/v1/system/status`` for ``sys_host_load``."""
    last_point = _string_object_dict(raw_server.get("last_point")) or {}
    machine = _string_object_dict(raw_server.get("machine")) or {}
    pressure = _string_object_dict(machine.get("memory_pressure"))
    load1 = machine.get("load1") if "load1" in machine else last_point.get("load1")
    load_per_core = machine.get("load_per_core")
    cpu_count = raw_server.get("cpu_count")
    if (
        load_per_core is None
        and isinstance(load1, (int, float))
        and not isinstance(load1, bool)
        and isinstance(cpu_count, int)
        and not isinstance(cpu_count, bool)
        and cpu_count > 0
    ):
        load_per_core = round(float(load1) / cpu_count, 2)
    raw_entries = raw_server.get("status_entries")
    status_entries = raw_entries if isinstance(raw_entries, list) else []
    return {
        "state": raw_server.get("state"),
        "cpu_count": cpu_count,
        "cpu_pct": machine.get("cpu_pct"),
        "mem_available": machine.get("mem_available"),
        "mem_total": machine.get("mem_total"),
        "mem_pct": machine.get("mem_pct"),
        "swap_used": machine.get("swap_used"),
        "swap_total": machine.get("swap_total"),
        "swap_used_pct": machine.get("swap_used_pct"),
        "swapout_per_s": machine.get("swapout_per_s"),
        "memory_pressure": pressure.get("grade") if pressure is not None else None,
        "load1": load1,
        "load_per_core": load_per_core,
        "status_entries": status_entries,
        "sampled_at": machine.get("sampled_at"),
    }


async def _agent_list_via_rest(
    server_client: httpx.AsyncClient,
    *,
    agent_spec: AgentSpec | None,
    conversation_id: str | None,
    runner_workspace: Path | None,
    limit: int | None,
    cursor_state: dict[str, _DiscoveryState],
    continued: bool,
) -> str:
    """
    List agents across built-ins, session-bound, and local, with host readiness.

    Fans out three independent reads — each degrades to an empty section
    on failure rather than failing the whole call:

    - ``builtins``: ``GET /v1/agents`` (template agents), projected to
      ``{agent_id, name, description, harness}``.
    - ``session_agents``: ``GET /v1/sessions``, projected to
      ``{session_id, agent_id, agent_name, status}`` so the caller can
      launch the agent directly (``sys_session_create`` by
      ``agent_id``) or ``sys_agent_get`` / ``sys_agent_download`` a
      chosen session.
    - ``local_configs``: a scan of the os_env cwd's agent-config subdir
      (YAMLs authored with ``sys_os_write`` per the agent-authoring
      skill), projected to ``{name, path, description}``.

    On a pinned Smart Routing session the ``builtins`` section is confined
    to the caller's own model family (:func:`_spawn_family`) — an agent it
    could never route a spawn onto is not a launchable agent for it. The
    other two sections carry no harness to filter on; the child-create gate
    refuses those.

    :param server_client: HTTP client pointed at the Omnigent server.
    :param agent_spec: The running agent's spec, for os_env cwd
        resolution of the local-config scan.
    :param conversation_id: The caller's session id, for os_env cwd.
    :param runner_workspace: The runner workspace, authoritative cwd.
    :param limit: Optional maximum rows returned from each source. When
        omitted, the complete legacy result is preserved while it fits.
    :param cursor_state: Opaque continuation positions for each source.
    :returns: The legacy complete JSON result while it fits, otherwise a
        bounded page with continuation metadata.
    """
    default_source_limit = limit or _AGENT_LIST_PAGE_LIMIT

    spec = _effective_runner_os_env_spec(agent_spec, conversation_id, runner_workspace)
    assert spec.cwd is not None
    configs_dir = Path(spec.cwd) / _AGENT_CONFIG_SUBDIR
    readiness_diagnostics: dict[str, str] = {}
    # Started now so the first server fetch runs alongside these reads.
    side_reads = asyncio.gather(
        asyncio.to_thread(_scan_local_agent_configs, configs_dir),
        _agent_list_host_readiness(
            server_client, conversation_id, diagnostics=readiness_diagnostics
        ),
        _spawn_family(server_client, conversation_id),
        _agent_quotas_via_rest(server_client, conversation_id),
    )
    from omnigent.harness_availability import harness_launch_availability
    from omnigent.runtime.instruction_layers import quota_product_for_harness

    def _summarize_quota_windows(quota: _JsonObject) -> _JsonObject:
        summarized = dict(quota)
        windows = summarized.get("windows")
        if isinstance(windows, list):
            severity = {"exhausted": 0, "low": 1, "tight": 2, "ok": 3, "unknown": 4}
            evidence = [w for w in windows if isinstance(w, dict)]
            evidence.sort(
                key=lambda w: (
                    severity.get(str(w.get("state")), 4),
                    w.get("pace_pct") or 0,
                )
            )
            summarized["windows"] = evidence[:4]
            if len(evidence) > 4:
                summarized["total_windows"] = len(evidence)
                summarized["omitted_windows"] = len(evidence) - 4
                summarized["full_evidence"] = {
                    "method": "GET",
                    "path": f"/v1/sessions/{conversation_id}/agent-quota",
                }
        pools = _string_object_dict(summarized.get("pools"))
        if pools is not None:
            summarized["pools"] = {
                pool_id: _summarize_quota_windows(pool_entry)
                if isinstance(pool_entry, dict)
                else pool_entry
                for pool_id, pool_entry in pools.items()
            }
        return summarized

    async def _fetch(
        source_limit: int | None,
    ) -> tuple[dict[str, list[_JsonObject]], dict[str, _DiscoveryPage]]:
        server_limit = source_limit or default_source_limit
        builtins_page, sessions_page = await asyncio.gather(
            _agent_list_fetch(
                "/v1/agents",
                server_client,
                after=cursor_state["builtins"][1],
                limit=server_limit,
                exhausted=cursor_state["builtins"][0] == _DISCOVERY_END,
            ),
            _agent_list_fetch(
                "/v1/sessions",
                server_client,
                after=cursor_state["session_agents"][1],
                limit=server_limit,
                exhausted=cursor_state["session_agents"][0] == _DISCOVERY_END,
            ),
        )
        local_configs, readiness, family, quotas = await side_reads
        local_state, local_after = cursor_state["local_configs"]
        if local_state == _DISCOVERY_END:
            remaining_configs = []
        elif local_after is not None:
            remaining_configs = [
                row for row in local_configs if str(row.get("path", "")) > local_after
            ]
        else:
            remaining_configs = local_configs
        listing = _project_agent_list(
            builtins_page.rows,
            sessions_page.rows,
            remaining_configs[:default_source_limit],
        )
        listing["builtins"] = _in_spawn_family(listing["builtins"], family)
        quota_map = _string_object_dict(quotas.get("agents")) or {}
        harness_quotas = _string_object_dict(quotas.get("harnesses")) or {}
        harness_products = _string_object_dict(quotas.get("harness_products")) or {}
        choice_meta = _string_object_dict(quotas.get("session_choice"))
        paused_agents = (
            _string_object_dict(choice_meta.get("paused_agents"))
            if choice_meta and choice_meta.get("enabled")
            else None
        )
        for row in listing["builtins"]:
            harness = _optional_string(row.get("harness"))
            available, reason = harness_launch_availability(harness, readiness)
            row["available_on_host"] = available
            row["unavailable_reason"] = reason
            quota = _string_object_dict(harness_quotas.get(harness)) if harness else None
            if quota is None:
                product = (
                    _optional_string(harness_products.get(harness)) if harness else None
                ) or quota_product_for_harness(harness)
                quota = _string_object_dict(quota_map.get(product)) if product else None
            if quota is not None:
                quota = _summarize_quota_windows(quota)
            row["quota"] = quota
            agent_pause = (
                _string_object_dict(paused_agents.get(str(row.get("agent_id") or "")))
                if paused_agents
                else None
            )
            if agent_pause:
                row.update(agent_pause)
        return listing, {
            "builtins": builtins_page,
            "session_agents": sessions_page,
            "local_configs": _DiscoveryPage(
                listing["local_configs"],
                len(listing["local_configs"]) < len(remaining_configs),
                row_cursors=True,
            ),
        }

    result = await _fitted_discovery_result(
        _fetch,
        limit=limit,
        cursor_state=cursor_state,
        continued=continued,
        tool_name="sys_agent_list",
        filters={},
    )
    *_, quotas = await side_reads
    choice = _string_object_dict(quotas.get("session_choice"))
    issues = quotas.get("usage_issues")
    extras: _JsonObject = {}
    if readiness_diagnostics:
        extras["readiness_lookup_reason"] = readiness_diagnostics["host_lookup_reason"]
    if quotas.get("quota_read_reason"):
        extras["quota_read_reason"] = quotas["quota_read_reason"]
    if choice is not None:
        extras["session_choice"] = choice
    if isinstance(issues, list) and issues:
        extras["usage_issues"] = issues
    if extras:
        return json.dumps({**json.loads(result), **extras})
    return result


def _project_agent_list(
    builtins_raw: list[_JsonObject],
    sessions_raw: list[_JsonObject],
    local_configs: list[_JsonObject],
) -> dict[str, list[_JsonObject]]:
    """
    Project the three raw ``sys_agent_list`` sources into the tool result.

    Built-in :class:`AgentObject` rows are projected to
    ``{agent_id, name, description, harness}`` (note ``id`` → ``agent_id``
    for naming consistency with the rest of the surface); session rows to
    ``{session_id, agent_id, agent_name, status}``; local configs pass
    through unchanged.

    :param builtins_raw: ``data`` rows from ``GET /v1/agents``.
    :param sessions_raw: ``data`` rows from ``GET /v1/sessions``.
    :param local_configs: Entries from :func:`_scan_local_agent_configs`.
    :returns: ``{builtins, session_agents, local_configs}``.
    """
    builtins: list[_JsonObject] = [
        {
            "agent_id": a.get("id"),
            "name": a.get("name"),
            "description": a.get("description"),
            "harness": a.get("harness"),
        }
        for a in builtins_raw
    ]
    session_agents: list[_JsonObject] = [
        {
            "session_id": s.get("id"),
            "agent_id": s.get("agent_id"),
            "agent_name": s.get("agent_name"),
            "status": s.get("status"),
        }
        for s in sessions_raw
    ]
    return {
        "builtins": builtins,
        "session_agents": session_agents,
        "local_configs": local_configs,
    }


def _session_list_filters(
    agent_name: object,
    include_archived: bool,
    visibility: str = _SESSION_LIST_DEFAULT_VISIBILITY,
    archived: str = "exclude",
    project: str | None = None,
    created_by_this_session: bool = False,
) -> _JsonObject:
    """
    The ``sys_session_list`` filters a continuation cursor is bound to.

    ``include_archived`` and a non-default ``visibility`` are recorded only
    when set, so cursors issued before those arguments existed still match a
    call that omits them.

    :param agent_name: The caller's ``agent_name`` argument, e.g. ``"researcher"``.
    :param include_archived: Whether archived sessions are listed.
    :param visibility: Which sessions the global view covers, e.g. ``"mine"``.
    :param created_by_this_session: Whether only the caller's workers are listed.
    :returns: The filter mapping, e.g. ``{"agent_name": None}``.
    """
    filters: _JsonObject = {
        "agent_name": agent_name if isinstance(agent_name, str) and agent_name else None,
        "archived": archived,
    }
    if include_archived:
        filters["include_archived"] = True
    if visibility != _SESSION_LIST_DEFAULT_VISIBILITY:
        filters["visibility"] = visibility
    if project is not None:
        filters["project"] = project
    if created_by_this_session:
        filters["created_by_this_session"] = True
    return filters


async def _session_list_via_rest(
    conversation_id: str,
    server_client: httpx.AsyncClient,
    agent_name: object = None,
    *,
    include_archived: bool = False,
    visibility: str = _SESSION_LIST_DEFAULT_VISIBILITY,
    project: str | None = None,
    created_by_this_session: bool = False,
    limit: int | None,
    cursor_state: dict[str, _DiscoveryState],
    continued: bool,
    archived: str = "exclude",
) -> str:
    """
    Return the two-view session list: ``sub_agents`` + global ``sessions``.

    ``sub_agents`` is the caller's named-sub-agent view (children, plus
    parent/siblings when the caller is itself a child) — see
    :func:`_collect_sub_agents`. ``sessions`` is the **global**,
    permission-bounded list of the caller's own sessions (or, per
    ``visibility``, those shared with them or both), each
    annotated with status + runner connectivity, optionally filtered by
    ``agent_name`` and by the archived view — see
    :func:`_collect_global_sessions`. Both are best-effort: a failure in
    either view yields an empty list for it rather than failing the whole
    call.

    :param conversation_id: The caller session id, e.g. ``"conv_root1"``.
    :param server_client: HTTP client pointed at the Omnigent server.
    :param agent_name: Optional agent-name filter for the global
        ``sessions`` view; ignored for ``sub_agents``.
    :param include_archived: Also list archived sessions in the global view.
    :param visibility: ``"mine"``, ``"shared"`` or ``"all"`` — the server's
        ownership filter for the global view.
    :param created_by_this_session: List only sessions the caller started, and
        skip the ``sub_agents`` view.
    :param limit: Optional maximum rows returned from the global sessions view;
        :data:`_SESSION_LIST_DEFAULT_LIMIT` when omitted.
    :param cursor_state: Opaque continuation position for the global sessions view.
    :param archived: Archived-session view for the global list —
        ``"exclude"`` (default), ``"include"``, or ``"only"``. Joins the
        cursor's filter set so a cursor cannot be replayed under another view.
    :returns: The complete JSON result when no ``limit`` was given and at most
        :data:`_SESSION_LIST_DEFAULT_LIMIT` sessions exist, otherwise a bounded
        page with continuation metadata.
    """
    partial_sources: dict[str, str] = {}
    # Finding this session's workers doesn't need its named children.
    sub_agents = (
        []
        if created_by_this_session
        else await _collect_sub_agents(conversation_id, server_client, diagnostics=partial_sources)
    )

    async def _fetch(
        source_limit: int | None,
    ) -> tuple[dict[str, list[_JsonObject]], dict[str, _DiscoveryPage]]:
        page_limit = source_limit or limit or _SESSION_LIST_DEFAULT_LIMIT
        if cursor_state["sessions"][0] == _DISCOVERY_END:
            sessions_page = _DiscoveryPage([], False)
        elif created_by_this_session:
            # Matches are filtered locally, so a trimmed page resumes from a row id.
            sessions_page = replace(
                await _collect_created_sessions(
                    conversation_id,
                    server_client,
                    agent_name,
                    include_archived=include_archived,
                    visibility=visibility,
                    project=project,
                    after=cursor_state["sessions"][1],
                    limit=page_limit,
                    archived=archived,
                ),
                row_cursors=True,
            )
        else:
            sessions_page = await _collect_global_sessions(
                server_client,
                agent_name,
                include_archived=include_archived,
                visibility=visibility,
                project=project,
                after=cursor_state["sessions"][1],
                limit=page_limit,
                archived=archived,
            )
        sections = {
            "sub_agents": cast(list[_JsonObject], sub_agents),
            "sessions": sessions_page.rows,
        }
        return sections, {"sessions": sessions_page}

    result = await _fitted_discovery_result(
        _fetch,
        limit=limit,
        cursor_state=cursor_state,
        continued=continued,
        tool_name="sys_session_list",
        filters=_session_list_filters(
            agent_name,
            include_archived,
            visibility,
            archived=archived,
            project=project,
            created_by_this_session=created_by_this_session,
        ),
        page_sections=("sessions",),
        default_limit=_SESSION_LIST_DEFAULT_LIMIT,
    )
    if partial_sources:
        result = json.dumps({**json.loads(result), "partial_sources": partial_sources})
    return await _fill_returned_runner_online(result, server_client)


async def _collect_created_sessions(
    conversation_id: str,
    server_client: httpx.AsyncClient,
    agent_name: object,
    *,
    include_archived: bool,
    visibility: str,
    project: str | None,
    after: str | None,
    limit: int,
    archived: str = "exclude",
) -> _DiscoveryPage:
    """
    The global session view narrowed to sessions *conversation_id* started.

    Pages ``GET /v1/sessions`` in large source pages here, so a trigger manager
    makes one call instead of following a cursor through every session it owns.
    Stops after more than ``limit`` matches, at the end of the listing, or once
    :data:`_CREATED_SESSIONS_SCAN_LIMIT` rows were scanned.

    :param conversation_id: The caller; rows whose ``created_by_session_id`` is
        this id are kept, e.g. ``"conv_manager"``.
    :param server_client: HTTP client pointed at the Omnigent server.
    :param agent_name: Optional agent-name filter, as for the global view.
    :param include_archived: Also list archived sessions.
    :param visibility: The server's ownership filter, e.g. ``"mine"``.
    :param project: Optional project-name filter.
    :param after: Server cursor to resume from, if any.
    :param limit: Rows the caller asked for; one extra match proves more remain.
    :returns: The matching rows and the source continuation state.
    """
    matches: list[_JsonObject] = []
    scanned = 0
    while True:
        page = await _collect_global_sessions(
            server_client,
            agent_name,
            include_archived=include_archived,
            visibility=visibility,
            project=project,
            after=after,
            limit=_AGENT_LIST_PAGE_LIMIT,
            archived=archived,
        )
        if page.failed:
            # A failed read can't prove a worker is absent, so never report "none".
            return _DiscoveryPage(matches, True, after, failed=not matches)
        matches += [
            row for row in page.rows if row.get("created_by_session_id") == conversation_id
        ]
        scanned += _AGENT_LIST_PAGE_LIMIT
        if (
            not page.has_more
            or page.next_after is None
            or len(matches) > limit
            or scanned >= _CREATED_SESSIONS_SCAN_LIMIT
        ):
            return _DiscoveryPage(matches, page.has_more, page.next_after)
        after = page.next_after


async def _fill_returned_runner_online(result: str, server_client: httpx.AsyncClient) -> str:
    """
    Resolve ``runner_online`` for the session rows the tool actually returns.

    The global view can fetch more sessions than the output budget keeps
    (an older server's archive fallback fetches :data:`_AGENT_LIST_PAGE_LIMIT`),
    so resolving before paging fired one status call per runner across the
    whole fetch. Rows are sized with the :data:`_RUNNER_ONLINE_SIZING_PLACEHOLDER`,
    the widest value, so the chosen page stays within the budget once real
    values replace it.

    :param result: Serialized ``sys_session_list`` result from
        :func:`_bounded_discovery_result`.
    :param server_client: HTTP client pointed at the Omnigent server.
    :returns: The same result with each returned row's ``runner_online``
        resolved; error results pass through unchanged.
    """
    payload = json.loads(result)
    rows = payload.get("sessions")
    if not isinstance(rows, list) or not rows:
        return result
    online = await _resolve_runner_online_map(rows, server_client)
    for row in rows:
        row["runner_online"] = online.get(_optional_string(row.get("runner_id")) or "")
    return json.dumps(payload)


async def _open_file_via_rest(
    args: _JsonObject,
    conversation_id: str | None,
    server_client: httpx.AsyncClient | None,
) -> str:
    """Validate and forward a UI request using only the calling session's identity."""
    if server_client is None or not conversation_id:
        return json.dumps({"error": "ui_open_file requires server access and a session id"})
    try:
        body = OpenFileRequest.model_validate(args)
        response = await server_client.post(
            f"/v1/sessions/{conversation_id}/ui/open-file",
            json=body.model_dump(),
            timeout=30.0,
        )
        response.raise_for_status()
        result = response.json()
        if not isinstance(result, dict) or type(result.get("subscribers")) is not int:
            return json.dumps({"error": "ui_open_file returned an invalid delivery response"})
        return json.dumps(result)
    except (httpx.HTTPError, ValueError) as exc:
        return json.dumps({"error": f"ui_open_file failed: {exc}"})


async def _rename_descendant_session_via_rest(
    target_id: str,
    title: str,
    *,
    caller_id: str,
    server_client: httpx.AsyncClient,
) -> str:
    """Retitle another session in the caller's subtree through the server API.

    :param target_id: The descendant session to retitle, e.g. ``"conv_child"``.
    :param title: The normalized title proposal, already length-checked.
    :param caller_id: The calling session's own id.
    :param server_client: HTTP client pointed at the Omnigent server.
    :returns: JSON ``{"renamed": true, ...}`` on success; otherwise a JSON
        refusal (``session_not_found``, ``access_denied``, ``not_descendant``,
        ``session_closed``, ``title_taken``) or error object.
    """
    try:
        target_response = await server_client.get(
            f"/v1/sessions/{target_id}",
            params=_SESSION_METADATA_PARAMS,
            timeout=30.0,
        )
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"error": f"sys_session_rename failed: {exc}"})
    if target_response.status_code == 404:
        return json.dumps({"renamed": False, "title": None, "reason": "session_not_found"})
    if target_response.status_code in (401, 403):
        return json.dumps({"renamed": False, "title": None, "reason": "access_denied"})
    if target_response.status_code != 200:
        return json.dumps(
            {
                "error": f"sys_session_rename returned {target_response.status_code}",
                "detail": target_response.text[:200],
            }
        )
    try:
        target_payload = target_response.json()
    except ValueError as exc:
        return json.dumps({"error": f"sys_session_rename returned invalid JSON: {exc}"})
    target_snapshot = _string_object_dict(target_payload)
    if target_snapshot is None:
        return json.dumps({"error": "sys_session_rename returned malformed session data"})
    parent_id = _optional_string(target_snapshot.get("parent_session_id"))
    if parent_id is None or not await _is_descendant(server_client, caller_id, target_snapshot):
        return json.dumps({"renamed": False, "title": None, "reason": "not_descendant"})
    raw_title = _optional_string(target_snapshot.get("title"))
    if is_session_closed(_string_mapping(target_snapshot.get("labels")), raw_title):
        return json.dumps({"renamed": False, "title": None, "reason": "session_closed"})
    # The prefix is kept and siblings are checked because the (parent, title)
    # pair is the child's continuation address for sys_session_send.
    display_title = title_without_closed_marker(raw_title) or ""
    parsed = _parse_session_title(display_title)
    prefix = ""
    if parsed.agent is not None:
        head, _, tail = display_title.partition(":")
        prefix = f"ui:{parsed.agent}:" if head == "ui" and ":" in tail else f"{parsed.agent}:"
    full_title = f"{prefix}{title}" if prefix and not title.startswith(prefix) else title
    # The route caps at limit=1000, so this sibling check is best-effort:
    # the server does not enforce title uniqueness at write time.
    children = await _list_child_sessions(
        server_client=server_client,
        conversation_id=parent_id,
        limit=1000,
        include_archived=True,
    )
    if isinstance(children, str):
        return json.dumps({"error": children})
    for child in children:
        if child.get("id") != target_id and child.get("title") == full_title:
            return json.dumps({"renamed": False, "title": None, "reason": "title_taken"})
    try:
        patch = await server_client.patch(
            f"/v1/sessions/{target_id}",
            json={"title": full_title},
            timeout=30.0,
        )
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"error": f"sys_session_rename failed: {exc}"})
    if patch.status_code == 404:
        return json.dumps({"renamed": False, "title": None, "reason": "session_not_found"})
    if patch.status_code in (401, 403):
        return json.dumps({"renamed": False, "title": None, "reason": "access_denied"})
    if patch.status_code >= 400:
        return json.dumps(
            {
                "error": f"sys_session_rename returned {patch.status_code}",
                "detail": patch.text[:200],
            }
        )
    result: _JsonObject = {"renamed": True, "title": full_title, "reason": None}
    if len(children) >= 1000:
        result["uniqueness_check"] = "partial"
        result["uniqueness_check_reason"] = "sibling_limit_reached"
    return json.dumps(result)


async def _rename_current_session_via_rest(
    args: _JsonObject,
    conversation_id: str | None,
    server_client: httpx.AsyncClient | None,
) -> str:
    """Rename the calling session through the server API.

    Session naming is metadata, never a prerequisite for the user's turn.
    Every failure therefore becomes a tool-result envelope so a missing route,
    unavailable server, or malformed response cannot abort the harness session.
    """
    if server_client is None:
        return json.dumps({"error": "sys_session_rename requires server access"})
    if conversation_id is None:
        return json.dumps({"error": "sys_session_rename requires a session id"})
    title = args.get("title")
    if not isinstance(title, str):
        return json.dumps({"error": "sys_session_rename requires a string 'title'"})
    # Enforce exactly the bounds the tool schema advertises to the LLM.
    max_chars = _SESSION_RENAME_TITLE_MAX_CHARS
    if len(title) < 2 or len(title) > max_chars:
        return json.dumps({"error": f"sys_session_rename title must be 2-{max_chars} characters"})
    if "\n" in title or "\r" in title:
        return json.dumps({"error": "sys_session_rename title must be a single line"})
    normalized_title = " ".join(title.split())
    if len(normalized_title) < 2:
        return json.dumps({"error": f"sys_session_rename title must be 2-{max_chars} characters"})
    session_id = args.get("session_id")
    if session_id is not None and session_id != conversation_id:
        if not isinstance(session_id, str) or not session_id:
            return json.dumps(
                {"error": "sys_session_rename requires a non-empty string 'session_id'"}
            )
        return await _rename_descendant_session_via_rest(
            session_id,
            normalized_title,
            caller_id=conversation_id,
            server_client=server_client,
        )
    # Only a top-level session may rename itself: a sub-agent's title is its
    # (parent, title) continuation address for sys_session_send, so a child
    # rename would corrupt sibling addressing. Refuse explicitly, matching
    # the old seed-gated endpoint's response for child sessions.
    try:
        info_response = await _get_session_metadata(server_client, conversation_id, timeout=30.0)
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"error": f"sys_session_rename failed: {exc}"})
    if info_response.status_code >= 400:
        return json.dumps(
            {
                "error": f"sys_session_rename returned {info_response.status_code}",
                "detail": info_response.text[:200],
            }
        )
    try:
        info_payload = info_response.json()
    except ValueError as exc:
        return json.dumps({"error": f"sys_session_rename returned invalid JSON: {exc}"})
    # Fail closed: only a payload that positively shows a parentless session
    # may proceed — a malformed or version-skewed snapshot must not let a
    # child rename slip through and corrupt its continuation address. Exactly
    # None means top-level; a non-empty string means child; anything else
    # (empty string, wrong type) is malformed and blocks the rename.
    if not isinstance(info_payload, dict) or "parent_session_id" not in info_payload:
        return json.dumps(
            {"error": "sys_session_rename could not verify the session is top-level"}
        )
    parent_session_id = info_payload["parent_session_id"]
    if parent_session_id is not None:
        if isinstance(parent_session_id, str) and parent_session_id:
            return json.dumps({"renamed": False, "title": None, "reason": "not_top_level"})
        return json.dumps(
            {"error": "sys_session_rename could not verify the session is top-level"}
        )
    try:
        response = await server_client.post(
            f"{_session_url(conversation_id)}/agent-title",
            json={"title": normalized_title},
            timeout=90.0,
        )
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"error": f"sys_session_rename failed: {exc}"})
    if response.status_code >= 400:
        return json.dumps(
            {
                "error": f"sys_session_rename returned {response.status_code}",
                "detail": response.text[:200],
            }
        )
    try:
        payload = response.json()
    except ValueError as exc:
        return json.dumps({"error": f"sys_session_rename returned invalid JSON: {exc}"})
    if not isinstance(payload, dict):
        return json.dumps({"error": "sys_session_rename returned a non-object response"})
    if payload.get("renamed") is False:
        return json.dumps(payload)
    updated_title = payload.get("title")
    if not isinstance(updated_title, str):
        return json.dumps({"error": "sys_session_rename response omitted the updated title"})
    return json.dumps({"renamed": True, "title": updated_title, "reason": None})


async def _session_handover_via_rest(
    args: _JsonObject,
    conversation_id: str | None,
    server_client: httpx.AsyncClient | None,
) -> str:
    """Record a handover note through the server API.

    The note is metadata for the next session, never a prerequisite for the
    user's turn, so every failure becomes a tool-result envelope. A successful
    rotation request also arms the runner's idle-edge ``/clear``.
    """
    if server_client is None:
        return json.dumps({"error": "sys_session_handover requires server access"})
    if conversation_id is None:
        return json.dumps({"error": "sys_session_handover requires a session id"})
    handover = args.get("handover")
    if not isinstance(handover, str) or not handover.strip():
        return json.dumps({"error": "sys_session_handover requires a non-empty string 'handover'"})
    rotate = args.get("rotate", True)
    if not isinstance(rotate, bool):
        return json.dumps({"error": "sys_session_handover requires a boolean 'rotate'"})
    auto = args.get("auto", False)
    if not isinstance(auto, bool):
        return json.dumps({"error": "sys_session_handover requires a boolean 'auto'"})
    try:
        response = await server_client.post(
            f"/v1/sessions/{conversation_id}/handover",
            json={"handover": handover, "rotate": rotate, **({"auto": auto} if auto else {})},
            timeout=30.0,
        )
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"error": f"sys_session_handover failed: {exc}"})
    if response.status_code >= 400:
        return json.dumps(
            {
                "error": f"sys_session_handover returned {response.status_code}",
                "detail": response.text[:200],
            }
        )
    try:
        payload = response.json()
    except ValueError as exc:
        return json.dumps({"error": f"sys_session_handover returned invalid JSON: {exc}"})
    if not isinstance(payload, dict):
        return json.dumps({"error": "sys_session_handover returned a non-object response"})
    item_id = payload.get("item_id")
    if not isinstance(item_id, str) or not item_id:
        return json.dumps({"error": "sys_session_handover response omitted the handover item id"})
    recorded_rotate = payload.get("rotate")
    if not isinstance(recorded_rotate, bool):
        return json.dumps({"error": "sys_session_handover response omitted the rotate flag"})
    result: _JsonObject = {"recorded": True, "item_id": item_id, "rotate": recorded_rotate}
    if "deferred" in payload:
        result["deferred"] = payload["deferred"]
    if payload.get("deferred") == "draft_may_remain":
        result["note"] = (
            "Rotation not started: an earlier rotation command may still be in the terminal "
            "input. Ask the user to inspect and clear the terminal input, then type /clear."
        )
    elif payload.get("deferred") == "unconfirmed":
        result["note"] = (
            "Rotation not started: an earlier rotation command was typed, but its new session "
            "was never confirmed. Ask the user to inspect the terminal before typing /clear."
        )
    elif payload.get("deferred"):
        result["note"] = (
            f"Rotation deferred ({payload['deferred']}). Keep working; a new notice follows "
            "when the context is low again."
        )
    if recorded_rotate:
        from omnigent.runner.app import record_pending_rotation

        record_pending_rotation(conversation_id)
        result["note"] = (
            "Rotation requested: the session moves to a new session once this turn ends and "
            "the session is idle. If it cannot, a notice in this session says what follows."
        )
    return json.dumps(result)


# Bound on the caller-ancestry walk; deeper trees fail safe to "in lineage".
_ARCHIVE_LINEAGE_MAX_HOPS = 32


def _archive_error(tool_name: str, resp: httpx.Response, session_id: str) -> str:
    """Map a non-2xx session PATCH to the archive tools' typed errors."""
    if resp.status_code == 404:
        return json.dumps({"error": "session_not_found", "session_id": session_id})
    if resp.status_code in (401, 403):
        return json.dumps(
            {
                "error": "access_denied",
                "session_id": session_id,
                "message": _omnigent_error_message(resp)
                or "only the session owner can archive or unarchive it.",
            }
        )
    detail = _omnigent_error_message(resp)
    return json.dumps(
        {
            "error": f"{tool_name} returned {resp.status_code}",
            **({"detail": detail} if detail else {}),
        }
    )


async def _caller_lineage_contains(
    target_id: str,
    caller_id: str,
    server_client: httpx.AsyncClient,
) -> bool:
    """
    Return whether ``target_id`` is the caller or one of its ancestors.

    Archiving a session tears down its whole subtree, so the caller's own
    turn is at risk exactly when this holds. Any lookup failure fails safe
    to ``True``: the teardown then waits for the turn instead of cutting it.

    :param target_id: Session being archived, e.g. ``"conv_root"``.
    :param caller_id: The calling session id, e.g. ``"conv_child"``.
    :param server_client: HTTP client pointed at the Omnigent server.
    :returns: ``True`` when the caller sits in the target's subtree.
    """
    current: str | None = caller_id
    for _hop in range(_ARCHIVE_LINEAGE_MAX_HOPS):
        if current is None:
            return False
        if current == target_id:
            return True
        try:
            resp = await server_client.get(
                f"/v1/sessions/{current}",
                params={"include_items": "false", "include_liveness": "false"},
                timeout=30.0,
            )
        except Exception:  # noqa: BLE001
            return True
        if resp.status_code != 200:
            return True
        body = _string_object_dict(resp.json())
        if body is None:
            return True
        current = _optional_string(body.get("parent_session_id"))
    return True


async def _session_archive_via_rest(
    tool_name: str,
    args: _JsonObject,
    *,
    conversation_id: str | None,
    server_client: httpx.AsyncClient | None,
) -> str:
    """
    Archive or unarchive a session through ``PATCH /v1/sessions/{id}``.

    Same route and owner gate as the web archive: the server requires owner
    access, applies the 8-second undo window and the Host's stop-on-archive
    policy. A target that is the caller or its ancestor is archived with
    ``stop_when_idle`` so the teardown waits for the caller's turn to end;
    external archive requests a turn interrupt immediately. The server
    waits for the archive tree to settle before closing a family runner.
    It applies the flag only on a real archive transition, so
    the intent is sent on every archive PATCH rather than decided from a
    snapshot that a concurrent unarchive could make stale.

    :param tool_name: ``"sys_session_archive"`` or ``"sys_session_unarchive"``.
    :param args: Parsed tool arguments; ``session_id`` (optional for archive,
        defaulting to the caller).
    :param conversation_id: The calling session id.
    :param server_client: HTTP client pointed at the Omnigent server.
    :returns: JSON result, or a JSON error object (``session_not_found``,
        ``access_denied``, or a status error).
    """
    if server_client is None:
        return json.dumps({"error": f"{tool_name} requires server access"})
    if conversation_id is None:
        return json.dumps({"error": f"{tool_name} requires a session id"})
    archive = tool_name == SysSessionArchiveTool.name()
    raw_target = args.get("session_id")
    if raw_target is None and archive:
        raw_target = conversation_id
    if not isinstance(raw_target, str) or not raw_target:
        return json.dumps({"error": f"{tool_name} requires a non-empty 'session_id' string"})
    target_id = raw_target
    from omnigent.server.session_collab import AGENT_SESSION_HEADER

    # The PATCH is the owner gate and maps 404/401/403, so no snapshot read is
    # needed. The deferral intent is always recomputed from the caller lineage
    # and always sent: a GET's archived flag could have gone stale before the
    # PATCH, and the intent must never be dropped on that interleaving.
    patch_body: _JsonObject = {"archived": archive}
    stop_when_idle = archive and await _caller_lineage_contains(
        target_id, conversation_id, server_client
    )
    if stop_when_idle:
        patch_body["stop_when_idle"] = True
    try:
        resp = await server_client.patch(
            f"/v1/sessions/{target_id}",
            json=patch_body,
            headers={AGENT_SESSION_HEADER: conversation_id},
            timeout=30.0,
        )
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"error": f"{tool_name} failed: {exc}"})
    if resp.status_code != 200:
        return _archive_error(tool_name, resp, target_id)
    result: _JsonObject = {"archived": archive, "session_id": target_id}
    if archive:
        # The Host policy is applied server-side and not echoed back, so the
        # stop is stated as conditional rather than promised.
        if not stop_when_idle:
            result["turn_interrupt"] = "requested immediately for active turns"
        result["runner_stop"] = (
            "if its host stops runners on archive: after the undo window and your turn ends"
            if stop_when_idle
            else "if its host stops runners on archive: after the 8-second undo window "
            "and any required turn settlement"
        )
        result["undo"] = "sys_session_unarchive, or Unarchive in the web Archive list"
    return json.dumps(result)


async def _collect_sub_agents(
    conversation_id: str,
    server_client: httpx.AsyncClient,
    *,
    diagnostics: dict[str, str] | None = None,
) -> list[dict[str, object]]:
    """
    Collect the caller's named-sub-agent view via ``GET .../child_sessions``.

    Returns ``[{"agent", "title", "conversation_id"}, ...]``, skipping
    closed and titleless rows so they never re-surface to the LLM; a
    plainly titled child surfaces under its title. Includes the caller's
    own children and, when the caller is
    itself a child (e.g. a user-added agent), its parent (surfaced as
    ``agent="main"``) and its siblings — so an added agent can still
    discover ``main`` and its session-mates. Best-effort: a failed
    lookup yields ``[]`` (or own-children-only) rather than raising.

    :param conversation_id: The caller session id.
    :param server_client: HTTP client pointed at the Omnigent server.
    :returns: The sub-agent entries.
    """
    try:
        resp = await server_client.get(
            f"{_session_url(conversation_id)}/child_sessions",
            params={"limit": 100},
            timeout=30.0,
        )
    except Exception:  # noqa: BLE001
        if diagnostics is not None:
            diagnostics["children"] = "children_lookup_unavailable"
        return []
    if resp.status_code != 200:
        if diagnostics is not None:
            diagnostics["children"] = "children_lookup_unavailable"
        return []
    try:
        data = resp.json()["data"]
        if not isinstance(data, list) or not all(isinstance(row, dict) for row in data):
            raise ValueError("Invalid children")
        result = _child_rows_to_entries(data)
    except (ValueError, KeyError, TypeError):
        if diagnostics is not None:
            diagnostics["children"] = "children_lookup_unavailable"
        return []

    # If the caller is itself a child, surface main + siblings too.
    parent_id = await _session_parent_id(conversation_id, server_client, diagnostics=diagnostics)
    if parent_id is not None:
        result.append({"agent": "main", "title": None, "conversation_id": parent_id})
        try:
            sib_resp = await server_client.get(
                f"{_session_url(parent_id)}/child_sessions",
                params={"limit": 100},
                timeout=30.0,
            )
            sib_resp.raise_for_status()
            data = sib_resp.json()["data"]
            if not isinstance(data, list) or not all(isinstance(row, dict) for row in data):
                raise ValueError("Invalid siblings")
            if sib_resp.status_code == 200:
                for entry in _child_rows_to_entries(data):
                    # Exclude the caller itself from its own sibling list.
                    if entry["conversation_id"] != conversation_id:
                        result.append(entry)
        except Exception:
            if diagnostics is not None:
                diagnostics["siblings"] = "siblings_lookup_unavailable"
            _logger.debug(
                "sys_session_list sibling enrichment failed for parent %s",
                parent_id,
                exc_info=True,
                extra={"session_id": conversation_id},
            )
    return result


async def _resolve_runner_online_map(
    rows: list[_JsonObject],
    server_client: httpx.AsyncClient,
) -> dict[str, bool | None]:
    """
    Resolve live connectivity for the unique runners bound across rows.

    Checks each distinct ``runner_id`` once (sessions frequently share a
    runner) so the status round-trips scale with the number of runners,
    not the number of sessions. Best-effort per runner via
    :func:`_runner_online_or_none`.

    :param rows: Session rows from ``GET /v1/sessions``.
    :param server_client: HTTP client pointed at the Omnigent server.
    :returns: Map of ``runner_id`` → online bool (or ``None`` if the
        lookup was inconclusive).
    """
    unique_ids: list[str] = []
    seen: set[str] = set()
    for r in rows:
        rid = r.get("runner_id")
        if isinstance(rid, str) and rid and rid not in seen:
            seen.add(rid)
            unique_ids.append(rid)
    # Spread the lookups so one tool call can't burst the server (and the
    # caller's per-user rate limit) with a status call per runner at once.
    concurrency = asyncio.Semaphore(_RUNNER_STATUS_CONCURRENCY)

    async def _bounded_lookup(runner_id: str) -> bool | None:
        async with concurrency:
            return await _runner_online_or_none(runner_id, server_client)

    results = await asyncio.gather(*(_bounded_lookup(rid) for rid in unique_ids))
    # strict=True: results is gathered in unique_ids order, so lengths
    # match by construction — assert it rather than silently truncating.
    return dict(zip(unique_ids, results, strict=True))


async def _collect_global_sessions(
    server_client: httpx.AsyncClient,
    agent_name: object,
    *,
    include_archived: bool = False,
    visibility: str = _SESSION_LIST_DEFAULT_VISIBILITY,
    project: str | None = None,
    after: str | None,
    limit: int,
    archived: str = "exclude",
) -> _DiscoveryPage:
    """
    Fetch the global session list via ``GET /v1/sessions``.

    Projects each listed session to ``{session_id, agent_name, title,
    status, runner_id, runner_online, parent_session_id, project_id,
    workspace, updated_at, last_message_preview, archived, archived_at}``.
    ``runner_online`` holds :data:`_RUNNER_ONLINE_SIZING_PLACEHOLDER` until
    :func:`_fill_returned_runner_online` resolves returned rows. An optional ``agent_name``
    filters the list server-side. Permission-bounded by the server (the
    runner's request carries the owning user's identity). Best-effort:
    returns ``[]`` on a fetch failure.

    An archive-inclusive ``mine``/``shared`` listing against a server that does
    not advertise ``session_list_scoped_archives`` lists ``all`` and keeps the
    rows whose ``owner`` matches the scope (see :func:`_session_row_in_scope`).
    It fails closed when the caller's identity cannot be read.

    :param server_client: HTTP client pointed at the Omnigent server.
    :param agent_name: Optional agent-name filter; applied only when a
        non-empty string.
    :param include_archived: Also return archived sessions, each marked
        ``archived``.
    :param visibility: The server's ownership filter. ``"mine"`` (the
        sidebar's default) keeps other users' sessions out of an agent's
        view; ``"shared"`` / ``"all"`` rows also carry ``owner``.
    :param after: Server cursor from the previous page, if any.
    :param limit: Maximum number of source rows to fetch.
    :param archived: ``"exclude"`` (default) lists live sessions only,
        ``"include"`` adds archived rows, and ``"only"`` lists archived
        rows exclusively.
    :returns: Projected global session entries and continuation metadata.
    """
    if archived == "exclude" and include_archived:
        archived = "include"
    include_archived = archived != "exclude"
    server_visibility = "archived" if archived == "only" else visibility
    scope_locally = False
    viewer_id: str | None = None
    if visibility != "all" and (
        archived == "only"
        or (include_archived and not await _server_scopes_archives(server_client))
    ):
        resolved, viewer_id = await _session_list_viewer(server_client)
        if not resolved:
            return _DiscoveryPage([], False, failed=True)
        server_visibility = "archived" if archived == "only" else "all"
        scope_locally = True
        limit = _AGENT_LIST_PAGE_LIMIT
    params: dict[str, str | int] = {
        "limit": limit,
        "order": "desc",
        "visibility": server_visibility,
        "include_preview": 1,
    }
    if project is not None:
        params["project"] = project
    if isinstance(agent_name, str) and agent_name:
        params["agent_name"] = agent_name
    if include_archived:
        params["include_archived"] = "true"
    if after is not None:
        params["after"] = after
    try:
        resp = await server_client.get("/v1/sessions", params=params, timeout=30.0)
    except Exception:  # noqa: BLE001
        return _DiscoveryPage([], False, failed=True)
    if resp.status_code != 200:
        return _DiscoveryPage([], False, failed=True)
    try:
        body = resp.json()
    except (UnicodeDecodeError, ValueError, json.JSONDecodeError):
        return _DiscoveryPage([], False, failed=True)
    page = _parse_discovery_page(body)
    if page.failed:
        return page
    rows = page.rows
    if scope_locally:
        rows = [r for r in rows if _session_row_in_scope(r, viewer_id, visibility)]
    return _DiscoveryPage(
        [
            {
                "session_id": r.get("id"),
                # Hide the internal ``-native-ui`` wrapper name (e.g.
                # ``pi-native-ui`` -> ``Pi``) in the global listing too, matching
                # ``sys_session_get_info``. The server-side ``agent_name`` filter
                # above still receives the caller's raw argument unchanged.
                "agent_name": public_agent_name(_optional_string(r.get("agent_name"))),
                "title": r.get("title"),
                "status": r.get("status"),
                "runner_id": r.get("runner_id"),
                "runner_online": _RUNNER_ONLINE_SIZING_PLACEHOLDER,
                "parent_session_id": r.get("parent_session_id"),
                "project_id": r.get("project_id"),
                "workspace": r.get("workspace"),
                "worktree": r.get("worktree"),
                "updated_at": r.get("updated_at"),
                "last_message_preview": r.get("last_message_preview"),
                "archived": r.get("archived"),
                "archived_at": r.get("archived_at"),
                "family": r.get("family"),
                "created_by_session_id": (_string_mapping(r.get("labels")) or {}).get(
                    CREATED_BY_SESSION_LABEL_KEY
                ),
                # Unix seconds, as sys_session_get_info reports them, so an agent can
                # keep only sessions active within a time window.
                **{
                    key: r[source]
                    for key, source in (
                        ("created_at", "created_at"),
                        ("last_activity_at", "updated_at"),
                    )
                    if isinstance(r.get(source), (int, float))
                },
                # Only an archive-inclusive listing can return archived rows.
                **({"archived": r.get("archived") is True} if include_archived else {}),
                # Every "mine" row is the caller's; elsewhere an agent must be
                # able to tell another user's session from its own.
                **(
                    {"owner": r.get("owner")}
                    if visibility != _SESSION_LIST_DEFAULT_VISIBILITY
                    else {}
                ),
            }
            for r in rows
        ],
        page.has_more,
        page.next_after,
        # The fallback filters rows locally; older servers page by row id.
        row_cursors=scope_locally,
    )


async def _server_scopes_archives(server_client: httpx.AsyncClient) -> bool:
    """
    Whether ``GET /v1/sessions`` applies ``include_archived`` to mine/shared.

    Servers advertise it as ``session_list_scoped_archives`` in ``GET /v1/info``;
    an unreadable info response counts as unsupported, which only costs the
    slower local scoping in :func:`_collect_global_sessions`.

    :param server_client: HTTP client pointed at the Omnigent server.
    :returns: ``True`` when the server scopes archive-inclusive listings itself.
    """
    try:
        info = await server_client.get("/v1/info", timeout=30.0)
        body = info.json() if info.status_code == 200 else None
    except (httpx.HTTPError, ValueError):
        return False
    return isinstance(body, dict) and body.get("session_list_scoped_archives") is True


async def _session_list_viewer(
    server_client: httpx.AsyncClient,
) -> tuple[bool, str | None]:
    """
    Resolve the caller's user id via ``GET /v1/me`` for local scoping.

    :param server_client: HTTP client pointed at the Omnigent server.
    :returns: ``(True, user_id)`` on success, where ``user_id`` is ``None`` on
        a server without authentication; ``(False, None)`` when the identity
        cannot be read, so the caller fails closed instead of guessing.
    """
    try:
        resp = await server_client.get("/v1/me", timeout=30.0)
        body = resp.json() if resp.status_code == 200 else None
    except (httpx.HTTPError, ValueError):
        return False, None
    # Only an explicit null means "no authentication"; a missing key is a
    # malformed answer, and treating it as anonymous would let an admin's
    # access to other users' sessions pass as ownership.
    if not isinstance(body, dict) or "user_id" not in body:
        return False, None
    user_id = body["user_id"]
    if user_id is not None and (not isinstance(user_id, str) or not user_id):
        return False, None
    return True, user_id


def _session_row_in_scope(row: _JsonObject, viewer_id: str | None, visibility: str) -> bool:
    """
    Whether a ``visibility=all`` row belongs to the ``mine`` / ``shared`` scope.

    Matches the server's own scoping: ``mine`` is an ownership grant held by the
    viewer, and ``shared`` is everything else the viewer can access. Only the
    row's ``owner`` counts, never ``permission_level``, because an admin's
    elevated level does not make another user's session (or one whose owner was
    deleted) theirs. A server without authentication has no ownership scopes
    and lists every session for both.

    :param row: One ``GET /v1/sessions?visibility=all`` row.
    :param viewer_id: The caller's user id, or ``None`` when ``GET /v1/me``
        reported an unauthenticated server.
    :param visibility: ``"mine"`` or ``"shared"``.
    :returns: ``True`` when the row is in the requested scope.
    """
    if viewer_id is None:
        return True
    owned = row.get("owner") == viewer_id
    return owned if visibility == "mine" else not owned


def _child_rows_to_entries(
    rows: list[_JsonObject],
) -> list[dict[str, object]]:
    """
    Map ``child_sessions`` rows to ``sys_session_list`` entries.

    Skips closed and titleless rows. A title with a colon is a
    ``<tool>:<name>`` pair the server already parsed — its ``tool`` /
    ``session_name`` are reused (including the ``"ui:<agent>:<label>"``
    form). A plain title (e.g. from ``sys_session_create``) is its own
    display title, with the row's ``tool`` kept when one is set.

    :param rows: ``data`` rows from ``GET .../child_sessions``.
    :returns: ``[{"agent", "title", "conversation_id"}, ...]``.
    """
    entries: list[dict[str, object]] = []
    for row in rows:
        title = _optional_string(row.get("title"))
        labels = _string_mapping(row.get("labels"))
        if not title or is_session_closed(labels, title):
            continue
        entry: dict[str, object] = {
            "agent": _optional_string(row.get("tool")),
            "title": _optional_string(row.get("session_name")) if ":" in title else title,
            "conversation_id": _optional_string(row.get("id")),
        }
        choice_revision = _optional_string(row.get("choice_revision"))
        if choice_revision is not None:
            entry["choice_revision"] = choice_revision
            entry["stale_choice_revision"] = bool(row.get("stale_choice_revision"))
        elif row.get("stale_choice_revision") is True:
            entry["stale_choice_revision"] = True
        entries.append(entry)
    return entries


async def _session_parent_id(
    conversation_id: str,
    server_client: httpx.AsyncClient,
    *,
    diagnostics: dict[str, str] | None = None,
) -> str | None:
    """
    Return a session's ``parent_session_id`` (None if top-level/unknown).

    Used to decide whether the caller is itself a child — i.e. a
    user-added agent that should also see ``main`` + siblings. Best-
    effort: returns ``None`` on any read failure rather than raising.

    :param conversation_id: The session to inspect.
    :param server_client: HTTP client pointed at the Omnigent server.
    :returns: The parent session id, or ``None``.
    """
    try:
        snap = await _get_session_metadata(server_client, conversation_id, timeout=30.0)
        snap.raise_for_status()
        body = snap.json()
        if not isinstance(body, dict) or "parent_session_id" not in body:
            raise ValueError("Missing parent relationship")
        parent = body["parent_session_id"]
    except Exception:  # noqa: BLE001
        if diagnostics is not None:
            diagnostics["parent"] = "parent_lookup_unavailable"
        return None
    return parent if isinstance(parent, str) and parent else None


async def _session_get_history_via_rest(
    args: _JsonObject,
    server_client: httpx.AsyncClient,
) -> str:
    """
    Read a target session's recent items via ``GET .../items``.

    Mirrors :class:`SysSessionGetHistoryTool`: returns
    ``{"conversation_id", "agent", "title", "items", "has_more"}`` with
    items in chronological order. ``before_item`` pages to the items
    older than that item id (exclusive). The target's ``agent``/``title``
    come from its session snapshot. Maps a 404 to ``session_not_found``
    and a 403/401 to ``session_out_of_tree`` (the server denied read
    access, so from the caller's vantage the target is outside the
    sessions it may read).

    :param args: Parsed tool arguments; requires ``conversation_id``,
        optional ``tail_items``, ``content_max_chars``,
        ``content_offset_chars``, and ``before_item``.
    :param server_client: HTTP client pointed at the Omnigent server.
    :returns: JSON peek result, or a JSON error object.
    """
    target_id = args.get("conversation_id")
    if not isinstance(target_id, str) or not target_id:
        return json.dumps(
            {"error": "sys_session_get_history requires a non-empty 'conversation_id' string"}
        )
    tail_items = _clamp_tail_items(args.get("tail_items", _HISTORY_DEFAULT_TAIL))
    if isinstance(tail_items, str):
        return tail_items
    content_max_chars = _clamp_history_content_chars(
        args.get("content_max_chars", _ACTIVITY_MAX_CHARS),
    )
    if isinstance(content_max_chars, str):
        return content_max_chars
    content_offset_chars = _clamp_history_offset_chars(args.get("content_offset_chars", 0))
    if isinstance(content_offset_chars, str):
        return content_offset_chars
    before_item = args.get("before_item")
    if "before_item" in args and (not isinstance(before_item, str) or not before_item):
        return json.dumps({"error": "before_item must be a non-empty item id string"})
    params: dict[str, str | int] = {"limit": tail_items, "order": "desc"}
    if isinstance(before_item, str) and before_item:
        params["after"] = before_item
    try:
        resp = await server_client.get(
            f"{_session_url(target_id)}/items",
            params=params,
            timeout=30.0,
        )
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"error": f"sys_session_get_history failed: {exc}"})
    if resp.status_code == 404:
        return json.dumps({"error": "session_not_found", "conversation_id": target_id})
    if resp.status_code in (401, 403):
        return json.dumps({"error": "session_out_of_tree", "conversation_id": target_id})
    if resp.status_code != 200:
        return json.dumps({"error": f"sys_session_get_history returned {resp.status_code}"})
    body = resp.json()
    data: list[_JsonObject] = body.get("data", [])
    has_more: bool = bool(body.get("has_more", False))
    # ``order="desc"`` returns newest-first; reverse to chronological so
    # the LLM reads top-to-bottom (matches the in-process peek).
    chronological = list(reversed(data))
    meta = await _fetch_peek_meta(target_id, server_client)
    # Load the server's pending-index helpers only when a history tool needs them.
    from omnigent.runtime import pending_elicitations

    # A parked elicitation never lands in the conversation store (it
    # lives only in the Omnigent server's pending-elicitations index, replayed
    # on the snapshot), so append the snapshot's outstanding prompts
    # after the stored tail — they are the sub-agent's most recent act.
    # Only on the first page: they trail the tail, so a before_item
    # page of older items must not repeat them.
    pending_items = (
        [pending_elicitations.project_for_peek(event) for event in meta.pending_elicitations]
        if not before_item
        else []
    )
    return _budget_history_response(
        raw_items=chronological,
        project=lambda it, max_c, off_c: _project_api_item(
            it,
            max_chars=max_c,
            offset_chars=off_c,
        ),
        content_max_chars=content_max_chars,
        content_offset_chars=content_offset_chars,
        envelope={
            "conversation_id": target_id,
            "agent": meta.agent,
            "title": meta.title,
        },
        pending_items=pending_items,
        has_more=has_more,
    )


_SESSION_SEARCH_MAX_BYTES = 30_000


def _fit_session_search_payload(
    payload: _JsonObject, *, max_bytes: int = _SESSION_SEARCH_MAX_BYTES
) -> tuple[str, int, bool]:
    """Fit ``sys_session_search`` JSON to *max_bytes*, reporting kept count and drop flag."""
    encoded = json.dumps(payload, ensure_ascii=False)
    raw_results = payload.get("results")
    results = list(raw_results) if isinstance(raw_results, list) else []
    if len(encoded.encode("utf-8")) <= max_bytes:
        return encoded, len(results), False

    for item in results:
        if (
            isinstance(item, dict)
            and isinstance(item.get("digest_text"), str)
            and len(item["digest_text"]) > 240
        ):
            item["digest_text"] = item["digest_text"][:239] + "…"
    encoded = json.dumps({**payload, "results": results}, ensure_ascii=False)
    if len(encoded.encode("utf-8")) <= max_bytes:
        return encoded, len(results), False

    for item in results:
        if isinstance(item, dict):
            item.pop("digest_text", None)
    encoded = json.dumps({**payload, "results": results}, ensure_ascii=False)
    if len(encoded.encode("utf-8")) <= max_bytes:
        return encoded, len(results), False

    trimmed = list(results)
    while len(trimmed) > 1:
        trimmed.pop()
        candidate = {
            **payload,
            "results": trimmed,
            "total_returned": len(trimmed),
            "has_more": True,
        }
        encoded = json.dumps(candidate, ensure_ascii=False)
        if len(encoded.encode("utf-8")) <= max_bytes:
            return encoded, len(trimmed), True

    if trimmed and isinstance(trimmed[0], dict):
        single = dict(trimmed[0])
        snip = str(single.get("snippet") or "")
        while (
            snip
            and len(
                json.dumps(
                    {**payload, "results": [{**single, "snippet": snip}], "total_returned": 1},
                    ensure_ascii=False,
                ).encode("utf-8")
            )
            > max_bytes
        ):
            snip = snip[: max(0, len(snip) // 2 - 1)]
        single["snippet"] = snip
        trimmed = [single]
    dropped = len(trimmed) < len(results)
    return (
        json.dumps(
            {
                **payload,
                "results": trimmed,
                "total_returned": len(trimmed),
                "has_more": bool(payload.get("has_more")) or dropped,
            },
            ensure_ascii=False,
        ),
        len(trimmed),
        dropped,
    )


async def _session_search_via_rest(
    args: _JsonObject,
    server_client: httpx.AsyncClient,
) -> str:
    """Runner-local handler for ``sys_session_search`` proxying ``GET /v1/sessions/search``."""
    from omnigent.conversation_browser import (
        cold_archive_url,
        conversation_url,
        is_absolute_http_url,
    )

    query = args.get("query")
    if not isinstance(query, str) or not query.strip():
        return json.dumps({"error": "sys_session_search requires a non-empty 'query' string"})
    if len(query) > 500:
        return json.dumps({"error": "sys_session_search 'query' must be at most 500 characters"})

    scope = args.get("scope", "index")
    if scope not in ("index", "title", "hot_content"):
        return json.dumps(
            {"error": "sys_session_search 'scope' must be index, title, or hot_content"}
        )
    tier = args.get("tier", "all")
    if tier not in ("all", "hot", "cold"):
        return json.dumps({"error": "sys_session_search 'tier' must be all, hot, or cold"})
    visibility = args.get("visibility", "mine")
    if visibility not in ("mine", "shared", "all"):
        return json.dumps(
            {"error": "sys_session_search 'visibility' must be mine, shared, or all"}
        )
    sort = args.get("sort", "relevance")
    if sort not in ("relevance", "recent"):
        return json.dumps({"error": "sys_session_search 'sort' must be relevance or recent"})

    limit = args.get("limit", 10)
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 50:
        return json.dumps(
            {"error": "sys_session_search 'limit' must be an integer between 1 and 50"}
        )

    base_params: dict[str, str | int | bool] = {
        "query": query,
        "scope": scope,
        "tier": tier,
        "include_archived": "true" if args.get("include_archived", True) is not False else "false",
        "visibility": visibility,
        "sort": sort,
        "limit": limit,
    }
    for key in ("project", "agent_name", "host_id", "after", "before", "cursor"):
        val = args.get(key)
        if val is not None:
            base_params[key] = str(val)

    base_url = str(server_client.base_url).rstrip("/")
    include_base = is_absolute_http_url(base_url)

    def _build_payload(body: _JsonObject) -> _JsonObject:
        results_out: list[_JsonObject] = []
        raw_results = body.get("results")
        for raw_hit in raw_results if isinstance(raw_results, list) else ():
            if not isinstance(raw_hit, dict):
                continue
            hit = dict(raw_hit)
            if not hit.get("url") and include_base:
                sid = str(hit.get("session_id") or "")
                rid = str(hit.get("root_id") or sid)
                if hit.get("storage_tier") == "cold":
                    hit["url"] = cold_archive_url(base_url, hit.get("archive_month"), rid)
                elif sid:
                    hit["url"] = conversation_url(base_url, sid)
            results_out.append(hit)
        return {
            "results": results_out,
            "total_returned": len(results_out),
            "has_more": bool(body.get("has_more", False)),
            "next_cursor": body.get("next_cursor"),
            "search_mode": body.get("search_mode"),
            "cold_included": bool(body.get("cold_included", False)),
            "hot_content_bounded_after": body.get("hot_content_bounded_after"),
            "timed_out": bool(body.get("timed_out", False)),
            "hint": body.get("hint"),
        }

    req_limit = limit
    for attempt in range(4):
        params = dict(base_params)
        params["limit"] = req_limit
        try:
            resp = await server_client.get("/v1/sessions/search", params=params, timeout=30.0)
        except Exception as exc:  # noqa: BLE001
            return json.dumps({"error": f"sys_session_search failed: {exc}"})

        if resp.status_code in (401, 403):
            return json.dumps({"error": "access_denied"})
        if resp.status_code == 501:
            try:
                err_body = resp.json()
            except ValueError:
                err_body = {}
            return json.dumps(
                {
                    "error": (err_body.get("error") or {}).get(
                        "code", "search_index_unavailable_split_db"
                    ),
                    "message": (err_body.get("error") or {}).get(
                        "message",
                        "Search index is unavailable on split databases; "
                        "use scope='hot_content' or sys_session_list.",
                    ),
                }
            )
        if resp.status_code != 200:
            return json.dumps({"error": f"sys_session_search returned {resp.status_code}"})

        payload = _build_payload(resp.json())
        encoded, kept, dropped = _fit_session_search_payload(payload)
        if not dropped:
            return encoded
        if kept < 1 or kept >= req_limit or attempt == 3:
            return json.dumps(
                {
                    "error": (
                        "sys_session_search result exceeds 30000-byte limit after refetch; "
                        "narrow query filters or pass a smaller limit"
                    )
                }
            )
        # Refetch at the kept page size so the server issues a matching next_cursor.
        req_limit = kept

    return json.dumps({"error": "sys_session_search result exceeds 30000-byte limit"})


async def _fetch_close_target(
    target_id: str,
    server_client: httpx.AsyncClient,
) -> _JsonObject | str:
    """
    Fetch + status-classify the close target's session snapshot.

    :param target_id: The conversation id to close, e.g. ``"conv_abc123"``.
    :param server_client: HTTP client pointed at the Omnigent server.
    :returns: The parsed snapshot dict on HTTP 200; otherwise a JSON
        error string (``session_not_found`` for 404,
        ``session_out_of_tree`` for 401/403, a generic status error
        otherwise) suitable for returning verbatim to the LLM.
    """
    try:
        snap = await _get_session_metadata(server_client, target_id, timeout=30.0)
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"error": f"sys_session_close failed: {exc}"})
    if snap.status_code == 404:
        return json.dumps({"error": "session_not_found", "conversation_id": target_id})
    if snap.status_code in (401, 403):
        return json.dumps({"error": "session_out_of_tree", "conversation_id": target_id})
    if snap.status_code != 200:
        return json.dumps({"error": f"sys_session_close returned {snap.status_code}"})
    body = _string_object_dict(snap.json())
    if body is None:
        return json.dumps({"error": "sys_session_close returned malformed session data"})
    return body


async def _close_tree_scope_error(
    target_snap: _JsonObject,
    caller_conversation_id: str,
    target_id: str,
    server_client: httpx.AsyncClient,
) -> str | None:
    """
    Enforce the close tool's spawn-tree gate over REST.

    Mirrors the in-process :func:`_resolve_session_call` check: the
    target must share the caller's ``root_conversation_id`` and must be
    a sub-agent (have a parent). The caller's own root is resolved via
    its session snapshot — a session can always read itself, so this is
    a 200 on the happy path; a non-200 is surfaced as an error rather
    than failing open. A ``None`` root on either side is treated as
    out-of-tree (never a match).

    :param target_snap: The close target's session snapshot dict (from
        :func:`_fetch_close_target`), carrying ``root_conversation_id``
        and ``parent_session_id``.
    :param caller_conversation_id: The calling session's own id, e.g.
        ``"conv_caller"``.
    :param target_id: The target conversation id, echoed into errors,
        e.g. ``"conv_abc123"``.
    :param server_client: HTTP client pointed at the Omnigent server.
    :returns: ``None`` when the target is in-tree and a sub-agent;
        otherwise a JSON error string (``session_out_of_tree`` or
        ``session_not_a_sub_agent``).
    """
    try:
        caller_snap = await _get_session_metadata(
            server_client, caller_conversation_id, timeout=30.0
        )
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"error": f"sys_session_close failed: {exc}"})
    if caller_snap.status_code != 200:
        return json.dumps(
            {
                "error": "sys_session_close could not resolve caller session "
                f"{caller_conversation_id!r}"
            }
        )
    caller_root = caller_snap.json().get("root_conversation_id")
    target_root = target_snap.get("root_conversation_id")
    if caller_root is None or target_root != caller_root:
        return json.dumps({"error": "session_out_of_tree", "conversation_id": target_id})
    if target_snap.get("parent_session_id") is None:
        return json.dumps({"error": "session_not_a_sub_agent", "conversation_id": target_id})
    return None


async def _session_close_via_rest(
    args: _JsonObject,
    conversation_id: str,
    server_client: httpx.AsyncClient,
) -> str:
    """
    Close a target sub-agent via ``GET`` snapshot + ``PATCH`` metadata.

    Mirrors :class:`SysSessionCloseTool` — including its tree-scoping:
    close is a write, so the target MUST share the caller's spawn tree
    (same ``root_conversation_id``) and MUST itself be a sub-agent (have
    a parent). Without this the REST path would let an agent tombstone
    any session it merely has edit access to — e.g. a sub-agent in one
    of the caller's *other*, unrelated spawn trees — which the in-process
    path forbids. The gate lives in the close tool (via
    :func:`_close_tree_scope_error`), not the PATCH route, because the
    route is a general title/metadata mutator; only the close tool
    carries the spawn-tree contract.

    On success marks the child with ``omnigent.closed=true`` and
    rewrites its internal title to ``"<agent>:<title>:closed:<id>"`` so
    future ``sys_session_send`` calls with the same ``(agent, title)``
    create a fresh child.

    :param args: Parsed tool arguments; requires ``conversation_id``.
    :param conversation_id: The calling session's own id, e.g.
        ``"conv_caller"``. Used to resolve the caller's spawn-tree root
        for the tree-scope check.
    :param server_client: HTTP client pointed at the Omnigent server.
    :returns: JSON ``{"closed": true, ...}`` on success; a JSON error
        object otherwise: ``session_not_found`` (404),
        ``session_out_of_tree`` (403/401, or the target's root differs
        from the caller's), or ``session_not_a_sub_agent`` (the target
        is a top-level session, not a sub-agent).
    """
    target_id = args.get("conversation_id")
    if not isinstance(target_id, str) or not target_id:
        return json.dumps(
            {"error": "sys_session_close requires a non-empty 'conversation_id' string"}
        )
    target_snap = await _fetch_close_target(target_id, server_client)
    if isinstance(target_snap, str):
        return target_snap
    scope_error = await _close_tree_scope_error(
        target_snap, conversation_id, target_id, server_client
    )
    if scope_error is not None:
        return scope_error
    # The tree gate above is the sub-agent test. A sys_session_create child
    # keeps its verbatim title, so a title that does not parse as
    # "<agent>:<title>" names the agent from the snapshot instead (same
    # fallback as the by-id send path) rather than refusing the close.
    display_title = title_without_closed_marker(_optional_string(target_snap.get("title"))) or ""
    parsed = _parse_session_title(display_title)
    agent_label = (
        parsed.agent
        or _optional_string(target_snap.get("sub_agent_name"))
        or _optional_string(target_snap.get("agent_name"))
        or "agent"
    )
    instance_title = parsed.title if parsed.title is not None else display_title
    # Suffixing the display title frees the duplicate-title slot for every
    # title form; for "<agent>:<title>" it equals the canonical tombstone.
    new_title = f"{display_title}{_CLOSED_TITLE_INFIX}{target_id}"
    try:
        patch = await server_client.patch(
            f"{_session_url(target_id)}",
            json={
                "title": new_title,
                "labels": {CLOSED_LABEL_KEY: CLOSED_LABEL_VALUE},
                # archived=True triggers the server's _spawn_archive_stop reaper,
                # which stops the child's harness / tmux / bridge cluster.
                # Without this the child's OS-process cluster is never reaped.
                "archived": True,
            },
            timeout=30.0,
        )
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"error": f"sys_session_close failed: {exc}"})
    if patch.status_code == 409:
        return _archive_error("sys_session_close", patch, target_id)
    if patch.status_code != 200:
        return json.dumps({"error": f"sys_session_close returned {patch.status_code}"})
    return json.dumps(
        {
            "closed": True,
            "conversation_id": target_id,
            "agent": agent_label,
            "title": instance_title,
        }
    )


@dataclass
class _PeekMeta:
    """
    Session metadata peek reads off the target's ``GET /v1/sessions/{id}``.

    :param agent: Parsed agent/tool segment of the title, e.g.
        ``"researcher"``; ``None`` when the title isn't sub-agent-shaped.
    :param title: Parsed instance label segment, e.g. ``"auth"``;
        ``None`` in the same case.
    :param pending_elicitations: Outstanding
        ``response.elicitation_request`` event payloads the target is
        parked on, replayed on the snapshot from the Omnigent server's
        :mod:`omnigent.runtime.pending_elicitations` index. Empty list
        when the target has none (or the snapshot couldn't be read).
    """

    agent: str | None
    title: str | None
    pending_elicitations: list[_JsonObject]


async def _fetch_peek_meta(
    target_id: str,
    server_client: httpx.AsyncClient,
) -> _PeekMeta:
    """
    Fetch a session's title + pending elicitations for peek output.

    One snapshot read serves both peek's ``agent``/``title`` labels and
    the parked-elicitation items it appends. Best-effort: returns empty
    fields when the snapshot can't be read, so a miss degrades
    gracefully (peek still returns the stored item tail) rather than
    failing the whole call.

    :param target_id: The session whose snapshot to read.
    :param server_client: HTTP client pointed at the Omnigent server.
    :returns: The parsed title plus any outstanding elicitation
        payloads (all empty/``None`` on any miss).
    """
    try:
        snap = await _get_session_metadata(server_client, target_id, timeout=30.0)
    except Exception:  # noqa: BLE001
        return _PeekMeta(agent=None, title=None, pending_elicitations=[])
    if snap.status_code != 200:
        return _PeekMeta(agent=None, title=None, pending_elicitations=[])
    body = _string_object_dict(snap.json())
    if body is None:
        return _PeekMeta(agent=None, title=None, pending_elicitations=[])
    parsed = _parse_session_title(_optional_string(body.get("title")))
    raw_pending = body.get("pending_elicitations")
    pending = _json_object_list(raw_pending)
    return _PeekMeta(agent=parsed.agent, title=parsed.title, pending_elicitations=pending)


def _session_has_isolated_os_env(
    agent_spec: AgentSpec | None,
    resource_registry: SessionResourceRegistry | None,
    conversation_id: str | None,
) -> bool:
    """Return whether the session runs inside an isolated OS or sandbox boundary."""
    from omnigent.sandbox.copy_on_write import has_copy_on_write

    os_env = getattr(agent_spec, "os_env", None)
    if os_env is not None:
        if (
            os_env.type != "caller_process"
            or os_env.fork
            or os_env.start_in_scratch
            or has_copy_on_write(os_env)
            or os_env.sandbox is None
            or os_env.sandbox.type != "none"
        ):
            return True
    if resource_registry is not None and conversation_id is not None:
        return bool(
            resource_registry.uses_copy_on_write(conversation_id)
            or (
                hasattr(resource_registry, "uses_isolated_environment")
                and resource_registry.uses_isolated_environment(conversation_id)
            )
        )
    return False


async def execute_tool(
    *,
    tool_name: str,
    arguments: str,
    server_client: httpx.AsyncClient | None = None,
    terminal_registry: TerminalRegistry | None = None,
    resource_registry: SessionResourceRegistry | None = None,
    agent_spec: AgentSpec | None = None,
    conversation_id: str | None = None,
    task_id: str | None = None,
    agent_id: str | None = None,
    agent_name: str | None = None,
    runner_workspace: Path | None = None,
    session_runtime_cwd: Callable[[str], Awaitable[Path | None]] | None = None,
    local_tool_workdir: Path | _UnsetLocalToolWorkdir | None = _UNSET_LOCAL_TOOL_WORKDIR,
    mcp_manager: RunnerMcpManager | None = None,
    session_inbox: asyncio.Queue[_JsonObject] | None = None,
    session_async_tasks: dict[str, tuple[asyncio.Task[str], asyncio.Event]] | None = None,
    harness_client: httpx.AsyncClient | None = None,
    publish_event: Callable[[str, _JsonObject], None] | None = None,
    filesystem_registry: FilesystemRegistry | None = None,
    effective_harness: str | None = None,
    skill_bundle_dir: Path | None = None,
    wake_on_async_result: AsyncResultWake | None = None,
    call_id: str | None = None,
    invocation_id: str | None = None,
    caller_user_id: str | None = None,
    session_workspace: Path | UnknownSessionWorkspace | None = None,
    permission_tiers: PermissionTierRuntime | None = None,
    discussion_capability: _JsonObject | None = None,
    credential_turn: tuple[str, int, str | None] | None = None,
    c2_execution_binding: Mapping[str, object] | None = None,
) -> str:
    """
    Execute a tool and return the output string.

    Pure execution — does NOT post the result to the harness.
    Used by ``dispatch_tool_locally`` (which adds the harness
    POST) and by ``_spawn_async_tool`` background tasks (which
    push to the inbox queue instead).

    :param tool_name: Tool to execute, e.g. ``"sys_os_shell"``.
    :param arguments: JSON-encoded arguments string.
    :param publish_event: Callback that puts an SSE event on the
        runner's per-session outbound queue. ``None`` from
        dispatch sites that don't need event emission (e.g.
        async background tools).
    :param resource_registry: Optional session-resource registry used to
        observe tool-launched terminals through the same lifecycle path as
        runner-launched terminals.
    :param session_runtime_cwd: Existing runner-owned cwd lookup for a session id.
        Lost-create recovery needs the actual child's cwd, not the caller's.
    :param filesystem_registry: Optional registry for tracking agent
        file modifications. Forwarded to ``_execute_os_env_tool``
        so that ``sys_os_write`` and ``sys_os_edit`` calls record changed
        paths for the ``GET …/changes`` endpoint. ``sys_os_shell`` is
        not tracked — shell side-effects cannot be attributed to a session.
    :param effective_harness: Harness the session actually runs, when the
        caller knows it (the server's per-session override outranks the
        spec's declaration). Decides whether the native relay's
        unconditional ``sys_os_*`` counts toward the granted surface.
    :param skill_bundle_dir: The session's bundle workdir, the skill
        registry's second discovery root.
    :param wake_on_async_result: Callback a ``sys_call_async`` background
        task invokes after queueing its completed or failed result, so the
        runner can wake a session that is no longer in a turn.
    :param call_id: The harness's tool call ID, when the caller has one; the
        journal tools key their writes on it.
    :param invocation_id: The harness's output item ID for this call (see
        :func:`get_item_id`), when the caller has one; the space tools key derived
        operation IDs on it.
    :param session_workspace: The session's own server-stored workspace, e.g.
        ``Path("/repo")``; ``None`` when it has none, or
        :data:`UNKNOWN_SESSION_WORKSPACE` when it could not be read. Bounds
        ``sys_files_upload`` reads; unlike ``runner_workspace`` it never falls
        back to the runner's.
    :returns: Tool output string.
    """
    if not arguments.strip():
        return json.dumps({"error": "malformed JSON arguments"})
    args, error = parse_json_object_arguments(arguments)
    if error is not None:
        return json.dumps({"error": error})
    assert args is not None
    if (
        mcp_manager is None
        and tool_name in _TERMINAL_TOOLS
        and not _allow_terminals_for(conversation_id)
    ):
        from omnigent.agent_controls import terminal_tools_disabled_message

        return json.dumps({"error": terminal_tools_disabled_message(effective_harness)})
    # MCP dispatch resolves the target against the spec inside the MCP
    # manager; every other branch is gated on the spec's granted surface.
    if mcp_manager is None:
        refusal = _ungranted_tool_reason(
            tool_name,
            agent_spec,
            effective_harness,
            peer_messaging_enabled=agent_spec is not None
            and _peer_messaging_enabled_for(conversation_id),
            session_open_enabled=agent_spec is not None
            and _session_open_enabled_for(conversation_id),
            terminal_access_requests_enabled=server_client is not None,
            arguments=args,
        )
        if refusal is not None:
            return json.dumps({"error": refusal})
    from omnigent.sandbox.copy_on_write import has_copy_on_write

    disposable = has_copy_on_write(getattr(agent_spec, "os_env", None)) or bool(
        resource_registry is not None
        and conversation_id is not None
        and resource_registry.uses_copy_on_write(conversation_id)
    )
    if disposable and (
        tool_name in _SKILL_TOOLS
        or tool_name in {UploadFileTool.name(), "sys_agent_download", "sys_agent_list"}
        or (tool_name == "sys_session_create" and args.get("config_path"))
        # Host-probed waits (process/file/command) need a stable filesystem the
        # probe can observe later; a copy-on-write session tears it down. Manual
        # waits, reads, and clears are still safe.
        or (
            tool_name in _SESSION_WAIT_TOOLS
            and args.get("action") == "set"
            and args.get("kind") in ("process", "file", "command")
        )
    ):
        return json.dumps(
            {
                "error": f"{tool_name} does not yet support copy_on_write environments; "
                "use sys_os_* tools and an inherited terminal for filesystem operations"
            }
        )
    if (
        tool_name in _SESSION_WAIT_TOOLS
        and args.get("action") == "set"
        and args.get("kind") in ("process", "file", "command")
        and _session_has_isolated_os_env(agent_spec, resource_registry, conversation_id)
    ):
        return json.dumps(
            {
                "error": (
                    f"{tool_name} does not support host-probed waits in isolated or sandboxed "
                    "environments; use kind='manual' instead"
                )
            }
        )
    try:
        if mcp_manager is not None:
            # All MCP tool calls are routed through the AP server's
            # /mcp endpoint, which enforces TOOL_CALL and TOOL_RESULT
            # policies centrally before forwarding to the runner's
            # /mcp/execute. No runner-side policy gate needed.
            if agent_spec is None:
                return "Error: agent_spec not available for MCP dispatch"
            output = await mcp_manager.call_tool(agent_spec, tool_name, args)
        elif tool_name in _OS_ENV_TOOLS:
            tier_scope = (
                permission_tiers.hold_ready_tier(conversation_id, harness=effective_harness)
                if permission_tiers is not None and conversation_id is not None
                else contextlib.nullcontext(None)
            )
            with tier_scope as permission_tier:
                output = await _execute_os_env_tool(
                    tool_name,
                    args,
                    resource_registry=resource_registry,
                    agent_spec=agent_spec,
                    conversation_id=conversation_id,
                    runner_workspace=runner_workspace,
                    filesystem_registry=filesystem_registry,
                    bundle_dir=(
                        None
                        if local_tool_workdir is _UNSET_LOCAL_TOOL_WORKDIR
                        else cast(Path | None, local_tool_workdir)
                    ),
                    effective_harness=effective_harness,
                    permission_tier=permission_tier,
                    c2_execution_binding=c2_execution_binding,
                    session_workspace=session_workspace,
                )
        elif tool_name in _REST_TOOLS:
            output = await _execute_rest_tool(
                tool_name,
                args,
                server_client,
                agent_id=agent_id,
                conversation_id=conversation_id,
            )
        elif tool_name in _FILE_TOOLS:
            output = await _execute_file_tool(
                tool_name,
                args,
                server_client,
                conversation_id=conversation_id,
                agent_spec=agent_spec,
                runner_workspace=runner_workspace,
                session_workspace=session_workspace,
                resource_registry=resource_registry,
            )
        elif tool_name in _TERMINAL_TOOLS:
            output = await _execute_terminal_tool(
                tool_name,
                args,
                terminal_registry=terminal_registry,
                resource_registry=resource_registry,
                agent_spec=agent_spec,
                conversation_id=conversation_id,
                task_id=task_id,
                agent_id=agent_id,
                runner_workspace=runner_workspace,
                session_inbox=session_inbox,
                publish_event=publish_event,
                server_client=server_client,
            )
        elif tool_name in _ASYNC_INBOX_TOOLS:
            output = await _execute_async_inbox_tool(
                tool_name,
                args,
                session_inbox=session_inbox,
                session_async_tasks=session_async_tasks,
                harness_client=harness_client,
                server_client=server_client,
                terminal_registry=terminal_registry,
                resource_registry=resource_registry,
                agent_spec=agent_spec,
                conversation_id=conversation_id,
                task_id=task_id,
                agent_id=agent_id,
                agent_name=agent_name,
                runner_workspace=runner_workspace,
                local_tool_workdir=local_tool_workdir,
                mcp_manager=mcp_manager,
                filesystem_registry=filesystem_registry,
                effective_harness=effective_harness,
                wake_on_async_result=wake_on_async_result,
                session_workspace=session_workspace,
                permission_tiers=permission_tiers,
            )
        elif tool_name in _SUBAGENT_TOOLS:
            output = await _execute_subagent_tool(
                args,
                server_client=server_client,
                conversation_id=conversation_id,
                agent_spec=agent_spec,
                publish_event=publish_event,
                session_inbox=session_inbox,
                call_id=call_id,
            )
            if output.startswith("Error:"):
                _note_member_dispatch_failure(conversation_id, args.get("agent"), output)
        elif tool_name in _LIST_MODELS_TOOLS:
            output = await _execute_list_models_tool(
                args, agent_spec=agent_spec, server_client=server_client
            )
        elif tool_name in _CHILD_CAP_TOOLS:
            output = await _execute_child_cap(args, server_client, conversation_id)
        elif tool_name in _CHILD_CHECKIN_TOOLS:
            output = await _execute_child_checkin(args, server_client, conversation_id)
        elif tool_name in _SESSION_WAIT_TOOLS:
            output = await _execute_session_wait(
                args,
                server_client,
                conversation_id,
                session_workspace=session_workspace,
                runner_workspace=runner_workspace,
                local_tool_workdir=(
                    None
                    if local_tool_workdir is _UNSET_LOCAL_TOOL_WORKDIR
                    else cast(Path | None, local_tool_workdir)
                ),
            )
        elif tool_name in _SCHEDULE_TOOLS:
            output = await _execute_schedule(args, server_client, conversation_id)
        elif tool_name in _HOST_LOAD_TOOLS:
            output = await _execute_host_load(args, server_client)
        elif tool_name in _SKILL_INVENTORY_TOOLS:
            output = await _execute_skill_inventory(args, server_client, conversation_id)
        elif tool_name in _HOST_RESTART_TOOLS:
            from omnigent.runner.host_restart import execute_host_restart

            output = await execute_host_restart(args, server_client, conversation_id)
        elif tool_name == SysSessionMessageTool.name():
            from omnigent.runner.session_message import execute_message_tool

            output = await execute_message_tool(args, server_client, conversation_id)
        elif tool_name == SysSessionLinkPrTool.name():
            from omnigent.runner.session_link_pr import execute_link_pr_tool

            output = await execute_link_pr_tool(args, server_client, conversation_id)
        elif tool_name in _PROJECT_TOOLS:
            from omnigent.runner.session_projects import (
                execute_project_list,
                execute_project_update,
                execute_session_update,
            )

            execute = {
                SysProjectListTool.name(): execute_project_list,
                SysSessionUpdateTool.name(): execute_session_update,
                SysProjectUpdateTool.name(): execute_project_update,
            }[tool_name]
            output = await execute(args, server_client, conversation_id)
        elif tool_name in _SESSION_CREATE_TOOLS:
            output = await _execute_session_create(
                args,
                server_client=server_client,
                conversation_id=conversation_id,
                publish_event=publish_event,
                agent_spec=agent_spec,
                runner_workspace=runner_workspace,
                session_runtime_cwd=session_runtime_cwd,
                call_id=call_id,
            )
        elif tool_name in _UI_TOOLS:
            output = await _open_file_via_rest(args, conversation_id, server_client)
        elif tool_name in _SESSION_OPEN_TOOLS:
            output = await _execute_session_open_tool(
                args,
                server_client=server_client,
                conversation_id=conversation_id,
            )
        elif tool_name in _SESSION_SELF_WRITE_TOOLS:
            if tool_name == SysSessionHandoverTool.name():
                output = await _session_handover_via_rest(
                    args,
                    conversation_id,
                    server_client,
                )
            else:
                output = await _rename_current_session_via_rest(
                    args,
                    conversation_id,
                    server_client,
                )
        elif tool_name in _SESSION_ARCHIVE_TOOLS:
            if not (
                _peer_messaging_enabled_for(conversation_id)
                or (agent_spec is not None and agent_spec.spawn)
            ):
                return json.dumps({"error": f"tool {tool_name!r} is not enabled"})
            output = await _session_archive_via_rest(
                tool_name,
                args,
                conversation_id=conversation_id,
                server_client=server_client,
            )
        elif tool_name in _SESSION_QUERY_TOOLS:
            output = await _execute_session_query_tool(
                tool_name,
                arguments,
                conversation_id=conversation_id,
                server_client=server_client,
                agent_spec=agent_spec,
            )
        elif tool_name in _WEB_FETCH_TOOLS:
            output = await _execute_web_fetch_tool(
                args,
                server_client=server_client,
                conversation_id=conversation_id,
                agent_spec=agent_spec,
                task_id=task_id,
                publish_event=publish_event,
                session_inbox=session_inbox,
            )
        elif tool_name in _WEB_SEARCH_TOOLS:
            output = await _execute_web_search_tool(
                args,
                agent_spec=agent_spec,
                conversation_id=conversation_id,
                task_id=task_id,
                agent_id=agent_id,
            )
        elif tool_name in _WEB_READ_TOOLS:
            output = await _execute_web_read_tool(
                args,
                agent_spec=agent_spec,
                conversation_id=conversation_id,
                task_id=task_id,
                agent_id=agent_id,
            )
        elif tool_name in _NIMBLE_RESEARCH_TOOLS:
            output = await _execute_nimble_research_tool(
                args,
                agent_spec=agent_spec,
                conversation_id=conversation_id,
                task_id=task_id,
                agent_id=agent_id,
            )
        elif tool_name in _NIMBLE_EXTRACT_TOOLS:
            output = await _execute_nimble_extract_tool(
                args,
                agent_spec=agent_spec,
                conversation_id=conversation_id,
                task_id=task_id,
                agent_id=agent_id,
            )
        elif tool_name in _HINDSIGHT_TOOLS:
            output = await _execute_hindsight_tool(
                args,
                tool_name=tool_name,
                agent_spec=agent_spec,
                conversation_id=conversation_id,
                task_id=task_id,
                agent_id=agent_id,
            )
        elif tool_name in _TIMER_TOOLS:
            if tool_name == "sys_timer_set":
                output = await _execute_timer_set(
                    args,
                    server_client=server_client,
                    conversation_id=conversation_id,
                    publish_event=publish_event,
                    call_id=call_id,
                )
            else:
                output = await _execute_timer_cancel(
                    args,
                    server_client=server_client,
                    conversation_id=conversation_id,
                    publish_event=publish_event,
                    call_id=call_id,
                )
        elif tool_name in _FLOW_TOOLS:
            if not _peer_messaging_enabled_for(conversation_id):
                return json.dumps({"error": f"tool {tool_name!r} is not enabled"})
            output = await _execute_flow_tool(
                tool_name,
                args,
                server_client=server_client,
                terminal_registry=terminal_registry,
                resource_registry=resource_registry,
                agent_spec=agent_spec,
                conversation_id=conversation_id,
                task_id=task_id,
                agent_id=agent_id,
                agent_name=agent_name,
                runner_workspace=runner_workspace,
                local_tool_workdir=local_tool_workdir,
                filesystem_registry=filesystem_registry,
                effective_harness=effective_harness,
                permission_tiers=permission_tiers,
            )
        elif tool_name in _TASK_LIFECYCLE_TOOLS:
            output = await _execute_task_lifecycle_tool(
                args,
                session_async_tasks=session_async_tasks,
                conversation_id=conversation_id,
                server_client=server_client,
            )
        elif tool_name in _SKILL_TOOLS:
            output = await asyncio.to_thread(
                _execute_skill_tool,
                tool_name,
                args,
                agent_spec=agent_spec,
                runner_workspace=runner_workspace,
                bundle_workdir=skill_bundle_dir,
                effective_harness=effective_harness,
                workflows_enabled=await server_workflows_enabled(server_client),
            )
        elif tool_name in _COMMENT_TOOLS:
            output = await _execute_comment_tool(
                tool_name,
                arguments,
                conversation_id=conversation_id,
                server_client=server_client,
            )
        elif tool_name in _AGENT_TOOLS:
            output = await _execute_agent_tool(
                tool_name,
                args,
                server_client=server_client,
                agent_spec=agent_spec,
                conversation_id=conversation_id,
                runner_workspace=runner_workspace,
            )
        elif tool_name in _INSTRUCTION_LAYER_TOOLS:
            output = await _execute_instruction_layer_tool(
                tool_name, arguments, server_client=server_client
            )
        elif tool_name in _SESSION_CHOICE_TOOLS:
            output = await _execute_session_choice_tool(
                tool_name,
                arguments,
                server_client=server_client,
                conversation_id=conversation_id,
            )
        elif tool_name in _KEEP_WARM_TOOLS:
            output = await _execute_keep_warm_tool(
                tool_name, arguments, server_client=server_client
            )
        elif tool_name in _MCP_SERVICE_TOOLS:
            output = await _execute_mcp_service_tool(
                tool_name,
                arguments,
                server_client=server_client,
                conversation_id=conversation_id,
                credential_turn=credential_turn,
                operation=invocation_id,
            )
        elif tool_name in _PROJECT_SETTINGS_TOOLS:
            output = await _execute_project_settings_tool(
                tool_name, arguments, server_client=server_client
            )
        elif tool_name in _APPROVAL_ANSWER_TOOLS:
            output = await _execute_approval_answer_tool(
                arguments, conversation_id=conversation_id, server_client=server_client
            )
        elif tool_name in _STANDING_APPROVAL_TOOLS:
            if tool_name == "sys_standing_pass":
                _logger.info("legacy name used: sys_standing_pass")
            output = await _execute_standing_approval_tool(
                arguments,
                conversation_id=conversation_id,
                server_client=server_client,
                read_only=tool_name == "sys_standing_approval_read",
            )
        elif tool_name in _POLICY_TOOLS:
            output = await _execute_policy_tool(
                tool_name,
                arguments,
                conversation_id=conversation_id,
                server_client=server_client,
            )
        elif tool_name in _SCHEDULED_TASK_TOOLS:
            output = await _execute_scheduled_task_tool(
                tool_name,
                arguments,
                server_client=server_client,
                conversation_id=conversation_id,
            )
        elif tool_name in _JOURNAL_TOOLS:
            output = await execute_journal_tool(
                tool_name,
                arguments,
                server_client=server_client,
                conversation_id=conversation_id,
                call_id=call_id,
                publish_event=publish_event,
            )
        elif tool_name in _SPACE_TOOLS:
            output = await execute_space_tool(
                tool_name,
                arguments,
                server_client=server_client,
                conversation_id=conversation_id,
                call_id=call_id,
                invocation_id=invocation_id,
            )
        elif tool_name in _USER_INBOX_TOOLS:
            output = await _execute_user_inbox_tool(
                tool_name,
                arguments,
                server_client=server_client,
                conversation_id=conversation_id,
            )
        elif tool_name in _TASK_BOARD_TOOLS:
            if tool_name == SysTaskTool.name():
                output = await execute_task_tool(
                    args, server_client=server_client, conversation_id=conversation_id
                )
            elif tool_name == SysDigestTool.name():
                output = await execute_digest_tool(
                    args, server_client=server_client, conversation_id=conversation_id
                )
            else:
                output = await execute_attention_tool(
                    args, server_client=server_client, conversation_id=conversation_id
                )
        elif tool_name in _MEMORY_TOOLS and _memory_tool_on(agent_spec, tool_name):
            output = await _execute_memory_tool(
                tool_name,
                arguments,
                server_client=server_client,
                conversation_id=conversation_id,
            )
        elif tool_name in _BROWSER_TOOLS:
            output = await _execute_browser_tool(
                tool_name,
                args,
                server_client=server_client,
                conversation_id=conversation_id,
            )
        elif tool_name in _PANEL_TOOLS:
            output = await _open_in_panel_via_rest(
                args,
                conversation_id,
                server_client,
            )
        elif tool_name in _BLIND_CREDENTIAL_TOOLS:
            output = await _request_secret_via_rest(
                args, conversation_id, server_client, invocation_id or call_id, credential_turn
            )
        elif tool_name in _ASK_USER_TOOLS:
            output = await _ask_user_async_via_rest(
                args,
                conversation_id,
                server_client,
                call_id=call_id,
            )
        elif tool_name in _DISCUSSION_TOOLS:
            output = await _execute_discussion_tool(
                tool_name,
                args,
                conversation_id=conversation_id,
                server_client=server_client,
                resource_registry=resource_registry,
                discussion_capability=discussion_capability,
            )
        elif _is_spec_local_python_tool(tool_name, agent_spec):
            output = await _execute_local_python_tool(
                tool_name,
                arguments,
                agent_spec=agent_spec,
                conversation_id=conversation_id,
                task_id=task_id,
                agent_id=agent_id,
                runner_workspace=runner_workspace,
                local_tool_workdir=(
                    runner_workspace
                    if local_tool_workdir is _UNSET_LOCAL_TOOL_WORKDIR
                    else cast(Path | None, local_tool_workdir)
                ),
                caller_user_id=caller_user_id,
            )
        elif _is_uc_function_tool(tool_name, agent_spec):
            output = await _execute_uc_function_tool(tool_name, args, agent_spec=agent_spec)
        else:
            output = await _execute_spec_callable_tool(tool_name, args, agent_spec=agent_spec)
    except Exception as exc:
        _logger.exception(
            "tool %s failed",
            tool_name,
            extra={"session_id": conversation_id},
        )
        output = f"Error: {type(exc).__name__}: {exc}"

    if conversation_id and tool_name == "sys_os_shell":
        from omnigent.runner.pr_observer import observe_tool_completion

        await asyncio.to_thread(
            observe_tool_completion,
            conversation_id,
            tool_name=tool_name,
            arguments=args,
            result=output,
            successful=not output.startswith("Error:"),
            source="runner_shell",
        )
    return output


# Per-session leading-edge throttle for changed-files invalidation
# signals. A file-mutating tool publishes at most one
# ``session.changed_files.invalidated`` per this window; the web's
# react-query invalidation coalesces bursts and the end-of-turn trailing
# refetch backstops the final state. Leading (not trailing) so there is
# no timer to manage on the dispatch path.
_CHANGED_FILES_SIGNAL_THROTTLE_S = 0.75
# Bound the throttle map so a long-lived runner with churny session ids
# can't grow it without limit. Clearing past the cap only risks one extra
# (harmless) signal for sessions whose timestamp is dropped.
_CHANGED_FILES_SIGNAL_MAX_TRACKED = 4096
_changed_files_last_signal: dict[str, float] = {}
# Tools that can mutate the workspace filesystem. ``sys_os_shell`` is
# included because git-mode change detection derives from `git status`
# and shell edits are otherwise untracked.
_CHANGED_FILES_TOOLS = frozenset(
    {SysOsWriteTool.name(), SysOsEditTool.name(), SysOsShellTool.name()}
)


def _maybe_signal_changed_files(
    conversation_id: str | None,
    publish_event: Callable[[str, _JsonObject], None] | None,
    *,
    now: float,
) -> None:
    """Publish a throttled ``session.changed_files.invalidated`` event.

    Tells the web to refetch the changed-files list (a coarse "something
    changed" signal — per-file events aren't available for git-mode
    workspaces). Leading-edge throttle keyed by session collapses a
    multi-file turn to roughly one refetch trigger.

    :param conversation_id: Session id, or ``None`` (no-op).
    :param publish_event: Per-session SSE emitter, or ``None`` (no-op).
    :param now: Monotonic timestamp, e.g. ``loop.time()``.
    """
    if conversation_id is None or publish_event is None:
        return
    last = _changed_files_last_signal.get(conversation_id, 0.0)
    if now - last < _CHANGED_FILES_SIGNAL_THROTTLE_S:
        return
    if len(_changed_files_last_signal) > _CHANGED_FILES_SIGNAL_MAX_TRACKED:
        _changed_files_last_signal.clear()
    _changed_files_last_signal[conversation_id] = now
    publish_event(
        conversation_id,
        {
            "type": "session.changed_files.invalidated",
            "session_id": conversation_id,
            "environment_id": "default",
        },
    )


async def dispatch_tool_locally(
    *,
    tool_name: str,
    call_id: str,
    arguments: str,
    response_id: str,
    harness_client: httpx.AsyncClient,
    server_client: httpx.AsyncClient | None = None,
    terminal_registry: TerminalRegistry | None = None,
    resource_registry: SessionResourceRegistry | None = None,
    agent_spec: AgentSpec | None = None,
    conversation_id: str | None = None,
    task_id: str | None = None,
    agent_id: str | None = None,
    agent_name: str | None = None,
    runner_workspace: Path | None = None,
    session_runtime_cwd: Callable[[str], Awaitable[Path | None]] | None = None,
    local_tool_workdir: Path | _UnsetLocalToolWorkdir | None = _UNSET_LOCAL_TOOL_WORKDIR,
    mcp_manager: RunnerMcpManager | None = None,
    session_inbox: asyncio.Queue[_JsonObject] | None = None,
    session_async_tasks: dict[str, tuple[asyncio.Task[str], asyncio.Event]] | None = None,
    publish_event: Callable[[str, _JsonObject], None] | None = None,
    filesystem_registry: FilesystemRegistry | None = None,
    effective_harness: str | None = None,
    skill_bundle_dir: Path | None = None,
    wake_on_async_result: AsyncResultWake | None = None,
    caller_user_id: str | None = None,
    permission_tiers: PermissionTierRuntime | None = None,
    invocation_id: str | None = None,
    discussion_capability: _JsonObject | None = None,
    credential_turn: tuple[str, int, str | None] | None = None,
    c2_execution_binding: Mapping[str, object] | None = None,
) -> str:
    """Execute a tool once and POST its result to the harness.

    :param runner_workspace: Optional CLI launch workspace used to
        resolve placeholder cwd values for runner-owned filesystem
        tools.
    :param session_runtime_cwd: Runner-owned per-session cwd lookup, forwarded
        unchanged so recovery can verify a newly created child's placement.
    :param mcp_manager: When set, dispatch via
        :meth:`RunnerMcpManager.call_tool`. Caller (proxy_stream)
        passes this only for MCP-owned tools.
    :param session_inbox: Per-session asyncio queue for async tool
        completions. ``sys_call_async`` pushes results here;
        ``sys_read_inbox`` drains it.
    :param session_async_tasks: Per-session dict of handle_id →
        ``(Task, cancel_event)`` tuple. Used by ``sys_cancel_async``
        to signal cancellation via the event.
    :param filesystem_registry: Optional registry for tracking agent
        file modifications. Forwarded to ``execute_tool`` so that
        ``sys_os_write`` and ``sys_os_edit`` calls record changed paths
        for the ``GET …/changes`` endpoint.
    :param resource_registry: Optional session-resource registry used to
        observe tool-launched terminals.
    :param effective_harness: Harness the session actually runs, forwarded to
        ``execute_tool`` for the granted-surface check.
    :param skill_bundle_dir: The session's bundle workdir, forwarded to
        ``execute_tool`` for the skill registry.
    :param wake_on_async_result: Forwarded to ``execute_tool`` so a
        ``sys_call_async`` result can wake the session after its turn ends.
    :param invocation_id: The event's output item ID (:func:`get_item_id`), forwarded
        to ``execute_tool``.
    :returns: The tool output string.
    """
    if not conversation_id:
        raise ValueError(
            "dispatch_tool_locally requires conversation_id to POST the "
            "harness session-keyed URL; got None/empty"
        )
    output = await execute_tool(
        tool_name=tool_name,
        arguments=arguments,
        server_client=server_client,
        terminal_registry=terminal_registry,
        resource_registry=resource_registry,
        agent_spec=agent_spec,
        conversation_id=conversation_id,
        task_id=task_id,
        agent_id=agent_id,
        agent_name=agent_name,
        runner_workspace=runner_workspace,
        session_runtime_cwd=session_runtime_cwd,
        local_tool_workdir=local_tool_workdir,
        mcp_manager=mcp_manager,
        session_inbox=session_inbox,
        session_async_tasks=session_async_tasks,
        harness_client=harness_client,
        filesystem_registry=filesystem_registry,
        publish_event=publish_event,
        effective_harness=effective_harness,
        skill_bundle_dir=skill_bundle_dir,
        wake_on_async_result=wake_on_async_result,
        call_id=call_id,
        invocation_id=invocation_id,
        caller_user_id=caller_user_id,
        permission_tiers=permission_tiers,
        discussion_capability=discussion_capability,
        credential_turn=credential_turn,
        c2_execution_binding=c2_execution_binding,
    )

    # A file-mutating tool just ran — nudge the web to refetch the
    # changed-files list (throttled, coalesced client-side).
    if tool_name in _CHANGED_FILES_TOOLS:
        _maybe_signal_changed_files(
            conversation_id,
            publish_event,
            now=asyncio.get_running_loop().time(),
        )

    # Retry only delivery: tools can have side effects. The harness ignores
    # duplicate call_ids, including when the first acknowledgement was lost.
    for attempt in range(2):
        try:
            resp = await harness_client.post(
                f"{_session_url(conversation_id)}/events",
                json={"type": "tool_result", "call_id": call_id, "output": output},
                timeout=30.0,
            )
            resp.raise_for_status()
            return output
        except Exception as exc:
            retryable = isinstance(exc, httpx.TransportError) or (
                isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code >= 500
            )
            retry = attempt == 0 and retryable
            _logger.warning(
                "Runner local dispatch tool_result event failed for %s "
                "(call_id=%s, response_id=%s, attempt=%s, retry=%s): %s",
                tool_name,
                call_id,
                response_id,
                attempt + 1,
                retry,
                exc,
                extra={"session_id": conversation_id},
            )
            if retry:
                continue
            raise

    raise AssertionError("tool result delivery attempts exhausted")


# ── OS env tools (OSEnvironment-backed) ──────────────────


def _clone_os_env_spec(spec: OSEnvSpec) -> OSEnvSpec:
    """Return a defensive copy of an OSEnvSpec-like object.

    Uses :func:`dataclasses.replace` so any field added to
    :class:`OSEnvSandboxSpec` or :class:`OSEnvSpec` in the future is
    carried over automatically. Mutable list fields are copied
    explicitly so the clone and the original don't alias the same
    list (which would let one caller's later mutation leak into the
    other's view — a real hazard when the same parent spec is reused
    across many runner-local sys_os_* dispatches).

    Symmetric with :func:`omnigent.inner.terminal._clone_sandbox_spec`;
    both fixes close the same class of bug where hand-enumerated
    field copies silently drop newly-added security-critical fields
    such as ``egress_rules`` and ``egress_allow_private_destinations``.
    """
    sandbox = getattr(spec, "sandbox", None)
    sandbox_copy = None
    if sandbox is not None:
        sandbox_copy = dataclasses.replace(
            sandbox,
            read_paths=list(sandbox.read_paths) if sandbox.read_paths is not None else None,
            write_paths=list(sandbox.write_paths) if sandbox.write_paths is not None else None,
            write_files=list(sandbox.write_files) if sandbox.write_files is not None else None,
            cwd_allow_hidden=(
                list(sandbox.cwd_allow_hidden) if sandbox.cwd_allow_hidden is not None else None
            ),
            env_passthrough=(
                list(sandbox.env_passthrough) if sandbox.env_passthrough is not None else None
            ),
            egress_rules=list(sandbox.egress_rules) if sandbox.egress_rules is not None else None,
            git_ssh=list(sandbox.git_ssh) if sandbox.git_ssh is not None else None,
        )
    return dataclasses.replace(spec, sandbox=sandbox_copy)


def _runner_default_os_env_cwd(conversation_id: str | None) -> str:
    """Return the cwd for a default runner-owned primary OSEnv."""
    safe_conv = "default"
    if conversation_id:
        safe_conv = "".join(
            ch if ch.isalnum() or ch in {"-", "_"} else "_" for ch in conversation_id
        )
    root = Path(
        os.environ.get(
            "OMNIGENT_RUNNER_OS_ENV_ROOT",
            str(Path(tempfile.gettempdir()) / "omnigent-runner-os-envs"),
        )
    )
    cwd = root / safe_conv / "workspace"
    cwd.mkdir(parents=True, exist_ok=True)
    return str(cwd)


def _effective_runner_os_env_spec(
    agent_spec: AgentSpec | None,
    conversation_id: str | None,
    runner_workspace: Path | None = None,
) -> OSEnvSpec:
    """
    Build the OSEnvSpec used by runner-local sys_os_* dispatch.

    Precedence (per
    designs/SESSION_WORKSPACE_SELECTION.md "How this maps onto runtime"):

    - When ``runner_workspace`` is set, it ALWAYS wins — whether
      the spec's cwd is relative, absolute, or unset. The runner
      workspace is the authoritative starting cwd for both
      CLI-launched sessions (CLI captures ``os.getcwd()`` and
      passes it via ``OMNIGENT_RUNNER_WORKSPACE``) and
      host-launched sessions (host applies the validated picked
      directory). The agent's spec ``cwd`` is treated as a
      boundary at session-create time, not a runtime override.
    - When ``runner_workspace`` is unset (pure local runs without
      the env var), the spec's cwd applies, with placeholder
      values (``.``, ``./``, ``""``, ``None``) substituted by
      a per-conversation tmpdir as before.

    :param agent_spec: Agent spec resolved for the current turn, or
        ``None`` when dispatch only has request-body hints.
    :param conversation_id: Conversation id used to derive the
        per-conversation fallback workspace, e.g. ``"conv_123"``.
    :param runner_workspace: Authoritative runtime cwd for the
        runner, sourced from ``OMNIGENT_RUNNER_WORKSPACE``.
        Overrides the spec's cwd when set.
    :returns: An ``OSEnvSpec`` with a concrete cwd.
    """
    from omnigent.inner.datamodel import OSEnvSpec

    configured = getattr(agent_spec, "os_env", None) if agent_spec is not None else None
    if configured is not None:
        spec = _clone_os_env_spec(configured)
        if runner_workspace is not None:
            # Runner workspace is authoritative — overrides whatever
            # the spec declared (relative or absolute).
            spec.cwd = str(runner_workspace)
        elif spec.cwd in _PLACEHOLDER_CWDS:
            # No runner workspace; spec is relative — fall back to
            # the per-conversation tmpdir so multiple sessions
            # don't collide on a shared default cwd.
            spec.cwd = _runner_default_os_env_cwd(conversation_id)
        return spec
    cwd = (
        str(runner_workspace)
        if runner_workspace is not None
        else _runner_default_os_env_cwd(conversation_id)
    )
    return OSEnvSpec(type="caller_process", cwd=cwd)


async def _read_os_env_text(os_env: OSEnvironment, path: str) -> str | None:
    """Return *path*'s complete UTF-8 text within the read cap, keeping its line endings.

    A one-byte probe skips binary files before their content is read.

    :param os_env: The :class:`~omnigent.inner.os_env.OSEnvironment` used for
        the current tool dispatch — reused to avoid opening a second connection.
    :param path: Path argument forwarded from the tool call, e.g. ``"src/foo.py"``.
    :returns: The text, or ``None`` when the file is missing, binary, too large
        to read whole, or unreadable.
    """
    from omnigent.runner.environment_filesystem import _MAX_READ_BYTES

    try:
        probe = await os_env.read(path=path, offset=1, limit=None, max_bytes=1)
        if not isinstance(probe, dict) or probe.get("encoding") != "utf-8":
            return None
        existing = await os_env.read(path=path, offset=1, limit=None, max_bytes=_MAX_READ_BYTES)
    except Exception:  # noqa: BLE001
        return None  # file does not exist yet or unreadable
    if (
        isinstance(existing, dict)
        and existing.get("encoding") == "utf-8"
        and not existing.get("truncated")
    ):
        return cast("str", existing["content"])
    return None


async def _seed_os_env_snapshot(
    os_env: OSEnvironment,
    path: str,
    filesystem_registry: FilesystemRegistry,
    conversation_id: str,
) -> None:
    """Seed the diff snapshot with *path*'s current content before a write or edit.

    Reads the file via *os_env* and passes the content to
    :meth:`~omnigent.runtime.filesystem_registry.FilesystemRegistry.seed_snapshot`
    so the before/after diff endpoint can show the original content.
    A file without complete text (see :func:`_read_os_env_text`) seeds no
    snapshot and an unknown original, since a partial or binary original
    cannot tell when a write restores it.

    :param os_env: The :class:`~omnigent.inner.os_env.OSEnvironment` used for
        the current tool dispatch — reused to avoid opening a second connection.
    :param path: Path argument forwarded from the tool call, e.g. ``"src/foo.py"``.
    :param filesystem_registry: Registry that stores the snapshot.
    :param conversation_id: Session scope for the snapshot, e.g. ``"conv_abc123"``.
    """
    original = await _read_os_env_text(os_env, path)
    filesystem_registry.seed_snapshot(path, original, session_id=conversation_id)


async def _execute_os_env_tool(
    tool_name: str,
    args: _JsonObject,
    *,
    agent_spec: AgentSpec | None = None,
    conversation_id: str | None = None,
    runner_workspace: Path | None = None,
    filesystem_registry: FilesystemRegistry | None = None,
    resource_registry: SessionResourceRegistry | None = None,
    bundle_dir: Path | None = None,
    effective_harness: str | None = None,
    permission_tier: PermissionTier | None = None,
    c2_execution_binding: Mapping[str, object] | None = None,
    session_workspace: Path | UnknownSessionWorkspace | None = None,
) -> str:
    """
    Execute sys_os_* through a runner-local OSEnvironment.

    :param tool_name: Built-in OS tool name, e.g. ``"sys_os_read"``.
    :param args: Parsed tool-call arguments.
    :param agent_spec: Agent spec resolved for the current turn, or
        ``None`` when unavailable.
    :param conversation_id: Conversation id used for the fallback
        workspace, e.g. ``"conv_123"``.
    :param runner_workspace: Optional CLI launch workspace used for
        placeholder cwd values in remote app sessions.
    :param bundle_dir: Extracted bundle workdir from resolved spec provenance.
    :param effective_harness: Session harness override, ahead of the spec default.
    :param filesystem_registry: Optional registry for tracking agent
        file modifications. When provided, ``sys_os_write`` and
        ``sys_os_edit`` calls record changed paths so the
        ``GET …/changes`` endpoint can surface them. ``sys_os_shell``
        is not tracked — shell side-effects cannot be attributed to a
        session.
    :param resource_registry: Owner of the session's reusable environment.
        Supported Linux shells own separate request lifetimes; other shells
        use disposable helpers. Scratch calls retain their private workspace
        until shell retirement. Without a registry each call owns its helper.
    :returns: Serialized tool result string.
    """
    from omnigent.inner.os_env import (
        _DEFAULT_READ_LIMIT,
        create_os_environment,
        validate_shell_arguments,
    )

    os_env = None
    owns_environment = True
    tool_lease: ToolEnvironmentLease | None = None
    isolated_shell = False
    completed = False
    try:
        if agent_spec is None and canonicalize_harness(effective_harness) == "claude-sdk":
            raise ValueError(
                "Claude SDK callbacks require an agent spec to resolve "
                "sandbox and credential policy"
            )
        effective_spec = _effective_runner_os_env_spec(
            agent_spec, conversation_id, runner_workspace
        )
        if tool_name == SysOsShellTool.name() and effective_spec.type == "caller_process":
            invalid = validate_shell_arguments(
                args.get("command", ""), cast("int | None", args.get("timeout"))
            )
            if invalid is not None:
                return json_dumps_transport_safe(invalid)
        model_access = None
        if (
            agent_spec is not None
            and _effective_harness_name(agent_spec, effective_harness) == "claude-sdk"
            and (effective_spec.sandbox is None or effective_spec.sandbox.type != "none")
        ):
            from omnigent.runtime.workflow import claude_terminal_model_access

            model_access = await asyncio.to_thread(
                claude_terminal_model_access,
                agent_spec,
                bundle_dir=bundle_dir,
                effective_harness=effective_harness,
                cwd=effective_spec.cwd or os.getcwd(),
            )
            if model_access is None:
                raise ValueError(
                    "Claude SDK callbacks require a model credential isolation policy"
                )
        needs_shared_environment = effective_spec.sandbox is not None and any(
            p.copy_on_write for p in effective_spec.sandbox.write_path_specs
        )
        if needs_shared_environment:
            if resource_registry is None or conversation_id is None:
                raise ValueError("copy_on_write tools require a session resource registry")
            from omnigent.entities import DEFAULT_ENVIRONMENT_ID

            os_env = resource_registry.resolve_environment(
                conversation_id, DEFAULT_ENVIRONMENT_ID, agent_spec
            )
            owns_environment = False
        else:
            if (
                resource_registry is not None
                and conversation_id is not None
                and not effective_spec.fork
                and (
                    effective_spec.sandbox is None
                    or effective_spec.sandbox.credential_proxy is None
                )
            ):
                # Scratch calls share their private workspace until retirement.
                # Other shells stay disposable, leaving cached file helpers intact.
                if tool_name == SysOsShellTool.name() and not effective_spec.start_in_scratch:
                    if permission_tier is not None:
                        tool_lease = await resource_registry.lease_tool_environment(
                            conversation_id,
                            effective_spec,
                            permission_tier=permission_tier,
                            for_shell=True,
                        )
                    else:
                        tool_lease = await resource_registry.lease_tool_environment(
                            conversation_id, effective_spec, for_shell=True
                        )
                    isolated_shell = tool_lease is not None
                elif permission_tier is not None:
                    tool_lease = await resource_registry.lease_tool_environment(
                        conversation_id,
                        effective_spec,
                        permission_tier=permission_tier,
                    )
                else:
                    tool_lease = await resource_registry.lease_tool_environment(
                        conversation_id, effective_spec
                    )
            if tool_lease is not None:
                os_env = tool_lease.environment
                owns_environment = False
            else:
                additional_read_roots = (
                    [resource_registry.codex_skills_dir(conversation_id)]
                    if resource_registry is not None and conversation_id is not None
                    else []
                )
                disposable_shell = tool_name == SysOsShellTool.name()
                if permission_tier is not None:
                    construction = asyncio.create_task(
                        asyncio.to_thread(
                            create_os_environment,
                            effective_spec,
                            additional_read_roots=additional_read_roots,
                            model_access=model_access,
                            disposable_shell=disposable_shell,
                            permission_tier=permission_tier,
                        )
                    )
                else:
                    construction = asyncio.create_task(
                        asyncio.to_thread(
                            create_os_environment,
                            effective_spec,
                            additional_read_roots=additional_read_roots,
                            model_access=model_access,
                            disposable_shell=disposable_shell,
                        )
                    )
                try:
                    os_env = await asyncio.shield(construction)
                except BaseException:
                    # A cancelled callback still owns a helper created by its worker.
                    with contextlib.suppress(BaseException):
                        await await_cleanup_task(construction)
                    if (
                        construction.done()
                        and not construction.cancelled()
                        and construction.exception() is None
                    ):
                        late_environment = construction.result()
                        if late_environment is not None:
                            try:
                                await run_sync_cleanup(
                                    late_environment.close,
                                    component="runner_os_env_tool",
                                    session_id=conversation_id,
                                )
                            except asyncio.CancelledError:
                                pass
                            except Exception as cleanup_error:  # noqa: BLE001
                                _logger.warning(
                                    "Late runner OSEnvironment cleanup failed",
                                    extra={"error_type": type(cleanup_error).__name__},
                                )
                    raise
        if os_env is None:
            return "Error: unable to create OSEnvironment"
        if model_access is not None and not owns_environment:
            await asyncio.to_thread(os_env.isolate_model_credentials, model_access)

        if tool_name == SysOsReadTool.name():
            result = await os_env.read(
                path=cast("str", args.get("path", "")),
                offset=cast("int", args.get("offset", 1)),
                # Unspecified limit → agent-tool default (2 000 lines).
                # None is now "unlimited" in _read_impl, so we must be explicit.
                # Use is-None check (not `or`) so that invalid values like 0 are
                # forwarded to os_env.read for validation rather than silently
                # replaced with the default.
                limit=cast(
                    "int | None",
                    lv if (lv := args.get("limit")) is not None else _DEFAULT_READ_LIMIT,
                ),
            )
        elif tool_name == SysOsWriteTool.name():
            _path = cast("str", args.get("path", ""))
            if filesystem_registry is not None and conversation_id is not None:
                await _seed_os_env_snapshot(os_env, _path, filesystem_registry, conversation_id)
            result = await os_env.write(
                path=_path,
                content=cast("str", args.get("content", "")),
            )
            if filesystem_registry is not None and conversation_id is not None:
                # _write_impl returns {"created": True} when the file did not
                # previously exist, {"created": False} for an overwrite.
                was_created = isinstance(result, dict) and result.get("created") is True
                status = "created" if was_created else "modified"
                await filesystem_registry.record_tracked_change(
                    _path, status, conversation_id, lambda: _read_os_env_text(os_env, _path)
                )
        elif tool_name == SysOsEditTool.name():
            _path = cast("str", args.get("path", ""))
            if filesystem_registry is not None and conversation_id is not None:
                await _seed_os_env_snapshot(os_env, _path, filesystem_registry, conversation_id)
            result = await os_env.edit(
                path=_path,
                old_text=cast("str | None", args.get("oldText") or args.get("old_string")),
                new_text=cast("str | None", args.get("newText") or args.get("new_string")),
                edits=cast("list[dict[str, str]] | None", args.get("edits")),
            )
            if filesystem_registry is not None and conversation_id is not None:
                await filesystem_registry.record_tracked_change(
                    _path, "modified", conversation_id, lambda: _read_os_env_text(os_env, _path)
                )
        elif tool_name == SysOsShellTool.name():
            shell_command_str = cast("str", args.get("command", ""))
            workspace_root = (
                session_workspace if isinstance(session_workspace, Path) else runner_workspace
            )
            if c2_execution_binding is not None and conversation_id is not None:
                from omnigent.runtime.c2_recoverability import (
                    C2ExecutionBinding,
                    session_disposable_registry,
                    verify_c2_execution_binding,
                )

                expected_c2 = C2ExecutionBinding.from_dict(dict(c2_execution_binding))
                if expected_c2 is None:
                    return json_dumps_transport_safe(
                        {"error": "c2_execution_binding_stale", "reason": "binding_mismatch"}
                    )
                workspace_path = str(workspace_root or os_env.cwd)
                _report, matched, mismatch_reason = await asyncio.to_thread(
                    verify_c2_execution_binding,
                    expected_binding=expected_c2,
                    workspace_root=workspace_path,
                    cwd=str(os_env.cwd),
                    command=shell_command_str,
                    disposable_roots=session_disposable_registry.verified_roots(
                        conversation_id, workspace_path
                    ),
                )
                if not matched:
                    return json_dumps_transport_safe(
                        {
                            "error": "c2_execution_binding_stale",
                            "reason": mismatch_reason or "binding_mismatch",
                        }
                    )
            shell_env = {"PI_SESSION_ID": conversation_id} if effective_harness == "pi" else None
            if isolated_shell:
                assert tool_lease is not None and tool_lease.shell_launcher is not None
                result = await os_env.isolated_shell(
                    command=shell_command_str,
                    timeout=cast("int | None", args.get("timeout")),
                    launcher=tool_lease.shell_launcher,
                    env_overrides=shell_env,
                )
            else:
                result = await os_env.shell(
                    command=shell_command_str,
                    timeout=cast("int | None", args.get("timeout")),
                    env_overrides=shell_env,
                )
            if (
                conversation_id is not None
                and isinstance(result, dict)
                and type(result.get("exit_code")) is int
                and result["exit_code"] == 0
                and isinstance(result.get("stdout"), str)
            ):
                from omnigent.runtime.c2_recoverability import (
                    observe_shell_created_disposable_dirs,
                )

                await asyncio.to_thread(
                    observe_shell_created_disposable_dirs,
                    conversation_id,
                    str(workspace_root or os_env.cwd),
                    str(os_env.cwd),
                    shell_command_str,
                    result["stdout"],
                    0,
                )
        else:
            return f"Error: {tool_name} not implemented"
        # Isolated requests publish an exit status only after their owned lifetimes retire.
        command_exited = (
            isolated_shell
            and isinstance(result, dict)
            and type(result.get("exit_code")) is int
            and result.get("exit_code") != 0
        )
        completed = (tool_name != SysOsShellTool.name() or isolated_shell) and not (
            isinstance(result, dict)
            and (("error" in result and not command_exited) or result.get("timed_out"))
        )
    except Exception as exc:
        _logger.exception(
            "runner OSEnvironment dispatch failed for %s",
            tool_name,
            extra={"session_id": conversation_id},
        )
        return json_dumps_transport_safe({"error": str(exc)})
    finally:
        if tool_lease is not None:
            await tool_lease.release(reusable=completed)
        elif os_env is not None and owns_environment:
            await run_sync_cleanup(
                os_env.close,
                component="runner_os_env_tool",
                session_id=conversation_id,
            )

    return json_dumps_transport_safe(result)


# ── REST-backed tools (Phase 1) ──────────────────────────


async def _execute_rest_tool(
    tool_name: str,
    args: _JsonObject,
    server_client: httpx.AsyncClient | None,
    agent_id: str | None = None,
    conversation_id: str | None = None,
) -> str:
    """Execute a REST-backed tool by calling server APIs.

    Uses the ``/v1/sessions`` API: creates a child session,
    posts a message event to kick off the turn, and returns the
    session_id as the handle. Cancellation sends an interrupt
    event to the child session.

    :param tool_name: The tool to execute, e.g.
        ``"sys_call_async"``.
    :param args: Tool arguments from the LLM.
    :param server_client: httpx client pointed at the Omnigent server.
    :param agent_id: Durable agent id, e.g. ``"ag_abc123"``.
        Required from the session context.
    :param conversation_id: Parent conversation id, e.g.
        ``"conv_abc123"``. Used to look up the runner binding
        on the parent session so the child session can be bound
        to the same runner.
    :returns: JSON result string for the LLM.
    """
    if server_client is None:
        return f"Error: {tool_name} requires server access"

    if tool_name == SysCallAsyncTool.name():
        # agent_id must be provided by the session context.
        resolved_agent_id = agent_id
        if resolved_agent_id is None:
            return "Error: sys_call_async requires agent_id from the session context"

        input_items = args.get("input") or [{"role": "user", "content": args.get("prompt", "")}]
        raw_explicit_effort = args.get("reasoning_effort")
        explicit_async_effort: str | None = None
        if "reasoning_effort" in args and raw_explicit_effort is not None:
            if not isinstance(raw_explicit_effort, str) or not raw_explicit_effort.strip():
                return "Error: sys_call_async 'reasoning_effort' must be a non-empty string"
            explicit_async_effort = raw_explicit_effort.strip()
        try:
            # Inherit runner binding and effort from the parent session when available.
            parent_runner: str | None = None
            parent_effort: str | None = None
            parent_agent_id: str | None = None
            parent_harness_override: str | None = None
            if conversation_id is not None:
                try:
                    parent_resp = await _get_session_metadata(
                        server_client, conversation_id, timeout=10.0
                    )
                    if parent_resp.status_code == 200:
                        parent_meta = parent_resp.json()
                        raw_runner = parent_meta.get("runner_id")
                        if isinstance(raw_runner, str) and raw_runner:
                            parent_runner = raw_runner
                        raw_effort = parent_meta.get("reasoning_effort")
                        if isinstance(raw_effort, str) and raw_effort.strip():
                            parent_effort = raw_effort.strip()
                        raw_agent = parent_meta.get("agent_id")
                        if isinstance(raw_agent, str) and raw_agent.strip():
                            parent_agent_id = raw_agent.strip()
                        raw_override = parent_meta.get("harness_override")
                        if isinstance(raw_override, str) and raw_override.strip():
                            parent_harness_override = raw_override.strip()
                except (httpx.HTTPError, ValueError):
                    _logger.debug(
                        "sys_call_async: failed to read parent metadata for %s",
                        conversation_id,
                        exc_info=True,
                    )

            create_body: _JsonObject = {"agent_id": resolved_agent_id}
            effective_async_effort: str | None = explicit_async_effort
            if effective_async_effort is None and parent_effort is not None:
                child_harness: str | None = None
                try:
                    agent_resp = await server_client.get(
                        f"/v1/agents/{resolved_agent_id}",
                        timeout=10.0,
                    )
                    if agent_resp.status_code == 200:
                        agent_data = agent_resp.json()
                        if isinstance(agent_data, dict):
                            raw_harness = agent_data.get("harness")
                            if isinstance(raw_harness, str) and raw_harness.strip():
                                child_harness = raw_harness.strip()
                except (httpx.HTTPError, ValueError):
                    _logger.debug(
                        "sys_call_async: failed to read child agent %s metadata",
                        resolved_agent_id,
                        exc_info=True,
                    )
                if child_harness is not None:
                    from omnigent.util.reasoning_effort import (
                        CODEX_PERSISTENT_EFFORT,
                        efforts_for_harness,
                    )

                    supported = efforts_for_harness(child_harness)
                    if supported is not None:
                        canonical_child = canonicalize_harness(child_harness) or child_harness
                        if parent_effort in supported or (
                            parent_effort == CODEX_PERSISTENT_EFFORT
                            and canonical_child == "codex-native"
                        ):
                            effective_async_effort = parent_effort
                    elif (
                        parent_agent_id in (None, resolved_agent_id)
                        and parent_harness_override is None
                    ):
                        effective_async_effort = parent_effort
                elif (
                    parent_agent_id in (None, resolved_agent_id)
                    and parent_harness_override is None
                ):
                    effective_async_effort = parent_effort

            if effective_async_effort is not None:
                create_body["reasoning_effort"] = effective_async_effort

            # Create a child session bound to the same agent.
            create_resp = await server_client.post(
                "/v1/sessions",
                json=create_body,
                headers=dict(_AGENT_CREATE_HEADERS),
                timeout=30.0,
            )
            if create_resp.status_code not in (200, 201):
                detail = _omnigent_error_message(create_resp) or create_resp.text[:200]
                return (
                    f"Error: sys_call_async session create returned "
                    f"{create_resp.status_code}: {detail}"
                )
            session_id = create_resp.json()["id"]

            if parent_runner:
                try:
                    await server_client.patch(
                        f"{_session_url(session_id)}",
                        json={"runner_id": parent_runner},
                        timeout=10.0,
                    )
                except (httpx.HTTPError, ValueError):
                    _logger.debug(
                        "sys_call_async: failed to bind runner for child session %s",
                        session_id,
                        exc_info=True,
                    )

            # Post the message event to start the turn.
            content = input_items
            if isinstance(content, str):
                content = [{"type": "input_text", "text": content}]
            event_body: _JsonObject = {
                "type": "message",
                "data": {
                    "role": "user",
                    "content": content,
                },
            }
            event_resp = await server_client.post(
                f"{_session_url(session_id)}/events",
                json=event_body,
                timeout=30.0,
            )
            if event_resp.status_code >= 400:
                return (
                    f"Error: sys_call_async event post returned "
                    f"{event_resp.status_code}: {event_resp.text[:200]}"
                )
            return json.dumps(
                {
                    "handle_id": session_id,
                    # Compatibility alias for older clients; remove in 0.8.0.
                    "task_id": session_id,
                    "status": "running",
                }
            )
        except Exception as exc:  # noqa: BLE001
            return f"Error: sys_call_async failed: {exc}"

    if tool_name == SysCancelAsyncTool.name():
        # ``task_id`` fallback supports older clients; remove in 0.8.0.
        handle_id = args.get("handle_id") or args.get("task_id", "")
        try:
            resp = await server_client.post(
                f"{_session_url(handle_id)}/events",
                json={"type": "interrupt", "data": {}},
                timeout=30.0,
            )
            if resp.status_code in (200, 201, 202):
                return f"Cancelled async handle {handle_id}"
            return f"Error: sys_cancel_async returned {resp.status_code}"
        except Exception as exc:  # noqa: BLE001
            return f"Error: sys_cancel_async failed: {exc}"

    return f"Error: {tool_name} not implemented in REST dispatch"


# ── File tools (Phase 1) ──────────────────────────────────


def _session_upload_roots(
    agent_spec: AgentSpec | None,
    conversation_id: str,
    *,
    runner_workspace: Path | None,
    session_workspace: Path | UnknownSessionWorkspace | None,
    resource_registry: SessionResourceRegistry | None,
) -> list[Path]:
    """
    Return the directories ``sys_files_upload`` may read from, searched in order.

    The session's own workspace wins: its native terminal and tools run there.
    Otherwise use the session's default environment root, the one its filesystem
    routes serve; a runner that isolates sessions gives each session its own
    subdirectory there, never the shared runner workspace. When neither the
    session nor the runner has a workspace, the agent's tools use a separate
    per-session directory, so it is searched first.

    :param agent_spec: The session's agent spec, or ``None`` when unresolved.
    :param conversation_id: The session id, e.g. ``"conv_abc123"``.
    :param runner_workspace: The runtime cwd: the session's workspace, else the
        runner's, e.g. ``Path("/repo")``; ``None`` when neither has one.
    :param session_workspace: The session's server-stored workspace, e.g.
        ``Path("/repo")``; ``None`` when it has none, or
        :data:`UNKNOWN_SESSION_WORKSPACE` when it could not be read, which no
        fallback root may stand in for.
    :param resource_registry: The runner's session resource registry.
    :returns: The upload roots; empty when no boundary can be established.
    """
    if isinstance(session_workspace, UnknownSessionWorkspace):
        return []
    if session_workspace is not None:
        return [session_workspace]
    roots: list[Path] = []
    if runner_workspace is None:
        tools_cwd = _effective_runner_os_env_spec(agent_spec, conversation_id).cwd
        assert tools_cwd is not None
        roots.append(Path(tools_cwd))
    if resource_registry is not None:
        # Without an os_env the registry reports no filesystem; use its spec-less default.
        spec = agent_spec if getattr(agent_spec, "os_env", None) is not None else None
        default_root = resource_registry.compute_default_env_root(conversation_id, spec)
        if default_root is not None and Path(default_root) not in roots:
            roots.append(Path(default_root))
    return roots


def _resolve_upload_path(path: str, roots: list[Path]) -> tuple[Path, Path]:
    """
    Resolve *path* within the first upload root that holds it as a file.

    :param path: The agent-supplied path, e.g. ``"out/report.md"``.
    :param roots: Upload roots from :func:`_session_upload_roots`, non-empty.
    :returns: The file and its upload root; when no root holds it, the first
        in-bounds candidate, so reading it reports the missing file.
    :raises ValueError: If *path* escapes every root.
    """
    candidates: list[tuple[Path, Path]] = []
    first_escape: ValueError | None = None
    for root in roots:
        try:
            candidates.append((safe_resolve(path, root), root))
        except ValueError as exc:
            first_escape = first_escape or exc
    for candidate, root in candidates:
        if candidate.is_file():
            return candidate, root
    if candidates:
        return candidates[0]
    assert first_escape is not None
    raise first_escape


async def _execute_file_tool(
    tool_name: str,
    args: _JsonObject,
    server_client: httpx.AsyncClient | None,
    *,
    conversation_id: str | None,
    agent_spec: AgentSpec | None = None,
    runner_workspace: Path | None = None,
    session_workspace: Path | UnknownSessionWorkspace | None = None,
    resource_registry: SessionResourceRegistry | None = None,
) -> str:
    """
    Execute a file tool by calling session-scoped server file APIs.

    :param tool_name: File tool name, e.g. ``"sys_files_upload"``.
    :param args: Parsed tool arguments.
    :param server_client: HTTP client for the Omnigent server.
    :param conversation_id: Owning session/conversation id,
        e.g. ``"conv_abc123"``.
    :param agent_spec: Agent spec resolved for the current turn.
    :param runner_workspace: The runtime cwd, e.g. ``Path("/repo")``, or ``None``.
    :param session_workspace: The session's server-stored workspace, e.g.
        ``Path("/repo")``, ``None`` or :data:`UNKNOWN_SESSION_WORKSPACE`. See
        :func:`_session_upload_roots`.
    :param resource_registry: The runner's session resource registry, which
        knows the session's default environment root.
    :returns: Tool result string.
    """
    if server_client is None:
        return f"Error: {tool_name} requires server access"
    if conversation_id is None:
        return f"Error: {tool_name} requires a session id"
    files_path = f"{_session_url(conversation_id)}/resources/files"

    if tool_name == UploadFileTool.name():
        path = args.get("path")
        if not isinstance(path, str) or not path:
            return "Error: sys_files_upload failed: empty path"
        # The read runs in the un-sandboxed runner, so the path must stay inside this
        # session's workspace, or an agent could upload host or sibling-session files.
        roots = _session_upload_roots(
            agent_spec,
            conversation_id,
            runner_workspace=runner_workspace,
            session_workspace=session_workspace,
            resource_registry=resource_registry,
        )
        if not roots:
            return "Error: sys_files_upload failed: the session workspace is unknown"
        try:
            resolved, workspace = _resolve_upload_path(path, roots)
        except ValueError as exc:
            return f"Error: sys_files_upload failed: {exc}"
        filename = resolved.name
        try:
            with safe_open(resolved, workspace) as f:
                content = f.read()
            resp = await server_client.post(
                files_path,
                files={"file": (filename, content)},
                timeout=60.0,
            )
            if resp.status_code in (200, 201):
                data = resp.json()
                return json.dumps({"file_id": data.get("id"), "filename": filename})
            return f"Error: upload returned {resp.status_code}"
        except Exception as exc:  # noqa: BLE001
            return f"Error: sys_files_upload failed: {exc}"

    if tool_name == DownloadFileTool.name():
        file_id = args.get("file_id", "")
        try:
            resp = await server_client.get(
                f"{files_path}/{_route_identifier(file_id, 'File')}/content",
                timeout=30.0,
            )
            if resp.status_code == 200:
                return resp.text
            return f"Error: download returned {resp.status_code}"
        except Exception as exc:  # noqa: BLE001
            return f"Error: {DownloadFileTool.name()} failed: {exc}"

    if tool_name == ListFilesTool.name():
        try:
            resp = await server_client.get(files_path, timeout=30.0)
            if resp.status_code == 200:
                return json.dumps(resp.json())
            return f"Error: {tool_name} returned {resp.status_code}"
        except Exception as exc:  # noqa: BLE001
            return f"Error: {tool_name} failed: {exc}"

    return f"Error: {tool_name} not implemented in file dispatch"


# ── Terminal tools (Phase 2) ──────────────────────────────


async def _execute_terminal_tool(
    tool_name: str,
    args: _JsonObject,
    *,
    terminal_registry: TerminalRegistry | None,
    resource_registry: SessionResourceRegistry | None = None,
    agent_spec: AgentSpec | None,
    conversation_id: str | None,
    task_id: str | None,
    agent_id: str | None,
    runner_workspace: Path | None = None,
    session_inbox: asyncio.Queue[_JsonObject] | None = None,
    publish_event: Callable[[str, _JsonObject], None] | None = None,
    server_client: httpx.AsyncClient | None = None,
) -> str:
    """Execute a terminal tool using the runner's TerminalRegistry.

    :param runner_workspace: Optional CLI launch workspace passed
        into ``ToolContext.workspace`` for terminal cwd resolution.
    :param session_inbox: Per-session queue drained by
        ``sys_read_inbox``. Accepted at the dispatcher boundary but
        no longer threaded into the launch tool — kept for callers
        that still pass it.
    :param publish_event: Per-session SSE emitter (the runner's
        ``_publish_event``). When set, a fresh ``sys_terminal_launch``
        emits ``session.resource.created`` and a successful
        ``sys_terminal_close`` emits ``session.resource.deleted`` so
        the web rail updates mid-turn instead of waiting for the
        response-end terminals-cache invalidation. ``None`` for
        in-process callers / tests that don't relay.
    :param resource_registry: Optional session-resource registry used to
        observe fresh launches as auxiliary terminal resources.
    """
    import asyncio

    if terminal_registry is None:
        return "Error: terminal_registry not available in runner"
    if agent_spec is None:
        return "Error: agent_spec not available for terminal dispatch"
    if conversation_id is None:
        return "Error: conversation_id required for terminal tools"

    if args.get("host_id") is not None:
        from urllib.parse import quote

        host_id, terminal_id = args.get("host_id"), args.get("session")
        operation = tool_name.removeprefix("sys_terminal_")
        if (
            server_client is None
            or not isinstance(host_id, str)
            or not isinstance(terminal_id, str)
            or not host_id
            or not terminal_id
            or operation not in ("read", "send", "close", "request_access")
        ):
            return json.dumps({"error": "Linked terminal operation is unavailable"})
        path = (
            f"/v1/sessions/{quote(conversation_id, safe='')}/host-terminals/"
            f"{quote(host_id, safe='')}/{quote(terminal_id, safe='')}/agent/{operation}"
        )
        try:
            response = await server_client.post(path, json=dict(args), timeout=15)
            if response.status_code >= 400:
                error = response.json().get("error", {})
                return json.dumps(
                    {
                        "error": error.get("message", "Linked terminal operation refused"),
                        "status": response.status_code,
                    }
                )
            return json.dumps(response.json())
        except httpx.HTTPError:
            return json.dumps({"error": "Linked terminal host unavailable"})

    from omnigent.tools.base import ToolContext

    ctx = ToolContext(
        task_id=task_id or "unknown",
        agent_id=agent_id or "unknown",
        workspace=runner_workspace,
        conversation_id=conversation_id,
    )

    del session_inbox
    if tool_name == SysTerminalLaunchTool.name():
        tool_instance: Tool = SysTerminalLaunchTool(
            spec=agent_spec,
            registry=terminal_registry,
        )
    elif tool_name == SysTerminalSendTool.name():
        tool_instance = SysTerminalSendTool(registry=terminal_registry)
    elif tool_name == SysTerminalReadTool.name():
        tool_instance = SysTerminalReadTool(registry=terminal_registry)
    elif tool_name == SysTerminalListTool.name():
        tool_instance = SysTerminalListTool(registry=terminal_registry)
    elif tool_name == SysTerminalCloseTool.name():
        tool_instance = SysTerminalCloseTool(registry=terminal_registry)
    elif tool_name == SysTerminalRequestAccessTool.name():
        tool_instance = SysTerminalRequestAccessTool(registry=terminal_registry)
    else:
        return f"Error: unknown terminal tool {tool_name}"

    arguments_str = json.dumps(args)

    # Terminal tools use blocking tmux APIs; bridge via to_thread.
    try:
        output = await asyncio.to_thread(tool_instance.invoke, arguments_str, ctx)
    except Exception as exc:  # noqa: BLE001
        return f"Error: {tool_name} failed: {type(exc).__name__}: {exc}"

    # Surface the resource lifecycle on the live SSE stream. The
    # tool ran in the runner process, where ``session_stream`` (the
    # AP-server pub-sub the web UI subscribes to) has no subscribers;
    # ``publish_event`` is the runner's own per-session queue, which
    # the Omnigent server's relay republishes onto ``session_stream``.
    if publish_event is not None and tool_name in (
        SysTerminalLaunchTool.name(),
        SysTerminalCloseTool.name(),
    ):
        await _emit_terminal_resource_event(
            tool_name=tool_name,
            output=output,
            args=args,
            conversation_id=conversation_id,
            terminal_registry=terminal_registry,
            resource_registry=resource_registry,
            publish_event=publish_event,
        )
    if tool_name == SysTerminalListTool.name() and server_client is not None:
        try:
            response = await server_client.get(
                f"/v1/sessions/{conversation_id}/host-terminals", timeout=10
            )
            response.raise_for_status()
            page = response.json()
            local = json.loads(output)
            if isinstance(local, list):
                local.extend(
                    {
                        "terminal": "shell",
                        "session": terminal["terminal_id"],
                        "host_id": terminal["host_id"],
                        "host_name": terminal["host_name"],
                        "instance_id": terminal["instance_id"],
                        "agent_tier": terminal["agent_tier"],
                        "elevated": terminal["elevated"],
                        "running": True,
                    }
                    for terminal in page["terminals"]
                )
                if not page.get("complete", True):
                    local.append({"linked_unavailable": True})
                output = json.dumps(local)
        except (httpx.HTTPError, ValueError, KeyError):
            local = json.loads(output)
            if isinstance(local, list):
                output = json.dumps([*local, {"linked_unavailable": True}])
    return output


async def _emit_terminal_resource_event(
    *,
    tool_name: str,
    output: str,
    args: _JsonObject,
    conversation_id: str,
    terminal_registry: TerminalRegistry,
    resource_registry: SessionResourceRegistry | None,
    publish_event: Callable[[str, _JsonObject], None],
) -> None:
    """Emit a ``session.resource.{created,deleted}`` event for a terminal tool.

    Parses the terminal tool's JSON envelope and pushes a matching
    SSE event onto ``publish_event`` so live subscribers (the web
    rail) see tool-launched / tool-closed terminals immediately. The
    event shapes match the REST resource path
    (:func:`omnigent.server.routes.sessions._publish_and_persist_resource_event`)
    so the AP-server relay and the web UI handle both surfaces
    identically.

    Best-effort: a malformed / error envelope, an unexpected status,
    or a registry miss is a silent no-op — the snapshot endpoint
    (``GET /resources/terminals``) plus the response-end cache
    invalidation remain the source of truth for reconnecting clients.

    :param tool_name: The terminal tool name, e.g.
        ``"sys_terminal_launch"`` or ``"sys_terminal_close"``.
    :param output: The tool's JSON-encoded result envelope, e.g.
        ``{"terminal": "bash", "session": "s1", "status": "launched"}``.
    :param args: Parsed launch / close arguments — fallback source
        for ``terminal`` / ``session`` if the envelope omits them.
    :param conversation_id: Owning conversation id, e.g.
        ``"conv_abc123"``.
    :param terminal_registry: The runner's ``TerminalRegistry``,
        used to look up the live instance for a fresh launch.
    :param resource_registry: Optional session-resource registry used to
        observe fresh launches as auxiliary terminal resources.
    :param publish_event: The runner's per-session SSE emitter.
    """
    try:
        envelope = json.loads(output)
    except (json.JSONDecodeError, TypeError):
        return
    if not isinstance(envelope, dict):
        return
    terminal_name = envelope.get("terminal") or args.get("terminal")
    session_key = envelope.get("session") or args.get("session")
    if not isinstance(terminal_name, str) or not isinstance(session_key, str):
        return

    status = envelope.get("status")
    if tool_name == SysTerminalLaunchTool.name() and status == "launched":
        await _publish_terminal_created_event(
            conversation_id=conversation_id,
            terminal_name=terminal_name,
            session_key=session_key,
            terminal_registry=terminal_registry,
            resource_registry=resource_registry,
            publish_event=publish_event,
        )
    elif tool_name == SysTerminalCloseTool.name() and status == "closed":
        _publish_terminal_deleted_event(
            conversation_id=conversation_id,
            terminal_name=terminal_name,
            session_key=session_key,
            publish_event=publish_event,
            instance_id=_optional_string(envelope.get("instance_id"))
            if envelope.get("elevated")
            else None,
        )


async def _publish_terminal_created_event(
    *,
    conversation_id: str,
    terminal_name: str,
    session_key: str,
    terminal_registry: TerminalRegistry,
    resource_registry: SessionResourceRegistry | None,
    publish_event: Callable[[str, _JsonObject], None],
) -> None:
    """Build and publish ``session.resource.created`` for a fresh launch.

    Looks up the live :class:`TerminalInstance` from the registry and
    projects it through :func:`terminal_resource_view` so the wire
    shape exactly matches the REST resource path. A registry miss
    (the instance vanished between launch and lookup) is a silent
    no-op.

    :param conversation_id: Owning conversation id, e.g.
        ``"conv_abc123"``.
    :param terminal_name: Terminal spec name, e.g. ``"bash"``.
    :param session_key: Per-launch session key, e.g. ``"s1"``.
    :param terminal_registry: The runner's ``TerminalRegistry``.
    :param resource_registry: Optional session-resource registry used to
        observe the launched terminal as auxiliary.
    :param publish_event: The runner's per-session SSE emitter.
    """
    from omnigent.entities.session_resources import session_resource_view_to_dict

    instance = terminal_registry.get(conversation_id, terminal_name, session_key)
    if instance is None:
        return
    if resource_registry is not None:
        try:
            view = await resource_registry.observe_auxiliary_terminal(
                conversation_id,
                terminal_name,
                session_key,
                instance,
            )
        except Exception:
            _logger.exception(
                "Failed to observe tool-launched terminal: session=%s terminal=%s:%s",
                conversation_id,
                terminal_name,
                session_key,
                extra={"session_id": conversation_id},
            )
            return
        resource = session_resource_view_to_dict(view)
    else:
        from omnigent.entities.session_resources import terminal_resource_view
        from omnigent.terminals.registry import TerminalListEntry

        entry = TerminalListEntry(
            terminal_name=terminal_name,
            session_key=session_key,
            instance=instance,
        )
        resource = session_resource_view_to_dict(terminal_resource_view(conversation_id, entry))
    publish_event(
        conversation_id,
        {"type": "session.resource.created", "resource": resource},
    )

    # Legacy fallback for callers that do not have a SessionResourceRegistry:
    # start the runner-side pane-activity watcher here so the web "active"
    # badge still works. Normal runner dispatch uses observe_auxiliary_terminal
    # above, which owns the watcher and terminal-exit lifecycle semantics.
    if resource_registry is not None:
        return
    resource_id = resource["id"]
    if isinstance(resource_id, str) and resource_id:
        loop = asyncio.get_running_loop()

        def _on_activity() -> None:
            event: _JsonObject = {
                "type": "session.terminal.activity",
                "session_id": conversation_id,
                "terminal_id": resource_id,
            }
            loop.call_soon_threadsafe(
                publish_event,
                conversation_id,
                event,
            )

        instance.start_idle_watcher_thread(on_activity=_on_activity)


def _publish_terminal_deleted_event(
    *,
    conversation_id: str,
    terminal_name: str,
    session_key: str,
    publish_event: Callable[[str, _JsonObject], None],
    instance_id: str | None = None,
) -> None:
    """Build and publish ``session.resource.deleted`` for a closed terminal.

    The delete event carries only the deterministic resource id (no
    instance lookup needed), matching the shape the REST resource
    path emits via ``_publish_and_persist_resource_event``.

    :param conversation_id: Owning conversation id, e.g.
        ``"conv_abc123"``.
    :param terminal_name: Terminal spec name, e.g. ``"bash"``.
    :param session_key: Per-launch session key, e.g. ``"s1"``.
    :param publish_event: The runner's per-session SSE emitter.
    """
    from omnigent.entities.session_resources import terminal_resource_id

    publish_event(
        conversation_id,
        {
            "type": "session.resource.deleted",
            "resource_id": terminal_resource_id(terminal_name, session_key),
            "resource_type": "terminal",
            "session_id": conversation_id,
            **({"instance_id": instance_id} if instance_id is not None else {}),
        },
    )


# ── Async inbox tools (Step 7) ───────────────────────────


async def _execute_async_inbox_tool(
    tool_name: str,
    args: _JsonObject,
    *,
    session_inbox: asyncio.Queue[_JsonObject] | None,
    session_async_tasks: dict[str, tuple[asyncio.Task[str], asyncio.Event]] | None,
    server_client: httpx.AsyncClient | None,
    terminal_registry: TerminalRegistry | None,
    resource_registry: SessionResourceRegistry | None,
    agent_spec: AgentSpec | None,
    conversation_id: str | None,
    task_id: str | None,
    agent_id: str | None,
    agent_name: str | None,
    runner_workspace: Path | None,
    local_tool_workdir: Path | _UnsetLocalToolWorkdir | None,
    mcp_manager: RunnerMcpManager | None,
    filesystem_registry: FilesystemRegistry | None = None,
    harness_client: httpx.AsyncClient | None = None,
    effective_harness: str | None = None,
    wake_on_async_result: AsyncResultWake | None = None,
    session_workspace: Path | UnknownSessionWorkspace | None = None,
    permission_tiers: PermissionTierRuntime | None = None,
) -> str:
    """
    Runner-local dispatch for async inbox tools.

    Backed by per-session ``asyncio.Queue`` (SESSION_REARCHITECTURE
    Step 7).

    :param tool_name: Tool name, e.g. ``"sys_read_inbox"``.
    :param args: Parsed JSON arguments from the LLM.
    :param session_inbox: Per-session completion queue.
    :param session_async_tasks: Per-session handle_id →
        ``(Task, cancel_event)`` tuple map.
    :param filesystem_registry: Optional registry for tracking file
        changes made by tools spawned via ``sys_call_async``.
        Forwarded to ``_spawn_async_tool`` so that async OS-env tool
        calls record paths for the ``GET …/changes`` endpoint.
    :param resource_registry: Optional session-resource registry used by
        async terminal-tool launches.
    :param harness_client: Unused; kept for caller compatibility.
    :param effective_harness: Harness the session actually runs, forwarded to
        ``_spawn_async_tool`` so the target is judged against the surface the
        session was advertised.
    :param wake_on_async_result: Forwarded to ``_spawn_async_tool``.
    :param session_workspace: The session's own workspace, forwarded to
        ``_spawn_async_tool`` for file tools.
    :returns: Tool output string.
    """
    del harness_client
    if tool_name == SysReadInboxTool.name():
        return await _drain_inbox(
            session_inbox,
            server_client=server_client,
            conversation_id=conversation_id,
        )

    if tool_name == SysCallAsyncTool.name():
        return _spawn_async_tool(
            args,
            session_inbox=session_inbox,
            session_async_tasks=session_async_tasks,
            server_client=server_client,
            terminal_registry=terminal_registry,
            resource_registry=resource_registry,
            agent_spec=agent_spec,
            conversation_id=conversation_id,
            task_id=task_id,
            agent_id=agent_id,
            agent_name=agent_name,
            runner_workspace=runner_workspace,
            local_tool_workdir=local_tool_workdir,
            mcp_manager=mcp_manager,
            filesystem_registry=filesystem_registry,
            effective_harness=effective_harness,
            wake_on_async_result=wake_on_async_result,
            session_workspace=session_workspace,
            permission_tiers=permission_tiers,
        )

    if tool_name == SysCancelAsyncTool.name():
        return _cancel_async_tool(
            args,
            session_async_tasks=session_async_tasks,
        )

    return f"Error: {tool_name} not implemented in async inbox dispatch"


def _format_terminal_idle_item(
    payload: _JsonObject,
) -> str:
    """
    Render a terminal-idle inbox item for ``sys_read_inbox``.

    :param payload: Canonical terminal-idle inbox payload.
    :returns: Human-readable inbox line.
    :raises ValueError: If the payload is missing required fields or
        top-level and content identities disagree.
    """
    payload_type = payload.get("type")
    source = payload.get("source")
    session = payload.get("session")
    content = payload.get("content")
    if payload_type != "terminal_idle":
        raise ValueError("terminal-idle inbox payload must have type 'terminal_idle'")
    if not isinstance(source, str) or not source:
        raise ValueError("terminal-idle inbox payload requires non-empty string source")
    if not isinstance(session, str) or not session:
        raise ValueError("terminal-idle inbox payload requires non-empty string session")
    if not isinstance(content, dict):
        raise ValueError("terminal-idle inbox payload requires object content")
    if content.get("status") != "idle":
        raise ValueError("terminal-idle inbox payload content.status must be 'idle'")
    if content.get("terminal") != source or content.get("session") != session:
        raise ValueError(
            "terminal-idle inbox payload content terminal/session must match source/session"
        )
    return f"[System: inbox item terminal_idle — terminal {source}:{session} is idle]"


def _truncate_inbox_output(output: object, *, source_session_id: str | None = None) -> str:
    """
    Convert an inbox payload output to bounded text.

    Delivery stays capped to bound the wake prompt; when the payload
    came from a session whose transcript persists the full text, the
    truncation marker names the retrieval path so the recipient can
    read the rest instead of losing it.

    :param output: Raw payload output, e.g. ``"done"`` or an error
        object converted by the caller.
    :param source_session_id: Session whose transcript holds the full
        text (e.g. a completed sub-agent), or ``None`` when there is
        no session to read back.
    :returns: Text capped for LLM delivery.
    """
    text = output if isinstance(output, str) else str(output)
    if len(text) <= _INBOX_OUTPUT_MAX_CHARS:
        return text
    hint = (
        f" — read the full text with sys_session_get_history "
        f"conversation_id={source_session_id} tail_items=1 "
        f"content_max_chars={min(len(text), _HISTORY_MAX_TOTAL_CHARS)}"
        if source_session_id
        else ""
    )
    return (
        text[:_INBOX_OUTPUT_MAX_CHARS].rstrip()
        + f"\n...[truncated {len(text) - _INBOX_OUTPUT_MAX_CHARS} chars{hint}]"
    )


def _format_async_task_item(payload: _JsonObject) -> str:
    """
    Render a terminal async-task inbox payload.

    :param payload: Async-task payload with ``handle_id``,
        ``tool_name``, ``status``, ``output`` keys.
    :returns: Human-readable inbox line.
    """
    handle_id = payload.get("handle_id", "unknown")
    tool = payload.get("tool_name", "unknown")
    status = payload.get("status", "unknown")
    # A sub-agent's full result persists in its own session transcript,
    # so a truncated delivery can point the parent at the retrieval path.
    retrieval_id = _subagent_child_id(payload) if payload.get("type") == "sub_agent" else None
    output = _truncate_inbox_output(payload.get("output", ""), source_session_id=retrieval_id)
    # An empty completion (e.g. a native child that idled with no assistant
    # text — the runner delivers "" rather than fabricating from stale
    # history) must read as "produced no output", not a dangling
    # "…returned: " that the parent LLM mistakes for a truncated handoff.
    has_output = bool(output and output.strip())
    if payload.get("type") == "sub_agent":
        agent = payload.get("agent") or payload.get("tool_name", "sub_agent")
        title = payload.get("title", "")
        target = f"{agent}:{title}" if title else str(agent)
        placement_label = payload.get("placement_label")
        if isinstance(placement_label, str) and placement_label:
            target = f"{target} [{placement_label}]"
        if status == "completed":
            # A confirmed completion can overturn an optimistic cancellation the
            # parent was already told about; note the correction so the earlier
            # cancelled line is not read as a contradiction.
            corrected = (
                ", superseding its earlier cancelled notice"
                if payload.get("corrected_status") == "cancelled"
                else ""
            )
            if not has_output:
                return (
                    f"[System: sub-agent task {handle_id} completed — {target} "
                    f"produced no output{corrected}]"
                )
            return (
                f"[System: sub-agent task {handle_id} completed — {target} "
                f"returned: {output}{corrected}]"
            )
        if status == "failed":
            return f"[System: sub-agent task {handle_id} failed — {target} error: {output}]"
        if status == "cancelled":
            if not has_output:
                return f"[System: sub-agent task {handle_id} cancelled — {target}]"
            # A cancelled turn may still have produced real output (the agent
            # kept working after the interrupt); surface it instead of
            # silently dropping the result.
            return (
                f"[System: sub-agent task {handle_id} cancelled — {target}; "
                f"output before cancellation: {output}]"
            )
        if status in {"stopped", "killed"}:
            detail = f": {output}" if has_output else ""
            return f"[System: sub-agent task {handle_id} {status} — {target}{detail}]"
        return f"[System: sub-agent task {handle_id} {status} — {target}: {output}]"
    if status == "completed":
        if not has_output:
            return f"[System: task {handle_id} completed — {tool} produced no output]"
        return f"[System: task {handle_id} completed — {tool} returned: {output}]"
    if status == "failed":
        return f"[System: task {handle_id} failed — {tool} error: {output}]"
    if status == "cancelled":
        return f"[System: task {handle_id} cancelled]"
    return f"[System: task {handle_id} {status} — {tool}: {output}]"


def _format_peer_copy(payload: _JsonObject) -> str:
    """Render an informational copy of a sub-agent's peer-started turn."""
    sender_id = _optional_string(payload.get("sender_session_id")) or ""
    sender_title = _optional_string(payload.get("sender_title")) or ""
    sender_origin = _optional_string(payload.get("sender_origin")) or ""
    agent = _optional_string(payload.get("agent")) or ""
    title = _optional_string(payload.get("title")) or ""
    child_id = _optional_string(payload.get("child_session_id")) or ""
    excerpt = _optional_string(payload.get("excerpt")) or ""
    status = _optional_string(payload.get("status")) or ""
    output = _optional_string(payload.get("output")) or ""
    kind = "corrected copy" if payload.get("correction") is True else "copy"
    return (
        f"[System: {kind}, not a result of work you dispatched — session {sender_id} "
        f"{json.dumps(sender_title, ensure_ascii=False)} "
        f"({json.dumps(sender_origin, ensure_ascii=False)}) "
        f"messaged your sub-agent {agent}:{title} "
        f"({child_id}): {json.dumps(excerpt, ensure_ascii=False)}. "
        f"Its turn ended {status}: {json.dumps(output, ensure_ascii=False)}. "
        f"Full text: sys_session_get_history {child_id}.]"
    )


def _subagent_child_id(payload: _JsonObject) -> str | None:
    """
    Extract the child session id from a sub-agent inbox payload.

    :param payload: Inbox payload, e.g. a ``type="sub_agent"`` item.
    :returns: Child session id, or ``None`` when absent.
    """
    for key in ("conversation_id", "task_id", "handle_id"):
        value = payload.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def _subagent_policy_failure_payload(payload: _JsonObject) -> _JsonObject:
    """
    Return a fail-closed copy of a sub-agent inbox payload.

    :param payload: Original inbox payload.
    :returns: Payload with output replaced by a policy-failure
        sentinel.
    """
    return {**payload, "output": _SUBAGENT_POLICY_FAILURE_OUTPUT}


def _subagent_tool_result_policy_request(
    payload: _JsonObject,
    output: str,
) -> _JsonObject:
    """
    Build the Omnigent policy-evaluation request for delayed child output.

    :param payload: Completed sub-agent inbox payload.
    :param output: Raw child output text.
    :returns: JSON body for ``POST /policies/evaluate``.
    """
    return {
        "event": {
            "type": "PHASE_TOOL_RESULT",
            "data": {"result": output},
            "request_data": {
                "name": "sys_session_send",
                "tool": "sys_session_send",
                "args": {
                    "agent": payload.get("agent") or payload.get("tool_name"),
                    "title": payload.get("title"),
                    "conversation_id": _subagent_child_id(payload),
                },
            },
        }
    }


async def _post_subagent_policy_verdict(
    *,
    server_client: httpx.AsyncClient,
    conversation_id: str,
    payload: _JsonObject,
    output: str,
) -> _JsonObject | None:
    """
    POST delayed sub-agent output to Omnigent policy evaluation.

    :param server_client: HTTP client pointed at Omnigent server.
    :param conversation_id: Parent session id, e.g.
        ``"conv_parent123"``.
    :param payload: Completed sub-agent inbox payload.
    :param output: Raw child output text.
    :returns: Parsed policy verdict, or ``None`` on failure.
    """
    try:
        resp = await server_client.post(
            f"{_session_url(conversation_id)}/policies/evaluate",
            json=_subagent_tool_result_policy_request(payload, output),
            timeout=30.0,
        )
    except (httpx.HTTPError, ValueError):
        _logger.exception(
            "Sub-agent inbox TOOL_RESULT policy evaluation failed for parent=%s child=%s",
            conversation_id,
            _subagent_child_id(payload),
            extra={"session_id": conversation_id},
        )
        return None
    if resp.status_code >= 400:
        _logger.warning(
            "Sub-agent inbox TOOL_RESULT policy evaluation rejected for "
            "parent=%s status=%s body=%s",
            conversation_id,
            resp.status_code,
            resp.text,
            extra={"session_id": conversation_id},
        )
        return None
    try:
        return _string_object_dict(resp.json())
    except (json.JSONDecodeError, ValueError):
        _logger.warning(
            "Sub-agent inbox TOOL_RESULT policy evaluation returned non-JSON for parent=%s",
            conversation_id,
            extra={"session_id": conversation_id},
        )
        return None


def _apply_subagent_policy_verdict(
    payload: _JsonObject,
    verdict: _JsonObject,
) -> _SubagentInboxEvaluation:
    """
    Apply an Omnigent policy verdict to a sub-agent inbox payload.

    :param payload: Original completed sub-agent payload.
    :param verdict: Parsed Omnigent policy response, e.g.
        ``{"result": "POLICY_ACTION_ALLOW"}``.
    :returns: Evaluation result for ``sys_read_inbox`` formatting.
    """
    result = verdict.get("result")
    if result in {"POLICY_ACTION_DENY", "POLICY_ACTION_ASK"}:
        reason = verdict.get("reason") or "no reason given"
        return _SubagentInboxEvaluation(
            {**payload, "output": f"[Result suppressed by policy: {reason}]"}
        )
    if result in {"POLICY_ACTION_ALLOW", "POLICY_ACTION_UNSPECIFIED"}:
        transformed = verdict.get("data")
        if transformed is None:
            return _SubagentInboxEvaluation(payload)
        if not isinstance(transformed, str):
            _logger.warning(
                "Sub-agent inbox TOOL_RESULT policy data must be str; got %s",
                type(transformed).__name__,
                extra={"session_id": runner_primary_session_id()},
            )
        return _SubagentInboxEvaluation(
            {
                **payload,
                "output": transformed if isinstance(transformed, str) else str(transformed),
            }
        )
    _logger.warning(
        "Sub-agent inbox TOOL_RESULT policy evaluation returned unknown result=%r",
        result,
        extra={"session_id": runner_primary_session_id()},
    )
    return _SubagentInboxEvaluation(
        _subagent_policy_failure_payload(payload),
        retry_original=True,
    )


async def _evaluate_subagent_inbox_output(
    payload: _JsonObject,
    *,
    server_client: httpx.AsyncClient | None,
    conversation_id: str | None,
) -> _SubagentInboxEvaluation:
    """
    Apply parent TOOL_RESULT policy to a delayed sub-agent payload.

    :param payload: Inbox payload for a completed sub-agent task.
    :param server_client: HTTP client pointed at Omnigent server.
    :param conversation_id: Parent session id, e.g.
        ``"conv_parent123"``.
    :returns: Evaluation result carrying the safe payload plus retry
        metadata for transient evaluation failures.
    """
    if (
        payload.get("type") != "sub_agent"
        or payload.get("status") not in _SUBAGENT_POLICY_STATUSES
    ):
        return _SubagentInboxEvaluation(payload)
    output = payload.get("output")
    if not isinstance(output, str) or server_client is None or conversation_id is None:
        return _SubagentInboxEvaluation(
            _subagent_policy_failure_payload(payload),
            retry_original=True,
        )
    verdict = await _post_subagent_policy_verdict(
        server_client=server_client,
        conversation_id=conversation_id,
        payload=payload,
        output=output,
    )
    if verdict is None:
        return _SubagentInboxEvaluation(
            _subagent_policy_failure_payload(payload),
            retry_original=True,
        )
    return _apply_subagent_policy_verdict(payload, verdict)


async def _cleanup_drained_subagent_work(
    payload: _JsonObject, *, server_client: httpx.AsyncClient | None
) -> bool:
    """
    Remove terminal sub-agent work after its inbox item is drained.

    Also writes the delivered-id receipt on the child session so a runner
    restart does not re-queue this turn's result. The write is best effort:
    a lost receipt costs one duplicate delivery after a restart, whereas a
    lost result would never reach the parent.

    A drained ``failed`` that is only the launch reaper's guess is not final:
    the dispatch stays registered and un-receipted so the child's own terminal
    edge can still replace it and reach the parent. Draining that genuine
    result (or session teardown) performs the cleanup instead.

    :param payload: Drained inbox payload.
    :param server_client: HTTP client pointed at the Omnigent server, or
        ``None`` when the drain runs without server access.
    :returns: Whether cleanup completed.
    """
    if payload.get("type") != "sub_agent":
        return True
    if payload.get("status") not in _SUBAGENT_INBOX_TERMINAL_STATUSES:
        return True
    child_id = _subagent_child_id(payload)
    if child_id is None:
        return True
    work_id = payload.get("work_id")
    if not isinstance(work_id, str) or not work_id:
        return True
    from omnigent.runner import subagent_work as _subagent_work

    entry = _subagent_work.get_subagent_work(child_id)
    if entry is not None and entry.work_id == work_id and entry.launch_timed_out:
        return True
    _subagent_work.unregister_subagent_work(
        child_id,
        work_id=work_id,
        remember_drained_delivery=True,
    )
    if server_client is not None:
        await _record_subagent_receipt(server_client, child_id, work_id)
    return True


async def _drain_inbox(
    inbox: asyncio.Queue[_JsonObject] | None,
    *,
    server_client: httpx.AsyncClient | None = None,
    conversation_id: str | None = None,
) -> str:
    """
    Non-blocking drain of the per-session inbox queue.

    Returns formatted completion payloads and peer copies, or the empty sentinel.

    :param inbox: The session's asyncio.Queue, or ``None`` if
        no queue has been created yet.
    :param server_client: HTTP client pointed at Omnigent server.
    :param conversation_id: Parent session id, e.g.
        ``"conv_parent123"``.
    :returns: Formatted string of completed tasks and peer copies.
    """
    items: list[str] = []
    retry_payloads: list[_JsonObject] = []
    while inbox is not None and not inbox.empty():
        try:
            payload = inbox.get_nowait()
        except asyncio.QueueEmpty:
            break
        if payload.get("type") == "terminal_idle":
            try:
                items.append(_format_terminal_idle_item(payload))
            except ValueError as exc:
                _logger.warning(
                    "malformed terminal-idle inbox item ignored: %s",
                    exc,
                    exc_info=True,
                    extra={"session_id": conversation_id},
                )
                items.append(f"[System: malformed terminal_idle inbox item ignored — {exc}]")
            continue
        evaluation = await _evaluate_subagent_inbox_output(
            payload,
            server_client=server_client,
            conversation_id=conversation_id,
        )
        items.append(_format_async_task_item(evaluation.payload))
        if evaluation.retry_original:
            retry_payloads.append(payload)
        else:
            if not await _cleanup_drained_subagent_work(
                evaluation.payload, server_client=server_client
            ):
                retry_payloads.append(payload)
    if inbox is not None:
        for payload in retry_payloads:
            inbox.put_nowait(payload)
    if conversation_id:
        from omnigent.runner.subagent_work import pop_peer_copies

        copies, dropped = pop_peer_copies(conversation_id)
        items.extend(_format_peer_copy(copy) for copy in copies)
        if dropped > 0:
            items.append(f"[System: {dropped} older copies were dropped unread.]")
    return "\n\n".join(items) if items else "Inbox is empty — no completed tasks."


async def _evaluate_async_tool_call_policy(
    tool_name: str,
    tool_args: str,
    *,
    server_client: httpx.AsyncClient,
    conversation_id: str,
) -> bool:
    """
    Evaluate PHASE_TOOL_CALL policy for an out-of-turn background dispatch.

    Calls the AP server's policy-evaluate endpoint directly (no SSE
    round-trip, since the originating turn has already ended).

    ``arguments`` is sent as a dict (not a JSON string) so the server's policy
    context builder and argument-aware built-in policies (e.g. safety rules
    that inspect ``arguments.command``) see the same structure every in-turn
    evaluation path delivers.

    An ASK verdict parks the gate server-side (up to the policy's
    ``ask_timeout``) and blocks the background task until resolved or timed
    out — ``sys_cancel_async`` cannot interrupt a parked evaluation.
    Transient transport errors and 5xx responses are retried within the
    shared tool-call budget before failing closed.

    :returns: ``True`` when the tool may proceed; ``False`` to DENY.
    """
    from omnigent.native.native_policy_hook import post_evaluate_with_retry_async

    evaluation_id = f"poleval_async_{uuid.uuid4().hex[:12]}"
    phase = "PHASE_TOOL_CALL"
    try:
        try:
            arguments_dict: _JsonObject = json.loads(tool_args)
            if not isinstance(arguments_dict, dict):
                arguments_dict = {}
        except (json.JSONDecodeError, ValueError):
            arguments_dict = {}
        resp, api_error = await post_evaluate_with_retry_async(
            server_client,
            f"{_session_url(conversation_id)}/policies/evaluate",
            {"event": {"type": phase, "data": {"name": tool_name, "arguments": arguments_dict}}},
            _ASK_GATE_DELIVERY_TIMEOUT,
            "runner async PHASE_TOOL_CALL evaluate",
        )
        if resp is None:
            _logger.warning(
                "async PHASE_TOOL_CALL policy evaluate failed for %s; denying: %s",
                evaluation_id,
                api_error,
                extra={"session_id": conversation_id},
            )
        elif resp.status_code == 200:
            result = _string_object_dict(resp.json())
            if result is None:
                return False
            action = result.get("result", "POLICY_ACTION_DENY")
            return bool(action == "POLICY_ACTION_ALLOW" or action == "POLICY_ACTION_UNSPECIFIED")
        else:
            _logger.warning(
                "async PHASE_TOOL_CALL policy evaluate returned %d for %s; denying",
                resp.status_code,
                evaluation_id,
                extra={"session_id": conversation_id},
            )
    except Exception:
        _logger.warning(
            "async PHASE_TOOL_CALL policy evaluate failed for %s; denying",
            evaluation_id,
            exc_info=True,
            extra={"session_id": conversation_id},
        )
    return False


# Async handle metadata keyed by handle_id: dispatch_generation, tool name,
# parsed target session (if any), and cascade-on-complete flag for create handles.
_async_handle_metadata: dict[str, dict[str, object]] = {}


def async_handle_dispatch_generation(handle_id: str) -> int | None:
    """Return the cancel generation recorded when *handle_id* was spawned, if known."""
    meta = _async_handle_metadata.get(handle_id)
    if meta is None:
        return None
    raw = meta.get("dispatch_generation")
    return raw if type(raw) is int else None


def cancel_session_async_tasks(
    session_async_tasks: dict[str, tuple[asyncio.Task[str], asyncio.Event]],
    *,
    before_generation: int | None = None,
) -> int:
    """Cancel in-flight local async tasks dispatched before *before_generation*."""
    cancelled = 0
    for handle_id, (bg_task, cancel_event) in list(session_async_tasks.items()):
        if before_generation is not None:
            meta = _async_handle_metadata.get(handle_id)
            dispatch_gen = meta.get("dispatch_generation", 0) if meta is not None else 0
            if isinstance(dispatch_gen, int) and dispatch_gen >= before_generation:
                continue
        cancel_event.set()
        if not bg_task.done():
            bg_task.cancel()
        cancelled += 1
    return cancelled


_SESSION_TARGET_ASYNC_TOOLS = frozenset({"sys_session_send", "sys_session_message"})
_SESSION_CREATE_ASYNC_TOOLS = frozenset({"sys_session_create"})


def _extract_async_target_session_id(
    target_tool: str,
    target_args: str,
) -> str | None:
    """Extract an explicit target session id from async tool arguments."""
    if target_tool not in _SESSION_TARGET_ASYNC_TOOLS:
        return None
    try:
        parsed = json.loads(target_args)
    except ValueError:
        return None
    if not isinstance(parsed, dict):
        return None
    for key in ("session_id", "conversation_id"):
        val = parsed.get(key)
        if isinstance(val, str) and val:
            return val
    return None


def _extract_created_session_id(result: str) -> str | None:
    """Extract a newly created session id from a ``sys_session_create`` JSON output."""
    try:
        parsed = json.loads(result)
    except ValueError:
        return None
    if not isinstance(parsed, dict):
        return None
    for key in ("session_id", "conversation_id", "id"):
        val = parsed.get(key)
        if isinstance(val, str) and val:
            return val
    return None


async def _post_subtree_cancel(
    server_client: httpx.AsyncClient,
    target_session_id: str,
    *,
    caller_session_id: str,
) -> httpx.Response:
    """POST ``/v1/sessions/{target}/subtree-cancel`` carrying the calling session header."""
    from omnigent.server.session_collab import AGENT_SESSION_HEADER

    return await server_client.post(
        f"{_session_url(target_session_id)}/subtree-cancel",
        json={},
        headers={AGENT_SESSION_HEADER: caller_session_id},
        timeout=30.0,
    )


def _notify_async_result(
    conversation_id: str | None,
    handle_id: str,
    target_tool: str,
    status: str,
) -> None:
    """Wake the dispatching session after an async result lands in its inbox.

    :param conversation_id: The dispatching session id, or ``None``.
    :param handle_id: Async task handle, e.g. ``"handle_a1b2c3"``.
    :param target_tool: The dispatched tool name.
    :param status: The inbox item status, e.g. ``"failed"``.
    """
    if conversation_id is None:
        return
    from omnigent.runner import app as _runner_app

    waker = _runner_app._async_result_waker
    if waker is not None:
        waker(conversation_id, handle_id, target_tool, status)


def _spawn_async_tool(
    args: _JsonObject,
    *,
    session_inbox: asyncio.Queue[_JsonObject] | None,
    session_async_tasks: dict[str, tuple[asyncio.Task[str], asyncio.Event]] | None,
    server_client: httpx.AsyncClient | None,
    terminal_registry: TerminalRegistry | None,
    resource_registry: SessionResourceRegistry | None,
    agent_spec: AgentSpec | None,
    conversation_id: str | None,
    task_id: str | None,
    agent_id: str | None,
    agent_name: str | None,
    runner_workspace: Path | None,
    mcp_manager: RunnerMcpManager | None,
    filesystem_registry: FilesystemRegistry | None = None,
    local_tool_workdir: Path | _UnsetLocalToolWorkdir | None = _UNSET_LOCAL_TOOL_WORKDIR,
    effective_harness: str | None = None,
    wake_on_async_result: AsyncResultWake | None = None,
    session_workspace: Path | UnknownSessionWorkspace | None = None,
    permission_tiers: PermissionTierRuntime | None = None,
) -> str:
    """
    Spawn a tool as a background asyncio.Task.

    Returns a handle immediately. On completion, the result is
    pushed to the session's inbox queue for ``sys_read_inbox``
    to drain, and a completed or failed result is reported through
    ``wake_on_async_result`` so the runner can wake the session.

    :param args: Must contain ``"tool"`` (target tool name) and
        ``"args"`` (JSON string of target tool arguments).
    :param filesystem_registry: Optional registry forwarded to
        ``execute_tool`` so that OS-env tools invoked via
        ``sys_call_async`` record file changes for the
        ``GET …/changes`` endpoint.
    :param resource_registry: Optional session-resource registry used by
        async terminal-tool launches.
    :param effective_harness: Harness the session actually runs, used to judge
        the target against the surface the session was advertised.
    :param wake_on_async_result: Called with ``(session_id, handle_id,
        tool_name, status)`` after a completed or failed result is queued.
        Cancelled results are not reported: whoever cancelled is not waiting.
    :param session_workspace: The session's own workspace, forwarded to
        ``execute_tool`` for file tools.
    :returns: JSON handle string with canonical ``handle_id``,
        plus compatibility ``task_id`` (identical value; remove in 0.8.0),
        ``tool_name``, ``status``, and ``message``. Prefer
        ``handle_id``; ``task_id`` exists only so older clients
        that still parse the pre-handle_id field keep working.
    """
    target_tool = args.get("tool")
    target_args = args.get("args", "{}")
    if not isinstance(target_tool, str) or not target_tool:
        return 'Error: sys_call_async requires "tool" argument'
    if not isinstance(target_args, str):
        return 'Error: sys_call_async requires string "args" argument'
    if target_tool == SysCallAsyncTool.name():
        return "Error: sys_call_async cannot dispatch itself"
    if target_tool == SysTerminalRequestAccessTool.name():
        return "Error: terminal access requires an interactive application approval card"
    if session_inbox is None or session_async_tasks is None:
        return "Error: async inbox not initialized for this session"
    if mcp_manager is None:
        refusal = _ungranted_tool_reason(
            target_tool,
            agent_spec,
            effective_harness,
            peer_messaging_enabled=_peer_messaging_enabled_for(conversation_id),
            session_open_enabled=_session_open_enabled_for(conversation_id),
        )
        if refusal is not None:
            return f"Error: sys_call_async refused: {refusal}"

    from omnigent.runner import app as _runner_app

    handle_id = f"handle_{uuid.uuid4().hex[:12]}"
    cancel_event = asyncio.Event()
    dispatch_generation = (
        _runner_app.get_current_turn_stamp(conversation_id) if conversation_id is not None else 0
    )
    _async_handle_metadata[handle_id] = {
        "conversation_id": conversation_id,
        "dispatch_generation": dispatch_generation,
        "target_tool": target_tool,
        "target_args": target_args,
        "target_session_id": _extract_async_target_session_id(target_tool, target_args),
        "cascade_on_complete": False,
    }

    def _report(status: str, output: str) -> None:
        if (
            conversation_id is not None
            and dispatch_generation < _runner_app.get_known_cancel_generation(conversation_id)
        ):
            return
        session_inbox.put_nowait(
            {
                "handle_id": handle_id,
                "tool_name": target_tool,
                "status": status,
                "output": output,
                "dispatch_generation": dispatch_generation,
            }
        )
        if status == "cancelled" or conversation_id is None:
            return
        try:
            if wake_on_async_result is not None:
                wake_on_async_result(conversation_id, handle_id, target_tool, status)
            else:
                _notify_async_result(conversation_id, handle_id, target_tool, status)
        except Exception:
            _logger.exception("async tool %s result wake failed", target_tool)

    async def _bg() -> str:
        """
        Background task: dispatch the tool and push result to inbox.

        Uses a cancel_event to bail out immediately when
        sys_cancel_async is called — asyncio.Task.cancel() alone
        can't interrupt asyncio.to_thread (the thread keeps running
        until the subprocess finishes).

        :returns: The tool output string.
        """
        try:
            # Evaluate PHASE_TOOL_CALL policy before executing. The originating
            # turn has already ended, so we call the AP server directly instead
            # of going through the SSE round-trip. ASK is treated as DENY —
            # there is no active turn to surface an approval prompt.
            if server_client is not None and conversation_id is not None:
                allowed = await _evaluate_async_tool_call_policy(
                    target_tool,
                    target_args,
                    server_client=server_client,
                    conversation_id=conversation_id,
                )
                if not allowed:
                    result = "[Result suppressed by policy: PHASE_TOOL_CALL denied]"
                    _report("failed", result)
                    return result

            # Race the tool execution against the cancel event.
            exec_coro = execute_tool(
                tool_name=target_tool,
                arguments=target_args,
                server_client=server_client,
                terminal_registry=terminal_registry,
                resource_registry=resource_registry,
                agent_spec=agent_spec,
                conversation_id=conversation_id,
                task_id=task_id,
                agent_id=agent_id,
                agent_name=agent_name,
                runner_workspace=runner_workspace,
                local_tool_workdir=local_tool_workdir,
                mcp_manager=mcp_manager,
                session_inbox=session_inbox if target_tool in _TERMINAL_TOOLS else None,
                filesystem_registry=filesystem_registry,
                effective_harness=effective_harness,
                session_workspace=session_workspace,
                permission_tiers=permission_tiers,
            )
            execution_task = asyncio.create_task(exec_coro)
            cancellation_task = asyncio.create_task(cancel_event.wait())
            _done, pending = await asyncio.wait(
                [execution_task, cancellation_task],
                return_when=asyncio.FIRST_COMPLETED,
            )
            if cancellation_task.done():
                # Drop the losing future (the tool coro). This cancels the
                # task/coroutine but cannot interrupt an underlying
                # asyncio.to_thread, so that thread may run to completion.
                for fut in pending:
                    fut.cancel()
                _report("cancelled", "")
                return ""
            # Drop the losing future (cancel_event.wait()) so it doesn't
            # linger as a pending task for the life of the session.
            for fut in pending:
                fut.cancel()
            result = execution_task.result()
            meta = _async_handle_metadata.get(handle_id)
            if meta is not None and meta.get("cascade_on_complete") is True:
                tool_failed = flows._step_error(result) is not None
                created_sid = _extract_created_session_id(result) or (
                    meta.get("target_session_id")
                    if isinstance(meta.get("target_session_id"), str)
                    else None
                )
                if created_sid is None:
                    # Preserve tool errors or unknown targets rather than masking as cancelled.
                    _report("failed", result)
                    return result
                if server_client is not None and conversation_id is not None:
                    try:
                        cascade_resp = await _post_subtree_cancel(
                            server_client,
                            created_sid,
                            caller_session_id=conversation_id,
                        )
                    except (httpx.HTTPError, ValueError) as exc:
                        detail = json.dumps(
                            {
                                "cancelled": False,
                                "cancel_confirmed": False,
                                "task_id": created_sid,
                                "error": f"cascade_failed: {type(exc).__name__}: {exc}",
                            }
                        )
                        _report("failed", result if tool_failed else detail)
                        return result if tool_failed else detail
                    if cascade_resp.status_code >= 400:
                        detail = json.dumps(
                            {
                                "cancelled": False,
                                "cancel_confirmed": False,
                                "task_id": created_sid,
                                "status_code": cascade_resp.status_code,
                                "error": cascade_resp.text[:200],
                            }
                        )
                        _report("failed", result if tool_failed else detail)
                        return result if tool_failed else detail
                    try:
                        payload = cascade_resp.json()
                    except ValueError:
                        payload = {}
                    op_state = payload.get("state") if isinstance(payload, dict) else None
                    if op_state != "completed":
                        detail = json.dumps(
                            {
                                "cancelled": False,
                                "cancel_requested": True,
                                "cancel_confirmed": False,
                                "task_id": created_sid,
                                "state": op_state,
                                "unconfirmed": payload.get("unconfirmed", [])
                                if isinstance(payload, dict)
                                else [],
                                "not_stoppable": payload.get("not_stoppable", [])
                                if isinstance(payload, dict)
                                else [],
                            }
                        )
                        _report("failed", result if tool_failed else detail)
                        return result if tool_failed else detail
                if tool_failed:
                    _report("failed", result)
                    return result
                _report("cancelled", "")
                return ""
            status = "failed" if flows._step_error(result) is not None else "completed"
            _report(status, result)
            return result
        except asyncio.CancelledError:
            _report("cancelled", "")
            raise
        except Exception as exc:
            _logger.exception("async tool %s failed", target_tool)
            _report("failed", str(exc))
            return f"Error: {exc}"
        finally:
            session_async_tasks.pop(handle_id, None)
            _async_handle_metadata.pop(handle_id, None)

    bg_task = asyncio.create_task(_bg(), name=f"async-{handle_id}")
    session_async_tasks[handle_id] = (bg_task, cancel_event)

    return json.dumps(
        {
            "handle_id": handle_id,
            # Compatibility alias for older clients; remove in 0.8.0.
            "task_id": handle_id,
            "tool_name": target_tool,
            "status": "in_progress",
            "message": (
                f"[System: {target_tool} dispatched as background "
                f"task {handle_id}. Result will appear in your "
                f"inbox — call sys_read_inbox to check. If your turn "
                f"ends first, the runtime posts a `[System: background "
                f"task {handle_id} ... finished ...]` wake notice into "
                f"this session; that notice comes from the runtime, not "
                f"from a person. To abort, call sys_cancel_async with "
                f"handle_id={handle_id!r}.]"
            ),
        }
    )


def _cancel_async_tool_result(
    args: _JsonObject,
    *,
    session_async_tasks: dict[str, tuple[asyncio.Task[str], asyncio.Event]] | None,
) -> _CancelAsyncToolResult:
    """
    Cancel an in-flight local async tool by handle id.

    Signals the cancel_event so the background task's
    ``asyncio.wait`` returns immediately — the underlying
    thread may keep running but the task won't block on it.

    :param args: Must contain ``"handle_id"`` (``"task_id"`` is
        accepted as a legacy alias).
    :returns: Structured local-cancel result. ``try_subagent_cancel``
        is true only when no local async task matched.
    """
    handle_id = args.get("handle_id") or args.get("task_id")
    if not isinstance(handle_id, str) or not handle_id:
        return _CancelAsyncToolResult('Error: sys_cancel_async requires "handle_id"')
    if session_async_tasks is None:
        return _CancelAsyncToolResult("Error: async inbox not initialized for this session")
    entry = session_async_tasks.get(handle_id)
    if entry is None:
        return _CancelAsyncToolResult(
            f"Error: no in-flight task with handle_id {handle_id}",
            try_subagent_cancel=True,
        )
    _task, cancel_event = entry
    # Signal the event — _bg's asyncio.wait returns immediately.
    # Don't call task.cancel(): the CancelledError races with
    # the event check and can prevent the inbox push.
    cancel_event.set()
    return _CancelAsyncToolResult(json.dumps({"cancelled": True, "handle_id": handle_id}))


def _cancel_async_tool(
    args: _JsonObject,
    *,
    session_async_tasks: dict[str, tuple[asyncio.Task[str], asyncio.Event]] | None,
) -> str:
    """
    Cancel an in-flight async tool by handle_id.

    :param args: Must contain ``"handle_id"`` (``"task_id"`` is
        accepted as a legacy alias).
    :param session_async_tasks: Per-session async task map, or
        ``None`` when async inbox state is unavailable.
    :returns: Confirmation or error string.
    """
    return _cancel_async_tool_result(
        args,
        session_async_tasks=session_async_tasks,
    ).output


async def _execute_task_lifecycle_tool(
    args: _JsonObject,
    *,
    session_async_tasks: dict[str, tuple[asyncio.Task[str], asyncio.Event]] | None,
    conversation_id: str | None,
    server_client: httpx.AsyncClient | None,
) -> str:
    """
    Runner-local handler for ``sys_cancel_task``.

    Cancels an in-flight local async handle or a descendant session subtree.
    Handles wrapping session sends also cascade their target session; handles
    wrapping ``sys_session_create`` wait for completion to cascade the created
    child rather than dropping its session id.
    """
    raw_id = args.get("handle_id") or args.get("task_id")
    if (
        isinstance(raw_id, str)
        and raw_id
        and session_async_tasks is not None
        and raw_id in session_async_tasks
    ):
        meta = _async_handle_metadata.get(raw_id)
        target_tool = meta.get("target_tool") if meta is not None else None
        target_sid = meta.get("target_session_id") if meta is not None else None
        if (
            target_tool in _SESSION_CREATE_ASYNC_TOOLS
            or (target_tool in _SESSION_TARGET_ASYNC_TOOLS and not target_sid)
        ) and meta is not None:
            meta["cascade_on_complete"] = True
            return json.dumps(
                {
                    "cancelled": True,
                    "cancel_requested": True,
                    "cancel_confirmed": False,
                    "cascade_on_complete": True,
                    "handle_id": raw_id,
                }
            )
        async_result = _cancel_async_tool_result(
            args,
            session_async_tasks=session_async_tasks,
        )
        if (
            isinstance(target_sid, str)
            and target_sid
            and server_client is not None
            and conversation_id is not None
        ):
            cascade_out = await _cancel_subagent_task(
                {"task_id": target_sid},
                conversation_id=conversation_id,
                server_client=server_client,
            )
            try:
                parsed = json.loads(cascade_out)
                if isinstance(parsed, dict):
                    parsed["handle_id"] = raw_id
                    return json.dumps(parsed)
            except ValueError:
                pass
            return cascade_out
        return async_result.output

    async_result = _cancel_async_tool_result(
        args,
        session_async_tasks=session_async_tasks,
    )
    if not async_result.try_subagent_cancel:
        return async_result.output
    return await _cancel_subagent_task(
        args,
        conversation_id=conversation_id,
        server_client=server_client,
    )


def _best_effort_cancel_result(task_id: str, status: str) -> str:
    """Return an explicit unconfirmed cancel for harnesses without a hard-stop."""
    return json.dumps(
        {
            "cancel_requested": True,
            "cancel_confirmed": False,
            "best_effort": True,
            "task_id": task_id,
            "status": status,
            "message": (
                "Interrupt forwarded, but no runner-side hard-stop is wired for "
                "this harness; the child may keep running and no terminal inbox "
                "status is guaranteed."
            ),
        }
    )


def _unconfirmed_hard_stop_result(task_id: str, *, status: str) -> str:
    """Return an explicit failed-to-confirm hard-stop.

    A ``stop_session`` 503 is a kill failure, not proof the pane is gone
    (Claude already maps ``TmuxSessionNotAdvertised`` to 204; ``_uniform_stop``
    503s any ``RuntimeError``, including a transient tmux error on a live
    pane). Callers must not treat this as a cached terminal / ``absent``
    result.
    """
    return json.dumps(
        {
            "cancelled": False,
            "cancel_requested": True,
            "cancel_confirmed": False,
            "best_effort": True,
            "task_id": task_id,
            "status": status,
            "message": (
                "Hard-stop failed; the native worker may still be running. "
                "Cleanup is not confirmed."
            ),
        }
    )


async def _native_child_pane_alive(task_id: str, wrapper_label: str | None) -> bool:
    """Probe whether a failed native child's pane still answers.

    ``failed`` does not say whether the harness process is still resident: a
    required-terminal exit fails the entry after the process died, while a
    harness-side failure can leave the pane alive. A failed entry earns a
    hard-stop only when its registered pane is verifiably alive; a dead pane
    is already gone, so the cached terminal failure is the truthful answer.
    A later ``stop_session`` 503 is *not* used as a gone signal — that status
    means the kill attempt failed (see :func:`_unconfirmed_hard_stop_result`).

    The probe reads this runner's terminal registry, which sees the child's
    pane only because sub-agent sessions run co-located on the parent's
    runner. If that ever changes, this returns ``False`` and a live failed
    child degrades to the cached status instead of a hard-stop.
    """
    from omnigent.runner.native.interrupt import native_agent_for_cancel
    from omnigent.runtime import get_terminal_registry

    agent = native_agent_for_cancel(wrapper_label)
    if agent is None:
        return False
    try:
        instance = get_terminal_registry().get(task_id, agent.terminal_name, "main")
    except RuntimeError:
        return False
    if instance is None:
        return False
    try:
        return await instance.is_alive()
    except (OSError, RuntimeError):
        return False


async def _post_session_stop(
    server_client: httpx.AsyncClient, task_id: str
) -> tuple[int | None, str | None]:
    """Hard-stop one stop-capable native child through the server.

    :returns: ``(status_code, error)``. ``error`` is ``None`` on 2xx.
        Transport failures use ``status_code is None``.
    """
    try:
        resp = await server_client.post(
            f"{_session_url(task_id)}/events",
            json={"type": "stop_session", "data": {}},
            timeout=30.0,
        )
    except (httpx.HTTPError, ValueError) as exc:
        return None, f"Error: sys_cancel_task stop_session failed: {type(exc).__name__}: {exc}"
    if resp.status_code >= 400:
        return resp.status_code, (
            f"Error: sys_cancel_task stop_session returned {resp.status_code}: {resp.text[:200]}"
        )
    return resp.status_code, None


async def _cancel_evicted_native_subagent(
    task_id: str,
    *,
    conversation_id: str,
    server_client: httpx.AsyncClient | None,
) -> str:
    """Stop an owned stop-capable native child after its work entry was evicted.

    Ownership is still verified against the snapshot's ``parent_session_id``
    and the wrapper must name a harness with a runner-side hard-stop — an
    evicted entry means the parent no longer knows the child's state, so
    trusting the caller's task id alone could stop someone else's session.
    """
    from omnigent.runner.native.interrupt import (
        is_native_subagent_wrapper_label,
        native_cancel_capability,
        subagent_mirror_not_stopped_payload,
    )

    if server_client is None:
        return "Error: sys_cancel_task requires server access for sub-agent tasks"
    try:
        resp = await _get_session_metadata(server_client, task_id, timeout=10.0)
    except (httpx.HTTPError, ValueError) as exc:
        return f"Error: sys_cancel_task lookup failed: {type(exc).__name__}: {exc}"
    if resp.status_code != 200:
        return f"Error: no in-flight task with task_id {task_id}"
    snapshot = resp.json()
    labels = snapshot.get("labels") if isinstance(snapshot, dict) else None
    wrapper = labels.get(_SESSION_WRAPPER_LABEL_KEY) if isinstance(labels, dict) else None
    if (
        not isinstance(snapshot, dict)
        or snapshot.get("parent_session_id") != conversation_id
        or not isinstance(wrapper, str)
    ):
        return f"Error: no in-flight task with task_id {task_id}"
    if is_native_subagent_wrapper_label(wrapper) and not await _native_child_pane_alive(
        task_id, wrapper
    ):
        snapshot_status = snapshot.get("status")
        status = (
            snapshot_status if isinstance(snapshot_status, str) and snapshot_status else "running"
        )
        return json.dumps(
            subagent_mirror_not_stopped_payload(
                task_id,
                status=status,
                wrapper_label=wrapper,
            )
        )
    if native_cancel_capability(wrapper) != "stop":
        return f"Error: no in-flight task with task_id {task_id}"
    # A 503 is a failed kill, not proof the pane is gone. Report an explicit
    # unconfirmed result rather than ``absent`` / a cached terminal status.
    status_code, stop_error = await _post_session_stop(server_client, task_id)
    if stop_error is not None:
        if status_code == 503:
            return _unconfirmed_hard_stop_result(task_id, status="unknown")
        return stop_error
    return json.dumps({"cancelled": True, "task_id": task_id, "status": "cancelled"})


async def _cancel_subagent_task(
    args: _JsonObject,
    *,
    conversation_id: str | None,
    server_client: httpx.AsyncClient | None,
) -> str:
    """
    Cancel a descendant session subtree through the server's subtree-cancel route.

    Always delegates to ``POST /v1/sessions/{task_id}/subtree-cancel`` carrying
    ``AGENT_SESSION_HEADER`` so server-side authorization and durable operation
    state are authoritative — never short-circuiting on runner-local cached status
    or pane-less mirror checks.
    """
    from omnigent.runner import subagent_work as _subagent_work

    task_id = args.get("task_id") or args.get("handle_id")
    if not task_id:
        return 'Error: sys_cancel_task requires "task_id"'
    if conversation_id is None:
        return "Error: sys_cancel_task requires conversation_id"
    if server_client is None:
        return "Error: sys_cancel_task requires server access for sub-agent tasks"

    target_id = str(task_id)
    try:
        resp = await _post_subtree_cancel(
            server_client,
            target_id,
            caller_session_id=conversation_id,
        )
    except (httpx.HTTPError, ValueError) as exc:
        return f"Error: sys_cancel_task subtree-cancel failed: {type(exc).__name__}: {exc}"

    if resp.status_code in (403, 404):
        return f"Error: no in-flight task with task_id {target_id}"
    if resp.status_code >= 400:
        if resp.status_code == 503:
            return _unconfirmed_hard_stop_result(target_id, status="unknown")
        return (
            f"Error: sys_cancel_task subtree-cancel returned {resp.status_code}: {resp.text[:200]}"
        )

    payload: _JsonObject = {}
    with contextlib.suppress(ValueError):
        parsed = resp.json()
        if isinstance(parsed, dict):
            payload = parsed

    op_state = payload.get("state")
    unconfirmed = payload.get("unconfirmed")
    not_stoppable = payload.get("not_stoppable")
    not_stoppable_details = payload.get("not_stoppable_details")
    targets = payload.get("targets")
    generation = payload.get("generation")
    legacy = bool(payload.get("legacy"))

    entry = _subagent_work.get_subagent_work(target_id)
    if op_state == "completed":
        if entry is not None:
            entry.cancellation_confirmed = True
            if entry.status in ("launching", "launch_unconfirmed", "running", "waiting"):
                entry.status = "cancelled"
        result: _JsonObject = {
            "cancelled": True,
            "cancel_confirmed": True,
            "task_id": target_id,
            "status": "cancelled",
        }
        if generation is not None:
            result["generation"] = generation
        if isinstance(targets, dict):
            result["targets"] = targets
        if legacy:
            result["legacy"] = True
        return json.dumps(result)

    if op_state == "active":
        result = {
            "cancelled": False,
            "cancel_requested": True,
            "cancel_confirmed": False,
            "in_progress": True,
            "task_id": target_id,
            "status": "in_progress",
            "message": (
                "Subtree cancellation is in progress; remaining targets will be retried "
                "until confirmed."
            ),
        }
        if generation is not None:
            result["generation"] = generation
        if isinstance(targets, dict):
            result["targets"] = targets
        return json.dumps(result)

    # Partial outcome (some targets unconfirmed or not_stoppable).
    result = {
        "cancelled": False,
        "cancel_requested": True,
        "cancel_confirmed": False,
        "partial": True,
        "task_id": target_id,
        "status": "partial",
        "unconfirmed": unconfirmed if isinstance(unconfirmed, list) else [],
        "not_stoppable": not_stoppable if isinstance(not_stoppable, list) else [],
    }
    if isinstance(not_stoppable_details, list) and not_stoppable_details:
        result["not_stoppable_details"] = not_stoppable_details
        if any(
            isinstance(d, dict) and d.get("session_id") == target_id for d in not_stoppable_details
        ):
            result["stop_route"] = "parent_session_interrupt"
    if generation is not None:
        result["generation"] = generation
    if isinstance(targets, dict):
        result["targets"] = targets
    if legacy:
        result["legacy"] = True
    return json.dumps(result)


def _inject_orchestrator_skills(
    skills: list[SkillSpec],
    agent_spec: AgentSpec | None,
) -> list[SkillSpec]:
    """
    Auto-inject built-in platform skills for every omnigent agent.

    The ``build-omnigent`` skill teaches the LLM how to author valid
    agent configs. Every agent on the platform should have access to it
    — whether it declares ``tools.agents`` or not — so that any
    ``omnigent claude`` user can author and launch new agents. The
    skill is injected from the canonical source at
    ``omnigent/onboarding/agent/skills/build-omnigent/`` when not
    already present in the bundled set.

    :param skills: The agent's current skill list (bundled +
        potentially others); mutated in-place and returned.
    :param agent_spec: The session's AgentSpec (unused after the gate
        removal; retained for call-site compatibility).
    :returns: The (possibly augmented) skill list.
    """
    del agent_spec  # no longer gated; inject unconditionally
    existing_names = {getattr(s, "name", None) for s in skills}
    if "build-omnigent" in existing_names:
        return skills
    from omnigent.spec.parser import _discover_skills

    onboarding_skills_dir = (
        Path(__file__).resolve().parent.parent / "onboarding" / "agent" / "skills"
    )
    if not onboarding_skills_dir.is_dir():
        return skills
    for spec in _discover_skills(onboarding_skills_dir, skipped=[]):
        if spec.name == "build-omnigent":
            skills.append(spec)
            break
    return skills


def session_skill_registry(
    spec: AgentSpec,
    harness: str | None,
    cwd: Path | None,
    bundle_workdir: Path | None,
    *,
    workflows_enabled: bool = False,
) -> list[SkillSpec]:
    """The session's full skill registry — what ``load_skill`` may load.

    :param spec: The session's resolved agent spec.
    :param harness: The session's effective harness, or ``None`` for the
        spec's declared harness.
    :param cwd: The session's runtime cwd, or ``None``.
    :param bundle_workdir: The materialized bundle workdir, or ``None``.
    :param workflows_enabled: Whether the server enables workflow skills.
    :returns: Bundled, host and enabled framework skills, deduped.
    """
    from omnigent.spec.skill_sources import (
        resolve_session_skill_registry,
        session_skill_roots,
    )

    skills = _inject_orchestrator_skills(list(spec.skills), spec)
    return resolve_session_skill_registry(
        dataclasses.replace(spec, skills=skills),
        session_skill_roots(cwd, bundle_workdir),
        bundle_workdir,
        harness=harness,
        workflows_enabled=workflows_enabled,
    )


def _execute_skill_tool(
    tool_name: str,
    args: _JsonObject,
    *,
    agent_spec: AgentSpec | None,
    runner_workspace: Path | None,
    bundle_workdir: Path | None = None,
    effective_harness: str | None = None,
    workflows_enabled: bool = False,
) -> str:
    """
    Runner-local handler for ``load_skill`` and ``read_skill_file``.

    Both tools are built from one registry — with a spec, the session
    registry for the effective harness including enabled workflow skills;
    without one, the spec-less bundled
    plus host-scope discovery — so anything ``load_skill`` can load,
    ``read_skill_file`` can read.

    :param tool_name: ``"load_skill"`` or ``"read_skill_file"``.
    :param args: Parsed JSON arguments from the LLM.
    :param agent_spec: The session's AgentSpec, or ``None``/a partial
        stand-in for the spec-less path.
    :param runner_workspace: The session's runtime cwd — the registry's
        first root and the spec-less discovery root.
    :param bundle_workdir: The session's bundle workdir (the registry's
        second root), or ``None``.
    :param effective_harness: The harness the session actually runs, when
        the caller knows it; ``None`` falls back to the spec's declaration.
    :param workflows_enabled: Whether the server enables workflow skills; the
        others, such as ``space``, follow the spec's tool groups.
    :returns: Tool output string.
    """
    from omnigent.spec.types import AgentSpec as _AgentSpec
    from omnigent.tools.builtins.load_skill import LoadSkillTool
    from omnigent.tools.builtins.read_skill_file import ReadSkillFileTool

    if not isinstance(agent_spec, _AgentSpec):
        bundled_skills = list(getattr(agent_spec, "skills", None) or [])
        skills_filter = getattr(agent_spec, "skills_filter", "all")
        # Auto-inject the build-omnigent skill for agents that opt into the
        # orchestration surface (tools.agents). This teaches the LLM how to
        # author valid agent configs via sys_os_write without requiring the
        # agent's own bundle to ship a skills/ directory.
        bundled_skills = _inject_orchestrator_skills(bundled_skills, agent_spec)
        load_tool = LoadSkillTool(
            bundled_skills,
            agent_root=runner_workspace,
            skills_filter=skills_filter,
        )
    else:
        registry = session_skill_registry(
            agent_spec,
            _effective_harness_name(agent_spec, effective_harness),
            runner_workspace,
            bundle_workdir,
            workflows_enabled=workflows_enabled,
        )
        load_tool = LoadSkillTool(registry, discover_host=False)
    tool: Tool = load_tool if tool_name == "load_skill" else ReadSkillFileTool(load_tool.skills)

    arguments_json = json.dumps(args)
    from omnigent.tools.base import ToolContext

    ctx = ToolContext(task_id="", conversation_id="", agent_id="")
    return tool.invoke(arguments_json, ctx)
