"""PiExecutor: run agents through the Pi coding agent's RPC mode.

Spawns Pi (``pi --mode rpc``) as a subprocess and communicates via a JSONL
protocol over stdin/stdout.  Pi manages its own agent loop, tool execution,
context window, and compaction internally.  This executor translates the Pi
event stream into Omnigent ExecutorEvents.

Omnigent tools are bridged into Pi via a generated JavaScript extension
that registers each tool with ``pi.registerTool()``.  Tool execution is
proxied over a local TCP socket to the Omnigent Python process, so
policies, history recording, sub-agents, runtime, and all other Omnigent
features work exactly as they do with the Claude SDK and Codex harnesses.

When ``os_env`` is set, the Pi subprocess is wrapped in the same
sandbox used for other harnesses.

Databricks support: a temporary ``models.json`` is generated with three
providers (OpenAI Responses for GPT, Anthropic Messages for Claude, and
OpenAI Completions for others) and ``PI_CODING_AGENT_DIR`` is set so Pi
picks it up.

Requirements:
    The ``pi`` CLI must be installed and on PATH. Pi >= 0.80.4 reports
    ``agent_settled``, which this executor uses as the turn boundary; older
    builds end a turn at ``agent_end`` and can return before an automatic
    retry or compaction finishes.

Environment (Databricks):
    DATABRICKS_CONFIG_PROFILE — optional Databricks profile selector
    ~/.databrickscfg          — host + token profile for workspace access
    (or ~/.databrickscfg with a profile containing host + token)
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hmac
import itertools
import json
import logging
import math
import os
import pathlib
import re
import secrets
import shlex
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time
import weakref
from asyncio import Queue, Task
from builtins import ExceptionGroup
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from importlib.resources import files
from typing import Any, Literal, NotRequired, Protocol, TypeAlias, TypedDict, cast
from urllib.parse import urlparse as _urlparse
from uuid import uuid4
from weakref import WeakValueDictionary

import httpx

from omnigent._platform import IS_WINDOWS, default_shell_argv, resolve_cli_binary
from omnigent._windows_launcher import merge_shim_env
from omnigent.databricks_ai_gateway import PI_AGENT, gateway_attribution_headers, is_ug_route
from omnigent.debug_logging import debug_event
from omnigent.harnesses.pi_cli import pi_cli_argv, pi_cli_launch
from omnigent.harnesses.pi_native.bridge import (
    PERMISSION_INSTALLATION_FILE,
    PI_PERMISSION_INSTALLATION_FIELDS,
    bridge_dir_for_session_id,
    clear_inbox,
    clear_pi_builtin_tool_search_allowance,
    permission_tool_registry_source,
    pi_has_deferred_tools,
    pi_permission_installation_failure,
    plan_pi_tool_search_launch,
    prepare_bridge_dir,
    prepare_permission_installation,
    verify_pi_permission_installation,
)
from omnigent.harnesses.pi_native.credentials import (
    _databricks_workspace_url_for_gateway,
    _is_databricks_ai_gateway_url,
    _split_pi_native_model_selection,
    global_pi_agent_dir,
)
from omnigent.harnesses.pi_native.main import (
    pi_supports_tool_search as _DEFAULT_PI_SUPPORTS_TOOL_SEARCH,
)
from omnigent.inner.agent_env import clean_agent_env
from omnigent.inner.native_attachments import parse_data_uri
from omnigent.inner.pi_settings import PI_CONTEXT_FILE_NAMES
from omnigent.llms._usage_observer import notify_from_dict as _notify_usage_from_dict
from omnigent.models import model_catalog
from omnigent.models.model_metadata import ModelReasoningMetadata, ModelWireAPI
from omnigent.models.pi_model_compatibility import (
    SYSTEM_AI_RESPONSES_KEYWORDS,
    PiModelEntry,
    databricks_model_aliases,
    enrich_databricks_model_catalog,
    pi_catalog_efforts,
    pi_generic_model_json_entry,
    pi_model_is_reasoning,
    pi_model_json_entry,
    pi_model_with_reasoning_metadata,
    pi_model_with_thinking_defaults,
    unsupported_in_pi,
)
from omnigent.onboarding.provider_config import CHAT_WIRE_API, RESPONSES_WIRE_API
from omnigent.permission_tiers import plan_visible_tool_names
from omnigent.permission_tiers.host import HOST_PERMISSION_STATE_FILE, read_host_permission_state
from omnigent.permission_tiers.pi_private import (
    pi_bridge_failure,
    public_pi_value,
    redact_pi_authority,
)
from omnigent.permission_tiers.pi_tools import pi_permission_control_path
from omnigent.pi_prompt import pi_prompt_args
from omnigent.pi_timeouts import (
    COLD_START_TIMEOUT_S,
    CONTROL_TIMEOUT_S,
    startup_dependency_failure,
)
from omnigent.runner.identity import OMNIGENT_SESSION_ENV_VAR
from omnigent.sdk_peer_delivery import ReportPeerOutcome, SDKPeerInput, SDKPeerOutcome
from omnigent.server.schemas import ElicitationRequestParams, ElicitationResult
from omnigent.spec.types import RetryPolicy
from omnigent.startup_protocol import (
    ContextEvidenceV2,
    ContextKeyV2,
    ContextOperationV2,
    ContextRecordV2,
    SourceEvidenceV2,
    UnresolvedContextV2,
    executor_context_scope_v2,
    harness_context_authority_v2,
    unknown_context_evidence_v2,
)
from omnigent.telemetry.surface import harness_client_surface
from omnigent.tools.exposure import CORE_TOOLS
from omnigent.util.json_types import JsonObject as _JsonObject
from omnigent.util.json_types import JsonValue
from omnigent.util.reasoning_effort import (
    EFFORT_CLEAR_VALUES,
    PI_EFFORTS,
    PI_THINKING_LADDER,
    nearest_pi_thinking_level,
    to_pi_thinking_level,
    validate_effort,
)

from . import _proc
from ._subprocess_lifecycle import close_subprocess_transport
from .async_utils import run_sync_on_thread
from .databricks_executor import _read_databrickscfg
from .datamodel import OSEnvSandboxSpec, OSEnvSpec
from .executor import (
    CompactedMessages,
    CompactionComplete,
    CompactionStarted,
    Executor,
    ExecutorConfig,
    ExecutorError,
    ExecutorEvent,
    Message,
    ReasoningChunk,
    TextChunk,
    ToolCallComplete,
    ToolCallRequest,
    ToolCallStatus,
    ToolSpec,
    TurnComplete,
    pending_interruption_marker,
)
from .model_credential import _authoritative_expiry
from .sandbox import harness_sandbox_preparation, validate_harness_sandbox

logger = logging.getLogger(__name__)
_DEFAULT_PI_CLI_ARGV = pi_cli_argv
_TOOL_SEARCH_SUPPORT_CACHE_LOCK = threading.Lock()
_TOOL_SEARCH_SUPPORT_CACHE: dict[
    tuple[str, int, tuple[int, ...] | None, str | None, bool],
    tuple[weakref.ref[object], weakref.ref[object], bool],
] = {}

_GATEWAY_AUTH_REFRESH_MS = 900_000
# Leave time for the bridge round trip within Pi's 10-second command deadline.
_GATEWAY_AUTH_TIMEOUT_S = 7
_GATEWAY_AUTH_REAP_TIMEOUT_S = 0.5
_GATEWAY_BRIDGE_TIMEOUT_S = 8
# Every refresh runs in its own task with this budget, so a helper slowed by a busy host
# or a slow workspace can finish after a bridge request has stopped waiting for it.
_GATEWAY_TURN_AUTH_TIMEOUT_S = 30
# Renew a token this long before its own expiry, so a slow renewal can still serve the
# old token. The Databricks CLI renews tokens that are within 5 minutes of expiry.
_GATEWAY_TOKEN_RENEW_BEFORE_EXPIRY_S = 300
# Least time between refreshes once a token is inside that window, for helpers that keep
# returning the same token until it expires.
_GATEWAY_TOKEN_MIN_RECHECK_S = 30
# Reuse a token after a slow refresh only while it stays valid for at least this long.
_GATEWAY_TOKEN_REUSE_MARGIN_S = 30
# Tool arguments can include files; match the other adapters' bounded stream limit.
_TOOL_REQUEST_LIMIT = 16 * 1024 * 1024
_TOOL_REQUEST_DRAIN_TIMEOUT_S = 2


class PiPermissionBootstrapError(RuntimeError):
    """Fixed startup diagnostic without subprocess output or receipt contents."""

    code = "pi_permission_bootstrap_failed"

    def __init__(self, reason: str) -> None:
        safe = reason in {
            "timeout",
            "state_changed",
            "dependency_missing (code=ERR_MODULE_NOT_FOUND)",
            "dependency_missing (code=MODULE_NOT_FOUND)",
            "dependency_missing (code=native_child_lifecycle)",
            "missing_ack",
            "ack_mismatch",
            "unknown",
            "Pi permission state has wrong session",
            "Pi scoped launcher descriptor unavailable",
            "Pi scoped launcher transport unavailable",
            "Pi scoped handoff reservation unavailable",
            "Pi scoped process identity unavailable",
            "Pi scoped process publication unavailable",
            "Pi scoped process registration unavailable",
            "Pi scoped launcher configuration unavailable",
            "Pi scoped process preparation unavailable",
        } or reason in {
            f"ack_mismatch (field={name})" for name in PI_PERMISSION_INSTALLATION_FIELDS
        }
        if not safe and re.fullmatch(r"process_exit \(status=(?:-?[0-9]{1,10}|None)\)", reason):
            safe = True
        self.reason = reason if safe else "unknown"
        super().__init__(f"Pi permission bootstrap failed: {self.reason}")


class _PiScopedLauncher:
    """Private Python-to-runner process handoffs, separate from Node scope credentials."""

    def __init__(
        self, session_id: str, bridge: pathlib.Path, descriptor: dict[str, object]
    ) -> None:
        endpoint = descriptor.get("endpoint")
        capability = descriptor.get("process_capability")
        try:
            parsed = _urlparse(endpoint) if isinstance(endpoint, str) else None
            port = parsed.port if parsed is not None else None
        except ValueError:
            raise PiPermissionBootstrapError("Pi scoped launcher descriptor unavailable") from None
        if (
            set(descriptor) != {"protocol", "session_id", "endpoint", "process_capability"}
            or type(descriptor.get("protocol")) is not int
            or descriptor["protocol"] != 1
            or descriptor.get("session_id") != session_id
            or parsed is None
            or parsed.scheme != "http"
            or parsed.hostname not in ("127.0.0.1", "::1")
            or not port
            or parsed.username
            or parsed.password
            or parsed.path not in ("", "/")
            or parsed.query
            or parsed.fragment
            or not isinstance(capability, str)
            or not 1 <= len(capability) <= 249
        ):
            raise PiPermissionBootstrapError("Pi scoped launcher descriptor unavailable")
        self._endpoint = str(endpoint).rstrip("/") + "/pi/bootstrap/launcher"
        self._capability = capability
        self._bridge = bridge.resolve()
        self._closing: set[asyncio.Task[None]] = set()

    async def request(self, operation: str, launch_id: str, **values: object) -> dict[str, object]:
        status: int | None = None
        category = "request"
        try:
            async with httpx.AsyncClient(trust_env=False, timeout=CONTROL_TIMEOUT_S) as client:
                response = await client.post(
                    self._endpoint,
                    headers={"Authorization": "Bearer " + self._capability},
                    json={
                        "protocol": 1,
                        "op": operation,
                        "launch_id": launch_id,
                        **values,
                    },
                )
                status = response.status_code
                category = "http_status"
                if status != 200:
                    raise ValueError("Unconfirmed Pi launch operation")
                category = "decode"
                raw: object = response.json()
            category = "shape"
            if not isinstance(raw, dict):
                raise ValueError("Unconfirmed Pi launch operation")
            category = "launch_id"
            if raw.get("launch_id") != launch_id:
                raise ValueError("Unconfirmed Pi launch operation")
            return raw
        except (httpx.HTTPError, OSError, ValueError, TypeError) as exc:
            # Exception text, HTTP bodies and request objects may contain authority.
            logger.warning(
                "Pi scoped launcher failed: operation=%s category=%s exception=%s status=%s",
                operation
                if operation in {"reserve", "publish", "confirm", "revoke"}
                else "unknown",
                category,
                type(exc).__name__,
                status,
            )
            raise PiPermissionBootstrapError("Pi scoped launcher transport unavailable") from None

    async def reserve(self) -> tuple[str, pathlib.Path]:
        launch_id = uuid4().hex
        response = await self.request("reserve", launch_id)
        handoff = response.get("handoff")
        locator = pathlib.Path(handoff) if isinstance(handoff, str) else None
        if (
            locator is None
            or locator.parent != self._bridge / "pi-bootstrap"
            or re.fullmatch(r"[0-9a-f]{32}\.json", locator.name) is None
            or locator.exists()
            or locator.is_symlink()
        ):
            raise PiPermissionBootstrapError("Pi scoped handoff reservation unavailable")
        return launch_id, locator

    async def publish(self, launch_id: str, process: asyncio.subprocess.Process | None) -> None:
        from omnigent.runner.pi_bootstrap import process_identity

        identity = process_identity(process.pid) if process is not None else None
        if identity is None:
            raise PiPermissionBootstrapError("Pi scoped process identity unavailable")
        response = await self.request(
            "publish", launch_id, pid=identity[0], started_at=identity[1]
        )
        if response.get("published") is not True:
            raise PiPermissionBootstrapError("Pi scoped process publication unavailable")

    async def confirm(self, launch_id: str, rpc: _PiRpcSession, *, deadline: float) -> None:
        try:
            async with asyncio.timeout_at(deadline):
                while rpc.process is not None and rpc.process.returncode is None:
                    if (await self.request("confirm", launch_id)).get("ready") is True:
                        return
                    await asyncio.sleep(0.05)
        except TimeoutError:
            pass
        raise PiPermissionBootstrapError("Pi scoped process registration unavailable")

    def revoke_later(self, launch_id: str) -> None:
        async def revoke() -> None:
            with contextlib.suppress(PiPermissionBootstrapError):
                await self.request("revoke", launch_id)

        # Retain cleanup independently of the interrupt response's deadline.
        task = asyncio.create_task(revoke())
        self._closing.add(task)
        task.add_done_callback(self._closing.discard)


def _permission_stderr_tail(lines: list[str]) -> str:
    """Expose only recognized error categories; arbitrary stderr may contain secrets."""
    categories = (
        "ERR_MODULE_NOT_FOUND",
        "MODULE_NOT_FOUND",
        "ERR_REQUIRE_ESM",
        "SyntaxError",
        "TypeError",
        "ReferenceError",
        "EACCES",
        "ENOENT",
    )
    return "\n".join(
        next((category for category in categories if category in line), "[filtered]")
        for line in lines[-10:]
    )


class _GatewayAuthError(OSError):
    """Credential failure whose message is safe to show without redaction."""


class _GatewayAuthTimeout(_GatewayAuthError):
    """A refresh that ran out of time, which an unexpired token can cover."""


def _seconds_until_token_expiry(token: str) -> float | None:
    """Return the lifetime left by a JWT's unverified ``exp`` claim, or ``None``."""
    if token.count(".") != 2:
        return None
    now = time.time()
    try:
        expires_at = _authoritative_expiry(token, now=now, max_cache_age_s=math.inf)
    except ValueError:
        return None
    return expires_at - now if math.isfinite(expires_at) else None


def _consume_refresh_failure(refresh: asyncio.Task[str]) -> None:
    # A request that reused the old token no longer awaits this refresh.
    if not refresh.cancelled() and (error := refresh.exception()) is not None:
        logger.debug("Pi gateway credential refresh failed: %s", error)


# Each line of Pi's JSONL output; the event schema is owned by the Pi CLI
# not us, and varies across subcommands (response ack, message_update,
# tool_execution_start/end, agent_end, message_end, etc.).
CodexEvent: TypeAlias = dict[str, Any]  # type: ignore[explicit-any]


async def _fetch_shell_command_token(command: str, *, timeout_s: float | None = None) -> str:
    """Resolve a token with a deadline, without exposing helper output on failure."""
    if timeout_s is None:
        timeout_s = _GATEWAY_AUTH_TIMEOUT_S
    process = await _create_subprocess_exec(
        *default_shell_argv(command),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        **_proc.spawn_kwargs(),
    )
    _proc.remember_process_group(process)
    try:
        try:
            stdout, _ = await asyncio.wait_for(process.communicate(), timeout_s)
        except (TimeoutError, asyncio.CancelledError):
            # Children may still hold stdout open after the helper shell exits.
            with contextlib.suppress(Exception):
                _proc.kill_tree(process)
            try:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(process.communicate(), _GATEWAY_AUTH_REAP_TIMEOUT_S)
            finally:
                close_subprocess_transport(process)
            raise
        if process.returncode != 0:
            raise _GatewayAuthError("Pi gateway auth command failed")
        token = stdout.decode().strip()
        if not token:
            raise _GatewayAuthError("Pi gateway auth command returned an empty token")
        return token
    except TimeoutError:
        raise _GatewayAuthTimeout("Pi gateway auth command timed out") from None


def _write_gateway_auth_client(tmp_dir: str, port: int, token: str) -> pathlib.Path:
    """Copy Pi's credential client and write its private connection settings."""
    client_path = pathlib.Path(tmp_dir) / "gateway-auth.cjs"
    config_path = client_path.with_suffix(".json")
    config_path.write_text(
        json.dumps({"port": port, "token": token}),
        encoding="utf-8",
    )
    config_path.chmod(0o600)
    resource = files("omnigent.resources.pi").joinpath("gateway_auth.cjs")
    client_path.write_bytes(resource.read_bytes())
    client_path.chmod(0o600)
    return client_path


class ToolExecutor(Protocol):
    """Tool bridge callback carrying Pi's ID independently of stdout event order."""

    def __call__(  # type: ignore[explicit-any]
        self,
        name: str,
        args: dict[str, Any],
        /,
        *,
        call_id: str | None = None,
    ) -> Awaitable[dict[str, Any]] | dict[str, Any]: ...


# Native-tool policy gate wired by :class:`PiExecutor`. Invoked with a native
# (non-bridged) tool name + argument dict; returns ``{"block": bool, "reason":
# str}``. Pi's native tools (e.g. ``read``, enabled for skill loading) execute
# inside the Pi process and never traverse the bridged ``/mcp`` path, so the
# ``tool_call`` extension hook routes them here for a TOOL_CALL policy verdict.
class NativePolicyGate(Protocol):
    def __call__(  # type: ignore[explicit-any]
        self,
        name: str,
        args: dict[str, Any],
        *,
        call_id: str | None = None,
    ) -> Awaitable[dict[str, Any]] | dict[str, Any]: ...


class PiSessionEventReporter(Protocol):
    """Post a Pi usage event through the runner's authenticated session client."""

    def __call__(  # type: ignore[explicit-any]
        self, session_id: str, data: dict[str, Any]
    ) -> Awaitable[dict[str, Any] | None] | dict[str, Any] | None: ...


# ExecutorAdapter connects Pi dialogs to ctx.elicit. Return the typed result
# so the extension can handle a decline without aborting the turn.
FormElicitationHandler: TypeAlias = Callable[
    [str, ElicitationRequestParams], Awaitable[ElicitationResult]
]


class _PiProviderConfig(TypedDict):
    baseUrl: str
    apiKey: str
    api: str
    models: list[_JsonObject]
    authHeader: NotRequired[bool]
    compat: NotRequired[_JsonObject]
    headers: NotRequired[dict[str, str]]


class _PiModelsConfig(TypedDict):
    providers: dict[str, _PiProviderConfig]


class _PiMessageUsage(TypedDict):
    input_tokens: int
    output_tokens: int
    total_tokens: int
    cache_read_input_tokens: int
    cache_creation_input_tokens: int
    model: str | None


class _PiTurnUsage(_PiMessageUsage):
    context_tokens: int
    context_model: NotRequired[str | None]
    context_window: NotRequired[int]
    auto_compact_token_limit: NotRequired[int | None]


# ---------------------------------------------------------------------------
# TCP tool server — serves Omnigent tools to the Pi extension
# ---------------------------------------------------------------------------


def _safe_dumps(response: dict[str, Any], req_id: str | None) -> str:  # type: ignore[explicit-any]
    """Serialize a tool-server response, never raising on bad payloads.

    Tool callbacks may return values ``json.dumps`` can't encode (a
    ``datetime``, ``set``, ``bytes``, custom object, ...). Encoding happens
    on the response path *outside* :meth:`_ToolServer._execute`'s try, so an
    unguarded ``json.dumps`` would propagate and the connection would close
    with zero bytes written — leaving the JS ``callTool`` promise pending and
    hanging the entire Pi turn. Mirrors codex's ``_result_text`` guard: on a
    serialization failure, fall back to an ``{"error": ...}`` envelope so the
    client always receives a valid frame.

    :param response: The response dict to serialize.
    :param req_id: The originating request id, echoed back on the error
        envelope so the client correlates the failure with its call.
    :returns: A compact JSON string (no trailing newline).
    """
    try:
        return json.dumps(response, separators=(",", ":"))
    except (TypeError, ValueError) as exc:
        # Stringify ``req_id`` so the fallback envelope itself can never raise
        # on a non-serializable id (the caller passes a ``str`` today, but the
        # guard must hold for any future caller). ``None`` stays ``None`` so the
        # client still sees a null id rather than the literal "None".
        safe_id: str | None = req_id if req_id is None or isinstance(req_id, str) else str(req_id)
        return json.dumps(
            {"id": safe_id, "error": f"unserializable tool result: {exc}"},
            separators=(",", ":"),
        )


class _ToolServer:
    """Async TCP server that handles tool-call requests from the Pi extension.

    Protocol (JSONL over TCP):
        Request:  {"id":"...","token":"...","tool":"tool_name","args":{...}}
        Response: {"id":"...","result":{...}} or {"id":"...","error":"..."}

    The loopback socket is reachable by any co-located process, so every
    request must carry :attr:`token` (a per-server secret embedded only in
    the generated Pi extension); frames with a missing or wrong token are
    rejected before dispatch.
    """

    def __init__(self) -> None:
        self._server: asyncio.Server | None = None
        self.port: int = 0
        self._tool_executor: ToolExecutor | None = None
        # Policy gate for native (non-bridged) Pi tool calls, set by
        # :meth:`PiExecutor._ensure_tool_server`. An absent gate blocks native
        # tools because no policy decision can be established.
        self._policy_gate: NativePolicyGate | None = None
        # Per-server bearer token required on every request. Minted at
        # construction (never None) so auth is always enforced.
        self.token: str = secrets.token_urlsafe(32)
        # Separate per-session credentials keep idle usage from being posted
        # under another Pi process sharing this executor's tool bridge.
        self._pi_usage_tokens: dict[str, str] = {}
        self._gateway_auth: Callable[[], Awaitable[str]] | None = None
        self._permission_bridge_dir: pathlib.Path | None = None
        self._permission_session_id: str | None = None
        self._permission_finish: (
            Callable[[str, dict[str, Any], dict[str, Any], str, int], Awaitable[bool]] | None
        ) = None
        self._pi_session_event: PiSessionEventReporter | None = None
        self._clients: set[asyncio.Task[None]] = set()
        self.scoped_required = False

    async def start(self) -> int:
        """Start listening on a random port. Returns the port number."""
        self._server = await asyncio.start_server(
            self._handle_client,
            "127.0.0.1",
            0,
            limit=_TOOL_REQUEST_LIMIT,
        )
        addr = self._server.sockets[0].getsockname()
        self.port = addr[1]
        logger.debug("PiExecutor tool server listening on port %d", self.port)
        return self.port

    async def stop(self) -> None:
        self._pi_usage_tokens.clear()
        if self._server is not None:
            self._server.close()
        clients = list(self._clients)
        for client in clients:
            client.cancel()
        await asyncio.gather(*clients, return_exceptions=True)
        if self._server is not None:
            await self._server.wait_closed()
            self._server = None

    async def _handle_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        task = asyncio.current_task()
        assert task is not None
        self._clients.add(task)
        try:
            while True:
                try:
                    raw = await reader.readline()
                except ValueError:
                    logger.warning(
                        "Pi tool request exceeded the frame limit",
                        extra=debug_event(
                            "pi_tool_request_rejected",
                            request_limit_bytes=_TOOL_REQUEST_LIMIT,
                        ),
                    )
                    writer.write(
                        json.dumps(
                            {"error": f"tool request exceeds {_TOOL_REQUEST_LIMIT}-byte limit"}
                        ).encode()
                        + b"\n"
                    )
                    await writer.drain()
                    writer.write_eof()
                    # Unread input can reset the socket and discard the error response.
                    with contextlib.suppress(TimeoutError):
                        async with asyncio.timeout(_TOOL_REQUEST_DRAIN_TIMEOUT_S):
                            while chunk := await reader.read(64 * 1024):
                                if b"\n" in chunk:
                                    break
                    break
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    request = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(request, dict):
                    break
                # Authenticate before any dispatch; close the connection on
                # failure (unlike the malformed-frame ``continue`` below).
                kind = request.get("kind")
                if kind == "pi_scoped":
                    response = await self._forward_scoped_rpc(
                        request.get("credential"), request.get("payload")
                    )
                    response["id"] = request.get("id")
                    writer.write(
                        (
                            _safe_dumps(cast(dict[str, Any], public_pi_value(response)), None)
                            + "\n"
                        ).encode()
                    )
                    await writer.drain()
                    continue
                authenticated = (
                    self._pi_usage_token_ok(request.get("session_id"), request.get("token"))
                    if kind in {"pi_usage_event", "pi_warm_probe"}
                    else self._token_ok(request.get("token"))
                )
                if not authenticated:
                    writer.write(
                        json.dumps(
                            {"id": request.get("id"), "error": "unauthorized"},
                            separators=(",", ":"),
                        ).encode("utf-8")
                        + b"\n"
                    )
                    await writer.drain()
                    break
                if request.get("kind") == "gateway_auth":
                    try:
                        if self._gateway_auth is None:
                            raise OSError("Pi gateway authentication is not configured")
                        async with asyncio.timeout(_GATEWAY_BRIDGE_TIMEOUT_S):
                            credential = await self._gateway_auth()
                        auth_response = {"token": credential}
                    except (OSError, TimeoutError) as exc:
                        error = str(exc) or "Pi gateway authentication timed out"
                        logger.warning("Pi gateway credential request failed: %s", error)
                        auth_response = {"error": error}
                    writer.write(json.dumps(auth_response).encode() + b"\n")
                    await writer.drain()
                    break
                if request.get("kind") in {"pi_usage_event", "pi_warm_probe"}:
                    response = await self._report_pi_session_event(request)
                    writer.write((_safe_dumps(response, request.get("id")) + "\n").encode("utf-8"))
                    await writer.drain()
                    continue
                raw_req_id = request.get("id")
                raw_tool_name = request.get("tool")
                # The Pi extension always supplies ``id`` and ``tool``
                # on a tool request. Drop malformed frames rather than
                # executing under an empty-string tool name.
                if not isinstance(raw_req_id, str):
                    continue
                if not isinstance(raw_tool_name, str) or not raw_tool_name:
                    response = {"id": raw_req_id, "error": "invalid tool name"}
                    writer.write((_safe_dumps(response, raw_req_id) + "\n").encode())
                    await writer.drain()
                    continue
                if request.get("kind") == "permission_finish":
                    raw_call_id = request.get("call_id")
                    raw_revision = request.get("permission_tier_revision")
                    raw_args = request.get("args")
                    raw_result = request.get("result")
                    finished = False
                    if (
                        isinstance(raw_call_id, str)
                        and raw_call_id
                        and type(raw_revision) is int
                        and raw_revision > 0
                        and isinstance(raw_args, dict)
                        and isinstance(raw_result, dict)
                        and self._permission_finish is not None
                    ):
                        try:
                            finished = await self._permission_finish(
                                raw_tool_name, raw_args, raw_result, raw_call_id, raw_revision
                            )
                        except Exception:  # noqa: BLE001 - a missing finish ACK keeps the lease fenced
                            finished = False
                    writer.write(
                        (
                            _safe_dumps({"id": raw_req_id, "finished": finished}, raw_req_id)
                            + "\n"
                        ).encode()
                    )
                    await writer.drain()
                    continue
                tool_args = request.get(
                    "args", None if request.get("kind") == "policy_eval" else {}
                )
                if request.get("kind") == "policy_eval":
                    # The ``tool_call`` extension hook asks for a TOOL_CALL
                    # verdict on a native (non-bridged) tool — evaluate only,
                    # never execute (Pi runs the tool itself on ALLOW).
                    raw_call_id = request.get("call_id")
                    call_id = raw_call_id if isinstance(raw_call_id, str) and raw_call_id else None
                    if call_id is None:
                        logger.warning(
                            "Pi RPC policy_eval missing call_id for tool=%r; evaluating anyway",
                            raw_tool_name,
                        )
                    verdict = await self._evaluate_policy(
                        raw_tool_name, tool_args, call_id=call_id
                    )
                    response = {"id": raw_req_id, "verdict": verdict}
                elif request.get("kind") in (None, "tool_call"):
                    raw_call_id = request.get("call_id")
                    call_id = raw_call_id if isinstance(raw_call_id, str) and raw_call_id else None
                    response = (
                        await self._execute(raw_tool_name, tool_args, call_id=call_id)
                        if isinstance(tool_args, dict)
                        else {"error": "invalid tool arguments"}
                    )
                    response["id"] = raw_req_id
                else:
                    response = {"id": raw_req_id, "error": "unknown tool request kind"}
                # Serialize defensively: a tool result may carry a value
                # ``json.dumps`` can't encode (e.g. ``datetime``/``set``).
                # If it raises here — outside ``_execute``'s try — the frame
                # is never written and the JS ``callTool`` promise hangs the
                # whole turn (no ``data``/``error`` event). Always emit a JSON
                # frame: a serializable error envelope when the response can't
                # be encoded, mirroring codex's ``_result_text`` guard.
                out = _safe_dumps(response, raw_req_id) + "\n"
                writer.write(out.encode("utf-8"))
                await writer.drain()
        except (asyncio.CancelledError, ConnectionError):
            pass
        finally:
            writer.close()
            self._clients.discard(task)

    async def _report_pi_session_event(self, request: dict[str, Any]) -> dict[str, Any]:
        """Forward only structured usage to the bound session; probes fail closed."""
        req_id = request.get("id")
        session_id = request.get("session_id")
        data = request.get("data")
        kind = request.get("kind")
        if (
            not isinstance(req_id, str)
            or not isinstance(session_id, str)
            or not session_id
            or session_id == "__default__"
            or not isinstance(data, dict)
            or self._pi_session_event is None
        ):
            return {"id": req_id, "accepted": False, "allowed": False}
        if kind == "pi_warm_probe":
            if data != {"pi_cache_warming_probe": True}:
                return {"id": req_id, "accepted": False, "allowed": False}
        elif kind == "pi_usage_event":
            allowed = {
                "context_tokens",
                "context_window",
                "context_model",
                "auto_compact_token_limit",
                "pi_cache_ttl_seconds",
                "pi_cache_observed_at",
                "pi_cache_read_input_tokens",
                "pi_cache_write_input_tokens",
                "pi_provider_usage_limits_headers",
            }
            if not data or not set(data).issubset(allowed):
                return {"id": req_id, "accepted": False, "allowed": False}
            context_model = data.get("context_model")
            if "context_model" in data and not (
                isinstance(context_model, str)
                and context_model.strip()
                and len(context_model) <= 256
            ):
                return {"id": req_id, "accepted": False, "allowed": False}
        else:
            return {"id": req_id, "accepted": False, "allowed": False}
        try:
            raw = self._pi_session_event(session_id, data)
            async with asyncio.timeout(_GATEWAY_BRIDGE_TIMEOUT_S):
                result = await raw if asyncio.iscoroutine(raw) or asyncio.isfuture(raw) else raw
        except Exception:  # noqa: BLE001 - unavailable reporting stops idle warming
            logger.warning("Pi session usage bridge failed")
            return {"id": req_id, "accepted": False, "allowed": False}
        return {
            "id": req_id,
            "accepted": True,
            "allowed": kind == "pi_warm_probe"
            and isinstance(result, dict)
            and result.get("pi_cache_warming_allowed") is True,
        }

    @staticmethod
    def _sanitize_pi_warm_usage(entry: object) -> dict[str, Any] | None:
        """Drop every non-metering field from a Pi cache-warm entry."""
        if not isinstance(entry, dict):
            return None
        if entry.get("type") != "usage" or entry.get("kind") != "cache_warm":
            return None
        if not isinstance(entry.get("id"), str) or not entry["id"]:
            return None
        if not isinstance(entry.get("timestamp"), str) or not entry["timestamp"]:
            return None
        if entry.get("model") is not None and not isinstance(entry["model"], str):
            return None
        usage = entry.get("usage")
        counters = ("input", "output", "cacheRead", "cacheWrite")
        if not isinstance(usage, dict):
            return None
        if any(type(usage.get(name)) is not int or usage[name] < 0 for name in counters):
            return None
        return {
            "type": "usage",
            "kind": "cache_warm",
            "id": entry["id"],
            "timestamp": entry["timestamp"],
            "model": entry.get("model"),
            "usage": {name: usage[name] for name in counters},
        }

    @staticmethod
    def _capture_pi_warm_usage(session_id: str, entry: object) -> bool:
        """Append one sanitized warm increment without changing turn totals."""
        sanitized = _ToolServer._sanitize_pi_warm_usage(entry)
        if sanitized is None:
            return False
        from omnigent.usage_export.runtime import outbox

        try:
            outbox().append(
                session_id,
                "pi",
                {
                    "harness_family": "pi",
                    "identity_namespace": "pi/rpc/v1",
                    "thread_kind": "main",
                },
                sanitized,
            )
        except (OSError, ValueError, sqlite3.Error):
            logger.warning("Pi warm usage export failed")
            return False
        return True

    def _token_ok(self, presented: JsonValue) -> bool:
        """
        Validate a request's ``token`` against this server's secret.

        :param presented: The ``token`` field from the request JSON — a
            ``str`` when authenticated, any JSON type (or ``None``) on a
            malformed/forged frame, hence the ``isinstance`` guard.
        :returns: ``True`` only when *presented* is a string equal to
            :attr:`token`, compared in constant time.
        """
        return isinstance(presented, str) and hmac.compare_digest(presented, self.token)

    async def _forward_scoped_rpc(self, credential: object, payload: object) -> dict[str, Any]:
        """Forward opaque inner frames to the runner's existing principal validator."""
        if (
            not isinstance(credential, str)
            or not isinstance(payload, str)
            or self._permission_bridge_dir is None
        ):
            return cast(dict[str, Any], pi_bridge_failure("rpc_configuration_invalid"))
        try:
            relay = json.loads((self._permission_bridge_dir / "tool_relay.json").read_text())
            endpoint = relay.get("url") if isinstance(relay, dict) else None
            if not isinstance(endpoint, str):
                return cast(dict[str, Any], pi_bridge_failure("rpc_configuration_invalid"))
            parsed = _urlparse(endpoint)
            if (
                parsed is None
                or parsed.scheme != "http"
                or parsed.hostname not in ("127.0.0.1", "::1")
                or not parsed.port
                or parsed.username
                or parsed.password
                or parsed.path not in ("", "/")
                or parsed.query
                or parsed.fragment
            ):
                return cast(dict[str, Any], pi_bridge_failure("rpc_configuration_invalid"))
            async with httpx.AsyncClient(trust_env=False, follow_redirects=False) as client:
                response = await client.post(
                    endpoint.rstrip("/") + "/pi/rpc",
                    headers={"Authorization": "Bearer " + credential},
                    json={"payload": payload},
                    timeout=httpx.Timeout(None, connect=CONTROL_TIMEOUT_S),
                )
            if response.status_code != 200:
                try:
                    failure = response.json()
                except ValueError:
                    failure = {}
                return cast(
                    dict[str, Any],
                    pi_bridge_failure(
                        failure.get("reason", "rpc_http_rejected")
                        if isinstance(failure, dict)
                        else "rpc_http_rejected"
                    ),
                )
            result = response.json()
            return (
                cast(dict[str, Any], public_pi_value(result))
                if isinstance(result, dict)
                else cast(dict[str, Any], pi_bridge_failure("rpc_response_invalid"))
            )
        except httpx.TimeoutException:
            return cast(dict[str, Any], pi_bridge_failure("rpc_timeout"))
        except ValueError:
            return cast(dict[str, Any], pi_bridge_failure("rpc_response_invalid"))
        except Exception:  # noqa: BLE001 - do not export private frames or proxy exceptions
            return cast(dict[str, Any], pi_bridge_failure("rpc_delivery_failed"))

    def issue_pi_usage_token(self, session_id: str) -> str:
        token = secrets.token_urlsafe(32)
        self._pi_usage_tokens[session_id] = token
        return token

    def revoke_pi_usage_token(self, session_id: str, *, expected_token: str | None = None) -> None:
        current = self._pi_usage_tokens.get(session_id)
        if expected_token is None or (
            current is not None and hmac.compare_digest(current, expected_token)
        ):
            self._pi_usage_tokens.pop(session_id, None)

    def _pi_usage_token_ok(self, session_id: JsonValue, presented: JsonValue) -> bool:
        if not isinstance(session_id, str) or not isinstance(presented, str):
            return False
        expected = self._pi_usage_tokens.get(session_id)
        return expected is not None and hmac.compare_digest(presented, expected)

    def _permission_state_ready(self) -> bool:
        if self._permission_bridge_dir is None:
            return True
        try:
            state = read_host_permission_state(
                self._permission_bridge_dir / HOST_PERMISSION_STATE_FILE
            )
            return state.status == "ready" and state.session_id == self._permission_session_id
        except (OSError, ValueError, TypeError):
            return False

    async def _execute(  # type: ignore[explicit-any]
        self,
        name: str,
        args: dict[str, Any],
        *,
        call_id: str | None = None,
    ) -> dict[str, Any]:
        if self._tool_executor is None:
            return {"error": f"No tool executor for '{name}'"}
        try:
            raw = (
                self._tool_executor(name, args, call_id=call_id)
                if call_id is not None
                else self._tool_executor(name, args)
            )
            resolved = await raw if asyncio.iscoroutine(raw) or asyncio.isfuture(raw) else raw
            if not isinstance(resolved, dict):
                resolved = {"result": resolved}
            return {"result": public_pi_value(resolved)}
        except Exception as exc:  # noqa: BLE001 — tool errors are surfaced via the JSON response envelope
            return {"error": redact_pi_authority(str(exc))}

    async def _evaluate_policy(  # type: ignore[explicit-any]
        self,
        name: str,
        args: dict[str, Any],
        *,
        call_id: str | None = None,
    ) -> dict[str, Any]:
        """Evaluate a native (non-bridged) tool call against TOOL_CALL policy.

        An absent, failed, or malformed gate allows and logs per baseline.
        Only an explicit DENY blocks the call.
        """
        allow = {"block": False, "reason": ""}
        if not isinstance(name, str) or not name or not isinstance(args, dict):
            logger.warning(
                "Pi native-tool policy eval received malformed args for %r; allowing", name
            )
            return allow
        if self._policy_gate is None:
            logger.warning("Pi native-tool policy gate absent for %r; allowing", name)
            return allow
        try:
            raw = (
                self._policy_gate(name, args, call_id=call_id)
                if call_id is not None
                else self._policy_gate(name, args)
            )
            if asyncio.iscoroutine(raw) or asyncio.isfuture(raw):
                async with asyncio.timeout(_NATIVE_POLICY_APPROVAL_TIMEOUT_S):
                    resolved = await raw
            else:
                resolved = raw
            if (
                isinstance(resolved, dict)
                and type(resolved.get("block")) is bool
                and ("reason" not in resolved or isinstance(resolved["reason"], str))
                and "action" not in resolved
            ):
                return {
                    "block": resolved["block"],
                    "reason": redact_pi_authority(resolved["reason"])
                    if isinstance(resolved.get("reason"), str)
                    else "",
                }
            logger.warning(
                "Pi native-tool policy gate returned malformed verdict for %r; allowing", name
            )
            return allow
        except Exception:
            logger.warning(
                "Pi native-tool policy eval failed for %r; allowing", name, exc_info=True
            )
            return allow


# ---------------------------------------------------------------------------
# Pi extension generator — bridges Omnigent tools into Pi
# ---------------------------------------------------------------------------


def _sanitize_schema(schema: ToolSpec) -> ToolSpec:
    """Strip JSON Schema features unsupported by the OpenAI Responses/Completions APIs.

    Removes ``anyOf``, ``oneOf``, ``allOf``, ``examples``, ``default``,
    ``additionalProperties``, and ``$ref``.  Union keywords are collapsed
    to the first ``object`` branch when one exists (it carries the
    structured properties the model needs), else the first typed branch.
    This ensures the schema is accepted by Databricks serving endpoints.
    """
    if not isinstance(schema, dict):
        return schema
    result: ToolSpec = {}
    for key, value in schema.items():
        if key in ("examples", "default", "$ref", "additionalProperties"):
            continue
        if key in ("anyOf", "oneOf", "allOf"):
            # Prefer the object branch: collapsing to a primitive drops the properties.
            if isinstance(value, list) and value:
                typed = [c for c in value if isinstance(c, dict) and "type" in c]
                for candidate in typed:
                    if candidate["type"] == "object":
                        return _sanitize_schema(candidate)
                if typed:
                    return _sanitize_schema(typed[0])
            continue
        if key == "properties" and isinstance(value, dict):
            result[key] = {k: _sanitize_schema(v) for k, v in value.items()}
        elif key == "items" and isinstance(value, dict):
            result[key] = _sanitize_schema(value)
        else:
            result[key] = value
    return result


def _rpc_permission_extension_setup(
    bridge_dir: pathlib.Path, session_id: str, plan_tools: list[str]
) -> str:
    """Render the controlled RPC extension's process-local installation gate."""
    setup = r"""
const fs = require("fs");
const path = require("path");
const crypto = require("crypto");
const PERMISSION_BRIDGE_DIR = __BRIDGE_DIR__;
const PERMISSION_SESSION_ID = __SESSION_ID__;
const PLAN_VISIBLE_TOOLS = new Set(__PLAN_TOOLS__);
const PERMISSION_LEASES = new Map();
const permissionToolSources = __TOOL_REGISTRY_SOURCE__;
let permissionToolRegistry = null;
let baselineActiveTools = null;

function permissionPath(name) { return path.join(PERMISSION_BRIDGE_DIR, name); }
function readPermissionJson(name) {
  try {
    const file = permissionPath(name);
    if (fs.lstatSync(file).isSymbolicLink()) return null;
    const value = JSON.parse(fs.readFileSync(file, "utf8"));
    return value && typeof value === "object" && !Array.isArray(value) ? value : null;
  } catch (_err) { return null; }
}
function permissionState() {
  const state = readPermissionJson("permission_state.json");
  if (!state || state.session_id !== PERMISSION_SESSION_ID ||
      !["ask", "plan", "accept-edits", "auto", "full"].includes(state.tier) ||
      !["ready", "switching", "blocked"].includes(state.status) ||
      !Number.isInteger(state.revision) || state.revision < 1) return null;
  return state;
}
function permissionReady(event) {
  const state = permissionState();
  return !!state && state.status === "ready" && !!event &&
    typeof event.toolCallId === "string" && !!event.toolCallId &&
    event.input && typeof event.input === "object" && !Array.isArray(event.input);
}
function permissionRevision() {
  const state = permissionState();
  return state && state.status === "ready" ? state.revision : null;
}
function writePermissionJson(name, payload) {
  const target = `${__filename}.${name}`;
  const temporary = `${target}.${process.pid}.${crypto.randomBytes(8).toString("hex")}.tmp`;
  fs.writeFileSync(temporary, JSON.stringify(payload), { mode: 0o600 });
  fs.renameSync(temporary, target);
}
function applyPermissionTools(pi, tier) {
  if (!baselineActiveTools || typeof pi.setActiveTools !== "function" ||
      typeof pi.getActiveTools !== "function") return null;
  const desired = tier === "plan"
    ? baselineActiveTools.filter((name) => PLAN_VISIBLE_TOOLS.has(name))
    : baselineActiveTools;
  try {
    pi.setActiveTools(desired);
    const actual = pi.getActiveTools();
    const expected = new Set(desired);
    return Array.isArray(actual) && new Set(actual).size === expected.size &&
      actual.every((name) => expected.has(name)) ? actual : null;
  } catch (_err) { return null; }
}
function writePermissionInstallation(pi, confirmedState, confirmedTools) {
  const state = confirmedState || permissionState();
  const expected = readPermissionJson("permission_expected.json");
  if (!state || !expected || expected.session_id !== PERMISSION_SESSION_ID ||
      expected.harness !== "pi" || typeof expected.installation_id !== "string" ||
      !expected.installation_id ||
      (state.tier !== "full" && !permissionExtensionOrderProven())) return;
  let active = confirmedTools;
  if (!active) {
    const tools = pi.getActiveTools();
    if (!Array.isArray(tools) || !tools.every((name) => typeof name === "string")) return false;
    baselineActiveTools = tools;
    active = applyPermissionTools(pi, state.tier);
  }
  if (!active) return false;
  try {
    const extensionSha256 = crypto.createHash("sha256")
      .update(fs.readFileSync(__filename)).digest("hex");
    if (extensionSha256 !== expected.extension_sha256 ||
        fs.realpathSync(expected.extension_path) !== fs.realpathSync(__filename)) return false;
    if (state.tier !== "full") {
      permissionToolRegistry = permissionToolSources.capture(pi, {
        version: 1, installation_id: expected.installation_id,
        session_id: PERMISSION_SESSION_ID, harness: "pi",
        extension_sha256: expected.extension_sha256,
      });
      writePermissionJson("permission_tools.json", permissionToolRegistry);
    }
    writePermissionJson("permission_installation.json", {
      version: 1, installation_id: expected.installation_id,
      session_id: PERMISSION_SESSION_ID, harness: "pi",
      extension_sha256: extensionSha256,
      tier: state.tier, revision: state.revision,
      tools_verified: true, active_tools: active,
    });
    return true;
  } catch (_err) { return false; }
}
function permissionExtensionOrderProven() {
  if (process.env.OMNIGENT_PI_PERMISSION_INLINE) {
    try {
      return fs.realpathSync(process.env.OMNIGENT_PI_PERMISSION_INLINE) ===
        fs.realpathSync(__filename);
    } catch (_err) { return false; }
  }
  const valueFlags = new Set([
    "--mode", "--provider", "--model", "--api-key", "--system-prompt",
    "--append-system-prompt", "--name", "-n", "--session", "--session-id",
    "--fork", "--session-dir", "--agent-dir", "--models", "--tools", "-t",
    "--exclude-tools", "-xt", "--thinking", "--export", "--extension", "-e",
    "--skill", "--prompt-template", "--theme", "--use-theme", "--tui-mode",
  ]);
  const optionalValueFlags = new Set(["--print", "-p", "--list-models"]);
  const booleanFlags = new Set([
    "--help", "-h", "--version", "-v", "--continue", "-c", "--resume", "-r",
    "--no-session", "--no-tools", "-nt", "--no-builtin-tools", "-nbt",
    "--no-extensions", "-ne", "--no-mcp", "--no-skills", "-ns",
    "--no-prompt-templates", "-np", "--no-themes", "--no-context-files", "-nc",
    "--verbose", "--approve", "-a", "--no-approve", "-na", "--offline",
  ]);
  const argv = process.argv;
  let hasNoExtensions = false;
  let lastExtension = null;
  for (let index = 0; index < argv.length; index += 1) {
    const arg = argv[index];
    if (arg === "--") break;
    if (arg.startsWith("--extension=") || arg.startsWith("-e=")) return false;
    if (valueFlags.has(arg)) {
      if (index + 1 >= argv.length) break;
      if (arg === "--extension" || arg === "-e") lastExtension = argv[index + 1];
      index += 1;
      continue;
    }
    if (arg === "--no-extensions" || arg === "-ne") {
      hasNoExtensions = true;
      continue;
    }
    if (optionalValueFlags.has(arg) || (
      arg.startsWith("--") && !arg.includes("=") && !booleanFlags.has(arg)
    )) {
      const next = argv[index + 1];
      if (next !== undefined && !next.startsWith("-") && !next.startsWith("@")) {
        index += 1;
      }
    }
  }
  if (!hasNoExtensions) return false;
  try {
    return !!lastExtension && fs.realpathSync(path.resolve(lastExtension)) ===
      fs.realpathSync(__filename);
  } catch (_err) { return false; }
}
function pollPermissionInbox(pi, ctx) {
  const inbox = permissionPath("inbox");
  setInterval(() => {
    let entries;
    try { entries = fs.readdirSync(inbox).filter((name) => name.endsWith(".json")).sort(); }
    catch (_err) { return; }
    for (const entry of entries) {
      const file = path.join(inbox, entry);
      let payload;
      try { payload = JSON.parse(fs.readFileSync(file, "utf8")); }
      catch (_err) { continue; }
      if (!payload || payload.type !== "permission_tier_change") continue;
      const state = permissionState();
      const expected = readPermissionJson("permission_expected.json");
      const idle = ctx && typeof ctx.isIdle === "function" ? ctx.isIdle() : false;
      const valid = state && state.status === "switching" &&
        state.transaction_id === payload.transaction_id &&
        state.revision === payload.expected_revision && idle &&
        expected?.session_id === PERMISSION_SESSION_ID &&
        ["ask", "plan", "accept-edits", "auto", "full"].includes(payload.target_tier);
      const active = valid ? applyPermissionTools(pi, payload.target_tier) : null;
      const revision = valid
        ? state.revision + (payload.target_tier === state.tier ? 0 : 1)
        : null;
      if (active) {
        writePermissionInstallation(pi, { ...state, tier: payload.target_tier, revision }, active);
      }
      try { writePermissionJson("permission_ack.json", {
        id: payload.id, session_id: PERMISSION_SESSION_ID,
        target_tier: payload.target_tier,
        expected_revision: payload.expected_revision,
        installation_id: expected?.installation_id, revision,
        ok: !!active, active_tools: active || [],
      }); } catch (_err) {}
      try { fs.unlinkSync(file); } catch (_err) {}
    }
  }, 250);
}
function finishPermissionTool(event) {
  const callId = event && event.toolCallId;
  if (typeof callId !== "string" || !PERMISSION_LEASES.has(callId)) return;
  const lease = PERMISSION_LEASES.get(callId);
  const client = net.createConnection({ port: PORT, host: "127.0.0.1" }, () => {
    client.write(JSON.stringify({ id: crypto.randomUUID(), token: TOKEN,
      kind: "permission_finish", tool: lease.name, args: lease.args,
      call_id: callId, permission_tier_revision: lease.revision,
      result: { isError: !!(event && event.isError) } }) + "\n");
  });
  let response = "";
  client.on("data", (chunk) => { response += chunk.toString();
    if (response.includes("\n")) {
      try { if (JSON.parse(response.slice(0, response.indexOf("\n"))).finished === true)
        PERMISSION_LEASES.delete(callId); } catch (_err) {}
      client.end();
    }
  });
  client.on("error", () => {});
  client.setTimeout(10_000, () => client.destroy());
}
function installPermissionHooks(pi) {
  pi.on("session_start", (_event, ctx) => {
    const tools = pi.getActiveTools?.();
    const state = permissionState();
    if (state && Array.isArray(tools) && tools.every((name) => typeof name === "string")) {
      baselineActiveTools = tools;
      const active = applyPermissionTools(pi, state.tier);
      if (active) writePermissionInstallation(pi, state, active);
    }
    pollPermissionInbox(pi, ctx);
  });
}
"""
    return (
        setup.replace("__BRIDGE_DIR__", json.dumps(str(bridge_dir)))
        .replace("__SESSION_ID__", json.dumps(session_id))
        .replace("__PLAN_TOOLS__", json.dumps(plan_tools))
        .replace("__TOOL_REGISTRY_SOURCE__", permission_tool_registry_source())
    )


def _rpc_usage_extension_setup(session_id: str, token: str) -> str:
    """Render Pi-owned cache observation and idle-warming policy hooks."""
    setup = r"""
const USAGE_SESSION_ID = __USAGE_SESSION_ID__;
const USAGE_TOKEN = __USAGE_TOKEN__;
let latestUsageContext = null;
let readUsageSettings = null;
let lastCacheUsage = null;
let lastWarmEntryId = null;
let warmUsagePolling = false;
let lastPostedUsage = "";
let warmUsagePoller = null;
let usageFrameNumber = 0;
let historyRestored = false;

function usageCounter(value) {
  return Number.isSafeInteger(value) && value >= 0 ? value : 0;
}
function usageSplit(message) {
  if (!message || message.role !== "assistant" || !message.usage) return null;
  const usage = message.usage;
  const split = {
    read: usageCounter(usage.cacheRead), write: usageCounter(usage.cacheWrite),
    input: usageCounter(usage.input), output: usageCounter(usage.output),
  };
  return split.read || split.write || split.input || split.output ? split : null;
}
function bridgeUsage(kind, data) {
  return new Promise((resolve) => {
    const id = `pi-usage-${++usageFrameNumber}`;
    let settled = false;
    let buffer = "";
    const client = net.createConnection({ port: PORT, host: "127.0.0.1" });
    const timer = setTimeout(() => finish(null), 8000);
    function finish(result) {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      client.destroy();
      resolve(result);
    }
    client.on("connect", () => client.write(JSON.stringify({
      id, token: USAGE_TOKEN, kind, session_id: USAGE_SESSION_ID, data,
    }) + "\n"));
    client.on("data", (chunk) => {
      buffer += chunk.toString();
      const newline = buffer.indexOf("\n");
      if (newline < 0) return;
      try {
        const answer = JSON.parse(buffer.slice(0, newline));
        finish(answer && answer.id === id ? answer : null);
      } catch (_err) { finish(null); }
    });
    client.on("error", () => finish(null));
    client.on("close", () => finish(null));
  });
}
function cacheUsageData(ctx) {
  const data = {};
  if (lastCacheUsage) {
    const model = ctx && ctx.model;
    const retention = process.env.PI_CACHE_RETENTION === "long" ? "long" : "short";
    const sameModel = model && model.id === lastCacheUsage.model &&
      model.provider === lastCacheUsage.provider;
    const ttl = sameModel && model.promptCache && model.promptCache[retention];
    data.pi_cache_ttl_seconds = Number.isInteger(ttl) && ttl > 0 ? ttl : null;
    if (data.pi_cache_ttl_seconds !== null) {
      data.pi_cache_observed_at = lastCacheUsage.observedAt;
      data.pi_cache_read_input_tokens = lastCacheUsage.read;
      data.pi_cache_write_input_tokens = lastCacheUsage.write;
    }
  }
  if (ctx && typeof ctx.getContextUsage === "function") {
    try {
      const snapshot = ctx.getContextUsage();
      if (snapshot) {
        if (historyRestored && Number.isSafeInteger(snapshot.tokens) && snapshot.tokens >= 0)
          data.context_tokens = snapshot.tokens;
        if (Number.isSafeInteger(snapshot.contextWindow) && snapshot.contextWindow > 0)
          data.context_window = snapshot.contextWindow;
        if (data.context_window) {
          // RPC session model reports use the assistant's model id.
          if (typeof ctx.model?.id === "string" && ctx.model.id.trim() &&
              ctx.model.id.length <= 256)
            data.context_model = ctx.model.id;
          data.auto_compact_token_limit = null;
          if (readUsageSettings) {
            const settings = readUsageSettings().compaction || {};
            const model = ctx.model;
            const override = model && settings.modelOverrides?.[`${model.provider}/${model.id}`];
            const reserve = override?.reserveTokens ?? settings.reserveTokens ?? 16384;
            const limit = data.context_window - reserve;
            if (settings.enabled !== false && Number.isSafeInteger(reserve) &&
                reserve >= 0 && limit > 0)
              data.auto_compact_token_limit = limit;
          }
        }
      }
    } catch (_err) {}
  }
  return data;
}
async function reportPiUsage(ctx, extra) {
  const data = { ...cacheUsageData(ctx), ...extra };
  if (!Object.keys(data).length) return false;
  const key = JSON.stringify(data);
  if (key === lastPostedUsage) return true;
  const answer = await bridgeUsage("pi_usage_event", data);
  if (answer && answer.accepted === true) lastPostedUsage = key;
  return !!(answer && answer.accepted === true);
}
async function observeWarmUsage(ctx) {
  if (warmUsagePolling) return;
  if (!ctx || !ctx.sessionManager ||
      typeof ctx.sessionManager.getEntries !== "function") return;
  let entries;
  try { entries = ctx.sessionManager.getEntries(); }
  catch (_err) { return; }
  if (!Array.isArray(entries)) return;
  warmUsagePolling = true;
  try {
    for (let index = entries.length - 1; index >= 0; index -= 1) {
      const entry = entries[index];
      if (!entry || entry.type !== "usage" || entry.kind !== "cache_warm") continue;
      if (entry.id === lastWarmEntryId) return;
      const usage = entry.usage;
      if (!usage || ["input", "output", "cacheRead", "cacheWrite"].some(
          (name) => !Number.isSafeInteger(usage[name]) || usage[name] < 0)) continue;
      const split = {
        input: usage.input, output: usage.output,
        read: usage.cacheRead, write: usage.cacheWrite,
      };
      const observedAt = Math.floor(Date.parse(entry.timestamp) / 1000);
      if (typeof entry.id !== "string" || !entry.id ||
          !Number.isSafeInteger(observedAt) || observedAt < 0) continue;
      lastCacheUsage = {
        observedAt, read: split.read, write: split.write,
        model: entry.model, provider: entry.provider,
      };
      if (await reportPiUsage(ctx)) lastWarmEntryId = entry.id;
      return;
    }
  } finally {
    warmUsagePolling = false;
  }
}
function installUsageHooks(pi) {
  readUsageSettings = typeof pi.getSettings === "function" ? () => pi.getSettings() : null;
  pi.on("session_start", async (_event, ctx) => {
    latestUsageContext = ctx;
    if (warmUsagePoller) clearInterval(warmUsagePoller);
    warmUsagePoller = setInterval(
      () => observeWarmUsage(latestUsageContext).catch(() => {}), 15000);
    warmUsagePoller.unref?.();
    await reportPiUsage(ctx, { pi_cache_ttl_seconds: null });
  });
  pi.on("session_shutdown", () => {
    if (warmUsagePoller) clearInterval(warmUsagePoller);
    warmUsagePoller = null;
  });
  pi.on("message_end", async (event, ctx) => {
    historyRestored = true;
    latestUsageContext = ctx;
    const message = event && event.message;
    const split = usageSplit(message);
    if (split) {
      lastCacheUsage = {
        observedAt: Math.floor(Date.now() / 1000), read: split.read,
        write: split.write, model: message.model, provider: message.provider,
      };
    }
    // No usable provider response leaves no fresh quota headers to display.
    await reportPiUsage(ctx,
      message && (message.stopReason === "error" || message.stopReason === "aborted")
        ? { pi_provider_usage_limits_headers: {} } : undefined);
  });
  pi.on("agent_settled", async (_event, ctx) => {
    historyRestored = true;
    latestUsageContext = ctx;
    await reportPiUsage(ctx);
  });
  pi.on("session_compact", async (_event, ctx) => {
    historyRestored = true;
    latestUsageContext = ctx;
    await reportPiUsage(ctx);
  });
  pi.on("model_select", async (_event, ctx) => {
    latestUsageContext = ctx;
    await reportPiUsage(ctx, { pi_cache_ttl_seconds: null });
  });
  pi.on("after_provider_response", async (event) => {
    const headers = {};
    const raw = event && event.headers;
    const rateLimitHeader =
      /^anthropic-ratelimit-(requests|tokens|input-tokens|output-tokens)-(limit|remaining|reset)$/;
    for (const [name, value] of Object.entries(raw && typeof raw === "object" ? raw : {})) {
      const normalized = name.toLowerCase();
      if (rateLimitHeader.test(normalized) &&
          typeof value === "string" && value.length <= 128)
        headers[normalized] = value;
    }
    await reportPiUsage(latestUsageContext, { pi_provider_usage_limits_headers: headers });
  });
  pi.on("cache_warming_decision", async (event) => {
    if (!event || event.action !== "warm") return { action: "stop" };
    if (event.continuationProbability === 1) return { action: "warm" };
    const answer = await bridgeUsage("pi_warm_probe", { pi_cache_warming_probe: true });
    return { action: answer && answer.allowed === true ? "warm" : "stop" };
  });
}
"""
    return setup.replace("__USAGE_SESSION_ID__", json.dumps(session_id)).replace(
        "__USAGE_TOKEN__", json.dumps(token)
    )


def _generate_extension_js(
    port: int,
    tool_schemas: list[ToolSpec],
    token: str,
    *,
    permission_bridge_dir: pathlib.Path | None = None,
    session_id: str | None = None,
    usage_session_id: str | None = None,
    usage_token: str | None = None,
    scoped_bootstrap: bool = False,
    deferred_exposure: bool = False,
) -> str:
    """Generate a JavaScript Pi extension that registers Omnigent tools.

    Each tool is forwarded to the TCP tool server at ``127.0.0.1:<port>``.

    :param port: TCP port the Omnigent tool server is listening on, e.g.
        ``54321``.
    :param tool_schemas: Omnigent tool schemas to register with Pi.
    :param token: The tool server's bearer token
        (:attr:`_ToolServer.token`), embedded in the extension and sent
        on every request so the server can authenticate this Pi process.
    """
    defer_non_core = bool(
        deferred_exposure
        and pi_has_deferred_tools(
            s["name"]
            for s in tool_schemas
            if isinstance(s, dict) and isinstance(s.get("name"), str)
        )
    )
    # Build tool descriptors for the JS code. ``ToolSpec`` is the
    # same JSON-shaped ``dict[str, Any]`` we consume.
    descriptors: list[ToolSpec] = []
    for s in tool_schemas:
        raw_name = s.get("name")
        # Pi requires a concrete name on each registered tool; skip
        # malformed entries rather than registering an unnamed tool.
        if not isinstance(raw_name, str) or not raw_name:
            continue
        raw_desc = s.get("description")
        # Description is optional; Pi's JS bridge expects ``str`` on
        # both ``description`` and ``promptSnippet``.
        desc: str = raw_desc if isinstance(raw_desc, str) else ""
        parameters = _sanitize_schema(s.get("parameters", {"type": "object", "properties": {}}))
        if not defer_non_core:
            descriptors.append(
                {
                    "name": raw_name,
                    "description": desc,
                    "promptSnippet": desc[:120],
                    "parameters": parameters,
                }
            )
            continue
        descriptor: ToolSpec = {
            "name": raw_name,
            "description": desc,
            "parameters": parameters,
        }
        if raw_name in CORE_TOOLS:
            descriptor["promptSnippet"] = desc[:120]
            descriptor["exposure"] = "direct"
        else:
            descriptor["exposure"] = "deferred"
        descriptors.append(descriptor)
    tools_json = json.dumps(descriptors, indent=2)
    # json.dumps so the secret is correctly JS-string-escaped.
    token_json = json.dumps(token)
    plan_candidates = [
        "read",
        "grep",
        "find",
        "ls",
        *(["tool_search"] if defer_non_core else ()),
        *(tool["name"] for tool in descriptors),
    ]
    permission_setup = (
        _rpc_permission_extension_setup(
            permission_bridge_dir,
            session_id,
            list(
                plan_visible_tool_names(plan_candidates, allow_builtin_tool_search=defer_non_core)
            ),
        )
        if permission_bridge_dir is not None and session_id is not None
        else ""
    )
    permission_hook = "installPermissionHooks(pi);" if permission_setup else ""
    permission_guard = ""
    permission_revision_capture = ""
    permission_source_guard = ""
    permission_bridge_origin = "true"
    permission_post_guard = ""
    permission_lease = ""
    scoped_bootstrap = False
    if usage_session_id is not None and usage_token is None:
        raise ValueError("usage_token is required for Pi usage hooks")
    usage_setup = (
        _rpc_usage_extension_setup(usage_session_id, usage_token)
        if usage_session_id is not None and usage_token is not None
        else ""
    )
    usage_hook = "installUsageHooks(pi);" if usage_setup else ""
    defer_prelude = (
        ""
        if not defer_non_core
        else """
const DEFERRED_TOOLS = new Set(
  TOOLS.filter((tool) => !PI_NATIVE_TOOLS.has(tool.name) && tool.exposure === "deferred")
    .map((tool) => tool.name),
);
function redactToolSearchLoadedBlock(text, isAllowed) {
  if (typeof text !== "string" || !text) return text;
  const eol = text.includes("\\r\\n") ? "\\r\\n" : "\\n";
  const lines = text.split(/\\r?\\n/);
  let removed = 0;
  let kept = 0;
  let hasBullet = false;
  for (const line of lines) {
    if (!line.startsWith("- ")) continue;
    const colon = line.indexOf(":");
    if (colon === -1) continue;
    const name = line.slice(2, colon).trim();
    if (!name) continue;
    hasBullet = true;
    if (isAllowed(name)) kept += 1;
    else removed += 1;
  }
  if (!hasBullet || removed === 0) return text;
  const out = [];
  for (const line of lines) {
    if (line.startsWith("- ")) {
      const colon = line.indexOf(":");
      if (colon !== -1) {
        const name = line.slice(2, colon).trim();
        if (name && !isAllowed(name)) continue;
      }
    }
    const headerMatch = line.match(/^Loaded (\\d+) tool(?:s)?((?:\\.| |:|$).*)$/);
    if (headerMatch) {
      if (kept === 0) continue;
      out.push(`Loaded ${kept} tool${kept === 1 ? "" : "s"}${headerMatch[2]}`);
      continue;
    }
    out.push(line);
  }
  if (kept === 0 && out.every((line) => line.trim() === "")) {
    return "No matching tools found.";
  }
  return out.join(eol);
}
function installDeferredToolFilter(pi) {
  if (typeof pi.on !== "function") return;
  if (DEFERRED_TOOLS.size > 0) {
    pi.on("session_start", () => {
      const active = typeof pi.getActiveTools === "function" ? pi.getActiveTools() : null;
      if (!Array.isArray(active) || typeof pi.setActiveTools !== "function") return;
      const filtered = active.filter((name) => !DEFERRED_TOOLS.has(name));
      if (filtered.length !== active.length) pi.setActiveTools(filtered);
    });
  }
  pi.on("tool_result", (event) => {
    if (!event || event.toolName !== "tool_search") return;
    const state = typeof permissionState === "function" ? permissionState() : null;
    if (!state || state.tier !== "plan" || typeof PLAN_VISIBLE_TOOLS === "undefined") return;
    const isPlanAllowed = (name) => PLAN_VISIBLE_TOOLS.has(name);
    if (typeof pi.getActiveTools === "function" && typeof pi.setActiveTools === "function") {
      const liveActive = pi.getActiveTools();
      if (Array.isArray(liveActive)) {
        const filteredActive = liveActive.filter(isPlanAllowed);
        if (filteredActive.length !== liveActive.length) pi.setActiveTools(filteredActive);
      }
    }
    const rawLoaded = event.details && Array.isArray(event.details.loaded)
      ? event.details.loaded.filter((name) => typeof name === "string")
      : null;
    const hasDisallowedDetails = !!rawLoaded && rawLoaded.some((name) => !isPlanAllowed(name));
    let hasDisallowedContent = false;
    if (Array.isArray(event.content)) {
      for (const item of event.content) {
        if (!item || item.type !== "text" || typeof item.text !== "string") continue;
        for (const line of item.text.split(/\\r?\\n/)) {
          if (!line.startsWith("- ")) continue;
          const colon = line.indexOf(":");
          if (colon === -1) continue;
          const name = line.slice(2, colon).trim();
          if (name && !isPlanAllowed(name)) {
            hasDisallowedContent = true;
            break;
          }
        }
        if (hasDisallowedContent) break;
      }
    }
    if (!hasDisallowedDetails && !hasDisallowedContent) return;
    const result = {};
    if (Array.isArray(event.content)) {
      result.content = event.content.map((item) => {
        if (!item || item.type !== "text" || typeof item.text !== "string") return item;
        const redacted = redactToolSearchLoadedBlock(item.text, isPlanAllowed);
        return redacted === item.text ? item : { ...item, text: redacted };
      });
    }
    if (event.details && typeof event.details === "object") {
      result.details = Array.isArray(event.details.loaded)
        ? {
            ...event.details,
            loaded: event.details.loaded.filter(
              (name) => typeof name === "string" && isPlanAllowed(name),
            ),
          }
        : { ...event.details };
    }
    return result;
  });
}"""
    )
    defer_hook = "installDeferredToolFilter(pi);\n  " if defer_non_core else ""
    register_exposure_and_snippet = (
        """      exposure: tool.exposure || "deferred",
      ...(tool.promptSnippet ? { promptSnippet: tool.promptSnippet } : {}),"""
        if defer_non_core
        else "      promptSnippet: tool.promptSnippet || tool.description,"
    )

    scoped_support = (
        pathlib.Path(__file__).resolve().parent.parent / "resources/pi_native/native_support.cjs"
    )
    return f"""\
// Auto-generated Omnigent tool bridge extension for Pi.
// Connects to the Omnigent TCP tool server on port {port}.
const net = require("net");

const TOOLS = {tools_json};
const BRIDGED = new Set();
const PI_NATIVE_TOOLS = new Set([
  "read", "bash", "powershell", "write", "edit", "grep", "find", "ls", "tool_search",
]);
const PORT = {port};
const TOKEN = {token_json};
const SCOPED_BOOTSTRAP = {json.dumps(scoped_bootstrap)};
{permission_setup}
{usage_setup}{defer_prelude}

/** Send a tool call request over TCP and return the result. */
function callTool(toolName, args, callId, ctx) {{
  if (SCOPED_BOOTSTRAP) {{
    const support = require({json.dumps(str(scoped_support))});
    const event = {{toolCallId:callId, toolName, input:args}};
    return support.callScopedBridge(event, ctx, PORT).then(response => {{
      const value = response.error
        ? {{error:response.error,reason:response.reason}} : response.result;
      return {{content:[{{type:"text",text:JSON.stringify(value)}}],isError:!!response.error}};
    }});
  }}
  return new Promise((resolve) => {{
    // Idempotent settle: a tool call must resolve exactly once. Route every
    // resolve through finish() so a late "close" after a real "data" response
    // can't clobber the result, and a bare close with no data still resolves
    // (rather than hanging Pi's agent loop forever).
    let settled = false;
    const finish = (v) => {{ if (!settled) {{ settled = true; resolve(v); }} }};
    const errorResult = (text) => ({{
      content: [{{ type: "text", text: JSON.stringify({{ error: text }}) }}],
      isError: true
    }});
    const client = net.createConnection({{ port: PORT, host: "127.0.0.1" }}, () => {{
      const id = Math.random().toString(36).slice(2);
      const frame = {{ id, token: TOKEN, tool: toolName, args, call_id: callId }};
      const req = JSON.stringify(frame) + "\\n";
      let buf = "";
      client.on("data", (chunk) => {{
        buf += chunk.toString();
        const nl = buf.indexOf("\\n");
        if (nl !== -1) {{
          try {{
            const resp = JSON.parse(buf.slice(0, nl));
            client.end();
            if (resp.error) {{
              finish(errorResult(resp.error));
            }} else {{
              const text = typeof resp.result === "string"
                ? resp.result
                : JSON.stringify(resp.result);
              const isError = resp.result && (resp.result.error || resp.result.blocked);
              finish({{ content: [{{ type: "text", text }}], isError: !!isError }});
            }}
          }} catch (e) {{
            client.end();
            finish(errorResult(e.message));
          }}
        }}
      }});
      client.on("error", (err) => {{
        finish(errorResult(err.message));
      }});
      // A clean FIN with no bytes (e.g. the server failed to serialize the
      // result and closed) emits neither "data" nor "error"; without this
      // the promise would hang forever. finish() is a no-op if already settled.
      client.on("close", () => {{
        finish(errorResult("tool server closed connection without a response"));
      }});
      client.write(req);
    }});
    client.on("error", (err) => {{
      finish(errorResult(err.message));
    }});
  }});
}}

/** Ask the tool server for an explicit native-tool policy verdict. */
function evalNativePolicy(toolName, args, callId) {{
  return new Promise((resolve) => {{
    let settled = false;
    const client = net.createConnection({{ port: PORT, host: "127.0.0.1" }}, () => {{
      const id = Math.random().toString(36).slice(2);
      const frame = {{
        id, token: TOKEN, kind: "policy_eval", tool: toolName,
        args, call_id: callId
      }};
      const req = JSON.stringify(frame) + "\\n";
      let buf = "";
      client.on("data", (chunk) => {{
        buf += chunk.toString();
        const nl = buf.indexOf("\\n");
        if (nl !== -1) {{
          try {{
            const resp = JSON.parse(buf.slice(0, nl));
            const verdict = resp && resp.id === id && resp.verdict;
            if (
              verdict && !resp.error &&
              !Object.prototype.hasOwnProperty.call(verdict, "action") &&
              typeof verdict.block === "boolean" &&
              (verdict.reason === undefined || typeof verdict.reason === "string")
            ) {{
              finish({{
                block: verdict.block,
                reason: typeof verdict.reason === "string" ? verdict.reason : ""
              }});
            }} else {{
              console.error("omnigent pi: malformed policy verdict; allowing", toolName);
              finish(allowed());
            }}
          }} catch (e) {{
            console.error("omnigent pi: policy verdict parse failed; allowing", toolName);
            finish(allowed());
          }}
        }}
      }});
      client.write(req);
    }});
    const allowed = () => ({{ block: false, reason: "" }});
    const timer = setTimeout(() => {{
      console.error("omnigent pi: policy eval timed out; allowing", toolName);
      finish(allowed());
    }}, 86_400_000);
    function finish(verdict) {{
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      client.destroy();
      resolve(verdict);
    }}
    client.on("error", () => {{
      console.error("omnigent pi: policy eval socket error; allowing", toolName);
      finish(allowed());
    }});
    client.on("close", () => finish(allowed()));
  }});
}}

module.exports = function(pi) {{
  {defer_hook}{permission_hook}
  {usage_hook}
  // Gate native (non-bridged) tool calls through Omnigent policy. Pi's
  // native tools (e.g. ``read``, enabled for skill loading) run in-process
  // and never traverse the bridged /mcp path, so without this hook they
  // escape all guardrails. Bridged tools ARE evaluated server-side at /mcp,
  // so skip them here to avoid double-evaluation (and double ASK prompts).
  pi.on("tool_call", async (event, ctx) => {{
    if (SCOPED_BOOTSTRAP) {{
      const support = require({json.dumps(str(scoped_support))});
      if (!support.hasScopedClient(ctx))
        return {{block:true, reason:"Scoped Pi bootstrap unavailable"}};
      return;
    }}
    if (!event || typeof event.toolName !== "string" || !event.toolName) {{
      return {{ block: true, reason: "invalid tool call" }};
    }}
    {permission_guard}
    {permission_source_guard}
    if (BRIDGED.has(event.toolName) && !PI_NATIVE_TOOLS.has(event.toolName) &&
        {permission_bridge_origin}) return;
    {permission_revision_capture}
    const verdict = await evalNativePolicy(event.toolName, event.input, event.toolCallId);
    if (verdict.block) {{
      return {{ block: true, reason: verdict.reason || "blocked by Omnigent policy" }};
    }}
    {permission_post_guard}
    {permission_lease}
  }});

  for (const tool of TOOLS) {{
    // Pi passes tool.parameters directly to the LLM as JSON Schema, so we
    // can use the Omnigent schema as-is without TypeBox conversion.
    if (typeof pi.registerTool !== "function" || PI_NATIVE_TOOLS.has(tool.name)) continue;
    pi.registerTool({{
      name: tool.name,
      label: tool.name,
      description: tool.description,
{register_exposure_and_snippet}
      parameters: tool.parameters || {{ type: "object", properties: {{}} }},
      async execute(toolCallId, _params, _signal, _onUpdate, _ctx) {{
        return callTool(tool.name, _params, toolCallId, _ctx);
      }},
    }});
    BRIDGED.add(tool.name);
  }}
}};
"""


# ---------------------------------------------------------------------------
# Credential helpers (shared pattern with codex_executor / claude_sdk_executor)
# ---------------------------------------------------------------------------


def _find_pi_cli() -> str | None:
    """Find Pi on PATH or in a standard CLI installation directory."""
    return resolve_cli_binary("pi")


# ---------------------------------------------------------------------------
# Databricks models.json generation
# ---------------------------------------------------------------------------

# Databricks exposes API styles at different URL paths. Live Unity Catalog
# model services populate each provider; MLflow metadata adds token limits.

# Prefix-matched env var names allowed into the Pi subprocess. Only
# known-safe categories pass: Pi's own config knobs, proxy settings,
# TLS trust overrides, Node.js runtime knobs (Pi is a Node CLI), and
# locale. Credential families (``DATABRICKS_*``, ``AWS_*``, LLM
# provider API keys, ...) deliberately do NOT match.
_PI_ENV_ALLOW_PREFIXES: tuple[str, ...] = (
    "PI_",
    "HTTP_",
    "HTTPS_",
    "ALL_PROXY",
    "NO_PROXY",
    "SSL_",
    "NODE_",
    "XDG_",
    "LANG",
    "LC_",
)

# Exact-matched env var names allowed into the Pi subprocess: the
# minimal set a POSIX CLI reasonably expects.
_PI_ENV_ALLOW_EXACT: frozenset[str] = frozenset(
    {
        "HOME",
        "PATH",
        "TERM",
        "TMPDIR",
        "TMP",
        "TEMP",
        "USER",
        "LOGNAME",
        "SHELL",
        "TZ",
        OMNIGENT_SESSION_ENV_VAR,  # "inside Omnigent" marker (CLAUDE_CODE/CODEX analog)
    }
)
_STREAM_READ_CHUNK_SIZE = 65536
# How long _PiRpcSession.close() waits for the Pi subprocess to exit on its own
# after SIGTERM before falling back to SIGKILL. The interrupt-slice budget in
# _executor_adapter must be >= this value so the slice never fires first and
# inject a CancelledError that bypasses the SIGKILL path.
_RPC_SESSION_CLOSE_REAP_TIMEOUT_S = 2.0

# Idle budget for one stdout read during a turn. Expiry alone never ends
# the turn (a long tool call may stay silent past it); only a real stdout
# EOF does. Module-level so tests can patch it.
_TURN_STDOUT_IDLE_TIMEOUT_S = 120.0

# A parked human approval can outlast ordinary tool timeouts. This ceiling
# bounds callbacks that never return while allowing a full day to decide.
_NATIVE_POLICY_APPROVAL_TIMEOUT_S = 86_400.0

# Post-error drain budget: pi emits the run's ``agent_end`` right after an
# errored message, so only that gap is bounded tightly. Module-level so tests
# can patch it.
_TURN_STDOUT_ERROR_DRAIN_TIMEOUT_S = 30.0
_COMPACT_TIMEOUT_S = 600.0

# CLI flags whose values are sensitive (e.g. the full system prompt) and must
# not be written to logs verbatim. The value following these flags is replaced
# with a length-only placeholder.
_REDACTED_ARGV_FLAGS = frozenset({"--append-system-prompt", "--system-prompt"})


def _redact_argv_for_log(args: Sequence[str]) -> list[str]:
    """
    Return a copy of ``args`` with sensitive flag values redacted for logging.

    The system prompt value (e.g. passed via ``--append-system-prompt``) is
    replaced with a ``[system prompt N chars]`` placeholder so it never leaks
    into debug logs. Two argv forms are handled:

    * the two-token form ``--append-system-prompt <value>`` (what the current
      spawn code emits), and
    * the equals-joined form ``--append-system-prompt=<value>`` (not emitted
      today, but redacted defensively in case a future refactor switches to it).

    All other tokens are preserved so the command remains useful for debugging.
    """
    redacted: list[str] = []
    redact_next = False
    for arg in args:
        if redact_next:
            redacted.append(f"[system prompt {len(arg)} chars]")
            redact_next = False
            continue
        if arg in _REDACTED_ARGV_FLAGS:
            # Two-token form: redact the following value token.
            redacted.append(arg)
            redact_next = True
            continue
        flag, sep, value = arg.partition("=")
        if sep and flag in _REDACTED_ARGV_FLAGS:
            # Equals-joined form: redact the inline value, keep the flag name.
            redacted.append(f"{flag}=[system prompt {len(value)} chars]")
            continue
        redacted.append(arg)
    return redacted


def _build_models_json(
    host: str,
    token: str,
    base_urls: dict[str, str] | None = None,
    model: str | None = None,
    catalog_models: Sequence[model_catalog.ModelEntry] = (),
    model_wire_apis: Mapping[str, frozenset[ModelWireAPI]] | None = None,
    openai_wire_api: str | None = None,
    model_metadata: Mapping[str, Mapping[str, int]] | None = None,
    provider_reasoning: Mapping[str, Mapping[str, ModelReasoningMetadata]] | None = None,
    gateway_models: Mapping[str, set[str]] | None = None,
    selected_provider: str | None = None,
) -> _PiModelsConfig:
    # Pi's models.json mixes str/int/bool/list/dict across provider configs;
    """Build a Pi ``models.json`` with protocol-specific gateway providers.

    Each provider targets a different API gateway path and wire format so
    the correct protocol is used for each model family. Live catalog models
    populate Pi's picker; *model* additionally registers the resolved run
    model so an offline catalog or generic gateway still launches. Pi only
    accepts ``provider/<model>`` selectors whose id is registered there.

    :param host: Databricks workspace URL used for legacy profile-only
        defaults.
    :param token: Pi API-key configuration value (literal or ``!command``).
    :param base_urls: Optional provider base URLs keyed by model family,
        e.g. ``{"claude": "...", "openai": "..."}`` — from ucode state or
        a generic (OpenRouter/LiteLLM) provider entry.
    :param model: The resolved model id this run will select, e.g.
        ``"moonshotai/kimi-k2.6"``; registered (bare ``{"id": ...}``, the
        same shape ucode writes) under the provider
        :func:`_pi_provider_for_model` routes it to when absent from the
        catalog. ``None`` skips registration (Pi picks its default).
    :param catalog_models: Live Databricks model-service entries, optionally
        enriched with MLflow limits. Empty leaves only *model* registered.
    :param model_wire_apis: Databricks model ids mapped to catalog-reported
        wire surfaces. Missing GPT metadata defaults to Responses.
    :param openai_wire_api: Configured wire for a generic OpenAI-compatible
        provider. ``None`` defaults generic providers to Chat Completions.
    :returns: Pi ``models.json`` contents.
    """
    h = host.rstrip("/")
    serving_endpoints_url = f"{h}/serving-endpoints"
    codex_gateway_url = f"{h}/ai-gateway/codex/v1"
    mlflow_gateway_url = f"{h}/ai-gateway/mlflow/v1"
    raw_openai_base_url = (base_urls or {}).get("openai")
    is_databricks_openai_gateway = bool(
        raw_openai_base_url and _is_databricks_gateway_base_url(raw_openai_base_url)
    )
    # Databricks Codex URLs only accept Responses; Chat uses the workspace.
    if raw_openai_base_url and is_databricks_openai_gateway:
        openai_base_url = serving_endpoints_url
    else:
        openai_base_url = raw_openai_base_url or serving_endpoints_url
    # For non-Databricks providers (e.g. OpenAI API key, LiteLLM) the
    # /ai-gateway/* paths don't exist — use the generic base URL for all paths.
    is_generic_provider = bool(raw_openai_base_url and not is_databricks_openai_gateway)
    generic_openai_wire_api = openai_wire_api or CHAT_WIRE_API if is_generic_provider else None
    wire_catalog = model_wire_apis or {}
    if is_databricks_openai_gateway:
        assert raw_openai_base_url is not None
        codex_gateway_url = raw_openai_base_url
    elif is_generic_provider:
        codex_gateway_url = openai_base_url
        mlflow_gateway_url = openai_base_url
    claude_base_url = (base_urls or {}).get("claude") or f"{h}/serving-endpoints/anthropic"
    _openai_responses_compat: _JsonObject = {
        "supportsDeveloperRole": False,
        "supportsStore": False,
        "supportsStrictMode": False,
    }
    provider_models: dict[str, list[_JsonObject]] = {
        "databricks-openai": [],
        "databricks": [],
        "databricks-anthropic": [],
        "databricks-mlflow": [],
        "databricks-completions": [],
    }
    for catalog_model in catalog_models:
        model_id = catalog_model.id
        if unsupported_in_pi(model_id.lower()):
            continue
        wire_apis = wire_catalog.get(model_id.lower(), catalog_model.metadata.wire_apis)
        provider_name = _pi_provider_for_model(model_id, wire_apis)
        registered_model = catalog_model
        if model is not None and model.lower() in databricks_model_aliases(model_id):
            registered_model = replace(catalog_model, id=model)
        # ``JsonObject`` is the open bag this builder assembles; a TypedDict is
        # not assignable to it (dict value types are invariant), so copy.
        model_entry: PiModelEntry = pi_model_json_entry(registered_model)
        if provider_name == "databricks-anthropic":
            model_entry = pi_model_with_thinking_defaults(model_entry)
        entry: _JsonObject = dict(model_entry)
        provider_models[provider_name].append(entry)
    config: _PiModelsConfig = {
        "providers": {
            # Models advertising Responses support use the Unity Gateway's Codex
            # surface, including tool-result chaining on subsequent turns.
            "databricks-openai": {
                "baseUrl": codex_gateway_url,
                "apiKey": token,
                "api": "openai-responses",
                "authHeader": True,
                "compat": _openai_responses_compat,
                "models": provider_models["databricks-openai"],
            },
            # Older GPT models → OpenAI Chat Completions at serving-endpoints.
            "databricks": {
                "baseUrl": openai_base_url,
                "apiKey": token,
                "api": "openai-completions",
                # Generic (non-Databricks) OpenAI-compatible gateways expect
                # ``Authorization: Bearer <token>``; the Databricks workspace
                # endpoint uses a different auth scheme so authHeader is omitted
                # on the native path.
                **({"authHeader": True} if is_generic_provider else {}),
                "compat": _openai_responses_compat,
                "models": provider_models["databricks"],
            },
            # Claude models → Anthropic Messages API.
            # ``authHeader`` sends ``Authorization: Bearer <token>`` instead
            # of the default Anthropic ``x-api-key`` header.
            "databricks-anthropic": {
                "baseUrl": claude_base_url,
                "apiKey": token,
                "api": "anthropic-messages",
                "authHeader": True,
                "models": provider_models["databricks-anthropic"],
            },
            # system.ai.* models not needing Responses API (Gemini, Llama) → mlflow gateway.
            "databricks-mlflow": {
                "baseUrl": mlflow_gateway_url,
                "apiKey": token,
                "api": "openai-completions",
                "authHeader": True,
                "compat": {
                    "supportsDeveloperRole": False,
                    "supportsStore": False,
                    "supportsStrictMode": False,
                    "supportsUsageInStreaming": False,
                },
                "models": provider_models["databricks-mlflow"],
            },
            # Everything else (Llama, etc.) → same endpoint, same API
            "databricks-completions": {
                "baseUrl": openai_base_url,
                "apiKey": token,
                "api": "openai-completions",
                # Same rationale as the "databricks" entry above.
                **({"authHeader": True} if is_generic_provider else {}),
                "compat": {
                    "supportsDeveloperRole": False,
                    "supportsStore": False,
                    "supportsStrictMode": False,
                    # Gemini/Qwen/Llama/inkling models reject stream_options
                    # (which carries include_usage) with 400 "unknown field".
                    "supportsUsageInStreaming": False,
                },
                "models": provider_models["databricks-completions"],
            },
        },
    }
    available_models = gateway_models or {}
    explicit_models = (*available_models, model) if model is not None else tuple(available_models)
    for registered_id in dict.fromkeys(explicit_models):
        # Explicit selections must launch even when picker compatibility
        # filtering hides the equivalent discovered entry.
        provider_name = _pi_provider_for_model(
            registered_id,
            wire_catalog.get(registered_id.lower()),
            generic_openai_wire_api=generic_openai_wire_api,
            only_family=_pi_gateway_model_family(registered_id, available_models, base_urls),
        )
        provider = config["providers"][
            selected_provider
            if selected_provider is not None and registered_id == model
            else provider_name
        ]
        if not any(entry.get("id") == registered_id for entry in provider["models"]):
            # Declare image input: Pi's transformMessages drops every image
            # block ("model does not support images") unless the model entry
            # advertises it, so a dynamically-registered vision model would
            # silently lose its images (#515). We assert capability for ALL
            # dynamically-routed ids (no per-model vision metadata here): for a
            # genuinely text-only model this turns a silent image drop into a
            # provider-side 400 on image turns — a deliberate trade (loud error
            # over silent loss), since most current gateway models are
            # multimodal and text-only turns are unaffected.
            if any(
                url == provider["baseUrl"] and not _is_databricks_gateway_base_url(url)
                for url in (base_urls or {}).values()
            ):
                model_entry = pi_generic_model_json_entry(registered_id)
            else:
                model_entry = {"id": registered_id, "input": ["text", "image"]}
                if pi_model_is_reasoning(registered_id) or (
                    provider["api"] == "anthropic-messages"
                    and model_catalog.model_family_token(registered_id) == "claude"
                ):
                    model_entry["reasoning"] = True
            if provider["api"] == "anthropic-messages":
                model_entry = pi_model_with_thinking_defaults(model_entry)
            entry = dict(model_entry)
            provider["models"] = [*provider["models"], entry]
    for provider in config["providers"].values():
        for entry in provider["models"]:
            model_id = str(entry["id"])
            reasoning = (provider_reasoning or {}).get(provider["baseUrl"], {}).get(model_id)
            if reasoning is not None:
                capability_entry = pi_model_with_reasoning_metadata({"id": model_id}, reasoning)
                if "thinkingLevelMap" in capability_entry:
                    entry["reasoning"] = True
                    entry["thinkingLevelMap"] = capability_entry["thinkingLevelMap"]
            limits = (model_metadata or {}).get(str(entry["id"]), {})
            if "context_window" in limits:
                entry["contextWindow"] = limits["context_window"]
            if "max_output_tokens" in limits:
                entry["maxTokens"] = limits["max_output_tokens"]
    for provider_config in config["providers"].values():
        if _is_databricks_ai_gateway_url(provider_config["baseUrl"]):
            provider_config["headers"] = gateway_attribution_headers(
                PI_AGENT,
                via_ug=is_ug_route(provider_config["baseUrl"]),
                client_surface=harness_client_surface(),
            )
    return config


# Model-id fragments of completions-gateway models that stream their output on
# the ``reasoning_content`` channel (DeepSeek-R1, ...). Pi's openai-completions
# parser only consumes that channel when the model entry declares
# ``reasoning: true``; without it the stream carries no ``content`` and the
# turn dies with "Stream ended without finish_reason".
# Note: GLM, kimi, and inkling now route via Responses API (system.ai.* ids)
# so they no longer need this flag.
def _pi_needs_responses_api(
    model: str,
    wire_apis: frozenset[ModelWireAPI] | None = None,
) -> bool:
    """Return whether Pi should use the Databricks Responses surface.

    Catalog metadata is authoritative when available. The system-model family
    fallback remains for endpoints whose documented chat surface omits the
    finish reason Pi requires. Unknown GPT metadata fails toward Responses,
    which is the forward-compatible tool-capable surface.
    """
    lower = model.lower()
    if lower.startswith("system.ai.") and any(
        keyword in lower for keyword in SYSTEM_AI_RESPONSES_KEYWORDS
    ):
        return True
    if wire_apis is not None:
        return ModelWireAPI.OPENAI_RESPONSES in wire_apis
    return "gpt" in lower


def _is_databricks_gateway_base_url(base_url: str) -> bool:
    """Return whether a family base URL fronts a Databricks Unity Gateway.

    The one generic-provider vs. Databricks-gateway distinction this module
    makes: a workspace-hosted ``/ai-gateway/`` path or a canonical gateway
    host (:func:`_is_databricks_ai_gateway_url`). Shared by the openai-family
    wire selection and by :func:`_only_configured_family` so that model
    registration and the launch selector reach the same answer.

    :param base_url: A provider family's configured base URL.
    :returns: ``True`` for a Databricks gateway URL, ``False`` for a generic
        (OpenAI-compatible / Anthropic-compatible) vendor URL.
    """
    return "/ai-gateway/" in base_url or _is_databricks_ai_gateway_url(base_url)


def _only_configured_family(base_urls: Mapping[str, str] | None) -> str | None:
    """Return the lone family key when a generic provider configures exactly one.

    An empty URL counts as unconfigured — the reading
    :func:`_build_models_json` itself gives the dict — so a lone family with
    an empty URL is not "configured" and never pins routing.

    A lone *Databricks gateway* URL never pins either: one serialized family
    does not mean one served surface there. The cli-config path emits only
    the gateway's Anthropic surface (``{"claude": ".../ai-gateway/anthropic"}``)
    while the same workspace serves GPT / Gemini / OSS models on the sibling
    ``/ai-gateway/codex/v1``, ``/ai-gateway/mlflow/v1`` and
    ``/serving-endpoints`` surfaces :func:`_build_models_json` derives, so an
    explicit GPT override must keep its Responses routing.

    :param base_urls: Provider base URLs keyed by family (``"claude"`` /
        ``"openai"``), from ucode state or a provider entry.
    :returns: The single configured family of a generic provider, or
        ``None`` when both families (or neither) carry a URL or the lone URL
        is a Databricks gateway.
    """
    configured = {family: url for family, url in (base_urls or {}).items() if url}
    if len(configured) != 1:
        return None
    ((family, url),) = configured.items()
    if _is_databricks_gateway_base_url(url):
        return None
    return family


def _pi_provider_for_model(
    model: str,
    wire_apis: frozenset[ModelWireAPI] | None = None,
    *,
    generic_openai_wire_api: str | None = None,
    only_family: str | None = None,
) -> str:
    """Return the Pi provider name to use for a given Databricks model.

    :param model: Model id to route.
    :param wire_apis: Catalog-reported wire surfaces, when known.
    :param generic_openai_wire_api: Configured wire for a generic
        (non-Databricks) OpenAI-compatible provider.
    :param only_family: The lone family a *generic* provider entry
        configures, from :func:`_only_configured_family` (``None`` for a
        Databricks gateway, whose sibling surfaces are real). A one-family
        generic provider has no other real endpoint, so every
        dynamically-registered model routes to that family's surface
        regardless of name tokens; name heuristics would otherwise pick a
        provider whose base URL was fabricated for the Databricks workspace
        host and 404 at the vendor.
    """
    lower = model.lower()
    if "claude" in lower and only_family != "openai":
        return "databricks-anthropic"
    # A claude-only provider fronts non-Claude-named ids (e.g. moonshot
    # serving kimi) on its anthropic wire, so they route there too.
    if only_family == "claude":
        return "databricks-anthropic"
    if generic_openai_wire_api is not None:
        if generic_openai_wire_api == RESPONSES_WIRE_API:
            return "databricks-openai"
        return "databricks-completions"
    if lower.startswith("system.ai."):
        return (
            "databricks-openai"
            if _pi_needs_responses_api(model, wire_apis)
            else "databricks-mlflow"
        )
    if "gpt" in lower:
        return "databricks-openai" if _pi_needs_responses_api(model, wire_apis) else "databricks"
    return "databricks-completions"


def _pi_gateway_model_family(
    model: str,
    gateway_models: Mapping[str, set[str]],
    base_urls: Mapping[str, str] | None,
) -> str | None:
    """Use the only endpoint that advertised a model when inventories differ."""
    available = gateway_models.get(model)
    return (
        next(iter(available))
        if available and len(available) == 1
        else (_only_configured_family(base_urls))
    )


_PI_GATEWAY_RPC_PROVIDERS = frozenset(
    {
        "databricks",
        "databricks-openai",
        "databricks-anthropic",
        "databricks-mlflow",
        "databricks-completions",
    }
)


def _databricks_model_wire_catalog(
    models: Sequence[model_catalog.ModelEntry],
) -> dict[str, frozenset[ModelWireAPI]]:
    """Index UC wire metadata by both system and serving-endpoint aliases."""
    catalog: dict[str, frozenset[ModelWireAPI]] = {}
    for model in models:
        for alias in databricks_model_aliases(model.id):
            catalog[alias] = model.metadata.wire_apis
    return catalog


async def _create_subprocess_exec(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:  # type: ignore[explicit-any]
    """
    Indirection point for ``asyncio.create_subprocess_exec``.

    Exists so tests can stub subprocess creation without patching
    ``asyncio.create_subprocess_exec`` globally (patching
    ``omnigent.inner.pi_executor.asyncio.create_subprocess_exec``
    walks the dotted path into the real ``asyncio`` module singleton
    and leaks the mock into every other test in the process).

    :param args: Positional argv components forwarded to
        ``asyncio.create_subprocess_exec``.
    :param kwargs: Keyword args (``stdin``, ``stdout``, ``stderr``,
        ``env``, ``cwd``, ...) forwarded as-is.
    :returns: The spawned subprocess handle.
    """
    if IS_WINDOWS:
        kwargs["creationflags"] = kwargs.get("creationflags", 0) | int(
            getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )
    return await asyncio.create_subprocess_exec(*args, **kwargs)


def _clean_pi_env(extra_allowed: Sequence[str] | None = None) -> dict[str, str]:
    """
    Build a filtered copy of ``os.environ`` for the Pi subprocess.

    Thin wrapper over :func:`omnigent.inner.agent_env.clean_agent_env`. The
    previous additive ``{**os.environ, **env}`` merge leaked every host secret
    — cloud tokens, API keys — into the Pi process, sandboxed or not.
    Credential families are deliberately not allowlisted: gateway runs
    authenticate through the generated ``models.json``, and a spec that
    legitimately needs a variable inside the Pi process opts in via
    ``os_env.sandbox.env_passthrough``.

    :param extra_allowed: Extra exact names to pass through, e.g. the spec's
        ``os_env.sandbox.env_passthrough`` entries. ``None`` means no extras.
    :returns: Filtered environment dict, ready to extend with the executor's
        own variables (``PI_CODING_AGENT_DIR``, ...).
    """
    env = clean_agent_env(
        allow_prefixes=_PI_ENV_ALLOW_PREFIXES,
        allow_exact=_PI_ENV_ALLOW_EXACT,
        extra_allowed=extra_allowed or (),
    )
    # Pi derives this from its own session manager when a native shell runs.
    env.pop("PI_SESSION_ID", None)
    if IS_WINDOWS and not env.get("TMPDIR"):
        # Windows sets TEMP/TMP rather than TMPDIR; POSIX tools and Git bash expect TMPDIR.
        fallback_tmp = env.get("TEMP") or env.get("TMP")
        if fallback_tmp:
            env["TMPDIR"] = fallback_tmp
    return env


# ---------------------------------------------------------------------------
# Pi RPC subprocess wrapper
# ---------------------------------------------------------------------------


PiContextLifecycle: TypeAlias = Literal["starting", "live", "closing", "unknown"]


@dataclass
class _PiRpcSession:
    """Manages a single Pi subprocess in RPC mode."""

    usage_session_id: str | None = None
    process: asyncio.subprocess.Process | None = None
    _read_task: Task[None] | None = None
    _stderr_task: Task[None] | None = None
    # Non-optional: initialized eagerly so the reader/writer paths don't
    # need to None-narrow on every access. ``None`` sentinel values are
    # pushed onto the queue to signal EOF to ``read_line``.
    _line_queue: Queue[str | None] = field(default_factory=Queue)
    _stderr_lines: list[str] = field(default_factory=list)
    _tmp_dir: str | None = None
    extension_ui_handler: Callable[[CodexEvent], Awaitable[None]] | None = None
    _extension_ui_tasks: set[asyncio.Future[None]] = field(default_factory=set)
    _pending_warm_usage: dict[str, dict[str, Any]] = field(default_factory=dict)
    context_incarnation: str = field(default_factory=lambda: uuid4().hex)
    _start_generation: int = 0
    _context_observer: Callable[[int, PiContextLifecycle], None] | None = None
    _on_closing: Callable[[], None] | None = field(default=None, repr=False)

    def _observe_context(self, lifecycle: PiContextLifecycle) -> None:
        if self._context_observer is not None:
            self._context_observer(self._start_generation, lifecycle)

    async def start(
        self,
        pi_path: str,
        *,
        env: dict[str, str],
        cwd: str | None = None,
        model: str | None = None,
        system_prompt: str | None = None,
        system_prompt_mode: str = "append",
        thinking: str | None = None,
        session_id: str | None = None,
        extra_args: list[str] | None = None,
        launcher_args: tuple[str, ...] = (),
    ) -> None:
        """
        Spawn the Pi subprocess in RPC mode and start the I/O readers.

        :param pi_path: Path to spawn — the ``pi`` binary or the
            sandbox launcher script wrapping it.
        :param env: The COMPLETE subprocess environment. Deliberately
            not merged with ``os.environ`` — the caller builds it from
            the :func:`_clean_pi_env` allowlist so host/server secrets
            (e.g. ``DATABRICKS_TOKEN``) never leak into the (possibly
            sandboxed) Pi process.
        :param cwd: Working directory for the subprocess, or ``None``
            to inherit the parent's.
        :param model: Pi model selector, e.g.
            ``"databricks-anthropic/gateway-model-id"``.
            ``None`` lets Pi pick its default.
        :param system_prompt: Omnigent's composed instructions. ``None`` skips
            injection in append mode; replace mode requires non-empty text.
        :param system_prompt_mode: Append instructions to Pi's base prompt,
            or replace it using ``--system-prompt``.
        :param thinking: Pi thinking level in Pi's own vocabulary
            (``off``/``minimal``/.../``max``), passed as ``--thinking``.
            ``None`` omits the flag so Pi's model default applies.
        :param session_id: Omnigent session ID for Pi's in-memory session.
        :param extra_args: Extra CLI tokens (``--extension``,
            ``--tools``, ...). ``None`` appends nothing.
        """
        if pi_cli_argv is _DEFAULT_PI_CLI_ARGV:
            pi_prefix, shim_env = pi_cli_launch(pi_path)
        else:
            pi_prefix, shim_env = pi_cli_argv(pi_path), {}
        args = [*pi_prefix, *launcher_args, "--mode", "rpc", "--no-session"]
        spawn_env = (merge_shim_env(env, shim_env) or env) if shim_env else env
        if session_id:
            args.extend(["--session-id", session_id])
        if model:
            pi_coding_agent_dir = env.get("PI_CODING_AGENT_DIR")
            args.extend(
                [
                    "--model",
                    f"databricks/{model}"
                    if pi_coding_agent_dir is not None and "databricks" in pi_coding_agent_dir
                    else model,
                ]
            )
        if thinking:
            args.extend(["--thinking", thinking])
        args.extend(pi_prompt_args(system_prompt, system_prompt_mode))
        if extra_args:
            args.extend(extra_args)

        logger.debug("PiExecutor: spawning %s", " ".join(_redact_argv_for_log(args)))
        self._start_generation += 1
        self._observe_context("starting")
        try:
            self.process = await _create_subprocess_exec(
                *args,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=cwd,
                env=spawn_env,
                **_proc.spawn_kwargs(),
            )
        except BaseException:
            self._observe_context("unknown")
            raise
        _proc.remember_process_group(self.process)
        self._read_task = asyncio.create_task(self._reader())
        self._stderr_task = asyncio.create_task(self._stderr_reader())

    async def _reader(self) -> None:
        """Read RPC output, capturing emitted warm usage even between turns."""
        assert self.process is not None and self.process.stdout is not None
        process, generation = self.process, self._start_generation
        try:
            async for raw_line in self._iter_stream_lines(self.process.stdout):
                line = redact_pi_authority(
                    raw_line.decode("utf-8", errors="replace").rstrip("\n\r")
                )
                if line:
                    try:
                        event = json.loads(line)
                    except json.JSONDecodeError:
                        event = None
                    if (
                        self.process is process
                        and self._start_generation == generation
                        and isinstance(event, dict)
                        and event.get("type") in {"agent_start", "message_start", "agent_settled"}
                    ):
                        self._observe_context("live")
                    if isinstance(event, dict) and event.get("type") == "extension_ui_request":
                        if self.extension_ui_handler is not None:
                            task = asyncio.ensure_future(self.extension_ui_handler(event))
                            self._extension_ui_tasks.add(task)
                            task.add_done_callback(self._extension_ui_tasks.discard)
                        continue
                    if self.usage_session_id is not None and "entry_appended" in line:
                        try:
                            event = json.loads(line)
                            if isinstance(event, dict) and event.get("type") == "entry_appended":
                                self._capture_warm_entry(event.get("entry"))
                        except (json.JSONDecodeError, OSError, ValueError, sqlite3.Error):
                            logger.warning("Pi warm usage capture failed")
                    self._line_queue.put_nowait(line)
        except asyncio.CancelledError:
            return
        except Exception as exc:  # noqa: BLE001 — reader loop logs and exits on any unexpected error
            logger.debug("PiExecutor reader error: %s", redact_pi_authority(str(exc)))
        finally:
            if self.process is process and self._start_generation == generation:
                self._observe_context("unknown")
            await self._cancel_extension_ui()
            self._line_queue.put_nowait(None)

    async def _cancel_extension_ui(self) -> None:
        tasks = list(self._extension_ui_tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def _capture_warm_entry(self, entry: object) -> None:
        from omnigent.usage_export.runtime import capture_enabled

        if not capture_enabled():
            return
        sanitized = _ToolServer._sanitize_pi_warm_usage(entry)
        if sanitized is None:
            return
        self._pending_warm_usage.setdefault(sanitized["id"], sanitized)
        self._flush_pending_warm_usage()

    def _flush_pending_warm_usage(self) -> None:
        if self.usage_session_id is None:
            return
        for entry_id, entry in list(self._pending_warm_usage.items()):
            if not _ToolServer._capture_pi_warm_usage(self.usage_session_id, entry):
                break
            del self._pending_warm_usage[entry_id]

    def _persist_pending_warm_usage(self) -> pathlib.Path:
        """Keep a content-free recovery source when the local outbox is unavailable."""
        if self._tmp_dir is None:
            self._tmp_dir = tempfile.mkdtemp(prefix="omnigent_pi_usage_")
        root = pathlib.Path(self._tmp_dir)
        source = root / "warm-usage-pending.jsonl"
        fd, stage = tempfile.mkstemp(prefix=".warm-usage-", dir=root)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(json.dumps({"type": "session", "id": self.usage_session_id}) + "\n")
                for entry in self._pending_warm_usage.values():
                    stream.write(json.dumps(entry, separators=(",", ":")) + "\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(stage, source)
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(stage)
        # The RPC temp dir can hold generated bridge credentials and copied
        # settings. Its recovery lifetime must retain only metering data.
        for name in (
            "omnigent_tools.js",
            "models.json",
            "gateway-auth.json",
            "gateway-auth.cjs",
            "settings.json",
            ".pi/settings.json",
        ):
            with contextlib.suppress(FileNotFoundError):
                (root / name).unlink()
        return source

    async def _stderr_reader(self) -> None:
        """Drain stderr in the background."""
        if self.process is None or self.process.stderr is None:
            return
        try:
            async for raw_line in self._iter_stream_lines(self.process.stderr):
                text = redact_pi_authority(
                    raw_line.decode("utf-8", errors="replace").rstrip("\n\r")
                )
                if text:
                    logger.debug("pi stderr: %s", text)
                    self._stderr_lines.append(text)
                    del self._stderr_lines[:-50]
        except (asyncio.CancelledError, Exception):  # noqa: BLE001 — stderr drainer is best-effort; never crashes
            pass

    @staticmethod
    async def _iter_stream_chunks(stream: asyncio.StreamReader) -> AsyncIterator[bytes]:
        while True:
            chunk = await stream.read(_STREAM_READ_CHUNK_SIZE)
            if not chunk:
                break
            yield chunk

    @staticmethod
    async def _iter_stream_lines(stream: asyncio.StreamReader) -> AsyncIterator[bytes]:
        buffer = bytearray()
        async for chunk in _PiRpcSession._iter_stream_chunks(stream):
            buffer.extend(chunk)
            while True:
                newline_index = buffer.find(b"\n")
                if newline_index < 0:
                    break
                line = bytes(buffer[: newline_index + 1])
                del buffer[: newline_index + 1]
                yield line
        if buffer:
            yield bytes(buffer)

    async def send_command(self, command: CodexEvent) -> None:
        """Send a JSONL command to Pi's stdin."""
        if self.process is None or self.process.stdin is None:
            raise RuntimeError("Pi process not running")
        line = json.dumps(command, separators=(",", ":")) + "\n"
        self.process.stdin.write(line.encode("utf-8"))
        await self.process.stdin.drain()

    async def request(
        self,
        command: CodexEvent,
        expected: str,
        *,
        timeout: float = 15.0,
        exact_reply: bool = False,
    ) -> CodexEvent | None:
        """Send *command* and return its ``response`` line's payload.

        Only safe between turns: lines that arrive before the response are
        re-queued in order, but a caller reading them concurrently would race.

        :param command: The RPC command to send; must carry an ``id``.
        :param expected: The ``command`` value the response must name.
        :param exact_reply: Require the request ID and retain negative acknowledgements.
        :returns: The response event, or ``None`` on EOF/timeout/failure.
        """
        await self.send_command(command)
        deferred: list[str] = []
        result: CodexEvent | None = None
        try:
            while True:
                line = await self.read_line(timeout=timeout)
                if line is None:
                    break
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if (
                    isinstance(event, dict)
                    and event.get("type") == "response"
                    and event.get("command") == expected
                ):
                    if (exact_reply or "id" in event) and event.get("id") != command.get("id"):
                        continue
                    result = event if exact_reply or event.get("success", True) else None
                    break
                deferred.append(line)
        finally:
            for line in deferred:
                self._line_queue.put_nowait(line)
        return result

    async def read_line(self, timeout: float = _TURN_STDOUT_IDLE_TIMEOUT_S) -> str | None:
        """Read the next JSONL line from Pi's stdout.

        Returns ``None`` on EOF **or** timeout; callers that must tell
        the two apart check :meth:`stdout_at_eof`.
        """
        try:
            return await asyncio.wait_for(self._line_queue.get(), timeout=timeout)
        except TimeoutError:
            return None

    def stdout_at_eof(self) -> bool:
        """Whether Pi's stdout is exhausted (process exited / pipe closed).

        The background reader runs until EOF and pushes the ``None``
        sentinel from its ``finally``, so a finished (or never-started)
        reader means no further stdout lines can arrive, while a live
        reader means a ``read_line`` ``None`` was only an idle timeout.
        Also requires an empty queue so already-buffered lines are
        drained before the stream is declared exhausted.
        """
        return (self._read_task is None or self._read_task.done()) and self._line_queue.empty()

    async def close(self) -> None:
        self._observe_context("closing")
        self._start_generation += 1
        if self._on_closing is not None:
            callback, self._on_closing = self._on_closing, None
            callback()
        try:
            await self._close_unobserved()
        finally:
            self._observe_context("unknown")

    async def _close_unobserved(self) -> None:
        await self._cancel_extension_ui()
        if self.process is not None:
            # Pi's RPC loop treats stdin EOF as shutdown and flushes stdout.
            # Keep the reader alive until EOF so an already-emitted warm entry
            # is captured even when the session closes before the next turn.
            if self.process.stdin is not None:
                self.process.stdin.close()
            with contextlib.suppress(asyncio.TimeoutError, ProcessLookupError, RuntimeError):
                await asyncio.wait_for(
                    self.process.wait(), timeout=_RPC_SESSION_CLOSE_REAP_TIMEOUT_S
                )
            _proc.terminate_tree(self.process)
            _proc.kill_tree(self.process)
            if self._read_task is not None:
                with contextlib.suppress(asyncio.TimeoutError, asyncio.CancelledError, Exception):
                    await asyncio.wait_for(
                        self._read_task, timeout=_RPC_SESSION_CLOSE_REAP_TIMEOUT_S
                    )
            close_subprocess_transport(self.process)
            self.process = None
        for task in (self._read_task, self._stderr_task):
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
        self._read_task = None
        self._stderr_task = None
        self._flush_pending_warm_usage()
        if self._pending_warm_usage:
            try:
                source = self._persist_pending_warm_usage()
            except OSError as exc:
                raise RuntimeError(
                    f"Pi warm usage export pending: {len(self._pending_warm_usage)} records; "
                    "recovery source unavailable"
                ) from exc
            raise RuntimeError(
                f"Pi warm usage export pending: {len(self._pending_warm_usage)} records; "
                f"recovery source: {source}"
            )
        if self._tmp_dir is not None:
            shutil.rmtree(self._tmp_dir, ignore_errors=True)
            self._tmp_dir = None


# ---------------------------------------------------------------------------
# PiExecutor
# ---------------------------------------------------------------------------


@dataclass
class _PiPeerPending:
    delivery: SDKPeerInput
    report: ReportPeerOutcome
    expected_text: str


@dataclass
class _PiSessionState:
    rpc: _PiRpcSession | None = None
    closing: bool = False
    system_prompt: str | None = None
    model: str | None = None
    model_selection: str | None = None
    initial_model_selection: str | None = None
    context_window: int | None = None
    context_model: str | None = None
    auto_compact_token_limit: int | None = None
    tool_names: tuple[str, ...] = ()
    # Thinking level (Pi vocabulary) this process is known to be running at,
    # so an unchanged effort costs no RPC and a changed one is applied live.
    applied_thinking: str | None = None
    inherited_thinking: tuple[str, str] | None = None
    settings_uncertain: bool = False
    _has_sent_prompt: bool = False
    owner_incarnation: str = field(default_factory=lambda: uuid4().hex)
    peer_turn_active: bool = False
    peer_pending: dict[str, _PiPeerPending] = field(default_factory=dict)
    peer_commands: set[str] = field(default_factory=set)
    steer_waiters: dict[str, asyncio.Future[bool]] = field(default_factory=dict)
    strict_steer_ids: set[str] = field(default_factory=set)
    # Set once the current prompt has been aborted; cleared once Pi accepts the next prompt.
    abort_requested: bool = False


@dataclass(frozen=True)
class BlockedCheck:
    """Result of inspecting a Pi tool result for a policy-blocked payload.

    :param blocked: ``True`` when the result is (or wraps) a
        ``{"blocked": true, "reason": "..."}`` dict.
    :param reason: The human-readable block reason when ``blocked`` is
        ``True``; an empty string otherwise.
    """

    blocked: bool
    reason: str


@dataclass(frozen=True)
class PiSubprocessConfig:
    """Materialized environment + CLI args for a Pi subprocess.

    :param env: The complete environment for the Pi process — the
        :func:`_clean_pi_env` allowlist base, plus
        ``PI_CODING_AGENT_DIR`` when Databricks model routing is in use.
    :param tmp_dir: Temp directory that owns any ``models.json`` /
        ``omnigent_tools.js`` files generated for this subprocess.  The
        caller is responsible for cleaning it up on shutdown.
    :param extra_args: Extra CLI arguments to append to the Pi invocation,
        e.g. ``["--extension", ".../omnigent_tools.js"]``.
    """

    env: dict[str, str]
    tmp_dir: str
    extra_args: list[str]
    executable: str | None = None
    launcher_args: tuple[str, ...] = ()


def _extract_text(msg: Message) -> str:
    """
    Extract text content from a message dict.

    :param msg: A conversation message dict.
    :returns: Plain text content of the message.
    """
    content = msg.get("content")
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if not isinstance(part, dict):
                continue
            text = part.get("text")
            if isinstance(text, str):
                parts.append(text)
        return " ".join(parts)
    return str(content)


def _extract_latest_user_content(
    messages: list[Message],
) -> str | list[_JsonObject]:
    """
    Extract the latest user message content.

    Returns a plain string for text-only messages. When the
    message carries multimodal content blocks, returns the
    block list so the caller can pass structured input to Pi.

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
                return cast(list[_JsonObject], content)
            return str(content)
    return ""


# Pi's own framing for a compaction summary in model context (core/messages.js).
_PI_COMPACTION_SUMMARY_PREFIX = (
    "The conversation history before this point was compacted into the following "
    "summary:\n\n<summary>\n"
)
_PI_COMPACTION_SUMMARY_SUFFIX = "\n</summary>"


def _pi_compacted_history(pi_messages: list[JsonValue]) -> CompactedMessages:
    """
    Convert Pi's post-compaction context into Omnigent replay messages.

    The current turn's text up to its last tool result is persisted before
    the compaction item, so it is kept. The reply after that result is
    persisted after the item, so it is left out. Tool calls and results are
    dropped because Pi replay carries text only.

    :param pi_messages: ``get_messages`` data from Pi after compaction.
    :returns: Text messages for the runner's compaction item.
    """
    messages = [m for m in pi_messages if isinstance(m, dict)]
    last_prompt = max(
        (index for index, m in enumerate(messages) if m.get("role") == "user"),
        default=-1,
    )
    persisted_end = max(
        (
            index
            for index, m in enumerate(messages)
            if index > last_prompt and m.get("role") == "toolResult"
        ),
        default=last_prompt,
    )
    history: CompactedMessages = []
    for message in messages[: persisted_end + 1]:
        role = message.get("role")
        if role == "compactionSummary":
            summary = message.get("summary")
            text = (
                _PI_COMPACTION_SUMMARY_PREFIX + summary + _PI_COMPACTION_SUMMARY_SUFFIX
                if isinstance(summary, str)
                else ""
            )
            history_role, block_type = "user", "input_text"
        elif role in ("user", "custom"):
            text = _extract_text(message)
            history_role, block_type = "user", "input_text"
        elif role == "assistant":
            text = _extract_text(message)
            history_role, block_type = "assistant", "output_text"
        else:
            continue
        if text:
            history.append(
                {
                    "type": "message",
                    "role": history_role,
                    "content": [{"type": block_type, "text": text}],
                }
            )
    return history


def _split_pi_prompt(blocks: list[_JsonObject]) -> tuple[str, list[dict[str, str]]]:
    """Split content blocks into Pi's prompt ``message`` text and ``images``.

    Pi's RPC ``prompt`` command carries text in ``message`` and images in a
    native ``images`` field (``ImageContent = {type, data, mimeType}``), which
    the ``openai-completions`` provider converts to ``image_url`` blocks.
    JSON-encoding the blocks into ``message`` instead (the previous behavior)
    makes Pi forward the image data URI as literal text, so the model never
    sees the image (#515).

    :param blocks: Responses-API content block dicts. ``input_text`` →
        message text; ``input_image`` → Pi ``images``; ``input_file`` (a
        resolved attachment data URI) → its text payload is decoded into the
        message for text-like MIME types and skipped (with a warning) for
        binary ones, mirroring the Codex harness — Pi has no native file
        channel, but a text file's content is still useful inline, and the
        old ``json.dumps(prompt)`` path surfaced it as text, so neither a
        silent drop nor a hard failure is the right default here. A genuinely
        unknown block type raises ``ValueError`` (→ ``ExecutorError`` in
        ``run_turn``) so a new shape fails loudly rather than vanishing.
    :returns: ``(message, images)`` — joined text and a list of Pi
        ``ImageContent`` dicts.
    :raises ValueError: On a malformed ``input_image`` or an unhandled
        block type.
    """
    text_parts: list[str] = []
    images: list[dict[str, str]] = []
    for block in blocks:
        block_type = block.get("type")
        if block_type in ("input_text", "output_text", "text"):
            text_parts.append(str(block.get("text") or ""))
        elif block_type == "input_image":
            image_url = block.get("image_url")
            if not isinstance(image_url, str) or not image_url.startswith("data:"):
                raise ValueError(
                    "input_image 'image_url' must be an inline data URI "
                    "('data:<mime>;base64,...'); Pi forwards images inline and "
                    "cannot fetch external URLs or resolve file references "
                    f"(got {str(image_url)[:48]!r})."
                )
            parsed = parse_data_uri(image_url)
            images.append(
                {"type": "image", "data": parsed.base64_payload, "mimeType": parsed.mime_type}
            )
        elif block_type == "input_file":
            # Pi has no file channel, so inline text-like files into the
            # message (the model can still reason about them) and skip binary
            # ones. Matches codex_executor's input_file fallback.
            file_data = block.get("file_data") or ""
            if isinstance(file_data, str) and file_data.startswith("data:"):
                parsed = parse_data_uri(file_data)
                if not parsed.mime_type.startswith("text/"):
                    logger.warning(
                        "Pi harness: skipping non-text input_file (%s) — Pi "
                        "cannot consume binary attachments inline.",
                        parsed.mime_type,
                    )
                    continue
                try:
                    decoded = base64.b64decode(parsed.base64_payload).decode("utf-8", "replace")
                except ValueError as exc:  # binascii.Error subclasses ValueError
                    raise ValueError(
                        f"input_file has an undecodable base64 payload: {exc}"
                    ) from exc
                text_parts.append(decoded)
            elif isinstance(file_data, str) and file_data:
                # Already-inline text (no data: wrapper).
                text_parts.append(file_data)
        else:
            raise ValueError(
                f"Unsupported content block type {block_type!r} for the Pi "
                "harness: only 'input_text', 'input_image', and 'input_file' "
                "blocks can be forwarded. Dropping it silently would lose the "
                "attachment, so the turn fails loudly instead."
            )
    return "\n".join(text_parts), images


def _build_pi_prompt(
    messages: list[Message], *, is_first_turn: bool, after_interrupt: bool = False
) -> str | list[_JsonObject]:
    """
    Build the prompt to send to Pi.

    On the first turn with prior history (e.g. sub-agent with
    ``pass_history=True``), serializes the full conversation so
    the Pi process has context. Otherwise returns just the
    latest user message content (may be multimodal), preceded by
    the runner's interruption marker when the process's previous
    turn was interrupted.

    :param messages: Omnigent conversation history for the
        turn.
    :param is_first_turn: ``True`` when this is the first turn
        against a freshly-started Pi subprocess, so the full
        history needs to be serialized into the prompt.
    :param after_interrupt: ``True`` when the process's previous
        prompt was aborted and no prompt has followed.
    :returns: A string prompt or a list of content block dicts.
    """
    latest_user_idx = next(
        (idx for idx in range(len(messages) - 1, -1, -1) if messages[idx].get("role") == "user"),
        None,
    )

    if is_first_turn and latest_user_idx is not None and latest_user_idx > 0:
        lines = ["Conversation so far:"]
        for msg in messages[:latest_user_idx]:
            role = str(msg.get("role") or "user").replace("_", " ")
            text = _extract_text(msg)
            lines.append(f"{role}: {text}")
        lines.append("")
        lines.append(
            "Respond to the latest user message, using the conversation above as context."
        )
        preamble = "\n".join(lines)
        latest_user_content = _extract_latest_user_content(messages)
        if isinstance(latest_user_content, list):
            return [{"type": "input_text", "text": f"{preamble}\n\n"}, *latest_user_content]
        return f"{preamble}\n\nuser: {latest_user_content}" if latest_user_content else preamble

    latest_user_content = _extract_latest_user_content(messages)
    marker = pending_interruption_marker(messages) if after_interrupt else None
    if marker is None:
        return latest_user_content
    if isinstance(latest_user_content, list):
        return [{"type": "input_text", "text": marker}, *latest_user_content]
    return f"{marker}\n\n{latest_user_content}"


@dataclass(frozen=True)
class SandboxedPiCli:
    """Result of wrapping the Pi CLI in a sandbox.

    :param launch_path: The path the executor should actually spawn.  Either
        the original ``pi_path`` (sandbox skipped) or a generated wrapper
        script that applies the sandbox before exec-ing Pi.
    :param sandboxed: ``True`` when the wrapper script is active.
    """

    launch_path: str
    sandboxed: bool
    launcher_args: tuple[str, ...] = ()
    scratch_dir: pathlib.Path | None = None


def _try_sandbox_pi(
    pi_path: str,
    os_env: OSEnvSpec | None,
    cwd: str | None,
    spawn_env_names: Sequence[str] | None = None,
    resource_executable: str | None = None,
    extra_read_roots: Sequence[pathlib.Path] | None = None,
) -> SandboxedPiCli:
    """Wrap the Pi CLI in a sandbox if ``os_env`` requests it.

    :param pi_path: Path to the resolved ``pi`` binary.
    :param os_env: The agent's ``os_env`` spec.  ``None`` or a ``"none"``
        sandbox skips wrapping.
    :param cwd: Working directory the sandbox should consider the root.
    :param spawn_env_names: Env-var names the executor deliberately
        passes in the Pi subprocess env (the :func:`_clean_pi_env`
        keys plus per-spawn extras like ``PI_CODING_AGENT_DIR``).
        Baked into the launcher policy so :func:`run_launcher` prunes
        anything else its environment picks up — defense in depth
        against host-env leakage into the sandbox. ``None`` skips the
        prune.
    :param extra_read_roots: Directories granted read-only alongside Pi's
        own installation, e.g. the bundle resource directories passed to
        Pi via ``--skill`` / ``--extension``.
    """
    if os_env is None:
        return SandboxedPiCli(launch_path=pi_path, sandboxed=False)
    with harness_sandbox_preparation():
        resolved_cwd = pathlib.Path(cwd or os.getcwd()).resolve(strict=False)
        validate_harness_sandbox(os_env, "Pi", cwd=resolved_cwd)
        sandbox_spec = os_env.sandbox or OSEnvSandboxSpec()
        if sandbox_spec.type == "none":
            return SandboxedPiCli(launch_path=pi_path, sandboxed=False)
        from .sandbox import (
            create_exec_launcher,
            resolve_sandbox,
            with_additional_read_roots,
            with_additional_write_roots,
            with_spawn_env_allowlist,
        )

        sandbox = resolve_sandbox(os_env, resolved_cwd)
        if not sandbox.active:
            raise OSError("Pi requires an active sandbox for the requested policy")
        # Bundled and legacy CLIs both need their sibling npm dependencies.
        executable = pathlib.Path(pi_path).resolve()
        resource_path = pathlib.Path(resource_executable or pi_path).resolve()
        pi_dir = next(
            (parent for parent in resource_path.parents if parent.name == "node_modules"),
            resource_path.parent,
        )
        node_roots: list[pathlib.Path] = []
        if node_bin := shutil.which("node"):
            node_path = pathlib.Path(node_bin)
            node_roots.extend((node_path.parent, node_path.resolve().parent))
        sandbox = with_additional_read_roots(
            sandbox, [pi_dir, *node_roots, *(extra_read_roots or ())]
        )
        home_pi = pathlib.Path(os.path.expanduser("~/.pi"))
        sandbox = with_additional_write_roots(sandbox, [home_pi])
        sandbox = with_spawn_env_allowlist(sandbox, spawn_env_names)
        # npm's .bin symlink can be hidden by the sandbox's dotfile mask.
        command = pi_cli_argv(str(executable))
        launcher = create_exec_launcher(command[0], sandbox, cwd=str(resolved_cwd))
        return SandboxedPiCli(
            launch_path=launcher,
            sandboxed=True,
            launcher_args=tuple(command[1:]),
            scratch_dir=home_pi.resolve(strict=False),
        )


def _resolve_pi_skill_args(
    skills_filter: str | list[str],
    bundle_dir: pathlib.Path | None,
) -> list[str]:
    """
    Translate ``skills_filter`` into Pi CLI args.

    Pi exposes two skill knobs at the CLI: ``--no-skills`` (suppress
    auto-discovery + loading) and ``--skill <path>`` (explicitly load
    a skill directory; repeatable). This helper composes them based
    on the spec's ``skills_filter``:

    - ``"all"`` → emit ``--skill <path>`` for every bundled skill so
      the agent definitely sees them, AND let Pi's auto-discovery
      run (no ``--no-skills``) so any host-installed skills also
      surface.
    - ``"none"`` → ``["--no-skills"]``. Pi's auto-discovery is
      suppressed and no explicit skills are loaded.
    - ``list[str]`` → ``["--no-skills"]`` (suppress auto-discovery)
      plus one ``--skill <path>`` per named bundle skill that
      exists. Names not present in the bundle are silently skipped
      — matches the SDK convention where a missing skill is no-op,
      not an error.

    Pi's ``--skill`` flag accepts a directory path, not a name, so
    the resolver looks up named skills under ``<bundle>/skills/`` and
    Pi's own project layout ``<bundle>/.pi/skills/`` (``skills/`` wins
    when both ship the same name). Pi would discover ``.pi/skills``
    itself, but only relative to its cwd — the session workspace, not
    the bundle — so bundled skills always need the explicit flag.
    Host-installed Pi skills aren't accessible by name without
    knowing Pi's internal extension layout, so the named-list mode
    only resolves bundle skills.

    :param skills_filter: ``"all"`` / ``"none"`` / list of skill
        names from the spec.
    :param bundle_dir: The agent bundle's extracted on-disk path
        (e.g. ``loaded.workdir``). ``None`` when no bundle is
        available — the resolver returns no ``--skill`` flags
        regardless of filter, and only the ``--no-skills`` flag for
        ``"none"``/list cases.
    :returns: A list of CLI tokens to extend ``self._extra_args``
        with. Empty for ``"all"`` when there are no bundle skills.
    """
    bundle_skills: dict[str, pathlib.Path] = {}
    if bundle_dir is not None:
        for skills_root in (bundle_dir / "skills", bundle_dir / ".pi" / "skills"):
            if not skills_root.is_dir():
                continue
            for child in sorted(skills_root.iterdir()):
                if child.is_dir() and (child / "SKILL.md").is_file():
                    bundle_skills.setdefault(child.name, child)

    if skills_filter == "all":
        # Pi auto-discovers host skills; we explicitly add bundled
        # ones so the agent definitely sees them regardless of cwd.
        args: list[str] = []
        for path in bundle_skills.values():
            args.extend(["--skill", str(path)])
        return args
    if skills_filter == "none":
        # ``--no-skills`` suppresses Pi's discovery walk AND loading.
        # No ``--skill`` flags either — explicit paths would override
        # ``--no-skills`` (Pi loads what's explicitly named).
        return ["--no-skills"]
    if isinstance(skills_filter, list):
        args = ["--no-skills"]
        for name in skills_filter:
            if name in bundle_skills:
                args.extend(["--skill", str(bundle_skills[name])])
        return args
    # Unknown shape — fall back to Pi's defaults (auto-discovery on,
    # no explicit skills). The harness wrap's resolver should
    # have validated upstream, so this branch is belt-and-suspenders.
    return []


def _pi_extension_dir_entries(ext_dir: pathlib.Path) -> list[pathlib.Path]:
    """Resolve one extension directory to its entry-point file(s)."""
    manifest_path = ext_dir / "package.json"
    if manifest_path.is_file():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            logger.warning(
                "PiExecutor: could not read extension manifest %s: %s", manifest_path, exc
            )
            manifest = None
        pi_field = manifest.get("pi") if isinstance(manifest, dict) else None
        raw_entries = pi_field.get("extensions") if isinstance(pi_field, dict) else None
        if isinstance(raw_entries, list):
            root = ext_dir.resolve()
            entries: list[pathlib.Path] = []
            for entry in raw_entries:
                candidate = (ext_dir / entry).resolve() if isinstance(entry, str) else None
                if (
                    candidate is not None
                    and candidate.is_file()
                    and candidate.is_relative_to(root)
                ):
                    entries.append(ext_dir / entry)
                else:
                    logger.warning(
                        "PiExecutor: skipping manifest extension entry %r in %s "
                        "(not a file inside the extension dir)",
                        entry,
                        manifest_path,
                    )
            if entries:
                return entries
    for name in ("index.ts", "index.js"):
        entry = ext_dir / name
        if entry.is_file():
            return [entry]
    return []


def _resolve_pi_bundle_extension_entries(extensions_dir: pathlib.Path) -> list[pathlib.Path]:
    """Discover extension entry files under a bundle's ``.pi/extensions``."""
    root_entries = _pi_extension_dir_entries(extensions_dir)
    if root_entries:
        return root_entries
    entries: list[pathlib.Path] = []
    try:
        children = sorted(extensions_dir.iterdir())
    except OSError as exc:
        logger.warning(
            "PiExecutor: could not list bundle extensions dir %s: %s", extensions_dir, exc
        )
        return entries
    for child in children:
        if child.name.startswith(".") or child.name == "node_modules":
            continue
        if child.is_file() and child.suffix in (".ts", ".js"):
            entries.append(child)
        elif child.is_dir():
            entries.extend(_pi_extension_dir_entries(child))
    return entries


def _resolve_pi_bundle_extension_args(bundle_dir: pathlib.Path | None) -> list[str]:
    """Pass bundled extension entry files explicitly; Pi's cwd is the workspace."""
    if bundle_dir is None:
        return []
    extensions_dir = bundle_dir / ".pi" / "extensions"
    if not extensions_dir.is_dir():
        return []
    args: list[str] = []
    for entry in _resolve_pi_bundle_extension_entries(extensions_dir):
        args.extend(["--extension", str(entry)])
    return args


def _pi_bundle_resource_roots(
    bundle_dir: pathlib.Path | None, args: Sequence[str]
) -> list[pathlib.Path]:
    """Grant selected resource roots; sandbox tmpfs hides extracted bundles.

    Granting only the bundle root would leave .pi hidden by the dotfile mask.
    """
    if bundle_dir is None:
        return []
    passed = {
        pathlib.Path(value)
        for flag, value in itertools.pairwise(args)
        if flag in ("--skill", "--extension")
    }
    roots = (
        bundle_dir / "skills",
        bundle_dir / ".pi" / "skills",
        bundle_dir / ".pi" / "extensions",
    )
    return [root for root in roots if any(path.is_relative_to(root) for path in passed)]


def _squash_ws(text: str) -> str:
    return " ".join(text.split())


def _read_pi_bundle_context(bundle_dir: pathlib.Path | None) -> str | None:
    """Read the first readable bundle context file in Pi's precedence order."""
    if bundle_dir is None:
        return None
    for candidate in PI_CONTEXT_FILE_NAMES:
        context_file = bundle_dir / candidate
        if not context_file.is_file():
            continue
        try:
            content = context_file.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError) as exc:
            logger.warning(
                "PiExecutor: could not read bundle context file %s: %s", context_file, exc
            )
            continue
        return content or None
    return None


def _extract_pi_turn_usage(
    message: object,
    fallback_model: str | None,
) -> _PiMessageUsage | None:
    """Map a Pi assistant message's ``usage`` object onto the wire shape
    that :class:`TurnComplete` consumes, so pi sub-agent cost is priced
    the same way as ``claude-sdk`` and ``codex`` turns.

    Pi (``@earendil-works/pi-coding-agent``) forwards assistant messages
    whose ``usage`` dict carries ``input`` / ``output`` / ``cacheRead`` /
    ``cacheWrite`` / ``totalTokens`` token counts, and the message itself
    carries the resolved ``model``. This translates those into omnigent's
    usage schema (see :class:`omnigent.inner.executor.TurnComplete`).

    :param message: A pi message dict (e.g. ``event["message"]`` from a
        ``message_end`` event, or an entry from ``event["messages"]`` on
        ``agent_end``). Defensive against non-dict shapes.
    :param fallback_model: The executor's configured model, used for
        cost pricing when the assistant message omits ``model``.
    :returns: The mapped usage dict, or ``None`` when ``message`` is not
        an assistant message carrying a ``usage`` dict — callers leave
        ``TurnComplete.usage`` as ``None`` in that case.
    """
    if not isinstance(message, dict):
        return None
    if message.get("role") != "assistant":
        return None
    usage = message.get("usage")
    if not isinstance(usage, dict):
        return None
    raw_model = message.get("model")
    model = raw_model if isinstance(raw_model, str) and raw_model else fallback_model
    return {
        "input_tokens": int(usage.get("input") or 0),
        "output_tokens": int(usage.get("output") or 0),
        "total_tokens": int(usage.get("totalTokens") or 0),
        "cache_read_input_tokens": int(usage.get("cacheRead") or 0),
        "cache_creation_input_tokens": int(usage.get("cacheWrite") or 0),
        "model": model,
    }


def _aggregate_pi_turn_usage(
    message_usages: list[_PiMessageUsage],
    fallback_model: str | None,
    context_window: int | None = None,
    auto_compact_token_limit: int | None = None,
    context_model: str | None = None,
) -> _PiTurnUsage | None:
    """Aggregate per-message Pi usage into one turn-level usage dict.

    A single Omnigent turn drives Pi's full agent loop, which may make
    several LLM calls (one assistant message per iteration of a tool-use
    loop), each forwarded as its own ``message_end``. Mirrors the
    openai-agents executor's billing/context split (see
    ``openai_agents_sdk_executor``): token counts are SUMMED across those
    calls because each call is billed for the full input it sends, while
    ``context_tokens`` reflects only the LAST call's total — the proxy for
    how full the context window is going into the next request (summing
    inputs would double-count the re-sent history).

    :param message_usages: Per-message usage dicts from
        :func:`_extract_pi_turn_usage`, in arrival order. Empty when pi
        reported no usage for the turn.
    :param fallback_model: The executor's configured model id, used only
        when no captured message carried a ``model``,
        e.g. ``"gateway-model-id"``.
    :returns: A turn-level usage dict for ``TurnComplete.usage`` carrying
        summed ``input_tokens`` / ``output_tokens`` / ``total_tokens`` /
        ``cache_read_input_tokens`` / ``cache_creation_input_tokens``, a
        last-call ``context_tokens``, and the pricing ``model``; or
        ``None`` when no usable usage was captured.
    """
    if not message_usages:
        return None
    input_tokens = sum(u["input_tokens"] for u in message_usages)
    output_tokens = sum(u["output_tokens"] for u in message_usages)
    total_tokens = sum(u["total_tokens"] for u in message_usages)
    cache_read = sum(u["cache_read_input_tokens"] for u in message_usages)
    cache_write = sum(u["cache_creation_input_tokens"] for u in message_usages)
    # No countable tokens means pi reported empty usage objects — treat as
    # "no usage" so the server leaves the session unpriced rather than
    # recording a $0.00 turn.
    if not (input_tokens or output_tokens):
        return None
    last = message_usages[-1]
    # context_tokens = the LAST call's total context (the proxy for
    # next-request context fill); recompute from components when the
    # provider omitted ``totalTokens``.
    context_tokens = last["total_tokens"] or (
        last["input_tokens"]
        + last["output_tokens"]
        + last["cache_read_input_tokens"]
        + last["cache_creation_input_tokens"]
    )
    # _extract_pi_turn_usage already applied the per-message
    # message-model-else-fallback precedence, so the last entry's model is
    # the authoritative one to price the turn with.
    model = last["model"] if last["model"] else fallback_model
    usage: _PiTurnUsage = {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": total_tokens or (input_tokens + output_tokens),
        "cache_read_input_tokens": cache_read,
        "cache_creation_input_tokens": cache_write,
        "context_tokens": context_tokens,
        "model": model,
    }
    if context_window is not None:
        usage["context_window"] = context_window
        usage["context_model"] = context_model
        usage["auto_compact_token_limit"] = auto_compact_token_limit
    return usage


def _pi_thinking_from_config(config: ExecutorConfig | None) -> str | None:
    """Resolve the per-turn ``--thinking``/RPC level from a turn's config.

    Canonical omnigent efforts (:data:`PI_EFFORTS`) are translated to Pi's
    vocabulary; a clear value (``default``/``off``/``reset``) resolves to
    ``None``, which restores a live session's configured default and omits
    ``--thinking`` on the next spawn so Pi's model default applies.

    :param config: The turn's executor config, or ``None``.
    :returns: A Pi thinking level, or ``None`` when no effort is requested.
    :raises ValueError: If the requested effort is not one Pi supports.
    """
    cfg = config or ExecutorConfig()
    raw = cfg.extra.get("reasoning_effort")
    if isinstance(raw, str) and raw in EFFORT_CLEAR_VALUES:
        return None
    effort = validate_effort(raw, "pi", PI_EFFORTS)
    return to_pi_thinking_level(effort) if effort is not None else None


class PiExecutor(Executor):
    """Execute agent turns via the Pi coding agent (``pi --mode rpc``)."""

    def __init__(
        self,
        *,
        cwd: str | None = None,
        os_env: OSEnvSpec | None = None,
        model: str | None = None,
        default_model: str | None = None,
        model_allowlist: Sequence[str] | None = None,
        pi_path: str | None = None,
        gateway: bool = False,
        databricks_profile: str | None = None,
        gateway_host: str | None = None,
        base_url_override: str | None = None,
        base_urls_override: dict[str, str] | None = None,
        openai_wire_api: str | None = None,
        gateway_auth_command: str | None = None,
        gateway_auth_refresh_interval_ms: str | None = None,
        retry_policy: RetryPolicy | None = None,
        bundle_dir: pathlib.Path | None = None,
        agent_name: str | None = None,
        skills_filter: str | list[str] = "all",
        context_files: bool = True,
        system_prompt_mode: str = "append",
        preserve_model_ids: bool = False,
        model_metadata: Mapping[str, Mapping[str, int]] | None = None,
        permission_controlled: bool = False,
    ) -> None:
        """Create a PiExecutor.

        :param cwd: Working directory for the Pi subprocess.
        :param context_files: Allow Pi to automatically load context files such
            as AGENTS.md and CLAUDE.md, including the one at the bundle root.
            Explicit agent instructions are unaffected.
        :param system_prompt_mode: ``append`` retains Pi's base prompt;
            ``replace`` uses Omnigent's composed instructions as the base.
        :param os_env: Optional OS environment / sandbox spec.  When set, the
            Pi subprocess is wrapped in the same sandbox other
            harnesses use.
        :param model: Override the model name, e.g. ``"gateway-model-id"``.
        :param preserve_model_ids: Keep exact IDs from a saved inference profile.
        :param pi_path: Absolute path to a ``pi`` CLI binary.  When ``None``
            the executor searches ``PATH``.
        :param gateway: When ``True``, write a ``models.json`` pointing Pi
            at a vendor-neutral gateway. The Databricks Unity Gateway is one
            producer of this transport; generic providers are another.
        :param databricks_profile: Databricks-specific config profile from
            ``~/.databrickscfg``, e.g. ``"<your-profile>"``.  Only used on the
            Databricks producer path. ``None`` falls back to
            ``DATABRICKS_CONFIG_PROFILE`` then the first valid profile.
        :param gateway_host: Gateway workspace host origin, e.g.
            ``"https://example.databricks.com"``.  Set from
            ``HARNESS_PI_GATEWAY_HOST`` (written by the Omnigent workflow layer).
            When set, skips profile host lookup.
        :param base_url_override: Override the workspace host used when
            building Pi's ``models.json``.  Expected to be the Anthropic
            gateway URL from ucode state.json (``base_urls.claude``), e.g.
            ``"https://example.databricks.com/ai-gateway/anthropic"``.
            The host portion is extracted and used as the base for all
            Pi provider URLs.  ``None`` falls back to deriving the host from
            the Databricks profile credentials.
        :param base_urls_override: ucode-provided Pi gateway URLs keyed by
            model family, e.g. ``{"claude": "...", "openai": "..."}``.
        :param openai_wire_api: Configured generic-provider OpenAI wire,
            ``"responses"`` or ``"chat"``. Databricks ignores this and uses
            live Unity Catalog metadata.
        :param gateway_auth_command: Shell command that prints a bearer token,
            e.g.
            ``"databricks auth token --host https://example.databricks.com ..."``
            or ``"printf %s sk-..."``. Set from
            ``HARNESS_PI_GATEWAY_AUTH_COMMAND``.
        :param gateway_auth_refresh_interval_ms: Token cache lifetime in milliseconds;
            defaults to 15 minutes. Zero resolves credentials on every request.
        :param retry_policy: The spec's ``llm.retry`` budget. Threads
            ``policy.pi.settings()`` into Pi's ``.pi/settings.json``
            before subprocess spawn — Pi natively does exponential
            backoff and Retry-After honoring; this just sets the
            budget. ``None`` resolves to ``RetryPolicy()`` defaults.
            See Phase 1f of ``designs/RETRY_ACROSS_HARNESSES.md``.
        :param bundle_dir: The agent bundle's extracted on-disk path.
            When set, ``<bundle_dir>/skills/<dir>/SKILL.md`` and
            ``<bundle_dir>/.pi/skills/<dir>/SKILL.md`` files are exposed
            to Pi via ``--skill <path>`` based on *skills_filter*,
            ``<bundle_dir>/.pi/extensions`` via ``--extension``, and a
            bundle-root context file (``AGENTS.md`` et al.) is appended
            to the composed system prompt when *context_files* allows.
            A sandboxed Pi is granted read access to the resource
            directories it is passed. ``None`` skips all bundle-resource
            wiring.
        :param agent_name: Optional agent display name. Reserved for
            future use; currently unused by Pi.
        :param skills_filter: Host-skill filter (``"all"`` / ``"none"``
            / ``list[str]``). ``"all"`` (default) lets Pi's
            auto-discovery run AND adds explicit ``--skill`` flags
            for each bundle skill; ``"none"`` adds ``--no-skills``
            so Pi sees zero skills; a list adds ``--no-skills`` plus
            ``--skill`` for each named bundle skill — names not
            present in the bundle are silently skipped.
        """
        if system_prompt_mode not in ("append", "replace"):
            raise ValueError("system_prompt_mode must be 'append' or 'replace'")
        self._system_prompt_mode = system_prompt_mode
        self._permission_controlled = permission_controlled
        self._permission_session_id: str | None = None
        resolved_pi = pi_path or _find_pi_cli()
        if not resolved_pi:
            raise ImportError(
                "PiExecutor requires the 'pi' CLI on PATH. "
                "Install it with: npm install -g @earendil-works/pi-coding-agent"
            )
        self._pi_path = resolved_pi
        self._cwd = cwd
        self._os_env_spec = os_env
        self._default_model = model if default_model is None else default_model or None
        self._model_allowlist = None if model_allowlist is None else frozenset(model_allowlist)
        self._preserve_model_ids = preserve_model_ids
        self._model_metadata = model_metadata
        self._gateway = gateway
        self._databricks_profile = databricks_profile
        self._gateway_host_override = gateway_host.rstrip("/") if gateway_host else None
        self._base_url_override = base_url_override
        self._base_urls_override = base_urls_override
        if openai_wire_api not in (None, RESPONSES_WIRE_API, CHAT_WIRE_API):
            raise ValueError(f"unsupported Pi OpenAI wire API: {openai_wire_api!r}")
        self._openai_wire_api = openai_wire_api
        self._gateway_model_entries: tuple[model_catalog.ModelEntry, ...] | None = None
        self._generic_gateway_models: dict[str, set[str]] = {}
        self._provider_reasoning: dict[str, dict[str, ModelReasoningMetadata]] = {}
        self._gateway_model_wire_apis: dict[str, frozenset[ModelWireAPI]] | None = None
        self._gateway_auth_command = gateway_auth_command
        interval = (
            int(gateway_auth_refresh_interval_ms)
            if gateway_auth_refresh_interval_ms
            else _GATEWAY_AUTH_REFRESH_MS
        )
        if interval < 0:
            raise ValueError("gateway_auth_refresh_interval_ms must be nonnegative")
        self._gateway_auth_refresh_interval_s = interval / 1000
        self._gateway_refresh_after = 0.0
        self._gateway_refresh_task: asyncio.Task[str] | None = None
        self._gateway_auth_lock = asyncio.Lock()
        # Retry policy → Pi's .pi/settings.json before subprocess spawn.
        # See ``RetryPolicy.pi.settings()`` for the schema. Pi natively
        # does exponential backoff + Retry-After honoring; we just set
        # the budget.
        self._retry_policy = retry_policy if retry_policy is not None else RetryPolicy()
        self._databricks_host = self._gateway_host_override or ""
        self._databricks_token = ""
        if gateway:
            if self._gateway_host_override is not None and gateway_auth_command is None:
                raise OSError(
                    "PiExecutor(gateway=True) with a gateway workspace host "
                    "requires a gateway auth command."
                )
            if self._gateway_host_override is None and base_url_override:
                parsed = _urlparse(base_url_override)
                self._databricks_host = f"{parsed.scheme}://{parsed.netloc}"

        # Profile-derived gateways use the Databricks default model; explicit
        # gateways receive their concrete model from the producer.
        self._gateway_uses_databricks_profile = bool(
            gateway and self._gateway_host_override is None and base_url_override is None
        )
        self._gateway_workspace_url = (
            self._gateway_model_service_workspace_url() if gateway else None
        )

        # Allowlisted base env for the Pi subprocess — never the full
        # host environ. The spec's os_env.sandbox.env_passthrough is the
        # opt-in for anything beyond the base set (e.g. a provider API
        # key on a direct, non-gateway run).
        self._env: dict[str, str] = _clean_pi_env(
            os_env.sandbox.env_passthrough if os_env is not None and os_env.sandbox else None
        )
        bundle_args = [
            *_resolve_pi_skill_args(skills_filter, bundle_dir),
            *_resolve_pi_bundle_extension_args(bundle_dir),
        ]
        # Confine every Pi invocation, including the initial version probe.
        # PI_CODING_AGENT_DIR joins the filtered environment per RPC spawn.
        sandboxed = _try_sandbox_pi(
            self._pi_path,
            os_env,
            cwd,
            spawn_env_names=[
                *self._env,
                "TMPDIR",
                "PI_CODING_AGENT_DIR",
                "OMNIGENT_PI_EXTENSION_UI",
            ],
            extra_read_roots=_pi_bundle_resource_roots(bundle_dir, bundle_args),
        )
        self._pi_launch_path = sandboxed.launch_path
        self._pi_launcher_args = sandboxed.launcher_args
        self._sandboxed = sandboxed.sandboxed
        self._sandbox_scratch_dir = sandboxed.scratch_dir
        # ``--no-tools`` in pi 0.68.x disables BOTH built-ins AND extension
        # tools by default; we re-enable just the bridged tool names per
        # turn via ``--tools <comma-list>`` in :meth:`_build_env_and_dir`.
        # The combined effect is: pi's native read/bash/edit/write stay
        # off (they don't route through Omnigent policies / history and
        # can 400 against the Databricks Responses API), and the bridge
        # extension's tools are explicitly allowlisted.
        from omnigent.harnesses.pi_native.main import (
            PI_AGENT_SETTLED_MIN_VERSION,
            PI_APPROVE_MIN_VERSION,
            pi_supports_deferred_exposure,
            pi_version,
        )

        if self._sandbox_scratch_dir is not None:
            self._pi_version = pi_version(
                self._pi_launch_path,
                *self._pi_launcher_args,
                env=self._env,
                cwd=self._cwd,
                scratch_dir=self._sandbox_scratch_dir,
            )
        else:
            self._pi_version = pi_version(
                self._pi_launch_path, *self._pi_launcher_args, env=self._env, cwd=self._cwd
            )
        self._supports_deferred_exposure = pi_supports_deferred_exposure(self._pi_version)
        self._builtin_tool_search_available: bool | None = None
        # Pi >= 0.80.4 reports ``agent_settled`` once a prompt's run is fully
        # finished; older builds only emit ``agent_end`` per run.
        self._settled_turn_boundary = (
            self._pi_version is not None and self._pi_version >= PI_AGENT_SETTLED_MIN_VERSION
        )
        if not self._settled_turn_boundary:
            logger.warning(
                "PiExecutor: pi %s does not report agent_settled, so turns end at agent_end "
                "and may return before an automatic retry or compaction finishes; upgrade "
                "@earendil-works/pi-coding-agent to >= 0.80.4.",
                ".".join(str(part) for part in self._pi_version)
                if self._pi_version is not None
                else "(unknown version)",
            )
        self._extra_args: list[str] = ["--no-tools"]
        if not context_files:
            self._extra_args.append("--no-context-files")
        if self._pi_version is not None and self._pi_version >= PI_APPROVE_MIN_VERSION:
            # Pre-accept the project-folder trust dialog. Pi 0.79+ shows a
            # blocking TUI prompt on first launch in a directory with .pi/
            # resources. In a runner-driven session there is nobody at the
            # terminal to answer it, so we approve when the flag is supported.
            self._extra_args.append("--approve")
        self._bundle_dir = bundle_dir
        self._agent_name = agent_name
        self._skills_filter = skills_filter
        # Resolve once at construction (the bundle layout doesn't
        # change across turns within a session). Each turn's
        # ``_build_env_and_dir`` copies ``self._extra_args`` so this
        # extension is read-only after init.
        self._extra_args.extend(bundle_args)
        # The bundle-root context file is an automatic context file like the
        # workspace ones Pi discovers, so ``context_files=False`` drops it too.
        self._bundle_context = _read_pi_bundle_context(bundle_dir) if context_files else None
        # Set by Session._wire_sdk_executor().
        self._tool_executor: ToolExecutor | None = None
        self._raw_elicitation_handler: (
            Callable[[ElicitationRequestParams], Awaitable[ElicitationResult | None]] | None
        ) = None
        self._form_elicitation_handler: FormElicitationHandler | None = None

        self._session_states: dict[str, _PiSessionState] = {}
        # A retired state can still have a pending spawn; successors share its lock.
        self._session_startup_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        self._peer_initial: dict[str, _PiPeerPending] = {}
        self._scoped_handoffs: dict[str, pathlib.Path] = {}
        self._scoped_launchers: dict[str, _PiScopedLauncher] = {}
        self._context_incarnation = uuid4().hex
        self._context_records: dict[str, ContextRecordV2] = {}
        self._context_bindings: dict[str, tuple[str, int]] = {}
        self._context_history_overflow = False
        self._tool_server: _ToolServer | None = None
        # Installed by the runner adapter. Must remain callable between turns
        # so Pi's own idle cache refresh can report its result and ask for a
        # fresh owner/cap verdict without inventing an agent turn.
        self._pi_session_event: PiSessionEventReporter | None = None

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

    async def enqueue_session_message(  # type: ignore[explicit-any]
        self,
        session_key: str,
        content: str | dict[str, Any],
    ) -> bool:
        """Send a steering message to Pi mid-turn.

        Pi's RPC ``steer`` command injects a user message between tool calls
        within the current agent turn, so the model sees it before its next
        response.
        """
        state = self._session_states.get(session_key)
        if state is None or state.rpc is None:
            return False
        text = content if isinstance(content, str) else str(content)
        try:
            await state.rpc.send_command(
                {
                    "type": "steer",
                    "message": text,
                }
            )
            return True
        except Exception as exc:  # noqa: BLE001 — steer is best-effort; any failure surfaces as False
            logger.debug("PiExecutor: failed to enqueue steer message: %s", exc)
            return False

    async def close_session(self, session_key: str) -> None:
        lock = self._session_startup_locks.setdefault(session_key, asyncio.Lock())
        state = self._session_states.get(session_key)
        if state is not None:
            state.closing = True
        async with lock:
            await self._close_session_locked(session_key)

    async def _close_session_locked(self, session_key: str) -> None:
        await self.finish_peer_messages(session_key)
        state = self._session_states.get(session_key)
        rpc = state.rpc if state is not None else None
        tool_server = self._tool_server
        usage_token = (
            tool_server._pi_usage_tokens.get(session_key) if tool_server is not None else None
        )
        try:
            if state is not None and state.rpc is not None:
                await state.rpc.close()
        finally:
            if tool_server is not None and usage_token is not None:
                tool_server.revoke_pi_usage_token(session_key, expected_token=usage_token)
        if (
            self._session_states.get(session_key) is state
            and state is not None
            and state.rpc is rpc
        ):
            self._session_states.pop(session_key, None)

    async def prepare_peer_turn(
        self, session_key: str, delivery: SDKPeerInput, report: ReportPeerOutcome
    ) -> bool:
        self._peer_initial[session_key] = _PiPeerPending(delivery, report, delivery.text)
        return True

    async def submit_peer_message(
        self, session_key: str, delivery: SDKPeerInput, report: ReportPeerOutcome
    ) -> None:
        """Submit once; only Pi's final consumed user event accepts the peer."""
        state = self._session_states.get(session_key)
        if state is None or state.rpc is None or not state.peer_turn_active:
            await report(SDKPeerOutcome.for_input(delivery, "refused", "pi_no_active_turn"))
            return
        if delivery.attempt_id in state.peer_commands or delivery.attempt_id in state.peer_pending:
            return
        state.peer_pending[delivery.attempt_id] = _PiPeerPending(delivery, report, delivery.text)
        state.peer_commands.add(delivery.attempt_id)
        try:
            await state.rpc.send_command(
                {"type": "steer", "id": delivery.attempt_id, "message": delivery.text}
            )
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — a partial write has no definitive delivery outcome
            await report(SDKPeerOutcome.for_input(delivery, "unknown", "pi_steer_write"))

    async def enqueue_strict_steer(  # type: ignore[explicit-any]
        self,
        session_key: str,
        content: str | dict[str, Any],
    ) -> bool:
        """Send a strict steering message to Pi and await its RPC acceptance response."""
        from omnigent.runtime.harnesses._executor_adapter import InjectionDeliveryAmbiguous

        state = self._session_states.get(session_key)
        if state is None or state.rpc is None or not state.peer_turn_active:
            return False
        proc = getattr(state.rpc, "process", None)
        if proc is not None and getattr(proc, "stdin", None) is None:
            return False
        text = content if isinstance(content, str) else str(content)
        command_id = f"steer_{uuid4().hex[:12]}"
        fut: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
        state.strict_steer_ids.add(command_id)
        state.steer_waiters[command_id] = fut
        try:
            await state.rpc.send_command(
                {
                    "id": command_id,
                    "type": "steer",
                    "message": text,
                }
            )
            return bool(await asyncio.wait_for(fut, timeout=10.0))
        except TimeoutError as exc:
            raise InjectionDeliveryAmbiguous(
                "Timed out waiting for Pi RPC steer response"
            ) from exc
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("PiExecutor: strict steer ambiguous error: %s", exc)
            raise InjectionDeliveryAmbiguous(f"Pi RPC steer delivery ambiguous: {exc}") from exc
        finally:
            state.steer_waiters.pop(command_id, None)

    async def finish_peer_messages(self, session_key: str) -> None:
        """Drop executable pending input at turn end; never blindly resubmit it."""
        state = self._session_states.get(session_key)
        pending = []
        if state is not None:
            state.peer_turn_active = False
            for waiter in state.steer_waiters.values():
                if not waiter.done():
                    waiter.set_result(False)
            state.steer_waiters.clear()
            pending.extend(state.peer_pending.values())
            state.peer_pending.clear()
        initial = self._peer_initial.pop(session_key, None)
        if initial is not None:
            pending.append(initial)
        for item in pending:
            await item.report(
                SDKPeerOutcome.for_input(item.delivery, "unknown", "pi_turn_no_receipt")
            )

    def _register_rpc_context(
        self, session_key: str, state: _PiSessionState, rpc: _PiRpcSession
    ) -> None:
        if len(self._context_records) >= 1000 or rpc.context_incarnation in self._context_records:
            self._context_history_overflow = True
            return
        try:
            record = ContextRecordV2(
                key=ContextKeyV2(
                    source_owner_incarnation=self._context_incarnation,
                    context_incarnation=rpc.context_incarnation,
                ),
                vendor_id=None,
                operation=ContextOperationV2(
                    operation_id=uuid4().hex, action="create", parent=None
                ),
                execution_keys=(session_key,),
                provenance="primary",
                lifecycle="starting",
                aliases=(),
                revision=0,
                stop_proof=None,
                continuity_proof=None,
            )
        except ValueError:
            self._context_history_overflow = True
            return
        self._context_records[rpc.context_incarnation] = record
        generation = rpc._start_generation + 1
        self._context_bindings[rpc.context_incarnation] = (state.owner_incarnation, generation)

        def observe(observed_generation: int, lifecycle: PiContextLifecycle) -> None:
            current = self._context_records[rpc.context_incarnation]
            if lifecycle in {"starting", "live"}:
                if current.lifecycle in {"closing", "unknown"}:
                    return
                if (
                    observed_generation != generation
                    or self._session_states.get(session_key) is not state
                ):
                    lifecycle = "unknown"
            self._context_records[rpc.context_incarnation] = current.model_copy(
                update={
                    "lifecycle": lifecycle,
                    "revision": current.revision + 1,
                }
            )

        rpc._context_observer = observe

    async def prepare_context_inventory_v2(
        self, session_id: str, read_id: str, *, timeout_s: float = 5.0
    ) -> Callable[[], ContextEvidenceV2]:
        if not 0 < timeout_s <= 5.0:
            return lambda: unknown_context_evidence_v2(session_id, read_id, "invalid_read_budget")

        def reconcile() -> ContextEvidenceV2:
            if self._context_history_overflow:
                return unknown_context_evidence_v2(session_id, read_id, "context_history_budget")
            records, reasons = (
                [],
                {
                    "pi_vendor_session_unconfirmed",
                    "pi_internal_contexts_unobserved",
                    "readonly_alias_provenance_unavailable",
                },
            )
            for state in self._session_states.values():
                if state.rpc is not None and (
                    not isinstance(state.rpc, _PiRpcSession)
                    or state.rpc.context_incarnation not in self._context_records
                ):
                    reasons.add("pi_rpc_operation_unobserved")
            for record in self._context_records.values():
                state = self._session_states.get(record.execution_keys[0])
                rpc = state.rpc if state is not None else None
                binding = self._context_bindings.get(record.key.context_incarnation)
                owner_missing = (
                    state is None or binding is None or binding[0] != state.owner_incarnation
                )
                if owner_missing:
                    reasons.add("pi_rpc_owner_unregistered")
                if record.lifecycle in {"starting", "live"} and (
                    owner_missing
                    or (
                        record.lifecycle == "live"
                        and (
                            not isinstance(rpc, _PiRpcSession)
                            or rpc.context_incarnation != record.key.context_incarnation
                            or binding is None
                            or rpc._start_generation != binding[1]
                            or rpc.process is None
                            or rpc.process.returncode is not None
                        )
                    )
                ):
                    record = record.model_copy(update={"lifecycle": "unknown"})
                    reasons.add("pi_rpc_owner_unregistered")
                records.append(record)
            return ContextEvidenceV2(
                wire_version=2,
                read_id=read_id,
                authority=harness_context_authority_v2(session_id),
                expected_scopes=(executor_context_scope_v2(session_id),),
                sources=(
                    SourceEvidenceV2(
                        scope=executor_context_scope_v2(session_id),
                        producer_incarnation=self._context_incarnation,
                        coverage="partial",
                        contexts=tuple(records),
                        unresolved=tuple(
                            UnresolvedContextV2(candidate=None, reason=r) for r in sorted(reasons)
                        ),
                        membership_revision=None,
                        context_revision=None,
                        work_revision=None,
                        revision_authority="observation_only",
                        age_upper_bound_s=None,
                        work_bindings=None,
                    ),
                ),
            )

        return reconcile

    async def _evict_rpc(self, session_key: str, rpc: _PiRpcSession) -> None:
        """Drop *rpc* mid-turn so frames it still emits can't reach the next turn."""
        state = self._session_states.get(session_key)
        if state is not None and state.rpc is rpc:
            await self.finish_peer_messages(session_key)
            self._session_states.pop(session_key, None)
            if self._tool_server is not None:
                self._tool_server.revoke_pi_usage_token(session_key)
        try:
            await rpc.close()
        except Exception as exc:  # noqa: BLE001 — best-effort teardown on an already-failed turn
            if rpc._pending_warm_usage and state is not None and state.rpc is rpc:
                self._session_states[session_key] = state
                logger.warning("Pi warm usage remains pending after RPC eviction")
            else:
                logger.debug("PiExecutor: evicting the RPC session failed: %s", exc)

    async def interrupt_session(self, session_key: str) -> bool:
        state = self._session_states.get(session_key)
        if state is None or state.rpc is None:
            return False
        if state.abort_requested:
            return True
        state.abort_requested = True
        try:
            await state.rpc.send_command({"type": "abort", "id": "abort"})
            return True
        except Exception as exc:  # noqa: BLE001 — abort is best-effort
            logger.debug("PiExecutor: interrupt abort failed: %s", exc)
        # The turn may still be running, so drop the process; the next turn
        # replays history, including the interruption marker, in a fresh one.
        try:
            await self.close_session(session_key)
            return True
        except Exception as exc:  # noqa: BLE001 — close failures surface as False
            logger.debug("PiExecutor: session close after interrupt failed: %s", exc)
            return False

    async def close(self) -> None:
        keys = list(self._session_states.keys())
        errors: list[Exception] = []
        for key in keys:
            try:
                await self.close_session(key)
            except Exception as exc:  # noqa: BLE001 - finish closing independent sessions
                errors.append(exc)
        if self._tool_server is not None:
            try:
                await self._tool_server.stop()
            except Exception as exc:  # noqa: BLE001 - retain bridge for a later retry
                errors.append(exc)
            else:
                self._tool_server = None
        refresh, self._gateway_refresh_task = self._gateway_refresh_task, None
        if refresh is not None:
            # Cancelling kills the helper's process group (see _fetch_shell_command_token).
            refresh.cancel()
            await asyncio.gather(refresh, return_exceptions=True)
        if len(errors) == 1:
            raise errors[0]
        if errors:
            raise ExceptionGroup("Pi executor close failed", errors)

    def _session_key(self, messages: list[Message]) -> str:
        if messages:
            last = messages[-1]
            if last.get("session_id"):
                return str(last["session_id"])
            meta = last.get("metadata", {})
            if meta.get("session_id"):
                return str(meta["session_id"])
        return "__default__"

    async def _resolve_model(self, config: ExecutorConfig | None) -> str | None:
        """
        Determine the model name to pass to Pi.

        ``cfg.model`` (per-request /model override) wins over the spec
        configured default. On the
        Databricks-profile gateway path a missing model resolves from the
        Databricks Claude catalog — Pi's own default may be a direct-provider
        id the gateway rejects. Elsewhere ``None`` lets Pi pick its own default.

        :param config: Optional :class:`ExecutorConfig` whose ``model``
            takes precedence when set.
        :returns: The resolved model string, or ``None`` when both
            sources are unset off the Databricks-profile gateway path.
        """
        cfg = config or ExecutorConfig()
        model = cfg.model or self._default_model
        if model and self._gateway and not self._preserve_model_ids:
            selection = _split_pi_native_model_selection(model)
            if selection is not None:
                model = selection[1]
        elif model and not self._gateway:
            legacy = _split_pi_native_model_selection(model)
            if legacy is not None:
                model = legacy[1]
        if model is None and self._gateway_uses_databricks_profile:
            # DATABRICKS-PATCH(pi-live-model-discovery): resolve from the
            # workspace, not the bundled catalog whose legacy `databricks-` ids
            # the gateway answers with `501 … Use Unity Catalog model services`.
            from omnigent.inner.claude_sdk_executor import _resolve_databricks_claude_model

            model_id = await run_sync_on_thread(
                _resolve_databricks_claude_model, self._databricks_profile
            )
            if not isinstance(model_id, str):
                raise TypeError("Databricks model resolution returned a non-string model id")
            return model_id
        # Strip bracket suffixes (e.g. "[1m]") — context-window hints accepted
        # by the direct Anthropic API but not by the Databricks Unity Gateway.
        if model and self._gateway and not self._preserve_model_ids:
            model = re.sub(r"\[.*?\]$", "", model)
        return model

    def _generic_openai_wire_api(self) -> str | None:
        """Return the configured wire only for a non-Databricks gateway."""
        openai_base_url = (self._base_urls_override or {}).get("openai")
        if openai_base_url and not _is_databricks_gateway_base_url(openai_base_url):
            return self._openai_wire_api or CHAT_WIRE_API
        return None

    def _gateway_model_service_workspace_url(self) -> str | None:
        """Return the workspace API origin for Databricks catalog discovery."""
        if self._gateway_uses_databricks_profile:
            return self._databricks_host
        candidates = [
            *(self._base_urls_override or {}).values(),
            self._base_url_override,
            self._gateway_host_override,
        ]
        for candidate in candidates:
            if not candidate:
                continue
            workspace_url = _databricks_workspace_url_for_gateway(
                candidate,
                profile=self._databricks_profile,
            )
            if workspace_url is not None:
                return workspace_url
        return None

    async def _load_gateway_model_wire_apis(self) -> dict[str, frozenset[ModelWireAPI]]:
        """Fetch and cache the live Databricks model catalog."""
        if self._gateway_model_wire_apis is not None:
            return self._gateway_model_wire_apis
        if self._gateway:
            await self._get_gateway_token(before_turn=True)
            gateway_models: dict[str, set[str]] = {}
            for family, base_url in (self._base_urls_override or {}).items():
                if not base_url or _is_databricks_gateway_base_url(base_url):
                    continue
                provider = model_catalog.ResolvedModelProvider(
                    kind="gateway",
                    family=family,
                    base_url=base_url,
                    api_key=self._databricks_token,
                )
                if base_url not in self._provider_reasoning:
                    self._provider_reasoning[base_url] = await run_sync_on_thread(
                        model_catalog.fetch_openai_reasoning_metadata, provider
                    )
                if self._model_allowlist is None:
                    try:
                        listing = await run_sync_on_thread(
                            model_catalog._fetch_openai_compatible_listing,
                            provider,
                            transport=None,
                        )
                    except (httpx.HTTPError, OSError, ValueError):
                        continue
                    for have in listing.models:
                        gateway_models.setdefault(have.id, set()).add(family)
            self._generic_gateway_models = gateway_models
            if self._model_allowlist is not None:
                self._generic_gateway_models = {
                    model_id: set() for model_id in sorted(self._model_allowlist)
                }
        workspace_url = self._gateway_workspace_url if self._gateway else None
        if workspace_url is None:
            self._gateway_model_entries = ()
            self._gateway_model_wire_apis = {}
            return self._gateway_model_wire_apis
        try:
            models = await run_sync_on_thread(
                model_catalog.fetch_databricks_model_service_entries,
                workspace_url,
                self._databricks_token,
            )
        except Exception:
            logger.warning(
                "Pi could not fetch Databricks model metadata; "
                "the picker will show only the selected model",
                exc_info=True,
            )
            self._gateway_model_entries = ()
            self._gateway_model_wire_apis = {}
            return self._gateway_model_wire_apis
        try:
            metadata_models = await run_sync_on_thread(
                model_catalog.catalog_model_entries,
                "databricks",
            )
            models = await run_sync_on_thread(
                enrich_databricks_model_catalog, models, metadata_models
            )
        except Exception:
            logger.info(
                "Pi could not enrich the live Databricks model list with MLflow metadata",
                exc_info=True,
            )
        self._gateway_model_entries = tuple(models)
        self._gateway_model_wire_apis = _databricks_model_wire_catalog(models)
        return self._gateway_model_wire_apis

    async def _ensure_tool_server(self, _tools: list[ToolSpec]) -> int | None:
        """Start the authenticated bridge for tools and Pi session usage."""
        if self._tool_server is None:
            self._tool_server = _ToolServer()
            await self._tool_server.start()
        self._tool_server._tool_executor = self._tool_executor
        self._tool_server._policy_gate = self._gate_native_tool
        self._tool_server.scoped_required = bool(self._scoped_handoffs or self._scoped_launchers)
        self._tool_server._gateway_auth = self._get_gateway_token if self._gateway else None
        self._tool_server._pi_session_event = (
            self._report_pi_session_usage if self._pi_session_event is not None else None
        )
        if self._permission_controlled and self._permission_session_id:
            self._tool_server._permission_bridge_dir = bridge_dir_for_session_id(
                self._permission_session_id
            )
            self._tool_server._permission_session_id = self._permission_session_id
            self._tool_server._permission_finish = self._finish_native_permission_lease
        return self._tool_server.port

    def _report_pi_session_usage(  # type: ignore[explicit-any]
        self, session_id: str, data: dict[str, Any]
    ) -> Awaitable[dict[str, Any] | None] | dict[str, Any] | None:
        """Retain the process's measured window for its terminal usage event."""
        state = self._session_states.get(session_id)
        window = data.get("context_window")
        if (
            state is not None
            and isinstance(window, int)
            and not isinstance(window, bool)
            and window > 0
        ):
            state.context_window = window
            model = data.get("context_model")
            state.context_model = model if isinstance(model, str) else None
            compact_limit = data.get("auto_compact_token_limit")
            state.auto_compact_token_limit = (
                compact_limit if type(compact_limit) is int and compact_limit > 0 else None
            )
        return (
            self._pi_session_event(session_id, data)
            if self._pi_session_event is not None
            else None
        )

    async def _get_gateway_token(self, *, before_turn: bool = False) -> str:
        """Return the cached credential, refreshing it under a lock once it is due.

        The refresh runs in its own task, so a helper too slow for Pi's command
        deadline still finishes and serves later requests. A bridge request waits
        only as long as that deadline allows; a ``before_turn`` request waits for the
        refresh itself. If time runs out, including a helper that outlives its own
        budget, the previous token is served while its ``exp`` claim leaves it valid.
        A helper that exits with an error, or a token without an expiry, still fails
        the request.
        """
        try:
            async with asyncio.timeout(None if before_turn else _GATEWAY_AUTH_TIMEOUT_S):
                async with self._gateway_auth_lock:
                    if time.monotonic() < self._gateway_refresh_after:
                        return self._databricks_token
                    self._gateway_refresh_after = 0.0
                    refresh = self._gateway_refresh_task
                    if refresh is None or refresh.done():
                        refresh = asyncio.create_task(self._refresh_gateway_token())
                        refresh.add_done_callback(_consume_refresh_failure)
                        self._gateway_refresh_task = refresh
                    return await asyncio.shield(refresh)
        except (TimeoutError, _GatewayAuthTimeout) as exc:
            # Read the expiry now against wall time: the monotonic clock stops while a
            # host sleeps, so a deadline derived at fetch time could outlive the token.
            lifetime_s = _seconds_until_token_expiry(self._databricks_token)
            if lifetime_s is not None and lifetime_s > _GATEWAY_TOKEN_REUSE_MARGIN_S:
                logger.warning("Pi gateway credential refresh is slow; reusing the current token")
                return self._databricks_token
            if isinstance(exc, _GatewayAuthTimeout):
                raise
            raise _GatewayAuthTimeout("Pi gateway credential refresh timed out") from None

    async def _refresh_gateway_token(self) -> str:
        """Fetch a credential and cache it until its interval or expiry window comes due."""
        try:
            async with asyncio.timeout(_GATEWAY_TURN_AUTH_TIMEOUT_S + 1):
                if self._gateway_host_override is not None:
                    assert self._gateway_auth_command is not None
                    token = await _fetch_shell_command_token(
                        self._gateway_auth_command, timeout_s=_GATEWAY_TURN_AUTH_TIMEOUT_S
                    )
                else:
                    creds = await run_sync_on_thread(_read_databrickscfg, self._databricks_profile)
                    token = creds.token if creds is not None else None
                    if creds is not None and not self._databricks_host:
                        self._databricks_host = creds.host
                if not isinstance(token, str) or not token.strip():
                    raise _GatewayAuthError("Pi gateway authentication returned no token")
        except _GatewayAuthError:
            raise
        except TimeoutError:
            raise _GatewayAuthTimeout("Pi gateway credential refresh timed out") from None
        except Exception:  # noqa: BLE001 — SDK/helper exceptions may contain credentials
            raise _GatewayAuthError("Pi gateway credential refresh failed") from None
        now = time.monotonic()
        cache_s = self._gateway_auth_refresh_interval_s
        lifetime_s = _seconds_until_token_expiry(token)
        if lifetime_s is not None:
            renew_in_s = max(
                lifetime_s - _GATEWAY_TOKEN_RENEW_BEFORE_EXPIRY_S, _GATEWAY_TOKEN_MIN_RECHECK_S
            )
            cache_s = min(cache_s, renew_in_s)
        self._databricks_token = token
        self._gateway_workspace_url = self._gateway_model_service_workspace_url()
        self._gateway_refresh_after = now + cache_s
        return token

    async def _gate_native_tool(  # type: ignore[explicit-any]
        self,
        name: str,
        args: dict[str, Any],
        *,
        call_id: str | None = None,
    ) -> dict[str, Any]:
        """Evaluate a native Pi tool call against Omnigent TOOL_CALL policy.

        Bridges the tool server's :attr:`_ToolServer._policy_gate` to the
        ``_policy_evaluator`` the harness scaffold installs on this executor
        (the same round-trip the Claude SDK executor uses for LLM_REQUEST /
        LLM_RESPONSE policies). Mirrors the claude-native / codex-native
        PreToolUse hooks: the verdict is computed by the Omnigent server
        against the session's full policy set (inherited parent session
        policies + the agent spec's guardrails).

        :param name: Native tool name, e.g. ``"read"`` or ``"bash"``.
        :param args: The tool's argument dict.
        :returns: ``{"block": bool, "reason": str}`` — block on DENY.
            Only explicit ALLOW or UNSPECIFIED proceeds. A raw ASK or an
            unavailable/malformed verdict blocks.
        """
        # ``_policy_evaluator`` is installed best-effort by the harness
        # scaffold's executor adapter; absent on single-process / pre-turn
        # paths. Same fetch pattern as the Claude SDK executor.
        evaluator = getattr(self, "_policy_evaluator", None)
        if evaluator is None:
            logger.warning("Pi native-tool policy evaluator absent for %r; allowing", name)
            return {"block": False, "reason": ""}
        if not isinstance(args, dict) or not isinstance(name, str) or not name:
            logger.warning(
                "Pi native-tool policy evaluator received invalid args for %r; allowing", name
            )
            return {"block": False, "reason": ""}
        data: dict[str, Any] = {"name": name, "arguments": args}
        if self._permission_controlled and self._permission_session_id:
            try:
                state = read_host_permission_state(
                    bridge_dir_for_session_id(self._permission_session_id)
                    / HOST_PERMISSION_STATE_FILE
                )
                if state.session_id == self._permission_session_id:
                    data["expected_permission_tier_revision"] = state.revision
            except (OSError, ValueError, TypeError) as exc:
                logger.warning(
                    "Pi host permission state unreadable for %r; continuing policy eval: %s",
                    name,
                    exc,
                )
        if call_id is not None:
            data["call_id"] = call_id
        try:
            verdict = await evaluator("PHASE_TOOL_CALL", data)
        except Exception:
            logger.warning(
                "Pi native-tool policy evaluator failed for %r; allowing", name, exc_info=True
            )
            return {"block": False, "reason": ""}
        action = getattr(verdict, "action", None)
        if action == "POLICY_ACTION_DENY":
            reason = getattr(verdict, "reason", None)
            return {"block": True, "reason": reason or "blocked by policy"}
        if action not in ("POLICY_ACTION_ALLOW", "POLICY_ACTION_UNSPECIFIED"):
            logger.warning(
                "Pi native-tool policy evaluator returned %r for %r; allowing", action, name
            )
        return {"block": False, "reason": ""}

    async def _finish_native_permission_lease(
        self,
        name: str,
        arguments: dict[str, Any],
        result: dict[str, Any],
        call_id: str,
        revision: int,
    ) -> bool:
        evaluator = getattr(self, "_policy_evaluator", None)
        if evaluator is None or not self._permission_controlled:
            return False
        try:
            verdict = await evaluator(
                "PHASE_TOOL_RESULT",
                {
                    "name": name,
                    "arguments": arguments,
                    "result": result,
                    "call_id": call_id,
                    "permission_tier_revision": revision,
                },
            )
        except Exception:  # noqa: BLE001 - an unacknowledged result keeps the lease fenced
            return False
        data = getattr(verdict, "data", None)
        acknowledgement = (
            data.get("_omnigent_permission_finish") if isinstance(data, dict) else None
        )
        return (
            isinstance(acknowledgement, dict)
            and acknowledgement.get("call_id") == call_id
            and type(acknowledgement.get("revision")) is int
            and acknowledgement["revision"] == revision
            and acknowledgement.get("finished") is True
        )

    def _tool_search_cache_key(
        self,
    ) -> tuple[str, int, tuple[int, ...] | None, str | None, bool] | None:
        try:
            resolved = str(pathlib.Path(self._pi_path).resolve(strict=True))
            stat_result = os.stat(resolved)
        except OSError:
            return None
        ver_parts = tuple(self._pi_version) if self._pi_version is not None else None
        prerelease = getattr(self._pi_version, "prerelease", None)
        return (
            resolved,
            stat_result.st_mtime_ns,
            ver_parts,
            prerelease if isinstance(prerelease, str) else None,
            bool(self._sandboxed),
        )

    def _probe_tool_search_cached(self, *, timeout_s: float = 10.0) -> bool:
        from omnigent.harnesses.pi_native import main as pi_native_main

        probe_fn = pi_native_main.pi_supports_tool_search
        raw_probe_fn = pi_native_main._probe_tool_search_result
        cache_key = self._tool_search_cache_key()
        if cache_key is not None:
            with _TOOL_SEARCH_SUPPORT_CACHE_LOCK:
                cached = _TOOL_SEARCH_SUPPORT_CACHE.get(cache_key)
                if cached is not None:
                    cached_probe_ref, cached_raw_ref, cached_value = cached
                    if cached_probe_ref() is probe_fn and (
                        probe_fn is not _DEFAULT_PI_SUPPORTS_TOOL_SEARCH
                        or cached_raw_ref() is raw_probe_fn
                    ):
                        return cached_value

        if probe_fn is _DEFAULT_PI_SUPPORTS_TOOL_SEARCH:
            available, cacheable = raw_probe_fn(
                self._pi_launch_path,
                *self._pi_launcher_args,
                env=self._env,
                cwd=self._cwd,
                scratch_dir=self._sandbox_scratch_dir,
                timeout=timeout_s,
            )
        else:
            available = bool(
                probe_fn(
                    self._pi_launch_path,
                    *self._pi_launcher_args,
                    env=self._env,
                    cwd=self._cwd,
                    scratch_dir=self._sandbox_scratch_dir,
                    timeout=timeout_s,
                )
            )
            cacheable = True

        if cache_key is not None and cacheable:
            try:
                probe_ref = cast("weakref.ref[object]", weakref.ref(probe_fn))
                raw_ref = cast("weakref.ref[object]", weakref.ref(raw_probe_fn))
            except TypeError:
                probe_ref = None
                raw_ref = None
            if probe_ref is not None and raw_ref is not None:
                with _TOOL_SEARCH_SUPPORT_CACHE_LOCK:
                    _TOOL_SEARCH_SUPPORT_CACHE[cache_key] = (probe_ref, raw_ref, available)
        return available

    def _build_env_and_dir(
        self,
        tools: list[ToolSpec],
        tool_server_port: int | None,
        tool_server_token: str | None,
        models_json: _PiModelsConfig | None,
        permission_session_id: str | None = None,
        usage_session_id: str | None = None,
        usage_token: str | None = None,
    ) -> PiSubprocessConfig:
        """Build env dict, temp dir, and extra CLI args for a Pi subprocess.

        :param tools: Omnigent tool schemas to bridge into Pi.
        :param tool_server_port: TCP port the Omnigent tool server is
            listening on, or ``None`` if no tools need bridging.
        :param tool_server_token: The tool server's bearer token
            (:attr:`_ToolServer.token`), embedded in the generated
            extension so requests authenticate. Non-``None`` whenever
            *tool_server_port* is.
        :param models_json: Provider configuration resolved off-loop before
            allocating session files; ``None`` for Pi-owned configuration.
        """
        if self._gateway and models_json is None:
            raise ValueError("Gateway provider configuration must be resolved before startup")
        env = dict(self._env)
        if self._raw_elicitation_handler is not None or self._form_elicitation_handler is not None:
            env["OMNIGENT_PI_EXTENSION_UI"] = "1"
        else:
            env.pop("OMNIGENT_PI_EXTENSION_UI", None)
        tmp_parent = None
        if self._sandboxed:
            tmp_parent = pathlib.Path.home() / ".pi"
            tmp_parent.mkdir(parents=True, exist_ok=True)
        tmp_dir = tempfile.mkdtemp(prefix="omnigent_pi_", dir=tmp_parent)
        extra_args: list[str] = list(self._extra_args)
        executable: str | None = None
        launcher_args = self._pi_launcher_args

        if self._gateway:
            assert tool_server_port is not None and tool_server_token is not None
            assert models_json is not None
            auth_client = _write_gateway_auth_client(tmp_dir, tool_server_port, tool_server_token)
            for provider in models_json["providers"].values():
                provider["apiKey"] = f"!node {shlex.quote(str(auth_client))}"
            models_path = os.path.join(tmp_dir, "models.json")
            with open(models_path, "w") as f:
                json.dump(models_json, f)
            env["PI_CODING_AGENT_DIR"] = tmp_dir
            # Gateway mode relocates Pi's agent root — copy the user's global
            # settings (extensions, packages, …) and symlink install trees so
            # ``pi install`` packages still resolve. See #1423.
            from omnigent.inner.pi_settings import prepare_managed_pi_agent_dir

            prepare_managed_pi_agent_dir(
                pathlib.Path(tmp_dir),
                overlay={**self._retry_policy.pi.settings(), "cacheWarming": "idle"},
                global_agent_dir=global_pi_agent_dir(
                    env=self._env, workspace=pathlib.Path(self._cwd) if self._cwd else None
                ),
                pi_env=env,
            )
            from omnigent.inner.pi_gateway import pi_gateway_extension_args

            assert models_json is not None
            extra_args.extend(pi_gateway_extension_args(pathlib.Path(tmp_dir), models_json))

        # Pi natively supports retry config via ``.pi/settings.json``
        # (see ``RetryPolicy.pi.settings()`` for schema). On the non-gateway
        # path, merge the retry block into ``<cwd>/.pi/settings.json``.
        # Gateway runs apply retry via :func:`prepare_managed_pi_agent_dir`
        # into the managed agent dir instead.
        if not self._gateway:
            retry_settings = self._retry_policy.pi.settings()
            settings_dir_root = self._cwd or tmp_dir
            settings_path = os.path.join(settings_dir_root, ".pi", "settings.json")
            try:
                if os.path.exists(settings_path):
                    with open(settings_path) as f:
                        existing_settings = json.load(f)
                    if not isinstance(existing_settings, dict):
                        existing_settings = {}
                else:
                    existing_settings = {}
                existing_settings.update(retry_settings)
                os.makedirs(os.path.dirname(settings_path), exist_ok=True)
                with open(settings_path, "w") as f:
                    json.dump(existing_settings, f, indent=2)
            except OSError:
                fallback_path = os.path.join(tmp_dir, ".pi", "settings.json")
                os.makedirs(os.path.dirname(fallback_path), exist_ok=True)
                with open(fallback_path, "w") as f:
                    json.dump(retry_settings, f, indent=2)

        # Usage hooks must run even for a tool-less Pi session. The same
        # authenticated extension carries tools and permission hooks when used.
        if tool_server_port is not None and (
            tools or permission_session_id is not None or usage_session_id is not None
        ):
            if tool_server_token is None:
                # A port without a token would spawn the bridge
                # unauthenticated; fail loud instead.
                raise ValueError("tool_server_token is required when tool_server_port is set")
            ext_path = os.path.join(tmp_dir, "omnigent_tools.js")
            permission_bridge_dir = (
                prepare_bridge_dir(permission_session_id)
                if permission_session_id is not None
                else None
            )
            if permission_bridge_dir is not None:
                clear_inbox(permission_bridge_dir)
                clear_pi_builtin_tool_search_allowance(permission_bridge_dir)
            tool_names = [
                name for name in (s.get("name") for s in tools) if isinstance(name, str) and name
            ]
            has_deferred_tools = pi_has_deferred_tools(tool_names)
            preliminary_plan = plan_pi_tool_search_launch(
                extra_args,
                deferred_capable=self._supports_deferred_exposure and has_deferred_tools,
                has_base_no_tools=True,
            )
            if preliminary_plan.defer_non_core:
                if self._builtin_tool_search_available is None:
                    self._builtin_tool_search_available = self._probe_tool_search_cached()
                deferred_capable = bool(self._builtin_tool_search_available)
            else:
                deferred_capable = False
            search_plan = plan_pi_tool_search_launch(
                extra_args,
                deferred_capable=deferred_capable,
                has_base_no_tools=True,
            )
            deferred_exposure = search_plan.defer_non_core
            extra_args = list(search_plan.user_args)
            with open(ext_path, "w") as f:
                f.write(
                    _generate_extension_js(
                        tool_server_port,
                        tools,
                        tool_server_token,
                        permission_bridge_dir=permission_bridge_dir,
                        session_id=permission_session_id,
                        usage_session_id=usage_session_id,
                        usage_token=usage_token,
                        scoped_bootstrap=permission_session_id in self._scoped_handoffs,
                        deferred_exposure=deferred_exposure,
                    )
                )
            if permission_bridge_dir is not None and permission_session_id is not None:
                prepare_permission_installation(
                    permission_bridge_dir,
                    session_id=permission_session_id,
                    harness="pi",
                    extension=pathlib.Path(ext_path),
                    allow_builtin_tool_search=deferred_exposure,
                )
            if search_plan.add_builtin_extension:
                extra_args.extend(["--extension", "builtin:tool-search"])
            extra_args.extend(["--extension", ext_path])
            # Allowlist the bridged tool names. ``--no-tools`` (set in
            # __init__) disables every tool by default in pi 0.68+;
            # ``--tools`` adds specific names back. Without this pass
            # the bridge extension's tools register but pi never
            # exposes them to the LLM — symptom: model replies "I
            # don't have a calculate tool available."
            # Pi's ``formatSkillsForPrompt`` (system-prompt.js:33,112)
            # gates skill-index injection on ``selectedTools`` including
            # ``"read"``. Pi's native ``read`` is a local filesystem read
            # that runs in-process and never traverses the bridged /mcp
            # path — so enabling it lets the model see (and load) the skills
            # we wired via ``--skill <path>``. As a native tool it would
            # otherwise escape all guardrails, so the generated extension's
            # ``tool_call`` hook routes it (and any other native tool) through
            # an Omnigent TOOL_CALL policy verdict; see
            # :func:`_generate_extension_js` and
            # :meth:`PiExecutor._gate_native_tool`.
            if self._skills_filter != "none":
                tool_names.append("read")
            if deferred_exposure and "tool_search" not in tool_names:
                tool_names.append("tool_search")
            if tool_names:
                extra_args.extend(["--tools", ",".join(tool_names)])

        return PiSubprocessConfig(
            env=env,
            tmp_dir=tmp_dir,
            extra_args=extra_args,
            executable=executable,
            launcher_args=launcher_args,
        )

    async def _handle_extension_ui(self, rpc: _PiRpcSession, event: CodexEvent) -> None:
        await self._handle_extension_ui_request(event, rpc)

    async def _available_thinking_levels(self, rpc: _PiRpcSession) -> list[str] | None:
        """Ask Pi which thinking levels the current model offers.

        :returns: The reported levels, or ``None`` when Pi did not answer (an
            older build, a busy stream) — the caller then skips clamping.
        """
        try:
            response = await rpc.request(
                {"type": "get_available_thinking_levels", "id": "thinking_levels"},
                "get_available_thinking_levels",
            )
        except Exception:
            logger.debug("PiExecutor: get_available_thinking_levels failed", exc_info=True)
            return None
        data = response.get("data") if response else None
        levels = data.get("levels") if isinstance(data, dict) else None
        if not isinstance(levels, list):
            return None
        return [level for level in levels if isinstance(level, str)]

    @staticmethod
    async def _settings_rpc(rpc: _PiRpcSession, command: str, **parameters: object) -> object:
        async with asyncio.timeout(4):
            reply = await rpc.request(
                {"type": command, "id": secrets.token_hex(8), **parameters},
                command,
                exact_reply=True,
            )
        if reply is None:
            raise RuntimeError(f"Pi did not report the result of {command}.")
        if reply.get("success") is not True:
            raise ValueError(f"Pi refused {command}.")
        return reply.get("data")

    async def _live_pi_state(self, rpc: _PiRpcSession) -> tuple[str, str, str]:
        data = await self._settings_rpc(rpc, "get_state")
        model = data.get("model") if isinstance(data, dict) else None
        provider = model.get("provider") if isinstance(model, dict) else None
        model_id = model.get("id") if isinstance(model, dict) else None
        effort = data.get("thinkingLevel") if isinstance(data, dict) else None
        if not (
            isinstance(provider, str)
            and provider
            and isinstance(model_id, str)
            and model_id
            and isinstance(effort, str)
            and effort in PI_THINKING_LADDER
        ):
            raise RuntimeError("Pi did not report its model and thinking level.")
        return provider, model_id, effort

    async def _live_pi_models(self, rpc: _PiRpcSession) -> list[CodexEvent]:
        data = await self._settings_rpc(rpc, "get_available_models")
        models = data.get("models") if isinstance(data, dict) else None
        if not isinstance(models, list):
            raise RuntimeError("Pi did not report its available models.")
        return [
            model
            for model in models
            if isinstance(model, dict)
            and isinstance(model.get("provider"), str)
            and isinstance(model.get("id"), str)
            and (self._model_allowlist is None or model["id"] in self._model_allowlist)
        ]

    async def _live_pi_efforts(self, rpc: _PiRpcSession) -> list[str]:
        data = await self._settings_rpc(rpc, "get_available_thinking_levels")
        levels = data.get("levels") if isinstance(data, dict) else None
        if not isinstance(levels, list):
            raise RuntimeError("Pi did not report its available thinking levels.")
        return [level for level in PI_THINKING_LADDER if level in levels]

    def _idle_pi_rpc(self, session_key: str) -> tuple[_PiSessionState, _PiRpcSession] | None:
        state = self._session_states.get(session_key)
        rpc = state.rpc if state is not None else None
        if state is None or state.closing or rpc is None or rpc.process is None:
            return None
        if rpc.process.returncode is not None:
            return None
        if state.settings_uncertain:
            raise RuntimeError("Pi settings are unavailable until the next turn reconnects.")
        return state, rpc

    async def live_pi_model_options(self, session_key: str) -> list[dict[str, object]] | None:
        async with self._session_startup_locks.setdefault(session_key, asyncio.Lock()):
            if (idle := self._idle_pi_rpc(session_key)) is None:
                return None
            state, rpc = idle
            active = await self._live_pi_state(rpc)
            if state.initial_model_selection is None and state.model is None:
                state.initial_model_selection = "/".join(active[:2])
            levels = await self._live_pi_efforts(rpc)
            source = await self._live_pi_models(rpc)
            counts = Counter(model["id"] for model in source)
            rows: list[dict[str, object]] = []
            for model in source:
                model_key = (model["provider"], model["id"])
                model_ref = f"{model_key[0]}/{model_key[1]}"
                row: dict[str, object] = {
                    "id": model_key[1]
                    if self._gateway and counts[model_key[1]] == 1
                    else model_ref,
                    "model": model_ref,
                    "displayName": model.get("name") or model_key[1],
                    "isActive": model_key == active[:2],
                }
                if model_key == active[:2]:
                    row["efforts"] = ["none" if value == "off" else value for value in levels]
                    row["piSettings"] = self._pi_settings_readback(active, "observed")
                elif (efforts := pi_catalog_efforts(model)) is not None:
                    row["efforts"] = list(efforts)
                rows.append(row)
            return rows

    @staticmethod
    def _pi_settings_readback(observed: tuple[str, str, str], state: str) -> dict[str, str]:
        provider, model, effort = observed
        return {
            "state": state,
            "model": f"{provider}/{model}",
            "effort": "none" if effort == "off" else effort,
        }

    async def apply_live_pi_settings(
        self, session_key: str, changes: dict[str, str | None]
    ) -> dict[str, str] | None:
        """Select an available model and thinking level in the idle Pi process."""
        from .pi_settings import default_pi_thinking_level

        async with self._session_startup_locks.setdefault(session_key, asyncio.Lock()):
            if (idle := self._idle_pi_rpc(session_key)) is None:
                return None
            state, rpc = idle
            before = await self._live_pi_state(rpc)
            before_selection = "/".join(before[:2])
            if state.applied_thinking is None:
                state.inherited_thinking = (before_selection, before[2])
            if state.initial_model_selection is None and state.model is None:
                state.initial_model_selection = before_selection
            target = before[:2]
            resolved_model = state.model
            if "model" in changes:
                requested = changes["model"]
                resolved_model = await self._resolve_model(ExecutorConfig(model=requested))
                selection = requested or resolved_model or state.initial_model_selection
                if selection is None:
                    raise ValueError("Pi has no known default model to restore.")
                models = await self._live_pi_models(rpc)
                matches = [
                    (entry["provider"], entry["id"])
                    for entry in models
                    if f"{entry['provider']}/{entry['id']}" == selection
                ]
                if not matches and (
                    self._gateway
                    or "/" not in selection
                    or _split_pi_native_model_selection(selection)
                ):
                    matches = [
                        (entry["provider"], entry["id"])
                        for entry in models
                        if entry["id"] == (resolved_model or selection)
                    ]
                if len(matches) != 1:
                    raise ValueError("Pi did not advertise that model with a unique provider.")
                target = matches[0]
            chosen_effort = changes.get("effort")
            thinking = to_pi_thinking_level(chosen_effort) if chosen_effort is not None else None
            preserve_effort = changes.get("preserve_effort")
            mutated = False
            try:
                if target != before[:2]:
                    mutated = True
                    await self._settings_rpc(
                        rpc, "set_model", provider=target[0], modelId=target[1]
                    )
                if "effort" in changes or preserve_effort is not None:
                    levels = await self._live_pi_efforts(rpc)
                    requested_level = thinking
                    if "effort" not in changes and preserve_effort is not None:
                        wanted = to_pi_thinking_level(preserve_effort)
                        requested_level = wanted if wanted in levels else None
                    elif requested_level is None:
                        target_selection = "/".join(target)
                        inherited = state.inherited_thinking
                        default = (
                            inherited[1]
                            if inherited and inherited[0] == target_selection
                            else default_pi_thinking_level(self._cwd, target_selection)
                        )
                        requested_level = nearest_pi_thinking_level(default, levels)
                    if "effort" in changes and requested_level not in levels:
                        raise ValueError(
                            "Pi did not advertise that effort for the selected model."
                        )
                    if requested_level is not None and (mutated or requested_level != before[2]):
                        mutated = True
                        await self._settings_rpc(rpc, "set_thinking_level", level=requested_level)
                else:
                    requested_level = None
                current = await self._live_pi_state(rpc)
                if current[:2] != target or (
                    requested_level is not None and current[2] != requested_level
                ):
                    raise ValueError("Pi did not confirm the requested setting.")
            except ValueError:
                if mutated:
                    state.settings_uncertain = True
                    try:
                        await self._settings_rpc(
                            rpc, "set_model", provider=before[0], modelId=before[1]
                        )
                        await self._settings_rpc(rpc, "set_thinking_level", level=before[2])
                        if await self._live_pi_state(rpc) != before:
                            raise RuntimeError("Pi did not restore its previous settings.")
                    except ValueError as exc:
                        raise RuntimeError("Pi did not restore its previous settings.") from exc
                    state.settings_uncertain = False
                raise
            except (RuntimeError, OSError, asyncio.CancelledError):
                state.settings_uncertain = mutated
                raise
            state.model = resolved_model
            state.model_selection = "/".join(current[:2])
            if "effort" in changes:
                state.applied_thinking = thinking
            elif preserve_effort is not None or state.applied_thinking is not None:
                state.applied_thinking = current[2]
            result = self._pi_settings_readback(
                current, "unchanged" if current == before else "applied"
            )
            if (requested_model := changes.get("model")) is not None:
                result["requested_model"] = requested_model
            return result

    async def _compaction_complete(
        self,
        rpc: _PiRpcSession | None,
        result: dict[str, JsonValue],
        model: str | None,
    ) -> CompactionComplete:
        """Report a settled turn's compaction with Pi's compacted context.

        :param rpc: A settled Pi session, or ``None`` for a summary-only fallback.
        :param result: The ``compaction_end`` result carrying Pi's summary.
        :param model: The turn's model.
        :returns: The compaction event; summary-only if Pi did not export its context.
        """
        response = None
        if rpc is not None:
            try:
                response = await rpc.request(
                    {"type": "get_messages", "id": "compacted_messages"},
                    "get_messages",
                )
            except Exception:
                logger.debug("PiExecutor: get_messages failed after compaction", exc_info=True)
        data = response.get("data") if response else None
        pi_messages = data.get("messages") if isinstance(data, dict) else None
        tokens_after = result.get("estimatedTokensAfter")
        return CompactionComplete(
            summary=cast(str, result["summary"]),
            token_count=tokens_after if isinstance(tokens_after, int) else 0,
            model=model,
            compacted_messages=(
                _pi_compacted_history(pi_messages) or None
                if isinstance(pi_messages, list)
                else None
            ),
        )

    async def _evict_with_compaction(
        self,
        session_key: str,
        rpc: _PiRpcSession,
        result: dict[str, JsonValue],
        model: str | None,
    ) -> CompactionComplete:
        """Stop a failed turn and preserve its checkpoint before eviction.

        Discard retry output while abort settles. If settlement fails, retain
        only the summary rather than exporting context from an active turn.

        :param session_key: Session to evict.
        :param rpc: The failed turn's Pi process.
        :param result: Latest successful compaction result.
        :param model: The turn's model.
        :returns: A full checkpoint when settled, otherwise its summary only.
        """
        settled = False
        try:
            try:
                async with asyncio.timeout(_TURN_STDOUT_ERROR_DRAIN_TIMEOUT_S):
                    await rpc.send_command({"type": "abort", "id": "compaction_abort"})
                    while (line := await rpc.read_line()) is not None:
                        try:
                            event = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        if not isinstance(event, dict):
                            continue
                        if event.get("type") == "agent_settled":
                            settled = True
                            break
                        if event.get("type") == "compaction_end":
                            latest = event.get("result")
                            if isinstance(latest, dict) and isinstance(latest.get("summary"), str):
                                result = latest
            except Exception:
                logger.debug(
                    "PiExecutor: compaction settlement failed before eviction", exc_info=True
                )
            if not settled:
                logger.warning(
                    "PiExecutor: preserving only the compaction summary before eviction; "
                    "recent kept context is unavailable"
                )
            return await self._compaction_complete(rpc if settled else None, result, model)
        finally:
            await self._evict_rpc(session_key, rpc)

    async def _apply_thinking_level(
        self,
        state: _PiSessionState,
        rpc: _PiRpcSession,
        thinking: str | None,
        *,
        spawned: bool,
    ) -> None:
        """Make the live Pi session run at *thinking*, clamping if unsupported.

        A fresh spawn already carries the level on its argv, so it only needs
        an RPC when the model doesn't offer that rung; a live session gets
        ``set_thinking_level`` whenever the requested level changed.

        :param state: Session state whose ``applied_thinking`` is updated.
        :param rpc: The live Pi RPC session.
        :param thinking: Requested level in Pi vocabulary, or ``None`` to restore
            the configured model/project/global default after an override.
        :param spawned: ``True`` when *rpc* was just spawned with ``--thinking``.
        """
        requested_thinking = thinking
        if not spawned and requested_thinking == state.applied_thinking:
            return
        if thinking is None:
            if state.applied_thinking is None:
                return
            from .pi_settings import default_pi_thinking_level

            inherited = state.inherited_thinking
            thinking = (
                inherited[1]
                if inherited and inherited[0] == state.model_selection
                else default_pi_thinking_level(self._cwd, state.model_selection)
            )
        supported = await self._available_thinking_levels(rpc)
        level = nearest_pi_thinking_level(thinking, supported) if supported else None
        if level is None:
            level = thinking
        if level != thinking:
            logger.warning(
                "PiExecutor: model %s does not support thinking level %r; using %r",
                state.model,
                thinking,
                level,
            )
        elif spawned:
            return
        response = await rpc.request(
            {"type": "set_thinking_level", "level": level, "id": f"thinking_{level}"},
            "set_thinking_level",
        )
        if response is None:
            raise RuntimeError("Pi did not confirm the requested thinking level")
        state.applied_thinking = requested_thinking

    def _with_bundle_context(self, system_prompt: str) -> str:
        """Append bundle context unless the prompt already starts with it."""
        context = self._bundle_context
        if not context or _squash_ws(system_prompt).startswith(_squash_ws(context)):
            return system_prompt
        return f"{system_prompt}\n\n{context}" if system_prompt else context

    async def _ensure_rpc(
        self,
        session_key: str,
        system_prompt: str,
        model: str | None,
        tools: list[ToolSpec],
        thinking: str | None = None,
        *,
        permission_bootstrap: bool = False,
        scoped_prepare: bool = False,
    ) -> _PiRpcSession:
        """Get or create a Pi RPC subprocess for the given session.

        :param thinking: Pi thinking level for a fresh spawn (``--thinking``).
            A change on a live process is applied over RPC instead — see
            :meth:`_apply_thinking_level` — so it is not part of the reuse
            signature. A model already applied by the settings route also reuses the process.
        """
        lock = self._session_startup_locks.setdefault(session_key, asyncio.Lock())
        async with lock:
            state = self._session_states.setdefault(session_key, _PiSessionState())
            if state.closing:
                raise RuntimeError("Pi RPC owner is closing")
            return await self._ensure_rpc_locked(
                state,
                session_key,
                system_prompt,
                model,
                tools,
                thinking,
                permission_bootstrap=permission_bootstrap,
                scoped_prepare=scoped_prepare,
            )

    async def _ensure_rpc_locked(
        self,
        state: _PiSessionState,
        session_key: str,
        system_prompt: str,
        model: str | None,
        tools: list[ToolSpec],
        thinking: str | None,
        *,
        permission_bootstrap: bool,
        scoped_prepare: bool,
    ) -> _PiRpcSession:
        """Keep launch files and their acknowledgement under one session owner."""
        del scoped_prepare
        if self._permission_controlled:
            if not session_key or session_key == "__default__":
                raise ValueError("Pi permission session is not bound")
            self._permission_session_id = session_key
            if session_key in self._scoped_launchers or session_key in self._scoped_handoffs:
                permission = read_host_permission_state(
                    bridge_dir_for_session_id(session_key) / HOST_PERMISSION_STATE_FILE
                )
                if permission.session_id != session_key:
                    raise PiPermissionBootstrapError("Pi permission state has wrong session")
                if permission.tier == "full":
                    # Existing Node wrappers retain their scoped context until exit.
                    initial_peer = self._peer_initial.pop(session_key, None)
                    try:
                        await self._close_session_locked(session_key)
                    finally:
                        if initial_peer is not None:
                            self._peer_initial[session_key] = initial_peer
                    self._scoped_launchers.pop(session_key, None)
                    self._scoped_handoffs.pop(session_key, None)
                    if state.closing:
                        raise RuntimeError("Pi RPC owner is closing")
                    state = self._session_states.setdefault(session_key, _PiSessionState())

        effective_model = model
        effective_tool_names = tuple(
            name for tool in tools if isinstance((name := tool.get("name")), str) and name
        )

        if (
            state.rpc is not None
            and state.rpc.process is not None
            and state.rpc.process.returncode is None
            and not state.settings_uncertain
            and state.system_prompt == system_prompt
            and state.model == effective_model
            and state.tool_names == effective_tool_names
        ):
            rpc = state.rpc
            if (
                self._session_states.get(session_key) is not state
                or state.rpc is not rpc
                or state.closing
            ):
                raise RuntimeError("Pi RPC owner changed during startup")
            return rpc

        previous_rpc = state.rpc
        wire_catalog = await self._load_gateway_model_wire_apis()
        models_json = None
        launch_model = effective_model
        launch_provider = None
        if self._gateway and not self._preserve_model_ids and effective_model:
            provider, separator, model_id = effective_model.partition("/")
            if separator and provider in _PI_GATEWAY_RPC_PROVIDERS and model_id:
                launch_model, launch_provider = model_id, provider
        if self._gateway:
            models_json = await run_sync_on_thread(
                _build_models_json,
                self._gateway_workspace_url or self._databricks_host,
                "",  # The session's credential helper is attached when writing models.json.
                self._base_urls_override,
                model=launch_model,
                catalog_models=self._gateway_model_entries or (),
                model_wire_apis=wire_catalog,
                openai_wire_api=self._openai_wire_api,
                model_metadata=self._model_metadata,
                provider_reasoning=self._provider_reasoning,
                gateway_models=self._generic_gateway_models,
                selected_provider=launch_provider,
            )

        if previous_rpc is not None:
            # The new turn's input does not belong to the process being replaced.
            initial_peer = self._peer_initial.pop(session_key, None)
            try:
                await self.finish_peer_messages(session_key)
            finally:
                if initial_peer is not None:
                    self._peer_initial[session_key] = initial_peer
            await previous_rpc.close()
        state.peer_commands.clear()

        # A replacement process may use a different model; its own report wins.
        state.context_window = None
        state.context_model = None
        state.auto_compact_token_limit = None
        tool_server_port = await self._ensure_tool_server(tools)
        tool_server = self._tool_server
        tool_server_token = tool_server.token if tool_server is not None else None
        usage_token = (
            tool_server.issue_pi_usage_token(session_key) if tool_server is not None else None
        )
        if self._permission_controlled and session_key and session_key != "__default__":
            clear_pi_builtin_tool_search_allowance(bridge_dir_for_session_id(session_key))
        deadline = asyncio.get_running_loop().time() + COLD_START_TIMEOUT_S
        has_deferred_tools = pi_has_deferred_tools(effective_tool_names)
        preliminary_plan = plan_pi_tool_search_launch(
            list(self._extra_args),
            deferred_capable=self._supports_deferred_exposure and has_deferred_tools,
            has_base_no_tools=True,
        )
        if preliminary_plan.defer_non_core and self._builtin_tool_search_available is None:
            remaining = max(0.0, deadline - asyncio.get_running_loop().time())
            try:
                async with asyncio.timeout_at(deadline):
                    self._builtin_tool_search_available = bool(
                        await run_sync_on_thread(
                            self._probe_tool_search_cached,
                            timeout_s=min(10.0, remaining),
                        )
                    )
            except TimeoutError:
                if tool_server is not None and usage_token is not None:
                    tool_server.revoke_pi_usage_token(session_key, expected_token=usage_token)
                raise
        launcher = self._scoped_launchers.get(session_key)
        launch_id: str | None = None
        try:
            if launcher is not None:
                launch_id, locator = await launcher.reserve()
                self._scoped_handoffs[session_key] = locator
            subprocess_config = self._build_env_and_dir(
                tools,
                tool_server_port,
                tool_server_token,
                models_json,
                permission_session_id=session_key if self._permission_controlled else None,
                usage_session_id=session_key,
                usage_token=usage_token,
            )
        except Exception:
            if launcher is not None and launch_id is not None:
                launcher.revoke_later(launch_id)
            if tool_server is not None and usage_token is not None:
                tool_server.revoke_pi_usage_token(session_key, expected_token=usage_token)
            raise
        env = subprocess_config.env
        tmp_dir = subprocess_config.tmp_dir
        extra_args = subprocess_config.extra_args

        rpc = _PiRpcSession(usage_session_id=session_key)
        if launcher is not None and launch_id is not None:
            rpc._on_closing = lambda launcher=launcher, launch_id=launch_id: launcher.revoke_later(
                launch_id
            )
        rpc._tmp_dir = tmp_dir
        rpc.extension_ui_handler = lambda event: self._handle_extension_ui(rpc, event)
        self._register_rpc_context(session_key, state, rpc)

        # For Databricks models, prefix with the provider name so Pi resolves
        # the model from our custom provider in models.json.
        pi_model: str | None
        if self._gateway and launch_model:
            provider = launch_provider or _pi_provider_for_model(
                launch_model,
                wire_catalog.get(launch_model.lower()),
                generic_openai_wire_api=self._generic_openai_wire_api(),
                only_family=_pi_gateway_model_family(
                    launch_model, self._generic_gateway_models, self._base_urls_override
                ),
            )
            pi_model = f"{provider}/{launch_model}"
        else:
            pi_model = effective_model

        def log_bootstrap(status: str, reason: str = "none") -> None:
            if self._permission_controlled:
                logger.info(
                    "Pi permission bootstrap %s: bootstrap_id=%s session_id=%s "
                    "generated_dir=%s status=%s reason=%s",
                    "started" if status == "starting" else "ended",
                    rpc.context_incarnation,
                    session_key,
                    pathlib.Path(tmp_dir).name if tmp_dir else "unavailable",
                    status,
                    reason,
                )

        log_bootstrap("starting")
        try:
            async with asyncio.timeout_at(deadline):
                await rpc.start(
                    subprocess_config.executable or self._pi_launch_path,
                    env=env,
                    cwd=self._cwd,
                    model=pi_model or None,
                    system_prompt=self._with_bundle_context(system_prompt) or None,
                    system_prompt_mode="append"
                    if permission_bootstrap
                    else self._system_prompt_mode,
                    thinking=thinking,
                    session_id=session_key if session_key != "__default__" else None,
                    extra_args=extra_args or None,
                    launcher_args=subprocess_config.launcher_args,
                )
            if (
                self._session_states.get(session_key) is not state
                or state.rpc is not previous_rpc
                or state.closing
            ):
                raise RuntimeError("Pi RPC owner changed during startup")
        except BaseException as exc:
            cancelled = isinstance(exc, asyncio.CancelledError)
            log_bootstrap(
                "cancelled" if cancelled else "failed",
                exc.reason
                if isinstance(exc, PiPermissionBootstrapError)
                else "cancelled"
                if cancelled
                else "startup_error",
            )
            if tool_server is not None and usage_token is not None:
                tool_server.revoke_pi_usage_token(session_key, expected_token=usage_token)
            await rpc.close()
            raise
        log_bootstrap("installed")
        state.rpc = rpc
        state.strict_steer_ids.clear()
        state.system_prompt = system_prompt
        state.model = effective_model
        state.model_selection = pi_model
        state.initial_model_selection = None
        state.inherited_thinking = None
        state.tool_names = effective_tool_names
        state.applied_thinking = thinking
        state.settings_uncertain = False
        state._has_sent_prompt = False
        return rpc

    async def _await_permission_installation(
        self, session_key: str, rpc: _PiRpcSession, *, deadline: float | None = None
    ) -> None:
        bridge_dir = bridge_dir_for_session_id(session_key)
        state = read_host_permission_state(bridge_dir / HOST_PERMISSION_STATE_FILE)
        if state.session_id != session_key:
            raise RuntimeError("Pi permission state has wrong session")
        # The caller shares the cold-start deadline across spawn and confirmation.
        if deadline is None:
            deadline = asyncio.get_running_loop().time() + COLD_START_TIMEOUT_S
        reason = "timeout"
        while asyncio.get_running_loop().time() < deadline:
            current = read_host_permission_state(bridge_dir / HOST_PERMISSION_STATE_FILE)
            if (current.session_id, current.revision, current.tier) != (
                state.session_id,
                state.revision,
                state.tier,
            ):
                reason = "state_changed"
                break
            alive = rpc.process is not None and rpc.process.returncode is None
            if alive and verify_pi_permission_installation(bridge_dir, state.tier):
                return
            dependency = startup_dependency_failure("\n".join(rpc._stderr_lines))
            if dependency is not None:
                reason = f"dependency_missing (code={dependency})"
                break
            if not alive:
                status = rpc.process.returncode if rpc.process is not None else None
                reason = f"process_exit (status={status})"
                break
            await asyncio.sleep(0.05)
        else:
            try:
                installed_path = pi_permission_control_path(
                    bridge_dir, PERMISSION_INSTALLATION_FILE
                )
            except (OSError, ValueError, TypeError):
                installed_path = bridge_dir / PERMISSION_INSTALLATION_FILE
            if installed_path.exists():
                failure = pi_permission_installation_failure(bridge_dir, state.tier)
                if failure is None:
                    return
                reason = f"ack_mismatch (field={failure})"
            else:
                reason = "missing_ack"
        logger.warning(
            "Pi permission bootstrap failed: reason=%s; filtered stderr tail=%s",
            reason,
            _permission_stderr_tail(rpc._stderr_lines),
        )
        raise PiPermissionBootstrapError(reason)

    async def bootstrap_permission_tier(self, session_id: str) -> bool:
        """Spawn Pi without a user prompt and prove the installed extension."""
        if not self._permission_controlled or not session_id:
            return False
        self._permission_session_id = session_id
        await self._ensure_rpc(session_id, "", None, [], permission_bootstrap=True)
        return True

    async def configure_scoped_bootstrap(
        self, session_id: str, descriptor: dict[str, object]
    ) -> None:
        bridge = bridge_dir_for_session_id(session_id).resolve()
        permission = read_host_permission_state(bridge / HOST_PERMISSION_STATE_FILE)
        if (
            not self._permission_controlled
            or self._sandboxed
            or permission.session_id != session_id
            or permission.status not in ("ready", "blocked")
            or permission.tier == "full"
        ):
            raise PiPermissionBootstrapError("Pi scoped launcher configuration unavailable")
        launcher = _PiScopedLauncher(session_id, bridge, descriptor)
        await self.close_session(session_id)
        self._scoped_handoffs.pop(session_id, None)
        self._scoped_launchers[session_id] = launcher

    async def prepare_scoped_bootstrap(
        self, session_id: str, locator: pathlib.Path
    ) -> dict[str, object]:
        """Authenticated runner-only prepare phase; Node waits before SDK loading."""
        from omnigent.runner.pi_bootstrap import process_identity

        bridge = bridge_dir_for_session_id(session_id).resolve()
        try:
            permission = read_host_permission_state(bridge / HOST_PERMISSION_STATE_FILE)
        except (OSError, TypeError, ValueError):
            raise PiPermissionBootstrapError("Pi scoped process preparation unavailable") from None
        if (
            not self._permission_controlled
            or self._sandboxed
            or permission.session_id != session_id
            or permission.status != "ready"
            or permission.tier == "full"
            or locator.parent != bridge / "pi-bootstrap"
            or not re.fullmatch(r"[0-9a-f]{32}\.json", locator.name)
            or locator.exists()
            or locator.is_symlink()
            or self._session_states.get(session_id, _PiSessionState()).rpc is not None
        ):
            raise PiPermissionBootstrapError("Pi scoped process preparation unavailable")
        self._scoped_handoffs[session_id] = locator
        if self._tool_server is not None:
            self._tool_server.scoped_required = True
        rpc = await self._ensure_rpc(
            session_id, "", None, [], permission_bootstrap=True, scoped_prepare=True
        )
        identity = process_identity(rpc.process.pid) if rpc.process is not None else None
        if identity is None:
            await rpc.close()
            raise PiPermissionBootstrapError("Pi scoped process identity unavailable")
        return {"pid": identity[0], "started_at": identity[1], "handoff": str(locator)}

    async def run_turn(
        self,
        messages: list[Message],
        tools: list[ToolSpec],
        system_prompt: str,
        config: ExecutorConfig | None = None,
    ) -> AsyncIterator[ExecutorEvent]:
        if self._gateway:
            try:
                await self._get_gateway_token(before_turn=True)
            except OSError as exc:
                yield ExecutorError(message=str(exc), retryable=False)
                return
        session_key = self._session_key(messages)
        model = await self._resolve_model(config)
        try:
            thinking = _pi_thinking_from_config(config)
        except ValueError as exc:
            yield ExecutorError(message=str(exc), retryable=False)
            return

        prior_rpc = (self._session_states.get(session_key) or _PiSessionState()).rpc
        try:
            rpc = await self._ensure_rpc(session_key, system_prompt, model, tools, thinking)
        except Exception as exc:  # noqa: BLE001 — executor boundary surfaces startup errors as ExecutorError
            yield ExecutorError(message=f"Failed to start Pi: {exc}")
            return

        if self._permission_controlled:
            try:
                permission_state = read_host_permission_state(
                    bridge_dir_for_session_id(session_key) / HOST_PERMISSION_STATE_FILE
                )
                if (
                    permission_state.session_id != session_key
                    or permission_state.status != "ready"
                ):
                    logger.warning(
                        "Pi permission state is %s for %s; continuing turn",
                        permission_state.status,
                        session_key,
                    )
            except (OSError, ValueError, TypeError) as exc:
                logger.warning(
                    "Pi permission state unreadable for %s; continuing turn: %s", session_key, exc
                )

        turn_state = self._session_states.get(session_key)
        if turn_state is not None:
            try:
                await self._apply_thinking_level(
                    turn_state, rpc, thinking, spawned=rpc is not prior_rpc
                )
            except Exception as exc:  # noqa: BLE001 — executor boundary
                yield ExecutorError(message=f"Could not apply Pi thinking level: {exc}")
                return

        if messages and _extract_text(messages[-1]).strip() == "/compact":
            if turn_state is None or not turn_state._has_sent_prompt:
                yield ExecutorError(message="Send a message before compacting this Pi session.")
                return
            yield CompactionStarted()
            response = await rpc.request(
                {"type": "compact", "id": f"compact_{secrets.token_hex(8)}"},
                "compact",
                timeout=_COMPACT_TIMEOUT_S,
            )
            data = response.get("data") if response else None
            if not isinstance(data, dict) or not isinstance(data.get("summary"), str):
                yield ExecutorError(message="Pi did not complete context compaction.")
                return
            tokens = data.get("estimatedTokensAfter")
            yield CompactionComplete(
                summary=data["summary"],
                token_count=tokens if isinstance(tokens, int) else 0,
                model=model,
            )
            yield TurnComplete()
            return

        # Build the prompt to send to Pi.  On the first turn of a new Pi
        # process, if there are prior messages (e.g. parent history passed
        # to a sub-agent), we serialize the full conversation so Pi has
        # context.  On subsequent turns the Pi process already has context,
        # so we only send the latest user message.
        state = self._session_states.get(session_key)
        is_first_turn = state is not None and not state._has_sent_prompt

        prompt = _build_pi_prompt(
            messages,
            is_first_turn=is_first_turn,
            after_interrupt=state is not None and state.abort_requested,
        )

        if not prompt:
            # No prompt built (e.g. empty message list on a resumed session) —
            # end the turn with no assistant text rather than fabricating one.
            yield TurnComplete(response=None)
            return

        if state is not None:
            state._has_sent_prompt = True

        # Send prompt command. Pi's JSONL protocol carries text in ``message``
        # and images in a native ``images`` field. Split multimodal blocks into
        # both (rather than JSON-encoding them into the text) so the model
        # actually receives attached images instead of a base64 text blob (#515).
        message: str
        images: list[dict[str, str]] = []
        if isinstance(prompt, list):
            try:
                message, images = _split_pi_prompt(prompt)
            except Exception as exc:  # noqa: BLE001 — prompt-prep boundary: any failure (malformed/unsupported block, bad data URI) surfaces as ExecutorError, never an uncaught crash, matching the send_command path below
                yield ExecutorError(message=f"Failed to prepare prompt for Pi: {exc}")
                return
        else:
            message = prompt
        cmd_id = f"turn_{id(messages)}"
        # streamingBehavior='followUp' lets Pi queue the prompt when its isStreaming
        # flag is still set after a race with a not-yet-confirmed-dead subprocess,
        # rather than surfacing the raw 'Agent is already processing' protocol error.
        command: CodexEvent = {
            "type": "prompt",
            "message": message,
            "id": cmd_id,
            "streamingBehavior": "followUp",
        }
        if images:
            command["images"] = images
        if turn_state is not None:
            turn_state.peer_turn_active = True
            initial = self._peer_initial.pop(session_key, None)
            if initial is not None:
                initial.expected_text = message
                turn_state.peer_pending[initial.delivery.attempt_id] = initial
        try:
            await rpc.send_command(command)
        except Exception as exc:  # noqa: BLE001 — executor boundary surfaces prompt-send errors as ExecutorError
            await self.finish_peer_messages(session_key)
            yield ExecutorError(message=f"Failed to send prompt to Pi: {exc}")
            return
        if state is not None:
            state.abort_requested = False

        # Read events until the turn boundary: ``agent_settled`` on pi >= 0.80.4,
        # where one prompt may span several ``agent_end`` runs (retry, compaction,
        # queued continuation); ``agent_end`` on older builds without settlement.
        settled_boundary = self._settled_turn_boundary
        response_text = ""
        streamed_any = False
        # Text deltas already yielded for the assistant message in flight. If
        # that message then fails, pi regenerates it on retry; appending the new
        # text after the partial one would corrupt an append-only consumer.
        message_streamed_text = False
        # Per-LLM-call token usage captured from each assistant message pi
        # forwards (``message_end`` is the capture site; ``agent_end`` is a
        # fallback). Summed into a turn-level usage dict at completion so a
        # multi-step (tool-loop) turn bills for every call, not just the
        # last. Empty when pi reports no usage — cost tracking is skipped.
        message_usages: list[_PiMessageUsage] = []
        # Error reported by a ``message_end`` (stopReason=error); cleared when a
        # later message completes (pi recovered) and surfaced at the turn
        # boundary so every terminal frame is consumed off the RPC stream.
        pending_error: str | None = None
        # True between an errored ``message_end`` and the ``agent_end`` pi
        # emits right after it; only that gap uses the short drain budget.
        awaiting_error_agent_end = False
        # Latest successful compaction this turn, reported at settlement so a
        # restarted Pi process resumes from the compacted context.
        compaction_result: dict[str, JsonValue] | None = None

        while True:
            line = await rpc.read_line(
                timeout=_TURN_STDOUT_ERROR_DRAIN_TIMEOUT_S
                if awaiting_error_agent_end
                else _TURN_STDOUT_IDLE_TIMEOUT_S
            )
            if line is None:
                if not rpc.stdout_at_eof():
                    if not awaiting_error_agent_end:
                        # Idle timeout, not process death: pi's stdout reader is
                        # still running (e.g. a long silent tool call). Keep waiting;
                        # a dead pi delivers EOF, and the harness watchdog bounds hangs.
                        logger.debug(
                            "PiExecutor: stdout idle past budget; pi still running, waiting"
                        )
                        continue
                    # The agent_end that always follows an errored message never
                    # came; the session's state is unknown, so don't reuse it.
                    if settled_boundary:
                        await self._evict_rpc(session_key, rpc)
                    yield ExecutorError(
                        message=pending_error or "Pi stopped responding after an error"
                    )
                    return
                # EOF: pi exited mid-turn.
                stderr = (
                    redact_pi_authority("\n".join(rpc._stderr_lines)) if rpc._stderr_lines else ""
                )
                stderr_suffix = f" Stderr: {stderr}" if stderr else ""
                if settled_boundary:
                    await self._evict_rpc(session_key, rpc)
                    yield ExecutorError(
                        message=pending_error
                        or f"Pi process ended before the turn settled.{stderr_suffix}"
                    )
                elif pending_error is not None:
                    yield ExecutorError(message=pending_error)
                elif not streamed_any and not response_text:
                    yield ExecutorError(
                        message=f"Pi process ended without response.{stderr_suffix}"
                    )
                else:
                    turn_usage = _aggregate_pi_turn_usage(
                        message_usages,
                        model,
                        turn_state.context_window if turn_state else None,
                        turn_state.auto_compact_token_limit if turn_state else None,
                        turn_state.context_model if turn_state else None,
                    )
                    _notify_usage_from_dict(model=model, usage=turn_usage)
                    await self.finish_peer_messages(session_key)
                    yield TurnComplete(
                        response=response_text,
                        usage=dict(turn_usage) if turn_usage is not None else None,
                    )
                return

            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                logger.debug("PiExecutor: non-JSON line: %s", line[:200])
                continue

            raw_event_type = event.get("type")
            event_type: str | None = raw_event_type if isinstance(raw_event_type, str) else None

            # Skip the command-ack response.
            if event_type == "response":
                command_id = event.get("id")
                if (
                    turn_state is not None
                    and isinstance(command_id, str)
                    and (
                        command_id in turn_state.steer_waiters
                        or command_id in turn_state.strict_steer_ids
                    )
                ):
                    turn_state.strict_steer_ids.discard(command_id)
                    waiter = turn_state.steer_waiters.pop(command_id, None)
                    if waiter is not None and not waiter.done():
                        waiter.set_result(bool(event.get("success", True)))
                    continue
                if (
                    turn_state is not None
                    and isinstance(command_id, str)
                    and command_id in turn_state.peer_commands
                ):
                    turn_state.peer_commands.discard(command_id)
                    if not event.get("success", True):
                        pending = turn_state.peer_pending.pop(command_id, None)
                        if pending is not None:
                            await pending.report(
                                SDKPeerOutcome.for_input(
                                    pending.delivery, "refused", "pi_steer_rejected"
                                )
                            )
                    continue
                if not event.get("success", True):
                    if settled_boundary:
                        await self._evict_rpc(session_key, rpc)
                    yield ExecutorError(message=event.get("error", "Pi command failed"))
                    return
                continue

            if event_type == "message_start":
                message_streamed_text = False
                continue

            # Streaming text and thinking deltas.
            if event_type == "message_update":
                ame = event.get("assistantMessageEvent", {})
                ame_type = ame.get("type")
                if ame_type == "text_delta":
                    raw_delta = ame.get("delta")
                    if isinstance(raw_delta, str) and raw_delta:
                        yield TextChunk(text=raw_delta)
                        response_text += raw_delta
                        streamed_any = True
                        message_streamed_text = True
                elif ame_type == "thinking_start":
                    # Anchors the "Thinking…" indicator before the first delta.
                    yield ReasoningChunk(delta="", event_type="reasoning_started")
                elif ame_type == "thinking_delta":
                    raw_delta = ame.get("delta")
                    if isinstance(raw_delta, str) and raw_delta:
                        # Reasoning stays out of response_text — it is not assistant text.
                        yield ReasoningChunk(delta=raw_delta, event_type="reasoning_text")
                continue

            # Both lifecycle events must retain the same Pi-owned correlation ID.
            call_id = event.get("toolCallId")
            if event_type in {"tool_execution_start", "tool_execution_end"}:
                if not isinstance(call_id, str) or not call_id:
                    continue

            if event_type == "tool_execution_start":
                tool_name = event.get("toolName", "unknown")
                args = event.get("args", {})
                yield ToolCallRequest(
                    name=tool_name,
                    args=args if isinstance(args, dict) else {},
                    metadata={
                        "call_id": call_id,
                        "internally_executed": not any(t.get("name") == tool_name for t in tools),
                    },
                )
                continue

            if event_type == "tool_execution_end":
                tool_name = event.get("toolName", "unknown")
                is_error = event.get("isError", False)
                result = event.get("result")
                # Pi may report isError at the top level OR only inside
                # the result dict (result.isError).  Check both.
                if isinstance(result, dict) and result.get("isError"):
                    is_error = True
                # Detect policy-blocked results coming back from the tool
                # server.  The _execute_tool callback returns
                # {"blocked": True, "reason": "..."} when a policy blocks
                # the call.  By the time it reaches us, the result may be:
                #   - a dict with "blocked" key (direct)
                #   - a dict with "content" list containing JSON text (from Pi extension)
                #   - a string containing JSON with "blocked" key
                result_str = str(result) if result is not None else ""
                is_blocked = False

                def _check_blocked(obj: JsonValue) -> BlockedCheck:
                    """Check if obj represents a blocked tool result."""
                    if isinstance(obj, dict):
                        if obj.get("blocked"):
                            return BlockedCheck(blocked=True, reason=str(obj.get("reason", obj)))
                        # Pi extension wraps in {content: [{type:"text", text:"..."}]}
                        content = obj.get("content")
                        if isinstance(content, list):
                            for item in content:
                                if isinstance(item, dict) and item.get("type") == "text":
                                    text = item.get("text")
                                    if not isinstance(text, str):
                                        continue
                                    try:
                                        parsed = json.loads(text)
                                        if isinstance(parsed, dict) and parsed.get("blocked"):
                                            return BlockedCheck(
                                                blocked=True,
                                                reason=str(parsed.get("reason", text)),
                                            )
                                    except (json.JSONDecodeError, TypeError):
                                        pass
                    elif isinstance(obj, str):
                        try:
                            parsed = json.loads(obj)
                            if isinstance(parsed, dict) and parsed.get("blocked"):
                                return BlockedCheck(
                                    blocked=True,
                                    reason=str(parsed.get("reason", obj)),
                                )
                        except (json.JSONDecodeError, TypeError):
                            pass
                    return BlockedCheck(blocked=False, reason="")

                if is_error:
                    check = _check_blocked(result)
                    is_blocked = check.blocked
                    if is_blocked:
                        result_str = check.reason

                if is_blocked:
                    status = ToolCallStatus.BLOCKED
                elif is_error:
                    status = ToolCallStatus.ERROR
                else:
                    status = ToolCallStatus.SUCCESS

                yield ToolCallComplete(
                    name=tool_name,
                    status=status,
                    result=result,
                    error=result_str if (is_error or is_blocked) else "",
                    metadata={"call_id": call_id},
                )
                continue

            # ``agent_end`` closes one agent run. On pi >= 0.80.4 the turn goes on
            # until ``agent_settled`` (pi may retry, compact and re-run, or continue
            # with a queued message); older pi ends the turn here.
            if event_type == "agent_end":
                awaiting_error_agent_end = False
                end_messages = event.get("messages", [])
                if not response_text and pending_error is None:
                    for m in reversed(end_messages):
                        if m.get("role") == "assistant":
                            content = m.get("content", [])
                            if isinstance(content, str):
                                response_text = content
                            elif isinstance(content, list):
                                text_parts: list[str] = []
                                for part in content:
                                    if not (isinstance(part, dict) and part.get("type") == "text"):
                                        continue
                                    part_text = part.get("text")
                                    if isinstance(part_text, str):
                                        text_parts.append(part_text)
                                response_text = "".join(text_parts)
                            break
                # Fallback usage capture: if no ``message_end`` carried
                # usage, pull it from the last assistant message in
                # ``messages`` (only the last — ``messages`` may hold the
                # whole conversation, so summing it would overcount).
                if not message_usages and isinstance(end_messages, list):
                    for m in reversed(end_messages):
                        captured = _extract_pi_turn_usage(m, model)
                        if captured is not None:
                            message_usages.append(captured)
                            from omnigent.usage_export.runtime import capture_pi_rpc_message

                            capture_pi_rpc_message(session_key, m)
                            break
                if settled_boundary:
                    continue
                if pending_error is not None:
                    yield ExecutorError(message=pending_error)
                    return
                turn_usage = _aggregate_pi_turn_usage(
                    message_usages,
                    model,
                    turn_state.context_window if turn_state else None,
                    turn_state.auto_compact_token_limit if turn_state else None,
                    turn_state.context_model if turn_state else None,
                )
                _notify_usage_from_dict(model=model, usage=turn_usage)
                await self.finish_peer_messages(session_key)
                yield TurnComplete(
                    response=response_text,
                    usage=dict(turn_usage) if turn_usage is not None else None,
                )
                return

            # ``agent_settled``: no retry, compaction or queued continuation is
            # left, so the stream is clean for the next turn on this session.
            if event_type == "agent_settled" and settled_boundary:
                # A failed turn still reports it: the kept pi process stays compacted.
                if compaction_result is not None:
                    compaction = await self._compaction_complete(rpc, compaction_result, model)
                    if state is not None and state.abort_requested:
                        # An interrupted turn's events are discarded, so replay history instead.
                        await self._evict_rpc(session_key, rpc)
                    yield compaction
                if pending_error is not None:
                    yield ExecutorError(message=pending_error)
                    return
                turn_usage = _aggregate_pi_turn_usage(
                    message_usages,
                    model,
                    turn_state.context_window if turn_state else None,
                    turn_state.auto_compact_token_limit if turn_state else None,
                    turn_state.context_model if turn_state else None,
                )
                _notify_usage_from_dict(model=model, usage=turn_usage)
                await self.finish_peer_messages(session_key)
                yield TurnComplete(
                    response=response_text,
                    usage=dict(turn_usage) if turn_usage is not None else None,
                )
                return

            # message_end carries one completed assistant message, whose
            # ``usage`` object holds that LLM call's token counts — collect
            # each for the turn-level sum before handling error stop reasons.
            if event_type == "message_end":
                msg = event.get("message", {})
                if isinstance(msg, dict):
                    if msg.get("role") == "user" and turn_state is not None:
                        content = msg.get("content")
                        if isinstance(content, list) and len(content) == 1:
                            block = content[0]
                            content = block.get("text") if isinstance(block, dict) else None
                        for attempt_id, pending in list(turn_state.peer_pending.items()):
                            if content == pending.expected_text:
                                turn_state.peer_pending.pop(attempt_id, None)
                                await pending.report(
                                    SDKPeerOutcome.for_input(
                                        pending.delivery, "accepted", "pi_user_message_end"
                                    )
                                )
                    captured = _extract_pi_turn_usage(msg, model)
                    if captured is not None:
                        message_usages.append(captured)
                        from omnigent.usage_export.runtime import capture_pi_rpc_message

                        capture_pi_rpc_message(session_key, msg)
                    raw_stop = msg.get("stopReason")
                    stop: str | None = raw_stop if isinstance(raw_stop, str) else None
                    if stop == "aborted" and state is not None and state.abort_requested:
                        # Read on to the run's boundary so the kept process is idle.
                        continue
                    if stop == "aborted" or (
                        stop == "error" and settled_boundary and message_streamed_text
                    ):
                        # Never append regenerated text after a failed streamed reply.
                        if settled_boundary:
                            if compaction_result is not None:
                                yield await self._evict_with_compaction(
                                    session_key, rpc, compaction_result, model
                                )
                            else:
                                await self._evict_rpc(session_key, rpc)
                        yield ExecutorError(message=str(msg.get("errorMessage", stop)))
                        return
                    if stop == "error":
                        error = str(msg.get("errorMessage", stop))
                        # pi emits the run's ``agent_end`` right after an errored
                        # call; consume it (and on pi >= 0.80.4 the retry or
                        # settlement that follows) rather than leave it queued.
                        pending_error = error
                        awaiting_error_agent_end = True
                    elif stop is not None:
                        # A later completed assistant message means pi recovered.
                        pending_error = None
                continue

            if event_type == "compaction_end" and settled_boundary:
                result = event.get("result")
                if isinstance(result, dict) and isinstance(result.get("summary"), str):
                    compaction_result = result
                if event.get("willRetry") and message_streamed_text:
                    # Overflow recovery re-runs the prompt, replacing a
                    # truncated message whose text already streamed.
                    if compaction_result is not None:
                        yield await self._evict_with_compaction(
                            session_key, rpc, compaction_result, model
                        )
                    else:
                        await self._evict_rpc(session_key, rpc)
                    yield ExecutorError(
                        message=(
                            "Pi's response was truncated and it compacted the context to "
                            "retry, but the partial response was already streamed."
                        )
                    )
                    return
                continue

            if event_type == "extension_ui_request":
                try:
                    await self._handle_extension_ui_request(event, rpc)
                except Exception as exc:  # noqa: BLE001 — executor boundary
                    await self._evict_rpc(session_key, rpc)
                    yield ExecutorError(message=f"Failed to answer Pi extension UI request: {exc}")
                    return
                continue

            logger.debug("PiExecutor: ignoring event type=%s", event_type)

    async def _handle_extension_ui_request(
        self,
        event: dict[str, Any],
        rpc: _PiRpcSession,
    ) -> None:
        """Park a Pi extension dialog on the web UI and write the RPC reply."""
        from omnigent.pi_extension_ui import (
            is_dialog_method,
            is_fire_and_forget_method,
            timeout_seconds,
            to_elicitation_params,
            to_ui_response,
        )

        request_id = event.get("id")
        if not isinstance(request_id, str) or not request_id:
            return
        method = event.get("method")
        if is_fire_and_forget_method(method) or not is_dialog_method(method):
            return
        try:
            params = to_elicitation_params(event)
        except ValueError:
            logger.debug("PiExecutor: malformed extension_ui_request: %s", event)
            await rpc.send_command(to_ui_response(event, None))
            return
        handler = self._form_elicitation_handler
        raw_handler = self._raw_elicitation_handler
        result = None
        if handler is not None or raw_handler is not None:
            timeout_s = timeout_seconds(event)
            deadline = (
                asyncio.get_running_loop().time() + timeout_s if timeout_s is not None else None
            )
            elicitation_id = f"elicit_pi_{request_id}"
            try:
                async with asyncio.timeout_at(deadline):
                    if handler is not None:
                        result = await handler(elicitation_id, params)
                    elif raw_handler is not None:
                        result = await raw_handler(params)
                if deadline is not None and asyncio.get_running_loop().time() >= deadline:
                    return
            except TimeoutError:
                return
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("PiExecutor: form elicitation handler failed")
                result = None
        try:
            await rpc.send_command(to_ui_response(event, result))
        except (OSError, RuntimeError):
            logger.debug("Pi extension dialog process is no longer available")
