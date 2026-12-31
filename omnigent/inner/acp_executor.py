"""AcpExecutor: drive *any* agent that speaks the Agent Client Protocol (ACP).

ACP (agentclientprotocol.com) is an open, editor-agnostic protocol: a JSON-RPC
2.0 conversation over newline-delimited JSON on a subprocess's stdin/stdout. Its
whole premise is that the *client* need not know which agent it drives — Goose
(``goose acp``), Qwen Code (``qwen --acp``), Gemini CLI
(``gemini --experimental-acp``), Zed's Claude Code bridge
(``@zed-industries/claude-code-acp``) and any in-house agent all speak the same
wire.

This executor is the **generic** counterpart to the vendor-specific
:class:`~omnigent.inner.goose_executor.GooseExecutor` /
:class:`~omnigent.inner.qwen_executor.QwenExecutor`: it spawns whatever command a
user configured (:class:`AcpAgentConfig.command`) and speaks ACP against it. The
handful of things those two hardcode become config knobs here:

* ``command``            — the argv to launch (``shlex``-split; never a shell).
* ``session_id_mode``    — ``"server"`` (agent assigns the id, Goose-style) or
                           ``"client"`` (we generate it, Qwen-style).
* ``send_model_in_session_new`` / ``model`` — send a non-standard ``model`` field
                           in ``session/new`` (Qwen accepts it; most agents take
                           the model from their own config / the command's flags).

Protocol flow (identical for every ACP agent):
  1. ``initialize``     — handshake; learn ``agentCapabilities`` (image support).
  2. ``session/new``    — create/adopt a session id + ``cwd`` + ``mcpServers``.
  3. ``session/prompt`` — send a user turn; consume streaming ``session/update``
     notifications (``agent_message_chunk``, ``agent_thought_chunk``,
     ``tool_call`` / ``tool_call_update``), answer any server-initiated
     ``session/request_permission`` / ``fs/*`` requests, then read the final
     response (``stopReason`` + optional ``usage``).
  4. Re-use the same session id for later turns (the agent retains context).

The agent runs its own agent loop, tool execution, context window and compaction
internally. This executor translates the ACP event stream into Omnigent
:class:`ExecutorEvent`s and routes the agent's permission requests through
Omnigent's TOOL_CALL policy + human-consent elicitation.

Vs. the Goose executor this generalizes, it additionally: renders the agent's
tool calls as Omnigent tool cards (``tool_call`` → ``ToolCallRequest``,
``tool_call_update`` → ``ToolCallComplete``), forwards reasoning
(``agent_thought_chunk`` → ``ReasoningChunk``), and honors interrupts via the ACP
``session/cancel`` notification.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import copy
import ctypes
import functools
import hashlib
import json
import logging
import math
import mimetypes
import operator
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
from asyncio import Event as _AsyncioEvent
from collections import deque
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol, TypeAlias
from urllib.parse import quote, unquote, urlparse

if TYPE_CHECKING:
    from omnigent.server.schemas import ElicitationRequestParams, ElicitationResult
    from omnigent.usage.ag_receipts import Launch

from omnigent._platform import IS_WINDOWS
from omnigent._windows_launcher import (
    merge_shim_env,
    merged_windows_path,
    resolve_windows_command_argv,
    split_command_argv,
    windows_short_path,
    windows_short_temp_dir,
)
from omnigent.acp_cli_harnesses import is_antigravity_acp_command
from omnigent.debug_logging import debug_event
from omnigent.inner import _proc
from omnigent.inner._acp_metadata import _META_INPUT_ITEM_ID
from omnigent.inner._acp_omnigent_mcp import OmnigentAcpMcp
from omnigent.inner.acp_extension import NO_ACP_EXTENSION, AcpExtension
from omnigent.inner.acp_subagents import SubAgentActivity, SubAgentStart, read_subagent_events
from omnigent.inner.agent_env import clean_agent_env, declared_passthrough
from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec
from omnigent.inner.executor import (
    CompactionComplete,
    CompactionStarted,
    EnqueuedContent,
    Executor,
    ExecutorConfig,
    ExecutorError,
    ExecutorEvent,
    InjectionDeliveryAmbiguous,
    Message,
    ReasoningChunk,
    SessionAutoTitle,
    SessionModeChanged,
    SessionModelChanged,
    SubAgentCompleted,
    SubAgentStarted,
    SubAgentToolCall,
    TextChunk,
    ToolCallComplete,
    ToolCallRequest,
    ToolCallStatus,
    ToolSpec,
    TurnCancelled,
    TurnComplete,
    describe_exception,
    executor_turn_context,
)
from omnigent.inner.os_env import OSEnvironment, create_os_environment
from omnigent.models.model_catalog_store import (
    binary_identity,
    fingerprint_of,
    read_catalog,
    write_catalog,
)
from omnigent.onboarding.acp_auth import (
    DEFAULT_ACP_INIT_TIMEOUT_S,
    classify_permission_options,
)
from omnigent.process_logging import current_process_log_path, display_log_path
from omnigent.router_refusal import (
    ROUTER_QUOTA_EXHAUSTED_CODE,
    parse_ag_third_party_quota,
)
from omnigent.runner.identity import OMNIGENT_SESSION_ID_ENV_VAR
from omnigent.runtime.content_resolver import MAX_ATTACHMENT_UPLOAD_BYTES
from omnigent.runtime.tool_call_deadline import pause_tool_call_deadline
from omnigent.tools.exposure import CALL_TOOL, SEARCH_TOOL, unwrap_meta_call

from .sandbox import (
    HarnessSandboxPreparationError,
    HarnessSandboxValidationError,
    harness_sandbox_preparation,
    validate_harness_sandbox,
)

logger = logging.getLogger(__name__)

ACP_CANCEL_GRACE_SECONDS = 1.0
_ACP_TERMINATION_TIMEOUT_SECONDS = 5.0
_ACP_CLEANUP_HEADROOM_SECONDS = 1.0
_ACP_RELAY_APPROVAL_TIMEOUT_SECONDS = 24 * 60 * 60
ACP_REAP_TIMEOUT_SECONDS = (
    ACP_CANCEL_GRACE_SECONDS + _ACP_TERMINATION_TIMEOUT_SECONDS + _ACP_CLEANUP_HEADROOM_SECONDS
)


def _abort_stdin(process: asyncio.subprocess.Process | None) -> None:
    stdin = getattr(process, "stdin", None)
    if stdin is not None and not stdin.is_closing():
        stdin.transport.abort()


# ACP's JSON-RPC schema is agent-owned and extensible; consumers narrow fields
# before use.
_AcpJsonObject: TypeAlias = dict[str, Any]  # type: ignore[explicit-any]


class _AcpToolCallError(ValueError):
    """A bridge wrapper was recognized but is invalid or outside the live catalog."""


class _PolicyVerdict(Protocol):
    action: str


_PolicyEvaluator: TypeAlias = Callable[[str, _AcpJsonObject], Awaitable[_PolicyVerdict]]
_ElicitationHandler: TypeAlias = Callable[[str, _AcpJsonObject], Awaitable[bool]]
# Choice-aware elicitation: offers the agent's own permission options and returns
# the chosen label (``None`` = declined). Optional; falls back to the yes/no form.
_ElicitationChoiceHandler: TypeAlias = Callable[
    [str, _AcpJsonObject, Sequence[str], str | None, bool], Awaitable[str | None]
]
_FormElicitationHandler: TypeAlias = Callable[
    [str, "ElicitationRequestParams"], Awaitable["ElicitationResult"]
]
_ToolExecutor: TypeAlias = Callable[[str, _AcpJsonObject], Awaitable[_AcpJsonObject]]

# ACP error code an agent maps to a filesystem "not found" (ENOENT) when a
# delegated ``fs/read_text_file`` misses — the reference ACP client lib special-
# cases exactly this code. Any other code surfaces raw.
_ACP_RESOURCE_NOT_FOUND_CODE = -32002

# ACP protocol constants (JSON-RPC 2.0 method names).
_AGENT_METHOD_INITIALIZE = "initialize"
_AGENT_METHOD_AUTHENTICATE = "authenticate"
_AGENT_METHOD_SESSION_NEW = "session/new"
_AGENT_METHOD_SESSION_CLOSE = "session/close"
_AGENT_METHOD_SESSION_RESUME = "session/resume"
_AGENT_METHOD_SESSION_LOAD = "session/load"
_AGENT_METHOD_SESSION_PROMPT = "session/prompt"
_ACP_SESSION_CLOSE_TIMEOUT_S = 10.0
_ACP_KEEP_WARM_PROMPT = "Reply with OK. Do not call any tools."
_ACP_KEEP_WARM_TIMEOUT_S = 60.0
# Browser/device-login method ids that cannot complete on a headless sandbox.
_ACP_INTERACTIVE_AUTH_METHODS = frozenset({"grok.com"})
# ACP error code an agent returns when a request requires ``authenticate``
# first (Grok Build's ``session/new`` uses it for "Authentication required").
_ACP_AUTH_REQUIRED_CODE = -32000

# Notification sent *from* the agent to the client (streaming progress).
_CLIENT_NOTIFICATION_SESSION_UPDATE = "session/update"
# Notification sent *from* the client to the agent to abort the current turn.
_CLIENT_NOTIFICATION_SESSION_CANCEL = "session/cancel"

# Server-initiated request methods (agent → client).
_AGENT_REQUEST_REQUEST_PERMISSION = "session/request_permission"

_AGY_ACP_COMMAND_FIELDS = {
    "CommandLine": str,
    "Cwd": str,
    "WaitMsBeforeAsync": int,
    "NotificationTimeoutSeconds": int,
    "toolSummary": str,
    "IsDaemon": bool,
    "RunPersistent": bool,
    "RequestedTerminalID": str,
}
_AGY_ACP_WRITE_TARGETS = frozenset({"Path", "TargetFile"})
_AGY_ACP_WRITE_FIELDS = frozenset({"Content", "Overwrite"})
_AGY_ACP_EDIT_FILE_FIELDS = frozenset({"Path", "Target", "Replacement"})
_ACP_KNOWN_TOOL_KINDS = frozenset({"execute", "read", "edit"})
_ACP_OMNIGENT_OS_KINDS = {
    "sys_os_shell": "execute",
    "sys_os_read": "read",
    "sys_os_write": "edit",
    "sys_os_edit": "edit",
}
_ACP_OMNIGENT_PREFIXES = ("mcp__omnigent__", "mcp_omnigent_", "omnigent__")
_ACP_TITLE_TOOL_RE = re.compile(r"^(?:Running|Run)\s+([A-Za-z0-9_.:-]+)\??$")
_ACP_TOOL_TOKEN_RE = re.compile(r"^[A-Za-z0-9_.:-]+$")
_ACP_GENERIC_TOOL_TITLES = frozenset({"tool", "other", "execute"})
_ACP_LOCAL_EXEC_TOOLS = frozenset(
    {"run_command", "bash", "powershell", "pwsh", "shell", "execute_command", "exec"}
)
_ACP_LOCAL_EDIT_TOOLS = frozenset(
    {
        "write",
        "write_file",
        "write_to_file",
        "edit",
        "edit_file",
        "replace",
        "replace_file_content",
        "multi_replace_file_content",
        "delete_file",
    }
)
_ACP_LOCAL_FILE_READ_TOOLS = frozenset({"read", "read_file", "view_file", "client_view_file"})
_ACP_LOCAL_GREP_TOOLS = frozenset({"grep_search", "code_search", "grep"})
_ACP_LOCAL_LIST_TOOLS = frozenset({"list_dir", "list_directory", "ls", "list_files"})
_ACP_LOCAL_FIND_TOOLS = frozenset({"find_by_name", "find", "glob"})
_ACP_LOCAL_READ_TOOLS = (
    _ACP_LOCAL_FILE_READ_TOOLS
    | _ACP_LOCAL_GREP_TOOLS
    | _ACP_LOCAL_LIST_TOOLS
    | _ACP_LOCAL_FIND_TOOLS
)
_ACP_OMNIGENT_BRIDGE_ONLY_TOOLS = frozenset(
    {
        "ask_user_async",
        "list_comments",
        "load_skill",
        "open_in_panel",
        "read_skill_file",
        "report_browser_outcome",
        "update_comment",
    }
)
_ACP_EDIT_ARG_KEYS = frozenset(
    {
        "CodeContent",
        "Content",
        "Edits",
        "NewText",
        "OldText",
        "Replacement",
        "ReplacementContent",
        "Target",
        "TargetContent",
        "content",
        "edits",
        "newText",
        "new_string",
        "oldText",
        "old_string",
    }
)
_ACP_MUTATING_KINDS = frozenset({"edit", "write", "delete", "move"})


@functools.lru_cache(maxsize=1)
def _shared_classifier_native_tools() -> frozenset[str]:
    """Return non-bridge tool names supported by ACP local adapters or permission_tiers."""
    from omnigent import permission_tiers as _pt

    shared = (
        set(_ACP_LOCAL_EXEC_TOOLS)
        | set(_ACP_LOCAL_EDIT_TOOLS)
        | set(_ACP_LOCAL_READ_TOOLS)
        | set(_pt._READ_PATH)
        | set(_pt._PI_OPTIONAL_READ_PATH)
        | set(_pt._EDIT_PATH)
        | set(_pt._EXEC_COMMAND)
        | set(_pt._READ_NO_PATH)
        | set(_pt._OPERATIONAL_TOOLS)
        | set(_pt._QUESTION_TOOLS)
        | set(_pt._CONTROL_TOOLS)
        | set(_pt._AGY_ACTIONS)
        | set(_pt._AGY_UNCHECKABLE)
        | {"update_steps", "call_mcp_tool", "tool_search", "read_url_content"}
    )
    return frozenset(
        name.lower()
        for name in shared
        if not name.startswith(("sys_", "browser_"))
        and name not in _ACP_OMNIGENT_BRIDGE_ONLY_TOOLS
    )


# toolSummary is display metadata shared by agy tools.
_AGY_ACP_SHELL_FIELDS = (_AGY_ACP_COMMAND_FIELDS.keys() - {"toolSummary"}) | {"Cwd"}
_AGY_ACP_READ_CONFLICT_FIELDS = (
    _AGY_ACP_SHELL_FIELDS
    | _AGY_ACP_WRITE_TARGETS
    | _AGY_ACP_WRITE_FIELDS
    | {"Edits", "Target", "Replacement"}
)
_AGY_ACP_READ_FILE_FIELDS = {
    "Path": str,
    "StartLine": int,
    "EndLine": int,
    "ByteOffset": int,
    "toolSummary": str,
}
_AGY_ACP_READ_PATH_CONFLICT_FIELDS = _AGY_ACP_READ_CONFLICT_FIELDS - {"Path"}

_AGY_READ_FILE_MAX_BYTES = 64 * 1024
_AGY_READ_FILE_MAX_SCAN_BYTES = 2 * 1024 * 1024
_AGY_MISSING_READ_BODY = (
    "Antigravity did not return file contents, and Omnigent could not recover them "
    "from the authorized workspace."
)
_AGY_QUESTION_TEXT_LIMIT = 8_000
_AGY_QUESTION_LABEL_LIMIT = 512
_AGY_TOOL_NAME_MAP: Mapping[str, str] = {
    "run_command": "shell",
    "read_file": "read",
    "view_file": "read",
    "client_view_file": "read",
    "write_file": "write",
    "write_to_file": "write",
    "edit_file": "edit",
    "replace_file_content": "edit",
    "multi_replace_file_content": "edit",
    "list_dir": "list",
    "list_directory": "list",
    "grep_search": "grep",
    "code_search": "grep",
    "find_by_name": "glob",
    "search_web": "web_search",
    "read_url_content": "web_read",
}
_AGY_READ_TOOLS = frozenset({"read_file", "view_file", "client_view_file"})
_AGY_NON_FILE_READ_TOOLS = frozenset(
    {"list_dir", "list_directory", "grep_search", "code_search", "find_by_name"}
)
_AGY_EMPTY_OUTPUT_TOOLS = frozenset(
    {"manage_task", "update_steps", "enter_plan_mode", "exit_plan_mode"}
)
_AGY_TITLE_TOOL_RE = re.compile(r"^(?:Running|Run)\s+([A-Za-z0-9_]+)\??$")
_AGY_WINDOWS_DRIVE_PATH_RE = re.compile(r"^[A-Za-z]:[/\\]")
_AGY_WINDOWS_LEADING_SLASH_RE = re.compile(r"^/([A-Za-z]:[/\\].*)$")

# session/update.update.sessionUpdate discriminator values we map.
_UPDATE_AGENT_MESSAGE_CHUNK = "agent_message_chunk"
_UPDATE_AGENT_THOUGHT_CHUNK = "agent_thought_chunk"
_UPDATE_TOOL_CALL = "tool_call"
_UPDATE_TOOL_CALL_UPDATE = "tool_call_update"
_UPDATE_USAGE = "usage_update"
_UPDATE_CONFIG_OPTION = "config_option_update"
_UPDATE_AVAILABLE_COMMANDS = "available_commands_update"
_UPDATE_COMPACTION = "compaction_update"
_UPDATE_COMPACTION_SUMMARY_CHUNK = "compaction_summary_chunk"
_UPDATE_SESSION_INFO = "session_info_update"

# Hybrid ACP file delivery threshold (matches agent-shell): small UTF-8 text files
# under 100 KiB embed as ``resource`` when ``promptCapabilities.embeddedContext`` is
# true; larger, binary, or non-embedded files send ``resource_link``.
_EMBEDDED_RESOURCE_MAX_BYTES = 100 * 1024
_COMPACT_COMMANDS_WAIT_SECONDS = 0.25
_ATTACHED_FILE_MARKER_RE = re.compile(r"\[Attached(?: file)?:\s*([^\]\r\n]+?)\]")
_ATTACHED_LINE_RANGE_RE = re.compile(r"^(.*):(\d+)-(\d+)$")
_TEXT_APPLICATION_MIME_TYPES = frozenset(
    {
        "application/graphql",
        "application/javascript",
        "application/json",
        "application/ld+json",
        "application/sql",
        "application/toml",
        "application/typescript",
        "application/x-javascript",
        "application/x-sh",
        "application/x-yaml",
        "application/xhtml+xml",
        "application/xml",
        "application/yaml",
    }
)
_EXTRA_TEXT_MIME_BY_SUFFIX: dict[str, str] = {
    ".cjs": "text/javascript",
    ".go": "text/x-go",
    ".jsx": "text/javascript",
    ".log": "text/plain",
    ".md": "text/markdown",
    ".mjs": "text/javascript",
    ".py": "text/x-python",
    ".rs": "text/x-rust",
    ".sh": "text/x-shellscript",
    ".sql": "text/x-sql",
    ".toml": "application/toml",
    ".ts": "text/typescript",
    ".tsx": "text/typescript",
    ".yaml": "application/yaml",
    ".yml": "application/yaml",
}

# ACP ``session/set_config_option`` — the standard warm-switch method. The
# option id for the model, and the param name the agent expects (``configId``,
# not ``optionId``).
_AGENT_METHOD_SET_CONFIG_OPTION = "session/set_config_option"
_CONFIG_OPTION_MODEL = "model"

# ACP ``session/set_model`` — the model-selection API an agent advertises by
# returning a ``models`` object from ``session/new`` (``availableModels`` plus
# ``currentModelId``) instead of exposing a ``model`` config option. Cline speaks
# this shape and never sends ``config_option_update``, so an agent selected this
# way is unreachable through ``session/set_config_option`` alone.
_AGENT_METHOD_SET_MODEL = "session/set_model"

# ACP tool-call lifecycle statuses (the terminal ones close a tool card).
_TOOL_STATUS_IN_PROGRESS = "in_progress"
_TOOL_STATUS_COMPLETED = "completed"
_TOOL_STATUS_FAILED = "failed"
_TOOL_STATUS_CANCELLED = "cancelled"
_TOOL_STATUS_PAUSED = "paused"
_INACTIVE_TOOL_STATUSES = frozenset(
    {
        _TOOL_STATUS_COMPLETED,
        _TOOL_STATUS_FAILED,
        _TOOL_STATUS_CANCELLED,
        _TOOL_STATUS_PAUSED,
    }
)
_INACTIVE_SUBAGENT_STATES = frozenset({"idle", "completed", "failed", "cancelled"})

# ACP agents can stay silent while a tool runs. Only an explicit setting
# enables a prompt idle deadline. Invalid settings fail at startup.
_PROMPT_TIMEOUT_ENV = "HARNESS_ACP_PROMPT_TIMEOUT_S"
_PROMPT_TIMEOUT_ERR = f"{_PROMPT_TIMEOUT_ENV} must be a positive finite number of seconds"
_RAW_PROMPT_TIMEOUT = os.environ.get(_PROMPT_TIMEOUT_ENV)
_PROMPT_TIMEOUT_SECONDS: float | None = None
if _RAW_PROMPT_TIMEOUT is not None:
    try:
        _PROMPT_TIMEOUT_SECONDS = float(_RAW_PROMPT_TIMEOUT)
    except ValueError as exc:
        raise ValueError(_PROMPT_TIMEOUT_ERR) from exc
    if not math.isfinite(_PROMPT_TIMEOUT_SECONDS) or _PROMPT_TIMEOUT_SECONDS <= 0:
        raise ValueError(_PROMPT_TIMEOUT_ERR)

# When the prompt idle limit is enabled, a running tool gets at least an hour.
_RUNNING_TOOL_TIMEOUT_SECONDS = 3600.0
_ACP_IDLE_TRACE_LIMIT = 20
_ACP_TRACE_LABEL = re.compile(r"[A-Za-z0-9_.:/-]{1,128}")

# Upper bound for Antigravity background notification and post-prompt waits,
# matching the harness's one-hour idle window for running tools.
_AGY_BACKGROUND_WAIT_SECONDS = _RUNNING_TOOL_TIMEOUT_SECONDS
# Keep read-backfill policy checks bounded when the prompt idle limit is off.
_AGY_READ_BACKFILL_TIMEOUT_SECONDS = 300.0
# agy needs time to resume after its notification timer expires.
_AGY_NOTIFICATION_RESUME_GRACE_SECONDS = 10.0
# Quiet settle window after Antigravity background work clears, so a follow-up
# reply can arrive before the turn settles.
_AGY_BACKGROUND_SETTLE_GRACE_SECONDS = 3.0
# agy emits this model transport failure as an assistant message followed by end_turn.
_AGY_MODEL_NOT_FOUND = "NOT_FOUND (code 404): Requested entity was not found."


def _is_agy_third_party_quota_notice(text: str) -> bool:
    """Return whether an AG ACP warning chunk reports a third-party quota stop."""
    stripped = text.strip()
    return stripped.startswith("⚠") and parse_ag_third_party_quota(stripped) is not None


# Upper bound for sending a best-effort abort reply to a cancelled agent request.
_ABORT_REPLY_TIMEOUT_SECONDS = 1.0
# Upper bound for confirming an Antigravity concurrent ``session/prompt`` steer.
_ACP_STEER_CONFIRM_TIMEOUT_SECONDS = 5.0


def _accumulate_acp_usage(acc: dict[str, int], part: dict[str, Any] | None) -> None:
    """Sum numeric token counts from one ACP prompt result into *acc*."""
    if not part:
        return
    for key, value in part.items():
        if isinstance(value, int) and not isinstance(value, bool):
            acc[key] = acc.get(key, 0) + value


# Default deadline for each initial ACP handshake / session setup RPC.
_INIT_TIMEOUT_SECONDS = DEFAULT_ACP_INIT_TIMEOUT_S

# Agent stderr kept for diagnostics: how many trailing lines to retain, how many
# to quote in a turn error, and the per-line cap (a chatty CLI can emit one
# enormous line, and the error goes in a UI toast).
_STDERR_RING_LINES = 20
_STDERR_QUOTED_LINES = 5
_STDERR_LINE_LIMIT = 500
_STDERR_QUOTED_LIMIT = 1000

# ACP protocol version this executor targets (matches Goose 1.38 / Qwen).
_PROTOCOL_VERSION = 1


@dataclass(frozen=True)
class AcpAgentConfig:
    """Identity of the ACP agent this executor drives.

    :param command: The command to launch, e.g. ``"gemini --experimental-acp"``.
        Split with :func:`shlex.split` into an argv and exec'd directly (never
        via a shell), so quoting works but ``$VAR`` / pipes / redirects do not.
    :param name: Human label for logs / elicitation cards (e.g. ``"Gemini CLI"``).
    :param model: Optional model id, applied to the live session when a turn
        carries no per-turn pick — via ``session/set_model`` for agents that
        advertise a model catalog in ``session/new``, else via the ``model``
        session config option. With :attr:`send_model_in_session_new` it is
        also sent in ``session/new`` itself. Unset means the agent keeps the
        model from its own config or from flags in ``command``.
    :param session_id_mode: ``"server"`` — the agent assigns the session id and
        we adopt it (Goose); ``"client"`` — we generate the id and send it
        (Qwen). Defaults to ``"server"``, the ACP-idiomatic shape.
    :param send_model_in_session_new: Send a non-standard ``model`` field in
        ``session/new``. Off by default because a strict agent may reject unknown
        params; enable per-agent for Qwen-shaped agents that honor it.
    :param omnigent_mcp: Expose Omnigent's builtin tools to the agent via
        ``session/new.mcpServers`` (the shared ``serve-mcp`` relay). On by
        default; the global ``OMNIGENT_ACP_MCP=0`` kill switch also disables it.
    :param env_passthrough: Environment variable *names* this agent may read at
        spawn, e.g. ``("XAI_API_KEY",)``. The spawn env is deny-by-default and
        this executor drives an arbitrary agent, so it cannot infer the family
        the agent authenticates with — an agent that reads a variable must name
        it here, in ``os_env.sandbox.env_passthrough``, or in the host owner's
        ``OMNIGENT_RUNNER_ENV_PASSTHROUGH``. Names only; values come from the
        host environment.
    :param permission_mode: Omnigent permission stance, e.g. ``"auto"``
        (default) or ``"bypassPermissions"``. Only the latter changes anything:
        it skips the human approval card for a request no policy had an opinion
        on, matching claude-sdk's ``can_use_tool`` gate. Policy still runs in
        every mode, so a DENY still blocks and an explicit ASK still prompts.
    :param inject_system_prompt: Fold the Omnigent system prompt into the first
        ACP turn (ACP has no dedicated system-prompt field). On by default. Set
        to ``False`` for agents like Pi forks (``omp``) that fully own their own
        system prompt: those agents prepend Omnigent's text to the user message,
        which can confuse their internal Claude model into emitting XML tool-call
        fragments (``</function></tool_call>``) when there is no MCP relay
        backing the described tools. Disabling injection leaves the first turn as
        plain user content and lets the agent's own system prompt take effect
        unmodified. When ``omnigent_mcp`` is ``False`` and the agent manages its
        own context, setting this to ``False`` is strongly recommended.
    :param available_models: Curated model ids from the agent's explicitly bound
        provider (``HARNESS_ACP_MODEL_LIST``). Empty (the default) means nothing was
        curated: every model the agent accepts is allowed. When set, warm
        ``session/set_config_option`` switches to ids outside the list are
        withheld — the ACP counterpart of pi-native's ``enabledModels`` scoping
        (the vendor CLI owns its own picker, so the gate sits at the switch).
    :param env_unset: Environment variable *names* stripped from the spawn env
        handed to the vendor CLI (``HARNESS_ACP_ENV_UNSET``). Operator-declared:
        some CLIs activate built-in providers on the mere presence of a
        credential variable (any value), e.g. dummy tokens other harnesses
        project — scrubbing them keeps the CLI's own picker from bypassing the
        curated set. Applied on top of the deny-by-default allowlist, so a name
        can be both passed through and later removed deliberately. Empty (the
        default) means no scrubbing.
    :param default_model: Model to restore when a per-turn override is cleared.
        ``None`` preserves the launch-model fallback; an empty string uses the
        model originally reported by the ACP session.
    :param init_timeout_s: Shared deadline in seconds for handshake/session setup.
        Defaults to 180; slow-starting agents can request a longer deadline.
    """

    command: str
    name: str = "ACP agent"
    model: str | None = None
    session_id_mode: str = "server"
    send_model_in_session_new: bool = False
    omnigent_mcp: bool = True
    env_passthrough: tuple[str, ...] = ()
    permission_mode: str = "auto"
    host_permission_tier: bool = False
    inject_system_prompt: bool = True
    available_models: tuple[str, ...] = ()
    env_unset: tuple[str, ...] = ()
    default_model: str | None = None
    init_timeout_s: float = _INIT_TIMEOUT_SECONDS
    permission_concepts: Mapping[str, str] = field(default_factory=dict)


class _AcpModelSwitchError(RuntimeError):
    """A rejected model selection, before the ACP prompt is sent."""


class _AcpNewSessionRequired(_AcpModelSwitchError):
    """The host policy requires a new session for this existing-session change."""


class _AcpHostPolicyUnavailable(RuntimeError):
    """The host's AG session continuation policy could not be verified."""


class _AcpEffortSelectionError(RuntimeError):
    """An effort refusal or unconfirmed selection that retrying cannot resolve."""


class AcpLiveSettingsRejected(ValueError):
    """An ACP selection that the current session cannot apply."""


class AcpLiveModelRejected(AcpLiveSettingsRejected):
    """An ACP model selection that was refused or could not be confirmed."""


class _AcpSettingsUnconfirmed(RuntimeError):
    """A setter acknowledged the request without reporting the resulting value."""


@dataclass
class _AcpSettingsRecovery:
    settings: _AcpJsonObject
    effort_overridden: bool
    effort_override: str | None
    uncertain_field: str | None = None
    pending_rpc: asyncio.Future[_AcpJsonObject] | None = None
    ag_model_selected: bool = False


class _AcpRequestError(Exception):
    """A handler failure to return as a JSON-RPC error on a server request.

    Carries the JSON-RPC ``code`` / ``message`` so the dispatch in
    :meth:`AcpExecutor._respond_to_agent_request` can build the error reply
    without each handler assembling the wire envelope itself.
    """

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass
class _AcpPermissionTrace:
    tier_verdict: str = "unreported"
    once_offer: str = "unchecked"


def _is_daemon_tool_input(raw_input: object) -> bool:
    """True when an Antigravity tool input marks a long-lived daemon command."""
    if not isinstance(raw_input, dict):
        return False
    flag = raw_input.get("IsDaemon")
    return flag is True or (isinstance(flag, str) and flag.strip().lower() == "true")


def _agy_background_notification_window(
    update: _AcpJsonObject, title: str, raw_input: _AcpJsonObject, session_id: str
) -> float:
    """Bound the silent notification wait after agy closes a tool card."""
    if isinstance(update.get("rawInput"), dict):
        raw_input = update["rawInput"]
    if isinstance(raw_input.get("CommandLine"), str) and not _is_daemon_tool_input(raw_input):
        async_after = raw_input.get("WaitMsBeforeAsync")
        notify_after = raw_input.get("NotificationTimeoutSeconds")
        if (
            type(async_after) is int
            and async_after > 0
            and type(notify_after) is int
            and _PROMPT_TIMEOUT_SECONDS is not None
            and notify_after >= _PROMPT_TIMEOUT_SECONDS
        ):
            # Let agy resume after its notification timer, even if the shell already returned.
            return min(
                _AGY_BACKGROUND_WAIT_SECONDS,
                min(notify_after, _AGY_BACKGROUND_WAIT_SECONDS)
                + _AGY_NOTIFICATION_RESUME_GRACE_SECONDS,
            )
    if (
        title == "Run manage_task"
        and raw_input.get("Action") == "status"
        and not update.get("rawOutput")
        and not update.get("content")
    ):
        task_id = raw_input.get("TaskId")
        if isinstance(task_id, str) and re.fullmatch(
            r"task-[0-9]+", task_id.removeprefix(f"{session_id}/")
        ):
            # ACP omits the task state on this reply.
            return _AGY_BACKGROUND_WAIT_SECONDS
    return 0.0


def _format_wait_bound(seconds: float) -> str:
    if seconds >= 60 and seconds % 60 == 0:
        minutes = int(seconds // 60)
        return f"{minutes} minute" if minutes == 1 else f"{minutes} minutes"
    return f"{seconds:g}s"


def _notify_turn_progress() -> None:
    """Refresh the harness scaffold's idle watchdog on silent tool progress."""
    ctx = executor_turn_context.get()
    reset = getattr(ctx, "_reset_idle_watchdog", None)
    if callable(reset):
        reset()


def _prompt_response_error_message(response: object) -> str | None:
    """Return an error message when a JSON-RPC prompt response has an error or invalid shape."""
    if not isinstance(response, dict):
        return "Malformed ACP prompt response"
    if "error" in response:
        err = response["error"]
        if isinstance(err, dict):
            msg = err.get("message")
            return str(msg) if msg else "Unknown ACP error"
        return str(err) if err not in (None, "") else "Unknown ACP error"
    return None


_UNSET_PROMPT_ID: Any = object()


def _prompt_fut_is_terminal_abort(fut: asyncio.Future[_AcpJsonObject] | None) -> bool:
    """Return True when a resolved prompt future ended in error or non-end_turn stop."""
    if fut is None or not fut.done():
        return False
    if fut.cancelled():
        return True
    try:
        response = fut.result()
    except Exception:  # noqa: BLE001
        return True
    if _prompt_response_error_message(response) is not None:
        return True
    result = response.get("result", {}) if isinstance(response, dict) else {}
    stop_reason = result.get("stopReason") if isinstance(result, dict) else None
    return stop_reason != "end_turn"


class _AgyBackgroundWork:
    """Track Antigravity non-daemon tools and subagents that outlive ``session/prompt``."""

    def __init__(self, root_session_id: str) -> None:
        self._root = root_session_id
        self._live: dict[str, set[str]] = {}
        self._children: dict[str, set[str]] = {}
        self._daemon_tools: set[tuple[str, str]] = set()
        self._denied_tools: set[tuple[str, str]] = set()

    def is_known_session(self, session_id: object) -> bool:
        if session_id is None:
            return True
        if not isinstance(session_id, str) or not session_id:
            return False
        if session_id == self._root:
            return True
        seen: set[str] = set()
        stack = [self._root]
        while stack:
            current = stack.pop()
            if current in seen:
                continue
            seen.add(current)
            children = self._children.get(current, ())
            if session_id in children:
                return True
            stack.extend(children)
        return False

    def observe(self, session_id: object, update: _AcpJsonObject) -> None:
        """Update live background state from one ``session/update`` notification."""
        if not self.is_known_session(session_id):
            return
        sid = self._root if session_id is None else str(session_id)
        kind = update.get("sessionUpdate")
        if kind == "subagent_update":
            child_id = update.get("sessionId")
            if isinstance(child_id, str) and child_id:
                if child_id != sid:
                    self._children.setdefault(sid, set()).add(child_id)
                state = update.get("state")
                if isinstance(state, dict) and isinstance(state.get("state"), str):
                    active = state["state"] not in _INACTIVE_SUBAGENT_STATES
                    self._set(sid, f"subagent:{child_id}", active)
            return
        if kind in (_UPDATE_TOOL_CALL, _UPDATE_TOOL_CALL_UPDATE):
            call_id = update.get("toolCallId")
            if not isinstance(call_id, str) or not call_id:
                return
            key = (sid, call_id)
            if _is_daemon_tool_input(update.get("rawInput")):
                self._daemon_tools.add(key)
                self._set(sid, f"tool:{call_id}", False)
                return
            if key in self._daemon_tools:
                return
            status = update.get("status")
            if key in self._denied_tools:
                if status == _TOOL_STATUS_IN_PROGRESS:
                    self._denied_tools.discard(key)
                else:
                    return
            if kind == _UPDATE_TOOL_CALL or isinstance(status, str):
                # A call waiting for approval is not running in the background.
                self._set(
                    sid,
                    f"tool:{call_id}",
                    isinstance(status, str)
                    and status != "pending"
                    and status not in _INACTIVE_TOOL_STATUSES,
                )

    def drop_tool(self, session_id: object, call_id: str) -> None:
        """Remove a tool call that was denied or cancelled before running."""
        sid = session_id if isinstance(session_id, str) and session_id else self._root
        self._denied_tools.add((sid, call_id))
        self._set(sid, f"tool:{call_id}", False)

    def has_live(self, session_id: str | None = None, _seen: set[str] | None = None) -> bool:
        sid = self._root if session_id is None else session_id
        seen = set() if _seen is None else _seen
        if sid in seen:
            return False
        seen.add(sid)
        if self._live.get(sid):
            return True
        return any(self.has_live(child, seen) for child in self._children.get(sid, ()))

    def live_keys(self, session_id: str | None = None, _seen: set[str] | None = None) -> list[str]:
        sid = self._root if session_id is None else session_id
        seen = set() if _seen is None else _seen
        if sid in seen:
            return []
        seen.add(sid)
        out = sorted(self._live.get(sid, ()))
        for child in sorted(self._children.get(sid, ())):
            out.extend(self.live_keys(child, seen))
        return out

    def _set(self, session_id: str, item: str, active: bool) -> None:
        if active:
            self._live.setdefault(session_id, set()).add(item)
        else:
            items = self._live.get(session_id)
            if items is not None:
                items.discard(item)
                if not items:
                    self._live.pop(session_id, None)


def _same_json_value(left: object, right: object) -> bool:
    """Compare ACP values without treating booleans and numbers as interchangeable."""
    if type(left) is not type(right):
        return False
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(
            _same_json_value(value, right[key]) for key, value in left.items()
        )
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(
            _same_json_value(a, b) for a, b in zip(left, right, strict=True)
        )
    return left == right


def _same_agy_windows_edit_arguments(request: object, observed: object) -> bool:
    """Match edit_file inputs that differ only in Windows path spelling."""
    if not isinstance(request, dict) or not isinstance(observed, dict):
        return False
    if request.keys() != _AGY_ACP_EDIT_FILE_FIELDS or observed.keys() != _AGY_ACP_EDIT_FILE_FIELDS:
        return False
    request_path, observed_path = request["Path"], observed["Path"]
    if not (
        isinstance(request_path, str)
        and isinstance(observed_path, str)
        and _AGY_WINDOWS_DRIVE_PATH_RE.match(request_path)
        and _AGY_WINDOWS_DRIVE_PATH_RE.match(observed_path)
    ):
        return False
    return (
        request_path[0].upper() == observed_path[0].upper()
        and request_path[2:].replace("\\", "/") == observed_path[2:].replace("\\", "/")
        and _same_json_value(request["Target"], observed["Target"])
        and _same_json_value(request["Replacement"], observed["Replacement"])
    )


def _bound_agy_text(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return f"{text[: limit - 3]}..."


def _parse_agy_file_uri(value: str) -> str | None:
    """Parse a local ``file://`` URI to a local path, or None if remote or malformed."""
    try:
        parsed = urlparse(value)
    except ValueError:
        return None
    if parsed.netloc not in ("", "localhost"):
        return None
    decoded = unquote(parsed.path)
    match = _AGY_WINDOWS_LEADING_SLASH_RE.match(decoded)
    return match.group(1) if match else decoded


def _normalize_agy_path(value: str) -> str:
    """Normalize AG file:// URIs and Windows leading-slash drive paths to local paths."""
    if value.lower().startswith("file://"):
        parsed_path = _parse_agy_file_uri(value)
        return parsed_path if parsed_path is not None else value
    match = _AGY_WINDOWS_LEADING_SLASH_RE.match(value)
    return match.group(1) if match else value


def _extract_agy_location_path(locations: object) -> str | None:
    if not isinstance(locations, list):
        return None
    for entry in locations:
        if isinstance(entry, dict):
            path = entry.get("path")
            if isinstance(path, str) and path:
                return _normalize_agy_path(path)
    return None


def _resolve_agy_tool_name(
    update: _AcpJsonObject, raw_input: _AcpJsonObject, locations: object
) -> tuple[str, str]:
    """Resolve an AG ACP tool update to ``(canonical_name, raw_name)``."""
    raw_name_val = update.get("name")
    title_val = update.get("title")
    raw_name = raw_name_val.strip() if isinstance(raw_name_val, str) else ""
    if not raw_name and isinstance(title_val, str):
        title_stripped = title_val.strip()
        title_match = _AGY_TITLE_TOOL_RE.match(title_stripped)
        if title_match:
            raw_name = title_match.group(1)
        elif title_stripped in _AGY_TOOL_NAME_MAP:
            raw_name = title_stripped
    if raw_name in _AGY_TOOL_NAME_MAP:
        return _AGY_TOOL_NAME_MAP[raw_name], raw_name

    kind = update.get("kind")
    keys = raw_input.keys()
    has_command = any(
        isinstance(raw_input.get(k), str) and raw_input[k]
        for k in ("CommandLine", "command_line", "commandLine", "command")
    )
    has_path = (
        any(
            isinstance(raw_input.get(k), str) and raw_input[k]
            for k in (
                "Path",
                "AbsolutePath",
                "absolute_path",
                "TargetFile",
                "file_path",
                "path",
            )
        )
        or _extract_agy_location_path(locations) is not None
    )
    if kind == "execute" or has_command:
        return "shell", raw_name or "run_command"
    if kind == "read" and has_path and raw_name not in _AGY_NON_FILE_READ_TOOLS:
        return "read", raw_name or "read_file"
    if kind == "edit":
        if keys & {"TargetContent", "ReplacementContent", "Target", "Replacement", "Edits"}:
            return "edit", raw_name or "edit_file"
        if keys & {"Content", "CodeContent"}:
            return "write", raw_name or "write_file"
        if has_path:
            return "edit", raw_name or "edit_file"

    fallback = raw_name or str(update.get("title") or kind or "tool")
    return fallback, raw_name


def _normalize_agy_edits(raw_edits: object) -> list[_AcpJsonObject] | None:
    if not isinstance(raw_edits, list):
        return None
    normalized: list[_AcpJsonObject] = []
    for entry in raw_edits:
        if not isinstance(entry, dict):
            return None
        old_text = entry.get("TargetContent")
        if not isinstance(old_text, str):
            old_text = entry.get("Target")
        new_text = entry.get("ReplacementContent")
        if not isinstance(new_text, str):
            new_text = entry.get("Replacement")
        if not isinstance(old_text, str) or not isinstance(new_text, str):
            return None
        item: _AcpJsonObject = {"oldText": old_text, "newText": new_text}
        if entry.get("ReplaceAll") is True or entry.get("replaceAll") is True:
            item["replaceAll"] = True
        normalized.append(item)
    return normalized


def _normalize_agy_tool_args(
    raw_input: _AcpJsonObject, locations: object, *, tool_name: str
) -> _AcpJsonObject:
    """Normalize AG PascalCase / vendor tool arguments to Omnigent's shared lowercase keys."""
    out: _AcpJsonObject = dict(raw_input)

    def _alias(
        canonical: str,
        aliases: tuple[str, ...],
        *,
        transform: Callable[[str], str] | None = None,
        allow_empty: bool = False,
    ) -> None:
        if canonical in out:
            if transform is not None and isinstance(out[canonical], str):
                out[canonical] = transform(out[canonical])
            return
        for key in aliases:
            value = out.get(key)
            if isinstance(value, str) and (allow_empty or value):
                out.pop(key, None)
                out[canonical] = transform(value) if transform is not None else value
                return

    _alias("command", ("CommandLine", "command_line", "commandLine"))
    _alias("cwd", ("Cwd", "WorkingDirectory", "working_dir", "workingDir"))
    _alias(
        "path",
        (
            "Path",
            "AbsolutePath",
            "absolute_path",
            "TargetFile",
            "file_path",
            "DirectoryPath",
            "SearchPath",
            "SearchDirectory",
        ),
        transform=_normalize_agy_path,
    )
    if "path" not in out:
        loc_path = _extract_agy_location_path(locations)
        if loc_path is not None:
            out["path"] = loc_path
    _alias("content", ("Content", "CodeContent"), allow_empty=True)
    _alias("oldText", ("TargetContent", "Target"), allow_empty=True)
    _alias("newText", ("ReplacementContent", "Replacement"), allow_empty=True)
    if "edits" not in out and "Edits" in out:
        normalized_edits = _normalize_agy_edits(out["Edits"])
        if normalized_edits is not None:
            out.pop("Edits", None)
            out["edits"] = normalized_edits
    _alias("pattern", ("Pattern",))
    if tool_name in ("grep", "glob"):
        _alias("pattern", ("Query",))
    else:
        _alias("query", ("Query",))
    _alias("url", ("Url",))
    return out


def _normalize_agy_tool_output(update: _AcpJsonObject, *, is_shell: bool, tool_name: str) -> Any:  # type: ignore[explicit-any]
    """Normalize AG ACP tool completion payload without altering structured ACP content."""
    content = update.get("content")
    if content:
        return content
    raw_output = update.get("rawOutput")
    if isinstance(raw_output, dict):
        text: str | None = None
        for key in ("combinedOutput", "combined_output", "output"):
            val = raw_output.get(key)
            if isinstance(val, str):
                text = val
                break
        exit_code: int | None = None
        for key in ("exitCode", "exit_code"):
            val = raw_output.get(key)
            if type(val) is int:
                exit_code = val
                break
        if is_shell and (text is not None or exit_code is not None):
            body = text or ""
            if exit_code is not None and exit_code != 0:
                suffix = f"[exit code: {exit_code}]"
                return f"{body.rstrip(chr(10))}\n{suffix}" if body else suffix
            return body
        cleaned = dict(raw_output)
        combined = cleaned.get("combinedOutput")
        if not isinstance(combined, str):
            combined = cleaned.get("combined_output")
        if isinstance(combined, str):
            for dup_key in ("formatted_output", "formattedOutput"):
                if cleaned.get(dup_key) == combined:
                    cleaned.pop(dup_key, None)
        if isinstance(cleaned.get("imagePath"), str):
            cleaned["imagePath"] = _normalize_agy_path(cleaned["imagePath"])
        return cleaned
    if raw_output is None and tool_name in _AGY_EMPTY_OUTPUT_TOOLS:
        return ""
    return raw_output


def _agy_read_body_missing(result: object) -> bool:
    if result in (None, "", [], {}):
        return True
    if not isinstance(result, list):
        return False
    return all(
        isinstance(block, dict)
        and block.get("type") == "content"
        and isinstance(content := block.get("content"), dict)
        and content.get("type") == "text"
        and content.get("text") == ""
        for block in result
    )


def _is_agy_file_read(raw_name: str, kind: object, raw_input: _AcpJsonObject) -> bool:
    if raw_name in _AGY_READ_TOOLS:
        return True
    if raw_name in _AGY_NON_FILE_READ_TOOLS:
        return False
    if kind != "read":
        return False
    return any(
        isinstance(raw_input.get(key), str) and raw_input[key]
        for key in ("Path", "AbsolutePath", "absolute_path", "file_path", "path")
    )


def _decode_utf8_prefix(data: bytes, *, truncated: bool) -> str | None:
    if b"\x00" in data:
        return None
    if not truncated:
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            return None
    for trim in range(4):
        end = len(data) - trim
        if end < 0:
            break
        try:
            return data[:end].decode("utf-8")
        except UnicodeDecodeError:
            continue
    return None


def _normalize_windows_kernel_path(resolved: str) -> str:
    if resolved.startswith("\\\\?\\UNC\\"):
        resolved = "\\\\" + resolved[8:]
    elif resolved.startswith("\\\\?\\"):
        resolved = resolved[4:]
    return os.path.normcase(os.path.normpath(resolved))


def _windows_final_handle_path_raw(handle: int) -> str | None:
    """Query the kernel final path for an open Windows OS handle without re-resolving by name."""
    if not IS_WINDOWS:
        return None
    try:
        import ctypes

        windll = getattr(ctypes, "windll", None)
        if windll is None:
            return None
        get_final = windll.kernel32.GetFinalPathNameByHandleW
        get_final.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32]
        get_final.restype = ctypes.c_uint32
        buf_size = get_final(handle, None, 0, 0)
        if buf_size == 0:
            return None
        buf = ctypes.create_unicode_buffer(buf_size)
        written = get_final(handle, buf, buf_size, 0)
        if written == 0 or written >= buf_size:
            return None
        return _normalize_windows_kernel_path(buf.value)
    except (OSError, ValueError, AttributeError):
        return None


def _windows_final_handle_path(fd: int) -> str | None:
    """Resolve the final kernel path of an open Windows fd without re-resolving by name."""
    if not IS_WINDOWS:
        return None
    try:
        import msvcrt

        get_osfhandle = getattr(msvcrt, "get_osfhandle", None)
        if get_osfhandle is None:
            return None
        return _windows_final_handle_path_raw(get_osfhandle(fd))
    except (OSError, ValueError, AttributeError):
        return None


def _open_windows_workspace_handle(cwd: str) -> int | None:
    """Open a shareable Windows directory handle for the workspace root, or None."""
    if not IS_WINDOWS:
        return None
    try:
        import ctypes

        windll = getattr(ctypes, "windll", None)
        if windll is None:
            return None
        create_file = windll.kernel32.CreateFileW
        create_file.argtypes = [
            ctypes.c_wchar_p,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_void_p,
        ]
        create_file.restype = ctypes.c_void_p
        invalid_handle = ctypes.c_void_p(-1).value
        handle = create_file(cwd, 0, 7, None, 3, 0x02000000, None)
        if not handle or handle == invalid_handle:
            return None
        return int(handle)
    except (OSError, ValueError, AttributeError):
        return None


def _close_windows_handle(handle: int) -> None:
    if not IS_WINDOWS:
        return
    try:
        import ctypes

        windll = getattr(ctypes, "windll", None)
        if windll is not None:
            windll.kernel32.CloseHandle(handle)
    except (OSError, ValueError, AttributeError):
        pass


def _windows_workspace_root_norm(cwd: str) -> str | None:
    """Resolve the Windows workspace root directly via an open directory handle."""
    handle = _open_windows_workspace_handle(cwd)
    if handle is None:
        return None
    try:
        return _windows_final_handle_path_raw(handle)
    finally:
        _close_windows_handle(handle)


class _WinByHandleFileInfo(ctypes.Structure):
    _fields_ = [
        ("dwFileAttributes", ctypes.c_uint32),
        ("ftCreationTimeLow", ctypes.c_uint32),
        ("ftCreationTimeHigh", ctypes.c_uint32),
        ("ftLastAccessTimeLow", ctypes.c_uint32),
        ("ftLastAccessTimeHigh", ctypes.c_uint32),
        ("ftLastWriteTimeLow", ctypes.c_uint32),
        ("ftLastWriteTimeHigh", ctypes.c_uint32),
        ("dwVolumeSerialNumber", ctypes.c_uint32),
        ("nFileSizeHigh", ctypes.c_uint32),
        ("nFileSizeLow", ctypes.c_uint32),
        ("nNumberOfLinks", ctypes.c_uint32),
        ("nFileIndexHigh", ctypes.c_uint32),
        ("nFileIndexLow", ctypes.c_uint32),
    ]


_WIN_BY_HANDLE_FILE_INFO_PTR = ctypes.POINTER(_WinByHandleFileInfo)
_WIN_DIR_PIN_ACCESS = 0x00000001 | 0x00000080  # FILE_LIST_DIRECTORY | FILE_READ_ATTRIBUTES


def _open_windows_pinned_dir_handle(path: str) -> int | None:
    """Open a non-reparse Windows directory handle that blocks concurrent delete/rename."""
    if not IS_WINDOWS:
        return None
    try:
        windll = getattr(ctypes, "windll", None)
        if windll is None:
            return None
        create_file = windll.kernel32.CreateFileW
        create_file.argtypes = [
            ctypes.c_wchar_p,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_void_p,
        ]
        create_file.restype = ctypes.c_void_p
        invalid_handle = ctypes.c_void_p(-1).value
        # Request share-checked FILE_LIST_DIRECTORY | FILE_READ_ATTRIBUTES without
        # FILE_SHARE_DELETE (dwShareMode=3) so NTFS blocks concurrent rename/delete while open;
        # FILE_FLAG_OPEN_REPARSE_POINT avoids traversing junctions or directory symlinks.
        flags = 0x02000000 | 0x00200000
        handle = create_file(path, _WIN_DIR_PIN_ACCESS, 3, None, 3, flags, None)
        if not handle or handle == invalid_handle:
            return None
        handle_int = int(handle)

        try:
            get_info = windll.kernel32.GetFileInformationByHandle
            get_info.argtypes = [ctypes.c_void_p, _WIN_BY_HANDLE_FILE_INFO_PTR]
            get_info.restype = ctypes.c_int
            info = _WinByHandleFileInfo()
            if not get_info(handle_int, ctypes.byref(info)):
                _close_windows_handle(handle_int)
                return None
            attrs = info.dwFileAttributes
            # Require FILE_ATTRIBUTE_DIRECTORY (0x10) and reject FILE_ATTRIBUTE_REPARSE_POINT.
            if not (attrs & 0x10) or (attrs & 0x400):
                _close_windows_handle(handle_int)
                return None
            return handle_int
        except Exception:
            _close_windows_handle(handle_int)
            raise
    except (OSError, ValueError, AttributeError):
        return None


@dataclass(frozen=True)
class _AgyReadSpec:
    perm_name: str
    norm_path: str
    policy_args: _AcpJsonObject
    start_line: int | None
    end_line: int | None
    byte_offset: int


_AGY_READ_PATH_KEYS = ("Path", "AbsolutePath", "absolute_path", "file_path", "path")


def _extract_agy_read_spec(raw_input: _AcpJsonObject, locations: object) -> _AgyReadSpec | None:
    """Validate and extract one unambiguous read target and range for policy and disk backfill."""
    present_path_keys = [
        key for key in _AGY_READ_PATH_KEYS if key in raw_input and raw_input[key] is not None
    ]
    if len(present_path_keys) > 1:
        return None

    perm_name = "read_file"
    raw_path: str | None = None
    if len(present_path_keys) == 1:
        key = present_path_keys[0]
        val = raw_input[key]
        if not isinstance(val, str) or not val:
            return None
        raw_path = val
        if key == "AbsolutePath":
            perm_name = "view_file"
    else:
        if isinstance(locations, list):
            loc_paths = [
                entry.get("path")
                for entry in locations
                if isinstance(entry, dict) and isinstance(entry.get("path"), str) and entry["path"]
            ]
            if len(loc_paths) == 1:
                raw_path = loc_paths[0]
    if not raw_path or "\x00" in raw_path:
        return None
    if raw_path.lower().startswith("file://"):
        norm_path = _parse_agy_file_uri(raw_path)
        if not norm_path:
            return None
    else:
        norm_path = _normalize_agy_path(raw_path)
    if "\x00" in norm_path:
        return None

    start_line: int | None = None
    end_line: int | None = None
    byte_offset = 0
    if "StartLine" in raw_input and raw_input["StartLine"] is not None:
        val = raw_input["StartLine"]
        if type(val) is not int or val < 1:
            return None
        start_line = val
    if "EndLine" in raw_input and raw_input["EndLine"] is not None:
        val = raw_input["EndLine"]
        if type(val) is not int or val < 1:
            return None
        end_line = val
    if start_line is not None and end_line is not None and end_line < start_line:
        return None
    if start_line is None and end_line is None:
        if "line" in raw_input and raw_input["line"] is not None:
            val = raw_input["line"]
            if type(val) is not int or val < 1:
                return None
            start_line = val
        if "limit" in raw_input and raw_input["limit"] is not None:
            val = raw_input["limit"]
            if type(val) is not int or val < 1:
                return None
            base = start_line if start_line is not None else 1
            end_line = base + val - 1
    if "ByteOffset" in raw_input and raw_input["ByteOffset"] is not None:
        val = raw_input["ByteOffset"]
        if type(val) is not int or val < 0:
            return None
        byte_offset = val

    path_field = "AbsolutePath" if perm_name == "view_file" else "Path"
    policy_args: _AcpJsonObject = {path_field: norm_path}
    if start_line is not None:
        policy_args["StartLine"] = start_line
    if end_line is not None:
        policy_args["EndLine"] = end_line
    if byte_offset:
        policy_args["ByteOffset"] = byte_offset
    return _AgyReadSpec(
        perm_name=perm_name,
        norm_path=norm_path,
        policy_args=policy_args,
        start_line=start_line,
        end_line=end_line,
        byte_offset=byte_offset,
    )


def _open_workspace_regular_file_with_path(
    cwd: str,
    norm_path: str,
    *,
    workspace_fd: int | None = None,
    workspace_win_handle: int | None = None,
    workspace_real: str | None = None,
    require_anchor: bool = False,
) -> tuple[int, Path] | None:
    """Open a workspace-contained regular file once and return ``(fd, resolved_path)``."""
    if "\x00" in norm_path or "\x00" in cwd:
        return None
    try:
        cwd_real = (
            Path(workspace_real) if workspace_real is not None else Path(os.path.realpath(cwd))
        )
        candidate = Path(norm_path) if os.path.isabs(norm_path) else cwd_real / norm_path
        target_real = Path(os.path.realpath(candidate))
        if not target_real.is_relative_to(cwd_real):
            return None
        rel_parts = target_real.relative_to(cwd_real).parts
        if not rel_parts:
            return None
    except (OSError, ValueError):
        return None

    o_cloexec = getattr(os, "O_CLOEXEC", 0)
    o_nonblock = getattr(os, "O_NONBLOCK", 0)
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    o_directory = getattr(os, "O_DIRECTORY", 0)
    o_binary = getattr(os, "O_BINARY", 0)

    if o_nofollow and o_directory and os.open in os.supports_dir_fd:
        if workspace_fd is None and require_anchor:
            return None
        own_root = workspace_fd is None
        dir_fd = -1
        try:
            if workspace_fd is not None:
                dir_fd = workspace_fd
            else:
                dir_fd = os.open(cwd_real, os.O_RDONLY | o_directory | o_cloexec)
            for segment in rel_parts[:-1]:
                next_fd = os.open(
                    segment, os.O_RDONLY | o_directory | o_nofollow | o_cloexec, dir_fd=dir_fd
                )
                if dir_fd != workspace_fd:
                    os.close(dir_fd)
                dir_fd = next_fd
            fd = os.open(
                rel_parts[-1],
                os.O_RDONLY | o_nonblock | o_nofollow | o_cloexec | o_binary,
                dir_fd=dir_fd,
            )
        except (OSError, ValueError):
            return None
        finally:
            if dir_fd != -1 and (own_root or dir_fd != workspace_fd):
                with contextlib.suppress(OSError):
                    os.close(dir_fd)
    else:
        if IS_WINDOWS and workspace_win_handle is None and require_anchor:
            return None
        try:
            fd = os.open(target_real, os.O_RDONLY | o_nonblock | o_nofollow | o_cloexec | o_binary)
        except (OSError, ValueError):
            return None
        if IS_WINDOWS:
            root_norm = (
                _windows_final_handle_path_raw(workspace_win_handle)
                if workspace_win_handle is not None
                else _windows_workspace_root_norm(cwd)
            )
            final_norm = _windows_final_handle_path(fd)
            if (
                root_norm is None
                or final_norm is None
                or not final_norm.startswith(root_norm.rstrip("\\/") + os.sep)
            ):
                with contextlib.suppress(OSError):
                    os.close(fd)
                return None

    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            os.close(fd)
            return None
    except OSError:
        with contextlib.suppress(OSError):
            os.close(fd)
        return None
    return fd, target_real


def _open_workspace_regular_file(
    cwd: str,
    norm_path: str,
    *,
    workspace_fd: int | None = None,
    workspace_win_handle: int | None = None,
    workspace_real: str | None = None,
    require_anchor: bool = False,
) -> int | None:
    """Open a workspace-contained regular file anchored to the workspace directory."""
    opened = _open_workspace_regular_file_with_path(
        cwd,
        norm_path,
        workspace_fd=workspace_fd,
        workspace_win_handle=workspace_win_handle,
        workspace_real=workspace_real,
        require_anchor=require_anchor,
    )
    return opened[0] if opened is not None else None


def _read_agy_file_body(
    cwd: str,
    raw_input: _AcpJsonObject,
    locations: object,
    *,
    spec: _AgyReadSpec | None = None,
    workspace_fd: int | None = None,
    workspace_win_handle: int | None = None,
    workspace_real: str | None = None,
    require_anchor: bool = False,
) -> str | None:
    """Safely read a workspace-contained UTF-8 text file for AG ACP read_file backfill."""
    read_spec = spec if spec is not None else _extract_agy_read_spec(raw_input, locations)
    if read_spec is None:
        return None
    start_line = read_spec.start_line
    end_line = read_spec.end_line
    byte_offset = read_spec.byte_offset

    fd = _open_workspace_regular_file(
        cwd,
        read_spec.norm_path,
        workspace_fd=workspace_fd,
        workspace_win_handle=workspace_win_handle,
        workspace_real=workspace_real,
        require_anchor=require_anchor,
    )
    if fd is None:
        return None

    try:
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            collected = bytearray()
            scanned = 0
            skipped_range_bytes = 0
            truncated = False
            first_line = start_line or 1
            line_no = 0
            at_line_start = True
            while True:
                raw_line = handle.readline(_AGY_READ_FILE_MAX_BYTES + 1)
                if not raw_line:
                    break
                if b"\x00" in raw_line:
                    return None
                scanned += len(raw_line)
                if scanned > _AGY_READ_FILE_MAX_SCAN_BYTES:
                    truncated = True
                    break
                if at_line_start:
                    line_no += 1
                at_line_start = raw_line.endswith(b"\n")
                if line_no < first_line:
                    continue
                if end_line is not None and line_no > end_line:
                    break
                chunk = raw_line
                if skipped_range_bytes < byte_offset:
                    remaining_skip = byte_offset - skipped_range_bytes
                    if len(chunk) <= remaining_skip:
                        skipped_range_bytes += len(chunk)
                        continue
                    chunk = chunk[remaining_skip:]
                    skipped_range_bytes = byte_offset
                remaining_budget = _AGY_READ_FILE_MAX_BYTES - len(collected)
                if len(chunk) > remaining_budget:
                    collected.extend(chunk[:remaining_budget])
                    truncated = True
                    break
                collected.extend(chunk)
                if len(collected) >= _AGY_READ_FILE_MAX_BYTES:
                    if not at_line_start or end_line is None or line_no < end_line:
                        if handle.read(1):
                            truncated = True
                    break
    except OSError:
        if fd != -1:
            with contextlib.suppress(OSError):
                os.close(fd)
        return None

    decoded = _decode_utf8_prefix(bytes(collected), truncated=truncated)
    if decoded is None:
        return None
    return f"{decoded}\n...[truncated]" if truncated else decoded


def _looks_like_missing_file(message: str) -> bool:
    """Heuristic: does an os_env error message indicate a missing path?

    The os_env helper returns failures as ``{"error": "<str>"}`` rather than
    typed exceptions, so the message text is the only signal that a read missed
    because the file is absent. Used to map onto the ENOENT code so the model
    sees "file not found".
    """
    lowered = message.lower()
    return (
        "no such file" in lowered
        or "errno 2" in lowered
        or "not found" in lowered
        or "does not exist" in lowered
    )


def _inline_text_file_data(file_data: object) -> str:
    """Decode a text ``input_file`` ``file_data`` data URI into inline text.

    ``input_file`` blocks may carry a ``data:<mime>;base64,<payload>`` URI. Text
    files are decoded so the model sees their content; binary files (PDF, images)
    can't be inlined and return ``""``. A bare, non-data-URI string is treated as
    already-inline text.
    """
    if not isinstance(file_data, str) or not file_data:
        return ""
    if not file_data.startswith("data:"):
        return file_data if len(file_data.encode("utf-8")) < _EMBEDDED_RESOURCE_MAX_BYTES else ""
    parsed = _parse_file_data_uri(file_data, max_bytes=_EMBEDDED_RESOURCE_MAX_BYTES)
    if parsed is None:
        return ""
    mime, raw = parsed
    if not mime.startswith("text/"):
        return ""
    return raw.decode("utf-8", errors="replace")


def _parse_image_data_uri(data_uri: object) -> tuple[str, str] | None:
    """Split an ``image/*`` ``data:`` URI into ``(mime_type, base64_payload)``.

    Returns ``None`` for anything that isn't an inline ``image/*`` data URI
    (external URLs are never fetched — SSRF).
    """
    if not isinstance(data_uri, str) or not data_uri.startswith("data:"):
        return None
    try:
        meta, payload = data_uri.split(",", 1)
    except ValueError:
        return None
    mime = meta.split(";")[0].replace("data:", "")
    if not mime.startswith("image/") or not payload:
        return None
    return mime, payload


def _parse_file_data_uri(
    data_uri: object, *, max_bytes: int | None = None
) -> tuple[str, bytes] | None:
    """Decode a ``data:<mime>;base64,<payload>`` URI, checking *max_bytes* before decoding."""
    if not isinstance(data_uri, str) or not data_uri.startswith("data:"):
        return None
    try:
        meta, payload = data_uri.split(",", 1)
    except ValueError:
        return None
    meta_parts = meta[len("data:") :].split(";")
    mime = (meta_parts[0] or "application/octet-stream").strip().lower()
    is_base64 = any(part.strip().lower() == "base64" for part in meta_parts[1:])
    if max_bytes is not None:
        if is_base64:
            if len(payload) > max_bytes * 2 + 64:
                return None
            compact = "".join(payload.split())
            pad = 2 if compact.endswith("==") else 1 if compact.endswith("=") else 0
            estimated = (len(compact) // 4) * 3 - pad
            if estimated >= max_bytes:
                return None
            payload = compact
        elif len(payload) > max_bytes * 3:
            return None
    try:
        raw = base64.b64decode(payload) if is_base64 else unquote(payload).encode("utf-8")
    except Exception:  # noqa: BLE001
        return None
    if max_bytes is not None and len(raw) >= max_bytes:
        return None
    return mime, raw


def _is_text_mime_candidate(mime_type: str | None) -> bool:
    """True when *mime_type* is text-like or unknown (subject to UTF-8/NUL validation)."""
    if not mime_type:
        return True
    normalized = mime_type.split(";", 1)[0].strip().lower()
    if normalized.startswith("text/"):
        return True
    if normalized in _TEXT_APPLICATION_MIME_TYPES:
        return True
    return normalized.endswith(("+json", "+xml"))


def _guess_file_mime(path: Path) -> str:
    """Guess a file's MIME type with common source-code suffix fallbacks."""
    suffix = path.suffix.lower()
    if suffix in _EXTRA_TEXT_MIME_BY_SUFFIX:
        return _EXTRA_TEXT_MIME_BY_SUFFIX[suffix]
    guessed, _ = mimetypes.guess_type(str(path))
    return guessed or "application/octet-stream"


def _decode_text_bytes(raw: bytes) -> str | None:
    """Decode *raw* strictly as UTF-8 text without NUL bytes, else ``None``."""
    if b"\x00" in raw:
        return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _slice_line_range(text: str, start: int, end: int) -> str:
    """Return 1-indexed inclusive lines ``start..end`` from *text*."""
    if start < 1 or end < start:
        return text
    lines = text.splitlines(keepends=True)
    return "".join(lines[start - 1 : end])


def _read_fd_bounded(fd: int, max_bytes: int) -> bytes | None:
    """Read up to *max_bytes* bytes from an already-opened regular-file descriptor."""
    chunks: list[bytes] = []
    total = 0
    try:
        while total < max_bytes:
            chunk = os.read(fd, min(65536, max_bytes - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
    except OSError:
        return None
    return b"".join(chunks)


_INLINE_LINK_MATERIALIZE_MAX_BYTES = MAX_ATTACHMENT_UPLOAD_BYTES


def _is_reparse_or_symlink(path: Path) -> bool:
    """Return True when *path* is a symlink or Windows reparse point (fails closed on errors)."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    if stat.S_ISLNK(st.st_mode):
        return True
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    return bool(reparse_flag and (getattr(st, "st_file_attributes", 0) & reparse_flag))


def _require_non_reparse_dir(path: Path) -> bool:
    """Return True only when *path* is an existing real directory (not a symlink/reparse point)."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return False
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    if reparse_flag and (getattr(st, "st_file_attributes", 0) & reparse_flag):
        return False
    return stat.S_ISDIR(st.st_mode)


def _open_session_attachment_file(session_key: str, raw_path: str) -> tuple[int, Path] | None:
    """Open an already-materialized session attachment anchored to ``attachments_root()``."""
    if not session_key or not raw_path or "\x00" in raw_path:
        return None
    from omnigent.inner.native_attachments import attachments_root, session_attachment_dir

    root = attachments_root()
    session_dir = session_attachment_dir(session_key)
    try:
        rel = Path(raw_path).relative_to(session_dir)
    except ValueError:
        return None
    parts = rel.parts
    if len(parts) != 2 or any(not p or p in (".", "..") or "/" in p or "\\" in p for p in parts):
        return None
    file_id, local_name = parts
    validated_path = session_dir / file_id / local_name

    o_cloexec = getattr(os, "O_CLOEXEC", 0)
    o_nonblock = getattr(os, "O_NONBLOCK", 0)
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    o_directory = getattr(os, "O_DIRECTORY", 0)
    o_binary = getattr(os, "O_BINARY", 0)

    if o_nofollow and o_directory and os.open in os.supports_dir_fd:
        root_fd = session_fd = target_fd = -1
        try:
            root_fd = os.open(root, os.O_RDONLY | o_directory | o_nofollow | o_cloexec)
            session_fd = os.open(
                session_dir.name,
                os.O_RDONLY | o_directory | o_nofollow | o_cloexec,
                dir_fd=root_fd,
            )
            target_fd = os.open(
                file_id,
                os.O_RDONLY | o_directory | o_nofollow | o_cloexec,
                dir_fd=session_fd,
            )
            fd = os.open(
                local_name,
                os.O_RDONLY | o_nonblock | o_nofollow | o_cloexec | o_binary,
                dir_fd=target_fd,
            )
        except OSError:
            return None
        finally:
            for dir_fd in (target_fd, session_fd, root_fd):
                if dir_fd != -1:
                    with contextlib.suppress(OSError):
                        os.close(dir_fd)
    else:
        win_handles: list[int] = []
        root_norm: str | None = None
        try:
            if IS_WINDOWS:
                root_handle = _open_windows_pinned_dir_handle(str(root))
                if root_handle is None:
                    return None
                win_handles.append(root_handle)
                root_norm = _windows_final_handle_path_raw(root_handle)
                if root_norm is None:
                    return None
                session_handle = _open_windows_pinned_dir_handle(str(session_dir))
                if session_handle is None:
                    return None
                win_handles.append(session_handle)
                if _windows_final_handle_path_raw(session_handle) != os.path.normcase(
                    os.path.join(root_norm, session_dir.name)
                ):
                    return None
                target_dir_handle = _open_windows_pinned_dir_handle(str(session_dir / file_id))
                if target_dir_handle is None:
                    return None
                win_handles.append(target_dir_handle)
                if _windows_final_handle_path_raw(target_dir_handle) != os.path.normcase(
                    os.path.join(root_norm, session_dir.name, file_id)
                ):
                    return None
                if _is_reparse_or_symlink(validated_path):
                    return None
            elif (
                not _require_non_reparse_dir(root)
                or not _require_non_reparse_dir(session_dir)
                or not _require_non_reparse_dir(session_dir / file_id)
                or _is_reparse_or_symlink(validated_path)
            ):
                return None
            try:
                fd = os.open(
                    validated_path, os.O_RDONLY | o_nonblock | o_nofollow | o_cloexec | o_binary
                )
            except OSError:
                return None
            if IS_WINDOWS and root_norm is not None:
                final_norm = _windows_final_handle_path(fd)
                expected_norm = os.path.normcase(
                    os.path.join(root_norm, session_dir.name, file_id, local_name)
                )
                if final_norm is None or final_norm != expected_norm:
                    with contextlib.suppress(OSError):
                        os.close(fd)
                    return None
        finally:
            for handle in reversed(win_handles):
                _close_windows_handle(handle)

    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            os.close(fd)
            return None
    except OSError:
        with contextlib.suppress(OSError):
            os.close(fd)
        return None
    return fd, validated_path


def _materialize_inline_upload(session_key: str, filename: str, raw: bytes) -> Path | None:
    """Write an inline upload into session attachments anchored to ``attachments_root()``."""
    if not session_key or not raw or len(raw) > _INLINE_LINK_MATERIALIZE_MAX_BYTES:
        return None
    from omnigent.inner.native_attachments import (
        attachments_root,
        session_attachment_dir,
    )

    raw_base = Path(filename or "file").name
    safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", raw_base).strip(".") or "file"
    digest = hashlib.sha256(raw).hexdigest()[:16]
    file_id = f"acp-{digest}"
    root = attachments_root()
    session_dir = session_attachment_dir(session_key)
    target_path = session_dir / file_id / safe_name

    o_cloexec = getattr(os, "O_CLOEXEC", 0)
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    o_directory = getattr(os, "O_DIRECTORY", 0)
    o_binary = getattr(os, "O_BINARY", 0)

    try:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
    except OSError:
        return None

    if o_nofollow and o_directory and os.open in os.supports_dir_fd:
        root_fd = session_fd = target_fd = -1
        try:
            root_fd = os.open(root, os.O_RDONLY | o_directory | o_nofollow | o_cloexec)
            with contextlib.suppress(FileExistsError):
                os.mkdir(session_dir.name, mode=0o700, dir_fd=root_fd)
            session_fd = os.open(
                session_dir.name,
                os.O_RDONLY | o_directory | o_nofollow | o_cloexec,
                dir_fd=root_fd,
            )
            with contextlib.suppress(FileExistsError):
                os.mkdir(file_id, mode=0o700, dir_fd=session_fd)
            target_fd = os.open(
                file_id,
                os.O_RDONLY | o_directory | o_nofollow | o_cloexec,
                dir_fd=session_fd,
            )
            try:
                existing = os.stat(safe_name, dir_fd=target_fd, follow_symlinks=False)
            except FileNotFoundError:
                existing = None
            if existing is not None:
                if not stat.S_ISREG(existing.st_mode):
                    return None
                if existing.st_size == len(raw):
                    return target_path
            tmp_name = f".{safe_name}.{secrets.token_hex(4)}.tmp"
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | o_nofollow | o_cloexec | o_binary
            created = False
            published = False
            try:
                out_fd = os.open(tmp_name, flags, 0o600, dir_fd=target_fd)
                created = True
                try:
                    view = memoryview(raw)
                    written = 0
                    while written < len(raw):
                        written += os.write(out_fd, view[written:])
                finally:
                    os.close(out_fd)
                os.replace(tmp_name, safe_name, src_dir_fd=target_fd, dst_dir_fd=target_fd)
                published = True
                return target_path
            finally:
                if created and not published:
                    with contextlib.suppress(OSError):
                        os.unlink(tmp_name, dir_fd=target_fd)
        except OSError:
            return None
        finally:
            for dir_fd in (target_fd, session_fd, root_fd):
                if dir_fd != -1:
                    with contextlib.suppress(OSError):
                        os.close(dir_fd)
    win_handles: list[int] = []
    try:
        root_norm: str | None = None
        if IS_WINDOWS:
            root_handle = _open_windows_pinned_dir_handle(str(root))
            if root_handle is None:
                return None
            win_handles.append(root_handle)
            root_norm = _windows_final_handle_path_raw(root_handle)
            if root_norm is None:
                return None
        elif not _require_non_reparse_dir(root):
            return None
        with contextlib.suppress(FileExistsError):
            os.mkdir(session_dir, 0o700)
        if IS_WINDOWS and root_norm is not None:
            session_handle = _open_windows_pinned_dir_handle(str(session_dir))
            if session_handle is None:
                return None
            win_handles.append(session_handle)
            if _windows_final_handle_path_raw(session_handle) != os.path.normcase(
                os.path.join(root_norm, session_dir.name)
            ):
                return None
        elif not _require_non_reparse_dir(session_dir):
            return None
        target_dir = session_dir / file_id
        with contextlib.suppress(FileExistsError):
            os.mkdir(target_dir, 0o700)
        if IS_WINDOWS and root_norm is not None:
            target_dir_handle = _open_windows_pinned_dir_handle(str(target_dir))
            if target_dir_handle is None:
                return None
            win_handles.append(target_dir_handle)
            if _windows_final_handle_path_raw(target_dir_handle) != os.path.normcase(
                os.path.join(root_norm, session_dir.name, file_id)
            ):
                return None
        elif not _require_non_reparse_dir(target_dir):
            return None
        try:
            existing = os.lstat(target_path)
        except FileNotFoundError:
            existing = None
        if existing is not None:
            if _is_reparse_or_symlink(target_path) or not stat.S_ISREG(existing.st_mode):
                return None
            if existing.st_size == len(raw):
                return target_path
        tmp_path = target_dir / f".{safe_name}.{secrets.token_hex(4)}.tmp"
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | o_nofollow | o_cloexec | o_binary
        created = False
        published = False
        try:
            out_fd = os.open(tmp_path, flags, 0o600)
            created = True
            try:
                if IS_WINDOWS and root_norm is not None:
                    tmp_final = _windows_final_handle_path(out_fd)
                    expected_tmp = os.path.normcase(
                        os.path.join(root_norm, session_dir.name, file_id, tmp_path.name)
                    )
                    if tmp_final != expected_tmp:
                        return None
                view = memoryview(raw)
                written = 0
                while written < len(raw):
                    written += os.write(out_fd, view[written:])
            finally:
                os.close(out_fd)
            if _is_reparse_or_symlink(target_path):
                return None
            os.replace(tmp_path, target_path)
            published = True
            return target_path
        finally:
            if created and not published:
                with contextlib.suppress(OSError):
                    tmp_path.unlink()
    except OSError:
        return None
    finally:
        for handle in reversed(win_handles):
            _close_windows_handle(handle)


def _build_resource_or_link_from_fd(
    fd: int,
    validated_path: Path,
    *,
    line_range: tuple[int, int] | None,
    embedded_context: bool,
    seen: set[tuple[Path, tuple[int, int] | None]] | None = None,
) -> _AcpJsonObject | None:
    """Build an ACP ``resource`` or ``resource_link`` from an already-validated regular fd."""
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode):
        return None
    dedupe_key = (validated_path, line_range)
    if seen is not None:
        if dedupe_key in seen:
            return None
        seen.add(dedupe_key)
    size = int(st.st_size)
    mime_type = _guess_file_mime(validated_path)
    uri = validated_path.as_uri()
    if (
        embedded_context
        and size < _EMBEDDED_RESOURCE_MAX_BYTES
        and (_is_text_mime_candidate(mime_type) or mime_type == "application/octet-stream")
    ):
        raw = _read_fd_bounded(fd, _EMBEDDED_RESOURCE_MAX_BYTES)
        if raw is not None and len(raw) < _EMBEDDED_RESOURCE_MAX_BYTES:
            decoded = _decode_text_bytes(raw)
            if decoded is not None:
                text = (
                    _slice_line_range(decoded, line_range[0], line_range[1])
                    if line_range is not None
                    else decoded
                )
                return {
                    "type": "resource",
                    "resource": {
                        "uri": uri,
                        "mimeType": (
                            "text/plain" if mime_type == "application/octet-stream" else mime_type
                        ),
                        "text": text,
                    },
                }
    return {
        "type": "resource_link",
        "uri": uri,
        "name": validated_path.name,
        "mimeType": mime_type,
        "size": size,
    }


def _open_and_build_file_block(
    root_dir: str,
    raw_path: str,
    *,
    embedded_context: bool,
    seen: set[tuple[Path, tuple[int, int] | None]] | None = None,
    allow_line_range: bool = True,
    workspace_fd: int | None = None,
    workspace_win_handle: int | None = None,
    workspace_real: str | None = None,
) -> _AcpJsonObject | None:
    """Atomically open a root-contained regular file and build an ACP resource block."""
    cleaned = raw_path.strip()
    if not cleaned or cleaned.endswith(("/", "\\")):
        return None
    try:
        root_real = (
            Path(workspace_real)
            if workspace_real is not None
            else Path(os.path.realpath(root_dir))
        )
    except OSError:
        return None

    candidates: list[tuple[str, tuple[int, int] | None]] = [(cleaned, None)]
    if allow_line_range:
        match = _ATTACHED_LINE_RANGE_RE.match(cleaned)
        if match:
            path_part = match.group(1)
            start_line, end_line = int(match.group(2)), int(match.group(3))
            if path_part and start_line >= 1 and end_line >= start_line:
                candidates.append((path_part, (start_line, end_line)))

    for rel_str, line_range in candidates:
        opened = _open_workspace_regular_file_with_path(
            root_dir,
            rel_str,
            workspace_fd=workspace_fd,
            workspace_win_handle=workspace_win_handle,
            workspace_real=str(root_real),
        )
        if opened is None:
            continue
        fd, validated_path = opened
        try:
            return _build_resource_or_link_from_fd(
                fd,
                validated_path,
                line_range=line_range,
                embedded_context=embedded_context,
                seen=seen,
            )
        except OSError:
            continue
        finally:
            with contextlib.suppress(OSError):
                os.close(fd)
    return None


def _build_attached_marker_block(
    raw_path: str,
    *,
    cwd: str | None,
    allow_workspace_mentions: bool,
    session_key: str | None,
    embedded_context: bool,
    seen: set[tuple[Path, tuple[int, int] | None]] | None = None,
    workspace_fd: int | None = None,
    workspace_win_handle: int | None = None,
    workspace_real: str | None = None,
) -> _AcpJsonObject | None:
    """Resolve an ``[Attached: <path>]`` marker against session uploads or workspace."""
    cleaned = raw_path.strip()
    if session_key and cleaned and os.path.isabs(cleaned):
        opened = _open_session_attachment_file(session_key, cleaned)
        if opened is not None:
            fd, validated_path = opened
            try:
                return _build_resource_or_link_from_fd(
                    fd,
                    validated_path,
                    line_range=None,
                    embedded_context=embedded_context,
                    seen=seen,
                )
            except OSError:
                return None
            finally:
                with contextlib.suppress(OSError):
                    os.close(fd)
    if allow_workspace_mentions and cwd:
        return _open_and_build_file_block(
            cwd,
            cleaned,
            embedded_context=embedded_context,
            seen=seen,
            allow_line_range=True,
            workspace_fd=workspace_fd,
            workspace_win_handle=workspace_win_handle,
            workspace_real=workspace_real,
        )
    return None


def _extract_attached_file_blocks(
    text: str,
    *,
    cwd: str | None,
    allow_workspace_mentions: bool,
    session_key: str | None,
    embedded_context: bool,
    seen: set[tuple[Path, tuple[int, int] | None]],
    workspace_fd: int | None = None,
    workspace_win_handle: int | None = None,
    workspace_real: str | None = None,
) -> list[_AcpJsonObject]:
    """Turn ``[Attached: <path>]`` markers inside *text* into ACP resource blocks."""
    if not text or (not allow_workspace_mentions and not session_key):
        return []
    blocks: list[_AcpJsonObject] = []
    for match in _ATTACHED_FILE_MARKER_RE.finditer(text):
        block = _build_attached_marker_block(
            match.group(1),
            cwd=cwd,
            allow_workspace_mentions=allow_workspace_mentions,
            session_key=session_key,
            embedded_context=embedded_context,
            seen=seen,
            workspace_fd=workspace_fd,
            workspace_win_handle=workspace_win_handle,
            workspace_real=workspace_real,
        )
        if block is not None:
            blocks.append(block)
    return blocks


def _build_input_file_block(
    block: Mapping[str, object],
    *,
    embedded_context: bool,
    cwd: str | None,
    allow_workspace_mentions: bool,
    session_key: str | None,
    seen: set[tuple[Path, tuple[int, int] | None]],
    workspace_fd: int | None = None,
    workspace_win_handle: int | None = None,
    workspace_real: str | None = None,
) -> _AcpJsonObject | None:
    """Convert a Responses-API ``input_file`` block into an ACP resource or resource_link."""
    for path_key in ("file_path", "path"):
        raw_path = block.get(path_key)
        if isinstance(raw_path, str) and raw_path.strip():
            built = _build_attached_marker_block(
                raw_path,
                cwd=cwd,
                allow_workspace_mentions=allow_workspace_mentions or bool(cwd),
                session_key=session_key,
                embedded_context=embedded_context,
                seen=seen,
                workspace_fd=workspace_fd,
                workspace_win_handle=workspace_win_handle,
                workspace_real=workspace_real,
            )
            if built is not None:
                return built

    file_data = block.get("file_data")
    if not file_data:
        return None
    filename = block.get("filename") or block.get("file_id") or "file"
    name = str(filename)

    if embedded_context:
        parsed_small = _parse_file_data_uri(file_data, max_bytes=_EMBEDDED_RESOURCE_MAX_BYTES)
        if parsed_small is not None:
            mime_type, raw = parsed_small
            if mime_type == "application/octet-stream":
                guessed = _guess_file_mime(Path(name))
                if guessed != "application/octet-stream":
                    mime_type = guessed
            if _is_text_mime_candidate(mime_type) or mime_type == "application/octet-stream":
                decoded = _decode_text_bytes(raw)
                if decoded is not None:
                    return {
                        "type": "resource",
                        "resource": {
                            "uri": f"attachment:///{quote(Path(name).name)}",
                            "mimeType": (
                                "text/plain"
                                if mime_type == "application/octet-stream"
                                else mime_type
                            ),
                            "text": decoded,
                        },
                    }

    if session_key:
        parsed_link = _parse_file_data_uri(
            file_data, max_bytes=_INLINE_LINK_MATERIALIZE_MAX_BYTES + 1
        )
        if parsed_link is not None:
            mime_type, raw = parsed_link
            if mime_type == "application/octet-stream":
                guessed = _guess_file_mime(Path(name))
                if guessed != "application/octet-stream":
                    mime_type = guessed
            materialized = _materialize_inline_upload(session_key, name, raw)
            if materialized is not None:
                return {
                    "type": "resource_link",
                    "uri": materialized.as_uri(),
                    "name": materialized.name,
                    "mimeType": mime_type,
                    "size": len(raw),
                }
    return None


def _extract_compaction_text(value: object, *, strip: bool = True) -> str:
    """Extract text from an ACP v1 compaction summary (string, block, or block array)."""
    if isinstance(value, str):
        return value.strip() if strip else value
    if isinstance(value, dict):
        text = value.get("text")
        if not isinstance(text, str):
            return ""
        return text.strip() if strip else text
    if isinstance(value, list):
        parts: list[str] = []
        for item in value:
            if isinstance(item, str) and item:
                parts.append(item)
            elif isinstance(item, dict):
                text = item.get("text")
                if isinstance(text, str) and text:
                    parts.append(text)
        joined = "".join(parts)
        return joined.strip() if strip else joined
    return ""


def _extract_leading_slash_command(text: str) -> str | None:
    """Return the normalized leading slash command name (without ``/``), else ``None``."""
    stripped = text.lstrip()
    if not stripped.startswith("/"):
        return None
    token = stripped.split(None, 1)[0][1:].lower()
    return token or None


AGY_AUTO_COMPACT_OVERRIDE_ENV = "AGY_CLI_AUTO_COMPACT_OVERRIDE"
_AGY_COMPACT_MAX_LEN = 32
_AGY_COMPACT_PLAIN_RE = re.compile(r"^\d+$")
_AGY_COMPACT_SCALED_RE = re.compile(r"^(\d+(?:\.\d+)?)([kKmM])$")
_AGY_COMPACT_PCT_RE = re.compile(r"^(\d+(?:\.\d+)?)%$")


def parse_agy_auto_compact_override(
    raw: object,
    *,
    context_window: int | None = None,
) -> int | None:
    """Parse ``AGY_CLI_AUTO_COMPACT_OVERRIDE`` fail-soft into a positive token threshold.

    Accepts ``N``, ``NK``, ``NM`` (case-insensitive, decimal multipliers), or ``N%``
    of a positive ``context_window``. Returns ``None`` when unset or malformed.
    """
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text or len(text) > _AGY_COMPACT_MAX_LEN:
        return None
    window = context_window if type(context_window) is int and context_window > 0 else None
    value: int | None = None
    try:
        if _AGY_COMPACT_PLAIN_RE.fullmatch(text):
            value = int(text)
        elif scaled := _AGY_COMPACT_SCALED_RE.fullmatch(text):
            amount = Decimal(scaled.group(1))
            multiplier = Decimal(1_000) if scaled.group(2).lower() == "k" else Decimal(1_000_000)
            value = int(amount * multiplier)
        elif pct_match := _AGY_COMPACT_PCT_RE.fullmatch(text):
            if window is None:
                return None
            pct = Decimal(pct_match.group(1))
            if pct <= 0 or pct > 100:
                return None
            value = int(Decimal(window) * pct / Decimal(100))
    except (InvalidOperation, OverflowError, ValueError):
        return None
    if value is None or value <= 0:
        return None
    return min(value, window) if window is not None else value


@dataclass
class _CompactionTrack:
    """Per-``compactionId`` state accumulated during a turn."""

    started: bool = False
    completed: bool = False
    failed: bool = False
    summary_parts: list[str] = field(default_factory=list)


def _extract_compact_command(
    messages: Sequence[object],
    latest_user_idx: int | None,
    latest_text: str,
) -> str | None:
    """Return the trimmed ``/compact`` prompt when the latest user turn is a bare command."""
    stripped = latest_text.strip()
    if not stripped:
        return None
    first_token = stripped.split(None, 1)[0].lower()
    if first_token != "/compact":
        return None
    if latest_user_idx is not None and 0 <= latest_user_idx < len(messages):
        msg = messages[latest_user_idx]
        if isinstance(msg, dict) and isinstance(msg.get("content"), list):
            for block in msg["content"]:
                if isinstance(block, dict) and block.get("type") in ("input_image", "input_file"):
                    return None
    return stripped


def _is_auth_required_error(error: object) -> bool:
    """True when a JSON-RPC error object says authentication is required.

    Matches the ACP auth-required error code and, as a fallback for agents
    that use a generic code, an "authentication required" message.
    """
    if not isinstance(error, dict):
        return False
    if error.get("code") == _ACP_AUTH_REQUIRED_CODE:
        return True
    message = error.get("message")
    return isinstance(message, str) and "authentication required" in message.lower()


def _unattended_auth_method_id(initialize_result: _AcpJsonObject) -> str | None:
    """Pick a non-browser ACP auth method, or ``None`` if none is advertised.

    Prefers ``_meta.defaultAuthMethodId`` (Grok sets this to ``cached_token``
    when ``auth.json`` loaded) and otherwise the first method that is not a
    known interactive login id. Entries without a string ``id`` are skipped.
    """
    methods = initialize_result.get("authMethods")
    if not isinstance(methods, list) or not methods:
        return None
    ids = [
        method.get("id")
        for method in methods
        if isinstance(method, dict) and isinstance(method.get("id"), str)
    ]
    meta = initialize_result.get("_meta")
    default = meta.get("defaultAuthMethodId") if isinstance(meta, dict) else None
    if (
        isinstance(default, str)
        and default in ids
        and default not in _ACP_INTERACTIVE_AUTH_METHODS
    ):
        return default
    for method_id in ids:
        if method_id not in _ACP_INTERACTIVE_AUTH_METHODS:
            return method_id
    return None


def _resolve_cwd(cwd: str | None, *, session_id: str | None = None) -> str:
    """Resolve and validate the working directory for the ACP agent subprocess.

    Called from :meth:`AcpExecutor.__init__` (where *cwd* may be ``None``) and
    from :meth:`AcpExecutor._start_process` (where *cwd* is always a string, to
    re-validate before every spawn and respawn). Raises a clear
    :class:`RuntimeError` so the failure goes through the normal startup-error
    path and surfaces with the harness-log suffix.

    On Linux, reads ``/proc/self/cwd`` to recover a deleted inherited path
    (shown as ``<path> (deleted)``).

    :param cwd: Caller-supplied directory, or ``None`` to inherit from the process.
    :param session_id: Session id for the structured WARNING, when available.
    :returns: The resolved working directory path.
    :raises RuntimeError: When the directory is missing or the process cwd was deleted.
    """
    if cwd is not None:
        if not os.path.isdir(cwd):
            logger.warning(
                "acp executor cwd does not exist: %s",
                cwd,
                extra=debug_event(
                    "acp_executor_cwd_missing",
                    session_id=session_id,
                    cwd=cwd,
                    reason="not_a_directory",
                ),
            )
            raise RuntimeError(f"ACP executor working directory does not exist: {cwd!r}")
        return cwd

    try:
        return os.getcwd()
    except FileNotFoundError:
        deleted_path: str | None = None
        with contextlib.suppress(OSError):
            deleted_path = os.readlink("/proc/self/cwd").removesuffix(" (deleted)")
        path_detail = f" ({deleted_path})" if deleted_path else ""
        logger.warning(
            "acp executor inherited working directory was deleted%s",
            path_detail,
            extra=debug_event(
                "acp_executor_cwd_missing",
                session_id=session_id,
                cwd=deleted_path,
                reason="inherited_cwd_deleted",
            ),
        )
        raise RuntimeError(
            f"Runner working directory was deleted{path_detail}; "
            "restart the runner in a valid directory or pass an explicit cwd"
        ) from None


def _resolve_policy_cwd(
    cwd: str | None, os_env: OSEnvSpec | None, *, session_id: str | None = None
) -> str:
    """Give confined sessions fixed guidance when their working directory is unavailable."""
    sandbox_requested = os_env is not None and (
        os_env.sandbox is None or os_env.sandbox.type != "none"
    )
    with harness_sandbox_preparation() if sandbox_requested else contextlib.nullcontext():
        try:
            return _resolve_cwd(cwd, session_id=session_id)
        except RuntimeError as exc:
            if not sandbox_requested:
                raise
            raise HarnessSandboxValidationError(str(exc), reason="cwd_unavailable") from exc


class AcpExecutor(Executor):
    """Executor that drives any ACP agent over JSON-RPC 2.0 on stdio."""

    def __init__(
        self,
        config: AcpAgentConfig,
        cwd: str | None = None,
        os_env: OSEnvSpec | None = None,
        *,
        extension: AcpExtension = NO_ACP_EXTENSION,
        clock: Callable[[], float] | None = None,
    ) -> None:
        """Initialize the generic ACP executor.

        :param config: The agent to drive (command + protocol knobs).
        :param cwd: Working directory for the agent subprocess. ``None`` inherits
            the caller's cwd.
        :param os_env: Environment / sandbox spec. When its ``sandbox`` is not
            ``"none"``, the whole agent process tree is wrapped in the platform
            sandbox (bwrap/seatbelt) at spawn — see :meth:`_sandbox_launch_path`.
        :param extension: Vendor behavior for the agent being driven, injected by
            that vendor's harness wrap (e.g.
            a vendor wrap). The default is protocol-only,
            so the generic ``acp`` harness reads no vendor field.
        """
        self._config = config
        self._extension = extension
        self._cwd = _resolve_policy_cwd(cwd, os_env)
        self._os_env = os_env
        # Advertise ``clientCapabilities.fs`` so the agent delegates file
        # reads/writes back to us (executed through the Omnigent OSEnvironment,
        # which enforces the spec's sandbox read/write roots). Managed tiers
        # require the agent's permission flow, so they cannot delegate FS RPCs.
        # A forked env operates on a copied tree outside the agent's cwd.
        self._fs_delegation = os_env is not None and not os_env.fork
        self._os_environment: OSEnvironment | None = None

        # Session config options the agent advertises (``mode``, ``model``, …)
        # and the live model value, both learned from ``config_option_update``.
        self._config_option_ids: set[str] = set()
        self._active_model: str | None = None
        self._model_report_revision = 0
        self._settings_recovery: _AcpSettingsRecovery | None = None
        self._model_config_option_id: str | None = None
        self._initial_model: str | None = None
        # Whether an explicit model selection has been confirmed on this ACP
        # session; the routed AG pre-prompt window only allows the admitted model.
        self._ag_model_selected: bool = False
        self._effort_option: _AcpJsonObject | None = None
        self._effort_defaults: dict[str | None, str] = {}
        self._effort_overridden = False
        self._effort_override_value: str | None = None
        self._effort_option_model: str | None = None
        self._effort_after_model_switch = False
        self._model_selection_pending = False
        self._model_options: list[_AcpJsonObject] = []
        self._session_mode_options: list[dict[str, str]] = []
        self._mode_config_option_id: str | None = None
        self._active_mode: str | None = None
        self._mode_report_revision = 0
        self._start_effort: str | None = None
        self._start_efforts: list[str] = []
        # Latches off once an agent proves it can't warm-switch, so we don't
        # retry a failing request on every turn.
        self._model_switch_supported: bool = True

        # Parsed argv; the first token is the binary we resolve / sandbox.
        self._argv: list[str] = split_command_argv(config.command, is_windows=IS_WINDOWS)
        if not self._argv:
            raise ValueError("AcpAgentConfig.command is empty")
        # Short per-instance TEMP/TMP dir created on Windows for Antigravity
        # to keep unpacked runtime archive paths under Windows' 260-char MAX_PATH.
        self._agy_runtime_temp_dir: Path | None = None

        self._proc: asyncio.subprocess.Process | None = None
        self.ag_launch: Launch | None = None
        self._ag_binding: str | None = None
        self.ag_changed: Callable[[Launch | None], None] | None = None
        self._ag_exits: set[asyncio.Task[None]] = set()
        self._queue: asyncio.Queue[_AcpJsonObject] = asyncio.Queue()
        self._prompt_frames: deque[_AcpJsonObject] | None = None
        self._last_prompt_receive_at: float | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        # Last few agent stderr lines, attached to a startup failure. An agent
        # that dies or stalls during the handshake usually explains why on
        # stderr ("no API key", "unknown flag"), and that text is the whole
        # diagnosis; without it the turn error names only the stalled RPC.
        self._recent_stderr: deque[str] = deque(maxlen=_STDERR_RING_LINES)
        # Serializes stdin writes: run_turn (prompt / request replies) and the
        # adapter's interrupt_session() write from different tasks.
        self._write_lock = asyncio.Lock()

        self._rpc_id: int = 0
        self._pending: dict[int, asyncio.Future[_AcpJsonObject]] = {}
        self._active_prompt_request_id: int | None = None
        self._active_prompt_future: asyncio.Future[_AcpJsonObject] | None = None
        self._turn_prompt_id: int | None = None
        self._steer_lock = asyncio.Lock()
        self._pending_steer: tuple[int, int, asyncio.Future[_AcpJsonObject]] | None = None
        self._handed_off_prompts: dict[
            int, tuple[int, asyncio.Future[_AcpJsonObject], _AcpJsonObject]
        ] = {}
        self._handoff_fallback: dict[int, _AcpJsonObject] = {}
        self._turn_permission_tier: str | None = None
        self._turn_host_permission_full: bool = False
        self._cancel_grace_deadline: float | None = None
        self._turn_task: asyncio.Task[object] | None = None
        self._clock: Callable[[], float] | None = clock
        self._poll_interval_s: float = 2.0
        self._post_prompt_wait_active: bool = False
        self._post_prompt_deadline: float | None = None
        self._reader_agy_bg_work: _AgyBackgroundWork | None = None
        self._denied_turn_tools: set[str] = set()
        self._turn_cancel_event: asyncio.Event | None = None
        self._turn_wake_event: asyncio.Event | None = None
        self._stdout_eof_event: asyncio.Event | None = None

        self._session_id: str | None = None
        self._last_session_id: str | None = None
        # The Omnigent conversation this executor serves, captured from the
        # turn's config. Unlike ``_session_id`` (the vendor CLI's own ACP
        # thread, rotated by an in-place ``/clear``), this is minted by
        # Omnigent and stamped into every spawn so the vendor CLI's shells can
        # name their session (see runner.identity.OMNIGENT_SESSION_ID_ENV_VAR).
        self._omnigent_session_id: str | None = None
        self._session_context_established: bool = False
        self._initialized: bool = False
        self._initialization_deadline: float | None = None
        self._image_supported: bool = False
        self._session_close_supported: bool = False
        self._clear_active: bool = False
        self._keep_warm_active: bool = False
        self._keep_warm_tool_attempted: bool = False
        self._embedded_context_supported: bool = False
        self._resume_supported: bool = False
        self._load_supported: bool = False
        self._native_system_prompt_append: bool = False
        self._native_system_prompt_sent: bool = False
        self._browser_guidance_sent: bool = False
        self._panel_guidance_sent: bool = False
        self._replaying_load: bool = False
        self._last_session_title: str | None = None
        self._pending_auto_title: str | None = None
        # One-way latch per subprocess: set after a successful ACP
        # ``authenticate``; reset on restart so a fresh process re-auths.
        self._authenticated: bool = False
        # ``initialize.result`` snapshot advertising auth (``authMethods`` +
        # ``_meta.defaultAuthMethodId``); consumed only when ``session/new``
        # actually reports that authentication is required.
        self._auth_advertisement: _AcpJsonObject = {}
        self._system_prompt_sent: bool = False
        # Model ids the agent listed in ``session/new.models.availableModels``.
        # Non-empty means the agent selects models through ``session/set_model``
        # rather than a ``model`` session config option.
        self._session_model_ids: set[str] = set()

        # ACP toolCallId → tool name / rawInput from the originating tool_call, so
        # a later tool_call_update can close the right tool card, and a permission
        # request that names only the id can still say what is about to run.
        self._tool_names: dict[str, str] = {}
        self._tool_inputs: dict[str, _AcpJsonObject] = {}
        self._bridge_call_origins: dict[str, tuple[str, _AcpJsonObject]] = {}
        self._tool_raw_meta: dict[str, _AcpJsonObject] = {}
        self._permission_calls: dict[str, _AcpJsonObject] = {}
        self._answered_permission_calls: set[str] = set()
        self._terminal_permission_calls: set[str] = set()
        self._denied_permission_calls: set[str] = set()
        self._authorized_read_calls: dict[str, tuple[str, _AcpJsonObject]] = {}
        self._pending_read_backfills: dict[
            str, tuple[str, _AcpJsonObject, object, bool, object, int | None]
        ] = {}
        self._tainted_interaction_calls: set[str] = set()
        self._observed_terminal_calls: set[str] = set()
        self._workspace_dir_fd: int | None = None
        self._workspace_win_handle: int | None = None
        self._workspace_real_path: str | None = None
        self._windows_reap_task: asyncio.Task[None] | None = None

        # Context-window size and fill (tokens) reported via ``usage_update``;
        # surfaced via :meth:`max_context_tokens` and ``TurnComplete.usage`` so
        # the UI context meter and session info fill.
        self._context_window: int | None = None
        self._context_tokens: int | None = None
        self._turn_context_tokens: int | None = None
        self._turn_compaction_post_tokens: int | None = None
        # Slash commands advertised via ``available_commands_update``; exposed
        # to the web ``/`` menu and used to gate ACP ``/compact`` routing.
        self._available_commands: list[dict[str, Any]] = []
        self._available_commands_received: bool = False
        self._available_commands_event: asyncio.Event | None = None
        # Buffered startup updates received before session/new assigns _session_id.
        self._startup_session_updates: list[tuple[object, _AcpJsonObject]] = []
        # Per-compactionId signal tracking for ``compaction_update`` / ``/compact``.
        self._turn_compactions: dict[str, _CompactionTrack] = {}

        # Bridges the ExecutorAdapter installs (by attribute) so the agent's
        # mid-turn ``session/request_permission`` routes through Omnigent's
        # TOOL_CALL policy + human-consent elicitation. ``None`` → no bridge
        # wired (standalone / unit tests) → permission falls back to allow.
        self._policy_evaluator: _PolicyEvaluator | None = None
        self._elicitation_handler: _ElicitationHandler | None = None
        self._policy_elicitation_handler: _ElicitationHandler | None = None
        self._elicitation_choice_handler: _ElicitationChoiceHandler | None = None
        self._form_elicitation_handler: _FormElicitationHandler | None = None
        # Adapter-injected tool-execution bridge (the same ``_tool_executor``
        # attribute the SDK harnesses use); backs the Omnigent MCP relay.
        self._tool_executor: _ToolExecutor | None = None

        # Omnigent-tool MCP bridge — exposes builtin tools to the agent via
        # session/new.mcpServers (lazily started at first session; torn down in
        # :meth:`close`). ``_omnigent_tools`` is captured each turn for the relay.
        self._mcp = OmnigentAcpMcp(label=config.name)
        self._omnigent_tools: list[ToolSpec] = []
        self._mcp_server_names: frozenset[str] = frozenset()
        # Tool names the agent can use to reach the Omnigent MCP bridge, refreshed
        # from what session/new and per-turn relay sync advertise. Empty means
        # nothing is a bridge call.
        self._bridge_tool_aliases: frozenset[str] = frozenset()
        self._bridge_tool_alias_map: dict[str, str] = {}

    # ------------------------------------------------------------------
    # Low-level ACP transport
    # ------------------------------------------------------------------

    async def _start_process(self, *, requested_model: str | None = None) -> None:
        """Start the configured ACP agent as an asyncio subprocess.

        The StreamReader limit is raised to 16 MiB so a large ``session/new``
        response or tool-output line can't hit the default 64 KiB per-line cap.

        :param requested_model: The starting turn's model pick, or ``None``.
        """
        # Re-validate cwd before every spawn and respawn: the workspace may have
        # been deleted after __init__, and this error flows through
        # _startup_error_message so the UI also shows the harness-log path.
        _resolve_policy_cwd(self._cwd, self._os_env, session_id=self._session_id)
        # Relative paths also require an available inherited process directory.
        if not os.path.isabs(self._cwd):
            _resolve_policy_cwd(None, self._os_env, session_id=self._session_id)
        self._anchor_workspace_fd()
        # Reset handshake state: this may be a restart after the previous
        # subprocess died. ``_initialized`` is a one-way latch.
        self._initialized = False
        self._image_supported = False
        self._embedded_context_supported = False
        self._resume_supported = False
        self._load_supported = False
        self._native_system_prompt_append = False
        self._replaying_load = False
        self._authenticated = False
        self._auth_advertisement = {}
        self._reset_session_state()
        self._effort_option = None
        self._effort_defaults.clear()
        self._effort_overridden = False
        self._effort_override_value = None
        self._effort_option_model = None
        self._effort_after_model_switch = False
        self._model_selection_pending = False
        self._model_options = []
        env = self._build_spawn_env()
        try:
            # After the session reset, so a previous session's model never leaks in.
            model = self._model_override_target(requested_model)
            launch_argv = self._launch_argv(model)
            from omnigent.usage.ag_receipts import LAUNCH_ENV, Launch
            from omnigent.usage.ag_router import ACCOUNT_ENV, BINDING_ENV, launch_account

            self.ag_launch = None
            self._ag_binding = None
            if self.ag_changed:
                self.ag_changed(None)
            env.pop(LAUNCH_ENV, None)
            if binding := os.environ.get(BINDING_ENV):
                if not self._is_agy_acp or {ACCOUNT_ENV, LAUNCH_ENV} & {
                    name.upper() for name in getattr(self._config, "env_unset", ())
                }:
                    raise RuntimeError("AG member binding unavailable for this command")
                env[ACCOUNT_ENV] = await asyncio.to_thread(
                    launch_account, binding, model, launch_argv[0]
                )
                self.ag_launch = await asyncio.to_thread(Launch.prepare, env[ACCOUNT_ENV], binding)
                env[LAUNCH_ENV] = self.ag_launch.launch_id
                self._ag_binding = binding
            resolved_argv: list[str] | None = None if launch_argv == self._argv else launch_argv
            if IS_WINDOWS:
                resolved_argv, shim_env = resolve_windows_command_argv(
                    launch_argv, env=env, is_windows=True
                )
                if shim_env:
                    merged_env = merge_shim_env(
                        env, shim_env, deny_exact=getattr(self._config, "env_unset", ())
                    )
                    if merged_env is not None:
                        env = merged_env
            launch_path, argv = self._sandbox_launch(
                tuple(env.keys()), resolved_argv=resolved_argv
            )
            if IS_WINDOWS and self._is_agy_acp:
                # agy can create its own consoles after the ACP process starts.
                # Keep those windows off the interactive desktop.
                argv = [
                    "-I",
                    "-m",
                    "omnigent.terminals.windows_desktop_launcher",
                    launch_path,
                    *argv,
                ]
                launch_path = sys.executable
            _STREAM_LIMIT = 16 * 1024 * 1024
            # Keep the process group for teardown without opening a Windows console.
            spawn_options = _proc.spawn_kwargs()
            if IS_WINDOWS:
                spawn_options["creationflags"] = spawn_options.get("creationflags", 0) | int(
                    getattr(subprocess, "CREATE_NO_WINDOW", 0)
                )
            self._proc = await asyncio.create_subprocess_exec(
                launch_path,
                *argv,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
                cwd=self._cwd,
                limit=_STREAM_LIMIT,
                # Own session/group: the sandbox launcher forks the real agent,
                # and without a group boundary teardown reaches only the wrapper.
                **spawn_options,
            )
        except BaseException:
            self.ag_launch = None
            self._ag_binding = None
            if self.ag_changed:
                self.ag_changed(None)
            self._cleanup_agy_runtime_temp_dir()
            self._close_workspace_fd()
            raise
        if self.ag_launch is not None:
            exit_task = asyncio.create_task(self._observe_ag_exit(self._proc, self.ag_launch))
            self._ag_exits.add(exit_task)
            exit_task.add_done_callback(self._ag_exits.discard)
        if IS_WINDOWS and isinstance(self._proc.pid, int):
            _proc.refresh_process_tree(self._proc)
        self._windows_reap_task = None
        self._stdout_eof_event = _AsyncioEvent()
        self._reader_task = asyncio.create_task(self._read_stdout())
        self._stderr_task = asyncio.create_task(self._read_stderr())

    async def _observe_ag_exit(self, process: asyncio.subprocess.Process, launch: Launch) -> None:
        exit_code = await process.wait()
        if self.ag_launch is launch:
            self.ag_launch = None
            self._ag_binding = None
            if self.ag_changed:
                self.ag_changed(None)
        await asyncio.to_thread(launch.finish, exit_code)

    def _now(self) -> float:
        if self._clock is not None:
            return self._clock()
        return asyncio.get_running_loop().time()

    def _record_prompt_frame(self, direction: str, message: _AcpJsonObject) -> None:
        if self._prompt_frames is None:
            return
        now = self._now()
        if direction == "received":
            self._last_prompt_receive_at = now
        metadata: _AcpJsonObject = {"direction": direction, "monotonic_s": now}
        method = message.get("method")
        rpc_id = message.get("id")
        if type(rpc_id) is int and -(2**53) < rpc_id < 2**53:
            metadata["rpc_id"] = rpc_id
        labels = {"method": method}
        params = message.get("params")
        if isinstance(params, dict):
            if isinstance(params.get("sessionId"), str):
                metadata["matches_prompt_session"] = params["sessionId"] == self._session_id
            if method == _CLIENT_NOTIFICATION_SESSION_UPDATE:
                update = params.get("update")
                if isinstance(update, dict):
                    labels["session_update"] = update.get("sessionUpdate")
                    labels["tool_call_id"] = update.get("toolCallId")
                    labels["status"] = update.get("status")
                    if update.get("sessionUpdate") == "subagent_update":
                        state = update.get("state")
                        if isinstance(state, dict):
                            labels["status"] = state.get("state")
            elif method == _AGENT_REQUEST_REQUEST_PERMISSION:
                tool_call = params.get("toolCall")
                if isinstance(tool_call, dict):
                    labels["tool_call_id"] = tool_call.get("toolCallId")
                    labels["status"] = tool_call.get("status")
        # Record protocol tags and identifiers as bounded single tokens.
        metadata.update(
            (key, value)
            for key, value in labels.items()
            if isinstance(value, str) and _ACP_TRACE_LABEL.fullmatch(value)
        )
        self._prompt_frames.append(metadata)

    def _log_prompt_idle_timeout(
        self,
        now: float,
        prompt_deadline: float,
        running_tool_deadlines: Mapping[str, float],
        bg_work: _AgyBackgroundWork | None,
    ) -> None:
        frames = list(self._prompt_frames or ())
        last_receive = self._last_prompt_receive_at
        reader_bg_work = self._reader_agy_bg_work
        diagnostic = {
            "monotonic_s": now,
            "prompt_deadline_monotonic_s": prompt_deadline,
            "seconds_since_last_frame": now - frames[-1]["monotonic_s"] if frames else None,
            "seconds_since_last_received_frame": now - last_receive
            if last_receive is not None
            else None,
            "recent_frames": frames,
            "running_tool_window_count": len(running_tool_deadlines),
            "running_tool_windows": [
                {"tool_call_id": call_id, "deadline_monotonic_s": deadline}
                for call_id, deadline in list(running_tool_deadlines.items())[
                    -_ACP_IDLE_TRACE_LIMIT:
                ]
                if _ACP_TRACE_LABEL.fullmatch(call_id)
            ],
            "background_wait": {
                "active": self._post_prompt_wait_active,
                "deadline_monotonic_s": self._post_prompt_deadline,
                "turn_has_live_work": bg_work is not None and bg_work.has_live(),
                "reader_has_live_work": reader_bg_work is not None and reader_bg_work.has_live(),
            },
        }
        logger.warning(
            "ACP prompt idle timeout: %s",
            json.dumps(diagnostic, separators=(",", ":")),
            extra=debug_event("acp_prompt_idle_timeout"),
        )

    def _wake_turn(self) -> None:
        if self._turn_wake_event is not None:
            self._turn_wake_event.set()

    def _is_stdout_closed(self) -> bool:
        if self._stdout_eof_event is not None and self._stdout_eof_event.is_set():
            return True
        if self._reader_task is not None and self._reader_task.done():
            return True
        return self._proc is not None and self._proc.returncode is not None

    @property
    def _turn_accepts_permissions(self) -> bool:
        if self._turn_cancel_event is not None and self._turn_cancel_event.is_set():
            return False
        if self._cancel_grace_deadline is not None:
            return False
        if self._is_stdout_closed():
            return False
        if self._active_prompt_request_id is not None:
            return True
        if not self._post_prompt_wait_active:
            return False
        if self._post_prompt_deadline is not None and self._now() >= self._post_prompt_deadline:
            return False
        return True

    @property
    def _active_turn_prompt_id(self) -> int | None:
        if self._cancel_grace_deadline is not None:
            return None
        if self._active_prompt_request_id is not None:
            return (
                self._turn_prompt_id
                if self._turn_prompt_id is not None
                else self._active_prompt_request_id
            )
        if self._post_prompt_wait_active and self._turn_accepts_permissions:
            return self._turn_prompt_id
        return None

    async def _run_bounded_agent_request(
        self,
        notification: _AcpJsonObject,
        *,
        deadline: float | None,
        cancel_event: asyncio.Event,
        prompt_fut: asyncio.Future[_AcpJsonObject] | None = None,
        phase2: bool = True,
    ) -> bool:
        """Run an agent request bounded by turn lifetime, deadline, cancel, and EOF."""
        req_task: asyncio.Task[None] = asyncio.create_task(
            self._respond_to_agent_request(notification)
        )
        try:
            while not req_task.done():
                effective_deadline = (
                    deadline if deadline is not None else self._post_prompt_deadline
                )
                if (
                    cancel_event.is_set()
                    or self._cancel_grace_deadline is not None
                    or self._is_stdout_closed()
                ):
                    break
                active_fut = self._active_prompt_future or prompt_fut
                if not phase2 and active_fut is not None and active_fut.done():
                    if _prompt_fut_is_terminal_abort(active_fut):
                        break
                    # When the reader already observed end_turn without entering Phase 2,
                    # the turn is over and cannot transition; direct-queue unit tests leave
                    # _active_prompt_request_id set and continue draining the queued request.
                    if (
                        not self._post_prompt_wait_active
                        and self._active_prompt_request_id is None
                    ):
                        break
                remaining = self._poll_interval_s
                if effective_deadline is not None:
                    remaining = effective_deadline - self._now()
                    if remaining <= 0:
                        break
                waiters: set[asyncio.Future[Any]] = {req_task}
                extra_tasks: list[asyncio.Task[bool]] = []
                c_task = asyncio.create_task(cancel_event.wait())
                waiters.add(c_task)
                extra_tasks.append(c_task)
                if self._stdout_eof_event is not None:
                    e_task = asyncio.create_task(self._stdout_eof_event.wait())
                    waiters.add(e_task)
                    extra_tasks.append(e_task)
                if not phase2 and active_fut is not None and not active_fut.done():
                    waiters.add(active_fut)
                if self._turn_wake_event is not None:
                    self._turn_wake_event.clear()
                    w_task = asyncio.create_task(self._turn_wake_event.wait())
                    waiters.add(w_task)
                    extra_tasks.append(w_task)
                try:
                    await asyncio.wait(
                        waiters,
                        timeout=max(0.0, min(remaining, self._poll_interval_s)),
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                finally:
                    for task in extra_tasks:
                        if not task.done():
                            task.cancel()
                            with contextlib.suppress(asyncio.CancelledError):
                                await task
            if req_task.done() and not req_task.cancelled():
                await req_task
                return True
            req_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await req_task
            if not self._is_stdout_closed() and notification.get("id") is not None:
                if notification.get("method") == _AGENT_REQUEST_REQUEST_PERMISSION:
                    abort_reply: _AcpJsonObject = {
                        "jsonrpc": "2.0",
                        "id": notification.get("id"),
                        "result": {"outcome": {"outcome": "cancelled"}},
                    }
                else:
                    abort_reply = {
                        "jsonrpc": "2.0",
                        "id": notification.get("id"),
                        "error": {"code": -32000, "message": "ACP request cancelled"},
                    }
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(
                        self._send(abort_reply), timeout=_ABORT_REPLY_TIMEOUT_SECONDS
                    )
            return False
        except BaseException:
            if not req_task.done():
                req_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await req_task
            raise

    async def _await_queue_item(
        self,
        *,
        timeout: float,
        prompt_fut: asyncio.Future[_AcpJsonObject] | None = None,
        cancel_event: asyncio.Event | None = None,
    ) -> _AcpJsonObject | None:
        if not self._queue.empty():
            return self._queue.get_nowait()
        if cancel_event is not None and cancel_event.is_set():
            return None
        if prompt_fut is not None and prompt_fut.done():
            return None
        if self._stdout_eof_event is not None and self._stdout_eof_event.is_set():
            return None
        queue_task: asyncio.Task[_AcpJsonObject] = asyncio.create_task(self._queue.get())
        waiters: set[asyncio.Future[Any]] = {queue_task}
        extra_tasks: list[asyncio.Task[bool]] = []
        if prompt_fut is not None:
            waiters.add(prompt_fut)
        if cancel_event is not None:
            task = asyncio.create_task(cancel_event.wait())
            waiters.add(task)
            extra_tasks.append(task)
        if self._stdout_eof_event is not None:
            task = asyncio.create_task(self._stdout_eof_event.wait())
            waiters.add(task)
            extra_tasks.append(task)
        if self._turn_wake_event is not None:
            self._turn_wake_event.clear()
            task = asyncio.create_task(self._turn_wake_event.wait())
            waiters.add(task)
            extra_tasks.append(task)
        try:
            await asyncio.wait(
                waiters,
                timeout=max(0.0, min(timeout, self._poll_interval_s)),
                return_when=asyncio.FIRST_COMPLETED,
            )
            if queue_task.done() and not queue_task.cancelled():
                return queue_task.result()
            return None
        finally:
            if not queue_task.done():
                queue_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await queue_task
            for task in extra_tasks:
                if not task.done():
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task

    def _sandbox_launch(
        self,
        spawn_env_names: tuple[str, ...],
        *,
        resolved_argv: Sequence[str] | None = None,
    ) -> tuple[str, list[str]]:
        """Return ``(launch_path, argv)`` — sandbox launcher or the bare binary.

        When ``os_env.sandbox`` requests confinement, wraps the agent binary in
        the platform sandbox so its whole process tree runs confined to the
        spec's read/write roots. Requested sandbox failures prevent startup.

        ponytail: a sandboxed *generic* agent gets only its binary dir (read),
        the cwd, and private scratch space (write) — we can't know an arbitrary agent's config
        dir. An agent that must write its own config under a sandbox needs
        ``sandbox: none`` (the default) for now; per-agent write roots is a
        documented follow-up.
        """
        effective_argv = list(self._argv) if resolved_argv is None else list(resolved_argv)
        binary = effective_argv[0]
        rest = effective_argv[1:]
        os_env = self._os_env
        if os_env is None:
            return binary, rest
        with harness_sandbox_preparation():
            cwd = Path(self._cwd or os.getcwd()).resolve(strict=False)
            validate_harness_sandbox(os_env, "ACP", cwd=cwd)
            sandbox_spec = os_env.sandbox or OSEnvSandboxSpec()
            if sandbox_spec.type == "none":
                return binary, rest
            from .sandbox import (
                create_exec_launcher,
                resolve_sandbox,
                with_additional_read_roots,
                with_spawn_env_allowlist,
            )

            sandbox = resolve_sandbox(os_env, cwd)
            if not sandbox.active:
                raise OSError("ACP requires an active sandbox for the requested policy")
            resolved_bin = Path(binary)
            if resolved_bin.parent != Path(".") and resolved_bin.exists():
                sandbox = with_additional_read_roots(sandbox, [resolved_bin.resolve().parent])
            sandbox = with_spawn_env_allowlist(sandbox, spawn_env_names)
            return create_exec_launcher(binary, sandbox, cwd=str(cwd)), rest

    def _startup_error_message(self, exc: BaseException) -> str:
        """Describe a handshake failure, quoting the agent's own stderr.

        Builds on :func:`describe_exception` (which keeps a bare
        ``TimeoutError`` from rendering blank), then appends what the agent
        printed — that text ("no API key", "unknown flag") is usually the actual
        diagnosis — and the log file so the full traceback is findable.
        """
        detail = describe_exception(exc)
        if self._recent_stderr:
            tail = " | ".join(list(self._recent_stderr)[-_STDERR_QUOTED_LINES:])
            # Cap here too, not just per line in the reader: this string ends up
            # in a UI toast, and the ring can hold several long lines.
            if len(tail) > _STDERR_QUOTED_LIMIT:
                tail = tail[:_STDERR_QUOTED_LIMIT] + "...[truncated]"
            detail = f"{detail}; {self._config.name} stderr: {tail}"
        log_path = current_process_log_path()
        if log_path is not None:
            detail = f"{detail} (harness log: {display_log_path(log_path)})"
        return detail

    async def _read_stderr(self) -> None:
        """Continuously drain the agent's stderr, logging each line at debug.

        Prevents a chatty CLI from filling the OS pipe buffer (~64 KiB) and
        stalling the turn. Also retains the trailing lines so a startup failure
        can quote what the agent said before it gave up.
        """
        assert self._proc and self._proc.stderr
        try:
            while True:
                raw_line = await self._proc.stderr.readline()
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", errors="replace").rstrip()
                if line:
                    if len(line) > _STDERR_LINE_LIMIT:
                        line = line[:_STDERR_LINE_LIMIT] + "...[truncated]"
                    self._recent_stderr.append(line)
                    logger.debug("acp[%s] stderr: %s", self._config.name, line)
        except asyncio.CancelledError:
            # Expected: close() cancels this reader task on teardown.
            pass
        except Exception as exc:  # noqa: BLE001
            logger.debug("acp[%s] stderr reader stopped: %s", self._config.name, exc)

    async def _read_stdout(self) -> None:
        process = self._proc
        try:
            await self._read_stdout_unobserved()
        finally:
            if self._stdout_eof_event is not None:
                self._stdout_eof_event.set()
            for pending_fut in list(self._pending.values()):
                if not pending_fut.done():
                    pending_fut.set_exception(EOFError("ACP subprocess closed stdout"))
                    pending_fut.add_done_callback(
                        lambda fut: fut.exception() if not fut.cancelled() else None
                    )
            # The peer may close stdout while it still holds stdin open. Abort
            # buffered writes so a caller blocked in drain also observes EOF.
            _abort_stdin(process)

    async def _read_stdout_unobserved(self) -> None:
        """Continuously read NDJSON lines from the agent's stdout.

        Responses (``id`` + no ``method``) resolve the matching ``_pending``
        future; notifications and server-initiated requests go on ``_queue`` for
        ``run_turn`` to consume.
        """
        assert self._proc and self._proc.stdout
        try:
            while True:
                raw_line = await self._proc.stdout.readline()
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    msg: _AcpJsonObject = json.loads(line)
                except json.JSONDecodeError:
                    logger.debug(
                        "acp[%s]: non-JSON stdout line: %r", self._config.name, line[:200]
                    )
                    continue

                if isinstance(msg, dict):
                    self._record_prompt_frame("received", msg)
                msg_id = msg.get("id")
                # Match a response by "id + no method": the agent's own requests
                # (session/request_permission) also carry an id, so the method
                # check prevents a colliding request from mis-resolving our future.
                if msg_id is not None and "method" not in msg and msg_id in self._pending:
                    fut = self._pending.pop(msg_id)
                    # Wire-order single writer: if the pending steer's new prompt
                    # settles before the active prompt (rejected error or immediate
                    # ack), clear _pending_steer here so a subsequent end_turn on
                    # the active prompt never transfers ownership to a settled RPC.
                    if self._pending_steer is not None and msg_id == self._pending_steer[1]:
                        self._pending_steer = None
                    was_active_prompt = msg_id == self._active_prompt_request_id
                    handed_off = False
                    if was_active_prompt:
                        error_msg = _prompt_response_error_message(msg)
                        pending_steer = (
                            self._pending_steer
                            if self._pending_steer is not None and self._pending_steer[0] == msg_id
                            else None
                        )
                        if pending_steer is not None:
                            self._pending_steer = None
                        result_obj = msg.get("result", {}) if isinstance(msg, dict) else {}
                        stop_reason = (
                            result_obj.get("stopReason") if isinstance(result_obj, dict) else None
                        )
                        if (
                            pending_steer is not None
                            and error_msg is None
                            and stop_reason == "end_turn"
                        ):
                            _, new_req_id, new_fut = pending_steer
                            self._active_prompt_request_id = new_req_id
                            self._active_prompt_future = new_fut
                            self._handed_off_prompts[msg_id] = (new_req_id, new_fut, msg)
                            self._handoff_fallback[new_req_id] = msg
                            handed_off = True
                            logger.debug(
                                "acp[%s] session/prompt %s handed off to steer %s",
                                self._config.name,
                                msg_id,
                                new_req_id,
                            )
                        else:
                            self._active_prompt_request_id = None
                            self._active_prompt_future = None
                            # run_turn may already be cancelled when the response arrives.
                            if error_msg is not None:
                                error = msg.get("error") if isinstance(msg, dict) else None
                                logger.debug(
                                    "acp[%s] session/prompt %s error code=%s message=%s",
                                    self._config.name,
                                    msg_id,
                                    error.get("code") if isinstance(error, dict) else None,
                                    error_msg,
                                )
                            else:
                                result = msg.get("result", {})
                                reason = (
                                    result.get("stopReason") if isinstance(result, dict) else None
                                )
                                logger.debug(
                                    "acp[%s] session/prompt %s stopReason=%s",
                                    self._config.name,
                                    msg_id,
                                    reason,
                                )
                                if (
                                    reason == "end_turn"
                                    and self._reader_agy_bg_work is not None
                                    and self._reader_agy_bg_work.has_live()
                                    and (
                                        self._turn_cancel_event is None
                                        or not self._turn_cancel_event.is_set()
                                    )
                                ):
                                    self._post_prompt_deadline = (
                                        self._now() + _AGY_BACKGROUND_WAIT_SECONDS
                                    )
                                    self._post_prompt_wait_active = True
                                    self._wake_turn()
                    if not fut.done():
                        fut.set_result(msg)
                    if handed_off:
                        self._wake_turn()
                        self._queue.put_nowait({"_omnigent_prompt_handoff": msg_id})
                    elif was_active_prompt:
                        self._queue.put_nowait({"_omnigent_prompt_done": msg_id})
                else:
                    params = msg.get("params", {})
                    update = params.get("update", {}) if isinstance(params, dict) else {}
                    if msg.get("method") == _CLIENT_NOTIFICATION_SESSION_UPDATE and isinstance(
                        update, dict
                    ):
                        if self._replaying_load:
                            # Suppress historical chunks replayed by session/load while
                            # still absorbing live option/mode snapshots.
                            if update.get("sessionUpdate") == _UPDATE_CONFIG_OPTION:
                                self._note_config_options(update.get("configOptions"))
                            elif update.get("sessionUpdate") == "current_mode_update":
                                self._note_session_modes(update)
                            continue
                        if self._reader_agy_bg_work is not None and isinstance(params, dict):
                            self._reader_agy_bg_work.observe(params.get("sessionId"), update)
                        if (
                            self._config.host_permission_tier
                            and self._turn_accepts_permissions
                            and isinstance(params, dict)
                        ):
                            self._note_permission_update(params.get("sessionId"), update)
                        if self._is_agy_acp and isinstance(params, dict):
                            self._note_agy_interaction_activity(params.get("sessionId"), update)
                        if update.get("sessionUpdate") == _UPDATE_CONFIG_OPTION:
                            previous_model = self._active_model
                            self._note_config_options(update.get("configOptions"))
                            if self._active_model and self._active_model != previous_model:
                                await self._queue.put(
                                    {"_omnigent_model_changed": self._active_model}
                                )
                            continue
                        if update.get("sessionUpdate") == "current_mode_update":
                            self._note_session_modes(update)
                            continue
                        if update.get("sessionUpdate") == _UPDATE_AVAILABLE_COMMANDS:
                            upd_sid = params.get("sessionId") if isinstance(params, dict) else None
                            if self._session_id is None:
                                if len(self._startup_session_updates) < 64:
                                    self._startup_session_updates.append((upd_sid, update))
                            elif upd_sid == self._session_id:
                                self._note_available_commands(update.get("availableCommands"))
                            continue
                        if update.get("sessionUpdate") == _UPDATE_USAGE:
                            upd_sid = params.get("sessionId") if isinstance(params, dict) else None
                            if self._session_id is None:
                                if len(self._startup_session_updates) < 64:
                                    self._startup_session_updates.append((upd_sid, update))
                            elif upd_sid == self._session_id:
                                self._note_usage_update(update, in_turn=False)
                    await self._queue.put(msg)
        except (asyncio.CancelledError, EOFError):
            # Expected during shutdown / after the subprocess closes stdout.
            pass
        except Exception as exc:
            logger.exception("acp[%s] stdout reader error: %s", self._config.name, exc)
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(exc)
            await self._queue.put({"type": "error", "message": describe_exception(exc)})

    async def _send(self, msg: _AcpJsonObject) -> None:
        """Write one newline-terminated JSON message to the agent's stdin."""
        assert self._proc and self._proc.stdin
        encoded = (json.dumps(msg) + "\n").encode("utf-8")
        # Stalled IPC has a finite budget even when the agent can run silently.
        async with asyncio.timeout(self._config.init_timeout_s), self._write_lock:
            if msg.get("method") == _AGENT_METHOD_SESSION_PROMPT:
                # Stop may be recorded while the prompt is queued for this lock,
                # before the adapter has forwarded the ACP cancel notification.
                ctx_cancelled = getattr(executor_turn_context.get(), "cancelled", None)
                if (isinstance(ctx_cancelled, _AsyncioEvent) and ctx_cancelled.is_set()) or (
                    self._turn_cancel_event is not None and self._turn_cancel_event.is_set()
                ):
                    raise asyncio.CancelledError("ACP prompt cancelled before write")
            self._proc.stdin.write(encoded)
            self._record_prompt_frame("sent", msg)
            await self._proc.stdin.drain()

    async def _rpc(
        self,
        method: str,
        params: _AcpJsonObject,
        timeout: float = _INIT_TIMEOUT_SECONDS,
    ) -> _AcpJsonObject:
        """Send a JSON-RPC 2.0 request and await its response."""
        self._rpc_id += 1
        req_id = self._rpc_id
        loop = asyncio.get_event_loop()
        fut: asyncio.Future[_AcpJsonObject] = loop.create_future()
        self._pending[req_id] = fut
        recovery = self._settings_recovery
        if recovery is not None:
            recovery.pending_rpc = fut
            fut.add_done_callback(lambda reply: None if reply.cancelled() else reply.exception())

        try:
            if self._initialization_deadline is not None:
                timeout = min(timeout, max(0.0, self._initialization_deadline - loop.time()))
            await self._send({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
            return await asyncio.wait_for(
                asyncio.shield(fut) if recovery is not None else fut, timeout=timeout
            )
        except TimeoutError as exc:
            # asyncio.TimeoutError carries no message, so a caller reporting it
            # by str() would surface a blank failure. Name the stalled call.
            reported_timeout = (
                self._config.init_timeout_s
                if self._initialization_deadline is not None
                else timeout
            )
            raise TimeoutError(
                f"ACP agent {self._config.name!r} did not answer {method} "
                f"within {reported_timeout:g}s "
                f"(command: {self._config.command!r})"
            ) from exc
        finally:
            if recovery is None or fut.done():
                self._pending.pop(req_id, None)

    # ------------------------------------------------------------------
    # ACP handshake
    # ------------------------------------------------------------------

    def _launch_argv(self, model: str | None) -> list[str]:
        """Return the spawn argv, naming *model* for ``agy acp``.

        ``agy acp`` rejects ``--model``; agy's global flag goes before the
        subcommand. agy keeps ACP sessions on their own default (the model is
        still selected over ACP), while a launcher in front of it can read it.
        """
        if not model or model == "__default__" or not self._is_agy_acp:
            return list(self._argv)
        from omnigent.models.model_override import validate_model_override

        try:
            model = validate_model_override(model)
        except ValueError:
            return list(self._argv)
        return [self._argv[0], f"--model={model}", *self._argv[1:]]

    def _is_agy_command(self) -> bool:
        config = getattr(self, "_config", None)
        command = getattr(config, "command", "")
        if isinstance(command, str) and command and is_antigravity_acp_command(command):
            return True
        argv = getattr(self, "_argv", ())
        if not argv:
            return False
        from pathlib import PureWindowsPath

        return PureWindowsPath(argv[0]).stem.lower() == "agy"

    def _cleanup_agy_runtime_temp_dir(self) -> None:
        agy_temp_dir = getattr(self, "_agy_runtime_temp_dir", None)
        if agy_temp_dir is not None:
            self._agy_runtime_temp_dir = None
            with contextlib.suppress(OSError):
                shutil.rmtree(agy_temp_dir, ignore_errors=True)

    def _capture_omnigent_session_id(self, config: ExecutorConfig | None) -> None:
        """Remember the Omnigent conversation this executor serves.

        Read on every turn before the subprocess may be started, so a spawn
        always stamps the current session even when the executor outlives a
        successor handover. A turn carrying no usable id clears the value rather
        than reusing the previous turn's: an unidentified turn must spawn with
        no session name at all, never another session's.

        :param config: This turn's executor config, or ``None``.
        """
        extra = getattr(config, "extra", None)
        raw = extra.get("conversation_id") if isinstance(extra, dict) else None
        self._omnigent_session_id = raw.strip() if isinstance(raw, str) and raw.strip() else None

    def _build_spawn_env(self) -> dict[str, str]:
        """The env handed to the generic ACP subprocess.

        Deny-by-default: base + names declared by the agent's own config, the
        spec's ``os_env.sandbox.env_passthrough``, and the host owner's
        ``OMNIGENT_RUNNER_ENV_PASSTHROUGH``. No prefix family is
        added because the executor cannot know which vendor an arbitrary ACP
        agent belongs to; an agent that authenticates from a variable names it
        instead, which keeps every *other* provider's secret out.

        Kept as a named builder so the spawn-env canary can drive the real thing
        rather than a hand-copied prefix list. The canary constructs a bare
        executor carrying only what the builder reads, so the agent config is
        read defensively rather than assumed present.

        ``OMNIGENT_SESSION_ID`` is stamped here rather than forwarded: it names
        THIS session, so it comes from what the executor was told, never from
        whatever the runner's own environment happened to hold.
        """
        config = getattr(self, "_config", None)
        deny_exact = tuple(getattr(config, "env_unset", ()))
        env = clean_agent_env(
            allow_prefixes=(),
            allow_exact=(AGY_AUTO_COMPACT_OVERRIDE_ENV,) if self._is_agy_command() else (),
            extra_allowed=(
                *getattr(config, "env_passthrough", ()),
                *declared_passthrough(self._os_env),
            ),
            deny_exact=deny_exact,
        )
        # This session's id is stamped, never inherited: the variable is on the
        # allowlist so the stamped value survives the scrub, which also means a
        # value already in the runner's environment would survive it too. Drop
        # that first, then stamp only what this turn was told.
        env.pop(OMNIGENT_SESSION_ID_ENV_VAR, None)
        session_id = getattr(self, "_omnigent_session_id", None)
        # The operator's own deny wins, case-insensitively as on Windows.
        denied_names = {name.upper() for name in deny_exact}
        if session_id and OMNIGENT_SESSION_ID_ENV_VAR.upper() not in denied_names:
            env[OMNIGENT_SESSION_ID_ENV_VAR] = session_id
        if IS_WINDOWS:
            denied_upper = {name.upper() for name in deny_exact}
            # Enforce case-insensitive Windows denies on inherited keys too.
            for key in [k for k in env if k.upper() in denied_upper]:
                env.pop(key, None)
            if "PATH" not in denied_upper:
                merged_path = merged_windows_path(env, is_windows=True)
                if merged_path:
                    for key in [k for k in env if k.upper() == "PATH"]:
                        env.pop(key, None)
                    env["PATH"] = merged_path
            if self._is_agy_command() and not ({"TEMP", "TMP"} <= denied_upper):
                existing_temp = getattr(self, "_agy_runtime_temp_dir", None)
                if existing_temp is None or not existing_temp.is_dir():
                    temp_path, short_temp = windows_short_temp_dir(
                        "og-ag",
                        env=env,
                        is_windows=True,
                    )
                    self._agy_runtime_temp_dir = temp_path
                else:
                    short_temp = windows_short_path(existing_temp, is_windows=True)
                for target_var in ("TEMP", "TMP"):
                    if target_var not in denied_upper:
                        for key in [k for k in env if k.upper() == target_var]:
                            env.pop(key, None)
                        env[target_var] = short_temp
        return env

    def _warn_initialize_failed(self, reason: str) -> None:
        """Point a failed handshake at the env allowlist.

        A missing credential can look like a protocol fault when the agent
        dies during ``initialize``. Point to the explicit forwarding routes.
        """
        logger.warning(
            "acp initialize failed for %r: %s. If this agent authenticates from an "
            "environment variable, declare it in the agent's env_passthrough, "
            "os_env.sandbox.env_passthrough, "
            "or the host owner's OMNIGENT_RUNNER_ENV_PASSTHROUGH.",
            self._config.command,
            reason,
        )

    async def _ensure_initialized(self) -> None:
        """Perform the ``initialize`` handshake if not already done."""
        if self._initialized:
            return
        try:
            resp = await self._rpc(
                _AGENT_METHOD_INITIALIZE,
                {
                    "protocolVersion": _PROTOCOL_VERSION,
                    "clientInfo": {"name": "omnigent", "version": "1.0"},
                    "clientCapabilities": {
                        "fs": {
                            "readTextFile": self._fs_delegation,
                            "writeTextFile": self._fs_delegation,
                        },
                        "terminal": False,
                        "session": {"compaction": {}},
                    },
                    **(
                        {"_meta": {"omnigent": {"start_effort": self._start_effort}}}
                        if self._start_effort
                        else {}
                    ),
                },
                timeout=self._config.init_timeout_s,
            )
        except Exception as exc:
            # Covers the child dying or timing out before it answers.
            self._warn_initialize_failed(str(exc))
            raise
        if "error" in resp:
            message = resp["error"].get("message", resp["error"])
            self._warn_initialize_failed(str(message))
            raise RuntimeError(f"ACP initialize failed: {message}")
        result = resp.get("result") or {}
        agent_caps = result.get("agentCapabilities") if isinstance(result, dict) else None
        if not isinstance(agent_caps, dict):
            agent_caps = {}
        prompt_caps = agent_caps.get("promptCapabilities")
        self._image_supported = bool(isinstance(prompt_caps, dict) and prompt_caps.get("image"))
        session_caps = agent_caps.get("sessionCapabilities")
        if not isinstance(session_caps, dict):
            session_caps = agent_caps.get("session_capabilities")
        if not isinstance(session_caps, dict):
            session_caps = {}
        self._resume_supported = (
            session_caps.get("resume") is not None and session_caps.get("resume") is not False
        )
        self._load_supported = bool(
            agent_caps.get("loadSession") or agent_caps.get("load_session")
        ) or (session_caps.get("load") is not None and session_caps.get("load") is not False)
        agent_meta = agent_caps.get("_meta")
        agy_meta = agent_meta.get("antigravity") if isinstance(agent_meta, dict) else None
        sp_meta = agy_meta.get("systemPrompt") if isinstance(agy_meta, dict) else None
        self._native_system_prompt_append = bool(
            isinstance(sp_meta, dict) and sp_meta.get("append") is True
        )
        self._image_supported = isinstance(prompt_caps, dict) and prompt_caps.get("image") is True
        self._embedded_context_supported = (
            isinstance(prompt_caps, dict) and prompt_caps.get("embeddedContext") is True
        )
        self._session_close_supported = (
            session_caps.get("close") is not None and session_caps.get("close") is not False
        )
        # Stash the advertised auth methods but do NOT authenticate here:
        # sending an unsolicited ``authenticate`` would change the handshake
        # for every agent that advertises methods informationally (or is
        # already authenticated via env/disk). ``_ensure_session`` reacts
        # only when ``session/new`` actually demands authentication.
        self._auth_advertisement = result if isinstance(result, dict) else {}
        self._note_start_efforts(result)
        self._initialized = True

    def _note_start_efforts(self, result: _AcpJsonObject) -> None:
        meta = result.get("_meta")
        omnigent = meta.get("omnigent") if isinstance(meta, dict) else None
        levels = omnigent.get("start_efforts") if isinstance(omnigent, dict) else None
        self._start_efforts = (
            [value for value in levels if isinstance(value, str) and value]
            if isinstance(levels, list)
            else []
        )

    async def _authenticate(self, method_id: str, *, timeout: float | None = None) -> None:
        """Send ACP ``authenticate`` with *method_id* and latch success.

        Called reactively from :meth:`_ensure_session` after ``session/new``
        reports that authentication is required — never proactively, so agents
        whose ``session/new`` already succeeds keep their handshake untouched.
        """
        auth_resp = await self._rpc(
            _AGENT_METHOD_AUTHENTICATE,
            {"methodId": method_id},
            timeout=self._config.init_timeout_s if timeout is None else timeout,
        )
        if "error" in auth_resp:
            error = auth_resp["error"]
            message = error.get("message", error) if isinstance(error, dict) else error
            raise RuntimeError(f"ACP authenticate failed: {message}")
        self._authenticated = True

    async def _authenticate_and_retry_session_rpc(
        self,
        method: str,
        resp: _AcpJsonObject,
        params: _AcpJsonObject,
        *,
        timeout: float | None = None,
    ) -> _AcpJsonObject:
        """Authenticate with an advertised headless method and retry *method* once."""
        method_id = _unattended_auth_method_id(self._auth_advertisement)
        if method_id is None:
            if self._auth_advertisement.get("authMethods"):
                error = resp["error"]
                message = error.get("message", error) if isinstance(error, dict) else error
                raise RuntimeError(
                    f"ACP {method} requires authentication, but the agent "
                    "advertises no headless auth method (browser-only or "
                    f"malformed authMethods): {message}"
                )
            return resp
        rpc_timeout = self._config.init_timeout_s if timeout is None else timeout
        await self._authenticate(method_id, timeout=rpc_timeout)
        return await self._rpc(method, params, timeout=rpc_timeout)

    def _has_advertised_browser_tools(self) -> bool:
        """Whether the live post-fit Omnigent MCP relay advertises any ``browser_*`` tool."""
        names = self._mcp.advertised_tool_names
        return bool(names and any(name.startswith("browser_") for name in names))

    def _has_advertised_panel_tool(self) -> bool:
        """Whether the live post-fit Omnigent MCP relay advertises ``open_in_panel``."""
        names = self._mcp.advertised_tool_names
        return bool(names and "open_in_panel" in names)

    def _effective_system_prompt(
        self,
        system_prompt: str,
        *,
        instruction_parts: Sequence[Any] | None = None,
    ) -> tuple[str, bool, bool]:
        """Gate generated browser and panel guidance on the post-fit advertised catalog.

        When structured ``instruction_parts`` are carried, only generated
        framework guidance parts are filtered/latched so authored paragraphs
        containing identical wording are never stripped.

        :returns: ``(effective_prompt, carries_browser, carries_panel)``.
        """
        from omnigent.runtime.prompt import (
            EMBEDDED_BROWSER_ONLY_INSTRUCTION,
            EMBEDDED_BROWSER_PRIORITY_INSTRUCTION,
            PANEL_FILE_REVIEW_INSTRUCTION,
            filter_guidance_parts,
        )

        has_browser = self._has_advertised_browser_tools()
        has_panel = self._has_advertised_panel_tool()
        if instruction_parts is not None:
            filtered, carries_browser, carries_panel = filter_guidance_parts(
                instruction_parts,
                has_browser=has_browser,
                has_panel=has_panel,
            )
            effective = "\n\n".join(part.text for part in filtered if part.text is not None)
            return effective, carries_browser, carries_panel

        if not system_prompt:
            return system_prompt, False, False
        if has_browser and has_panel:
            return (
                system_prompt,
                EMBEDDED_BROWSER_ONLY_INSTRUCTION in system_prompt,
                PANEL_FILE_REVIEW_INSTRUCTION in system_prompt,
            )

        rewritten: list[str] = []
        changed = False
        for part in system_prompt.split("\n\n"):
            if part == EMBEDDED_BROWSER_PRIORITY_INSTRUCTION:
                changed = True
                if has_browser:
                    rewritten.append(EMBEDDED_BROWSER_ONLY_INSTRUCTION)
                elif has_panel:
                    rewritten.append(PANEL_FILE_REVIEW_INSTRUCTION)
            elif (part == EMBEDDED_BROWSER_ONLY_INSTRUCTION and not has_browser) or (
                part == PANEL_FILE_REVIEW_INSTRUCTION and not has_panel
            ):
                changed = True
            else:
                rewritten.append(part)
        effective = "\n\n".join(rewritten) if changed else system_prompt
        return (
            effective,
            EMBEDDED_BROWSER_ONLY_INSTRUCTION in effective,
            PANEL_FILE_REVIEW_INSTRUCTION in effective,
        )

    def _session_system_prompt_meta(self, system_prompt: str) -> _AcpJsonObject | None:
        """Build native ``_meta`` system-prompt append payload when advertised."""
        if (
            not system_prompt
            or not self._config.inject_system_prompt
            or not self._native_system_prompt_append
        ):
            return None
        return {"antigravity": {"systemPrompt": {"append": system_prompt}}}

    def _bind_session_result(
        self,
        proc: asyncio.subprocess.Process | None,
        resp: _AcpJsonObject,
        *,
        fallback_session_id: str | None,
        method: str,
    ) -> str:
        """Bind a session id and option catalog from a session/new|resume|load reply."""
        result = resp.get("result", {})
        server_session_id = result.get("sessionId") if isinstance(result, dict) else None
        session_id = server_session_id or fallback_session_id
        if not session_id:
            raise RuntimeError(
                f"ACP {method} response missing sessionId: " + json.dumps(resp)[:200]
            )
        if self._proc is not proc or (proc is not None and proc.returncode is not None):
            raise RuntimeError(f"ACP {method} crossed process generation")
        self._session_id = session_id
        if self.ag_changed and self.ag_launch:
            self.ag_changed(self.ag_launch)
        if self._startup_session_updates:
            buffered = list(self._startup_session_updates)
            self._startup_session_updates.clear()
            for upd_sid, upd in buffered:
                if upd_sid != session_id:
                    continue
                if upd.get("sessionUpdate") == _UPDATE_AVAILABLE_COMMANDS:
                    self._note_available_commands(upd.get("availableCommands"))
                elif upd.get("sessionUpdate") == _UPDATE_USAGE:
                    self._note_usage_update(upd, in_turn=False)
        # Capture the agent's advertised model from session config options, so a
        # turn's usage can name it. Agents that report the model here (e.g. jcode) would
        # otherwise leave it unknown until a later config_option_update, leaving the
        # server unable to attribute per-model token usage for the turn.
        if isinstance(result, dict):
            self._note_session_models(result.get("models"))
            self._note_session_modes(result.get("modes"))
            self._note_config_options(result.get("configOptions"))
        self._initial_model = self._active_model
        self._update_effort_catalog()
        return self._session_id

    async def _ensure_session(
        self,
        *,
        resume_session_id: str | None = None,
        system_prompt: str = "",
        instruction_parts: Sequence[Any] | None = None,
    ) -> str:
        """Reattach (``session/resume`` or ``session/load``) or create an ACP session.

        When a prior session id is known and the agent advertises resume/load,
        prefer ``session/resume`` (no replay), then ``session/load`` (suppressing
        replayed updates), falling back to a fresh ``session/new`` on any error.
        """
        if self._session_id is not None:
            return self._session_id

        proc = self._proc

        mcp_servers = self._session_mcp_servers()
        effective_system_prompt, sp_has_browser, sp_has_panel = self._effective_system_prompt(
            system_prompt,
            instruction_parts=instruction_parts,
        )
        sp_meta = self._session_system_prompt_meta(effective_system_prompt)
        sp_carries_browser_guidance = sp_meta is not None and sp_has_browser
        sp_carries_panel_guidance = sp_meta is not None and sp_has_panel
        candidate_id = resume_session_id or self._last_session_id

        if candidate_id:
            # Cap reattach attempts (including auth retry) so a stalled or
            # failing reattach leaves budget for cold session/new fallback.
            reattach_timeout = min(15.0, self._config.init_timeout_s / 4.0)
            if self._resume_supported:
                resume_params: _AcpJsonObject = {
                    "sessionId": candidate_id,
                    "cwd": self._cwd,
                    "mcpServers": mcp_servers,
                }
                if sp_meta is not None:
                    resume_params["_meta"] = sp_meta
                try:
                    async with asyncio.timeout(reattach_timeout):
                        resp = await self._rpc(
                            _AGENT_METHOD_SESSION_RESUME,
                            resume_params,
                            timeout=reattach_timeout,
                        )
                        if (
                            "error" in resp
                            and not self._authenticated
                            and _is_auth_required_error(resp["error"])
                        ):
                            resp = await self._authenticate_and_retry_session_rpc(
                                _AGENT_METHOD_SESSION_RESUME,
                                resp,
                                resume_params,
                                timeout=reattach_timeout,
                            )
                except (TimeoutError, RuntimeError) as exc:
                    logger.warning(
                        "acp[%s] session/resume failed for %s (%s); trying fallback",
                        self._config.name,
                        candidate_id,
                        exc or f"timed out after {reattach_timeout:.1f}s",
                    )
                    resp = {"error": {"message": str(exc) or "session/resume timed out"}}
                if "error" not in resp:
                    session_id = self._bind_session_result(
                        proc,
                        resp,
                        fallback_session_id=candidate_id,
                        method=_AGENT_METHOD_SESSION_RESUME,
                    )
                    self._last_session_id = session_id
                    self._session_context_established = True
                    self._system_prompt_sent = True
                    self._native_system_prompt_sent = sp_meta is not None
                    if sp_carries_browser_guidance:
                        self._browser_guidance_sent = True
                    if sp_carries_panel_guidance:
                        self._panel_guidance_sent = True
                    return session_id
                logger.info(
                    "acp[%s] session/resume failed for %s (%s); trying fallback",
                    self._config.name,
                    candidate_id,
                    resp["error"].get("message", resp["error"])
                    if isinstance(resp["error"], dict)
                    else resp["error"],
                )

            if self._load_supported:
                load_params: _AcpJsonObject = {
                    "sessionId": candidate_id,
                    "cwd": self._cwd,
                    "mcpServers": mcp_servers,
                }
                if sp_meta is not None:
                    load_params["_meta"] = sp_meta
                self._replaying_load = True
                try:
                    async with asyncio.timeout(reattach_timeout):
                        resp = await self._rpc(
                            _AGENT_METHOD_SESSION_LOAD,
                            load_params,
                            timeout=reattach_timeout,
                        )
                        if (
                            "error" in resp
                            and not self._authenticated
                            and _is_auth_required_error(resp["error"])
                        ):
                            resp = await self._authenticate_and_retry_session_rpc(
                                _AGENT_METHOD_SESSION_LOAD,
                                resp,
                                load_params,
                                timeout=reattach_timeout,
                            )
                except (TimeoutError, RuntimeError) as exc:
                    logger.warning(
                        "acp[%s] session/load failed for %s (%s); falling back to new",
                        self._config.name,
                        candidate_id,
                        exc or f"timed out after {reattach_timeout:.1f}s",
                    )
                    resp = {"error": {"message": str(exc) or "session/load timed out"}}
                finally:
                    self._replaying_load = False
                if "error" not in resp:
                    session_id = self._bind_session_result(
                        proc,
                        resp,
                        fallback_session_id=candidate_id,
                        method=_AGENT_METHOD_SESSION_LOAD,
                    )
                    self._last_session_id = session_id
                    self._session_context_established = True
                    self._system_prompt_sent = True
                    self._native_system_prompt_sent = sp_meta is not None
                    if sp_carries_browser_guidance:
                        self._browser_guidance_sent = True
                    if sp_carries_panel_guidance:
                        self._panel_guidance_sent = True
                    return session_id
                logger.info(
                    "acp[%s] session/load failed for %s (%s); falling back to cold session/new",
                    self._config.name,
                    candidate_id,
                    resp["error"].get("message", resp["error"])
                    if isinstance(resp["error"], dict)
                    else resp["error"],
                )

            self._last_session_id = None

        params: _AcpJsonObject = {
            "cwd": self._cwd,
            # ACP requires this field even with no per-session MCP servers; the
            # helper returns [] when Omnigent MCP is disabled.
            "mcpServers": mcp_servers,
        }
        client_id: str | None = None
        if self._config.session_id_mode == "client":
            client_id = secrets.token_urlsafe(16)
            params["sessionId"] = client_id
        if self._config.send_model_in_session_new and self._config.model:
            params["model"] = self._config.model
        if sp_meta is not None:
            params["_meta"] = sp_meta

        resp = await self._rpc(
            _AGENT_METHOD_SESSION_NEW, params, timeout=self._config.init_timeout_s
        )
        if "error" in resp and not self._authenticated and _is_auth_required_error(resp["error"]):
            resp = await self._authenticate_and_retry_session_rpc(
                _AGENT_METHOD_SESSION_NEW, resp, params
            )
        if "error" in resp:
            raise RuntimeError(
                f"ACP session/new failed: {resp['error'].get('message', resp['error'])}"
            )
        session_id = self._bind_session_result(
            proc,
            resp,
            fallback_session_id=client_id,
            method=_AGENT_METHOD_SESSION_NEW,
        )
        self._native_system_prompt_sent = sp_meta is not None
        if sp_carries_browser_guidance:
            self._browser_guidance_sent = True
        if sp_carries_panel_guidance:
            self._panel_guidance_sent = True
        return session_id

    def _note_session_models(self, models: object) -> None:
        """Record the model catalog an agent returns from ``session/new``.

        Agents advertise model selection one of two ways: a ``model`` session
        config option (see :meth:`_note_config_options`), or a ``models`` object
        here carrying ``availableModels`` and ``currentModelId``. Agents using the
        latter never emit ``config_option_update``, so without this their model
        stays on the agent's own default and a ``/model`` pick is silently
        dropped — which also leaves the agent billing whatever it defaulted to.

        :param models: The ``models`` value from ``session/new``'s result.
        """
        if not isinstance(models, dict):
            return
        available = models.get("availableModels")
        if isinstance(available, list):
            for entry in available:
                if isinstance(entry, dict):
                    model_id = entry.get("modelId")
                    if isinstance(model_id, str) and model_id:
                        self._session_model_ids.add(model_id)
        current = models.get("currentModelId")
        if isinstance(current, str) and current and self._model_config_option_id is None:
            # A live config-option notification may precede this legacy snapshot.
            self._active_model = current
            self._model_report_revision += 1
            if self._initial_model is None:
                self._initial_model = current
        if self._session_model_ids and not any(
            row["id"] != "__default__" for row in self._model_options
        ):
            self._model_options = [{"id": mid} for mid in sorted(self._session_model_ids)]
            self._update_effort_catalog()

    def _mcp_tool_executor(self) -> _ToolExecutor | None:
        if self._tool_executor is None:
            return None
        return (
            self._dispatch_bridge_tool if self._managed_agy else self._dispatch_guarded_bridge_tool
        )

    def _refresh_bridge_tool_aliases(self) -> None:
        if not self._mcp_server_names:
            self._bridge_tool_aliases = frozenset()
            self._bridge_tool_alias_map = {}
            return
        advertised = self._mcp.advertised_tool_names
        tools = (
            set(advertised)
            if advertised is not None
            else {
                name
                for name in (spec.get("name") for spec in (self._omnigent_tools or []))
                if isinstance(name, str) and name
            }
        )
        # Agents name a bridged tool one of several ways; accept every shape we have
        # seen, plus the bare name for agents that report it unprefixed.
        alias_map: dict[str, str] = {tool: tool for tool in tools}
        for server in self._mcp_server_names:
            for tool in tools:
                for alias in (
                    f"mcp_{server}_{tool}",
                    f"mcp__{server}__{tool}",
                    f"{server}__{tool}",
                ):
                    alias_map[alias] = tool
        self._bridge_tool_alias_map = alias_map
        self._bridge_tool_aliases = frozenset(alias_map)

    def _session_mcp_servers(self) -> list[_AcpJsonObject]:
        """Build ``session/new.mcpServers`` and snapshot the bridge aliases.

        Relay creation and tool-call classification happen here together so they
        cannot drift apart. No entries means no aliases, so with Omnigent MCP
        disabled every call classifies as agent-native.
        """
        mcp_servers: list[_AcpJsonObject] = []
        if self._config.omnigent_mcp:
            mcp_servers = self._mcp.session_new_servers(
                tools=self._omnigent_tools,
                tool_executor=self._mcp_tool_executor(),
                loop=asyncio.get_event_loop(),
                enabled=True,
                compact_for_agy=self._is_agy_acp,
            )
        servers = {str(s.get("name", "")) for s in mcp_servers if isinstance(s, dict)}
        servers.discard("")
        self._mcp_server_names = frozenset(servers)
        self._refresh_bridge_tool_aliases()
        return mcp_servers

    async def _sync_session_mcp_tools(self) -> None:
        """Keep the running Omnigent MCP relay aligned with this turn's tool surface."""
        if not self._config.omnigent_mcp:
            return
        await self._mcp.sync_tools(
            tools=self._omnigent_tools,
            tool_executor=self._mcp_tool_executor(),
            compact_for_agy=self._is_agy_acp,
        )
        self._refresh_bridge_tool_aliases()

    async def _dispatch_guarded_bridge_tool(
        self, name: str, arguments: _AcpJsonObject
    ) -> _AcpJsonObject:
        """Veto bridged MCP calls during keep-warm; pass through on normal turns."""
        if self._keep_warm_active:
            self._keep_warm_tool_attempted = True
            return {"error": "Tools are disabled during keep-warm ping."}
        executor = self._tool_executor
        if executor is None:
            return {"error": "No active ACP tool executor."}
        return await executor(name, arguments)

    def _originating_bridge_call_id(self, name: str, arguments: _AcpJsonObject) -> str | None:
        """Match a relay callback to its observed ACP call, never to an unrelated FIFO head."""
        for call_id, (cached_name, cached_arguments) in self._bridge_call_origins.items():
            if cached_name == name and _same_json_value(cached_arguments, arguments):
                return call_id
        return None

    async def _dispatch_bridge_tool(self, name: str, arguments: _AcpJsonObject) -> _AcpJsonObject:
        """Review and execute the same advertised MCP request."""
        if name == CALL_TOOL and self._mcp.meta_exposure_enabled:
            try:
                bound = self._bound_omnigent_call({"name": name, "rawInput": arguments})
            except _AcpToolCallError as exc:
                return {"error": str(exc)}
            if bound is not None:
                name, arguments = bound
        if self._keep_warm_active:
            self._keep_warm_tool_attempted = True
            return {"error": "Tools are disabled during keep-warm ping."}
        executor = self._tool_executor
        session_id, prompt_id = self._session_id, self._active_turn_prompt_id
        if (
            executor is None
            or session_id is None
            or prompt_id is None
            or not self._turn_accepts_permissions
        ):
            return {"error": "No active ACP turn for Omnigent tool dispatch."}
        reviewed_arguments = copy.deepcopy(arguments)
        originating_call_id = self._originating_bridge_call_id(name, reviewed_arguments)
        call_id = originating_call_id or f"mcp:{secrets.token_hex(16)}"
        if originating_call_id is not None:
            self._bridge_call_origins.pop(originating_call_id, None)
        if not name.startswith("sys_"):
            return await executor(name, reviewed_arguments, call_id=call_id)  # type: ignore[call-arg]

        bound_call = {
            "call_id": call_id,
            "name": name,
            "arguments": reviewed_arguments,
            "bridge_tool": True,
        }
        params = {
            "options": [
                {"kind": "allow_once", "optionId": "allow", "name": "Allow once"},
                {"kind": "reject_once", "optionId": "decline", "name": "Reject"},
            ]
        }
        timeout = _ACP_RELAY_APPROVAL_TIMEOUT_SECONDS
        try:
            with pause_tool_call_deadline(timeout):
                async with asyncio.timeout(timeout):
                    allowed, _, reason = await self._evaluate_permission(params, bound_call)
        except TimeoutError:
            return {"error": "Denied by permission mode (acp): Tool approval timed out."}
        if allowed is not True:
            return {"error": reason or "Denied by permission mode (acp): Tool approval declined."}
        if (
            not self._turn_accepts_permissions
            or self._session_id != session_id
            or self._active_turn_prompt_id != prompt_id
            or not _same_json_value(reviewed_arguments, arguments)
        ):
            return {"error": "Denied by permission mode (acp): Tool request or turn changed."}
        return await executor(name, reviewed_arguments, call_id=call_id)  # type: ignore[call-arg]

    # ------------------------------------------------------------------
    # Server-initiated requests (agent → client)
    # ------------------------------------------------------------------

    async def _respond_to_agent_request(self, request: _AcpJsonObject) -> None:
        """Answer a server-initiated ACP request from the agent.

        - ``session/request_permission`` — decide via Omnigent's TOOL_CALL policy
          + human-consent elicitation (:meth:`_decide_permission`), then select
          the matching allow/reject option. NOT a blind approve.
        - ``fs/read_text_file`` / ``fs/write_text_file`` — when fs delegation is
          advertised, execute through the Omnigent OSEnvironment so the spec's
          sandbox read/write roots are enforced. Off → never arrive.
        - anything else — reply with JSON-RPC ``method not found`` so the agent
          fails loudly rather than acting on empty data.
        """
        req_id = request.get("id")
        method = request.get("method", "")
        params = request.get("params", {}) or {}
        logger.debug("acp[%s] agent request: method=%s id=%s", self._config.name, method, req_id)

        result: _AcpJsonObject | None = None
        error: _AcpJsonObject | None = None
        try:
            if self._keep_warm_active:
                self._keep_warm_tool_attempted = True
                if method == _AGENT_REQUEST_REQUEST_PERMISSION:
                    result = {"outcome": {"outcome": "cancelled"}}
                else:
                    raise _AcpRequestError(-32000, "Tools are disabled during keep-warm ping.")
            elif method == _AGENT_REQUEST_REQUEST_PERMISSION:
                tool_call = params.get("toolCall")
                call_id = tool_call.get("toolCallId") if isinstance(tool_call, dict) else None
                if self._is_agy_acp and self._is_agy_interaction_shaped(params):
                    result = await self._handle_agy_interaction_request(params)
                    outcome = result.get("outcome")
                    if isinstance(outcome, dict) and outcome.get("outcome") != "selected":
                        if isinstance(call_id, str) and call_id:
                            self._denied_turn_tools.add(call_id)
                elif isinstance(call_id, str) and call_id in self._answered_permission_calls:
                    # A retry (including a changed payload) cannot reuse a one-shot grant.
                    result = {"outcome": {"outcome": "cancelled"}}
                else:
                    # Claim before the first await so concurrent requests share the same fence.
                    if isinstance(call_id, str) and call_id:
                        self._answered_permission_calls.add(call_id)
                    allow, option_id, denial_reason = await self._decide_permission_detail(params)
                    if allow is not True and isinstance(call_id, str) and call_id:
                        self._denied_turn_tools.add(call_id)
                    if (
                        allow is None
                        or (
                            self._config.host_permission_tier
                            and not self._turn_accepts_permissions
                        )
                        or (
                            self._turn_cancel_event is not None
                            and self._turn_cancel_event.is_set()
                        )
                        or (
                            self._post_prompt_wait_active
                            and self._post_prompt_deadline is not None
                            and self._now() >= self._post_prompt_deadline
                        )
                    ):
                        result = {"outcome": {"outcome": "cancelled"}}
                    elif self._config.host_permission_tier and not allow and option_id is None:
                        raise _AcpRequestError(
                            -32000,
                            denial_reason
                            or (
                                "Denied by permission mode: "
                                "Omnigent did not authorize this tool call."
                            ),
                        )
                    else:
                        result = self._permission_outcome(params, allow=allow, option_id=option_id)
                    if (
                        allow is True
                        and result["outcome"]["outcome"] == "cancelled"
                        and isinstance(call_id, str)
                        and call_id
                    ):
                        self._authorized_read_calls.pop(call_id, None)
                        self._denied_permission_calls.add(call_id)
                        self._denied_turn_tools.add(call_id)
            elif method == "fs/read_text_file" and self._fs_delegation:
                result = await self._handle_fs_read(params)
            elif method == "fs/write_text_file" and self._fs_delegation:
                result = await self._handle_fs_write(params)
            else:
                error = {
                    "code": -32601,
                    "message": f"omnigent: unsupported ACP request method {method!r}",
                }
        except _AcpRequestError as exc:
            error = {"code": exc.code, "message": exc.message}
        except Exception as exc:  # noqa: BLE001
            logger.debug("acp[%s] agent request %s failed: %s", self._config.name, method, exc)
            error = {"code": -32603, "message": f"{method} failed: {exc}"}

        reply: _AcpJsonObject = {"jsonrpc": "2.0", "id": req_id}
        if error is not None:
            reply["error"] = error
        else:
            reply["result"] = result
        await self._send(reply)

    # ------------------------------------------------------------------
    # Filesystem delegation (agent → client, when fs capability advertised)
    # ------------------------------------------------------------------

    async def _ensure_os_environment(self) -> OSEnvironment:
        """Lazily create the OSEnvironment backing fs delegation."""
        if self._os_environment is None:
            env = create_os_environment(self._os_env)
            if env is None:
                raise _AcpRequestError(-32603, "omnigent: no os_env for fs delegation")
            self._os_environment = env
        return self._os_environment

    async def _handle_fs_read(self, params: _AcpJsonObject) -> _AcpJsonObject:
        """Serve an ACP ``fs/read_text_file`` by reading through the OSEnvironment.

        ACP params ``{path, line?, limit?}`` (1-based start line, max line count;
        both optional → whole file) map onto :meth:`OSEnvironment.read`.
        """
        path = params.get("path")
        if not isinstance(path, str) or not path:
            raise _AcpRequestError(-32602, "fs/read_text_file requires a string 'path'")
        line = params.get("line")
        limit = params.get("limit")
        offset = line if isinstance(line, int) and line >= 1 else 1
        read_limit = limit if isinstance(limit, int) and limit >= 1 else None

        env = await self._ensure_os_environment()
        result = await env.read(path, offset=offset, limit=read_limit)
        if "error" in result:
            message = str(result["error"])
            code = _ACP_RESOURCE_NOT_FOUND_CODE if _looks_like_missing_file(message) else -32603
            raise _AcpRequestError(code, message)
        if result.get("encoding") != "utf-8":
            raise _AcpRequestError(-32603, f"{path}: not a UTF-8 text file")
        return {"content": result.get("content", "")}

    async def _handle_fs_write(self, params: _AcpJsonObject) -> _AcpJsonObject:
        """Serve an ACP ``fs/write_text_file`` by writing through the OSEnvironment.

        ACP params ``{path, content}``; the write goes through the helper so the
        spec's sandbox write roots are enforced at the Python layer.
        """
        path = params.get("path")
        content = params.get("content")
        if not isinstance(path, str) or not path:
            raise _AcpRequestError(-32602, "fs/write_text_file requires a string 'path'")
        if not isinstance(content, str):
            raise _AcpRequestError(-32602, "fs/write_text_file requires string 'content'")

        env = await self._ensure_os_environment()
        result = await env.write(path, content)
        if "error" in result:
            raise _AcpRequestError(-32603, str(result["error"]))
        return {}

    # ------------------------------------------------------------------
    # Permission (session/request_permission) → policy + elicitation
    # ------------------------------------------------------------------

    def _extract_tool_call(self, params: _AcpJsonObject) -> tuple[str, _AcpJsonObject]:
        """Pull ``(tool_name, tool_input)`` from a ``session/request_permission``.

        ACP's ``toolCall`` carries a machine ``name``, human ``title``, ``kind``
        and ``rawInput``; resolve an advertised machine alias before display text
        or kind. An agent may instead send the request bare, carrying only
        ``toolCallId``, so fall back to what the originating ``tool_call`` update
        reported for that id — it always arrives first. Without that fallback a
        bare request degrades to ``"tool"`` with no arguments, so the approval
        card cannot say what is about to run and no TOOL_CALL policy rule can
        match it (rules gate on the tool name, then read its arguments).

        (Vendor-specific ``_meta`` tool names — e.g. Goose's
        ``_meta.goose.toolCall.toolName`` — are not read here; ``title`` is the
        portable name and ``toolCallId`` the portable correlation.)
        """
        tool_call = params.get("toolCall") or {}
        call_id = tool_call.get("toolCallId")
        call_id = call_id if isinstance(call_id, str) else None
        name = (
            tool_call.get("title")
            or tool_call.get("kind")
            or (self._tool_names.get(call_id) if call_id else None)
            or "tool"
        )
        args = tool_call.get("rawInput")
        if not isinstance(args, dict):
            cached = self._tool_inputs.get(call_id) if call_id else None
            args = cached if isinstance(cached, dict) else {}
        candidates: list[_AcpJsonObject] = []
        if self._is_agy_acp:
            machine_name = tool_call.get("name")
            if isinstance(machine_name, str):
                candidates.append({"name": machine_name, "rawInput": args})
        title = tool_call.get("title")
        if isinstance(title, str):
            candidates.append({"title": title, "rawInput": args})
        for candidate in candidates:
            bound = self._bound_omnigent_call(candidate)
            if bound is not None:
                return bound
        if (
            self._is_agy_acp
            and self._mcp.meta_exposure_enabled
            and call_id
            and self._tool_names.get(call_id) == CALL_TOOL
        ):
            return self._validate_meta_tool_arguments(args)
        return str(name), args

    @property
    def _bypass_permissions(self) -> bool:
        """Whether the user opted out of approval cards for this agent.

        Mirrors :class:`~omnigent.inner.claude_sdk_executor.ClaudeSDKExecutor`'s
        ``can_use_tool`` stance: ``"bypassPermissions"`` and nothing else, so the ``"auto"``
        default keeps prompting. (Cursor also treats ``"auto"`` as no-prompt;
        ACP agents ask only about actions they consider permission-worthy, so
        silencing the default would drop meaningful prompts.)
        """
        return self._config.permission_mode == "bypassPermissions"

    @property
    def _is_agy_acp(self) -> bool:
        return is_antigravity_acp_command(self._config.command)

    @property
    def _managed_agy(self) -> bool:
        return self._config.host_permission_tier and Path(self._argv[0]).stem.lower() == "agy"

    def _anchor_workspace_fd(self) -> None:
        """Pin a trusted workspace directory descriptor (POSIX) or root handle (Windows)."""
        self._close_workspace_fd()
        if not self._is_agy_acp:
            return
        if IS_WINDOWS:
            handle = _open_windows_workspace_handle(self._cwd)
            if handle is None:
                return
            root_norm = _windows_final_handle_path_raw(handle)
            if root_norm is None:
                _close_windows_handle(handle)
                return
            self._workspace_win_handle = handle
            self._workspace_real_path = root_norm
            return
        o_directory = getattr(os, "O_DIRECTORY", 0)
        o_cloexec = getattr(os, "O_CLOEXEC", 0)
        if not (o_directory and os.open in os.supports_dir_fd):
            return
        try:
            cwd_real = os.path.realpath(self._cwd)
            self._workspace_dir_fd = os.open(cwd_real, os.O_RDONLY | o_directory | o_cloexec)
            self._workspace_real_path = cwd_real
        except (OSError, ValueError):
            self._workspace_dir_fd = None
            self._workspace_real_path = None

    def _close_workspace_fd(self) -> None:
        fd = self._workspace_dir_fd
        win_handle = self._workspace_win_handle
        self._workspace_dir_fd = None
        self._workspace_win_handle = None
        self._workspace_real_path = None
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)
        if win_handle is not None:
            _close_windows_handle(win_handle)

    def _note_agy_interaction_activity(self, session_id: object, update: _AcpJsonObject) -> None:
        """Track live updates on ``interaction_*`` ids while an elicitation card may be open."""
        if self._session_id is not None and session_id != self._session_id:
            return
        if update.get("sessionUpdate") not in (_UPDATE_TOOL_CALL, _UPDATE_TOOL_CALL_UPDATE):
            return
        call_id = update.get("toolCallId")
        if not isinstance(call_id, str) or not call_id.startswith("interaction_"):
            return
        raw_input = update.get("rawInput")
        if update.get("kind") not in (None, "other") or (
            raw_input is not None and raw_input != {}
        ):
            self._tainted_interaction_calls.add(call_id)
        if update.get("status") in (_TOOL_STATUS_COMPLETED, _TOOL_STATUS_FAILED, "cancelled"):
            self._observed_terminal_calls.add(call_id)

    @staticmethod
    def _is_agy_interaction_shaped(params: _AcpJsonObject) -> bool:
        """True when a permission request is question-shaped (never a tool approval)."""
        tool_call = params.get("toolCall")
        if not isinstance(tool_call, dict):
            return False
        call_id = tool_call.get("toolCallId")
        if not isinstance(call_id, str) or not call_id.startswith("interaction_"):
            return False
        if tool_call.get("kind") not in (None, "other"):
            return False
        raw_input = tool_call.get("rawInput")
        return raw_input is None or raw_input == {}

    def _is_agy_interaction_request(self, params: _AcpJsonObject) -> bool:
        """True for a clean, non-tainted, non-terminal AG ACP ``interaction_*`` question."""
        if not self._is_agy_interaction_shaped(params):
            return False
        tool_call = params.get("toolCall")
        assert isinstance(tool_call, dict)
        call_id = tool_call.get("toolCallId")
        assert isinstance(call_id, str)
        if (
            call_id in self._tainted_interaction_calls
            or call_id in self._observed_terminal_calls
            or call_id in self._terminal_permission_calls
        ):
            return False
        observed = self._permission_calls.get(call_id)
        if observed is not None:
            obs_input = observed.get("rawInput")
            if observed.get("kind") not in (None, "other") or (
                obs_input is not None and obs_input != {}
            ):
                return False
        raw_meta = self._tool_raw_meta.get(call_id)
        if raw_meta is not None:
            meta_input = raw_meta.get("raw_input")
            if raw_meta.get("kind") not in (None, "other") or (
                meta_input is not None and meta_input != {}
            ):
                return False
        cached_input = self._tool_inputs.get(call_id)
        if cached_input is not None and cached_input != {}:
            return False
        return True

    @staticmethod
    def _build_agy_display_options(
        parsed_options: list[tuple[str, str]],
    ) -> list[tuple[str, str]] | None:
        """Build strictly unique display labels for an AG question card, or None on collision."""

        def _disambiguate(base: str, opt_id: str) -> str:
            suffix = f" ({opt_id})"
            if len(suffix) >= _AGY_QUESTION_LABEL_LIMIT:
                return _bound_agy_text(opt_id, _AGY_QUESTION_LABEL_LIMIT)
            max_base = _AGY_QUESTION_LABEL_LIMIT - len(suffix)
            prefix = _bound_agy_text(base, max_base) if len(base) > max_base else base
            return f"{prefix}{suffix}"

        labels = [base for _, base in parsed_options]
        for _ in range(2):
            counts: dict[str, int] = {}
            for lbl in labels:
                counts[lbl] = counts.get(lbl, 0) + 1
            if all(c == 1 for c in counts.values()):
                return [
                    (lbl, opt_id) for lbl, (opt_id, _) in zip(labels, parsed_options, strict=True)
                ]
            labels = [
                _disambiguate(lbl, opt_id) if counts[lbl] > 1 else lbl
                for lbl, (opt_id, _) in zip(labels, parsed_options, strict=True)
            ]
        if len(set(labels)) != len(labels):
            return None
        return [(lbl, opt_id) for lbl, (opt_id, _) in zip(labels, parsed_options, strict=True)]

    async def _handle_agy_interaction_request(self, params: _AcpJsonObject) -> _AcpJsonObject:
        """Route an AG ACP ``interaction_*`` request to an Omnigent question card."""
        cancelled: _AcpJsonObject = {"outcome": {"outcome": "cancelled"}}
        tool_call = params.get("toolCall")
        if not isinstance(tool_call, dict):
            return cancelled
        call_id = tool_call.get("toolCallId")
        if not isinstance(call_id, str) or not call_id:
            return cancelled
        req_session_id = params.get("sessionId")
        orig_prompt_id = self._active_turn_prompt_id
        if (
            orig_prompt_id is None
            or not self._turn_accepts_permissions
            or self._session_id is None
            or req_session_id != self._session_id
            or call_id in self._answered_permission_calls
        ):
            return cancelled
        # A cancelled question must not return as a tool request under the same id.
        self._answered_permission_calls.add(call_id)
        if not self._is_agy_interaction_request(params):
            return cancelled
        self._permission_calls.pop(call_id, None)

        options = self._permission_options(params)
        if not options:
            return cancelled
        seen_ids: set[str] = set()
        parsed_options: list[tuple[str, str]] = []
        for opt in options:
            option_id = opt.get("optionId")
            if not isinstance(option_id, str) or not option_id.strip() or option_id in seen_ids:
                return cancelled
            seen_ids.add(option_id)
            raw_name = opt.get("name")
            base_label = (
                raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else option_id
            )
            parsed_options.append(
                (option_id, _bound_agy_text(base_label, _AGY_QUESTION_LABEL_LIMIT))
            )

        handler = self._form_elicitation_handler
        if handler is None:
            return cancelled

        display_options = self._build_agy_display_options(parsed_options)
        if display_options is None:
            return cancelled
        label_to_id = dict(display_options)
        if len(label_to_id) != len(display_options):
            return cancelled

        raw_title = tool_call.get("title")
        question_text = _bound_agy_text(
            raw_title.strip()
            if isinstance(raw_title, str) and raw_title.strip()
            else "Choose an option.",
            _AGY_QUESTION_TEXT_LIMIT,
        )

        from omnigent.server.schemas import ElicitationRequestParams

        elicit_params = ElicitationRequestParams(
            mode="form",
            message="Antigravity needs your input",
            requestedSchema=None,
            url=None,
            phase="agy_ask_question",
            policy_name="agy_acp_ask_question",
            ask_user_question={
                "questions": [
                    {
                        "id": call_id,
                        "header": "Question",
                        "question": question_text,
                        "options": [{"label": label} for label, _ in display_options],
                        "multiSelect": False,
                        "isOther": False,
                    }
                ]
            },
        )
        orig_session_id = self._session_id
        result = await handler(f"elicit_acp_{secrets.token_hex(12)}", elicit_params)
        if (
            self._session_id != orig_session_id
            or self._active_turn_prompt_id != orig_prompt_id
            or not self._turn_accepts_permissions
            or call_id in self._terminal_permission_calls
            or call_id in self._observed_terminal_calls
            or not self._is_agy_interaction_request(params)
        ):
            return cancelled
        if result is None or result.action != "accept" or not isinstance(result.content, dict):
            return cancelled

        raw_answer = result.content.get(call_id)
        if raw_answer is None:
            raw_answer = result.content.get(question_text)
        if isinstance(raw_answer, list):
            if len(raw_answer) != 1 or not isinstance(raw_answer[0], str):
                return cancelled
            answer = raw_answer[0]
        elif isinstance(raw_answer, str):
            answer = raw_answer
        else:
            return cancelled
        if not answer:
            return cancelled

        matched_id = label_to_id.get(answer)
        if matched_id is not None:
            return {"outcome": {"outcome": "selected", "optionId": matched_id}}
        return cancelled

    @staticmethod
    def _permission_options(params: _AcpJsonObject) -> list[_AcpJsonObject]:
        """The agent's offered options, each an ``{optionId, name, kind}`` dict."""
        return [o for o in (params.get("options") or []) if isinstance(o, dict)]

    def _note_permission_update(self, session_id: object, update: _AcpJsonObject) -> None:
        """Track the latest pending operation even while a policy decision is in flight."""
        if self._session_id is None or session_id != self._session_id:
            return
        kind, call_id = update.get("sessionUpdate"), update.get("toolCallId")
        if kind not in (_UPDATE_TOOL_CALL, _UPDATE_TOOL_CALL_UPDATE) or not (
            isinstance(call_id, str) and call_id
        ):
            return
        status = update.get("status")
        if status not in (None, "pending"):
            self._permission_calls.pop(call_id, None)
            if (
                status in (_TOOL_STATUS_COMPLETED, _TOOL_STATUS_FAILED, "cancelled")
                and self._config.host_permission_tier
                and is_antigravity_acp_command(self._config.command)
            ):
                self._terminal_permission_calls.add(call_id)
            return
        if call_id in self._terminal_permission_calls:
            return
        if kind == _UPDATE_TOOL_CALL:
            self._permission_calls[call_id] = copy.deepcopy(update)
            return
        is_agy = is_antigravity_acp_command(self._config.command)
        pending = self._permission_calls.get(call_id)
        if pending is None:
            if (
                self._config.host_permission_tier
                and is_agy
                and status == "pending"
                and call_id not in self._answered_permission_calls
            ):
                self._permission_calls[call_id] = {
                    key: copy.deepcopy(update[key])
                    for key in ("kind", "name", "title", "rawInput")
                    if update.get(key) is not None
                }
            return
        same_value = _same_json_value if is_agy else operator.eq
        changes = {
            key: update[key]
            for key in ("kind", "name", "title", "rawInput")
            if update.get(key) is not None and not same_value(update[key], pending.get(key))
        }
        if changes:
            self._permission_calls[call_id] = {**pending, **copy.deepcopy(changes)}

    def _bound_permission_call(self, params: _AcpJsonObject) -> _AcpJsonObject | None:
        """Bind a permission request to the pending tool event, never its display title."""

        def reject(reason: str, field: str = "none") -> None:
            logger.info("acp permission binding rejected: reason=%s field=%s", reason, field)

        if not self._turn_accepts_permissions:
            return reject("inactive_turn")
        if self._session_id is None or params.get("sessionId") != self._session_id:
            return reject("session_mismatch", "sessionId")
        call = params.get("toolCall")
        if not isinstance(call, dict):
            return reject("invalid_request_type", "toolCall")
        if not isinstance(call.get("toolCallId"), str):
            return reject("invalid_request_type", "toolCallId")
        call_id = call["toolCallId"]
        if call_id in self._answered_permission_calls:
            return reject("already_answered", "toolCallId")
        observed = self._permission_calls.get(call_id)
        if observed is None:
            return reject("missing_pending_call", "toolCallId")
        self._answered_permission_calls.add(call_id)
        is_agy = is_antigravity_acp_command(self._config.command)
        if is_agy and not isinstance(call.get("rawInput"), dict):
            return reject("invalid_request_type", "rawInput")
        same_value = _same_json_value if is_agy else operator.eq
        for key in ("kind", "name", "title", "rawInput"):
            if call.get(key) is None or same_value(call[key], observed.get(key)):
                continue
            if (
                key == "rawInput"
                and IS_WINDOWS
                and self._managed_agy
                and observed.get("kind") == "edit"
                and observed.get("name") == "edit_file"
                and _same_agy_windows_edit_arguments(call[key], observed.get(key))
            ):
                continue
            return reject("field_mismatch", key)
        arguments = observed.get("rawInput")
        if not isinstance(arguments, dict):
            return reject("invalid_pending_type", "rawInput")
        kind = observed.get("kind")
        if kind is not None and not isinstance(kind, str):
            return reject("invalid_pending_type", "kind")
        bridge_tool = None
        if is_agy:
            agy_tool = self._validate_agy_permission_tool(kind, observed.get("name"), arguments)
            if self._managed_agy and (agy_tool is None or agy_tool[0] == "unknown"):
                bound_omnigent = self._bound_omnigent_call(observed)
                if bound_omnigent is not None:
                    bridge_tool, arguments = bound_omnigent
                    if bridge_tool in _ACP_OMNIGENT_OS_KINDS:
                        from omnigent.tools.builtins.os_env import OS_ENV_TOOL_TYPES

                        if (
                            kind in _ACP_KNOWN_TOOL_KINDS
                            and _ACP_OMNIGENT_OS_KINDS[bridge_tool] != kind
                        ):
                            return reject("bridge_kind_mismatch", "kind")
                        schema = next(
                            tool.get_schema()["function"]["parameters"]
                            for tool in OS_ENV_TOOL_TYPES
                            if tool.name() == bridge_tool
                        )
                        if arguments.keys() - schema["properties"].keys():
                            return reject("invalid_bridge_arguments", "rawInput")
                    agy_tool = bridge_tool, arguments
            if agy_tool is None:
                return reject("invalid_agy_arguments", "rawInput")
            name, arguments = agy_tool
        elif kind == "execute":
            if not isinstance(arguments.get("CommandLine"), str):
                return reject("invalid_pending_type", "CommandLine")
            name = "run_command"
        elif kind == "read":
            if not isinstance(arguments.get("AbsolutePath"), str):
                return reject("invalid_pending_type", "AbsolutePath")
            name = "view_file"
        elif kind == "edit":
            if not isinstance(arguments.get("TargetFile"), str):
                return reject("invalid_pending_type", "TargetFile")
            # The shared classifier binds all of these to the same write target.
            name = "write_to_file"
        else:
            name = "unknown"
        return {
            "call_id": call_id,
            "name": name,
            "arguments": arguments,
            **({"bridge_tool": True} if bridge_tool is not None else {}),
        }

    def _validate_meta_tool_arguments(
        self, arguments: _AcpJsonObject
    ) -> tuple[str, _AcpJsonObject]:
        """Validate one bound wrapper, including requests carrying only its call id."""
        try:
            inner_name, inner_arguments = unwrap_meta_call(CALL_TOOL, arguments)
        except ValueError as exc:
            raise _AcpToolCallError(str(exc)) from exc
        allowed = self._mcp.allowed_tool_names
        hidden_alias_allowed = inner_name == "sys_standing_pass" and (
            allowed is not None and "sys_standing_approval" in allowed
        )
        if allowed is not None and inner_name not in allowed and not hidden_alias_allowed:
            raise _AcpToolCallError(f"unknown tool: {inner_name!r}")
        return inner_name, dict(inner_arguments)

    def _bound_omnigent_call(self, observed: _AcpJsonObject) -> tuple[str, _AcpJsonObject] | None:
        """Resolve a bridge call to its inner name and arguments."""
        name = observed.get("name")
        title = observed.get("title")
        alias = (
            name
            if name is not None
            else title.removeprefix("Run ")
            if isinstance(title, str)
            else None
        )
        if not isinstance(alias, str) or alias not in self._bridge_tool_aliases:
            return None
        tool = alias
        for prefix in _ACP_OMNIGENT_PREFIXES:
            if alias.startswith(prefix):
                tool = alias.removeprefix(prefix)
                break
        arguments = observed.get("rawInput")
        arguments = arguments if isinstance(arguments, dict) else {}
        if tool == CALL_TOOL and self._mcp.meta_exposure_enabled:
            return self._validate_meta_tool_arguments(arguments)
        return tool, arguments

    def _bound_omnigent_tool(self, observed: _AcpJsonObject) -> str | None:
        """Resolve a pending identity against the bridge advertised for this session."""
        bound = self._bound_omnigent_call(observed)
        return bound[0] if bound is not None else None

    @staticmethod
    def _validate_agy_permission_tool(
        kind: object, observed_name: object, arguments: _AcpJsonObject
    ) -> tuple[str, _AcpJsonObject] | None:
        """Reject mixed and malformed known agy shapes before consulting policy."""
        if kind is not None and not isinstance(kind, str):
            return None
        keys = arguments.keys()
        if "AbsolutePath" in keys and keys & _AGY_ACP_READ_CONFLICT_FIELDS:
            return None
        if kind == "read" and "AbsolutePath" not in keys:
            if keys & _AGY_ACP_READ_PATH_CONFLICT_FIELDS:
                return None
            if "Path" in keys:
                read_path = arguments.get("Path")
                if (
                    not isinstance(read_path, str)
                    or not read_path
                    or any(
                        type(value) is not _AGY_ACP_READ_FILE_FIELDS.get(key)
                        for key, value in arguments.items()
                    )
                ):
                    return None
                return "read_file", arguments
        if "CommandLine" in keys:
            command = arguments["CommandLine"]
            if (
                not isinstance(command, str)
                or not command.strip()
                or any(
                    type(value) is not _AGY_ACP_COMMAND_FIELDS.get(key)
                    for key, value in arguments.items()
                )
            ):
                return None
            return "run_command", arguments
        write_targets = keys & _AGY_ACP_WRITE_TARGETS
        if len(write_targets) > 1:
            return None
        if write_targets and keys & _AGY_ACP_WRITE_FIELDS:
            target_field = "Path" if "Path" in keys else "TargetFile"
            target = arguments.get(target_field)
            if (
                keys - (_AGY_ACP_WRITE_FIELDS | {target_field})
                or not isinstance(target, str)
                or not target
                or not isinstance(arguments.get("Content"), str)
                or not isinstance(arguments.get("Overwrite", False), bool)
            ):
                return None
            return "write_to_file", {**arguments, "TargetFile": target}
        if kind == "edit" and observed_name == "edit_file" and keys == _AGY_ACP_EDIT_FILE_FIELDS:
            if (
                not all(isinstance(value, str) for value in arguments.values())
                or not arguments["Path"]
            ):
                return None
            return "write_to_file", {**arguments, "TargetFile": arguments["Path"]}
        if kind == "edit" and isinstance(arguments.get("TargetFile"), str):
            if keys & _AGY_ACP_SHELL_FIELDS:
                return None
            return "write_to_file", arguments
        path = arguments.get("AbsolutePath")
        if kind == "read" and isinstance(path, str):
            return ("view_file", arguments) if path else None
        if kind in _ACP_KNOWN_TOOL_KINDS:
            return None
        return "unknown", arguments

    def _scoped_options(self, params: _AcpJsonObject) -> list[tuple[str, _AcpJsonObject]] | None:
        """Label the agent's options for a choice card, or ``None`` if unusable.

        Unusable means: fewer than two options, a blank or duplicated label (the
        reply names the label, so duplicates are ambiguous), or no ``reject_*``
        option — a choice card replaces the Approve/Reject buttons, so without one
        the user would have no way to say no.
        """
        labeled = [(str(o.get("name") or "").strip(), o) for o in self._permission_options(params)]
        if len(labeled) < 2 or any(not name for name, _ in labeled):
            return None
        labels = [name for name, _ in labeled]
        if len(set(labels)) != len(labels):
            return None
        if not any("reject" in str(o.get("kind", "")) for _, o in labeled):
            return None
        return labeled

    async def _ask_user(
        self,
        tool_name: str,
        tool_input: _AcpJsonObject,
        params: _AcpJsonObject,
        *,
        policy_ask: bool = False,
    ) -> tuple[bool | None, str | None]:
        """Route a permission request to the user; return ``(allowed, option_id)``.

        Prefers the choice bridge, which puts the agent's *own* options on the
        card: picking "allow this command for the session" is one click the agent
        then honors itself, so the same command class stops re-prompting. Falls
        back to the yes/no bridge, whose grant stays once-scoped.
        """
        import inspect

        normalized = tool_input
        if not (isinstance(tool_input.get("command"), str) and tool_input["command"].strip()):
            for alias in ("CommandLine", "command_line", "commandLine"):
                alias_value = tool_input.get(alias)
                if isinstance(alias_value, str) and alias_value.strip():
                    normalized = {**normalized, "command": alias_value}
                    break
        if not (isinstance(tool_input.get("cwd"), str) and tool_input["cwd"].strip()):
            for alias in ("Cwd", "WorkingDirectory", "working_dir", "workingDir"):
                alias_value = tool_input.get(alias)
                if isinstance(alias_value, str) and alias_value.strip():
                    normalized = {**normalized, "cwd": alias_value}
                    break
        tool_input = normalized
        once_id = self._allow_once_id(params)
        choice_handler = self._elicitation_choice_handler
        labeled = self._scoped_options(params) if choice_handler is not None else None
        if choice_handler is not None and labeled is not None:
            allow_once = next(
                (
                    name
                    for name, option in labeled
                    if once_id and option.get("optionId") == once_id
                ),
                None,
            )
            chosen = await choice_handler(
                tool_name, tool_input, [name for name, _ in labeled], allow_once, policy_ask
            )
            if chosen is None:
                return False, None
            picked = next((o for name, o in labeled if name == chosen), None)
            if picked is None:
                logger.warning(
                    "acp permission choice %r was not offered; denying tool=%s", chosen, tool_name
                )
                return False, None
            option_id = picked.get("optionId")
            allowed = "allow" in str(picked.get("kind", ""))
            logger.info(
                "acp permission %s by user (scope=%s): tool=%s",
                "allowed" if allowed else "denied",
                option_id,
                tool_name,
            )
            return allowed, (option_id if isinstance(option_id, str) else None)

        handler = (
            self._policy_elicitation_handler or self._elicitation_handler
            if policy_ask
            else self._elicitation_handler
        )
        if handler is None:
            return False, None
        accepts_allow_once = False
        if once_id is not None:
            try:
                accepts_allow_once = "allow_once" in inspect.signature(handler).parameters
            except (TypeError, ValueError):
                accepts_allow_once = False
        if accepts_allow_once:
            handler_with_once: Any = handler
            allowed = bool(await handler_with_once(tool_name, tool_input, allow_once=once_id))
        else:
            allowed = bool(await handler(tool_name, tool_input))
        return allowed, (once_id if allowed and once_id is not None else None)

    async def _decide_permission(self, params: _AcpJsonObject) -> tuple[bool | None, str | None]:
        allow, option_id, _reason = await self._decide_permission_detail(params)
        return allow, option_id

    async def _decide_permission_detail(
        self, params: _AcpJsonObject
    ) -> tuple[bool | None, str | None, str | None]:
        tool_call_obj = params.get("toolCall")
        req_call_id = (
            tool_call_obj.get("toolCallId")
            if isinstance(tool_call_obj, dict) and isinstance(tool_call_obj.get("toolCallId"), str)
            else None
        )
        unmanaged_result = await self._evaluate_permission(params)
        if req_call_id:
            if unmanaged_result[0] is True:
                raw_args = (
                    tool_call_obj.get("rawInput") if isinstance(tool_call_obj, dict) else None
                )
                if not isinstance(raw_args, dict):
                    raw_args = self._tool_inputs.get(req_call_id)
                if isinstance(raw_args, dict) and any(
                    isinstance(raw_args.get(k), str) and raw_args[k]
                    for k in ("Path", "AbsolutePath", "absolute_path", "file_path", "path")
                ):
                    perm_name = "view_file" if "AbsolutePath" in raw_args else "read_file"
                    self._authorized_read_calls[req_call_id] = (
                        perm_name,
                        copy.deepcopy(raw_args),
                    )
            else:
                self._denied_permission_calls.add(req_call_id)
        return unmanaged_result

    @staticmethod
    def _extract_mcp_server_name(
        tool_call: _AcpJsonObject, observed: _AcpJsonObject | None
    ) -> str | None:
        """Return explicit MCP server metadata on the call when present."""
        for entry in (tool_call, observed):
            if not isinstance(entry, dict):
                continue
            for key in ("serverName", "server", "mcpServer"):
                value = entry.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()
            meta = entry.get("_meta")
            if isinstance(meta, dict):
                mcp_meta = meta.get("mcp")
                if isinstance(mcp_meta, dict):
                    for key in ("server", "serverName"):
                        value = mcp_meta.get(key)
                        if isinstance(value, str) and value.strip():
                            return value.strip()
                for key in ("server", "serverName", "mcpServer"):
                    value = meta.get(key)
                    if isinstance(value, str) and value.strip():
                        return value.strip()
        return None

    def _resolve_omnigent_mcp_alias(
        self, name: str | None, *, server_name: str | None = None
    ) -> str | None:
        """Map an advertised Omnigent MCP tool alias to its canonical tool name, or ``None``."""
        if not name or not self._config.omnigent_mcp:
            return None
        if server_name is not None and server_name not in self._mcp_server_names:
            return None
        canonical = self._bridge_tool_alias_map.get(name)
        if canonical is not None:
            return canonical
        if name in self._bridge_tool_aliases:
            servers = self._mcp_server_names or frozenset({"omnigent"})
            for server in servers:
                for prefix in (f"mcp__{server}__", f"mcp_{server}_", f"{server}__"):
                    if name.startswith(prefix):
                        candidate = name.removeprefix(prefix)
                        if candidate and candidate in self._bridge_tool_aliases:
                            return candidate
            return name
        return None

    @staticmethod
    def _is_external_mcp_tool_name(name: str) -> bool:
        return name.startswith(("mcp_", "mcp__")) or "__" in name

    @staticmethod
    def _first_nonempty_str(raw_args: _AcpJsonObject, keys: tuple[str, ...]) -> str | None:
        for key in keys:
            value = raw_args.get(key)
            if isinstance(value, str) and value:
                return value
        return None

    @staticmethod
    def _extract_exec_call(
        raw_args: _AcpJsonObject, *, lower_name: str = ""
    ) -> tuple[str, _AcpJsonObject] | None:
        command_line = raw_args.get("CommandLine")
        if isinstance(command_line, str) and command_line.strip():
            cmd_args: _AcpJsonObject = {"CommandLine": command_line}
            cwd = AcpExecutor._first_nonempty_str(raw_args, ("Cwd", "cwd", "WorkingDirectory"))
            if cwd is not None:
                cmd_args["Cwd"] = cwd
            run_persistent = raw_args.get("RunPersistent")
            if isinstance(run_persistent, bool):
                cmd_args["RunPersistent"] = run_persistent
            terminal_id = raw_args.get("RequestedTerminalID")
            if isinstance(terminal_id, str) and terminal_id:
                cmd_args["RequestedTerminalID"] = terminal_id
            return "run_command", cmd_args
        command = AcpExecutor._first_nonempty_str(
            raw_args, ("command", "command_line", "commandLine")
        )
        if command is not None and command.strip():
            exec_name = "powershell" if lower_name in ("powershell", "pwsh") else "bash"
            return exec_name, {"command": command}
        return None

    @staticmethod
    def _meta_tool_name(entry: _AcpJsonObject | None) -> str | None:
        if not isinstance(entry, dict):
            return None
        meta = entry.get("_meta")
        goose = meta.get("goose") if isinstance(meta, dict) else None
        if not isinstance(goose, dict):
            return None
        inner = goose.get("toolCall")
        raw = (
            inner.get("toolName")
            if isinstance(inner, dict) and isinstance(inner.get("toolName"), str)
            else goose.get("toolName")
        )
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
        return None

    def _is_recognised_title_tool(
        self,
        token: str,
        raw_args: _AcpJsonObject,
        *,
        kinds: frozenset[str],
        server_name: str | None = None,
    ) -> bool:
        """True when a display title token names a recognised tool or alias, not a command."""
        has_shell_payload = self._extract_exec_call(raw_args) is not None
        require_mcp_evidence = ("execute" in kinds or not kinds) and has_shell_payload
        if self._resolve_omnigent_mcp_alias(token, server_name=server_name) is not None:
            return True
        if self._is_external_mcp_tool_name(token):
            return not (require_mcp_evidence and server_name is None)
        lower = token.lower()
        if lower not in _shared_classifier_native_tools():
            return False
        return lower in _ACP_LOCAL_EXEC_TOOLS or not has_shell_payload

    def _is_opaque_bare_title(
        self,
        token: str,
        raw_args: _AcpJsonObject,
        *,
        kinds: frozenset[str],
    ) -> bool:
        """True when an unrecognised bare title keeps opaque identity (no local exec evidence)."""
        lower = token.lower()
        if (
            lower in _ACP_GENERIC_TOOL_TITLES
            or lower in _shared_classifier_native_tools()
            or self._is_external_mcp_tool_name(token)
        ):
            return False
        if "execute" in kinds or bool(kinds & _ACP_MUTATING_KINDS):
            return False
        return bool(kinds) or self._extract_exec_call(raw_args) is None

    def _extract_acp_tool_identity(
        self,
        tool_call: _AcpJsonObject,
        observed: _AcpJsonObject | None,
        call_id: str | None,
        raw_args: _AcpJsonObject,
        *,
        kinds: frozenset[str],
        server_name: str | None = None,
    ) -> str | None:
        """Extract a concrete tool identifier when present, leaving display phrases anonymous."""
        # 1. Explicit machine names.
        for explicit in (
            tool_call.get("name"),
            observed.get("name") if isinstance(observed, dict) else None,
            self._meta_tool_name(tool_call),
            self._meta_tool_name(observed),
        ):
            if isinstance(explicit, str) and explicit.strip():
                return explicit.strip()

        # 2. Qualified MCP names in rawInput.tool take precedence over display titles.
        raw_tool = raw_args.get("tool")
        if isinstance(raw_tool, str) and raw_tool.strip():
            stripped_tool = raw_tool.strip()
            if self._resolve_omnigent_mcp_alias(
                stripped_tool, server_name=server_name
            ) is not None or self._is_external_mcp_tool_name(stripped_tool):
                return stripped_tool

        # 3. Display titles (structured "Run <tool>" or bare single-token identifiers).
        for raw_title in (
            tool_call.get("title"),
            observed.get("title") if isinstance(observed, dict) else None,
            self._tool_names.get(call_id) if call_id else None,
        ):
            if not isinstance(raw_title, str) or not raw_title.strip():
                continue
            stripped = raw_title.strip()
            title_match = _ACP_TITLE_TOOL_RE.match(stripped)
            if title_match is not None:
                token = title_match.group(1)
                if self._is_recognised_title_tool(
                    token, raw_args, kinds=kinds, server_name=server_name
                ):
                    return token
            elif _ACP_TOOL_TOKEN_RE.fullmatch(stripped) and (
                self._is_recognised_title_tool(
                    stripped, raw_args, kinds=kinds, server_name=server_name
                )
                or self._is_opaque_bare_title(stripped, raw_args, kinds=kinds)
            ):
                return stripped

        return None

    def _classify_acp_permission_call(
        self, params: _AcpJsonObject
    ) -> tuple[str | None, _AcpJsonObject | None, str | None]:
        """Map an ACP permission request to a tier-classifier tool call, keeping tool identity."""
        tool_call = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else {}
        call_id = (
            tool_call.get("toolCallId") if isinstance(tool_call.get("toolCallId"), str) else None
        )
        observed = self._permission_calls.get(call_id) if call_id else None
        candidate_args = tool_call.get("rawInput")
        if isinstance(candidate_args, dict):
            raw_args: _AcpJsonObject = candidate_args
        else:
            obs_args = observed.get("rawInput") if isinstance(observed, dict) else None
            cached_args = self._tool_inputs.get(call_id) if call_id else None
            if isinstance(obs_args, dict):
                raw_args = obs_args
            elif isinstance(cached_args, dict):
                raw_args = cached_args
            else:
                raw_args = {}
        req_kind_raw = tool_call.get("kind")
        req_kind = req_kind_raw if isinstance(req_kind_raw, str) and req_kind_raw else None
        obs_kind_raw = observed.get("kind") if isinstance(observed, dict) else None
        obs_kind = obs_kind_raw if isinstance(obs_kind_raw, str) and obs_kind_raw else None
        kinds = frozenset(k for k in (req_kind, obs_kind) if k is not None)
        if req_kind in _ACP_MUTATING_KINDS or req_kind == "execute":
            kind: str | None = req_kind
        elif obs_kind in _ACP_MUTATING_KINDS or obs_kind == "execute":
            kind = obs_kind
        else:
            kind = req_kind or obs_kind

        server_name = self._extract_mcp_server_name(tool_call, observed)
        candidate_name = self._extract_acp_tool_identity(
            tool_call, observed, call_id, raw_args, kinds=kinds, server_name=server_name
        )

        # 1. Omnigent MCP aliases evaluate under their canonical tool name with original args.
        canonical_omnigent = self._resolve_omnigent_mcp_alias(
            candidate_name, server_name=server_name
        )
        if canonical_omnigent is not None:
            return canonical_omnigent, raw_args, kind

        # 2. External MCP tools keep their identity before any local shell/file interpretation.
        if server_name is not None and server_name not in self._mcp_server_names:
            if candidate_name is None:
                return f"mcp__{server_name}__unknown", raw_args, kind
            if self._is_external_mcp_tool_name(candidate_name):
                return candidate_name, raw_args, kind
            return f"mcp__{server_name}__{candidate_name}", raw_args, kind
        if candidate_name is not None and self._is_external_mcp_tool_name(candidate_name):
            return candidate_name, raw_args, kind

        # 3. Named tools: adapt known local schemas, keep every other tool's own identity.
        if candidate_name is not None:
            lower_name = candidate_name.lower()
            if lower_name in _ACP_LOCAL_EXEC_TOOLS:
                exec_call = self._extract_exec_call(raw_args, lower_name=lower_name)
                if exec_call is not None:
                    return exec_call[0], exec_call[1], kind
                return "unknown", raw_args, kind

            if lower_name in _ACP_LOCAL_EDIT_TOOLS:
                target = self._first_nonempty_str(
                    raw_args,
                    ("TargetFile", "Path", "AbsolutePath", "path", "file_path", "absolute_path"),
                )
                if target is not None:
                    return "write_to_file", {"TargetFile": target}, kind
                return "unknown", raw_args, kind

            if lower_name in _ACP_LOCAL_READ_TOOLS:
                exec_call = self._extract_exec_call(raw_args)
                if exec_call is not None:
                    return exec_call[0], exec_call[1], kind
                if (
                    bool(kinds & _ACP_MUTATING_KINDS)
                    or bool(raw_args.keys() & _ACP_EDIT_ARG_KEYS)
                    or isinstance(raw_args.get("TargetFile"), str)
                ):
                    target = self._first_nonempty_str(
                        raw_args,
                        (
                            "TargetFile",
                            "Path",
                            "AbsolutePath",
                            "path",
                            "file_path",
                            "absolute_path",
                        ),
                    )
                    if target is not None:
                        return "write_to_file", {"TargetFile": target}, kind
                    return "unknown", raw_args, kind
                if "execute" in kinds:
                    return "unknown", raw_args, kind

                if lower_name in _ACP_LOCAL_FILE_READ_TOOLS:
                    read_path = self._first_nonempty_str(
                        raw_args, ("AbsolutePath", "Path", "path", "file_path", "absolute_path")
                    )
                    if read_path is not None:
                        return "view_file", {"AbsolutePath": read_path}, kind
                    return "unknown", raw_args, kind
                if lower_name in _ACP_LOCAL_GREP_TOOLS:
                    search_path = (
                        self._first_nonempty_str(
                            raw_args,
                            (
                                "SearchPath",
                                "DirectoryPath",
                                "Path",
                                "AbsolutePath",
                                "path",
                                "directory",
                                "dir",
                                "SearchDirectory",
                            ),
                        )
                        or "."
                    )
                    return "grep_search", {"SearchPath": search_path}, kind
                if lower_name in _ACP_LOCAL_LIST_TOOLS:
                    dir_path = (
                        self._first_nonempty_str(
                            raw_args,
                            (
                                "DirectoryPath",
                                "Path",
                                "AbsolutePath",
                                "path",
                                "directory",
                                "dir",
                                "SearchDirectory",
                            ),
                        )
                        or "."
                    )
                    return "list_dir", {"DirectoryPath": dir_path}, kind
                find_dir = (
                    self._first_nonempty_str(
                        raw_args,
                        (
                            "SearchDirectory",
                            "DirectoryPath",
                            "SearchPath",
                            "Path",
                            "AbsolutePath",
                            "path",
                            "directory",
                            "dir",
                        ),
                    )
                    or "."
                )
                return "find_by_name", {"SearchDirectory": find_dir}, kind

            return candidate_name, raw_args, kind

        # 4. Anonymous ACP requests (no tool identifier, e.g. display phrase "Run a command").
        exec_call = self._extract_exec_call(raw_args)
        if exec_call is not None:
            return exec_call[0], exec_call[1], kind

        target_file = raw_args.get("TargetFile")
        if isinstance(target_file, str) and target_file:
            return "write_to_file", {"TargetFile": target_file}, kind

        if bool(kinds & _ACP_MUTATING_KINDS) or bool(raw_args.keys() & _ACP_EDIT_ARG_KEYS):
            target = self._first_nonempty_str(
                raw_args,
                ("TargetFile", "Path", "AbsolutePath", "path", "file_path", "absolute_path"),
            )
            if target is not None:
                return "write_to_file", {"TargetFile": target}, kind

        if kind == "read" and "execute" not in kinds:
            if search_path := self._first_nonempty_str(raw_args, ("SearchPath",)):
                return "grep_search", {"SearchPath": search_path}, kind
            if dir_path := self._first_nonempty_str(raw_args, ("DirectoryPath",)):
                return "list_dir", {"DirectoryPath": dir_path}, kind
            if find_dir := self._first_nonempty_str(raw_args, ("SearchDirectory",)):
                return "find_by_name", {"SearchDirectory": find_dir}, kind
            if read_path := self._first_nonempty_str(
                raw_args, ("AbsolutePath", "Path", "path", "file_path", "absolute_path")
            ):
                return "view_file", {"AbsolutePath": read_path}, kind

        return None, None, kind

    def _is_confirmed_bridge_permission_tool(self, params: _AcpJsonObject) -> bool:
        """Return True when *params* names a confirmed advertised Omnigent MCP bridge alias.

        An empty :attr:`_bridge_tool_aliases` set confirms nothing (so lookalike
        ``mcp_omnigent_*`` tools from external servers or unadvertised sessions still
        warn as unclassified). OS-environment tools (``sys_os_*``) are excluded so they
        always go through local OS command/path classification.
        """
        if not self._bridge_tool_aliases:
            return False
        tool_call = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else {}
        call_id = (
            tool_call.get("toolCallId") if isinstance(tool_call.get("toolCallId"), str) else None
        )
        observed = self._permission_calls.get(call_id) if call_id else None
        raw_name = (
            tool_call.get("name")
            or (observed.get("name") if isinstance(observed, dict) else None)
            or tool_call.get("title")
            or (self._tool_names.get(call_id) if call_id else None)
        )
        if not isinstance(raw_name, str) or not raw_name.strip():
            return False
        candidate = raw_name.strip()
        title_match = _AGY_TITLE_TOOL_RE.match(candidate)
        if title_match is not None:
            candidate = title_match.group(1)
        if candidate not in self._bridge_tool_aliases:
            return False
        for prefix in _ACP_OMNIGENT_PREFIXES:
            if candidate.startswith(prefix):
                tool = candidate.removeprefix(prefix)
                return bool(tool) and tool not in _ACP_OMNIGENT_OS_KINDS
        return False

    async def _evaluate_tiered_permission(
        self,
        tier: str,
        tool_name: str,
        tool_input: _AcpJsonObject,
        params: _AcpJsonObject,
        *,
        can_ask: bool,
    ) -> tuple[bool | None, str | None, str | None]:
        """Answer an ACP permission request by the session's selected permission tier."""
        from omnigent.permission_tiers import Verdict, format_denial_reason
        from omnigent.permission_tiers.host import HostPermissionState, evaluate_host_tool

        allow_once = self._allow_once_id(params)
        if tier == "full":
            logger.info("acp permission allowed (tier=full): tool=%s", tool_name)
            return True, allow_once, None

        if tier in ("ask", "plan", "accept-edits", "auto"):
            cls_name, cls_args, kind = self._classify_acp_permission_call(params)
            if self._is_agy_acp and (
                cls_name is None
                or (
                    self._mcp.meta_exposure_enabled
                    and cls_name == CALL_TOOL
                    and tool_name != CALL_TOOL
                )
            ):
                tool_call = (
                    params.get("toolCall") if isinstance(params.get("toolCall"), dict) else {}
                )
                normalized_kind = {
                    "run_command": "execute",
                    "view_file": "read",
                    "read_file": "read",
                    "write_to_file": "edit",
                }.get(tool_name, tool_call.get("kind"))
                fallback_tool_call: _AcpJsonObject = {
                    **tool_call,
                    "name": tool_name,
                    "title": tool_name,
                    "kind": normalized_kind,
                    "rawInput": tool_input,
                }
                cls_name, cls_args, kind = self._classify_acp_permission_call(
                    {**params, "toolCall": fallback_tool_call}
                )
            eval_name = cls_name if cls_name is not None else "unknown"
            eval_args = cls_args if cls_args is not None else tool_input
            state = HostPermissionState(
                session_id=self._session_id or "acp",
                host_id="local",
                workspace=self._cwd,
                tier=tier,
                revision=1,
                status="ready",
            )
            try:
                decision = evaluate_host_tool(
                    state,
                    eval_name,
                    eval_args,
                    control_paths=(),
                    auto_approval_floor="narrow",
                    acp_meta_exposure=self._mcp.meta_exposure_enabled,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "acp permission evaluator failed (tier=%s, tool=%s): %s",
                    tier,
                    tool_name,
                    exc,
                )
                if can_ask:
                    allow, option_id = await self._ask_user(tool_name, tool_input, params)
                    return allow, option_id, None
                return (
                    False,
                    None,
                    format_denial_reason(
                        "permission mode",
                        f"Permission evaluator unavailable: {exc}",
                        detail=tier,
                    ),
                )
            if decision.action == Verdict.ASK:
                if not can_ask:
                    logger.warning(
                        "acp permission tier=%s ASK with no elicitation handler; denying tool=%s",
                        tier,
                        tool_name,
                    )
                    return (
                        False,
                        None,
                        format_denial_reason(
                            "permission mode",
                            decision.reason or "Interactive approval unavailable",
                            detail=tier,
                        ),
                    )
                allow, option_id = await self._ask_user(tool_name, tool_input, params)
                return allow, option_id, None
            if decision.action == Verdict.DENY:
                logger.info(
                    "acp permission denied (tier=%s): tool=%s canonical=%s kind=%s",
                    tier,
                    tool_name,
                    eval_name,
                    kind,
                )
                return (
                    False,
                    None,
                    format_denial_reason(
                        "permission mode",
                        decision.reason or "Denied by permission tier",
                        detail=tier,
                    ),
                )
            if decision.reason.startswith("unclassified:"):
                logger.warning(
                    "acp permission evaluator unresolved under tier=%s "
                    "(tool=%s canonical=%s kind=%s reason=%s); routing to approval",
                    tier,
                    tool_name,
                    eval_name,
                    kind,
                    decision.reason,
                )
                if can_ask:
                    allow, option_id = await self._ask_user(tool_name, tool_input, params)
                    return allow, option_id, None
                return (
                    False,
                    None,
                    format_denial_reason(
                        "permission mode",
                        f"Permission evaluator unavailable ({decision.reason})",
                        detail=tier,
                    ),
                )
            if self._is_confirmed_bridge_permission_tool(params):
                logger.debug(
                    "acp permission allowed for bridged tool (tier=%s): tool=%s kind=%s",
                    tier,
                    tool_name,
                    kind,
                )
            elif decision.reason == "relaxed-auto:unknown-tool":
                logger.warning(
                    "acp permission unclassified under tier=%s "
                    "(tool=%s canonical=%s kind=%s reason=%s); allowing",
                    tier,
                    tool_name,
                    eval_name,
                    kind,
                    decision.reason,
                )
            else:
                logger.info("acp permission allowed (tier=%s): tool=%s", tier, tool_name)
            return True, allow_once, None

        logger.warning("acp permission unrecognized tier=%r (tool=%s)", tier, tool_name)
        if can_ask:
            allow, option_id = await self._ask_user(tool_name, tool_input, params)
            return allow, option_id, None
        return (
            False,
            None,
            format_denial_reason(
                "permission mode",
                f"Unrecognized permission tier: {tier!r}",
                detail="unknown-tier",
            ),
        )

    async def _evaluate_permission(
        self,
        params: _AcpJsonObject,
        bound_call: _AcpJsonObject | None = None,
        trace: _AcpPermissionTrace | None = None,
        *,
        pending: _AcpJsonObject | None = None,
    ) -> tuple[bool | None, str | None, str | None]:
        """Decide a permission request using the session tier, ACP mode, and explicit policy."""
        del trace, pending
        from omnigent.permission_tiers import format_denial_reason

        try:
            if bound_call is None:
                tool_name, tool_input = self._extract_tool_call(params)
            else:
                candidate_name = bound_call.get("name")
                candidate_input = bound_call.get("arguments")
                if not isinstance(candidate_name, str) or not isinstance(candidate_input, dict):
                    raise _AcpToolCallError("invalid bound Omnigent tool call")
                tool_name, tool_input = candidate_name, candidate_input
        except _AcpToolCallError as exc:
            return (
                False,
                None,
                format_denial_reason(
                    "permission mode", str(exc), detail="invalid Omnigent tool call"
                ),
            )
        policy_eval = getattr(self, "_policy_evaluator", None)
        action: str | None = None
        verdict_reason: str | None = None
        can_ask = (
            self._elicitation_handler is not None or self._elicitation_choice_handler is not None
        )

        fail_closed_acp = self._config.host_permission_tier or self._is_agy_acp
        if policy_eval is not None:
            try:
                data = {"name": tool_name, "arguments": tool_input}
                verdict = await policy_eval("PHASE_TOOL_CALL", data)
                action = getattr(verdict, "action", None)
                raw_reason = getattr(verdict, "reason", None)
                if isinstance(raw_reason, str) and raw_reason.strip():
                    verdict_reason = raw_reason.strip()
            except Exception as exc:  # noqa: BLE001
                if fail_closed_acp:
                    logger.warning(
                        "acp TOOL_CALL policy eval failed for %s; falling back to ask/deny: %s",
                        tool_name,
                        exc,
                    )
                    if can_ask:
                        allow, option_id = await self._ask_user(
                            tool_name, tool_input, params, policy_ask=True
                        )
                        return allow, option_id, None
                    return (
                        False,
                        None,
                        format_denial_reason(
                            "policy",
                            f"Policy evaluator unavailable: {exc}",
                        ),
                    )
                logger.warning(
                    "acp TOOL_CALL policy eval failed for %s; allowing: %s", tool_name, exc
                )
                action = None
            if action == "POLICY_ACTION_DENY":
                logger.info("acp permission denied by policy: tool=%s", tool_name)
                if verdict_reason is not None and verdict_reason.startswith(
                    ("Denied by policy:", "Denied by policy (")
                ):
                    denial_reason = verdict_reason
                else:
                    denial_reason = format_denial_reason(
                        "policy",
                        verdict_reason or "Omnigent policy denied this tool call.",
                    )
                return False, None, denial_reason
            if action == "POLICY_ACTION_ASK":
                if not can_ask:
                    if fail_closed_acp:
                        logger.warning(
                            "acp TOOL_CALL policy ASK with no elicitation handler; "
                            "denying tool=%s",
                            tool_name,
                        )
                        return (
                            False,
                            None,
                            format_denial_reason(
                                "policy",
                                verdict_reason or "Interactive approval unavailable.",
                            ),
                        )
                    logger.warning(
                        "acp TOOL_CALL policy ASK with no elicitation handler; allowing tool=%s",
                        tool_name,
                    )
                    return True, None, None
                allow, option_id = await self._ask_user(
                    tool_name, tool_input, params, policy_ask=True
                )
                return allow, option_id, None

        if self._turn_permission_tier is not None:
            return await self._evaluate_tiered_permission(
                self._turn_permission_tier,
                tool_name,
                tool_input,
                params,
                can_ask=can_ask,
            )

        if fail_closed_acp:
            if can_ask:
                allow, option_id = await self._ask_user(tool_name, tool_input, params)
                return allow, option_id, None
            logger.warning(
                "acp permission missing turn tier with no elicitation handler; denying tool=%s",
                tool_name,
            )
            return (
                False,
                None,
                format_denial_reason(
                    "permission mode",
                    "Turn permission tier unavailable and interactive approval unavailable",
                    detail="missing-tier",
                ),
            )

        if can_ask and not self._bypass_permissions:
            allow, option_id = await self._ask_user(tool_name, tool_input, params)
            return allow, option_id, None
        if can_ask:
            logger.info("acp permission allowed (bypassPermissions): tool=%s", tool_name)
            return True, None, None

        logger.debug("acp permission allowed (no policy/elicitation wired): tool=%s", tool_name)
        return True, None, None

    @staticmethod
    def _allow_once_id(params: _AcpJsonObject) -> str | None:
        options = AcpExecutor._permission_options(params)
        grants = [
            option.get("optionId") for option in options if option.get("kind") == "allow_once"
        ]
        if len(grants) == 1:
            option_id = grants[0]
            if (
                isinstance(option_id, str)
                and option_id.strip()
                and sum(row.get("optionId") == option_id for row in options) == 1
            ):
                return option_id
        return None

    @staticmethod
    def _permission_outcome(
        params: _AcpJsonObject, *, allow: bool, option_id: str | None = None
    ) -> _AcpJsonObject:
        """Map a decision to an ACP permission ``outcome``.

        *option_id* is a scope the user picked from the agent's own options; it is
        echoed only after confirming the agent offered it, so we never send an id
        it doesn't know. An implicit grant requires a unique ``allow_once``
        option with an unambiguous id. On deny pick a ``reject_*``
        option, or ``cancelled`` when none is offered. The agent's options carry
        both ``optionId`` and ``kind`` (e.g. ``allow_once``).
        """
        options = AcpExecutor._permission_options(params)
        if (
            option_id
            and option_id.strip()
            and sum(o.get("optionId") == option_id for o in options) == 1
        ):
            return {"outcome": {"outcome": "selected", "optionId": option_id}}
        if allow:
            once_id = AcpExecutor._allow_once_id(params)
            if once_id is None:
                return {"outcome": {"outcome": "cancelled"}}
            return {"outcome": {"outcome": "selected", "optionId": once_id}}

        def _pick(*kinds: str) -> _AcpJsonObject | None:
            for kind in kinds:
                for opt in options:
                    if opt.get("kind") == kind:
                        return opt
            return None

        chosen = _pick("reject_once", "reject_always") or next(
            (o for o in options if "reject" in str(o.get("kind", ""))), None
        )
        if (
            chosen is None
            or sum(o.get("optionId") == chosen.get("optionId") for o in options) != 1
        ):
            return {"outcome": {"outcome": "cancelled"}}
        return {"outcome": {"outcome": "selected", "optionId": chosen.get("optionId")}}

    # ------------------------------------------------------------------
    # Prompt building
    # ------------------------------------------------------------------

    @staticmethod
    def _image_blocks_from_content(content: object) -> list[_AcpJsonObject]:
        """Build ACP ``image`` prompt blocks from a message's ``input_image`` blocks."""
        out: list[_AcpJsonObject] = []
        if not isinstance(content, list):
            return out
        for block in content:
            if not isinstance(block, dict) or block.get("type") != "input_image":
                continue
            parsed = _parse_image_data_uri(block.get("image_url") or block.get("file_data"))
            if parsed:
                mime, data = parsed
                out.append({"type": "image", "mimeType": mime, "data": data})
        return out

    @staticmethod
    def _text_from_blocks(
        blocks: list[object],
        *,
        emit_image_marker: bool = False,
    ) -> str:
        """Extract prompt text from a Responses-API content-block list.

        ACP's ``session/prompt`` text part is plain text, so each block is folded:
        ``input_text``/``output_text``/``text`` verbatim; ``input_file`` inlined
        (fenced) when the runner resolved it to a text data URI, else a marker;
        ``input_image`` as a marker only when *emit_image_marker* is set.
        """
        parts: list[str] = []
        for block in blocks:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype in ("input_text", "output_text", "text"):
                text = block.get("text")
                if isinstance(text, str) and text:
                    parts.append(text)
            elif btype == "input_file":
                name = block.get("filename") or block.get("file_id") or "file"
                inlined = _inline_text_file_data(block.get("file_data"))
                if inlined:
                    parts.append(
                        f"--- attached file: {name} ---\n{inlined}\n--- end of {name} ---"
                    )
                else:
                    parts.append(f"[attached file: {name}]")
            elif btype == "input_image" and emit_image_marker:
                name = block.get("filename") or block.get("file_id")
                parts.append(f"[attached image: {name}]" if name else "[attached image]")
        return "\n".join(parts)

    @classmethod
    def _ordered_prompt_blocks(
        cls,
        blocks: list[object],
        *,
        image_supported: bool,
        embedded_context_supported: bool = False,
        cwd: str | None = None,
        allow_workspace_mentions: bool = False,
        session_key: str | None = None,
        workspace_fd: int | None = None,
        workspace_win_handle: int | None = None,
        workspace_real: str | None = None,
    ) -> list[_AcpJsonObject]:
        """Translate message blocks to ACP blocks without changing their order."""
        out: list[_AcpJsonObject] = []
        seen_files: set[tuple[Path, tuple[int, int] | None]] = set()
        for block in blocks:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "input_image" and image_supported:
                images = cls._image_blocks_from_content([block])
                if images:
                    out.extend(images)
                    continue
            if btype == "input_file" and (
                embedded_context_supported or allow_workspace_mentions or session_key or cwd
            ):
                file_block = _build_input_file_block(
                    block,
                    embedded_context=embedded_context_supported,
                    cwd=cwd,
                    allow_workspace_mentions=allow_workspace_mentions,
                    session_key=session_key,
                    seen=seen_files,
                    workspace_fd=workspace_fd,
                    workspace_win_handle=workspace_win_handle,
                    workspace_real=workspace_real,
                )
                if file_block is not None:
                    out.append(file_block)
                    continue
            text = cls._text_from_blocks([block], emit_image_marker=not image_supported)
            if text:
                out.append({"type": "text", "text": text})
                if btype in ("input_text", "output_text", "text") and (
                    allow_workspace_mentions or session_key
                ):
                    out.extend(
                        _extract_attached_file_blocks(
                            text,
                            cwd=cwd,
                            allow_workspace_mentions=allow_workspace_mentions,
                            session_key=session_key,
                            embedded_context=embedded_context_supported,
                            seen=seen_files,
                            workspace_fd=workspace_fd,
                            workspace_win_handle=workspace_win_handle,
                            workspace_real=workspace_real,
                        )
                    )
        return out

    @classmethod
    def _history_prefix(cls, prior: Sequence[object]) -> str:
        """Serialize prior conversation turns into a text prefix.

        On a *fresh* ACP session (the first turn of a newly spawned/respawned
        process, or after a session reset) the agent holds none of the earlier
        conversation. Since :meth:`run_turn` normally sends only the latest user
        turn, we'd lose everything before the switch. Replaying the transcript as
        a labeled ``role: content`` block restores that context.
        """
        lines = ["Conversation so far:"]
        for msg in prior:
            if not isinstance(msg, dict):
                continue
            role = str(msg.get("role", "user")).replace("_", " ")
            raw = msg.get("content")
            if raw is None:
                content = ""
            elif isinstance(raw, str):
                content = raw
            elif isinstance(raw, list):
                content = cls._text_from_blocks(raw, emit_image_marker=True)
            else:
                content = json.dumps(raw, ensure_ascii=True)
            lines.append(f"{role}: {content}")
        lines.append("")
        lines.append(
            "Respond to the latest user message, using the conversation above as context."
        )
        return "\n".join(lines)

    # ------------------------------------------------------------------
    # Executor interface
    # ------------------------------------------------------------------

    def handles_tools_internally(self) -> bool:
        """True — the ACP agent runs its own tool loop.

        The Session must NOT re-execute the ``ToolCallRequest`` /
        ``ToolCallComplete`` events we emit from ``tool_call`` updates; they are
        informational (they render tool cards showing what the agent did).
        """
        return True

    def supports_streaming(self) -> bool:
        return True

    def supports_live_message_queue(self) -> bool:
        """Whether mid-turn steering via concurrent ``session/prompt`` is supported."""
        return self._is_agy_command()

    def preserves_message_content_blocks(self) -> bool:
        """Keep image/file blocks intact when steering an Antigravity ACP turn."""
        return self.supports_live_message_queue()

    def _prompt_blocks_for_enqueued_content(
        self, content: EnqueuedContent
    ) -> list[_AcpJsonObject]:
        if isinstance(content, str):
            return [{"type": "text", "text": content}] if content else []
        if isinstance(content, list):
            return self._ordered_prompt_blocks(content, image_supported=self._image_supported)
        text = str(content)
        return [{"type": "text", "text": text}] if text else []

    async def enqueue_session_message(self, session_key: str, content: EnqueuedContent) -> bool:
        """Steer an active Antigravity ACP turn via a concurrent ``session/prompt``.

        ``agy acp`` handles a ``session/prompt`` arriving during a running turn by
        immediately resolving the prior prompt RPC (``stopReason: "end_turn"``) and
        continuing the turn under the new prompt RPC.
        """
        del session_key
        if not self.supports_live_message_queue():
            return False
        prompt_blocks = self._prompt_blocks_for_enqueued_content(content)
        if not prompt_blocks:
            return False
        async with self._steer_lock:
            loop = asyncio.get_running_loop()
            async with self._write_lock:
                if (
                    self._proc is None
                    or self._proc.stdin is None
                    or self._proc.returncode is not None
                    or self._session_id is None
                    or self._is_stdout_closed()
                    or self._post_prompt_wait_active
                    or self._cancel_grace_deadline is not None
                    or (self._turn_cancel_event is not None and self._turn_cancel_event.is_set())
                ):
                    return False
                old_req_id = self._active_prompt_request_id
                old_fut = self._active_prompt_future
                if (
                    old_req_id is None
                    or old_fut is None
                    or old_fut.done()
                    or self._pending_steer is not None
                ):
                    return False

                new_req_id = self._rpc_id + 1
                encoded = (
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": new_req_id,
                            "method": _AGENT_METHOD_SESSION_PROMPT,
                            "params": {
                                "sessionId": self._session_id,
                                "prompt": prompt_blocks,
                                "_meta": {_META_INPUT_ITEM_ID: None},
                            },
                        }
                    )
                    + "\n"
                ).encode("utf-8")
                self._rpc_id = new_req_id
                new_fut: asyncio.Future[_AcpJsonObject] = loop.create_future()
                new_fut.add_done_callback(lambda f: f.exception() if not f.cancelled() else None)
                self._pending[new_req_id] = new_fut
                pending_entry = (old_req_id, new_req_id, new_fut)
                self._pending_steer = pending_entry
                wrote_bytes = False
                try:
                    wrote_bytes = True
                    self._proc.stdin.write(encoded)
                    async with asyncio.timeout(self._config.init_timeout_s):
                        await self._proc.stdin.drain()
                except asyncio.CancelledError as exc:
                    if not wrote_bytes:
                        if self._pending_steer is pending_entry:
                            self._pending_steer = None
                        self._pending.pop(new_req_id, None)
                        raise
                    if new_fut.done() and not new_fut.cancelled():
                        try:
                            new_resp = new_fut.result()
                        except Exception:  # noqa: BLE001
                            raise InjectionDeliveryAmbiguous(
                                f"ACP agent {self._config.name!r} cancelled after steer write"
                            ) from exc
                        return _prompt_response_error_message(new_resp) is None
                    raise InjectionDeliveryAmbiguous(
                        f"ACP agent {self._config.name!r} cancelled while writing steer"
                    ) from exc
                except Exception as exc:
                    if not wrote_bytes:
                        if self._pending_steer is pending_entry:
                            self._pending_steer = None
                        self._pending.pop(new_req_id, None)
                        logger.debug("acp[%s] steer send failed: %s", self._config.name, exc)
                        return False
                    raise InjectionDeliveryAmbiguous(
                        f"ACP agent {self._config.name!r} transport failed while writing steer: "
                        f"{exc}"
                    ) from exc

            eof_waiter: asyncio.Task[bool] | None = (
                asyncio.create_task(self._stdout_eof_event.wait())
                if self._stdout_eof_event is not None
                else None
            )
            wait_targets: set[asyncio.Future[Any]] = {old_fut, new_fut}
            if eof_waiter is not None:
                wait_targets.add(eof_waiter)
            try:
                done, _ = await asyncio.wait(
                    wait_targets,
                    timeout=_ACP_STEER_CONFIRM_TIMEOUT_SECONDS,
                    return_when=asyncio.FIRST_COMPLETED,
                )
            except asyncio.CancelledError as exc:
                if new_fut.done() and not new_fut.cancelled():
                    try:
                        new_resp = new_fut.result()
                    except Exception:  # noqa: BLE001
                        raise InjectionDeliveryAmbiguous(
                            f"ACP agent {self._config.name!r} cancelled awaiting steer"
                        ) from exc
                    return _prompt_response_error_message(new_resp) is None
                raise InjectionDeliveryAmbiguous(
                    f"ACP agent {self._config.name!r} cancelled awaiting steer confirmation"
                ) from exc
            finally:
                if eof_waiter is not None and not eof_waiter.done():
                    eof_waiter.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await eof_waiter

            if not done:
                raise InjectionDeliveryAmbiguous(
                    f"ACP agent {self._config.name!r} did not confirm concurrent "
                    f"session/prompt steer within {_ACP_STEER_CONFIRM_TIMEOUT_SECONDS:g}s"
                )

            if new_fut.done():
                try:
                    new_resp = new_fut.result()
                except Exception as exc:
                    raise InjectionDeliveryAmbiguous(
                        f"ACP agent {self._config.name!r} transport closed before confirming steer"
                    ) from exc
                err_msg = _prompt_response_error_message(new_resp)
                if err_msg is not None:
                    logger.debug(
                        "acp[%s] concurrent session/prompt steer rejected: %s",
                        self._config.name,
                        err_msg,
                    )
                    return False
                return True

            if old_fut.done():
                try:
                    old_resp = old_fut.result()
                except Exception as exc:
                    raise InjectionDeliveryAmbiguous(
                        f"ACP agent {self._config.name!r} transport closed during steer handoff"
                    ) from exc
                if _prompt_response_error_message(old_resp) is not None:
                    raise InjectionDeliveryAmbiguous(
                        f"ACP agent {self._config.name!r} errored prior prompt during handoff"
                    )
                old_result = old_resp.get("result", {}) if isinstance(old_resp, dict) else {}
                old_stop_reason = (
                    old_result.get("stopReason") if isinstance(old_result, dict) else None
                )
                if old_stop_reason != "end_turn":
                    raise InjectionDeliveryAmbiguous(
                        f"ACP agent {self._config.name!r} ended prior prompt with "
                        f"{old_stop_reason!r} during steer handoff"
                    )
                return True

            raise InjectionDeliveryAmbiguous(
                f"ACP agent {self._config.name!r} closed stdout before confirming steer"
            )

    def preserves_empty_initiating_message(self) -> bool:
        """Keep the initiating item identity even when its ACP prompt is empty."""
        return True

    def max_context_tokens(self) -> int | None:
        """Return the agent's reported context-window size, if observed yet."""
        return self._context_window

    def available_commands(self) -> list[dict[str, Any]]:
        """Return the slash commands advertised by ``available_commands_update``."""
        return [dict(cmd) for cmd in self._available_commands]

    def available_commands_known(self) -> bool:
        """Return whether an ``available_commands_update`` has been observed for this session."""
        return self._available_commands_received

    def has_live_session(self) -> bool:
        """Return whether a live ACP session with prior context is ready for controls."""
        return (
            self._session_id is not None
            and self._system_prompt_sent
            and self._proc is not None
            and self._proc.returncode is None
        )

    def supports_compact_command(self) -> bool:
        """Return whether the live session advertised a ``compact`` command."""
        return any(cmd.get("name") == "compact" for cmd in self._available_commands)

    def _note_available_commands(self, raw_commands: object) -> None:
        """Cache slash commands from an ACP ``available_commands_update``."""
        if not isinstance(raw_commands, list):
            return
        parsed: list[dict[str, Any]] = []
        seen: set[str] = set()
        for entry in raw_commands:
            if not isinstance(entry, dict):
                continue
            raw_name = entry.get("name")
            if not isinstance(raw_name, str):
                continue
            name = raw_name.strip().lstrip("/")
            if not name or name in seen:
                continue
            seen.add(name)
            description = entry.get("description")
            parsed.append(
                {
                    "name": name,
                    "description": description.strip() if isinstance(description, str) else "",
                }
            )
        self._available_commands = parsed
        self._available_commands_received = True
        if self._available_commands_event is not None:
            self._available_commands_event.set()

    def _note_usage_update(self, update: _AcpJsonObject, *, in_turn: bool = False) -> None:
        """Record ``size`` (context window) and ``used`` (context fill) from ``usage_update``."""
        size = update.get("size")
        if type(size) is int and size > 0:
            self._context_window = size
        used = update.get("used")
        if type(used) is int and used >= 0:
            self._context_tokens = used
            if in_turn:
                self._turn_context_tokens = used

    @staticmethod
    def _usage_from_result(result: _AcpJsonObject) -> dict[str, Any] | None:
        """Map an agent's final ``result.usage`` to Omnigent's usage keys.

        ACP does not standardize usage, but agents that report it (Goose, Devin,
        jcode) use ``{totalTokens, inputTokens, outputTokens}`` plus optional
        ``cachedReadTokens`` / ``cachedWriteTokens``; Omnigent's ``TurnComplete.usage``
        uses ``{input_tokens, output_tokens, total_tokens, cache_read_input_tokens,
        cache_creation_input_tokens}``. Absent → ``None`` (usage simply isn't shown for
        agents that don't report).

        ``cachedReadTokens`` is kept as its own key rather than folded into
        ``input_tokens``: cache reads are real consumption but billed at a
        fraction of the rate, so collapsing them would overstate cost — in one
        measured turn 10,944 of 15,637 input tokens were cache reads.
        ``cache_read_input_tokens`` is the key the rest of the stack already
        speaks, so it renders without any UI change.
        """
        usage = result.get("usage")
        if not isinstance(usage, dict):
            return None
        out: dict[str, Any] = {}
        for acp_key, omni_key in (
            ("inputTokens", "input_tokens"),
            ("outputTokens", "output_tokens"),
            ("totalTokens", "total_tokens"),
            ("cachedReadTokens", "cache_read_input_tokens"),
            ("cachedWriteTokens", "cache_creation_input_tokens"),
        ):
            value = usage.get(acp_key)
            if isinstance(value, int) and not isinstance(value, bool):
                out[omni_key] = value
        return out or None

    def _usage_with_active_model(
        self,
        result: _AcpJsonObject,
        *,
        accumulated: dict[str, int] | None = None,
    ) -> dict[str, Any] | None:
        """Usage from the result, tagged with the active model for cost attribution.

        ACP ``result.usage`` carries token counts but no model id, so the server
        cannot attribute a turn's tokens to a model — leaving its per-model usage
        view (``usage_by_model``) empty and the counts unrendered in the UI. Stamp
        the agent's active model (its ``model`` config option, captured at
        ``session/new``) so the tokens are attributed, mirroring how codex stamps
        ``usage["model"]``. The stamp is skipped when the model is unknown or the
        agent already reported one on the result.

        :param result: The ACP ``session/prompt`` result object.
        :param accumulated: Prior step usage accumulated across steer handoffs
            within the same turn.
        :returns: The usage dict (with ``model`` when known), or ``None``.
        """
        merged: dict[str, int] = dict(accumulated) if accumulated else {}
        _accumulate_acp_usage(merged, self._usage_from_result(result))
        usage: dict[str, Any] | None = dict(merged) if merged else None
        if self._active_model:
            usage = {"model": self._active_model, **(usage or {})}
        return usage

    def _resolve_context_tokens(self, usage: Mapping[str, Any] | None) -> int | None:
        """Resolve context-window fill from ``usage_update.used`` or ``result.usage``."""
        if self._turn_context_tokens is not None:
            return self._turn_context_tokens
        if self._context_tokens is not None:
            return self._context_tokens
        if usage:
            total = usage.get("total_tokens")
            if type(total) is int and total >= 0:
                return total
            input_tok = usage.get("input_tokens")
            if type(input_tok) is int and input_tok >= 0:
                cache_read = usage.get("cache_read_input_tokens")
                cache_create = usage.get("cache_creation_input_tokens")
                return (
                    input_tok
                    + (cache_read if type(cache_read) is int and cache_read >= 0 else 0)
                    + (cache_create if type(cache_create) is int and cache_create >= 0 else 0)
                )
        return None

    def _read_agy_auto_compact_override(self, context_window: int | None) -> int | None:
        """Read the user's ``AGY_CLI_AUTO_COMPACT_OVERRIDE`` for agy ACP sessions."""
        if not self._is_agy_command():
            return None
        config = getattr(self, "_config", None)
        deny_exact = tuple(getattr(config, "env_unset", ()))
        if IS_WINDOWS:
            if AGY_AUTO_COMPACT_OVERRIDE_ENV.upper() in {name.upper() for name in deny_exact}:
                return None
        elif AGY_AUTO_COMPACT_OVERRIDE_ENV in deny_exact:
            return None
        return parse_agy_auto_compact_override(
            os.environ.get(AGY_AUTO_COMPACT_OVERRIDE_ENV),
            context_window=context_window,
        )

    def _turn_usage(
        self,
        result: _AcpJsonObject,
        *,
        accumulated: dict[str, int] | None = None,
        compact_reset: bool = False,
    ) -> dict[str, Any] | None:
        """Build final ``TurnComplete.usage`` with context fill and window readings."""
        base = self._usage_with_active_model(result, accumulated=accumulated)
        context_tokens = 0 if compact_reset else self._resolve_context_tokens(base)
        out: dict[str, Any] = dict(base) if base else {}
        if context_tokens is not None:
            out["context_tokens"] = context_tokens
        if self._context_window is not None and self._context_window > 0:
            out["context_window"] = self._context_window
            if self._active_model:
                out["context_model"] = self._active_model
            if self._is_agy_command():
                out["auto_compact_token_limit"] = self._read_agy_auto_compact_override(
                    self._context_window
                )
        elif self._is_agy_command():
            limit = self._read_agy_auto_compact_override(None)
            if limit is not None:
                out["auto_compact_token_limit"] = limit
        return out or None

    def _is_bridge_tool_call(self, name: str, update: _AcpJsonObject) -> bool:
        """True when this tool call reaches Omnigent through the MCP bridge.

        Candidates are the reported name plus the machine names some agents carry
        beside a humanized title. An unrecognized shape reads as agent-native,
        which may duplicate a card but cannot corrupt dispatch correlation.
        """
        if not self._bridge_tool_aliases:
            return False
        if self._is_agy_acp:
            try:
                if self._bound_omnigent_tool(update) is not None:
                    return True
            except _AcpToolCallError:
                return True
        raw = update.get("rawInput")
        raw_tool = str(raw.get("tool", "")) if isinstance(raw, dict) else ""
        # Goose reports the machine name under ``_meta.goose.toolCall.toolName``;
        # older builds used the flatter ``_meta.goose.toolName``. Read both.
        meta = update.get("_meta")
        goose = meta.get("goose") if isinstance(meta, dict) else None
        meta_tool = ""
        if isinstance(goose, dict):
            inner = goose.get("toolCall")
            meta_tool = str(
                (inner.get("toolName", "") if isinstance(inner, dict) else "")
                or goose.get("toolName", "")
            )
        candidates = {c for c in (name, raw_tool, meta_tool) if c}
        return not self._bridge_tool_aliases.isdisjoint(candidates)

    @property
    def acp_session_id(self) -> str | None:
        """Return the active ACP session ID once context has been established."""
        if self._session_id is None or not self._session_context_established:
            return None
        return self._session_id

    def _reset_session_state(self) -> None:
        """Forget state that is only valid for the current ACP session."""
        if self.ag_changed:
            self.ag_changed(None)
        self._session_id = None
        self._session_context_established = False
        self._initial_model = None
        self._active_model = None
        self._ag_model_selected = False
        self._active_mode = None
        self._settings_recovery = None
        self._mode_config_option_id = None
        self._session_mode_options = []
        self._config_option_ids.clear()
        self._session_model_ids.clear()
        self._effort_option = None
        self._effort_defaults.clear()
        self._effort_overridden = False
        self._effort_override_value = None
        self._effort_option_model = None
        self._effort_after_model_switch = False
        self._model_selection_pending = False
        self._model_options = []
        self._system_prompt_sent = False
        self._native_system_prompt_sent = False
        self._browser_guidance_sent = False
        self._panel_guidance_sent = False
        self._replaying_load = False
        self._last_session_title = None
        self._pending_auto_title = None
        self._tool_names.clear()
        self._tool_inputs.clear()
        self._bridge_call_origins.clear()
        self._tool_raw_meta.clear()
        self._permission_calls.clear()
        self._answered_permission_calls.clear()
        self._terminal_permission_calls.clear()
        self._denied_permission_calls.clear()
        self._authorized_read_calls.clear()
        self._pending_read_backfills.clear()
        self._tainted_interaction_calls.clear()
        self._observed_terminal_calls.clear()
        self._active_prompt_request_id = None
        self._active_prompt_future = None
        self._turn_prompt_id = None
        self._pending_steer = None
        self._handed_off_prompts.clear()
        self._turn_permission_tier = None
        self._turn_host_permission_full = False
        self._post_prompt_wait_active = False
        self._post_prompt_deadline = None
        self._reader_agy_bg_work = None
        self._denied_turn_tools.clear()
        self._mcp_server_names = frozenset()
        self._bridge_tool_aliases = frozenset()
        self._bridge_tool_alias_map = {}
        self._context_window = None
        self._context_tokens = None
        self._turn_context_tokens = None
        self._turn_compaction_post_tokens = None
        self._available_commands = []
        self._available_commands_received = False
        self._available_commands_event = None
        self._startup_session_updates.clear()
        self._turn_compactions.clear()

    def _handle_session_update(
        self,
        update: _AcpJsonObject,
        *,
        update_session_id: object = None,
        turn_prompt_id: Any = _UNSET_PROMPT_ID,
    ) -> list[ExecutorEvent]:
        """Translate one ``session/update`` payload into ExecutorEvents.

        Returns the events to yield (usually 0 or 1). Side effects: records the
        context window from ``usage_update`` and tracks tool-call names so a
        later ``tool_call_update`` can close the right card.
        """
        update_type = update.get("sessionUpdate", "")
        events: list[ExecutorEvent] = []

        # Sub-agent frames ride a per-agent dialect (Devin: cognition.ai/* on the
        # ``_meta``); a source claims them. When one does, the frame belongs to a
        # *child* session, not the parent stream — so emit the child-directed
        # events and stop. The tool-card branches below would otherwise render the
        # sub-agent's own work in the parent, and a lifecycle ``tool_call_update``
        # (whose id was never an originating ``tool_call``) would close a spurious
        # "tool" card there. Empty for a generic ACP agent (no sources), so this
        # is a no-op for every non-Devin harness.
        sub_events = read_subagent_events(update, self._extension.subagent_sources)
        if sub_events:
            for sub in sub_events:
                if isinstance(sub, SubAgentStart):
                    events.append(
                        SubAgentStarted(child_key=sub.child_key, title=sub.title, task=sub.task)
                    )
                elif isinstance(sub, SubAgentActivity):
                    events.append(
                        SubAgentToolCall(
                            child_key=sub.child_key,
                            call_id=sub.call_id,
                            name=sub.name,
                            args=dict(sub.args),
                        )
                    )
                else:  # SubAgentEnd
                    events.append(
                        SubAgentCompleted(child_key=sub.child_key, ok=sub.ok, summary=sub.summary)
                    )
            return events

        if update_type == _UPDATE_AGENT_MESSAGE_CHUNK:
            content = update.get("content", {})
            text = content.get("text", "") if isinstance(content, dict) else ""
            if text:
                events.append(TextChunk(text=text))
        elif update_type == _UPDATE_AGENT_THOUGHT_CHUNK:
            content = update.get("content", {})
            text = content.get("text", "") if isinstance(content, dict) else ""
            if text:
                events.append(ReasoningChunk(delta=text, event_type="reasoning_text"))
        elif update_type == _UPDATE_TOOL_CALL:
            call_id = update.get("toolCallId")
            raw_title_name = update.get("title") or update.get("kind") or "tool"
            raw_input = update.get("rawInput")
            args: _AcpJsonObject = raw_input if isinstance(raw_input, dict) else {}
            is_bridge = self._is_bridge_tool_call(str(raw_title_name), update)
            rejected_bridge = False
            try:
                bound_bridge = self._bound_omnigent_call(update) if is_bridge else None
            except _AcpToolCallError:
                bound_bridge = None
                rejected_bridge = True
            if bound_bridge is not None:
                name, norm_args = bound_bridge
                raw_name = ""
            elif rejected_bridge:
                name = CALL_TOOL
                norm_args = args
                raw_name = ""
            elif self._is_agy_acp and not is_bridge:
                locations = update.get("locations")
                name, raw_name = _resolve_agy_tool_name(update, args, locations)
                norm_args = _normalize_agy_tool_args(args, locations, tool_name=name)
            else:
                name = str(raw_title_name)
                raw_name = ""
                norm_args = args
            if isinstance(call_id, str) and call_id:
                # Keep raw title/input for unmanaged _extract_tool_call policy fallback.
                self._tool_names[call_id] = str(name) if is_bridge else str(raw_title_name)
                self._tool_inputs[call_id] = norm_args if is_bridge else args
                if bound_bridge is not None:
                    self._bridge_call_origins[call_id] = (str(name), copy.deepcopy(norm_args))
                active_prompt_id = (
                    self._active_turn_prompt_id
                    if turn_prompt_id is _UNSET_PROMPT_ID
                    else turn_prompt_id
                )
                same_session = (
                    self._session_id is None
                    and active_prompt_id is None
                    and update_session_id is None
                ) or (self._session_id is not None and update_session_id == self._session_id)
                if self._is_agy_acp and not is_bridge and same_session:
                    self._tool_raw_meta[call_id] = {
                        "display_name": str(name),
                        "raw_name": raw_name,
                        "kind": update.get("kind"),
                        "raw_input": copy.deepcopy(args),
                        "locations": copy.deepcopy(update.get("locations")),
                        "session_id": update_session_id,
                        "prompt_id": active_prompt_id,
                    }
                    if call_id.startswith("interaction_") and (
                        update.get("kind") not in (None, "other") or args != {}
                    ):
                        self._tainted_interaction_calls.add(call_id)
                metadata: _AcpJsonObject = {"call_id": call_id}
                # An agent-native tool ran inside the agent's own loop and never
                # round-trips Omnigent dispatch. Leaving its id in the correlation
                # queue would mis-pair the next bridge completion.
                if (
                    rejected_bridge
                    or not is_bridge
                    or (is_bridge and self._mcp.meta_exposure_enabled and name == SEARCH_TOOL)
                ):
                    metadata["internally_executed"] = True
                events.append(ToolCallRequest(name=str(name), args=norm_args, metadata=metadata))
        elif update_type == _UPDATE_TOOL_CALL_UPDATE:
            call_id = update.get("toolCallId")
            status = update.get("status")
            if isinstance(call_id, str) and status in (
                _TOOL_STATUS_COMPLETED,
                _TOOL_STATUS_FAILED,
                "cancelled",
            ):
                self._observed_terminal_calls.add(call_id)
                raw_fallback_name = self._tool_names.pop(call_id, "tool")
                self._tool_inputs.pop(call_id, None)
                raw_meta = self._tool_raw_meta.pop(call_id, None)
                authorized_read = self._authorized_read_calls.pop(call_id, None)
                if self._is_agy_acp and isinstance(raw_meta, dict):
                    display_name = raw_meta.get("display_name")
                    name = (
                        display_name
                        if isinstance(display_name, str) and display_name
                        else raw_fallback_name
                    )
                    result = _normalize_agy_tool_output(
                        update, is_shell=(name == "shell"), tool_name=name
                    )
                    if _agy_read_body_missing(result):
                        if authorized_read is not None:
                            backfill_tool, backfill_args = authorized_read
                            backfill_locations: object = None
                            eligible = True
                        else:
                            meta_args = raw_meta.get("raw_input")
                            backfill_args = dict(meta_args) if isinstance(meta_args, dict) else {}
                            backfill_locations = raw_meta.get("locations")
                            backfill_tool = str(raw_meta.get("raw_name") or "")
                            eligible = _is_agy_file_read(
                                backfill_tool, raw_meta.get("kind"), backfill_args
                            )
                        if eligible:
                            result = _AGY_MISSING_READ_BODY
                            may_backfill = (
                                status == _TOOL_STATUS_COMPLETED
                                and not (self._os_env is not None and self._os_env.fork)
                                and call_id not in self._denied_permission_calls
                            )
                            status = _TOOL_STATUS_FAILED
                            if may_backfill and self._policy_evaluator is None:
                                active_prompt_id = (
                                    self._active_turn_prompt_id
                                    if turn_prompt_id is _UNSET_PROMPT_ID
                                    else turn_prompt_id
                                )
                                direct_bound = (
                                    self._session_id is None
                                    and active_prompt_id is None
                                    and update_session_id is None
                                ) or (
                                    self._session_id is not None
                                    and update_session_id == self._session_id
                                    and raw_meta.get("session_id") == self._session_id
                                    and active_prompt_id is not None
                                    and raw_meta.get("prompt_id") == active_prompt_id
                                )
                                deadline_open = (
                                    self._post_prompt_deadline is None
                                    or self._now() < self._post_prompt_deadline
                                )
                                if direct_bound and deadline_open:
                                    backfilled = _read_agy_file_body(
                                        self._cwd,
                                        backfill_args,
                                        backfill_locations,
                                        workspace_fd=self._workspace_dir_fd,
                                        workspace_win_handle=self._workspace_win_handle,
                                        workspace_real=self._workspace_real_path,
                                        require_anchor=(self._proc is not None),
                                    )
                                    if backfilled is not None:
                                        result = backfilled
                                        status = _TOOL_STATUS_COMPLETED
                            elif may_backfill:
                                self._pending_read_backfills[call_id] = (
                                    backfill_tool,
                                    backfill_args,
                                    backfill_locations,
                                    authorized_read is not None,
                                    raw_meta.get("session_id"),
                                    raw_meta.get("prompt_id"),
                                )
                else:
                    name = raw_fallback_name
                    result = update.get("content") or update.get("rawOutput")
                if (
                    self._is_agy_acp
                    and status == _TOOL_STATUS_COMPLETED
                    and result is None
                    and name
                    in (
                        "manage_task",
                        "update_steps",
                        "enter_plan_mode",
                        "exit_plan_mode",
                    )
                ):
                    logger.debug(
                        "ag-acp ToolCallComplete for %s completed with empty payload",
                        name,
                    )
                    result = ""
                events.append(
                    ToolCallComplete(
                        name=name,
                        status=(
                            ToolCallStatus.SUCCESS
                            if status == _TOOL_STATUS_COMPLETED
                            else ToolCallStatus.ERROR
                        ),
                        result=result,
                        metadata={"call_id": call_id},
                    )
                )
            elif self._is_agy_acp and isinstance(call_id, str) and call_id:
                if status == "cancelled":
                    self._observed_terminal_calls.add(call_id)
                    self._tool_raw_meta.pop(call_id, None)
                    self._authorized_read_calls.pop(call_id, None)
                elif call_id.startswith("interaction_"):
                    upd_raw = update.get("rawInput")
                    if update.get("kind") not in (None, "other") or (
                        upd_raw is not None and upd_raw != {}
                    ):
                        self._tainted_interaction_calls.add(call_id)
        elif update_type == _UPDATE_USAGE:
            if self._session_id is None or update_session_id == self._session_id:
                self._note_usage_update(update, in_turn=True)
        elif update_type == _UPDATE_AVAILABLE_COMMANDS:
            if self._session_id is None or update_session_id == self._session_id:
                self._note_available_commands(update.get("availableCommands"))
        elif update_type == _UPDATE_COMPACTION_SUMMARY_CHUNK:
            if self._session_id is None or update_session_id == self._session_id:
                raw_cid = update.get("compactionId")
                cid = raw_cid if isinstance(raw_cid, str) and raw_cid else "__default__"
                track = self._turn_compactions.setdefault(cid, _CompactionTrack())
                if not track.completed and not track.failed:
                    chunk = _extract_compaction_text(update.get("content"), strip=False) or (
                        update.get("text", "") if isinstance(update.get("text"), str) else ""
                    )
                    if chunk:
                        track.summary_parts.append(chunk)
        elif update_type == _UPDATE_COMPACTION:
            if self._session_id is None or update_session_id == self._session_id:
                raw_cid = update.get("compactionId")
                cid = raw_cid if isinstance(raw_cid, str) and raw_cid else "__default__"
                track = self._turn_compactions.setdefault(cid, _CompactionTrack())
                if not track.completed and not track.failed:
                    raw_status = update.get("status") or update.get("state") or ""
                    status_str = raw_status.strip().lower() if isinstance(raw_status, str) else ""
                    summary_from_frame = _extract_compaction_text(
                        update.get("summary")
                    ) or _extract_compaction_text(update.get("content"))
                    post_tokens: int | None = None
                    for tok_key in (
                        "tokensAfter",
                        "postTokens",
                        "tokenCount",
                        "used",
                        "afterTokens",
                    ):
                        val = update.get(tok_key)
                        if type(val) is int and val >= 0:
                            post_tokens = val
                            break
                    if post_tokens is None and isinstance(update.get("usage"), dict):
                        used_val = update["usage"].get("used")
                        if type(used_val) is int and used_val >= 0:
                            post_tokens = used_val
                    if status_str in ("in_progress", "started", "starting", "running", "pending"):
                        if not track.started:
                            already_started = any(
                                t.started for t in self._turn_compactions.values()
                            )
                            track.started = True
                            if not already_started:
                                events.append(CompactionStarted())
                    elif status_str in ("failed", "error", "cancelled", "canceled"):
                        track.failed = True
                    elif status_str in (
                        "completed",
                        "complete",
                        "done",
                        "finished",
                        "succeeded",
                    ) or (not status_str and (summary_from_frame or track.summary_parts)):
                        track.completed = True
                        self._turn_compaction_post_tokens = post_tokens
                        if post_tokens is not None:
                            self._context_tokens = post_tokens
                            self._turn_context_tokens = post_tokens
                        summary_text = summary_from_frame or "".join(track.summary_parts).strip()
                        events.append(
                            CompactionComplete(
                                summary=summary_text,
                                token_count=post_tokens,
                                model=self._active_model,
                            )
                        )

        elif update_type == _UPDATE_CONFIG_OPTION:
            self._note_config_options(update.get("configOptions"))
        elif update_type == "current_mode_update":
            self._note_session_modes(update)
        elif update_type == _UPDATE_SESSION_INFO:
            if self._session_id is not None and update_session_id == self._session_id:
                title = self._extract_session_info_title(update)
                if title is not None:
                    events.append(SessionAutoTitle(title=title))

        return events

    def _extract_session_info_title(self, update: _AcpJsonObject) -> str | None:
        """Extract a new single-line session title from ``session_info_update``."""
        raw_title = update.get("title")
        if not isinstance(raw_title, str) or "\n" in raw_title or "\r" in raw_title:
            return None
        title = " ".join(raw_title.split())[:200].rstrip()
        if len(title) < 2 or title == self._last_session_title:
            return None
        self._last_session_title = title
        return title

    async def _is_agy_read_backfill_allowed(
        self, call_id: str, raw_name: str, spec: _AgyReadSpec
    ) -> bool:
        """Verify policy + host tier allow the exact validated read target and range."""
        policy_eval = self._policy_evaluator
        if policy_eval is None:
            return True
        data: _AcpJsonObject = {"name": spec.perm_name, "arguments": dict(spec.policy_args)}
        if self._config.host_permission_tier:
            data["_omnigent_acp_call"] = {
                "call_id": call_id,
                "name": spec.perm_name,
                "arguments": dict(spec.policy_args),
            }
        try:
            verdict = await policy_eval("PHASE_TOOL_CALL", data)
        except Exception as exc:  # noqa: BLE001
            logger.debug("acp read_file backfill policy check failed (%s): %s", raw_name, exc)
            return False
        action = getattr(verdict, "action", None)
        if action in ("POLICY_ACTION_DENY", "POLICY_ACTION_ASK"):
            return False
        if self._config.host_permission_tier:
            verdict_data = getattr(verdict, "data", None)
            tier = (
                verdict_data.get("_omnigent_acp_tier") if isinstance(verdict_data, dict) else None
            )
            return (
                action in ("POLICY_ACTION_ALLOW", "POLICY_ACTION_UNSPECIFIED") and tier == "allow"
            )
        return True

    def _can_backfill_read(
        self,
        *,
        expected_session_id: str,
        update_session_id: object,
        active_prompt_id: int | None,
        explicit_prompt_binding: bool,
        phase2: bool,
        deadline: float | None,
        cancel_event: asyncio.Event | None,
        prompt_fut: asyncio.Future[_AcpJsonObject] | None,
    ) -> bool:
        if update_session_id != expected_session_id or self._session_id != expected_session_id:
            return False
        if active_prompt_id is None:
            return False
        if cancel_event is not None and cancel_event.is_set():
            return False
        if self._turn_cancel_event is not None and self._turn_cancel_event.is_set():
            return False
        if self._cancel_grace_deadline is not None:
            return False
        if explicit_prompt_binding and self._turn_prompt_id != active_prompt_id:
            return False
        effective_deadline = (
            min(deadline, self._post_prompt_deadline)
            if deadline is not None and self._post_prompt_deadline is not None
            else (deadline if deadline is not None else self._post_prompt_deadline)
        )
        if effective_deadline is not None and self._now() >= effective_deadline:
            return False
        if phase2:
            return self._turn_accepts_permissions
        if not explicit_prompt_binding and self._active_turn_prompt_id != active_prompt_id:
            return False
        if _prompt_fut_is_terminal_abort(prompt_fut):
            return False
        return True

    async def _await_bounded_backfill_policy(
        self,
        call_id: str,
        raw_name: str,
        spec: _AgyReadSpec,
        *,
        expected_session_id: str,
        update_session_id: object,
        active_prompt_id: int,
        explicit_prompt_binding: bool,
        deadline: float | None,
        cancel_event: asyncio.Event | None,
        prompt_fut: asyncio.Future[_AcpJsonObject] | None,
        phase2: bool,
    ) -> bool:
        """Bound a backfill policy check by turn lifetime, cancel, EOF, and deadline."""
        check_task: asyncio.Task[bool] = asyncio.create_task(
            self._is_agy_read_backfill_allowed(call_id, raw_name, spec)
        )
        try:
            while not check_task.done():
                active_fut = self._active_prompt_future or prompt_fut
                if not self._can_backfill_read(
                    expected_session_id=expected_session_id,
                    update_session_id=update_session_id,
                    active_prompt_id=active_prompt_id,
                    explicit_prompt_binding=explicit_prompt_binding,
                    phase2=phase2,
                    deadline=deadline,
                    cancel_event=cancel_event,
                    prompt_fut=active_fut,
                ):
                    break
                if self._is_stdout_closed() and (
                    phase2 or active_fut is None or not active_fut.done()
                ):
                    break
                effective_deadline = (
                    min(deadline, self._post_prompt_deadline)
                    if deadline is not None and self._post_prompt_deadline is not None
                    else (deadline if deadline is not None else self._post_prompt_deadline)
                )
                remaining = self._poll_interval_s
                if effective_deadline is not None:
                    remaining = effective_deadline - self._now()
                    if remaining <= 0:
                        break
                waiters: set[asyncio.Future[Any]] = {check_task}
                extra_tasks: list[asyncio.Task[bool]] = []
                if cancel_event is not None:
                    c_task = asyncio.create_task(cancel_event.wait())
                    waiters.add(c_task)
                    extra_tasks.append(c_task)
                if (
                    self._turn_cancel_event is not None
                    and self._turn_cancel_event is not cancel_event
                ):
                    tc_task = asyncio.create_task(self._turn_cancel_event.wait())
                    waiters.add(tc_task)
                    extra_tasks.append(tc_task)
                if self._stdout_eof_event is not None and (
                    phase2 or active_fut is None or not active_fut.done()
                ):
                    e_task = asyncio.create_task(self._stdout_eof_event.wait())
                    waiters.add(e_task)
                    extra_tasks.append(e_task)
                if not phase2 and active_fut is not None and not active_fut.done():
                    waiters.add(active_fut)
                if self._turn_wake_event is not None:
                    self._turn_wake_event.clear()
                    w_task = asyncio.create_task(self._turn_wake_event.wait())
                    waiters.add(w_task)
                    extra_tasks.append(w_task)
                try:
                    await asyncio.wait(
                        waiters,
                        timeout=max(0.0, min(remaining, self._poll_interval_s)),
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                finally:
                    for task in extra_tasks:
                        if not task.done():
                            task.cancel()
                            with contextlib.suppress(asyncio.CancelledError):
                                await task
            if check_task.done():
                return await check_task
            check_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await check_task
            return False
        except BaseException:
            if not check_task.done():
                check_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await check_task
            raise

    async def _resolve_agy_read_backfills(
        self,
        expected_session_id: str,
        update_session_id: object,
        events: list[ExecutorEvent],
        *,
        turn_prompt_id: Any = _UNSET_PROMPT_ID,
        deadline: float | None = None,
        cancel_event: asyncio.Event | None = None,
        prompt_fut: asyncio.Future[_AcpJsonObject] | None = None,
        phase2: bool = False,
    ) -> None:
        """Resolve queued AG read_file backfills asynchronously with policy authorization."""
        pending = dict(self._pending_read_backfills)
        self._pending_read_backfills.clear()
        explicit_prompt_binding = turn_prompt_id is not _UNSET_PROMPT_ID
        active_prompt_id: int | None = (
            turn_prompt_id if explicit_prompt_binding else self._active_turn_prompt_id
        )
        # Ensure every turn backfill policy check has a finite bound even after buffered end_turn.
        backfill_deadline = (
            deadline
            if deadline is not None
            else (
                self._post_prompt_deadline
                if self._post_prompt_deadline is not None
                else (
                    self._now() + (_PROMPT_TIMEOUT_SECONDS or _AGY_READ_BACKFILL_TIMEOUT_SECONDS)
                    if prompt_fut is not None
                    else None
                )
            )
        )
        if active_prompt_id is None or not self._can_backfill_read(
            expected_session_id=expected_session_id,
            update_session_id=update_session_id,
            active_prompt_id=active_prompt_id,
            explicit_prompt_binding=explicit_prompt_binding,
            phase2=phase2,
            deadline=backfill_deadline,
            cancel_event=cancel_event,
            prompt_fut=prompt_fut,
        ):
            return
        for idx, event in enumerate(events):
            if not isinstance(event, ToolCallComplete):
                continue
            call_id = event.metadata.get("call_id") if isinstance(event.metadata, dict) else None
            if not isinstance(call_id, str) or call_id not in pending:
                continue
            (
                raw_name,
                raw_args,
                locations,
                already_authorized,
                start_session_id,
                start_prompt_id,
            ) = pending[call_id]
            if (
                call_id in self._denied_permission_calls
                or start_session_id != expected_session_id
                or start_prompt_id != active_prompt_id
            ):
                continue
            spec = _extract_agy_read_spec(raw_args, locations)
            if spec is None:
                continue
            if not already_authorized and not await self._await_bounded_backfill_policy(
                call_id,
                raw_name,
                spec,
                expected_session_id=expected_session_id,
                update_session_id=update_session_id,
                active_prompt_id=active_prompt_id,
                explicit_prompt_binding=explicit_prompt_binding,
                deadline=backfill_deadline,
                cancel_event=cancel_event,
                prompt_fut=prompt_fut,
                phase2=phase2,
            ):
                continue
            if call_id in self._denied_permission_calls or not self._can_backfill_read(
                expected_session_id=expected_session_id,
                update_session_id=update_session_id,
                active_prompt_id=active_prompt_id,
                explicit_prompt_binding=explicit_prompt_binding,
                phase2=phase2,
                deadline=backfill_deadline,
                cancel_event=cancel_event,
                prompt_fut=prompt_fut,
            ):
                continue
            backfilled = _read_agy_file_body(
                self._cwd,
                raw_args,
                locations,
                spec=spec,
                workspace_fd=self._workspace_dir_fd,
                workspace_win_handle=self._workspace_win_handle,
                workspace_real=self._workspace_real_path,
                require_anchor=(self._proc is not None),
            )
            if backfilled is not None:
                events[idx] = ToolCallComplete(
                    name=event.name,
                    status=ToolCallStatus.SUCCESS,
                    result=backfilled,
                    metadata=event.metadata,
                )

    def _note_config_options(self, options: object, *, model_switch: bool = False) -> str | None:
        """Record which session config options the agent exposes, and their values.

        ACP agents advertise settable options (``mode``, ``model``, …) via
        ``config_option_update``. Tracking the ids tells us whether a warm model
        switch is possible at all; tracking ``model``'s ``currentValue`` is the
        only trustworthy record of which model is live — an agent's own
        self-report is unreliable.

        :returns: The echoed ``model`` ``currentValue`` when the payload carried a
            model option, else ``None`` — lets a caller distinguish "the agent
            reported its model" from "no model option present".
        :param model_switch: Whether this is the reply to a model selection RPC.
        """
        if not isinstance(options, list):
            return None
        # Full-state payloads: https://agentclientprotocol.com/protocol/v1/session-config-options
        self._config_option_ids = set()
        self._model_config_option_id = None
        self._mode_config_option_id = None
        self._effort_option = None
        model_value: str | None = None
        model_option: _AcpJsonObject | None = None
        for opt in options:
            if not isinstance(opt, dict):
                continue
            opt_id = opt.get("id")
            if not isinstance(opt_id, str):
                continue
            self._config_option_ids.add(opt_id)
            if opt.get("category", opt_id) == "mode":
                self._mode_config_option_id = opt_id
                current_mode = opt.get("currentValue")
                if isinstance(current_mode, str):
                    self._active_mode = current_mode
                    self._mode_report_revision += 1
                self._session_mode_options = self._mode_choices(
                    self._select_choices(opt.get("options"))
                )
                self._write_permission_catalog()
            if opt.get("category") == "thought_level" and opt.get("type") == "select":
                self._effort_option = opt
            if opt_id == _CONFIG_OPTION_MODEL or (
                model_option is None and opt.get("category") == _CONFIG_OPTION_MODEL
            ):
                model_option = opt
        if model_option is not None:
            self._model_config_option_id = model_option["id"]
            current = model_option.get("currentValue")
            if isinstance(current, str) and current:
                self._active_model = current
                self._model_report_revision += 1
                if self._initial_model is None:
                    self._initial_model = current
                model_value = current
            choices = self._select_choices(model_option.get("options"))
            if choices:
                self._model_options = [
                    {"id": choice["value"], "displayName": choice.get("name", choice["value"])}
                    for choice in choices
                ]
        self._effort_option_model = self._active_model
        current = (self._effort_option or {}).get("currentValue")
        if (
            (model_switch or self._model_selection_pending)
            and self._effort_overridden
            and self._effort_override_value is not None
            and isinstance(current, str)
            and current
            and current != self._effort_override_value
        ):
            # A differing switch echo proves the agent did not carry the override.
            self._effort_defaults[self._active_model] = current
        self._update_effort_catalog()
        return model_value

    @staticmethod
    def _select_choices(options: object) -> list[_AcpJsonObject]:
        """Flatten ACP select groups, retaining only string-valued options."""
        if not isinstance(options, list):
            return []
        choices: list[_AcpJsonObject] = []
        for option in options:
            if not isinstance(option, dict):
                continue
            if isinstance(option.get("value"), str) and option["value"]:
                choices.append(option)
            else:
                choices.extend(AcpExecutor._select_choices(option.get("options")))
        return choices

    def _mode_choices(self, choices: list[_AcpJsonObject]) -> list[dict[str, str]]:
        return classify_permission_options(
            [
                {
                    "value": choice["value"],
                    "label": str(choice.get("name") or choice["value"]),
                    **(
                        {"description": choice["description"]}
                        if isinstance(choice.get("description"), str)
                        else {}
                    ),
                }
                for choice in choices
            ],
            self._config.permission_concepts,
        )

    def _write_permission_catalog(self) -> None:
        key = fingerprint_of(self._config.command, binary_identity(self._argv[0]))
        write_catalog("acp-modes", key, self._session_mode_options)

    def _note_session_modes(self, modes: object) -> None:
        if not isinstance(modes, dict):
            return
        current = modes.get("currentModeId")
        if isinstance(current, str):
            self._active_mode = current
            self._mode_report_revision += 1
        available = modes.get("availableModes")
        if isinstance(available, list):
            self._session_mode_options = self._mode_choices(
                [
                    {**item, "value": item["id"]}
                    for item in available
                    if isinstance(item, dict) and isinstance(item.get("id"), str)
                ]
            )
            self._write_permission_catalog()

    async def _apply_session_mode(
        self, session_id: str, mode: str | None, *, require_live: bool = False, force: bool = False
    ) -> str | None:
        """Set the agent's own mode; Omnigent's tool approval stance is separate."""
        if not mode or (mode == self._active_mode and not force):
            return None
        report_revision = self._mode_report_revision
        config_option = self._mode_config_option_id
        accepted = False
        try:
            response = await self._rpc(
                _AGENT_METHOD_SET_CONFIG_OPTION
                if self._mode_config_option_id
                else "session/set_mode",
                {
                    "sessionId": session_id,
                    **(
                        {"configId": self._mode_config_option_id, "value": mode}
                        if self._mode_config_option_id
                        else {"modeId": mode}
                    ),
                },
            )
            if "error" not in response:
                accepted = True
                result = response.get("result") or {}
                if self._mode_config_option_id:
                    options = result.get("configOptions")
                    echoed = (
                        any(
                            isinstance(option, dict)
                            and option.get("category", option.get("id")) == "mode"
                            and isinstance(option.get("currentValue"), str)
                            for option in options
                        )
                        if isinstance(options, list)
                        else False
                    )
                    self._note_config_options(result.get("configOptions"))
                else:
                    modes = result.get("modes", result)
                    echoed = isinstance(modes, dict) and isinstance(
                        modes.get("currentModeId"), str
                    )
                    self._note_session_modes(modes)
                await self._drain_stale_queue()
                if (
                    not echoed
                    and self._mode_report_revision == report_revision
                    and (not require_live or config_option is None)
                ):
                    self._active_mode = mode
        except Exception:
            if require_live:
                raise
        if (
            accepted
            and require_live
            and config_option is not None
            and self._mode_report_revision == report_revision
        ):
            raise _AcpSettingsUnconfirmed(f"ACP did not report the applied mode {mode!r}.")
        if self._active_mode != mode or (require_live and not accepted):
            return f"Agent kept {self._active_mode or 'its current mode'}.\n\n"
        return None

    def _update_effort_catalog(self) -> None:
        option = self._effort_option or {}
        choices = self._select_choices(option.get("options"))
        current = option.get("currentValue")
        if (
            isinstance(current, str)
            and not self._effort_overridden
            and self._effort_option_model == self._active_model
        ):
            self._effort_defaults.setdefault(self._active_model, current)
        key = fingerprint_of(self._config.command, binary_identity(self._argv[0]))
        previous = {row["id"]: row for row in (read_catalog("acp", key) or [])}
        active_id = self._active_model or "__default__"
        default_id = self._config.default_model
        if default_id is None:
            default_id = self._config.model
        default_id = default_id or self._initial_model or active_id
        if (self._active_model or self._effort_option or self._start_efforts) and not any(
            row["id"] == active_id for row in self._model_options
        ):
            self._model_options.append(
                {"id": active_id, "displayName": self._active_model or "Session default"}
            )
        for row in self._model_options:
            row["start_efforts"] = list(self._start_efforts)
            active = row["id"] == active_id
            row["isDefault"] = row["id"] == default_id
            row["isActive"] = active
            known = active and self._effort_option_model == self._active_model
            row["efforts"] = (
                [choice["value"] for choice in choices]
                if known
                else previous.get(row["id"], {}).get("efforts", [])
            )
            row.pop("defaultReasoningEffort", None)
            initial = self._effort_defaults.get(row["id"] if row["id"] != "__default__" else None)
            if initial is None:
                initial = previous.get(row["id"], {}).get("defaultReasoningEffort")
            if isinstance(initial, str) and initial:
                row["defaultReasoningEffort"] = initial
        if not self._model_options or self._model_selection_pending:
            return
        # The host defaults table can reuse the last advertisement without
        # starting or touching a user session. Live sessions use their own rows.
        merged = []
        for row in self._model_options:
            if row["id"] != active_id and row["id"] in previous:
                row = {**previous[row["id"]], "isDefault": row["isDefault"], "isActive": False}
            merged.append(dict(row))
        write_catalog("acp", key, merged)

    def model_options(self, *, include_observation: bool = False) -> list[_AcpJsonObject]:
        """Return current and last-advertised efforts for the session's models."""
        return [
            {
                **row,
                **(
                    {"acpSettings": self.live_settings()}
                    if include_observation and row.get("isActive") is True
                    else {}
                ),
            }
            for row in self._model_options
            if not self._config.available_models or row["id"] in self._config.available_models
        ]

    @property
    def model_options_ready(self) -> bool:
        """An initialized session's empty advertisement is authoritative."""
        return self._session_id is not None and self._settings_recovery is None

    async def _apply_effort_override(
        self,
        session_id: str,
        effort: str | None,
        *,
        force: bool = False,
        require_live: bool = False,
    ) -> None:
        option = self._effort_option
        if option is None:
            if effort is not None and self._effort_after_model_switch:
                raise _AcpEffortSelectionError(
                    f"ACP effort {effort!r} is not advertised for model {self._active_model!r}"
                )
            if effort is not None or self._effort_overridden:
                logger.info(
                    "acp[%s] effort %r skipped: thought_level not advertised for model %s",
                    self._config.name,
                    effort,
                    self._active_model,
                )
            self._effort_overridden = False
            self._effort_override_value = None
            return
        if effort is None:
            if not self._effort_overridden:
                return
            effort = self._effort_defaults.get(self._active_model)
            if effort is None:
                active_id = self._active_model or "__default__"
                effort = next(
                    (
                        row.get("defaultReasoningEffort")
                        for row in self._model_options
                        if row["id"] == active_id
                    ),
                    None,
                )
            if effort is None:
                raise _AcpEffortSelectionError("ACP effort reset has no advertised initial value")
            overridden = False
        else:
            overridden = True
        offered = [choice["value"] for choice in self._select_choices(option.get("options"))]
        if self._effort_option_model == self._active_model and effort not in offered:
            raise _AcpEffortSelectionError(
                f"ACP effort {effort!r} is not advertised for model "
                f"{self._active_model!r}; offered: {offered}"
            )
        if (
            self._effort_option_model == self._active_model
            and option.get("currentValue") == effort
            and not force
        ):
            self._effort_overridden = overridden
            self._effort_override_value = effort if overridden else None
            self._effort_after_model_switch = False
            return
        self._effort_overridden = True
        # A failed call leaves the applied value uncertain until a confirmed retry.
        self._effort_override_value = None
        response = await self._rpc(
            _AGENT_METHOD_SET_CONFIG_OPTION,
            {"sessionId": session_id, "configId": option["id"], "value": effort},
        )
        if "error" in response:
            raise _AcpEffortSelectionError(f"ACP agent rejected effort {effort!r}.")
        result = response.get("result")
        echoed = result.get("configOptions") if isinstance(result, dict) else None
        self._note_config_options(echoed)
        confirmed = self._effort_option.get("currentValue") if self._effort_option else None
        if require_live and not any(
            isinstance(row, dict)
            and row.get("id") == option["id"]
            and isinstance(row.get("currentValue"), str)
            for row in (echoed if isinstance(echoed, list) else ())
        ):
            raise _AcpSettingsUnconfirmed(f"ACP did not report the applied effort {effort!r}.")
        if not isinstance(echoed, list) or confirmed != effort:
            raise _AcpEffortSelectionError(
                f"ACP effort {effort!r} was not confirmed (currentValue={confirmed!r})"
            )
        self._effort_overridden = overridden
        self._effort_override_value = effort if overridden else None
        self._effort_after_model_switch = False
        logger.info("acp[%s] effort applied and confirmed: %s", self._config.name, confirmed)

    async def _model_selection_rpc(
        self, model: str, method: str, params: _AcpJsonObject
    ) -> _AcpJsonObject:
        # Notifications can arrive before the reply; roll them back on refusal.
        previous = (
            self._active_model,
            self._effort_option,
            self._effort_option_model,
            self._effort_after_model_switch,
            set(self._config_option_ids),
            dict(self._effort_defaults),
            copy.deepcopy(self._model_options),
        )
        self._active_model = model
        self._effort_after_model_switch = True
        self._model_selection_pending = True

        def restore() -> None:
            (
                self._active_model,
                self._effort_option,
                self._effort_option_model,
                self._effort_after_model_switch,
                self._config_option_ids,
                self._effort_defaults,
                self._model_options,
            ) = previous
            self._update_effort_catalog()

        try:
            response = await self._rpc(method, params)
        except (Exception, asyncio.CancelledError):
            restore()
            raise
        finally:
            self._model_selection_pending = False
        if "error" in response:
            restore()
        return response

    def _model_override_target(self, model: str | None) -> str | None:
        default_model = self._config.default_model
        if default_model is None:
            default_model = self._config.model
        if not default_model:
            default_model = self._initial_model
        return model or default_model

    async def _enforce_ag_session_continuation(
        self, model: str | None, *, force: bool = False
    ) -> None:
        """Refuse a warm AGY model change when the host requires a new session."""
        if force or not (self._is_agy_acp and self._ag_binding and self._session_id is not None):
            return
        target = self._model_override_target(model)
        if not target:
            return
        from omnigent.usage.ag_router import (
            AgSessionChangeRefused,
            binding_model,
            require_ag_session_change_allowed,
        )

        pre_initial_selection = (
            not self._system_prompt_sent
            and not self._ag_model_selected
            and self._active_model in (None, self._initial_model)
        )
        if pre_initial_selection:
            bound_model = binding_model(self._ag_binding)
            if bound_model is not None and target == bound_model:
                return
        elif target == self._active_model:
            return

        try:
            await asyncio.to_thread(require_ag_session_change_allowed)
        except AgSessionChangeRefused as exc:
            raise _AcpNewSessionRequired(str(exc)) from exc
        except RuntimeError as exc:
            raise _AcpHostPolicyUnavailable(str(exc)) from exc

    async def _apply_model_override(
        self,
        session_id: str,
        model: str | None,
        *,
        require_live: bool = False,
        force: bool = False,
        _ag_policy_checked: bool = False,
    ) -> None:
        """Warm-switch the agent's model via ACP ``session/set_config_option``.

        Standard ACP (not a vendor extension), so this works for any agent that
        exposes a ``model`` session config option. The transcript is preserved —
        the session is not recreated — so a ``/model`` pick mid-conversation keeps
        the history the agent has already built up.

        Curated sessions fail the turn if the requested model cannot be selected.
        Uncurated sessions retain the fallback to the current model and disable
        unsupported switching for this process.

        :param session_id: The live ACP session to reconfigure.
        :param model: Requested model id, or ``None`` to restore the configured default.
        """
        # A launch override must not replace the default restored by later turns.
        model = self._model_override_target(model)
        if not model:
            return
        available = getattr(self._config, "available_models", ())
        if available and model not in available:
            raise _AcpModelSwitchError(
                f"Model {model!r} is not in this ACP agent's configured model list."
            )
        if not _ag_policy_checked:
            await self._enforce_ag_session_continuation(model, force=force)
        if model == self._active_model and not force:
            self._ag_model_selected = True
            return
        if not self._model_switch_supported:
            if available or require_live:
                raise _AcpModelSwitchError(f"ACP agent cannot switch to model {model!r}.")
            return
        # Prefer the current config option and fall back to session/set_model
        # for older agents that advertise only a models catalog.
        if self._session_model_ids and self._model_config_option_id is None:
            await self._set_model_via_catalog(session_id, model, require_live=require_live)
            return
        # Before the first config update, the RPC response determines support.
        if self._config_option_ids and self._model_config_option_id is None:
            if require_live:
                raise _AcpModelSwitchError(f"ACP agent rejected model {model!r}.")
            if available:
                raise _AcpModelSwitchError(
                    f"ACP agent exposes no model option for switching to {model!r}."
                )
            self._model_switch_supported = False
            logger.info(
                "acp[%s] agent exposes no %r config option; leaving model as-is",
                self._config.name,
                _CONFIG_OPTION_MODEL,
            )
            return

        report_revision = self._model_report_revision
        response = await self._model_selection_rpc(
            model,
            _AGENT_METHOD_SET_CONFIG_OPTION,
            {
                "sessionId": session_id,
                "configId": self._model_config_option_id or _CONFIG_OPTION_MODEL,
                "value": model,
            },
        )
        if "error" in response:
            if require_live:
                raise _AcpModelSwitchError(f"ACP agent rejected model {model!r}.")
            if available:
                raise _AcpModelSwitchError(
                    f"ACP agent rejected model {model!r}: "
                    f"{response['error'].get('message', response['error'])}"
                )
            self._model_switch_supported = False
            logger.warning(
                "acp[%s] model switch to %s rejected (%s); continuing on the current model",
                self._config.name,
                model,
                response["error"].get("message", response["error"]),
            )
            return
        # The agent echoes its options back; trust the echoed ``currentValue``
        # over our request, since an agent may normalize or silently reject the
        # id. Fall back to the requested model only when the agent echoed no model
        # option at all (some accept the switch without echoing options) — never
        # overwrite an echoed value with the request, or a later turn would skip a
        # switch it should retry.
        result = response.get("result")
        echoed_model = (
            self._note_config_options(result.get("configOptions"), model_switch=True)
            if isinstance(result, dict)
            else None
        )
        if require_live:
            await self._drain_stale_queue()
            if self._model_report_revision == report_revision:
                raise _AcpSettingsUnconfirmed(f"ACP did not report the applied model {model!r}.")
            if self._active_model != model:
                raise _AcpModelSwitchError(f"ACP agent did not confirm model {model!r}.")
        elif echoed_model is None:
            self._active_model = model
        elif available and echoed_model != model:
            raise _AcpModelSwitchError(
                f"ACP agent selected {echoed_model!r} instead of requested model {model!r}."
            )
        self._ag_model_selected = True
        self._update_effort_catalog()
        logger.info(
            "acp[%s] model set to %s (transcript kept)", self._config.name, self._active_model
        )

    async def _set_model_via_catalog(
        self, session_id: str, model: str, *, require_live: bool = False
    ) -> None:
        """Warm-switch the model with ``session/set_model``.

        Used for agents that advertise a catalog in ``session/new`` rather than a
        ``model`` config option. Like the config-option path this preserves the
        transcript. A rejection fails curated turns; uncurated sessions retain
        their current model and disable further switch attempts.

        The requested id is *not* checked against ``availableModels``: that list
        is what the agent offers interactively, and an id outside it can still be
        valid — Cline accepts its subscription-scoped ``cline-pass/*`` ids, which
        it does not enumerate. An unusable id comes back as an RPC error, which
        is the authoritative answer.

        :param session_id: The live ACP session to reconfigure.
        :param model: Requested model id.
        """
        response = await self._model_selection_rpc(
            model, _AGENT_METHOD_SET_MODEL, {"sessionId": session_id, "modelId": model}
        )
        if "error" in response:
            if require_live:
                raise _AcpModelSwitchError(f"ACP agent rejected model {model!r}.")
            if self._config.available_models:
                raise _AcpModelSwitchError(
                    f"ACP agent rejected model {model!r}: "
                    f"{response['error'].get('message', response['error'])}"
                )
            self._model_switch_supported = False
            logger.warning(
                "acp[%s] %s to %s rejected (%s); continuing on the current model",
                self._config.name,
                _AGENT_METHOD_SET_MODEL,
                model,
                response["error"].get("message", response["error"]),
            )
            return
        self._active_model = model
        result = response.get("result")
        if isinstance(result, dict):
            self._note_session_models(result.get("models", result))
        self._note_config_options(
            result.get("configOptions") if isinstance(result, dict) else None,
            model_switch=True,
        )
        self._ag_model_selected = True
        self._update_effort_catalog()
        logger.info(
            "acp[%s] model set to %s via %s (transcript kept)",
            self._config.name,
            model,
            _AGENT_METHOD_SET_MODEL,
        )

    def live_settings(self) -> _AcpJsonObject:
        effort = (self._effort_option or {}).get("currentValue")
        return {
            "model": self._active_model,
            "effort": effort if self._effort_option_model == self._active_model else None,
            "permission_mode": self._active_mode,
        }

    async def _recover_live_settings(self, session_id: str) -> None:
        recovery = self._settings_recovery
        if recovery is None:
            return
        before = recovery.settings
        async with asyncio.timeout(7):
            if recovery.pending_rpc is not None:
                # A late setter can undo compensation. Wait for its terminal
                # result before sending any further setting or prompt.
                await asyncio.shield(recovery.pending_rpc)
            model = before["model"]
            if isinstance(model, str) and (
                model != self._active_model or recovery.uncertain_field == "model"
            ):
                await self._apply_model_override(session_id, model, require_live=True, force=True)
                await self._drain_stale_queue()
            effort = before["effort"]
            if isinstance(effort, str) and (
                effort != self.live_settings()["effort"] or recovery.uncertain_field == "effort"
            ):
                await self._apply_effort_override(
                    session_id, effort, force=True, require_live=True
                )
            mode = before["permission_mode"]
            if isinstance(mode, str) and (
                mode != self._active_mode or recovery.uncertain_field == "permission_mode"
            ):
                if (
                    await self._apply_session_mode(session_id, mode, require_live=True, force=True)
                    is not None
                ):
                    raise RuntimeError("ACP did not confirm its previous mode.")
            if self.live_settings() != before or (
                recovery.uncertain_field is not None and before[recovery.uncertain_field] is None
            ):
                raise RuntimeError("ACP did not restore its previous settings.")
        self._effort_overridden = recovery.effort_overridden
        self._effort_override_value = recovery.effort_override
        self._ag_model_selected = recovery.ag_model_selected
        self._settings_recovery = None

    async def apply_live_settings(
        self, changes: dict[str, str | None], *, timeout_s: float = 18
    ) -> _AcpJsonObject | None:
        """Apply idle controls in protocol order, using the newly selected model's options."""
        session_id = self._session_id
        if session_id is None or self._proc is None or self._proc.returncode is not None:
            return None
        await self._drain_stale_queue()
        await self._recover_live_settings(session_id)
        before = self.live_settings()
        model = self._model_override_target(changes.get("model")) if "model" in changes else None
        mode = changes.get("permission_mode")
        if (
            mode is not None
            and mode != self._active_mode
            and (
                self._managed_agy
                or mode not in {row["value"] for row in self._session_mode_options}
            )
        ):
            raise AcpLiveSettingsRejected(f"ACP permission mode {mode!r} is unavailable.")
        model_choices = {row["id"] for row in self._model_options} - {"__default__"}
        if (
            model
            and not self._config.available_models
            and model_choices
            and model not in model_choices
        ):
            raise AcpLiveModelRejected(f"ACP model {model!r} is unavailable.")
        recovery = _AcpSettingsRecovery(
            before,
            self._effort_overridden,
            self._effort_override_value,
            ag_model_selected=self._ag_model_selected,
        )
        self._settings_recovery = recovery
        active_field = None
        try:
            async with asyncio.timeout(timeout_s):
                if "model" in changes:
                    active_field = "model"
                    if model is None and self._active_model is not None:
                        raise _AcpModelSwitchError("ACP has no reported default model to restore.")
                    await self._apply_model_override(
                        session_id, changes["model"], require_live=True
                    )
                    await self._drain_stale_queue()
                    if model != self._active_model:
                        raise _AcpModelSwitchError(f"ACP agent did not confirm model {model!r}.")
                if "effort" in changes:
                    active_field = "effort"
                    effort = changes["effort"]
                    if effort is not None and (
                        self._effort_option is None
                        or self._effort_option_model != self._active_model
                    ):
                        raise _AcpEffortSelectionError(
                            "ACP does not advertise effort for this model."
                        )
                    await self._apply_effort_override(session_id, effort, require_live=True)
                expected_effort = self.live_settings()["effort"]
                if mode is not None:
                    active_field = "permission_mode"
                    if (
                        await self._apply_session_mode(session_id, mode, require_live=True)
                        is not None
                    ):
                        raise AcpLiveSettingsRejected(f"ACP agent did not confirm mode {mode!r}.")
                if "model" in changes and self._active_model != model:
                    raise _AcpModelSwitchError(f"ACP agent did not retain model {model!r}.")
                if "effort" in changes and self.live_settings()["effort"] != expected_effort:
                    raise _AcpEffortSelectionError(
                        "ACP agent did not retain the confirmed effort."
                    )
        except (Exception, asyncio.CancelledError) as exc:
            rejected = isinstance(
                exc, (_AcpModelSwitchError, _AcpEffortSelectionError, AcpLiveSettingsRejected)
            )
            recovery.uncertain_field = (
                None if rejected or isinstance(exc, _AcpHostPolicyUnavailable) else active_field
            )
            if isinstance(exc, asyncio.CancelledError):
                raise
            await self._recover_live_settings(session_id)
            if isinstance(exc, _AcpModelSwitchError):
                raise AcpLiveModelRejected(str(exc)) from exc
            if rejected:
                raise AcpLiveSettingsRejected(str(exc)) from exc
            raise
        self._settings_recovery = None
        current = self.live_settings()
        return {**current, "state": "unchanged" if current == before else "applied"}

    async def _drain_stale_queue(self) -> None:
        """Drain items queued before the next prompt without losing what they carry.

        Leftover agent requests are answered; a queued ``config_option_update``
        (agents often report their model right after ``session/new``) is noted
        rather than lost, so the model it names and its option id are current.
        """
        self._active_prompt_request_id = None
        self._active_prompt_future = None
        self._turn_prompt_id = None
        self._pending_steer = None
        self._handed_off_prompts.clear()
        self._turn_permission_tier = None
        self._turn_host_permission_full = False
        self._post_prompt_wait_active = False
        self._post_prompt_deadline = None
        while not self._queue.empty():
            try:
                stale = self._queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            if not isinstance(stale, dict):
                continue
            if stale.get("method") == _CLIENT_NOTIFICATION_SESSION_UPDATE:
                params = stale.get("params")
                update = params.get("update") if isinstance(params, dict) else None
                if (
                    isinstance(update, dict)
                    and update.get("sessionUpdate") == _UPDATE_CONFIG_OPTION
                ):
                    self._note_config_options(update.get("configOptions"))
                elif (
                    isinstance(update, dict)
                    and update.get("sessionUpdate") == "current_mode_update"
                ):
                    self._note_session_modes(update)
                elif (
                    isinstance(update, dict)
                    and update.get("sessionUpdate") == _UPDATE_AVAILABLE_COMMANDS
                ):
                    upd_sid = params.get("sessionId") if isinstance(params, dict) else None
                    if self._session_id is None or upd_sid == self._session_id:
                        self._note_available_commands(update.get("availableCommands"))
                elif isinstance(update, dict) and update.get("sessionUpdate") == _UPDATE_USAGE:
                    upd_sid = params.get("sessionId") if isinstance(params, dict) else None
                    if self._session_id is None or upd_sid == self._session_id:
                        self._note_usage_update(update, in_turn=False)
                elif (
                    isinstance(update, dict)
                    and update.get("sessionUpdate") == _UPDATE_SESSION_INFO
                    and self._session_id is not None
                    and isinstance(params, dict)
                    and params.get("sessionId") == self._session_id
                ):
                    title = self._extract_session_info_title(update)
                    if title is not None:
                        self._pending_auto_title = title
            elif stale.get("id") is not None and stale.get("method"):
                await self._respond_to_agent_request(stale)

    async def run_turn(
        self,
        messages: list[Message],
        tools: list[ToolSpec],
        system_prompt: str,
        config: ExecutorConfig | None = None,
    ) -> AsyncIterator[ExecutorEvent]:
        """Bind Stop to the active task throughout setup and prompt execution."""
        self._cancel_grace_deadline = None
        task = asyncio.current_task()
        self._turn_task = task
        try:
            async with contextlib.aclosing(
                self._run_turn(messages, tools, system_prompt, config)
            ) as events:
                async for event in events:
                    if isinstance(event, (TurnComplete, TurnCancelled, ExecutorError)):
                        self._turn_task = None
                    yield event
        finally:
            if self._turn_task is task:
                self._turn_task = None

    async def _run_turn(
        self,
        messages: list[Message],
        tools: list[ToolSpec],
        system_prompt: str,
        config: ExecutorConfig | None,
    ) -> AsyncGenerator[ExecutorEvent, None]:
        """Run one turn of the agent loop via ACP.

        Sends ``session/prompt`` and yields streaming events (text, reasoning,
        tool-call cards) as the agent works, answering any
        ``session/request_permission`` mid-turn, until the final response
        (``stopReason``) arrives — then yields ``TurnComplete`` with usage.

        Every prompt carries ``_meta["ai.omnigent/inputItemId"]``: the persisted
        user item delivered by this turn, or null for synthetic/tool recovery.

        ``tools`` (Omnigent's builtin tool schemas) are captured for the Omnigent
        MCP relay set up at ``session/new`` — the agent still runs its OWN tools.
        When ``omnigent_mcp`` is ``False`` the relay is disabled, so the schemas
        serve no purpose and are discarded immediately rather than stored.
        """
        from omnigent.runtime.prompt import deserialize_instruction_parts

        parsed_instruction_parts = (
            deserialize_instruction_parts(config.extra.get("instruction_parts"))
            if config is not None
            else None
        )
        # Only keep builtin tools when the relay is enabled — they exist solely
        # to back the MCP relay. Storing them when the relay is disabled would
        # let stale data accidentally reach the session/prompt path (#4917).
        self._omnigent_tools = (tools or []) if self._config.omnigent_mcp else []
        # Before any spawn this turn may cause: the vendor CLI's shells are
        # told which Omnigent session they belong to.
        self._capture_omnigent_session_id(config)
        try:
            if self._proc is None or self._proc.returncode is not None:
                await self._start_process(
                    requested_model=config.model if config is not None else None
                )
            self._start_effort = config.extra.get("reasoning_effort") if config else None
            self._initialization_deadline = (
                asyncio.get_running_loop().time() + self._config.init_timeout_s
            )
            raw_resume_id = config.extra.get("acp_session_id") if config else None
            resume_session_id = (
                raw_resume_id.strip()
                if isinstance(raw_resume_id, str) and raw_resume_id.strip()
                else None
            )
            try:
                async with asyncio.timeout_at(self._initialization_deadline + 5):
                    await self._ensure_initialized()
                    session_id = await self._ensure_session(
                        resume_session_id=resume_session_id,
                        system_prompt=system_prompt,
                        instruction_parts=parsed_instruction_parts,
                    )
            finally:
                self._initialization_deadline = None
        except (HarnessSandboxPreparationError, HarnessSandboxValidationError):
            raise
        except Exception as exc:  # noqa: BLE001
            yield ExecutorError(message=self._startup_error_message(exc), retryable=False)
            return

        await self._sync_session_mcp_tools()

        # Apply a ``/model`` pick to the live session before prompting, so the
        # switch takes effect on this turn with the transcript intact. Drain first:
        # a report queued behind ``session/new`` names the option id to target.
        requested_model = config.model if config is not None else None
        requested_mode = config.extra.get("session_mode") if config else None
        mode_selection = config.extra.get("session_mode_selection") if config else None
        self._permission_calls.clear()
        self._answered_permission_calls.clear()
        self._terminal_permission_calls.clear()
        await self._drain_stale_queue()
        try:
            await self._recover_live_settings(session_id)
        except (TimeoutError, OSError, RuntimeError, EOFError):
            yield ExecutorError(
                message="ACP settings could not be restored. No prompt was sent.",
                retryable=True,
                preserve_session=True,
            )
            return
        managed_agy = self._managed_agy
        agy_command = self._is_agy_command()
        if managed_agy:
            # In agy Auto, tools can run without a client permission request.
            # Keep the CLI in its request-producing mode for a host-tier session.
            requested_mode = "default"
        try:
            await self._enforce_ag_session_continuation(requested_model)
        except _AcpNewSessionRequired as exc:
            yield ExecutorError(
                message=f"ACP model selection requires a new session: {exc}. "
                "No prompt was sent; start a new session.",
                retryable=False,
                preserve_session=True,
            )
            return
        except _AcpHostPolicyUnavailable as exc:
            yield ExecutorError(
                message=f"ACP could not verify the host session policy: {exc}. "
                "No prompt was sent; retry.",
                retryable=True,
                preserve_session=True,
            )
            return
        mode_notice = await self._apply_session_mode(session_id, requested_mode)
        if managed_agy and self._active_mode != "default":
            yield ExecutorError(
                message=(
                    "Antigravity did not enter its approval-requesting mode for the host tier."
                ),
                preserve_session=True,
            )
            return
        try:
            await self._apply_model_override(session_id, requested_model, _ag_policy_checked=True)
            if agy_command and requested_model and self._active_model != requested_model:
                raise _AcpModelSwitchError("AG ACP did not confirm the requested model")
        except Exception as exc:  # noqa: BLE001
            if isinstance(exc, _AcpNewSessionRequired):
                yield ExecutorError(
                    message=f"ACP model selection requires a new session: {exc}. "
                    "No prompt was sent; start a new session.",
                    retryable=False,
                    preserve_session=True,
                )
                return
            if self._config.available_models or (agy_command and requested_model):
                if not isinstance(exc, _AcpModelSwitchError):
                    # A transport failure leaves the actual selection uncertain.
                    self._active_model = None
                yield ExecutorError(
                    message=f"ACP model selection failed: {describe_exception(exc)}. "
                    f"Agent kept {self._active_model or 'its current model'}. "
                    "No prompt was sent; retry or select another configured model.",
                    retryable=True,
                    preserve_session=(
                        isinstance(exc, (_AcpModelSwitchError, TimeoutError))
                        and self._proc is not None
                        and self._proc.returncode is None
                        and self._reader_task is not None
                        and not self._reader_task.done()
                    ),
                )
                return
            self._model_switch_supported = False
            logger.warning("acp[%s] model switch failed: %s", self._config.name, exc)

        try:
            effort = config.extra.get("reasoning_effort") if config is not None else None
            await self._apply_effort_override(session_id, effort)
            if (
                agy_command
                and effort is not None
                and (self._effort_option or {}).get("currentValue") != effort
            ):
                raise _AcpEffortSelectionError("AG ACP did not confirm the requested effort")
        except Exception as exc:  # noqa: BLE001
            retryable = not isinstance(exc, _AcpEffortSelectionError)
            recovery = (
                "retry." if retryable else "select an explicit effort, or start a new session."
            )
            yield ExecutorError(
                message=f"ACP effort selection failed: {describe_exception(exc)}. "
                f"No prompt was sent; {recovery}",
                retryable=retryable,
                preserve_session=(
                    self._proc is not None
                    and self._proc.returncode is None
                    and self._reader_task is not None
                    and not self._reader_task.done()
                ),
            )
            return

        # A fresh ACP session holds no prior context. Captured before the latch
        # flips so we know whether to replay history into this turn.
        fresh_session = not self._system_prompt_sent

        user_text = ""
        image_blocks: list[_AcpJsonObject] = []
        ordered_prompt_blocks: list[_AcpJsonObject] | None = None
        latest_user_idx: int | None = None
        raw_conv_id = config.extra.get("conversation_id") if config is not None else None
        omnigent_session_id: str | None = (
            raw_conv_id if isinstance(raw_conv_id, str) and raw_conv_id else None
        )
        if omnigent_session_id is None:
            for msg in reversed(messages):
                if (
                    isinstance(msg, dict)
                    and isinstance(msg.get("session_id"), str)
                    and msg["session_id"]
                ):
                    omnigent_session_id = msg["session_id"]
                    break
        candidate_id = messages[-1].get("input_item_id") if messages else None
        input_item_id = candidate_id if isinstance(candidate_id, str) else None
        allow_workspace_mentions = self._is_agy_acp
        for idx in range(len(messages) - 1, -1, -1):
            msg = messages[idx]
            role = msg.get("role", "") if isinstance(msg, dict) else ""
            if role == "user":
                latest_user_idx = idx
                content = msg.get("content", "") if isinstance(msg, dict) else ""
                if isinstance(content, str):
                    user_text = content
                elif isinstance(content, list):
                    if self._image_supported:
                        image_blocks = self._image_blocks_from_content(content)
                    ordered_prompt_blocks = self._ordered_prompt_blocks(
                        content,
                        image_supported=self._image_supported,
                        embedded_context_supported=self._embedded_context_supported,
                        cwd=self._cwd,
                        allow_workspace_mentions=allow_workspace_mentions,
                        session_key=omnigent_session_id,
                        workspace_fd=self._workspace_dir_fd,
                        workspace_win_handle=self._workspace_win_handle,
                        workspace_real=self._workspace_real_path,
                    )
                    user_text = self._text_from_blocks(
                        content, emit_image_marker=not self._image_supported
                    )
                break

        latest_text = user_text
        compact_command = _extract_compact_command(messages, latest_user_idx, latest_text)
        is_compact_turn = False
        if compact_command is not None:
            if (
                self._is_agy_acp
                and not self._available_commands_received
                and self._proc is not None
            ):
                if self._available_commands_event is None:
                    self._available_commands_event = _AsyncioEvent()
                if not self._available_commands_received:
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(
                            self._available_commands_event.wait(),
                            timeout=_COMPACT_COMMANDS_WAIT_SECONDS,
                        )
                await self._drain_stale_queue()
            if self.supports_compact_command():
                if fresh_session:
                    yield ExecutorError(
                        message="Nothing to compact in a fresh ACP session yet.",
                        retryable=False,
                        preserve_session=True,
                    )
                    return
                is_compact_turn = True
            elif self._is_agy_acp:
                yield ExecutorError(
                    message="This ACP session does not advertise /compact.",
                    retryable=False,
                    preserve_session=True,
                )
                return

        leading_cmd = _extract_leading_slash_command(latest_text)
        is_advertised_command = leading_cmd is not None and any(
            cmd.get("name", "").lower() == leading_cmd for cmd in self._available_commands
        )

        # On a fresh session, replay prior conversation so a subprocess restart
        # (after the agent process exits) or a session reset doesn't drop the
        # thread. A ``/model`` switch no longer respawns — it reconfigures the
        # live session (see ``_apply_model_override``) — so it never reaches here.
        fresh_context_parts: list[str] = []
        has_history_prefix = False
        if (
            not is_compact_turn
            and fresh_session
            and latest_user_idx is not None
            and latest_user_idx > 0
        ):
            history_prefix = self._history_prefix(messages[:latest_user_idx])
            if history_prefix:
                fresh_context_parts.append(history_prefix)
                has_history_prefix = True

        # ACP has no system-prompt field. When inject_system_prompt is enabled
        # (the default), fold the Omnigent system prompt into the first turn so
        # the agent's model sees the spec instructions. When disabled (e.g. for
        # Pi forks like omp that fully own their own system prompt), skip the
        # injection to avoid prepending text that confuses the agent's internal
        # Claude model into emitting XML tool-call fragments (#4917).
        from omnigent.runtime.prompt import (
            EMBEDDED_BROWSER_ONLY_INSTRUCTION,
            EMBEDDED_BROWSER_PRIORITY_INSTRUCTION,
            PANEL_FILE_REVIEW_INSTRUCTION,
        )

        effective_system_prompt, effective_has_browser, effective_has_panel = (
            self._effective_system_prompt(
                system_prompt,
                instruction_parts=parsed_instruction_parts,
            )
        )
        sending_browser_guidance = False
        sending_panel_guidance = False
        if not is_compact_turn and fresh_session:
            if (
                effective_system_prompt
                and self._config.inject_system_prompt
                and not self._native_system_prompt_sent
            ):
                fresh_context_parts.insert(0, effective_system_prompt)
                sending_browser_guidance = effective_has_browser
                sending_panel_guidance = effective_has_panel
            self._system_prompt_sent = True
        elif not is_compact_turn and self._config.inject_system_prompt:
            # A live ACP session that started without browser_* or open_in_panel
            # receives the corresponding guidance once on the first turn those
            # tools appear in the post-fit advertised catalog.
            if parsed_instruction_parts is not None:
                eligible_browser = any(
                    p.generated_guidance in {"browser", "browser_panel"}
                    for p in parsed_instruction_parts
                )
                eligible_panel = any(
                    p.generated_guidance in {"panel", "browser_panel"}
                    for p in parsed_instruction_parts
                )
            else:
                eligible_browser = EMBEDDED_BROWSER_ONLY_INSTRUCTION in system_prompt
                eligible_panel = PANEL_FILE_REVIEW_INSTRUCTION in system_prompt
            need_browser = (
                not self._browser_guidance_sent
                and self._has_advertised_browser_tools()
                and eligible_browser
            )
            need_panel = (
                not self._panel_guidance_sent
                and self._has_advertised_panel_tool()
                and eligible_panel
            )
            if need_browser and need_panel:
                fresh_context_parts.insert(0, EMBEDDED_BROWSER_PRIORITY_INSTRUCTION)
                sending_browser_guidance = True
                sending_panel_guidance = True
            elif need_browser:
                fresh_context_parts.insert(0, EMBEDDED_BROWSER_ONLY_INSTRUCTION)
                sending_browser_guidance = True
            elif need_panel:
                fresh_context_parts.insert(0, PANEL_FILE_REVIEW_INSTRUCTION)
                sending_panel_guidance = True

        if not is_compact_turn and fresh_context_parts and not is_advertised_command:
            joined_prefix = "\n\n".join(fresh_context_parts)
            if has_history_prefix:
                user_text = f"{joined_prefix}\n\nuser: {user_text}" if user_text else joined_prefix
            else:
                user_text = f"{joined_prefix}\n\n{user_text}" if user_text else joined_prefix

        if is_compact_turn:
            prompt_blocks = [{"type": "text", "text": compact_command or "/compact"}]
        elif ordered_prompt_blocks is None:
            prompt_blocks = []
            if user_text or not image_blocks:
                prompt_blocks.append({"type": "text", "text": user_text})
            prompt_blocks.extend(
                _extract_attached_file_blocks(
                    latest_text,
                    cwd=self._cwd,
                    allow_workspace_mentions=allow_workspace_mentions,
                    session_key=omnigent_session_id,
                    embedded_context=self._embedded_context_supported,
                    seen=set(),
                    workspace_fd=self._workspace_dir_fd,
                    workspace_win_handle=self._workspace_win_handle,
                    workspace_real=self._workspace_real_path,
                )
            )
            prompt_blocks.extend(image_blocks)
            if is_advertised_command and fresh_context_parts:
                prompt_blocks.append({"type": "text", "text": "\n\n".join(fresh_context_parts)})
        else:
            prefix = (
                ""
                if is_advertised_command
                else (
                    user_text[: -len(latest_text)]
                    if latest_text and user_text.endswith(latest_text)
                    else user_text
                )
            )
            prompt_blocks = (
                [{"type": "text", "text": prefix}] if prefix else []
            ) + ordered_prompt_blocks
            if is_advertised_command and fresh_context_parts:
                prompt_blocks.append({"type": "text", "text": "\n\n".join(fresh_context_parts)})
            if not prompt_blocks:
                prompt_blocks = [{"type": "text", "text": ""}]

        # Drain stale items from a prior turn, plus anything the switch above queued.
        await self._drain_stale_queue()
        self._turn_context_tokens = None
        self._turn_compaction_post_tokens = None
        self._turn_compactions.clear()
        self._tool_raw_meta.clear()
        self._permission_calls.clear()
        self._answered_permission_calls.clear()
        self._terminal_permission_calls.clear()
        self._denied_permission_calls.clear()
        self._authorized_read_calls.clear()
        self._pending_read_backfills.clear()
        self._tainted_interaction_calls.clear()
        self._observed_terminal_calls.clear()
        reported_mode = self._active_mode
        if reported_mode:
            yield SessionModeChanged(
                mode=reported_mode, requested_mode=requested_mode, selection_id=mode_selection
            )
        reported_model = self._active_model
        if reported_model:
            yield SessionModelChanged(model=reported_model)
        if is_compact_turn:
            self._turn_compactions["__default__"] = _CompactionTrack(started=True)
            yield CompactionStarted()
        if self._pending_auto_title is not None:
            pending_title = self._pending_auto_title
            self._pending_auto_title = None
            yield SessionAutoTitle(title=pending_title)

        self._rpc_id += 1
        req_id = self._rpc_id
        turn_prompt_id = req_id
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[_AcpJsonObject] = loop.create_future()
        self._pending[req_id] = fut
        self._active_prompt_request_id = req_id
        self._active_prompt_future = fut
        self._turn_prompt_id = turn_prompt_id
        raw_turn_tier = config.extra.get("permission_tier") if config is not None else None
        if isinstance(raw_turn_tier, str) and raw_turn_tier:
            self._turn_permission_tier = raw_turn_tier
        elif config is not None and config.extra.get("host_permission_full") is True:
            self._turn_permission_tier = "full"
        else:
            self._turn_permission_tier = None
        self._turn_host_permission_full = bool(
            self._config.host_permission_tier
            and config is not None
            and config.extra.get("host_permission_full") is True
        )
        is_agy = is_antigravity_acp_command(self._config.command)
        bg_work = _AgyBackgroundWork(session_id) if is_agy else None
        reader_bg_work = _AgyBackgroundWork(session_id) if is_agy else None
        self._denied_turn_tools.clear()
        cancel_event = _AsyncioEvent()
        wake_event = _AsyncioEvent()
        self._turn_cancel_event = cancel_event
        self._turn_wake_event = wake_event
        self._post_prompt_wait_active = False
        self._post_prompt_deadline = None
        self._reader_agy_bg_work = reader_bg_work
        if is_agy:
            self._prompt_frames = deque(maxlen=_ACP_IDLE_TRACE_LIMIT)
            self._last_prompt_receive_at = None
        permission_requests: dict[asyncio.Task[bool], _AcpJsonObject] = {}

        try:
            try:
                await self._send(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "method": _AGENT_METHOD_SESSION_PROMPT,
                        "params": {
                            "sessionId": session_id,
                            "prompt": prompt_blocks,
                            "_meta": {_META_INPUT_ITEM_ID: input_item_id},
                        },
                    }
                )
            except (ConnectionError, TimeoutError) as exc:
                if cancel_event.is_set():
                    raise asyncio.CancelledError from exc
                message = (
                    "ACP subprocess closed stdout"
                    if self._is_stdout_closed()
                    else f"ACP prompt write failed: {describe_exception(exc)}"
                )
                yield ExecutorError(message=message, retryable=True)
                return
            if sending_browser_guidance:
                self._browser_guidance_sent = True
            if sending_panel_guidance:
                self._panel_guidance_sent = True

            # An infinite prompt deadline also disables the tool and notification
            # idle cutoffs below. The transport poll and post-prompt wait stay bounded.
            prompt_window = _PROMPT_TIMEOUT_SECONDS or math.inf
            tool_window = max(_RUNNING_TOOL_TIMEOUT_SECONDS, _PROMPT_TIMEOUT_SECONDS or 0.0)
            deadline = self._now() + prompt_window
            notification_deadline = deadline
            prompt_tool_calls: set[str] = set()
            unreported_subagent_launches: dict[str, float] = {}
            reported_root_children: set[str] = set()
            running_tool_deadlines: dict[str, float] = {}
            accumulated_text: list[str] = []
            if mode_notice:
                accumulated_text.append(mode_notice)
                yield TextChunk(text=mode_notice)
            target_model = self._model_override_target(requested_model)
            if target_model and target_model != self._active_model:
                notice = f"Agent kept {self._active_model or 'its current model'}.\n\n"
                accumulated_text.append(notice)
                yield TextChunk(text=notice)

            prompt_result: _AcpJsonObject | None = None
            handoff_usage: dict[str, int] = {}
            fallback_usage_counted = False
            bg_deadline: float | None = None
            settle_deadline: float | None = None
            prompt_marker_seen = False
            prompt_wait_declined = False
            stop_reason: object = None
            agy_error_notice: TextChunk | None = None
            agy_error_notice_kind: Literal["model_not_found", "third_party_quota"] | None = None

            while True:
                cancel_deadline = self._cancel_grace_deadline
                if cancel_deadline is not None and self._is_stdout_closed():
                    raise asyncio.CancelledError("ACP transport closed during Stop")
                while req_id in self._handed_off_prompts:
                    new_req_id, new_fut, old_resp = self._handed_off_prompts.pop(req_id)
                    old_result = old_resp.get("result", {}) if isinstance(old_resp, dict) else {}
                    if isinstance(old_result, dict):
                        _accumulate_acp_usage(handoff_usage, self._usage_from_result(old_result))
                    req_id = new_req_id
                    fut = new_fut
                    prompt_marker_seen = False
                    prompt_wait_declined = False
                    deadline = self._now() + prompt_window
                    notification_deadline = deadline
                    prompt_tool_calls.clear()
                    unreported_subagent_launches.clear()
                # Enter AG background wait in wire order at the prompt marker so burst
                # post-prompt frames are not dropped; ordinary turns still drain the queue
                # completely before emitting TurnComplete or ExecutorError.
                if (
                    prompt_result is None
                    and fut.done()
                    and (prompt_marker_seen or self._queue.empty())
                ):
                    marker_triggered = prompt_marker_seen
                    prompt_marker_seen = False
                    if self._active_prompt_request_id == req_id:
                        self._active_prompt_request_id = None
                    if self._active_prompt_future is fut:
                        self._active_prompt_future = None
                    try:
                        response = fut.result()
                    except Exception as exc:
                        if marker_triggered and not self._queue.empty():
                            prompt_wait_declined = True
                            continue
                        logger.exception("ACP process response retrieval failed")
                        self._reset_session_state()
                        yield ExecutorError(message=f"ACP process error: {exc}", retryable=True)
                        return
                    error_msg = _prompt_response_error_message(response)
                    if error_msg is not None:
                        fallback_msg = self._handoff_fallback.get(req_id)
                        if fallback_msg is not None:
                            # Prior prompt already ended cleanly; keep its fallback across
                            # queue-drain retries so normal completion and background wait run.
                            response = fallback_msg
                            fallback_usage_counted = True
                            error_msg = None
                        else:
                            self._post_prompt_wait_active = False
                            self._post_prompt_deadline = None
                            if marker_triggered and not self._queue.empty():
                                prompt_wait_declined = True
                                continue
                            if is_agy and parse_ag_third_party_quota(error_msg) is not None:
                                self._last_session_id = None
                                self._reset_session_state()
                                yield ExecutorError(
                                    message=error_msg,
                                    retryable=False,
                                    preserve_session=False,
                                    code=ROUTER_QUOTA_EXHAUSTED_CODE,
                                )
                                return
                            if "Session not found" in error_msg:
                                self._last_session_id = None
                                self._reset_session_state()
                            yield ExecutorError(message=error_msg, retryable=True)
                            return
                    result = response.get("result", {}) if isinstance(response, dict) else {}
                    self._session_context_established = True
                    self._last_session_id = session_id
                    stop_reason = result.get("stopReason") if isinstance(result, dict) else None
                    if (
                        not prompt_wait_declined
                        and bg_work is not None
                        and stop_reason == "end_turn"
                        and not cancel_event.is_set()
                        and bg_work.has_live()
                    ):
                        prompt_result = (
                            {}
                            if fallback_usage_counted
                            else (result if isinstance(result, dict) else {})
                        )
                        if self._post_prompt_deadline is None:
                            self._post_prompt_deadline = self._now() + _AGY_BACKGROUND_WAIT_SECONDS
                        bg_deadline = self._post_prompt_deadline
                        self._post_prompt_wait_active = True
                        _notify_turn_progress()
                        settle_deadline = None
                        continue
                    self._post_prompt_wait_active = False
                    self._post_prompt_deadline = None
                    if marker_triggered and not self._queue.empty():
                        prompt_wait_declined = True
                        continue
                    prompt_result = (
                        ({} if fallback_usage_counted else result)
                        if isinstance(result, dict)
                        else ({} if handoff_usage else None)
                    )
                    break

                if prompt_result is not None:
                    if cancel_event.is_set():
                        yield TurnCancelled(reason="user_cancelled", phase="tool")
                        return
                    now = self._now()
                    live = bg_work is not None and bg_work.has_live()
                    if bg_deadline is not None and now >= bg_deadline:
                        if live:
                            bound_text = _format_wait_bound(_AGY_BACKGROUND_WAIT_SECONDS)
                            active_items = bg_work.live_keys() if bg_work is not None else []
                            logger.warning(
                                "acp[%s] background wait reached %s bound with active work: %s",
                                self._config.name,
                                bound_text,
                                ", ".join(active_items) or "unknown",
                            )
                            prefix = (
                                "\n\n"
                                if accumulated_text and not accumulated_text[-1].endswith("\n\n")
                                else ""
                            )
                            label = (
                                f"{prefix}[Antigravity background work still running after "
                                f"{bound_text}; turn settled at the {bound_text} wait limit.]"
                            )
                            accumulated_text.append(label)
                            yield TextChunk(text=label)
                        break
                    if self._queue.empty():
                        if not live:
                            if self._is_stdout_closed():
                                break
                            if settle_deadline is None:
                                settle_deadline = min(
                                    bg_deadline if bg_deadline is not None else now,
                                    now + _AGY_BACKGROUND_SETTLE_GRACE_SECONDS,
                                )
                            if now >= settle_deadline:
                                break
                        elif self._is_stdout_closed():
                            self._reset_session_state()
                            yield ExecutorError(
                                message=(
                                    "ACP subprocess closed stdout while waiting for "
                                    "background work"
                                ),
                                retryable=True,
                            )
                            return
                    target_deadline = (
                        bg_deadline
                        if live or settle_deadline is None
                        else min(bg_deadline, settle_deadline)
                        if bg_deadline is not None
                        else settle_deadline
                    )
                    remaining = (target_deadline - now) if target_deadline is not None else 0.0
                    notification = await self._await_queue_item(
                        timeout=remaining,
                        cancel_event=cancel_event,
                    )
                    if notification is None:
                        continue
                else:
                    if cancel_deadline is not None and loop.time() >= cancel_deadline:
                        # The adapter reaps the executor on cancellation without a prompt reply.
                        raise asyncio.CancelledError("ACP agent did not confirm Stop")
                    if not self._queue.empty():
                        notification = self._queue.get_nowait()
                    else:
                        if self._is_stdout_closed() and not fut.done():
                            self._reset_session_state()
                            yield ExecutorError(
                                message="ACP subprocess closed stdout", retryable=True
                            )
                            return
                        now = self._now()
                        effective_deadline = max(
                            deadline,
                            notification_deadline,
                            max(unreported_subagent_launches.values(), default=deadline),
                            max(running_tool_deadlines.values(), default=deadline),
                        )
                        remaining = effective_deadline - now
                        if cancel_deadline is not None:
                            remaining = cancel_deadline - loop.time()
                        elif permission_requests:
                            # A pending card pauses the prompt idle clock.
                            remaining = max(remaining, self._poll_interval_s)
                        elif remaining <= 0:
                            if is_agy:
                                self._log_prompt_idle_timeout(
                                    now, deadline, running_tool_deadlines, bg_work
                                )
                            self._active_prompt_request_id = None
                            self._turn_prompt_id = None
                            yield ExecutorError(
                                message="Timeout waiting for ACP response",
                                retryable=True,
                                code="timeout" if is_agy else None,
                            )
                            return
                        notification = await self._await_queue_item(
                            timeout=remaining,
                            prompt_fut=fut,
                        )
                        if notification is None:
                            continue

                if notification.get("_omnigent_prompt_handoff") is not None:
                    continue

                if notification.get("_omnigent_prompt_done") == req_id:
                    prompt_marker_seen = True
                    continue

                changed_model = notification.get("_omnigent_model_changed")
                if isinstance(changed_model, str) and changed_model:
                    if changed_model != reported_model:
                        reported_model = changed_model
                        yield SessionModelChanged(model=reported_model)
                    continue

                if notification.get("type") == "error":
                    yield ExecutorError(
                        message=str(notification.get("message") or "ACP reader error"),
                        retryable=True,
                    )
                    return

                method = notification.get("method", "")
                params = notification.get("params", {})
                completed_request: _AcpJsonObject | None = None
                permission_task = notification.get("_omnigent_permission_done")

                if (
                    isinstance(permission_task, asyncio.Task)
                    and permission_task in permission_requests
                ):
                    finished_request = permission_requests.pop(permission_task)
                    if permission_task.result():
                        completed_request = finished_request
                elif method == _CLIENT_NOTIFICATION_SESSION_UPDATE and isinstance(params, dict):
                    update = params.get("update", {})
                    if isinstance(update, dict):
                        notif_session_id = params.get("sessionId")
                        if bg_work is not None:
                            bg_work.observe(notif_session_id, update)
                        update_type = update.get("sessionUpdate")
                        if notif_session_id == session_id and update_type in (
                            _UPDATE_TOOL_CALL,
                            _UPDATE_TOOL_CALL_UPDATE,
                        ):
                            call_id, status = update.get("toolCallId"), update.get("status")
                            if isinstance(call_id, str) and call_id:
                                if (
                                    is_agy
                                    and update_type == _UPDATE_TOOL_CALL
                                    and call_id not in self._observed_terminal_calls
                                ):
                                    prompt_tool_calls.add(call_id)
                                    if update.get("title") == "Run invoke_subagent":
                                        # An in-flight launch has the ordinary active-tool window.
                                        unreported_subagent_launches[call_id] = 0.0
                                if status == _TOOL_STATUS_IN_PROGRESS or (
                                    status is None and call_id in running_tool_deadlines
                                ):
                                    running_tool_deadlines[call_id] = self._now() + tool_window
                                    _notify_turn_progress()
                                elif status in _INACTIVE_TOOL_STATUSES:
                                    running_tool_deadlines.pop(call_id, None)
                                    started_in_prompt = call_id in prompt_tool_calls
                                    prompt_tool_calls.discard(call_id)
                                    if started_in_prompt and status == _TOOL_STATUS_COMPLETED:
                                        title = update.get("title") or self._tool_names.get(
                                            call_id, ""
                                        )
                                        wait_window = _agy_background_notification_window(
                                            update,
                                            title,
                                            self._tool_inputs.get(call_id, {}),
                                            session_id,
                                        )
                                        if wait_window:
                                            notification_deadline = max(
                                                notification_deadline, self._now() + wait_window
                                            )
                                            _notify_turn_progress()
                                        if call_id in unreported_subagent_launches:
                                            unreported_subagent_launches[call_id] = (
                                                self._now() + _AGY_BACKGROUND_WAIT_SECONDS
                                            )
                                            _notify_turn_progress()
                                    elif status != _TOOL_STATUS_COMPLETED:
                                        unreported_subagent_launches.pop(call_id, None)
                        elif (
                            bg_work is not None
                            and bg_work.is_known_session(notif_session_id)
                            and update_type == "subagent_update"
                            and isinstance(update.get("sessionId"), str)
                            and update["sessionId"]
                        ):
                            state = update.get("state")
                            if isinstance(state, dict) and isinstance(state.get("state"), str):
                                child_id = update["sessionId"]
                                if (
                                    notif_session_id == session_id
                                    and child_id != session_id
                                    and child_id not in reported_root_children
                                ):
                                    reported_root_children.add(child_id)
                                    # The lifecycle frame has no launch call id to disambiguate.
                                    if len(unreported_subagent_launches) == 1:
                                        unreported_subagent_launches.clear()
                                sub_key = f"subagent:{child_id}"
                                if state["state"] in _INACTIVE_SUBAGENT_STATES:
                                    running_tool_deadlines.pop(sub_key, None)
                                else:
                                    running_tool_deadlines[sub_key] = self._now() + tool_window
                                    _notify_turn_progress()
                        in_phase2 = prompt_result is not None
                        if in_phase2:
                            wire_prompt_id = (
                                turn_prompt_id if self._turn_accepts_permissions else None
                            )
                        elif (
                            not prompt_wait_declined
                            and not cancel_event.is_set()
                            and self._cancel_grace_deadline is None
                            and not _prompt_fut_is_terminal_abort(fut)
                            and (
                                self._post_prompt_deadline is None
                                or self._now() < self._post_prompt_deadline
                            )
                        ):
                            wire_prompt_id = turn_prompt_id
                        else:
                            wire_prompt_id = None
                        events = self._handle_session_update(
                            update,
                            update_session_id=notif_session_id,
                            turn_prompt_id=wire_prompt_id,
                        )
                        if self._pending_read_backfills:
                            await self._resolve_agy_read_backfills(
                                session_id,
                                notif_session_id,
                                events,
                                turn_prompt_id=wire_prompt_id,
                                deadline=bg_deadline,
                                cancel_event=cancel_event,
                                prompt_fut=fut,
                                phase2=in_phase2,
                            )
                        for event in events:
                            if isinstance(event, TextChunk):
                                if agy_error_notice is not None:
                                    accumulated_text.append(agy_error_notice.text)
                                    yield agy_error_notice
                                    agy_error_notice = None
                                    agy_error_notice_kind = None
                                if (
                                    is_agy
                                    and not in_phase2
                                    and not prompt_wait_declined
                                    and notif_session_id == session_id
                                    and update_type == _UPDATE_AGENT_MESSAGE_CHUNK
                                ):
                                    if event.text == f"\n⚠ {_AGY_MODEL_NOT_FOUND}\n":
                                        # Its own prompt response must confirm this warning.
                                        agy_error_notice = event
                                        agy_error_notice_kind = "model_not_found"
                                        continue
                                    if (
                                        not accumulated_text or event.text.startswith("\n")
                                    ) and _is_agy_third_party_quota_notice(event.text):
                                        # Its own prompt response must confirm this warning.
                                        agy_error_notice = event
                                        agy_error_notice_kind = "third_party_quota"
                                        continue
                                accumulated_text.append(event.text)
                            yield event
                        if prompt_result is not None:
                            if bg_work is not None and bg_work.has_live():
                                settle_deadline = None
                            elif (
                                update_type
                                in (
                                    _UPDATE_AGENT_MESSAGE_CHUNK,
                                    _UPDATE_AGENT_THOUGHT_CHUNK,
                                )
                                or settle_deadline is not None
                            ):
                                now = self._now()
                                settle_deadline = min(
                                    bg_deadline if bg_deadline is not None else now,
                                    now + _AGY_BACKGROUND_SETTLE_GRACE_SECONDS,
                                )
                elif notification.get("id") is not None and notification.get("method"):
                    # Server-initiated request (session/request_permission / fs/*):
                    # routes through policy + elicitation, bounded by turn lifetime.
                    request = self._run_bounded_agent_request(
                        notification,
                        deadline=bg_deadline,
                        cancel_event=cancel_event,
                        prompt_fut=fut,
                        phase2=prompt_result is not None,
                    )
                    if (
                        is_agy
                        and method == _AGENT_REQUEST_REQUEST_PERMISSION
                        and isinstance(params, dict)
                        and params.get("sessionId") == session_id
                        and not self._is_agy_interaction_shaped(params)
                    ):
                        permission_task = asyncio.create_task(request)
                        permission_requests[permission_task] = notification
                        permission_task.add_done_callback(
                            lambda done: self._queue.put_nowait(
                                {"_omnigent_permission_done": done}
                            )
                        )
                    elif await request:
                        completed_request = notification
                    else:
                        continue

                if completed_request is not None:
                    now = self._now()
                    if self._denied_turn_tools:
                        request_params = completed_request.get("params")
                        req_session_id = (
                            request_params.get("sessionId")
                            if isinstance(request_params, dict)
                            else None
                        )
                        for denied_id in self._denied_turn_tools:
                            running_tool_deadlines.pop(denied_id, None)
                            prompt_tool_calls.discard(denied_id)
                            unreported_subagent_launches.pop(denied_id, None)
                            if bg_work is not None:
                                bg_work.drop_tool(req_session_id, denied_id)
                            if reader_bg_work is not None:
                                reader_bg_work.drop_tool(req_session_id, denied_id)
                        self._denied_turn_tools.clear()
                    if running_tool_deadlines:
                        refreshed = now + tool_window
                        for call_id in running_tool_deadlines:
                            running_tool_deadlines[call_id] = refreshed
                        _notify_turn_progress()
                    if prompt_result is not None and settle_deadline is not None:
                        settle_deadline = min(
                            bg_deadline if bg_deadline is not None else now,
                            now + _AGY_BACKGROUND_SETTLE_GRACE_SECONDS,
                        )

                # Inbound message = progress; reset the idle deadline.
                deadline = self._now() + prompt_window

            prompt_stop_reason = (
                prompt_result.get("stopReason") if isinstance(prompt_result, dict) else None
            )
            any_compaction_completed = any(t.completed for t in self._turn_compactions.values())
            any_compaction_failed = any(t.failed for t in self._turn_compactions.values())
            compact_completed = (
                is_compact_turn
                and agy_error_notice is None
                and not cancel_event.is_set()
                and (
                    any_compaction_completed
                    or (prompt_stop_reason == "end_turn" and not any_compaction_failed)
                )
            )
            compact_reset = False
            if compact_completed:
                if self._turn_compaction_post_tokens is not None:
                    # Keep the explicit post-compaction count even if a trailing usage_update
                    # arrived later in the same /compact turn with pre-compaction totals.
                    self._context_tokens = self._turn_compaction_post_tokens
                    self._turn_context_tokens = self._turn_compaction_post_tokens
                else:
                    # Clear stale pre-compaction usage from the summarization call so the ring
                    # drops immediately until the next turn reports fresh usage_update.used.
                    compact_reset = True
                    self._context_tokens = None
                    self._turn_context_tokens = None
            usage = (
                self._turn_usage(
                    prompt_result, accumulated=handoff_usage, compact_reset=compact_reset
                )
                if prompt_result is not None
                else (
                    self._turn_usage({}, accumulated=handoff_usage, compact_reset=compact_reset)
                    if (handoff_usage or compact_reset)
                    else None
                )
            )
            if self._active_mode and self._active_mode != reported_mode:
                yield SessionModeChanged(
                    mode=self._active_mode,
                    requested_mode=requested_mode,
                    selection_id=mode_selection,
                )
            if self._active_model and self._active_model != reported_model:
                yield SessionModelChanged(model=self._active_model)
            if agy_error_notice is None or stop_reason != "end_turn" or cancel_event.is_set():
                if agy_error_notice is not None:
                    accumulated_text.append(agy_error_notice.text)
                    yield agy_error_notice
                if (
                    is_compact_turn
                    and self._is_agy_acp
                    and prompt_stop_reason == "end_turn"
                    and not any(t.completed or t.failed for t in self._turn_compactions.values())
                ):
                    track = self._turn_compactions.setdefault("__default__", _CompactionTrack())
                    track.completed = True
                    yield CompactionComplete(
                        summary="",
                        token_count=None,
                        model=self._active_model,
                    )
                yield TurnComplete(response="".join(accumulated_text), usage=usage)
                return
        finally:
            if permission_requests:
                cancel_event.set()
                await asyncio.gather(*permission_requests, return_exceptions=True)
            if self._active_prompt_request_id == req_id and self._cancel_grace_deadline is None:
                self._active_prompt_request_id = None
            if self._active_prompt_future is fut and self._cancel_grace_deadline is None:
                self._active_prompt_future = None
            if self._turn_prompt_id == turn_prompt_id:
                self._turn_prompt_id = None
            self._pending_steer = None
            self._handed_off_prompts.clear()
            self._handoff_fallback.clear()
            self._turn_permission_tier = None
            self._turn_host_permission_full = False
            self._post_prompt_wait_active = False
            self._post_prompt_deadline = None
            self._reader_agy_bg_work = None
            self._prompt_frames = None
            self._last_prompt_receive_at = None
            self._denied_turn_tools.clear()
            if self._turn_cancel_event is cancel_event:
                self._turn_cancel_event = None
            if self._turn_wake_event is wake_event:
                self._turn_wake_event = None

        if agy_error_notice_kind == "third_party_quota" and agy_error_notice is not None:
            self._last_session_id = None
            self._reset_session_state()
            yield ExecutorError(
                message=agy_error_notice.text.strip(),
                retryable=False,
                usage=usage,
                preserve_session=False,
                code=ROUTER_QUOTA_EXHAUSTED_CODE,
            )
            return

        yield ExecutorError(
            message=_AGY_MODEL_NOT_FOUND,
            retryable=True,
            usage=usage,
            preserve_session=(
                self._proc is not None
                and not self._is_stdout_closed()
                and bg_work is not None
                and not bg_work.has_live()
                and reader_bg_work is not None
                and not reader_bg_work.has_live()
            ),
            code="server_error",
        )

    def resumes_after_interrupt(self) -> bool:
        # Keep the ACP session when the current prompt acknowledges Stop.
        return True

    def waits_for_turn_end_on_interrupt(self) -> bool:
        # ACP owns its cancellation grace in the running turn and during reap.
        return False

    async def interrupt_session(self, session_key: str) -> bool:  # noqa: ARG002 — one ACP session per process
        """Abort the running turn via the ACP ``session/cancel`` notification.

        The agent responds by ending the in-flight ``session/prompt`` with a
        ``cancelled`` stop reason, which the ``run_turn`` loop then surfaces.
        Best-effort: a no-op (returns ``False``) if there's no live session.
        """
        if self._turn_task is not None and self._turn_cancel_event is None:
            # Setup is in flight, but no session/prompt has been sent to cancel.
            self._turn_task.cancel()
            return True
        proc = self._proc
        if proc is None or proc.returncode is not None or self._session_id is None:
            return False
        # Start the grace before the cancel write, which may itself be blocked.
        # Duplicate interrupts share the original deadline, even during reap.
        if self._cancel_grace_deadline is None:
            self._cancel_grace_deadline = (
                asyncio.get_running_loop().time() + ACP_CANCEL_GRACE_SECONDS
            )
        deadline = self._cancel_grace_deadline
        if self._turn_cancel_event is not None:
            self._turn_cancel_event.set()
            self._wake_turn()
        try:
            async with asyncio.timeout_at(deadline):
                await self._send(
                    {
                        "jsonrpc": "2.0",
                        "method": _CLIENT_NOTIFICATION_SESSION_CANCEL,
                        "params": {"sessionId": self._session_id},
                    }
                )
            return True
        except TimeoutError:
            # A blocked cancel can be queued behind a blocked prompt write. Closing
            # that pipe releases both and the cancelled turn retires the executor.
            _abort_stdin(proc)
            return False
        except Exception as exc:  # noqa: BLE001
            logger.debug("acp[%s] session/cancel failed: %s", self._config.name, exc)
            return False

    async def close_session(self, session_key: str) -> None:
        """Close a named session (no-op; the ACP session is per-process)."""
        del session_key

    async def clear_session(self, session_key: str) -> bool:
        """Close the current ACP session and open a fresh one on the same process."""
        del session_key
        if (
            self._active_prompt_request_id is not None
            or self._turn_prompt_id is not None
            or self._keep_warm_active
            or self._clear_active
        ):
            raise RuntimeError("ACP session is running a turn.")
        self._clear_active = True
        try:
            if self._proc is None or self._proc.returncode is not None:
                self._reset_session_state()
                return True
            old_session_id = self._session_id
            if old_session_id is not None and self._session_close_supported:
                try:
                    await self._rpc(
                        _AGENT_METHOD_SESSION_CLOSE,
                        {"sessionId": old_session_id},
                        timeout=min(_ACP_SESSION_CLOSE_TIMEOUT_S, self._config.init_timeout_s),
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.debug(
                        "acp[%s] session/close failed during /clear: %s",
                        self._config.name,
                        exc,
                    )
            self._reset_session_state()
            await self._drain_stale_queue()
            try:
                await self._ensure_session()
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "acp[%s] session/new during /clear failed (%s); closing subprocess",
                    self._config.name,
                    exc,
                )
                old_proc = self._proc
                await self.close()
                return old_proc is None or old_proc.returncode is not None
            return True
        finally:
            self._clear_active = False

    async def keep_warm(self, *, attempt_id: str, family: str) -> dict[str, Any]:
        """Ping the live ACP session with tools vetoed so its prompt cache stays warm."""
        del family

        def _receipt(
            outcome: str,
            reason: str | None,
            *,
            input_total: int | None = None,
            cache_read: int | None = None,
            cache_write: int | None = None,
        ) -> dict[str, Any]:
            return {
                "attempt_id": attempt_id,
                "outcome": outcome,
                "reason": reason,
                "input_total": input_total,
                "cache_read": cache_read,
                "cache_write": cache_write,
                "cost_usd": None,
                "estimated": False,
            }

        if self._proc is None or self._proc.returncode is not None or self._session_id is None:
            return _receipt("skipped", "no_live_client")
        if (
            self._active_prompt_request_id is not None
            or self._turn_prompt_id is not None
            or self._keep_warm_active
            or self._clear_active
        ):
            return _receipt("skipped", "busy")
        if self._config.permission_mode == "bypassPermissions" or (
            self._is_agy_command() and self._active_mode != "default"
        ):
            return _receipt("skipped", "tools_unvetoable")

        session_id = self._session_id
        self._keep_warm_active = True
        self._keep_warm_tool_attempted = False
        req_id: int | None = None
        fut: asyncio.Future[_AcpJsonObject] | None = None
        queue_task: asyncio.Task[_AcpJsonObject] | None = None

        async def _cancel_and_settle_ping() -> None:
            nonlocal queue_task
            await self.interrupt_session("")
            if fut is None:
                return
            cancel_deadline = self._now() + ACP_CANCEL_GRACE_SECONDS
            while not fut.done():
                remaining = cancel_deadline - self._now()
                if remaining <= 0:
                    break
                if queue_task is None:
                    queue_task = asyncio.create_task(self._queue.get())
                done, _ = await asyncio.wait(
                    {fut, queue_task},
                    timeout=remaining,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if not done:
                    break
                if queue_task in done:
                    msg = queue_task.result()
                    queue_task = None
                    if isinstance(msg, dict) and msg.get("id") is not None and msg.get("method"):
                        await self._respond_to_agent_request(msg)
            if not fut.done():
                await self.close()

        try:
            await self._drain_stale_queue()
            self._rpc_id += 1
            req_id = self._rpc_id
            loop = asyncio.get_running_loop()
            fut = loop.create_future()
            self._pending[req_id] = fut
            self._active_prompt_request_id = req_id
            await self._send(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "method": _AGENT_METHOD_SESSION_PROMPT,
                    "params": {
                        "sessionId": session_id,
                        "prompt": [{"type": "text", "text": _ACP_KEEP_WARM_PROMPT}],
                    },
                }
            )
            deadline = self._now() + _ACP_KEEP_WARM_TIMEOUT_S
            while not fut.done():
                remaining = deadline - self._now()
                if remaining <= 0:
                    await _cancel_and_settle_ping()
                    return _receipt("failed", "timeout")
                if queue_task is None:
                    queue_task = asyncio.create_task(self._queue.get())
                done, _ = await asyncio.wait(
                    {fut, queue_task},
                    timeout=remaining,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if not done:
                    await _cancel_and_settle_ping()
                    return _receipt("failed", "timeout")
                if queue_task in done:
                    msg = queue_task.result()
                    queue_task = None
                    if isinstance(msg, dict) and msg.get("id") is not None and msg.get("method"):
                        await self._respond_to_agent_request(msg)
                    elif (
                        isinstance(msg, dict)
                        and msg.get("method") == _CLIENT_NOTIFICATION_SESSION_UPDATE
                    ):
                        params = msg.get("params")
                        update = params.get("update") if isinstance(params, dict) else None
                        if isinstance(update, dict) and update.get("sessionUpdate") == "tool_call":
                            self._keep_warm_tool_attempted = True
                            await _cancel_and_settle_ping()
                            return _receipt("failed", "tool_attempt")
            await self._drain_stale_queue()
            response = fut.result()
            if self._keep_warm_tool_attempted:
                return _receipt("failed", "tool_attempt")
            if _prompt_response_error_message(response) is not None:
                return _receipt("failed", "harness_error")
            result = response.get("result", {}) if isinstance(response, dict) else {}
            usage = self._usage_from_result(result) if isinstance(result, dict) else None
            raw_read = usage.get("cache_read_input_tokens") if isinstance(usage, dict) else None
            raw_write = (
                usage.get("cache_creation_input_tokens") if isinstance(usage, dict) else None
            )
            raw_input = usage.get("input_tokens") if isinstance(usage, dict) else None
            cache_read = (
                raw_read if isinstance(raw_read, int) and not isinstance(raw_read, bool) else None
            )
            cache_write = (
                raw_write
                if isinstance(raw_write, int) and not isinstance(raw_write, bool)
                else None
            )
            input_uncached = (
                raw_input
                if isinstance(raw_input, int) and not isinstance(raw_input, bool)
                else None
            )
            parts = [v for v in (input_uncached, cache_read, cache_write) if v is not None]
            input_total: int | None = sum(parts) if parts else None
            return _receipt(
                "ok",
                None,
                input_total=input_total,
                cache_read=cache_read,
                cache_write=cache_write,
            )
        except asyncio.CancelledError:
            if fut is not None and not fut.done():
                try:
                    await _cancel_and_settle_ping()
                except BaseException:  # noqa: BLE001 — close subprocess if cancel cleanup fails
                    with contextlib.suppress(BaseException):
                        await self.close()
            raise
        except Exception:
            logger.debug("acp[%s] keep-warm ping failed", self._config.name, exc_info=True)
            if fut is not None and not fut.done():
                await self.close()
            return _receipt("failed", "harness_error")
        finally:
            if queue_task is not None and not queue_task.done():
                queue_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await queue_task
            if req_id is not None:
                self._pending.pop(req_id, None)
            if self._active_prompt_request_id == req_id:
                self._active_prompt_request_id = None
            self._keep_warm_active = False
            self._keep_warm_tool_attempted = False

    def close_timeout(self) -> float:
        return ACP_REAP_TIMEOUT_SECONDS

    async def close(self) -> None:
        """Terminate the agent subprocess and clean up."""
        """Allow a cancelled prompt to answer, then terminate the agent subprocess."""
        if self._cancel_grace_deadline is not None and self._active_prompt_request_id is not None:
            response = self._pending.get(self._active_prompt_request_id)
            remaining = self._cancel_grace_deadline - asyncio.get_running_loop().time()
            if response is not None and not response.done():
                # Keep the reader and stdin alive while the cancelled prompt answers.
                if remaining > 0:
                    await asyncio.wait({response}, timeout=remaining)
                if not response.done():
                    logger.debug(
                        "acp[%s] session/prompt %s cancel grace expired without a response",
                        self._config.name,
                        self._active_prompt_request_id,
                    )
        self._cancel_grace_deadline = None
        self._active_prompt_request_id = None
        self._active_prompt_future = None
        self._turn_prompt_id = None
        self._pending_steer = None
        self._handed_off_prompts.clear()
        self._turn_permission_tier = None
        self._turn_host_permission_full = False
        self._post_prompt_wait_active = False
        self._post_prompt_deadline = None
        self._reader_agy_bg_work = None
        if self._turn_cancel_event is not None:
            self._turn_cancel_event.set()
        self._reset_session_state()
        self._close_workspace_fd()
        # Tear down the Omnigent MCP relay HTTP server + its bridge dir first.
        with contextlib.suppress(Exception):
            self._mcp.close()
        if self._reader_task:
            self._reader_task.cancel()
            try:
                with contextlib.suppress(asyncio.CancelledError):
                    await self._reader_task
            except Exception:
                logger.warning("ACP stdout reader failed during teardown", exc_info=True)
            self._reader_task = None
        if self._stderr_task:
            self._stderr_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._stderr_task
            self._stderr_task = None
        if self._os_environment is not None:
            with contextlib.suppress(Exception):
                self._os_environment.close()
            self._os_environment = None
        proc = self._proc
        if proc is not None:
            with contextlib.suppress(Exception):
                proc.stdin.close()  # type: ignore[union-attr]
            reap_task = self._windows_reap_task
            if reap_task is not None and reap_task.done():
                self._windows_reap_task = None
                reap_task = None

            async def _reap_windows_once() -> None:
                nonlocal reap_task
                if reap_task is None:
                    reap_task = asyncio.create_task(asyncio.to_thread(_proc.kill_tree, proc))
                    self._windows_reap_task = reap_task
                await asyncio.shield(reap_task)
                if self._windows_reap_task is reap_task and reap_task.done():
                    self._windows_reap_task = None

            try:
                if IS_WINDOWS and reap_task is not None:
                    with contextlib.suppress(Exception):
                        await _reap_windows_once()
                    if reap_task.done():
                        reap_task = None
                if proc.returncode is None:
                    try:
                        # Tree-aware: the handle is the sandbox launcher, not the
                        # agent it forked. A bare terminate() orphans the agent.
                        _proc.terminate_tree(proc)
                        await asyncio.wait_for(
                            proc.wait(), timeout=_ACP_TERMINATION_TIMEOUT_SECONDS
                        )
                        if IS_WINDOWS:
                            await _reap_windows_once()
                    except asyncio.CancelledError:
                        with contextlib.suppress(BaseException):
                            if IS_WINDOWS:
                                await _reap_windows_once()
                            else:
                                _proc.kill_tree(proc)
                        raise
                    except Exception:  # noqa: BLE001
                        with contextlib.suppress(Exception):
                            if IS_WINDOWS:
                                await _reap_windows_once()
                            else:
                                _proc.kill_tree(proc)
                elif IS_WINDOWS and _proc.has_unresolved_identities(proc):
                    with contextlib.suppress(Exception):
                        await _reap_windows_once()
            finally:
                reap_in_flight = reap_task is not None and not reap_task.done()
                if not (IS_WINDOWS and (reap_in_flight or _proc.has_unresolved_identities(proc))):
                    self._proc = None
                    if self._windows_reap_task is not None and self._windows_reap_task.done():
                        self._windows_reap_task = None
        self._cleanup_agy_runtime_temp_dir()
