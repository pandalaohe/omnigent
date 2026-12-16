"""CodexExecutor: run agents through the Codex App Server.

This executor keeps one long-lived ``codex app-server`` subprocess per
Omnigent session, persists the Codex thread across turns, and exposes
Omnigent tools to Codex as App Server ``dynamicTools``.
"""

from __future__ import annotations

import asyncio
import base64
import copy
import hashlib
import json
import logging
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Collection,
    Iterable,
    Mapping,
    MutableMapping,
    Sequence,
)
from contextlib import nullcontext, suppress
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol, TypeAlias, cast
from uuid import uuid4

import psutil
from packaging.version import InvalidVersion, Version

from omnigent._platform import IS_LINUX, resolve_cli_binary
from omnigent._windows_launcher import merge_shim_env, windows_launch_spec
from omnigent.databricks_ai_gateway import (
    CLIENT_SURFACES_HEADER,
    CODEX_AGENT,
    CODING_AGENT_HEADER,
    REQUEST_TAGS_HEADER,
    is_databricks_ai_gateway_url,
    with_gateway_attribution,
)
from omnigent.debug_logging import PRIMARY_SESSION_ID_ENV_VAR
from omnigent.errors import HarnessTransportClosedError
from omnigent.harnesses.codex_egress import (
    CERTIFICATE_FAILURE_CODE,
    CERTIFICATE_FAILURE_TITLE,
    CERTIFICATE_REMEDIATION,
    CertificateFailure,
    certificate_failure_message,
    connection_retry_detail,
    detect_certificate_failure,
    is_connection_failure_text,
    is_connection_retry,
)
from omnigent.harnesses.codex_native.bridge import codex_auto_compact_token_limit
from omnigent.harnesses.codex_native.context_inventory import CodexContextInventory
from omnigent.harnesses.codex_native.keep_warm import (
    KeepWarmPingResult,
    drive_keep_warm_ping,
    keep_warm_receipt,
    keep_warm_result_receipt,
)
from omnigent.harnesses.codex_native.launch_args import (
    CodexWorkspaceProfile,
    absolute_codex_path,
    codex_workspace_profile,
)
from omnigent.harnesses.codex_native.side_chat import (
    is_keep_warm_fork as _is_keep_warm_fork,
)
from omnigent.inner.agent_env import (
    clean_agent_env,
    declared_passthrough,
    managed_telemetry_attributes,
)
from omnigent.inner.codex_binary import CODEX_RUNTIME_BIN_ENV, snapshot_codex_binary
from omnigent.llms._usage_observer import notify_from_dict as _notify_usage_from_dict
from omnigent.models import model_catalog
from omnigent.models.codex_model_vocabulary import (
    EXTENDED_CATALOG_MODELS,
    EXTENDED_MODEL_DEFAULT_EFFORT,
    EXTENDED_MODEL_EFFORTS,
    EXTENDED_MODEL_INPUT_MODALITIES,
)
from omnigent.models.model_fallbacks import CODEX_CATALOG_CLONE_SOURCE_SLUG
from omnigent.models.model_override import is_databricks_model_id
from omnigent.native import _native_forwarder_health as native_forwarder_health
from omnigent.onboarding.ambient import codex_config_uses_databricks_gateway
from omnigent.runtime.filesystem_registry import detect_git_root, linked_worktree_git_dir
from omnigent.runtime.mcp_tool_result import decode_mcp_image_result
from omnigent.sdk_peer_delivery import PeerOutcome, ReportPeerOutcome, SDKPeerInput, SDKPeerOutcome
from omnigent.sdk_permission_modes import CODEX_SDK_TURN_POLICIES, codex_approval_mode_tightens
from omnigent.session_default_modes import codex_service_tier, valid_speed_tier
from omnigent.spec.repo_scope import repo_scope_dirs
from omnigent.spec.types import RetryPolicy
from omnigent.startup_protocol import (
    ContextEvidenceV2,
    executor_context_scope_v2,
    harness_context_authority_v2,
    unknown_context_evidence_v2,
)
from omnigent.telemetry.surface import harness_client_surface
from omnigent.util.codex_home_lock import (
    _UNSET,
    _UnsetType,
    config_writer,
    copy_config,
    had_config,
    replace_config,
    write_config,
)
from omnigent.util.codex_inventory import read_loaded_codex_thread_ids
from omnigent.util.reasoning_effort import (
    CODEX_EFFORTS,
    CODEX_NATIVE_EFFORTS,
    EFFORT_ALIASES,
    validate_effort,
)

from . import _proc
from ._subprocess_lifecycle import (
    close_subprocess_transport,
    subprocess_exited,
    terminate_subprocess,
)
from .async_utils import run_sync_on_thread
from .codex_config_sync import (
    apply_codex_omnigent_zone,
    copy_codex_context_limits,
    drop_usage_metrics_exporter,
    normalize_codex_catalog_paths,
    read_codex_current_route_bytes,
    sync_codex_config,
)
from .codex_goal_command import goal_objective_from_content as _goal_objective_from_content
from .codex_goal_command import goal_objective_length_error as _goal_objective_length_error
from .codex_staging import (
    CODEX_HOME_PREFIX,
    CODEX_SKILLS_PREFIX,
    SkillStagingDirectory,
    codex_home_staging_root,
    link_codex_skills_dir,
    prepare_codex_skills_dir,
    remove_codex_home,
    write_codex_home_owner,
)
from .codex_worker import (
    BROKERED_CODEX_ALLOWED_ENV,
    BROKERED_CODEX_AUTH_COMMAND,
    BROKERED_CODEX_ENV,
    CodexWorkerLaunch,
    prepare_codex_catalog_probe,
    prepare_codex_worker,
)
from .databricks_executor import (
    _databricks_gateway_host,
)
from .datamodel import OSEnvSandboxSpec, OSEnvSpec
from .executor import (
    Executor,
    ExecutorCallbackScope,
    ExecutorConfig,
    ExecutorError,
    ExecutorEvent,
    ExecutorResidentInventory,
    ExecutorResidentOwner,
    ExecutorThreadInventorySnapshot,
    Message,
    ReasoningChunk,
    TextChunk,
    ToolArgs,
    ToolCallComplete,
    ToolCallRequest,
    ToolCallStatus,
    ToolSpec,
    TurnComplete,
    classify_tool_result,
    describe_exception,
    executor_callback_scope,
    executor_turn_context,
    pending_interruption_marker,
)
from .hook_scripts.subagent_router import HOOK_TIMEOUT_HEADROOM_S as _ROUTER_HOOK_HEADROOM_S
from .hook_scripts.subagent_router import REQUEST_TIMEOUT_S as _ROUTER_REQUEST_TIMEOUT_S
from .model_auth import ProviderAuthRequired
from .model_signer import (
    ModelSignerSession,
    SignerLaunchConfig,
    SignerReadiness,
    SignerStartError,
    SubprocessModelSigner,
)
from .sandbox import (
    HarnessSandboxPreparationError,
    HarnessSandboxValidationError,
    harness_sandbox_preparation,
)

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from omnigent.server.schemas import ElicitationRequestParams, ElicitationResult

# Default auth-token refresh cadence (ms) for the vendor-neutral gateway
# transport when ``HARNESS_CODEX_GATEWAY_AUTH_REFRESH_INTERVAL_MS`` is unset.
# Not Databricks-specific: the same fallback applies to any gateway producer
# (Databricks Unity Gateway or a generic key/gateway provider).
_GATEWAY_AUTH_REFRESH_MS = 900_000
_GATEWAY_AUTH_TIMEOUT_MS = 15_000

# ---------------------------------------------------------------------------
# Type aliases for JSON-shaped Codex App Server boundaries
# ---------------------------------------------------------------------------

# Each line of the Codex App Server JSONL protocol: envelope with optional
# ``id`` / ``method`` / ``params`` / ``result`` / ``error`` keys. The inner
# field shapes vary per method and are the Codex CLI's contract, not ours.
CodexMessage: TypeAlias = dict[str, Any]  # type: ignore[explicit-any]

# ``params`` payload inside a Codex message — free-form JSON keyed by string.
CodexParams: TypeAlias = dict[str, Any]  # type: ignore[explicit-any]

# Normalised tool result dict. Most handlers return ``{"result": ...}`` or
# ``{"error": ...}``; the inner value can be any JSON-shaped payload.
CodexToolResult: TypeAlias = dict[str, Any]  # type: ignore[explicit-any]

# Content passed to ``enqueue_message`` — arbitrary user-supplied payload.
CodexEnqueuedContent: TypeAlias = Any  # type: ignore[explicit-any]

# Tool-server callback provided by ``Session._wire_sdk_executor``. Takes a
# tool name + args dict and returns either a result dict directly or a
# coroutine yielding one.
CodexToolExecutor: TypeAlias = Callable[
    [str, ToolArgs],
    Awaitable[CodexToolResult] | CodexToolResult,
]
CodexElicitationHandler: TypeAlias = Callable[
    ["ElicitationRequestParams"], Awaitable["ElicitationResult | None"]
]

# Retired keep-warm fork ids whose late messages are still dropped; bounded
# because a session pings at most once per provider cache window.
_KEEP_WARM_RETIRED_LIMIT = 32

# Warn when model/tool progress stops, even if unrelated notifications arrive.
# Keep waiting: a tool or model call can legitimately exceed any fixed deadline.
_TURN_EVENT_WARN_SECONDS = 600.0
# The idle wait polls on this shorter interval so a fatal gateway error the
# stderr loop sets mid-wait is acted on promptly, rather than only when the
# 600s warn window elapses. Chosen to divide the warn window evenly so the
# warning cadence is unchanged.
_TURN_EVENT_POLL_SECONDS = 5.0
_TURN_COMPLETED_DRAIN_SECONDS = 1.0
# Leaves room under the harness adapter's 2s interrupt settle budget for the turn to end.
_TURN_INTERRUPT_TIMEOUT_S = 1.5
# Wall-clock budget for the ``codex --version`` probe. A broken codex
# build that blocks (e.g. on stdin) must not stall session startup — on
# timeout the probe kills the process and reports the version as unknown.
_CODEX_VERSION_PROBE_TIMEOUT_SECONDS = 5.0
_WORKER_SHUTDOWN_TIMEOUT_SECONDS = 2.0
_SIGNER_CLOSE_TIMEOUT_SECONDS = 10.0
_WORKER_PREPARE_CLEANUP_TIMEOUT_SECONDS = 12.0
_WORKER_SPAWN_CLEANUP_TIMEOUT_SECONDS = 5.0
_WORKER_LAUNCH_CLEANUP_TIMEOUT_SECONDS = 7.0
# Worker descendant census cadence: base 0.1 s while active or during the initial
# startup window, slowing to 1.0 s while idle so idle runners stay near 0% CPU.
_WORKER_CENSUS_ACTIVE_INTERVAL_SECONDS = 0.1
_WORKER_CENSUS_IDLE_INTERVAL_SECONDS = 1.0
_WORKER_CENSUS_STARTUP_WINDOW_SECONDS = 2.0
_UNSET_HELPER_TURN: object = object()
_STDERR_CHUNK_LIMIT = 65536
_STREAM_READ_CHUNK_SIZE = 65536
# Match the native websocket budget without limiting unobserved SDK streams.
_SDK_INVENTORY_FRAME_LIMIT_BYTES = 128 << 20
# Files symlinked from the real CODEX_HOME into the per-session temp home.
# Symlinks (not copies) so credential refreshes in the real home propagate
# to running sessions without any action from Omnigent. ``.credentials.json``
# is codex's OAuth store for remote (``url =``) MCP servers; without it a
# private home starts those servers unauthenticated while stdio ones work.
# ``memories_1.sqlite`` is Codex's memories database; without it a private
# home starts with no memories and past-conversation context is lost. The ``_1``
# suffix is Codex's schema version — update if Codex migrates to a newer schema.
_CODEX_HOME_SYMLINK_FILES = ("auth.json", ".credentials.json", "memories_1.sqlite")
# Bridged as hard links instead: Codex rewrites its OAuth store in place through
# an ``O_NOFOLLOW`` open, which fails on a symlink (ELOOP). A hard link shares the
# inode, so refreshes still reach the real home.
_CODEX_HOME_HARDLINK_FILES = frozenset({".credentials.json"})
# Unlike a symlink, a hard link records no path back to its source home, so the
# private home records it here for nested launches to resolve.
_CODEX_HOME_SOURCE_RECORD = ".omnigent-codex-source"
_CODEX_HOME_ROUTE_RECORD = ".omnigent-codex-route"
_CODEX_HOME_GLOBAL_INSTRUCTION_FILES = ("AGENTS.md", "AGENTS.override.md", "hooks.json")
# Name of the hooks file inside a CODEX_HOME. Symlinked from the user's home
# by default; generated as a merged regular file when subagent routing is on.
_CODEX_HOOKS_FILENAME = "hooks.json"

# Files copied (not symlinked) from the real CODEX_HOME into the per-session
# temp home. config.toml is intentionally copied so that an in-TUI ``/model``
# command writes only to the session's own private copy and never touches the
# shared ``~/.codex/config.toml``. This keeps model selection and cost-policy
# enforcement isolated between concurrent sessions.
_CODEX_HOME_COPY_FILES = ("config.toml",)
# Directories symlinked (not copied) from the real CODEX_HOME into the
# per-session temp home. ``plugins/cache`` is codex's content-addressed
# (versioned) plugin store — read-only reference data that codex would
# otherwise re-materialize tens of MB into every private home. Sharing the
# one real cache dedupes it across sessions; codex's own writes land in the
# shared cache exactly as they would without the private home.
_CODEX_HOME_SYMLINK_DIRS = (
    Path("plugins") / "cache",
    # Cross-process lock guarding ``.credentials.json``; shared so a token
    # refresh in one session cannot race another into a stale refresh token.
    Path("mcp-oauth-locks"),
    # Memories directory and user-defined rules: symlinked so sessions see the
    # same memories and rules as the real home without replicating them.
    Path("memories"),
    Path("rules"),
    # User-defined subagent roles.
    Path("agents"),
)
# Dirs copied instead when the symlink fails (Windows without symlink
# privilege); refreshed on every populate.
_CODEX_HOME_COPY_FALLBACK_DIRS = frozenset({Path("agents")})
# Subagent role defaults owned by the host's subagent settings.
_CODEX_ROLE_DEFAULT_KEYS = ("default_subagent_model", "default_subagent_reasoning_effort")
_CODEX_MINIMAL_CONFIG_ENV = "HARNESS_CODEX_MINIMAL_CONFIG"
_CODEX_PROVIDER_CONFIG_PREFIX = "model_providers."
_BROKERED_CODEX_PROVIDER_NAME = "omnigent_brokered"
_GATEWAY_CODEX_PROVIDER_NAME = "omnigent_databricks"

# Env var naming the native app-server PID for tool processes (read by liveness tooling).
CODEX_AGENT_PID_ENV = "OMNIGENT_CODEX_APP_SERVER_PID"
# Dotted Codex config key placing the app-server pid in a thread's shell env.
CODEX_AGENT_PID_CONFIG_KEY = f"shell_environment_policy.set.{CODEX_AGENT_PID_ENV}"
CODEX_PRIMARY_SESSION_ID_CONFIG_KEY = f"shell_environment_policy.set.{PRIMARY_SESSION_ID_ENV_VAR}"


def strip_codex_agent_pid_env(env: MutableMapping[str, str]) -> None:
    """Drop any inherited agent-pid variable (any case) from ``env``."""
    for key in tuple(env):
        if key.upper() == CODEX_AGENT_PID_ENV:
            del env[key]


# Environment variables explicitly excluded from the codex subprocess even
# when their prefix is in the allowlist. ``OPENAI_API_KEY`` is stripped so
# the codex CLI uses its subscription auth (``auth.json``) rather than a
# developer API key that would charge separately.
_CODEX_ENV_DENY_EXACT: frozenset[str] = frozenset({"OPENAI_API_KEY"})

# The codex CLI logs a rejected gateway request to stderr as
# ``unexpected status <code> <reason>: {...}, url: <url>`` and precedes it with
# ``Reconnecting... N/5`` retry lines. These parse that shape so the head can
# attribute the real gateway error to a turn that otherwise emits no events.
_CODEX_STDERR_STATUS_RE = re.compile(
    r"unexpected status (?P<code>\d{3})(?:\s+(?P<reason>[A-Za-z][A-Za-z ]*?))?\s*[:,]"
)
_CODEX_STDERR_URL_RE = re.compile(r"url:\s*(?P<url>\S+)")
_CODEX_STDERR_RETRY_EXHAUSTED_RE = re.compile(
    r"Reconnecting\.{0,3}\s*(?P<n>\d+)\s*/\s*(?P<total>\d+)"
)
# HTTP statuses that are not transient — a retry can never fix them, so the
# head fails the turn fast instead of riding the full idle watchdog.
_CODEX_STDERR_FATAL_STATUSES: frozenset[int] = frozenset({401, 403})


class _CodexGatewayError:
    """A parsed gateway rejection read off the codex CLI's stderr.

    ``code`` is the HTTP status; ``fatal`` marks an auth-class status that a
    retry cannot fix (the turn should fail fast rather than stall).
    """

    __slots__ = ("code", "fatal", "reason", "url")

    def __init__(self, code: int, reason: str | None, url: str | None) -> None:
        self.code = code
        self.reason = reason
        self.url = url
        self.fatal = code in _CODEX_STDERR_FATAL_STATUSES

    def detail(self, *, model: str | None = None) -> str:
        """A concise, actionable one-line cause for the turn-failure message."""
        reason = f" {self.reason}" if self.reason else ""
        target = f" for {model}" if model else ""
        where = f" at {self.url}" if self.url else ""
        hint = " (auth likely expired/misconfigured)" if self.fatal else ""
        return f"gateway returned {self.code}{reason}{target}{where}{hint}"


def _parse_codex_gateway_error(line: str) -> _CodexGatewayError | None:
    """Return a parsed gateway rejection from a codex stderr *line*, else None.

    Only lines carrying an ``unexpected status <code>`` shape are classified;
    ordinary stderr (including the ``Reconnecting`` retry lines) returns None.
    """
    match = _CODEX_STDERR_STATUS_RE.search(line)
    if match is None:
        return None
    code = int(match.group("code"))
    raw_reason = match.group("reason")
    reason = raw_reason.strip() if raw_reason else None
    url_match = _CODEX_STDERR_URL_RE.search(line)
    url = url_match.group("url").rstrip(",") if url_match else None
    return _CodexGatewayError(code, reason, url)


def _codex_turn_status(turn: object) -> str | None:
    """Return a Codex turn object's status, e.g. ``"completed"`` or ``"interrupted"``."""
    if not isinstance(turn, dict):
        return None
    status = turn.get("status")
    if isinstance(status, dict):
        status = status.get("type") or status.get("status")
    return status if isinstance(status, str) else None


def _extract_codex_last_turn_usage(params: object, model: str | None) -> dict[str, object] | None:
    """Map a ``thread/tokenUsage/updated`` payload's ``last`` breakdown
    onto the wire shape that :class:`TurnComplete` consumes.

    Codex's ``inputTokens`` is INCLUSIVE of cached tokens (codex-rs:
    ``non_cached_input = input_tokens - cached_input_tokens``), and
    :func:`compute_llm_cost` expects ``input_tokens`` to be the *non-cached*
    portion with cache reads priced separately. So split ``cachedInputTokens``
    out into ``cache_read_input_tokens`` and keep only the remainder in
    ``input_tokens`` — otherwise cached tokens are billed at the full input
    rate. Mirrors the codex-native forwarder split.

    :param model: The resolved model this turn ran with, e.g.
        ``"gpt-5.4-mini"`` — the ``run_turn`` argument, which carries the
        harness/provider's resolved default even when the agent spec pins
        none. Stamped into the returned usage as ``"model"`` so the
        server's per-model cost/token attribution (``session_usage.by_model``)
        can key on it instead of silently falling back to an unresolvable
        spec model and dropping the turn from the per-model breakdown
        (mirrors ``claude_sdk_executor``'s ``observed_model`` and every
        other relay executor, all of which already report ``usage.model``).
    """
    if not isinstance(params, dict):
        return None
    token_usage = params.get("tokenUsage")
    if not isinstance(token_usage, dict):
        return None
    last = token_usage.get("last")
    if not isinstance(last, dict):
        return None
    input_total = int(last.get("inputTokens") or 0)
    # Clamp so a malformed cached > total never makes input_tokens negative.
    cached = min(int(last.get("cachedInputTokens") or 0), input_total)
    usage: dict[str, object] = {
        "input_tokens": input_total - cached,  # non-cached portion
        "output_tokens": int(last.get("outputTokens") or 0),
        "total_tokens": int(last.get("totalTokens") or 0),
    }
    if cached:
        usage["cache_read_input_tokens"] = cached
    if model:
        usage["model"] = model
    return usage


def _extract_codex_thread_total_usage(params: object) -> dict[str, int] | None:
    """Extract the raw cumulative counters from a ``thread/tokenUsage/updated``
    payload's ``total`` breakdown.

    Codex's ``tokenUsage.total`` is cumulative across the whole thread (the
    CLI subtracts prior totals to recover per-turn deltas), unlike ``last``,
    which covers only the latest model request. Returns the raw counters so
    the session can diff them against the previous turn boundary.

    :param params: Codex ``thread/tokenUsage/updated`` params.
    :returns: The raw cumulative counters, or ``None`` when the payload has
        no usable ``total`` breakdown (caller falls back to ``last``).
    """
    if not isinstance(params, dict):
        return None
    token_usage = params.get("tokenUsage")
    if not isinstance(token_usage, dict):
        return None
    total = token_usage.get("total")
    if not isinstance(total, dict):
        return None
    if not any(
        isinstance(total.get(key), int) for key in ("inputTokens", "outputTokens", "totalTokens")
    ):
        return None
    return {
        "inputTokens": int(total.get("inputTokens") or 0),
        "cachedInputTokens": int(total.get("cachedInputTokens") or 0),
        "outputTokens": int(total.get("outputTokens") or 0),
        "totalTokens": int(total.get("totalTokens") or 0),
    }


def _codex_turn_usage_from_totals(
    latest: dict[str, int],
    baseline: dict[str, int] | None,
    model: str | None,
) -> dict[str, object]:
    """Map the growth of the thread's cumulative counters since the last turn
    boundary onto the wire shape that :class:`TurnComplete` consumes.

    A turn that spans several model requests (model -> tool -> model -> final)
    emits one ``thread/tokenUsage/updated`` per request, and ``last`` covers
    only the newest request — so the turn's usage is the delta of the
    cumulative ``total`` counters instead. Deltas clamp at zero so a counter
    reset can never report negative usage. Cached tokens split out of
    ``input_tokens`` exactly as in :func:`_extract_codex_last_turn_usage`.

    :param latest: Raw cumulative counters from the newest usage update.
    :param baseline: Raw cumulative counters consumed at the previous turn
        boundary, or ``None`` for the thread's first turn.
    :param model: The resolved model, stamped as ``"model"`` (see
        :func:`_extract_codex_last_turn_usage`).
    """

    def _delta(key: str) -> int:
        prior = baseline.get(key, 0) if baseline else 0
        return max(latest.get(key, 0) - prior, 0)

    input_total = _delta("inputTokens")
    cached = min(_delta("cachedInputTokens"), input_total)
    usage: dict[str, object] = {
        "input_tokens": input_total - cached,
        "output_tokens": _delta("outputTokens"),
        "total_tokens": _delta("totalTokens"),
    }
    if cached:
        usage["cache_read_input_tokens"] = cached
    if model:
        usage["model"] = model
    return usage


def _extract_codex_context_tokens(params: object) -> int | None:
    """Window-fill snapshot from a ``thread/tokenUsage/updated`` payload's
    ``last`` breakdown: the size of the latest model request, the proxy for
    how full the context window is going into the next one.

    Reported as ``context_tokens`` — a per-update snapshot the occupancy
    meter reads (server-side it pairs with the model's catalog window to
    size the ring). It is never summed across a turn and is distinct from
    the billing ``total_tokens``, which on the cumulative-delta path is a
    turn total, not window fill. ``last.totalTokens`` already covers input
    (inclusive of cached, which still occupies the window) plus output;
    recompute from components when the provider omits it. Mirrors
    ``pi_executor``'s last-call context split.

    :param params: Codex ``thread/tokenUsage/updated`` params.
    :returns: The window-fill token count, or ``None`` when the payload has
        no usable ``last`` breakdown.
    """
    if not isinstance(params, dict):
        return None
    token_usage = params.get("tokenUsage")
    if not isinstance(token_usage, dict):
        return None
    last = token_usage.get("last")
    if not isinstance(last, dict):
        return None
    total = int(last.get("totalTokens") or 0)
    if total > 0:
        return total
    recomputed = int(last.get("inputTokens") or 0) + int(last.get("outputTokens") or 0)
    return recomputed or None


def _format_codex_error_params(params: object) -> str:
    """
    Format a Codex App Server JSON-RPC error frame's ``params`` dict
    into a single-line diagnostic string.

    JSON-RPC error frames carry ``code``, ``message``, and ``data``
    fields. The codex CLI's app-server populates them inconsistently
    — some failure modes leave ``message`` empty and only set
    ``code`` + ``data``, which used to surface to the user as the
    bare fallback string ``"Codex App Server error"`` with no clue
    why. This helper emits whatever populated fields are present so
    config mismatches (Claude model on a codex harness, bad
    profile, provider HTTP errors, etc.) leave a useful trail.

    :param params: The ``params`` value from the JSON-RPC error
        frame. Expected to be a dict, but defensive against
        non-dict shapes (codex's protocol allows ``None`` or
        scalars in some edge paths).
    :returns: A single-line human-readable summary, e.g.
        ``"Bad model 'foo'; code=invalid_argument; data='details'"``.
        Falls back to ``"Codex App Server error (no params)"`` only
        when ``params`` is empty / not a dict — never returns a
        message that makes the user re-grep the codebase to find
        out what failed.
    """
    if not isinstance(params, dict) or not params:
        return "Codex App Server error (no params)"
    parts: list[str] = []
    message = params.get("message")
    if isinstance(message, str) and message.strip():
        parts.append(message.strip())
    # The app server's ``error`` events nest the actual upstream
    # failure under ``params["error"]`` (a dict with its own
    # ``message`` / ``codexErrorInfo`` / ``additionalDetails``
    # fields). The inner message is sometimes a stringified JSON
    # blob from the provider — try to parse it so the human-readable
    # ``message`` field surfaces; otherwise fall back to the raw
    # string. This is the path that turns a bare "Codex App Server
    # error" into something like "Responses API passthrough is not
    # supported for model X".
    inner = params.get("error")
    if isinstance(inner, dict):
        inner_message = inner.get("message")
        if isinstance(inner_message, str) and inner_message.strip():
            parts.append(_unwrap_provider_error_json(inner_message.strip()))
        inner_info = inner.get("codexErrorInfo")
        if isinstance(inner_info, str) and inner_info.strip() and inner_info != "other":
            parts.append(f"codexErrorInfo={inner_info}")
        inner_details = inner.get("additionalDetails")
        if inner_details:
            parts.append(f"details={inner_details!r}")
    code = params.get("code")
    if code is not None:
        parts.append(f"code={code}")
    data = params.get("data")
    if data is not None and data != "":
        parts.append(f"data={data!r}")
    if not parts:
        # No standard JSON-RPC fields populated; dump the raw params
        # so the user can still see what codex sent.
        return f"Codex App Server error: raw_params={params!r}"
    return "; ".join(parts)


def _unwrap_provider_error_json(text: str) -> str:
    """
    Try to JSON-parse *text* and return its ``message`` field.

    Codex relays provider HTTP errors as a stringified JSON blob
    (e.g. ``'{"error_code":"BAD_REQUEST","message":"..."}'`` from
    Databricks gateway). Returning the raw string is technically
    accurate but visually noisy; extracting the human-readable
    ``message`` field gives the user the actionable line directly.

    :param text: The candidate string. Expected to be either a JSON
        object with a ``message`` field, or a plain error string
        (e.g. ``"connection refused"``).
    :returns: The extracted ``message`` field if *text* parses as
        JSON and contains one; otherwise *text* unchanged.
    """
    import json

    try:
        parsed = json.loads(text)
    except (json.JSONDecodeError, ValueError):
        return text
    if isinstance(parsed, dict):
        # Provider-style: ``{"error_code": ..., "message": "..."}``.
        provider_message = parsed.get("message")
        if isinstance(provider_message, str) and provider_message.strip():
            error_code = parsed.get("error_code") or parsed.get("code")
            if error_code:
                return f"{provider_message.strip()} (error_code={error_code})"
            return provider_message.strip()
    return text


class _Process(Protocol):
    """Subset of ``asyncio.subprocess.Process`` we touch in process-tree helpers.

    Declaring a Protocol lets these helpers accept both real processes and
    test-supplied fakes without falling back on ``getattr(..., "<literal>")``
    to dodge mypy's attr-defined check. Properties (not bare attributes) to
    match ``asyncio.subprocess.Process`` where these are read-only.
    """

    @property
    def pid(self) -> int: ...

    @property
    def returncode(self) -> int | None: ...

    def terminate(self) -> None: ...
    def kill(self) -> None: ...


def _terminate_process_tree(process: _Process | None) -> None:
    _proc.terminate_tree(process)


def _kill_process_tree(process: _Process | None) -> None:
    _proc.kill_tree(process)


# Env override for an explicit codex binary, mirroring goose's
# OMNIGENT_GOOSE_PATH. Set this when codex lives on a PATH the host
# daemon doesn't inherit (e.g. an nvm-managed global bin dir).
_CODEX_PATH_ENV = "OMNIGENT_CODEX_PATH"


def _find_codex_cli() -> str | None:
    """Resolve the ``codex`` CLI binary (override → ``PATH`` → global dirs)."""
    return resolve_cli_binary("codex", env_var=_CODEX_PATH_ENV)


async def _codex_cli_version_text(
    codex_path: str, *leading_args: str, env: Mapping[str, str] | None = None
) -> str | None:
    """Return the exact version token reported by ``codex --version``."""
    codex_argv, shim_env = windows_launch_spec(codex_path)
    launch_env = merge_shim_env(env, shim_env)
    try:
        proc = await _create_subprocess_exec(
            *codex_argv,
            *leading_args,
            "--version",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env=launch_env,
            **_proc.no_window_kwargs(),
        )
    except OSError:
        return None
    try:
        stdout, _ = await asyncio.wait_for(
            proc.communicate(), timeout=_CODEX_VERSION_PROBE_TIMEOUT_SECONDS
        )
    except (TimeoutError, asyncio.CancelledError) as error:
        try:
            with suppress(ProcessLookupError):
                proc.kill()
            with suppress(Exception):
                await asyncio.wait_for(proc.wait(), timeout=1)
        finally:
            close_subprocess_transport(proc)
        if isinstance(error, asyncio.CancelledError):
            raise
        return None
    match = re.fullmatch(
        r"\s*codex-cli\s+(\d+\.\d+\.\d+(?:[-.][A-Za-z0-9.-]+)?)\s*",
        stdout.decode("utf-8", errors="replace"),
    )
    return match.group(1) if match is not None else None


async def _codex_cli_version(
    codex_path: str, *leading_args: str, env: Mapping[str, str] | None = None
) -> tuple[int, int, int] | None:
    """
    Return the codex CLI version as a ``(major, minor, patch)`` tuple.

    Runs ``codex --version`` and parses the numeric core of its
    ``codex-cli X.Y.Z`` output. A pre-release suffix (e.g.
    ``0.132.0-alpha.1``) is ignored — only ``X.Y.Z`` is parsed — so an
    alpha of a supported release still compares as that release.

    :param codex_path: Path to the codex CLI, e.g.
        ``"/usr/local/bin/codex"``.
    :param leading_args: Args placed before ``--version``, such as a
        configured wrapper's prefix, e.g. ``("codex", "--")``.
    :returns: The parsed version, e.g. ``(0, 136, 0)``, or ``None`` if
        the command cannot be run, times out, or its output has no
        ``X.Y.Z`` token (caller treats ``None`` as "version unknown", not
        "too old").
    """
    raw = (
        await _codex_cli_version_text(codex_path, *leading_args)
        if env is None
        else await _codex_cli_version_text(codex_path, *leading_args, env=env)
    )
    if raw is None:
        return None
    match = re.match(r"(\d+)\.(\d+)\.(\d+)", raw)
    if match is None:
        return None
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


_BROKERED_CODEX_MIN_VERSION = Version("0.146.0")


async def _require_brokered_codex_version(
    codex_path: str, *, env: Mapping[str, str] | None = None
) -> None:
    """Fail closed unless Codex is a stable release at or above the brokered-auth floor.

    The signer rebuilds every request strictly, so a newer Codex that sends an
    unexpected request fails its turn rather than reaching the model.
    """
    raw = (
        await _codex_cli_version_text(codex_path)
        if env is None
        else await _codex_cli_version_text(codex_path, env=env)
    )
    try:
        version = Version(raw) if raw is not None else None
    except InvalidVersion:
        version = None
    if (
        version is None
        or version.is_prerelease
        or version.is_postrelease
        or version < _BROKERED_CODEX_MIN_VERSION
    ):
        shown = raw or "unparseable"
        raise RuntimeError(
            "unsupported Codex wire version "
            f"{shown}; brokered authentication requires a stable Codex 0.146.0 or newer"
        )


_CodexBinaryIdentity: TypeAlias = tuple[int, int, int, int]


def _codex_binary_identity(codex_path: str) -> _CodexBinaryIdentity | None:
    """Return metadata that changes on normal executable replacement/update."""
    try:
        current = Path(codex_path).stat()
    except OSError:
        return None
    return (current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns)


_ProcessPath: TypeAlias = str | bytes | os.PathLike[str] | os.PathLike[bytes]


async def _create_subprocess_exec(
    program: _ProcessPath,
    *args: _ProcessPath,
    stdin: int | None = None,
    stdout: int | None = None,
    stderr: int | None = None,
    env: Mapping[str, str] | Mapping[bytes, bytes] | None = None,
    cwd: _ProcessPath | None = None,
    pass_fds: tuple[int, ...] = (),
    start_new_session: bool = False,
    creationflags: int = 0,
) -> asyncio.subprocess.Process:
    """Start a subprocess through the module-local test seam."""
    return await asyncio.create_subprocess_exec(
        program,
        *args,
        stdin=stdin,
        stdout=stdout,
        stderr=stderr,
        env=env,
        cwd=cwd,
        pass_fds=pass_fds,
        start_new_session=start_new_session,
        creationflags=creationflags,
    )


def _clean_codex_env(extra_allow: Iterable[str] = ()) -> dict[str, str]:
    """
    Build a filtered copy of ``os.environ`` for the codex subprocess.

    Thin wrapper over :func:`omnigent.inner.agent_env.clean_agent_env`; the
    families below are codex's own on top of the shared safe base. Keys in
    :data:`_CODEX_ENV_DENY_EXACT` are excluded even when their prefix matches;
    ``OPENAI_API_KEY`` is stripped so the codex CLI falls back to subscription
    auth (``auth.json``) rather than a developer API key that would charge
    separately.

    The filtered dict is also the executor's own view of its launch, not just
    the subprocess env: the app-server session reads Omnigent's per-session
    codex signals back out of it, so those names have to survive the filter
    (see :data:`_CODEX_OMNIGENT_LAUNCH_ENV_VARS`).

    Resource attributes retain deployment metadata and identify these launches
    with ``launch_mode=omni``. Exporter endpoints and credentials remain filtered;
    Codex's own telemetry configuration controls whether and where it exports.

    :returns: Filtered environment dict.
    """
    env = clean_agent_env(
        allow_prefixes=("OPENAI_", "REQUESTS_", "CODEX_HOME"),
        allow_exact=(
            "PYTHONUTF8",
            "OTEL_RESOURCE_ATTRIBUTES",
            "DATABRICKS_BEARER",  # explicit CI/integration bearer used by auth.command
            "DATABRICKS_CODEX_TOKEN",  # env_key in ~/.codex/config.toml's DB provider
            # Service-principal M2M credentials, so a Databricks-gateway
            # ``auth.command`` can mint an OAuth token from the SP on each
            # refresh. Only DATABRICKS_BEARER survived before, forcing a
            # pre-minted (expiring) token or an inlined secret; these let the
            # standard client-credentials mint work on a non-interactive host.
            # DATABRICKS_CONFIG_PROFILE / DATABRICKS_TOKEN are deliberately NOT
            # here (they stay host secrets, gated behind env_passthrough).
            "DATABRICKS_CLIENT_ID",
            "DATABRICKS_CLIENT_SECRET",
            *_CODEX_OMNIGENT_LAUNCH_ENV_VARS,
        ),
        deny_exact=_CODEX_ENV_DENY_EXACT,
        extra_allowed=extra_allow,
    )
    env["OTEL_RESOURCE_ATTRIBUTES"] = managed_telemetry_attributes(
        env.get("OTEL_RESOURCE_ATTRIBUTES", "")
    )
    return env


def forward_host_provider_env_key(
    env: MutableMapping[str, str],
    config_overrides: Iterable[str],
    config: dict[str, object] | None,
) -> None:
    """Forward the credential variable of the host config's default provider.

    Only for a launch that pins no ``model_provider``: Codex then routes through
    the host's own default, whose ``env_key`` variable the env scrub drops.
    """
    from omnigent.onboarding.codex_auth_readiness import effective_provider_env_key

    if config is None or any(
        override.split("=", 1)[0].strip() == "model_provider" for override in config_overrides
    ):
        return
    name = effective_provider_env_key(config)
    value = os.environ.get(name) if name else None
    if name and value:
        env[name] = value


@dataclass(frozen=True)
class CodexSkillSources:
    """
    Existing Codex skill roots, split by who loads them, each in priority order.

    :param linked: The bundle, host Codex, and ``~/.agents`` skills that the
        launch symlinks into ``$CODEX_HOME/skills``. Codex ranks them as user
        skills.
    :param native: The repo-scope ``.agents/skills`` dirs, nearest first, which
        Codex reads from its own cwd and ranks above user skills.
    """

    linked: list[Path]
    native: list[Path]


def codex_skill_sources(
    bundle_dir: Path | None,
    home: Path,
    *,
    codex_home: Path | None = None,
    workspace: Path | None = None,
) -> CodexSkillSources:
    """
    Find every Codex skill root, split into linked and native groups.

    The single source of truth for *where* Codex skills come from, shared
    by :func:`populate_codex_skills_from_bundle` (which symlinks only the
    ``linked`` group into ``$CODEX_HOME/skills/``) and the slash-command
    menu's ``codex_host_skills`` provider, which lists both groups. The
    ``linked`` order is the agent's own ``<bundle>/skills/``, then the
    host-installed Codex skills dir, then ``~/.agents/skills``: an earlier
    source shadows a later skill of the same name. Only existing directories
    are returned.

    :param bundle_dir: Materialized agent-bundle root, or ``None``.
    :param home: The user home directory (``Path.home()``); injected so
        tests and the menu provider can pin it. The host skills dir defaults
        to ``<home>/.codex/skills``.
    :param codex_home: When set, the resolved Codex home whose ``skills/`` is
        the host source instead of ``<home>/.codex/skills``. Codex honors
        ``$CODEX_HOME`` for its config, so the native launch passes the
        resolved home here to keep the seeded skills and the menu in step with
        the CLI's own ``$CODEX_HOME``.
    :param workspace: Codex's working directory. Codex reads ``.agents/skills``
        from it up to the repository root, or from it alone outside a
        repository. ``None`` leaves ``native`` empty.
    :returns: The linked and native skill roots.
    """
    linked: list[Path] = []
    if bundle_dir is not None and (bundle_dir / "skills").is_dir():
        linked.append(bundle_dir / "skills")
    host = (codex_home if codex_home is not None else home / ".codex") / "skills"
    if host.is_dir():
        linked.append(host)
    shared = home / ".agents" / "skills"
    if shared.is_dir():
        linked.append(shared)
    native: list[Path] = []
    if workspace is not None:
        # A home-directory workspace keeps ~/.agents/skills at its user-tier rank.
        user_tier = os.path.realpath(shared)
        native = [
            skills
            for directory in repo_scope_dirs(workspace, outside_repo="self")
            if (skills := directory / ".agents" / "skills").is_dir()
            and os.path.realpath(skills) != user_tier
        ]
    return CodexSkillSources(linked=linked, native=native)


def select_codex_skill_dirs(
    skills_filter: str | list[str],
    sources: list[Path],
) -> dict[str, Path]:
    """
    Resolve skill name → directory for a Codex skill source list.

    The single source of truth for "which skills does this Codex session
    expose", shared by :func:`_populate_codex_skills` (which symlinks the
    result into ``$CODEX_HOME/skills/``) and the slash-command menu's
    Codex skill source — so the menu and the actually-linked set cannot
    diverge.

    :param skills_filter: ``"all"`` selects every skill found in
        *sources*; ``"none"`` selects nothing; a ``list[str]`` selects
        only the named skills present in some source. Names not present
        are silently skipped.
    :param sources: Ordered skill-dir roots (each containing
        ``<name>/SKILL.md`` subdirs). The first source that contains a
        given skill name wins.
    :returns: Ordered mapping of selected skill name → absolute dir.
    """
    if skills_filter == "none":
        return {}
    available: dict[str, Path] = {}
    for source in sources:
        if not source.is_dir():
            continue
        try:
            children = sorted(source.iterdir())
        except OSError as exc:
            # An unreadable source (permission denied, races) must not abort
            # skill discovery / session startup — skip it and continue.
            logger.warning("could not list codex skill source %s (%s); skipping", source, exc)
            continue
        for child in children:
            if not child.is_dir():
                continue
            if not (child / "SKILL.md").is_file():
                continue
            available.setdefault(child.name, child)

    if skills_filter == "all":
        names = list(available.keys())
    elif isinstance(skills_filter, list):
        names = [n for n in skills_filter if n in available]
    else:
        return {}
    return {n: available[n] for n in names}


def _is_linked_skill_dir(skill_dir: Path) -> bool:
    """
    Return whether a selected skill directory or its skills root is a link.

    :param skill_dir: A ``<skills_root>/<name>`` directory from
        :func:`select_codex_skill_dirs`.
    :returns: ``True`` when either entry is a symlink or a Windows junction.
    """
    return any(path.is_symlink() or path.is_junction() for path in (skill_dir, skill_dir.parent))


def _ignore_codex_skill_junctions(directory: str, names: list[str]) -> list[str]:
    """Skip junctions before copytree can traverse them, including in nested directories."""
    junctions = [name for name in names if (Path(directory) / name).is_junction()]
    for name in junctions:
        logger.warning(
            "skipping directory junction %s while copying Codex skills", Path(directory) / name
        )
    return junctions


def _populate_codex_skills(
    target_dir: Path,
    skills_filter: str | list[str],
    sources: list[Path],
    *,
    copy_skills: bool = False,
) -> None:
    """
    Populate *target_dir* with symlinks to (or copies of) skill directories.

    Codex auto-discovers skills under ``$CODEX_HOME/skills/<name>/``.
    Our executor already overrides ``CODEX_HOME`` to a per-conversation
    temp directory (so the user's real ``~/.codex/`` is never touched),
    which means by default Codex sees zero skills. This helper populates
    the temp ``skills/`` subdir based on the agent spec's ``skills:``
    field, sourcing skill directories from ``sources`` (typically the
    user's ``~/.codex/skills/`` plus any ``<bundle>/skills/``). Skill
    selection is delegated to :func:`select_codex_skill_dirs`.

    :param target_dir: ``<temp_codex_home>/skills/`` — the directory
        Codex will scan. Created if it doesn't exist (unless
        ``skills_filter == "none"``, in which case the directory is
        intentionally left absent so Codex sees nothing).
    :param skills_filter: ``"all"`` exposes every skill found in
        *sources*; ``"none"`` exposes none; ``list[str]`` exposes only
        the named skills. Names not present in any source are silently
        skipped — matches the SDK semantics where a missing host skill
        produces no error, just no exposure.
    :param sources: Ordered list of directories to scan. The first
        source that contains a given skill name wins (so callers should
        list bundled skills before host skills if they want bundle
        overrides, or vice versa).
    :param copy_skills: Copy each selected skill directory instead of
        symlinking it. Used for sandbox-exposed staging, where the
        ``skills/`` subtree must be self-contained — a symlink whose
        target is outside the mounted subtree dangles inside the tool
        namespace. A skill whose directory or skills root is itself a
        link is still linked, never copied: copying would materialize
        the link's target, which no sandbox grant covers. Nested directory
        junctions are skipped rather than traversed.
    """
    if skills_filter == "none":
        return

    target_dir.mkdir(parents=True, exist_ok=True)
    selected = select_codex_skill_dirs(skills_filter, sources)

    for name, skill_dir in selected.items():
        link_path = target_dir / name
        if link_path.exists() or link_path.is_symlink():
            continue
        keep_link = _is_linked_skill_dir(skill_dir)
        if not copy_skills or keep_link:
            try:
                # Resolve to absolute so the symlink doesn't break when
                # the source was a relative path (relative symlinks resolve
                # against the link's parent, not the original cwd).
                link_codex_skills_dir(link_path, skill_dir.resolve())
                continue
            except OSError as exc:
                if keep_link:
                    logger.warning(
                        "could not link skill %r into %s (%s); skipping",
                        name,
                        target_dir,
                        exc,
                    )
                    continue
                # Filesystems without symlink support (e.g. some Windows
                # configs) — fall back to a copy. Don't crash the harness
                # boot over a skill-discovery convenience.
                logger.warning(
                    "could not symlink skill %r into %s (%s); copying instead",
                    name,
                    target_dir,
                    exc,
                )
        try:
            # Preserve symlinks and skip junctions so outside targets never
            # become regular files in the session's readable directory.
            shutil.copytree(
                skill_dir, link_path, symlinks=True, ignore=_ignore_codex_skill_junctions
            )
        except OSError as copy_exc:
            # Copying can fail too (unreadable source, race) — skip this
            # one skill rather than abort the whole session boot.
            logger.warning(
                "could not copy skill %r into %s (%s); skipping",
                name,
                target_dir,
                copy_exc,
            )


def populate_codex_skills_from_bundle(
    codex_home: Path,
    bundle_dir: Path | None,
    skills_filter: str | list[str],
    *,
    copy_skills: bool = False,
    source_codex_home: Path | None = None,
    include_host_skills: bool = True,
) -> None:
    """
    Populate a CODEX_HOME's ``skills/`` from a bundle + host skills.

    Shared by the wrapped ``codex`` executor and the ``codex-native``
    launch path so both expose the same skill surface. Links the ``linked``
    roots of :func:`codex_skill_sources` in priority order — the agent's own
    ``<bundle>/skills/`` before the host skills dir (so a bundled skill shadows
    a host skill of the same name) — and delegates to
    :func:`_populate_codex_skills`, which honours ``skills_filter`` (``"all"`` /
    ``"none"`` / list of names). Repo-scope skills are not linked: Codex reads
    them from its cwd, so a link would register each one twice.

    :param codex_home: The CODEX_HOME whose ``skills/`` subdir Codex
        scans, e.g. a per-conversation temp dir or the per-bridge native
        home. ``<codex_home>/skills`` is created unless the filter is
        ``"none"``.
    :param bundle_dir: Materialized agent-bundle root, or ``None`` when
        the launch has no bundle. Its ``skills/`` subdir is used as the
        first (highest-priority) source when present.
    :param skills_filter: The spec's ``skills_filter``: ``"all"`` /
        ``"none"`` / a list of skill names.
    :param copy_skills: Copy skill directories instead of symlinking them
        (see :func:`_populate_codex_skills`). Per-conversation temp homes
        pass ``True`` so the sandbox-exposed ``skills/`` subtree is
        self-contained; the persistent codex-native home keeps symlinks so
        skill content tracks the source.
    :param source_codex_home: When set, the resolved host Codex home to read
        skills from instead of ``~/.codex``. The native launch passes the
        ``$CODEX_HOME``-resolved home so the seeded skills match what the CLI
        loads; the wrapped executor omits it and keeps ``~/.codex``.
    :param include_host_skills: Include host Codex and shared skills. Brokered
        gateway sessions use only bundle skills.
    :returns: None.
    """
    if include_host_skills:
        sources = codex_skill_sources(bundle_dir, Path.home(), codex_home=source_codex_home).linked
    else:
        sources = (
            [bundle_dir / "skills"] if bundle_dir and (bundle_dir / "skills").is_dir() else []
        )
    _populate_codex_skills(codex_home / "skills", skills_filter, sources, copy_skills=copy_skills)


def _is_omnigent_private_codex_home(path: Path) -> bool:
    """
    Return whether *path* is an Omnigent-created private ``CODEX_HOME``.

    Omnigent launches Codex with private homes for session state
    isolation. Those homes are not the user's source of truth for auth;
    nested launches must not treat them as the real login directory.

    :param path: Candidate ``CODEX_HOME`` path, e.g.
        ``"/home/user/.omnigent/codex-native/<hash>/codex-home"``.
    :returns: ``True`` when *path* matches a native bridge home or the
        wrapped executor's temporary ``omnigent-codex-home-*`` naming.
    """
    expanded = path.expanduser()
    parts = expanded.parts
    if (
        expanded.name == "codex-home"
        and len(parts) >= 4
        and parts[-3] == "codex-native"
        and parts[-4] == ".omnigent"
    ):
        return True
    return expanded.name.startswith(CODEX_HOME_PREFIX)


def _private_codex_home_config_source(path: Path) -> Path | None:
    """
    Infer the original config source from a private Codex home.

    A parent Omnigent launch bridges ``auth.json`` and ``config.toml`` into
    its private home as symlinks. If a nested launch inherits that private
    ``CODEX_HOME``, those symlink targets are the only durable record of a
    custom parent source, along with the source recorded beside a
    hard-linked credential store.

    :param path: Private ``CODEX_HOME`` path, e.g.
        ``"/home/user/.omnigent/codex-native/<hash>/codex-home"``.
    :returns: The shared parent directory of bridged config symlink targets,
        or ``None`` if the private home has no usable source symlink.
    """
    source_dirs: set[Path] = set()
    for filename in _CODEX_HOME_SYMLINK_FILES:
        config_file = path / filename
        if not config_file.is_symlink():
            continue
        with suppress(OSError):
            source_dirs.add(config_file.resolve().parent)
    with suppress(OSError):
        recorded = (path / _CODEX_HOME_SOURCE_RECORD).read_text().strip()
        if recorded:
            source_dirs.add(Path(recorded))
    if len(source_dirs) == 1:
        return next(iter(source_dirs))
    return None


def _resolve_codex_home_config_source(source_dir: Path, home_codex_home: Path) -> Path:
    """
    Resolve the single Codex home to read auth/config from.

    User-supplied ``CODEX_HOME`` remains authoritative, except when it
    points at an Omnigent private home from a parent session. In that
    nested case, the private home is session state, not the login source,
    so the user's normal ``~/.codex`` directory is the intended source.

    :param source_dir: Primary candidate from ``CODEX_HOME`` or
        ``home_codex_home``, e.g. ``Path("/custom/codex")``.
    :param home_codex_home: The user's default Codex home, e.g.
        ``Path.home() / ".codex"``.
    :returns: Exactly one source directory to use for both
        ``auth.json`` and ``config.toml``.
    """
    if source_dir != home_codex_home and _is_omnigent_private_codex_home(source_dir):
        private_source = _private_codex_home_config_source(source_dir)
        if private_source is not None:
            return private_source
        return home_codex_home
    return source_dir


def _codex_home_config_source_from_env() -> Path:
    """
    Return the Codex home whose auth/config should be bridged.

    Codex stores subscription login state in ``CODEX_HOME``. Omnigent
    launches Codex with private per-session homes for isolation, then bridges
    only auth/config from the user's source home. Nested Omnigent processes
    can inherit a parent private home, so this resolver maps that specific
    inherited session-state home back to the user's default ``~/.codex``.

    A configured ``harness.codex.config_root`` record wins over this process
    environment. This function has no environment parameter, so it cannot
    tell an operator's own ``CODEX_HOME`` from ambient inheritance: stated
    limit, once a record is set, Omnigent's probes and launches use the
    record and ignore that ``CODEX_HOME``.

    :returns: Host Codex home to read ``auth.json`` and ``config.toml`` from,
        e.g. ``Path.home() / ".codex"`` or an explicit user ``CODEX_HOME``.
    """
    from omnigent.host.agent_settings import resolved_root

    selected = resolved_root("codex")
    if selected:
        # One configured root wins over an inherited ``CODEX_HOME`` so the
        # pre-launch probe reads the same login/config the editor and a newly
        # launched runner use.
        return Path(selected)
    home_codex_home = Path.home() / ".codex"
    return _resolve_codex_home_config_source(
        Path(os.environ.get("CODEX_HOME") or str(home_codex_home)),
        home_codex_home,
    )


def codex_minimal_config_requested() -> bool:
    """Whether the worker should omit ambient user tools and instructions."""
    return os.environ.get(_CODEX_MINIMAL_CONFIG_ENV, "").strip().lower() in {"1", "true", "yes"}


def _mirror_codex_home_dir_copy(source_subdir: Path, link_path: Path) -> None:
    """Copy into a sibling staging dir, then swap it over the old copy.

    A failed copy removes only the staging dir, leaving the previous copy
    in place.

    :param source_subdir: Directory in the real ``CODEX_HOME`` to mirror.
    :param link_path: Existing real directory inside the private home.
    """
    staging = link_path.with_name(link_path.name + ".new")
    shutil.rmtree(staging, ignore_errors=True)
    try:
        shutil.copytree(source_subdir, staging)
    except OSError:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    shutil.rmtree(link_path)
    staging.rename(link_path)


@config_writer("dest_config")
def _sync_codex_role_defaults(source_config: Path, dest_config: Path) -> None:
    """Re-sync the host-configured ``[agents]`` role defaults into an existing copy.

    A persistent private home keeps its copied ``config.toml`` across
    launches, so host edits to the subagent role defaults must be mirrored
    explicitly. Only :data:`_CODEX_ROLE_DEFAULT_KEYS` are touched; every
    other key in the private copy survives. Best effort — an unreadable or
    unparsable file on either side aborts the sync without writing.

    :param source_config: Host ``config.toml`` to read the defaults from.
    :param dest_config: Existing private ``config.toml`` to update in place.
    """
    import tomllib

    import tomlkit
    import tomlkit.exceptions

    try:
        source_data = tomllib.loads(source_config.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        logger.warning("could not read %s (%s); skipping role-default sync", source_config, exc)
        return
    source_agents = source_data.get("agents")
    if not isinstance(source_agents, dict):
        source_agents = {}
    try:
        original = dest_config.read_text(encoding="utf-8")
        document = tomlkit.parse(original)
    except (OSError, UnicodeDecodeError, tomlkit.exceptions.TOMLKitError) as exc:
        logger.warning("could not parse %s (%s); skipping role-default sync", dest_config, exc)
        return
    agents = document.get("agents")
    if agents is not None and not isinstance(agents, MutableMapping):
        # An ``agents = "..."`` scalar/array is not ours to rewrite.
        logger.warning(
            "codex config %s has a non-table 'agents' value; skipping role-default sync",
            dest_config,
        )
        return
    changed = False
    for key in _CODEX_ROLE_DEFAULT_KEYS:
        if key in source_agents:
            if agents is None:
                agents = tomlkit.table()
                document["agents"] = agents
            if agents.get(key) != source_agents[key]:
                agents[key] = source_agents[key]
                changed = True
        elif agents is not None and key in agents:
            del agents[key]
            changed = True
    if changed:
        try:
            write_config(dest_config, tomlkit.dumps(document), expected=original)
        except OSError as exc:
            logger.warning("could not write %s (%s); skipping role-default sync", dest_config, exc)


@config_writer("dest_config")
def _sync_codex_windows_sandbox(source_config: Path, dest_config: Path) -> None:
    """Refresh only the host's explicit Windows sandbox setting in a private copy."""
    import tomllib

    import tomlkit
    import tomlkit.exceptions

    try:
        source_data = tomllib.loads(source_config.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        logger.warning("could not read %s (%s); skipping Windows sandbox sync", source_config, exc)
        return
    source_windows = source_data.get("windows")
    if not isinstance(source_windows, dict) or "sandbox" not in source_windows:
        return

    try:
        original = dest_config.read_text(encoding="utf-8")
        document = tomlkit.parse(original)
    except (OSError, UnicodeDecodeError, tomlkit.exceptions.TOMLKitError) as exc:
        logger.warning("could not parse %s (%s); skipping Windows sandbox sync", dest_config, exc)
        return
    windows = document.get("windows")
    if windows is not None and not isinstance(windows, MutableMapping):
        logger.warning(
            "codex config %s has a non-table 'windows' value; skipping sandbox sync", dest_config
        )
        return
    if windows is None:
        windows = tomlkit.table()
        document["windows"] = windows
    if windows.get("sandbox") == source_windows["sandbox"]:
        return
    windows["sandbox"] = source_windows["sandbox"]
    fd: int | None = None
    tmp_name: str | None = None
    try:
        fd, tmp_name = tempfile.mkstemp(prefix="config.toml.", dir=str(dest_config.parent))
        handle = os.fdopen(fd, "w", encoding="utf-8")
        fd = None
        with handle:
            handle.write(tomlkit.dumps(document))
        os.chmod(tmp_name, stat.S_IMODE(dest_config.stat().st_mode))
        replace_config(tmp_name, dest_config, expected=original)
    except OSError as exc:
        logger.warning("could not write %s (%s); skipping Windows sandbox sync", dest_config, exc)
    finally:
        if fd is not None:
            with suppress(OSError):
                os.close(fd)
        if tmp_name is not None:
            try:
                os.unlink(tmp_name)
            except FileNotFoundError:
                pass
            except OSError as exc:
                logger.warning("could not remove temporary Codex config %s (%s)", tmp_name, exc)


@config_writer("config_path")
def _apply_codex_current_route(
    config_path: Path, *, picker_only: bool = False, source_home: Path | None = None
) -> str | None:
    """Apply the route and return its content digest after successful publication."""
    import tomlkit
    import tomlkit.exceptions

    try:
        route_content = read_codex_current_route_bytes()
        if route_content is None:
            return None
        route = tomlkit.parse(route_content.decode("utf-8"))
    except (OSError, UnicodeError, ValueError, tomlkit.exceptions.TOMLKitError) as exc:
        logger.warning("Codex current route skipped: %s", type(exc).__name__)
        return None
    try:
        original = config_path.read_text(encoding="utf-8")
        document = tomlkit.parse(original)
        picker_keys = {
            "model",
            "model_catalog_json",
            "openai_base_url",
            "profile",
            "profiles",
            "model_provider",
            "model_providers",
        }
        for key, value in route.items():
            if key not in {"route", "remove"} and (not picker_only or key in picker_keys):
                document[key] = value
        for dotted_key in route.get("remove", []):
            parts = dotted_key.split(".")
            if picker_only and parts[0] not in picker_keys:
                continue
            parent = document
            for part in parts[:-1]:
                parent = parent.get(part)
                if not isinstance(parent, MutableMapping):
                    break
            else:
                parent.pop(parts[-1], None)
        if source_home is not None:
            normalize_codex_catalog_paths(document, source_home)
        drop_usage_metrics_exporter(document)
        apply_codex_omnigent_zone(document)
        if _write_codex_config(config_path, tomlkit.dumps(document), expected=original):
            return hashlib.sha256(route_content).hexdigest()
    except (OSError, UnicodeError, ValueError, tomlkit.exceptions.TOMLKitError) as exc:
        logger.warning("Codex current route skipped: %s", type(exc).__name__)
    return None


def _apply_omnigent_zone_to_file(config_path: Path) -> None:
    import tomlkit
    import tomlkit.exceptions

    try:
        original = config_path.read_text(encoding="utf-8")
        document = tomlkit.parse(original)
        if apply_codex_omnigent_zone(document):
            _write_codex_config(config_path, tomlkit.dumps(document), expected=original)
    except (OSError, UnicodeError, ValueError, tomlkit.exceptions.TOMLKitError) as exc:
        logger.warning("Codex zone config skipped: %s", type(exc).__name__)


def _copy_codex_config_with_zone(source_file: Path, dest_path: Path) -> None:
    import tomlkit
    import tomlkit.exceptions

    raw_bytes = source_file.read_bytes()
    payload = raw_bytes
    try:
        document = tomlkit.parse(raw_bytes.decode("utf-8"))
        if apply_codex_omnigent_zone(document):
            payload = tomlkit.dumps(document).encode("utf-8")
    except (UnicodeError, ValueError, tomlkit.exceptions.TOMLKitError) as exc:
        logger.warning("Codex zone config skipped: %s", type(exc).__name__)
    descriptor, temporary = tempfile.mkstemp(prefix=".config.", dir=dest_path.parent)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        shutil.copymode(source_file, temporary)
        replace_config(temporary, dest_path)
    finally:
        Path(temporary).unlink(missing_ok=True)


@config_writer("target_dir", home=True)
def _populate_codex_home_config(
    target_dir: Path,
    source_dir: Path,
    *,
    minimal_config: bool | None = None,
    refresh_minimal_config: bool = False,
    inject_hooks: bool = False,
    extend_model_catalog: bool = False,
    supported_efforts: frozenset[str] = CODEX_EFFORTS,
    include_credentials: bool = True,
    required_brokered_probe: tuple[str, Path, OSEnvSpec] | None = None,
    runtime_bin: str | None = None,
    catalog_config_overrides: Iterable[str] = (),
    catalog_profile: str | None = None,
    catalog_codex_version: tuple[int, int, int] | None = None,
    require_native_tools_disabled: bool = False,
) -> None:
    """
    Bridge user config files from the real ``CODEX_HOME`` into the temp one.

    The executor overrides ``CODEX_HOME`` to a per-conversation temp
    directory so session data (conversation history, etc.) stays isolated
    from the user's ``~/.codex/``. However, the codex CLI also reads
    authentication tokens (``auth.json``), provider configuration
    (``config.toml``) and instructions (``AGENTS.md``, ``AGENTS.override.md``)
    from ``$CODEX_HOME``. This helper bridges those files into the temp directory:

    - ``auth.json`` is **symlinked** so OAuth token refreshes written to
      the real home propagate to running sessions without delay.
    - ``memories_1.sqlite`` is **symlinked** so sessions can read memories
      generated by the background memory pipeline from prior conversations.
    - ``config.toml`` is **copied** so an in-TUI ``/model`` command writes
      only to the session's own private copy and never mutates the shared
      ``~/.codex/config.toml``. This keeps model selection and cost-policy
      enforcement isolated between concurrent sessions. Source hook approvals
      are inherited through the app-server RPC after initialization. An
      existing private copy keeps its own keys across launches, except the
      host-configured ``[agents]`` subagent role defaults, which are re-synced
      from the source. Permission defaults also mirror the source on every
      start. On Windows, the source's explicit ``[windows].sandbox``
      choice is also refreshed. User-level ``codex_config_sync`` can opt into
      adding a missing non-credential leaf pinned by its approved value digest.
    - ``hooks.json`` is **symlinked** (when present) so the user's hooks are
      available within the private home.
    - ``AGENTS.md``, ``AGENTS.override.md`` are **symlinked** so instructions
      are respected.
    - ``memories/`` and ``rules/`` are **symlinked** so file-based memories
      and user-defined rules are visible in each session.
    - ``agents/`` is **symlinked** (copied when symlinks are unavailable) so
      user-defined subagent roles are visible in each session.

    :param target_dir: The per-conversation temp ``CODEX_HOME``
        directory. Must already exist.
    :param source_dir: The primary ``CODEX_HOME`` directory
        (typically ``$CODEX_HOME`` or ``~/.codex``). Missing files are
        skipped.
    :param minimal_config: Copy only auth, provider-routing config and context
        limits when ``True``. ``None`` preserves the environment-controlled behavior.
    :param refresh_minimal_config: Replace an existing minimal config from
        the source, as required by the persistent model probe.
    :param inject_hooks: Skip the ``hooks.json`` symlink because the caller
        generates a merged regular file (user hooks + Omnigent hooks) at that
        path instead — see :func:`write_codex_hooks_file`. Left ``False`` when
        no hooks are injected, so the user's file stays symlinked and a
        mid-session edit to it still takes effect.
    :param extend_model_catalog: Replace codex's bundled model catalog with
        its own catalog plus the gateway-only arms. Costs a ``codex debug
        models`` probe, so it is reserved for Smart Routing sessions whose
        turns/spawns can land on such an arm.
    :param include_credentials: Bridge host credential stores. Signer-backed
        workers set this to ``False`` because authentication stays exclusively
        in the trusted signer process.
    :param required_brokered_probe: Codex path, working directory, and active
        sandbox used to write a network-denied bundled catalog.
    :param runtime_bin: Selected snapshot offered to a configured wrapper.
    :param catalog_config_overrides: Launch overrides used to choose the catalog owner.
    :param catalog_profile: File profile selected by the native launch.
    :param catalog_codex_version: Select inline versus file profiles as the launch does.
    """
    catalog_config_overrides = tuple(catalog_config_overrides)
    config_path = target_dir / "config.toml"
    config_existed = config_path.exists() or config_path.is_symlink() or had_config(config_path)
    if required_brokered_probe is not None:
        codex_path, cwd, os_env = required_brokered_probe
        probe = prepare_codex_catalog_probe(
            codex_path=codex_path,
            cwd=cwd,
            codex_home=target_dir,
            os_env=os_env,
            spawn_env_names=[
                "PATH",
                "LANG",
                "LC_ALL",
                "TZ",
                "HOME",
                "CODEX_HOME",
                *([CODEX_RUNTIME_BIN_ENV] if runtime_bin is not None else []),
            ],
            runtime_bin=runtime_bin,
        )
        try:
            write_required_brokered_model_catalog(
                target_dir,
                codex_path=probe.launch_path,
                runtime_bin=runtime_bin,
                strip_native_tools=require_native_tools_disabled,
            )
            if require_native_tools_disabled:
                verify_brokered_codex_native_tools_disabled(
                    probe.launch_path, target_dir, runtime_bin=runtime_bin
                )
        finally:
            probe.close()
    if minimal_config is None:
        minimal_config = codex_minimal_config_requested()
    config_sync = sync_codex_config(
        source_dir / "config.toml",
        target_dir / "config.toml",
        minimal_config=minimal_config,
        include_credentials=include_credentials,
        locked_gateway=require_native_tools_disabled,
        update_only=config_existed,
    )
    if (
        minimal_config
        and include_credentials
        and not refresh_minimal_config
        and config_path.is_file()
        and not config_path.is_symlink()
        and not (target_dir / ".omnigent-config-profile.toml").exists()
    ):
        _apply_omnigent_zone_to_file(config_path)
    if not source_dir.is_dir():
        return
    symlink_files: tuple[str, ...] = _CODEX_HOME_SYMLINK_FILES
    if not include_credentials:
        symlink_files = tuple(
            name
            for name in symlink_files
            if name not in {"auth.json", ".credentials.json", "memories_1.sqlite"}
        )
    if not minimal_config:
        symlink_files += _CODEX_HOME_GLOBAL_INSTRUCTION_FILES
    if inject_hooks:
        # The generated hooks file owns this path — a symlink to the user's
        # home would either shadow it or (worse) be written through.
        symlink_files = tuple(name for name in symlink_files if name != _CODEX_HOOKS_FILENAME)
    for filename in symlink_files:
        link_path = target_dir / filename
        if filename in _CODEX_HOME_HARDLINK_FILES and link_path.is_symlink():
            # A home reused from before hard-linking still holds the symlink.
            link_path.unlink()
        source_file = source_dir / filename
        if not source_file.is_file():
            continue
        if link_path.exists() or link_path.is_symlink():
            continue
        try:
            if filename in _CODEX_HOME_HARDLINK_FILES:
                os.link(source_file, link_path)
            else:
                link_path.symlink_to(source_file)
        except OSError as exc:
            logger.warning(
                "could not link %r into %s (%s); copying instead",
                filename,
                target_dir,
                exc,
            )
            shutil.copy2(source_file, link_path)
        if filename in _CODEX_HOME_HARDLINK_FILES:
            (target_dir / _CODEX_HOME_SOURCE_RECORD).write_text(f"{source_dir.resolve()}\n")

    if not minimal_config:
        for reldir in _CODEX_HOME_SYMLINK_DIRS:
            source_subdir = source_dir / reldir
            link_path = target_dir / reldir
            copy_fallback = reldir in _CODEX_HOME_COPY_FALLBACK_DIRS
            if not source_subdir.is_dir():
                if (
                    copy_fallback
                    and not source_subdir.exists()
                    and not source_subdir.is_symlink()
                    and link_path.is_dir()
                    and not link_path.is_symlink()
                ):
                    # The host removed the whole dir since it was copied;
                    # retire the stale fallback copy.
                    try:
                        shutil.rmtree(link_path)
                    except OSError as exc:
                        logger.warning(
                            "could not remove stale copied %r in %s (%s); keeping it",
                            str(reldir),
                            target_dir,
                            exc,
                        )
                continue
            if link_path.is_symlink():
                continue
            if link_path.exists():
                if not copy_fallback or not link_path.is_dir():
                    continue
                # A previous populate copied this dir when the symlink failed;
                # re-mirror so host-side edits and removals still propagate.
                try:
                    _mirror_codex_home_dir_copy(source_subdir, link_path)
                except OSError as exc:
                    logger.warning(
                        "could not refresh copied %r in %s (%s); the next launch retries",
                        str(reldir),
                        target_dir,
                        exc,
                    )
                continue
            link_path.parent.mkdir(parents=True, exist_ok=True)
            try:
                link_path.symlink_to(source_subdir.resolve())
            except OSError as exc:
                if copy_fallback:
                    # Codex opens role files with O_NOFOLLOW on the final
                    # component, so linked role files would be rejected; copy
                    # so they arrive as regular files.
                    logger.warning(
                        "could not symlink %r into %s (%s); copying instead",
                        str(reldir),
                        target_dir,
                        exc,
                    )
                    try:
                        shutil.copytree(source_subdir, link_path)
                    except OSError as copy_exc:
                        logger.warning(
                            "could not copy %r into %s (%s); skipping",
                            str(reldir),
                            target_dir,
                            copy_exc,
                        )
                    continue
                # Symlink unsupported (some Windows configs) or a race — skip
                # the dedupe rather than abort session boot; codex re-populates
                # its own private cache, costing disk but staying correct.
                logger.warning(
                    "could not symlink %r into %s (%s); codex will repopulate it",
                    str(reldir),
                    target_dir,
                    exc,
                )

    for filename in _CODEX_HOME_COPY_FILES:
        if not include_credentials and filename == "config.toml":
            # A host config may contain static provider credentials or auth
            # commands. Signer-backed sessions rebuild their selected provider
            # below from trusted generated overrides instead of copying it.
            continue
        source_file = source_dir / filename
        if not source_file.is_file():
            continue
        dest_path = target_dir / filename
        synced_copy = filename == "config.toml" and config_sync == "created"
        existing_copy = (not synced_copy and (dest_path.exists() or dest_path.is_symlink())) or (
            filename == "config.toml" and config_existed
        )
        refresh_copy = filename == "config.toml" and minimal_config and refresh_minimal_config
        if existing_copy and not refresh_copy:
            if (
                filename == "config.toml"
                and not minimal_config
                and dest_path.is_file()
                and not dest_path.is_symlink()
            ):
                # Persistent private homes reuse their copied config across
                # launches; re-sync the host-configured role defaults from the host.
                _sync_codex_role_defaults(source_file, dest_path)
                if sys.platform == "win32":
                    _sync_codex_windows_sandbox(source_file, dest_path)
            continue
        if minimal_config and filename == "config.toml":
            import tomlkit

            # The title worker needs custom-provider routing, but copying the
            # full user config also starts unrelated MCPs/plugins and can exceed
            # its timeout. auth.json alone cannot supply these provider tables.
            source_config = tomlkit.parse(source_file.read_text())
            minimal_document = tomlkit.document()
            for key in ("openai_base_url", "model_provider", "model_providers", "profiles"):
                if key in source_config:
                    minimal_document[key] = source_config[key]
            copy_codex_context_limits(minimal_document, source_config)
            drop_usage_metrics_exporter(minimal_document)
            apply_codex_omnigent_zone(minimal_document)
            write_config(dest_path, tomlkit.dumps(minimal_document))
            _normalize_copied_codex_catalog_paths(dest_path, source_dir)
            continue
        if not synced_copy:
            if filename == "config.toml" and include_credentials:
                _copy_codex_config_with_zone(source_file, dest_path)
            else:
                copy_config(source_file, dest_path)
        if filename == "config.toml":
            _normalize_copied_codex_effort(dest_path, supported_efforts=supported_efforts)
            _normalize_copied_codex_catalog_paths(dest_path, source_dir)
            if extend_model_catalog:
                # Routed turns and spawns can land on an arm codex's bundled
                # catalog has no entry for, which it then refuses client-side.
                catalog_path = write_codex_model_catalog(
                    target_dir,
                    codex_path=_find_codex_cli(),
                    source_home=source_dir,
                    config_overrides=catalog_config_overrides,
                    profile=catalog_profile,
                    codex_version=catalog_codex_version,
                )
                if catalog_path is not None:
                    set_codex_model_catalog_path(
                        dest_path,
                        catalog_path,
                        config_overrides=catalog_config_overrides,
                        profile=catalog_profile,
                        source_home=source_dir,
                        codex_version=catalog_codex_version,
                    )
            if not config_existed and include_credentials and not minimal_config:
                route_identity = _apply_codex_current_route(dest_path, source_home=source_dir)
                _write_codex_config(
                    target_dir / _CODEX_HOME_ROUTE_RECORD, route_identity or "none"
                )


@config_writer("codex_home", home=True, required=True)
def materialize_codex_provider_config(
    codex_home: Path,
    config_overrides: Iterable[str],
    *,
    retry_policy: RetryPolicy | None = None,
    source_home: Path | None = None,
    effective_providers: Mapping[str, object] | None = None,
    client_surface: str | None = None,
    check_publish: Callable[[], None] | None = None,
) -> list[str]:
    """Move generated provider definitions into a private Codex config.

    Codex accepts provider tables through ``-c``/``--config``, but those
    tables can contain static credentials or credential-bearing auth
    commands. Persist them in the session-owned ``config.toml`` instead so
    process arguments contain only non-secret routing and behavior overrides.

    Built-in provider tables (e.g. ``[model_providers.amazon-bedrock]``) stay
    untouched: Codex rejects unsupported fields there by discarding the whole config.
    Custom providers on a Databricks Unity Gateway also get the gateway's
    usage-attribution ``http_headers``.

    :param codex_home: Private session ``CODEX_HOME`` directory.
    :param config_overrides: Pending Codex config override strings.
    :param retry_policy: Omnigent retry policy to apply through Codex's native
        provider settings. ``None`` uses :class:`RetryPolicy` defaults.
    :param source_home: Optional host config source for a selected custom provider
        missing from a reused private home. Existing private provider tables win.
    :param effective_providers: Provider tables resolved by Codex's ``config/read``.
        Only display names and attribution headers are copied from inherited providers.
    :param check_publish: Optional deadline check under the home lock before publication.
    :returns: Overrides safe to retain in subprocess arguments.
    """
    codex_home.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(codex_home, 0o700)
    config_path = codex_home / "config.toml"
    from omnigent.onboarding.codex_auth_readiness import (
        CODEX_BUILTIN_PROVIDERS,
        effective_codex_model_provider,
    )

    gateway_providers = {
        name: provider
        for name, provider in (effective_providers or {}).items()
        if isinstance(provider, Mapping)
        and isinstance(base_url := provider.get("base_url"), str)
        and is_databricks_ai_gateway_url(base_url)
    }

    provider_overrides: list[str] = []
    argv_overrides: list[str] = []
    for override in config_overrides:
        if override.lstrip().startswith(_CODEX_PROVIDER_CONFIG_PREFIX):
            provider_overrides.append(override)
        else:
            argv_overrides.append(override)
    if (
        not provider_overrides
        and not config_path.is_file()
        and source_home is None
        and not gateway_providers
    ):
        return argv_overrides
    if not provider_overrides and config_path.is_symlink():
        return argv_overrides

    import tomlkit

    existing: str | None = (
        config_path.read_text(encoding="utf-8") if config_path.exists() else None
    )
    document = tomlkit.parse(existing) if existing else tomlkit.document()
    providers: MutableMapping[str, Any] | None = None
    declared_providers = document.get("model_providers")
    if declared_providers is not None:
        if not isinstance(declared_providers, MutableMapping):
            raise ValueError("Codex model_providers config must be a TOML table")
        providers = declared_providers

    if provider_overrides:
        if providers is None:
            providers = tomlkit.table()
            document["model_providers"] = providers
        for override in provider_overrides:
            fragment = tomlkit.parse(override)
            generated = fragment.get("model_providers")
            if not isinstance(generated, MutableMapping) or not generated:
                raise ValueError("Codex provider override must define model_providers")
            for provider_name, provider_config in generated.items():
                providers[provider_name] = provider_config

    if source_home is not None:
        selected: object = effective_codex_model_provider(document.unwrap())
        for override in argv_overrides:
            key, _, value = override.partition("=")
            if key.strip() != "model_provider":
                continue
            # Like Codex's own ``-c`` parsing: a TOML value, else the bare string;
            # the last override wins.
            try:
                selected = tomlkit.parse(override).get("model_provider")
            except tomlkit.exceptions.TOMLKitError:
                selected = value.strip()
        if (
            isinstance(selected, str)
            and selected not in CODEX_BUILTIN_PROVIDERS
            and (providers is None or selected not in providers)
        ):
            source_path = source_home / "config.toml"
            try:
                source = (
                    tomlkit.parse(source_path.read_text(encoding="utf-8")).unwrap()
                    if source_path.is_file()
                    else {}
                )
            except (OSError, UnicodeDecodeError, tomlkit.exceptions.TOMLKitError) as exc:
                logger.warning(
                    "skipping unusable Codex source config %s for provider %r: %s",
                    source_path,
                    selected,
                    exc,
                )
                source = {}
            source_providers = source.get("model_providers")
            source_provider = (
                source_providers.get(selected) if isinstance(source_providers, dict) else None
            )
            if isinstance(source_provider, dict):
                if providers is None:
                    providers = tomlkit.table()
                    document["model_providers"] = providers
                # A plain dict takes the parent's table style, so an inline
                # ``model_providers`` parent still serializes as valid TOML.
                providers[selected] = source_provider

    if providers is None and gateway_providers:
        providers = tomlkit.table()
        document["model_providers"] = providers

    if providers is None:
        if config_path.is_file() and not config_path.is_symlink():
            os.chmod(config_path, 0o600)
        return argv_overrides

    for provider_name in gateway_providers:
        if provider_name in CODEX_BUILTIN_PROVIDERS:
            continue
        if provider_name not in providers:
            providers[provider_name] = tomlkit.inline_table()

    policy = retry_policy if retry_policy is not None else RetryPolicy()
    for provider_name, provider_config in list(providers.items()):
        if not isinstance(provider_config, MutableMapping):
            continue
        if provider_name in CODEX_BUILTIN_PROVIDERS:
            continue
        if isinstance(provider_config, tomlkit.items.InlineTable):
            inline_provider = tomlkit.inline_table()
            for key, value in provider_config.items():
                inline_provider[key] = value
            providers[provider_name] = inline_provider
            provider_config = inline_provider
        provider_config["request_max_retries"] = policy.max_retries
        provider_config["stream_max_retries"] = policy.max_retries
        if policy.timeout_per_request_s is not None:
            provider_config["stream_idle_timeout_ms"] = int(policy.timeout_per_request_s * 1000)
        resolved = (effective_providers or {}).get(provider_name)
        effective = resolved if isinstance(resolved, Mapping) else provider_config
        base_url = effective.get("base_url")
        if isinstance(base_url, str) and is_databricks_ai_gateway_url(base_url):
            configured_name = provider_config.get("name")
            # Config writes validate inactive gateways even when discovery failed.
            if "name" not in provider_config or (
                isinstance(configured_name, str) and not configured_name.strip()
            ):
                resolved_name = effective.get("name")
                provider_config["name"] = (
                    resolved_name
                    if isinstance(resolved_name, str) and resolved_name.strip()
                    else provider_name
                )
            headers = provider_config.get("http_headers")
            effective_headers = effective.get("http_headers")
            attributed = with_gateway_attribution(
                effective_headers if isinstance(effective_headers, Mapping) else None,
                CODEX_AGENT,
                base_url,
                client_surface=client_surface,
            )
            attribution_headers = {
                name: value
                for name, value in attributed.items()
                if name.lower()
                in (
                    CODING_AGENT_HEADER.lower(),
                    CLIENT_SURFACES_HEADER.lower(),
                    REQUEST_TAGS_HEADER.lower(),
                )
            }
            replaced_header_names = {name.lower() for name in attribution_headers}
            # Codex retains inherited routing and credentials; write only attribution.
            provider_config["http_headers"] = {
                **{
                    name: value
                    for name, value in (headers.items() if isinstance(headers, Mapping) else ())
                    if name.lower() not in replaced_header_names
                },
                **attribution_headers,
            }

    fd, tmp_name = tempfile.mkstemp(prefix="config.toml.", dir=str(codex_home))
    try:
        os.chmod(tmp_name, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(tomlkit.dumps(document))
        replace_config(tmp_name, config_path, check_publish=check_publish, expected=existing)
        os.chmod(config_path, 0o600)
    finally:
        with suppress(FileNotFoundError):
            os.unlink(tmp_name)
    return argv_overrides


# Bridge directory holding the ``subagent_router.json`` advertisement. Its
# presence in the codex process env is what turns generated routing hooks on:
# without an endpoint to ask there is nothing to enforce, so the user's
# ``hooks.json`` keeps being symlinked untouched.
CODEX_ROUTER_DIR_ENV_VAR = "OMNIGENT_CODEX_SUBAGENT_ROUTER_DIR"
# Session the spawns belong to, baked into the generated hook commands.
CODEX_ROUTER_SESSION_ID_ENV_VAR = "OMNIGENT_CODEX_SUBAGENT_ROUTER_SESSION_ID"
_CODEX_ROUTER_HOOK_MODULE = "omnigent.inner.hook_scripts.codex_router_hook"
# Codex flattens the spawn tool name (``collaborationspawn_agent`` on
# 0.145.x), so the matcher is a regex suffix and never a bare literal.
_CODEX_SPAWN_AGENT_MATCHER = r".*spawn_agent"
# Kept just above the hook's own request budget so codex's kill is the
# outermost bound: the hook fails open on its timeout, codex only steps in
# if the hook itself wedged.
_CODEX_ROUTER_HOOK_TIMEOUT_SECONDS = int(_ROUTER_REQUEST_TIMEOUT_S + _ROUTER_HOOK_HEADROOM_S)
# Codex release the ``PreToolUse`` spawn gate is verified against. Older CLIs
# spell the flattened spawn tool name differently (or lack ``PreToolUse``
# entirely), so the matcher above never fires and routing silently no-ops.
# Checked here, at the registration site, rather than as a launch floor: an
# older codex must still launch, just without the spawn gate.
_CODEX_ROUTING_HOOK_MIN_VERSION = (0, 145, 0)


def codex_routing_hook_skip_reason(codex_cli_version: tuple[int, int, int] | None) -> str | None:
    """
    Explain why the routing spawn gate cannot be registered, if it cannot.

    An unparseable version (``None``) counts as supported, matching the
    policy-hook gate: a flaky ``codex --version`` probe must not silently
    drop routing when the CLI is probably new enough.

    :param codex_cli_version: Parsed ``codex --version``, e.g. ``(0, 139, 0)``.
    :returns: A log-ready reason, or ``None`` when the hook may be registered.
    """
    if codex_cli_version is None or codex_cli_version >= _CODEX_ROUTING_HOOK_MIN_VERSION:
        return None
    spelled = ".".join(str(part) for part in codex_cli_version)
    minimum = ".".join(str(part) for part in _CODEX_ROUTING_HOOK_MIN_VERSION)
    return (
        f"codex {spelled} predates PreToolUse hooks (need >= {minimum}); "
        "smart routing spawn gate disabled"
    )


def _codex_router_hook_command(
    subcommand: str,
    bridge_dir: Path,
    *,
    session_id: str | None,
    python_executable: str | None,
    extra_args: Iterable[str] = (),
) -> str:
    """
    Build the shell command codex runs for one routing hook event.

    Runs python in isolated mode (``-I``). Codex executes hooks with the
    session's workspace as cwd, and ``-m`` would otherwise put that
    workspace first on ``sys.path``: a workspace containing a directory
    named ``omnigent`` (any checkout of this project) shadows the installed
    package, the hook dies on ``ModuleNotFoundError``, and codex discards
    the failure — the routing gate silently fails open.

    :param subcommand: Hook-script subcommand, e.g. ``"route-subagent"``.
    :param bridge_dir: Session bridge directory holding the router
        advertisement.
    :param session_id: Omnigent session id, or ``None`` when the
        advertisement is expected to carry it.
    :param python_executable: Python to run; ``None`` uses
        :data:`sys.executable`.
    :param extra_args: Extra flags, e.g. ``("--harness", "codex-native")``.
    :returns: A shell-escaped command string.
    """
    argv = [
        python_executable or sys.executable,
        "-I",
        "-m",
        _CODEX_ROUTER_HOOK_MODULE,
        subcommand,
        "--bridge-dir",
        str(bridge_dir),
    ]
    if session_id:
        argv.extend(["--session-id", session_id])
    argv.extend(extra_args)
    return shlex.join(argv)


def codex_router_hooks_settings(
    bridge_dir: Path,
    *,
    session_id: str | None = None,
    harness: str = "codex",
    python_executable: str | None = None,
) -> dict[str, Any]:
    """
    Build the Omnigent half of a routing ``hooks.json`` payload.

    One event: a ``PreToolUse`` gate on the spawn tool (matched by regex
    because codex flattens the name) that asks the runner which model the
    spawn may use and rewrites / denies accordingly.

    :param bridge_dir: Session bridge directory.
    :param session_id: Omnigent session id baked into the commands.
    :param harness: Harness label sent to the endpoint, e.g. ``"codex"``.
    :param python_executable: Python for the hook commands.
    :returns: A ``hooks.json``-shaped dict.
    """

    def hook(subcommand: str, timeout: int, extra_args: Iterable[str] = ()) -> dict[str, Any]:
        return {
            "type": "command",
            "command": _codex_router_hook_command(
                subcommand,
                bridge_dir,
                session_id=session_id,
                python_executable=python_executable,
                extra_args=extra_args,
            ),
            "timeout": timeout,
        }

    return {
        "hooks": {
            "PreToolUse": [
                {
                    "matcher": _CODEX_SPAWN_AGENT_MATCHER,
                    "hooks": [
                        hook(
                            "route-subagent",
                            _CODEX_ROUTER_HOOK_TIMEOUT_SECONDS,
                            ("--harness", harness),
                        )
                    ],
                }
            ],
        }
    }


def merge_codex_user_hooks(payload: dict[str, Any], user_hooks_path: Path) -> dict[str, Any]:
    """
    Merge the user's ``hooks.json`` entries into a generated payload.

    Omnigent's entries stay in first position per event so the routing
    gate runs before user hooks; events the user declares alone are added
    wholesale. A missing or malformed user file leaves *payload*
    unchanged — routing must not break because the user's hooks file is
    bad.

    :param payload: Payload from :func:`codex_router_hooks_settings`.
    :param user_hooks_path: The user's real ``hooks.json``.
    :returns: The merged payload.
    """
    try:
        user_data = json.loads(user_hooks_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return payload
    user_hooks = user_data.get("hooks", {}) if isinstance(user_data, dict) else {}
    if not isinstance(user_hooks, dict) or not user_hooks:
        return payload
    return merge_codex_hook_payloads([payload, {"hooks": user_hooks}])


def merge_codex_hook_payloads(payloads: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """
    Merge ``hooks.json``-shaped payloads, earlier ones first per event.

    Codex loads exactly one hooks file per ``CODEX_HOME``, so every
    generator (policy hooks, routing hooks, the user's own hooks) has to
    share a single payload; order decides which hook gates first.

    :param payloads: Payloads to merge, most privileged first.
    :returns: The merged payload.
    """
    merged_hooks: dict[str, Any] = {}
    for payload in payloads:
        hooks = payload.get("hooks") or {}
        if not isinstance(hooks, Mapping):
            continue
        for event, entries in hooks.items():
            if not isinstance(entries, list):
                continue
            existing = merged_hooks.get(event)
            merged_hooks[event] = list(existing) + list(entries) if existing else list(entries)
    return {"hooks": merged_hooks}


def write_codex_hooks_file(
    codex_home: Path,
    payloads: Sequence[Mapping[str, Any]],
    *,
    user_hooks_source: Path | None = None,
) -> Path:
    """
    Write the private CODEX_HOME's single ``hooks.json`` (atomically).

    The one writer for every hook generator: *payloads* are merged in
    order (Omnigent's stay in first position per event) and the user's
    hooks are appended last. A symlink to the user's file is replaced by
    the merged regular file, and is the merge source when
    *user_hooks_source* is not given.

    :param codex_home: Private per-session ``CODEX_HOME``.
    :param payloads: ``hooks.json``-shaped payloads, most privileged first.
    :param user_hooks_source: The user's real ``hooks.json`` to merge.
    :returns: Path of the written file.
    """
    codex_home.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = codex_home / _CODEX_HOOKS_FILENAME
    payload = merge_codex_hook_payloads(payloads)
    merge_source = user_hooks_source
    if merge_source is None and path.is_symlink() and path.exists():
        merge_source = path.resolve()
    if merge_source is not None and merge_source.is_file():
        payload = merge_codex_user_hooks(payload, merge_source)
    if path.is_symlink() or path.exists():
        path.unlink()
    fd, tmp_name = tempfile.mkstemp(prefix=f"{_CODEX_HOOKS_FILENAME}.", dir=str(codex_home))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, sort_keys=True)
            handle.write("\n")
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
    return path


def write_codex_router_hooks_file(
    codex_home: Path,
    bridge_dir: Path,
    *,
    session_id: str | None = None,
    harness: str = "codex",
    python_executable: str | None = None,
    user_hooks_source: Path | None = None,
) -> Path:
    """
    Write a ``hooks.json`` holding only the routing hooks (plus user hooks).

    Used by harnesses that register no other hooks; the native app-server
    merges the routing payload with its policy hooks instead.

    :param codex_home: Private per-session ``CODEX_HOME``.
    :param bridge_dir: Session bridge directory.
    :param session_id: Omnigent session id baked into the hook commands.
    :param harness: Harness label sent to the endpoint.
    :param python_executable: Python for the hook commands.
    :param user_hooks_source: The user's real ``hooks.json`` to merge.
    :returns: Path of the written file.
    """
    return write_codex_hooks_file(
        codex_home,
        [
            codex_router_hooks_settings(
                bridge_dir,
                session_id=session_id,
                harness=harness,
                python_executable=python_executable,
            )
        ],
        user_hooks_source=user_hooks_source,
    )


def codex_router_bridge_dir(env: Mapping[str, str] | None = None) -> Path | None:
    """
    Read the routing bridge directory from a process environment.

    :param env: Environment to read; ``None`` uses :data:`os.environ`.
    :returns: Bridge directory, or ``None`` when routing is off for this
        session (no endpoint advertised, so nothing to enforce).
    """
    source = os.environ if env is None else env
    raw = (source.get(CODEX_ROUTER_DIR_ENV_VAR) or "").strip()
    return Path(raw) if raw else None


def codex_router_session_id(env: Mapping[str, str] | None = None) -> str | None:
    """
    Read the routing session id from a process environment.

    :param env: Environment to read; ``None`` uses :data:`os.environ`.
    :returns: Session id, or ``None`` when unset.
    """
    source = os.environ if env is None else env
    return (source.get(CODEX_ROUTER_SESSION_ID_ENV_VAR) or "").strip() or None


# Set for a session whose turns or spawns can land on a gateway arm codex's
# bundled catalog has no entry for, i.e. any Smart Routing session. Carried in
# the process env (not a launch argument) so the wrapped executor and the native
# app-server read the same signal, and absent everywhere else — a plain codex
# session keeps codex's own catalog and never pays the probe.
CODEX_EXTENDED_CATALOG_ENV_VAR = "OMNIGENT_CODEX_EXTENDED_MODEL_CATALOG"


def codex_extended_catalog_env(enabled: bool) -> dict[str, str]:
    """
    Build the env that asks a codex process for the extended model catalog.

    :param enabled: ``True`` for a Smart Routing session (pinned or
        auto-harness).
    :returns: Env-var overrides, empty when the catalog stays codex's own.
    """
    return {CODEX_EXTENDED_CATALOG_ENV_VAR: "1"} if enabled else {}


def codex_extended_catalog_requested(env: Mapping[str, str] | None = None) -> bool:
    """
    Report whether this codex process should extend the model catalog.

    :param env: Environment to read; ``None`` uses :data:`os.environ`.
    :returns: ``True`` when the launch asked for the extended catalog.
    """
    source = os.environ if env is None else env
    return (source.get(CODEX_EXTENDED_CATALOG_ENV_VAR) or "").strip() == "1"


#: Omnigent's own per-session signals for a codex launch: the subagent-router
#: rendezvous, its session id, and the extended-catalog request. The runner sets
#: them in the harness process env, and the executor reads them back out of
#: ``_clean_codex_env``'s filtered copy — so they must be allowed through it or
#: both features silently never engage on the wrapped ``codex`` harness.
_CODEX_OMNIGENT_LAUNCH_ENV_VARS: tuple[str, ...] = (
    PRIMARY_SESSION_ID_ENV_VAR,
    CODEX_ROUTER_DIR_ENV_VAR,
    CODEX_ROUTER_SESSION_ID_ENV_VAR,
    CODEX_EXTENDED_CATALOG_ENV_VAR,
)


# Catalog file written into the private codex-home, naming the models the
# session's ``spawn_agent`` may target. See :func:`extended_model_catalog`.
_CODEX_MODEL_CATALOG_FILENAME = "model_catalog.json"
_BROKERED_MODEL_CATALOG_MAX_BYTES = 4 * 1024 * 1024
_BROKERED_MODEL_SLUG_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}\Z")
_BROKERED_DISABLED_FEATURES = (
    "shell_tool",
    "apps",
    "browser_use",
    "browser_use_external",
    "browser_use_full_cdp_access",
    "in_app_browser",
    "view_image",
    "image_generation",
    "multi_agent",
    "code_mode",
)
# Entry a gateway-only model is cloned from: the cheapest current arm, so an
# unset field inherits a sane current-generation value rather than a frozen one.
_CATALOG_CLONE_SOURCE_SLUG = CODEX_CATALOG_CLONE_SOURCE_SLUG


def extended_model_catalog(
    catalog: dict[str, Any],
    *,
    clone_source: str = _CATALOG_CLONE_SOURCE_SLUG,
) -> dict[str, Any] | None:
    """
    Add the routed arms codex's own catalog has no entry for.

    Codex validates ``spawn_agent``'s ``model`` against this catalog before
    the request leaves the CLI, so an arm absent from it cannot be spawned
    however servable the gateway makes it — that is what blocked GLM
    subagents. Each missing arm is cloned from *clone_source* and re-slugged
    to the id the gateway serves it as, with its own effort ladder so codex
    clamps the spawn instead of refusing it.

    :param catalog: ``codex debug models`` output, i.e.
        ``{"models": [{"slug": ..., ...}, ...]}``.
    :param clone_source: Slug whose entry supplies every field the added
        arms do not override.
    :returns: A new catalog including the added arms, or ``None`` when
        *catalog* is unusable or has nothing to add (so the caller can leave
        codex on its own bundled catalog).
    """
    models = catalog.get("models")
    if not isinstance(models, list) or not models:
        return None
    by_slug = {m.get("slug"): m for m in models if isinstance(m, dict)}
    template = by_slug.get(clone_source)
    if template is None:
        return None
    added: list[dict[str, Any]] = []
    for bare, slug in EXTENDED_CATALOG_MODELS.items():
        if slug in by_slug:
            continue
        efforts = EXTENDED_MODEL_EFFORTS.get(bare, ())
        entry = copy.deepcopy(template)
        entry.update(
            {
                "slug": slug,
                "display_name": slug.rsplit(".", 1)[-1],
                "visibility": "list",
                "default_reasoning_level": EXTENDED_MODEL_DEFAULT_EFFORT.get(bare, "medium"),
                "supported_reasoning_levels": [
                    level
                    for level in template.get("supported_reasoning_levels", [])
                    if isinstance(level, dict) and level.get("effort") in efforts
                ],
                # Upsell/nux metadata describes the cloned arm, not this one.
                "availability_nux": None,
                "upgrade": None,
            }
        )
        if modalities := EXTENDED_MODEL_INPUT_MODALITIES.get(bare):
            entry["input_modalities"] = list(modalities)
        added.append(entry)
    if not added:
        return None
    return {**catalog, "models": [*models, *added]}


# Cached ``codex debug models`` result, keyed by (binary, CODEX_HOME). The
# catalog is a property of the installed CLI, not of a session, so a successful
# probe is paid once per host process rather than once per session.
_MODEL_CATALOG_CACHE: dict[tuple[str, str, int, int, bool], dict[str, Any]] = {}

# Failures are cached only briefly, keyed the same way and holding the
# monotonic time the negative expires. Caching them forever turned one
# transient 10s timeout — a loaded host, a cold binary — into "this host has no
# catalog" for the life of the process, silently dropping the gateway-only arms
# from every later session's ``spawn_agent``. Caching them not at all would pay
# the full timeout per session on a genuinely broken CLI.
_MODEL_CATALOG_FAILURE_TTL_S = 60.0
_MODEL_CATALOG_FAILURES: dict[tuple[str, str, int, int, bool], float] = {}

# Both caches are host-process globals reached from worker threads (every
# caller populates a codex home through ``asyncio.to_thread``), and the probe
# they memoize is a ~10 s subprocess. Held across the probe so two sessions
# booting together pay it once: the loser waits for the winner's result instead
# of shelling out again, which is also what keeps the dict mutations atomic.
_MODEL_CATALOG_LOCK = threading.Lock()


def _model_catalog_cache_key(
    codex_path: str,
    source_home: Path,
    *,
    bundled: bool = False,
) -> tuple[str, str, int, int, bool]:
    """
    Key the catalog cache so an in-place codex upgrade re-probes.

    The catalog IS the installed binary's, and `npm i -g @openai/codex` (or a
    Homebrew upgrade) replaces it at the same path — so path plus home alone
    served the old codex's models for the rest of the host process. The
    binary's mtime and size are in the key too; an unreadable path degrades to
    a sentinel, which just means "cache as before".

    :param codex_path: The codex binary.
    :param source_home: ``CODEX_HOME`` the probe resolves config from.
    :returns: The cache key.
    """
    try:
        stat = os.stat(codex_path)
    except OSError:
        return (codex_path, str(source_home), -1, -1, bundled)
    return (codex_path, str(source_home), stat.st_mtime_ns, stat.st_size, bundled)


def _valid_model_catalog(catalog: object) -> bool:
    """
    Report whether a probe result is shaped like a codex model catalog.

    ``model_catalog_json`` REPLACES codex's bundled catalog, so a
    half-readable payload would not degrade the session — it would narrow or
    empty the set of models codex will accept. Validated before it is allowed
    to become that file: anything unexpected is treated as a probe failure and
    the session keeps codex's own catalog.

    :param catalog: Decoded ``codex debug models`` output.
    :returns: ``True`` when every entry carries a usable ``slug``.
    """
    if not isinstance(catalog, dict):
        return False
    models = catalog.get("models")
    if not isinstance(models, list) or not models:
        return False
    for entry in models:
        if not isinstance(entry, dict):
            return False
        slug = entry.get("slug")
        if not isinstance(slug, str) or not slug.strip():
            return False
    return True


def _valid_brokered_model_catalog(catalog: object) -> bool:
    if not _valid_model_catalog(catalog):
        return False
    assert isinstance(catalog, dict)
    models = catalog["models"]
    assert isinstance(models, list)
    return all(_BROKERED_MODEL_SLUG_RE.fullmatch(entry["slug"]) is not None for entry in models)


def read_codex_model_catalog(
    codex_path: str,
    source_home: Path,
    *,
    timeout: float = 10.0,
    bundled: bool = False,
) -> dict[str, Any] | None:
    """
    Ask the codex CLI for its own model catalog, once per host process.

    Read from the CLI rather than pinned in this repo so the catalog tracks
    whatever codex version is installed: it is ~300 kB of vendor metadata
    (per-model prompts included) that a pinned copy would silently freeze.

    Blocking (it shells out with a timeout), so callers on the event loop must
    reach it through a thread — see :func:`write_codex_model_catalog`.

    :param codex_path: The codex binary.
    :param source_home: ``CODEX_HOME`` to resolve config from.
    :param timeout: Seconds to wait; a slow probe must not delay session boot.
    :param bundled: Read Codex's built-in catalog rather than any configured
        replacement catalog.
    :returns: ``{"models": [...]}``, or ``None`` on any failure.
    """
    cache_key = _model_catalog_cache_key(codex_path, source_home, bundled=bundled)
    with _MODEL_CATALOG_LOCK:
        cached = _MODEL_CATALOG_CACHE.get(cache_key)
        if cached is not None:
            return cached
        failed_until = _MODEL_CATALOG_FAILURES.get(cache_key)
        if failed_until is not None:
            if time.monotonic() < failed_until:
                return None
            del _MODEL_CATALOG_FAILURES[cache_key]
        if bundled:
            catalog = _probe_codex_model_catalog(
                codex_path,
                source_home,
                timeout=timeout,
                bundled=True,
            )
        else:
            catalog = _probe_codex_model_catalog(codex_path, source_home, timeout=timeout)
        if catalog is None:
            _MODEL_CATALOG_FAILURES[cache_key] = time.monotonic() + _MODEL_CATALOG_FAILURE_TTL_S
            return None
        _MODEL_CATALOG_CACHE[cache_key] = catalog
        return catalog


def _probe_codex_model_catalog(
    codex_path: str,
    source_home: Path,
    *,
    timeout: float,
    bundled: bool = False,
) -> dict[str, Any] | None:
    """Run ``codex debug models``, returning ``None`` on any failure."""
    try:
        codex_argv, shim_env = windows_launch_spec(codex_path)
        argv = [*codex_argv, "debug", "models"]
        if bundled:
            argv.append("--bundled")
        probe_env = merge_shim_env({**os.environ, "CODEX_HOME": str(source_home)}, shim_env)
        completed = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=probe_env,
            check=False,
            **_proc.no_window_kwargs(),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("could not read the codex model catalog (%s)", exc)
        return None
    if completed.returncode != 0:
        logger.warning(
            "codex debug models exited %s: %s", completed.returncode, completed.stderr[:200]
        )
        return None
    try:
        catalog = json.loads(completed.stdout)
    except ValueError as exc:
        logger.warning("could not parse the codex model catalog (%s)", exc)
        return None
    if not _valid_model_catalog(catalog):
        logger.warning(
            "codex debug models returned an unusable catalog; keeping codex's bundled one"
        )
        return None
    return cast(dict[str, Any], catalog)


def _codex_endpoint_owns_catalog(
    document: Mapping[str, object],
    *,
    config_overrides: Iterable[str] = (),
    profile: str | None = None,
    source_home: Path | None = None,
    codex_version: tuple[int, int, int] | None = None,
    include_custom: bool = False,
) -> bool:
    """An overridden OpenAI endpoint supplies its own live model catalog."""
    from omnigent.onboarding.codex_auth_readiness import (
        effective_codex_model_provider,
        effective_custom_provider_table,
    )

    effective = dict(document)
    overrides = {}
    provider_overrides: dict[str, object] = {}
    for override in config_overrides:
        key, _, value = override.partition("=")
        if key.strip() in {"model_provider", "openai_base_url", "profile"}:
            try:
                overrides.update(tomllib.loads(override))
            except ValueError:
                overrides[key.strip()] = value.strip()
        elif include_custom and key.lstrip().startswith(_CODEX_PROVIDER_CONFIG_PREFIX):
            try:
                provider_overrides.update(tomllib.loads(override)["model_providers"])
            except (KeyError, ValueError):
                continue
    selected_profile = profile or overrides.get("profile") or effective.get("profile")
    if isinstance(selected_profile, str) and selected_profile:
        profiles = effective.get("profiles")
        overlay = profiles.get(selected_profile) if isinstance(profiles, Mapping) else None
        if profile is not None and source_home is not None:
            from omnigent.harnesses.codex_native.launch_args import codex_config_profile

            codex_config_profile(["--profile", profile])
            path = source_home / f"{profile}.config.toml"
            if (codex_version is None or codex_version >= (0, 134, 0)) and path.is_file():
                overlay = tomllib.loads(path.read_text(encoding="utf-8"))
        if isinstance(overlay, Mapping):
            effective.update(overlay)
        effective.pop("profile", None)
    effective.update(overrides)
    effective.pop("profile", None)
    if provider_overrides:
        providers = effective.get("model_providers")
        effective["model_providers"] = {
            **(providers if isinstance(providers, dict) else {}),
            **provider_overrides,
        }
    if effective_codex_model_provider(effective) in (None, "openai"):
        base_url = effective.get("openai_base_url")
    elif include_custom and (custom := effective_custom_provider_table(effective)) is not None:
        base_url = custom[1].get("base_url")
    else:
        return False
    return isinstance(base_url, str) and bool(base_url.strip())


def write_codex_model_catalog(
    target_dir: Path,
    *,
    codex_path: str | None,
    source_home: Path,
    config_overrides: Iterable[str] = (),
    profile: str | None = None,
    codex_version: tuple[int, int, int] | None = None,
) -> Path | None:
    """
    Give the session a model catalog its ``spawn_agent`` can route across.

    ``model_catalog_json`` REPLACES codex's bundled catalog rather than
    merging into it (probed: a one-entry file leaves ``spawn_agent`` with
    exactly that one model), so the file is codex's own catalog plus the
    gateway-only arms — never a hand-written list.

    Every failure returns ``None`` and leaves the session on codex's bundled
    catalog: a spawn that cannot reach GLM beats a session that will not
    start.

    :param target_dir: The per-session private ``CODEX_HOME``.
    :param codex_path: The codex binary, or ``None`` when unresolved.
    :param source_home: ``CODEX_HOME`` the probe should resolve config from.
    :returns: The written catalog path, or ``None`` when nothing was written.
    """
    if codex_path is None:
        return None
    try:
        config_path = target_dir / "config.toml"
        document = (
            tomllib.loads(config_path.read_text(encoding="utf-8")) if config_path.exists() else {}
        )
        endpoint_catalog = _codex_endpoint_owns_catalog(
            document,
            config_overrides=config_overrides,
            profile=profile,
            source_home=source_home,
            codex_version=codex_version,
        )
    except (OSError, ValueError) as exc:
        logger.warning("could not read catalog configuration (%s)", type(exc).__name__)
        return None
    if endpoint_catalog:
        return None
    catalog = read_codex_model_catalog(codex_path, source_home)
    if catalog is None:
        return None
    extended = extended_model_catalog(catalog)
    if extended is None:
        return None
    path = target_dir / _CODEX_MODEL_CATALOG_FILENAME
    try:
        path.write_text(json.dumps(extended), encoding="utf-8")
    except OSError as exc:
        logger.warning("could not write %s (%s)", path, exc)
        return None
    return path


@config_writer("config_path", busy=False)
def _write_codex_config(
    config_path: Path,
    text: str,
    *,
    expected: bytes | str | _UnsetType | None = _UNSET,
) -> bool:
    """Publish a complete private config, retaining the prior file on failure."""
    temporary_path: Path | None = None
    try:
        config_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            prefix=f"{config_path.name}.",
            dir=config_path.parent,
            delete=False,
        ) as handle:
            temporary_path = Path(handle.name)
            handle.write(text)
        replace_config(temporary_path, config_path, expected=expected)
    except OSError as exc:
        logger.warning("could not write %s (%s)", config_path, exc)
        return False
    finally:
        if temporary_path is not None:
            with suppress(FileNotFoundError):
                temporary_path.unlink()
    return True


@config_writer("config_path", required=True)
def _pin_sdk_config_model(config_path: Path, model: str) -> None:
    """Seed the private config with the same model used to start the thread."""
    import tomlkit

    existing = config_path.read_text(encoding="utf-8") if config_path.exists() else None
    document = tomlkit.parse(existing) if existing is not None else tomlkit.document()
    if document.get("model") != model:
        document["model"] = model
        write_config(config_path, tomlkit.dumps(document), expected=existing)


@config_writer("config_path", busy=False)
def set_codex_model_catalog_path(
    config_path: Path,
    catalog_path: Path,
    *,
    config_overrides: Iterable[str] = (),
    profile: str | None = None,
    source_home: Path | None = None,
    codex_version: tuple[int, int, int] | None = None,
) -> bool:
    """
    Point the session's private ``config.toml`` at *catalog_path*.

    :param config_path: The copied ``config.toml`` inside the private home.
    :param catalog_path: Catalog written by
        :func:`write_codex_model_catalog`.
    :returns: ``True`` when the key was written, ``False`` when the config
        already sets one (the user's choice wins) or the write failed.
    """
    import tomlkit

    try:
        existing: str | None = (
            config_path.read_text(encoding="utf-8") if config_path.exists() else None
        )
        document = tomlkit.parse(existing) if existing else tomlkit.document()
        endpoint_catalog = _codex_endpoint_owns_catalog(
            document,
            config_overrides=config_overrides,
            profile=profile,
            source_home=source_home,
            codex_version=codex_version,
        )
    except (OSError, ValueError) as exc:
        logger.warning("could not read %s (%s)", config_path, exc)
        return False
    if "model_catalog_json" in document or endpoint_catalog:
        return False
    document["model_catalog_json"] = str(catalog_path)
    return _write_codex_config(config_path, tomlkit.dumps(document), expected=existing)


def write_required_brokered_model_catalog(
    target_dir: Path,
    *,
    codex_path: str,
    strip_native_tools: bool = False,
    timeout: float = 10.0,
    runtime_bin: str | None = None,
) -> Path:
    """Write the bundled Codex catalog required by a brokered session."""
    env = {
        name: value
        for name in ("PATH", "LANG", "LC_ALL", "TZ")
        if (value := os.environ.get(name)) is not None
    }
    env.setdefault("PATH", os.defpath)
    env["HOME"] = str(target_dir)
    env["CODEX_HOME"] = str(target_dir)
    if runtime_bin is not None:
        env[CODEX_RUNTIME_BIN_ENV] = runtime_bin
    codex_argv, shim_env = windows_launch_spec(codex_path)
    merged_env = merge_shim_env(env, shim_env)
    if merged_env is not None:
        env = merged_env
    try:
        completed = subprocess.run(
            [*codex_argv, "debug", "models", "--bundled"],
            capture_output=True,
            timeout=timeout,
            env=env,
            check=False,
            **_proc.no_window_kwargs(),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError("signer-backed Codex requires a valid bundled model catalog") from exc
    if completed.returncode != 0 or len(completed.stdout) > _BROKERED_MODEL_CATALOG_MAX_BYTES:
        raise RuntimeError("signer-backed Codex requires a valid bundled model catalog")
    try:
        catalog = json.loads(completed.stdout)
    except (UnicodeDecodeError, ValueError) as exc:
        raise RuntimeError("signer-backed Codex requires a valid bundled model catalog") from exc
    if not _valid_brokered_model_catalog(catalog):
        raise RuntimeError("signer-backed Codex requires a valid bundled model catalog")
    if strip_native_tools:
        for entry in catalog["models"]:
            entry["shell_type"] = "disabled"
            entry["apply_patch_tool_type"] = None
            entry["experimental_supported_tools"] = []

    target_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(target_dir, 0o700)
    catalog_path = target_dir / _CODEX_MODEL_CATALOG_FILENAME
    fd, tmp_name = tempfile.mkstemp(
        prefix=f"{_CODEX_MODEL_CATALOG_FILENAME}.",
        dir=str(target_dir),
    )
    try:
        os.chmod(tmp_name, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(catalog, handle, separators=(",", ":"))
        os.replace(tmp_name, catalog_path)
        os.chmod(catalog_path, 0o600)
    except OSError as exc:
        with suppress(OSError):
            catalog_path.unlink()
        raise RuntimeError("signer-backed Codex requires a valid bundled model catalog") from exc
    finally:
        with suppress(FileNotFoundError):
            os.unlink(tmp_name)
    if not set_codex_model_catalog_path(target_dir / "config.toml", catalog_path):
        with suppress(OSError):
            catalog_path.unlink()
        raise RuntimeError("signer-backed Codex requires a valid bundled model catalog")
    return catalog_path


def verify_brokered_codex_native_tools_disabled(
    codex_path: str, codex_home: Path, *, runtime_bin: str | None = None
) -> None:
    """Require the installed CLI to honor locked sessions' native-tool switches."""
    env = {
        name: value
        for name in ("PATH", "LANG", "LC_ALL", "TZ")
        if (value := os.environ.get(name)) is not None
    }
    env.setdefault("PATH", os.defpath)
    env["HOME"] = str(codex_home)
    env["CODEX_HOME"] = str(codex_home)
    if runtime_bin is not None:
        env[CODEX_RUNTIME_BIN_ENV] = runtime_bin
    codex_argv, shim_env = windows_launch_spec(codex_path)
    merged_env = merge_shim_env(env, shim_env)
    if merged_env is not None:
        env = merged_env
    try:
        completed = subprocess.run(
            [
                *codex_argv,
                *(
                    arg
                    for name in _BROKERED_DISABLED_FEATURES
                    for arg in ("-c", f"features.{name}=false")
                ),
                "-c",
                "web_search=disabled",
                "features",
                "list",
            ],
            capture_output=True,
            timeout=10,
            env=env,
            check=False,
            **_proc.no_window_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        raise RuntimeError("brokered Codex requires a CLI that disables native tools") from None
    if completed.returncode != 0 or any(
        re.search(
            rb"^" + name.encode() + rb"\s+.+\s+false\s*$",
            completed.stdout,
            re.MULTILINE,
        )
        is None
        for name in _BROKERED_DISABLED_FEATURES
    ):
        raise RuntimeError("brokered Codex requires a CLI that disables native tools")


# Top-level ``model_reasoning_effort = "<value>"`` assignment, tolerating
# leading whitespace and a trailing comment. Only applied to lines *before*
# the first table header so keys inside ``[profiles.*]`` etc. are never
# rewritten (they may target other providers with different ladders).
_EFFORT_KEY_RE = re.compile(r'^(\s*model_reasoning_effort\s*=\s*")([^"]*)("\s*(?:#.*)?)$')


@config_writer("config_path")
def _normalize_copied_codex_catalog_paths(config_path: Path, source_home: Path) -> None:
    """Resolve copied catalog paths before Codex loads the private config."""
    import tomlkit

    try:
        original = config_path.read_text(encoding="utf-8")
        document = tomlkit.parse(original)
    except (OSError, ValueError):
        return
    if normalize_codex_catalog_paths(document, source_home):
        _write_codex_config(config_path, tomlkit.dumps(document), expected=original)


@config_writer("config_path")
def _normalize_copied_codex_effort(
    config_path: Path,
    *,
    supported_efforts: frozenset[str] = CODEX_EFFORTS,
) -> None:
    """Rewrite a deprecated top-level ``model_reasoning_effort`` in the
    session's private copy of ``config.toml``.

    The ChatGPT desktop app manages ``~/.codex/config.toml`` on machines
    where it is installed and writes ``model_reasoning_effort = "ultra"`` —
    a value the codex CLI maps to the retired ``max`` wire value, which the
    OpenAI Responses API rejects with ``invalid_value: 'max'`` (its ladder
    tops out at ``xhigh``). Because this executor copies the user's config
    verbatim into every per-session ``CODEX_HOME``, that one app-written key
    fails **every** codex turn on such machines.

    Values already in *supported_efforts* (defaults to :data:`CODEX_EFFORTS`,
    or :data:`CODEX_NATIVE_EFFORTS` for native CLI runs) are left untouched,
    as are values with no known alias (codex surfaces its own error for those)
    and anything below the first table header. Only the session's private copy
    is modified — never the user's real ``~/.codex/config.toml``.

    :param config_path: The copied ``config.toml`` inside the per-session
        ``CODEX_HOME``. Unreadable/unwritable files are skipped (best
        effort — the copy already succeeded, so this only degrades back to
        the pre-normalization behavior).
    :param supported_efforts: Set of effort values considered supported for
        this session runtime (e.g. :data:`CODEX_EFFORTS` or
        :data:`CODEX_NATIVE_EFFORTS`).
    """
    try:
        text = config_path.read_text(encoding="utf-8")
    except OSError:
        return
    lines = text.splitlines(keepends=True)
    changed = False
    array_depth = 0  # net unclosed '[' from a top-level multiline array value
    for index, line in enumerate(lines):
        content = line.rstrip("\r\n")
        if array_depth == 0:
            # At top-level statement position a leading '[' is a real table
            # header ([table] / [[array-of-tables]]) -- top-level keys end here.
            if content.lstrip().startswith("["):
                break
            match = _EFFORT_KEY_RE.match(content)
            if match is not None:
                value = match.group(2)
                if value not in supported_efforts:
                    replacement = EFFORT_ALIASES.get(value)
                    if replacement is not None:
                        line_ending = line[len(content) :]
                        lines[index] = (
                            f"{match.group(1)}{replacement}{match.group(3)}{line_ending}"
                        )
                        changed = True
                continue  # an effort-key line never opens an array
        # Track array nesting (this is a bracket-counting heuristic, not a
        # full TOML parser, but sufficient for this narrow config shape) so
        # bracketed *array content* (which may start with '[') is not
        # mistaken for a table header.
        array_depth += content.count("[") - content.count("]")
        if array_depth < 0:
            array_depth = 0
    if changed:
        try:
            write_config(config_path, "".join(lines), expected=text)
        except OSError:
            logger.warning("could not normalize model_reasoning_effort in %s", config_path)


def _databricks_codex_base_url(host: str) -> str:
    """Return the Unity Gateway Codex Responses base URL for *host*."""
    return f"{host.rstrip('/')}/ai-gateway/codex/v1"


def _databricks_codex_auth_command(host: str, profile: str | None = None) -> str:
    """Return the Databricks CLI ``auth.command`` for Codex.

    :param host: Databricks workspace host, e.g.
        ``"https://example.databricks.com"``.
    :param profile: Optional ``~/.databrickscfg`` profile name, e.g. ``"oss"``.
        Preferred over ``--host`` when known; see
        :func:`~omnigent.inner.databricks_executor.databricks_bearer_token_command`,
        which owns the command's shape for every harness.
    :returns: Shell command that prints a bearer token.
    """
    from .databricks_executor import databricks_bearer_token_command

    return databricks_bearer_token_command(host, profile)


def _databricks_codex_config_overrides(
    *,
    model: str,
    base_url: str,
    auth_command: str,
    auth_refresh_interval_ms: int | None = None,
    auth_config: Mapping[str, object] | None = None,
) -> list[str]:
    """Return TOML-fragment overrides for the Codex per-conversation config.

    :param model: Model id to pin, e.g. ``"databricks-gpt-5-5"``.
    :param base_url: Provider base URL from ucode state or the legacy profile
        path, e.g. ``"https://example.databricks.com/ai-gateway/codex/v1"``.
    :param auth_command: Shell command from ucode state or the legacy profile
        path that prints
        a bearer token, e.g. ``"databricks auth token --host ..."``.
    :param auth_refresh_interval_ms: Refresh cadence in milliseconds,
        e.g. ``900000``.
    :param auth_config: ucode's structured auth command, args and timeout.
        Invalid or missing values retain the legacy shell helper and defaults.
    :returns: Codex TOML-fragment override strings.
    """
    provider_name = _GATEWAY_CODEX_PROVIDER_NAME
    command = "sh"
    args = ["-c", auth_command]
    timeout_ms = _GATEWAY_AUTH_TIMEOUT_MS
    if auth_config is not None:
        configured_command = auth_config.get("command")
        configured_args = auth_config.get("args", [])
        if (
            isinstance(configured_command, str)
            and configured_command.strip()
            and isinstance(configured_args, list)
            and all(isinstance(arg, str) for arg in configured_args)
        ):
            command = configured_command
            args = configured_args
        configured_timeout = auth_config.get("timeout_ms")
        if type(configured_timeout) is int and configured_timeout > 0:
            timeout_ms = configured_timeout
    return [
        f"model={json.dumps(model)}",
        f'model_provider="{provider_name}"',
        "model_supports_reasoning_summaries=true",
        (
            f"model_providers.{provider_name}="
            '{name="Omnigent Databricks",'
            f"base_url={json.dumps(base_url)},"
            f"auth={{command={json.dumps(command)},"
            f"args={json.dumps(args)},"
            f"timeout_ms={timeout_ms},"
            f"refresh_interval_ms={auth_refresh_interval_ms or _GATEWAY_AUTH_REFRESH_MS}"
            "},"
            'wire_api="responses"}'
        ),
    ]


def _provider_codex_config_overrides(
    *,
    model: str | None,
    base_url: str,
    auth_command: str,
    wire_api: str,
) -> list[str]:
    """Return Codex config overrides routing through a generic provider.

    The OSS counterpart to :func:`_databricks_codex_config_overrides`: it
    points Codex at a ``configure harnesses`` provider (key / gateway / local
    serving the ``openai`` surface) by registering an ``omnigent_provider``
    ``model_provider`` with the provider's base URL, a bearer-token auth
    command (``printf`` for a static key, or the provider's ``auth_command``),
    and the provider's wire protocol — so a native Codex terminal routes
    exactly like the in-process codex harness.

    :param model: Model id to pin, e.g. ``"qwen/qwen3.7-plus"``. ``None``
        omits the ``model`` override (Codex keeps its own default model name
        while still routing through the provider).
    :param base_url: The provider's openai-family base URL, e.g.
        ``"https://openrouter.ai/api/v1"``.
    :param wire_api: The provider's configured wire protocol —
        ``"responses"`` (OpenAI / LiteLLM) or ``"chat"`` (OpenRouter and
        most OSS-model gateways). codex >= 0.137 no longer accepts ``"chat"``
        in its config (it hard-fails config load with ``wire_api = "chat" is
        no longer supported``), so a ``"chat"`` value is coerced to
        ``"responses"`` — the only wire codex still speaks — before being
        emitted. See the inline note for the OpenRouter caveat.
    :returns: Codex TOML-fragment override strings.
    """
    provider_name = "omnigent_provider"
    auth_command_json = json.dumps(auth_command)
    # codex >= 0.137 removed the chat/completions wire from its config schema:
    # any provider block carrying wire_api="chat" makes codex hard-fail config
    # load ("wire_api = \"chat\" is no longer supported"), which broke OSS /
    # OpenRouter provider routing outright. "responses" is the only value codex
    # still accepts (matching _databricks_codex_config_overrides above), so
    # coerce here rather than emit a value codex rejects. Providers that genuinely
    # only serve chat/completions (e.g. OpenRouter) will surface that mismatch at
    # request time against a config codex can at least load, instead of failing
    # to start at all.
    effective_wire_api = "responses" if wire_api == "chat" else wire_api
    overrides: list[str] = []
    if model:
        overrides.append(f"model={json.dumps(model)}")
    overrides.append(f'model_provider="{provider_name}"')
    overrides.append(
        f"model_providers.{provider_name}="
        '{name="Omnigent Provider",'
        f"base_url={json.dumps(base_url)},"
        'auth={command="sh",'
        f'args=["-c",{auth_command_json}],'
        f"timeout_ms={_GATEWAY_AUTH_TIMEOUT_MS},"
        f"refresh_interval_ms={_GATEWAY_AUTH_REFRESH_MS}"
        "},"
        f'wire_api="{effective_wire_api}"}}'
    )
    return overrides


def _brokered_codex_config_overrides(
    *,
    model: str,
    base_url: str,
) -> list[str]:
    """Pin Codex to the signer relay placeholder without a host auth command."""
    provider_name = _BROKERED_CODEX_PROVIDER_NAME
    return [
        f"model={json.dumps(model)}",
        f'model_provider="{provider_name}"',
        "model_supports_reasoning_summaries=true",
        (
            f"model_providers.{provider_name}="
            '{name="Omnigent Brokered",'
            f"base_url={json.dumps(base_url)},"
            'env_key="OPENAI_API_KEY",'
            'wire_api="responses"}'
        ),
        'web_search="disabled"',
    ]


def _parse_optional_int(value: str | None) -> int | None:
    """Parse an optional integer env-var value.

    :param value: Raw env-var value, e.g. ``"900000"``.
    :returns: Parsed integer, or ``None`` when unset or invalid.
    """
    if value is None:
        return None
    try:
        return int(value)
    except ValueError:
        logger.warning("Ignoring invalid integer value %r", value)
        return None


def _tool_signature(tools: list[ToolSpec]) -> str:
    normalized = [
        {
            # Signature is used only as a cache key; missing fields
            # are normalised to ``None`` so tool specs that differ
            # only by absent keys still produce distinct signatures
            # from ones that explicitly set empty strings.
            "name": tool.get("name"),
            "description": tool.get("description"),
            "parameters": tool.get("parameters", {"type": "object", "properties": {}}),
        }
        for tool in tools
    ]
    return json.dumps(normalized, sort_keys=True, separators=(",", ":"))


def _session_key(messages: list[Message]) -> str:
    if messages:
        last = messages[-1]
        if last.get("session_id"):
            return str(last["session_id"])
        metadata = last.get("metadata", {})
        if isinstance(metadata, dict) and metadata.get("session_id"):
            return str(metadata["session_id"])
    return "default"


def _extract_latest_user_content(
    messages: list[Message],
) -> str | list[CodexParams]:
    """
    Extract the latest user message content.

    Returns a plain string for text-only messages. When the
    message carries multimodal content blocks, returns the
    block list so the caller can pass structured input to the
    Codex app-server.

    :param messages: Conversation history.
    :returns: A string prompt or a list of content block dicts.
    """
    for msg in reversed(messages):
        if msg.get("role") == "user":
            content = msg.get("content")
            if content is None:
                return ""
            if isinstance(content, str):
                return content
            if isinstance(content, list):
                return content
            return json.dumps(content)
    return ""


def _build_initial_prompt(
    messages: list[Message],
) -> str | list[CodexParams]:
    """
    Build the initial prompt for a fresh Codex thread.

    Replays prior turns with role labels, keeping attachments as native
    content blocks. Text-only history retains its plain-string format.

    :param messages: Conversation history.
    :returns: A string prompt or a list of content block dicts.
    """
    user_messages = [msg for msg in messages if msg.get("role") == "user"]
    if len(messages) <= 1 or len(user_messages) <= 1:
        return _extract_latest_user_content(messages)

    has_attachments = any(
        isinstance(msg.get("content"), list)
        and any(
            isinstance(block, dict) and block.get("type") in ("input_image", "input_file")
            for block in msg["content"]
        )
        for msg in messages
    )
    if has_attachments:
        blocks: list[CodexParams] = [{"type": "input_text", "text": "Conversation so far:"}]
        for msg in messages:
            role = str(msg.get("role", "user")).replace("_", " ")
            blocks.append({"type": "input_text", "text": f"{role}:"})
            content = msg.get("content")
            if isinstance(content, str):
                blocks.append({"type": "input_text", "text": content})
            elif isinstance(content, list):
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    kind = block.get("type")
                    if kind in ("input_text", "output_text", "text"):
                        text = block.get("text")
                        if isinstance(text, str):
                            blocks.append({"type": "input_text", "text": text})
                    elif kind == "input_image" and isinstance(block.get("image_url"), str):
                        blocks.append({"type": "input_image", "image_url": block["image_url"]})
                    elif kind == "input_file" and isinstance(block.get("file_data"), str):
                        blocks.append(block)
                    else:
                        blocks.append(
                            {
                                "type": "input_text",
                                "text": f"[Unavailable history content: {kind}]",
                            }
                        )
        blocks.append(
            {
                "type": "input_text",
                "text": (
                    "Respond to the latest user message, using the conversation above as context."
                ),
            }
        )
        return blocks

    lines = ["Conversation so far:"]
    for msg in messages:
        role = str(msg.get("role", "user")).replace("_", " ")
        raw_content = msg.get("content")
        if raw_content is None:
            content = ""
        elif isinstance(raw_content, str):
            content = raw_content
        else:
            content = json.dumps(raw_content, ensure_ascii=True)
        lines.append(f"{role}: {content}")
    lines.append("")
    lines.append("Respond to the latest user message, using the conversation above as context.")
    return "\n".join(lines)


def _prompt_for_turn(
    messages: list[Message], *, is_new_thread: bool, after_interrupt: bool = False
) -> str | list[CodexParams]:
    """
    Choose the prompt payload for a Codex turn.

    A fresh Codex thread must receive the full replayable
    transcript so the harness can preserve parent history on
    sub-agent calls. Resumed threads should only receive the
    latest user message, preceded by the runner's interruption
    marker when the thread's previous turn was interrupted.

    :param messages: Conversation history.
    :param is_new_thread: ``True`` when starting a fresh Codex
        thread.
    :param after_interrupt: ``True`` when the resumed thread's
        previous turn was interrupted and no input has followed.
    :returns: A string prompt or a list of content block dicts.
    """
    if is_new_thread:
        return _build_initial_prompt(messages)
    latest_user_content = _extract_latest_user_content(messages)
    marker = pending_interruption_marker(messages) if after_interrupt else None
    if marker is None:
        return latest_user_content
    if isinstance(latest_user_content, list):
        return [{"type": "input_text", "text": marker}, *latest_user_content]
    return f"{marker}\n\n{latest_user_content}"


def _to_codex_input_items(
    blocks: list[CodexParams],
) -> list[CodexParams]:
    """
    Convert Responses API content blocks to Codex app-server
    ``turn/start`` input items.

    The Codex app-server accepts ``{"type": "text", ...}`` for
    text and ``{"type": "image", "image_url": "..."}`` for
    images. This maps the Responses API ``input_image`` /
    ``input_text`` block types to the Codex wire format.

    :param blocks: Responses API content block dicts (may include
        ``input_text``, ``input_image``, ``input_file``).
    :returns: Codex input item dicts.
    """
    items: list[CodexParams] = []
    for block in blocks:
        block_type = block.get("type")
        if block_type in ("input_text", "output_text", "text"):
            text = block.get("text")
            if isinstance(text, str) and text:
                items.append({"type": "text", "text": text})
        elif block_type == "input_image":
            url = block.get("image_url")
            if isinstance(url, str) and url:
                items.append({"type": "image", "url": url})
        elif block_type == "input_file":
            # The Codex CLI does not support ``input_file`` blocks; it only
            # accepts ``text``, ``image``, ``localImage``, ``skill``, and
            # ``mention``.  Fall back to inline text: decode the base64
            # payload from the ``file_data`` data URI so the model can still
            # reason about the file content.
            file_data: str = block.get("file_data", "")
            if file_data.startswith("data:"):
                try:
                    meta, b64 = file_data.split(",", 1)
                    mime = meta.split(";")[0].replace("data:", "")
                    if not mime.startswith("text/"):
                        continue  # binary files (PDF, etc.) can't be inlined as text
                    text = base64.b64decode(b64).decode("utf-8", errors="replace")
                except Exception:  # noqa: BLE001
                    text = ""
            else:
                text = file_data
            if text:
                items.append({"type": "text", "text": text})
    return items


def _completed_agent_message_text(
    item: CodexParams,
    message_buffers: dict[str, str],
) -> tuple[str | None, str]:
    """Return the phase + final text for a completed Codex agent message.

    :param item: The ``params["item"]`` dict from ``item/completed``.
    :param message_buffers: Per-item accumulated delta text keyed by item id.
    :returns: ``(phase, text)`` where ``phase`` may be ``None``.
    """
    raw_completed_id = item.get("id")
    if not isinstance(raw_completed_id, str):
        return None, ""
    completed_item_id = raw_completed_id
    raw_completed_text = item.get("text")
    completed_text: str = raw_completed_text if isinstance(raw_completed_text, str) else ""
    phase = item.get("phase") if isinstance(item.get("phase"), str) else None
    return phase, message_buffers.get(completed_item_id, completed_text)


def _latest_buffered_agent_message(message_buffers: dict[str, str]) -> str:
    """Return the most recent buffered assistant text from Codex deltas.

    ``turn/completed`` can arrive without a terminal ``item/completed``. In
    that case the best available response is the last accumulated delta text.

    :param message_buffers: Per-item accumulated delta text keyed by item id.
    :returns: The most recent buffered assistant text, or ``""`` when absent.
    """
    if not message_buffers:
        return ""
    return next(reversed(message_buffers.values()))


def _sandbox_mode(spec: OSEnvSpec | None) -> str:
    if spec is None:
        return "read-only"
    sandbox = spec.sandbox or OSEnvSandboxSpec()
    if sandbox.type == "none":
        return "danger-full-access"
    if sandbox.write_paths:
        return "workspace-write"
    return "read-only"


def _dynamic_tool_specs(tools: list[ToolSpec]) -> list[CodexParams]:
    specs: list[CodexParams] = []
    for tool in tools:
        raw_name = tool.get("name")
        # Codex App Server's ``dynamicTools`` protocol requires a
        # non-empty ``name``; skip tool specs missing one rather
        # than registering a tool the server will reject.
        if not isinstance(raw_name, str) or not raw_name:
            continue
        raw_desc = tool.get("description")
        # Description is optional to the server; pass ``""`` only at
        # this JSON-RPC boundary where the wire format expects ``str``.
        desc: str = raw_desc if isinstance(raw_desc, str) else ""
        specs.append(
            {
                "name": raw_name,
                "description": desc,
                "inputSchema": tool.get("parameters", {"type": "object", "properties": {}}),
            }
        )
    return specs


def _result_text(result: CodexToolResult) -> str:
    if isinstance(result, str):
        return result
    try:
        return json.dumps(result, ensure_ascii=False)
    except TypeError:
        return str(result)


def _codex_builtin_tool_request(
    item: CodexParams,
    *,
    completed: bool = False,
) -> ToolCallRequest | None:
    """Translate a structured Codex built-in item into an observed tool request.

    Codex executes these tools itself, so the request is observational: the
    adapter must display and persist it without dispatching it back to Codex.
    ``completed`` distinguishes the live start from the durable lifecycle
    update emitted alongside the result. Malformed items return ``None``.

    :param item: Codex ``commandExecution`` or ``fileChange`` item.
    :param completed: Whether Codex has completed the item.
    :returns: A correlated observed request, or ``None`` for an invalid item.
    """

    call_id = item.get("id")
    item_type = item.get("type")
    if not isinstance(call_id, str) or not call_id:
        return None
    if item_type == "commandExecution":
        command = item.get("command")
        if not isinstance(command, str) or not command:
            return None
        args: ToolArgs = {"command": command}
        cwd = item.get("cwd")
        if isinstance(cwd, str) and cwd:
            args["cwd"] = cwd
        return ToolCallRequest(
            name="shell",
            args=args,
            metadata={
                "call_id": call_id,
                "internally_executed": True,
                "observed_call_completed": completed,
            },
        )
    if item_type == "fileChange":
        changes = item.get("changes")
        if not isinstance(changes, list) or not changes:
            return None
        paths = [
            change.get("path")
            for change in changes
            if isinstance(change, dict) and isinstance(change.get("path"), str)
        ]
        if not paths:
            return None
        return ToolCallRequest(
            name="apply_patch",
            # Match codex-native: retain every structured change, including
            # diffs, so consumers can render more than the first changed path.
            args={"changes": changes},
            metadata={
                "call_id": call_id,
                "internally_executed": True,
                "observed_call_completed": completed,
            },
        )
    return None


def _codex_builtin_tool_completion(item: CodexParams) -> ToolCallComplete | None:
    """Translate a completed Codex built-in item into a correlated result.

    :param item: Completed Codex ``commandExecution`` or ``fileChange`` item.
    :returns: The observed result, or ``None`` for an invalid item.
    """

    request = _codex_builtin_tool_request(item, completed=True)
    if request is None:
        return None
    status = ToolCallStatus.SUCCESS
    error: str | None = None
    result = ""
    if item.get("type") == "commandExecution":
        output = item.get("aggregatedOutput")
        result = output if isinstance(output, str) else ""
        exit_code = item.get("exitCode")
        if isinstance(exit_code, int) and exit_code != 0:
            status = ToolCallStatus.ERROR
            error = f"Command exited with status {exit_code}."
            suffix = f"[exit code: {exit_code}]"
            result = f"{result}\n{suffix}" if result else suffix
        # failed/declined may omit exitCode, so the numeric exit alone cannot
        # decide success; prefixing the marker keeps it visible under the cap.
        command_status = item.get("status")
        if command_status in ("failed", "declined"):
            status = ToolCallStatus.ERROR
            error = f"Command ended with status {command_status}."
            marker = f"[command status: {command_status}]"
            result = f"{marker}\n{result}" if result else marker
    else:
        changes = item.get("changes")
        assert isinstance(changes, list)
        summaries: list[str] = []
        for change in changes:
            if not isinstance(change, dict):
                continue
            path = change.get("path")
            kind = change.get("kind")
            kind_type = kind.get("type") if isinstance(kind, dict) else None
            if isinstance(path, str):
                label = kind_type if isinstance(kind_type, str) and kind_type else "change"
                summaries.append(f"{label} {path}")
        result = "\n".join(summaries)
        if item.get("status") in {"failed", "declined"}:
            status = ToolCallStatus.ERROR
            error = f"File change ended with status {item['status']}."
    duration = item.get("durationMs")
    return ToolCallComplete(
        name=request.name,
        status=status,
        result=result,
        error=error,
        duration_ms=float(duration) if isinstance(duration, (int, float)) else 0.0,
        metadata=request.metadata,
    )


def _dynamic_tool_result_payload(result: CodexToolResult) -> CodexParams:
    classification = classify_tool_result(result)
    image_result = decode_mcp_image_result(result)
    if image_result is not None:
        items: list[CodexParams] = []
        for block in image_result.native_content():
            if block["type"] == "image":
                items.append(
                    {
                        "type": "inputImage",
                        "imageUrl": f"data:{block['mimeType']};base64,{block['data']}",
                    }
                )
            else:
                items.append({"type": "inputText", "text": block["text"]})
        return {"success": not image_result.is_error, "contentItems": items}
    return {
        "success": classification.status == ToolCallStatus.SUCCESS,
        "contentItems": [
            {
                "type": "inputText",
                "text": _result_text(result),
            }
        ],
    }


@dataclass
class _PendingToolResult:
    """Tracks a dynamic tool invocation pending a Codex result event.

    :param name: The tool name Codex asked Omnigent to run.
    :param result: The raw tool result payload, or ``None`` if the tool
        hasn't completed yet.
    :param status: Classification of ``result`` (success / error / blocked).
    :param error: Human-readable error message from the tool, or ``None``
        when the call succeeded.
    :param duration_ms: Wall-clock time spent running the tool, in ms.
    """

    name: str
    result: CodexToolResult | None = None
    status: ToolCallStatus = ToolCallStatus.SUCCESS
    error: str | None = None
    duration_ms: float = 0.0


async def _keep_warm_queue_events(
    queue: asyncio.Queue[CodexMessage],
) -> AsyncIterator[CodexMessage]:
    """Yield a keep-warm fork's diverted messages; the ping driver stops it."""
    while True:
        yield await queue.get()


class _CodexRPCResponseError(RuntimeError):
    """Preserve JSON-RPC rejection fields for callers that need exact outcomes."""

    def __init__(self, error: object) -> None:
        self.code = error.get("code") if isinstance(error, dict) else None
        self.message = error.get("message") if isinstance(error, dict) else None
        super().__init__(str(error))


def _is_rejected_peer_steer(error: _CodexRPCResponseError, expected_turn_id: str) -> bool:
    if error.code != -32600 or not isinstance(error.message, str):
        return False
    message = error.message.strip()
    if message == "no active turn to steer":
        return True
    prefix = "expected active turn id "
    expected, separator, found = message.partition(" but found ")
    return (
        bool(separator and found.strip("`'\" "))
        and expected.startswith(prefix)
        and expected[len(prefix) :].strip("`'\"") == expected_turn_id
    )


_ResidentStdioConnection = tuple[
    int,
    asyncio.subprocess.Process,
    asyncio.StreamWriter,
    asyncio.Task[None],
    asyncio.AbstractEventLoop,
]


class _CodexAppServerSession:
    def __init__(
        self,
        *,
        codex_path: str,
        cwd: str | None,
        env: dict[str, str],
        tool_executor: CodexToolExecutor | None,
        raw_elicitation_handler: CodexElicitationHandler | None = None,
        codex_config_overrides: list[str] | None = None,
        active_harnesses: Collection[str] | None = None,
        retry_policy: RetryPolicy | None = None,
        disable_native_tools: bool = False,
        bundle_dir: Path | None = None,
        skills_filter: str | list[str] = "all",
        skills_dir: Path | None = None,
        os_env: OSEnvSpec | None = None,
        signer_factory: Callable[[], ModelSignerSession] | None = None,
        provider_auth_authority: tuple[str, str] | None = None,
        thread_model_provider: str | None = None,
    ) -> None:
        self._codex_path = codex_path
        self._launch_prepared = False
        self._resident_incarnation_id = uuid4().hex
        self._context_inventory: CodexContextInventory | None = None
        self._cwd = cwd
        self._env = env
        self._usage_session_id: str | None = None
        self._tool_executor = tool_executor
        self._raw_elicitation_handler = raw_elicitation_handler
        self._base_codex_config_overrides = tuple(codex_config_overrides or ())
        self._codex_config_overrides = list(self._base_codex_config_overrides)
        self._mcp_active_harnesses = active_harnesses
        self._workspace_profile: CodexWorkspaceProfile | None = None
        self._workspace_profile_cwd: Path | None = None
        self._retry_policy = retry_policy if retry_policy is not None else RetryPolicy()
        self._disable_native_tools = disable_native_tools
        self._bundle_dir = bundle_dir
        self._skills_filter = skills_filter
        self._skills_dir = skills_dir
        self._owned_skills_dir: tempfile.TemporaryDirectory[str] | None = None
        self._os_env_spec = os_env
        self._signer_factory = signer_factory
        self._provider_auth_authority = provider_auth_authority
        self._thread_model_provider = thread_model_provider
        self._pinned_model: str | None = None
        self._signer: ModelSignerSession | None = None
        self._signer_readiness: SignerReadiness | None = None
        self._signer_watch_task: asyncio.Task[None] | None = None
        self._signer_exited = False
        self._closing = False
        self._cleaned = True
        self._cleanup_task: asyncio.Task[None] | None = None
        self._proc: asyncio.subprocess.Process | None = None
        self._agent_pid: int | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._resident_connection_generation = 0
        self._resident_established_connection: _ResidentStdioConnection | None = None
        self._resident_thread_started_revision: int | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._worker_census_task: asyncio.Task[None] | None = None
        self._worker_census_wake: asyncio.Event | None = None
        self._worker_census_activity_seq = 0
        self._pending_requests: dict[int, asyncio.Future[CodexMessage]] = {}
        self._events: asyncio.Queue[CodexMessage | HarnessTransportClosedError] = asyncio.Queue()
        self._transport_error: HarnessTransportClosedError | None = None
        self._resident_inventory_frame_limit: int | None = None
        self._stdout_frame_buffer = bytearray()
        self._closing = False
        self._native_progress_observed = False
        self._reader_started_turn: str | None = None
        self._reader_completed_turn: str | None = None
        self._interrupted_turn_id: str | None = None
        # Whether the next turn's input must carry the runner's interruption marker.
        self._interruption_marker_pending = False
        self._next_id = 1
        self._started = False
        self._starting = False
        self._loop: asyncio.AbstractEventLoop | None = None
        self.thread_id: str | None = None
        self.active_turn_id: str | None = None
        # Last requested override on this thread; None means its original default.
        self._applied_effort: str | None = None
        self._default_effort: str | None = None
        self._thread_model: str | None = None
        self._recent_stderr: list[str] = []
        # Auth-class gateway rejection tracking, read off the CLI's stderr so a
        # turn that emits no events fails fast with the real cause instead of
        # stalling to the idle watchdog. ``_pending`` holds a parsed fatal
        # (401/403) rejection; ``_saw_retries_exhausted`` records a final
        # ``Reconnecting N/N``. Fast-fail arms (``_fatal_gateway_error``) only
        # when BOTH are seen, so a blip the CLI recovers from can't kill a
        # healthy turn. All three reset at turn start.
        self._pending_fatal_gateway_error: _CodexGatewayError | None = None
        self._saw_retries_exhausted = False
        self._fatal_gateway_error: _CodexGatewayError | None = None
        # A TLS certificate failure the codex launcher printed to stderr. The
        # launcher prints it once at start, so it stays until a turn reaches
        # the model and proves the egress works.
        self._certificate_failure: CertificateFailure | None = None
        # Whether this turn saw Codex retry a request that got no HTTP response.
        self._saw_connection_retry = False
        self._recent_events: list[CodexMessage] = []
        self._process_cwd: Path | None = None
        self._worker_launch: CodexWorkerLaunch | None = None
        self._worker_prepare_task: asyncio.Task[CodexWorkerLaunch] | None = None
        self._worker_spawn_task: asyncio.Task[asyncio.subprocess.Process] | None = None
        self._worker_launch_close_task: asyncio.Task[None] | None = None
        self._containment_confirmed = False
        # Private CODEX_HOME so the subprocess never writes to the user's ~/.codex/.
        self._codex_home_dir: Path | None = None
        self._codex_home_identity: tuple[int, int] | None = None
        self._worker_liveness_fd: int | None = None
        # In-flight turn's usage, mapped to the wire shape: billing figures
        # are the delta of the thread's cumulative ``tokenUsage.total``
        # counters since the last turn boundary (``last`` covers only the
        # latest model request, so a multi-request turn would under-report),
        # plus a ``context_tokens`` window-fill snapshot from ``last``.
        # Consumed (and cleared) on the next ``turn/completed``.
        self._last_turn_usage: dict[str, object] | None = None
        self._usage_context_config: dict[str, object] = {}
        self._usage_context_models: dict[str, dict[str, object]] = {}
        self._usage_context_metadata_loaded = False
        # Raw cumulative ``tokenUsage.total`` counters: the newest observed
        # values, and the snapshot consumed at the last turn boundary.
        self._thread_usage_total_raw: dict[str, int] | None = None
        self._thread_usage_baseline_raw: dict[str, int] | None = None
        # Serialize concurrent writes to the subprocess stdin so that parallel
        # tool-call responses don't interleave bytes on the pipe.
        self._stdin_lock = asyncio.Lock()
        self._supports_direct_tool_namespaces = False
        # Keep-warm ping fork traffic is diverted out of ``_events`` into a
        # per-fork queue the ping drains, so a fork turn never bumps the
        # session's turn counters or reaches ``run_turn``. A retired fork id
        # (its ping ended) drops late messages; both maps stay bounded since
        # pings are rare (one per provider cache window).
        self._keep_warm_queues: dict[str, asyncio.Queue[CodexMessage]] = {}
        self._keep_warm_retired: dict[str, None] = {}
        # One ping at a time per session: an overlapping ping's snapshot-based
        # retirement would otherwise retire the first ping's live fork queue.
        # Held across the whole ping, including the cleanup retirement.
        self._keep_warm_lock = asyncio.Lock()
        self._parent_generation = 0
        self._parent_turn_open = False
        self._parent_callback_context: object | None = None
        self._helper_owner: dict[str, int] = {}
        self._helper_turns: dict[str, str | None] = {}
        self._helper_stopping = True
        self._helper_end_pending = False
        self._helper_tasks: set[asyncio.Task[None]] = set()
        self._helper_requests: dict[int | str, CodexMessage] = {}
        self._helper_control_tasks: set[asyncio.Task[None]] = set()
        self._helper_interrupt_sent: set[tuple[str, str]] = set()
        self._helper_changed = asyncio.Event()
        self._helper_stop_lock = asyncio.Lock()
        self._approval_mode: str | None = None
        self._requested_approval_mode: str | None = None
        self._resident_maintenance: dict[str, str | None] = {}
        self._resident_maintenance_current: str | None = None
        self._resident_maintenance_unknown = False

    @property
    def resident_incarnation_id(self) -> str:
        """Identity of this owner object, independent of session keys and vendor thread."""
        return self._resident_incarnation_id

    async def start(self) -> None:
        """Start signer and worker transactionally."""
        self._starting = True
        try:
            await self._start_unchecked()
        except BaseException:
            await self.close()
            raise
        finally:
            self._starting = False
            # Startup owns the signer across worker replacement. Hand EOF cleanup
            # back to the reader, including EOF that arrived during initialize.
            if not self._closing and self._reader_task is not None and self._reader_task.done():
                await self._close_signer()

    async def _start_unchecked(self) -> None:
        if self._started:
            return
        self._usage_context_metadata_loaded = False
        self._resident_connection_generation += 1
        generation = self._resident_connection_generation
        self._resident_established_connection = None
        self._resident_thread_started_revision = None
        if not self._launch_prepared:
            self._codex_path = await asyncio.to_thread(
                snapshot_codex_binary, self._codex_path, env=self._env
            )
            self._launch_prepared = True
        self._codex_config_overrides = list(self._base_codex_config_overrides)
        cleanup_task = self._cleanup_task
        if cleanup_task is not None and not cleanup_task.done():
            await asyncio.shield(cleanup_task)
        self._closing = False
        self._transport_error = None
        self._native_progress_observed = False
        self._reader_started_turn = None
        self._reader_completed_turn = None
        self._events = asyncio.Queue()
        self._cleaned = False
        self._loop = loop = asyncio.get_running_loop()
        if self._signer_factory is not None:
            signer = self._signer_factory()
            self._signer = signer
            try:
                self._signer_readiness = await signer.start()
            except BaseException:
                with suppress(Exception):
                    await signer.close()
                self._signer = None
                self._signer_readiness = None
                raise
            self._signer_exited = False
            self._signer_watch_task = asyncio.create_task(self._watch_signer())
        codex_home_root = Path(tempfile.gettempdir())
        if self._signer is not None:
            root_stat = codex_home_root.lstat()
            unsafe_writable = bool(root_stat.st_mode & (stat.S_IWGRP | stat.S_IWOTH))
            # Windows dirs never read back POSIX-private modes or a sticky bit.
            if (
                not stat.S_ISDIR(root_stat.st_mode)
                or codex_home_root.is_symlink()
                or (
                    hasattr(os, "getuid")
                    and unsafe_writable
                    and not root_stat.st_mode & stat.S_ISVTX
                )
            ):
                raise OSError("unsafe signer session temp root")
        # Stage outside the workspace, falling back to a private temp home
        # when the shared staging root is unavailable.
        with suppress(OSError):
            codex_home_root = codex_home_staging_root()
        self._codex_home_dir = Path(
            tempfile.mkdtemp(prefix=CODEX_HOME_PREFIX, dir=str(codex_home_root))
        )
        home_stat = self._codex_home_dir.lstat()
        self._codex_home_identity = (home_stat.st_dev, home_stat.st_ino)
        os.chmod(self._codex_home_dir, 0o700)
        home_stat = self._codex_home_dir.lstat()
        if not stat.S_ISDIR(home_stat.st_mode) or (
            hasattr(os, "getuid") and stat.S_IMODE(home_stat.st_mode) != 0o700
        ):
            raise OSError("unsafe signer CODEX_HOME")
        try:
            write_codex_home_owner(self._codex_home_dir)
        except (OSError, psutil.Error) as exc:
            logger.warning(
                "could not record the owner of %s (%s); the orphan sweep keeps it for 7 days",
                self._codex_home_dir,
                exc,
            )
        # The runner grants only this session's skills directory to its tools.
        # Keep its inode stable so cached sandbox mounts survive worker restarts.
        if self._skills_dir is None:
            self._owned_skills_dir = SkillStagingDirectory(CODEX_SKILLS_PREFIX)
            self._skills_dir = Path(self._owned_skills_dir.name)
        self._skills_dir = prepare_codex_skills_dir(self._skills_dir)
        try:
            link_codex_skills_dir(self._codex_home_dir / "skills", self._skills_dir)
        except OSError as exc:
            # Skills are then copied into the home itself: still discoverable,
            # but outside the session's grant, so restricted reads can't open them.
            logger.warning(
                "could not link %s to the session skills directory (%s); sandboxed "
                "tools with restricted reads cannot open this session's skills",
                self._codex_home_dir / "skills",
                exc,
            )
        brokered_gateway = self._env.get(BROKERED_CODEX_ENV) == "1"
        populate_codex_skills_from_bundle(
            self._codex_home_dir,
            self._bundle_dir,
            self._skills_filter,
            copy_skills=True,
            include_host_skills=not brokered_gateway,
        )
        # Subscription sessions bridge host auth and provider config into the
        # temp home. Brokered sessions use only generated provider config.
        config_source = _codex_home_config_source_from_env()
        # When the runner advertises a subagent-routing endpoint, the user's
        # hooks.json is merged into a generated file registering the routing
        # hooks instead of being symlinked in untouched. Only an auto-harness
        # Smart Routing session gets that endpoint, so a plain or pinned session
        # keeps the symlink — and with it mid-session edits to the user's file.
        router_bridge_dir = None if brokered_gateway else codex_router_bridge_dir(self._env)
        codex_version = None
        try:
            if router_bridge_dir is not None or (
                not brokered_gateway
                and os.name in {"posix", "nt"}
                and await asyncio.to_thread(
                    lambda: detect_git_root(Path(self._cwd or os.getcwd()).resolve()) is not None
                )
            ):
                codex_version = (
                    await _codex_cli_version(self._codex_path, env=self._env)
                    if CODEX_RUNTIME_BIN_ENV in self._env
                    else await _codex_cli_version(self._codex_path)
                )
                if os.name == "nt" and codex_version is None:
                    logger.warning(
                        "Codex Windows workspace permission profile disabled: "
                        "Codex version is unavailable"
                    )
        except Exception:
            logger.warning("Failed to probe Codex permission profile support", exc_info=True)
        if router_bridge_dir is not None:
            # Older CLIs keep the symlinked home without routing hooks.
            skip_reason = codex_routing_hook_skip_reason(codex_version)
            if skip_reason is not None:
                logger.warning("%s", skip_reason)
                router_bridge_dir = None
        sandbox_requested = self._os_env_spec is not None and (
            self._os_env_spec.sandbox is None or self._os_env_spec.sandbox.type != "none"
        )
        with harness_sandbox_preparation() if sandbox_requested else nullcontext():
            process_cwd = Path(self._cwd or os.getcwd()).resolve(strict=False)
        # Off the loop: this copies/symlinks a home AND (on the routing path)
        # shells out to ``codex debug models`` with a 10s timeout. Run inline it
        # stalled every other session sharing this event loop for that long.
        await asyncio.to_thread(
            _populate_codex_home_config,
            self._codex_home_dir,
            config_source,
            minimal_config=True if self._signer is not None or brokered_gateway else None,
            inject_hooks=router_bridge_dir is not None,
            extend_model_catalog=(
                not brokered_gateway and codex_extended_catalog_requested(self._env)
            ),
            include_credentials=self._signer is None and not brokered_gateway,
            require_native_tools_disabled=brokered_gateway,
            catalog_config_overrides=self._codex_config_overrides,
            runtime_bin=self._env.get(CODEX_RUNTIME_BIN_ENV),
            required_brokered_probe=(
                (
                    self._codex_path,
                    process_cwd,
                    self._os_env_spec,
                )
                if (self._signer is not None or brokered_gateway) and self._os_env_spec is not None
                else None
            ),
        )
        if self._signer is not None or brokered_gateway:
            # The signer replaces gateway attribution from its own launch metadata.
            self._codex_config_overrides = materialize_codex_provider_config(
                self._codex_home_dir,
                self._codex_config_overrides,
                retry_policy=self._retry_policy,
            )
            self._codex_config_overrides.extend(
                [
                    f"sqlite_home={json.dumps(str(self._codex_home_dir))}",
                    "features.memories=false",
                ]
            )
        elif self._pinned_model is not None:
            await asyncio.to_thread(
                _pin_sdk_config_model, self._codex_home_dir / "config.toml", self._pinned_model
            )
        if router_bridge_dir is not None:
            write_codex_router_hooks_file(
                self._codex_home_dir,
                router_bridge_dir,
                session_id=codex_router_session_id(self._env),
                user_hooks_source=config_source / _CODEX_HOOKS_FILENAME,
            )
        self._workspace_profile = None
        self._workspace_profile_cwd = None
        if os.name in {"posix", "nt"} and codex_version is not None:
            config_path = self._codex_home_dir / "config.toml"

            def build_profile() -> tuple[Path, CodexWorkspaceProfile | None]:
                workspace = Path(self._cwd or os.getcwd()).resolve()
                private_config = (
                    tomllib.loads(config_path.read_text()) if config_path.exists() else {}
                )
                return workspace, codex_workspace_profile(
                    workspace,
                    private_config=private_config,
                    server_overrides=self._codex_config_overrides,
                    launch_args=(),
                    codex_version=codex_version,
                    windows_sdk=os.name == "nt",
                    workspace_write_stance=(
                        _sandbox_mode(self._os_env_spec) == "workspace-write"
                        or any(
                            policy[2] == "workspaceWrite"
                            for policy in CODEX_SDK_TURN_POLICIES.values()
                        )
                    ),
                )

            try:
                self._workspace_profile_cwd, self._workspace_profile = await asyncio.to_thread(
                    build_profile
                )
            except Exception:
                logger.warning("Failed to build Codex workspace permission profile", exc_info=True)
        # Override CODEX_HOME so Codex stores its data (including conversation
        # history) in a private temp directory rather than the user's ~/.codex/.
        # This prevents subagent sessions from polluting the user's Codex history.
        proc_env = {**self._env, "CODEX_HOME": str(self._codex_home_dir)}
        # An inherited value names the parent's server, not this session's.
        strip_codex_agent_pid_env(proc_env)
        if self._signer is not None or brokered_gateway:
            # Newer Codex builds keep some SQLite stores relative to HOME even
            # when CODEX_HOME is set. Keep those stores inside the same private,
            # sandbox-writable session directory and away from host ~/.codex.
            proc_env["HOME"] = str(self._codex_home_dir)
            proc_env["CFFIXED_USER_HOME"] = str(self._codex_home_dir)
            proc_env["CODEX_SQLITE_HOME"] = str(self._codex_home_dir)
        if brokered_gateway:
            for name in ("TMPDIR", "TMP", "TEMP"):
                proc_env[name] = str(self._codex_home_dir)
        try:
            # Active egress rules start a parent-side proxy and wait for its
            # thread readiness. Keep that bounded synchronous setup off the
            # shared executor loop, just like CODEX_HOME population above.
            prepare_task = asyncio.create_task(
                asyncio.to_thread(
                    prepare_codex_worker,
                    codex_path=self._codex_path,
                    cwd=process_cwd,
                    codex_home=self._codex_home_dir,
                    skills_dir=self._skills_dir,
                    os_env=self._os_env_spec,
                    spawn_env_names=list(proc_env),
                    signer_readiness=self._signer_readiness,
                    worker_env=proc_env,
                )
            )
            self._worker_prepare_task = prepare_task
            worker_launch = await asyncio.shield(prepare_task)
            if self._worker_prepare_task is prepare_task:
                self._worker_prepare_task = None
            if self._closing:
                await asyncio.to_thread(worker_launch.close)
                raise RuntimeError("Codex session closed during worker preparation")
            self._worker_launch = worker_launch
            if self._signer is None and not brokered_gateway:
                from omnigent.harnesses.codex_native.app_server import (
                    prepare_codex_provider_config,
                )

                self._codex_config_overrides = await prepare_codex_provider_config(
                    self._codex_home_dir,
                    self._codex_config_overrides,
                    codex_path=worker_launch.launch_path,
                    cwd=process_cwd,
                    env=proc_env,
                    retry_policy=self._retry_policy,
                    client_surface=harness_client_surface(),
                    allow_discovery=worker_launch.allow_network,
                )
            from omnigent.mcp_disabled_servers import (
                RELAUNCH_WITHOUT_OVERRIDES_EVENT,
                plan_codex_launch,
            )

            mcp_plan = plan_codex_launch(
                self._codex_config_overrides,
                executor="codex",
                active_harnesses=self._mcp_active_harnesses,
                codex_home=self._codex_home_dir,
                cwd=process_cwd,
            )
            try:
                initialized, connection = await self._spawn_and_initialize(
                    mcp_plan.config_overrides, proc_env
                )
            except Exception:
                fallback = mcp_plan.overrides_after_early_exit()
                if (
                    fallback is None
                    or self._proc is None
                    or not await subprocess_exited(self._proc)
                ):
                    raise
                logger.warning(RELAUNCH_WITHOUT_OVERRIDES_EVENT)
                await self._discard_early_exit_worker()
                initialized, connection = await self._spawn_and_initialize(fallback, proc_env)
            proc, stdin, reader = connection
            # Tool processes report session liveness with the native server's
            # pid: the spawned shim can exit while the server lives on.
            if not (self._worker_launch.sandboxed and IS_LINUX):
                self._agent_pid = await asyncio.to_thread(
                    _proc.native_server_pid, proc.pid, "app-server"
                )
            user_agent = initialized.get("result", {}).get("userAgent")
            version = (
                re.match(r"^[^/\s]+/(\d+)\.(\d+)\.(\d+)", user_agent)
                if isinstance(user_agent, str)
                else None
            )
            self._supports_direct_tool_namespaces = version is not None and tuple(
                int(part) for part in version.groups()
            ) >= (0, 142, 0)
            self._containment_confirmed = self._worker_launch.sandboxed
            self._started = True
            if (
                self._resident_connection_generation == generation
                and self._proc is proc
                and self._reader_task is reader
                and proc.stdin is stdin
                and stdin is not None
                and self._loop is loop
            ):
                self._resident_established_connection = (generation, proc, stdin, reader, loop)
            if self._signer is None and not codex_minimal_config_requested():
                from omnigent.harnesses.codex_native.app_server import inherit_codex_hook_approvals

                try:
                    await inherit_codex_hook_approvals(
                        self._request,
                        cwd=self._cwd or os.getcwd(),
                        source_home=config_source,
                        private_home=self._codex_home_dir,
                    )
                except Exception:
                    logger.warning("Codex user hook approval inheritance failed", exc_info=True)
            if router_bridge_dir is not None:
                # App-server threads run persisted-trusted hooks only, so the
                # routing hooks need the trust handshake to be enforced.
                # Imported here: the app-server module imports this one.
                from omnigent.harnesses.codex_native.app_server import trust_codex_router_hooks

                try:
                    await trust_codex_router_hooks(self._request, cwd=self._cwd or os.getcwd())
                except (OSError, RuntimeError, ValueError, TypeError, subprocess.SubprocessError):
                    logger.warning(
                        "codex subagent-routing hook trust failed; "
                        "routing will not be enforced for this session",
                        exc_info=True,
                    )
        except BaseException:
            await self.close()
            raise

    async def _spawn_and_initialize(
        self, overrides: Sequence[str], proc_env: dict[str, str]
    ) -> tuple[
        CodexMessage,
        tuple[asyncio.subprocess.Process, asyncio.StreamWriter | None, asyncio.Task[None]],
    ]:
        """Spawn the prepared worker and complete its initialize handshake."""
        assert self._worker_launch is not None
        self._recent_stderr.clear()
        self._certificate_failure = None
        self._saw_connection_retry = False
        self._pending_fatal_gateway_error = None
        self._saw_retries_exhausted = False
        self._fatal_gateway_error = None
        worker_argv, shim_env = windows_launch_spec(self._worker_launch.launch_path)
        merged_env = merge_shim_env(proc_env, shim_env)
        if merged_env is not None:
            proc_env = merged_env
        argv = [*worker_argv, "app-server"]
        for override in overrides:
            argv.extend(["-c", override])
        if self._workspace_profile is not None:
            for override in self._workspace_profile.config_overrides:
                argv.extend(["-c", override])
        spawn_argv = argv
        pass_fds: tuple[int, ...] = ()
        liveness_read_fd: int | None = None
        await self._require_live_signer()
        if self._worker_launch.sandboxed and os.name == "posix":
            liveness_read_fd, self._worker_liveness_fd = os.pipe()
            os.set_inheritable(liveness_read_fd, True)
            spawn_argv = [
                sys.executable,
                str(Path(__file__).with_name("_liveness_exec.py")),
                "--liveness-fd",
                str(liveness_read_fd),
                *argv,
            ]
            pass_fds = (liveness_read_fd,)
        try:
            spawn_task = asyncio.create_task(
                _create_subprocess_exec(
                    *spawn_argv,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    env=proc_env,
                    pass_fds=pass_fds,
                    **_proc.spawn_kwargs(),
                    cwd=self._cwd or os.getcwd(),
                )
            )
            self._worker_spawn_task = spawn_task
            proc = await asyncio.shield(spawn_task)
            self._proc = proc
            if self._worker_spawn_task is spawn_task:
                self._worker_spawn_task = None
            _proc.remember_process_group(self._proc)
            _proc.refresh_process_tree(self._proc)
            if self._closing:
                raise RuntimeError("Codex session closed during worker spawn")
            await self._require_live_signer()
        finally:
            if liveness_read_fd is not None:
                os.close(liveness_read_fd)
        self._reader_task = reader = asyncio.create_task(self._reader_loop())
        stdin = proc.stdin
        self._stderr_task = asyncio.create_task(self._stderr_loop())
        self._worker_census_wake = asyncio.Event()
        self._worker_census_task = asyncio.create_task(self._refresh_worker_census())
        initialized = await self._request(
            "initialize",
            {
                "clientInfo": {
                    "name": "omnigent",
                    "version": "0.1",
                },
                "capabilities": {
                    "experimentalApi": True,
                },
            },
        )
        return initialized, (proc, stdin, reader)

    async def _discard_early_exit_worker(self) -> None:
        """Reap a pre-initialize worker while retaining its prepared sandbox and signer."""
        self._close_worker_liveness()
        proc = self._proc
        if proc is not None:
            reaped = await terminate_subprocess(
                proc,
                terminate_timeout=_WORKER_SHUTDOWN_TIMEOUT_SECONDS,
                kill_timeout=1,
                label="Codex app-server",
                terminate_tree=_terminate_process_tree,
                kill_tree=_kill_process_tree,
            )
            if not reaped:
                raise RuntimeError("Codex early-exit worker could not be reaped")
        tasks = [
            task
            for task in (self._reader_task, self._stderr_task, self._worker_census_task)
            if task is not None
        ]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for future in self._pending_requests.values():
            if not future.done():
                future.cancel()
        self._pending_requests.clear()
        if proc is not None:
            close_subprocess_transport(proc)
        self._proc = None
        self._transport_error = None
        self._events = asyncio.Queue()

    async def close(self) -> None:
        self._helper_stopping = True
        self._parent_turn_open = False
        self._mark_contexts("closing")
        self._resident_connection_generation += 1
        self._resident_established_connection = None
        self._resident_thread_started_revision = None
        self._closing = True
        current_loop = asyncio.get_running_loop()
        if self._loop is not None and self._loop is not current_loop:
            self._close_cross_loop()
            self._mark_contexts("unknown")
            return

        task = self._cleanup_task
        if task is None or task.done():
            task = asyncio.create_task(self._close_same_loop())
            self._cleanup_task = task
        cancelled = False
        while True:
            try:
                await asyncio.shield(task)
                break
            except asyncio.CancelledError:
                # Mandatory cleanup owns bounded awaits. Preserve cancellation,
                # but only deliver it after the worker and signer are contained.
                cancelled = True
                if task.done():
                    break
        if task.done():
            # Propagate a cleanup bug to the caller; resource-specific expected
            # failures are handled inside _close_same_loop so siblings still run.
            task.result()
        self._mark_contexts("unknown")
        if cancelled:
            raise asyncio.CancelledError

    @property
    def cleaned(self) -> bool:
        """Whether all session-owned resources completed bounded cleanup."""
        return self._cleaned

    async def _close_same_loop(self) -> None:
        self._resident_established_connection = None
        self._resident_thread_started_revision = None
        self._closing = True
        self._cleaned = False
        cleanup_complete = True
        proc = self._proc
        worker_reaped = proc is None
        readers_done = True
        signer_close_task = asyncio.create_task(self._close_signer())
        try:
            await self._cancel_helper_requests()
            # Closing this descriptor first also activates the independent
            # parent-death wrapper while direct process teardown proceeds.
            self._close_worker_liveness()

            prepare_task = self._worker_prepare_task
            if prepare_task is not None:
                done, _pending = await asyncio.wait(
                    {prepare_task},
                    timeout=_WORKER_PREPARE_CLEANUP_TIMEOUT_SECONDS,
                )
                if done:
                    self._worker_prepare_task = None
                    try:
                        prepared_launch = prepare_task.result()
                    except BaseException:  # noqa: BLE001 - start owns task failure
                        prepared_launch = None
                    if prepared_launch is not None and self._worker_launch is None:
                        self._worker_launch = prepared_launch
                else:
                    cleanup_complete = False

            spawn_task = self._worker_spawn_task
            if spawn_task is not None:
                done, _pending = await asyncio.wait(
                    {spawn_task},
                    timeout=_WORKER_SPAWN_CLEANUP_TIMEOUT_SECONDS,
                )
                if done:
                    self._worker_spawn_task = None
                    try:
                        spawned_proc = spawn_task.result()
                    except BaseException:  # noqa: BLE001 - start owns task failure
                        spawned_proc = None
                    if spawned_proc is not None and self._proc is None:
                        self._proc = spawned_proc
                        _proc.remember_process_group(spawned_proc)
                else:
                    cleanup_complete = False

            proc = self._proc
            if proc is not None:
                try:
                    reaped = await terminate_subprocess(
                        proc,
                        terminate_timeout=_WORKER_SHUTDOWN_TIMEOUT_SECONDS,
                        kill_timeout=1,
                        label="Codex app-server",
                        terminate_tree=_terminate_process_tree,
                        kill_tree=_kill_process_tree,
                    )
                except (OSError, RuntimeError, ValueError, TypeError, subprocess.SubprocessError):
                    logger.warning("Codex worker cleanup failed", exc_info=True)
                    reaped = False
                if not reaped:
                    cleanup_complete = False
                worker_reaped = reaped

            stdin = proc.stdin if proc is not None else None
            if stdin is not None:
                with suppress(Exception):
                    stdin.close()
                with suppress(Exception):
                    await asyncio.wait_for(stdin.wait_closed(), timeout=1)

            _proc.refresh_process_tree(proc)
            tasks = [
                task
                for task in (
                    self._reader_task,
                    self._stderr_task,
                    self._worker_census_task,
                )
                if task is not None and task is not asyncio.current_task()
            ]
            tasks.extend(self._helper_control_tasks | self._helper_tasks)
            for task in tasks:
                task.cancel()
            pending: set[asyncio.Task[None]] = set()
            if tasks:
                _done, pending = await asyncio.wait(tasks, timeout=1)
                for task in pending:
                    task.cancel()
                if pending:
                    cleanup_complete = False
                    readers_done = False

            for future in self._pending_requests.values():
                if not future.done():
                    future.cancel()
            self._pending_requests.clear()
            if proc is not None:
                close_subprocess_transport(proc)

            # Signer invalidation runs concurrently with worker teardown so a
            # slow graceful signer shutdown cannot delay worker containment.
            with suppress(Exception):
                await asyncio.wait_for(
                    asyncio.shield(signer_close_task),
                    timeout=_SIGNER_CLOSE_TIMEOUT_SECONDS,
                )
            if not signer_close_task.done() or self._signer is not None:
                cleanup_complete = False

            launch = self._worker_launch
            self._containment_confirmed = False
            if launch is not None:
                launch_close_task = self._worker_launch_close_task
                if launch_close_task is None:
                    launch_close_task = asyncio.create_task(asyncio.to_thread(launch.close))
                    self._worker_launch_close_task = launch_close_task
                done, _pending = await asyncio.wait(
                    {launch_close_task},
                    timeout=_WORKER_LAUNCH_CLEANUP_TIMEOUT_SECONDS,
                )
                if done:
                    self._worker_launch_close_task = None
                    try:
                        launch_close_task.result()
                    except (
                        OSError,
                        RuntimeError,
                        ValueError,
                        TypeError,
                        subprocess.SubprocessError,
                    ):
                        logger.warning("Codex worker launch cleanup failed", exc_info=True)
                        cleanup_complete = False
                    else:
                        self._worker_launch = None
                else:
                    cleanup_complete = False
        finally:
            if not signer_close_task.done():
                signer_close_task.cancel()
                done, _pending = await asyncio.wait({signer_close_task}, timeout=1)
                if not done:
                    cleanup_complete = False
            if proc is not None:
                _kill_process_tree(proc)
                close_subprocess_transport(proc)
            self._started = False
            self.thread_id = None
            self._agent_pid = None
            self.active_turn_id = None
            self._recent_events.clear()
            if worker_reaped:
                self._proc = None
            if readers_done:
                self._reader_task = None
                self._stderr_task = None
                self._worker_census_task = None
            if cleanup_complete:
                self._loop = None
                self._cleanup_process_cwd()
                self._closing = False
                self._cleaned = True
            else:
                # Retain ownership so close_session does not evict this state
                # and a later close can retry the bounded cleanup.
                self._closing = True
                self._cleaned = False

    def _close_cross_loop(self) -> None:
        """Synchronous safety path used after the owning loop changed/died."""
        self._resident_established_connection = None
        self._resident_thread_started_revision = None
        self._closing = True
        self._close_worker_liveness()
        proc = self._proc
        if proc is not None:
            _terminate_process_tree(proc)
            _kill_process_tree(proc)
            close_subprocess_transport(proc)
        signer = self._signer
        signer_proc = getattr(signer, "_proc", None)
        if signer_proc is not None:
            _kill_process_tree(signer_proc)
            close_subprocess_transport(signer_proc)
        owner_loop = self._loop
        tasks = [
            self._signer_watch_task,
            self._worker_census_task,
            *self._helper_tasks,
            *self._helper_control_tasks,
        ]
        self._signer_watch_task = None
        for task in tasks:
            if task is not None:
                if owner_loop is not None and owner_loop.is_running():
                    owner_loop.call_soon_threadsafe(task.cancel)
                else:
                    task.cancel()
        for future in self._pending_requests.values():
            if not future.done():
                future.cancel()
        self._pending_requests.clear()
        self._started = False
        self.thread_id = None
        self._agent_pid = None
        self.active_turn_id = None
        self._recent_events.clear()
        self._cleanup_worker_launch()
        self._cleanup_process_cwd()
        async_work_pending = any(
            task is not None and not task.done()
            for task in (
                self._cleanup_task,
                self._worker_prepare_task,
                self._worker_spawn_task,
                self._worker_launch_close_task,
            )
        )
        # Signals and transport closure are the only safe operations after an
        # event-loop handoff. Do not claim that wait/reap completed.
        self._cleaned = proc is None and signer is None and not async_work_pending
        self._closing = not self._cleaned
        if self._cleaned:
            self._reader_task = None
            self._stderr_task = None
            self._worker_census_task = None
            self._loop = None
            self._signer_readiness = None
            self._signer_exited = False

    def _worker_census_active(self) -> bool:
        """Whether startup, a turn, keep-warm ping, or a helper may be spawning descendants."""
        return bool(
            not self._started
            or self._parent_turn_open
            or self.active_turn_id is not None
            or self._helper_tasks
            or self._helper_turns
            or self.keep_warm_busy
            or self._keep_warm_queues
        )

    def _wake_worker_census(self) -> None:
        """Record an activity transition and wake any idle census sleep."""
        self._worker_census_activity_seq += 1
        wake = self._worker_census_wake
        if wake is not None:
            wake.set()

    async def _refresh_worker_census(self) -> None:
        """Pin descendants at 0.1 s while active and 1.0 s while idle until worker exit."""
        proc = self._proc
        if proc is None:
            return
        wake = self._worker_census_wake
        if wake is None:
            wake = asyncio.Event()
            self._worker_census_wake = wake
        startup_until = time.monotonic() + _WORKER_CENSUS_STARTUP_WINDOW_SECONDS
        while self._proc is proc and proc.returncode is None:
            observed_seq = self._worker_census_activity_seq
            _proc.refresh_process_tree(proc)
            if self._proc is not proc or proc.returncode is not None:
                break
            await asyncio.sleep(_WORKER_CENSUS_ACTIVE_INTERVAL_SECONDS)
            if self._proc is not proc or proc.returncode is not None:
                break
            if (
                self._worker_census_active()
                or self._worker_census_activity_seq != observed_seq
                or time.monotonic() < startup_until
            ):
                continue
            idle_remaining = (
                _WORKER_CENSUS_IDLE_INTERVAL_SECONDS - _WORKER_CENSUS_ACTIVE_INTERVAL_SECONDS
            )
            if idle_remaining <= 0.0:
                continue
            wake.clear()
            wake_task = asyncio.create_task(wake.wait())
            sleep_task = asyncio.create_task(asyncio.sleep(idle_remaining))
            try:
                _done, pending = await asyncio.wait(
                    {wake_task, sleep_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for task in pending:
                    task.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)
            except BaseException:
                for task in (wake_task, sleep_task):
                    if not task.done():
                        task.cancel()
                await asyncio.gather(wake_task, sleep_task, return_exceptions=True)
                raise

    async def _watch_signer(self) -> None:
        signer = self._signer
        if signer is None:
            return
        try:
            await signer.wait()
        except asyncio.CancelledError:
            raise
        except (OSError, RuntimeError, ValueError, TypeError, subprocess.SubprocessError):
            logger.debug("model signer watcher failed", exc_info=True)
        self._signer_exited = True
        if not self._closing and self._proc is not None:
            # Single-owner cleanup: do not race close() with a second
            # terminate/wait/kill sequence over mutable self._proc.
            self._closing = True
            task = self._cleanup_task
            if task is None or task.done():
                task = asyncio.create_task(self._close_same_loop())
                self._cleanup_task = task
            await asyncio.shield(task)

    async def _require_live_signer(self) -> None:
        """Fail startup if the signer exited before or during worker spawn."""
        if self._signer is None:
            return
        # Give a signer wait task whose process has already exited a chance to
        # publish that state before crossing the worker-spawn boundary.
        await asyncio.sleep(0)
        task = self._signer_watch_task
        if self._signer_exited or (task is not None and task.done()):
            raise SignerStartError("model signer exited during worker startup")

    async def _close_signer(self) -> None:
        signer = self._signer
        if signer is not None:
            try:
                await signer.close()
            except asyncio.CancelledError:
                raise
            except (OSError, RuntimeError, ValueError, TypeError, subprocess.SubprocessError):
                logger.warning("model signer close failed", exc_info=True)
            else:
                if self._signer is signer:
                    self._signer = None
        task = self._signer_watch_task
        self._signer_watch_task = None
        if task is not None and task is not asyncio.current_task() and not self._signer_exited:
            task.cancel()
            await asyncio.wait({task}, timeout=1)
        self._signer_readiness = None
        self._signer_exited = False

    def _cleanup_worker_launch(self) -> None:
        launch = self._worker_launch
        self._worker_launch = None
        self._containment_confirmed = False
        if launch is not None:
            launch.close()

    def _cleanup_process_cwd(self) -> None:
        if self._codex_home_dir is not None:
            from omnigent.usage_export.runtime import capture_codex_home

            if self._usage_session_id is not None:
                capture_codex_home(
                    self._codex_home_dir,
                    self._usage_session_id,
                    "codex-sdk",
                    self.thread_id,
                    final=True,
                )
            try:
                current = self._codex_home_dir.lstat()
                identity = (current.st_dev, current.st_ino)
                if stat.S_ISDIR(current.st_mode) and identity == self._codex_home_identity:
                    remove_codex_home(self._codex_home_dir)
            except OSError:
                pass
            self._codex_home_dir = None
            self._codex_home_identity = None
        if self._owned_skills_dir is not None:
            self._owned_skills_dir.cleanup()
            self._owned_skills_dir = None
            self._skills_dir = None

    def _close_worker_liveness(self) -> None:
        fd = self._worker_liveness_fd
        self._worker_liveness_fd = None
        if fd is not None:
            with suppress(OSError):
                os.close(fd)

    def _record_event(self, message: CodexMessage) -> None:
        self._recent_events.append(message)
        if len(self._recent_events) > 20:
            self._recent_events.pop(0)

    def _read_context_metadata(self) -> tuple[dict[str, object], dict[str, dict[str, object]]]:
        """Use this worker's CLI catalog and private config, never the server estimate."""
        if self._codex_home_dir is None:
            return {}, {}
        try:
            config = tomllib.loads(
                (self._codex_home_dir / "config.toml").read_text(encoding="utf-8")
            )
            for override in self._codex_config_overrides:
                if override.split("=", 1)[0].strip() in {
                    "model_context_window",
                    "model_auto_compact_token_limit",
                    "model_auto_compact_token_limit_scope",
                    "model_post_turn_compact_threshold_percent",
                    "features.async_compaction",
                    "features.token_budget",
                }:
                    for key, value in tomllib.loads(override).items():
                        if isinstance(config.get(key), dict) and isinstance(value, dict):
                            config[key].update(value)
                        else:
                            config[key] = value
            catalog = read_codex_model_catalog(self._codex_path, self._codex_home_dir)
        except (OSError, ValueError):
            return {}, {}
        models = catalog.get("models") if catalog else None
        return config, {
            entry["slug"]: entry
            for entry in models or []
            if isinstance(entry, dict) and isinstance(entry.get("slug"), str)
        }

    async def _ensure_context_metadata(self, params: object) -> None:
        if self._usage_context_metadata_loaded:
            return
        usage = params.get("tokenUsage") if isinstance(params, dict) else None
        window = usage.get("modelContextWindow") if isinstance(usage, dict) else None
        if type(window) is not int or window <= 0:
            return
        self._usage_context_config, self._usage_context_models = await asyncio.to_thread(
            self._read_context_metadata
        )
        self._usage_context_metadata_loaded = True

    def _observe_token_usage(self, params: object, model: str | None) -> None:
        model = model or self._thread_model
        total_raw = _extract_codex_thread_total_usage(params)
        if total_raw is not None:
            self._thread_usage_total_raw = total_raw
            self._last_turn_usage = _codex_turn_usage_from_totals(
                total_raw, self._thread_usage_baseline_raw, model
            )
        else:
            # No cumulative breakdown — fall back to the newest
            # request's ``last`` (under-reports multi-request turns).
            self._last_turn_usage = _extract_codex_last_turn_usage(params, model)
        # context_tokens is window fill: a snapshot of the latest
        # request from ``last``, carried alongside the billing
        # figures so the occupancy meter reads it rather than the
        # summable ``total_tokens``.
        if self._last_turn_usage is not None:
            context_tokens = _extract_codex_context_tokens(params)
            if context_tokens is not None:
                self._last_turn_usage["context_tokens"] = context_tokens
            token_usage = params.get("tokenUsage") if isinstance(params, dict) else None
            window = (
                token_usage.get("modelContextWindow") if isinstance(token_usage, dict) else None
            )
            if isinstance(window, int) and not isinstance(window, bool) and window > 0:
                self._last_turn_usage["context_window"] = window
                self._last_turn_usage["context_model"] = (
                    model
                    if model == self._thread_model or model in self._usage_context_models
                    else None
                )
                entry = self._usage_context_models.get(model or "")
                self._last_turn_usage["auto_compact_token_limit"] = (
                    codex_auto_compact_token_limit(
                        self._usage_context_config, entry, effective_context_window=window
                    )
                    if entry is not None
                    else None
                )

    def _consume_turn_usage(self) -> dict[str, object] | None:
        """Return the finished turn's usage and advance the thread baseline
        so the next turn's delta excludes everything reported so far."""
        usage = self._last_turn_usage
        self._last_turn_usage = None
        if self._thread_usage_total_raw is not None:
            self._thread_usage_baseline_raw = self._thread_usage_total_raw
        return usage

    def _format_recent_events(self) -> list[CodexParams]:
        formatted: list[CodexParams] = []
        for message in self._recent_events[-8:]:
            params = message.get("params")
            item = params.get("item") if isinstance(params, dict) else None
            item_payload: CodexParams = item if isinstance(item, dict) else {}
            formatted.append(
                {
                    "method": message.get("method"),
                    "turnId": params.get("turnId") if isinstance(params, dict) else None,
                    "itemType": item_payload.get("type"),
                    "itemPhase": item_payload.get("phase"),
                    "itemId": item_payload.get("id"),
                    "callId": params.get("callId") if isinstance(params, dict) else None,
                    "tool": params.get("tool") if isinstance(params, dict) else None,
                }
            )
        return formatted

    async def _answer_server_request(
        self,
        message: CodexMessage,
        active_turn_id: str | None,
        *,
        helper_thread_id: str | None = None,
    ) -> bool:
        if "id" not in message or "method" not in message or message["method"] == "item/tool/call":
            return False

        from omnigent.server.routes._codex_elicitation import (
            _CODEX_ELICITATION_ADAPTERS,
            parse_codex_elicitation_request,
        )
        from omnigent.server.schemas import ElicitationResult

        request_id = message["id"]
        method = message["method"]
        if not isinstance(method, str) or method not in _CODEX_ELICITATION_ADAPTERS:
            await self._send_error(
                request_id, -32601, f"Unsupported Codex elicitation request method: {method!r}"
            )
            return True
        try:
            request = parse_codex_elicitation_request(message)
        except Exception as exc:  # noqa: BLE001 — malformed requests still need a reply
            await self._send_error(request_id, -32602, str(exc))
            return True

        request_turn_id = request.codex_params.get("turnId")
        helper_admitted = helper_thread_id is not None and self._admit_helper_request(
            helper_thread_id
        )
        if self._raw_elicitation_handler is None or (
            not helper_admitted
            and (
                active_turn_id is None
                or self.active_turn_id is None
                or (isinstance(request_turn_id, str) and request_turn_id != active_turn_id)
            )
        ):
            result = ElicitationResult(action="decline")
        else:
            try:
                result = await self._raw_elicitation_handler(request.params)
            except Exception as exc:  # noqa: BLE001 — handler failures need a reply
                await self._send_error(request_id, -32603, str(exc))
                return True
            if result is None:
                result = ElicitationResult(action="decline")
            if helper_thread_id is not None and not self._admit_helper_request(helper_thread_id):
                result = ElicitationResult(action="decline")
        try:
            payload = request.build_response(result)
        except Exception as exc:  # noqa: BLE001 — malformed verdicts need a reply
            await self._send_error(request_id, -32602, str(exc))
            return True
        await self._send_response(request.request_id, payload)
        return True

    async def _drain_turn_completed_tail(
        self,
        *,
        active_turn_id: str,
        message_buffers: dict[str, str],
        final_response: str,
    ) -> str:
        """Collect a trailing final-answer item that arrives after ``turn/completed``.

        Some Codex app-server turns emit ``turn/completed`` slightly before the
        terminal ``item/completed`` with ``phase="final_answer"``. Drain a
        short tail window so we don't lock in ``response=""`` when the final
        assistant item is still in flight.

        :param active_turn_id: The current turn id.
        :param message_buffers: Accumulated delta text keyed by item id.
        :param final_response: The response text accumulated so far.
        :returns: The best final response observed during the drain window.
        """
        deadline = time.monotonic() + _TURN_COMPLETED_DRAIN_SECONDS
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return final_response
            try:
                message = await asyncio.wait_for(self._events.get(), timeout=remaining)
            except TimeoutError:
                return final_response
            if isinstance(message, HarnessTransportClosedError):
                # A completed turn remains successful when its process exits.
                return final_response
            self._record_event(message)
            if await self._answer_server_request(message, None):
                continue
            params = message.get("params", {})
            if not isinstance(params, dict):
                continue
            event_turn_id = params.get("turnId")
            if (
                isinstance(event_turn_id, str)
                and event_turn_id
                and event_turn_id != active_turn_id
            ):
                continue
            if message.get("method") == "item/agentMessage/delta":
                item_id = params.get("itemId")
                delta = params.get("delta")
                if isinstance(item_id, str) and isinstance(delta, str) and delta:
                    prior = message_buffers.get(item_id, "")
                    message_buffers[item_id] = f"{prior}{delta}"
                    if not final_response:
                        final_response = message_buffers[item_id]
                continue
            if message.get("method") != "item/completed":
                continue
            item = params.get("item", {})
            if not isinstance(item, dict) or item.get("type") != "agentMessage":
                continue
            phase, completed_text = _completed_agent_message_text(item, message_buffers)
            if phase == "commentary":
                item_id = item.get("id")
                if isinstance(item_id, str):
                    message_buffers.pop(item_id, None)
                continue
            if phase == "final_answer" or phase is None:
                final_response = completed_text
            if phase == "final_answer":
                return final_response

    async def _resolve_default_effort(self) -> str:
        """Resolve the thread's original configured or model-default effort."""
        if self._default_effort is not None:
            return self._default_effort
        # Null is a no-op for both settings/update and legacy turn/start.
        # Resolve an explicit value without replacing the thread or its history.
        if self._thread_model is not None:
            params: CodexParams = {"includeHidden": True}
            seen_cursors: set[str] = set()
            while True:
                response = await self._request("model/list", params.copy())
                result = response.get("result", {})
                for entry in result.get("data", []):
                    if entry.get("model") == self._thread_model:
                        effort = entry.get("defaultReasoningEffort")
                        if isinstance(effort, str) and effort:
                            self._default_effort = effort
                            return effort
                cursor = result.get("nextCursor")
                if not isinstance(cursor, str) or not cursor or cursor in seen_cursors:
                    break
                seen_cursors.add(cursor)
                params["cursor"] = cursor
        raise RuntimeError(
            f"Cannot restore Codex default reasoning effort for {self._thread_model!r}: "
            "the app-server did not provide a default. Select an explicit effort or "
            "start a new session."
        )

    async def _drain_final_answer_tail(self, *, active_turn_id: str, model: str | None) -> None:
        """Drain the events Codex emits after the final-answer item.

        Real app-server turns emit ``thread/tokenUsage/updated`` and
        ``turn/completed`` only after the terminal ``item/completed`` with
        ``phase="final_answer"``; drain a short tail window so the turn's
        usage is captured before ``TurnComplete`` is yielded.

        :param active_turn_id: The turn id whose tail is being drained.
        :param model: The resolved model, stamped into captured usage.
        """
        deadline = time.monotonic() + _TURN_COMPLETED_DRAIN_SECONDS
        # Server requests are not answered here: replying writes to stdin
        # without a timeout and could stall the bounded drain. They go back on
        # the queue, where the next turn's start-of-turn purge keeps them.
        set_aside: list[CodexMessage | HarnessTransportClosedError] = []
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return
                try:
                    message = await asyncio.wait_for(self._events.get(), timeout=remaining)
                except TimeoutError:
                    return
                if isinstance(message, HarnessTransportClosedError):
                    # Re-queue so the next turn still observes the closed transport.
                    set_aside.append(message)
                    return
                self._record_event(message)
                if "id" in message and "method" in message:
                    set_aside.append(message)
                    continue
                params = message.get("params", {})
                if not isinstance(params, dict):
                    continue
                event_turn_id = params.get("turnId")
                if (
                    isinstance(event_turn_id, str)
                    and event_turn_id
                    and event_turn_id != active_turn_id
                ):
                    continue
                method = message.get("method")
                if method == "thread/tokenUsage/updated":
                    await self._ensure_context_metadata(params)
                    self._observe_token_usage(params, model)
                    continue
                if method in ("turn/completed", "turn/failed", "error"):
                    turn = params.get("turn", {})
                    raw_ended_turn_id = turn.get("id") if isinstance(turn, dict) else None
                    ended_turn_id: str | None = (
                        raw_ended_turn_id
                        if isinstance(raw_ended_turn_id, str) and raw_ended_turn_id
                        else None
                    )
                    if ended_turn_id is not None and ended_turn_id != active_turn_id:
                        continue
                    # The answer was already delivered; the tail adds nothing more.
                    return
        finally:
            for message in set_aside:
                self._events.put_nowait(message)

    async def run_turn(
        self,
        *,
        messages: list[Message],
        tools: list[ToolSpec],
        system_prompt: str,
        model: str | None,
        cwd: str,
        sandbox: str,
        reasoning_effort: str | None = None,
        approval_mode: str | None = None,
        service_tier: str | None = None,
    ) -> AsyncIterator[ExecutorEvent]:
        if self.thread_id is None and self._context_inventory is not None:
            self._context_inventory.begin(
                "thread/start",
                {},
                domain=self.resident_incarnation_id,
                current=lambda: False,
                execution_keys=(self._usage_session_id,) if self._usage_session_id else (),
                provenance="primary",
                reserved=True,
            )
        try:
            await self.start()
        except BaseException:
            self._mark_contexts("unknown")
            raise
        assert self._proc is not None
        approval_mode = approval_mode or self._requested_approval_mode
        if self._containment_confirmed:
            sandbox = "danger-full-access"

        self._native_progress_observed = self._reader_started_turn != self._reader_completed_turn

        # Fresh turn: forget any prior turn's gateway-error signals and clear
        # the shared watchdog slot so a resolved earlier failure can't be
        # misattributed to this turn.
        self._pending_fatal_gateway_error = None
        self._saw_retries_exhausted = False
        self._fatal_gateway_error = None
        self._saw_connection_retry = False
        native_forwarder_health.note_post_success()

        workspace_profile = self._workspace_profile
        if workspace_profile is not None:
            workspace = await asyncio.to_thread(
                lambda: Path(absolute_codex_path(cwd, Path(self._cwd or os.getcwd()))).resolve()
            )
            if workspace != self._workspace_profile_cwd:
                workspace_profile = None
        is_new_thread = self.thread_id is None
        if is_new_thread:
            params: CodexParams = {
                "approvalPolicy": "never",
                "cwd": cwd,
                "model": model,
                "sandbox": sandbox,
            }
            if workspace_profile is not None and sandbox == "workspace-write":
                params.pop("sandbox")
                params["permissions"] = workspace_profile.profile_id
            if self._thread_model_provider is not None:
                params["modelProvider"] = self._thread_model_provider
            if system_prompt:
                params["developerInstructions"] = system_prompt
            config: CodexParams = {}
            if tools:
                params["dynamicTools"] = _dynamic_tool_specs(tools)
            if tools or self._disable_native_tools:
                config["features.unified_exec"] = False
                if self._supports_direct_tool_namespaces:
                    # Code Mode flattens dynamic image results into strings.
                    config["features.code_mode.direct_only_tool_namespaces"] = ["functions"]
                if self._disable_native_tools:
                    config["features.shell_tool"] = False
            if self._agent_pid is not None:
                config[CODEX_AGENT_PID_CONFIG_KEY] = str(self._agent_pid)
            if session_id := self._env.get(PRIMARY_SESSION_ID_ENV_VAR):
                config[CODEX_PRIMARY_SESSION_ID_CONFIG_KEY] = session_id
            if config:
                params["config"] = config
            response = await self._request("thread/start", params)
            thread = response.get("result", {}).get("thread", {})
            raw_thread_id = thread.get("id")
            # The Codex App Server is required to return a thread id
            # on ``thread/start``. Propagate ``None`` so the assert
            # below fails loud for a protocol violation instead of
            # silently carrying an empty-string thread id.
            self.thread_id = raw_thread_id if isinstance(raw_thread_id, str) else None
            # Fresh thread: forget the prior thread's applied effort so the
            # settings update below re-sends it for this thread.
            self._applied_effort = None
            raw_default_effort = response.get("result", {}).get("reasoningEffort")
            self._default_effort = (
                raw_default_effort
                if isinstance(raw_default_effort, str) and raw_default_effort
                else None
            )
            raw_model = response.get("result", {}).get("model")
            self._thread_model = raw_model if isinstance(raw_model, str) and raw_model else model
            # Fresh thread: cumulative usage counters restart at zero.
            self._thread_usage_total_raw = None
            self._thread_usage_baseline_raw = None
            self._last_turn_usage = None

        assert self.thread_id is not None
        latest_user_content = _extract_latest_user_content(messages)
        goal_objective = _goal_objective_from_content(latest_user_content)
        if goal_objective is not None:
            # Reject over-long objectives here so the app-server's raw
            # JSON-RPC -32600 error never reaches the user.
            length_error = _goal_objective_length_error(goal_objective)
            if length_error is not None:
                yield ExecutorError(message=length_error)
                return
        prompt_messages = messages
        if goal_objective is not None:
            await self._request(
                "thread/goal/set",
                {
                    "threadId": self.thread_id,
                    "objective": goal_objective,
                },
            )
            # A reset thread still needs prior history, with the command
            # replaced by the clean objective sent to Codex.
            prompt_messages = [message.copy() for message in messages]
            for message in reversed(prompt_messages):
                if message.get("role") == "user":
                    message["content"] = goal_objective
                    break
        after_interrupt = self._interruption_marker_pending
        prompt = _prompt_for_turn(
            prompt_messages, is_new_thread=is_new_thread, after_interrupt=after_interrupt
        )
        if isinstance(prompt, list):
            turn_input = _to_codex_input_items(prompt)
        else:
            turn_input = [{"type": "text", "text": prompt}]
        # Newer Codex app-server builds apply reasoning effort through
        # ``thread/settings/update``. Older supported builds reject that RPC but
        # accept the same ``effort`` / ``summary`` fields on ``turn/start``.
        # Prefer the persistent thread setting and fall back only for that
        # explicit protocol-version mismatch.
        effort_via_turn_start = False
        effort = reasoning_effort
        if reasoning_effort != self._applied_effort:
            if effort is None:
                effort = await self._resolve_default_effort()
            try:
                await self._request(
                    "thread/settings/update",
                    {
                        "threadId": self.thread_id,
                        "effort": effort,
                        "summary": "detailed",
                    },
                )
            except RuntimeError as exc:
                error_text = str(exc)
                unsupported_settings_update = (
                    "thread/settings/update" in error_text and "unknown variant" in error_text
                )
                if not unsupported_settings_update:
                    raise
                logger.info(
                    "Codex app-server does not support thread/settings/update; "
                    "falling back to turn/start effort."
                )
                effort_via_turn_start = True
            else:
                self._applied_effort = reasoning_effort
        turn_params: CodexParams = {
            "threadId": self.thread_id,
            "input": turn_input,
        }
        if effort_via_turn_start:
            turn_params["effort"] = effort
            turn_params["summary"] = "detailed"
        if service_tier is not None and valid_speed_tier(service_tier, "codex"):
            turn_params["serviceTier"] = codex_service_tier(service_tier)
        if approval_mode is not None:
            policy = CODEX_SDK_TURN_POLICIES.get(approval_mode)
            if policy is None:
                logger.warning(
                    "Unknown Codex SDK approval mode %r; leaving turn defaults", approval_mode
                )
            else:
                approval_policy, approvals_reviewer, sandbox_type = policy
                turn_params["approvalPolicy"] = approval_policy
                turn_params["approvalsReviewer"] = approvals_reviewer
                sandbox_policy: CodexParams = {"type": sandbox_type}
                turn_params["sandboxPolicy"] = sandbox_policy
                if sandbox_type == "workspaceWrite":
                    response = await self._request(
                        "config/read", {"includeLayers": False, "cwd": cwd}
                    )
                    config = response.get("result", {}).get("config", {})
                    workspace_config = config.get("sandbox_workspace_write") or {}
                    roots = workspace_config.get("writable_roots") or []
                    if not isinstance(roots, list) or not all(
                        isinstance(root, str) for root in roots
                    ):
                        raise ValueError(
                            "sandbox_workspace_write.writable_roots must be an array of paths"
                        )
                    workspace = Path(absolute_codex_path(cwd, Path(self._cwd or os.getcwd())))
                    writable_roots = [str(workspace)] + [
                        absolute_codex_path(root, workspace) for root in roots
                    ]
                    git_dir = linked_worktree_git_dir(workspace)
                    if git_dir is not None:
                        writable_roots.append(str(git_dir))
                    sandbox_policy["writableRoots"] = list(dict.fromkeys(writable_roots))
                    if "network_access" in workspace_config:
                        network_access = workspace_config["network_access"]
                        if not isinstance(network_access, bool):
                            raise ValueError(
                                "sandbox_workspace_write.network_access must be a boolean"
                            )
                        sandbox_policy["networkAccess"] = network_access
                    if workspace_profile is not None:
                        covered_roots = {workspace.resolve()}
                        if git_dir is not None:
                            covered_roots.add(git_dir.resolve())
                        effective_roots = {
                            Path(root).resolve() for root in writable_roots
                        } - covered_roots
                        profile_roots = {
                            Path(root).resolve() for root in workspace_profile.writable_roots
                        } - covered_roots
                        if effective_roots == profile_roots and (
                            sandbox_policy.get("networkAccess", False)
                            == workspace_profile.network_access
                        ):
                            del turn_params["sandboxPolicy"]
                            turn_params["permissions"] = workspace_profile.profile_id
        if self._usage_session_id is not None:
            from omnigent.usage_export.runtime import check_live_route

            await asyncio.to_thread(
                check_live_route,
                self._usage_session_id,
                "codex-sdk",
                self._env,
                codex_home=self._codex_home_dir,
                provider=self._thread_model_provider,
            )
        if self._helper_end_pending or (
            self._helper_turns
            and codex_approval_mode_tightens(
                self._approval_mode, approval_mode or self._approval_mode
            )
        ):
            self._helper_end_pending = not await self._end_helpers()
        self._parent_generation += 1
        self._parent_callback_context = executor_turn_context.get()
        self._helper_stopping = False
        self._parent_turn_open = True
        self._wake_worker_census()
        self._approval_mode = approval_mode or self._approval_mode or "default"
        try:
            start_response = await self._request("turn/start", turn_params)
        except BaseException:
            self._parent_turn_open = False
            self._helper_stopping = True
            await self._cancel_helper_requests()
            raise
        if effort_via_turn_start:
            self._applied_effort = reasoning_effort
        raw_active_turn_id = start_response.get("result", {}).get("turn", {}).get("id")
        if not isinstance(raw_active_turn_id, str) or not raw_active_turn_id:
            self._parent_turn_open = False
            self._helper_stopping = True
            await self._cancel_helper_requests()
            yield ExecutorError(message="Codex App Server did not return a turn id")
            return
        active_turn_id: str = raw_active_turn_id
        self.active_turn_id = active_turn_id
        if after_interrupt:
            self._interruption_marker_pending = False
        if self._usage_session_id is not None and self.thread_id is not None:
            from omnigent.usage_export.runtime import link_codex_turn

            await asyncio.to_thread(
                link_codex_turn,
                self._usage_session_id,
                "codex-sdk",
                self.thread_id,
                active_turn_id,
            )

        retained_events: list[CodexMessage | HarnessTransportClosedError] = []
        retaining_current_turn = False
        while not self._events.empty():
            queued_message = self._events.get_nowait()
            if isinstance(queued_message, HarnessTransportClosedError):
                retained_events.append(queued_message)
                continue
            queued_turn_id: str | None = None
            queued_params = queued_message.get("params")
            if isinstance(queued_params, dict):
                raw_queued_turn_id = queued_params.get("turnId")
                if raw_queued_turn_id is None:
                    queued_turn = queued_params.get("turn")
                    if isinstance(queued_turn, dict):
                        raw_queued_turn_id = queued_turn.get("id")
                if isinstance(raw_queued_turn_id, str):
                    queued_turn_id = raw_queued_turn_id
            if "id" in queued_message and "method" in queued_message:
                retained_events.append(queued_message)
                continue
            if queued_turn_id is not None and queued_turn_id == active_turn_id:
                retaining_current_turn = True
            if retaining_current_turn:
                retained_events.append(queued_message)
        for queued_message in retained_events:
            self._events.put_nowait(queued_message)

        message_buffers: dict[str, str] = {}
        last_reasoning_item_id: str | None = None
        pending_tool_results: dict[str, _PendingToolResult] = {}
        observed_builtin_tool_ids: set[str] = set()
        completed_builtin_tool_ids: set[str] = set()
        active_builtin_tools: dict[str, str] = {}
        final_response = ""
        observed_turn_id: str | None = None
        last_progress_at = time.monotonic()
        last_event_at = last_progress_at
        last_warning_at = last_progress_at

        def _warn_if_idle() -> None:
            nonlocal last_warning_at
            now = time.monotonic()
            if now - max(last_progress_at, last_warning_at) < _TURN_EVENT_WARN_SECONDS:
                return
            last_warning_at = now
            pending_tools = [
                {"call_id": call_id, "name": pending.name, "status": pending.status.value}
                for call_id, pending in pending_tool_results.items()
            ]
            logger.warning(
                "Codex turn %s has been idle for %ds without model/tool progress "
                "(thread_id=%s last_event_age_s=%d active_builtin_tools=%s "
                "pending_tool_results=%s); still waiting.",
                active_turn_id,
                int(now - last_progress_at),
                self.thread_id,
                int(now - last_event_at),
                active_builtin_tools,
                pending_tools,
            )

        def _event_turn_matches(params: CodexParams) -> bool:
            nonlocal active_turn_id, observed_turn_id
            raw_event_turn_id = params.get("turnId")
            # Missing turnId means the event is not scoped to a turn
            # (e.g. global notifications); treat it as matching the
            # current turn.
            if not isinstance(raw_event_turn_id, str) or not raw_event_turn_id:
                return True
            event_turn_id: str = raw_event_turn_id
            if event_turn_id == active_turn_id:
                observed_turn_id = event_turn_id
                return True
            if observed_turn_id is None:
                # A first event that *terminates* the turn (final-answer
                # item) is almost certainly a stale tail from the prior
                # turn, not a Codex-quirk rewrite. Drop it instead of
                # adopting it as the new turn's response.
                item = params.get("item")
                if isinstance(item, dict) and item.get("phase") == "final_answer":
                    logger.info(
                        "Codex dropping stale final-answer event (turn_id=%s, active_turn_id=%s).",
                        event_turn_id,
                        active_turn_id,
                    )
                    return False
                # Diagnostic: dump recent events alongside adopt so
                # CI logs surface the full event sequence.
                logger.info(
                    "Codex turn/start returned turn_id=%s but first event used "
                    "turn_id=%s; adopting observed id. recent_events=%s",
                    active_turn_id,
                    event_turn_id,
                    self._format_recent_events(),
                )
                active_turn_id = event_turn_id
                self.active_turn_id = event_turn_id
                observed_turn_id = event_turn_id
                return True
            return False

        try:
            while True:
                _warn_if_idle()
                event_task = asyncio.ensure_future(self._events.get())
                fatal_gateway_error: _CodexGatewayError | None = None
                # Poll on the shorter of the two intervals so a fatal gateway
                # error set mid-wait is acted on promptly; when a test shrinks
                # the warn window below the poll interval, poll at the warn
                # window so the warning cadence is preserved.
                poll_interval = min(_TURN_EVENT_POLL_SECONDS, _TURN_EVENT_WARN_SECONDS)
                try:
                    while True:
                        done, _ = await asyncio.wait({event_task}, timeout=poll_interval)
                        if event_task in done:
                            break
                        # The stderr loop sets this once the CLI has exhausted
                        # its retries on an auth-class gateway rejection. Fail
                        # fast with the real cause rather than stalling to the
                        # idle watchdog on a turn that will never emit events.
                        if self._fatal_gateway_error is not None:
                            fatal_gateway_error = self._fatal_gateway_error
                            break
                        _warn_if_idle()
                except BaseException:
                    event_task.cancel()
                    with suppress(BaseException):
                        await event_task
                    raise
                if fatal_gateway_error is not None:
                    event_task.cancel()
                    with suppress(BaseException):
                        await event_task
                    await self._interrupt_failed_turn("auth-failure")
                    if (
                        fatal_gateway_error.code == 401
                        and self._provider_auth_authority is not None
                    ):
                        host, profile = self._provider_auth_authority
                        raise ProviderAuthRequired.for_authority(host, profile)
                    yield ExecutorError(
                        message=fatal_gateway_error.detail(model=model), retryable=False
                    )
                    return
                message = event_task.result()
                if isinstance(message, HarnessTransportClosedError):
                    raise message

                last_event_at = time.monotonic()
                self._record_event(message)
                raw_method = message.get("method")
                method: str | None = raw_method if isinstance(raw_method, str) else None
                params = message.get("params", {})

                if await self._answer_server_request(message, active_turn_id):
                    continue

                if method == "item/started":
                    if not _event_turn_matches(params):
                        continue
                    item = params.get("item", {})
                    if not isinstance(item, dict):
                        continue
                    if item.get("type") in ("reasoning", "agentMessage"):
                        last_progress_at = time.monotonic()
                    request = _codex_builtin_tool_request(item)
                    if request is not None:
                        call_id = request.metadata["call_id"]
                        if isinstance(call_id, str) and call_id not in observed_builtin_tool_ids:
                            observed_builtin_tool_ids.add(call_id)
                            active_builtin_tools[call_id] = request.name
                            last_progress_at = time.monotonic()
                            yield request
                    continue

                if method == "item/commandExecution/outputDelta":
                    # Late output from a previous command must never adopt its turn ID.
                    if params.get("turnId") == active_turn_id and params.get("delta"):
                        last_progress_at = time.monotonic()
                    continue

                if method == "item/tool/call":
                    if params.get("turnId", active_turn_id) != active_turn_id:
                        await self._send_error(
                            message["id"], -32600, "Tool request belongs to another turn"
                        )
                        continue
                    raw_call_id = params.get("callId")
                    raw_tool_name = params.get("tool")
                    # ``item/tool/call`` without a callId/tool is a
                    # protocol violation from the Codex App Server;
                    # skip rather than registering a pending result
                    # under an empty key.
                    if not isinstance(raw_call_id, str) or not isinstance(raw_tool_name, str):
                        await self._send_error(
                            message["id"], -32602, "Tool request requires callId and tool"
                        )
                        continue
                    last_progress_at = time.monotonic()
                    call_id: str = raw_call_id
                    tool_name: str = raw_tool_name
                    tool_args = params.get("arguments", {})
                    if not isinstance(tool_args, dict):
                        tool_args = {}
                    started = time.monotonic()
                    yield ToolCallRequest(
                        name=tool_name,
                        args=tool_args,
                        metadata={"call_id": call_id},
                    )
                    result = await self._execute_dynamic_tool(tool_name, tool_args)
                    classification = classify_tool_result(result)
                    duration_ms = (time.monotonic() - started) * 1000
                    pending_tool_results[call_id] = _PendingToolResult(
                        name=tool_name,
                        result=result,
                        status=classification.status,
                        error=classification.error,
                        duration_ms=duration_ms,
                    )
                    logger.info(
                        "Codex dynamic tool result: turn_id=%s call_id=%s tool=%s status=%s",
                        active_turn_id,
                        call_id,
                        tool_name,
                        classification.status.value,
                    )
                    await self._send_response(
                        int(message["id"]),
                        _dynamic_tool_result_payload(result),
                    )
                    last_progress_at = time.monotonic()
                    yield ToolCallComplete(
                        name=tool_name,
                        status=classification.status,
                        result=result,
                        error=classification.error,
                        duration_ms=duration_ms,
                        metadata={"call_id": call_id},
                    )
                    continue

                if method == "item/agentMessage/delta":
                    if not _event_turn_matches(params):
                        continue
                    raw_item_id = params.get("itemId")
                    raw_delta = params.get("delta")
                    if not isinstance(raw_item_id, str) or not isinstance(raw_delta, str):
                        continue
                    if not raw_delta:
                        continue
                    last_progress_at = time.monotonic()
                    item_id: str = raw_item_id
                    delta: str = raw_delta
                    prior = message_buffers.get(item_id)
                    message_buffers[item_id] = (prior if prior is not None else "") + delta
                    yield TextChunk(text=delta)
                    continue

                if method in ("item/reasoning/textDelta", "item/reasoning/summaryTextDelta"):
                    if not _event_turn_matches(params):
                        continue
                    raw_reasoning_delta = params.get("delta")
                    if not isinstance(raw_reasoning_delta, str) or not raw_reasoning_delta:
                        continue
                    last_progress_at = time.monotonic()
                    # Each reasoning paragraph streams as its own item, so a
                    # new itemId marks a paragraph boundary. Surface it as a
                    # reasoning_started marker: downstream reducers flush the
                    # prior paragraph's held tail and insert a separator.
                    raw_reasoning_item_id = params.get("itemId")
                    if isinstance(raw_reasoning_item_id, str) and raw_reasoning_item_id:
                        if (
                            last_reasoning_item_id is not None
                            and raw_reasoning_item_id != last_reasoning_item_id
                        ):
                            yield ReasoningChunk(delta="", event_type="reasoning_started")
                        last_reasoning_item_id = raw_reasoning_item_id
                    yield ReasoningChunk(delta=raw_reasoning_delta, event_type="reasoning_text")
                    continue

                if method == "item/completed":
                    if not _event_turn_matches(params):
                        continue
                    item = params.get("item", {})
                    if not isinstance(item, dict):
                        continue
                    raw_item_type = item.get("type")
                    item_type: str | None = (
                        raw_item_type if isinstance(raw_item_type, str) else None
                    )
                    if item_type in ("reasoning", "agentMessage"):
                        last_progress_at = time.monotonic()
                    builtin_completion = _codex_builtin_tool_completion(item)
                    if builtin_completion is not None:
                        call_id = builtin_completion.metadata["call_id"]
                        if not isinstance(call_id, str) or call_id in completed_builtin_tool_ids:
                            continue
                        completed_builtin_tool_ids.add(call_id)
                        active_builtin_tools.pop(call_id, None)
                        last_progress_at = time.monotonic()
                        # The start remains a live in-progress observation. Re-emit
                        # its completed form here because the relay deliberately
                        # persists only completed function calls.
                        request = _codex_builtin_tool_request(item, completed=True)
                        if request is not None:
                            observed_builtin_tool_ids.add(call_id)
                            yield request
                        yield builtin_completion
                        continue
                    if item_type == "agentMessage":
                        raw_completed_id = item.get("id")
                        if not isinstance(raw_completed_id, str):
                            continue
                        completed_item_id: str = raw_completed_id
                        raw_completed_text = item.get("text")
                        completed_text: str = (
                            raw_completed_text if isinstance(raw_completed_text, str) else ""
                        )
                        if completed_item_id not in message_buffers and completed_text:
                            message_buffers[completed_item_id] = completed_text
                            yield TextChunk(text=completed_text)
                        phase, completed_text = _completed_agent_message_text(
                            item, message_buffers
                        )
                        if phase == "commentary":
                            message_buffers.pop(completed_item_id, None)
                            continue
                        if phase == "final_answer" or phase is None:
                            final_response = completed_text
                        if phase == "final_answer":
                            # Diagnostic: log response length + turn id so
                            # ghost-events surface in CI logs without dumping text.
                            logger.info(
                                "Codex TurnComplete: turn_id=%s response_len=%d",
                                active_turn_id,
                                len(final_response),
                            )
                            # Codex sends the turn's usage after the final-answer
                            # item; the turn is answered, so release it and drain.
                            self.active_turn_id = None
                            self._parent_turn_open = False
                            await self._drain_final_answer_tail(
                                active_turn_id=active_turn_id, model=model
                            )
                            turn_usage = self._consume_turn_usage()
                            _notify_usage_from_dict(model=model, usage=turn_usage)
                            yield TurnComplete(response=final_response, usage=turn_usage)
                            return
                        continue
                    if item_type == "dynamicToolCall":
                        raw_dyn_call_id = item.get("id")
                        if not isinstance(raw_dyn_call_id, str):
                            continue
                        pending_tool_results.pop(raw_dyn_call_id, None)
                        last_progress_at = time.monotonic()
                        continue

                if method == "thread/tokenUsage/updated":
                    await self._ensure_context_metadata(params)
                    self._observe_token_usage(params, model)
                    continue

                if method == "turn/completed":
                    turn = params.get("turn", {})
                    raw_completed_turn_id = turn.get("id")
                    completed_turn_id: str | None = (
                        raw_completed_turn_id
                        if isinstance(raw_completed_turn_id, str) and raw_completed_turn_id
                        else None
                    )
                    if completed_turn_id is not None and completed_turn_id != active_turn_id:
                        logger.warning(
                            "Codex emitted turn/completed for unexpected "
                            "turn_id=%s while active_turn_id=%s",
                            completed_turn_id,
                            active_turn_id,
                        )
                        continue
                    self._parent_turn_open = False
                    if _codex_turn_status(turn) in (None, "completed"):
                        # The model answered, so a certificate failure printed at
                        # launch no longer describes this process's egress.
                        self._certificate_failure = None
                    if not final_response:
                        final_response = _latest_buffered_agent_message(message_buffers)
                    if not final_response and _codex_turn_status(turn) != "interrupted":
                        final_response = await self._drain_turn_completed_tail(
                            active_turn_id=active_turn_id,
                            message_buffers=message_buffers,
                            final_response=final_response,
                        )
                    turn_usage = self._consume_turn_usage()
                    _notify_usage_from_dict(model=model, usage=turn_usage)
                    yield TurnComplete(response=final_response, usage=turn_usage)
                    return

                if method == "turn/failed":
                    if isinstance(params, dict) and params.get("willRetry") is True:
                        continue
                    turn = params.get("turn", {}) if isinstance(params, dict) else {}
                    raw_failed_turn_id = turn.get("id")
                    failed_turn_id: str | None = (
                        raw_failed_turn_id
                        if isinstance(raw_failed_turn_id, str) and raw_failed_turn_id
                        else None
                    )
                    if failed_turn_id is not None and failed_turn_id != active_turn_id:
                        continue
                    error_text = str(
                        params.get("message")
                        or turn.get("error")
                        or "Codex App Server turn failed"
                    )
                    # Only a connection-level failure is the certificate's doing;
                    # a tool or provider error keeps its own retryable text.
                    if self._certificate_failure is not None and (
                        self._saw_connection_retry or is_connection_failure_text(error_text)
                    ):
                        yield self._certificate_error(model, codex_error=error_text)
                        return
                    # turn/failed is a provider/runtime-level turn error
                    # (e.g. tool exit code, transient provider issue) —
                    # mark retryable so the workflow's retry policy
                    # reissues instead of surfacing as permanent.
                    yield ExecutorError(message=error_text, retryable=True)
                    return

                if method == "error":
                    if isinstance(params, dict) and params.get("willRetry") is True:
                        if is_connection_retry(params):
                            # Codex retries a connection failure indefinitely:
                            # name it for the idle watchdog, and fail fast once
                            # the launcher has already reported the certificate.
                            self._saw_connection_retry = True
                            native_forwarder_health.record_transport_failure(
                                connection_retry_detail(params)
                            )
                            if self._certificate_failure is not None:
                                await self._interrupt_failed_turn("certificate-failure")
                                yield self._certificate_error(model)
                                return
                        continue
                    # JSON-RPC-shaped error frames from the app server
                    # carry ``code`` / ``message`` / ``data``. Some error
                    # paths populate only ``code``+``data`` and leave
                    # ``message`` empty, which used to surface as the
                    # bare fallback ``"Codex App Server error"`` —
                    # giving the user no indication of WHY codex failed.
                    # Always emit every populated field so a config
                    # mismatch (e.g. a Claude model name passed to a
                    # codex harness, an invalid profile) gets a full
                    # diagnostic trail.
                    detail = _format_codex_error_params(params)
                    if self._recent_stderr:
                        detail = f"{detail}; stderr: {' | '.join(self._recent_stderr[-5:])}"
                    # method==error from the app server is a runtime
                    # failure (often a tool-execution or provider issue,
                    # e.g. a bash printf failure); treat as retryable.
                    yield ExecutorError(message=detail, retryable=True)
                    return
        finally:
            self._parent_turn_open = False
            self._helper_stopping = True
            await self._cancel_helper_requests()
            if self.active_turn_id == active_turn_id:
                self.active_turn_id = None

    async def enqueue_message(self, content: CodexEnqueuedContent) -> bool:
        if self.thread_id is None or self.active_turn_id is None:
            return False
        if isinstance(content, str):
            text = content
        else:
            text = json.dumps(content, ensure_ascii=True)
        try:
            response = await self._request(
                "turn/steer",
                {
                    "threadId": self.thread_id,
                    "expectedTurnId": self.active_turn_id,
                    "input": [
                        {
                            "type": "text",
                            "text": text,
                        }
                    ],
                },
            )
        except Exception as exc:  # noqa: BLE001 — steer is best-effort; any failure surfaces as False
            logger.debug("Codex turn/steer failed: %s", exc)
            return False

        turn_id = str(response.get("result", {}).get("turnId") or self.active_turn_id)
        if turn_id:
            self.active_turn_id = turn_id
        return True

    async def steer_peer_message(self, text: str) -> tuple[PeerOutcome, str]:
        """Submit to the captured turn and require matching SDK receipt evidence."""
        thread_id, turn_id = self.thread_id, self.active_turn_id
        if thread_id is None or turn_id is None:
            return "refused", "codex_no_active_turn"
        try:
            response = await self._request(
                "turn/steer",
                {
                    "threadId": thread_id,
                    "expectedTurnId": turn_id,
                    "input": [{"type": "text", "text": text}],
                },
            )
        except _CodexRPCResponseError as exc:
            if _is_rejected_peer_steer(exc, turn_id):
                return "refused", "codex_turn_steer_rejected"
            return "unknown", "codex_turn_steer_error"
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug("Codex peer turn/steer has no receipt", exc_info=True)
            return "unknown", "codex_turn_steer_error"

        result = (
            response.get("result")
            if isinstance(response, dict) and "error" not in response
            else None
        )
        if isinstance(result, dict) and result.get("turnId") == turn_id:
            return "accepted", "codex_turn_steer"
        return "unknown", "codex_turn_steer_unverified"

    async def interrupt_turn(self) -> bool:
        thread_id, turn_id = self.thread_id, self.active_turn_id
        self._helper_stopping = True
        if thread_id is not None:
            self._interruption_marker_pending = True
        helpers_ended = await self._end_helpers()
        if thread_id is None or turn_id is None:
            return helpers_ended and bool(self._helper_owner)
        if (
            self.thread_id != thread_id
            or self.active_turn_id != turn_id
            or turn_id in (self._interrupted_turn_id, self._reader_completed_turn)
        ):
            return helpers_ended
        self._interrupted_turn_id = turn_id
        try:
            await self._request("turn/interrupt", {"threadId": thread_id, "turnId": turn_id})
        except BaseException:
            if self._interrupted_turn_id == turn_id:
                self._interrupted_turn_id = None
            raise
        return helpers_ended

    def _helper_thread_for(self, message: CodexMessage) -> str | None:
        params = message.get("params")
        if not isinstance(params, dict) or self.thread_id is None:
            return None
        thread = params.get("thread")
        thread_id = params.get("threadId") or params.get("conversationId")
        if thread_id is None and isinstance(thread, dict):
            thread_id = thread.get("id")
        return thread_id if isinstance(thread_id, str) and thread_id != self.thread_id else None

    def _admit_helper_request(self, thread_id: str) -> bool:
        return (
            self._parent_turn_open
            and not self._helper_stopping
            and not self._helper_end_pending
            and not self._closing
            and self._helper_owner.get(thread_id) == self._parent_generation
        )

    def _note_helper_frame(self, message: CodexMessage, thread_id: str) -> None:
        self._helper_owner.setdefault(
            thread_id, self._parent_generation if self._parent_turn_open else -1
        )
        params = message.get("params", {})
        method = message.get("method")
        turn = params.get("turn")
        turn = turn if isinstance(turn, dict) else {}
        root_turn = turn.get("rootTurnId")
        if root_turn and self.active_turn_id and root_turn != self.active_turn_id:
            self._helper_owner[thread_id] = -1
        status = params.get("status")
        status = status.get("type") if isinstance(status, dict) else None
        previous_turn = self._helper_turns.get(thread_id, _UNSET_HELPER_TURN)
        if (
            method == "turn/completed"
            or (method == "turn/failed" and params.get("willRetry") is not True)
            or (
                method == "thread/status/changed"
                and status in {"idle", "notLoaded", "systemError"}
            )
        ):
            self._helper_turns.pop(thread_id, None)
        else:
            turn_id = params.get("turnId") or turn.get("id")
            if isinstance(turn_id, str) and turn_id:
                self._helper_turns[thread_id] = turn_id
            elif status == "active":
                self._helper_turns.setdefault(thread_id, None)
        if self._helper_turns.get(thread_id, _UNSET_HELPER_TURN) != previous_turn:
            self._wake_worker_census()
        self._helper_changed.set()
        if self._helper_end_pending:
            self._schedule_helper_interrupt(thread_id)

    def _schedule_helper_request(self, message: CodexMessage, thread_id: str | None) -> None:
        self._helper_requests[message["id"]] = message
        task = asyncio.create_task(self._serve_helper_request(message, thread_id))
        self._helper_tasks.add(task)
        self._wake_worker_census()

        def _on_helper_done(done_task: asyncio.Task[None]) -> None:
            self._helper_tasks.discard(done_task)
            self._wake_worker_census()

        task.add_done_callback(_on_helper_done)

    async def _refuse_helper_request(self, message: CodexMessage) -> None:
        if message.get("method") == "item/tool/call":
            await self._send_error(message["id"], -32600, "Delegating turn is no longer active")
        else:
            await self._answer_server_request(message, None)

    async def _serve_helper_request(self, message: CodexMessage, thread_id: str | None) -> None:
        params = message.get("params", {})
        scope = ExecutorCallbackScope(
            self._parent_callback_context,
            lambda: thread_id is not None and self._admit_helper_request(thread_id),
            params.get("callId") if isinstance(params, dict) else None,
        )
        scope_token = executor_callback_scope.set(scope)
        try:
            if not scope.current():
                await self._refuse_helper_request(message)
            elif message.get("method") == "item/tool/call":
                tool, args = params.get("tool"), params.get("arguments", {})
                if (
                    not isinstance(tool, str)
                    or not isinstance(params.get("callId"), str)
                    or not isinstance(args, dict)
                ):
                    await self._send_error(message["id"], -32602, "Malformed helper tool request")
                else:
                    result = await self._execute_dynamic_tool(tool, args)
                    if scope.current():
                        await self._send_response(
                            message["id"], _dynamic_tool_result_payload(result)
                        )
                    else:
                        await self._refuse_helper_request(message)
            else:
                await self._answer_server_request(message, None, helper_thread_id=thread_id)
        except asyncio.CancelledError:
            await self._refuse_helper_request(message)
        except Exception:  # A connection failure leaves no usable reply channel.
            logger.warning("Codex helper request could not be answered", exc_info=True)
        finally:
            self._helper_requests.pop(message["id"], None)
            executor_callback_scope.reset(scope_token)

    async def _cancel_helper_requests(self) -> bool:
        tasks = tuple(self._helper_tasks)
        for task in tasks:
            task.cancel()
        pending = set()
        if tasks:
            _, pending = await asyncio.wait(tasks, timeout=1)
        deadline = asyncio.get_running_loop().time() + 0.1
        for request_id in tuple(self._helper_requests):
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                return False
            message = self._helper_requests.pop(request_id, None)
            if message is None:
                continue
            try:
                await asyncio.wait_for(self._refuse_helper_request(message), timeout=remaining)
            except Exception:  # noqa: BLE001 — reply drain is bounded even on a broken connection
                return False
        return not pending

    def _schedule_helper_interrupt(self, thread_id: str) -> None:
        turn_id = self._helper_turns.get(thread_id)
        if turn_id is None or (thread_id, turn_id) in self._helper_interrupt_sent:
            return
        self._helper_interrupt_sent.add((thread_id, turn_id))

        async def interrupt() -> None:
            try:
                await asyncio.wait_for(
                    self._request("turn/interrupt", {"threadId": thread_id, "turnId": turn_id}),
                    timeout=1,
                )
            except Exception:  # An unconfirmed stop stays pending.
                logger.debug("Codex helper interrupt unconfirmed", exc_info=True)

        task = asyncio.create_task(interrupt())
        self._helper_control_tasks.add(task)
        task.add_done_callback(self._helper_control_tasks.discard)

    async def _end_helpers(self) -> bool:
        self._helper_stopping = True
        self._helper_end_pending = True
        async with self._helper_stop_lock:
            self._helper_interrupt_sent.clear()
            for thread_id in tuple(self._helper_turns):
                self._schedule_helper_interrupt(thread_id)
            drained = await self._cancel_helper_requests()
            deadline = asyncio.get_running_loop().time() + 1
            while self._helper_turns:
                self._helper_changed.clear()
                for thread_id in tuple(self._helper_turns):
                    self._schedule_helper_interrupt(thread_id)
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    return False
                try:
                    await asyncio.wait_for(self._helper_changed.wait(), timeout=remaining)
                except TimeoutError:
                    return False
            return drained

    async def change_approval_mode(self, mode: str) -> bool:
        tightening = codex_approval_mode_tightens(self._approval_mode, mode)
        self._approval_mode = mode
        self._requested_approval_mode = mode
        if tightening or self._helper_end_pending:
            return await self._end_helpers()
        return True

    async def _interrupt_failed_turn(self, cause: str) -> None:
        """Best-effort interrupt of a turn the head is about to fail on *cause*."""
        try:
            await asyncio.wait_for(self.interrupt_turn(), timeout=0.5)
        except Exception as exc:  # noqa: BLE001 — interrupt is best-effort
            logger.debug("Codex %s turn interrupt failed: %s", cause, exc)

    def _certificate_error(
        self, model: str | None, *, codex_error: str | None = None
    ) -> ExecutorError:
        """The terminal error for a turn blocked by the launcher-reported certificate failure."""
        assert self._certificate_failure is not None
        return ExecutorError(
            message=certificate_failure_message(
                self._certificate_failure, model=model, codex_error=codex_error
            ),
            retryable=False,
            code=CERTIFICATE_FAILURE_CODE,
            title=CERTIFICATE_FAILURE_TITLE,
            remediation=CERTIFICATE_REMEDIATION,
        )

    async def _execute_dynamic_tool(
        self,
        tool_name: str,
        tool_args: ToolArgs,
    ) -> CodexToolResult:
        if self._tool_executor is None:
            return {"error": f"No tool executor available for '{tool_name}'"}
        try:
            raw = self._tool_executor(tool_name, tool_args)
            resolved: CodexToolResult = await raw if isinstance(raw, Awaitable) else raw
            if isinstance(resolved, dict):
                return resolved
            return {"result": resolved}
        except Exception as exc:  # noqa: BLE001 — tool errors are surfaced to Codex via the JSON response envelope
            return {"error": str(exc)}

    def _current_resident_connection(self) -> _ResidentStdioConnection | None:
        connection = self._resident_established_connection
        if connection is None:
            return None
        generation, proc, stdin, reader, loop = connection
        if (
            self._resident_connection_generation != generation
            or self._proc is not proc
            or self._reader_task is not reader
            or proc.stdin is not stdin
            or self._loop is not loop
            or not self._started
            or self._closing
            or self._cleaned
            or self._transport_error is not None
            or proc.returncode is not None
            or reader.done()
            or reader.cancelling()
        ):
            return None
        return connection

    @property
    def resident_connection_generation(self) -> int | None:
        """Current initialized stdio identity; no vendor state is probed."""
        connection = self._current_resident_connection()
        return connection[0] if connection is not None else None

    @property
    def resident_thread_observation_revision(self) -> int | None:
        """Locally observed thread additions after inventory starts, not vendor freshness."""
        return (
            self._resident_thread_started_revision
            if self._current_resident_connection() is not None
            else None
        )

    def _resident_transport_guard(self) -> Callable[[], bool]:
        """Capture this initialized stdio pair for reads and later reconciliation."""
        generation = self.resident_connection_generation
        connection = self._resident_established_connection
        if generation is None or connection is None:
            return lambda: False
        incarnation = self.resident_incarnation_id
        loop = asyncio.get_running_loop()

        def current() -> bool:
            return (
                self.resident_connection_generation == generation
                and self._resident_established_connection is connection
                and self.resident_incarnation_id == incarnation
                and self._loop is loop
            )

        return current

    async def read_loaded_thread_ids(self, *, timeout_s: float = 5.0) -> tuple[str, ...] | None:
        """Read only an existing initialized stdio owner; never start or repair it."""
        transport_current = self._resident_transport_guard()
        reader = self._reader_task

        async def request(method: str, params: CodexParams) -> CodexMessage:
            return await self._request(method, params, transport_guard=current)

        if reader is None or not 0 < timeout_s <= 5.0 or not transport_current():
            return None
        if self._resident_thread_started_revision is None:
            self._resident_thread_started_revision = 0
        revision = self.resident_thread_observation_revision

        def current() -> bool:
            return transport_current() and self.resident_thread_observation_revision == revision

        # Keep the bound after timeout: the shared stdout reader may still hold
        # an unfinished reply. This owner now shares native's frame budget.
        self._resident_inventory_frame_limit = _SDK_INVENTORY_FRAME_LIMIT_BYTES
        if len(self._stdout_frame_buffer) > self._resident_inventory_frame_limit:
            self._note_transport_closed(
                f"Codex stdout frame exceeds {self._resident_inventory_frame_limit} byte limit",
                clean_eof=False,
            )
            self._stdout_frame_buffer.clear()
            reader.cancel()
            return None
        try:
            return await read_loaded_codex_thread_ids(request, current, timeout_s=timeout_s)
        except OSError:
            return None

    async def _request(
        self,
        method: str,
        params: CodexParams,
        *,
        transport_guard: Callable[[], bool] | None = None,
    ) -> CodexMessage:
        finish = (
            self._context_inventory.begin(
                method,
                params,
                domain=self.resident_incarnation_id,
                current=self._resident_transport_guard(),
                execution_keys=(self._usage_session_id,)
                if self._usage_session_id and method != "thread/fork"
                else (),
                provenance="primary" if method in {"thread/start", "thread/resume"} else None,
            )
            if self._context_inventory is not None
            else lambda _response: None
        )
        try:
            response = await self._request_unobserved(
                method, params, transport_guard=transport_guard
            )
        except BaseException:
            finish(None)
            raise
        finish(response)
        return response

    async def _request_unobserved(
        self,
        method: str,
        params: CodexParams,
        *,
        transport_guard: Callable[[], bool] | None = None,
    ) -> CodexMessage:
        if self._transport_error is not None:
            raise self._transport_error
        request_id = self._next_id
        self._next_id += 1
        loop = asyncio.get_running_loop()
        future: asyncio.Future[CodexMessage] = loop.create_future()
        self._pending_requests[request_id] = future
        try:
            try:
                message: CodexMessage = {"id": request_id, "method": method, "params": params}
                if transport_guard is None:
                    await self._send_message(message)
                else:
                    await self._send_message(message, transport_guard=transport_guard)
            except Exception as exc:
                if self._transport_error is not None:
                    raise self._transport_error from exc
                raise
            response = await future
        finally:
            self._pending_requests.pop(request_id, None)
            if not future.done():
                future.cancel()
            elif not future.cancelled():
                future.exception()
        error = response.get("error")
        if error:
            raise _CodexRPCResponseError(error)
        return response

    async def _send_response(self, request_id: int | str, result: CodexParams) -> None:
        await self._send_message(
            {
                "id": request_id,
                "result": result,
            }
        )

    async def _send_error(self, request_id: int | str, code: int, message: str) -> None:
        await self._send_message({"id": request_id, "error": {"code": code, "message": message}})

    async def _send_message(
        self, payload: CodexMessage, *, transport_guard: Callable[[], bool] | None = None
    ) -> None:
        assert self._proc is not None and self._proc.stdin is not None
        async with self._stdin_lock:
            if transport_guard is not None and not transport_guard():
                raise RuntimeError("Codex inventory transport changed before write")
            if executor_callback_scope.get() is not None and "method" not in payload:
                # Claim the reply at the write boundary, so cancellation during
                # drain cannot send a second verdict for the same request.
                request_id = payload.get("id")
                if (
                    not isinstance(request_id, (str, int))
                    or self._helper_requests.pop(request_id, None) is None
                ):
                    return
            self._proc.stdin.write((json.dumps(payload) + "\n").encode("utf-8"))
            await self._proc.stdin.drain()

    @staticmethod
    async def _iter_stream_chunks(stream: asyncio.StreamReader) -> AsyncIterator[bytes]:
        while True:
            chunk = await stream.read(_STREAM_READ_CHUNK_SIZE)
            if not chunk:
                break
            yield chunk

    @staticmethod
    async def _iter_stream_lines(
        stream: asyncio.StreamReader,
        *,
        frame_limit: Callable[[], int | None] | None = None,
        buffer: bytearray | None = None,
    ) -> AsyncIterator[bytes]:
        if buffer is None:
            buffer = bytearray()
        async for chunk in _CodexAppServerSession._iter_stream_chunks(stream):
            offset = 0
            while offset < len(chunk):
                newline_index = chunk.find(b"\n", offset)
                end = newline_index + 1 if newline_index >= 0 else len(chunk)
                limit = frame_limit() if frame_limit is not None else None
                if limit is not None and len(buffer) + end - offset > limit:
                    raise RuntimeError(f"Codex stdout frame exceeds {limit} byte limit")
                buffer.extend(chunk[offset:end])
                offset = end
                if newline_index >= 0:
                    line = bytes(buffer)
                    buffer.clear()
                    yield line
        if buffer:
            limit = frame_limit() if frame_limit is not None else None
            if limit is not None and len(buffer) > limit:
                raise RuntimeError(f"Codex stdout frame exceeds {limit} byte limit")
            yield bytes(buffer)

    def _note_native_activity(self, message: CodexMessage) -> None:
        """Retain replay hazards even when an RPC reply has not arrived yet."""
        method = message.get("method")
        params = message.get("params", {})
        if not isinstance(params, dict):
            self._native_progress_observed = True
            return
        if method == "turn/started":
            turn = params.get("turn", {})
            if isinstance(turn, dict) and isinstance(turn.get("id"), str):
                self._reader_started_turn = turn["id"]
            else:
                self._native_progress_observed = True
            return
        if method == "turn/completed":
            turn = params.get("turn", {})
            if isinstance(turn, dict) and isinstance(turn.get("id"), str):
                self._reader_completed_turn = turn["id"]
            self._native_progress_observed = True
            return
        if method in {
            "thread/started",
            "thread/status/changed",
            "remoteControl/status/changed",
            "mcpServer/startupStatus/updated",
            "account/rateLimits/updated",
        }:
            return
        if method in {"item/started", "item/completed"}:
            item = params.get("item", {})
            if isinstance(item, dict) and item.get("type") == "userMessage":
                return
        self._native_progress_observed = True

    def _note_transport_closed(self, detail: str, *, clean_eof: bool) -> None:
        self._mark_contexts("unknown")
        if self._closing or self._transport_error is not None:
            return
        error = HarnessTransportClosedError(
            detail, replay_safe=clean_eof and not self._native_progress_observed
        )
        self._transport_error = error
        for future in self._pending_requests.values():
            if not future.done():
                future.set_exception(error)
        # Buffered terminal/output events must be consumed before EOF.
        self._events.put_nowait(error)
        self._wake_worker_census()

    def _mark_contexts(self, lifecycle: Literal["closing", "unknown"]) -> None:
        if self._context_inventory is not None:
            self._context_inventory.mark(self.resident_incarnation_id, lifecycle)

    def _keep_warm_fork_id_for(self, message: CodexMessage) -> str | None:
        """
        Return the keep-warm fork thread id *message* belongs to, else None.

        A keep-warm ``thread/started`` registers its fork id with a fresh
        queue (the ping may have registered it first, off the fork
        response); later messages route by ``params.threadId``. A retired id
        (its ping ended) still counts so its stragglers are dropped, never
        delivered to ``_events``.

        :param message: Decoded app-server frame (notification or request).
        :returns: The fork thread id, or ``None`` for regular traffic.
        """
        params = message.get("params")
        if not isinstance(params, dict):
            return None
        if _is_keep_warm_fork(message):
            thread = params.get("thread")
            thread_id = thread.get("id") if isinstance(thread, dict) else None
            if isinstance(thread_id, str) and thread_id:
                if thread_id not in self._keep_warm_retired:
                    if (
                        not isinstance(thread, dict)
                        or thread.get("forkedFromId") != self.thread_id
                    ):
                        self._resident_maintenance_unknown = True
                    else:
                        self._observe_maintenance_context(thread_id)
                    self._keep_warm_queues.setdefault(thread_id, asyncio.Queue())
                return thread_id
            return None
        # Legacy server requests identify the thread by ``conversationId``.
        thread_id = params.get("threadId") or params.get("conversationId")
        if not isinstance(thread_id, str) or not thread_id:
            return None
        if thread_id in self._keep_warm_queues or thread_id in self._keep_warm_retired:
            return thread_id
        return None

    @property
    def keep_warm_busy(self) -> bool:
        """Whether a keep-warm ping currently owns this session (lock held)."""
        return self._keep_warm_lock.locked()

    def _observe_maintenance_context(self, thread_id: str) -> None:
        attempt = self._resident_maintenance_current
        if attempt is None:
            self._resident_maintenance_unknown = True
            return
        previous = self._resident_maintenance[attempt]
        if previous is None:
            self._resident_maintenance[attempt] = thread_id
        elif previous != thread_id:
            self._resident_maintenance_unknown = True

    async def keep_warm_ping(self) -> KeepWarmPingResult:
        """
        Run one guarded keep-warm ping on this session's live connection.

        Serialized per session: the lock is held across the whole ping
        including the fork retirement, so overlapping callers cannot retire
        each other's fork queues.

        :returns: The ping outcome and raw usage.
        """
        async with self._keep_warm_lock:
            self._wake_worker_census()
            try:
                return await self._keep_warm_ping_locked()
            finally:
                self._wake_worker_census()

    async def _keep_warm_ping_locked(self) -> KeepWarmPingResult:
        """
        Run the ping while ``_keep_warm_lock`` is held.

        Whoever calls ``thread/fork`` owns the fork's event stream, so the
        fork rides this connection: its messages are diverted into the
        per-fork queue the ping drains, and a real turn running meanwhile is
        untouched. The fork is retired when the ping ends.

        :returns: The ping outcome and raw usage.
        """
        assert self.thread_id is not None  # the executor gates on a live thread
        # Routing retirement and turn completion do not acknowledge context close.
        if len(self._resident_maintenance) >= _KEEP_WARM_RETIRED_LIMIT:
            self._resident_maintenance_unknown = True
        else:
            attempt = uuid4().hex
            if attempt == self.resident_incarnation_id or attempt in self._resident_maintenance:
                self._resident_maintenance_unknown = True
            else:
                self._resident_maintenance[attempt] = None
                self._resident_maintenance_current = attempt
        queue: asyncio.Queue[CodexMessage] = asyncio.Queue()
        fork_id_holder: list[str] = []
        # The reader may divert the fork's early ``thread/started`` into its
        # own queue before the fork RPC answers — or before it fails, when
        # ``events_for`` never runs. Snapshot the existing registrations so
        # every exit also retires the ones the reader created during the ping.
        registered_before = set(self._keep_warm_queues)

        def _events_for(fork_id: str) -> AsyncIterator[CodexMessage]:
            # The reader may already have seen the fork's thread/started and
            # created its queue; reuse it so those messages are not stranded.
            fork_id_holder.append(fork_id)
            self._observe_maintenance_context(fork_id)
            return _keep_warm_queue_events(self._keep_warm_queues.setdefault(fork_id, queue))

        try:
            return await drive_keep_warm_ping(
                request=self._request,
                respond=self._send_response,
                events_for=_events_for,
                parent_thread_id=self.thread_id,
            )
        finally:
            self._resident_maintenance_current = None
            if self._context_inventory is not None:
                self._context_inventory.mark(
                    self.resident_incarnation_id, "unknown", provenance="maintenance"
                )
            retired_ids = set(fork_id_holder)
            retired_ids.update(
                fork_id for fork_id in self._keep_warm_queues if fork_id not in registered_before
            )
            for fork_id in retired_ids:
                self._keep_warm_queues.pop(fork_id, None)
                self._keep_warm_retired[fork_id] = None
                while len(self._keep_warm_retired) > _KEEP_WARM_RETIRED_LIMIT:
                    self._keep_warm_retired.pop(next(iter(self._keep_warm_retired)))

    async def _reader_loop(self) -> None:
        proc = self._proc
        assert proc is not None and proc.stdout is not None
        try:
            async for line in self._iter_stream_lines(
                proc.stdout,
                frame_limit=lambda: self._resident_inventory_frame_limit,
                buffer=self._stdout_frame_buffer,
            ):
                raw = line.decode("utf-8", errors="replace").strip()
                if not raw:
                    continue
                message = json.loads(raw)
                if not isinstance(message, dict):
                    raise ValueError("Codex app-server frame is not an object")
                if (
                    self._resident_thread_started_revision is not None
                    and message.get("method") == "thread/started"
                    and "id" not in message
                    and (connection := self._current_resident_connection()) is not None
                    and connection[1] is proc
                    and connection[3] is asyncio.current_task()
                ):
                    self._resident_thread_started_revision += 1
                from omnigent.usage_export.runtime import (
                    capture_codex_home,
                    capture_enabled,
                    codex_usage_boundary,
                )

                if (
                    capture_enabled()
                    and codex_usage_boundary(message)
                    and self._codex_home_dir is not None
                    and self._usage_session_id is not None
                ):
                    await asyncio.to_thread(
                        capture_codex_home,
                        self._codex_home_dir,
                        self._usage_session_id,
                        "codex-sdk",
                        self.thread_id,
                    )
                if (
                    "id" in message
                    and "method" not in message
                    and ("result" in message or "error" in message)
                ):
                    future = self._pending_requests.pop(int(message["id"]), None)
                    if future is not None and not future.done():
                        future.set_result(message)
                    continue
                # A keep-warm ping fork's stream belongs to the ping, not to
                # the session: divert it before it notes activity or queues.
                keep_warm_fork_id = self._keep_warm_fork_id_for(message)
                if keep_warm_fork_id is not None:
                    queue = self._keep_warm_queues.get(keep_warm_fork_id)
                    if queue is not None:
                        queue.put_nowait(message)
                    continue
                helper_thread_id = self._helper_thread_for(message)
                if helper_thread_id is not None:
                    self._note_helper_frame(message, helper_thread_id)
                    if "id" in message and "method" in message:
                        self._schedule_helper_request(message, helper_thread_id)
                    continue
                if "id" in message and "method" in message and not self._parent_turn_open:
                    self._schedule_helper_request(message, None)
                    continue
                params = message.get("params", {})
                if isinstance(params, dict) and params.get("threadId") == self.thread_id:
                    item = params.get("item", {})
                    turn = params.get("turn", {})
                    turn_id = params.get("turnId") or (
                        turn.get("id") if isinstance(turn, dict) else None
                    )
                    if (
                        turn_id == self.active_turn_id
                        and self.active_turn_id is not None
                        and (
                            message.get("method") == "turn/completed"
                            or (
                                message.get("method") == "turn/failed"
                                and params.get("willRetry") is not True
                            )
                            or (
                                message.get("method") == "item/completed"
                                and isinstance(item, dict)
                                and item.get("phase") == "final_answer"
                            )
                        )
                    ):
                        self._parent_turn_open = False
                self._note_native_activity(message)
                await self._events.put(message)
            self._note_transport_closed("Codex app-server closed stdout", clean_eof=True)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — reader loop logs and exits on any unexpected error  # pragma: no cover - defensive
            logger.debug("Codex App Server reader loop ended: %s", exc)
            self._note_transport_closed(f"Codex app-server reader failed: {exc}", clean_eof=False)
        finally:
            self._stdout_frame_buffer.clear()
            if not self._closing and not self._starting:
                await self._close_signer()

    async def _stderr_loop(self) -> None:
        assert self._proc is not None and self._proc.stderr is not None
        try:
            async for line in self._iter_stream_lines(self._proc.stderr):
                text = line.decode("utf-8", errors="replace").rstrip()
                if not text:
                    continue
                if len(text) >= _STDERR_CHUNK_LIMIT:
                    text = text[:_STDERR_CHUNK_LIMIT] + "...[truncated]"
                self._recent_stderr.append(text)
                if len(self._recent_stderr) > 20:
                    self._recent_stderr.pop(0)
                logger.debug("codex app-server stderr: %s", text)
                self._note_stderr_gateway_error(text)
        except asyncio.CancelledError:
            raise

    def _note_stderr_gateway_error(self, text: str) -> None:
        """Attribute (and, when fatal, arm fast-fail for) a gateway rejection.

        The gateway cause is recorded into the shared watchdog slot the moment
        it is seen, so a stalled turn surfaces the real error. An auth-class
        (401/403) rejection arms fast-fail only once the CLI has also exhausted
        its own retry budget (a final ``Reconnecting N/N``); the two signals can
        arrive in either order, so both are tracked and fast-fail arms when both
        hold — a single blip the CLI recovers from never kills a healthy turn.

        A TLS certificate failure printed by the codex launcher is kept
        separately; it arms fast-fail once Codex reports a connection retry.
        """
        if self._certificate_failure is None:
            failure = detect_certificate_failure(text)
            if failure is not None:
                self._certificate_failure = failure
                logger.warning(
                    "codex launcher reported a TLS certificate failure: %s", failure.evidence
                )
        retry = _CODEX_STDERR_RETRY_EXHAUSTED_RE.search(text)
        if retry is not None and retry.group("n") == retry.group("total"):
            self._saw_retries_exhausted = True
        error = _parse_codex_gateway_error(text)
        if error is not None:
            native_forwarder_health.record_transport_failure(error.detail())
            if error.fatal:
                self._pending_fatal_gateway_error = error
        if self._pending_fatal_gateway_error is not None and self._saw_retries_exhausted:
            self._fatal_gateway_error = self._pending_fatal_gateway_error


@dataclass
class _CodexSessionState:
    app_session: _CodexAppServerSession | None = None
    signature: tuple[str | None, str, str, str] | None = None
    closing: bool = False
    close_task: asyncio.Task[None] | None = None
    codex_path: str | None = None
    launch_env: dict[str, str] | None = None


class _AppSessionFactory(Protocol):
    """Constructor signature shared by ``_CodexAppServerSession`` and test fakes.

    Tests inject this via ``CodexExecutor(app_session_factory=...)`` to
    substitute a stub session (see ``tests/test_codex_executor.py``). The
    Protocol spells out the exact kwargs the factory receives.
    """

    def __call__(
        self,
        *,
        codex_path: str,
        cwd: str | None,
        env: dict[str, str],
        tool_executor: CodexToolExecutor | None,
        raw_elicitation_handler: CodexElicitationHandler | None,
        codex_config_overrides: list[str] | None,
        retry_policy: RetryPolicy,
        disable_native_tools: bool,
        bundle_dir: Path | None,
        skills_filter: str | list[str],
        skills_dir: Path | None,
        os_env: OSEnvSpec | None,
    ) -> _CodexAppServerSession: ...


def _default_app_session_factory(
    *,
    codex_path: str,
    cwd: str | None,
    env: dict[str, str],
    tool_executor: CodexToolExecutor | None,
    raw_elicitation_handler: CodexElicitationHandler | None,
    codex_config_overrides: list[str] | None,
    retry_policy: RetryPolicy,
    disable_native_tools: bool,
    bundle_dir: Path | None,
    skills_filter: str | list[str],
    skills_dir: Path | None = None,
    os_env: OSEnvSpec | None,
    signer_launch_config: SignerLaunchConfig | None = None,
    active_harnesses: Collection[str] | None = None,
) -> _CodexAppServerSession:
    thread_provider = None
    if signer_launch_config is not None:
        thread_provider = _BROKERED_CODEX_PROVIDER_NAME
    elif env.get(BROKERED_CODEX_ENV) == "1":
        thread_provider = _GATEWAY_CODEX_PROVIDER_NAME
    return _CodexAppServerSession(
        codex_path=codex_path,
        active_harnesses=active_harnesses,
        cwd=cwd,
        env=env,
        tool_executor=tool_executor,
        raw_elicitation_handler=raw_elicitation_handler,
        codex_config_overrides=codex_config_overrides,
        retry_policy=retry_policy,
        disable_native_tools=disable_native_tools,
        bundle_dir=bundle_dir,
        skills_filter=skills_filter,
        skills_dir=skills_dir,
        os_env=os_env,
        signer_factory=(
            (lambda: SubprocessModelSigner(signer_launch_config))
            if signer_launch_config is not None
            else None
        ),
        provider_auth_authority=(
            (f"https://{signer_launch_config.routes[0].host}", signer_launch_config.auth_profile)
            if signer_launch_config is not None and signer_launch_config.auth_profile is not None
            else None
        ),
        thread_model_provider=thread_provider,
    )


class CodexExecutor(Executor):
    def __init__(
        self,
        *,
        cwd: str | None = None,
        os_env: OSEnvSpec | None = None,
        model: str | None = None,
        codex_path: str | None = None,
        app_session_factory: _AppSessionFactory | None = None,
        gateway: bool = False,
        brokered_gateway: bool = False,
        databricks_profile: str | None = None,
        model_provider_override: str | None = None,
        gateway_host: str | None = None,
        base_url_override: str | None = None,
        gateway_auth_command: str | None = None,
        gateway_auth_refresh_interval_ms: str | None = None,
        enable_web_search: bool = True,
        disable_native_tools: bool = False,
        retry_policy: RetryPolicy | None = None,
        bundle_dir: Path | None = None,
        agent_name: str | None = None,
        skills_filter: str | list[str] = "all",
        skills_dir: Path | None = None,
        signer_launch_config: SignerLaunchConfig | None = None,
        active_harnesses: Collection[str] | None = None,
    ) -> None:
        """Create a CodexExecutor.

        :param cwd: Working directory for the Codex subprocess.
        :param os_env: Optional OS environment / sandbox spec.
        :param model: Override the model name, e.g. ``"databricks-gpt-5-4-mini"``.
        :param codex_path: Absolute path to a ``codex`` CLI binary.  When
            ``None`` the executor searches ``PATH``.
        :param app_session_factory: Test hook for injecting a stub session.
        :param gateway: When ``True``, route through a vendor-neutral gateway
            (base URL + bearer-token command + model). The Databricks AI
            gateway (Codex Responses API at ``/ai-gateway/codex/v1``) is one
            producer of this transport; generic providers are another.
        :param databricks_profile: Databricks-specific config profile from
            ``~/.databrickscfg``, e.g. ``"<your-profile>"``.  Only used on the
            Databricks producer path (deriving base URL / auth command from
            the profile when not supplied directly, and for token refresh).
            ``None`` falls back to ``DATABRICKS_CONFIG_PROFILE`` then the
            first valid profile.
        :param model_provider_override: A codex ``model_provider`` id to pin
            via a ``-c`` override, e.g. ``"openai"`` (force the built-in
            provider so a custom default in the user's ``~/.codex/config.toml``
            cannot shadow a subscription) or ``"Databricks"`` (a custom
            ``[model_providers.X]`` table from that same file, which this
            executor bridges into the per-session ``CODEX_HOME``). Set from
            ``HARNESS_CODEX_MODEL_PROVIDER``. Mutually exclusive with
            *gateway* — the gateway path pins its own generated provider.
        :param gateway_host: Gateway workspace host origin, e.g.
            ``"https://example.databricks.com"``.  Set from
            ``HARNESS_CODEX_GATEWAY_HOST`` (written by the Omnigent workflow
            layer). When set, skips profile host lookup and requires the
            gateway base URL and auth command values.
        :param base_url_override: Override the Codex gateway base URL instead
            of deriving it from the profile host.  Set from
            ``HARNESS_CODEX_GATEWAY_BASE_URL`` (written by the Omnigent workflow
            layer). Required whenever ``gateway_host`` is set.
        :param gateway_auth_command: Shell command that prints a bearer token,
            e.g.
            ``"databricks auth token --host https://example.databricks.com ..."``
            or ``"printf %s sk-or-..."``. Set from
            ``HARNESS_CODEX_GATEWAY_AUTH_COMMAND``.
        :param gateway_auth_refresh_interval_ms: Refresh cadence as a string,
            e.g. ``"900000"``. Set from
            ``HARNESS_CODEX_GATEWAY_AUTH_REFRESH_INTERVAL_MS``.
        :param enable_web_search: Leave Codex's built-in ``web_search`` tool
            enabled.  Set ``False`` to force the model to use only
            Omnigent-bridged tools.
        :param disable_native_tools: When True, disable supported native
            Codex tools for the turn.
        :param retry_policy: The spec's ``llm.retry`` budget. Threads
            ``policy.codex_cli.env()`` (e.g. ``OPENAI_MAX_RETRIES``,
            ``OPENAI_TIMEOUT``) into the Codex CLI subprocess
            environment so transient gateway failures are retried with
            spec-controlled backoff. ``None`` resolves to
            ``RetryPolicy()`` defaults — see Phase 1f of
            ``designs/RETRY_ACROSS_HARNESSES.md``.
        :param bundle_dir: The agent bundle's extracted on-disk path.
            When set, ``<bundle_dir>/skills/<dir>/SKILL.md`` files are
            symlinked into the per-conversation ``$CODEX_HOME/skills/``
            so Codex auto-discovers them. ``None`` skips bundle-skill
            wiring (host-installed ``~/.codex/skills/`` only, subject to
            ``skills_filter``).
        :param agent_name: Optional agent display name. Reserved for
            future use (e.g. namespacing bundled skills with an
            agent-specific prefix); currently unused by codex.
        :param skills_filter: Host-skill filter (``"all"`` / ``"none"``
            / ``list[str]``). ``"all"`` (default) symlinks every skill
            from sources (bundle skills + ``~/.codex/skills/``) into
            ``$CODEX_HOME/skills/``; ``"none"`` leaves the directory
            empty so Codex sees no skills; a list exposes only the
            named skills (looked up across all sources, bundle wins
            on name conflict).
        :param signer_launch_config: Trusted, non-secret signer authority.
            When set, the default session factory creates a fresh signer for
            each session and Codex is pinned to its endpoint and placeholder.
        :param skills_dir: Runtime-owned skills directory granted only to this session.
        """
        self._cwd = cwd
        self._os_env_spec = os_env
        self._model_override = model
        self._model_provider_override = model_provider_override
        self._gateway = gateway
        self._databricks_profile = databricks_profile
        self._gateway_host = gateway_host.rstrip("/") if gateway_host else None
        self._base_url_override = base_url_override
        self._gateway_auth_command = gateway_auth_command
        self._gateway_auth_refresh_interval_ms = _parse_optional_int(
            gateway_auth_refresh_interval_ms
        )
        self._enable_web_search = enable_web_search
        self._disable_native_tools = disable_native_tools
        self._bundle_dir = bundle_dir
        self._agent_name = agent_name
        self._skills_filter = skills_filter
        self._skills_dir = skills_dir
        self._signer_backed = signer_launch_config is not None
        self._brokered_version_identity: (
            tuple[_CodexBinaryIdentity | None, _CodexBinaryIdentity | None] | None
        ) = None
        resolved_codex = codex_path or _find_codex_cli()
        if not resolved_codex:
            raise ImportError(
                "CodexExecutor requires the 'codex' CLI on PATH. If codex is "
                "installed on a PATH the host daemon didn't inherit (e.g. an "
                f"nvm-managed bin dir), set {_CODEX_PATH_ENV}=/path/to/codex."
            )
        self._codex_path = resolved_codex
        if brokered_gateway and (
            not gateway or gateway_auth_command != BROKERED_CODEX_AUTH_COMMAND
        ):
            raise ValueError("brokered Codex requires gateway routing and placeholder auth")
        self._brokered_gateway = brokered_gateway
        self._env = _clean_codex_env(
            () if brokered_gateway else declared_passthrough(self._os_env_spec)
        )
        if self._brokered_gateway:
            if os_env is None or os_env.sandbox is None or os_env.sandbox.type == "none":
                raise ValueError("brokered Codex gateway requires an active sandbox")
            if enable_web_search or not disable_native_tools:
                raise ValueError(
                    "brokered Codex gateway requires disabled web search and native tools"
                )
            self._env = {
                key: value for key, value in self._env.items() if key in BROKERED_CODEX_ALLOWED_ENV
            }
            self._env[BROKERED_CODEX_ENV] = "1"
        # Retry policy → OpenAI SDK env vars (Codex uses the OpenAI
        # SDK internally). Speculative — empirical audit pending.
        self._retry_policy = retry_policy if retry_policy is not None else RetryPolicy()
        self._env.update(self._retry_policy.codex_cli.env())
        self._codex_config_overrides: list[str] = []
        if self._brokered_gateway:
            self._codex_config_overrides.extend(
                [f"features.{name}=false" for name in _BROKERED_DISABLED_FEATURES]
            )
        if signer_launch_config is not None:
            if os_env is None or os_env.sandbox is None or os_env.sandbox.type == "none":
                raise OSError("signer-backed Codex worker requires an active sandbox")
            if os_env.sandbox.egress_rules:
                raise ValueError(
                    "signer-backed Codex does not support os_env.sandbox.egress_rules; "
                    "brokered sessions are model-only"
                )
            if model is None:
                raise ValueError("signer-backed Codex requires an explicit model")
            if (
                any(
                    value is not None
                    for value in (
                        model_provider_override,
                        gateway_host,
                        base_url_override,
                        gateway_auth_command,
                    )
                )
                or gateway
            ):
                raise ValueError(
                    "signer-backed Codex uses only its trusted endpoint and cannot "
                    "combine with gateway or provider overrides"
                )
            self._codex_config_overrides.extend(
                _brokered_codex_config_overrides(
                    model=model,
                    base_url=signer_launch_config.endpoint,
                )
            )
        if model_provider_override is not None and gateway:
            # Both would fight over model_provider in the -c overrides; the
            # AP producer must emit exactly one routing mechanism.
            raise OSError(
                "CodexExecutor received both gateway=True and "
                "model_provider_override; these routing mechanisms are "
                "mutually exclusive."
            )
        if model_provider_override is not None:
            # Pin the provider by name. json.dumps yields a valid TOML basic
            # string (proper quoting/escaping) for the -c override value.
            self._codex_config_overrides.append(
                f"model_provider={json.dumps(model_provider_override)}"
            )
        # True when the gateway transport was derived from a ~/.databrickscfg
        # profile (no gateway base URL supplied directly). Gates the
        # Databricks-specific default model in :meth:`run_turn`; the neutral
        # generic-provider gateway path leaves this False so it never selects
        # a ``databricks-*`` model.
        self._gateway_uses_databricks_profile = False
        if gateway:
            host = self._gateway_host
            # ``effective_model`` resolves to a concrete model for the codex
            # config. On the Databricks-profile-derivation branch (no gateway
            # host or base URL supplied directly) a ``databricks-*`` default is
            # legitimate Databricks behavior; on the directly-supplied neutral
            # gateway path the Omnigent producer must have resolved a model, and the
            # path never falls back to a ``databricks-*`` model.
            effective_model: str
            if host is None:
                # No gateway host supplied directly: derive the transport from
                # a Databricks profile (the Databricks producer's fallback).
                # Use the profile's own host so the base URL matches the token
                # the profile-pinned auth command mints (not a DATABRICKS_HOST
                # override that would point the base URL at another workspace).
                host = _databricks_gateway_host(databricks_profile)
                if not host:
                    raise OSError(
                        "CodexExecutor(gateway=True) requires gateway credentials via "
                        "the gateway base URL / auth command or a valid "
                        "~/.databrickscfg profile."
                    )
                host = host.rstrip("/")
                base_url = (
                    base_url_override
                    if base_url_override is not None
                    else _databricks_codex_base_url(host)
                )
                auth_command = (
                    gateway_auth_command
                    if gateway_auth_command is not None
                    else _databricks_codex_auth_command(host, databricks_profile)
                )
                # Databricks-profile path: select a gateway endpoint from the
                # catalog when no caller supplied one.
                self._gateway_uses_databricks_profile = True
                effective_model = (
                    model
                    or model_catalog.resolve_catalog_model("databricks", family="openai").model_id
                )
            else:
                if base_url_override is None:
                    raise OSError(
                        "CodexExecutor(gateway=True) with a gateway workspace host "
                        "requires HARNESS_CODEX_GATEWAY_BASE_URL."
                    )
                if gateway_auth_command is None:
                    raise OSError(
                        "CodexExecutor(gateway=True) with a gateway workspace host "
                        "requires HARNESS_CODEX_GATEWAY_AUTH_COMMAND."
                    )
                base_url = base_url_override
                auth_command = gateway_auth_command
                if model is None:
                    # Directly-supplied neutral gateway: the Omnigent producer always
                    # resolves a concrete model (spec > provider default >
                    # catalog default) before spawning. Fail loud rather than
                    # silently selecting a ``databricks-*`` default.
                    raise OSError(
                        "CodexExecutor(gateway=True) with a gateway base URL requires a "
                        "model: the Omnigent producer must resolve one before spawning."
                    )
                effective_model = model
            # ``DATABRICKS_HOST`` is read by the Databricks ``databricks auth
            # token`` fallback auth command; harmless for a generic gateway
            # whose auth command is a static ``printf %s <key>``.
            if not self._brokered_gateway:
                self._env["DATABRICKS_HOST"] = host
            self._codex_config_overrides.extend(
                _databricks_codex_config_overrides(
                    model=effective_model,
                    base_url=base_url,
                    auth_command=auth_command,
                    auth_refresh_interval_ms=self._gateway_auth_refresh_interval_ms,
                )
            )
        if not enable_web_search and signer_launch_config is None:
            # Disable Codex's built-in web_search tool so the model can only reach
            # tools exposed by Omnigent as dynamicTools. The top-level web_search
            # key accepts "live", "cached", or "disabled".
            self._codex_config_overrides.append('web_search="disabled"')
        from omnigent.onboarding.codex_auth_readiness import load_codex_config

        forward_host_provider_env_key(
            self._env,
            self._codex_config_overrides,
            load_codex_config(_codex_home_config_source_from_env() / "config.toml"),
        )
        self._tool_executor: CodexToolExecutor | None = None
        self._raw_elicitation_handler: CodexElicitationHandler | None = None
        self._session_states: dict[str, _CodexSessionState] = {}
        self._context_inventory = CodexContextInventory()
        self._app_session_factory: _AppSessionFactory
        if app_session_factory is not None:
            self._app_session_factory = app_session_factory
        else:
            self._app_session_factory = cast(
                _AppSessionFactory,
                partial(
                    _default_app_session_factory,
                    active_harnesses=active_harnesses,
                    signer_launch_config=signer_launch_config,
                ),
            )

    def supports_streaming(self) -> bool:
        return True

    def supports_tool_calling(self) -> bool:
        return True

    def handles_tools_internally(self) -> bool:
        return True

    def supports_live_message_queue(self) -> bool:
        return True

    def resumes_after_interrupt(self) -> bool:
        return True

    async def interrupt_session(self, session_key: str) -> bool:
        state = self._session_states.get(session_key)
        if state is None or state.app_session is None:
            return False
        try:
            return await asyncio.wait_for(
                state.app_session.interrupt_turn(),
                timeout=_TURN_INTERRUPT_TIMEOUT_S,
            )
        except Exception as exc:  # noqa: BLE001 — interrupt is best-effort
            logger.warning(
                "Codex turn interrupt failed for session %s: %s",
                session_key,
                exc,
            )
        # The turn may still be running, so drop the thread; the next turn starts
        # a fresh one and replays history, including the interruption marker.
        try:
            await self.close_session(session_key)
            return True
        except Exception as exc:  # noqa: BLE001 — close failures surface via False return
            logger.warning(
                "Codex session close after interrupt failed for session %s: %s",
                session_key,
                exc,
            )
            return False

    async def enqueue_session_message(
        self, session_key: str, content: CodexEnqueuedContent
    ) -> bool:
        state = self._session_states.get(session_key)
        if state is None or state.app_session is None:
            return False
        return await state.app_session.enqueue_message(content)

    async def submit_peer_message(
        self, session_key: str, delivery: SDKPeerInput, report: ReportPeerOutcome
    ) -> None:
        state = self._session_states.get(session_key)
        app_session = state.app_session if state is not None else None
        if app_session is None:
            outcome, source = "refused", "codex_no_active_session"
        else:
            try:
                outcome, source = await app_session.steer_peer_message(delivery.text)
            except asyncio.CancelledError:
                await asyncio.shield(
                    report(SDKPeerOutcome.for_input(delivery, "unknown", "codex_steer_cancelled"))
                )
                raise
            except Exception:
                logger.debug("Codex peer submission has no receipt", exc_info=True)
                outcome, source = "unknown", "codex_turn_steer_error"
        await report(SDKPeerOutcome.for_input(delivery, outcome, source))

    async def keep_warm(self, *, attempt_id: str, family: str) -> dict[str, Any]:
        """
        Ping the live Codex session with a guarded ephemeral-fork turn
        (keep-warm).

        Only ever reuses the live app-server subprocess — a ping never
        starts or rebuilds one. A turn in flight, or a ping already running
        on this session, skips ``busy`` without waiting; a real ``run_turn``
        arriving during the ping runs normally (the fork is a separate
        thread whose events ride a separate queue).

        :param attempt_id: Server-allocated ping attempt id, echoed on the
            receipt.
        :param family: Model family from the server; unused — this channel
            only ever serves ``"codex"``.
        :returns: The normalized receipt dict.
        """
        del family
        app_session = self._live_app_session()
        if app_session is None:
            return keep_warm_receipt(attempt_id, outcome="skipped", reason="no_live_client")
        if app_session.active_turn_id is not None:
            return keep_warm_receipt(attempt_id, outcome="skipped", reason="busy")
        if app_session.keep_warm_busy:
            return keep_warm_receipt(attempt_id, outcome="skipped", reason="busy")
        try:
            result = await app_session.keep_warm_ping()
        except Exception:
            logger.exception("codex: keep-warm ping failed")
            return keep_warm_receipt(attempt_id, outcome="failed", reason="harness_error")
        return keep_warm_result_receipt(attempt_id, result)

    async def prepare_context_inventory_v2(
        self, session_id: str, read_id: str, *, timeout_s: float = 5.0
    ) -> Callable[[], ContextEvidenceV2]:
        if not 0 < timeout_s <= 5.0:
            return lambda: unknown_context_evidence_v2(session_id, read_id, "invalid_read_budget")

        def reconcile() -> ContextEvidenceV2:
            reasons = []
            for key, state in self._session_states.items():
                app = state.app_session
                if app is not None and (
                    not isinstance(app, _CodexAppServerSession)
                    or app._context_inventory is not self._context_inventory
                    or app._usage_session_id != key
                ):
                    reasons.append("unbound_executor_context_owner")
                elif isinstance(app, _CodexAppServerSession) and app._resident_maintenance_unknown:
                    reasons.append("maintenance_association_unknown")
            try:
                return ContextEvidenceV2(
                    wire_version=2,
                    read_id=read_id,
                    authority=harness_context_authority_v2(session_id),
                    expected_scopes=(executor_context_scope_v2(session_id),),
                    sources=(
                        self._context_inventory.source(
                            executor_context_scope_v2(session_id),
                            *reasons,
                        ),
                    ),
                )
            except ValueError:
                return unknown_context_evidence_v2(
                    session_id, read_id, "context_identity_conflict"
                )

        return reconcile

    def resident_inventory(self) -> ExecutorResidentInventory | None:
        """Copy registered app-session owners, including unconfirmed closing owners.

        Maintenance attempts remain uncertain after routing retirement. Unregistered
        contexts and cross-owner aliases are not covered; equal IDs stay ambiguous.
        """
        owners: dict[str, tuple[_CodexAppServerSession, list[str], bool]] = {}
        for session_key, state in tuple(self._session_states.items()):
            app = state.app_session
            if app is None:
                continue
            if not isinstance(app, _CodexAppServerSession):
                return None
            identity = app.resident_incarnation_id
            previous = owners.get(identity)
            if previous is None:
                owners[identity] = (app, [session_key], state.closing)
            else:
                if previous[0] is not app:
                    return None
                previous[1].append(session_key)
                owners[identity] = (app, previous[1], previous[2] or state.closing)
        snapshots: list[ExecutorResidentOwner] = []
        for identity, (app, keys, closing) in sorted(owners.items()):
            if app._resident_maintenance_unknown:
                return None
            snapshots.append(
                ExecutorResidentOwner(
                    incarnation_id=identity,
                    session_keys=tuple(sorted(keys)),
                    vendor_context_id=app.thread_id,
                    started=app._started,
                    closing=closing or app._closing,
                    cleanup_complete=app.cleaned,
                    transport_generation=app.resident_connection_generation
                    if not closing
                    else None,
                )
            )
            for attempt, thread_id in app._resident_maintenance.items():
                snapshots.append(
                    ExecutorResidentOwner(
                        incarnation_id=attempt,
                        session_keys=tuple(sorted(keys)),
                        vendor_context_id=thread_id,
                        started=thread_id is not None,
                        closing=closing or app._closing,
                        cleanup_complete=app.cleaned,
                    )
                )
        if len({owner.incarnation_id for owner in snapshots}) != len(snapshots):
            return None
        snapshots.sort(key=lambda owner: owner.incarnation_id)
        context_owners: dict[str, set[str]] = {}
        for owner in snapshots:
            if owner.vendor_context_id is not None:
                context_owners.setdefault(owner.vendor_context_id, set()).add(owner.incarnation_id)
        return ExecutorResidentInventory(
            owners=tuple(snapshots),
            ambiguous_context_ids=tuple(
                sorted(
                    context_id
                    for context_id, identities in context_owners.items()
                    if len(identities) > 1
                )
            ),
        )

    async def prepare_resident_thread_inventory(
        self, *, timeout_s: float = 5.0
    ) -> Callable[[], ExecutorThreadInventorySnapshot]:
        """Read registered clients; reconcile synchronously after other sources await.

        Loaded IDs establish neither independent-context nor alias coverage.
        Maintenance attempts retain separate unknown evidence.
        """
        selected = self.resident_inventory()
        candidates: dict[
            str, tuple[ExecutorResidentOwner, _CodexAppServerSession, Callable[[], bool]]
        ] = {}
        if selected is not None:
            for owner in selected.owners:
                state = self._session_states.get(owner.session_keys[0])
                app = state.app_session if state is not None else None
                if (
                    isinstance(app, _CodexAppServerSession)
                    and app.resident_incarnation_id == owner.incarnation_id
                    and owner.started
                    and not owner.closing
                    and not owner.cleanup_complete
                ):
                    candidates[owner.incarnation_id] = (
                        owner,
                        app,
                        app._resident_transport_guard(),
                    )

        def current(
            candidate: tuple[ExecutorResidentOwner, _CodexAppServerSession, Callable[[], bool]],
        ) -> bool:
            owner, app, guard = candidate
            return guard() and all(
                (state := self._session_states.get(key)) is not None and state.app_session is app
                for key in owner.session_keys
            )

        reads: dict[str, tuple[tuple[str, ...], int]] = {}
        pending = iter(candidates.values())

        async def read_owners() -> None:
            for candidate in pending:
                owner, app, _ = candidate
                inventory = self.resident_inventory()
                if not current(candidate) or inventory is None or owner not in inventory.owners:
                    continue
                ids = await app.read_loaded_thread_ids(timeout_s=timeout_s)
                if ids is not None:
                    revision = app.resident_thread_observation_revision
                    if type(revision) is int and revision >= 0:
                        reads[owner.incarnation_id] = (ids, revision)

        if 0 < timeout_s <= 5.0:
            try:
                async with asyncio.timeout(timeout_s), asyncio.TaskGroup() as workers:
                    for _ in range(min(4, len(candidates))):
                        workers.create_task(read_owners())
            except TimeoutError:
                pass

        def reconcile() -> ExecutorThreadInventorySnapshot:
            inventory = self.resident_inventory()
            ids = (
                tuple(
                    read[0]
                    if (
                        (candidate := candidates.get(owner.incarnation_id)) is not None
                        and candidate[0] == owner
                        and current(candidate)
                        and (read := reads.get(owner.incarnation_id)) is not None
                        and type(revision := candidate[1].resident_thread_observation_revision)
                        is int
                        and revision == read[1]
                    )
                    else None
                    for owner in inventory.owners
                )
                if inventory is not None
                else None
            )
            return ExecutorThreadInventorySnapshot(inventory, ids)

        return reconcile

    def _live_app_session(self) -> _CodexAppServerSession | None:
        """
        Return the live app-server session when one is usable; never starts one.

        :returns: The started, transport-healthy session with a thread, or
            ``None``.
        """
        for state in self._session_states.values():
            app_session = state.app_session
            if app_session is None or app_session.thread_id is None:
                continue
            if not app_session._started or app_session._closing:
                continue
            if app_session._transport_error is not None:
                continue
            return app_session
        return None

    async def close_session(self, session_key: str) -> None:
        state = self._session_states.get(session_key)
        app_session = state.app_session if state is not None else None
        closed_session: _CodexAppServerSession | None = None
        try:
            if state is not None and app_session is not None:
                closed_session = await self._close_state_app_session(state)
        finally:
            if (
                state is not None
                and self._session_states.get(session_key) is state
                and state.app_session is app_session
                and (
                    app_session is None
                    or getattr(app_session, "cleaned", closed_session is app_session)
                )
            ):
                del self._session_states[session_key]

    async def change_approval_mode(self, session_key: str, mode: str) -> bool:
        state = self._session_states.get(session_key)
        if state is None or state.app_session is None:
            return True
        return await state.app_session.change_approval_mode(mode)

    async def close(self) -> None:
        keys = list(self._session_states.keys())
        for key in keys:
            await self.close_session(key)

    async def _close_state_app_session(
        self, state: _CodexSessionState
    ) -> _CodexAppServerSession | None:
        app_session = state.app_session
        if app_session is None:
            return None
        if state.close_task is None:
            state.closing = True
            if isinstance(app_session, _CodexAppServerSession):
                app_session._mark_contexts("closing")
            state.close_task = asyncio.create_task(app_session.close())
        close_task = state.close_task
        try:
            await close_task
        except BaseException:
            if state.close_task is close_task:
                state.close_task = None
            raise
        finally:
            if isinstance(app_session, _CodexAppServerSession):
                app_session._mark_contexts("unknown")
        if state.close_task is close_task:
            state.close_task = None
        return app_session

    async def _ensure_app_session(
        self,
        session_key: str,
        state: _CodexSessionState,
        *,
        signature: tuple[str | None, str, str, str],
        effective_cwd: str,
    ) -> _CodexAppServerSession:
        while True:
            if (
                state.signature == signature
                and state.app_session is not None
                and not state.closing
                and getattr(state.app_session, "_transport_error", None) is None
                and not getattr(state.app_session, "_closing", False)
            ):
                return state.app_session
            if state.app_session is None:
                break
            closed_session = await self._close_state_app_session(state)
            if closed_session is not None and not getattr(closed_session, "cleaned", True):
                raise RuntimeError("previous Codex session cleanup is incomplete")
            if (
                self._session_states.get(session_key) is state
                and state.app_session is closed_session
            ):
                state.app_session = None
                state.signature = None
                state.closing = False
            # Another waiter may have registered a replacement during cleanup.
            state = self._session_states.setdefault(session_key, _CodexSessionState())
        app_session = self._app_session_factory(
            codex_path=state.codex_path or self._codex_path,
            cwd=effective_cwd,
            env=state.launch_env if state.launch_env is not None else self._env,
            tool_executor=self._tool_executor,
            raw_elicitation_handler=self._raw_elicitation_handler,
            codex_config_overrides=self._codex_config_overrides,
            retry_policy=self._retry_policy,
            disable_native_tools=self._disable_native_tools,
            bundle_dir=self._bundle_dir,
            skills_filter=self._skills_filter,
            skills_dir=self._skills_dir,
            os_env=self._os_env_spec,
        )
        if isinstance(app_session, _CodexAppServerSession):
            app_session._usage_session_id = session_key
            app_session._context_inventory = self._context_inventory
            app_session._launch_prepared = state.codex_path is not None
            app_session._pinned_model = signature[0]
        state.app_session = app_session
        state.signature = signature
        return app_session

    async def run_turn(
        self,
        messages: list[Message],
        tools: list[ToolSpec],
        system_prompt: str,
        config: ExecutorConfig | None = None,
    ) -> AsyncIterator[ExecutorEvent]:
        cfg = config or ExecutorConfig()
        session_key = _session_key(messages)
        state = self._session_states.get(session_key) or _CodexSessionState()
        if state.codex_path is None:
            state.launch_env = dict(self._env)
            state.codex_path = await asyncio.to_thread(
                snapshot_codex_binary, self._codex_path, env=state.launch_env
            )
        launch_env = state.launch_env if state.launch_env is not None else self._env
        runtime_path = launch_env.get(CODEX_RUNTIME_BIN_ENV, state.codex_path)
        binary_identity = (
            _codex_binary_identity(state.codex_path),
            _codex_binary_identity(runtime_path),
        )
        # A subscription may pin OpenAI without changing the selected model.
        # Native aliases on custom CLI-config providers defer to their CLI model.
        model = cfg.model or self._model_override
        if self._model_provider_override not in (None, "openai"):
            if not (
                model is not None
                and is_databricks_model_id(model)
                and codex_config_uses_databricks_gateway(
                    _codex_home_config_source_from_env() / "config.toml",
                    self._model_provider_override,
                )
            ):
                model = None
        elif model is None and self._gateway_uses_databricks_profile:
            resolution = await run_sync_on_thread(
                model_catalog.resolve_catalog_model,
                "databricks",
                family="openai",
            )
            model = resolution.model_id
        effective_cwd = (
            self._cwd or (self._os_env_spec.cwd if self._os_env_spec else None) or os.getcwd()
        )
        signature = (
            model,
            system_prompt,
            effective_cwd,
            _tool_signature(tools),
        )
        if self._signer_backed and (
            None in binary_identity or binary_identity != self._brokered_version_identity
        ):
            # This probe precedes app-session construction and any signer or worker start.
            if CODEX_RUNTIME_BIN_ENV in launch_env:
                await _require_brokered_codex_version(state.codex_path, env=launch_env)
            else:
                await _require_brokered_codex_version(state.codex_path)
            validated_identity = (
                _codex_binary_identity(state.codex_path),
                _codex_binary_identity(runtime_path),
            )
            if None not in binary_identity and validated_identity != binary_identity:
                raise RuntimeError("Codex executable changed during brokered version validation")
            self._brokered_version_identity = validated_identity
        state = self._session_states.setdefault(session_key, state)
        try:
            reasoning_effort = validate_effort(
                cfg.extra.get("reasoning_effort"), "codex", CODEX_NATIVE_EFFORTS
            )
        except ValueError as exc:
            yield ExecutorError(message=describe_exception(exc), retryable=False)
            return

        app_session = await self._ensure_app_session(
            session_key,
            state,
            signature=signature,
            effective_cwd=effective_cwd,
        )
        sandbox_mode = _sandbox_mode(self._os_env_spec)

        try:
            async for event in app_session.run_turn(
                messages=messages,
                tools=tools,
                system_prompt=system_prompt,
                model=model,
                cwd=effective_cwd,
                sandbox=sandbox_mode,
                reasoning_effort=reasoning_effort,
                approval_mode=cfg.approval_mode,
                service_tier=cfg.service_tier,
            ):
                yield event
        except (
            HarnessTransportClosedError,
            ProviderAuthRequired,
            HarnessSandboxPreparationError,
            HarnessSandboxValidationError,
        ):
            raise
        except Exception as exc:  # noqa: BLE001 — executor boundary converts any error into an ExecutorError event
            yield ExecutorError(message=f"Codex executor error: {exc}")
