"""Server-side routing for batched wait probes across the host boundary.

A durable wait belongs to the machine that owns the work it observes. The
server therefore probes a wait on exactly one proven machine: the host that
advertised ``wait_probe_v1`` (one ``host.wait_probe`` RPC per batch), or this
server itself when no host or runner is named. An external runner without a
``host_id`` is never guessed at — running the probe on the server would report
a stranger's filesystem as if it were the runner's.
"""

from __future__ import annotations

import asyncio
import functools
import logging
import threading
import time
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from typing import Any, Literal, cast

from omnigent.db.db_models import current_workspace_id
from omnigent.host.frames import CAP_WAIT_PROBE_V1
from omnigent.server.host_registry import HostRegistry
from omnigent.session_wait import (
    WAIT_COMMAND_MAX_CONCURRENCY,
    WAIT_PROBE_MAX_BATCH,
    sanitize_wait_probe_detail,
)
from omnigent.stores.host_store import Host, HostStore, host_is_live
from omnigent.wait_probe import WaitProbeRequest, WaitProbeResult, run_wait_probe

_logger = logging.getLogger(__name__)

HostWaitProbeStatus = Literal["waiting", "ended", "failed", "probe_error", "unsupported"]

# Statuses a host may report per probe; ``unsupported`` is server-synthesized.
_HOST_WAIT_PROBE_STATUSES: frozenset[str] = frozenset(
    {"waiting", "ended", "failed", "probe_error"}
)

# Local probes share one bounded pool for the process lifetime: a probe batch is
# short, and creating an executor per call would leak threads under load.
_LOCAL_PROBE_MAX_WORKERS = 4
_LOCAL_PROBE_MAX_BUDGET_S = 30.0
_local_probe_executor: ThreadPoolExecutor | None = None
_local_probe_executor_lock = threading.Lock()
_local_probe_cmd_sem = threading.Semaphore(WAIT_COMMAND_MAX_CONCURRENCY)


@dataclass(frozen=True)
class HostWaitProbeOutcome:
    """One wait's resolved state after a probe attempt.

    :param wait_id: The caller's id for the wait, echoed for correlation.
    :param status: ``waiting`` / ``ended`` / ``failed`` from a real probe,
        ``probe_error`` when the machine could not be observed, or
        ``unsupported`` when the owning machine cannot probe at all.
    :param detail: Short, fixed reason token; never file or command text.
    :param duration_ms: Elapsed probe work in milliseconds, ``0`` when unprobed.
    """

    wait_id: str
    status: HostWaitProbeStatus
    detail: str = ""
    duration_ms: int = 0


def _probe_error(wait_id: str, detail: str, duration_ms: int = 0) -> HostWaitProbeOutcome:
    """Build a ``probe_error`` outcome for a wait that could not be observed."""
    return HostWaitProbeOutcome(
        wait_id=wait_id, status="probe_error", detail=detail, duration_ms=duration_ms
    )


def _unsupported(wait_id: str, detail: str) -> HostWaitProbeOutcome:
    """Build an ``unsupported`` outcome for a wait this deployment cannot probe."""
    return HostWaitProbeOutcome(wait_id=wait_id, status="unsupported", detail=detail)


def _serialize_probe(request: WaitProbeRequest) -> dict[str, Any]:
    """Encode one probe for the host's ``host.wait_probe`` frame."""
    payload: dict[str, Any] = {
        "wait_id": request.wait_id,
        "spec": request.spec.model_dump(mode="json", exclude_none=True),
    }
    if request.cwd is not None:
        payload["cwd"] = request.cwd
    return payload


def _outcome_from_wire(wait_id: str, raw: Mapping[str, Any]) -> HostWaitProbeOutcome | None:
    """Validate one wire result, returning ``None`` when it is unusable."""
    status = raw.get("status")
    if not isinstance(status, str) or status not in _HOST_WAIT_PROBE_STATUSES:
        return None
    detail = sanitize_wait_probe_detail(status, raw.get("detail", ""))
    duration_ms = raw.get("duration_ms", 0)
    if isinstance(duration_ms, bool) or not isinstance(duration_ms, int) or duration_ms < 0:
        return None
    return HostWaitProbeOutcome(
        wait_id=wait_id,
        status=cast(HostWaitProbeStatus, status),
        detail=detail,
        duration_ms=duration_ms,
    )


def _local_probe_executor_for() -> ThreadPoolExecutor:
    """Return the shared bounded pool that observes server-local waits."""
    global _local_probe_executor
    with _local_probe_executor_lock:
        executor = _local_probe_executor
        if executor is None:
            executor = ThreadPoolExecutor(
                max_workers=_LOCAL_PROBE_MAX_WORKERS,
                thread_name_prefix="wait-probe-local",
            )
            _local_probe_executor = executor
        return executor


async def _probe_locally(
    requests: Sequence[WaitProbeRequest], *, deadline_s: float
) -> list[HostWaitProbeOutcome]:
    """Observe waits on this server, the only machine proven to own them here."""
    loop = asyncio.get_running_loop()
    executor = _local_probe_executor_for()
    started = time.monotonic()
    budget = min(max(0.1, float(deadline_s)), _LOCAL_PROBE_MAX_BUDGET_S)
    deadline_monotonic = started + budget
    outcomes: list[HostWaitProbeOutcome | None] = [None] * len(requests)
    tasks: dict[asyncio.Future[WaitProbeResult], tuple[int, WaitProbeRequest]] = {}
    for index, request in enumerate(requests):
        if index >= WAIT_PROBE_MAX_BATCH:
            outcomes[index] = _probe_error(request.wait_id, "batch_limit_exceeded")
            continue
        req_deadline = (
            min(request.deadline_monotonic, deadline_monotonic)
            if request.deadline_monotonic is not None
            else deadline_monotonic
        )
        bounded = replace(request, deadline_monotonic=req_deadline)
        future = loop.run_in_executor(
            executor,
            functools.partial(run_wait_probe, bounded, command_semaphore=_local_probe_cmd_sem),
        )
        tasks[future] = (index, bounded)
    if tasks:
        try:
            done, not_done = await asyncio.wait(tasks, timeout=budget)
        except BaseException:
            for future in tasks:
                if not future.done():
                    future.cancel()
            raise
        for future in done:
            index, request = tasks[future]
            if future.cancelled() or future.exception() is not None:
                outcomes[index] = _probe_error(request.wait_id, "probe_error")
                continue
            result = future.result()
            outcomes[index] = HostWaitProbeOutcome(
                wait_id=result.wait_id,
                status=result.status,
                detail=result.detail,
                duration_ms=result.duration_ms,
            )
        elapsed_ms = max(0, int((time.monotonic() - started) * 1000))
        for future in not_done:
            index, request = tasks[future]
            outcomes[index] = _probe_error(request.wait_id, "frame_deadline_exceeded", elapsed_ms)
            future.cancel()
    return [
        outcome if outcome is not None else _probe_error(request.wait_id, "probe_error")
        for outcome, request in zip(outcomes, requests, strict=True)
    ]


async def _load_host(host_store: HostStore | None, host_id: str) -> Host | None:
    """Read a host row without blocking the event loop; unknown when no store."""
    if host_store is None:
        return None
    try:
        return await asyncio.to_thread(host_store.get_host, host_id)
    except Exception:
        _logger.exception("Could not read host %r for wait probes", host_id)
        return None


async def probe_waits_on_host(
    requests: Sequence[WaitProbeRequest],
    *,
    host_id: str | None,
    runner_id: str | None = None,
    owner_id: str | None = None,
    host_registry: HostRegistry | None = None,
    host_store: HostStore | None = None,
    deadline_s: float = 12.0,
    timeout_s: float = 15.0,
) -> list[HostWaitProbeOutcome]:
    """Observe durable waits on the machine that owns them.

    :param requests: Waits to observe, in caller order.
    :param host_id: The host whose machine owns the waits, or ``None`` when the
        waits are server-local.
    :param runner_id: An external runner id. Naming one without ``host_id``
        proves nothing about where its work lives, so those waits are
        ``unsupported`` rather than probed on the server.
    :param owner_id: Caller identity checked against the host row's owner.
    :param host_registry: Registry of live host tunnels on this replica.
    :param host_store: Persistent host rows, used to tell "another replica" from
        "offline" and to enforce host ownership.
    :param deadline_s: Host-side observation budget for the whole batch.
    :param timeout_s: Server-side bound on the batched RPC round-trip.
    :returns: One outcome per request, in request order.
    """
    ordered = list(requests)
    if not ordered:
        return []
    if host_id is None:
        if runner_id is not None:
            return [_unsupported(request.wait_id, "unproven_runner_host") for request in ordered]
        return await _probe_locally(ordered, deadline_s=deadline_s)
    host = await _load_host(host_store, host_id)
    if host_store is not None and host is None:
        return [_probe_error(request.wait_id, "host_not_found") for request in ordered]
    if (
        host is not None
        and owner_id is not None
        and host.user_id is not None
        and host.user_id != owner_id
    ):
        return [_probe_error(request.wait_id, "host_owner_mismatch") for request in ordered]
    workspace_id = current_workspace_id()
    conn = (
        host_registry.get(host_id, workspace_id=workspace_id)
        if host_registry is not None
        else None
    )
    if conn is None:
        detail = (
            "host on another replica"
            if host is not None and host_is_live(host)
            else "host_offline"
        )
        return [_probe_error(request.wait_id, detail) for request in ordered]
    if CAP_WAIT_PROBE_V1 not in conn.hello.capabilities:
        return [_unsupported(request.wait_id, "host_missing_capability") for request in ordered]
    if host_registry is None:
        return [_probe_error(request.wait_id, "host_offline") for request in ordered]
    try:
        frame = await host_registry.request_wait_probes(
            conn,
            [_serialize_probe(request) for request in ordered],
            deadline_s=deadline_s,
            timeout_s=timeout_s,
        )
    except TimeoutError:
        return [_probe_error(request.wait_id, "host_probe_timeout") for request in ordered]
    except OSError:
        # ConnectionError (a tunnel replaced mid-RPC) is an OSError subclass.
        return [_probe_error(request.wait_id, "host_probe_failed") for request in ordered]
    resolved: dict[str, HostWaitProbeOutcome] = {}
    for raw in frame.results:
        if not isinstance(raw, dict):
            continue
        raw_wait_id = raw.get("wait_id")
        if not isinstance(raw_wait_id, str):
            continue
        outcome = _outcome_from_wire(raw_wait_id, raw)
        if outcome is not None:
            resolved[raw_wait_id] = outcome
    fallback = "host_probe_incomplete"
    if frame.error:
        safe_error = sanitize_wait_probe_detail("probe_error", frame.error)
        fallback = "host_probe_failed" if safe_error == "probe_detail_redacted" else safe_error
    return [
        resolved.get(request.wait_id) or _probe_error(request.wait_id, fallback)
        for request in ordered
    ]
