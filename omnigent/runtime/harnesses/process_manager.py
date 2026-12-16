"""
Per-conversation harness subprocess lifecycle.

Owns the contract from §Process management of
``designs/SERVER_HARNESS_CONTRACT.md``: one subprocess per AP
conversation, lazily spawned on the conversation's first
``get_client`` call, lifecycle coupled to the conversation, idle
reaper for abandoned subprocesses, crash detection, and AP-startup
orphan sweep so a previous Omnigent crash doesn't leave runner processes
behind.

This module knows nothing about the harness API — it spawns a
:mod:`omnigent.runtime.harnesses._runner` subprocess per
conversation and hands callers an ``httpx.AsyncClient`` pointed at
the per-conversation Unix socket. Everything HTTP-shaped is in
:mod:`omnigent.server.schemas`; everything FastAPI-shaped is in
the per-harness ``create_app()`` factories.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import secrets
import shutil
import signal
import socket
import sys
import time
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
from pydantic import TypeAdapter

from omnigent._platform import IS_WINDOWS
from omnigent.acp_cli_harnesses import ACP_CLI_HARNESSES, is_acp_harness
from omnigent.cli_retention import cli_family_for_resident_harness
from omnigent.debug_logging import debug_event
from omnigent.harness_aliases import canonicalize_harness
from omnigent.harness_plugins import loaded_harness_manifest, missing_install_packages
from omnigent.inner import _proc
from omnigent.inner._subprocess_lifecycle import await_cleanup_task, close_subprocess_transport
from omnigent.inner.agent_env import strip_desktop_session_env
from omnigent.inner.executor import ExecutorResidentInventory, ExecutorResidentOwner
from omnigent.native.owner_claim import owner_is_gone, read_owner_claim, write_owner_claim
from omnigent.runner.identity import strip_runner_auth_secrets
from omnigent.runner.owner_file import write_owner_entry
from omnigent.runtime.harnesses import _HARNESS_MODULES
from omnigent.runtime.harnesses._harness_zygote_client import (
    HarnessZygoteClient,
    ZygoteHarnessUnavailable,
)
from omnigent.runtime.harnesses.paths import (
    HARNESS_TMP_PARENT_ENV_VAR,
    harness_tmp_parent,
)
from omnigent.startup_protocol import (
    CONTEXT_INVENTORY_MAX_BYTES,
    CONTEXT_INVENTORY_V2,
    ContextEvidenceV2,
    UnresolvedContextV2,
    decode_context_evidence_v2,
    executor_context_scope_v2,
    harness_context_authority_v2,
    unknown_context_evidence_v2,
)
from omnigent.util.json_serialization import json_dumps_transport_safe

_logger = logging.getLogger(__name__)
_RESIDENT_INVENTORY_DECODER = TypeAdapter(ExecutorResidentInventory)
_RESIDENT_THREAD_IDS_DECODER = TypeAdapter(tuple[tuple[str, ...] | None, ...] | None)
_MAX_RESIDENT_THREAD_IDS = 1000
_UNCONDITIONAL_RELEASE = object()


class _HarnessHttpClient(httpx.AsyncClient):
    """Keep retained surrogate text encodable at the harness HTTP boundary."""

    def build_request(self, method: str, url: httpx.URL | str, **kwargs: Any) -> httpx.Request:
        try:
            return super().build_request(method, url, **kwargs)
        except UnicodeEncodeError:
            payload = kwargs.get("json")
            if payload is None or any(
                kwargs.get(name) is not None for name in ("content", "data", "files")
            ):
                raise
            headers = httpx.Headers(kwargs.get("headers"))
            if "Content-Type" not in self.headers:
                headers.setdefault("Content-Type", "application/json")
            kwargs["json"] = None
            kwargs["content"] = json_dumps_transport_safe(payload).encode("utf-8")
            kwargs["headers"] = headers
            return super().build_request(method, url, **kwargs)


# Per-AP-instance directory holding all per-conversation Unix
# sockets (POSIX) and the AP_PID sentinel file. Each Omnigent instance gets a
# uuid-named subdir so concurrent Omnigent processes (zero-downtime restarts,
# multi-tenant single-machine deployments) don't step on each other.
#
# POSIX pins ``/tmp/omnigent-<uid>`` deliberately: Unix socket paths have a
# tight length limit, so a short, predictable parent matters (gettempdir()
# can be a long ``/var/folders/...`` path on macOS) — and the uid suffix
# keeps the parent per-Unix-user. A shared parent breaks multi-user hosts:
# whichever user's runner starts first creates it ``0700`` and locks every
# other user out, and even a ``1777`` parent leaves ``_sweep_orphans``
# walking other users' ``0700`` instance dirs (and all sockets sharing one
# world-writable directory). Windows uses TCP loopback for the harness IPC
# (no socket-path length concern) and has no ``/tmp`` — a literal
# ``/tmp/omnigent`` there resolves to ``\tmp\omnigent`` on the current
# drive — so use the real (already per-user) temp dir.
_TMP_PARENT_ENV_VAR = HARNESS_TMP_PARENT_ENV_VAR

# S1 (security): env var carrying the per-spawn bearer token for the harness
# control channel. The parent generates a fresh token per subprocess, ships it
# here (private to the parent/child pair), and presents it on every ``/v1``
# request; the harness scaffold's auth middleware compares against it. This is
# the access boundary on Windows, where the IPC is a loopback TCP listener
# reachable by any local process; on POSIX (uid-isolated UDS) it is defence in
# depth.
_HARNESS_AUTH_TOKEN_ENV = "OMNIGENT_HARNESS_AUTH_TOKEN"

# Sentinel each instance writes into its subdir on boot; the orphan sweep uses it
# to tell a still-running sibling from a crashed one (kill children, remove dir).
# Holds an owner claim; older builds wrote a bare PID.
_AP_PID_FILE = "AP_PID"

# Mode bits applied to the per-AP subdir and the per-conversation
# socket. Filesystem permissions + the per-AP-uuid scope are the v1
# auth boundary. mTLS / bearer tokens are deferred until federation
# (see §What's deferred in the design doc).
_DIR_MODE = 0o700
# Socket files inherit the parent dir permissions; setting 0o600
# explicitly on the file ensures the same restriction even on
# umask configurations that would otherwise loosen it.
_SOCKET_MODE = 0o600

# Default idle-reaper window: a subprocess that has not been
# touched (via ``get_client`` or an AP→harness HTTP call updating
# ``last_used_at``) for this many seconds is killed and unregistered.
# Per §Deployment knobs vs spec self-containment, this is a
# deployment-level capacity knob — operators may tune; specs MUST
# NOT depend on a specific value.
_DEFAULT_IDLE_TIMEOUT_S = 60 * 60  # 1 hour
RETENTION_LEASE_S = 1200
# Diagnostic candidates are bounded independently of resident capacity policy.
_MAX_RETIRED_OWNER_CANDIDATES = 1000

# How often the idle reaper wakes up to check for stale entries.
# Picking 1/30th of the timeout keeps reaping reasonably prompt
# without hammering ``time.monotonic()`` more than necessary.
_DEFAULT_REAPER_INTERVAL_S = 60

# Env override for the harness idle-reap window, so operators can tune it
# without code changes (mirrors the runner-level ``runner.idle_timeout_s``).
# ``0`` disables harness reaping entirely.
_HARNESS_IDLE_TIMEOUT_ENV = "OMNIGENT_HARNESS_IDLE_TIMEOUT_S"


def _resolve_harness_idle_timeout_s() -> float:
    """Resolve the harness idle-reap window in seconds.

    Honors :envvar:`OMNIGENT_HARNESS_IDLE_TIMEOUT_S` (``0`` disables reaping);
    otherwise the 1-hour default. An unparseable or negative value logs a
    warning and falls back to the default rather than failing the runner at
    boot — an env typo shouldn't take the runner down.
    """
    raw = os.environ.get(_HARNESS_IDLE_TIMEOUT_ENV)
    if not raw:
        return float(_DEFAULT_IDLE_TIMEOUT_S)
    try:
        value = float(raw)
    except ValueError:
        _logger.warning(
            "%s=%r is not a number; using default %ss",
            _HARNESS_IDLE_TIMEOUT_ENV,
            raw,
            _DEFAULT_IDLE_TIMEOUT_S,
        )
        return float(_DEFAULT_IDLE_TIMEOUT_S)
    if value < 0:
        _logger.warning(
            "%s=%r is negative; using default %ss",
            _HARNESS_IDLE_TIMEOUT_ENV,
            raw,
            _DEFAULT_IDLE_TIMEOUT_S,
        )
        return float(_DEFAULT_IDLE_TIMEOUT_S)
    return value


# Grace period between SIGTERM and SIGKILL when releasing a
# subprocess. Long enough for a well-behaved harness to flush
# in-flight responses + close the FastAPI app cleanly; short
# enough that a wedged subprocess doesn't block Omnigent shutdown.
_RELEASE_GRACE_S = 5.0

# Timeout for the per-conversation socket file to appear after
# uvicorn boots inside the runner. Cold-start of an external SDK
# (Claude Code, Codex, etc.) plus uvicorn is typically 1–3s; the
# generous cap catches genuinely-stuck spawns without waiting
# forever.
_SPAWN_READY_TIMEOUT_S = 180.0

# Polling interval while waiting for the socket to appear. Short
# enough that fast spawns return quickly; not so short that we
# hammer the filesystem.
_SPAWN_POLL_INTERVAL_S = 0.05

# httpx's default read timeout (5s) is too short for SSE streams
# that pause for tens of seconds during tool dispatch round-trips
# or model-thinking gaps. Omnigent doesn't bound harness-side latency —
# the harness controls its own work bounds (inner SDK request
# timeouts, executor per-turn timeouts) and emits the
# ``response.heartbeat`` SSE events the design defines for live-
# ness (§Heartbeats: ~5s cadence, ~3 missed = dead). The client
# layer is the right place for missed-heartbeat detection; a
# wall-clock httpx read timeout would either fire too early
# (slow legitimate tool call) or too late (the heartbeat path
# already noticed). Subprocess crashes still surface promptly
# because the closed UDS socket ends the stream.


# Grace period after SIGTERM before escalating to SIGKILL when
# cleaning orphaned runners during the boot-time orphan sweep.
# Shorter than ``_RELEASE_GRACE_S`` (which applies to managed
# shutdown) because orphans are by definition unresponsive to
# normal lifecycle — if SIGTERM doesn't land in 3 s, SIGKILL is
# the only recourse.
_ORPHAN_SIGTERM_GRACE_S = 3.0


class NoLiveHarnessError(RuntimeError):
    """Raised when ``get_client`` is called with ``harness="any"`` and no subprocess is live."""


def _default_tmp_parent() -> Path:
    """
    Resolve the deployment-level parent for harness Unix sockets.

    Operators can set :envvar:`OMNIGENT_HARNESS_TMP_PARENT` when
    the host's real ``/tmp`` is unavailable or unsuitable. Relative
    values are intentionally preserved: Unix socket paths have tight
    length limits, and a short path such as ``.tmp/oa`` is useful
    for local worktrees whose absolute path is long. Prefer storage
    cleared at boot: the orphan sweep never reclaims a dir whose
    owner ran under an earlier boot.

    :returns: Configured parent path, or the per-uid default
        ``/tmp/omnigent-<uid>`` on POSIX.
    """
    return harness_tmp_parent()


def _socket_path(instance_dir: Path, conversation_id: str) -> Path:
    """
    Per-conversation socket path under the per-AP-instance dir.

    :param instance_dir: This Omnigent instance's directory, e.g.
        ``/tmp/omnigent/ap-abc123``.
    :param conversation_id: AP-allocated conversation id, e.g.
        ``"conv_xyz789"``.
    :returns: Absolute Unix socket path the runner binds and AP's
        httpx client connects to.
    """
    return instance_dir / f"conv-{conversation_id}.sock"


def _registered_module_path(harness: str, modules: Mapping[str, str]) -> str | None:
    module = modules.get(harness)
    if module is None and harness.startswith("acp:"):
        return modules.get("acp")
    return module


def _resolve_module_path(harness: str) -> str:
    """
    Look up the harness name in :data:`_HARNESS_MODULES`.

    Resolves harness name → fully-qualified module path here in the
    parent so the registry stays the single source of truth.
    Subprocesses don't inherit runtime mutations of the registry,
    so doing this lookup in the child would force a roundabout
    env-var override every time tests want to register a fixture
    harness.

    :param harness: The harness name to resolve, e.g.
        ``"claude-sdk"``.
    :returns: The fully-qualified module path that exports
        ``create_app() -> FastAPI``.
    :raises RuntimeError: If ``harness`` is not registered. The
        message names the registered harnesses (or notes the
        registry is empty — common during Phase 1 step 2 before
        wraps land in step 4).
    """
    module_path = _registered_module_path(harness, _HARNESS_MODULES)
    if module_path is not None:
        return module_path
    package = missing_install_packages().get(harness)
    if package:
        raise RuntimeError(f"unknown harness {harness!r}; install `{package}` to add this harness")
    if _HARNESS_MODULES:
        registered = sorted(_HARNESS_MODULES)
        raise RuntimeError(f"unknown harness {harness!r}; registered names: {registered}")
    raise RuntimeError(
        f"unknown harness {harness!r}; the registry is empty (no per-harness "
        f"wraps registered yet — see Phase 1 step 4 of "
        f"designs/SERVER_HARNESS_CONTRACT.md, or register a fixture "
        f"harness from a test by mutating "
        f"omnigent.runtime.harnesses._HARNESS_MODULES)"
    )


async def _wait_for_bind(
    process: asyncio.subprocess.Process,
    endpoint: _HarnessEndpoint,
    harness: str,
    conversation_id: str,
) -> None:
    """
    Poll until the runner subprocess is accepting connections.

    Probes ``connect()`` rather than just existence to close the
    bind/listen gap: uvicorn's ``bind()`` readies the endpoint
    before ``listen()`` wires the accept loop, so a caller racing
    that window hits ``ECONNREFUSED``. Works for both the UDS
    (POSIX) and TCP-loopback (Windows) endpoints.

    :param process: The just-spawned runner subprocess handle.
    :param endpoint: The transport endpoint the runner is expected
        to bind.
    :param harness: Human-readable harness name, used for the
        failure message.
    :param conversation_id: AP-allocated conversation id, used
        for the failure message.
    :raises RuntimeError: If the subprocess exits before binding
        or the deadline elapses (after killing the subprocess).
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _SPAWN_READY_TIMEOUT_S
    while True:
        if process.returncode is not None:
            # Subprocess inherits stderr so the failure message
            # surfaces on AP's own stderr — operators see the
            # full traceback there, not in this RuntimeError.
            raise RuntimeError(
                f"harness {harness!r} for conversation "
                f"{conversation_id!r} exited with "
                f"{process.returncode} during spawn (see Omnigent stderr)"
            )
        if await endpoint.can_connect():
            # Lock down the socket file's permissions defensively
            # (UDS only); the parent dir is already 0o700 so this is
            # belt-and-suspenders against an unusual umask.
            endpoint.harden()
            return
        if loop.time() >= deadline:
            # Process never bound — kill it and fail loud rather
            # than wait forever.
            process.kill()
            await process.wait()
            raise RuntimeError(
                f"harness {harness!r} for conversation "
                f"{conversation_id!r} did not bind its endpoint "
                f"within {_SPAWN_READY_TIMEOUT_S:.0f}s"
            )
        await asyncio.sleep(_SPAWN_POLL_INTERVAL_S)


async def _can_connect_uds(socket_path: Path) -> bool:
    """
    Probe whether the Unix socket is accepting connections.

    A successful connect proves the server reached ``listen()``,
    not merely ``bind()``. Returns ``False`` on any ``OSError``
    (pre-listen states surface as ``ConnectionRefusedError`` or
    ``FileNotFoundError``).
    """
    try:
        _, writer = await asyncio.open_unix_connection(str(socket_path))
    except OSError:
        return False
    writer.close()
    with contextlib.suppress(Exception):
        await writer.wait_closed()
    return True


def _pick_free_tcp_port() -> int:
    """Bind 127.0.0.1:0 to let the OS choose a free port, then release it.

    The standard allocation trick: the OS guarantees the port is free at the
    moment of bind. A small TOCTOU window exists before the runner re-binds it,
    but loopback collisions are vanishingly rare and ``_wait_for_bind`` fails
    loud if the child cannot bind.
    """
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


async def _can_connect_tcp(host: str, port: int) -> bool:
    """Probe whether the loopback TCP listener is accepting connections.

    The Windows analog of :func:`_can_connect_uds`: a successful connect proves
    the runner reached ``listen()``, not merely ``bind()``.
    """
    try:
        _, writer = await asyncio.open_connection(host, port)
    except OSError:
        return False
    writer.close()
    with contextlib.suppress(Exception):
        await writer.wait_closed()
    return True


@dataclass
class _HarnessEndpoint:
    """How the parent reaches a harness subprocess.

    POSIX uses a Unix domain socket (a filesystem path under the per-instance
    dir). Windows has no usable filesystem UDS in asyncio's Proactor loop, so it
    uses a TCP listener on loopback. Exactly one of ``socket_path`` /
    (``host``, ``port``) is set. This object encapsulates the per-transport
    differences — spawn flags, readiness probe, httpx wiring, cleanup — so
    :class:`HarnessProcessManager` stays transport-agnostic.
    """

    socket_path: Path | None = None
    host: str | None = None
    port: int | None = None

    @classmethod
    def create(cls, instance_dir: Path, conversation_id: str) -> _HarnessEndpoint:
        """Allocate the platform-appropriate endpoint for a conversation."""
        if IS_WINDOWS:
            return cls(host="127.0.0.1", port=_pick_free_tcp_port())
        return cls(socket_path=_socket_path(instance_dir, conversation_id))

    @property
    def is_uds(self) -> bool:
        return self.socket_path is not None

    def spawn_args(self) -> list[str]:
        """The ``_runner`` CLI flags selecting this transport."""
        if self.socket_path is not None:
            return ["--socket", str(self.socket_path)]
        from omnigent.util.server_url import format_host_port

        assert self.host is not None and self.port is not None
        return ["--bind", format_host_port(self.host, self.port)]

    def make_transport(self) -> httpx.AsyncBaseTransport:
        """An httpx transport routed at this endpoint."""
        if self.socket_path is not None:
            return httpx.AsyncHTTPTransport(uds=str(self.socket_path))
        return httpx.AsyncHTTPTransport()

    @property
    def base_url(self) -> str:
        """The httpx base URL. Under UDS the host is cosmetic; under TCP it routes."""
        if self.socket_path is not None:
            return "http://harness.local"
        from omnigent.util.server_url import format_host_port

        assert self.host is not None and self.port is not None
        return f"http://{format_host_port(self.host, self.port)}"

    async def can_connect(self) -> bool:
        """Whether the runner is accepting connections at this endpoint yet."""
        if self.socket_path is not None:
            return self.socket_path.exists() and await _can_connect_uds(self.socket_path)
        assert self.host is not None and self.port is not None
        return await _can_connect_tcp(self.host, self.port)

    def harden(self) -> None:
        """Post-bind hardening. Lock down the UDS file mode; no-op for TCP."""
        if self.socket_path is not None:
            os.chmod(self.socket_path, _SOCKET_MODE)

    def cleanup(self) -> None:
        """Best-effort removal of any on-disk artifact (the UDS file)."""
        if self.socket_path is not None and self.socket_path.exists():
            self.socket_path.unlink()


class _SubprocessEntry:
    """
    Bookkeeping for one harness subprocess.

    :param process: The :class:`asyncio.subprocess.Process` handle.
    :param client: The :class:`httpx.AsyncClient` Omnigent uses to talk
        to this subprocess over its Unix socket.
    :param socket_path: Absolute Unix socket path the runner
        bound, e.g.
        ``Path("/tmp/omnigent/ap-abc/conv-xyz.sock")``.
    :param harness: The harness name this subprocess serves
        (e.g. ``"claude-sdk"``). Recorded so the reaper can
        include it in log lines.
    :param last_used_at: Monotonic timestamp of the most recent
        ``get_client`` call for this conversation. Used by the
        idle reaper to detect abandoned entries.
        :param model: The ``HARNESS_<H>_MODEL`` value this subprocess
        was spawned with (or ``None`` when the spawn env set no
        model). Most harnesses fix the model at spawn, so
        :meth:`HarnessProcessManager.get_client` re-spawns on a
        later model change. Harnesses in
        :data:`_LIVE_MODEL_CONFIG_HARNESSES` and ACP agents
        apply it in-process.
    :param acp_config: ACP startup options, excluding the live model selection.
    :param os_env_config: Serialized OS policy installed when this worker started.
    """

    def __init__(
        self,
        process: asyncio.subprocess.Process | Any,
        client: httpx.AsyncClient,
        endpoint: _HarnessEndpoint,
        harness: str,
        model: str | None = None,
        acp_config: dict[str, str] | None = None,
        process_record_path: Path | None = None,
        os_env_config: str | None = None,
    ) -> None:
        self.incarnation_id = uuid.uuid4().hex
        self.process = process
        self.client = client
        self.endpoint = endpoint
        self.harness = harness
        self.model = model
        self.acp_config = acp_config or {}
        self.process_record_path = process_record_path
        self.os_env_config = os_env_config
        self.last_used_at: float = 0.0
        self.exit_confirmed = False
        # Release generations may roll back after failed teardown; this evidence never does.
        self.teardown_started = False


@dataclass(frozen=True)
class HarnessResidentSnapshot:
    """One registered or closing harness owner; no external aliases are inferred.

    Unconfirmed owners and unsupported harnesses cannot be treated as zero capacity.
    The snapshot does not establish whether an SDK has loaded a provider context.
    """

    incarnation_id: str
    session_id: str
    harness: str
    closing: bool
    wrapper_exited: bool
    exit_confirmed: bool


@dataclass(frozen=True)
class HarnessInventorySnapshot:
    """Registered and closing harness owners; incomplete exit coverage stays sticky."""

    owners: tuple[HarnessResidentSnapshot, ...]
    exit_coverage_complete: bool
    # When requested, each position belongs to the same position in owners; None is unknown.
    contexts: tuple[HarnessContextInventorySnapshot | None, ...] | None = None


@dataclass(frozen=True)
class HarnessContextInventorySnapshot:
    """Context evidence bound to one selected harness lifetime, never permission."""

    owner: HarnessResidentSnapshot
    release_generation: int
    inventory: ExecutorResidentInventory


@dataclass(frozen=True)
class HarnessThreadInventorySnapshot:
    """Sampled loaded IDs aligned with a selected harness's context owners."""

    context: HarnessContextInventorySnapshot
    thread_ids: tuple[tuple[str, ...] | None, ...] | None


@dataclass(frozen=True)
class HarnessContextEvidenceSnapshotV2:
    """Local binding and age-adjusted observations, without a held admission guard."""

    owner: HarnessResidentSnapshot
    release_generation: int
    evidence: ContextEvidenceV2
    request_elapsed_s: float


def _model_env_key(harness: str) -> str:
    """
    Return the per-harness model env-var key for *harness*.

    Mirrors the ``HARNESS_<H>_MODEL`` convention the spawn-env builders
    use, so the process manager can tell whether a later turn's spawn env
    requests a different model than the running subprocess was started with.

    :param harness: Canonical harness name, e.g. ``"claude-sdk"`` or
        ``"codex"``.
    :returns: The env-var key, e.g. ``"HARNESS_CLAUDE_SDK_MODEL"`` for
        ``"claude-sdk"`` or ``"HARNESS_CODEX_MODEL"`` for ``"codex"``.
    """
    return f"HARNESS_{harness.upper().replace('-', '_')}_MODEL"


_LIVE_MODEL_CONFIG_HARNESSES = frozenset({"pi", "qwen"})


def _acp_startup_config(env: dict[str, str] | None) -> dict[str, str]:
    """Keep ACP command, policy, and defaults stable while switching models live."""
    return {
        key: value
        for key, value in (env or {}).items()
        if key.startswith("HARNESS_ACP_") and key != "HARNESS_ACP_MODEL"
    }


def _os_env_key(harness: str) -> str:
    """Return the worker policy variable, including the shared ACP adapter prefix."""
    harness = canonicalize_harness(harness) or harness
    prefix = (
        "ACP"
        if harness in ACP_CLI_HARNESSES or harness.startswith("acp:")
        else harness.upper().replace("-", "_")
    )
    return f"HARNESS_{prefix}_OS_ENV"


def _build_harness_spawn_env(
    env: dict[str, str] | None, *, harness: str | None = None
) -> dict[str, str]:
    """
    Build the environment for a spawned harness subprocess.

    Inherits the runner's ``os.environ`` (PATH / HOME / PYTHONPATH /
    provider creds) without ambient desktop-session variables, then layers
    explicit per-spawn grants on top and strips runner-auth secrets: the harness runs the agent's
    (potentially untrusted) payload and must never see the tunnel binding
    token. Always returns an explicit dict — ``env=None`` to
    ``create_subprocess_exec`` would inherit the full env and re-leak the
    secret on the no-overrides path.

    :param env: Per-spawn overrides merged over ``os.environ`` (caller
        keys win), e.g. ``{"HARNESS_CLAUDE_SDK_MODEL": "claude-opus-4-6"}``.
        ``None`` means no overrides.
    :param harness: Optional target harness name; when ``"pi"``, strips
        inherited synthetic-session opt-outs before layering *env*.
    :returns: The harness environment with explicit desktop grants and no runner-auth secrets.
    """
    merged = strip_desktop_session_env(os.environ)
    if harness and canonicalize_harness(harness) == "pi":
        # Never inherit Pi synthetic-session opt-outs from the runner's ambient env;
        # only an explicit per-spawn override (background titles) may pass them.
        merged.pop("HARNESS_PI_PERMISSION_CONTROLLED", None)
        merged.pop("HARNESS_PI_USAGE_REPORTING", None)
    if env:
        merged.update(env)
    return strip_runner_auth_secrets(merged)


class HarnessProcessManager:
    """
    One subprocess per conversation; lifecycle tied to conversation.

    Use ``start()`` once at Omnigent boot to create the per-instance
    directory and run the orphan sweep, then call ``get_client``
    per conversation to lazily spawn / look up its subprocess.
    Call ``release(conv_id)`` when the conversation reaches a
    terminal state, and ``shutdown()`` at Omnigent shutdown to release
    every remaining subprocess.

    See ``designs/SERVER_HARNESS_CONTRACT.md`` §Process management
    for the full contract.

    :param idle_timeout_s: Seconds of inactivity after which a
        subprocess gets reaped. Deployment-level capacity knob;
        defaults to 1 hour. Specs MUST NOT depend on a
        specific value.
    :param reaper_interval_s: Seconds between idle-reaper passes.
        Defaults to 60.
    :param tmp_parent: Override for the parent ``/tmp/omnigent``
        directory; tests pass a temp path so concurrent test runs
        and the host's real ``/tmp`` don't interfere. Production
        callers normally leave this unset; set
        :envvar:`OMNIGENT_HARNESS_TMP_PARENT` to choose a
        deployment-specific parent.
    """

    def __init__(
        self,
        *,
        idle_timeout_s: float | None = None,
        reaper_interval_s: float = _DEFAULT_REAPER_INTERVAL_S,
        tmp_parent: Path | None = None,
    ) -> None:
        # ``None`` (the default at both construction sites) resolves from the
        # OMNIGENT_HARNESS_IDLE_TIMEOUT_S env var, else the 1-hour default.
        self._idle_timeout_s = (
            idle_timeout_s if idle_timeout_s is not None else _resolve_harness_idle_timeout_s()
        )
        self._reaper_interval_s = reaper_interval_s
        self._tmp_parent = tmp_parent if tmp_parent is not None else _default_tmp_parent()
        # Pre-allocate the instance dir path so it stays stable
        # across re-entrant ``start()`` calls (idempotent boot).
        self._instance_dir = self._tmp_parent / f"ap-{uuid.uuid4().hex}"
        # Monotonic clock at ``start()``; the harness_started event reports each
        # spawn's readiness latency relative to it (harness boot vs manager boot).
        self._started_at: float | None = None
        self._entries: dict[str, _SubprocessEntry] = {}
        self._closing_entries: dict[str, tuple[str, _SubprocessEntry]] = {}
        self._retired_owners: dict[str, HarnessResidentSnapshot] = {}
        self._spawning_sessions: set[str] = set()
        self._exit_coverage_complete = True
        # Per-conversation in-flight harness response_id. The runner's
        # ``proxy_stream`` populates it via :meth:`mark_in_flight` when
        # the harness emits ``response.created`` and clears it via
        # :meth:`clear_in_flight` at stream end (``_on_proxy_stream_end``,
        # reached on every terminal path). Two readers depend on it:
        # :meth:`forward_cancel` translates an AP-side cancel into the
        # harness's own response_id (AP's ``task_id`` and the harness's
        # ``resp_<uuid>`` are different identifiers; the harness scaffold's
        # ``/cancel`` route keys ``_in_flight`` by the harness id only),
        # and the idle reaper skips any conversation present here so an
        # actively-streaming turn is never reaped mid-flight.
        self._in_flight_response_ids: dict[str, str] = {}
        # Per-conversation spawn lock — see §Process management:
        # Spawn lock. The lock guards the lazy-init window in
        # ``get_client``; uncontested after the first spawn for a
        # given conv_id.
        self._spawn_locks: dict[str, asyncio.Lock] = {}
        # Per-conversation release generation. ``get_client`` samples this
        # before waiting on the spawn lock; ``release`` bumps it under that
        # lock before close. Older waiters fail instead of respawning after
        # teardown; acquisitions arriving during close sample the new generation.
        # Failed teardown restores the old generation with the retained handle.
        self._release_generations: dict[str, int] = {}
        # Sessions governed by the Server's idle-CLI pool keep their harness
        # subprocess until an explicit overflow/archive release arrives.
        self._retention_managed: dict[str, float] = {}
        # Top-level lock for ``_entries`` / ``_spawn_locks`` dict
        # mutations themselves (the entries within are guarded by
        # their per-conv locks).
        self._registry_lock = asyncio.Lock()
        self._reaper_task: asyncio.Task[None] | None = None
        self._started = False
        # Set at the start of ``shutdown`` so an in-flight cold spawn
        # cannot register a live process after teardown begins.
        self._shutting_down = False
        # Harness fork channel to the runner zygote, present only when this
        # runner was itself zygote-forked (the inherited fd is in the env).
        # When set, harness subprocesses are forked from the zygote — sharing
        # its import graph copy-on-write — instead of exec'd fresh; disabled on
        # first failure so we fall back to a direct exec for the process's life.
        self._harness_zygote = HarnessZygoteClient.from_env()
        self._harness_zygote_disabled = False
        # Hook called when a mid-response entry is respawned (model/harness switch).
        # Only fires when the replaced process had an in-flight response; invoked
        # outside the spawn lock so the callback can re-enter get_client without deadlock.
        self._on_harness_respawn: Callable[[str, str, str], Awaitable[None]] | None = None

    def set_respawn_hook(self, hook: Callable[[str, str, str], Awaitable[None]] | None) -> None:
        """Register the runner-side respawn→resync hook.

        Called once by ``create_runner_app`` to wire
        ``_resync_turn_state``. The hook fires from :meth:`get_client`
        whenever an existing entry that HAD AN IN-FLIGHT RESPONSE is
        respawned for a model or harness switch — see
        :attr:`_on_harness_respawn`.

        :param hook: Async ``(conversation_id, reason, replaced_response_id)
            -> None`` callback, or ``None`` to clear (the default when no
            runner is wired).
        """
        self._on_harness_respawn = hook

    def manage_for_retention(self, conversation_id: str) -> None:
        """Lease the legacy harness TTL decision to the Server pool."""
        self._retention_managed[conversation_id] = time.monotonic() + RETENTION_LEASE_S

    def unmanage_for_retention(self, conversation_id: str) -> None:
        """Return one session's harness subprocess to the legacy TTL."""
        self._retention_managed.pop(conversation_id, None)

    def _retention_expiry(self, conversation_id: str) -> float | None:
        expiry = self._retention_managed.get(conversation_id)
        if expiry is not None and expiry <= time.monotonic():
            self._retention_managed.pop(conversation_id, None)
            _logger.info("harness retention lease expired for conversation %s", conversation_id)
            return None
        return expiry

    def has_retention_managed_sessions(self) -> bool:
        """Return whether a retained harness should keep its Runner alive."""
        for conversation_id in list(self._retention_managed):
            if self._retention_expiry(conversation_id) is None:
                continue
            if conversation_id not in self._entries:
                self._retention_managed.pop(conversation_id, None)
        return bool(self._retention_managed)

    def _retention_activity_token(
        self,
        conversation_id: str,
        entry: _SubprocessEntry,
    ) -> str:
        generation = self._release_generations.get(conversation_id, 0)
        return f"{generation}:{entry.last_used_at:.9f}"

    async def resident_inventory(
        self, *, context_reads: tuple[HarnessContextInventorySnapshot, ...] | None = None
    ) -> HarnessInventorySnapshot:
        """Read owned harnesses without spawning, probing, or changing retention."""
        async with self._registry_lock:
            entries = [(session_id, entry, False) for session_id, entry in self._entries.items()]
            entries.extend(
                (session_id, entry, True) for session_id, entry in self._closing_entries.values()
            )
            snapshots = tuple(
                HarnessResidentSnapshot(
                    incarnation_id=entry.incarnation_id,
                    session_id=session_id,
                    harness=entry.harness,
                    closing=closing,
                    wrapper_exited=entry.process.returncode is not None,
                    exit_confirmed=entry.exit_confirmed,
                )
                for session_id, entry, closing in entries
            )
            current_incarnations = {snapshot.incarnation_id for snapshot in snapshots}
            retired = tuple(
                owner
                for incarnation, owner in self._retired_owners.items()
                if incarnation not in current_incarnations
            )
            contexts = None
            if context_reads is not None:
                reads = {
                    (read.owner.session_id, read.owner.incarnation_id): read
                    for read in context_reads
                }
                contexts = tuple(
                    read
                    if (
                        (read := reads.get((session_id, entry.incarnation_id))) is not None
                        and read.owner == snapshot
                        and self._entries.get(session_id) is entry
                        and self._started
                        and not self._shutting_down
                        and not closing
                        and not entry.teardown_started
                        and not entry.exit_confirmed
                        and entry.process.returncode is None
                        and not entry.client.is_closed
                        and self._release_generations.get(session_id, 0) == read.release_generation
                    )
                    else None
                    for snapshot, (session_id, entry, closing) in zip(
                        snapshots, entries, strict=True
                    )
                ) + (None,) * len(retired)
            return HarnessInventorySnapshot(
                snapshots + retired,
                self._exit_coverage_complete and not self._spawning_sessions,
                contexts,
            )

    async def read_resident_inventory(
        self, owner: HarnessResidentSnapshot, *, timeout_s: float = 5.0
    ) -> HarnessContextInventorySnapshot | None:
        """Read an existing selected owner's channel; any stale or invalid evidence is unknown."""
        reconcile = await self._prepare_resident_inventory(
            owner, timeout_s=timeout_s, include_threads=False
        )
        snapshot = reconcile()
        return snapshot.context if snapshot is not None else None

    async def prepare_context_inventory_v2(
        self, owner: HarnessResidentSnapshot, *, timeout_s: float = 5.0
    ) -> Callable[[], HarnessContextEvidenceSnapshotV2]:
        """Negotiate v2 on the selected channel; old peers and stale bindings stay unknown."""
        read_id = uuid.uuid4().hex
        started = time.monotonic()
        generation = 0

        def unknown(reason: str, *, unsupported: bool = False) -> HarnessContextEvidenceSnapshotV2:
            return HarnessContextEvidenceSnapshotV2(
                owner,
                generation,
                unknown_context_evidence_v2(
                    owner.session_id, read_id, reason, unsupported=unsupported
                ),
                time.monotonic() - started,
            )

        if not 0 < timeout_s <= 5.0:
            return lambda: unknown("invalid_read_budget")
        module_manifest = tuple(sorted(_HARNESS_MODULES.copy().items()))
        contribution_manifest = loaded_harness_manifest()
        try:
            async with asyncio.timeout_at(started + timeout_s):
                selection = await self._select_resident_inventory_owner(owner)
                if selection is None:
                    return lambda: unknown("owner_unbound")
                client, generation, still_current = selection
                async with client.stream(
                    "GET",
                    f"/v2/sessions/{quote(owner.session_id, safe='')}/resident-context-inventory",
                    params={"read_id": read_id},
                    timeout=timeout_s,
                    follow_redirects=False,
                ) as response:
                    if response.status_code == 404:
                        return lambda: unknown("peer_needs_update", unsupported=True)
                    if (
                        response.status_code != 200
                        or response.headers.get("Omnigent-Context-Inventory-Contract")
                        != CONTEXT_INVENTORY_V2
                    ):
                        return lambda: unknown("contract_unavailable")
                    payload = bytearray()
                    async for chunk in response.aiter_bytes():
                        if len(payload) + len(chunk) > CONTEXT_INVENTORY_MAX_BYTES:
                            return lambda: unknown("read_byte_budget")
                        payload.extend(chunk)
            evidence = decode_context_evidence_v2(
                bytes(payload),
                read_id=read_id,
                authority=harness_context_authority_v2(owner.session_id),
                expected_scopes=(executor_context_scope_v2(owner.session_id),),
            )
        except (httpx.HTTPError, TimeoutError, ValueError, RuntimeError):
            return lambda: unknown("invalid_or_failed_read")

        def reconcile() -> HarnessContextEvidenceSnapshotV2:
            if not still_current():
                return unknown("owner_changed")
            current_modules = tuple(sorted(_HARNESS_MODULES.copy().items()))
            current_contributions = loaded_harness_manifest()
            reason = None
            modules = dict(current_modules)
            if (
                current_modules != module_manifest
                or current_contributions != contribution_manifest
            ):
                reason = "harness_source_manifest_changed"
            elif current_contributions is None:
                reason = "harness_source_manifest_unavailable"
            elif current_contributions.load_errors:
                reason = "harness_plugin_load_errors"
            elif any(
                modules.get(name) != module for name, module in current_contributions.modules
            ):
                reason = "harness_registry_manifest_mismatch"
            elif not _registered_module_path(owner.harness, modules):
                reason = "harness_source_unregistered"
            elif _registered_module_path(
                owner.harness, dict(current_contributions.modules)
            ) != _registered_module_path(owner.harness, modules):
                reason = "harness_registry_manifest_mismatch"
            elapsed = time.monotonic() - started
            sources = evidence.sources
            if reason is not None:
                sources = tuple(
                    source.model_copy(
                        update={
                            "coverage": "unsupported"
                            if source.coverage == "unsupported"
                            else "partial",
                            "unresolved": (
                                *source.unresolved[:999],
                                UnresolvedContextV2(
                                    candidate=None,
                                    reason=reason
                                    if len(source.unresolved) < 1000
                                    else "harness_manifest_reason_budget",
                                ),
                            ),
                            "membership_revision": None,
                            "context_revision": None,
                            "work_revision": None,
                            "revision_authority": "observation_only",
                            "age_upper_bound_s": None,
                            "work_bindings": None,
                        }
                    )
                    for source in sources
                )
            aged = evidence.model_copy(
                update={
                    "sources": tuple(
                        source.model_copy(
                            update={
                                "age_upper_bound_s": (
                                    source.age_upper_bound_s + elapsed
                                    if source.age_upper_bound_s is not None
                                    else None
                                ),
                            }
                        )
                        for source in sources
                    ),
                }
            )
            return HarnessContextEvidenceSnapshotV2(owner, generation, aged, elapsed)

        return reconcile

    async def prepare_resident_thread_inventory(
        self, owner: HarnessResidentSnapshot, *, timeout_s: float = 5.0
    ) -> Callable[[], HarnessThreadInventorySnapshot | None]:
        """Read the existing channel; recheck its binding after other sources await."""
        return await self._prepare_resident_inventory(
            owner, timeout_s=timeout_s, include_threads=True
        )

    async def _prepare_resident_inventory(
        self, owner: HarnessResidentSnapshot, *, timeout_s: float, include_threads: bool
    ) -> Callable[[], HarnessThreadInventorySnapshot | None]:
        if not 0 < timeout_s <= 5.0:
            return lambda: None
        selection = await self._select_resident_inventory_owner(owner)
        if selection is None:
            return lambda: None
        client, generation, still_current = selection
        endpoint = "resident-thread-inventory" if include_threads else "resident-inventory"
        thread_ids = None
        try:
            response = await asyncio.wait_for(
                client.get(
                    f"/v1/sessions/{quote(owner.session_id, safe='')}/{endpoint}",
                    timeout=timeout_s,
                    follow_redirects=False,
                ),
                timeout=timeout_s,
            )
            if response.status_code != 200:
                return lambda: None
            payload = response.json()
            expected = {"inventory", "thread_ids"} if include_threads else {"inventory"}
            if not isinstance(payload, dict) or set(payload) != expected:
                return lambda: None
            raw = payload["inventory"]
            if (
                not isinstance(raw, dict)
                or set(raw) != {field.name for field in fields(ExecutorResidentInventory)}
                or not isinstance(raw["owners"], list)
                or any(
                    not isinstance(item, dict)
                    or set(item) != {field.name for field in fields(ExecutorResidentOwner)}
                    for item in raw["owners"]
                )
            ):
                return lambda: None
            inventory = _RESIDENT_INVENTORY_DECODER.validate_json(json.dumps(raw), strict=True)
            if inventory.aliases_complete or inventory.context_coverage_complete:
                return lambda: None
            shared_context_ids = {
                context_id
                for context_id, count in Counter(
                    item.vendor_context_id
                    for item in inventory.owners
                    if item.vendor_context_id is not None
                ).items()
                if count > 1
            }
            if not shared_context_ids.issubset(inventory.ambiguous_context_ids):
                return lambda: None
            identities = {item.incarnation_id for item in inventory.owners}
            if (
                len(identities) != len(inventory.owners)
                or not all(inventory.ambiguous_context_ids)
                or len(set(inventory.ambiguous_context_ids))
                != len(inventory.ambiguous_context_ids)
                or any(
                    not item.incarnation_id
                    or not item.session_keys
                    or not all(item.session_keys)
                    or len(set(item.session_keys)) != len(item.session_keys)
                    or (
                        item.transport_generation is not None
                        and (
                            item.transport_generation < 0
                            or not item.started
                            or item.closing
                            or item.cleanup_complete
                        )
                    )
                    for item in inventory.owners
                )
            ):
                return lambda: None
            if include_threads:
                thread_ids = _RESIDENT_THREAD_IDS_DECODER.validate_json(
                    json.dumps(payload["thread_ids"]), strict=True
                )
                if thread_ids is not None and (
                    len(thread_ids) != len(inventory.owners)
                    or any(
                        ids is not None
                        and (
                            item.transport_generation is None
                            or len(ids) > _MAX_RESIDENT_THREAD_IDS
                            or not all(ids)
                            or len(set(ids)) != len(ids)
                        )
                        for item, ids in zip(inventory.owners, thread_ids, strict=True)
                    )
                ):
                    return lambda: None
        except (httpx.HTTPError, TimeoutError, ValueError, RuntimeError):
            return lambda: None
        async with self._registry_lock:
            if not still_current():
                return lambda: None
            snapshot = HarnessThreadInventorySnapshot(
                HarnessContextInventorySnapshot(owner, generation, inventory), thread_ids
            )
        return lambda: snapshot if still_current() else None

    async def _select_resident_inventory_owner(
        self, owner: HarnessResidentSnapshot
    ) -> tuple[httpx.AsyncClient, int, Callable[[], bool]] | None:
        async with self._registry_lock:
            entry = self._entries.get(owner.session_id)
            if entry is None or owner.closing or owner.wrapper_exited or owner.exit_confirmed:
                return None
            client, process = entry.client, entry.process
            generation = self._release_generations.get(owner.session_id, 0)

            def still_current() -> bool:
                return (
                    self._started
                    and not self._shutting_down
                    and self._entries.get(owner.session_id) is entry
                    and entry.incarnation_id == owner.incarnation_id
                    and entry.harness == owner.harness
                    and entry.client is client
                    and entry.process is process
                    and not entry.teardown_started
                    and not entry.exit_confirmed
                    and entry.incarnation_id not in self._closing_entries
                    and process.returncode is None
                    and not client.is_closed
                    and self._release_generations.get(owner.session_id, 0) == generation
                )

            return (client, generation, still_current) if still_current() else None

    async def retention_snapshot(
        self,
        conversation_id: str,
        *,
        idle_threshold_s: float,
    ) -> dict[str, str | float | bool] | None:
        """Describe a verified resident harness without creating one."""
        async with self._registry_lock:
            entry = self._entries.get(conversation_id)
            if entry is None or entry.process.returncode is not None:
                return None
            family = cli_family_for_resident_harness(entry.harness)
            if family is None:
                return {"present": True, "supported": False}
            busy = conversation_id in self._in_flight_response_ids
            idle_seconds = 0.0 if busy else max(0.0, time.monotonic() - entry.last_used_at)
            return {
                "present": True,
                "supported": True,
                "family": family,
                "busy": busy,
                "eligible": not busy and idle_seconds >= idle_threshold_s,
                "idle_seconds": idle_seconds,
                "activity_token": self._retention_activity_token(conversation_id, entry),
            }

    async def release_if_retention_idle(
        self,
        conversation_id: str,
        *,
        idle_threshold_s: float,
        expected_activity_token: str,
    ) -> str:
        """Release the exact resident harness generation selected as idle."""
        spawn_lock = await self._get_spawn_lock(conversation_id)
        async with spawn_lock:
            async with self._registry_lock:
                entry = self._entries.get(conversation_id)
                if entry is None or entry.process.returncode is not None:
                    self._retention_managed.pop(conversation_id, None)
                    return "absent"
                if cli_family_for_resident_harness(entry.harness) is None:
                    self._retention_managed.pop(conversation_id, None)
                    return "unsupported"
                if conversation_id in self._in_flight_response_ids:
                    entry.last_used_at = time.monotonic()
                    return "busy"
                if expected_activity_token != self._retention_activity_token(
                    conversation_id, entry
                ):
                    return "stale"
                if time.monotonic() - entry.last_used_at < idle_threshold_s:
                    return "not_eligible"
                released = self._entries.pop(conversation_id)
                self._closing_entries[released.incarnation_id] = (conversation_id, released)
                saved_expiry = self._retention_expiry(conversation_id)
                self._retention_managed.pop(conversation_id, None)
                previous_generation = self._release_generations.get(conversation_id, 0)
                self._release_generations[conversation_id] = previous_generation + 1
            try:
                closed = await self._close_entry(released)
            except BaseException:
                async with self._registry_lock:
                    if released.process.returncode is None and not released.exit_confirmed:
                        self._release_generations[conversation_id] = previous_generation
                        if conversation_id not in self._entries:
                            self._entries[conversation_id] = released
                            if saved_expiry is not None:
                                self._retention_managed[conversation_id] = max(
                                    saved_expiry,
                                    self._retention_managed.get(conversation_id, saved_expiry),
                                )
                    self._finish_closing_entry(conversation_id, released)
                raise
            if closed:
                self._closing_entries.pop(released.incarnation_id, None)
                return "released"
            async with self._registry_lock:
                self._release_generations[conversation_id] = previous_generation
                if conversation_id not in self._entries:
                    self._entries[conversation_id] = released
                    if saved_expiry is not None:
                        self._retention_managed[conversation_id] = max(
                            saved_expiry,
                            self._retention_managed.get(conversation_id, saved_expiry),
                        )
                self._closing_entries.pop(released.incarnation_id, None)
            return "failed"

    @property
    def instance_dir(self) -> Path:
        """
        This Omnigent instance's per-instance directory.

        :returns: Path like ``/tmp/omnigent/ap-<uuid>``.
        """
        return self._instance_dir

    def socket_path(self, conversation_id: str) -> Path:
        """
        Per-conversation Unix socket path.

        Useful for callers that need to construct a separate
        ``httpx.AsyncClient`` against the same socket — e.g.,
        tests that issue PATCH / cancel concurrently with an
        open streaming response from the manager-owned client
        (sharing one client across both ends can block the
        second request on the first's keepalive connection).

        :param conversation_id: AP-allocated conversation id.
        :returns: Absolute Unix socket path the runner bound /
            would bind for this conversation.
        """
        return _socket_path(self._instance_dir, conversation_id)

    async def start(self, *, sweep_orphans: bool = True) -> None:
        """
        Initialize the per-instance dir and start the idle reaper.

        Safe to call more than once; the second call is a no-op.
        Idempotent so AP's lifespan handler doesn't have to track
        whether boot already ran.

        :param sweep_orphans: Whether this process owns machine-global stale
            harness cleanup. Host-spawned runners disable it because the host
            performs the sweep outside session startup.
        """
        if self._started:
            return
        self._shutting_down = False
        self._tmp_parent.mkdir(mode=_DIR_MODE, parents=True, exist_ok=True)
        if sweep_orphans:
            # Sweep BEFORE creating our own dir, so a crashed prior instance
            # whose dir uuid happens to collide with ours gets cleaned first.
            await sweep_orphaned_harness_processes(tmp_parent=self._tmp_parent)
        self._ensure_instance_dir()
        self._reaper_task = asyncio.create_task(
            self._idle_reaper_loop(),
            name="harness-process-manager-idle-reaper",
        )
        self._started = True
        self._started_at = time.monotonic()
        _logger.info(
            "HarnessProcessManager started; instance_dir=%s",
            self._instance_dir,
        )

    async def get_client(
        self,
        conversation_id: str,
        harness: str,
        env: dict[str, str] | None = None,
    ) -> httpx.AsyncClient:
        """
        Return the per-conversation httpx client, spawning lazily.

        The first call for a given ``conversation_id`` spawns a
        runner subprocess of the right harness type, waits for the
        Unix socket to appear, and constructs an
        :class:`httpx.AsyncClient` over it. Subsequent calls
        return the cached client. Model changes restart harnesses without live
        switching support; changes to OS policies or ACP startup options also restart them.

        Crash detection: if the previously-spawned subprocess has
        exited (``returncode is not None``), or its Unix socket has
        disappeared, the entry is dropped and a fresh subprocess is
        spawned with the ``env`` provided on the call that triggered
        the respawn.
        Per-conversation lock ensures concurrent callers during
        the lazy-init window don't race two subprocesses onto the
        same socket — see §Process management: Spawn lock for the
        rationale.

        :param conversation_id: AP-allocated conversation id, e.g.
            ``"conv_abc123"``.
        :param harness: Registry key in
            :data:`omnigent.runtime.harnesses._HARNESS_MODULES`,
            e.g. ``"claude-sdk"``.
        :param env: Per-spawn environment variable overrides
            merged on top of ``os.environ`` for the subprocess,
            e.g. ``{"HARNESS_CLAUDE_SDK_GATEWAY": "true",
            "HARNESS_CLAUDE_SDK_DATABRICKS_PROFILE": "<your-profile>"}``.
            Caller-supplied keys win on conflicts. ``None`` inherits
            ``os.environ`` minus the runner-auth secrets stripped by
            ``_build_harness_spawn_env``. For a retained worker, ``None``
            preserves its OS policy; an explicit mapping (including ``{}``)
            compares the merged policy and replaces the worker if changed. Used by AP's
            workflow dispatch to thread per-spec executor config
            into the subprocess without polluting AP's own
            ``os.environ`` (which would race across concurrent
            conversations with different specs).
        :returns: The cached or freshly-constructed
            :class:`httpx.AsyncClient` bound to the
            per-conversation Unix socket.
        :raises RuntimeError: If ``start()`` was not called first
            (process manager not initialized), the manager is shutting
            down, a ``release`` invalidated this waiter, or the spawn
            fails to produce a usable socket within the readiness
            timeout.
        """
        if not self._started:
            raise RuntimeError("HarnessProcessManager.get_client called before start()")
        # Sample before waiting so a ``release`` that runs while we are
        # queued (behind the holder or behind that release) invalidates
        # this call. A later ``get_client`` after release samples the
        # bumped generation, including while close is in progress, and may respawn.
        async with self._registry_lock:
            start_generation = self._release_generations.get(conversation_id, 0)
        # Non-None only for a deliberate replacement of an in-flight entry
        # (not crash respawns — those are already covered by the orphan watchdog).
        respawn_reason: str | None = None

        def refuse_when_shutting_down() -> None:
            if self._shutting_down:
                raise RuntimeError("HarnessProcessManager stopped during harness spawn")

        # The replaced entry's in-flight response id, captured at the respawn
        # decision (before ``_close_entry``). ``None`` means the replaced process
        # was NOT mid-response — a between-turns switch that strands no turn, so
        # the hook must not fire. Carried into the hook so the runner can
        # identity-match the turn it is about to cancel.
        replaced_response_id: str | None = None

        async def retire_for_respawn(entry: _SubprocessEntry, reason: str) -> bool:
            nonlocal respawn_reason, replaced_response_id
            response_id = self._in_flight_response_ids.get(conversation_id)
            closed = False
            try:
                closed = await self._close_entry(entry)
                return closed
            finally:
                # Teardown can confirm exit and then re-raise cancellation.
                # Keep a surviving process and its response registered for retry.
                if closed or entry.exit_confirmed:
                    self._entries.pop(conversation_id, None)
                    self._in_flight_response_ids.pop(conversation_id, None)
                    respawn_reason = reason
                    replaced_response_id = response_id

        async def notify_replaced_turn() -> None:
            # Notify only the displaced response after releasing the spawn lock;
            # recovery may re-enter get_client to deliver its interrupt.
            if (
                respawn_reason is not None
                and replaced_response_id is not None
                and self._on_harness_respawn is not None
            ):
                # Recovery failures must preserve the original startup result
                # and allow handing off a healthy replacement.
                try:
                    await self._on_harness_respawn(
                        conversation_id, respawn_reason, replaced_response_id
                    )
                except Exception:  # best-effort recovery signal — never fail handoff
                    _logger.error(
                        "respawn resync hook failed for conversation %s (reason %s); "
                        "harness acquisition proceeds, orphan backstop remains",
                        conversation_id,
                        respawn_reason,
                        exc_info=True,
                    )

        spawn_lock = await self._get_spawn_lock(conversation_id)
        async with contextlib.AsyncExitStack() as cleanup:
            cleanup.push_async_callback(notify_replaced_turn)
            await cleanup.enter_async_context(spawn_lock)
            # ``release`` / ``shutdown`` take this same lock, so a teardown
            # that started while we were waiting cannot race the spawn below.
            if self._shutting_down:
                raise RuntimeError("HarnessProcessManager.get_client called during shutdown")
            async with self._registry_lock:
                current_generation = self._release_generations.get(conversation_id, 0)
            if current_generation != start_generation:
                raise RuntimeError(
                    f"harness for conversation {conversation_id!r} was released "
                    "while get_client waited"
                )
            entry = self._entries.get(conversation_id)
            # "any" control callers may hold an established connection past the
            # unlink; don't kill the turn they're interrupting. Concrete-harness
            # (new-turn) callers reconnect via the pathname and own recovery.
            if (
                not IS_WINDOWS
                and entry is not None
                and harness != "any"
                and entry.process.returncode is None
                and entry.endpoint is not None
                and entry.endpoint.socket_path is not None
                and entry.endpoint.socket_path.parent == self._instance_dir
                and not entry.endpoint.socket_path.exists()
            ):
                refuse_when_shutting_down()
                _logger.warning(
                    "harness %s for conversation %s lost its socket; respawning",
                    entry.harness,
                    conversation_id,
                    extra={
                        "session_id": conversation_id,
                        "event_name": "harness_socket_missing",
                        "attributes": {
                            "harness": entry.harness,
                            "pid": entry.process.pid,
                            "socket_path": str(entry.endpoint.socket_path),
                            "tracked_response_id": self._in_flight_response_ids.get(
                                conversation_id
                            ),
                        },
                    },
                )
                if not await retire_for_respawn(entry, "harness_respawn_socket_missing"):
                    raise RuntimeError(
                        f"harness for conversation {conversation_id!r} "
                        "survived socket-missing teardown"
                    )
                entry = None
            if entry is not None and entry.process.returncode is not None:
                if harness != "any":
                    refuse_when_shutting_down()
                # Prior subprocess died; drop the stale entry and
                # respawn below. The dead client is closed on
                # next ``release`` / ``shutdown`` — leaving it in
                # the dict here would race a fresh spawn.
                _logger.warning(
                    "harness %s for conversation %s exited with %s; respawning",
                    entry.harness,
                    conversation_id,
                    entry.process.returncode,
                    extra={
                        "session_id": conversation_id,
                        "event_name": "harness_exit_detected",
                        "attributes": {
                            "harness": entry.harness,
                            "pid": entry.process.pid,
                            "returncode": entry.process.returncode,
                            "tracked_response_id": self._in_flight_response_ids.get(
                                conversation_id
                            ),
                        },
                    },
                )
                if not await self._close_entry(entry):
                    raise RuntimeError(
                        f"dead harness for conversation {conversation_id!r} could not be reaped"
                    )
                # The retired process cannot emit its terminal stream edge.
                self._in_flight_response_ids.pop(conversation_id, None)
                entry = None
            policy_key = _os_env_key(harness)
            if entry is not None and harness != "any" and entry.harness != harness:
                # The harness is fixed at spawn time (it selects which runner
                # module the subprocess loads), but the socket is keyed by
                # conversation only, so if the session's agent binding changes,
                # a later turn resolves a DIFFERENT harness and must respawn, otherwise the
                # cached subprocess keeps serving the old harness. Mirrors the
                # model-change respawn below.
                #
                # ``"any"`` is the harness-AGNOSTIC sentinel that steering /
                # cancel / interrupt callers pass to reuse the live subprocess
                # (it is not a real harness — see ``get_client(conv, "any")``
                # call sites). It must NOT count as a mismatch, or every such
                # call would tear down and respawn the running harness
                # mid-turn (killing in-flight openai-agents/claude turns).
                _logger.info(
                    "harness for conversation %s changed %r -> %r; respawning",
                    conversation_id,
                    entry.harness,
                    harness,
                )
                respawn_reason = "harness_respawn_agent_switch"
            elif (
                entry is not None
                and harness != "any"
                and env is not None
                and entry.os_env_config != env.get(policy_key, os.environ.get(policy_key))
            ):
                _logger.info(
                    "OS environment policy changed for conversation %s; respawning",
                    conversation_id,
                )
                respawn_reason = "harness_respawn_policy_change"
            elif (
                entry is not None
                and is_acp_harness(harness)
                and env is not None
                and entry.acp_config != _acp_startup_config(env)
            ):
                _logger.info(
                    "ACP startup config changed for conversation %s; respawning",
                    conversation_id,
                )
                respawn_reason = "harness_respawn_agent_switch"
            elif entry is not None and not (
                harness in _LIVE_MODEL_CONFIG_HARNESSES or is_acp_harness(harness)
            ):
                # Most harnesses bake the model into the subprocess env. A
                # later model change respawns them; ACP and harnesses
                # in the live-config set instead apply it in-session.
                requested_model = (env or {}).get(_model_env_key(harness))
                if requested_model is not None and requested_model != entry.model:
                    _logger.info(
                        "harness %s for conversation %s: model changed %r -> %r; respawning",
                        harness,
                        conversation_id,
                        entry.model,
                        requested_model,
                    )
                    respawn_reason = "harness_respawn_model_switch"
            if entry is not None and respawn_reason is not None:
                refuse_when_shutting_down()
                if not await retire_for_respawn(entry, respawn_reason):
                    raise RuntimeError(
                        f"harness for conversation {conversation_id!r} "
                        f"survived teardown ({respawn_reason})"
                    )
                entry = None
            if entry is None:
                if harness == "any":
                    raise NoLiveHarnessError(
                        f"no live harness subprocess for conversation {conversation_id!r}"
                    )
                refuse_when_shutting_down()
                self._spawning_sessions.add(conversation_id)
                try:
                    entry = await self._spawn_entry(conversation_id, harness, env)
                except BaseException:
                    self._exit_coverage_complete = False
                    raise
                finally:
                    self._spawning_sessions.discard(conversation_id)
                # Shutdown may have begun while we awaited readiness; discard
                # rather than registering a process that ``shutdown``'s entry
                # walk would miss. Release bumps generation only while holding
                # this spawn lock, so a concurrent release cannot invalidate
                # mid-spawn — it runs after we drop the lock.
                if self._shutting_down:
                    self._closing_entries[entry.incarnation_id] = (conversation_id, entry)
                    try:
                        if not await self._close_entry(entry):
                            self._entries[conversation_id] = entry
                    finally:
                        self._finish_closing_entry(conversation_id, entry)
                    raise RuntimeError(
                        "HarnessProcessManager shut down during spawn for "
                        f"conversation {conversation_id!r}"
                    )
                self._entries[conversation_id] = entry
            # Use ``time.monotonic()`` directly rather than
            # ``asyncio.get_running_loop().time()`` so the value is
            # comparable across event loops. ``get_client`` may be
            # called from a plain asyncio loop (CPython's default
            # ``loop.time()`` returns ``mach_absolute_time`` on
            # macOS — excludes sleep), but the reaper runs on
            # uvicorn's uvloop event loop (uvloop's ``loop.time()``
            # uses libuv's clock — INCLUDES sleep on macOS). Two
            # different clock domains. Comparing them after a
            # system sleep gave bogus 9-hour diffs that triggered
            # the 30-min idle cutoff and reaped active streams.
            # ``time.monotonic()`` is a single process-wide source
            # both code paths agree on.
            entry.last_used_at = time.monotonic()
            return entry.client

    async def forward_cancel(
        self,
        conversation_id: str,
        timeout_s: float = 5.0,
    ) -> bool:
        """
        Forward an ``interrupt`` event to the harness subprocess
        for *conversation_id*.

        Sends ``{"type": "interrupt"}`` to
        ``POST /v1/sessions/{conversation_id}/events`` per
        ``designs/session_rearchitecture.md`` §3 / §7
        "Flow: interrupt".

        Used by the cancel route to actively interrupt a streaming
        harness turn. Without this direct forward, the harness keeps
        streaming until the LLM call finishes naturally — wasted
        compute and a flood of post-cancel deltas leaking into the
        REPL.

        The harness-side ``response_id`` is looked up from
        ``_in_flight_response_ids``, which the runner's ``proxy_stream``
        populates on ``response.created`` (via :meth:`mark_in_flight`)
        and clears at stream end (via :meth:`clear_in_flight`). If no
        turn is currently live the mapping has no entry and this method
        is a silent no-op.

        Best-effort: a missing harness (no entry registered for
        this conversation) OR a missing in-flight mapping (no turn
        currently running) is a silent no-op (returns ``False``);
        network / HTTP failures are logged and swallowed (return
        ``False``). The 5 s ``timeout_s`` matches the deadline
        ``_post_cancel_to_harness`` uses on the AP-side workflow
        teardown path, so a wedged harness can't block the cancel
        route's response.

        :param conversation_id: The Omnigent conversation id whose
            harness subprocess should receive the cancel.
        :param timeout_s: Max seconds to wait for the harness's
            204. Larger than the typical RTT but small enough to
            not block the cancel route on a wedged peer.
        :returns: ``True`` when the harness acknowledged with 2xx;
            ``False`` if no entry / no in-flight turn / on
            transport error / on harness-side error.
        """
        async with self._registry_lock:
            harness_response_id = self._in_flight_response_ids.get(conversation_id)
            entry = self._entries.get(conversation_id)
        if harness_response_id is None:
            # No live turn (already terminal, or default-LLM agent
            # with no harness). Silent no-op.
            return False
        if entry is None:
            # Defensive: release can prune the entry after an
            # in-flight id is registered but before cancel forwarding.
            return False
        try:
            cancel_url = f"/v1/sessions/{conversation_id}/events"
            resp = await asyncio.wait_for(
                entry.client.post(cancel_url, json={"type": "interrupt"}),
                timeout=timeout_s,
            )
        except (TimeoutError, httpx.HTTPError):
            _logger.exception(
                "harness cancel forward failed: conversation_id=%s harness_response_id=%s",
                conversation_id,
                harness_response_id,
            )
            return False
        if resp.status_code >= 400:
            _logger.warning(
                "harness cancel returned %d for conversation_id=%s harness_response_id=%s",
                resp.status_code,
                conversation_id,
                harness_response_id,
            )
            return False
        return True

    def has_session(self, conversation_id: str) -> bool:
        """
        Check whether a harness subprocess is registered for
        the given conversation.

        :param conversation_id: AP-allocated conversation id,
            e.g. ``"conv_abc123"``.
        :returns: ``True`` if a subprocess entry exists.
        """
        return conversation_id in self._entries

    def registered_client(self, conversation_id: str) -> httpx.AsyncClient | None:
        """Snapshot the registered client without spawning or refreshing its lease.

        Pass the result as ``release(expected_client=...)`` to retire only
        this registration, even if another process replaces it while waiting.

        :param conversation_id: Session whose current registration is needed.
        :returns: The registered client, or ``None`` when no process is registered.
        """
        entry = self._entries.get(conversation_id)
        return entry.client if entry is not None else None

    def running_client(self, conversation_id: str) -> httpx.AsyncClient | None:
        """Return a live registered subprocess client without creating a worker."""
        entry = self._entries.get(conversation_id)
        if entry is None or entry.process.returncode is not None or entry.client.is_closed:
            return None
        return entry.client

    def has_active_turn(self, conversation_id: str) -> bool:
        """
        Check whether the given conversation has an in-flight
        harness response (i.e. a turn is currently streaming).

        :param conversation_id: AP-allocated conversation id,
            e.g. ``"conv_abc123"``.
        :returns: ``True`` if an in-flight response id is
            registered.
        """
        return conversation_id in self._in_flight_response_ids

    def note_activity(self, conversation_id: str) -> None:
        """Refresh the idle lease for an existing harness subprocess.

        Native terminal turns do not pass through ``proxy_stream``, so their
        terminal activity calls this method instead. No-op when the
        conversation has no registered subprocess.

        :param conversation_id: AP-allocated conversation id,
            e.g. ``"conv_abc123"``.
        """
        entry = self._entries.get(conversation_id)
        if entry is not None:
            entry.last_used_at = time.monotonic()

    def mark_in_flight(self, conversation_id: str, response_id: str) -> None:
        """
        Record that *conversation_id* has a live harness turn.

        Called by the runner's ``proxy_stream`` on ``response.created``.
        Registering the response id keeps the idle reaper from killing
        an actively-streaming turn (the reaper skips any conversation
        present in ``_in_flight_response_ids``) and lets
        :meth:`forward_cancel` translate an AP-side cancel into the
        harness's own response id. Always paired with a later
        :meth:`clear_in_flight`.

        :param conversation_id: AP-allocated conversation id,
            e.g. ``"conv_abc123"``.
        :param response_id: The harness-side ``resp_<uuid>`` from the
            ``response.created`` event.
        """
        self._in_flight_response_ids[conversation_id] = response_id

    def clear_in_flight(self, conversation_id: str) -> None:
        """
        Clear the live-turn marker for *conversation_id*.

        Called by the runner from ``_on_proxy_stream_end``, which is
        reached on every terminal path (success, error, status-fail,
        interrupt) — so a dropped or late terminal SSE event cannot
        leave an entry permanently marked in-flight and therefore never
        reaped. No-op if no marker is set.

        :param conversation_id: AP-allocated conversation id,
            e.g. ``"conv_abc123"``.
        """
        self._in_flight_response_ids.pop(conversation_id, None)

    async def release(
        self,
        conversation_id: str,
        *,
        only_if_idle_cutoff: float | None = None,
        expected_client: object = _UNCONDITIONAL_RELEASE,
        can_release: Callable[[], bool] | None = None,
    ) -> bool:
        """
        Terminate and unregister the subprocess for a conversation.

        Called when the conversation reaches a terminal state. No-op
        if no subprocess is registered for the id.

        ``only_if_idle_cutoff`` (the idle reaper's pass cutoff) makes the
        release conditional: the entry is torn down only if it is still
        idle — untouched since the cutoff and with no turn in flight.
        The check happens under the registry lock, atomically with the
        unregister, so a turn that starts while an earlier entry in the
        same reaper pass tears down can never be killed mid-flight
        (mirrors ``pane_reaper``'s busy re-check immediately before
        teardown).

        Note: ``_spawn_locks[conversation_id]`` is intentionally NOT
        removed here. If we removed it, a concurrent caller already
        holding a reference to the lock could be racing a fresh
        ``_get_spawn_lock`` that would create a new lock object —
        the per-conv serialization invariant requires the SAME lock
        instance for all callers of a given conv_id over the AP
        instance's lifetime. The per-lock memory cost is tiny
        (one ``asyncio.Lock``), bounded by the count of unique
        conversation ids the Omnigent instance has ever spawned for. If
        that bound becomes a real problem, switch to a TTL-based
        lock cache.

        Acquires the per-conversation spawn lock before touching
        ``_entries`` so a ``release`` that arrives while ``get_client``
        is still awaiting readiness cannot return early (no entry yet)
        and then lose to a late registration. Bumps the per-conversation
        release generation before closing so older waiters fail while a
        ``get_client`` arriving during close may acquire the successor.
        An unconfirmed teardown restores the original generation with the
        retained process so its activity token remains retryable.
        Lock order is spawn lock then ``_registry_lock``
        — never the reverse while holding both — so this cannot deadlock
        with ``_get_spawn_lock`` (registry only, briefly, before the
        spawn lock is acquired).

        :param conversation_id: AP-allocated conversation id.
        :param expected_client: When supplied, release only the registration
            captured by :meth:`registered_client`, checked under the spawn lock.
        :param can_release: Optional synchronous, side-effect-free ownership
            check, evaluated under the spawn lock immediately before unregistering.
        """
        spawn_lock = await self._get_spawn_lock(conversation_id)
        async with spawn_lock:
            async with self._registry_lock:
                if can_release is not None and not can_release():
                    return False
                if (
                    expected_client is not _UNCONDITIONAL_RELEASE
                    and self.registered_client(conversation_id) is not expected_client
                ):
                    return False
                if only_if_idle_cutoff is not None:
                    current = self._entries.get(conversation_id)
                    if (
                        current is None
                        or current.last_used_at > only_if_idle_cutoff
                        or conversation_id in self._in_flight_response_ids
                        or self._retention_expiry(conversation_id) is not None
                    ):
                        _logger.info(
                            "skipping idle reap for conversation %s: entry became "
                            "active or was already released during the pass",
                            conversation_id,
                        )
                        return False
                # A conditional legacy-TTL release must observe pool ownership
                # before clearing it. Explicit releases relinquish the marker
                # with the same registry mutation that removes the process.
                saved_expiry = self._retention_expiry(conversation_id)
                self._retention_managed.pop(conversation_id, None)
                entry = self._entries.pop(conversation_id, None)
                if entry is not None:
                    self._closing_entries[entry.incarnation_id] = (conversation_id, entry)
                self._in_flight_response_ids.pop(conversation_id, None)
                previous_generation = self._release_generations.get(conversation_id, 0)
                self._release_generations[conversation_id] = previous_generation + 1
                # NOTE: ``_spawn_locks[conversation_id]`` intentionally
                # NOT popped — see this method's docstring for the
                # per-conv lock-identity invariant rationale.
            if entry is None:
                return True
            try:
                closed = await self._close_entry(entry)
            except BaseException:
                async with self._registry_lock:
                    if entry.process.returncode is None and not entry.exit_confirmed:
                        self._release_generations[conversation_id] = previous_generation
                        if conversation_id not in self._entries:
                            self._entries[conversation_id] = entry
                            if saved_expiry is not None:
                                self._retention_managed[conversation_id] = max(
                                    saved_expiry,
                                    self._retention_managed.get(conversation_id, saved_expiry),
                                )
                    self._finish_closing_entry(conversation_id, entry)
                raise
            if closed:
                self._closing_entries.pop(entry.incarnation_id, None)
                return True
            # The process is still alive. Keep the exact handle retryable while
            # the spawn lock prevents a successor from taking this key.
            async with self._registry_lock:
                self._release_generations[conversation_id] = previous_generation
                if conversation_id not in self._entries:
                    self._entries[conversation_id] = entry
                    if saved_expiry is not None:
                        self._retention_managed[conversation_id] = max(
                            saved_expiry,
                            self._retention_managed.get(conversation_id, saved_expiry),
                        )
                self._closing_entries.pop(entry.incarnation_id, None)
            return False

    async def shutdown(self) -> None:
        """
        Stop the reaper, release every remaining subprocess, and
        remove the per-instance directory.

        Called from AP's lifespan teardown. After this returns the
        manager is reset to its pre-``start`` state; a subsequent
        ``start()`` would re-initialize it (uncommon — typically
        Omnigent exits after shutdown).
        """
        if not self._started:
            return
        # Flip before cancelling the reaper / releasing so an in-flight
        # ``get_client`` that is past its spawn-lock wait still discards
        # rather than registering after we finish draining.
        self._shutting_down = True
        if self._reaper_task is not None:
            self._reaper_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._reaper_task
            self._reaper_task = None
        # Include spawn-lock keys so a cold spawn that has not yet
        # registered in ``_entries`` is still linearized with ``release``
        # (``release`` waits on the spawn lock, then tears down whatever
        # got registered). Snapshot under the registry lock; ``release``
        # mutates ``_entries``.
        async with self._registry_lock:
            conv_ids = list(set(self._entries) | set(self._spawn_locks))
        all_released = True
        for conv_id in conv_ids:
            if not await self.release(conv_id):
                all_released = False
        # Best-effort cleanup of our instance dir. If a subprocess
        # we couldn't kill is still holding a socket file, the
        # rmtree leaves it behind; the next Omnigent boot's orphan
        # sweep handles it.
        if all_released:
            shutil.rmtree(self._instance_dir, ignore_errors=True)
        else:
            _logger.error(
                "leaving harness instance directory %s for orphan recovery; "
                "at least one subprocess exit was not confirmed",
                self._instance_dir,
            )
        self._started = False

    async def _get_spawn_lock(self, conversation_id: str) -> asyncio.Lock:
        """
        Return (creating if needed) the per-conversation spawn lock.

        :param conversation_id: AP-allocated conversation id.
        :returns: The :class:`asyncio.Lock` keyed on this id.
        """
        async with self._registry_lock:
            lock = self._spawn_locks.get(conversation_id)
            if lock is None:
                lock = asyncio.Lock()
                self._spawn_locks[conversation_id] = lock
            return lock

    def _ensure_instance_dir(self) -> None:
        # Temporary-file cleanup may remove either directory after start().
        # Recreated state needs the same private modes and live-owner claim.
        self._tmp_parent.mkdir(mode=_DIR_MODE, parents=True, exist_ok=True)
        self._instance_dir.mkdir(mode=_DIR_MODE, parents=True, exist_ok=True)
        write_owner_claim(self._instance_dir, filename=_AP_PID_FILE)

    async def _spawn_entry(
        self,
        conversation_id: str,
        harness: str,
        env: dict[str, str] | None,
    ) -> _SubprocessEntry:
        """
        Launch the runner subprocess and build its client.

        Caller MUST hold the per-conversation spawn lock.

        :param conversation_id: AP-allocated conversation id.
        :param harness: Registry key for the harness to spawn.
        :param env: Per-spawn env-var overrides merged on top of
            ``os.environ`` (caller-supplied keys win on
            conflicts). ``None`` means no overrides — the subprocess
            inherits ``os.environ`` minus the runner-auth secrets
            stripped by ``_build_harness_spawn_env``.
            See :meth:`get_client` for the rationale (per-spec config
            without polluting AP's own ``os.environ``).
        :returns: A populated :class:`_SubprocessEntry`.
        :raises RuntimeError: If the subprocess exits during
            spawn or fails to bind its socket within
            ``_SPAWN_READY_TIMEOUT_S``.
        """
        module_path = _resolve_module_path(harness)
        preparation = asyncio.create_task(asyncio.to_thread(self._ensure_instance_dir))
        try:
            await asyncio.shield(preparation)
        except asyncio.CancelledError:
            # Keep the spawn lock until disk writes finish so shutdown cannot
            # remove the directory while the worker is still recreating it.
            with contextlib.suppress(Exception, asyncio.CancelledError):
                await await_cleanup_task(preparation)
            raise
        endpoint = _HarnessEndpoint.create(self._instance_dir, conversation_id)
        # Defensive: a stale socket file from a previous spawn
        # (released but not cleaned up because of an OS quirk)
        # would block uvicorn binding. Best-effort delete (UDS only).
        endpoint.cleanup()

        # Always build an explicit env dict (never ``None``): the
        # subprocess inherits AP's env (PATH, HOME, PYTHONPATH, provider
        # creds) plus any caller overrides, but the runner's
        # control-plane auth secret is stripped first so the agent
        # payload running in the harness can't impersonate the runner.
        # See ``_build_harness_spawn_env``.
        effective_env: dict[str, str] = _build_harness_spawn_env(env, harness=harness)
        # S1 (security): on Windows the harness IPC is a loopback-TCP listener
        # reachable by any local process, so mint a fresh per-spawn bearer token
        # as the access boundary the uid-isolated UDS provides on POSIX. This is
        # Windows-only: POSIX keeps the UDS and sets no token, leaving the
        # scaffold's auth gate inert. The token is delivered via the harness's
        # private env and presented by our client (below) on every /v1 request.
        auth_token: str | None = None
        if IS_WINDOWS:
            auth_token = secrets.token_urlsafe(32)
            effective_env[_HARNESS_AUTH_TOKEN_ENV] = auth_token

        parent_pid = os.getpid()

        # Subprocess inherits AP's stdout/stderr per §Process
        # management — operators see harness output interleaved
        # with Omnigent logs. The runner doesn't currently prefix lines
        # with ``[<harness> <conv>] `` itself; that's tracked as
        # a follow-up (the design calls for it but the simplest
        # correct behavior — inheritance — is fine for v1).
        #
        # ``--parent-pid`` enables the runner's parent-death
        # watchdog thread so orphaned runners self-terminate
        # when the spawning process exits.
        runner_argv = [
            "--harness",
            harness,
            "--module",
            module_path,
            *endpoint.spawn_args(),
            "--conversation-id",
            conversation_id,
            "--parent-pid",
            str(parent_pid),
        ]
        process_record_path = None
        if IS_WINDOWS:
            # The venv redirector and the actual interpreter can have different PIDs.
            process_record_path = self._instance_dir / f"conv-{uuid.uuid4().hex}.process.json"
            runner_argv.extend(["--process-record", str(process_record_path)])
        spawn_started_at = time.monotonic()
        process = await self._spawn_harness_process(runner_argv, effective_env)
        try:
            if IS_WINDOWS:
                from omnigent.native.windows_processes import process_birth

                birth = process_birth(process.pid)
                if birth is None:
                    raise RuntimeError("Cannot record Windows harness process identity")
                assert process_record_path is not None
                process_record_path.write_text(
                    json.dumps({"pid": process.pid, "create_time": birth}), encoding="utf-8"
                )
            await _wait_for_bind(process, endpoint, harness, conversation_id)
            # The harness process has bound its socket and is ready to serve —
            # the observable "harness started" edge. Report the spawn->ready
            # latency; on a cold runner the first spawn's manager-relative
            # latency is the runner_start -> harness_started interval.
            _now = time.monotonic()
            _logger.info(
                "harness started for conversation %s (harness=%s)",
                conversation_id,
                harness,
                extra=debug_event(
                    "harness_started",
                    session_id=conversation_id,
                    harness=harness,
                    pid=process.pid,
                    spawn_ms=int((_now - spawn_started_at) * 1000),
                    since_manager_start_ms=(
                        int((_now - self._started_at) * 1000)
                        if self._started_at is not None
                        else None
                    ),
                ),
            )
            # The zygote forks this harness, so its command line carries no
            # conversation id; record the ownership while both are in hand.
            await asyncio.to_thread(
                write_owner_entry,
                pid=process.pid,
                conversation_id=conversation_id,
                kind="harness",
            )

            # ``base_url`` is required for relative-URL routing; the
            # actual host portion is irrelevant under uds transport,
            # but httpx insists on a syntactically-valid URL. The
            # default httpx read-timeout (5s) is too short for SSE
            # streams that may pause for tens of seconds during
            # tool dispatch round-trips (action_required → AP
            # call_tool → PATCH → resume); use a generous fixed
            # timeout that still surfaces a genuinely-stuck harness.
            client = _HarnessHttpClient(
                transport=endpoint.make_transport(),
                base_url=endpoint.base_url,
                # S1 (security): present the per-spawn bearer token (Windows only)
                # so the harness scaffold accepts this client and rejects any
                # unauthenticated local peer on the loopback-TCP channel. Empty on
                # POSIX, where the uid-isolated UDS is the access boundary.
                headers=({"Authorization": f"Bearer {auth_token}"} if auth_token else {}),
                # See the comment above the constant for rationale.
                # Connect/write/pool keep the 5s default so a vanished
                # harness still surfaces quickly; read=None defers
                # liveness to the heartbeat path.
                timeout=httpx.Timeout(5.0, read=None),
            )
            return _SubprocessEntry(
                process=process,
                client=client,
                endpoint=endpoint,
                harness=harness,
                # Record the model this subprocess was spawned with so a later
                # turn requesting a different model (e.g. after ``/model``)
                # triggers a respawn in ``get_client`` — the model is a fixed
                # process env var, not re-read per turn.
                model=(env or {}).get(_model_env_key(harness)),
                acp_config=_acp_startup_config(env) if is_acp_harness(harness) else None,
                process_record_path=process_record_path,
                os_env_config=effective_env.get(_os_env_key(harness)),
            )
        except BaseException:
            # From spawn onward the process must have exactly one owner:
            # either it reaches the caller (who registers it in ``_entries``)
            # or it dies here. A cancellation landing in ``_wait_for_bind``
            # (e.g. the turn task cancelled during cold start) would
            # otherwise leak a live runner that ``release`` no-ops on and
            # the idle reaper — which only walks ``_entries`` — never sees.
            if process.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    process.kill()
                # Shield the corpse-wait so a second cancellation cannot
                # abandon the reap halfway; the pending cancellation is
                # re-raised below regardless.
                with contextlib.suppress(BaseException):
                    await asyncio.shield(process.wait())
            with contextlib.suppress(Exception):
                close_subprocess_transport(process)
            with contextlib.suppress(Exception):
                endpoint.cleanup()
            if IS_WINDOWS and process.returncode is not None:
                assert process_record_path is not None
                process_record_path.unlink(missing_ok=True)
            raise

    async def _spawn_harness_process(
        self,
        runner_argv: list[str],
        effective_env: dict[str, str],
    ) -> Any:
        """Spawn the harness ``_runner``, via the zygote fork path or direct exec.

        When this runner was itself zygote-forked, it asks the zygote to
        ``os.fork()`` the harness — sharing the already-imported harness graph
        copy-on-write — and returns an ``asyncio.subprocess.Process``-shaped
        shim. Otherwise (or on any zygote failure, latched for the process's
        life) it falls back to the original ``create_subprocess_exec``. Both
        return a handle exposing the ``returncode`` / ``wait`` / ``send_signal``
        / ``kill`` / ``pid`` surface the manager uses.

        :param runner_argv: The ``_runner`` CLI flags (``--harness`` … ``--parent-pid``).
        :param effective_env: The harness subprocess environment.
        :returns: The process handle (real ``Process`` or ``ZygoteHarnessProc``).
        """
        zygote = self._harness_zygote
        if zygote is not None and not self._harness_zygote_disabled:
            try:
                return await zygote.fork_harness(runner_argv, effective_env)
            except ZygoteHarnessUnavailable as exc:
                _logger.warning(
                    "Harness zygote unavailable (%s); falling back to direct exec", exc
                )
                self._harness_zygote_disabled = True
        return await asyncio.create_subprocess_exec(
            sys.executable,
            # -P keeps the inherited workspace cwd off sys.path so it can't
            # shadow the installed omnigent the harness module comes from.
            "-P",
            "-m",
            "omnigent.runtime.harnesses._runner",
            *runner_argv,
            stdout=None,
            stderr=None,
            env=effective_env,
            **_proc.no_window_kwargs(),
        )

    def _finish_closing_entry(self, session_id: str, entry: _SubprocessEntry) -> None:
        if not entry.exit_confirmed and self._entries.get(session_id) is not entry:
            self._exit_coverage_complete = False
            if len(self._retired_owners) < _MAX_RETIRED_OWNER_CANDIDATES:
                self._retired_owners.setdefault(
                    entry.incarnation_id,
                    HarnessResidentSnapshot(
                        entry.incarnation_id,
                        session_id,
                        entry.harness,
                        closing=True,
                        wrapper_exited=entry.process.returncode is not None,
                        exit_confirmed=False,
                    ),
                )
        self._closing_entries.pop(entry.incarnation_id, None)

    async def _close_entry(self, entry: _SubprocessEntry) -> bool:
        """
        Close the httpx client, terminate the subprocess, and
        remove its socket file.

        Teardown is best-effort and ordered so the process kill — the
        step that actually reclaims the OS resource — always runs even
        if an earlier step raises. ``release`` has already popped the
        entry from ``_entries`` before calling this, so a bare
        ``client.aclose()`` raise (a broken transport, a wedged client)
        that skipped the kill would otherwise leak an *un-tracked*
        subprocess. ``CancelledError`` (a ``BaseException``, not
        ``Exception``) still propagates, so shutdown cancellation is
        unaffected.

        :param entry: The bookkeeping record to tear down.
        """
        entry.teardown_started = True
        cancellation: asyncio.CancelledError | None = None
        try:
            await asyncio.wait_for(entry.client.aclose(), timeout=_RELEASE_GRACE_S)
        except asyncio.CancelledError as exc:
            cancellation = exc
        except Exception:
            # A broken transport must not skip the subprocess kill below.
            _logger.exception("error closing harness client during teardown; continuing")

        reap_task: asyncio.Task[None] | None = None

        async def _reap_windows_once() -> None:
            nonlocal reap_task
            if reap_task is None:
                reap_task = asyncio.create_task(asyncio.to_thread(_proc.kill_tree, entry.process))
            await asyncio.shield(reap_task)

        async def _force_kill_and_wait() -> None:
            if IS_WINDOWS:
                await _reap_windows_once()
            else:
                _proc.kill_tree(entry.process)
            await asyncio.wait_for(entry.process.wait(), timeout=_RELEASE_GRACE_S)

        closed = False
        try:
            if entry.process.returncode is None:
                try:
                    # Tree-aware backstop: this process parents the sandbox
                    # launcher, which forks the real agent. Signalling only the
                    # handle strands both when an executor close() never runs.
                    _proc.terminate_tree(entry.process)
                    await asyncio.wait_for(entry.process.wait(), timeout=_RELEASE_GRACE_S)
                    if IS_WINDOWS:
                        await _reap_windows_once()
                except asyncio.CancelledError as exc:
                    # Cancellation during either wait must not abandon the child.
                    cancellation = exc
                    try:
                        await _force_kill_and_wait()
                    except asyncio.CancelledError as exc:
                        cancellation = exc
                    except Exception:
                        _logger.exception("harness subprocess did not exit during teardown")
                except Exception:
                    # Graceful SIGTERM did not confirm exit. Escalate, but keep
                    # the entry registered if the hard-kill also cannot prove
                    # termination so durable retention work can retry it.
                    try:
                        await _force_kill_and_wait()
                    except asyncio.CancelledError as exc:
                        cancellation = exc
                    except Exception:
                        _logger.exception("harness subprocess did not exit during teardown")
            elif IS_WINDOWS and _proc.has_unresolved_identities(entry.process):
                try:
                    await _reap_windows_once()
                except asyncio.CancelledError as exc:
                    cancellation = exc
                except Exception:
                    _logger.exception("harness descendants did not exit during teardown")
            pid_reaped = False
            if entry.process.returncode is None:
                # A zygote-forked harness learns its exit code from a
                # background poll task; once that poller is cancelled,
                # wait() keeps returning its fallback code without ever
                # recording returncode, so the gate below would misread a
                # dead process as live on every retry. The pid itself is
                # the remaining ground truth — the same probe the poll
                # loop uses when the zygote dies. A live pid stays
                # registered for retry; only a gone pid reaches
                # transport/endpoint cleanup. (The code is recorded by
                # whoever owns the handle — the poll loop for the shim,
                # the transport for a real child — so this path tracks a
                # flag instead of assigning returncode through the
                # ``Process``-shaped union.)
                pid = getattr(entry.process, "pid", None)
                alive = True
                if pid is not None:
                    with contextlib.suppress(Exception):
                        alive = await asyncio.to_thread(_proc.process_alive, pid)
                if not alive:
                    # Prompt for a real zombie (reaped by wait) and
                    # immediate for the shim (cancelled poller); the probe
                    # above — not this return — is the proof of exit.
                    await entry.process.wait()
                    pid_reaped = True
            has_survivors = IS_WINDOWS and _proc.has_unresolved_identities(entry.process)
            closed = (entry.process.returncode is not None or pid_reaped) and not has_survivors
        finally:
            if closed:
                entry.exit_confirmed = True
                if IS_WINDOWS:
                    record = entry.process_record_path or (
                        self._instance_dir / f"conv-{entry.process.pid}.process.json"
                    )
                    record.unlink(missing_ok=True)
                self._closing_entries.pop(entry.incarnation_id, None)
                with contextlib.suppress(Exception):
                    close_subprocess_transport(entry.process)
                # Best-effort socket cleanup. uvicorn's atexit usually
                # handles this when SIGTERM lands cleanly, but a
                # hard-killed runner won't. No-op for TCP endpoints.
                with contextlib.suppress(Exception):
                    entry.endpoint.cleanup()
        if cancellation is not None:
            raise cancellation
        return closed

    async def _idle_reaper_loop(self) -> None:
        """
        Background task: periodically reap idle subprocesses.

        Iterates the registry, releasing any entry whose
        ``last_used_at`` is older than ``idle_timeout_s`` AND
        has no in-flight response on the harness. Sleeps for
        ``reaper_interval_s`` between passes. Terminates on
        :class:`asyncio.CancelledError` from :meth:`shutdown`. A
        non-positive ``idle_timeout_s`` (e.g.
        ``OMNIGENT_HARNESS_IDLE_TIMEOUT_S=0``) disables reaping — each
        pass is a no-op.

        Two safety guards beyond raw ``last_used_at`` checks:

        1. **In-flight skip** — entries with an active
           harness ``response_id`` (set when the harness
           emits ``response.created``, cleared on the
           terminal event) are never reaped. ``last_used_at``
           is updated only by :meth:`get_client`, which is
           called ONCE per turn at the start. During a
           long-running streaming response (e.g. a 20-shell
           parallel-tool turn) the entry's ``last_used_at``
           stays frozen at the start-of-turn timestamp; if
           wall-clock minus that timestamp ever exceeds
           ``idle_timeout_s`` the reaper would close the
           per-conversation httpx client mid-stream and rip
           the underlying anyio UDS stream out from under
           the active ``aiter_text()``, surfacing as
           ``ReadError(ClosedResourceError())`` on the
           harness's ``response.completed`` await.

        2. **``time.monotonic()`` for the cutoff** rather
           than ``asyncio.get_running_loop().time()`` — see
           the comment on :meth:`get_client`'s
           ``last_used_at`` write. Different event loops use
           different clock sources; ``time.monotonic()`` is
           the single process-wide source both ends of the
           comparison agree on.
        """
        while True:
            try:
                await asyncio.sleep(self._reaper_interval_s)
            except asyncio.CancelledError:
                return
            # ``idle_timeout_s <= 0`` disables harness reaping entirely
            # (``OMNIGENT_HARNESS_IDLE_TIMEOUT_S=0``). Without this guard a 0
            # window makes ``cutoff == now``, so every entry (``last_used_at``
            # always <= now) is reaped on each pass — the inverse of "disabled".
            if self._idle_timeout_s <= 0:
                continue
            now = time.monotonic()
            cutoff = now - self._idle_timeout_s
            stale: list[str] = []
            # Snapshot under the lock; ``release`` runs outside so I/O can't block writers.
            async with self._registry_lock:
                for conv_id, entry in self._entries.items():
                    if self._retention_expiry(conv_id) is not None:
                        continue
                    if entry.last_used_at > cutoff:
                        continue
                    if conv_id in self._in_flight_response_ids:
                        continue
                    stale.append(conv_id)
            for conv_id in stale:
                _logger.info(
                    "reaping idle harness subprocess for conversation %s",
                    conv_id,
                )
                try:
                    # Teardown of earlier entries in this pass yields the
                    # loop, so the snapshot above can be stale by the time
                    # this entry's turn comes — release re-checks idleness
                    # atomically with the unregister.
                    await self.release(conv_id, only_if_idle_cutoff=cutoff)
                except Exception:
                    # A release failure (e.g. ``client.aclose()`` on a broken
                    # transport, or ``process.wait()`` raising) must not escape
                    # the loop: an unguarded raise here exits the reaper task
                    # permanently — and silently, since nothing awaits it — so
                    # the instance never reclaims another idle subprocess for
                    # the rest of its lifetime (FD / memory / socket leak). Log
                    # and continue; the entry stays registered and is retried
                    # on a later pass.
                    _logger.exception(
                        "failed to reap idle harness subprocess for "
                        "conversation %s; will retry on a later pass",
                        conv_id,
                    )


async def sweep_orphaned_harness_processes(*, tmp_parent: Path | None = None) -> None:
    """Clean harness processes left behind by crashed prior instances.

    Host-spawned runners delegate this machine-global work to the host. The
    standalone server keeps calling it from :meth:`HarnessProcessManager.start`.

    :param tmp_parent: Harness socket root to scan. Defaults to the configured
        machine-global root.
    :returns: None.
    """
    root = tmp_parent if tmp_parent is not None else _default_tmp_parent()
    try:
        if not root.exists():
            return
    except OSError as exc:
        _logger.warning(
            "cannot access %s for the orphan sweep: %s; skipping sweep",
            root,
            exc,
        )
        return
    try:
        children = list(root.iterdir())
    except OSError as exc:
        _logger.warning(
            "cannot enumerate %s for the orphan sweep: %s; skipping sweep",
            root,
            exc,
        )
        return
    for child in children:
        try:
            if not child.is_dir() or not child.name.startswith("ap-"):
                continue
            sentinel = child / _AP_PID_FILE
            if not sentinel.exists():
                # No sentinel: directory either pre-dates the
                # convention or is mid-creation. Leave alone.
                continue
        except OSError as exc:
            _logger.warning(
                "cannot inspect %s during the orphan sweep: %s; skipping",
                child,
                exc,
            )
            continue
        claim = read_owner_claim(child, filename=_AP_PID_FILE)
        if claim is not None:
            # Only a sweeper in the owner's boot and PID namespace can judge it.
            if not owner_is_gone(claim, process_alive=_pid_alive):
                continue
            pid = claim.pid
        else:
            # Legacy PIDs cannot establish which process domain owns the tree.
            continue
        _logger.info(
            "sweeping orphaned Omnigent instance dir %s (pid %d not running)",
            child,
            pid,
        )
        if await _kill_orphan_runners(child):
            shutil.rmtree(child, ignore_errors=True)


async def _kill_orphan_runners(instance_dir: Path) -> bool:
    """Terminate runner processes whose sockets live under *instance_dir*."""
    if IS_WINDOWS:
        from omnigent.native import windows_processes

        complete = True
        records = set(instance_dir.glob("conv-*.process.json"))
        records.update(
            path.with_name(path.name.removesuffix(".job.json") + ".process.json")
            for path in instance_dir.glob("conv-*.job.json")
        )
        for record in records:
            if not await asyncio.to_thread(windows_processes.reap_record, record):
                complete = False
        return complete
    all_pids: set[int] = set()
    for socket_file in instance_dir.glob("conv-*.sock"):
        for pid in await _pids_holding_socket(socket_file):
            try:
                os.kill(pid, signal.SIGTERM)
                all_pids.add(pid)
            except ProcessLookupError:
                continue
            except PermissionError:
                _logger.warning(
                    "cannot signal orphan runner pid %d (permission denied)",
                    pid,
                )

    if not all_pids:
        return True
    await asyncio.sleep(_ORPHAN_SIGTERM_GRACE_S)
    for pid in all_pids:
        if not _pid_alive(pid):
            continue
        _logger.warning(
            "orphan runner pid %d survived SIGTERM; escalating to SIGKILL",
            pid,
        )
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.kill(pid, getattr(signal, "SIGKILL", signal.SIGTERM))
    return True


def _pid_alive(pid: int) -> bool:
    """
    Return True if ``pid`` is still in the process table.

    On POSIX this is ``os.kill(pid, 0)``: a process that was killed but not yet
    reaped is still a zombie in the table and counts as alive here. That matters
    — callers (the orphan sweep, and tests that SIGKILL a harness then wait on
    this before expecting a respawn) use ``not _pid_alive(pid)`` as a proxy for
    "fully reaped", which is the moment the asyncio child watcher sets the
    subprocess ``returncode`` and ``get_client`` respawns. A psutil probe that
    treats a zombie as already-dead would break that synchronization (the wait
    returns while ``returncode`` is still ``None``).

    ``os.kill(pid, 0)`` cannot be used on Windows — it maps to
    ``TerminateProcess`` and would *kill* the target — so there we fall back to
    the psutil probe. (Windows has no zombies, so the distinction is moot.)

    :param pid: OS process id to check.
    :returns: True if the process exists, False otherwise.
    """
    if IS_WINDOWS:
        return _proc.process_alive(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        # Exists but owned by another user — for the orphan sweep that means
        # "live, leave alone".
        return True
    return True


async def _pids_holding_socket(socket_path: Path) -> list[int]:
    """
    Return the OS PIDs that have ``socket_path`` open.

    Used by the orphan sweep to find the runner subprocess
    holding an abandoned socket. Shells out to ``lsof`` for
    portability across Linux + macOS without a third-party dep
    (``psutil`` would also work but adds an install).

    Returns an empty list on any subprocess error so the caller
    can keep going — orphan cleanup is best-effort.

    :param socket_path: The socket file to look up holders for.
    :returns: List of holding PIDs (often a single one — the
        bound runner).
    """
    try:
        proc = await asyncio.create_subprocess_exec(
            "lsof",
            "-t",
            str(socket_path),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except OSError:
        return []
    stdout, _ = await proc.communicate()
    if proc.returncode != 0:
        return []
    pids: list[int] = []
    for line in stdout.decode("utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            pids.append(int(line))
        except ValueError:
            continue
    return pids
