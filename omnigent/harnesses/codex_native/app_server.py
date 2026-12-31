"""Codex app-server process and JSON-RPC client for native TUI sessions."""

from __future__ import annotations

import asyncio
import contextlib
import copy
import hashlib
import json
import logging
import os
import re
import shlex
import signal
import socket
import sqlite3
import sys
import tempfile
import threading
import time
import urllib.parse
import uuid
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Collection,
    Coroutine,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, NoReturn, TypeAlias, cast

import psutil
import tomlkit
import websockets
from cachetools import TTLCache
from websockets.asyncio.client import ClientConnection
from websockets.exceptions import ConnectionClosed

from omnigent._platform import IS_WINDOWS
from omnigent.models import model_catalog
from omnigent.telemetry.surface import CLIENT_SURFACE_ENV_VAR
from omnigent.util.codex_home_lock import (
    ConfigChanged,
    HomeBusy,
    config_journal,
    config_writer,
    copy_config,
    home_lock,
    remove_config,
    write_config,
)
from omnigent.util.json_types import JsonObject as _JsonObject

if TYPE_CHECKING:
    from omnigent.harnesses.codex_native.kit_session_home import (
        KitManagedAppServerLaunch,
        KitSessionBinding,
        KitSessionHomeConfig,
    )
    from omnigent.onboarding.provider_config import ProviderEntry
    from omnigent.spec.types import AgentSpec, RetryPolicy

from omnigent.cli_invocation import cli_invocation
from omnigent.debug_logging import PRIMARY_SESSION_ID_ENV_VAR, debug_event
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.harnesses.codex_egress import CertificateFailure, detect_certificate_failure
from omnigent.harnesses.codex_native.bridge import (
    clear_certificate_failure,
    mirror_applied_codex_settings,
    read_codex_config_model,
    read_codex_home_config_effort,
    read_codex_home_config_model,
    read_unmirrored_codex_settings,
    record_certificate_failure,
    write_codex_context_catalog,
    write_policy_hook_config,
)
from omnigent.harnesses.codex_native.diagnostics import collect_codex_startup_diagnostics
from omnigent.harnesses.codex_native.launch_args import (
    MIN_NATIVE_PROFILE_CODEX_VERSION,
    CodexWorkspaceProfile,
    _codex_resume_permission_params,
    _merge_tables,
    _set_codex_resume_config_param,
    _write_private_config,
    absolute_codex_path,
    canonical_codex_launch_args,
    codex_config_profile,
    codex_workspace_profile,
    codex_workspace_roots,
    compute_codex_profile_config,
    expand_codex_approval_preset,
    materialize_codex_config_profile,
    normalize_codex_permission_launch_args,
    read_codex_mcp_servers,
    reject_reserved_codex_transport_args,
    validate_codex_config_profile_state,
    without_codex_add_dirs,
    without_codex_auto_review_args,
    without_codex_config_profile,
    without_codex_positional_prompt,
)
from omnigent.harnesses.codex_native.launch_args import (
    codex_config_string as _codex_config_string,
)
from omnigent.harnesses.codex_native.process_registry import (
    CodexNativeProcessOwnerLock,
    _RegistryLockTimeout,
    _tagged_process_group_members,
    acquire_codex_native_process_owner_lock,
    codex_model_probe_session_tag,
    codex_native_process_alive_for_state_dir,
    codex_native_session_tag_cmdline_arg,
    log_registry_lock_timeout,
    reap_windows_tagged_processes,
    reconcile_codex_native_process_registry,
    register_codex_native_process,
    unregister_codex_native_process,
)
from omnigent.harnesses.codex_native.stderr_diagnostics import (
    MAX_STDERR_RECORD_BYTES,
    CodexStderrDiagnostics,
    codex_app_server_diagnostic_env,
    report_capture_start_failure,
)
from omnigent.harnesses.codex_native.timeouts import (
    APP_SERVER_READY_TIMEOUT_SECONDS as _APP_SERVER_READY_TIMEOUT_SECONDS,
)
from omnigent.inner import _liveness_exec, _proc
from omnigent.inner._subprocess_lifecycle import await_cleanup_task, subprocess_exited
from omnigent.inner.codex_binary import CODEX_RUNTIME_BIN_ENV, snapshot_codex_binary
from omnigent.inner.codex_config_sync import (
    apply_codex_omnigent_zone,
    codex_omnigent_zone_base_url,
    read_codex_current_route_bytes,
)
from omnigent.inner.codex_executor import (
    _CODEX_ROUTER_HOOK_MODULE,
    CODEX_AGENT_PID_CONFIG_KEY,
    CODEX_PRIMARY_SESSION_ID_CONFIG_KEY,
    _apply_codex_current_route,
    _clean_codex_env,
    _codex_cli_version,
    _codex_endpoint_owns_catalog,
    _codex_home_config_source_from_env,
    _databricks_codex_auth_command,
    _databricks_codex_base_url,
    _databricks_codex_config_overrides,
    _find_codex_cli,
    _populate_codex_home_config,
    _provider_codex_config_overrides,
    codex_extended_catalog_requested,
    codex_minimal_config_requested,
    codex_router_bridge_dir,
    codex_router_hooks_settings,
    codex_router_session_id,
    codex_routing_hook_skip_reason,
    forward_host_provider_env_key,
    materialize_codex_provider_config,
    read_codex_model_catalog,
    strip_codex_agent_pid_env,
    write_codex_hooks_file,
)
from omnigent.inner.databricks_executor import (
    _databricks_gateway_host,
    _read_databrickscfg_host,
)
from omnigent.models.codex_model_vocabulary import codex_spawn_model
from omnigent.native import native_bridge_common, policy_allow_cache
from omnigent.process_logging import (
    DATA_DIR_ENV_VAR,
    harness_stderr_capture_enabled,
    log_info_once,
    log_once,
    redact_log_text,
)
from omnigent.util.reasoning_effort import (
    CODEX_NATIVE_EFFORTS,
    CODEX_PERSISTENT_EFFORT,
    EFFORT_ORDER,
    clamp_effort_for_model,
    codex_catalog_effort_levels,
    codex_model_supports_effort,
    effort_for_model_switch,
)

_logger = logging.getLogger(__name__)


CodexMessage: TypeAlias = _JsonObject
CodexParams: TypeAlias = _JsonObject
# A bound app-server JSON-RPC request coroutine (``client.request`` or the
# SDK executor's ``_request``), so the trust helpers work over either transport.
CodexRequestFn = Callable[[str, CodexParams], Awaitable[CodexMessage]]

_CONNECT_RETRY_DELAY_SECONDS = 0.05
_EFFORT_CATALOG_TIMEOUT_SECONDS = 2.0
_EFFORT_REPAIR_WRITE_TIMEOUT_SECONDS = 2.0
_EFFORT_CONNECT_TIMEOUT_SECONDS = 2.0
_EFFORT_SETTINGS_UPDATE_TIMEOUT_SECONDS = 2.0
_EFFORT_CLOSE_TIMEOUT_SECONDS = 2.0
_MODEL_PROVIDER_READ_TIMEOUT_SECONDS = 2.0
# Codex before 0.166 reports a missing provider as plain configuration-load text,
# e.g. "failed to load configuration: Model provider `Databricks` not found". Only
# that message, optionally followed by one parenthesised detail, names a provider.
_CODEX_LEGACY_MISSING_PROVIDER = re.compile(
    r"^failed to load configuration: Model provider `([^`\n]+)` not found"
    r"(?:\s+\([^\n)]*\))?\s*$"
)
# Model discovery is a best-effort side process whose callers fall back to a
# cached or bundled catalog, so it keeps a short readiness budget.
_CONNECT_TIMEOUT_SECONDS = 10.0
_SESSION_CONNECT_TIMEOUT_SECONDS = 120.0
# Initialization and model/list can stall after the listener becomes ready.
_MODEL_CATALOG_PROBE_TIMEOUT_SECONDS = 30.0
# A cold lookup includes starting the CLI and checking the provider catalog.
_PICKER_CATALOG_WAIT_SECONDS = 6.0
_PROBE_HOME_LOCK_TIMEOUT_SECONDS = 2.0
# Optional attribution gets separate bounds for cold app-server startup and
# config/read. The request stays short even when the server takes time to start.
_PROVIDER_PROBE_STARTUP_TIMEOUT_SECONDS = 2.0
_PROVIDER_PROBE_READ_TIMEOUT_SECONDS = 3.0
_PROVIDER_ATTRIBUTION_WRITE_TIMEOUT_SECONDS = 0.1
_MODEL_DISCOVERY_CACHE_SECONDS = 300.0
_CONTEXT_CATALOG_TIMEOUT_SECONDS = 2.0
_MODEL_DISCOVERY_STDERR_TAIL_BYTES = 64 * 1024
_MODEL_DISCOVERY_STDERR_LINE_CHARS = 500
_DISCOVERY_CLIENT_CLOSE_TIMEOUT_SECONDS = 1.0
# Allow a process-group TERM/KILL sweep and stderr drain before deferring to crash reaping.
_DISCOVERY_PROCESS_STOP_TIMEOUT_SECONDS = 8.0
_discovery_cleanup_tasks: set[asyncio.Task[None]] = set()
# ``codex`` is a wrapper that can exit on SIGTERM while the tree it started
# keeps running, so teardown finishes on the recorded process group: SIGTERM,
# wait out the grace, then SIGKILL whatever is left.
_PROCESS_GROUP_TERM_GRACE_SECONDS = 5.0
_PROCESS_GROUP_KILL_GRACE_SECONDS = 1.0
_PROCESS_GROUP_REAP_POLL_SECONDS = 0.05
_STDERR_CHUNK_LIMIT = 65536
# Codex state dbs in a CODEX_HOME (the suffix is codex's schema generation).
_CODEX_STATE_DB_GLOB = "state_*.sqlite"
_UDS_WEBSOCKET_HANDSHAKE_URI = "ws://localhost/rpc"
# The Codex automatic-title hook reads this to reach the session's app-server.
CODEX_AUTO_TITLE_SOCKET_ENV = "CODEX_AUTO_TITLE_SOCKET_PATH"
_AUTO_TITLE_RELAY_CHUNK_BYTES = 64 * 1024
_MAX_WEBSOCKET_MESSAGE_SIZE_BYTES = 128 << 20
# Disable local keepalive so host stalls do not tear down Codex. A live but
# deadlocked app-server will no longer time out.
_APP_SERVER_PING_INTERVAL_SECONDS: float | None = None
# hooks.json filename written into the private CODEX_HOME registering the
# Omnigent policy hook. Codex discovers it as a ``user``-layer hook
# source on every config load (see codex hooks ``discover_handlers``).
_CODEX_HOOKS_FILE = "hooks.json"
# Module the codex policy command hook runs. Also the marker used to
# identify *our* hooks in ``hooks/list`` output so the trust step never
# auto-trusts unrelated hooks that the user's symlinked ``config.toml``
# might declare.
_POLICY_HOOK_MODULE = "omnigent.harnesses.codex_native.hook"
# Codex-side timeout for the policy hook subprocess. A TOOL_CALL/LLM_REQUEST
# ASK is now resolved server-side: ``POST /policies/evaluate`` parks the gate
# (URL-based elicitation) until a human answers or the deciding policy's
# ``ask_timeout`` elapses, and the hook's own request budget
# (``_EVALUATE_POLICY_TIMEOUT_S``) is a day to match. Codex must wait at least
# as long, or it kills the hook mid-park and the tool runs before the verdict
# arrives — exactly the bug that let sub-agent tool calls slip past the cost
# gate. Held at a day so the server-side ``ask_timeout`` is the single cap,
# mirroring claude-native's ``PermissionRequest`` hook (``timeout: 86400``).
_POLICY_HOOK_TIMEOUT_SECONDS = 86400
# Codex copies a handler's ``statusMessage`` into ``hook/completed``
# ``run.statusMessage``; that is how the forwarder tells the observer's run
# from the policy hook's.
CODEX_TOOL_OBSERVER_STATUS_MESSAGE = "Omnigent tool observer"
# Hook trust statuses that allow a hook to execute (see codex
# ``hook_trust_status``). Anything else means the hook is silently
# skipped — which for a policy gate is a fail-open we must reject.
_TRUSTED_HOOK_STATUSES = frozenset({"trusted", "managed"})
# Minimum codex CLI version whose ``hooks/list`` returns the
# ``currentHash`` / ``trustStatus`` fields the trust handshake needs.
# Below this codex never exposes those fields, so the policy hook can
# never be trusted (it just stays ``untrusted`` and is silently skipped)
# — we detect the old version up front and skip registration with a loud
# warning rather than crash startup on an un-trustable hook.
_MIN_POLICY_HOOK_CODEX_VERSION = (0, 129, 0)
# Minimum codex CLI version that accepts ``--dangerously-bypass-hook-trust``.
# Older binaries exit immediately on the unknown flag, so below this floor
# (including a version we could not parse) the flag is omitted and the
# interactive trust prompt may appear instead.
_MIN_BYPASS_HOOK_TRUST_CODEX_VERSION = (0, 131, 0)
# Codex rejects permission flags on remote resume starting with this release.
_MIN_REMOTE_RESUME_PERMISSION_GUARD_CODEX_VERSION = (0, 154, 0)
# Codex refuses turns on threads recorded under a provider other than its effective one.
_MIN_MODEL_PROVIDER_CHECK_CODEX_VERSION = (0, 166, 0)
# Older Codex binaries do not recognize this feature at config load.
_MIN_MCP_TOOL_LIST_CHANGED_CODEX_VERSION = (0, 164, 0)
_MODEL_MIGRATION_CATALOG_TIMEOUT_SECONDS = 3.0


class CodexAppServerSilentStartTimeout(RuntimeError):
    """Readiness timed out while the app-server process was alive but never initialized.

    Carries the timeout message; ``start()`` respawns the process once and
    turns a second occurrence into a plain ``RuntimeError``.
    """

    def __init__(
        self, message: str, recent_stderr_bytes: int, last_error_type: str | None = None
    ) -> None:
        super().__init__(message)
        # Bytes in the bounded ``recent_stderr`` tail, not the total emitted.
        self.recent_stderr_bytes = recent_stderr_bytes
        # Class name of the last failed probe, e.g. ``"ConnectionRefusedError"``.
        self.last_error_type = last_error_type


# Codex's whole stderr line when the selected model_provider has no table.
_MISSING_MODEL_PROVIDER_LINE = re.compile(r"Error: Model provider `([^`]+)` not found")


class CodexModelProviderMissingError(OmnigentError, RuntimeError):
    """Codex's config selects a model provider that it does not define.

    Coded ``HARNESS_NOT_CONFIGURED``: the ``[model_providers.X]`` table lives
    in the person's own Codex config, so only they can restore it, and a
    terminal start failure shows this message verbatim. Subclasses
    :class:`RuntimeError`, the error ``start()`` raises for an early exit.
    """

    def __init__(self, provider: str, config_path: Path) -> None:
        """
        :param provider: Missing provider id, e.g. ``"Databricks"``.
        :param config_path: Codex config the provider is bridged from, e.g.
            ``Path.home() / ".codex" / "config.toml"``.
        """
        try:
            shown_path = f"~/{config_path.relative_to(Path.home())}"
        except ValueError:
            shown_path = str(config_path)
        super().__init__(
            f"Codex config {shown_path} has no [model_providers.{provider}] table "
            "for the selected model provider. Restore it, or pick another provider "
            "with `omnigent setup`.",
            code=ErrorCode.HARNESS_NOT_CONFIGURED,
        )
        self.provider = provider


def _missing_model_provider(stderr_lines: Sequence[str]) -> str | None:
    """
    Return the provider id Codex reported missing at startup, if any.

    Only the bare form counts: ``error loading default config after config
    error: ...`` is a legacy-profile failure with a different remedy.

    :param stderr_lines: Recent app-server stderr lines, oldest first.
    :returns: The provider id, e.g. ``"Databricks"``, or ``None``.
    """
    for line in reversed(stderr_lines):
        match = _MISSING_MODEL_PROVIDER_LINE.fullmatch(line.strip())
        if match is not None:
            return match.group(1)
    return None


@dataclass
class _CodexModelDiscoveryProcess:
    """Short-lived Codex process, its bounded stderr drain and crash-reap registration."""

    process: asyncio.subprocess.Process
    stderr_tail: asyncio.Task[str]
    session_tag: str | None = None
    owner_lock: CodexNativeProcessOwnerLock | None = None
    process_group_id: int | None = None
    liveness_fd: int | None = None


def _string_object_dict(value: object) -> _JsonObject | None:
    """Return *value* as a string-keyed object mapping when valid."""
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        return None
    return cast("_JsonObject", value)


def _object_list(value: object) -> list[object] | None:
    """Return *value* as an object list when valid."""
    if not isinstance(value, list):
        return None
    return cast("list[object]", value)


def _enable_codex_mcp_tool_refresh(
    config_overrides: Sequence[str],
    codex_version: tuple[int, int, int] | None,
    config_profile: str | None,
) -> list[str]:
    """Enable live MCP catalog refresh only on Codex versions that support it."""
    overrides = list(config_overrides)
    if codex_version is None or codex_version < _MIN_MCP_TOOL_LIST_CHANGED_CODEX_VERSION:
        return overrides
    key = "features.mcp_tool_list_changed"
    profile_key = (
        f"profiles.{config_profile}.{key}"
        if config_profile and re.fullmatch(r"[A-Za-z0-9_-]+", config_profile)
        else None
    )
    overrides = [
        override
        for override in overrides
        if override.split("=", 1)[0].strip() not in {key, profile_key}
    ]
    overrides.append(f"{key}=true")
    if profile_key:
        overrides.append(f"{profile_key}=true")
    return overrides


def _format_codex_version(version: tuple[int, int, int] | None) -> str:
    """
    Render a parsed codex version tuple for log / error messages.

    :param version: Version tuple, e.g. ``(0, 129, 0)``, or ``None`` when
        the version could not be determined.
    :returns: A dotted string, e.g. ``"0.129.0"``, or ``"unknown"`` for
        ``None``.
    """
    if version is None:
        return "unknown"
    return ".".join(str(part) for part in version)


#: Omnigent tools the framework pre-approves so codex never raises an
#: interactive prompt for them: the rename keeps a session's title current on
#: any session, and the handover asks for a turn-end rotation whose prompt
#: would land with nobody watching the terminal. The two read tools retain
#: their server-side authorization checks.
_FRAMEWORK_APPROVED_TOOLS: tuple[str, ...] = (
    "sys_session_get_history",
    "sys_standing_approval_read",
    "sys_session_rename",
    "sys_session_handover",
    # Omnigent still asks for approval before these mutations.
    "sys_scheduled_task_create",
    "sys_scheduled_task_update",
)

#: Additionally pre-approved for an auto-harness Smart Routing session, whose
#: spawns the router may move onto the counterpart harness family: these four
#: carry out that cross-harness redirect end to end — discover the agent, start
#: the routed child, deliver the task, collect its result. Without the last one
#: the redirect stalls on an approval prompt nobody is watching. A plain or
#: pinned session can never receive a redirect, so it gets none of them and its
#: approval surface stays a plain codex session's. Mirrors the claude-native
#: ``_ROUTED_SPAWN_ALLOWED_TOOLS`` gate.
_ROUTED_SPAWN_APPROVED_TOOLS: tuple[str, ...] = (
    "sys_session_create",
    "sys_session_open",
    "sys_agent_list",
    "sys_session_send",
    "sys_read_inbox",
)


def framework_approved_tools(*, routed_spawns: bool) -> tuple[str, ...]:
    """
    Name the Omnigent tools this session pre-approves in codex.

    :param routed_spawns: ``True`` for an auto-harness Smart Routing session,
        which also needs the cross-harness redirect toolkit.
    :returns: Tool names, in the order their approval tables are written.
    """
    if not routed_spawns:
        return _FRAMEWORK_APPROVED_TOOLS
    return (*_FRAMEWORK_APPROVED_TOOLS, *_ROUTED_SPAWN_APPROVED_TOOLS)


def _codex_mcp_server_config_section(
    bridge_dir: Path,
    python_executable: str | None = None,
    *,
    routed_spawns: bool = False,
) -> str:
    """
    Build the generated Codex MCP server TOML section.

    :param bridge_dir: Bridge directory containing ``bridge.json`` and
        ``tool_relay.json``.
    :param python_executable: Python executable for serve-mcp, e.g.
        ``"/path/to/.venv/bin/python"``. ``None`` uses
        :data:`sys.executable`.
    :param routed_spawns: ``True`` for an auto-harness Smart Routing session,
        which pre-approves the cross-harness redirect tools too.
    :returns: TOML text for ``[mcp_servers.omnigent]`` and its
        framework-managed tool approvals.
    """
    python = python_executable or sys.executable
    args = [
        "-I",
        "-m",
        "omnigent.harnesses.claude_native.bridge",
        "serve-mcp",
        "--bridge-dir",
        str(bridge_dir),
    ]
    args_toml = ", ".join(json.dumps(a) for a in args)
    approvals = "\n".join(
        f'[mcp_servers.omnigent.tools.{tool}]\napproval_mode = "approve"\n'
        for tool in framework_approved_tools(routed_spawns=routed_spawns)
    )
    relay_data_dir = native_bridge_common.native_bridge_data_dir()
    return (
        f"[mcp_servers.omnigent]\n"
        f"command = {json.dumps(python)}\n"
        # Codex sets this per MCP server. Allow the longest relay budget
        # (sys_session_update) to finish and return its result.
        f"tool_timeout_sec = 1110\n"
        f"args = [{args_toml}]\n"
        f"env = {{ {DATA_DIR_ENV_VAR} = {json.dumps(str(relay_data_dir))} }}\n\n"
        f"{approvals}"
    )


# Top-level ``model_reasoning_effort = "<value>"`` line, capturing the value so
# it can be clamped to one the pinned model accepts. Tolerates a trailing comment.
_EFFORT_KEY_RE = re.compile(r'^(\s*model_reasoning_effort\s*=\s*")([^"]*)("\s*(?:#.*)?)$')


@config_writer("codex_home", home=True)
def _pin_codex_config_model(codex_home: Path, model: str) -> None:
    """
    Write *model* as the top-level ``model`` key in the session config.toml.

    The per-session ``config.toml`` starts as a copy of the user's shared
    one, so its ``model`` line is whatever the user last ran — NOT this
    session's launch model. The forwarder mirrors that file into
    ``model_override`` and the cost gate's hook reads it, so without this
    seed a per-dispatch model override is silently misreported (live-caught:
    a child launched on ``databricks-gpt-5-4-mini`` was mirrored back as the
    shared file's stale ``gpt-5.5``). An in-TUI ``/model`` later overwrites
    the same line, so user switches still win.

    :param codex_home: Private per-session ``CODEX_HOME`` directory.
    :param model: Validated model id to pin.
    """
    from omnigent.util.reasoning_effort import clamp_effort_for_model

    config_path = codex_home / "config.toml"
    _materialize_config_symlink(config_path)
    existing = config_path.read_text(encoding="utf-8") if config_path.exists() else ""
    pin_line = f"model = {json.dumps(model)}"
    lines = existing.splitlines()
    replaced = False
    for i, line in enumerate(lines):
        if line.startswith("["):
            break
        if re.match(r"^model\s*=", line):
            lines[i] = pin_line
            replaced = True
            continue
        # The config copies the user's default effort (e.g. xhigh), which the
        # pinned model may reject (GLM has no xhigh). Clamp it to a value the
        # model accepts rather than 400 the turn.
        effort_match = _EFFORT_KEY_RE.match(line)
        if effort_match:
            clamped = clamp_effort_for_model(effort_match.group(2), model)
            if clamped and clamped != effort_match.group(2):
                lines[i] = f"{effort_match.group(1)}{clamped}{effort_match.group(3)}"
    if not replaced:
        lines.insert(0, pin_line)
    write_config(config_path, "\n".join(lines) + "\n")


@config_writer("codex_home", home=True)
def _pin_codex_config_effort(codex_home: Path, effort: str, model: str | None) -> None:
    """
    Write *effort* as the top-level ``model_reasoning_effort`` in the session config.

    Like the model line, the copied ``model_reasoning_effort`` is whatever the
    user last ran — NOT this session's persisted effort. Both the app-server
    and the ``--remote`` TUI read this file when the thread is created, so
    without the seed a session created or forked with an explicit effort runs
    (and its TUI footer reports) the shared default until a web turn re-applies
    it via ``thread/settings/update``. An in-TUI ``/effort`` later overwrites
    the same line, so user switches still win.

    :param codex_home: Private per-session ``CODEX_HOME`` directory.
    :param effort: Validated effort to pin, e.g. ``"ultra"``.
    :param model: Pinned model id, or ``None``; the effort is clamped to a
        level that model accepts (GLM has no ``xhigh``).
    """
    from omnigent.util.reasoning_effort import clamp_effort_for_model

    config_path = codex_home / "config.toml"
    _materialize_config_symlink(config_path)
    existing = config_path.read_text(encoding="utf-8") if config_path.exists() else ""
    clamped = clamp_effort_for_model(effort, model) or effort
    pin_line = f"model_reasoning_effort = {json.dumps(clamped)}"
    lines = existing.splitlines()
    replaced = False
    for i, line in enumerate(lines):
        if line.startswith("["):
            break
        # Rewrite the value in place so the line's indentation and trailing
        # comment survive, as the model pin's clamp does; a value the regex
        # cannot parse (e.g. single-quoted) is replaced wholesale.
        effort_match = _EFFORT_KEY_RE.match(line)
        if effort_match:
            lines[i] = f"{effort_match.group(1)}{clamped}{effort_match.group(3)}"
            replaced = True
            break
        if re.match(r"^\s*model_reasoning_effort\s*=", line):
            lines[i] = pin_line
            replaced = True
            break
    if not replaced:
        lines.insert(0, pin_line)
    write_config(config_path, "\n".join(lines) + "\n")


@config_writer("codex_home", home=True)
def _pin_codex_config_service_tier(codex_home: Path, speed: str) -> None:
    """Pin the session's speed before any TOML table in its private config."""
    from omnigent.session_default_modes import codex_service_tier

    tier = codex_service_tier(speed)
    config_path = codex_home / "config.toml"
    _materialize_config_symlink(config_path)
    existing = config_path.read_text(encoding="utf-8") if config_path.exists() else ""
    document = tomlkit.parse(existing) if existing else tomlkit.document()
    # A root key; tomlkit keeps it ahead of every table and leaves quoted keys
    # and multiline strings alone.
    document["service_tier"] = tier
    write_config(config_path, tomlkit.dumps(document))


@config_writer("config_path")
def _materialize_config_symlink(config_path: Path) -> None:
    """
    Replace a symlinked session ``config.toml`` with a private copy.

    Same dance as the MCP injection: never edit the user's real config.toml
    through the link.

    :param config_path: The session config path, e.g. ``CODEX_HOME/config.toml``.
    """
    if not config_path.is_symlink():
        return
    target = config_path.resolve()
    if target.is_file():
        copy_config(target, config_path)
    else:
        remove_config(config_path)


_NO_INSTRUCTION_BASE_OVERRIDE = object()


@config_writer("codex_home", home=True)
def _sync_codex_developer_instructions(
    codex_home: Path,
    instructions: str | None,
    *,
    use_current_base: bool = False,
    preserve_current_edit: bool = False,
    base_override: object = _NO_INSTRUCTION_BASE_OVERRIDE,
    previous_instructions: str | None = None,
) -> None:
    """Synchronize the agent's authored instructions in the private Codex config.

    Codex's top-level ``developer_instructions`` setting is additive to its
    built-in operating instructions. The collaboration-mode field is not: a
    non-null value replaces the mode's defaults. The private session config
    therefore stores the user's original value in a sidecar, then derives the
    active value from that base on every launch. A launch that carries agent
    instructions appends them to that base; a launch without them restores the
    base alone.

    :param codex_home: Private per-session ``CODEX_HOME`` directory.
    :param instructions: The agent's raw authored instructions
        (``AgentSpec.instructions``) for this launch, or ``None``.
    :param use_current_base: Compose from the current config value without
        replacing the saved user base. Profile startup uses this after
        materializing the selected profile layer.
    :param preserve_current_edit: If the current value differs from the last
        value written by this helper, promote it to the saved user base before
        restoring that base. Profile startup uses this before changing layers.
    :param base_override: Migrated user base to journal atomically with the
        config update. Ignored once an instruction journal exists.
    :param previous_instructions: Agent instructions expected in a legacy
        pre-journal value while restoring its user base.
    :returns: None.
    """
    addition = instructions.strip() if instructions else ""
    previous_addition = previous_instructions.strip() if previous_instructions else addition
    config_path = codex_home / "config.toml"
    state_path = codex_home / ".omnigent-developer-instructions-state.toml"
    legacy_base_path = codex_home / ".omnigent-developer-instructions-base"
    _materialize_config_symlink(config_path)
    existing = config_path.read_text(encoding="utf-8") if config_path.exists() else ""
    try:
        document = tomlkit.parse(existing) if existing else tomlkit.document()
    except Exception:
        _logger.warning(
            "Could not synchronize native Codex agent instructions: invalid private config",
            exc_info=True,
        )
        return
    current = document.get("developer_instructions")
    if current is not None and not isinstance(current, str):
        _logger.warning(
            "Could not synchronize native Codex agent instructions: "
            "developer_instructions is not a string"
        )
        return
    current_base = current.strip() if isinstance(current, str) else ""
    if state_path.exists():
        try:
            state = tomlkit.parse(state_path.read_text()).unwrap()
        except tomlkit.exceptions.TOMLKitError as error:
            raise ValueError(f"Invalid Codex developer-instruction state: {state_path}") from error
        if not all(isinstance(state.get(key), str) for key in ("base", "applied")):
            raise ValueError(f"Invalid Codex developer-instruction state: {state_path}")
        base = state["base"]
        if "pending" in state:
            if not isinstance(state["pending"], str):
                raise ValueError(f"Invalid Codex developer-instruction state: {state_path}")
            if current_base not in (state["applied"], state["pending"]):
                raise ValueError(
                    "Codex developer instructions changed during an incomplete update: "
                    f"{state_path}"
                )
        elif preserve_current_edit and current_base != state["applied"]:
            applied = state["applied"]
            if applied and current_base.startswith(f"{applied}\n\n"):
                appended = current_base[len(applied) :].strip()
                base = f"{base}\n\n{appended}" if base else appended
            else:
                base = current_base
    elif base_override is not _NO_INSTRUCTION_BASE_OVERRIDE:
        if not isinstance(base_override, str):
            raise TypeError("Codex developer-instruction base override must be a string")
        base = base_override
    elif legacy_base_path.exists():
        base = legacy_base_path.read_text(encoding="utf-8")
        if preserve_current_edit:
            generated_active = (
                f"{base}\n\n{previous_addition}"
                if base and previous_addition
                else base or previous_addition
            )
            if generated_active and current_base.startswith(f"{generated_active}\n\n"):
                appended = current_base[len(generated_active) :].strip()
                base = f"{base}\n\n{appended}" if base else appended
            elif current_base not in {base, generated_active}:
                base = current_base
    else:
        base = current_base
        # A previous Omnigent build may have appended the same instructions
        # without writing the sidecar. Recover the user-authored
        # prefix instead of permanently capturing the combined value as base.
        if addition and base == addition:
            base = ""
        elif addition and base.endswith(f"\n\n{addition}"):
            base = base[: -len(addition)].rstrip()
    composition_base = current_base if use_current_base else base
    active = (
        f"{composition_base}\n\n{addition}"
        if composition_base and addition
        else composition_base or addition
    )
    if active:
        document["developer_instructions"] = active
    elif "developer_instructions" in document:
        del document["developer_instructions"]
    pending_state = tomlkit.dumps({"base": base, "applied": current_base, "pending": active})
    final_state = tomlkit.dumps({"base": base, "applied": active})
    with config_journal(state_path):
        _write_private_config(state_path, pending_state)
        _write_private_config(config_path, tomlkit.dumps(document))
        _write_private_config(state_path, final_state)


def _migrate_profile_instruction_base(
    codex_home: Path,
    source_home: Path,
    state: dict[str, object],
    agent_instructions: str | None,
) -> object:
    """Move developer instructions out of profile state written by older builds."""
    base = state.get("base")
    applied = state.get("applied")
    if not isinstance(base, dict) or not isinstance(applied, dict):
        return _NO_INSTRUCTION_BASE_OVERRIDE
    old_base = base.get("developer_instructions")
    old_applied = applied.get("developer_instructions")
    if "developer_instructions" not in applied:
        return _NO_INSTRUCTION_BASE_OVERRIDE
    base_path = codex_home / ".omnigent-developer-instructions-base"
    saved_base = base_path.read_text(encoding="utf-8") if base_path.exists() else ""
    config_path = codex_home / "config.toml"
    document = tomlkit.parse(config_path.read_text()) if config_path.exists() else {}
    current = document.get("developer_instructions")
    current_instructions = current.strip() if isinstance(current, str) else ""
    candidate = old_base.strip() if isinstance(old_base, str) else ""
    applied_instructions = old_applied.strip() if isinstance(old_applied, str) else ""
    addition = agent_instructions.strip() if agent_instructions else ""
    generated_values = {applied_instructions, saved_base}
    generated_active_values: set[str] = set()
    if addition:
        generated_active_values = {
            f"{value}\n\n{addition}" if value else addition
            for value in (applied_instructions, saved_base)
        }
        generated_values.update(generated_active_values)
    generated = current_instructions in generated_values
    appended_edit = next(
        (
            current_instructions[len(value) :].strip()
            for value in generated_active_values
            if value and current_instructions.startswith(f"{value}\n\n")
        ),
        "",
    )
    if (
        (generated or appended_edit)
        and saved_base
        and (candidate == saved_base or candidate.startswith(f"{saved_base}\n\n"))
    ):
        source_path = source_home / "config.toml"
        try:
            source = tomlkit.parse(source_path.read_text()) if source_path.exists() else {}
        except (OSError, tomlkit.exceptions.TOMLKitError) as error:
            raise ValueError(
                f"Cannot migrate Codex profile instructions from {source_path}"
            ) from error
        else:
            source_instructions = source.get("developer_instructions")
            candidate = source_instructions.strip() if isinstance(source_instructions, str) else ""
    if appended_edit:
        candidate = f"{candidate}\n\n{appended_edit}" if candidate else appended_edit
    elif not generated:
        candidate = current_instructions
    return candidate


_NO_PROFILE_INSTRUCTIONS = object()


def _selected_profile_instructions(
    source_home: Path,
    profile: str | None,
    codex_version: tuple[int, int, int] | None,
) -> object:
    """Read a selected profile's instruction value for interrupted-start recovery."""
    if profile is None:
        return _NO_PROFILE_INSTRUCTIONS
    if codex_version is None or codex_version >= (0, 134, 0):
        document = tomlkit.parse((source_home / f"{profile}.config.toml").read_text()).unwrap()
    else:
        source_path = source_home / "config.toml"
        source = tomlkit.parse(source_path.read_text()).unwrap() if source_path.exists() else {}
        profiles = source.get("profiles")
        document = profiles.get(profile) if isinstance(profiles, dict) else None
        if not isinstance(document, dict):
            raise ValueError(f"Codex config profile {profile!r} does not exist")
    if not isinstance(document, dict):
        return _NO_PROFILE_INSTRUCTIONS
    value = document.get("developer_instructions", _NO_PROFILE_INSTRUCTIONS)
    return value.strip() if isinstance(value, str) else value


@config_writer("codex_home", home=True)
def _materialize_codex_profile_for_start(
    codex_home: Path,
    source_home: Path,
    profile: str | None,
    *,
    codex_version: tuple[int, int, int] | None,
    agent_instructions: str | None = None,
) -> bool:
    """Materialize one profile after restoring the prior instruction base.

    The profile and developer-instruction sidecars both derive ``config.toml``.
    Restore the previous instruction base before changing profile layers, then
    tell the caller to capture the newly selected layer before appending this
    launch's agent instructions.

    :returns: Whether agent instructions should compose from the materialized
        profile layer while retaining the separately saved user base.
    """
    profile_state_path = codex_home / ".omnigent-config-profile.toml"
    profile_state_exists = profile_state_path.exists()
    compose_profile_instructions = profile is not None or profile_state_exists
    selected_instructions = _selected_profile_instructions(source_home, profile, codex_version)
    migrated_instruction_base: object = _NO_INSTRUCTION_BASE_OVERRIDE
    if profile_state_exists:
        validate_codex_config_profile_state(codex_home)
        try:
            state = tomlkit.parse(profile_state_path.read_text()).unwrap()
        except tomlkit.exceptions.TOMLKitError:
            state = None
        if isinstance(state, dict):
            state_is_valid = all(
                isinstance(state.get(key), dict) for key in ("base", "applied")
            ) and ("pending" not in state or isinstance(state["pending"], dict))
            if state_is_valid:
                migrated_instruction_base = _migrate_profile_instruction_base(
                    codex_home, source_home, state, agent_instructions
                )
    if compose_profile_instructions:
        config_path = codex_home / "config.toml"
        try:
            current_config = tomlkit.parse(config_path.read_text()) if config_path.exists() else {}
        except tomlkit.exceptions.TOMLKitError:
            current_config = {}
        current_instructions = current_config.get("developer_instructions")
        current_matches_profile = isinstance(current_instructions, str) and (
            current_instructions.strip() == selected_instructions
        )
        _sync_codex_developer_instructions(
            codex_home,
            None,
            preserve_current_edit=(
                migrated_instruction_base is _NO_INSTRUCTION_BASE_OVERRIDE
                and not current_matches_profile
            ),
            base_override=migrated_instruction_base,
            previous_instructions=agent_instructions,
        )
    materialize_codex_config_profile(
        codex_home,
        source_home,
        profile,
        codex_version=codex_version,
    )
    return compose_profile_instructions


def _codex_model_catalog_entry(catalog: object, model: str) -> dict[str, object] | None:
    """Return the catalog entry naming *model*, across both Codex schemas."""
    if isinstance(catalog, dict):
        models = catalog.get("models")
    else:
        models = catalog
    if not isinstance(models, list):
        return None
    from omnigent.models.codex_model_vocabulary import comparable_model_id

    model_key = comparable_model_id(model)
    for entry in models:
        if not isinstance(entry, dict):
            continue
        names = (entry.get("slug"), entry.get("id"), entry.get("model"))
        if not any(
            isinstance(name, str) and comparable_model_id(name) == model_key for name in names
        ):
            continue
        return entry
    return None


def _codex_model_upgrade_target(catalog: object, model: str) -> str | None:
    """Return Codex's replacement for *model*, when the catalog declares one."""
    entry = _codex_model_catalog_entry(catalog, model)
    if entry is None:
        return None
    upgrade_info = entry.get("upgradeInfo")
    if isinstance(upgrade_info, dict):
        target = upgrade_info.get("model") or upgrade_info.get("id")
    else:
        upgrade = entry.get("upgrade")
        if isinstance(upgrade, dict):
            target = upgrade.get("model") or upgrade.get("id")
        else:
            target = upgrade
    if not isinstance(target, str):
        return None
    from omnigent.models.codex_model_vocabulary import comparable_model_id

    if target and comparable_model_id(target) != comparable_model_id(model):
        return target
    return None


def clamp_codex_effort_for_model(
    effort: str | None, model: str | None, catalog: object
) -> str | None:
    """Apply gateway caps, then choose the nearest advertised effort, with ties downward.

    Codex's catalog cannot lift a deployment's backend restrictions. Accept
    both ``model/list`` and ``codex debug models`` catalogs; missing or unusable
    capabilities retain the gateway-capped effort, never another model's ladder.
    """
    effort = clamp_effort_for_model(effort, model)
    if effort is None or model is None:
        return effort
    advertised = codex_catalog_effort_levels(model, catalog, allow_default=False)
    if not advertised:
        return effort
    clamp_order = (*EFFORT_ORDER, CODEX_PERSISTENT_EFFORT)
    supported = [
        value
        for value in clamp_order
        if value in advertised and clamp_effort_for_model(value, model) == value
    ]
    if not supported or effort in supported or effort not in clamp_order:
        return effort
    target = clamp_order.index(effort)
    resolved = min(supported, key=lambda value: abs(clamp_order.index(value) - target))
    log_once(
        _logger,
        logging.INFO,
        "Adjusted Codex reasoning effort for model %s: %s -> %s",
        model,
        effort,
        resolved,
    )
    return resolved


_effort_catalog_cache: TTLCache[str, list[_JsonObject]] = TTLCache(maxsize=128, ttl=60.0)
# Models a fresh catalog lacked, so an unlisted model does not refetch on every turn.
_effort_catalog_misses: TTLCache[str, set[str]] = TTLCache(maxsize=128, ttl=60.0)


async def resolve_codex_effort_for_model(
    client: CodexAppServerClient,
    effort: str | None,
    model: str | None,
    *,
    transport: str | None = None,
) -> str:
    """Resolve against live capabilities, reusing successful discovery for one minute.

    A transport key lets successive turn clients share the catalog for their
    app-server. New server transports and expired entries fetch fresh rows;
    discovery failures are never cached. Explicit levels retain the gateway
    fallback; resets raise without a discoverable model default because Codex
    treats a null effort in ``thread/settings/update`` as unchanged.
    """
    catalog = _effort_catalog_cache.get(transport) if transport is not None else None
    if (
        catalog is not None
        and transport is not None
        and model
        and _codex_model_catalog_entry(catalog, model) is None
        and model not in _effort_catalog_misses.get(transport, ())
    ):
        catalog = None  # The cached rows may predate this model, so refetch them.
    if model and catalog is None:
        try:
            catalog = await asyncio.wait_for(
                list_codex_model_options(client, include_hidden=True),
                timeout=_EFFORT_CATALOG_TIMEOUT_SECONDS,
            )
            # Empty startup catalogs can recover; retry instead of hiding later metadata.
            if transport is not None and catalog:
                _effort_catalog_cache[transport] = catalog
                if _codex_model_catalog_entry(catalog, model) is None:
                    _effort_catalog_misses.setdefault(transport, set()).add(model)
        except Exception:  # noqa: BLE001 — discovery must not prevent a turn
            log_once(
                _logger,
                logging.WARNING,
                "Could not read Codex model capabilities for effort validation (transport=%s)",
                transport,
                exc_info=True,
            )
    if effort is None:
        entry = _codex_model_catalog_entry(catalog, model) if model else None
        if entry is None:
            # Name the cause, since an unreachable server and an unlisted model differ.
            raise ValueError(
                "Could not read the Codex model catalog to resolve the default effort"
                if model and catalog is None
                else f"Codex model capabilities unavailable for {model!r}"
            )
        default = entry.get("defaultReasoningEffort", entry.get("default_reasoning_level"))
        if not isinstance(default, str) or not default:
            raise ValueError("Codex model catalog did not provide a default reasoning effort")
        effort = default
    return clamp_codex_effort_for_model(effort, model, catalog) or effort


def _codex_model_upgrade_metadata_is_malformed(entry: dict[str, object]) -> bool:
    """Return whether declared migration metadata lacks a usable target."""
    upgrade_info = entry.get("upgradeInfo")
    if upgrade_info is not None:
        if not isinstance(upgrade_info, dict):
            return True
        target = upgrade_info.get("model") or upgrade_info.get("id")
        return not isinstance(target, str) or not target

    upgrade = entry.get("upgrade")
    if upgrade is None:
        return False
    if isinstance(upgrade, str):
        return not upgrade
    if isinstance(upgrade, dict):
        target = upgrade.get("model") or upgrade.get("id")
        return not isinstance(target, str) or not target
    return True


@config_writer("codex_home", home=True)
def _acknowledge_codex_model_migration(codex_home: Path, model: str, target: str) -> None:
    """Suppress one model-migration prompt in a private runner-owned config."""
    config_path = codex_home / "config.toml"
    existing = config_path.read_text(encoding="utf-8") if config_path.exists() else ""
    document = tomlkit.parse(existing) if existing else tomlkit.document()
    notice = document.get("notice")
    if notice is None:
        notice = tomlkit.table()
        document["notice"] = notice
    migrations = notice.get("model_migrations")
    if migrations is None:
        migrations = tomlkit.table()
        notice["model_migrations"] = migrations
    migrations[model] = target
    write_config(config_path, tomlkit.dumps(document))


@config_writer("codex_home", home=True)
def _inject_mcp_server_config(
    codex_home: Path,
    bridge_dir: Path,
    python_executable: str | None = None,
    *,
    mcp_servers: _JsonObject,
    routed_spawns: bool = False,
) -> None:
    """
    Refresh user MCPs and inject Omnigent's relay into the private config.

    Writes a ``[mcp_servers.omnigent]`` section that points Codex
    at the ``serve-mcp`` subprocess. This supplements the ``-c``
    overrides (which ``codex app-server`` may not honor) by writing
    directly to the config file. The write is idempotent so terminal
    relaunches do not corrupt TOML with duplicate table headers.

    :param codex_home: Private per-session CODEX_HOME directory.
    :param bridge_dir: Bridge directory containing ``bridge.json``
        and ``tool_relay.json``.
    :param python_executable: Python executable for serve-mcp.
        ``None`` uses :data:`sys.executable`.
    :param mcp_servers: Current source-owned MCP inventory, including profile overrides.
    :param routed_spawns: ``True`` for an auto-harness Smart Routing session,
        which pre-approves the cross-harness redirect tools too.
    :returns: None.
    """
    config_path = codex_home / "config.toml"
    document = (
        tomlkit.parse(config_path.read_text(encoding="utf-8"))
        if config_path.exists()
        else tomlkit.document()
    )
    # Replace, rather than merge, so deleted servers and fields do not survive.
    servers = {name: config for name, config in mcp_servers.items() if name != "omnigent"}
    document.pop("mcp_servers", None)
    if servers:
        document["mcp_servers"] = servers
    apply_codex_omnigent_zone(document)
    updated = tomlkit.dumps(document).rstrip()
    section = _codex_mcp_server_config_section(
        bridge_dir, python_executable, routed_spawns=routed_spawns
    )
    rendered = f"{updated}\n\n{section}" if updated else section
    _write_private_config(config_path, rendered)


class CodexThreadRouteError(RuntimeError):
    """The Codex thread did not match its verified launch route."""


class CodexAppServerResponseError(RuntimeError):
    """Structured JSON-RPC error returned by the Codex app-server."""

    def __init__(self, error: object) -> None:
        """Preserve the JSON-RPC code and message while remaining a RuntimeError."""
        self.error = error
        self.code: int | None = None
        self.message: str | None = None
        if isinstance(error, dict):
            code = error.get("code")
            message = error.get("message")
            self.code = code if isinstance(code, int) else None
            self.message = message if isinstance(message, str) else None
        super().__init__(str(error))


#: Codex ``-32600`` messages for a thread with no active turn at all. The
#: superseded-turn rejection (``expected active turn id ... but found ...``) is
#: separate because a newer turn is still live there.
_NO_ACTIVE_TURN_MESSAGES = frozenset({"no active turn to steer", "no active turn to interrupt"})


def is_stale_active_turn_error(error: CodexAppServerResponseError) -> bool:
    """Whether Codex rejected a turn id that ended or was replaced.

    Codex 0.154.0 returns ``-32600`` with no ``data`` for these errors, so this
    depends on its steer/interrupt message wording, including quoted turn ids.

    :param error: Structured JSON-RPC response error.
    :returns: ``True`` only for an ended or superseded active turn.
    """
    if error.code != -32600 or error.message is None:
        return False
    message = error.message.strip().casefold()
    return message in _NO_ACTIVE_TURN_MESSAGES or (
        "expected active turn id" in message and "but found" in message
    )


def is_no_active_turn_error(error: CodexAppServerResponseError) -> bool:
    """Whether Codex rejected because the thread has no active turn at all.

    This is the subset of :func:`is_stale_active_turn_error` where the turn
    genuinely ended. It excludes the superseded-turn rejection (``expected
    active turn id ... but found ...``), where a newer turn is still live.

    :param error: Structured JSON-RPC response error.
    :returns: ``True`` only when no turn is currently active.
    """
    if error.code != -32600 or error.message is None:
        return False
    message = error.message.strip().casefold()
    return message in _NO_ACTIVE_TURN_MESSAGES


#: JSON-RPC internal-error code codex returns when its thread-store fails.
_CODEX_INTERNAL_ERROR_CODE = -32603

#: JSON-RPC invalid-request code codex returns for protocol-level rejections.
_CODEX_INVALID_REQUEST_CODE = -32600
_CODEX_INVALID_PARAMS_CODE = -32602

#: Substring in codex's ``-32603`` message when its thread-store cannot
#: load/resume a thread's rollout — stable across the wrapper phrasings
#: different codex versions use (``failed to read thread: …`` vs
#: ``error resuming thread: …``).
_CODEX_THREAD_STORE_ERROR = "thread-store internal error"

#: Substring in codex's ``-32600`` message when a thread's paginated-history
#: lineage points at a source rollout in the older, non-paginated format.
_CODEX_PAGINATED_LINEAGE_ERROR = "source rollout is not paginated"


#: Substring in codex's ``-32600`` message when ``thread/resume`` finds no
#: rollout for the thread id.
_CODEX_NO_ROLLOUT_ERROR = "no rollout found for thread id"


def is_missing_rollout_error(exc: BaseException) -> bool:
    """
    Whether a ``thread/resume`` failure says codex found no rollout for the thread.

    The runner writes the rollout before resuming, so this is either codex not
    having indexed the file yet or codex skipping a file it cannot read.

    :param exc: The exception raised by the resume request.
    :returns: ``True`` for codex's ``-32600 no rollout found`` refusal.
    """
    return (
        isinstance(exc, CodexAppServerResponseError)
        and exc.code == _CODEX_INVALID_REQUEST_CODE
        and exc.message is not None
        and _CODEX_NO_ROLLOUT_ERROR in exc.message
    )


#: Substring in codex's ``-32600`` message when another app-server still holds
#: the thread being resumed.
_CODEX_ACTIVE_WRITER_ERROR = "already has an active writer"


def is_active_writer_error(exc: BaseException) -> bool:
    """
    Whether a ``thread/resume`` failure says another app-server holds the thread.

    A runner replaced moments ago may still be starting its own app-server for
    the same session, so the conflict clears once that process is reaped.

    :param exc: The exception raised by the resume request.
    :returns: ``True`` for codex's ``-32600 … already has an active writer``.
    """
    return (
        isinstance(exc, CodexAppServerResponseError)
        and exc.code == _CODEX_INVALID_REQUEST_CODE
        and exc.message is not None
        and _CODEX_ACTIVE_WRITER_ERROR in exc.message
    )


def codex_resume_current_model_provider(exc: BaseException) -> str | None:
    """
    Return the provider Codex requires after a ``thread/resume`` provider refusal.

    Codex 0.166+ resumes a thread only under its effective provider, and a
    managed config layer can outrank the launch's ``-c model_provider`` pin.
    Both an ordinary mismatch and a managed-policy conflict name that provider.

    :param exc: The exception raised by the resume request.
    :returns: Codex's required provider, e.g. ``"Databricks"``, or ``None`` for
        any other failure.
    """
    if not isinstance(exc, CodexAppServerResponseError) or exc.code != _CODEX_INVALID_REQUEST_CODE:
        return None
    data = exc.error.get("data") if isinstance(exc.error, dict) else None
    if not isinstance(data, dict):
        return None
    error_type = data.get("type")
    if error_type == "modelProviderMismatch":
        current = data.get("currentModelProvider")
    elif error_type == "modelProviderPolicyConflict":
        current = data.get("requiredModelProvider")
    else:
        return None
    return current if isinstance(current, str) and current else None


def codex_resume_unconfigured_model_provider(exc: BaseException) -> str | None:
    """
    Return the thread's provider when ``thread/resume`` refuses it as unconfigured.

    Codex 0.166+ refuses a thread whose recorded provider has no
    ``[model_providers.X]`` table, even when the resume names a configured
    provider — e.g. a thread started under ``Databricks`` resumed after the
    host switched to ``omnigent_databricks``.

    :param exc: The exception raised by the resume request.
    :returns: The thread's unconfigured provider, e.g. ``"Databricks"``, or
        ``None`` for any other failure.
    """
    if not isinstance(exc, CodexAppServerResponseError) or exc.code != _CODEX_INVALID_REQUEST_CODE:
        return None
    data = exc.error.get("data") if isinstance(exc.error, dict) else None
    if not isinstance(data, dict) or data.get("type") != "modelProviderNotConfigured":
        return None
    missing = data.get("modelProvider")
    return missing if isinstance(missing, str) and missing else None


def codex_resume_legacy_unconfigured_model_provider(exc: BaseException) -> str | None:
    """
    Return the provider a pre-0.166 ``thread/resume`` refused as unconfigured.

    Older Codex reports the same condition as a plain configuration-load
    failure with no structured ``data``: ``failed to load configuration: Model
    provider `Databricks` not found``. Those builds also keep a thread's
    provider in their own state, so rewriting the rollout cannot move the
    thread; the caller reports the diagnosis instead of retrying.

    :param exc: The exception raised by the resume request.
    :returns: The missing provider, e.g. ``"Databricks"``, or ``None`` for any
        other failure.
    """
    if not isinstance(exc, CodexAppServerResponseError) or exc.code != _CODEX_INVALID_REQUEST_CODE:
        return None
    message = exc.message
    if message is None:
        return None
    matched = _CODEX_LEGACY_MISSING_PROVIDER.match(message)
    return matched.group(1) if matched is not None else None


def _codex_unconfigured_provider_error(provider: str) -> OmnigentError:
    """Build the diagnosed refusal for a thread whose provider is gone."""
    return OmnigentError(
        f"Cannot resume Codex thread: provider {provider!r} is no longer configured. "
        "Restore its provider configuration and retry this session.",
        code=ErrorCode.HARNESS_NOT_CONFIGURED,
    )


def is_project_hooks_config_refusal(exc: BaseException) -> bool:
    """Identify a project hooks path failure from Codex's pre-input config check."""
    return (
        isinstance(exc, CodexAppServerResponseError)
        and exc.code == _CODEX_INVALID_REQUEST_CODE
        and exc.message is not None
        and exc.message.startswith(
            "failed to load configuration: Failed to read project hooks config file "
        )
        and exc.message.endswith("/.codex/config.toml: Not a directory (os error 20)")
    )


async def _codex_effective_model_provider(client: CodexAppServerClient, cwd: Path) -> str | None:
    """
    Read the provider Codex runs for *cwd*, or ``None`` when it cannot be read.

    :param client: Connected app-server client.
    :param cwd: Working directory whose config layers apply.
    :returns: The effective provider id, e.g. ``"omnigent_databricks"``.
    """
    try:
        response = await asyncio.wait_for(
            client.request("config/read", {"includeLayers": False, "cwd": str(cwd)}),
            timeout=_MODEL_PROVIDER_READ_TIMEOUT_SECONDS,
        )
    except (CodexAppServerResponseError, OSError, TimeoutError):
        _logger.warning("Could not read Codex's effective model provider", exc_info=True)
        return None
    result = response.get("result")
    config = result.get("config") if isinstance(result, dict) else None
    effective = config.get("model_provider") if isinstance(config, dict) else None
    return effective if isinstance(effective, str) and effective else None


def is_server_draining_error(error: CodexAppServerResponseError) -> bool:
    """Whether Codex explicitly refused this RPC before submitting its input."""
    return (
        error.code == _CODEX_INVALID_REQUEST_CODE
        and error.message == "Server is draining; retry after reconnecting"
    )


def input_too_large_limits(error: CodexAppServerResponseError) -> tuple[int, int] | None:
    """Read the sizes when Codex refused turn input as too large to accept.

    Codex validates ``turn/start`` and ``turn/steer`` input before submitting
    it, answering ``-32602`` with ``data.input_error_code == "input_too_large"``,
    so nothing reached the thread.

    :param error: Structured JSON-RPC response error.
    :returns: ``(actual_chars, max_chars)`` for that refusal, ``(0, 0)`` when it
        omits the sizes, or ``None`` for any other error.
    """
    if error.code != _CODEX_INVALID_PARAMS_CODE:
        return None
    data = error.error.get("data") if isinstance(error.error, dict) else None
    if not isinstance(data, dict) or data.get("input_error_code") != "input_too_large":
        return None
    actual = data.get("actual_chars")
    limit = data.get("max_chars")
    if isinstance(actual, int) and isinstance(limit, int):
        return actual, limit
    return 0, 0


def is_compaction_steer_refusal(error: CodexAppServerResponseError) -> bool:
    """Whether Codex refused input because its active task is compaction."""
    if error.code != _CODEX_INVALID_REQUEST_CODE or error.message != "cannot steer a compact turn":
        return False
    data = error.error.get("data") if isinstance(error.error, dict) else None
    info = data.get("codexErrorInfo") if isinstance(data, dict) else None
    refusal = info.get("activeTurnNotSteerable") if isinstance(info, dict) else None
    return isinstance(refusal, dict) and refusal.get("turnKind") == "compact"


def is_unreadable_thread_error(exc: BaseException) -> bool:
    """
    Whether a ``thread/resume`` failure means codex cannot load the thread.

    Codex answers ``-32603`` with a ``thread-store internal error`` when it
    cannot load or resume a thread's rollout JSONL — e.g. a large transcript
    whose multibyte character straddles a read-buffer boundary is rejected as
    invalid UTF-8 (``failed to read thread: …``), or a rollout record it
    cannot resume (``error resuming thread: …``). It answers ``-32600`` with
    ``source rollout is not paginated`` when the thread's paginated-history
    lineage points at a rollout in the older format. Retrying never resumes
    such a thread, unlike any other refused resume (``-32600``, e.g. another
    writer holds the thread) that clears once the holder exits.

    :param exc: The exception raised by the resume request, e.g. a
        :class:`CodexAppServerResponseError`.
    :returns: ``True`` when only a fresh thread can carry the session on.
    """
    if not isinstance(exc, CodexAppServerResponseError) or exc.message is None:
        return False
    if exc.code == _CODEX_INTERNAL_ERROR_CODE:
        return _CODEX_THREAD_STORE_ERROR in exc.message
    if exc.code == _CODEX_INVALID_REQUEST_CODE:
        return _CODEX_PAGINATED_LINEAGE_ERROR in exc.message
    return False


class CodexAppServerClient:
    """JSON-RPC client for a Codex app-server.

    Connects via Unix socket (``socket_path``) or TCP websocket
    (``ws_url``). Exactly one must be provided.

    :param socket_path: App-server Unix socket path, e.g.
        ``"/tmp/codex.sock"``.
    :param ws_url: App-server WebSocket URL, e.g.
        ``"ws://127.0.0.1:9876"``.
    :param client_name: App-server client name for the initialize
        handshake, e.g. ``"omnigent-codex-native"``.
    """

    def __init__(
        self,
        socket_path: Path | None = None,
        *,
        ws_url: str | None = None,
        client_name: str = "omnigent",
    ) -> None:
        if socket_path is None and ws_url is None:
            raise ValueError("CodexAppServerClient requires socket_path or ws_url")
        self._socket_path = socket_path
        self._ws_url = ws_url
        self._client_name = client_name
        self._ws: ClientConnection | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._pending_requests: dict[int, asyncio.Future[CodexMessage]] = {}
        # ``None`` marks the end of the event stream (reader exited).
        self._events: asyncio.Queue[CodexMessage | None] = asyncio.Queue()
        self._next_id = 1
        self._connection_generation = 0
        self._established_connection: tuple[int, ClientConnection, asyncio.Task[None]] | None = (
            None
        )
        self._subscribed_thread_ids: set[str] = set()
        self.initialize_result: _JsonObject | None = None

    async def connect(self) -> None:
        """
        Connect to the app-server and run the initialize handshake.

        :returns: None.
        """
        self._connection_generation += 1
        generation = self._connection_generation
        self._established_connection = None
        if self._ws_url is not None:
            self._ws = await websockets.connect(
                self._ws_url,
                open_timeout=_SESSION_CONNECT_TIMEOUT_SECONDS,
                max_size=_MAX_WEBSOCKET_MESSAGE_SIZE_BYTES,
                compression=None,
                ping_interval=_APP_SERVER_PING_INTERVAL_SECONDS,
            )
        else:
            self._ws = await websockets.unix_connect(
                path=str(self._socket_path),
                open_timeout=_SESSION_CONNECT_TIMEOUT_SECONDS,
                uri=_UDS_WEBSOCKET_HANDSHAKE_URI,
                max_size=_MAX_WEBSOCKET_MESSAGE_SIZE_BYTES,
                compression=None,
                ping_interval=_APP_SERVER_PING_INTERVAL_SECONDS,
            )
        # Fresh queue per connection so a previous stream's end marker
        # cannot end this connection's consumers.
        self._events = asyncio.Queue()
        self._subscribed_thread_ids = set()
        self._reader_task = asyncio.create_task(
            self._reader_loop(),
            name="codex-native-app-server-reader",
        )
        websocket, reader = self._ws, self._reader_task
        init_response = await self.request(
            "initialize",
            {
                "clientInfo": {
                    "name": self._client_name,
                    "version": "0.1",
                },
                "capabilities": {
                    "experimentalApi": True,
                },
            },
        )
        init_result = init_response.get("result")
        self.initialize_result = init_result if isinstance(init_result, dict) else None
        await self.notify("initialized")
        if (
            self._connection_generation == generation
            and self._ws is websocket
            and self._reader_task is reader
        ):
            self._established_connection = (generation, websocket, reader)

    async def close(self) -> None:
        """
        Close the app-server client connection.

        :returns: None.
        """
        self._connection_generation += 1
        self._established_connection = None
        try:
            if self._reader_task is not None:
                self._reader_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, ConnectionClosed):
                    await self._reader_task
        finally:
            for future in self._pending_requests.values():
                if not future.done():
                    future.cancel()
            self._pending_requests.clear()
            try:
                if self._ws is not None:
                    await self._ws.close()
            finally:
                self._ws = None
                self._reader_task = None

    async def request(
        self,
        method: str,
        params: CodexParams,
    ) -> CodexMessage:
        return await self._request_unobserved(method, params)

    async def _request_unobserved(self, method: str, params: CodexParams) -> CodexMessage:
        """
        Send one JSON-RPC request and wait for its response.

        :param method: App-server method, e.g. ``"thread/start"``.
        :param params: JSON-serializable method parameters.
        :returns: Decoded response envelope.
        :raises CodexAppServerResponseError: If the app-server returns an error.
        """
        if self._ws is None:
            raise RuntimeError("Codex app-server client is not connected")
        request_id = self._next_id
        self._next_id += 1
        loop = asyncio.get_running_loop()
        future: asyncio.Future[CodexMessage] = loop.create_future()
        self._pending_requests[request_id] = future
        rpc_identity = f"Codex app-server RPC: method={method} request_id={request_id}"
        try:
            try:
                await self._ws.send(
                    json.dumps(
                        {
                            "id": request_id,
                            "method": method,
                            "params": params,
                        }
                    )
                )
            except (OSError, ConnectionClosed) as send_error:
                send_error.add_note(f"{rpc_identity} phase=send")
                raise
            if self._reader_task is not None:
                await asyncio.wait(
                    (future, self._reader_task), return_when=asyncio.FIRST_COMPLETED
                )
                if not future.done():
                    raise self._disconnected_before_response(method, rpc_identity)
            response = await future
        finally:
            self._pending_requests.pop(request_id, None)
            future.cancel()
        error = response.get("error")
        if error:
            exc = CodexAppServerResponseError(error)
            exc.add_note(rpc_identity)
            raise exc
        if method in {"thread/start", "thread/resume"}:
            result = response.get("result")
            thread = result.get("thread") if isinstance(result, dict) else None
            thread_id = thread.get("id") if isinstance(thread, dict) else params.get("threadId")
            if isinstance(thread_id, str) and thread_id:
                self._subscribed_thread_ids.add(thread_id)
        return response

    def _disconnected_before_response(self, method: str, rpc_identity: str) -> ConnectionError:
        """
        Build the error for an RPC whose reader exited before its response.

        The reader's own failure becomes the cause, and the note records the
        websocket close code without addresses, close reasons or payloads.

        :param method: App-server method, e.g. ``"turn/start"``.
        :param rpc_identity: Method and request id note, e.g.
            ``"Codex app-server RPC: method=turn/start request_id=2"``.
        :returns: Connection error chained to the reader's failure, if any.
        """
        reader = self._reader_task
        reader_error = (
            reader.exception() if reader is not None and not reader.cancelled() else None
        )
        close_code = self._ws.close_code if self._ws is not None else None
        error = ConnectionError(f"Codex app-server disconnected before responding to {method}")
        error.__cause__ = reader_error
        error.add_note(f"{rpc_identity} phase=response close_code={close_code}")
        return error

    def is_subscribed_to_thread(self, thread_id: str) -> bool:
        """
        Return whether this connection already receives a thread's notifications.

        Codex sends turn and item notifications only to connections that
        started or resumed the thread.

        :param thread_id: Codex thread id, e.g. ``"thread_123"``.
        :returns: ``True`` after a successful ``thread/start`` or
            ``thread/resume`` for the thread on this connection.
        """
        return thread_id in self._subscribed_thread_ids

    async def notify(self, method: str, params: CodexParams | None = None) -> None:
        """
        Send one JSON-RPC notification.

        :param method: App-server notification method, e.g.
            ``"initialized"``.
        :param params: Optional JSON-serializable notification params.
        :returns: None.
        """
        if self._ws is None:
            raise RuntimeError("Codex app-server client is not connected")
        message: CodexMessage = {"method": method}
        if params is not None:
            message["params"] = params
        await self._ws.send(json.dumps(message))

    async def respond(self, request_id: int | str, result: CodexParams) -> None:
        """
        Send one JSON-RPC result for an app-server request.

        Codex app-server can send server-to-client requests on the
        same websocket, such as ``mcpServer/elicitation/request``.
        The forwarder handles those requests through Omnigent and replies
        with this method using Codex's original request id.

        :param request_id: JSON-RPC id from the Codex request, e.g.
            ``7`` or ``"7"``.
        :param result: JSON-serializable result payload for that
            request.
        :returns: None.
        :raises RuntimeError: If the app-server client is not
            connected.
        """
        if self._ws is None:
            raise RuntimeError("Codex app-server client is not connected")
        await self._ws.send(json.dumps({"id": request_id, "result": result}))

    async def iter_events(self) -> AsyncIterator[CodexMessage]:
        """
        Yield app-server notifications until the connection closes.

        Delivers notifications buffered before the stream ended, then
        terminates once the reader is gone (disconnect, reader failure,
        or client close), so waiting consumers wake instead of blocking
        forever on events that can no longer arrive.

        :returns: Async iterator of notification envelopes.
        """
        while True:
            message = await self._events.get()
            if message is None:
                # Re-signal so every other waiting or future consumer ends too.
                self._events.put_nowait(None)
                return
            yield message

    async def _reader_loop(self) -> None:
        """
        Read messages from the websocket and route responses/events.

        :returns: None.
        """
        websocket = self._ws
        assert websocket is not None
        cancelled = False
        failure: Exception | None = None
        try:
            async for raw in websocket:
                if not isinstance(raw, str):
                    continue
                decoded: object = json.loads(raw)
                message = _string_object_dict(decoded)
                if message is None:
                    _logger.warning("Ignoring non-object Codex app-server message")
                    continue
                if (
                    "id" in message
                    and "method" not in message
                    and ("result" in message or "error" in message)
                ):
                    raw_id = message["id"]
                    request_id: int | None = None
                    if isinstance(raw_id, int):
                        request_id = raw_id
                    elif isinstance(raw_id, str):
                        with contextlib.suppress(ValueError):
                            request_id = int(raw_id)
                    future = (
                        self._pending_requests.pop(request_id, None)
                        if request_id is not None
                        else None
                    )
                    if future is not None and not future.done():
                        future.set_result(message)
                    continue
                await self._events.put(message)
        except asyncio.CancelledError:
            cancelled = True
            raise
        except ConnectionClosed:
            raise
        except Exception as exc:
            failure = exc
            raise
        finally:
            # Cancellation is our own close(); anything else ends the forwarder,
            # so record why the stream stopped.
            if failure is not None:
                _logger.warning(
                    "Codex app-server reader failed with the socket still open",
                    exc_info=(type(failure), failure, failure.__traceback__),
                    extra=debug_event("codex_app_server_reader_failed"),
                )
            elif not cancelled:
                _logger.warning(
                    "Codex app-server connection closed: code=%s reason=%r",
                    websocket.close_code,
                    websocket.close_reason,
                    extra=debug_event(
                        "codex_app_server_connection_closed",
                        close_code=websocket.close_code,
                        close_reason=websocket.close_reason,
                    ),
                )
            # Wake iter_events() consumers: no further events can arrive.
            self._events.put_nowait(None)


def _codex_rejects_request_field(exc: CodexAppServerResponseError, field: str) -> bool:
    """Recognize both JSON-RPC and serde errors from older parameter schemas."""
    return exc.code == -32602 or (
        exc.code == -32600 and f"unknown field `{field}`" in (exc.message or "")
    )


def codex_rejects_request_method(exc: CodexAppServerResponseError, method: str) -> bool:
    """Recognize JSON-RPC and serde errors from an app-server that lacks ``method``.

    :param exc: Structured JSON-RPC error returned for the request.
    :param method: App-server method the request used, e.g. ``"thread/goal/get"``.
    :returns: ``True`` when the server does not implement the method.
    """
    return exc.code == -32601 or (
        exc.code == -32600 and f"unknown variant `{method}`" in (exc.message or "")
    )


async def list_codex_model_options(
    client: CodexAppServerClient, *, include_hidden: bool = False
) -> list[_JsonObject]:
    """Read models from an initialized Codex app-server client.

    :param client: Connected Codex app-server client.
    :param include_hidden: Include models omitted from the picker but still runnable.
    :returns: Raw ``model/list`` rows in Codex preference order.
    :raises ValueError: When Codex returns a malformed response.
    """
    options: list[_JsonObject] = []
    cursor: str | None = None
    include_hidden_supported = True
    while True:
        params: CodexParams = {"includeHidden": include_hidden} if include_hidden_supported else {}
        if cursor is not None:
            params["cursor"] = cursor
        try:
            response = await client.request("model/list", params)
        except CodexAppServerResponseError as exc:
            if not include_hidden_supported or not _codex_rejects_request_field(
                exc, "includeHidden"
            ):
                raise
            # Older servers list visible models by default but reject this field.
            include_hidden_supported = False
            if include_hidden:
                log_once(
                    _logger,
                    logging.INFO,
                    "Codex model/list rejected includeHidden; hidden model capabilities "
                    "are unavailable from this server",
                )
            continue
        result = response.get("result")
        if not isinstance(result, dict):
            raise ValueError("Codex model/list result must be an object")
        data = result.get("data")
        if not isinstance(data, list):
            raise ValueError("Codex model/list data must be a list")
        for raw_model in data:
            if not isinstance(raw_model, dict):
                raise ValueError("Codex model/list item must be an object")
            options.append(raw_model)
        next_cursor = result.get("nextCursor")
        if next_cursor is None:
            return options
        if not isinstance(next_cursor, str) or not next_cursor:
            raise ValueError("Codex model/list nextCursor must be a string or null")
        cursor = next_cursor


_model_discovery_cache: TTLCache[str, tuple[_JsonObject, ...]] = TTLCache(
    maxsize=8,
    ttl=_MODEL_DISCOVERY_CACHE_SECONDS,
)


async def discover_codex_model_options(*, codex_path: str | None = None) -> list[_JsonObject]:
    """Query the installed Codex CLI's credential-free compatibility catalog.

    Starts a short-lived app-server with an empty private ``CODEX_HOME`` and
    no provider overrides. The resulting ``model/list`` is Codex's own curated
    compatibility set; callers can intersect it with a provider's live
    availability without exposing provider credentials to the subprocess.

    :param codex_path: Optional Codex executable override.
    :returns: Raw visible ``model/list`` rows in Codex preference order.
    :raises ImportError: When the Codex CLI is unavailable.
    :raises RuntimeError: When the discovery app-server exits before connecting.
    :raises TimeoutError: When the discovery app-server does not become ready.
    """
    from omnigent.models.model_catalog_store import fingerprint_of

    resolved_codex = codex_path or _find_codex_cli()
    if not resolved_codex:
        raise ImportError("Native Codex model discovery requires the 'codex' CLI on PATH.")
    command_identity = _codex_app_server_command_identity()
    cache_key = (
        fingerprint_of(resolved_codex, *command_identity) if command_identity else resolved_codex
    )
    cached = _model_discovery_cache.get(cache_key)
    if cached is not None:
        return [dict(option) for option in cached]

    with tempfile.TemporaryDirectory(prefix="omnigent-codex-model-discovery-") as raw_dir:
        root = Path(raw_dir)
        codex_home = root / "codex-home"
        codex_home.mkdir(mode=0o700)
        env = _clean_codex_env()
        for name in tuple(env):
            if name.startswith("OPENAI_") or name in {
                "DATABRICKS_BEARER",
                "DATABRICKS_CODEX_TOKEN",
            }:
                env.pop(name)
        env["CODEX_HOME"] = str(codex_home)
        async with _discovery_app_server_client(
            codex_path=resolved_codex,
            env=env,
            cwd=root,
            client_name="omnigent-codex-model-discovery",
        ) as client:
            options = await list_codex_model_options(client)

    _model_discovery_cache[cache_key] = tuple(dict(option) for option in options)
    return options


@contextlib.asynccontextmanager
async def _discovery_app_server_client(
    *,
    codex_path: str,
    env: dict[str, str],
    cwd: Path,
    client_name: str,
    config_overrides: Sequence[str] = (),
    launch_args: Sequence[str] = (),
    startup_timeout: float | None = None,
) -> AsyncIterator[CodexAppServerClient]:
    """Run a short-lived loopback app-server and yield a connected client.

    :raises RuntimeError: When the app-server exits before connecting.
    :raises TimeoutError: When the app-server does not become ready.
    """
    port = _allocate_loopback_port()
    listen_url = f"ws://127.0.0.1:{port}"
    discovery: _CodexModelDiscoveryProcess | None = None
    client: CodexAppServerClient | None = None
    try:
        async with asyncio.timeout(startup_timeout):
            discovery = await _start_codex_model_discovery_process(
                codex_path=codex_path,
                listen_url=listen_url,
                env=env,
                cwd=cwd,
                config_overrides=config_overrides,
                launch_args=launch_args,
                registry_deadline=(
                    time.monotonic() + startup_timeout if startup_timeout is not None else None
                ),
            )
            await _wait_for_discovery_listener(discovery, port)
            client = CodexAppServerClient(ws_url=listen_url, client_name=client_name)
            await client.connect()
        yield client
    finally:
        try:
            if client is not None:
                await _finish_discovery_cleanup(
                    client.close(), "client close", _DISCOVERY_CLIENT_CLOSE_TIMEOUT_SECONDS
                )
        finally:
            if discovery is not None:
                await _finish_discovery_cleanup(
                    _stop_codex_model_discovery_process(discovery),
                    "process stop",
                    _DISCOVERY_PROCESS_STOP_TIMEOUT_SECONDS,
                )


async def _finish_discovery_cleanup(
    cleanup: Coroutine[None, None, None], phase: str, timeout: float
) -> None:
    """Bound the caller's wait, even while cleanup unwinds after cancellation."""

    async def supervise() -> None:
        worker = _own_discovery_cleanup(cleanup, name=f"codex-discovery-{phase.replace(' ', '-')}")
        try:
            done, _ = await asyncio.wait({worker}, timeout=timeout)
            if worker not in done:
                _logger.info("Codex discovery %s timed out after %.1fs", phase, timeout)
            elif worker.cancelled():
                _logger.info("Codex discovery %s failed (CancelledError)", phase)
            else:
                worker.result()
        except Exception as exc:  # noqa: BLE001 - cleanup must preserve the probe's result
            _logger.info("Codex discovery %s failed (%s)", phase, type(exc).__name__)
        finally:
            if not worker.done():
                worker.cancel()

    supervisor = _own_discovery_cleanup(supervise(), name="codex-discovery-cleanup")
    await asyncio.shield(supervisor)


def _own_discovery_cleanup(
    cleanup: Coroutine[None, None, None], *, name: str
) -> asyncio.Task[None]:
    """Keep mandatory cleanup alive after the launch stops waiting for it."""
    task = asyncio.create_task(cleanup, name=name)
    _discovery_cleanup_tasks.add(task)

    def finished(task: asyncio.Task[None]) -> None:
        _discovery_cleanup_tasks.discard(task)
        if not task.cancelled():
            task.exception()

    task.add_done_callback(finished)
    return task


async def _start_codex_model_discovery_process(
    *,
    codex_path: str,
    listen_url: str,
    env: dict[str, str],
    cwd: Path,
    config_overrides: Sequence[str] = (),
    launch_args: Sequence[str] = (),
    registry_deadline: float | None = None,
    capture_stderr: bool = True,
) -> _CodexModelDiscoveryProcess:
    """Start an isolated Codex catalog query."""
    # The native launch reconciles independently. A probe must not leave a
    # reconciliation worker holding the registry lock when that launch starts.
    if registry_deadline is None:
        registry_deadline = time.monotonic() + _CONNECT_TIMEOUT_SECONDS
    session_tag = codex_model_probe_session_tag()
    executable, *spawn_args = _configured_app_server_command() or (codex_path, *launch_args)
    argv = _build_native_codex_app_server_argv(
        codex_argv0=Path(executable).name,
        session_tag=session_tag,
        listen_url=listen_url,
        config_overrides=config_overrides,
        launch_args=spawn_args,
    )
    owner_lock = acquire_codex_native_process_owner_lock()
    read_fd: int | None = None
    liveness_fd: int | None = None
    try:
        spawn_argv = argv
        if os.name == "posix":
            read_fd, liveness_fd = os.pipe()
            spawn_argv = [
                sys.executable,
                str(Path(_liveness_exec.__file__)),
                "--liveness-fd",
                str(read_fd),
                executable,
                *argv[1:],
            ]
        process = await asyncio.create_subprocess_exec(
            *spawn_argv,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE if capture_stderr else asyncio.subprocess.DEVNULL,
            env=env,
            cwd=str(cwd),
            executable=executable if read_fd is None else None,
            pass_fds=() if read_fd is None else (read_fd,),
            **_proc.spawn_kwargs(),
        )
    except BaseException:
        if liveness_fd is not None:
            os.close(liveness_fd)
        if owner_lock is not None:
            finalizer = _own_discovery_cleanup(
                asyncio.to_thread(owner_lock.close), name="codex-discovery-spawn-cleanup"
            )
            await asyncio.wait({finalizer}, timeout=_DISCOVERY_PROCESS_STOP_TIMEOUT_SECONDS)
        raise
    finally:
        if read_fd is not None:
            os.close(read_fd)
    stderr_tail = asyncio.create_task(
        _capture_codex_discovery_stderr_tail(process.stderr),
        name="codex-model-discovery-stderr",
    )
    process_group_id = _process_group_id(process)
    discovery = _CodexModelDiscoveryProcess(
        process=process,
        stderr_tail=stderr_tail,
        session_tag=session_tag,
        owner_lock=owner_lock,
        process_group_id=process_group_id,
        liveness_fd=liveness_fd,
    )
    if owner_lock is not None:
        registration = asyncio.create_task(
            asyncio.to_thread(
                register_codex_native_process,
                pid=process.pid,
                pgid=process_group_id,
                session_tag=session_tag,
                owner_lock_path=owner_lock.path,
                lock_deadline=registry_deadline,
            ),
            name="codex-discovery-registration",
        )
        try:
            if not await asyncio.wait_for(
                asyncio.shield(registration), max(0.0, registry_deadline - time.monotonic())
            ):
                raise OSError("Codex probe process could not be registered")
        except BaseException:
            await _finish_discovery_cleanup(
                _stop_codex_model_discovery_process(discovery, failed_registration=registration),
                "process stop",
                _DISCOVERY_PROCESS_STOP_TIMEOUT_SECONDS,
            )
            raise
    return discovery


async def _capture_codex_discovery_stderr_tail(
    stderr: asyncio.StreamReader | None,
    *,
    byte_limit: int = _MODEL_DISCOVERY_STDERR_TAIL_BYTES,
) -> str:
    """Drain stderr while retaining only a redacted final line in memory."""
    if stderr is None:
        return ""
    tail = bytearray()
    try:
        while chunk := await stderr.read(8192):
            if len(chunk) >= byte_limit:
                tail = bytearray(chunk[-byte_limit:])
                continue
            overflow = len(tail) + len(chunk) - byte_limit
            if overflow > 0:
                del tail[:overflow]
            tail.extend(chunk)
    except OSError:
        return ""
    text = tail.decode("utf-8", errors="replace").strip()
    if not text:
        return ""
    return redact_log_text(text.splitlines()[-1].strip())[:_MODEL_DISCOVERY_STDERR_LINE_CHARS]


async def _stop_codex_model_discovery_process(
    discovery: _CodexModelDiscoveryProcess,
    *,
    failed_registration: asyncio.Task[bool] | None = None,
) -> None:
    """Terminate a discovery process and finish draining its stderr pipe."""
    used_kill_tree = False
    kill_worker: asyncio.Task[None] | None = None

    async def kill_owned_tree() -> None:
        nonlocal used_kill_tree, kill_worker
        used_kill_tree = True
        kill_worker = asyncio.create_task(asyncio.to_thread(_proc.kill_tree, discovery.process))
        await asyncio.shield(kill_worker)

    try:
        if discovery.liveness_fd is not None:
            liveness_fd, discovery.liveness_fd = discovery.liveness_fd, None
            with contextlib.suppress(OSError):
                os.close(liveness_fd)
        process = discovery.process
        if failed_registration is not None:
            # No registry ownership could be confirmed. Signal this exact tree directly.
            await kill_owned_tree()
        elif process.returncode is None:
            if os.name == "posix":
                await _reap_process_group_survivors(
                    discovery.process_group_id, discovery.session_tag
                )
            else:
                await asyncio.to_thread(_proc.terminate_tree, process)
            try:
                await asyncio.wait_for(process.wait(), timeout=5.0)
            except TimeoutError:
                if os.name != "posix":
                    await kill_owned_tree()
                    await process.wait()
    finally:
        finalizer = _own_discovery_cleanup(
            _finalize_codex_model_discovery_process(
                discovery, used_kill_tree, kill_worker, failed_registration
            ),
            name="codex-discovery-finalizer",
        )
        await asyncio.shield(finalizer)


async def _finalize_codex_model_discovery_process(
    discovery: _CodexModelDiscoveryProcess,
    used_kill_tree: bool,
    kill_worker: asyncio.Task[None] | None,
    registration: asyncio.Task[bool] | None,
) -> None:
    # A timed-out launch may leave these workers running. Keep the owner lock
    # and registry entry until their final state is known.
    check_owner_registry = True
    try:
        if kill_worker is not None:
            await kill_worker
        if registration is not None:
            with contextlib.suppress(Exception):
                await registration
        group_empty = await _reap_process_group_survivors(
            discovery.process_group_id, discovery.session_tag
        )
        if (
            os.name != "posix"
            and IS_WINDOWS
            and discovery.session_tag is not None
            and discovery.process.returncode is not None
            and not (used_kill_tree and _proc.has_unresolved_identities(discovery.process))
        ):
            group_empty = await asyncio.to_thread(
                reap_windows_tagged_processes,
                discovery.session_tag,
                owner_lock_path=(
                    discovery.owner_lock.path if discovery.owner_lock is not None else None
                ),
            )
        if (
            discovery.session_tag is not None
            and discovery.process.returncode is not None
            and group_empty
        ):
            owner_lock_path = (
                discovery.owner_lock.path if discovery.owner_lock is not None else None
            )
            try:
                await asyncio.to_thread(
                    unregister_codex_native_process,
                    discovery.session_tag,
                    owner_lock_path=owner_lock_path,
                    raise_on_lock_timeout=True,
                )
                if owner_lock_path is not None:
                    check_owner_registry = False
            except _RegistryLockTimeout as error:
                log_registry_lock_timeout("unregistration", error)
                check_owner_registry = False
    finally:
        try:
            if discovery.owner_lock is not None:
                await asyncio.to_thread(
                    discovery.owner_lock.close, check_registry=check_owner_registry
                )
        finally:
            try:
                await asyncio.wait({discovery.stderr_tail}, timeout=1.0)
            finally:
                discovery.stderr_tail.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await discovery.stderr_tail


def _allocate_loopback_port() -> int:
    """Return an ephemeral TCP port on loopback for model discovery."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])


async def _wait_for_discovery_listener(
    discovery: _CodexModelDiscoveryProcess,
    port: int,
) -> None:
    """Wait until a discovery app-server accepts loopback connections."""
    process = discovery.process
    deadline = asyncio.get_running_loop().time() + _CONNECT_TIMEOUT_SECONDS
    while asyncio.get_running_loop().time() < deadline:
        if process.returncode is not None:
            message = f"Codex model discovery exited early ({process.returncode})"
            detail = await discovery.stderr_tail
            if detail:
                message = f"{message}: {detail}"
            raise RuntimeError(message)
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
        except OSError:
            await asyncio.sleep(_CONNECT_RETRY_DELAY_SECONDS)
            continue
        writer.close()
        await writer.wait_closed()
        del reader
        return
    raise TimeoutError("Timed out waiting for Codex model discovery app-server")


def _codex_current_route_identity() -> str | None:
    """Separate account catalogs when the host's route content changes."""
    try:
        content = read_codex_current_route_bytes()
    except OSError:
        return None
    if content is None:
        return None
    return hashlib.sha256(content).hexdigest()


def _codex_zone_route_identity() -> str | None:
    """Separate catalogs and probe homes when local route zoning changes."""
    base_url = codex_omnigent_zone_base_url()
    return f"zone:{base_url}" if base_url is not None else None


def _codex_config_identity(source_home: Path) -> tuple[object, ...]:
    """Invalidate cached CLI answers when configuration or its catalog changes."""
    from omnigent.models.model_catalog_store import binary_identity

    picker_config = _codex_picker_config(source_home)
    identity = (
        str(source_home.resolve()),
        binary_identity(str(source_home / "config.toml")),
        binary_identity(picker_config.get("model_catalog_json")),
        binary_identity(str(source_home / "auth.json")),
    )
    extras = tuple(
        part
        for part in (_codex_current_route_identity(), _codex_zone_route_identity())
        if part is not None
    )
    return (*identity, *extras)


def _codex_picker_config(source_home: Path) -> dict[str, str]:
    """Read the CLI settings needed to reproduce its model picker.

    ``profile`` rides along because the minimal bridge copies profile
    definitions without the active selector, and an active profile's
    ``model`` decides the CLI's effective default.
    """
    try:
        config = tomlkit.parse((source_home / "config.toml").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    picker = {
        key: str(value)
        for key in ("model", "model_catalog_json", "profile")
        if isinstance(value := config.get(key), str) and value
    }
    if catalog := picker.get("model_catalog_json"):
        path = Path(catalog).expanduser()
        picker["model_catalog_json"] = str(
            path if path.is_absolute() else (source_home / path).resolve()
        )
    return picker


def _probe_codex_home(config_overrides: Sequence[str]) -> Path:
    """
    Persistent probe ``CODEX_HOME`` for one provider configuration.

    Persistent (unlike the hermetic discovery's temp dir) so Codex's own
    ``models_cache.json`` ETag handling makes repeat probes cheap; keyed by
    the override set so a provider change never replays another provider's
    cache.

    Materialized by the same bridge a session launch uses, in its minimal
    shape. Both halves matter: the credential decides which models the
    account's catalog lists (login-gated entries, the account default), and
    the provider tables decide whether Codex loads its config at all, since
    an override naming a ``model_provider`` the home does not define fails
    config load outright. Minimal keeps the probe from starting the user's
    MCPs, hooks and plugins.

    :param config_overrides: The probe's ``-c`` overrides.
    :returns: The created ``CODEX_HOME`` directory.
    """
    # The source home joins the key so switching accounts (a different
    # ``CODEX_HOME``) never reuses another source's bridged ``auth.json``
    # symlink or account-specific cached state under identical overrides.
    from omnigent.harnesses.codex_native.local_route_guard import (
        verified_local_policy_catalog_revision,
    )

    source_home = _codex_home_config_source_from_env()
    route_identity = _codex_current_route_identity()
    zone_identity = _codex_zone_route_identity()
    local_policy_revision = verified_local_policy_catalog_revision(
        NativeCodexLaunch(list(config_overrides), None, None),
        source_home=source_home,
    )
    key_parts = (
        str(source_home.resolve()),
        *config_overrides,
        *(part for part in (route_identity, zone_identity) if part is not None),
        *((f"local-policy:{local_policy_revision}",) if local_policy_revision is not None else ()),
    )
    key = hashlib.sha256("\n".join(key_parts).encode("utf-8")).hexdigest()[:12]
    home = Path.home() / ".omnigent" / "cache" / "codex-model-probe" / key
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    # On conflict, defer the probe rather than retrying a whole-file refresh
    # over the competing edit.
    with home_lock(home / "config.toml", timeout=_PROBE_HOME_LOCK_TIMEOUT_SECONDS):
        _refresh_probe_codex_home(home, source_home, route_identity)
    return home


def _refresh_probe_codex_home(home: Path, source_home: Path, route_identity: str | None) -> None:
    config_path = home / "config.toml"
    if not (source_home / "config.toml").is_file():
        remove_config(config_path)
    # The probe drives the same native codex binary as a session launch, so
    # keep the full native effort ladder instead of clamping max/ultra.
    _populate_codex_home_config(
        home,
        source_home,
        minimal_config=True,
        refresh_minimal_config=True,
        supported_efforts=CODEX_NATIVE_EFFORTS | {CODEX_PERSISTENT_EFFORT},
    )
    # A custom catalog replaces Codex's built-in choices, including visibility.
    picker_config = _codex_picker_config(source_home)
    if picker_config:
        try:
            original = config_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            original = None
        document = tomlkit.parse(original) if original is not None else tomlkit.document()
        document.update(picker_config)
        write_config(config_path, tomlkit.dumps(document), expected=original)
    if route_identity is not None and not config_path.exists():
        write_config(config_path, "")
    _apply_codex_current_route(config_path, picker_only=True, source_home=source_home)


def mark_launch_default(rows: list[_JsonObject], pinned_model: str | None) -> list[_JsonObject]:
    """
    Reduce ``model/list`` rows to exactly one ``isDefault`` marker.

    The launch-pinned model wins when a row names it (either spelling).
    A pinned model no visible row names (a hidden configured default is
    explicitly supported) marks NO default: crowning a different visible
    model would let the launch path pin a model the configuration never
    selected. Without a pin, keep Codex's own first default: that is the
    model an unpinned Codex launch runs. Rows are otherwise verbatim.

    :param rows: Raw ``model/list`` rows.
    :param pinned_model: The model the session runs, or ``None``.
    :returns: The rows with a single default marked.
    """
    from omnigent.models.codex_model_vocabulary import comparable_model_id

    codex_default_index: int | None = None
    pinned_index: int | None = None
    pinned_key = comparable_model_id(pinned_model) if pinned_model else None
    marked: list[_JsonObject] = []
    for index, row in enumerate(rows):
        cleaned = {key: value for key, value in row.items() if key != "isDefault"}
        marked.append(cleaned)
        if codex_default_index is None and row.get("isDefault") is True:
            codex_default_index = index
        if pinned_index is None and pinned_key is not None:
            for spelling in (row.get("id"), row.get("model")):
                if isinstance(spelling, str) and comparable_model_id(spelling) == pinned_key:
                    pinned_index = index
                    break
    if pinned_key is not None:
        # The effective model is authoritative even when hidden from the
        # visible rows; never substitute a model the config did not select.
        default_index = pinned_index
    else:
        default_index = codex_default_index
    if default_index is not None:
        marked[default_index]["isDefault"] = True
    return marked


class CodexPackagedCatalogOnly(RuntimeError):
    """Codex listed only its packaged models although the home routes an endpoint.

    The configured endpoint's catalog could not be read (an outage, a rejected
    credential), so Codex fell back to the models compiled into the CLI. Those
    ids are the CLI's, not the endpoint's, so a caller must treat the probe as
    failed rather than publish a picker full of ids the endpoint does not serve.
    """


def codex_home_routes_model_catalog(
    codex_home: Path, *, config_overrides: Sequence[str] = ()
) -> bool:
    """Whether the selected provider in this home uses a configured endpoint."""
    from omnigent.onboarding.codex_auth_readiness import load_codex_config

    return _codex_endpoint_owns_catalog(
        load_codex_config(codex_home / "config.toml") or {},
        config_overrides=config_overrides,
        include_custom=True,
    )


def _catalog_model_slugs(rows: Iterable[Mapping[str, object]]) -> frozenset[str]:
    """The model ids a catalog's rows name, in either wire field."""
    return frozenset(
        slug
        for row in rows
        if isinstance(row, Mapping)
        for slug in (row.get("model") or row.get("id"),)
        if isinstance(slug, str) and slug
    )


async def codex_catalog_is_packaged(
    rows: Iterable[Mapping[str, object]],
    *,
    codex_home: Path,
    codex_path: str | None = None,
    config_overrides: Sequence[str] = (),
    live_client: CodexAppServerClient | None = None,
) -> bool:
    """
    Whether *rows* are exactly the models packaged in the Codex CLI.

    Compares model ids against :func:`discover_codex_model_options` — the same
    binary's credential-free answer, which is its packaged catalog by
    construction. A discovery failure reports ``False``: an unverifiable answer
    keeps working rather than blanking a catalog. A row whose id carries a
    ``/`` cannot be packaged (packaged ids never do), so the common
    gateway-served answer never pays for the comparison probe.

    :param rows: Raw ``model/list`` rows from the configured probe home.
    :param codex_home: The probe's ``CODEX_HOME``.
    :param codex_path: Optional Codex executable override.
    :returns: ``True`` when every id matches and the home routes an endpoint.
    """
    served = _catalog_model_slugs(rows)
    if not served or any("/" in slug for slug in served):
        return False
    effective_config = None
    if live_client is not None:
        try:
            # The running app-server also sees its launch overrides and
            # selected config-file profile, which may be absent on disk.
            async with asyncio.timeout(_PROVIDER_PROBE_READ_TIMEOUT_SECONDS):
                effective_config = await _read_codex_catalog_config(live_client)
        except (TimeoutError, CodexAppServerResponseError):
            pass
    if effective_config is None:
        routed = codex_home_routes_model_catalog(codex_home, config_overrides=config_overrides)
    else:
        routed = _codex_endpoint_owns_catalog(effective_config, include_custom=True)
    if not routed:
        return False
    try:
        packaged = await discover_codex_model_options(codex_path=codex_path)
    except Exception:  # classification must never fail the probe
        _logger.debug("Codex packaged-catalog comparison unavailable", exc_info=True)
        return False
    if not packaged:
        return False
    return served == _catalog_model_slugs(packaged)


async def probe_codex_model_options(
    *, codex_path: str | None = None, launch: NativeCodexLaunch | None = None
) -> list[_JsonObject]:
    """
    Ask a session-configured Codex app-server for its own model list.

    The persistent probe home bridges credentials, provider settings and
    the configured catalog/default. Codex's model/list determines visible
    choices; config/read resolves the effective default under the session's
    provider overrides. No thread is started.

    :param codex_path: Optional Codex executable override.
    :param launch: An already-resolved ``model=None`` launch shape. When
        omitted, resolve the host's default shape.
    :returns: The probe rows with a single default marked.
    :raises CodexPackagedCatalogOnly: When the configured endpoint's catalog was
        unreadable and Codex answered with its own packaged models instead.
    :raises ConfigChanged: When the probe home config changes during refresh.
    :raises HomeBusy: When the probe home lock is unavailable within the wait budget.
    :raises ImportError: When the Codex CLI is unavailable.
    :raises OSError: When a Databricks profile resolves no workspace host.
    :raises RuntimeError: When the probe app-server exits before connecting.
    :raises TimeoutError: When the probe app-server does not become ready.
    """
    if launch is None:
        launch = await asyncio.to_thread(resolve_native_codex_launch, model=None)
    resolved_codex = codex_path or _find_codex_cli()
    if not resolved_codex:
        raise ImportError("Native Codex model probing requires the 'codex' CLI on PATH.")
    config_overrides = list(launch.config_overrides)
    pinned_model = launch.model
    env = _clean_codex_env()
    if launch.profile is not None:
        databricks = await asyncio.to_thread(
            _databricks_launch_materialization,
            model=launch.model,
            profile=launch.profile,
        )
        config_overrides.extend(databricks.config_overrides)
        env["DATABRICKS_HOST"] = databricks.host
        pinned_model = databricks.model
    codex_home = await asyncio.to_thread(_probe_codex_home, config_overrides)
    env["CODEX_HOME"] = str(codex_home)
    async with _discovery_app_server_client(
        codex_path=resolved_codex,
        env=env,
        cwd=codex_home,
        client_name="omnigent-codex-model-probe",
        config_overrides=config_overrides,
    ) as client:
        rows = await list_codex_model_options(client)
        if pinned_model is None:
            pinned_model = await _read_codex_probe_default(client)
    if await codex_catalog_is_packaged(
        rows,
        codex_home=codex_home,
        codex_path=resolved_codex,
        config_overrides=config_overrides,
    ):
        raise CodexPackagedCatalogOnly(
            "Codex listed only its packaged models; the configured endpoint's catalog "
            "was unreadable"
        )
    return mark_launch_default(rows, pinned_model)


async def prepare_codex_provider_config(
    codex_home: Path,
    config_overrides: Iterable[str],
    *,
    codex_path: str,
    cwd: Path,
    env: Mapping[str, str],
    retry_policy: RetryPolicy | None = None,
    source_home: Path | None = None,
    client_surface: str | None = None,
    app_server_command: tuple[str, ...] = (),
    allow_discovery: bool = True,
) -> list[str]:
    """Materialize provider config, attributing gateway providers Codex inherits.

    Credentials are materialized first so they stay out of process arguments. Codex
    resolves inherited providers itself only when Omnigent didn't pick the provider.

    :param allow_discovery: Whether the prepared worker permits the loopback probe.
    """
    overrides = materialize_codex_provider_config(
        codex_home,
        config_overrides,
        retry_policy=retry_policy,
        source_home=source_home,
        client_surface=client_surface,
    )
    if not _codex_may_inherit_provider(overrides, app_server_command):
        return overrides
    if not allow_discovery:
        _logger.info("Codex provider attribution skipped: discovery requires loopback access")
        return overrides
    executable, *launch_args = app_server_command or (codex_path,)
    stage = "app-server startup"
    try:
        async with _discovery_app_server_client(
            codex_path=executable,
            env={**env, "CODEX_HOME": str(codex_home)},
            cwd=cwd,
            client_name="omnigent-codex-config-probe",
            config_overrides=overrides,
            launch_args=launch_args,
            startup_timeout=_PROVIDER_PROBE_STARTUP_TIMEOUT_SECONDS,
        ) as client:
            stage = "config/read"
            async with asyncio.timeout(_PROVIDER_PROBE_READ_TIMEOUT_SECONDS):
                response = await client.request(
                    "config/read", {"includeLayers": False, "cwd": str(cwd)}
                )
    except Exception as exc:  # noqa: BLE001 - attribution must not prevent a launch
        _logger.info(
            "Codex provider attribution skipped: %s failed (%s)",
            stage,
            type(exc).__name__,
        )
        return overrides
    result = response.get("result")
    config = result.get("config") if isinstance(result, dict) else None
    providers = config.get("model_providers") if isinstance(config, dict) else None
    if not isinstance(providers, dict) or not providers:
        return overrides

    cancelled = threading.Event()
    publish_deadline = time.monotonic() + _PROVIDER_ATTRIBUTION_WRITE_TIMEOUT_SECONDS

    def check_publish() -> None:
        if cancelled.is_set() or time.monotonic() >= publish_deadline:
            raise TimeoutError("Codex provider attribution publication deadline expired")

    def write_attribution() -> list[str]:
        check_publish()
        with home_lock(
            codex_home / "config.toml", timeout=max(0.0, publish_deadline - time.monotonic())
        ):
            check_publish()
            return materialize_codex_provider_config(
                codex_home,
                overrides,
                retry_policy=retry_policy,
                source_home=source_home,
                client_surface=client_surface,
                effective_providers=providers,
                check_publish=check_publish,
            )

    try:
        return await asyncio.wait_for(
            asyncio.to_thread(write_attribution),
            max(0.0, publish_deadline - time.monotonic()),
        )
    except Exception as exc:  # noqa: BLE001 - the required write already supplied safe overrides
        _logger.info(
            "Codex provider attribution skipped: config write failed (%s)", type(exc).__name__
        )
        return overrides
    finally:
        cancelled.set()


def _codex_may_inherit_provider(
    overrides: Sequence[str], app_server_command: Sequence[str]
) -> bool:
    """Whether Codex may route through a provider Omnigent didn't write.

    An explicit ``model_provider`` names a built-in or a generated, already
    attributed provider, unless a launcher wrapper can still inject its own.
    """
    return bool(app_server_command) or not any(
        override.startswith(_MODEL_PROVIDER_OVERRIDE_PREFIX) for override in overrides
    )


async def _read_codex_catalog_config(client: CodexAppServerClient) -> _JsonObject | None:
    """Read Codex's effective settings, including app-server launch overrides."""
    try:
        try:
            response = await client.request("config/read", {"includeLayers": False})
        except CodexAppServerResponseError as exc:
            if not _codex_rejects_request_field(exc, "includeLayers"):
                raise
            response = await client.request("config/read", {})
    except CodexAppServerResponseError as exc:
        if exc.code not in {-32601, -32602} and not (
            exc.code == -32600 and "unknown variant `config/read`" in (exc.message or "")
        ):
            raise
        _logger.info("Codex config/read unavailable; deferring to catalog default shaping")
        return None
    result = response.get("result")
    config = result.get("config") if isinstance(result, dict) else None
    return config if isinstance(config, dict) else None


async def _read_codex_probe_default(client: CodexAppServerClient) -> str | None:
    """Read Codex's effective explicit default for catalog shaping."""
    config = await _read_codex_catalog_config(client)
    model = config.get("model") if config is not None else None
    return model if isinstance(model, str) and model else None


def codex_catalog_fingerprint(
    launch: NativeCodexLaunch,
    *,
    codex_path: str | None = None,
    harness: str = "codex-native",
) -> str:
    """The launch fingerprint keying codex's shared model catalog.

    One formula for every consumer (host boot probe, runner launch, live
    write-back), so they read and write the same catalog file. Callers
    fingerprint the SHAPE — a ``model=None`` resolution — so per-session
    picks never fragment the catalog.

    The Codex executable is part of the key. The catalog holds that
    binary's own answer, so an upgraded CLI must re-probe instead of
    serving model names the previous release printed. The binary is
    resolved the same way the probe launches it. Databricks profile keys also
    include the locally configured host, so repointing a profile is a miss.

    :param launch: The resolved launch (``resolve_native_codex_launch``).
    :param codex_path: Optional Codex executable override, matching the
        one the caller's probe would launch.
    :param harness: Canonical harness id (``"codex-native"`` or ``"codex"``).
    :returns: A stable fingerprint string.
    """
    return _codex_catalog_fingerprint(
        launch, codex_path=codex_path, version="isolated-picker-v7", harness=harness
    )


def _should_offload_catalog_fingerprint(launch: NativeCodexLaunch) -> bool:
    """Offload local-policy fingerprint reads when a local router dir is present."""
    from omnigent.harnesses.codex_native.local_route_guard import resolve_local_route_home

    return launch.profile is None and resolve_local_route_home()[0] is not None


def _codex_catalog_fingerprint(
    launch: NativeCodexLaunch,
    *,
    codex_path: str | None,
    version: str,
    harness: str = "codex-native",
    kit_scope: tuple[Path, int, str] | None = None,
) -> str:
    from omnigent.harnesses.codex_native.local_route_guard import (
        verified_local_policy_catalog_revision,
    )
    from omnigent.models.model_catalog_store import binary_identity, fingerprint_of

    source_home = _codex_home_config_source_from_env()
    profile_host = _read_databrickscfg_host(launch.profile) if launch.profile is not None else None
    local_policy_revision = (
        verified_local_policy_catalog_revision(launch, source_home=source_home)
        if launch.profile is None
        else None
    )
    return fingerprint_of(
        harness,
        version,
        _codex_config_identity(source_home),
        (launch.profile, (profile_host or "").rstrip("/")) if launch.profile is not None else None,
        launch.model,
        tuple(launch.config_overrides),
        binary_identity(codex_path or _find_codex_cli()),
        *_codex_app_server_command_identity(),
        *((("local-policy", local_policy_revision),) if local_policy_revision is not None else ()),
        *((("kit-cx", kit_scope),) if kit_scope is not None else ()),
    )


def _kit_catalog_scope(
    launch: NativeCodexLaunch,
    *,
    codex_path: str | None,
    harness: str,
) -> tuple[Path, str] | None:
    """Locate the Kit cache for this launch without invoking a CLI."""
    from omnigent.harnesses.codex_native.local_route_guard import resolve_local_router_context

    ctx = resolve_local_router_context(launch, source_home=_codex_home_config_source_from_env())
    if ctx is None:
        return None
    fp = _codex_catalog_fingerprint(
        launch,
        codex_path=codex_path,
        version="isolated-picker-v7",
        harness=harness,
        kit_scope=ctx,
    )
    return ctx[0], fp


def stored_codex_launch_catalog(
    launch: NativeCodexLaunch,
    *,
    codex_path: str | None = None,
    fresh_only: bool = False,
    harness: str = "codex-native",
) -> list[_JsonObject] | None:
    """Read the stored launch catalog, retaining verified routed rows from v6."""
    from omnigent.models import model_catalog_store

    fingerprint, rows = _stored_codex_catalog(launch, codex_path=codex_path, harness=harness)
    if fresh_only and model_catalog_store.catalog_is_stale(harness, fingerprint):
        return None
    return rows


def _stored_codex_catalog_with_meta(
    launch: NativeCodexLaunch,
    *,
    codex_path: str | None,
    harness: str = "codex-native",
) -> tuple[str, str, list[_JsonObject] | None]:
    """Read current catalog, computing v6 legacy fingerprint only on a miss."""
    from omnigent.models import model_catalog_store

    kit_scope = _kit_catalog_scope(launch, codex_path=codex_path, harness=harness)
    if kit_scope is not None:
        _, kit_fp = kit_scope
        kit_rows = model_catalog_store.read_catalog(harness, kit_fp)
        if kit_rows is not None:
            return kit_fp, kit_fp, kit_rows
    fingerprint = codex_catalog_fingerprint(launch, codex_path=codex_path, harness=harness)
    rows = model_catalog_store.read_catalog(harness, fingerprint)
    if rows is not None:
        return fingerprint, fingerprint, rows
    if harness != "codex-native":
        return fingerprint, fingerprint, None
    # An id the packaged list cannot contain proves the old rows safe
    # without starting a CLI during a cache read.
    legacy = _codex_catalog_fingerprint(
        launch, codex_path=codex_path, version="isolated-picker-v6", harness=harness
    )
    legacy_rows = model_catalog_store.read_catalog(harness, legacy)
    if legacy_rows and any("/" in slug for slug in _catalog_model_slugs(legacy_rows)):
        return fingerprint, legacy, legacy_rows
    return fingerprint, fingerprint, None


def _stored_codex_catalog(
    launch: NativeCodexLaunch,
    *,
    codex_path: str | None,
    harness: str = "codex-native",
) -> tuple[str, list[_JsonObject] | None]:
    _fingerprint, read_fp, rows = _stored_codex_catalog_with_meta(
        launch, codex_path=codex_path, harness=harness
    )
    return read_fp, rows


def fresh_codex_launch_catalog_with_meta(
    *,
    codex_path: str | None = None,
    launch: NativeCodexLaunch,
    harness: str = "codex-native",
) -> tuple[list[_JsonObject] | None, _JsonObject | None]:
    """Return a fresh persisted catalog and optional provenance metadata without probing."""
    from omnigent.models import model_catalog_store

    scope = _kit_catalog_scope(launch, codex_path=codex_path, harness=harness)
    if scope is not None:
        _, kit_fp = scope
        rows, meta = model_catalog_store.read_catalog_with_meta(harness, kit_fp)
        if rows is not None:
            return (
                (None, None)
                if model_catalog_store.catalog_is_stale(harness, kit_fp)
                else (rows, meta)
            )
    _, read_fp, _rows = _stored_codex_catalog_with_meta(
        launch, codex_path=codex_path, harness=harness
    )
    if model_catalog_store.catalog_is_stale(harness, read_fp):
        return None, None
    return model_catalog_store.read_catalog_with_meta(harness, read_fp)


def fresh_codex_launch_catalog(
    *,
    codex_path: str | None = None,
    launch: NativeCodexLaunch,
    harness: str = "codex-native",
) -> list[_JsonObject] | None:
    """Return a fresh persisted catalog for one launch shape, without probing."""
    rows, _meta = fresh_codex_launch_catalog_with_meta(
        codex_path=codex_path, launch=launch, harness=harness
    )
    return rows


def _catalog_fingerprint_and_stored(
    launch: NativeCodexLaunch,
    *,
    codex_path: str | None,
    harness: str = "codex-native",
) -> tuple[str, list[_JsonObject] | None]:
    """Compute the current fingerprint once and read current or legacy stored rows."""
    fingerprint, _read_fp, rows = _stored_codex_catalog_with_meta(
        launch, codex_path=codex_path, harness=harness
    )
    return fingerprint, rows


def _catalog_fingerprint_stored_and_stale(
    launch: NativeCodexLaunch,
    *,
    codex_path: str | None,
    harness: str = "codex-native",
) -> tuple[str, list[_JsonObject] | None, bool]:
    """Compute fingerprint, stored rows, and staleness in a single pass."""
    from omnigent.models import model_catalog_store

    fingerprint, read_fp, rows = _stored_codex_catalog_with_meta(
        launch, codex_path=codex_path, harness=harness
    )
    stale = rows is not None and model_catalog_store.catalog_is_stale(harness, read_fp)
    return fingerprint, rows, stale


@dataclass
class _CatalogReads:
    """Ordinary probes that finished while auto readers were off the event loop."""

    readers: int = 0
    generation: int = 0
    completed: dict[str, tuple[int, list[_JsonObject] | None]] = field(default_factory=dict)


_pending_catalog_reads: dict[tuple[asyncio.AbstractEventLoop, str], _CatalogReads] = {}


async def _codex_launch_catalog(
    *,
    codex_path: str | None,
    launch: NativeCodexLaunch | None,
    reprobe: bool,
    preview: bool = False,
    harness: str = "codex-native",
    _precomputed: tuple[str, list[_JsonObject] | None] | None = None,
) -> list[_JsonObject] | None:
    """Read or refresh one launch shape without resolving a different probe shape."""
    from omnigent.models import model_catalog_store

    try:
        if launch is None:
            launch = await asyncio.to_thread(resolve_native_codex_launch, model=None)
    except Exception:
        _logger.warning("codex catalog: launch shape resolution failed", exc_info=True)
        return None
    if _precomputed is not None:
        fingerprint, stored = _precomputed
    elif _should_offload_catalog_fingerprint(launch):
        fingerprint, stored = await asyncio.to_thread(
            _catalog_fingerprint_and_stored, launch, codex_path=codex_path, harness=harness
        )
    else:
        fingerprint, stored = _catalog_fingerprint_and_stored(
            launch, codex_path=codex_path, harness=harness
        )

    async def _probe() -> list[_JsonObject] | None:
        try:
            rows = await asyncio.wait_for(
                probe_codex_model_options(codex_path=codex_path, launch=launch),
                timeout=_MODEL_CATALOG_PROBE_TIMEOUT_SECONDS,
            )
        except (HomeBusy, ConfigChanged) as exc:
            _logger.debug("Codex catalog probe deferred (%s)", type(exc).__name__)
            return None
        except CodexPackagedCatalogOnly as exc:
            # The endpoint's catalog was unreadable; keep any stored answer and
            # let the picker say the catalog is unavailable rather than offer
            # the CLI's packaged ids as if the endpoint served them.
            log_once(_logger, logging.INFO, "codex catalog probe found only %s", exc)
            return None
        except Exception:  # noqa: BLE001 — probe failure means "no catalog", never a crash
            # Best-effort probe re-run on every catalog fetch; log once so a
            # persistently failing probe doesn't flood the logs.
            log_once(_logger, logging.WARNING, "codex catalog probe failed", exc_info=True)
            return None
        if rows is not None:
            current_fingerprint = (
                await asyncio.to_thread(
                    codex_catalog_fingerprint, launch, codex_path=codex_path, harness=harness
                )
                if _should_offload_catalog_fingerprint(launch)
                else codex_catalog_fingerprint(launch, codex_path=codex_path, harness=harness)
            )
            if current_fingerprint != fingerprint:
                _logger.debug(
                    "Codex catalog probe discarded: launch fingerprint changed during probe"
                )
                return None
        if rows or not stored:
            return rows
        # The probe answered empty while the store already holds a useful
        # answer. A hidden-only custom catalog is a real (empty, cacheable)
        # answer on cold discovery, but an empty refresh must not erase a
        # previously useful stored answer — the runner treats it as a failed
        # re-probe and keeps serving the stored rows.
        return None

    # Empty answers are cacheable when they confirm what is known: cold
    # discovery (no entry) and a refresh of an already-empty entry persist
    # [], advancing the timestamp so stale reads stop re-probing. Only a
    # refresh of a previously useful NONEMPTY answer treats empty as a
    # failed re-probe, leaving the stored rows serving.
    read = model_catalog_store.reprobe_catalog if reprobe else model_catalog_store.ensure_catalog

    async def resolve() -> list[_JsonObject] | None:
        rows = await _probe()
        pending_reads = _pending_catalog_reads.get((asyncio.get_running_loop(), harness))
        if pending_reads is not None:
            # Disk persistence is best effort. Share the actual answer, including [].
            pending_reads.generation += 1
            pending_reads.completed[fingerprint] = (pending_reads.generation, rows)
        return rows

    pending = read(harness, fingerprint, resolve)
    wait_s = _PICKER_CATALOG_WAIT_SECONDS
    if stored is not None or not reprobe:
        # A plain lookup also serves routing on the latency-sensitive create path.
        wait_s = min(wait_s, 2.0)
    try:
        rows = await asyncio.wait_for(pending, timeout=wait_s) if preview else await pending
    except TimeoutError:
        # Store probes are shielded and keep refreshing the exact launch shape.
        return (
            await asyncio.to_thread(
                stored_codex_launch_catalog, launch, codex_path=codex_path, harness=harness
            )
            if _should_offload_catalog_fingerprint(launch)
            else stored_codex_launch_catalog(launch, codex_path=codex_path, harness=harness)
        )
    return stored if rows is None and not reprobe else rows


def _kit_catalog_needs_relay_fallback_refresh(doc: object) -> bool:
    """Return True when a ready primary route came from ``relay_models_fallback``."""
    if not isinstance(doc, Mapping):
        return False
    routes = doc.get("routes")
    if not isinstance(routes, Mapping):
        return False
    for entry in routes.values():
        if not isinstance(entry, Mapping):
            continue
        if entry.get("role") != "primary" or entry.get("ready") is not True:
            continue
        catalog = entry.get("catalog")
        if isinstance(catalog, Mapping) and catalog.get("source") == "relay_models_fallback":
            return True
    return False


async def codex_launch_catalog_with_meta(
    *,
    codex_path: str | None = None,
    launch: NativeCodexLaunch | None = None,
    refresh: str | None = None,
    preview: bool = False,
    harness: str = "codex-native",
    _precomputed: tuple[str, list[_JsonObject] | None] | None = None,
) -> tuple[list[_JsonObject] | None, _JsonObject | None]:
    """Return catalog rows and optional provenance metadata for one launch shape."""
    if refresh not in {None, "auto", "force", "cached"}:
        raise ValueError("refresh must be auto, force, or cached")
    from omnigent.harnesses.codex_native.kit_cx_catalog import (
        fetch_kit_cx_catalog,
        kit_cx_capabilities,
    )
    from omnigent.models import model_catalog_store

    shape = launch
    if shape is None:
        try:
            shape = await asyncio.to_thread(resolve_native_codex_launch, model=None)
        except Exception:
            _logger.warning("codex catalog: launch shape resolution failed", exc_info=True)
            return None, None
    if refresh == "cached":
        return await asyncio.to_thread(
            fresh_codex_launch_catalog_with_meta,
            codex_path=codex_path,
            launch=shape,
            harness=harness,
        )
    offload = _should_offload_catalog_fingerprint(shape)
    scope = (
        await asyncio.to_thread(_kit_catalog_scope, shape, codex_path=codex_path, harness=harness)
        if offload
        else None
    )
    if scope is not None:
        route_home, fingerprint = scope

        def cached_kit() -> tuple[list[_JsonObject] | None, _JsonObject | None]:
            if _kit_catalog_scope(shape, codex_path=codex_path, harness=harness) != scope:
                return None, None
            return model_catalog_store.read_catalog_with_meta(harness, fingerprint)

        def probe_kit() -> tuple[bool, list[_JsonObject] | None, _JsonObject | None]:
            caps = kit_cx_capabilities()
            if not caps.catalog:
                return False, None, None
            result = fetch_kit_cx_catalog(
                route_home,
                harness=harness,
                refresh=refresh,
                pinned_model=shape.model,
                command=caps.command,
            )
            if (
                result is not None
                and refresh in {None, "auto"}
                and _kit_catalog_needs_relay_fallback_refresh(getattr(result, "raw", None))
            ):
                refreshed = fetch_kit_cx_catalog(
                    route_home,
                    harness=harness,
                    refresh="force",
                    pinned_model=shape.model,
                    command=caps.command,
                )
                if refreshed is not None:
                    result = refreshed
            if (
                result is None
                or _kit_catalog_scope(shape, codex_path=codex_path, harness=harness) != scope
            ):
                return True, None, None
            return True, result.rows, result.catalog_meta

        async def probe() -> tuple[bool, list[_JsonObject] | None, _JsonObject | None, bool]:
            handled, rows, meta = await asyncio.to_thread(probe_kit)
            if rows is not None:
                model_catalog_store.write_catalog(harness, fingerprint, rows, catalog_meta=meta)
            return handled, rows, meta, refresh == "force"

        async def join_probe() -> tuple[bool, list[_JsonObject] | None, _JsonObject | None]:
            while True:
                task = model_catalog_store.catalog_probe_task(harness, fingerprint, probe)
                handled, rows, meta, forced = await asyncio.shield(task)
                if refresh != "force" or forced or not handled:
                    return handled, rows, meta

        try:
            budget = (
                _PICKER_CATALOG_WAIT_SECONDS if preview else _MODEL_CATALOG_PROBE_TIMEOUT_SECONDS
            )
            async with asyncio.timeout(budget):
                handled, rows, meta = await join_probe()
        except TimeoutError:
            if not preview:
                return None, None
            handled, rows, meta = True, None, None
        if rows is not None:
            return rows, meta
        cached_rows, cached_meta = await asyncio.to_thread(cached_kit)
        if preview and cached_rows is not None:
            return cached_rows, {**cached_meta, "consistent": False} if cached_meta else None
        if handled or cached_rows is not None:
            return None, None

    precomputed = _precomputed
    auto_preview = preview and refresh == "auto"
    if refresh == "auto":

        def read_catalog_age() -> tuple[str, list[_JsonObject] | None, float | None]:
            fp, read_fp, stored = _stored_codex_catalog_with_meta(
                shape, codex_path=codex_path, harness=harness
            )
            return fp, stored, model_catalog_store.catalog_age_s(harness, read_fp)

        if offload:
            key = (asyncio.get_running_loop(), harness)
            pending_reads = _pending_catalog_reads.setdefault(key, _CatalogReads())
            pending_reads.readers += 1
            started = pending_reads.generation
            try:
                fp, stored, age = await asyncio.to_thread(read_catalog_age)
                # Revalidate after the offloaded read has returned to the loop.
                current = await asyncio.to_thread(
                    codex_catalog_fingerprint, shape, codex_path=codex_path, harness=harness
                )
            finally:
                pending_reads.readers -= 1
                if not pending_reads.readers:
                    del _pending_catalog_reads[key]
            if current != fp:
                # Never apply a previous provider's refresh decision to the new one.
                if not preview:
                    return None, None
                return await asyncio.to_thread(
                    fresh_codex_launch_catalog_with_meta,
                    launch=shape,
                    codex_path=codex_path,
                    harness=harness,
                )
            # Only share a probe that overlapped this read. A new call can retry.
            completed = pending_reads.completed.get(fp)
            if completed is not None and completed[0] > started:
                if completed[1] is not None:
                    return completed[1], None
                if not preview:
                    # The age applies only to the snapshot we just validated.
                    return (stored if age is not None and age <= 300 else None), None
                # Previews can also fall back to matching stale rows, including routed v6.
                return await asyncio.to_thread(
                    stored_codex_launch_catalog, shape, codex_path=codex_path, harness=harness
                ), None
        else:
            # Keep the age decision and probe join in one loop turn.
            fp, stored, age = read_catalog_age()
        precomputed = (fp, stored)
        refresh = "force" if age is None or age > 300 else None
    rows = await _codex_launch_catalog(
        codex_path=codex_path,
        launch=shape,
        reprobe=refresh == "force",
        preview=preview,
        harness=harness,
        _precomputed=precomputed,
    )
    if rows is None and auto_preview:
        # Recompute the launch fingerprint after the failed probe: the provider
        # may have changed while waiting, even when the previous cache was valid.
        rows = await asyncio.to_thread(
            stored_codex_launch_catalog, shape, codex_path=codex_path, harness=harness
        )
    return rows, None


async def codex_launch_catalog(
    *,
    codex_path: str | None = None,
    launch: NativeCodexLaunch | None = None,
    refresh: str | None = None,
    preview: bool = False,
    harness: str = "codex-native",
    _precomputed: tuple[str, list[_JsonObject] | None] | None = None,
) -> list[_JsonObject] | None:
    """
    The shared codex catalog for a launch shape: store, then probe.

    Reads the on-disk catalog for the ``model=None`` launch shape; a miss
    pays one session-shaped probe (real auth linked in) and persists the
    answer — including a hidden-only catalog's honest empty answer — for
    every later consumer.

    :param codex_path: Optional Codex executable override.
    :param launch: An already-resolved ``model=None`` launch shape. When
        omitted, resolve the host's default shape.
    :param preview: Bound the picker wait and serve matching stored rows when
        a probe is slow; the shared probe continues in the background.
    :returns: Catalog rows, or ``None`` when no catalog could be obtained.
    """
    if refresh not in {None, "auto", "force"}:
        raise ValueError("refresh must be auto or force")
    rows, _meta = await codex_launch_catalog_with_meta(
        codex_path=codex_path,
        launch=launch,
        refresh=refresh,
        preview=preview,
        harness=harness,
        _precomputed=_precomputed,
    )
    return rows


async def codex_reprobed_launch_catalog(
    *,
    codex_path: str | None = None,
    launch: NativeCodexLaunch | None = None,
    harness: str = "codex-native",
    _precomputed: tuple[str, list[_JsonObject] | None] | None = None,
) -> list[_JsonObject] | None:
    """
    Await a fresh catalog for one launch shape, joining an in-flight probe.

    Failed or empty probes leave the stored catalog untouched; stale rows
    are never returned as the result of the refresh.

    :param codex_path: Optional Codex executable override.
    :param launch: An already-resolved ``model=None`` launch shape. When
        omitted, resolve the host's default shape.
    :returns: Fresh probe rows, or ``None`` when the probe failed.
    """
    rows, _meta = await codex_launch_catalog_with_meta(
        codex_path=codex_path,
        launch=launch,
        refresh="force",
        preview=False,
        harness=harness,
        _precomputed=_precomputed,
    )
    return rows


async def codex_launch_catalog_is_stale(
    *, codex_path: str | None = None, launch: NativeCodexLaunch | None = None
) -> bool:
    """
    Whether a launch shape's stored catalog is past the TTL.

    :param codex_path: Optional Codex executable override, matching the
        one :func:`codex_launch_catalog` would probe with.
    :param launch: An already-resolved ``model=None`` launch shape. When
        omitted, resolve the host's default shape.
    :returns: ``True`` when the store holds only a stale entry; ``False``
        when it is fresh, absent, or the launch shape cannot resolve.
    """
    try:
        if launch is None:
            launch = await asyncio.to_thread(resolve_native_codex_launch, model=None)
    except Exception:  # noqa: BLE001 — a broken provider config means no catalog
        return False

    def _read_is_stale() -> bool:
        _fp, _rows, stale = _catalog_fingerprint_stored_and_stale(launch, codex_path=codex_path)
        return stale

    return (
        await asyncio.to_thread(_read_is_stale)
        if _should_offload_catalog_fingerprint(launch)
        else _read_is_stale()
    )


@dataclass(frozen=True)
class CodexLaunchModels:
    """
    The model list one Codex launch shape validates a pick against.

    :param rows: ``model/list``-shaped rows with one default marked, e.g.
        ``[{"id": "gpt-5.6-sol", "model": "gpt-5.6-sol", "isDefault": True}]``.
    :param stale: Whether the rows came from a stored catalog past its TTL.
    :param cached_fallback: Whether the rows are ucode's cached workspace
        listing, read because live discovery failed. That copy can predate a
        newly served model, so a pick it lacks is unknown rather than missing.
    :param fingerprint: Precomputed catalog fingerprint used to join any
        background refresh started by this read without yielding first.
    """

    rows: list[_JsonObject]
    stale: bool
    cached_fallback: bool = False
    fingerprint: str | None = field(default=None, compare=False)


async def codex_launch_models(
    *,
    codex_path: str | None = None,
    launch: NativeCodexLaunch,
    reload: bool = False,
    fingerprint: str | None = None,
    stored_rows: list[_JsonObject] | None = None,
    precomputed: tuple[str, list[_JsonObject] | None, bool] | None = None,
) -> CodexLaunchModels | None:
    """
    Resolve the models one launch shape can run.

    A Databricks profile launch runs what its workspace serves, so the
    workspace listing decides, default first; ucode's cached copy stands in,
    marked as a fallback, when live discovery fails. Every other shape uses
    Codex's own ``model/list`` from the shared store.

    :param codex_path: Optional Codex executable override.
    :param launch: An already-resolved ``model=None`` launch shape.
    :param reload: Await a fresh Codex catalog instead of reading the store.
    :param fingerprint: Optional precomputed fingerprint from a prior read.
    :param stored_rows: Optional stored rows accompanying *fingerprint*.
    :param precomputed: Optional ``(fingerprint, stored_rows, stale)`` tuple.
    :returns: The shape's models, or ``None`` when the list is unknown
        (it failed or came back empty).
    """
    if launch.profile is not None:
        listing = await asyncio.to_thread(databricks_profile_codex_models, launch.profile)
        if not listing.ids:
            return None
        rows: list[_JsonObject] = [{"id": model, "model": model} for model in listing.ids]
        rows[0]["isDefault"] = True
        return CodexLaunchModels(rows=rows, stale=False, cached_fallback=listing.cached)
    if reload:
        fresh = await codex_reprobed_launch_catalog(
            codex_path=codex_path,
            launch=launch,
            _precomputed=(fingerprint, stored_rows) if fingerprint is not None else None,
        )
        return (
            CodexLaunchModels(rows=fresh, stale=False, fingerprint=fingerprint) if fresh else None
        )
    if precomputed is not None:
        fp, stored, stale = precomputed
    elif _should_offload_catalog_fingerprint(launch):
        fp, stored, stale = await asyncio.to_thread(
            _catalog_fingerprint_stored_and_stale, launch, codex_path=codex_path
        )
    else:
        fp, stored, stale = _catalog_fingerprint_stored_and_stale(launch, codex_path=codex_path)
    loaded_rows = await codex_launch_catalog(
        codex_path=codex_path,
        launch=launch,
        _precomputed=(fp, stored),
    )
    if loaded_rows and stale:
        from omnigent.models import model_catalog_store

        def _fresh_kit_fp() -> str | None:
            scope = _kit_catalog_scope(launch, codex_path=codex_path, harness="codex-native")
            if scope is None:
                return None
            _, kit_fp = scope
            if model_catalog_store.read_catalog(
                "codex-native", kit_fp
            ) is not None and not model_catalog_store.catalog_is_stale("codex-native", kit_fp):
                return kit_fp
            return None

        fresh_kit_fp = (
            await asyncio.to_thread(_fresh_kit_fp)
            if _should_offload_catalog_fingerprint(launch)
            else _fresh_kit_fp()
        )
        if fresh_kit_fp is not None:
            fp = fresh_kit_fp
            stale = False
    return (
        CodexLaunchModels(rows=loaded_rows, stale=stale, fingerprint=fp) if loaded_rows else None
    )


def _backfill_lease_is_running(db_path: Path) -> bool:
    """
    Report whether *db_path*'s backfill row holds a ``running`` lease.

    :param db_path: Codex state db, e.g. ``.../codex-home/state_5.sqlite``.
    :returns: ``True`` only when a ``running`` lease is confirmed; an
        unreadable db or a missing table reads ``False`` so startup
        proceeds unchanged.
    """
    try:
        with contextlib.closing(sqlite3.connect(db_path, timeout=1.0)) as conn:
            row = conn.execute(
                "select count(*) from backfill_state where status = 'running'"
            ).fetchone()
    except sqlite3.Error:
        _logger.warning(
            "Could not inspect the codex state db %s for a backfill lease",
            db_path,
            exc_info=True,
        )
        return False
    return bool(row and row[0])


def _recover_orphaned_codex_backfill_lease(codex_home: Path, state_dir: Path) -> bool:
    """
    Expire a dead-owner ``running`` state-db backfill lease before launch.

    Codex's app-server refuses to start while the state db's backfill
    lease reads ``running``: it waits ~30s for the holder to finish, then
    exits 1 — inside the readiness budget, so the session terminal never
    comes up, and every relaunch fails the same way until the lease
    expires on its own (~15 minutes). A launch killed mid-backfill leaves
    exactly that lease behind. The CODEX_HOME here is private to one
    session, so once no live codex app-server is bound to the session's
    state dir the lease is provably orphaned; aging it past expiry makes
    codex's own reclaim path resume the backfill from its persisted
    watermark — no history is deleted.

    :param codex_home: Private per-session ``CODEX_HOME`` directory.
    :param state_dir: Session state dir named on any live app-server's
        command line, e.g. ``~/.omnigent/codex-native/<hash>``.
    :returns: Whether an orphaned lease was expired.
    """
    try:
        leased = [
            db_path
            for db_path in sorted(codex_home.glob(_CODEX_STATE_DB_GLOB))
            if _backfill_lease_is_running(db_path)
        ]
    except OSError:
        return False
    if not leased:
        return False
    if codex_native_process_alive_for_state_dir(state_dir):
        _logger.info(
            "Codex state-db backfill lease in %s is held by a live app-server; leaving it",
            codex_home,
        )
        return False
    expired = False
    for db_path in leased:
        try:
            with contextlib.closing(sqlite3.connect(db_path, timeout=1.0)) as conn, conn:
                # updated_at=0 reads as expired under any lease length codex picks.
                conn.execute("update backfill_state set updated_at = 0 where status = 'running'")
        except sqlite3.Error:
            _logger.warning(
                "Could not expire the orphaned codex backfill lease in %s",
                db_path,
                exc_info=True,
            )
            continue
        expired = True
        _logger.warning("Expired an orphaned codex state-db backfill lease in %s", db_path)
    return expired


def _configured_app_server_command() -> tuple[str, ...]:
    """The configured app-server wrapper, ``harness.codex-native.app_server``, or ``()``."""
    from omnigent.config import load_effective_config
    from omnigent.harness_startup_config import resolve_codex_app_server_command

    return resolve_codex_app_server_command(load_effective_config(ignore_invalid_user_config=True))


def _codex_app_server_command_identity() -> tuple[object, ...]:
    """Include configured launcher changes while preserving unwrapped catalog keys."""
    from omnigent.models.model_catalog_store import binary_identity

    command = _configured_app_server_command()
    return (command, binary_identity(command[0])) if command else ()


def _build_native_codex_app_server_argv(
    *,
    codex_argv0: str,
    session_tag: str,
    listen_url: str,
    config_overrides: Sequence[str],
    launch_args: Sequence[str] = (),
) -> list[str]:
    """Build argv for the native Codex app-server subprocess.

    The ``-c`` overrides go before ``app-server``: Codex ignores top-level ``-c``
    once the subcommand has its own, so a wrapper that passes its own top-level
    ``-c`` (e.g. ucode) keeps it only if these join that group.

    :param launch_args: Args of a configured app-server wrapper, placed before
        everything else (see :func:`_configured_app_server_command`).
    """
    overrides = [arg for override in config_overrides for arg in ("-c", override)]
    return [
        codex_argv0,
        *launch_args,
        "-c",
        codex_native_session_tag_cmdline_arg(session_tag),
        *overrides,
        "app-server",
        "--listen",
        listen_url,
    ]


async def _start_app_server_socket_relay(
    socket_path: Path,
    host: str,
    port: int,
) -> tuple[asyncio.Server, tuple[int, int]]:
    """
    Bind a unix socket that byte-relays each connection to a ws app-server.

    The automatic-title hook only knows the bridge-dir socket, so in ws
    mode this forwards it to the app-server's loopback port.

    :param socket_path: Unix socket to bind; a stale file is replaced.
    :param host: App-server host, e.g. ``"127.0.0.1"``.
    :param port: App-server port.
    :returns: The listening relay server and the bound socket's
        ``(st_dev, st_ino)`` identity, so teardown unlinks the path only
        while it is still this server's socket.
    """
    with contextlib.suppress(FileNotFoundError):
        socket_path.unlink()

    async def _relay_connection(
        client_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
    ) -> None:
        upstream_writer: asyncio.StreamWriter | None = None
        try:
            try:
                upstream_reader, upstream_writer = await asyncio.open_connection(host, port)
            except OSError:
                return
            await asyncio.gather(
                _pipe_relay_stream(client_reader, upstream_writer),
                _pipe_relay_stream(upstream_reader, client_writer),
            )
        finally:
            if upstream_writer is not None:
                upstream_writer.close()
            client_writer.close()

    server = await asyncio.start_unix_server(_relay_connection, path=str(socket_path))
    try:
        os.chmod(socket_path, 0o600)
        identity = os.stat(socket_path)
    except BaseException:
        # A failure after bind must not leak a listener close() cannot reach.
        server.close()
        with contextlib.suppress(FileNotFoundError):
            socket_path.unlink()
        raise
    return server, (identity.st_dev, identity.st_ino)


async def _pipe_relay_stream(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    """Copy bytes until EOF or a connection error, then close the peer writer."""
    try:
        while True:
            chunk = await reader.read(_AUTO_TITLE_RELAY_CHUNK_BYTES)
            if not chunk:
                break
            writer.write(chunk)
            await writer.drain()
    except (ConnectionError, OSError):
        pass
    finally:
        writer.close()


@dataclass
class CodexNativeAppServer:
    """
    Running native Codex app-server subprocess.

    :param codex_path: Executable path for the Codex CLI, e.g.
        ``"/usr/local/bin/codex"``.
    :param socket_path: Codex app-server Unix socket path.
    :param codex_home: Private per-session ``CODEX_HOME`` path.
    :param env: Environment for the app-server subprocess.
    :param config_overrides: Codex ``-c`` config override values. After
        :meth:`start`, a ``model_provider`` pin names the provider Codex
        actually runs, which a managed config layer can force.
    :param developer_instructions: Optional raw ``AgentSpec.instructions``
        (author-supplied, not framework-composed) appended to the private
        session config before app-server startup.
    :param cwd: Working directory for the app-server process.
    :param bridge_dir: Native Codex bridge directory, e.g.
        ``Path("~/.omnigent/codex-native/<hash>")``. The policy hook
        subprocess is pointed at it via ``--bridge-dir`` and reads the
        session id + Omnigent coordinates from it.
    :param ap_server_url: Omnigent server base URL the policy hook POSTs tool
        calls to, e.g. ``"http://127.0.0.1:8787"``. ``None`` registers
        and trusts the hook but writes no Omnigent coordinates, so the hook
        no-ops (no enforcement) until coordinates exist.
    :param ap_auth_headers: Outbound auth headers for the policy hook's
        Omnigent requests, e.g. ``{"Authorization": "Bearer <token>"}``.
    :param python_executable: Python executable the policy hook command
        runs, e.g. ``"/path/to/.venv/bin/python"``. ``None`` uses
        :data:`sys.executable`.
    :param policy_hook_disabled_reason: Runtime field set by
        :meth:`start`: ``None`` when the tool-call policy hook is active
        (registered + trusted), or a human-readable reason string when it
        is NOT enforced for this session — codex too old, or the trust
        handshake failed. Hook problems are non-fatal (fail-open): the
        session still starts and this reason is surfaced as a web-UI
        notice rather than blocking session creation. Not a constructor
        input — defaults ``None`` until ``start``.
    :param pinned_model: Session-pinned model id written into the
        per-session ``config.toml`` at start, or ``None``. Keeps the
        forwarder's config.toml model mirror (and the cost gate's hook
        read) consistent with what the session was launched to run.
    :param pinned_effort: Session-persisted reasoning effort written as
        ``model_reasoning_effort`` into the per-session ``config.toml`` at
        start, or ``None`` to keep the copied config's value.
    :param model_catalog_rows: Fresh rows from the shared, launch-shaped
        ``model/list`` catalog. When present, startup derives migration
        acknowledgements locally instead of spawning ``codex debug models``.
    :param trust_project: Whether to trust :attr:`cwd` in the private
        session config before startup. Runner-owned headless sessions set
        this because nobody can answer Codex's project-trust TUI prompt.
        Interactive CLI sessions leave it disabled.
    :param trust_all_hooks: Whether to persist trust for every merged hook
        (user hooks included) during :meth:`start`. Runner-owned headless
        sessions set this because codex ignores their
        ``--dangerously-bypass-hook-trust`` flag for the startup
        hook-review screen on a persistent ``resume`` attach; persisted
        trust keeps that interactive screen from stranding a resumed web
        session (see :func:`trust_all_codex_hooks`). Interactive CLI
        sessions leave it disabled so a human reviews their own hooks.
    :param policy_notice_pending: One-shot flag: ``True`` once a degrade
        reason is recorded, until the runner's terminal-ensure handler
        surfaces it to Omnigent (which posts a single durable banner). Prevents
        re-posting the same notice on every subsequent ensure. Not a
        constructor input.
    :param reconcile_process_registry: Whether startup synchronously performs
        host-global crash registry maintenance. Runner-owned launches delegate
        it to the host janitor; standalone callers keep the safe default.
    :param config_profile: Codex user config-file profile materialized into
        the private user layer before app-server and terminal startup.
    :param auto_title_relay: Unix-socket byte relay bound to
        :attr:`socket_path` for the automatic-title hook, set by
        :meth:`start` in ws mode on POSIX only; ``None`` in unix mode (the
        socket is the app-server's own) or when relay setup failed. Not a
        constructor input.
    :param agent_pid: Innermost native app-server pid resolved by
        :meth:`start` (see :func:`omnigent.inner._proc.native_server_pid`),
        or ``None`` when startup has not resolved it. Passed to codex-native
        thread config so tool processes can report session liveness. Not a
        constructor input.
    :param writable_roots: Absolute ``--add-dir`` directories from the launch
        args, added to the private config's workspace-write roots at start
        because a ``--remote`` TUI cannot carry them.
    """

    codex_path: str
    socket_path: Path
    codex_home: Path
    env: dict[str, str]
    config_overrides: list[str]
    cwd: Path
    bridge_dir: Path
    developer_instructions: str | None = None
    ap_server_url: str | None = None
    ap_auth_headers: dict[str, str] | None = None
    python_executable: str | None = None
    listen_url: str | None = None
    proc: asyncio.subprocess.Process | None = None
    stderr_task: asyncio.Task[None] | None = None
    recent_stderr: list[str] | None = None
    policy_hook_disabled_reason: str | None = None
    policy_notice_pending: bool = False
    pinned_model: str | None = None
    pinned_effort: str | None = None
    service_tier: str | None = None
    model_catalog_rows: list[_JsonObject] | None = None
    process_registry_tag: str | None = None
    process_owner_lock: CodexNativeProcessOwnerLock | None = None
    process_group_id: int | None = None
    codex_cli_version: tuple[int, int, int] | None = None
    trust_project: bool = False
    trust_all_hooks: bool = False
    router_hooks_registered: bool = False
    context_catalog_task: asyncio.Task[None] | None = None
    reconcile_process_registry: bool = True
    config_profile: str | None = None
    session_id: str | None = None
    writable_roots: tuple[str, ...] = ()
    permission_launch_args: tuple[str, ...] = ()
    bypass_sandbox: bool = False
    workspace_profile: CodexWorkspaceProfile | None = None
    app_server_command: tuple[str, ...] = ()
    active_harnesses: Collection[str] | None = None
    kit_session_home: KitSessionHomeConfig | None = None
    resume_thread_id: str | None = None
    stderr_capture_error_type: str | None = field(default=None, init=False)
    # First TLS certificate failure the launcher printed; mirrored into the
    # bridge so the forwarder can fail a stuck turn with the cause.
    certificate_failure: CertificateFailure | None = field(default=None, init=False)
    _stderr_diagnostics: CodexStderrDiagnostics | None = field(default=None, init=False)
    auto_title_relay: asyncio.Server | None = field(default=None, init=False)
    _auto_title_relay_identity: tuple[int, int] | None = field(default=None, init=False)
    agent_pid: int | None = field(default=None, init=False)
    process_start_stamp: float | None = field(default=None, init=False)
    resident_incarnation_id: str = field(default_factory=lambda: uuid.uuid4().hex, init=False)
    exit_confirmed: bool = field(default=False, init=False)
    process_exit_confirmed: bool = field(default=False, init=False)
    _resident_spawned: bool = field(default=False, init=False, repr=False)
    _startup_ready_deadline: float | None = field(default=None, init=False, repr=False)
    _lifecycle_lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False, repr=False)
    _start_generation: int = field(default=0, init=False, repr=False)
    _skip_launch_registry: bool = field(default=False, init=False, repr=False)
    _kit_launch: KitManagedAppServerLaunch | None = field(default=None, init=False, repr=False)
    _resume_bindings: tuple[KitSessionBinding, KitSessionBinding] | None = field(
        default=None, init=False, repr=False
    )
    _prepared_kit_config_sha256: str | None = field(default=None, init=False, repr=False)

    def _mcp_launch_context(self) -> tuple[Sequence[str], Path]:
        """Resolve only supported strict-mode commands before inspecting CLI config."""
        from omnigent.config import global_config_path
        from omnigent.host.harness_startup import (
            env_wrapper_chdir,
            env_wrapper_command,
            env_wrapper_environment,
        )
        from omnigent.mcp_disabled_servers import McpStrictModeError
        from omnigent.mcp_inheritance import resolve_mcp_inheritance

        configured = self.app_server_command or (self.codex_path,)
        executable = configured[0]
        args = list(configured[1:])
        cwd = self.cwd
        if resolve_mcp_inheritance("codex-native").inherit:
            return tuple(args), cwd

        def refuse() -> NoReturn:
            raise McpStrictModeError(
                "codex-native",
                global_config_path(),
                "unresolved app-server launch context",
                problem=(
                    "strict MCP discovery requires Codex directly or a supported env wrapper "
                    "that preserves the session's private CODEX_HOME"
                ),
            )

        if Path(executable).name == "env":
            env = {**self.env, "CODEX_HOME": str(self.codex_home)}
            wrapper = env_wrapper_environment(executable, args, env)
            command = env_wrapper_command(executable, args, env)
            if wrapper is None or command is None:
                refuse()
            changed = env_wrapper_chdir(executable, args, env)
            if changed is not None:
                cwd = (cwd / changed).resolve()
            effective = dict(env) if wrapper.inherit else {}
            for name in wrapper.unset:
                effective.pop(name, None)
            effective.update(wrapper.variables)
            home = effective.get("CODEX_HOME")
            if not home or (cwd / home).resolve() != self.codex_home.resolve():
                refuse()
            executable, args = command
        if Path(executable).name != "codex" and executable != self.codex_path:
            refuse()
        return tuple(args), codex_workspace_roots(args, cwd)[0]

    async def _spawn_app_server_process(self, resolved_listen: str) -> None:
        """Spawn one owned app-server incarnation on the selected transport."""
        self.process_registry_tag = f"codex-native-{uuid.uuid4().hex}"
        config_overrides = [*self.config_overrides]
        if self.workspace_profile is not None:
            config_overrides.extend(self.workspace_profile.config_overrides)
        if self.session_id:
            config_overrides.append(
                f"{CODEX_PRIMARY_SESSION_ID_CONFIG_KEY}={json.dumps(self.session_id)}"
            )
        executable, *launch_args = self.app_server_command or (self.codex_path,)
        if self.kit_session_home is not None:
            from omnigent.harnesses.codex_native.kit_session_home import (
                KitManagedAppServerLaunch,
                build_binding_from_ready,
                read_kit_session_binding,
                resolve_kit_session_launch,
                sanitize_private_session_config,
                session_home_preparation_lease,
                write_kit_session_binding,
            )

            self.agent_pid = None
            self.process_owner_lock = None
            self.process_start_stamp = None
            self.process_group_id = None
            saved_binding = read_kit_session_binding(self.bridge_dir)
            plan = await resolve_kit_session_launch(
                self.kit_session_home,
                model=self.pinned_model,
                bridge_dir=self.bridge_dir,
                thread_id=self.resume_thread_id,
                saved_binding=saved_binding,
            )
            config_sha256 = self._prepared_kit_config_sha256
            self._prepared_kit_config_sha256 = None
            if config_sha256 is None:
                with session_home_preparation_lease(self.bridge_dir):
                    config_sha256 = await asyncio.to_thread(
                        sanitize_private_session_config, self.codex_home
                    )
            kit_launch = KitManagedAppServerLaunch(
                config=self.kit_session_home,
                bridge_dir=self.bridge_dir,
                plan=plan,
                config_sha256=config_sha256,
                listen_url=resolved_listen,
                codex_path=executable,
                config_overrides=config_overrides,
                extra_args=launch_args,
                thread_id=self.resume_thread_id,
                saved_binding=saved_binding,
            )
            ready = await kit_launch.start()
            self._kit_launch = kit_launch
            self.proc = kit_launch.proc
            self.resident_incarnation_id = uuid.uuid4().hex
            self._resident_spawned = True
            self.exit_confirmed = False
            self.process_exit_confirmed = False
            if self.session_id:
                binding = build_binding_from_ready(
                    session_id=self.session_id,
                    bridge_dir=self.bridge_dir,
                    plan=plan,
                    ready_event=ready,
                    thread_id=self.resume_thread_id,
                    previous=saved_binding,
                    publication_revision=self.kit_session_home.expected_publication_revision,
                )
                if self.resume_thread_id is not None and saved_binding is not None:
                    self._resume_bindings = (saved_binding, binding)
                else:
                    await asyncio.to_thread(write_kit_session_binding, self.bridge_dir, binding)
            self.recent_stderr = []
            self.stderr_task = asyncio.create_task(
                self._stderr_loop(),
                name="codex-native-app-server-stderr",
            )
            return
        argv = _build_native_codex_app_server_argv(
            codex_argv0=Path(executable).name,
            session_tag=self.process_registry_tag,
            listen_url=resolved_listen,
            config_overrides=config_overrides,
            launch_args=launch_args,
        )
        app_server_env = {**self.env, "CODEX_HOME": str(self.codex_home)}
        # An inherited value would name the parent's app-server, not this one.
        strip_codex_agent_pid_env(app_server_env)
        self.agent_pid = None
        if os.name == "posix":
            # An inherited value would point at a different app-server.
            app_server_env[CODEX_AUTO_TITLE_SOCKET_ENV] = str(self.socket_path)
        proc_env = codex_app_server_diagnostic_env(app_server_env)
        self.process_owner_lock = (
            None if self._skip_launch_registry else acquire_codex_native_process_owner_lock()
        )
        self.process_start_stamp = None
        try:
            self.proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
                env=proc_env,
                cwd=str(self.cwd),
                executable=executable,
                **_proc.spawn_kwargs(),
            )
            self.resident_incarnation_id = uuid.uuid4().hex
            with contextlib.suppress(psutil.Error):
                self.process_start_stamp = _proc._process_start_stamp(
                    psutil.Process(self.proc.pid)
                )
            self._resident_spawned = True
            self.exit_confirmed = False
            self.process_exit_confirmed = False
        except BaseException:
            if self.process_owner_lock is not None:
                self.process_owner_lock.close(check_registry=False, remove_owner_evidence=True)
                self.process_owner_lock = None
            raise
        self.process_group_id = _process_group_id(self.proc)
        if self.process_owner_lock is not None and not self._skip_launch_registry:
            try:
                register_codex_native_process(
                    pid=self.proc.pid,
                    pgid=self.process_group_id,
                    session_tag=self.process_registry_tag,
                    owner_lock_path=self.process_owner_lock.path,
                    raise_on_lock_timeout=True,
                )
            except _RegistryLockTimeout as error:
                log_registry_lock_timeout("registration", error)
                self._skip_launch_registry = True
                self.process_owner_lock.close(check_registry=False, remove_owner_evidence=True)
                self.process_owner_lock = None
        self.recent_stderr = []
        self.stderr_task = asyncio.create_task(
            self._stderr_loop(),
            name="codex-native-app-server-stderr",
        )

    async def start(self) -> None:
        """Start without replacing an incarnation whose exit is unconfirmed."""
        async with self._lifecycle_lock:
            if (self._resident_spawned or self.proc is not None) and not self.exit_confirmed:
                raise RuntimeError("Previous Codex app-server exit is not confirmed")
            self._start_generation += 1
            await self._start()

    async def prepare_home_config(
        self,
    ) -> tuple[
        Path,
        tuple[int, int, int] | None,
        bool,
        Path | None,
        bool,
        object,
        str | None,
        str | None,
    ]:
        """Materialize the isolated CODEX_HOME config before endpoint admission."""
        self._skip_launch_registry = False
        self.codex_path = await asyncio.to_thread(
            snapshot_codex_binary, self.codex_path, env=self.env
        )
        if not self.cwd.is_dir():
            # Spawning in it would only fail with a bare ENOENT; name the cause.
            raise OmnigentError(
                "The session workspace is no longer available.", code=ErrorCode.WORKSPACE_MISSING
            )
        config_source = _codex_home_config_source_from_env()
        if self.codex_home.resolve() == config_source.resolve():
            raise ValueError(
                "Omnigent could not isolate this session's Codex configuration. "
                "Startup was stopped to protect your shared config. Please report this as a bug."
            )
        self.codex_home.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.codex_home, 0o700)
        # A previous launch's certificate record must not fail this launch's turns.
        clear_certificate_failure(self.bridge_dir)
        if self.listen_url is None or self.listen_url.startswith("unix://"):
            with contextlib.suppress(FileNotFoundError):
                self.socket_path.unlink()
        codex_version = await _native_codex_cli_version(self.codex_path, self.env)
        self.codex_cli_version = codex_version
        policy_hooks_supported = (
            codex_version is None or codex_version >= _MIN_POLICY_HOOK_CODEX_VERSION
        )
        router_bridge_dir = codex_router_bridge_dir(self.env)
        if router_bridge_dir is not None:
            skip_reason = codex_routing_hook_skip_reason(codex_version)
            if skip_reason is not None:
                _logger.warning("%s", skip_reason)
                router_bridge_dir = None
        self.router_hooks_registered = router_bridge_dir is not None and policy_hooks_supported
        routed_spawns = router_bridge_dir is not None
        minimal_config = codex_minimal_config_requested()
        mcp_servers = read_codex_mcp_servers(
            config_source,
            self.config_profile,
            codex_version=codex_version,
            minimal_config=minimal_config,
        )
        model_migration_target: str | None = None
        catalog: object = self.model_catalog_rows
        if self.trust_project and self.pinned_model:
            catalog_entry = _codex_model_catalog_entry(catalog, self.pinned_model)
            if catalog_entry is None or _codex_model_upgrade_metadata_is_malformed(catalog_entry):
                catalog = await asyncio.to_thread(
                    read_codex_model_catalog,
                    self.codex_path,
                    config_source,
                    timeout=_MODEL_MIGRATION_CATALOG_TIMEOUT_SECONDS,
                )
            model_migration_target = _codex_model_upgrade_target(catalog, self.pinned_model)
        is_kit_home = self.kit_session_home is not None
        sanitize_kit_config = None
        if is_kit_home:
            from omnigent.harnesses.codex_native.kit_session_home import (
                sanitize_private_session_config,
                session_home_preparation_lease,
            )

            sanitize_kit_config = sanitize_private_session_config
            prep_ctx: contextlib.AbstractContextManager[object] = session_home_preparation_lease(
                self.bridge_dir
            )
        else:
            prep_ctx = contextlib.nullcontext()
        with prep_ctx:
            await asyncio.to_thread(
                _populate_codex_home_config,
                self.codex_home,
                config_source,
                inject_hooks=self.router_hooks_registered,
                extend_model_catalog=codex_extended_catalog_requested(self.env),
                catalog_config_overrides=self.config_overrides,
                catalog_profile=self.config_profile,
                catalog_codex_version=codex_version,
                supported_efforts=CODEX_NATIVE_EFFORTS | {CODEX_PERSISTENT_EFFORT},
                minimal_config=minimal_config,
                include_credentials=not is_kit_home,
            )
            if is_kit_home:
                compose_profile_instructions = False
            else:
                compose_profile_instructions = _materialize_codex_profile_for_start(
                    self.codex_home,
                    config_source,
                    self.config_profile,
                    codex_version=codex_version,
                    agent_instructions=self.developer_instructions,
                )
            if self.trust_project:
                _trust_codex_project(self.codex_home, self.cwd)
            _add_codex_writable_roots(self.codex_home, self.writable_roots)
            _inject_mcp_server_config(
                self.codex_home,
                self.bridge_dir,
                self.python_executable,
                mcp_servers=mcp_servers,
                routed_spawns=routed_spawns,
            )
            if self.pinned_model:
                _pin_codex_config_model(self.codex_home, self.pinned_model)
                if model_migration_target is not None:
                    _acknowledge_codex_model_migration(
                        self.codex_home,
                        self.pinned_model,
                        model_migration_target,
                    )
            if self.service_tier is not None:
                _pin_codex_config_service_tier(self.codex_home, self.service_tier)
            effective_model = self.pinned_model or read_codex_home_config_model(self.codex_home)
            requested_effort = self.pinned_effort or read_codex_home_config_effort(self.codex_home)
            if (
                requested_effort == CODEX_PERSISTENT_EFFORT
                and effective_model is not None
                and not codex_model_supports_effort(
                    effective_model, catalog, CODEX_PERSISTENT_EFFORT
                )
                and self.codex_path is not None
            ):
                catalog = await asyncio.to_thread(
                    read_codex_model_catalog,
                    self.codex_path,
                    config_source,
                    timeout=_MODEL_MIGRATION_CATALOG_TIMEOUT_SECONDS,
                )
            effective_effort = clamp_codex_effort_for_model(
                requested_effort, effective_model, catalog
            )
            if effective_effort == CODEX_PERSISTENT_EFFORT and (
                not effective_model
                or not codex_model_supports_effort(
                    effective_model, catalog, CODEX_PERSISTENT_EFFORT
                )
            ):
                effective_effort = None
                if read_codex_home_config_effort(self.codex_home) == CODEX_PERSISTENT_EFFORT:
                    _pin_codex_config_effort(self.codex_home, "high", effective_model)
            elif effective_effort and (self.pinned_effort or effective_effort != requested_effort):
                _pin_codex_config_effort(self.codex_home, effective_effort, effective_model)
            _sync_codex_developer_instructions(
                self.codex_home,
                self.developer_instructions,
                use_current_base=compose_profile_instructions,
            )
            if sanitize_kit_config is not None:
                self._prepared_kit_config_sha256 = await asyncio.to_thread(
                    sanitize_kit_config, self.codex_home
                )
            else:
                self.config_overrides = await prepare_codex_provider_config(
                    self.codex_home,
                    self.config_overrides,
                    source_home=config_source,
                    codex_path=self.codex_path,
                    cwd=self.cwd,
                    env=self.env,
                    client_surface=self.env.get(CLIENT_SURFACE_ENV_VAR),
                    app_server_command=self.app_server_command,
                )
        prepared = (
            config_source,
            codex_version,
            policy_hooks_supported,
            router_bridge_dir,
            minimal_config,
            catalog,
            effective_model,
            effective_effort,
        )
        self._prepared_home_config: (
            tuple[
                Path,
                tuple[int, int, int] | None,
                bool,
                Path | None,
                bool,
                object,
                str | None,
                str | None,
            ]
            | None
        ) = prepared
        return prepared

    async def _start(self) -> None:
        """
        Start the Codex app-server and wait for the socket.

        :returns: None.
        :raises OmnigentError: ``WORKSPACE_MISSING`` when the session's working
            directory was removed, e.g. a deleted git worktree.
        """
        prepared = getattr(self, "_prepared_home_config", None)
        if prepared is None:
            prepared = await self.prepare_home_config()
        self._prepared_home_config = None
        (
            config_source,
            codex_version,
            policy_hooks_supported,
            router_bridge_dir,
            minimal_config,
            catalog,
            effective_model,
            effective_effort,
        ) = prepared
        self.context_catalog_task = asyncio.create_task(
            self._populate_context_catalog(config_source),
            name="codex-native-context-catalog",
        )
        if codex_version is not None and not policy_hooks_supported:
            self._disable_policy_hook(
                f"Codex CLI {_format_codex_version(codex_version)} is older than "
                f"{_format_codex_version(_MIN_POLICY_HOOK_CODEX_VERSION)}; upgrade "
                "codex to enforce tool-call policies."
            )
        else:
            # Register the Omnigent policy hook in this private CODEX_HOME
            # *before* launching the app-server so codex discovers it at
            # config load. The Omnigent coordinates the hook subprocess
            # needs go in the bridge dir's policy_hook.json; without
            # ap_server_url the hook is still registered + trusted but
            # no-ops.
            _write_codex_policy_hooks_file(
                self.codex_home,
                self.bridge_dir,
                self.python_executable,
                router_bridge_dir=router_bridge_dir,
                router_session_id=codex_router_session_id(self.env),
                user_hooks_source=config_source / _CODEX_HOOKS_FILE,
                # The runner only advertises a route-turn endpoint for a
                # session that launched with Smart Routing on, so its presence
                # is the switch for the first-message routing hook. Same
                # rendezvous-as-switch shape as the subagent router above.
                turn_routing=_turn_router_advertised(self.bridge_dir),
            )
            if self.ap_server_url:
                write_policy_hook_config(
                    self.bridge_dir,
                    ap_server_url=self.ap_server_url,
                    ap_auth_headers=self.ap_auth_headers or {},
                )
        if self.reconcile_process_registry:
            try:
                reconcile_codex_native_process_registry(raise_on_lock_timeout=True)
            except _RegistryLockTimeout as error:
                log_registry_lock_timeout("launch", error)
                self._skip_launch_registry = True
        # Off the loop: sqlite reads plus, only when a lease is found, one
        # machine-wide ps scan.
        await asyncio.to_thread(
            _recover_orphaned_codex_backfill_lease,
            self.codex_home,
            self.bridge_dir,
        )
        resolved_listen = self.listen_url or f"unix://{self.socket_path}"
        effort_catalog_transport = self.listen_url or str(self.socket_path)
        _effort_catalog_cache.pop(effort_catalog_transport, None)
        _effort_catalog_misses.pop(effort_catalog_transport, None)
        if self.session_id:
            self.env[PRIMARY_SESSION_ID_ENV_VAR] = self.session_id
        else:
            self.env.pop(PRIMARY_SESSION_ID_ENV_VAR, None)

        def build_workspace_profile() -> CodexWorkspaceProfile | None:
            import tomllib

            if (
                self.bypass_sandbox
                or codex_version is None
                or codex_version < MIN_NATIVE_PROFILE_CODEX_VERSION
            ):
                return None
            try:
                config_path = self.codex_home / "config.toml"
                private_config = (
                    tomllib.loads(config_path.read_text(encoding="utf-8"))
                    if config_path.exists()
                    else {}
                )
            except (OSError, UnicodeError, tomllib.TOMLDecodeError):
                return None
            return codex_workspace_profile(
                self.cwd,
                launch_args=self.permission_launch_args,
                server_overrides=self.config_overrides,
                private_config=private_config,
                codex_version=codex_version,
                windows_sdk=os.name == "nt",
            )

        self.workspace_profile = await asyncio.to_thread(build_workspace_profile)
        from omnigent.mcp_disabled_servers import (
            RELAUNCH_WITHOUT_OVERRIDES_EVENT,
            plan_codex_launch,
        )

        mcp_launch_args, mcp_launch_cwd = self._mcp_launch_context()
        mcp_plan = plan_codex_launch(
            self.config_overrides,
            executor="codex-native",
            active_harnesses=self.active_harnesses,
            codex_home=self.codex_home,
            cwd=mcp_launch_cwd,
            launch_args=mcp_launch_args,
        )
        self.config_overrides = _enable_codex_mcp_tool_refresh(
            mcp_plan.config_overrides, codex_version, self.config_profile
        )
        await self._spawn_app_server_process(resolved_listen)
        # Ordering invariant: hooks.json is written before the spawn above,
        # and the trust handshake must complete before the first turn — codex
        # resolves trust when it dispatches a hook, so trust landing after the
        # spawn is fine, but a turn started before it runs unhooked. The
        # handshake cannot precede the spawn (``hooks/list`` is an app-server
        # RPC), so callers must not launch the TUI or dispatch a turn until
        # ``start()`` returns.
        # Readiness failure (the app-server never came up) is fatal and
        # tears down the subprocess so it is not orphaned. Policy-hook
        # trust, by contrast, is best-effort: a trust failure degrades the
        # session to "no enforcement" with a surfaced reason rather than
        # blocking session creation (fail-open). ``BaseException`` on the
        # outer guard so a cancellation mid-trust still tears down.
        self._startup_ready_deadline = (
            asyncio.get_running_loop().time() + _APP_SERVER_READY_TIMEOUT_SECONDS
        )
        try:
            try:
                try:
                    startup_client = await self._wait_until_ready()
                except Exception as startup_error:
                    fallback = mcp_plan.overrides_after_early_exit()
                    if (
                        fallback is None
                        or self.proc is None
                        or not await subprocess_exited(self.proc)
                    ):
                        raise
                    _logger.warning(RELAUNCH_WITHOUT_OVERRIDES_EVENT)
                    await self._close_locked()
                    if not self.exit_confirmed:
                        raise RuntimeError(
                            "Codex app-server exit could not be confirmed before MCP fallback"
                        ) from startup_error
                    self.certificate_failure = None
                    clear_certificate_failure(self.bridge_dir)
                    self.config_overrides = _enable_codex_mcp_tool_refresh(
                        fallback, codex_version, self.config_profile
                    )
                    if resolved_listen.startswith("unix://"):
                        self.socket_path.unlink(missing_ok=True)
                    await self._spawn_app_server_process(resolved_listen)
                    startup_client = await self._wait_until_ready()
            except CodexAppServerSilentStartTimeout as silent:
                if asyncio.get_running_loop().time() >= self._startup_ready_deadline:
                    raise RuntimeError(str(silent)) from silent
                # A fresh app-server can stall before initialization; a second spawn
                # can recover. Reuse the transport: callers captured the listen
                # URL before start() and hand it to the TUI, forwarder and bridge.
                with contextlib.suppress(Exception):  # diagnostics never block recovery
                    _logger.warning(
                        "Codex app-server never initialized and is still running "
                        "(recent_stderr_bytes=%d); respawning it once on the same transport",
                        silent.recent_stderr_bytes,
                        extra=self._startup_snapshot_event(
                            "codex_app_server_silent_start_respawn",
                            silent,
                            recent_stderr_bytes=silent.recent_stderr_bytes,
                            last_error_type=silent.last_error_type,
                        ),
                    )
                await self._close_locked()
                if not self.exit_confirmed:
                    raise RuntimeError(
                        "Silent Codex app-server exit could not be confirmed"
                    ) from silent
                self._start_generation += 1
                self.context_catalog_task = asyncio.create_task(
                    self._populate_context_catalog(config_source),
                    name="codex-native-context-catalog",
                )
                # Diagnostics from a process that never served must not fail
                # the replacement's turns.
                self.certificate_failure = None
                clear_certificate_failure(self.bridge_dir)
                if resolved_listen.startswith("unix://"):
                    with contextlib.suppress(FileNotFoundError):
                        self.socket_path.unlink()
                await self._spawn_app_server_process(resolved_listen)
                # Recovery shares the first attempt's final readiness deadline.
                try:
                    startup_client = await self._wait_until_ready()
                except CodexAppServerSilentStartTimeout as second:
                    raise RuntimeError(str(second)) from second
            # The spawned CLI can be a wrapper that exits while the native
            # server lives on; the innermost process is the stable identity.
            if self.kit_session_home is not None:
                from omnigent.harnesses.codex_native.kit_session_home import KitSessionHomeRefused

                init_result = startup_client.initialize_result
                reported_home = (
                    init_result.get("codexHome") if isinstance(init_result, dict) else None
                )
                if (
                    not isinstance(reported_home, str)
                    or not reported_home
                    or os.path.realpath(reported_home) != os.path.realpath(str(self.codex_home))
                ):
                    await startup_client.close()
                    raise KitSessionHomeRefused("session_home_mismatch")
            proc = self.proc
            assert proc is not None
            self.agent_pid = await asyncio.to_thread(
                _proc.native_server_pid, proc.pid, "app-server"
            )
            try:
                if not minimal_config:
                    try:
                        await inherit_codex_hook_approvals(
                            startup_client.request,
                            cwd=str(self.cwd),
                            source_home=config_source,
                            private_home=self.codex_home,
                        )
                    except Exception:
                        _logger.warning(
                            "Codex user hook approval inheritance failed", exc_info=True
                        )
                # Standalone CLI launches may have no shared catalog snapshot.
                # Correct their copied defaults before a TUI creates its thread.
                if (
                    effective_model
                    and effective_effort
                    and _codex_model_catalog_entry(catalog, effective_model) is None
                ):
                    resolved_effort = effective_effort
                    try:
                        resolved_effort = await resolve_codex_effort_for_model(
                            startup_client,
                            effective_effort,
                            effective_model,
                            transport=effort_catalog_transport,
                        )
                        if resolved_effort != effective_effort:
                            await asyncio.wait_for(
                                startup_client.request(
                                    "config/batchWrite",
                                    {
                                        "filePath": str(self.codex_home / "config.toml"),
                                        "edits": [
                                            {
                                                "keyPath": "model_reasoning_effort",
                                                "value": resolved_effort,
                                                "mergeStrategy": "replace",
                                            }
                                        ],
                                    },
                                ),
                                timeout=_EFFORT_REPAIR_WRITE_TIMEOUT_SECONDS,
                            )
                    except Exception:
                        _logger.warning(
                            "Could not persist supported Codex reasoning effort at startup",
                            exc_info=True,
                        )
                        if resolved_effort != effective_effort:
                            # The app-server and TUI read this file when the thread is created.
                            # If it cannot be written either, stop rather than launch the pair.
                            _pin_codex_config_effort(
                                self.codex_home, resolved_effort, effective_model
                            )
                await self._pin_effective_model_provider(startup_client)
                if self.policy_hook_disabled_reason is None:
                    try:
                        await self._trust_policy_hooks(client=startup_client)
                    except Exception as exc:  # noqa: BLE001 - degrade, never block startup
                        self._disable_policy_hook(f"Codex policy hook could not be trusted: {exc}")
            finally:
                try:
                    await startup_client.close()
                except Exception:
                    _logger.warning("Could not close Codex startup client", exc_info=True)
            if os.name == "posix" and resolved_listen.startswith("ws://"):
                try:
                    relay_target = urllib.parse.urlsplit(resolved_listen)
                    (
                        self.auto_title_relay,
                        self._auto_title_relay_identity,
                    ) = await _start_app_server_socket_relay(
                        self.socket_path,
                        relay_target.hostname or "127.0.0.1",
                        relay_target.port or 80,
                    )
                except Exception:
                    _logger.warning(
                        "Could not start the Codex auto-title socket relay at %s",
                        self.socket_path,
                        exc_info=True,
                    )
        except BaseException as exc:
            if isinstance(exc, Exception):
                self._log_startup_failure_snapshot(exc)
            await self._close_locked()
            raise

    def _startup_snapshot_event(
        self, event_name: str, exc: Exception, **attributes: object
    ) -> dict[str, object]:
        """Build a debug event carrying the owned child's state before ``close()`` discards it."""
        diagnostics: dict[str, object]
        try:
            diagnostics = collect_codex_startup_diagnostics(self)
        except Exception as diagnostics_error:  # noqa: BLE001 - never replace the startup error
            diagnostics = {"diagnostics_error_type": type(diagnostics_error).__name__}
        event = debug_event(event_name, session_id=self.session_id)
        event["attributes"] = {
            "harness": "codex-native",
            "phase": "app_server_startup",
            "exception_type": type(exc).__name__,
            **diagnostics,
            **attributes,
        }
        return event

    def _log_startup_failure_snapshot(self, exc: Exception) -> None:
        """Record the owned child's state before ``close()`` discards it."""
        with contextlib.suppress(Exception):
            _logger.warning(
                "Codex app-server startup failed before cleanup",
                extra=self._startup_snapshot_event("codex_app_server_start_failed", exc),
            )

    async def _pin_effective_model_provider(self, client: CodexAppServerClient) -> None:
        """
        Repoint the launch's ``model_provider`` pin at Codex's effective provider.

        A managed config layer outranks ``-c model_provider``, but a ``--remote``
        TUI still starts its thread under the pinned provider, and Codex 0.166+
        then refuses every turn on that thread.

        :param client: Initialized startup client.
        :returns: None.
        """
        if (
            self.codex_cli_version is not None
            and self.codex_cli_version < _MIN_MODEL_PROVIDER_CHECK_CODEX_VERSION
        ) or not any(
            override.startswith(_MODEL_PROVIDER_OVERRIDE_PREFIX)
            for override in self.config_overrides
        ):
            return
        try:
            response = await asyncio.wait_for(
                client.request("config/read", {"includeLayers": False, "cwd": str(self.cwd)}),
                timeout=_MODEL_PROVIDER_READ_TIMEOUT_SECONDS,
            )
        except Exception:  # the launch's own pin is still usable
            _logger.warning("Could not read Codex's effective model provider", exc_info=True)
            return
        result = response.get("result")
        config = result.get("config") if isinstance(result, dict) else None
        effective = config.get("model_provider") if isinstance(config, dict) else None
        if not isinstance(effective, str) or not effective:
            return
        pin = f"{_MODEL_PROVIDER_OVERRIDE_PREFIX}{json.dumps(effective)}"
        overrides = [
            pin if override.startswith(_MODEL_PROVIDER_OVERRIDE_PREFIX) else override
            for override in self.config_overrides
        ]
        if overrides != self.config_overrides:
            _logger.warning(
                "Codex runs model provider %r over this launch's pin (likely a managed "
                "config); the terminal uses it too",
                effective,
            )
            self.config_overrides = overrides

    async def _trust_policy_hooks(self, *, client: CodexAppServerClient | None = None) -> None:
        """
        Mark the registered Omnigent policy hook as trusted.

        A freshly-written non-managed hook is ``untrusted`` and codex
        silently skips untrusted hooks — for a policy gate that is a
        fail-open. It reuses the initialized startup client when supplied;
        direct callers get a transient client. The same ``hooks/list`` →
        ``config/batchWrite`` trust flow codex's own TUI uses then verifies
        the hook is trusted. ``--listen`` may be a unix socket (local CLI) or
        a loopback websocket (host runner); both transports are handled.

        :returns: None.
        :raises RuntimeError: If the policy hook is missing from the
            discovered set or remains untrusted after the trust write —
            either condition means enforcement would silently not run.
            The message is augmented with codex's captured configuration
            error (see :meth:`_codex_config_error_hint`) when present.
        """
        owns_client = client is None
        if client is None:
            if self.listen_url and self.listen_url.startswith("ws://"):
                client = CodexAppServerClient(
                    ws_url=self.listen_url,
                    client_name="omnigent-policy-trust",
                )
            else:
                client = CodexAppServerClient(
                    self.socket_path,
                    client_name="omnigent-policy-trust",
                )
        try:
            if owns_client:
                await client.connect()
            await trust_native_policy_hooks(client, cwd=str(self.cwd))
            # Routing hooks live in the same generated file but under a
            # different module, so they need their own trust pass. Best
            # effort: a routing-trust failure must not disable the policy
            # gate, so it is logged instead of raised.
            if self.router_hooks_registered:
                try:
                    await trust_codex_router_hooks(client.request, cwd=str(self.cwd))
                except Exception:
                    _logger.warning(
                        "codex subagent-routing hook trust failed; routing will not be enforced",
                        exc_info=True,
                    )
            # Runner-owned sessions launch the TUI with
            # ``--dangerously-bypass-hook-trust``, but codex ignores that flag
            # for the startup hook-review screen on a persistent ``resume``
            # attach, stranding a resumed web session behind the interactive
            # "Hooks need review" prompt. Persist trust for every merged hook so
            # the review finds nothing to review. Best effort: a failure only
            # risks the review screen reappearing, never blocks startup.
            if self.trust_all_hooks:
                try:
                    still_untrusted = await trust_all_codex_hooks(
                        client.request, cwd=str(self.cwd)
                    )
                    if still_untrusted:
                        _logger.warning(
                            "codex hook trust-all left %d hook(s) untrusted; the startup "
                            "hook-review screen may still appear on resume: %s",
                            len(still_untrusted),
                            ", ".join(still_untrusted),
                        )
                except Exception:
                    _logger.warning(
                        "codex hook trust-all failed; the startup hook-review screen "
                        "may appear on resume",
                        exc_info=True,
                    )
        except RuntimeError as exc:
            raise RuntimeError(f"{exc}{self._codex_config_error_hint()}") from exc
        finally:
            if owns_client:
                await client.close()

    def _codex_config_error_hint(self) -> str:
        """
        Return a hint drawn from codex stderr when policy-hook trust fails.

        Codex logs ``Invalid configuration; using defaults`` when the
        per-session ``config.toml`` is not valid TOML, then loads zero
        hooks — the most common cause of a "not discovered" failure.
        Surfacing the captured stderr line (which the trust handshake
        otherwise never sees) turns an opaque failure into a
        self-diagnosing error pointing at the offending config file.

        :returns: A space-prefixed hint string, or ``""`` when codex
            reported no configuration problem.
        """
        config_errors = [
            line for line in (self.recent_stderr or []) if "Invalid configuration" in line
        ]
        if not config_errors:
            return ""
        joined = " | ".join(config_errors[-3:])
        return (
            f" Codex reported a configuration problem (the per-session config "
            f"{self.codex_home / 'config.toml'} is likely invalid TOML, so codex "
            f"loaded no hooks): {joined}"
        )

    def _disable_policy_hook(self, reason: str) -> None:
        """
        Record that tool-call policy enforcement is inactive (fail-open).

        Single entry point used by :meth:`start` for both degrade paths
        (codex too old, trust handshake failed). Stores the reason, flags
        a one-shot web-UI notice for the runner's ensure handler to
        surface, and logs (see :meth:`_warn_policy_hook_disabled`).

        :param reason: Human-readable cause, e.g. ``"Codex CLI 0.128.0 is
            older than 0.129.0; upgrade codex to enforce tool-call
            policies."``.
        :returns: None.
        """
        self.policy_hook_disabled_reason = reason
        self.policy_notice_pending = True
        self._warn_policy_hook_disabled()

    def _warn_policy_hook_disabled(self) -> None:
        """
        Log that tool-call policy enforcement is inactive for this session.

        Called by :meth:`start` when it degrades the session to "no
        enforcement" — either codex is too old to trust the hook, or the
        trust handshake failed. The reason is in
        :attr:`policy_hook_disabled_reason`. When Omnigent coordinates are
        present (``ap_server_url`` set) enforcement was intended, so this
        is a loud ``warning``; otherwise nothing would have been enforced
        anyway and it is an ``info``.

        :returns: None.
        """
        message = "Native tool-call policy enforcement is NOT active for this session: %s"
        if self.ap_server_url:
            _logger.warning(message, self.policy_hook_disabled_reason)
        else:
            _logger.info(message, self.policy_hook_disabled_reason)

    def close(self) -> Coroutine[None, None, None]:
        """Bind teardown to this start attempt before a caller defers awaiting it."""
        return self._close_generation(self._start_generation)

    async def _close_generation(self, start_generation: int) -> None:
        async with self._lifecycle_lock:
            if start_generation == self._start_generation:
                await self._close_locked()

    async def _close_locked(self) -> None:
        """
        Stop the app-server subprocess.

        :returns: None.
        """
        group_empty = False
        windows_reaped = False
        used_kill_tree = False
        process = self.proc
        kit_launch = self._kit_launch
        self._kit_launch = None
        try:
            if kit_launch is not None:
                group_empty = await kit_launch.close()
            else:
                if self.proc is not None and self.proc.returncode is None:
                    if os.name == "posix":
                        await _reap_process_group_survivors(
                            self.process_group_id, self.process_registry_tag
                        )
                    else:
                        _terminate_process_tree(self.proc)
                    try:
                        await asyncio.wait_for(self.proc.wait(), timeout=5.0)
                    except TimeoutError:
                        if os.name != "posix":
                            used_kill_tree = True
                            _kill_process_tree(self.proc)
                            await self.proc.wait()
                # The npm wrapper can exit while the tree it started survives, so
                # the recorded group decides when the registry entry is gone.
                group_empty = await _reap_process_group_survivors(
                    self.process_group_id, self.process_registry_tag
                )
            if (
                os.name != "posix"
                and IS_WINDOWS
                and self.process_registry_tag is not None
                and process is not None
                and process.returncode is not None
                and not (used_kill_tree and _proc.has_unresolved_identities(process))
            ):
                windows_reaped = await asyncio.to_thread(
                    reap_windows_tagged_processes,
                    self.process_registry_tag,
                    owner_lock_path=(
                        self.process_owner_lock.path
                        if self.process_owner_lock is not None
                        else None
                    ),
                )
        finally:
            group_exit_confirmed = os.name == "posix" and group_empty
            check_owner_registry = True
            if (
                not self._skip_launch_registry
                and self.process_registry_tag is not None
                and (group_exit_confirmed or windows_reaped)
            ):
                owner_lock_path = (
                    self.process_owner_lock.path if self.process_owner_lock is not None else None
                )
                try:
                    unregister_codex_native_process(
                        self.process_registry_tag,
                        owner_lock_path=owner_lock_path,
                        raise_on_lock_timeout=True,
                    )
                    if owner_lock_path is not None:
                        check_owner_registry = False
                except _RegistryLockTimeout as error:
                    log_registry_lock_timeout("unregistration", error)
                    self._skip_launch_registry = True
                    check_owner_registry = False
            if self.process_owner_lock is not None:
                self.process_owner_lock.close(check_registry=check_owner_registry)
            if self.auto_title_relay is not None:
                self.auto_title_relay.close()
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self.auto_title_relay.wait_closed(), timeout=1.0)
                # A newer instance may have rebound the path: unlink only while
                # it is still this object's relay socket.
                with contextlib.suppress(FileNotFoundError):
                    current = os.stat(self.socket_path)
                    if (current.st_dev, current.st_ino) == self._auto_title_relay_identity:
                        self.socket_path.unlink()
                self.auto_title_relay = None
                self._auto_title_relay_identity = None
            try:
                if self.stderr_task is not None and self._stderr_diagnostics is not None:
                    # A descendant can hold the pipe open, so bound the wait.
                    await asyncio.wait({self.stderr_task}, timeout=1.0)
            finally:
                try:
                    if self.stderr_task is not None:
                        self.stderr_task.cancel()
                        with contextlib.suppress(asyncio.CancelledError, Exception):
                            await self.stderr_task
                    if self.context_catalog_task is not None:
                        self.context_catalog_task.cancel()
                        with contextlib.suppress(asyncio.CancelledError):
                            await self.context_catalog_task
                finally:
                    diagnostics, self._stderr_diagnostics = self._stderr_diagnostics, None
                    self.proc = None
                    self.stderr_task = None
                    self.context_catalog_task = None
                    self.process_owner_lock = None
                    # Retain the exact recorded target while its exit is unknown.
                    if group_exit_confirmed or windows_reaped:
                        self.process_registry_tag = None
                        self.process_group_id = None
                    self.agent_pid = None
                    try:
                        if diagnostics is not None:
                            diagnostics.finish()
                            with contextlib.suppress(Exception):
                                await asyncio.to_thread(diagnostics.close)
                    finally:
                        self.process_exit_confirmed = self.process_exit_confirmed or (
                            process is not None and process.returncode is not None
                        )
                        self.exit_confirmed = self.exit_confirmed or group_exit_confirmed

    async def _populate_context_catalog(self, source_home: Path) -> None:
        """Best-effort host model metadata for truthful compact progress."""
        kit_mode = self.kit_session_home is not None
        if kit_mode:
            from omnigent.harnesses.codex_native.kit_session_home import (
                restore_verified_kit_context_catalog,
            )

            restored = await asyncio.to_thread(
                restore_verified_kit_context_catalog, self.bridge_dir
            )
            if restored or (self.bridge_dir / "context_catalog.json").exists():
                return
        try:
            catalog = await asyncio.to_thread(
                read_codex_model_catalog,
                self.codex_path,
                source_home,
                timeout=_CONTEXT_CATALOG_TIMEOUT_SECONDS,
                bundled=True,
            )
            if catalog is not None:
                await asyncio.to_thread(
                    _write_context_catalog_if_unprotected,
                    self.bridge_dir,
                    catalog,
                    kit_mode=kit_mode,
                )
        except Exception:
            _logger.warning("Could not cache Codex compact metadata", exc_info=True)

    async def _wait_until_ready(self) -> CodexAppServerClient:
        """
        Wait until the app-server socket accepts an initialized
        client, and return that connection for startup RPCs.

        The budget bounds both connection retries and the initialize handshake.

        :returns: Connected app-server client. The caller owns it.
        :raises CodexAppServerSilentStartTimeout: If the budget expires while
            the process is still alive and never initialized; ``start()``
            respawns it once.
        :raises CodexModelProviderMissingError: If the app-server exits because
            its config selects an undefined model provider.
        :raises RuntimeError: If the app-server exits early.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _APP_SERVER_READY_TIMEOUT_SECONDS
        if self._startup_ready_deadline is not None:
            deadline = min(
                deadline,
                self._startup_ready_deadline,
                loop.time() + _APP_SERVER_READY_TIMEOUT_SECONDS * 2 / 3,
            )
        last_error: Exception | None = None
        while loop.time() < deadline:
            if self.proc is not None and self.proc.returncode is not None:
                recent_stderr = self.recent_stderr or []
                provider = _missing_model_provider(recent_stderr)
                if provider is not None:
                    raise CodexModelProviderMissingError(
                        provider, _codex_home_config_source_from_env() / "config.toml"
                    )
                detail = " | ".join(recent_stderr[-5:])
                raise RuntimeError(f"Codex app-server exited early: {detail}")
            client: CodexAppServerClient | None = None
            try:
                if self.listen_url and self.listen_url.startswith("ws://"):
                    client = CodexAppServerClient(
                        ws_url=self.listen_url,
                        client_name="omnigent-probe",
                    )
                else:
                    client = CodexAppServerClient(
                        self.socket_path,
                        client_name="omnigent-probe",
                    )
                async with asyncio.timeout_at(deadline):
                    await client.connect()
                return client
            except asyncio.CancelledError:
                if client is not None:
                    with contextlib.suppress(Exception):
                        await client.close()
                raise
            except Exception as exc:  # noqa: BLE001 - readiness retry boundary
                last_error = exc
                if client is not None:
                    with contextlib.suppress(Exception):
                        await client.close()
                remaining = deadline - loop.time()
                if remaining > 0:
                    await asyncio.sleep(min(_CONNECT_RETRY_DELAY_SECONDS, remaining))

        detail = " | ".join((self.recent_stderr or [])[-5:])
        target = self.listen_url or f"unix://{self.socket_path}"
        message = (
            f"Timed out after {_APP_SERVER_READY_TIMEOUT_SECONDS:g}s waiting for the "
            f"Codex app-server at {target}: {last_error}; stderr={detail}"
        )
        # Still running but never initialized: start() can respawn it once.
        if self.proc is not None and self.proc.returncode is None:
            recent_stderr_bytes = sum(
                len(line.encode("utf-8")) for line in (self.recent_stderr or [])
            )
            raise CodexAppServerSilentStartTimeout(
                message,
                recent_stderr_bytes,
                type(last_error).__name__ if last_error is not None else None,
            )
        raise RuntimeError(message)

    async def _stderr_loop(self) -> None:
        """
        Capture recent app-server stderr for diagnostics.

        :returns: None.
        """
        assert self.proc is not None and self.proc.stderr is not None
        diagnostics = None
        capture_enabled = harness_stderr_capture_enabled()
        self.stderr_capture_error_type = None
        if capture_enabled:
            try:
                diagnostics = CodexStderrDiagnostics(
                    session_id=self.session_id, bridge_dir=self.bridge_dir, pid=self.proc.pid
                )
            except Exception as exc:  # noqa: BLE001 - capture must never stop pipe draining
                self.stderr_capture_error_type = type(exc).__name__[:128]
                report_capture_start_failure(
                    session_id=self.session_id,
                    pid=self.proc.pid,
                    error_type=self.stderr_capture_error_type,
                )
        self._stderr_diagnostics = diagnostics
        pending = bytearray()
        omitted_bytes = 0
        record_limit = MAX_STDERR_RECORD_BYTES if diagnostics is not None else _STDERR_CHUNK_LIMIT

        def record_line(*, newline: bool = False) -> None:
            text = pending[:_STDERR_CHUNK_LIMIT].decode("utf-8", errors="replace").rstrip()
            if omitted_bytes or len(pending) > _STDERR_CHUNK_LIMIT:
                text = f"{text}...[truncated]"
            if self.recent_stderr is not None:
                self.recent_stderr.append(text)
                if len(self.recent_stderr) > 20:
                    self.recent_stderr.pop(0)
            if self.certificate_failure is None:
                failure = detect_certificate_failure(text)
                if failure is not None:
                    self.certificate_failure = failure
                    record_certificate_failure(self.bridge_dir, failure)
            if diagnostics is not None:
                diagnostics.submit(
                    bytes(pending) + (b"\n" if newline else b""), bytes_omitted=omitted_bytes
                )
            elif not capture_enabled:
                _logger.debug("codex-native app-server stderr: %s", text)

        try:
            # readline() raises on long diagnostics. Keep draining the pipe even
            # after truncating a line, or stderr backpressure can stall Codex.
            while chunk := await self.proc.stderr.read(8 * 1024):
                parts = chunk.split(b"\n")
                for index, part in enumerate(parts):
                    remaining = record_limit - len(pending)
                    pending.extend(part[:remaining])
                    omitted_bytes += max(0, len(part) - remaining)
                    if index < len(parts) - 1:
                        record_line(newline=True)
                        pending.clear()
                        omitted_bytes = 0
        except Exception:
            _logger.exception("Codex app-server stderr drain failed")
            raise
        finally:
            if pending or omitted_bytes:
                record_line()
            if diagnostics is not None:
                diagnostics.finish()


def _codex_policy_hook_command(bridge_dir: Path, python_executable: str | None) -> str:
    """
    Build the shell command codex runs for the policy hook.

    Runs python in isolated mode (``-I``): codex executes hooks with the
    session's workspace as cwd, and ``-m`` would otherwise put that
    workspace first on ``sys.path``. A workspace holding a directory named
    like one of our packages (the omnigent checkout itself, most obviously)
    then shadows the installed one and the hook dies on an import error
    that codex discards — a silent fail-open. Mirrors the ``-I`` the
    bridge's MCP server command already uses.

    :param bridge_dir: Native Codex bridge directory passed to the hook
        via ``--bridge-dir``.
    :param python_executable: Python executable to run, e.g.
        ``"/path/to/python"``. ``None`` uses :data:`sys.executable`.
    :returns: The shell command, the Python hook behind the allow-cache guard
        (:func:`omnigent.native.policy_allow_cache.guarded_hook_command`).
        The Python part is shell-escaped, e.g. ``"/path/python -I -m
        omnigent.harnesses.codex_native.hook evaluate-policy --bridge-dir
        /home/u/.omnigent/codex-native/abc"``.
    """
    python = python_executable or sys.executable
    command = shlex.join(
        [
            python,
            "-I",
            "-m",
            _POLICY_HOOK_MODULE,
            "evaluate-policy",
            "--bridge-dir",
            str(bridge_dir),
        ]
    )
    return policy_allow_cache.guarded_hook_command(bridge_dir, command)


def _turn_router_advertised(bridge_dir: Path) -> bool:
    """
    Report whether the runner advertised a ``route-turn`` endpoint here.

    :param bridge_dir: Native Codex bridge directory.
    :returns: ``True`` when a usable ``turn_router.json`` is present, i.e. the
        session launched with Smart Routing on.
    """
    from omnigent.inner.hook_scripts.subagent_router import read_router_endpoint
    from omnigent.runner.turn_routing import ADVERTISEMENT_FILE

    return read_router_endpoint(bridge_dir, filename=ADVERTISEMENT_FILE) is not None


def _codex_policy_hooks_settings(
    bridge_dir: Path,
    python_executable: str | None,
    *,
    turn_routing: bool = False,
) -> _JsonObject:
    """
    Build the ``hooks.json`` payload registering the policy hook.

    Registers one catch-all (no ``matcher``) command hook on
    ``PreToolUse`` (blocks before execution), ``PostToolUse`` (warns
    after), and ``UserPromptSubmit`` (blocks a user prompt before the
    model sees it — the request-phase gate for native sessions, since
    the server-level ``_evaluate_input_policy`` skips native message
    events). ``mcp__*`` tools are filtered out inside the hook itself,
    not by a matcher, so the relay path remains the single MCP
    enforcement point.

    :param bridge_dir: Native Codex bridge directory.
    :param python_executable: Python executable for the hook command.
    :param turn_routing: ``True`` when the runner advertised a ``route-turn``
        endpoint for this session, i.e. it launched with Smart Routing on.
        ``False`` leaves the first-message routing hook unregistered, so a
        session that will never route pays no per-prompt round trip.
    :returns: A ``hooks.json``-shaped dict.
    """
    hook: _JsonObject = {
        "type": "command",
        "command": _codex_policy_hook_command(bridge_dir, python_executable),
        "timeout": _POLICY_HOOK_TIMEOUT_SECONDS,
    }
    from omnigent.native.tool_observer_hook import hook_settings

    observer = hook_settings(bridge_dir, python_executable or sys.executable, _POLICY_HOOK_MODULE)
    observer["statusMessage"] = CODEX_TOOL_OBSERVER_STATUS_MESSAGE
    prompt_submit: list[_JsonObject] = [hook]
    if turn_routing:
        prompt_submit.append(_codex_route_turn_hook(bridge_dir, python_executable))
    return {
        "hooks": {
            "PreToolUse": [{"hooks": [hook]}],
            "PostToolUse": [{"hooks": [hook, observer]}],
            "UserPromptSubmit": [{"hooks": prompt_submit}],
        }
    }


def _codex_route_turn_hook(bridge_dir: Path, python_executable: str | None) -> _JsonObject:
    """
    Build the ``UserPromptSubmit`` entry for first-message model routing.

    A second command alongside the policy gate rather than a module of its
    own: codex trusts hooks by command, and the trust pass filters on
    :data:`_POLICY_HOOK_MODULE`, so keeping the subcommand there rides the
    existing handshake. It no-ops (exit 0, no output) unless the runner has
    advertised a ``route-turn`` endpoint and nothing has pinned the
    session's model yet; when it does route, it blocks the prompt and the
    runner replays it on the routed model. See
    :mod:`omnigent.runner.turn_routing`.

    :param bridge_dir: Native Codex bridge directory, holding both the
        endpoint advertisement and the marker file.
    :param python_executable: Python executable for the hook command.
    :returns: One ``hooks.json`` command-hook entry.
    """
    from omnigent.runner.turn_routing import HARNESS_HOOK_TIMEOUT_S

    return {
        "type": "command",
        "command": shlex.join(
            [
                python_executable or sys.executable,
                "-I",
                "-m",
                _POLICY_HOOK_MODULE,
                "route-turn",
                "--bridge-dir",
                str(bridge_dir),
                "--harness",
                "codex-native",
            ]
        ),
        "timeout": HARNESS_HOOK_TIMEOUT_S,
    }


def _write_codex_policy_hooks_file(
    codex_home: Path,
    bridge_dir: Path,
    python_executable: str | None,
    *,
    router_bridge_dir: Path | None = None,
    router_session_id: str | None = None,
    user_hooks_source: Path | None = None,
    turn_routing: bool = False,
) -> None:
    """
    Write ``hooks.json`` into the private CODEX_HOME (atomically).

    This file is the only ``hooks.json`` codex loads, so the policy hooks,
    the subagent-routing hooks and the user's own hooks all go through the
    shared :func:`write_codex_hooks_file` into one payload — written
    separately, whichever ran last would erase the other.

    :param codex_home: Private per-session ``CODEX_HOME`` directory.
    :param bridge_dir: Native Codex bridge directory for the hook command.
    :param python_executable: Python executable for the hook command.
    :param router_bridge_dir: Directory advertising the route-subagent
        endpoint. ``None`` leaves native subagent spawns unrouted.
    :param router_session_id: Session id baked into the routing hook
        commands.
    :param user_hooks_source: The user's real ``hooks.json`` to merge when
        the private home holds no symlink to it (the routing path unlinks
        it before this runs).
    :param turn_routing: ``True`` when the session launched with Smart Routing
        on, which registers the ``UserPromptSubmit`` first-message routing
        hook.
    :returns: None.
    """
    payloads: list[Mapping[str, object]] = [
        _codex_policy_hooks_settings(bridge_dir, python_executable, turn_routing=turn_routing)
    ]
    if router_bridge_dir is not None:
        payloads.append(
            codex_router_hooks_settings(
                router_bridge_dir,
                session_id=router_session_id,
                harness="codex-native",
                python_executable=python_executable,
            )
        )
    _ = write_codex_hooks_file(codex_home, payloads, user_hooks_source=user_hooks_source)


def _our_hooks_from_list(listed: _JsonObject, cwd: str, module: str | None) -> list[_JsonObject]:
    """
    Extract the hooks for *cwd*, optionally only those running *module*.

    Filtering by module keeps a trust step from ever touching hooks the
    user's own ``hooks.json`` contributed to the merged file. Pass
    ``module=None`` to return every hook for *cwd* (used by the
    runner-owned trust-all pass, which deliberately covers user hooks —
    see :func:`trust_all_codex_hooks`).

    :param listed: Parsed ``hooks/list`` response envelope, with
        ``result.data`` a list of ``{cwd, hooks: [...]}`` entries.
    :param cwd: The cwd whose hook set to read, e.g.
        ``"/home/user/repo"``.
    :param module: Hook-script module marker to filter on, e.g.
        ``"omnigent.harnesses.codex_native.hook"``; ``None`` returns all hooks.
    :returns: The matching hook metadata dicts (possibly empty), each
        with ``key``, ``currentHash``, ``trustStatus``.
    """
    result = _string_object_dict(listed.get("result"))
    if result is None:
        result = listed
    data = _object_list(result.get("data")) or []
    for raw_entry in data:
        entry = _string_object_dict(raw_entry)
        if entry is not None and entry.get("cwd") == cwd:
            hooks = _object_list(entry.get("hooks")) or []
            return [
                hook
                for raw_hook in hooks
                if (hook := _string_object_dict(raw_hook)) is not None
                and (module is None or module in str(hook.get("command", "")))
            ]
    return []


def _our_policy_hooks_from_list(listed: _JsonObject, cwd: str) -> list[_JsonObject]:
    """
    Extract *our* policy hooks for *cwd* from a ``hooks/list`` response.

    :param listed: Parsed ``hooks/list`` response envelope.
    :param cwd: The cwd whose hook set to read, e.g.
        ``"/home/user/repo"``.
    :returns: The matching Omnigent policy-hook metadata dicts.
    """
    return _our_hooks_from_list(listed, cwd, _POLICY_HOOK_MODULE)


def _hooks_list_diagnostics(listed: _JsonObject, cwd: str) -> str:
    """
    Summarize a ``hooks/list`` response for a discovery-failure error.

    Turns an opaque "hook not discovered" into a self-diagnosing message
    by reporting what codex actually returned. Distinguishes the common
    causes:

    - **zero entries / zero hooks** — codex loaded no hooks at all,
      typically because the per-session ``config.toml`` is invalid TOML
      and codex fell back to defaults;
    - **cwd mismatch** — entries came back but none for the queried
      *cwd*;
    - **module mismatch** — an entry matched but no hook command
      references :data:`_POLICY_HOOK_MODULE` (e.g. a stale / renamed
      module from an out-of-date install).

    :param listed: Parsed ``hooks/list`` response envelope.
    :param cwd: The cwd that was queried, e.g. ``"/home/user/repo"``.
    :returns: A one-line diagnostic, e.g.
        ``"hooks/list returned no hooks (codex loaded none — likely an "
        "invalid per-session config.toml)"``.
    """
    result = _string_object_dict(listed.get("result"))
    if result is None:
        result = listed
    data = _object_list(result.get("data")) or []
    entries = [entry for raw in data if (entry := _string_object_dict(raw)) is not None]
    if not entries or all(not (_object_list(entry.get("hooks")) or []) for entry in entries):
        return (
            "hooks/list returned no hooks (codex loaded none — likely an "
            "invalid per-session config.toml, so codex fell back to defaults)"
        )
    matched_cwd = any(e.get("cwd") == cwd for e in entries)
    parts: list[str] = []
    for entry in entries:
        hooks = _object_list(entry.get("hooks")) or []
        ours = sum(
            1
            for raw_hook in hooks
            if (hook := _string_object_dict(raw_hook)) is not None
            and _POLICY_HOOK_MODULE in str(hook.get("command", ""))
        )
        parts.append(f"cwd={entry.get('cwd')!r}: {len(hooks)} hook(s), {ours} ours")
    prefix = "" if matched_cwd else f"no entry matched queried cwd {cwd!r}; "
    return f"hooks/list returned [{prefix}{'; '.join(parts)}]"


def _untrusted_hook_detail(hooks: Sequence[_JsonObject]) -> str:
    """
    Render untrusted hook metadata for a trust-failure error.

    Surfaces codex's own per-hook ``trustStatus`` / ``statusMessage`` /
    ``isManaged`` (which the trust handshake otherwise discards) so the
    error explains *why* a hook could not be trusted — e.g. a managed
    requirement rejecting a user hook, or an old codex that omits
    ``trustStatus`` entirely.

    :param hooks: Untrusted Omnigent hook metadata dicts from
        ``hooks/list``.
    :returns: A semicolon-joined per-hook detail string.
    """
    return "; ".join(
        f"{h.get('key')!r} trustStatus={h.get('trustStatus')!r} "
        f"isManaged={h.get('isManaged')!r} statusMessage={h.get('statusMessage')!r}"
        for h in hooks
    )


async def _persist_hook_trust(request: CodexRequestFn, untrusted: Sequence[_JsonObject]) -> None:
    """
    Write ``hooks.state.<key>.trusted_hash`` for each untrusted hook.

    Persisted trust is the *only* mechanism that makes a hook run under
    ``codex app-server``: the ``--dangerously-bypass-hook-trust`` CLI flag
    is honored by the interactive/exec paths only, so app-server threads
    silently skip anything left ``untrusted``.

    :param request: Bound app-server JSON-RPC request coroutine, e.g.
        ``client.request``.
    :param untrusted: Hook metadata dicts from ``hooks/list`` carrying
        ``key`` and ``currentHash``.
    :returns: None.
    """
    trust_value = {
        str(h["key"]): {"trusted_hash": h["currentHash"]}
        for h in untrusted
        if h.get("key") and h.get("currentHash")
    }
    if not trust_value:
        return
    await request(
        "config/batchWrite",
        {
            "edits": [
                {
                    "keyPath": "hooks.state",
                    "mergeStrategy": "upsert",
                    "value": trust_value,
                }
            ],
            "reloadUserConfig": True,
        },
    )


async def inherit_codex_hook_approvals(
    request: CodexRequestFn, *, cwd: str, source_home: Path, private_home: Path
) -> None:
    """Inherit source-home approvals via Codex's RPC, never approve a new definition.

    Generated hooks precede user groups, so a key's group index can move.
    Match the appended source groups before translating indices; Codex's
    currentHash must still equal the user's persisted approval.
    """
    source_path = source_home / "hooks.json"
    private_path = private_home / "hooks.json"
    try:
        config = tomlkit.parse((source_home / "config.toml").read_text(encoding="utf-8"))
        state = config.get("hooks", {}).get("state", {})
        source = json.loads(source_path.read_text(encoding="utf-8"))["hooks"]
        private = json.loads(private_path.read_text(encoding="utf-8"))["hooks"]
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return
    if not all(isinstance(value, Mapping) for value in (state, source, private)):
        return
    listed = await request("hooks/list", {"cwds": [cwd]})
    inherited: dict[str, _JsonObject] = {}
    for hook in _our_hooks_from_list(listed, cwd, None):
        key = hook.get("key")
        event = hook.get("eventName")
        if (
            hook.get("sourcePath") != str(private_path)
            or not isinstance(key, str)
            or not isinstance(event, str)
        ):
            continue
        parts = key.rsplit(":", 3)
        if len(parts) != 4 or parts[0] != str(private_path):
            continue
        _, event_key, group_index, handler_index = parts
        if not group_index.isdecimal() or not handler_index.isdecimal():
            continue
        # RPC uses lower camel case; hooks.json uses upper camel case.
        event_name = event[:1].upper() + event[1:]
        source_groups = source.get(event_name)
        private_groups = private.get(event_name)
        if not isinstance(source_groups, list) or not isinstance(private_groups, list):
            continue
        offset = len(private_groups) - len(source_groups)
        index = int(group_index) - offset
        if (
            not source_groups
            or offset < 0
            or private_groups[offset:] != source_groups
            or not 0 <= index < len(source_groups)
        ):
            continue
        approval = state.get(f"{source_path}:{event_key}:{index}:{handler_index}")
        if not isinstance(approval, Mapping):
            continue
        current_hash = hook.get("currentHash")
        update: _JsonObject = {}
        if current_hash and approval.get("trusted_hash") == current_hash:
            if hook.get("trustStatus") not in _TRUSTED_HOOK_STATUSES:
                update["trusted_hash"] = current_hash
        # A disabled source hook must not become enabled under its new key.
        if approval.get("enabled") is False:
            update["enabled"] = False
        if update:
            inherited[key] = update
    if inherited:
        await request(
            "config/batchWrite",
            {
                "edits": [
                    {"keyPath": "hooks.state", "mergeStrategy": "upsert", "value": inherited}
                ],
                "reloadUserConfig": True,
            },
        )
        relisted = await request("hooks/list", {"cwds": [cwd]})
        observed = {str(h.get("key")): h for h in _our_hooks_from_list(relisted, cwd, None)}
        for key, update in inherited.items():
            hook = observed.get(key, {})
            if (
                "trusted_hash" in update and hook.get("trustStatus") not in _TRUSTED_HOOK_STATUSES
            ) or ("enabled" in update and hook.get("enabled") != update["enabled"]):
                _logger.warning("Codex inherited hook approval did not take effect: %s", key)


async def trust_codex_router_hooks(request: CodexRequestFn, *, cwd: str) -> list[str]:
    """
    Trust the generated subagent-routing hooks so codex runs them.

    Codex skips untrusted hooks without a word, which for the routing gate
    is a fail-open, and app-server threads honor persisted trust only (the
    ``--dangerously-bypass-hook-trust`` flag covers the interactive /
    ``exec`` paths, not this one), so the handshake is the only way in.

    The routing gate (``PreToolUse`` on the spawn tool) lives in the same
    generated ``hooks.json`` as the policy hook but under a different
    module, so the policy trust pass leaves it ``untrusted``. Same
    ``hooks/list`` → ``config/batchWrite`` flow, but best-effort: a
    routing-trust failure must not disable policy enforcement, so it is
    reported instead of raised.

    :param request: Bound app-server JSON-RPC request coroutine, e.g.
        ``client.request`` (or the SDK executor's ``_request``).
    :param cwd: The session cwd the hooks are scoped to, e.g.
        ``"/home/user/repo"``.
    :returns: Keys of routing hooks still untrusted afterwards; empty when
        every routing hook is trusted (or none are registered).
    """
    listed = await request("hooks/list", {"cwds": [cwd]})
    ours = _our_hooks_from_list(listed, cwd, _CODEX_ROUTER_HOOK_MODULE)
    if not ours:
        _logger.info(
            "codex subagent-routing hooks: none discovered for cwd %s (%s)",
            cwd,
            _hooks_list_diagnostics(listed, cwd),
        )
        return []
    untrusted = [h for h in ours if h.get("trustStatus") not in _TRUSTED_HOOK_STATUSES]
    if not untrusted:
        _logger.info(
            "codex subagent-routing hooks: all %d already trusted for cwd %s", len(ours), cwd
        )
        return []
    await _persist_hook_trust(request, untrusted)
    relisted = await request("hooks/list", {"cwds": [cwd]})
    still_untrusted = [
        h
        for h in _our_hooks_from_list(relisted, cwd, _CODEX_ROUTER_HOOK_MODULE)
        if h.get("trustStatus") not in _TRUSTED_HOOK_STATUSES
    ]
    if still_untrusted:
        _logger.warning(
            "codex subagent-routing hooks still untrusted after config/batchWrite; "
            "native subagent routing will NOT be enforced: %s",
            _untrusted_hook_detail(still_untrusted),
        )
        return [str(h.get("key")) for h in still_untrusted]
    _logger.info(
        "codex subagent-routing hooks trusted (%d of %d newly): %s",
        len(untrusted),
        len(ours),
        ", ".join(sorted(str(h.get("eventName")) for h in ours)),
    )
    return []


async def trust_all_codex_hooks(request: CodexRequestFn, *, cwd: str) -> list[str]:
    """
    Persist trust for every hook discovered for *cwd*, user hooks included.

    Runner-owned native sessions launch the TUI with
    ``--dangerously-bypass-hook-trust``, which already runs every enabled
    hook regardless of trust state. But codex only honors that flag for the
    interactive startup hook-review *screen* when the session is not a
    persistent resume: it computes ``bypass_hook_trust && !is_persistent_resume``,
    and an Omnigent ``resume <thread_id> --remote`` attach is a persistent
    resume. So a resumed web/headless session drops back to the interactive
    "Hooks need review" screen that nobody can answer, stranding the queued
    chat message. Persisting trust for the merged hooks (the same
    ``hooks/list`` -> ``config/batchWrite`` flow the TUI's own "Trust all"
    button uses) makes codex's startup review find nothing to review, so the
    screen never appears — on a fresh launch or a resume alike.

    This is not a new trust surface: these sessions already execute the very
    same hooks unconditionally via the bypass flag. It only makes the
    persisted trust state match that already-chosen behavior. Interactive
    ``omnigent codex`` sessions never call this — a human at the terminal
    reviews their own new or changed hooks.

    Best-effort: a trust failure here only means the review screen may still
    appear, so it returns the still-untrusted keys instead of raising.

    :param request: Bound app-server JSON-RPC request coroutine, e.g.
        ``client.request``.
    :param cwd: The session cwd the hooks are scoped to, e.g.
        ``"/home/user/repo"``.
    :returns: Keys of hooks still untrusted afterwards; empty when every
        discovered hook is trusted (or none are).
    """
    listed = await request("hooks/list", {"cwds": [cwd]})
    all_hooks = _our_hooks_from_list(listed, cwd, None)
    untrusted = [h for h in all_hooks if h.get("trustStatus") not in _TRUSTED_HOOK_STATUSES]
    if not untrusted:
        return []
    await _persist_hook_trust(request, untrusted)
    relisted = await request("hooks/list", {"cwds": [cwd]})
    still_untrusted = [
        h
        for h in _our_hooks_from_list(relisted, cwd, None)
        if h.get("trustStatus") not in _TRUSTED_HOOK_STATUSES
    ]
    if still_untrusted:
        return [str(h.get("key")) for h in still_untrusted]
    _logger.info("codex hook trust-all: trusted %d hook(s) for cwd %s", len(untrusted), cwd)
    return []


async def trust_native_policy_hooks(client: CodexAppServerClient, *, cwd: str) -> None:
    """
    Trust the Omnigent policy hook so codex actually runs it.

    Runs the same flow codex's TUI uses for hook trust: ``hooks/list``
    to read each hook's content hash, then ``config/batchWrite`` (with
    ``reloadUserConfig`` so loaded threads hot-reload) writing
    ``hooks.state.<key>.trusted_hash = currentHash``. Re-lists and
    verifies every Omnigent hook ended ``trusted``/``managed``.

    :param client: A connected Codex app-server client.
    :param cwd: The session cwd the hooks are scoped to, e.g.
        ``"/home/user/repo"``.
    :returns: None.
    :raises RuntimeError: If no Omnigent hook is discovered (it was
        not registered or not loaded) or if a hook remains untrusted
        after the trust write. Either is a silent fail-open for a policy
        gate, so it must fail loud.
    """
    listed = await client.request("hooks/list", {"cwds": [cwd]})
    ours = _our_policy_hooks_from_list(listed, cwd)
    if not ours:
        raise RuntimeError(
            f"Omnigent policy hook was not discovered for cwd {cwd!r}; "
            "tool-call policy enforcement would silently not run. "
            f"{_hooks_list_diagnostics(listed, cwd)}."
        )
    untrusted = [h for h in ours if h.get("trustStatus") not in _TRUSTED_HOOK_STATUSES]
    if not untrusted:
        return
    await _persist_hook_trust(client.request, untrusted)
    relisted = await client.request("hooks/list", {"cwds": [cwd]})
    still_untrusted = [
        h
        for h in _our_policy_hooks_from_list(relisted, cwd)
        if h.get("trustStatus") not in _TRUSTED_HOOK_STATUSES
    ]
    if still_untrusted:
        missing_protocol = any(
            h.get("currentHash") is None or h.get("trustStatus") is None for h in still_untrusted
        )
        minimum = _format_codex_version(_MIN_POLICY_HOOK_CODEX_VERSION)
        hint = (
            " The hooks/list metadata is missing currentHash/trustStatus, so the "
            f"codex CLI is older than {minimum} (upgrade codex)."
            if missing_protocol
            else ""
        )
        raise RuntimeError(
            "Omnigent policy hook still untrusted after config/batchWrite; "
            "tool-call policy enforcement would not run. Untrusted hooks: "
            f"{_untrusted_hook_detail(still_untrusted)}.{hint}"
        )


@config_writer("codex_home", home=True)
def _trust_codex_project(codex_home: Path, cwd: Path) -> None:
    """
    Trust a runner-selected workspace in the private Codex config.

    Codex 0.146 introduced a project-trust screen before the remote TUI
    creates its thread. Headless sessions cannot answer it, so startup waits
    until Omnigent reports a timeout. The config is already a private copy;
    this never modifies the user's shared ``~/.codex/config.toml``.

    :param codex_home: Private per-session ``CODEX_HOME`` directory.
    :param cwd: Workspace selected for this runner-owned session.
    :returns: None.
    """
    config_path = codex_home / "config.toml"
    existing = config_path.read_text(encoding="utf-8") if config_path.exists() else ""
    document = tomlkit.parse(existing) if existing else tomlkit.document()
    projects = document.get("projects")
    if projects is None:
        projects = tomlkit.table()
        document["projects"] = projects
    project_key = str(cwd.resolve())
    project = projects.get(project_key)
    if project is None:
        project = tomlkit.table()
        projects[project_key] = project
    project["trust_level"] = "trusted"
    write_config(config_path, tomlkit.dumps(document))


@config_writer("codex_home", home=True)
def _add_codex_writable_roots(codex_home: Path, roots: Sequence[str]) -> None:
    """
    Append ``--add-dir`` roots to the private config's workspace-write roots.

    Codex rejects ``--add-dir`` on a ``--remote`` TUI and asks for the roots on
    the server, so threads the TUI starts get them from this config instead.

    :param codex_home: Private per-session ``CODEX_HOME`` directory.
    :param roots: Absolute directories, e.g. ``("/home/me/shared",)``.
    :returns: None.
    """
    if not roots:
        return
    config_path = codex_home / "config.toml"
    _materialize_config_symlink(config_path)
    existing = config_path.read_text(encoding="utf-8") if config_path.exists() else ""
    document = tomlkit.parse(existing) if existing else tomlkit.document()
    sandbox = document.get("sandbox_workspace_write")
    if sandbox is None:
        sandbox = tomlkit.table()
        document["sandbox_workspace_write"] = sandbox
    if not isinstance(sandbox, dict):
        raise ValueError("sandbox_workspace_write must be a table")
    configured = sandbox.get("writable_roots", [])
    if not isinstance(configured, list):
        raise ValueError("sandbox_workspace_write.writable_roots must be an array of paths")
    sandbox["writable_roots"] = list(dict.fromkeys([*configured, *roots]))
    write_config(config_path, tomlkit.dumps(document))


@dataclass(frozen=True)
class _DatabricksLaunchMaterialization:
    """
    The Databricks-profile pieces of a Codex launch, shared by the real
    app-server build and the model-options probe so the two cannot drift.

    :param config_overrides: ``-c`` overrides routing Codex through the
        profile's Unity Gateway (provider block + auth command + model pin).
    :param model: The model the overrides pin, e.g. ``"databricks-gpt-5-4"``
        — the explicit *model* when given, else the catalog default.
    :param host: The profile's workspace origin for ``DATABRICKS_HOST``.
    """

    config_overrides: list[str]
    model: str
    host: str


class CodexDatabricksProfileMissingError(OmnigentError, OSError):
    """The provider config names a Databricks profile the runner cannot resolve.

    Coded ``HARNESS_NOT_CONFIGURED``: only the person can fix the profile, and
    the message says how, so a terminal start failure shows it verbatim.
    Subclasses :class:`OSError`, the documented error of this launch step.
    """

    def __init__(self, profile: str) -> None:
        """
        :param profile: ``~/.databrickscfg`` profile name, e.g. ``"oss"``.
        """
        super().__init__(
            f"Native Codex with Databricks profile {profile!r} (from your "
            "provider config) requires a matching ~/.databrickscfg section "
            "with a host visible to the runner process. Add it with "
            f"`databricks auth login --profile {profile}`, or point the provider "
            "at an existing profile.",
            code=ErrorCode.HARNESS_NOT_CONFIGURED,
        )


def _databricks_launch_materialization(
    *, model: str | None, profile: str
) -> _DatabricksLaunchMaterialization:
    """
    Resolve the Databricks-profile routing pieces of a Codex launch.

    Uses the profile's own host, so a ``DATABRICKS_HOST`` override in the
    runner env must not point the launch at another workspace. The gateway
    and auth come from ucode state for that host when present (see
    :func:`_databricks_codex_gateway`). Model discovery still uses the
    profile's credentials; ucode state is keyed by the same host, so both
    see that workspace's catalog.

    :param model: Optional explicit model pin; ``None`` resolves the
        catalog default.
    :param profile: ``~/.databrickscfg`` profile name, e.g. ``"oss"``.
    :returns: The materialized overrides, pinned model, and host.
    :raises CodexDatabricksProfileMissingError: When the profile resolves no
        workspace host.
    """
    host = _databricks_gateway_host(profile)
    if not host:
        raise CodexDatabricksProfileMissingError(profile)
    host = host.rstrip("/")
    resolved_model = _resolve_databricks_codex_model(host, profile, model)
    base_url, auth_command, auth_refresh_interval_ms, auth_config = _databricks_codex_gateway(
        host, profile
    )
    return _DatabricksLaunchMaterialization(
        config_overrides=_databricks_codex_config_overrides(
            model=resolved_model,
            base_url=base_url,
            auth_command=auth_command,
            auth_refresh_interval_ms=auth_refresh_interval_ms,
            auth_config=auth_config,
        ),
        model=resolved_model,
        host=host,
    )


def _databricks_codex_gateway(
    host: str, profile: str
) -> tuple[str, str, int | None, dict[str, object] | None]:
    """
    Return the Codex gateway URL, shell helper, cadence and structured auth for *host*.

    ucode state is the source of truth for the gateway and auth; the
    profile-derived gateway is the fallback.

    :param host: Databricks workspace host, e.g. ``"https://example.databricks.com"``.
    :param profile: ``~/.databrickscfg`` profile name, e.g. ``"oss"``.
    :returns: ucode's ``codex`` entry for *host* when it names both a base URL and
        an auth command, else the profile-derived gateway with default auth settings.
    """
    from omnigent.onboarding.ucode_state import read_ucode_state

    try:
        workspace_state = read_ucode_state(host)
    except (OSError, ValueError):  # unreadable ucode state keeps the profile path
        # Host logging mirrors WARNINGs to the terminal; frames are debug-only.
        _logger.warning(
            "native-codex: could not read ucode state for %r",
            host,
            exc_info=_logger.isEnabledFor(logging.DEBUG),
        )
        workspace_state = None
    agent = workspace_state.agent("codex") if workspace_state is not None else None
    if agent is not None and agent.base_url and agent.auth_command:
        return agent.base_url, agent.auth_command, agent.auth_refresh_interval_ms, agent.auth
    return (
        _databricks_codex_base_url(host),
        _databricks_codex_auth_command(host, profile),
        None,
        None,
    )


# DATABRICKS-PATCH(codex-live-model-discovery)
def _resolve_databricks_codex_model(host: str, profile: str, requested: str | None) -> str:
    """Resolve the codex launch model against what the workspace serves.

    Codex used to take its model from the bundled MLflow catalog — a
    third-party listing whose Databricks ids carry the legacy
    ``databricks-`` spelling the gateway now answers with ``501
    NOT_IMPLEMENTED ... Use Unity Catalog model services (v3)`` — so a launch
    could pin a model the workspace will not serve. Resolve from the workspace
    instead, as claude-native already does: the live Unity Catalog listing,
    then ucode's cached copy of it, then the bundled catalog as the documented
    last resort.

    The explicit model is matched against the servable ids, so a legacy
    ``model_override`` persisted before this change still launches; one the
    workspace does not serve passes through untouched, because the gateway's
    error beats a silent substitution.

    :param host: Workspace origin, e.g. ``"https://example.com"``.
    :param profile: Databricks CLI profile backing the launch.
    :param requested: Explicit model id, or ``None`` to take the newest
        servable one.
    :returns: The model id to pin on the codex launch.
    """
    from omnigent.models.databricks_model_discovery import select_servable_model

    servable = _databricks_servable_codex_models(host, profile).ids
    if requested:
        return select_servable_model(requested, servable) or requested
    if servable:
        return servable[0]
    return model_catalog.resolve_catalog_model("databricks", family="openai").model_id


@dataclass(frozen=True)
class DatabricksCodexModelListing:
    """
    The codex-servable ids a Databricks workspace lists, and where they came from.

    :param ids: Servable ids, launch default first, e.g. ``("system.ai.gpt-5-6-sol",)``;
        empty when no listing could be read.
    :param cached: Whether *ids* are ucode's cached copy, read because live
        discovery failed.
    """

    ids: tuple[str, ...] = ()
    cached: bool = False


def databricks_profile_codex_models(profile: str) -> DatabricksCodexModelListing:
    """
    List the codex-servable ids a Databricks profile's workspace serves.

    Reads the same listing a profile launch resolves its model from.

    :param profile: ``~/.databrickscfg`` profile name, e.g. ``"oss"``.
    :returns: The workspace's listing; its ids are empty when the profile
        resolves no host or no listing could be read.
    """
    try:
        host = _databricks_gateway_host(profile)
    except Exception as exc:
        _logger.warning(
            "native-codex: could not resolve the workspace host for profile %r (%s)",
            profile,
            exc,
            exc_info=_logger.isEnabledFor(logging.DEBUG),
        )
        return DatabricksCodexModelListing()
    if not host:
        return DatabricksCodexModelListing()
    return _databricks_servable_codex_models(host.rstrip("/"), profile)


def _databricks_servable_codex_models(host: str, profile: str) -> DatabricksCodexModelListing:
    """List codex-servable ids in Codex's preference order; empty when no listing reads."""
    from omnigent.models.databricks_model_discovery import order_by_codex_catalog

    listing = _databricks_listed_codex_models(host, profile)
    if not listing.ids:
        return listing
    return DatabricksCodexModelListing(
        order_by_codex_catalog(listing.ids, _codex_catalog_models()), cached=listing.cached
    )


def _codex_catalog_models() -> list[object]:
    """Return the installed Codex's catalog rows, or ``[]`` when they cannot be read."""
    codex_path = _find_codex_cli()
    if codex_path is None:
        return []
    catalog = read_codex_model_catalog(
        codex_path, _codex_home_config_source_from_env(), timeout=5.0
    )
    models = catalog.get("models") if catalog else None
    return models if isinstance(models, list) else []


def _databricks_listed_codex_models(host: str, profile: str) -> DatabricksCodexModelListing:
    """List codex-servable ids live, then from ucode's cached copy; empty when neither reads."""
    from omnigent.models.databricks_model_discovery import discover_databricks_codex_models

    try:
        from omnigent.runtime.credentials.databricks import resolve_databricks_workspace

        creds = resolve_databricks_workspace(profile)
        # Discover against the host the launch actually posts to. This resolver
        # honors ``DATABRICKS_HOST`` while the launch host comes from the
        # profile section alone (``_databricks_gateway_host``), so using
        # ``creds.host`` here can pin a model discovered on workspace A onto a
        # launch targeting workspace B. A token that does not match ``host``
        # simply fails the listing and drops to the ucode-state fallback below,
        # which is already keyed by ``host``.
        return DatabricksCodexModelListing(discover_databricks_codex_models(host, creds.token))
    except Exception as exc:
        # Recoverable fallback; frames are debug-only so a TTY-mirrored
        # host console stays concise.
        _logger.warning(
            "native-codex: live Databricks model discovery failed for profile %r; "
            "falling back to ucode state (%s)",
            profile,
            exc,
            exc_info=_logger.isEnabledFor(logging.DEBUG),
        )
        try:
            from omnigent.onboarding.ucode_state import read_ucode_state

            workspace_state = read_ucode_state(host)
            if workspace_state is not None:
                return DatabricksCodexModelListing(
                    tuple(workspace_state.codex_models), cached=True
                )
        except Exception:
            _logger.warning(
                "native-codex: could not read ucode state for %r", profile, exc_info=True
            )
    return DatabricksCodexModelListing()


def _write_context_catalog_if_unprotected(
    bridge_dir: Path,
    catalog: dict[str, object],
    *,
    kit_mode: bool,
) -> None:
    if not kit_mode:
        write_codex_context_catalog(bridge_dir, catalog)
        return
    from omnigent.harnesses.codex_native.bridge import _bridge_state_lock
    from omnigent.harnesses.codex_native.kit_session_home import read_kit_session_binding

    with _bridge_state_lock(bridge_dir):
        binding = read_kit_session_binding(bridge_dir)
        if binding is not None and binding.effective_compaction is not None:
            if binding.compaction_models:
                write_codex_context_catalog(
                    bridge_dir, {"models": [dict(entry) for entry in binding.compaction_models]}
                )
            return
        if (bridge_dir / "context_catalog.json").exists():
            return
        write_codex_context_catalog(bridge_dir, catalog)


def build_codex_native_server(
    *,
    socket_path: Path,
    codex_home: Path,
    cwd: Path,
    model: str | None,
    profile: str | None,
    bridge_dir: Path,
    session_id: str | None = None,
    ap_server_url: str | None = None,
    ap_auth_headers: dict[str, str] | None = None,
    python_executable: str | None = None,
    codex_path: str | None = None,
    extra_config_overrides: list[str] | None = None,
    developer_instructions: str | None = None,
    bypass_sandbox: bool = False,
    trust_project: bool = False,
    trust_all_hooks: bool = False,
    reasoning_effort: str | None = None,
    service_tier: str | None = None,
    model_catalog_rows: list[_JsonObject] | None = None,
    reconcile_process_registry: bool = True,
    terminal_launch_args: Sequence[str] = (),
    permission_launch_args: Sequence[str] = (),
    active_harnesses: Collection[str] | None = None,
    kit_session_home: KitSessionHomeConfig | None = None,
    resume_thread_id: str | None = None,
) -> CodexNativeAppServer:
    """
    Build a configured native Codex app-server process wrapper.

    :param socket_path: Unix socket path for the app-server.
    :param codex_home: Private per-session ``CODEX_HOME`` path.
    :param cwd: Working directory for Codex, e.g. the user's repo.
    :param model: Optional Codex model id, e.g. ``"gpt-5.4-mini"``.
    :param profile: Optional Databricks CLI profile, e.g.
        ``"<your-profile>"``.
    :param bridge_dir: Native Codex bridge directory; the policy hook is
        pointed at it and reads the session id + Omnigent coordinates from it.
    :param session_id: Owning session for diagnostics before bridge state exists.
    :param ap_server_url: Omnigent server base URL the policy hook POSTs tool
        calls to, e.g. ``"http://127.0.0.1:8787"``. ``None`` registers
        the hook but writes no Omnigent coordinates (hook no-ops).
    :param ap_auth_headers: Outbound auth headers for the policy hook's
        Omnigent requests, e.g. ``{"Authorization": "Bearer <token>"}``.
    :param python_executable: Python executable the policy hook command
        runs. ``None`` uses :data:`sys.executable`.
    :param codex_path: Optional executable override. ``None`` searches
        ``PATH``.
    :param extra_config_overrides: Additional ``-c`` config overrides
        appended after Databricks routing overrides, e.g. MCP server
        registration for the Omnigent tool relay.
    :param developer_instructions: Optional raw ``AgentSpec.instructions``
        (author-supplied, not framework-composed) appended to Codex's
        private per-session config.
    :param bypass_sandbox: When ``True``, append config overrides that put
        the app-server's threads into the full-bypass stance
        (``approval_policy="never"`` + ``sandbox_mode="danger-full-access"``)
        so the chat/forwarder seam matches the ``--remote`` TUI launched
        with ``--dangerously-bypass-approvals-and-sandbox``. DANGEROUS:
        disables both approval prompts and the command sandbox; gated
        behind an explicit, typed-confirmation opt-in in the web UI.
        Default ``False``. See issue #657.
    :param trust_project: Whether to trust ``cwd`` in the private session
        config before app-server startup. Intended for runner-owned headless
        sessions whose hidden TUI cannot answer Codex's project-trust prompt.
    :param trust_all_hooks: Whether to persist trust for every merged hook
        during startup. Intended for runner-owned headless sessions whose
        ``--dangerously-bypass-hook-trust`` flag codex ignores for the
        startup hook-review screen on a persistent ``resume`` attach (see
        :func:`trust_all_codex_hooks`). Interactive CLI sessions leave it
        disabled so a human reviews their own new or changed hooks.
    :param reasoning_effort: Session-persisted reasoning effort to pin into
        the private ``config.toml`` at start (see
        :func:`_pin_codex_config_effort`), e.g. ``"ultra"``. ``None`` keeps
        the copied config's value.
    :param service_tier: Session speed alias or advertised Codex tier id to pin in
        the private config; ``None`` keeps the host default.
    :param model_catalog_rows: Fresh rows from the shared launch-shaped
        ``model/list`` catalog, used to avoid a redundant migration probe.
    :param reconcile_process_registry: Whether startup performs the global
        crash registry sweep. Runner-owned launches disable this because the
        host janitor owns it; standalone callers keep the
        synchronous safety default.
    :param permission_launch_args: Persisted permission options used to gate the workspace profile.
    :param terminal_launch_args: Original CLI options used to select the Codex
        config-file profile (distinct from the Databricks routing profile)
        and the ``--add-dir`` roots the app-server owns.
    :returns: Configured app-server process wrapper.
    :raises ImportError: If no Codex CLI is available.
    :raises OSError: If Databricks routing was requested but no
        credentials can be resolved.
    :raises ValueError: If launch arguments select the runner-owned transport.
    """
    reject_reserved_codex_transport_args(terminal_launch_args)
    resolved_codex = codex_path or _find_codex_cli()
    if not resolved_codex:
        raise ImportError(
            "Native Codex requires the 'codex' CLI on PATH. If codex is "
            "installed on a PATH the host daemon didn't inherit (e.g. an "
            "nvm-managed bin dir), set OMNIGENT_CODEX_PATH=/path/to/codex."
        )
    env = _clean_codex_env()
    config_overrides: list[str] = []
    pinned_model = model
    if profile is not None:
        databricks = _databricks_launch_materialization(model=model, profile=profile)
        config_overrides.extend(databricks.config_overrides)
        env["DATABRICKS_HOST"] = databricks.host
        # A launch that names no model still routes through the profile's
        # resolved model via ``-c model=``, which outranks the config.toml
        # copied from the user's shared home. Pin that model in codex's own
        # spelling — the vocabulary config.toml and its readers use — so the
        # forwarder mirror and cost gate report the model this session runs
        # instead of whatever the shared file was last left on.
        pinned_model = codex_spawn_model(databricks.model) or databricks.model
    if extra_config_overrides:
        config_overrides.extend(extra_config_overrides)
    # The --remote TUI's launch args do not configure this app-server's MCP tools
    # or context window, which govern the turns it runs.
    config_overrides.extend(codex_mcp_tool_approval_overrides(terminal_launch_args))
    config_overrides.extend(codex_model_window_overrides(terminal_launch_args))
    config_overrides.extend(codex_auto_review_overrides(terminal_launch_args))
    if bypass_sandbox:
        # Mirror the --remote TUI's --dangerously-bypass-approvals-and-sandbox
        # on the app-server threads: never prompt for approval, and run
        # commands with no command sandbox. Emitted last so it wins over any
        # earlier approval/sandbox override.
        config_overrides.extend(
            [
                'approval_policy="never"',
                'sandbox_mode="danger-full-access"',
            ]
        )
    # Every launch is explicit: the resolved model rides argv (``-c model=``)
    # AND the private config copy's ``model =`` line (pinned in ``start``),
    # both written from this one value — so a stale line copied from the
    # user's shared config can never govern a session, and the two artifacts
    # cannot drift.
    if pinned_model and not any(
        override.split("=", 1)[0] == "model" for override in config_overrides
    ):
        config_overrides.append(f"model={json.dumps(pinned_model)}")
    if kit_session_home is None:
        forward_host_provider_env_key(
            env,
            config_overrides,
            _bridged_codex_config(codex_config_profile(terminal_launch_args)),
        )
    return CodexNativeAppServer(
        active_harnesses=active_harnesses,
        codex_path=resolved_codex,
        socket_path=socket_path,
        codex_home=codex_home,
        env=env,
        config_overrides=config_overrides,
        config_profile=codex_config_profile(terminal_launch_args),
        permission_launch_args=tuple(
            normalize_codex_permission_launch_args(permission_launch_args)
        ),
        bypass_sandbox=bypass_sandbox,
        cwd=cwd,
        bridge_dir=bridge_dir,
        session_id=session_id,
        developer_instructions=developer_instructions,
        ap_server_url=ap_server_url,
        ap_auth_headers=ap_auth_headers,
        python_executable=python_executable,
        pinned_model=pinned_model,
        pinned_effort=reasoning_effort,
        service_tier=service_tier,
        model_catalog_rows=model_catalog_rows,
        trust_project=trust_project,
        trust_all_hooks=trust_all_hooks,
        reconcile_process_registry=reconcile_process_registry,
        writable_roots=tuple(codex_workspace_roots(terminal_launch_args, cwd)[1]),
        app_server_command=_configured_app_server_command(),
        kit_session_home=kit_session_home,
        resume_thread_id=resume_thread_id,
    )


@dataclass(frozen=True)
class NativeCodexLaunch:
    """How a native Codex terminal should be launched, across all offerings.

    Resolved by :func:`resolve_native_codex_launch` so a native Codex
    session honors ``configure harnesses`` like the in-process codex harness.

    :param config_overrides: Codex ``-c`` overrides that route through a
        generic provider (``model_provider`` + base_url + auth + wire);
        empty for the Databricks-profile and CLI-login paths.
    :param model: Model id to pin, or ``None`` to keep Codex's default.
    :param profile: Databricks profile for the ucode path, or ``None`` (a
        generic provider routes via *config_overrides*; CLI login uses
        neither).
    :param summary: Human-readable one-line description of the routing
        outcome (provider / profile / model, or the login-fallback state),
        set at resolution time and surfaced in the startup-timeout error so
        hosted users can diagnose without runner-log access (see #2745).
    :param login_required: ``True`` when the launch defers to Codex's own
        login while no usable stored credential exists — the TUI will park
        on the sign-in screen and never start a thread on its own. Lets a
        headless caller fail the turn fast with an actionable error instead
        of burning the thread-start timeout.
    """

    config_overrides: list[str]
    model: str | None
    profile: str | None
    summary: str = ""
    login_required: bool = False


_MODEL_PROVIDER_OVERRIDE_PREFIX = "model_provider="


def native_codex_launch_pins_model_provider(launch: NativeCodexLaunch) -> bool:
    """Whether a launch overrides Codex's config-file provider choice.

    Profiles route through generated provider config. Explicit
    ``model_provider=`` overrides cover CLI-config, configured-provider, and
    literal built-in OpenAI paths. An empty-override, profile-free launch alone
    defers to the user's top-level ``config.toml`` provider.
    """
    return launch.profile is not None or any(
        override.startswith(_MODEL_PROVIDER_OVERRIDE_PREFIX)
        for override in launch.config_overrides
    )


def _codex_session_meta_pinned_provider(
    launch: NativeCodexLaunch, *, ignore_invalid_override: bool = False
) -> str | None:
    for override in launch.config_overrides:
        if override.startswith(_MODEL_PROVIDER_OVERRIDE_PREFIX):
            try:
                decoded: object = json.loads(
                    override.removeprefix(_MODEL_PROVIDER_OVERRIDE_PREFIX)
                )
                if not isinstance(decoded, str):
                    raise ValueError("model_provider override must decode to a string")
            except ValueError:
                if not ignore_invalid_override:
                    raise
            else:
                return decoded
    return "omnigent_databricks" if launch.profile is not None else None


def codex_session_meta_model_provider(
    launch: NativeCodexLaunch,
    *,
    codex_home: Path | None = None,
    terminal_launch_args: Sequence[str] = (),
    codex_version: tuple[int, int, int] | None = None,
) -> str:
    """Return the provider id a launch routes through, for rollout synthesis.

    Synthesized rollouts (fork carry-history, cross-machine cold resume) must
    name the model provider in ``session_meta``: codex >= 0.133 backfills
    rollouts written before app-server start into its thread-store sqlite,
    and ``thread/resume`` of a backfilled row whose provider is empty or
    unresolvable fails config load (``Model provider `` not found``),
    silently dropping the carried history. The correct value is whatever
    provider the launch itself routes through:

    - a ``model_provider`` ``-c`` override (cli-config / key / gateway /
      local providers) pins it explicitly — the override value is a TOML
      basic string, which is also valid JSON;
    - a Databricks profile launch carries no override here; the provider
      table is generated at app-server start under the fixed
      ``omnigent_databricks`` id (see ``_databricks_codex_config_overrides``);
    - otherwise the launch defers to Codex's own login, the built-in
      ``openai`` provider.

    :param launch: Resolved native-Codex launch, e.g. one returned by
        :func:`resolve_native_codex_launch`.
    :returns: Provider id for ``session_meta.model_provider``, e.g.
        ``"omnigent_databricks"``.
    """
    pinned = _codex_session_meta_pinned_provider(launch)
    if pinned is not None:
        return pinned
    from omnigent.onboarding.codex_auth_readiness import (
        effective_codex_model_provider,
        load_codex_config,
    )

    source_home = _codex_home_config_source_from_env()
    private_config_path = (source_home if codex_home is None else codex_home) / "config.toml"
    config_path = private_config_path
    state_path = codex_home / ".omnigent-config-profile.toml" if codex_home is not None else None
    if not config_path.exists():
        # App-server start seeds an absent private config from the source after synthesis.
        config_path = source_home / "config.toml"

    try:
        config_profile = codex_config_profile(terminal_launch_args)
    except ValueError:
        # Launch validation reports malformed selectors before Codex starts.
        config_profile = None
    if config_profile is not None or (state_path is not None and state_path.exists()):
        config = compute_codex_profile_config(
            config_path, state_path, source_home, config_profile, codex_version=codex_version
        ).rendered
    else:
        config = load_codex_config(config_path)
        if config is None and config_path.exists():
            _logger.warning(
                "Could not read Codex config for rollout provider; using the launch default"
            )
    if config is not None:
        provider = effective_codex_model_provider(config)
        if provider is not None:
            return provider
    return "openai"


async def _native_codex_cli_version(
    codex_path: str, env: dict[str, str]
) -> tuple[int, int, int] | None:
    if CODEX_RUNTIME_BIN_ENV in env:
        return await _codex_cli_version(codex_path, env=env)
    return await _codex_cli_version(codex_path)


async def codex_rollout_model_provider(
    launch: NativeCodexLaunch,
    *,
    codex_home: Path,
    terminal_launch_args: Sequence[str],
    codex_path: str | None,
) -> str:
    """Best-effort provider stamp for a rollout without a usable local provider."""
    step = "reading launch options"
    try:
        codex_version = None
        if not native_codex_launch_pins_model_provider(launch) and codex_config_profile(
            terminal_launch_args
        ):
            step = "probing the CLI version"
            executable = codex_path or _find_codex_cli()
            if executable:
                env = _clean_codex_env()
                executable = await asyncio.to_thread(snapshot_codex_binary, executable, env=env)
                codex_version = await _native_codex_cli_version(executable, env)
        step = "reading effective configuration"
        return codex_session_meta_model_provider(
            launch,
            codex_home=codex_home,
            terminal_launch_args=terminal_launch_args,
            codex_version=codex_version,
        )
    except Exception as exc:  # noqa: BLE001
        # Advisory synthesis must never block resume; launch validation stays strict.
        # A resume mismatch can be retried with Codex's effective provider after startup.
        _logger.warning(
            "Could not resolve Codex rollout provider (%s while %s); using the launch default",
            type(exc).__name__,
            step,
        )
        pinned = _codex_session_meta_pinned_provider(launch, ignore_invalid_override=True)
        return pinned if pinned is not None else "openai"


def native_codex_launch_base_url(
    launch: NativeCodexLaunch, *, resolve_shared_config: bool = True
) -> str | None:
    """Inference base URL a resolved launch pins, or None when it defers to Codex's own login.

    Mirrors how the launch is actually applied: the Databricks-profile branch of
    :func:`build_native_codex_app` takes the base URL from ucode state for the
    profile host, else derives it from that host (:func:`_databricks_codex_gateway`),
    while a generic provider carries it inside the generated
    ``model_providers.…`` config override.

    :param launch: Resolved native-Codex launch, e.g. one returned by
        :func:`resolve_native_codex_launch`.
    :param resolve_shared_config: Fall back to the user's source configuration when
        the launch only pins a provider name. Disable after materializing a profile.
    :returns: The base URL the launch routes through, or ``None`` when the
        launch pins none.
    """
    # Profiles are pins too, but must resolve through their Databricks host
    # before the generic provider-name path below.
    if launch.profile is not None:
        host = _databricks_gateway_host(launch.profile)
        if not host:
            return None
        return _databricks_codex_gateway(host.rstrip("/"), launch.profile)[0]
    for override in launch.config_overrides:
        _, sep, table = override.partition("=")
        if not sep or not override.startswith("model_providers."):
            continue
        marker = "base_url="
        index = table.find(marker)
        if index < 0:
            continue
        decoder = json.JSONDecoder()
        try:
            base_url, _ = decoder.raw_decode(table[index + len(marker) :])
        except ValueError:
            continue
        if isinstance(base_url, str):
            return base_url
    if not resolve_shared_config:
        return None
    # A cli-config entry pins only a provider *name*; its table (with the
    # base_url) lives in the user's shared ~/.codex/config.toml. Read that
    # file to resolve the base URL a cli-config launch actually routes through.
    if native_codex_launch_pins_model_provider(launch):
        return _cli_config_provider_base_url(codex_session_meta_model_provider(launch))
    # No provider pinned at all: the deliberate config-default path leaves
    # overrides empty so Codex uses its own config.toml top-level
    # ``model_provider`` default (a Databricks-wide setup). Resolve that.
    return _config_default_provider_base_url()


def native_codex_launched_endpoint(
    launch: NativeCodexLaunch,
    codex_home: Path,
    *,
    terminal_launch_args: Sequence[str] = (),
    codex_version: tuple[int, int, int] | None = None,
) -> str | None:
    """Identify the endpoint from the effective materialized launch configuration."""
    from omnigent.usage.routes import codex_routes_from_config, endpoint_id, read_harness_routes

    private_config = codex_home / "config.toml"
    source_home = _codex_home_config_source_from_env()
    state_path = codex_home / ".omnigent-config-profile.toml"
    try:
        config_profile = codex_config_profile(terminal_launch_args)
    except ValueError:
        config_profile = None
    if private_config.exists():
        routes = read_harness_routes("codex", codex_home)
    elif config_profile is not None or state_path.exists():
        config_path = source_home / "config.toml"
        rendered = compute_codex_profile_config(
            config_path, state_path, source_home, config_profile, codex_version=codex_version
        ).rendered
        routes = codex_routes_from_config(rendered)
    else:
        routes = read_harness_routes("codex", source_home)

    pinned = native_codex_launch_pins_model_provider(launch)
    provider = _codex_session_meta_pinned_provider(launch) if pinned else routes.default_provider
    if provider is not None and (endpoint := routes.providers.get(provider)):
        return endpoint
    if pinned and (url := native_codex_launch_base_url(launch, resolve_shared_config=False)):
        return endpoint_id(url)
    return "default" if provider == "openai" and (pinned or routes.official) else None


def _config_default_provider_base_url() -> str | None:
    """Base URL Codex's config.toml top-level ``model_provider`` default routes to.

    When omnigent pins no provider, Codex falls back to the top-level
    ``model_provider`` in the user's shared ``config.toml`` — unless the user
    dismissed that default, which pins Codex's built-in ``openai`` instead.

    :returns: The default provider table's ``base_url``, or ``None`` when the
        default is dismissed, absent, or unreadable.
    """
    import tomllib

    from omnigent.inner.codex_executor import _codex_home_config_source_from_env
    from omnigent.onboarding.detected import codex_config_provider_dismissed
    from omnigent.onboarding.provider_config import load_config

    if codex_config_provider_dismissed(load_config()):
        return None
    config_path = _codex_home_config_source_from_env() / "config.toml"
    try:
        data = tomllib.loads(config_path.read_text(encoding="utf-8"))
        provider_name = data["model_provider"]
    except (OSError, tomllib.TOMLDecodeError, KeyError, TypeError):
        return None
    if not isinstance(provider_name, str):
        return None
    return _config_toml_provider_base_url(provider_name)


def _cli_config_provider_base_url(provider_name: str) -> str | None:
    """Base URL a cli-config provider name resolves to in the user's codex config.

    A ``cli-config`` launch pins only a ``model_provider`` name; the provider
    table lives in the user's shared ``config.toml``, which the launch never
    inlines. Read it here so the gateway-inference probe can see the URL.

    Only genuine cli-config provider names are looked up: ``"openai"`` is
    Codex's own login (no pinned AIGW) and ``"omnigent_databricks"`` is the
    profile branch's generated id, so both return ``None``.

    :param provider_name: Provider id from
        :func:`codex_session_meta_model_provider`.
    :returns: The provider table's ``base_url``, or ``None`` when it cannot be
        read.
    """
    if provider_name in ("openai", "omnigent_databricks"):
        return None
    return _config_toml_provider_base_url(provider_name)


def _config_toml_provider_base_url(provider_name: str) -> str | None:
    """Read ``[model_providers.<provider_name>].base_url`` from the shared config.toml.

    :param provider_name: A provider table key in the user's ``config.toml``.
    :returns: That table's ``base_url``, or ``None`` when it cannot be read.
    """
    import tomllib

    from omnigent.inner.codex_executor import _codex_home_config_source_from_env

    config_path = _codex_home_config_source_from_env() / "config.toml"
    try:
        data = tomllib.loads(config_path.read_text(encoding="utf-8"))
        base_url = data["model_providers"][provider_name]["base_url"]
    except (OSError, tomllib.TOMLDecodeError, KeyError, TypeError):
        return None
    return base_url if isinstance(base_url, str) else None


def _codex_provider_launch(entry: ProviderEntry, model: str | None) -> NativeCodexLaunch | None:
    """Build a native-Codex launch that routes through a single provider entry.

    Mirrors the in-process codex harness routing for the ``openai`` surface:

    - a ``databricks`` entry routes via its ucode profile (the Databricks
      branch of :func:`build_native_codex_app` turns the profile into config
      overrides), so the launch carries ``profile`` and empty overrides;
    - a ``cli-config`` entry routes via a single ``model_provider`` ``-c``
      override pinning the custom provider its ``~/.codex/config.toml``
      defines (the provider table + credential live in that file, which the
      native server bridges into the session ``CODEX_HOME``);
    - a ``key`` / ``gateway`` / ``local`` entry routes via a generated
      ``model_provider`` ``-c`` override (base_url + bearer-token auth command
      + wire protocol).

    Returns ``None`` when *entry* cannot route Codex on its own — a
    ``subscription`` entry (which defers to Codex's own stored login), a
    provider that does not serve the ``openai`` surface, or a key/gateway/local
    entry with no credential or whose secret reference does not resolve in this
    process. A ``None`` lets the caller fall through to another provider rather
    than crash at terminal launch or strand the user at Codex's login screen.

    :param entry: The provider entry to route through, e.g. a ``key`` entry for
        ``openai`` or a ``databricks`` entry.
    :param model: An explicit/session model override that wins over the
        provider's default model, e.g. ``"gpt-5.5"``; ``None`` keeps the
        provider's default.
    :returns: A routable :class:`NativeCodexLaunch`, or ``None`` when *entry*
        cannot route without Codex's own login.
    """
    from omnigent.errors import OmnigentError
    from omnigent.onboarding.provider_config import (
        CLI_CONFIG_KIND,
        DATABRICKS_KIND,
        GATEWAY_KIND,
        KEY_KIND,
        LOCAL_KIND,
        OPENAI_FAMILY,
    )

    if entry.kind == DATABRICKS_KIND:
        return NativeCodexLaunch(
            config_overrides=[],
            model=model,
            profile=entry.profile,
            summary=f"Databricks ucode profile {entry.profile!r}",
        )
    if entry.kind == CLI_CONFIG_KIND:
        # Pin the config.toml-defined provider by name; its table (and
        # credential) ride along via the bridged config.toml. json.dumps
        # yields a valid TOML basic string for the -c override value.
        return NativeCodexLaunch(
            config_overrides=[f"model_provider={json.dumps(entry.model_provider)}"],
            model=model,
            profile=None,
            summary=(
                f"provider {entry.name!r} via cli-config (model_provider={entry.model_provider!r})"
            ),
        )
    if entry.kind not in (KEY_KIND, GATEWAY_KIND, LOCAL_KIND):
        return None
    try:
        family = entry.family(OPENAI_FAMILY)
    except OmnigentError:
        # The credential reference (``env:...`` / ``keychain:...``) does not
        # resolve in this process — treat the provider as unroutable so the
        # caller can try another instead of crashing at terminal launch.
        return None
    if family is None:
        return None
    if family.auth_command:
        auth_command = family.auth_command
    elif family.api_key:
        auth_command = f"printf %s {shlex.quote(family.api_key)}"
    else:
        # Serves openai but carries no usable credential.
        return None
    pinned = model or family.default_model
    overrides = _provider_codex_config_overrides(
        model=pinned,
        base_url=family.base_url,
        auth_command=auth_command,
        wire_api=family.wire_api or "responses",
    )
    return NativeCodexLaunch(
        config_overrides=overrides,
        model=pinned,
        profile=None,
        summary=f"provider {entry.name!r} (model={pinned})",
    )


def _first_routable_codex_provider(
    config: dict[str, object], *, exclude: str, model: str | None
) -> NativeCodexLaunch | None:
    """Find a provider other than *exclude* that can route a native Codex launch.

    Used when the resolved default is a ``subscription`` entry but Codex has no
    usable stored login: rather than strand the user at Codex's login screen,
    route through the first *other* provider serving the ``openai`` surface that
    can produce a launch (a real key/gateway/local credential or a Databricks
    profile). Explicit providers are tried before ambient detections — the
    user's config is authoritative — and ambient detections (e.g. a real
    ``OPENAI_API_KEY`` in the environment) are honored only as a fallback.

    This does **not** mutate the persisted default: the dead subscription
    remains the configured default, so if the user re-logs into Codex it
    resumes being used. This is a runtime safety net, not a default change.

    :param config: The explicit parsed config mapping (``providers:`` block);
        ambient detections are merged in read-only.
    :param exclude: The provider name to skip — the dead subscription default,
        e.g. ``"codex"``.
    :param model: An explicit/session model override, or ``None``.
    :returns: The first routable :class:`NativeCodexLaunch`, or ``None`` when no
        other provider can route Codex.
    """
    from omnigent.onboarding.detected import effective_config_with_detected
    from omnigent.onboarding.provider_config import (
        OPENAI_FAMILY,
        load_providers,
        provider_families,
    )

    explicit_providers = load_providers(config)
    merged_providers = load_providers(effective_config_with_detected(config))
    # Explicit first (authoritative), then ambient-only detections.
    ordered = list(explicit_providers.items()) + [
        (name, entry) for name, entry in merged_providers.items() if name not in explicit_providers
    ]
    for name, candidate in ordered:
        if name == exclude:
            continue
        if OPENAI_FAMILY not in provider_families(candidate):
            continue
        launch = _codex_provider_launch(candidate, model)
        if launch is not None:
            _logger.warning(
                "native-codex: subscription default %r has no usable Codex login; "
                "routing through provider %r instead.",
                exclude,
                name,
            )
            return launch
    return None


def _codex_login_usable() -> bool:
    """Whether Codex's own stored login can carry a launch that defers to it.

    Reads the same ``auth.json`` the launched Codex process will use (the
    bridged ``CODEX_HOME`` source), so a login-fallback launch can be marked
    doomed (``login_required``) only when the sign-in screen is genuinely
    what the TUI will render.

    :returns: ``True`` when a usable stored credential exists.
    """
    from omnigent.onboarding.ambient import codex_auth_has_credential

    return codex_auth_has_credential(_codex_home_config_source_from_env() / "auth.json")


def _bridged_codex_config(config_profile: str | None) -> dict[str, object] | None:
    """The bridged ``config.toml`` with the selected profile layered over it.

    Layers the profile the way :func:`materialize_codex_config_profile` does at
    start; ``None`` when the config or the selected profile is unusable.
    """
    from omnigent.onboarding.codex_auth_readiness import load_codex_config

    source_home = _codex_home_config_source_from_env()
    config_path = source_home / "config.toml"
    config = load_codex_config(config_path) if config_path.exists() else {}
    if config is None or config_profile is None:
        return config
    overlay = load_codex_config(source_home / f"{config_profile}.config.toml")
    if overlay is None:
        # Codex < 0.134 keeps file profiles inline; newer codex fails at start on a
        # missing file anyway, so the fallback only matters where it is correct.
        profiles = config.get("profiles")
        overlay = profiles.get(config_profile) if isinstance(profiles, dict) else None
    if not isinstance(overlay, dict):
        return None
    _merge_tables(config, copy.deepcopy(overlay))
    return config


def _ambient_builtin_codex_provider(config_profile: str | None) -> str | None:
    """Built-in provider the bridged config selects without any Codex login, if any."""
    from omnigent.onboarding.codex_auth_readiness import (
        effective_self_sufficient_builtin_provider,
    )

    config = _bridged_codex_config(config_profile)
    if config is None:
        return None
    return effective_self_sufficient_builtin_provider(config)


def _subscription_overrides(config_profile: str | None) -> list[str]:
    """``-c`` overrides for a launch on Codex's own login.

    Empty when the bridged config's default provider carries the launch (see
    :func:`~omnigent.onboarding.ambient.codex_subscription_pins_openai`).
    """
    from omnigent.onboarding.ambient import codex_subscription_pins_openai

    if codex_subscription_pins_openai(_bridged_codex_config(config_profile)):
        return ['model_provider="openai"']
    return []


def _resolve_subscription_launch(
    entry: ProviderEntry,
    model: str | None,
    explicit: dict[str, object],
    config_profile: str | None = None,
) -> NativeCodexLaunch:
    """Resolve a native-Codex launch when the Codex default is a ``subscription``.

    A subscription defers to Codex's own stored login — correct only when Codex
    is actually logged in. An empty / logged-out ``auth.json`` would otherwise
    route to Codex's login screen even though the user configured a real
    credential, so when Codex is not logged in this falls through to the first
    other configured provider that can route (runtime only — the persisted
    default is untouched). With no usable login and nothing to fall through to,
    Codex's own login is the correct outcome (the user must re-authenticate).

    :param entry: The resolved ``subscription`` provider entry (the Codex
        default), e.g. a ``codex`` CLI-login entry.
    :param model: An explicit/session model override, or ``None``.
    :param explicit: The explicit parsed config mapping (``providers:`` block),
        used for the fall-through search over other configured/detected
        providers.
    :param config_profile: The terminal's ``--profile`` selector, if any.
    :returns: The resolved :class:`NativeCodexLaunch`.
    """
    subscription_overrides = _subscription_overrides(config_profile)
    if _codex_login_usable():
        log_info_once(
            _logger,
            "native-codex routing: Codex CLI login (subscription provider %r; Codex is logged in)",
            entry.name,
        )
        return NativeCodexLaunch(
            config_overrides=subscription_overrides,
            model=model,
            profile=None,
            summary=f"Codex CLI login (subscription provider {entry.name!r}; Codex is logged in)",
        )
    fallback = _first_routable_codex_provider(explicit, exclude=entry.name, model=model)
    if fallback is not None:
        return fallback
    log_info_once(
        _logger,
        "native-codex routing: Codex CLI login (subscription provider %r has no usable "
        "Codex login and no alternative provider is configured)",
        entry.name,
    )
    return NativeCodexLaunch(
        config_overrides=subscription_overrides,
        model=model,
        profile=None,
        summary=(
            f"Codex CLI login (subscription provider {entry.name!r} has no usable Codex "
            "login and no alternative provider is configured) — the TUI likely renders "
            "the sign-in screen and never starts a thread"
        ),
        login_required=True,
    )


def resolve_native_codex_launch(
    *,
    model: str | None,
    spec: AgentSpec | None = None,
    terminal_launch_args: Sequence[str] = (),
) -> NativeCodexLaunch:
    """Resolve the native Codex launch config across all offerings.

    Mirrors the in-process codex harness routing precedence
    (:func:`omnigent.runtime.workflow._resolve_provider_for_build`) for the
    ``openai`` surface, so ``omnigent codex`` and a host-spawned native
    Codex session route through ``omnigent setup``:

    0. (with *spec*) a spec-level credential — ``executor.auth`` naming a
       provider (:class:`~omnigent.spec.types.ProviderAuth`, fails loud when
       undeclared), a spec :class:`~omnigent.spec.types.DatabricksAuth`, or a
       legacy ``executor.profile`` / ``executor.config.profile`` — resolved
       through :func:`~omnigent.runtime.workflow._resolve_provider_for_build`
       itself, the same resolver the in-process harness uses, so a spec that
       routes in-process routes natively too. A spec ``ApiKeyAuth`` routes
       through a synthesized key provider with its declared endpoint;

    1. an explicit per-family default provider →
       - ``key`` / ``gateway`` / ``local`` → provider ``-c`` overrides
         (base_url + token + wire), ``profile=None``;
       - ``databricks`` → the ucode profile path (its profile);
       - ``subscription`` → the Codex CLI's own stored login (no overrides)
         **when Codex is actually logged in**; otherwise (empty / logged-out
         ``auth.json``) fall through to the first other configured provider
         that can route, so a real credential is not shadowed by a dead
         subscription default;
    2. else a global ``auth:`` block → ucode for Databricks, or provider
       overrides for an inline API key;
    3. else an ambient-detected provider (first run without configure);
    4. else a self-sufficient built-in provider the bridged ``config.toml``
       selects, read through the ``--profile`` in *terminal_launch_args*
       (e.g. ``amazon-bedrock`` — Codex authenticates it itself);
    5. else the codex CLI's own login.

    Without a *spec* (or when the spec carries no spec-level credential),
    credentials are controlled by ``omnigent setup`` provider config (or the
    legacy global ``auth:`` block) exactly as before — there is no CLI/env
    profile override, and machine-level flows are unchanged.

    :param model: An explicit/session model override that wins over the
        provider's default model, or ``None``.
    :param spec: The custom agent spec launching this session, when there is
        one, so its ``executor.auth`` / legacy profile win over machine-level
        config (issue #2744 — parity with the in-process codex harness).
    :param terminal_launch_args: Codex CLI pass-through args; their
        ``--profile`` selects the config-file layer the bridged config is read
        through, as :func:`build_codex_native_server` applies it at start.
    :returns: The resolved :class:`NativeCodexLaunch`.
    """
    from omnigent.inference_config import (
        load_runtime_inference_config,
        resolve_bound_model,
        resolve_bound_provider,
    )
    from omnigent.onboarding.ambient import codex_config_detection
    from omnigent.onboarding.detected import (
        dismissed_detection_names,
        effective_config_with_detected,
    )
    from omnigent.onboarding.provider_config import (
        SUBSCRIPTION_KIND,
        default_provider_for_harness,
        load_config,
    )
    from omnigent.runtime.workflow import (
        _load_global_auth,
        _resolve_provider_for_build,
        _synthesize_codex_api_key_provider,
    )
    from omnigent.spec.types import DatabricksAuth

    explicit = load_runtime_inference_config(load_config())
    bound = resolve_bound_provider(
        explicit, "codex-native", spec.executor.auth if spec is not None else None
    )
    if bound is not None:
        selected = resolve_bound_model(explicit, "codex-native", model)
        bound_launch = _codex_provider_launch(bound, selected)
        if bound_launch is None:
            raise ValueError(
                f"Configured provider {bound.name!r} cannot route Codex. "
                "Check its OpenAI endpoint and credential reference."
            )
        return bound_launch
    config_detection = codex_config_detection()
    config_provider_dismissed = (
        config_detection is not None
        and config_detection.name in dismissed_detection_names(explicit)
    )
    # When the launch ends up on codex's own login with NO provider routing,
    # the bridged config.toml's custom default model_provider would still
    # apply — including one the user explicitly Removed (dismissed). Pin
    # codex's built-in provider in that case so the dismissal holds at run
    # time. An undetectable/undismissed custom provider keeps its routing.
    no_provider_overrides = ['model_provider="openai"'] if config_provider_dismissed else []
    try:
        config_profile = codex_config_profile(terminal_launch_args)
    except ValueError:
        # Malformed selectors are reported where launch args are validated, at start.
        config_profile = None
    if spec is not None and (
        spec.executor.auth is not None
        or spec.executor.profile
        or spec.executor.config.get("profile")
    ):
        # Share credential resolution with the in-process harness so spec
        # auth, including inline keys, takes precedence over machine defaults.
        spec_entry = _resolve_provider_for_build(
            spec, harness_type="codex", for_launch=True, actual_harness="codex-native"
        )
        if spec_entry is not None:
            if spec_entry.kind == SUBSCRIPTION_KIND:
                # A spec-named subscription defers to Codex's own login,
                # logged in or not. The machine-default path would substitute
                # the first OTHER routable provider on a logged-out Codex
                # (:func:`_resolve_subscription_launch`) — never do that for
                # an explicit spec declaration: silently running a credential
                # the spec did not name is worse than the login screen.
                spec_codex_logged_in = _codex_login_usable()
                if spec_codex_logged_in:
                    state = "Codex is logged in"
                else:
                    state = (
                        "Codex is not logged in — the TUI likely renders the "
                        "sign-in screen and never starts a thread"
                    )
                return NativeCodexLaunch(
                    config_overrides=_subscription_overrides(config_profile),
                    model=model,
                    profile=None,
                    summary=f"Codex CLI login (spec provider {spec_entry.name!r}; {state})",
                    login_required=not spec_codex_logged_in,
                )
            launch = _codex_provider_launch(spec_entry, model)
            if launch is not None:
                if launch.profile is not None:
                    log_info_once(
                        _logger,
                        "native-codex routing: Databricks ucode profile %r (spec auth)",
                        launch.profile,
                    )
                else:
                    log_info_once(
                        _logger,
                        "native-codex routing: provider %r (spec auth, model=%s)",
                        spec_entry.name,
                        launch.model,
                    )
                return launch
            _logger.warning(
                "native-codex: spec-level provider %r has no usable openai credential — "
                "falling back to machine-level resolution.",
                spec_entry.name,
            )
    entry = default_provider_for_harness(explicit, "codex")
    if entry is None:
        # No explicit provider default: global auth wins over ambient
        # (parity with _resolve_provider_for_build).
        global_auth = _load_global_auth()
        if isinstance(global_auth, DatabricksAuth):
            return NativeCodexLaunch(
                config_overrides=[],
                model=model,
                profile=global_auth.profile,
                summary=f"Databricks ucode profile {global_auth.profile!r} (global auth block)",
            )
        if global_auth is not None:
            entry = _synthesize_codex_api_key_provider(global_auth)
        else:
            entry = default_provider_for_harness(effective_config_with_detected(explicit), "codex")

    if (
        entry is None
        and config_detection is not None
        and config_detection.model_provider is not None
        and not config_provider_dismissed
    ):
        # An adopted cli-config entry can explicitly shadow the same ambient
        # detection without being marked the Omnigent default. Codex still
        # selects that provider from config.toml, so pin the already-resolved
        # detection instead of describing this as an OpenAI-login launch.
        # This keeps rollout metadata, app-server, and remote TUI routing on
        # one immutable provider selection during cold resume.
        provider_id = config_detection.model_provider
        log_info_once(
            _logger,
            "native-codex routing: config.toml provider %r (ambient fallback, model=%s)",
            provider_id,
            model,
        )
        return NativeCodexLaunch(
            config_overrides=[f"model_provider={json.dumps(provider_id)}"],
            model=model,
            profile=None,
            summary=f"Codex config.toml provider {provider_id!r} (ambient fallback)",
        )

    from omnigent.host.databricks_credential import api_key_auth_precludes_broker

    if entry is None and not api_key_auth_precludes_broker(spec):
        # Use the managed host's credential broker only when no provider or
        # explicit API-key auth selected a route. Host boot populated ucode
        # state so the model resolves to a served id.
        from omnigent.host.databricks_credential import (
            HOST_DATABRICKS_PROFILE,
            broker_token_command,
        )
        from omnigent.inner.databricks_executor import _read_databrickscfg_host

        connect_host = _read_databrickscfg_host(HOST_DATABRICKS_PROFILE)
        if connect_host and broker_token_command(connect_host.rstrip("/")):
            connect_host = connect_host.rstrip("/")
            resolved_model = _resolve_databricks_codex_model(
                connect_host, HOST_DATABRICKS_PROFILE, model
            )
            log_info_once(
                _logger,
                "native-codex routing: managed connect host — Databricks Unity Gateway "
                "via the credential broker (host-only [omnigent] profile + sidecar).",
            )
            return NativeCodexLaunch(
                config_overrides=_databricks_codex_config_overrides(
                    model=resolved_model,
                    base_url=_databricks_codex_base_url(connect_host),
                    auth_command=_databricks_codex_auth_command(
                        connect_host, HOST_DATABRICKS_PROFILE
                    ),
                ),
                model=resolved_model,
                profile=None,
                summary="Databricks Unity Gateway (managed connect host, broker-minted)",
            )

    if entry is None:
        ambient_builtin = _ambient_builtin_codex_provider(config_profile)
        if ambient_builtin is not None:
            log_info_once(
                _logger,
                "native-codex routing: config.toml built-in provider %r (Codex-native "
                "ambient config; Codex authenticates it itself)",
                ambient_builtin,
            )
            return NativeCodexLaunch(
                config_overrides=[f"model_provider={json.dumps(ambient_builtin)}"],
                model=model,
                profile=None,
                summary=(
                    f"Codex config.toml built-in provider {ambient_builtin!r} "
                    "(Codex-native ambient config; Codex authenticates it itself)"
                ),
            )
        log_info_once(
            _logger,
            "native-codex routing: Codex CLI login (no provider configured for the Codex "
            "harness, no Databricks profile). Run `omnigent setup --no-internal-beta` to route "
            "through a provider.",
        )
        return NativeCodexLaunch(
            config_overrides=no_provider_overrides,
            model=model,
            profile=None,
            summary=(
                "Codex CLI login (no provider configured for the codex harness, no "
                "Databricks profile) — the TUI likely renders the ChatGPT sign-in "
                f"screen and never starts a thread; run `{cli_invocation()} setup` "
                "to route through a provider"
            ),
            login_required=not _codex_login_usable(),
        )
    if entry.kind == SUBSCRIPTION_KIND:
        return _resolve_subscription_launch(entry, model, explicit, config_profile)

    launch = _codex_provider_launch(entry, model)
    if launch is not None:
        if launch.profile is not None:
            log_info_once(
                _logger, "native-codex routing: Databricks ucode profile %r", launch.profile
            )
        else:
            log_info_once(
                _logger, "native-codex routing: provider %r (model=%s)", entry.name, launch.model
            )
        return launch
    # Default provider can't route on its own (no openai surface / no usable
    # credential / unresolvable secret) → Codex's own login.
    _logger.warning(
        "native-codex: provider %r is the Codex default but has no usable openai "
        "credential — falling back to Codex's own login.",
        entry.name,
    )
    return NativeCodexLaunch(
        config_overrides=no_provider_overrides,
        model=model,
        profile=None,
        summary=(
            f"Codex CLI login (provider {entry.name!r} is the codex default but has no "
            "usable openai credential) — the TUI likely renders the sign-in screen "
            "and never starts a thread"
        ),
        login_required=not _codex_login_usable(),
    )


def client_for_transport(
    transport: str,
    *,
    client_name: str = "omnigent",
) -> CodexAppServerClient:
    """
    Build an app-server client for a persisted transport string.

    The native Codex app-server is reachable over either a loopback
    WebSocket (``"ws://IP:PORT"`` / ``"wss://..."``) or a Unix socket
    path (legacy ``"/path/app-server.sock"``). Both the host-spawned
    runner and the local CLI now listen on ``ws://`` — the only
    transport Codex CLI ``app-server`` accepts since it dropped
    ``unix://`` support — and persist whichever was used as the bridge
    state's ``socket_path``. Every connect site (executor steering /
    interrupt / run_turn, forwarder, initial turn) routes through this
    one rule so a ``ws://`` transport is never mistakenly wrapped in
    ``Path(...)`` and dialed as a (nonexistent) Unix socket.

    :param transport: App-server transport from bridge state, e.g.
        ``"ws://127.0.0.1:9876"`` or
        ``"/home/u/.omnigent/codex-native/x/app-server.sock"``.
    :param client_name: App-server initialize-handshake client name,
        e.g. ``"omnigent-codex-native"``.
    :returns: A client configured for the transport (not yet connected).
    """
    if transport.startswith(("ws://", "wss://")):
        return CodexAppServerClient(ws_url=transport, client_name=client_name)
    return CodexAppServerClient(Path(transport), client_name=client_name)


def _codex_config_assignments(
    terminal_launch_args: Sequence[str] | None,
) -> Iterator[tuple[str, str]]:
    """Yield each ``-c``/``--config`` assignment in the launch args as ``(key, raw_value)``."""
    args = canonical_codex_launch_args(terminal_launch_args or ())
    index = 0
    while index < len(args):
        arg = args[index]
        assignment: str | None = None
        if arg == "--":
            break
        if arg in {"--config", "-c"} and index + 1 < len(args):
            index += 1
            assignment = args[index]
        elif arg.startswith(("--config=", "-c=")):
            assignment = arg.split("=", 1)[1]
        if assignment is not None:
            key, _, raw_value = assignment.partition("=")
            yield key.strip(), raw_value
        index += 1


# Model-window keys sized per session: the thread's context window and the
# token count that triggers auto-compaction.
_CODEX_MODEL_WINDOW_KEYS = ("model_context_window", "model_auto_compact_token_limit")


def codex_model_window_overrides(terminal_launch_args: Sequence[str] | None) -> list[str]:
    """Return the launch args' context-window overrides for the app-server.

    The ``--remote`` TUI does not run turns, so a ``-c model_context_window=N``
    on its argv alone leaves the thread at the model catalog's default window.
    Only positive integers are carried; the last assignment of a key wins.

    :param terminal_launch_args: Persisted Codex launch arguments, e.g.
        ``["-c", "model_context_window=872000"]``.
    :returns: ``-c`` assignment strings, e.g. ``["model_context_window=872000"]``.
    """
    windows: dict[str, int] = {}
    for key, raw_value in _codex_config_assignments(terminal_launch_args):
        if key not in _CODEX_MODEL_WINDOW_KEYS:
            continue
        try:
            value = tomlkit.parse(f"value = {raw_value}")["value"]
        except Exception:  # noqa: BLE001 - not a TOML value; Codex would reject it too.
            value = None
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            windows[key] = int(value)
        else:
            windows.pop(key, None)
    return [f"{key}={value}" for key, value in windows.items()]


def codex_auto_review_overrides(terminal_launch_args: Sequence[str] | None) -> list[str]:
    """Return the launch args' auto-review policy for the app-server, which runs reviews.

    :param terminal_launch_args: Persisted Codex launch arguments, e.g.
        ``["-c", 'auto_review.policy="Allow pushes to our fork."']``.
    :returns: The last ``auto_review.policy`` assignment, e.g.
        ``['auto_review.policy="Allow pushes to our fork."']``, or ``[]``.
    """
    policy: str | None = None
    for key, raw_value in _codex_config_assignments(terminal_launch_args):
        if key == "auto_review.policy":
            policy = _codex_config_string(raw_value)
        elif key == "auto_review":
            policy = None
    return [f"auto_review.policy={json.dumps(policy, ensure_ascii=False)}"] if policy else []


def codex_mcp_tool_approval_overrides(
    terminal_launch_args: Sequence[str] | None,
) -> list[str]:
    """Return the launch args' explicit approval modes for Omnigent ``sys_*`` tools.

    These ``mcp_servers.omnigent.tools.<tool>.approval_mode`` assignments must
    also reach the app-server that runs web-chat turns. Other MCP servers,
    config keys, and the global approval policy are left untouched.

    :param terminal_launch_args: Persisted Codex launch arguments.
    :returns: ``-c`` assignment strings for :func:`build_codex_native_server`.
    """
    modes: dict[str, str | None] = {}
    for key, raw_value in _codex_config_assignments(terminal_launch_args):
        # Codex applies overrides in order: a later key or parent-table assignment wins.
        for tracked_key in [tracked for tracked in modes if tracked.startswith(f"{key}.")]:
            del modes[tracked_key]
        if re.fullmatch(r"mcp_servers\.omnigent\.tools\.sys_[a-z_]+\.approval_mode", key):
            modes[key] = _codex_config_string(raw_value)
    # Only explicit grants and prompts are carried; Codex rejects "deny" at startup.
    return [
        f"{key}={json.dumps(mode)}" for key, mode in modes.items() if mode in {"approve", "prompt"}
    ]


def _restamp_codex_rollout_model_provider(rollout_path: Path, model_provider: str) -> None:
    """
    Rewrite a rollout's ``session_meta.model_provider``, keeping every later record.

    :param rollout_path: Rollout JSONL whose first record is ``session_meta``.
    :param model_provider: Provider id to record, e.g. ``"Databricks"``.
    :raises ValueError: If the rollout does not start with ``session_meta``.
    """
    tmp: Path | None = None
    try:
        with rollout_path.open("rb") as source:
            record = json.loads(source.readline())
            payload = record.get("payload") if isinstance(record, dict) else None
            if not isinstance(payload, dict) or record.get("type") != "session_meta":
                raise ValueError(f"{rollout_path} does not start with session_meta")
            payload["model_provider"] = model_provider
            with tempfile.NamedTemporaryFile(
                mode="wb",
                dir=rollout_path.parent,
                prefix=f".{rollout_path.name}.",
                suffix=".tmp",
                delete=False,
            ) as target:
                tmp = Path(target.name)
                target.write(json.dumps(record, separators=(",", ":")).encode() + b"\n")
                while chunk := source.read(1 << 20):
                    target.write(chunk)
        os.replace(target.name, rollout_path)
        tmp = None
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


async def preload_codex_thread_for_resume(
    transport: str,
    thread_id: str,
    *,
    terminal_launch_args: Sequence[str] | None = None,
    retain_client: bool = False,
    permission_profile: str | None = None,
    cwd: Path | None = None,
    agent_pid: int | None = None,
    session_id: str | None = None,
    model_provider: str | None = None,
    bound_model_config: dict[str, int | str] | None = None,
    bound_model: str | None = None,
    rollout_path: Path | None = None,
    codex_home: Path | None = None,
    codex_path: str | None = None,
    compaction_overrides: Mapping[str, int] | None = None,
    expected_last_turn_id: str | None = None,
    strict_identity: bool = False,
) -> CodexAppServerClient | None:
    """
    Load an existing Codex thread into a freshly started app-server.

    A rollout JSONL on disk is not enough for immediate web-message
    injection: a new app-server can reject ``turn/start`` with
    ``thread not found`` until some client has resumed the thread. This
    helper runs the lightweight ``thread/resume`` call before bridge
    state is exposed to the web-message executor.

    :param transport: App-server transport, e.g. ``"ws://127.0.0.1:9876"``
        or ``"/tmp/app-server.sock"``.
    :param thread_id: Codex thread id to load, e.g.
        ``"019e96aa-0be2-7343-8d3b-6f914d60936b"``.
    :param terminal_launch_args: Persisted permission overrides for the resumed thread.
    :param retain_client: Keep the thread subscribed through terminal attachment.
        The caller must pass the returned client to the forwarder and close it.
    :param cwd: Session working directory for resolving additional writable roots.
    :param agent_pid: Native app-server pid to expose to the thread's shell
        tools, or ``None``. A resume of an already-loaded thread ignores
        params, so the loader must carry it.
    :param session_id: Primary Omnigent session id exposed to shell tools.
    :param model_provider: Launch-selected provider to apply over persisted thread settings.
        None preserves Codex's default resume behavior.
    :param bound_model_config: Freshly validated model config for the bound route.
    :param bound_model: Explicit routed pick to require on this resumed thread.
    :param rollout_path: Thread rollout to restamp when Codex refuses the resume
        because its effective provider differs, e.g. under a managed config, or
        because the thread's recorded provider is no longer configured.
        None surfaces that refusal.
    :param codex_home: Private Codex home used to recompute an unpinned launch provider.
    :param codex_path: Codex CLI used by the provider recomputation's optional version probe.
    :returns: The subscribed client when retained, otherwise None.
    :raises RuntimeError: If the app-server rejects the resume.
    """
    client = client_for_transport(
        transport,
        client_name="omnigent-codex-native-preload",
    )
    retained = False
    try:
        await client.connect()
        if strict_identity and codex_home is not None:
            from omnigent.harnesses.codex_native.kit_session_home import KitSessionHomeRefused

            init = client.initialize_result
            home = init.get("codexHome") if isinstance(init, dict) else None
            if (
                not isinstance(home, str)
                or not home
                or os.path.realpath(home) != os.path.realpath(codex_home)
            ):
                raise KitSessionHomeRefused("session_home_mismatch")
        params = _codex_resume_permission_params(terminal_launch_args, permission_profile)
        if bound_model_config:
            params.setdefault("config", {}).update(bound_model_config)
        if agent_pid is not None:
            config = cast(CodexParams, params.setdefault("config", {}))
            config[CODEX_AGENT_PID_CONFIG_KEY] = str(agent_pid)
        if session_id:
            config = cast(CodexParams, params.setdefault("config", {}))
            config[CODEX_PRIMARY_SESSION_ID_CONFIG_KEY] = session_id
        # Resume otherwise restores the persisted provider even when startup
        # config and the refreshed rollout name a different one.
        if model_provider is not None:
            params["modelProvider"] = model_provider
        effective_cwd, additional_roots = codex_workspace_roots(
            terminal_launch_args or (), cwd or Path.cwd()
        )
        if additional_roots:
            response = await client.request(
                "config/read", {"includeLayers": False, "cwd": str(effective_cwd)}
            )
            result = response.get("result")
            loaded_config = result.get("config") if isinstance(result, dict) else None
            if not isinstance(loaded_config, dict):
                raise ValueError("Codex config/read returned an invalid config")
            sandbox_config = loaded_config.get("sandbox_workspace_write") or {}
            roots = sandbox_config.get("writable_roots") or []
            config = cast(CodexParams, params.setdefault("config", {}))
            if "sandbox_workspace_write" in config:
                configured = config["sandbox_workspace_write"]
                if not isinstance(configured, dict):
                    raise ValueError("sandbox_workspace_write must be a table")
                roots = configured.get("writable_roots", roots)
            roots = config.get("sandbox_workspace_write.writable_roots", roots)
            if not isinstance(roots, list) or not all(isinstance(root, str) for root in roots):
                raise ValueError(
                    "sandbox_workspace_write.writable_roots must be an array of paths"
                )
            if params.get("permissions") or loaded_config.get("default_permissions"):
                roots = []
            params["runtimeWorkspaceRoots"] = list(
                dict.fromkeys(
                    [
                        str(effective_cwd),
                        *additional_roots,
                        *(absolute_codex_path(root, effective_cwd) for root in roots),
                    ]
                )
            )
            params["cwd"] = str(effective_cwd)
        if compaction_overrides:
            compaction_cfg = {
                key: value
                for key, value in compaction_overrides.items()
                if key in {"model_context_window", "model_auto_compact_token_limit"}
                and type(value) is int
                and value > 0
            }
            if compaction_cfg:
                config = cast(CodexParams, params.setdefault("config", {}))
                config.update(compaction_cfg)
        resume_params: CodexParams = (
            {"threadId": thread_id, **params}
            if expected_last_turn_id is not None
            else {"threadId": thread_id, "excludeTurns": True, **params}
        )
        if bound_model is not None:
            resume_params["model"] = bound_model
        try:
            resume_response = await client.request("thread/resume", resume_params)
            if bound_model is not None:
                result = resume_response.get("result")
                thread = result.get("thread") if isinstance(result, dict) else None
                # Codex reports its wire provider separately from the qualified
                # model. A matching thread id alone does not establish either.
                if (
                    resume_response.get("error") is not None
                    or not isinstance(result, dict)
                    or not isinstance(thread, dict)
                    or thread.get("id") != thread_id
                    or not model_provider
                    or result.get("modelProvider") != model_provider
                    or thread.get("modelProvider", model_provider) != model_provider
                    or result.get("model") != bound_model
                    or thread.get("model") not in (None, bound_model)
                    or any(
                        key in result or key in thread
                        for key in ("resumed", "historyCount", "forkedFrom")
                    )
                ):
                    raise CodexThreadRouteError("Codex resumed a different thread or model route")
        except CodexAppServerResponseError as exc:
            if strict_identity:
                raise
            current_provider = codex_resume_current_model_provider(exc)
            unconfigured_provider = codex_resume_unconfigured_model_provider(exc)
            if unconfigured_provider is None and current_provider is None:
                legacy_missing = codex_resume_legacy_unconfigured_model_provider(exc)
                if legacy_missing is not None:
                    raise _codex_unconfigured_provider_error(legacy_missing) from exc
            if rollout_path is not None and unconfigured_provider is not None:
                # The refusal names only the thread's missing provider; move the
                # thread to the one this launch runs so the session stays resumable.
                # The app-server's managed config can take precedence over the TUI pin.
                current_provider = (
                    await _codex_effective_model_provider(client, effective_cwd)
                    or model_provider
                    # An empty pin means a profile-free launch. Recompute its
                    # config-default provider exactly as rollout synthesis does.
                    or await codex_rollout_model_provider(
                        NativeCodexLaunch(config_overrides=[], model=None, profile=None),
                        codex_home=codex_home or _codex_home_config_source_from_env(),
                        terminal_launch_args=terminal_launch_args or (),
                        codex_path=codex_path,
                    )
                )
                if current_provider == unconfigured_provider:
                    current_provider = None
            if current_provider is None or rollout_path is None:
                if unconfigured_provider is not None:
                    raise _codex_unconfigured_provider_error(unconfigured_provider) from exc
                raise

            async def _restamp_and_resume(provider: str) -> CodexMessage:
                _logger.warning(
                    "Codex resumes thread %s only under its effective provider %r "
                    "(requested %r); restamping %s",
                    thread_id,
                    provider,
                    model_provider,
                    rollout_path,
                )
                restamp = asyncio.create_task(
                    asyncio.to_thread(
                        _restamp_codex_rollout_model_provider, rollout_path, provider
                    )
                )
                try:
                    await asyncio.shield(restamp)
                except asyncio.CancelledError:
                    # Keep ownership until the worker can no longer replace the rollout.
                    with contextlib.suppress(Exception, asyncio.CancelledError):
                        await await_cleanup_task(restamp)
                    raise
                return await client.request(
                    "thread/resume", {**resume_params, "modelProvider": provider}
                )

            try:
                resume_response = await _restamp_and_resume(current_provider)
            except CodexAppServerResponseError as retry_exc:
                if unconfigured_provider is None:
                    raise
                retry_provider = codex_resume_current_model_provider(retry_exc)
                if retry_provider is None:
                    raise
                # Managed config can override the computed provider too. Follow
                # Codex's named provider once more; a further refusal surfaces.
                resume_response = await _restamp_and_resume(retry_provider)
        if strict_identity or expected_last_turn_id is not None:
            from omnigent.harnesses.codex_native.kit_session_home import KitSessionHomeRefused

            result = resume_response.get("result")
            thread = result.get("thread") if isinstance(result, dict) else None
            turns = thread.get("turns") if isinstance(thread, dict) else None
            last_completed = (
                next(
                    (
                        turn.get("id")
                        for turn in reversed(turns)
                        if isinstance(turn, dict) and turn.get("status") == "completed"
                    ),
                    None,
                )
                if isinstance(turns, list)
                else None
            )
            if (
                not isinstance(thread, dict)
                or thread.get("id") != thread_id
                or (strict_identity and thread.get("modelProvider") != "openai")
                or (expected_last_turn_id is not None and last_completed != expected_last_turn_id)
                or (
                    strict_identity
                    and isinstance(turns, list)
                    and turns
                    and isinstance(turns[-1], dict)
                    and turns[-1].get("status") == "inProgress"
                )
            ):
                raise KitSessionHomeRefused("resume_thread_mismatch")
        if retain_client:
            retained = True
            return client
    finally:
        if not retained:
            await client.close()
    return None


async def apply_codex_thread_permissions(transport: str, thread_id: str, permissions: str) -> None:
    """Select a loaded thread's permission profile; propagate rejection to the caller."""
    client = client_for_transport(transport, client_name="omnigent-codex-native-permissions")
    try:
        await asyncio.wait_for(client.connect(), timeout=_EFFORT_CONNECT_TIMEOUT_SECONDS)
        response = await asyncio.wait_for(
            client.request(
                "thread/settings/update", {"threadId": thread_id, "permissions": permissions}
            ),
            timeout=_EFFORT_SETTINGS_UPDATE_TIMEOUT_SECONDS,
        )
        if response.get("error"):
            raise RuntimeError("Codex rejected the thread permission update")
    finally:
        await client.close()


async def apply_codex_thread_effort(
    transport: str,
    thread_id: str,
    effort: str,
    *,
    model: str | None = None,
    bridge_dir: Path | None = None,
    effort_is_bound: bool = False,
) -> None:
    """
    Set a loaded thread's reasoning effort via ``thread/settings/update``.

    A resumed thread takes its effort from the rollout, not ``config.toml``.
    After a runner restart the rollout is the cold-resume synthesis (no effort
    recorded), and a forked clone's rollout carries the SOURCE's effort, so the
    thread — and the TUI footer — would sit at the wrong level until a web turn
    re-applied the session's effort. This is that re-application, run once the
    thread has started.

    :param transport: App-server transport, e.g. ``"ws://127.0.0.1:9876"``.
    :param thread_id: Loaded Codex thread id, e.g. ``"019e96aa-..."``.
    :param effort: Session-persisted effort, e.g. ``"ultra"``.
    :param model: Model the thread runs, or ``None``; the effort is clamped to
        a level that model accepts.
    :param bridge_dir: Session bridge directory for reading the current model
        and mirroring the applied effort back to the terminal config.
    :param effort_is_bound: The verified route already resolved this effort.
    :raises Exception: If the app-server rejects the update.
    """
    client = client_for_transport(transport, client_name="omnigent-codex-native-effort")
    try:
        await asyncio.wait_for(client.connect(), timeout=_EFFORT_CONNECT_TIMEOUT_SECONDS)
        if model is None and bridge_dir is not None:
            pending = await asyncio.to_thread(read_unmirrored_codex_settings, bridge_dir)
            model = pending.get("model") or await asyncio.to_thread(
                read_codex_config_model, bridge_dir
            )
        applied_effort = (
            effort
            if effort_is_bound
            else await resolve_codex_effort_for_model(
                client,
                effort,
                model,
                transport=transport,
            )
        )
        await asyncio.wait_for(
            client.request(
                "thread/settings/update",
                {"threadId": thread_id, "effort": applied_effort},
            ),
            timeout=_EFFORT_SETTINGS_UPDATE_TIMEOUT_SECONDS,
        )
        # The mirror takes a cross-process file lock, so keep it off the event loop.
        if bridge_dir is not None and await asyncio.to_thread(
            mirror_applied_codex_settings, bridge_dir, {"effort": applied_effort}
        ):
            _logger.warning(
                "Failed to mirror resumed Codex reasoning effort %s into config.toml "
                "(thread=%s, bridge=%s)",
                applied_effort,
                thread_id,
                bridge_dir,
            )
    finally:
        # A wedged server can stall the closing handshake; it must not mask the result.
        with contextlib.suppress(Exception):
            await asyncio.wait_for(client.close(), timeout=_EFFORT_CLOSE_TIMEOUT_SECONDS)


async def apply_codex_thread_collaboration_mode(
    transport: str,
    thread_id: str,
    mode: str,
    *,
    model: str,
    effort: str | None = None,
    effort_is_bound: bool = False,
) -> None:
    """
    Set a loaded thread's collaboration mode via ``thread/settings/update``.

    Null ``developer_instructions`` keeps the mode's built-in prompt.

    :param transport: App-server transport, e.g. ``"ws://127.0.0.1:9876"``.
    :param thread_id: Loaded Codex thread id, e.g. ``"019e96aa-..."``.
    :param mode: Codex collaboration mode, e.g. ``"plan"``.
    :param model: Model the thread runs; Codex requires it in the mode settings.
    :param effort: Session-persisted effort, or ``None``; resolved to a level
        ``model`` accepts, as :func:`apply_codex_thread_effort` does.
    :param effort_is_bound: The verified route already resolved this effort.
    :raises Exception: If the app-server rejects the update.
    """
    client = client_for_transport(transport, client_name="omnigent-codex-native-plan-mode")
    try:
        await asyncio.wait_for(client.connect(), timeout=_EFFORT_CONNECT_TIMEOUT_SECONDS)
        applied_effort = effort
        if not effort_is_bound:
            applied_effort = (
                await resolve_codex_effort_for_model(client, effort, model, transport=transport)
                if effort is not None
                else effort_for_model_switch(None, model)
            )
        await asyncio.wait_for(
            client.request(
                "thread/settings/update",
                {
                    "threadId": thread_id,
                    "collaborationMode": {
                        "mode": mode,
                        "settings": {
                            "model": model,
                            "reasoning_effort": applied_effort,
                            "developer_instructions": None,
                        },
                    },
                },
            ),
            timeout=_EFFORT_SETTINGS_UPDATE_TIMEOUT_SECONDS,
        )
    finally:
        with contextlib.suppress(Exception):
            await asyncio.wait_for(client.close(), timeout=_EFFORT_CLOSE_TIMEOUT_SECONDS)


def codex_terminal_env(app_server: CodexNativeAppServer) -> dict[str, str]:
    """
    Build terminal env overrides for the native Codex TUI.

    The terminal and app-server share resource attributes for telemetry attribution.

    :param app_server: Running app-server wrapper.
    :returns: Environment variables for the terminal process.
    """
    env = {
        key: value
        for key, value in {**app_server.env, "CODEX_HOME": str(app_server.codex_home)}.items()
        if key
        in {
            "CODEX_HOME",
            "DATABRICKS_HOST",
            "DATABRICKS_CODEX_TOKEN",
            "OTEL_RESOURCE_ATTRIBUTES",
            CODEX_RUNTIME_BIN_ENV,
        }
        or key.startswith(("OPENAI_", "HTTP_", "HTTPS_", "NO_PROXY", "ALL_PROXY"))
    }
    if app_server.session_id:
        env[PRIMARY_SESSION_ID_ENV_VAR] = app_server.session_id
    return env


# Codex's full-bypass flag. Disables BOTH the approval prompts and the
# command sandbox in one switch. Verified against codex-cli 0.140.0-alpha.2:
# it is mutually exclusive with the approval flag only — passing
# ``--ask-for-approval`` (or its ``-a`` alias, in any spelling) alongside it
# aborts at startup with "cannot be used with
# --dangerously-bypass-approvals-and-sandbox". ``--sandbox`` / ``-s`` do NOT
# conflict (the bypass already implies ``danger-full-access``), so leaving
# them in is harmless. We strip BOTH anyway when bypass is on — the approval
# flag because it MUST go, the sandbox flag for hygiene so the launched arg
# list reflects a single coherent stance.
_CODEX_BYPASS_SANDBOX_FLAG = "--dangerously-bypass-approvals-and-sandbox"
_CODEX_BYPASS_HOOK_TRUST_FLAG = "--dangerously-bypass-hook-trust"
# Granular approval/sandbox flags to drop when bypass is on. The web
# approval presets emit the long ``--flag value`` form
# (see web CODEX_NATIVE_APPROVAL_MODES), but ``terminal_launch_args`` is
# client-supplied (validated only for count/length), so the short aliases
# (``-a`` / ``-s``) are included too: ``-a`` triggers the same startup abort
# as ``--ask-for-approval`` and must never reach codex. Each is matched in
# both the space-separated (``-a never``) and joined (``-a=never``) spellings
# by :func:`_strip_approval_sandbox_flags`.
_CODEX_APPROVAL_SANDBOX_FLAGS = frozenset({"--sandbox", "-s", "--ask-for-approval", "-a"})


def _strip_approval_sandbox_flags(codex_args: tuple[str, ...]) -> list[str]:
    """
    Drop granular approval/sandbox flags (and values) when bypass is on.

    Removes every flag in :data:`_CODEX_APPROVAL_SANDBOX_FLAGS` —
    ``--ask-for-approval`` / ``-a`` (which codex *rejects* alongside the
    bypass flag) and ``--sandbox`` / ``-s`` (harmless, dropped for hygiene).
    Both CLI spellings of each are handled:

    - ``--sandbox=read-only`` (single ``--flag=value`` token) is dropped
      whole.
    - ``--sandbox read-only`` (separate flag + value) drops the flag and
      its following value — but ONLY when that next token is actually a
      value (it does not itself start with ``-``). A following
      ``--something`` is a separate flag, not this flag's value, so it is
      left in place (e.g. ``("--sandbox", "--model", "gpt")`` keeps
      ``"--model", "gpt"``). A trailing flag at end-of-list is dropped
      cleanly with no value to consume.

    Any already-present bypass flag is also dropped so the caller can
    re-add a single canonical copy. Unrelated args (model, config
    overrides, ...) pass through untouched.

    :param codex_args: Raw Codex CLI args, e.g.
        ``("--sandbox", "read-only", "--model", "gpt-5.4-mini")``.
    :returns: ``codex_args`` with the conflicting flags removed, e.g.
        ``["--model", "gpt-5.4-mini"]``.
    """
    codex_args = tuple(canonical_codex_launch_args(codex_args))
    cleaned: list[str] = []
    i = 0
    n = len(codex_args)
    while i < n:
        arg = codex_args[i]
        if arg == "--":
            cleaned.extend(codex_args[i:])
            break
        if arg in _CODEX_APPROVAL_SANDBOX_FLAGS:
            # ``--flag value``: drop the flag, and consume the NEXT token as
            # its value ONLY when that token is a real value — it exists and
            # does not itself start with ``-`` (a leading ``-`` marks a
            # separate flag, e.g. ``("--sandbox", "--model", "gpt")`` keeps
            # ``--model``; a trailing flag at end-of-list consumes nothing).
            if i + 1 < n and not codex_args[i + 1].startswith("-"):
                i += 2
            else:
                i += 1
            continue
        if any(arg.startswith(f"{flag}=") for flag in _CODEX_APPROVAL_SANDBOX_FLAGS):
            # ``--flag=value`` single token: drop it whole, consume nothing.
            i += 1
            continue
        if arg in {_CODEX_BYPASS_SANDBOX_FLAG, "--approve-for-me"}:
            # Drop any pre-existing bypass flag; a single canonical copy is
            # re-added by the caller so it is never duplicated.
            i += 1
            continue
        cleaned.append(arg)
        i += 1
    return cleaned


def _strip_codex_resume_permission_args(codex_args: tuple[str, ...]) -> list[str]:
    """Omit permissions configured on the app-server at startup or thread/resume."""
    args = _strip_approval_sandbox_flags(codex_args)
    cleaned: list[str] = []
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == "--":
            cleaned.extend(args[index:])
            break
        if arg == "--add-dir":
            index += 2
            continue
        assignment: str | None = None
        width = 1
        if arg in {"-c", "--config"} and index + 1 < len(args):
            assignment = args[index + 1]
            width = 2
        elif arg.startswith(("-c=", "--config=")):
            assignment = arg.split("=", 1)[1]
        if assignment is not None:
            key, separator, raw_value = assignment.partition("=")
            # Leave unsupported settings for Codex to validate, rather than
            # silently dropping a policy that preload does not apply.
            if separator and _set_codex_resume_config_param({}, key, raw_value):
                index += width
                continue
        cleaned.append(arg)
        index += 1
    return cleaned


def codex_remote_resume_omits_permission_args(
    codex_cli_version: tuple[int, int, int] | None,
) -> bool:
    """Whether remote resume needs a retained preload instead of permission flags."""
    return (
        codex_cli_version is None
        or codex_cli_version >= _MIN_REMOTE_RESUME_PERMISSION_GUARD_CODEX_VERSION
    )


def build_codex_remote_args(
    *,
    codex_args: tuple[str, ...],
    thread_id: str | None,
    remote_url: str,
    config_overrides: tuple[str, ...] = (),
    codex_cli_version: tuple[int, int, int] | None = None,
    bypass_sandbox: bool = False,
    bypass_hook_trust: bool = False,
    agent_pid: int | None = None,
    session_id: str | None = None,
    cwd: Path | None = None,
    configured_codex_args: tuple[str, ...] = (),
) -> list[str]:
    """
    Build Codex CLI args for an app-server-backed TUI session.

    The TUI attaches to an already-running Codex app-server over its
    ``--remote`` transport so the terminal, the chat forwarder, and the
    web-UI message bridge all drive the same thread. The transport is
    passed verbatim so callers can attach over either a Unix socket
    (``"unix://PATH"``, the local CLI path) or a loopback TCP websocket
    (``"ws://IP:PORT"``, the host-spawned runner path — see
    :class:`CodexNativeAppServer` ``listen_url``).

    The ``config_overrides`` are the same ``-c key=value`` provider/model
    overrides the app-server is launched with. The ``--remote`` TUI is a
    *separate* process that loads its own config from ``CODEX_HOME`` and
    does NOT inherit the app-server's ``-c`` flags; without them it falls
    back to the built-in OpenAI provider, whose ``requires_openai_auth``
    is ``true``, so the TUI renders the first-run "Sign in with ChatGPT"
    onboarding screen and never creates a thread. On a host-spawned
    (web-UI-driven) session there is nobody at the terminal to dismiss
    that screen, so ``wait_for_thread_started`` times out and the session
    hangs in ``running`` with no response. Passing the provider overrides
    through makes the TUI resolve the Omnigent provider
    (``requires_openai_auth = false``), skip onboarding, and start the
    thread immediately. Codex global ``-c`` flags must precede the
    ``resume`` subcommand, so they are emitted first.

    :param codex_args: Raw Codex CLI args that precede the attach flags,
        e.g. ``("--model", "gpt-5.4-mini")``. Empty when the thread's own
        settings already cover everything. A positional launch prompt is
        forwarded only for a fresh thread; a resume drops it so the thread
        does not receive the first start's prompt again.
    :param thread_id: Codex thread id to resume, e.g. ``"thread_abc123"``.
        ``None`` starts a fresh remote Codex TUI thread instead of
        resuming an existing one. On Codex 0.154+, omit terminal permission
        args; app-server startup and preload still configure the thread.
    :param remote_url: App-server endpoint the TUI attaches to, e.g.
        ``"unix:///home/user/.omnigent/codex-native/x/app-server.sock"``
        or ``"ws://127.0.0.1:9876"``.
    :param config_overrides: Codex ``-c`` config override values to apply
        to the TUI, e.g.
        ``('model="databricks-gpt-5-5"', 'model_provider="omnigent_databricks"')``.
        Each is emitted as a ``-c <value>`` global flag. Empty for a
        plain Codex-login launch that needs no provider routing.
    :param codex_cli_version: Probed CLI version of the Codex the TUI runs. Before 0.154,
        preserve permission flags because a remote TUI can reapply its own
        defaults on attach. ``None`` uses the 0.154+ compatible arguments.
    :param bypass_sandbox: When ``True`` for a fresh thread or a pre-0.154
        resume, emit a single
        ``--dangerously-bypass-approvals-and-sandbox`` flag and strip any
        conflicting ``--sandbox`` / ``--ask-for-approval`` pairs from
        *codex_args* (codex aborts at startup if the bypass flag is
        combined with either). DANGEROUS: this disables both the approval
        prompts and the command sandbox; it is gated behind an explicit,
        typed-confirmation opt-in in the web UI. Default ``False`` keeps
        the granular flags untouched. On Codex 0.154+, resumed terminals
        omit these flags and use the existing preload path. See issue #657.
    :param bypass_hook_trust: When ``True``, emit
        ``--dangerously-bypass-hook-trust`` so the TUI runs all enabled
        hooks without the interactive "Hooks need review" trust prompt.
        Intended for runner-owned headless sessions where the private
        ``CODEX_HOME`` is provisioned by Omnigent and there is no terminal
        user to answer the prompt. Default ``False`` for interactive
        ``omnigent codex`` sessions where the user faces the terminal and
        can accept hooks normally.
    :param agent_pid: Native app-server pid to expose to the TUI's shell
        tools, or ``None``. The TUI forwards its own ``-c`` overrides in
        the thread calls it sends, so the key travels with the attach.
    :param cwd: Launch directory used to retain automatic worktree roots after CLI overrides.
    :param configured_codex_args: Codex args from the harness config that
        lead the argv verbatim, e.g. ``("--sandbox", "danger-full-access")``.
        A resume that omits permission args strips them from these too.
    :returns: Codex argv tail after the executable.
    """
    # The runner owns the app-server and the TUI ``--remote`` attach it appends
    # below; reject caller pass-through args that would re-select or re-attach
    # that transport (e.g. ``codex app-server … --remote``, which clap rejects).
    reject_reserved_codex_transport_args(codex_args)
    prompt_tail: tuple[str, ...] = ()
    if thread_id is not None:
        # Codex submits a positional ahead of ``resume`` as a new prompt to the
        # resumed thread; the persisted launch prompt was meant for the first start.
        codex_args = tuple(without_codex_positional_prompt(codex_args))
    elif "--" in codex_args:
        # Keep generated options out of the literal prompt tail.
        separator = codex_args.index("--")
        prompt_tail = codex_args[separator:]
        codex_args = codex_args[:separator]
    override_args: list[str] = []
    for override in config_overrides:
        if override.lstrip().startswith("model_providers."):
            raise ValueError(
                "Codex remote provider definitions must be materialized in CODEX_HOME"
            )
        override_args.extend(["-c", override])
    # The app-server runs reviews; a long policy would also overflow tmux's command cap.
    override_args = without_codex_auto_review_args(override_args)
    codex_args = tuple(without_codex_auto_review_args(codex_args))
    agent_pid_args: list[str] = []
    if agent_pid is not None:
        agent_pid_args = [
            "-c",
            f"{CODEX_AGENT_PID_CONFIG_KEY}={json.dumps(str(agent_pid))}",
        ]
    if session_id:
        agent_pid_args.extend(
            ["-c", f"{CODEX_PRIMARY_SESSION_ID_CONFIG_KEY}={json.dumps(session_id)}"]
        )
    if bypass_sandbox:
        # Strip the conflicting granular flags, then prepend one canonical
        # bypass flag (a global flag, so it precedes any ``resume``).
        passthrough = [_CODEX_BYPASS_SANDBOX_FLAG, *_strip_approval_sandbox_flags(codex_args)]
    else:
        passthrough = expand_codex_approval_preset(
            normalize_codex_permission_launch_args(codex_args)
        )
    passthrough = without_codex_config_profile(passthrough)
    if bypass_hook_trust:
        passthrough = [_CODEX_BYPASS_HOOK_TRUST_FLAG, *passthrough]
    # Emitted after pass-through: Codex applies ordered ``-c`` flags
    # last-wins, and the runner's pid must beat any caller-supplied value.
    if thread_id is None:
        # Codex refuses --add-dir with --remote; app-server startup writes
        # those roots into the private config.
        if cwd is not None:
            effective_cwd, additional_roots = codex_workspace_roots(codex_args, cwd)
            if additional_roots:
                permission_params = _codex_resume_permission_params((*override_args, *passthrough))
                config = cast(CodexParams, permission_params.get("config", {}))
                sandbox_config = config.get("sandbox_workspace_write", {})
                if not isinstance(sandbox_config, dict):
                    raise ValueError("sandbox_workspace_write must be a table")
                roots = config.get(
                    "sandbox_workspace_write.writable_roots",
                    sandbox_config.get("writable_roots"),
                )
                if roots is not None:
                    if not isinstance(roots, list) or not all(
                        isinstance(root, str) for root in roots
                    ):
                        raise ValueError(
                            "sandbox_workspace_write.writable_roots must be an array of paths"
                        )
                    roots = list(
                        dict.fromkeys(
                            [
                                *(absolute_codex_path(root, effective_cwd) for root in roots),
                                *additional_roots,
                            ]
                        )
                    )
                    agent_pid_args.extend(
                        ["-c", f"sandbox_workspace_write.writable_roots={json.dumps(roots)}"]
                    )
        return [
            *without_codex_add_dirs(configured_codex_args),
            *override_args,
            *without_codex_add_dirs(passthrough),
            *agent_pid_args,
            "--remote",
            remote_url,
            *prompt_tail,
        ]
    if not codex_remote_resume_omits_permission_args(codex_cli_version):
        return [
            *configured_codex_args,
            *override_args,
            *passthrough,
            *agent_pid_args,
            "resume",
            "--remote",
            remote_url,
            thread_id,
        ]
    # Codex rejects explicit permission overrides on remote resume, even
    # when they match the app-server policy. config_overrides went to server
    # startup; codex_args went to preload's thread/resume call.
    resume_args = _strip_codex_resume_permission_args(
        (*configured_codex_args, *override_args, *passthrough, *agent_pid_args)
    )
    return [*resume_args, "resume", "--remote", remote_url, thread_id]


def _terminate_process_tree(process: asyncio.subprocess.Process) -> None:
    """
    Send SIGTERM to a subprocess process group when possible.

    :param process: Subprocess handle to terminate.
    :returns: None.
    """
    _proc.terminate_tree(process)


def _process_group_id(process: asyncio.subprocess.Process) -> int:
    """
    Return the child process group id used for crash-safe reaping.

    :param process: Subprocess handle.
    :returns: Process group id, falling back to pid on non-POSIX hosts.
    """
    if os.name == "posix":
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            return os.getpgid(process.pid)
    return process.pid


def _process_group_is_absent(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return True
    except OSError:
        return False
    return False


async def _reap_process_group_survivors(pgid: int | None, session_tag: str | None) -> bool:
    """
    Reap a spawned child's recorded process group.

    ``codex`` resolves to a wrapper that exits on SIGTERM while the tree it
    started can keep running, so waiting on the spawned process alone reads a
    live tree as gone. Callers keep the registry entry until this reports the
    group empty.

    :param pgid: Recorded process group id, or None when unknown.
    :param session_tag: Exact teardown tag embedded in child argv.
    :returns: True only when the recorded group is confirmed absent.
    """
    if os.name != "posix":
        return False
    if pgid is None or not session_tag:
        return False
    if pgid <= 1 or pgid == os.getpgrp():
        return False
    members = await asyncio.to_thread(_tagged_process_group_members, pgid, session_tag)
    if members is None:
        return False
    if not members:
        return _process_group_is_absent(pgid)
    try:
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        members = await asyncio.to_thread(_tagged_process_group_members, pgid, session_tag)
        return members == [] and _process_group_is_absent(pgid)
    except (PermissionError, OSError):
        return False
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _PROCESS_GROUP_TERM_GRACE_SECONDS
    while loop.time() < deadline:
        members = await asyncio.to_thread(_tagged_process_group_members, pgid, session_tag)
        if members is None:
            return False
        if not members:
            return _process_group_is_absent(pgid)
        await asyncio.sleep(_PROCESS_GROUP_REAP_POLL_SECONDS)
    members = await asyncio.to_thread(_tagged_process_group_members, pgid, session_tag)
    if members is None:
        return False
    if not members:
        return _process_group_is_absent(pgid)
    try:
        os.killpg(pgid, signal.SIGKILL)
    except ProcessLookupError:
        members = await asyncio.to_thread(_tagged_process_group_members, pgid, session_tag)
        return members == [] and _process_group_is_absent(pgid)
    except (PermissionError, OSError):
        return False
    deadline = loop.time() + _PROCESS_GROUP_KILL_GRACE_SECONDS
    while True:
        members = await asyncio.to_thread(_tagged_process_group_members, pgid, session_tag)
        if members is None:
            return False
        if not members:
            return _process_group_is_absent(pgid)
        if loop.time() >= deadline:
            return False
        await asyncio.sleep(_PROCESS_GROUP_REAP_POLL_SECONDS)


def _kill_process_tree(process: asyncio.subprocess.Process) -> None:
    """
    Send SIGKILL to a subprocess process group when possible.

    :param process: Subprocess handle to kill.
    :returns: None.
    """
    _proc.kill_tree(process)
