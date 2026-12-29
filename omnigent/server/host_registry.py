"""In-memory registry of live host WebSocket connections.

Each server replica maintains one :class:`HostRegistry` tracking
hosts with active WebSocket tunnels on this replica. The persistent
``hosts`` DB table (queried by ``HostStore``) is the cross-replica
source of truth for which hosts exist; this registry only tracks
which hosts are live *here*.

Simpler than :class:`TunnelRegistry` because the host tunnel
carries only control frames (launch/stop runner), not HTTP
request/response traffic. No per-request reassembly queues needed.

The registry also holds what connected hosts *report* about themselves and
nothing persists — today the per-family gateway-inference map (see
:mod:`omnigent.gateway_inference`) and interactive-shell inventory. They are
delivered on the connect handshake, so a replica that has never seen a host
simply knows nothing about them until the host reconnects and re-reports.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import threading
import time
from _thread import LockType
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, TypedDict
from uuid import uuid4
from weakref import WeakValueDictionary

from cachetools import TTLCache

from omnigent._platform import normalize_interactive_shells
from omnigent.db.account_authority import (
    AccountAuthority,
    account_generation,
    current_account_user,
)
from omnigent.db.db_models import InvalidUuidError, current_workspace_id, uuid_to_bytes
from omnigent.harness_accounts import HarnessAccounts
from omnigent.harness_availability import HarnessAvailability
from omnigent.host.cxrouter_completion_observations import (
    CompletionObservationIndex,
    parse_completion_observations_snapshot,
    snapshot_digest,
)
from omnigent.host.cxrouter_live_route import LiveRoute
from omnigent.host.frames import (
    CAP_CODEX_COMPLETION_OBSERVATIONS,
    CAP_CODEX_SIDE_CHAT,
    CAP_KEEP_WARM,
    CAP_WAIT_PROBE_V1,
    HarnessAdmission,
    HostAgentSettingsResultFrame,
    HostHelloFrame,
    HostMcpServersResultFrame,
    HostMcpToolsResultFrame,
    HostPluginsResultFrame,
    HostProbeAccountsFrame,
    HostSetMcpServerEnabledResultFrame,
    HostSkillContentResultFrame,
    HostSkillsResultFrame,
    HostWaitProbeFrame,
    HostWaitProbeResultFrame,
    HostWorkspaceReplyFrame,
    encode_host_frame,
)
from omnigent.host.harness_startup import HarnessStartup
from omnigent.runner.transports.ws_tunnel.diagnostics import OutboundFrame, TunnelDiagnostics
from omnigent.server.feature_flags import FeatureFlags, McpDisabledServersGate, active_harnesses

_logger = logging.getLogger(__name__)

_expected_host_owner: ContextVar[AccountAuthority | None] = ContextVar(
    "expected_host_owner", default=None
)
_RETRY_SAME_LAUNCH: ContextVar[bool] = ContextVar("_retry_same_launch", default=False)


@contextmanager
def host_owner_scope(user_id: str | None, generation: str | None) -> Iterator[None]:
    """Restrict scheduled host RPCs to their saved owner's registration."""
    owner = AccountAuthority(user_id, generation, current_workspace_id()) if user_id else None
    token = _expected_host_owner.set(owner)
    try:
        yield
    finally:
        _expected_host_owner.reset(token)


def _canonical_host_id(host_id: str) -> str:
    """Reduce a host id to the canonical bare-hex form used as the key.

    Host ids reach the registry in every spelling ``uuid_to_bytes``
    accepts: the bare 32-char hex the tunnel route registers under,
    the legacy ``host_<hex>`` form that pre-migration clients still
    send in REST paths, and the dashed uuid form. The DB layer
    normalizes all of them (``Uuid16``), so the registry must key on
    the same canonical form — otherwise a legacy-form lookup misses a
    live tunnel and runner launches 409 "host is offline" while
    ``GET /v1/hosts`` reports the host online. Ids that aren't
    uuid-shaped at all are keyed verbatim so they simply miss.

    :param host_id: A host id in any accepted spelling, e.g.
        ``"host_a1b2..."``, ``"a1b2..."``, or the dashed uuid.
    :returns: The bare-hex form, or *host_id* unchanged when it is
        not uuid-shaped.
    """
    try:
        return uuid_to_bytes(host_id).hex()
    except InvalidUuidError:
        return host_id


def _fail_pending_harness_startup(conn: HostConnection) -> None:
    """Settle launch settings requests when their tunnel can no longer reply."""
    while conn.pending_harness_startup:
        _, future = conn.pending_harness_startup.popitem()
        if not future.done():
            future.set_result(None)


def _fail_pending_imports(conn: HostConnection) -> None:
    """Fail the connection's in-flight import streams immediately.

    A dead tunnel can never deliver another session frame; without this
    signal the import request only learns of the drop by waiting out its
    per-frame timeout (60s of "Importing…" in the UI).
    """
    while conn.pending_import_local:
        _request_id, queue = conn.pending_import_local.popitem()
        queue.put_nowait(
            (
                "done",
                {
                    "status": "failed",
                    "error": f"host '{conn.host_id}' disconnected mid-import",
                },
            )
        )


def deliver_workspace_reply(conn: HostConnection, frame: HostWorkspaceReplyFrame) -> None:
    """Hand a workspace call's reply to its waiting caller; a late reply is dropped."""
    replies = conn.pending_workspace_calls.get(frame.request_id)
    if replies is not None:
        replies.put_nowait(frame)


def _fail_pending_workspace_calls(conn: HostConnection) -> None:
    """End every in-flight workspace call when its tunnel disconnects or is replaced."""
    for request_id in list(conn.pending_workspace_calls):
        deliver_workspace_reply(
            conn,
            HostWorkspaceReplyFrame(
                request_id=request_id,
                done=True,
                error_code="unavailable",
                error_message=f"host '{conn.host_id}' disconnected",
            ),
        )


def _fail_pending_plugins(conn: HostConnection) -> None:
    """Fail plugin requests as soon as their tunnel disconnects or is replaced."""
    while conn.pending_plugins:
        _request_id, future = conn.pending_plugins.popitem()
        if not future.done():
            future.set_exception(ConnectionError(f"host '{conn.host_id}' disconnected"))


def _fail_pending_skill_content(conn: HostConnection) -> None:
    """Settle lookups immediately when their host connection disappears."""
    while conn.pending_skill_content:
        _request_id, future = conn.pending_skill_content.popitem()
        if not future.done():
            future.set_exception(ConnectionError("host disconnected"))


def _fail_pending_mcp_tools(conn: HostConnection) -> None:
    """Settle probes immediately when their host connection disappears."""
    while conn.pending_mcp_tools:
        _request_id, future = conn.pending_mcp_tools.popitem()
        if not future.done():
            future.set_exception(ConnectionError("host disconnected"))


def _fail_pending_inventory(pending: dict[str, asyncio.Future[Any]], host_id: str) -> None:
    """Fail inventory waiters on their owner loops and clear the retired map."""
    try:
        current_loop = asyncio.get_running_loop()
    except RuntimeError:
        current_loop = None
    while True:
        try:
            _request_id, future = pending.popitem()
        except KeyError:
            break
        if future.done():
            continue
        try:
            owner_loop = future.get_loop()
            if owner_loop.is_closed():
                continue

            def settle(future: asyncio.Future[Any] = future, host_id: str = host_id) -> None:
                if not future.done():
                    future.set_exception(ConnectionError(f"host '{host_id}' disconnected"))

            if owner_loop is current_loop:
                settle()
            else:
                owner_loop.call_soon_threadsafe(settle)
        except RuntimeError:
            # The owner loop can close between the check and scheduling. The
            # pending map is already retired, so there is nothing to wake.
            continue


def _fail_pending_skills(conn: HostConnection) -> None:
    """Fail skill-discovery requests as soon as their host disappears."""
    _fail_pending_inventory(conn.pending_skills, conn.host_id)


def _fail_pending_mcp_servers(conn: HostConnection) -> None:
    """Fail MCP inventory requests as soon as their host disappears."""
    _fail_pending_inventory(conn.pending_mcp_servers, conn.host_id)
    _fail_pending_inventory(conn.pending_mcp_server_enabled, conn.host_id)


def _fail_pending_folder_facts(conn: HostConnection) -> None:
    """Settle folder-facts reads at once when their host goes away.

    The route maps ``WorktreeHostUnavailableError`` to 409; without this the
    request only learns of the drop by waiting out its 15 s timeout.
    """
    from omnigent.server.routes._host_worktree import WorktreeHostUnavailableError

    while conn.pending_folder_facts:
        _request_id, future = conn.pending_folder_facts.popitem()
        if not future.done():
            future.set_exception(
                WorktreeHostUnavailableError(
                    f"host '{conn.host_id}' connection lost during folder facts"
                )
            )


def _fail_pending_worktrees(conn: HostConnection) -> None:
    """Fail worktree requests as soon as their host disappears."""
    for pending in (
        conn.pending_restarts,
        conn.pending_create_worktrees,
        conn.pending_remove_worktrees,
        conn.pending_list_worktrees,
    ):
        _fail_pending_inventory(pending, conn.host_id)


def _fail_pending_wait_probes(conn: HostConnection) -> None:
    """Wake batched wait-probe callers as soon as their tunnel can no longer reply."""
    _fail_pending_inventory(conn.pending_wait_probes, conn.host_id)


def _fail_pending_clones(conn: HostConnection) -> None:
    """Fail clone requests as soon as their host disappears."""
    _fail_pending_inventory(conn.pending_clones, conn.host_id)


def _fail_pending_harness_rpcs(conn: HostConnection) -> None:
    """Wake account/login route waiters when their tunnel disappears."""
    for pending in (
        conn.pending_harness_account_probes,
        conn.pending_harness_refreshes,
        conn.pending_harness_login_starts,
        conn.pending_harness_login_cancels,
        conn.pending_harness_logouts,
    ):
        _fail_pending_inventory(pending, conn.host_id)


def update_harness_accounts(conn: HostConnection, accounts: HarnessAccounts) -> None:
    """Apply a successful account probe and record its per-connection age."""
    conn.hello.harness_accounts = dict(accounts)
    conn.harness_accounts_probed_at = time.monotonic()


# How long a runner exit report stays answerable, and how many are kept.
# Reports only matter while a client is still waiting for the runner to
# come online (a 60s window today); 10 minutes covers slow retries with
# margin. Runner ids are unique per launch, so entries never need
# invalidation — the TTL is purely a memory bound.
_EXIT_REPORT_TTL_S = 600.0
_EXIT_REPORT_MAX_ENTRIES = 1024


@dataclass
class RunnerExitReport:
    """A host daemon's report that a spawned runner died unexpectedly.

    :param error: Human-readable cause composed by the daemon (exit
        code, host-side log path, log tail), e.g.
        ``"runner process exited with code 1 (log on host: ~/...)"``.
    :param owner: User who owns the host tunnel the report arrived on,
        e.g. ``"alice@example.com"``. ``None`` when auth is disabled.
        Gates visibility: only the owner may read the report (the log
        tail can contain agent output).
    :param had_connected: Host evidence that the runner connected at least once,
        or ``None`` when unavailable.
    """

    error: str
    owner: str | None
    had_connected: bool | None = None


HarnessLoginStatus = Literal["pending", "succeeded", "failed", "expired", "cancelled"]


@dataclass
class HarnessLoginState:
    """Server-side state for one host-owned device login."""

    harness: str
    status: HarnessLoginStatus
    expires_at: int
    error: str | None = None
    expired: bool = False
    configured_harnesses: dict[str, HarnessAvailability] | None = None
    harness_accounts: HarnessAccounts | None = None
    terminal_at: int | None = None
    terminal_event: asyncio.Event = field(default_factory=asyncio.Event, repr=False)


class RunnerExitReports:
    """Thread-safe, TTL-bounded store of runner exit reports.

    Written by the host tunnel when a ``host.runner_exited`` frame
    arrives; read by the runner status endpoint so a client polling a
    never-connecting runner learns *why* instead of timing out.
    In-memory and per-replica, same posture as :class:`HostRegistry` —
    the report and the status poll meet on the replica holding the
    host tunnel.
    """

    def __init__(self) -> None:
        """Initialize an empty report store."""
        self._lock = threading.Lock()
        self._reports: TTLCache[str, RunnerExitReport] = TTLCache(
            maxsize=_EXIT_REPORT_MAX_ENTRIES,
            ttl=_EXIT_REPORT_TTL_S,
        )

    def record(
        self, runner_id: str, error: str, owner: str | None, *, had_connected: bool | None = None
    ) -> None:
        """Store a runner exit report.

        :param runner_id: The dead runner, e.g. ``"runner_abc123"``.
        :param error: Human-readable cause from the host daemon.
        :param owner: Owner of the reporting host tunnel, or ``None``
            when auth is disabled.
        :param had_connected: First-connect evidence supplied by the host.
        """
        with self._lock:
            self._reports[runner_id] = RunnerExitReport(
                error=error, owner=owner, had_connected=had_connected
            )

    def was_connected(self, runner_id: str) -> bool:
        """Return whether the host's exit report proves this runner had connected.

        :param runner_id: Runner whose lifetime evidence is needed.
        :returns: ``True`` only for a report with affirmative connection evidence.
        """
        with self._lock:
            report = self._reports.get(runner_id)
        return report is not None and report.had_connected is True

    def get(self, runner_id: str) -> str | None:
        """Look up a report's error without owner scoping.

        For callers that have already authorized access by another
        means (e.g. the session snapshot, gated on session permission):
        the report pertains to that session's own runner, so no
        separate owner check is needed. The runner status endpoint —
        keyed only by ``runner_id`` with no session-level auth — must
        use :meth:`get_visible` instead.

        :param runner_id: Runner id, e.g. ``"runner_abc123"``.
        :returns: The error message, or ``None`` when no report exists.
        """
        with self._lock:
            report: RunnerExitReport | None = self._reports.get(runner_id)
        return report.error if report is not None else None

    def get_visible(self, runner_id: str, user_id: str | None) -> str | None:
        """Look up a report, scoped to its owner.

        :param runner_id: Runner id, e.g. ``"runner_abc123"``.
        :param user_id: The requesting user, or ``None`` when auth is
            disabled.
        :returns: The error message, or ``None`` when no report exists
            or the caller doesn't own it (W6-2 posture: other users'
            runners reveal nothing).
        """
        with self._lock:
            report: RunnerExitReport | None = self._reports.get(runner_id)
        if report is None:
            return None
        if user_id is not None and report.owner is not None and report.owner != user_id:
            return None
        return report.error


class WebSocketLike(Protocol):
    """Minimal WebSocket protocol for the host tunnel.

    Both Starlette's ``WebSocket`` and test fakes implement this.
    """

    async def send_text(self, data: str) -> None:
        """Send a text frame."""
        ...

    async def receive_text(self) -> str:
        """Receive a text frame."""
        ...


class HostLaunchResult(TypedDict, total=False):
    """
    Resolved fields of a ``host.launch_runner_result`` awaited by launch callers.

    Mirrors :class:`omnigent.host.frames.HostLaunchRunnerResultFrame`; a
    caller-synthesized failure (lost connection, timeout) carries only
    ``status`` and ``error``.
    """

    status: str
    runner_id: str | None
    error: str | None
    error_code: str | None
    workspace_recreated: bool
    exists: str | None


@dataclass
class HostConnection:
    """Per-host state while the tunnel is open.

    :param workspace_id: Tenant partition the tunnel belongs to,
        mirroring the ``hosts`` table's ``(workspace_id, host_id)`` PK.
        Captured at register time so ``send_text``'s replaced-connection
        guard keys on the full ``(workspace_id, host_id)`` without
        reading request context from the long-lived sender loop.
    :param host_id: Stable host identifier, e.g.
        ``"host_a1b2c3d4..."``.
    :param ws: The live WebSocket to this host.
    :param hello: The hello frame the host sent on connect.
    :param owner: Authenticated user who established the tunnel,
        e.g. ``"alice@example.com"``. ``None`` when auth is
        disabled (single-user mode).
    :param outbound_queue: Queue consumed by the WebSocket route's
        sender task. Control frames are enqueued here rather than
        calling ``ws.send_text`` directly, since the caller may
        be on a different thread.
    :param connected_at: Unix epoch float of connect time.
    :param last_frame_at: Unix epoch float of the most recent
        frame from this host.
    :param last_frame_monotonic: Monotonic timestamp of the last frame,
        used for watchdog inactivity checks across wall-clock corrections.
    :param pending_launches: Per-``request_id`` futures for
        in-flight ``host.launch_runner`` requests. Resolved when
        the host sends ``host.launch_runner_result``.
    :param pending_stops: Per-``request_id`` futures for
        in-flight ``host.stop_runner`` requests. Resolved when
        the host sends ``host.stop_runner_result``.
    :param pending_runner_status: Per-``request_id`` futures for
        in-flight ``host.runner_status`` queries. Resolved when the
        host sends ``host.runner_status_result``. Values carry the
        single ``status`` field (``"alive"`` / ``"dead"`` /
        ``"unknown"``).
    :param pending_stats: Per-``request_id`` futures for in-flight
        ``host.stat`` requests. Resolved when the host sends
        ``host.stat_result``. The dict values carry the full
        stat-result fields (``status``, ``exists``, ``type``,
        ``canonical_path``, ``error``); typed as ``Any`` because
        Python ``dict`` parametric types here would force every
        callsite to cast.
    :param pending_list_dirs: Per-``request_id`` futures for
        in-flight ``host.list_dir`` requests. Resolved when the
        host sends ``host.list_dir_result``. Values carry the
        listing fields (``status``, ``entries`` as list of
        dicts, ``has_more``, ``error``). Same ``Any`` typing
        rationale as ``pending_stats``.
    :param pending_create_worktrees: Per-``request_id`` futures for
        in-flight ``host.create_worktree`` requests. Resolved when
        the host sends ``host.create_worktree_result``. Values
        carry the result fields (``status``, ``worktree_path``,
        ``branch``, ``error``). Same ``Any`` typing rationale as
        ``pending_stats``.
    :param pending_remove_worktrees: Per-``request_id`` futures for
        in-flight ``host.remove_worktree`` requests. Resolved when
        the host sends ``host.remove_worktree_result``. Values
        carry ``status`` and ``error``.
    :param pending_list_worktrees: Per-``request_id`` futures for in-flight
        ``host.list_worktrees`` requests. Resolved when the host sends
        ``host.list_worktrees_result``. Values carry the result fields
        (``status``, ``worktrees``, ``error``).
    :param pending_folder_facts: Per-``request_id`` futures for in-flight
        ``host.folder_facts`` requests. Resolved when the host sends
        ``host.folder_facts_result``. Values carry the result fields
        (``status``, the folder's git facts, ``setup_command_configured``,
        ``error``).
    :param pending_create_dirs: Per-``request_id`` futures for
        in-flight ``host.create_dir`` requests. Resolved when the
        host sends ``host.create_dir_result``. Values carry the
        result fields (``status``, ``path``, ``error``). Same
        ``Any`` typing rationale as ``pending_stats``.
    :param pending_clones: Per-``request_id`` futures for in-flight
        ``host.clone_repository`` requests. Values carry ``status``,
        ``path``, ``error``, and ``error_code``.
    :param pending_installs: Per-``request_id`` futures for in-flight
        ``host.install_harness`` requests. Resolved when the host sends
        ``host.install_harness_result``. Values carry the result fields
        (``status``, ``configured_harnesses``, ``gateway_inference``,
        ``error``). Same ``Any`` typing rationale as ``pending_stats``.
    :param pending_harness_refreshes: Per-``request_id`` futures for forced
        harness readiness probes. Values carry ``status``,
        ``configured_harnesses``, ``gateway_inference``, and ``error``.
    :param pending_harness_account_probes: Per-``request_id`` futures for
        on-demand non-secret account probes.
    :param inflight_installs: Install tasks used to coalesce concurrent
        install requests for the same harness family (a double-click, or
        two spellings of one npm package) onto one in-flight install, so
        npm's non-race-safe global writes never run twice at once. Keyed by
        the resolved install key (not ``request_id``) and cleared when the
        install completes.
    :param pending_secret_writes: Per-``request_id`` futures for in-flight
        ``host.store_secret`` requests (a UI-driven harness credential write).
        Resolved when the host sends ``host.store_secret_result``. Values carry
        the result fields (``status``, ``configured_harnesses``,
        ``gateway_inference``, ``error``) — never the secret. Same ``Any``
        typing rationale as ``pending_stats``.
    :param credential_write_lock: Serializes credential writes to this host so
        two overlapping requests (a double-click, or key + gateway in quick
        succession) can't interleave the daemon's non-atomic
        load→merge→save of ``config.yaml`` and clobber a sibling ``providers:``
        entry. Held around the whole store-secret round-trip.
    :param pending_fs_requests: Per-``request_id`` futures for
        in-flight ``host.fs_request`` reads (the workspace file
        panel served from the host while the runner is offline).
        Resolved when the host sends ``host.fs_result``. Values
        carry ``status``, ``payload``, ``error_status``,
        ``error_code``, and ``error``.
    :param pending_workspace_calls: Per-``request_id`` reply queues for
        in-flight ``host.workspace_call`` workspace API calls. Each queue
        receives the call's ``host.workspace_reply`` frames in order.
    :param pending_model_options: Per-``request_id`` futures for pre-launch
        model catalogs resolved by the selected host.
    :param pending_post_bind_hooks: Per-``request_id`` futures for
        in-flight ``host.post_bind_hook`` requests. Resolved when the
        host sends ``host.post_bind_hook_result``. Values carry
        ``status``, ``exit_code``, ``output`` and ``error``.
    :param pending_skills: Per-``request_id`` futures for sessionless skill discovery.
    :param pending_mcp_servers: Per-``request_id`` futures for MCP inventory requests.
    :param pending_skill_content: Per-request futures for transient SKILL.md reads.
    :param pending_mcp_tools: Per-request futures for lazy MCP discovery.
    :param pending_wait_probes: Per-``request_id`` futures for batched
        ``host.wait_probe`` requests. Resolved when the host sends
        ``host.wait_probe_result``.
    """

    workspace_id: int
    host_id: str
    ws: WebSocketLike
    hello: HostHelloFrame
    owner: str | None
    outbound_queue: asyncio.Queue[OutboundFrame | None]
    connected_at: float
    last_frame_at: float
    last_frame_monotonic: float = field(default_factory=time.monotonic, kw_only=True)
    # (monotonic receive time, canonical harness id → launcher admission).
    harness_admission: tuple[float, dict[str, HarnessAdmission]] | None = None
    codex_relay_route: tuple[float, LiveRoute] | None = None
    completion_observations: CompletionObservationIndex | None = None
    diagnostics: TunnelDiagnostics = field(default_factory=TunnelDiagnostics)
    retirement_reason: str | None = None
    sender_end_reason: str | None = None
    close_requested_code: int | None = None
    close_requested_reason: str | None = None
    account_generation: str | None = None
    startup_generation: str = field(default_factory=lambda: uuid4().hex)
    # True when this tunnel authenticated with a valid managed-sandbox launch
    # token, i.e. a server-provisioned sandbox proving itself on connect — not a
    # user machine reusing a managed host's id under ordinary login. Read by the
    # default-public policy so only genuine sandboxes count as managed.
    registered_with_managed_token: bool = False
    recovery_task: asyncio.Task[None] | None = None
    model_catalog_refreshes: dict[str, asyncio.Task[None]] = field(default_factory=dict)
    pending_launches: dict[str, asyncio.Future[HostLaunchResult]] = field(
        default_factory=dict,
    )
    pending_stops: dict[str, asyncio.Future[dict[str, str | None]]] = field(
        default_factory=dict,
    )
    pending_runner_status: dict[str, asyncio.Future[dict[str, str | None]]] = field(
        default_factory=dict,
    )
    pending_stats: dict[str, asyncio.Future[dict[str, Any]]] = field(
        default_factory=dict,
    )
    pending_list_dirs: dict[str, asyncio.Future[dict[str, Any]]] = field(
        default_factory=dict,
    )
    pending_create_worktrees: dict[str, asyncio.Future[dict[str, Any]]] = field(
        default_factory=dict,
    )
    pending_remove_worktrees: dict[str, asyncio.Future[dict[str, Any]]] = field(
        default_factory=dict,
    )
    pending_list_worktrees: dict[str, asyncio.Future[dict[str, Any]]] = field(
        default_factory=dict,
    )
    pending_folder_facts: dict[str, asyncio.Future[dict[str, Any]]] = field(
        default_factory=dict,
    )
    pending_create_dirs: dict[str, asyncio.Future[dict[str, Any]]] = field(
        default_factory=dict,
    )
    pending_clones: dict[str, asyncio.Future[dict[str, Any]]] = field(
        default_factory=dict,
    )
    pending_installs: dict[str, asyncio.Future[dict[str, Any]]] = field(
        default_factory=dict,
    )
    pending_harness_refreshes: dict[str, asyncio.Future[dict[str, Any]]] = field(
        default_factory=dict,
    )
    pending_harness_account_probes: dict[str, asyncio.Future[dict[str, Any]]] = field(
        default_factory=dict,
    )
    harness_account_probe_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    harness_accounts_probed_at: float | None = None
    pending_harness_login_starts: dict[str, asyncio.Future[dict[str, Any]]] = field(
        default_factory=dict,
    )
    pending_harness_login_cancels: dict[str, asyncio.Future[dict[str, Any]]] = field(
        default_factory=dict,
    )
    pending_harness_logouts: dict[str, asyncio.Future[dict[str, Any]]] = field(
        default_factory=dict,
    )
    harness_logins: dict[str, HarnessLoginState] = field(default_factory=dict)
    active_harness_logins: dict[str, str] = field(default_factory=dict)
    inflight_installs: dict[str, asyncio.Task[dict[str, Any]]] = field(
        default_factory=dict,
    )
    pending_secret_writes: dict[str, asyncio.Future[dict[str, Any]]] = field(
        default_factory=dict,
    )
    pending_credential_detects: dict[str, asyncio.Future[dict[str, Any]]] = field(
        default_factory=dict,
    )
    credential_write_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    pending_fs_requests: dict[str, asyncio.Future[dict[str, Any]]] = field(
        default_factory=dict,
    )
    pending_workspace_calls: dict[str, asyncio.Queue[HostWorkspaceReplyFrame]] = field(
        default_factory=dict,
    )
    pending_model_options: dict[str, asyncio.Future[dict[str, Any]]] = field(
        default_factory=dict,
    )
    pending_post_bind_hooks: dict[str, asyncio.Future[dict[str, Any]]] = field(
        default_factory=dict,
    )
    pending_skills: dict[str, asyncio.Future[HostSkillsResultFrame]] = field(
        default_factory=dict,
    )
    pending_harness_startup: dict[str, asyncio.Future[HarnessStartup | None]] = field(
        default_factory=dict
    )
    pending_restarts: dict[str, asyncio.Future[Any]] = field(default_factory=dict)
    pending_wait_probes: dict[str, asyncio.Future[HostWaitProbeResultFrame]] = field(
        default_factory=dict
    )
    pending_plugins: dict[str, asyncio.Future[HostPluginsResultFrame]] = field(
        default_factory=dict
    )
    pending_skill_content: dict[str, asyncio.Future[HostSkillContentResultFrame]] = field(
        default_factory=dict
    )
    pending_mcp_server_enabled: dict[str, asyncio.Future[HostSetMcpServerEnabledResultFrame]] = (
        field(default_factory=dict)
    )
    pending_mcp_tools: dict[str, asyncio.Future[HostMcpToolsResultFrame]] = field(
        default_factory=dict
    )
    pending_mcp_servers: dict[str, asyncio.Future[HostMcpServersResultFrame]] = field(
        default_factory=dict,
    )
    pending_agent_settings: dict[str, asyncio.Future[HostAgentSettingsResultFrame]] = field(
        default_factory=dict,
    )
    # Import streams one session per frame, so the tunnel pushes each onto a
    # per-request queue the /imports/local handler drains (vs a single future).
    # Each item is a ("session", dict) or ("done", dict) tuple.
    pending_import_local: dict[str, asyncio.Queue[tuple[str, dict[str, Any]]]] = field(
        default_factory=dict,
    )

    def enqueue(self, data: str, *, app_ping_ts: int | None = None) -> None:
        """Queue a frame on the socket loop, retaining local timing metadata."""
        queued_at = self.diagnostics.timestamp()
        frame = OutboundFrame(data, queued_at=queued_at, app_ping_ts=app_ping_ts)
        self.outbound_queue.put_nowait(frame)
        try:
            self.diagnostics.enqueued(frame, self.outbound_queue.qsize(), queued_at)
        except Exception:
            _logger.exception("Host %s outbound queue diagnostics failed", self.host_id)


class HostRegistry:
    """Thread-safe registry of live host WebSocket connections.

    All public methods acquire ``_lock`` so callers on different
    threads (e.g. REST route handlers vs. WebSocket event loops)
    don't race.
    """

    def __init__(
        self,
        *,
        mcp_disabled_servers: McpDisabledServersGate = False,
        feature_flags: FeatureFlags | None = None,
    ) -> None:
        """Initialize an empty host registry with fail-closed launch activation."""
        self._mcp_disabled_servers = mcp_disabled_servers
        self._feature_flags = feature_flags or FeatureFlags()
        from omnigent.server.host_restart import HostRestarts

        self.restarts = HostRestarts(self)
        self._lock = threading.RLock()
        # Keyed by (workspace_id, host_id) to mirror the hosts-table PK:
        # one stable host_id can be live in more than one workspace.
        self._hosts: dict[tuple[int, str], HostConnection] = {}
        self._startup_launches: WeakValueDictionary[tuple[int, str], LockType] = (
            WeakValueDictionary()
        )
        # Last gateway-inference map each host reported, keyed by canonical
        # host_id alone: the map describes the machine's local config, so the
        # same machine connected to two workspaces reports the same answer.
        # Kept across a host disconnect (a tunnel flap shouldn't blank a known
        # answer) and lost with the process, which is the point — a restarted
        # server re-learns it from the reconnect handshake.
        self._gateway_inference: dict[str, dict[str, bool]] = {}
        self._interactive_shells: dict[str, list[str]] = {}
        self._terminal_runners: dict[tuple[int, str], str] = {}
        self._completion_marks: dict[tuple[int, str, str | None], tuple[int, bytes]] = {}
        self.launch_authorizer: (
            Callable[[str, str, str | None, str | None, bool, str | None], None] | None
        ) = None
        self.route_launch_authorizer: Callable[[str, str], Awaitable[None]] | None = None
        self.connection_observer: Callable[[HostConnection, bool], None] | None = None

    def _note_connection(self, conn: HostConnection, connected: bool) -> None:
        if self.connection_observer is not None:
            try:
                self.connection_observer(conn, connected)
            except Exception:
                _logger.exception("Could not archive host connection change")

    @asynccontextmanager
    async def startup_launch(self, session_id: str, *, wait: bool = True) -> AsyncIterator[bool]:
        """Keep binding-to-host issuance and process-death queries in causal order."""
        key = (current_workspace_id(), session_id)
        with self._lock:
            lock = self._startup_launches.get(key)
            if lock is None:
                lock = threading.Lock()
                self._startup_launches[key] = lock
        while not lock.acquire(blocking=False):
            if not wait:
                yield False
                return
            await asyncio.sleep(0.01)
        try:
            yield True
        finally:
            lock.release()

    def mcp_disabled_servers_active_harnesses(self) -> list[str] | None:
        """Resolve launch activation; omit the wire field when no harness is active."""
        return active_harnesses(self._mcp_disabled_servers, self._feature_flags) or None

    def live_newer_duplicate(
        self,
        host_id: str,
        hello: HostHelloFrame,
        owner: str | None,
        *,
        max_silence_s: float,
        workspace_id: int | None = None,
    ) -> HostConnection | None:
        """Return the live connection an older duplicate host must not replace.

        ``register`` lets the newest connection win so a reconnecting host can
        retire its own stale socket. A second, older host process sharing the
        id (a forgotten daemon from an earlier install) would win each
        reconnect too, so launches would flap onto a build that cannot run
        current sessions.

        :param host_id: Host identifier from the tunnel path, in any accepted
            spelling (see :func:`_canonical_host_id`).
        :param hello: The connecting host's hello frame.
        :param owner: Authenticated owner of the connecting tunnel.
        :param max_silence_s: How recently the registered connection must have
            sent a frame to count as live, e.g. ``90.0``.
        :param workspace_id: Tenant partition; defaults to
            :func:`current_workspace_id`.
        :returns: The registered connection when it belongs to the same owner,
            sent a frame within ``max_silence_s``, and reports a strictly newer
            PEP 440 version than ``hello``; otherwise ``None``, including when
            either version does not parse.
        """
        from packaging.version import InvalidVersion, Version

        ws_id = current_workspace_id() if workspace_id is None else workspace_id
        with self._lock:
            current = self._hosts.get((ws_id, _canonical_host_id(host_id)))
            if current is None or current.owner != owner:
                return None
            if time.monotonic() - current.last_frame_monotonic > max_silence_s:
                return None
            try:
                is_newer = Version(current.hello.version) > Version(hello.version)
            except InvalidVersion:
                return None
            return current if is_newer else None

    def record_completion_observations(
        self,
        conn: HostConnection,
        report: object,
        received: float,
    ) -> bool:
        """Accept only strictly advancing completion snapshots, keeping clears fail-closed."""
        key = (conn.workspace_id, _canonical_host_id(conn.host_id), conn.owner)
        snapshot = parse_completion_observations_snapshot(report) if report is not None else None
        digest = (
            snapshot_digest(report) if snapshot is not None and isinstance(report, dict) else b""
        )
        with self._lock:
            if self._hosts.get(key[:2]) is not conn:
                return False
            if snapshot is None:
                if report is not None or conn.completion_observations is not None:
                    self._completion_marks.setdefault(key, (0, b""))
                    conn.completion_observations = CompletionObservationIndex(
                        None, received, owner=conn.owner
                    )
                return False
            last_sequence, last_digest = self._completion_marks.get(key, (0, b""))
            if snapshot.sequence < last_sequence:
                return False
            if snapshot.sequence == last_sequence:
                current = conn.completion_observations
                if (
                    current is not None
                    and current.snapshot is not None
                    and current.sequence == last_sequence
                    and digest == last_digest
                ):
                    conn.completion_observations = current.with_received(received)
                    return True
                return False
            self._completion_marks[key] = (snapshot.sequence, digest)
            conn.completion_observations = CompletionObservationIndex(
                snapshot, received, digest=digest, owner=conn.owner
            )
            return True

    def register(
        self,
        host_id: str,
        ws: WebSocketLike,
        hello: HostHelloFrame,
        owner: str | None,
        workspace_id: int | None = None,
        registered_with_managed_token: bool = False,
        startup_generation: str | None = None,
    ) -> HostConnection:
        """Register a host connection (newest wins).

        If ``(workspace_id, host_id)`` is already registered (stale
        connection), the old connection is replaced and its outbound
        queue is poisoned with ``None`` so the sender loop exits.

        Scoping the key by workspace means the same stable ``host_id``
        (a laptop's config id) connecting to two workspaces is tracked
        as two independent connections rather than one evicting the
        other — matching the ``hosts`` table's ``(workspace_id,
        host_id)`` PK.

        :param host_id: Stable host identifier, e.g.
            ``"host_a1b2c3d4..."``.
        :param ws: The live WebSocket.
        :param hello: The hello frame from the host.
        :param owner: Authenticated user ID, or ``None``.
        :param workspace_id: Tenant partition the connection belongs to.
            Defaults to the request-bound :func:`current_workspace_id`
            (``0`` in single-tenant deployments); captured into the
            connection so ``send_text`` need not read request context
            from the sender loop.
        :param registered_with_managed_token: ``True`` when the tunnel
            authenticated with a valid managed-sandbox launch token, so
            the default-public policy can treat it as a genuine sandbox.
        :returns: The new :class:`HostConnection`. Its ``host_id`` is
            the canonical form (see :func:`_canonical_host_id`).
        """
        ws_id = current_workspace_id() if workspace_id is None else workspace_id
        host_id = _canonical_host_id(host_id)
        now = time.time()
        conn = HostConnection(
            workspace_id=ws_id,
            host_id=host_id,
            ws=ws,
            hello=hello,
            owner=owner,
            account_generation=account_generation(owner) if owner else None,
            outbound_queue=asyncio.Queue(),
            connected_at=now,
            last_frame_at=now,
            last_frame_monotonic=time.monotonic(),
            registered_with_managed_token=registered_with_managed_token,
            startup_generation=startup_generation or uuid4().hex,
        )
        with self._lock:
            key = (ws_id, host_id)
            old = self._hosts.get(key)
            if old is not None:
                _logger.info(
                    "replacing stale host connection: ws=%s host=%s",
                    ws_id,
                    host_id,
                )
                old.retirement_reason = "replaced"
                old.outbound_queue.put_nowait(None)
                _fail_pending_imports(old)
                _fail_pending_harness_startup(old)
                _fail_pending_plugins(old)
                _fail_pending_workspace_calls(old)
                _fail_pending_skill_content(old)
                _fail_pending_mcp_tools(old)
                _fail_pending_skills(old)
                _fail_pending_mcp_servers(old)
                _fail_pending_inventory(old.pending_agent_settings, old.host_id)
                _fail_pending_folder_facts(old)
                _fail_pending_worktrees(old)
                _fail_pending_clones(old)
                _fail_pending_wait_probes(old)
                _fail_pending_harness_rpcs(old)
            if (
                CAP_CODEX_COMPLETION_OBSERVATIONS in hello.capabilities
                or (ws_id, host_id, owner) in self._completion_marks
            ):
                if CAP_CODEX_COMPLETION_OBSERVATIONS in hello.capabilities:
                    self._completion_marks.setdefault((ws_id, host_id, owner), (0, b""))
                conn.completion_observations = CompletionObservationIndex(
                    None, time.monotonic(), owner=conn.owner
                )
            self._hosts[key] = conn
            if hello.interactive_shells is not None:
                self._interactive_shells[host_id] = normalize_interactive_shells(
                    hello.interactive_shells
                )
            else:
                self._interactive_shells.pop(host_id, None)
        self.restarts.connected(conn)
        if old is None:
            self._note_connection(conn, True)
        return conn

    def deregister(
        self,
        host_id: str,
        workspace_id: int | None = None,
        conn: HostConnection | None = None,
    ) -> bool:
        """Remove a host connection and end its sender loop.

        No-op if ``(workspace_id, host_id)`` is not registered.

        :param host_id: Host identifier to remove, in any accepted
            spelling (see :func:`_canonical_host_id`).
        :param workspace_id: Tenant partition; defaults to
            :func:`current_workspace_id`.
        :param conn: Optional generation guard, as on
            :meth:`TunnelRegistry.deregister`. When given, the entry is
            removed only if it is still this exact connection.
        :returns: ``True`` when an entry was removed. ``False`` means
            nothing was registered or the guard did not match, so the
            caller is superseded and must not flip the host's durable
            row offline — that row describes the live reconnect.
        """
        ws_id = current_workspace_id() if workspace_id is None else workspace_id
        with self._lock:
            key = (ws_id, _canonical_host_id(host_id))
            current = self._hosts.get(key)
            if current is None or (conn is not None and current is not conn):
                return False
            removed = self._hosts.pop(key)
        # Without this the route handler's loops keep running and its ping loop
        # keeps the host row online, even though the host is now unreachable.
        removed.retirement_reason = "deregistered"
        self.restarts.disconnected(removed)
        self._note_connection(removed, False)
        removed.outbound_queue.put_nowait(None)
        _fail_pending_imports(removed)
        _fail_pending_harness_startup(removed)
        _fail_pending_plugins(removed)
        _fail_pending_workspace_calls(removed)
        _fail_pending_skill_content(removed)
        _fail_pending_mcp_tools(removed)
        _fail_pending_skills(removed)
        _fail_pending_mcp_servers(removed)
        _fail_pending_inventory(removed.pending_agent_settings, removed.host_id)
        _fail_pending_folder_facts(removed)
        _fail_pending_worktrees(removed)
        _fail_pending_clones(removed)
        _fail_pending_wait_probes(removed)
        _fail_pending_harness_rpcs(removed)
        return True

    def mark_frame_seen(self, conn: HostConnection) -> bool:
        """Record that a frame arrived for ``conn``.

        :param conn: Connection that received the frame.
        :returns: ``True`` if the connection is still current,
            ``False`` if it has been replaced or deregistered.
        """
        with self._lock:
            if self._hosts.get((conn.workspace_id, conn.host_id)) is not conn:
                return False
            conn.last_frame_at = time.time()
            conn.last_frame_monotonic = time.monotonic()
            return True

    def terminal_runner(self, host_id: str) -> str | None:
        """Return the runner admitted by a verified terminal-purpose binding, never hello."""
        with self._lock:
            return self._terminal_runners.get(
                (current_workspace_id(), _canonical_host_id(host_id))
            )

    def record_terminal_runner(self, host_id: str, runner_id: str) -> None:
        key = (current_workspace_id(), _canonical_host_id(host_id))
        with self._lock:
            previous = self._terminal_runners.get(key)
            if previous is not None and previous != runner_id:
                raise ValueError("host already has a terminal runner")
            self._terminal_runners[key] = runner_id

    def forget_terminal_runner(self, host_id: str, runner_id: str) -> None:
        key = (current_workspace_id(), _canonical_host_id(host_id))
        with self._lock:
            if self._terminal_runners.get(key) == runner_id:
                self._terminal_runners.pop(key)

    def get(self, host_id: str, workspace_id: int | None = None) -> HostConnection | None:
        """Look up a live host connection.

        :param host_id: Host identifier, in any accepted spelling
            (see :func:`_canonical_host_id`).
        :param workspace_id: Tenant partition; defaults to
            :func:`current_workspace_id`.
        :returns: The :class:`HostConnection` if online,
            otherwise ``None``.
        """
        ws_id = current_workspace_id() if workspace_id is None else workspace_id
        with self._lock:
            return self._hosts.get((ws_id, _canonical_host_id(host_id)))

    def online_host_ids(self, workspace_id: int | None = None) -> list[str]:
        """Return IDs of all hosts connected in one workspace.

        :param workspace_id: Tenant partition; defaults to
            :func:`current_workspace_id`.
        :returns: List of host_id strings live in the workspace.
        """
        ws_id = current_workspace_id() if workspace_id is None else workspace_id
        with self._lock:
            return [hid for (ws, hid) in self._hosts if ws == ws_id]

    def is_host_telemetry_opted_out(self, host_id: str, workspace_id: int | None = None) -> bool:
        """Return whether the host has opted out of telemetry.

        :param host_id: Host identifier, e.g. ``"host_a1b2c3d4..."``.
        :param workspace_id: Tenant partition; defaults to
            :func:`current_workspace_id`.
        :returns: ``True`` when the host sent ``telemetry_opt_out=True``
            in its hello frame.  Defaults to ``False`` when the host is
            offline or unknown.
        """
        conn = self.get(host_id, workspace_id)
        if conn is None:
            return False
        return conn.hello.telemetry_opt_out

    def get_host_installation_id(
        self, host_id: str, workspace_id: int | None = None
    ) -> str | None:
        """Return the installation ID the host advertised in its hello frame.

        :param host_id: Host identifier, e.g. ``"host_a1b2c3d4..."``.
        :param workspace_id: Tenant partition; defaults to
            :func:`current_workspace_id`.
        :returns: The host's installation ID, or ``None`` when offline or
            not set.
        """
        conn = self.get(host_id, workspace_id)
        if conn is None:
            return None
        return conn.hello.installation_id

    def completion_observations_for(
        self,
        host_id: str,
        owner: str | None,
        workspace_id: int | None = None,
    ) -> CompletionObservationIndex | None:
        """Return live observations, or an empty index for enrolled hosts across gaps."""
        ws_id = current_workspace_id() if workspace_id is None else workspace_id
        canon = _canonical_host_id(host_id)
        with self._lock:
            conn = self._hosts.get((ws_id, canon))
            if conn is not None and conn.completion_observations is not None:
                return conn.completion_observations
            if (ws_id, canon, owner) in self._completion_marks:
                return CompletionObservationIndex(None, time.monotonic(), owner=owner)
            return None

    def host_supports_codex_side_chat(self, host_id: str, workspace_id: int | None = None) -> bool:
        """Whether the connected host's build can fork a codex `/side` chat.

        Reads the capability the host advertised in its hello frame. An older
        host that predates the feature sends no such token, so it reads as
        unsupported with no version check. Fails OPEN (``True``) only when the
        host is offline/unknown — we then can't prove it's too old, and the
        forward will surface any real connection failure on its own.

        :param host_id: Host identifier, e.g. ``"host_a1b2c3d4..."``.
        :param workspace_id: Tenant partition; defaults to
            :func:`current_workspace_id`.
        :returns: ``False`` only for a connected host that did not advertise the
            codex side-chat capability.
        """
        return self.host_may_support(host_id, CAP_CODEX_SIDE_CHAT, workspace_id)

    def host_may_support(
        self, host_id: str, capability: str, workspace_id: int | None = None
    ) -> bool:
        """Whether a host is not known to lack a capability token.

        Fails OPEN (``True``) when the host is offline/unknown: we then can't
        prove it's too old, and the launch surfaces any real failure itself.

        :param host_id: Host identifier, e.g. ``"host_a1b2c3d4..."``.
        :param capability: Capability token, e.g. ``"codex_plan_at_launch"``.
        :param workspace_id: Tenant partition; defaults to
            :func:`current_workspace_id`.
        :returns: ``False`` only for a connected host that did not advertise
            ``capability``.
        """
        conn = self.get(host_id, workspace_id)
        if conn is None:
            return True
        return capability in conn.hello.capabilities

    def host_supports_keep_warm(self, host_id: str, workspace_id: int | None = None) -> bool:
        """Whether the connected host's build answers keep-warm controls.

        Reads the ``keep_warm_v1`` capability the host advertised in its hello
        frame. Fails CLOSED: an offline/unknown host reads unsupported — a
        keep-warm control sent to a host we cannot see would be forwarded to
        the harness by an old runner's generic fall-through.

        :param host_id: Host identifier, e.g. ``"host_a1b2c3d4..."``.
        :param workspace_id: Tenant partition; defaults to
            :func:`current_workspace_id`.
        :returns: ``True`` only for a connected host advertising
            ``keep_warm_v1``.
        """
        conn = self.get(host_id, workspace_id)
        if conn is None:
            return False
        return CAP_KEEP_WARM in conn.hello.capabilities

    def host_supports_wait_probe(self, host_id: str, workspace_id: int | None = None) -> bool:
        """Whether the connected host answers batched ``host.wait_probe`` requests.

        Reads the ``wait_probe_v1`` capability the host advertised in its hello
        frame. Fails CLOSED: an offline/unknown host reads unsupported, because
        the server only batches durable waits onto a host it can see and that
        promised to observe them.

        :param host_id: Host identifier, e.g. ``"host_a1b2c3d4..."``.
        :param workspace_id: Tenant partition; defaults to
            :func:`current_workspace_id`.
        :returns: ``True`` only for a connected host advertising
            ``wait_probe_v1``.
        """
        conn = self.get(host_id, workspace_id)
        return conn is not None and CAP_WAIT_PROBE_V1 in conn.hello.capabilities

    def record_gateway_inference(
        self,
        host_id: str,
        gateway_inference: Mapping[str, bool] | None,
    ) -> None:
        """Store the gateway-inference map a host just reported.

        Called for every frame that carries the map — the connect handshake and
        each readiness refresh — so the server's view is delivered rather than
        persisted. ``None`` (a host that cannot evaluate the map at all) clears
        the entry back to unknown instead of recording "nothing is backed".

        :param host_id: Host identifier, in any accepted spelling (see
            :func:`_canonical_host_id`).
        :param gateway_inference: Harness spelling → gateway-backed flag, e.g.
            ``{"claude-native": True, "codex": False}``, or ``None``.
        """
        key = _canonical_host_id(host_id)
        with self._lock:
            if gateway_inference is None:
                self._gateway_inference.pop(key, None)
            else:
                self._gateway_inference[key] = dict(gateway_inference)

    def gateway_inference(self, host_id: str) -> dict[str, bool] | None:
        """Return the gateway-inference map *host_id* last reported here.

        :param host_id: Host identifier, in any accepted spelling.
        :returns: A copy of the reported map, or ``None`` when this replica has
            never had a report from the host — unknown, which readers treat as
            gateway-backed rather than unavailable.
        """
        with self._lock:
            reported = self._gateway_inference.get(_canonical_host_id(host_id))
        return dict(reported) if reported is not None else None

    def interactive_shells(self, host_id: str) -> list[str] | None:
        """Return the ordered shell inventory last reported by *host_id*."""
        with self._lock:
            reported = self._interactive_shells.get(_canonical_host_id(host_id))
        return list(reported) if reported is not None else None

    @contextmanager
    def same_launch_retry(self) -> Iterator[None]:
        """Mark an immediate replacement retry of an already-admitted launch."""
        token = _RETRY_SAME_LAUNCH.set(True)
        try:
            yield
        finally:
            _RETRY_SAME_LAUNCH.reset(token)

    async def admit_launch(
        self,
        conn: HostConnection,
        session_id: str,
        *,
        allow_unbound: bool = False,
        transfer_from_host_id: str | None = None,
    ) -> None:
        """Reauthorize immediately before a new runner binding is created."""
        if self.launch_authorizer is not None:
            await asyncio.to_thread(
                self.launch_authorizer,
                conn.host_id,
                session_id,
                conn.owner,
                conn.account_generation,
                allow_unbound,
                transfer_from_host_id,
            )
        if self.route_launch_authorizer is not None and not _RETRY_SAME_LAUNCH.get():
            await self.route_launch_authorizer(conn.host_id, session_id)

    def send_text(self, conn: HostConnection, data: str) -> None:
        """Enqueue a text frame for sending to the host.

        Must be called on the host WebSocket's owning event loop.
        ``asyncio.Queue`` is coroutine-safe within a single loop, NOT
        thread-safe — ``put_nowait`` mutates the underlying deque
        without a lock. Every current caller (REST handlers, the WS
        receive loop, the ping loop) runs on the uvicorn event loop,
        so the call below is safe. A caller on another thread must use
        ``loop.call_soon_threadsafe(conn.enqueue, data)`` instead.

        :param conn: The target host connection.
        :param data: JSON-encoded frame text.
        :raises ConnectionError: If the connection has been
            replaced or its owner does not match captured authority.
        """
        expected = _expected_host_owner.get()
        if (
            expected is not None
            and expected.workspace_id == current_workspace_id()
            and (conn.workspace_id, conn.owner, conn.account_generation)
            != (expected.workspace_id, expected.user_id, expected.generation)
        ):
            raise ConnectionError(f"host {conn.host_id!r} account ownership changed")
        actor = current_account_user()
        if (
            actor is not None
            and actor == conn.owner
            and account_generation(actor) != conn.account_generation
        ):
            raise ConnectionError(f"host {conn.host_id!r} account registration changed")
        with self._lock:
            current = self._hosts.get((conn.workspace_id, conn.host_id))
            if current is not conn:
                raise ConnectionError(f"host {conn.host_id!r} connection was replaced")

        conn.enqueue(data)

    async def request_harness_accounts(
        self,
        conn: HostConnection,
        *,
        refresh_codex: bool,
        timeout_s: float,
        max_age_s: float | None = None,
    ) -> dict[str, Any]:
        """Send one serialized account-probe RPC, optionally using a recent result."""
        async with conn.harness_account_probe_lock:
            if (
                max_age_s is not None
                and conn.harness_accounts_probed_at is not None
                and time.monotonic() - conn.harness_accounts_probed_at < max_age_s
                and conn.hello.harness_accounts is not None
            ):
                return {
                    "status": "ok",
                    "harness_accounts": conn.hello.harness_accounts,
                    "cached": True,
                }
            request_id = secrets.token_hex(8)
            future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
            conn.pending_harness_account_probes[request_id] = future
            try:
                self.send_text(
                    conn,
                    encode_host_frame(
                        HostProbeAccountsFrame(
                            request_id=request_id,
                            refresh_codex=refresh_codex,
                        )
                    ),
                )
                return await asyncio.wait_for(future, timeout=timeout_s)
            finally:
                conn.pending_harness_account_probes.pop(request_id, None)

    async def request_wait_probes(
        self,
        conn: HostConnection,
        probes: list[dict[str, Any]],
        *,
        deadline_s: float = 12.0,
        timeout_s: float = 15.0,
    ) -> HostWaitProbeResultFrame:
        """Send one batched wait-probe RPC and return the host's settled results.

        :param conn: The host connection that advertised ``wait_probe_v1``.
        :param probes: Serialized probes (``wait_id`` / ``spec`` / ``cwd``).
        :param deadline_s: Host-side observation budget for the whole batch.
        :param timeout_s: Server-side bound on the round-trip, above
            ``deadline_s`` so the host's own partial answer arrives first.
        :returns: The host's ``host.wait_probe_result`` frame.
        :raises ConnectionError: If the tunnel is replaced or disconnects first.
        :raises TimeoutError: If no result frame arrives within ``timeout_s``.
        """
        request_id = secrets.token_hex(8)
        future: asyncio.Future[HostWaitProbeResultFrame] = (
            asyncio.get_running_loop().create_future()
        )
        conn.pending_wait_probes[request_id] = future
        try:
            self.send_text(
                conn,
                encode_host_frame(
                    HostWaitProbeFrame(
                        request_id=request_id,
                        probes=probes,
                        deadline_s=deadline_s,
                    )
                ),
            )
            return await asyncio.wait_for(future, timeout=timeout_s)
        finally:
            conn.pending_wait_probes.pop(request_id, None)
