"""Coalesced host-load and host-status advice, composed only when a parent can receive it.

Parents whose runners are on another replica get no push; use sys_host_load and timer wakes.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from omnigent.db.db_models import workspace_scope
from omnigent.entities import Conversation
from omnigent.host.host_telemetry import StatusHookEntry, filter_unexpired_status_hooks
from omnigent.host.memory_pressure import ELEVATED_GRADES
from omnigent.server.peer_sweeper import PeerSweeper
from omnigent.server.routes._sessions.helpers import (
    Placement,
    _effective_placement,
    _inherited_placement,
)
from omnigent.server.schemas import SessionEventInput
from omnigent.server.system_status import SystemStatusHub
from omnigent.stores import ConversationStore
from omnigent.util.session_lifecycle import is_session_closed

_logger = logging.getLogger(__name__)
_HOLDS = {"heavy_hold", "new_session_hold"}
_SERVER_TARGET = "__server__"
# At most one status notice per host per parent in this window.
STATUS_NOTICE_INTERVAL_S = 60.0
# Without changes, parents newly placed on a host with entries are found at this pace.
STATUS_RESCAN_INTERVAL_S = 600.0


def child_host_ids(store: ConversationStore, children: list[Conversation]) -> set[str]:
    """Resolve inherited host placement without filtering on nullable child host_id."""
    hosts: set[str] = set()
    for child in children:
        inherited = (
            _inherited_placement(store, child.parent_conversation_id)
            if child.parent_conversation_id
            else Placement(None, None, None)
        )
        host = _effective_placement(child, inherited).host_id
        if host:
            hosts.add(host)
    return hosts


def _status_text(entries: list[dict[str, Any]] | list[StatusHookEntry]) -> str:
    parts = []
    for item in entries:
        label = item["label"] if isinstance(item, dict) else item.label
        value = item["value"] if isinstance(item, dict) else item.value
        parts.append(f"{label}={value}")
    return ", ".join(parts)


def _hosts_line_level(load: dict[str, Any]) -> str:
    level = str(load["level"])
    reason = load.get("reason")
    reason_prefix = f"{reason}; " if reason else ""
    if level == "heavy_hold":
        return f"{level} ({reason_prefix}advisory; test queue handles tests)"
    if level == "new_session_hold":
        return f"{level} ({reason_prefix}new sessions held; test queue handles tests)"
    return level


def hosts_line(
    hub: SystemStatusHub,
    workspace_id: int,
    hosts: set[str],
    now: float,
    *,
    include_server: bool = True,
    server_entries: list[StatusHookEntry] | None = None,
) -> str:
    rows = []
    for host in sorted(hosts):
        load = hub.host_load(workspace_id, host, now=now)
        level_text = _hosts_line_level(load)
        if load.get("level_basis") == "cpu":
            cpu_pct = load.get("cpu_pct") or {}
            cpu_val = cpu_pct.get("10s") if isinstance(cpu_pct, dict) else None
            reading = f"{cpu_val:.0f}% CPU" if isinstance(cpu_val, (int, float)) else "unknown CPU"
            row = f"{hub.host_name(workspace_id, host)} {reading} {level_text}"
        else:
            value = load["load_per_core"]
            reading = f"{value:.2f}" if value is not None else "unknown"
            row = f"{hub.host_name(workspace_id, host)} {reading}/core {level_text}"
        entries = load.get("status_entries") or []
        rows.append(f"{row} [{_status_text(entries)}]" if entries else row)
    if include_server:
        server_items = (
            server_entries if server_entries is not None else hub.server_status_entries(now=now)
        )
        if server_items:
            rows.append(f"server [{_status_text(server_items)}]")
    return "Hosts: " + "; ".join(rows)


def _memory_detail(hub: SystemStatusHub, workspace: int, host: str, load: dict[str, Any]) -> str:
    grade = load.get("decision_memory_pressure") or load.get("memory_pressure")
    if grade in ELEVATED_GRADES:
        return f"memory pressure {grade}"
    return f"current memory line {hub.effective_load_lines(workspace, host).mem_pct:g}%"


def _notice(hub: SystemStatusHub, workspace: int, host: str, load: dict[str, Any]) -> str:
    level = load["level"]
    basis = load.get("level_basis", "load")
    memory = load.get("decision_mem_pct")
    if basis == "cpu":
        cpu_val = load.get("decision_cpu_pct")
        decision = (
            f" The deciding window averaged {cpu_val:.1f}% CPU and {memory:.1f}% memory."
            if cpu_val is not None and memory is not None
            else ""
        )
    else:
        value = load.get("decision_load_per_core")
        decision = (
            f" The deciding minute averaged {value:.2f} per core and {memory:.1f}% memory."
            if value is not None and memory is not None
            else ""
        )
    prefix = f"[System: host load] Host {hub.host_name(workspace, host)} "
    cpu_lines = load.get("cpu_lines") or {}
    if level == "heavy_hold":
        if load["reason"] == "memory":
            detail = _memory_detail(hub, workspace, host, load)
        elif basis == "cpu" or load["reason"] == "cpu":
            cpu_heavy = cpu_lines.get("heavy", hub.effective_cpu_load_lines(workspace, host).heavy)
            detail = f"current CPU line {cpu_heavy:g}%"
        else:
            detail = f"current load line {load['lines']['heavy']:g} per core"
        return (
            prefix + f"is on advisory heavy-work hold ({detail}).{decision} Use agent "
            "judgement before dispatching discretionary new work here; test admission is "
            "managed separately by the test queue."
        )
    if level == "new_session_hold":
        action = (
            "New child sessions created on this host are queued and start automatically "
            "when it drops below the line; use agent judgement for discretionary work. "
            "Test admission is managed separately by the test queue."
            if hub.queue_enabled(workspace)
            else "New child-session queuing is disabled. Do not dispatch new child sessions "
            "to this host until it is clear; test admission is managed separately by the "
            "test queue."
        )
        if load["reason"] == "memory":
            line_desc = _memory_detail(hub, workspace, host, load)
        elif basis == "cpu" or load["reason"] == "cpu":
            cpu_new = cpu_lines.get(
                "new_session", hub.effective_cpu_load_lines(workspace, host).new_session
            )
            line_desc = f"current CPU line {cpu_new:g}%"
        else:
            line_desc = f"current line {load['lines']['new_session']:g} per core"
        return prefix + f"is on new-session hold ({line_desc}).{decision} {action}"
    if level in {"normal", "spare"}:
        if basis == "cpu":
            cpu_heavy = cpu_lines.get("heavy", hub.effective_cpu_load_lines(workspace, host).heavy)
            clear_desc = f"current heavy-work CPU line {cpu_heavy:g}%"
        else:
            clear_desc = f"current heavy-work line {load['lines']['heavy']:g} per core"
        return (
            prefix + f"is clear ({clear_desc}).{decision} New child sessions and "
            "discretionary work may resume; test admission remains managed by the test queue."
        )
    return (
        prefix + "load is unknown. Query sys_host_load for a fresh reading before opening "
        "new sessions or scheduling work; test admission is managed separately by the test queue."
    )


def status_notice(
    host_name: str,
    entries: list[StatusHookEntry],
    previous: dict[tuple[str, str], str] | None,
    *,
    is_server: bool = False,
) -> str:
    """Generic notice listing a host's or server's current status entries and what changed."""
    before = previous or {}
    current = {(item.writer, item.label) for item in entries}
    parts = []
    for item in entries:
        text = f"{item.label}={item.value} ({item.writer}"
        text += f"; {item.reason})" if item.reason else ")"
        old = before.get((item.writer, item.label))
        if previous is not None and old != item.value:
            text += f" (was {old})" if old is not None else " (new)"
        parts.append(text)
    gone = sorted(label for writer, label in before if (writer, label) not in current)
    body = "; ".join(parts) if parts else "no status entries"
    tail = f" No longer reported: {', '.join(gone)}." if gone else ""
    subject = "Server status" if is_server else f"Host {host_name} status"
    source_label = "server's" if is_server else "host's"
    return (
        f"[System: host status] {subject}: {body}.{tail} "
        f"Entries come from the {source_label} status writers; sys_host_load has the full reading."
    )


@dataclass
class _Delivery:
    level: str | None = None
    at: float | None = None
    pending: bool = False


@dataclass
class _StatusDelivery:
    # Last delivered ``{(writer, label): value}``; ``None`` until the first delivery.
    values: dict[tuple[str, str], str] | None = None
    at: float | None = None
    pending: bool = False


class HostLoadNotices:
    def __init__(
        self,
        *,
        conversation_store: ConversationStore,
        owner_for: Callable[[Conversation], str | None],
        owns_parent: Callable[[Conversation], bool],
        true_state: Callable[[Conversation], Awaitable[tuple[str, bool | None]]],
        post_event: Callable[..., Awaitable[Any]],
        is_admin_owner: Callable[[str | None], bool] | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._store = conversation_store
        self._owner_for = owner_for
        self._owns_parent = owns_parent
        self._true_state = true_state
        self._post_event = post_event
        self._is_admin_owner = is_admin_owner
        self._clock = clock
        self._deliveries: dict[tuple[int, str, str], _Delivery] = {}
        self._tasks: dict[tuple[int, str, str], asyncio.Task[None]] = {}
        self._status_deliveries: dict[tuple[int, str, str], _StatusDelivery] = {}
        self._status_tasks: dict[tuple[int, str, str], asyncio.Task[None]] = {}
        # Hosts whose recipients were baselined silently after this server started.
        self._status_baselined: set[tuple[int, str]] = set()
        self._status_scanned_at: dict[int, float] = {}
        self._status_changed: dict[int, set[str]] = {}
        self._tick_server_entries: list[StatusHookEntry] = []
        self._tick_server_ok = True
        self._slots = asyncio.Semaphore(4)

    def _recipients(self, host: str) -> set[str]:
        return self._recipient_map({host}).get(host, set())

    def _recipient_map(self, hosts: set[str]) -> dict[str, set[str]]:
        """Parents with live children on each host (and admin parents for server)."""
        include_server = _SERVER_TARGET in hosts
        host_targets = hosts - {_SERVER_TARGET}
        recipients: dict[str, set[str]] = {}
        server_eligible: dict[str, bool] = {}
        after = None
        while True:
            page = self._store.list_conversations(
                kind="sub_agent", include_archived=False, limit=200, after=after
            )
            for child in page.data:
                if child.parent_conversation_id is None:
                    continue
                parent = self._store.get_conversation(child.parent_conversation_id)
                if (
                    parent is None
                    or parent.archived
                    or is_session_closed(parent.labels, parent.title)
                ):
                    continue
                if include_server:
                    allowed = server_eligible.get(parent.id)
                    if allowed is None:
                        allowed = (
                            True
                            if self._is_admin_owner is None
                            else self._is_admin_owner(self._owner_for(parent))
                        )
                        server_eligible[parent.id] = allowed
                    if allowed:
                        recipients.setdefault(_SERVER_TARGET, set()).add(parent.id)
                if host_targets:
                    for host in child_host_ids(self._store, [child, parent]) & host_targets:
                        recipients.setdefault(host, set()).add(parent.id)
            if not page.has_more or page.last_id is None:
                return recipients
            after = page.last_id

    def _parent_still_on_host(self, parent: Conversation, host: str) -> bool:
        """Whether *parent* still has an unarchived child on *host* (or any child for server)."""
        if host == _SERVER_TARGET:
            page = self._store.list_conversations(
                kind="sub_agent",
                parent_conversation_id=parent.id,
                include_archived=False,
                limit=1,
            )
            return bool(page.data)
        after = None
        while True:
            page = self._store.list_conversations(
                kind="sub_agent",
                parent_conversation_id=parent.id,
                include_archived=False,
                limit=200,
                after=after,
            )
            for child in page.data:
                if host in child_host_ids(self._store, [child, parent]):
                    return True
            if not page.has_more or page.last_id is None:
                return False
            after = page.last_id

    async def tick(
        self,
        hub: SystemStatusHub,
        app: Any,
        *,
        server_status_poll: tuple[list[StatusHookEntry], bool] | None = None,
    ) -> None:
        for change in hub.drain_level_changes():
            # Spare/normal changes alone are visible in queries and check-ins.
            if change.old not in _HOLDS and change.new not in _HOLDS:
                continue
            if not hub.notices_enabled(change.workspace_id):
                continue
            with workspace_scope(change.workspace_id):
                recipients = await asyncio.to_thread(self._recipients, change.host_id)
            for parent in recipients:
                key = (change.workspace_id, parent, change.host_id)
                self._deliveries.setdefault(key, _Delivery()).pending = True
        for key, delivery in list(self._deliveries.items()):
            if not hub.notices_enabled(key[0]):
                self._deliveries.pop(key)
                continue
            if not delivery.pending or key in self._tasks:
                continue
            self._tasks[key] = asyncio.create_task(
                self._run_delivery(hub, app, key, delivery), name="host-load-notice"
            )
        await self._tick_status(hub, app, server_status_poll=server_status_poll)

    def _current_entries(
        self, hub: SystemStatusHub, workspace: int, target: str, *, now: float
    ) -> list[StatusHookEntry] | None:
        if target == _SERVER_TARGET:
            if not self._tick_server_ok:
                return None
            return filter_unexpired_status_hooks(self._tick_server_entries, now=now)
        return hub.current_status_entries(workspace, target, now=now)

    @staticmethod
    def _target_name(hub: SystemStatusHub, workspace: int, target: str) -> str:
        return "Server" if target == _SERVER_TARGET else hub.host_name(workspace, target)

    async def _tick_status(
        self,
        hub: SystemStatusHub,
        app: Any,
        *,
        server_status_poll: tuple[list[StatusHookEntry], bool] | None = None,
    ) -> None:
        poll_now = self._clock()
        self._tick_server_entries, self._tick_server_ok = (
            server_status_poll
            if server_status_poll is not None
            else await asyncio.to_thread(hub.poll_server_status, now=poll_now)
        )
        # Changed targets stay queued until a recipient scan for them succeeds.
        for change in hub.drain_status_changes():
            target = _SERVER_TARGET if change.is_server else change.host_id
            self._status_changed.setdefault(change.workspace_id, set()).add(target)
        with_status: dict[int, set[str]] = {}
        for workspace, host in hub.hosts_with_status(now=poll_now):
            with_status.setdefault(workspace, set()).add(host)
        if self._tick_server_entries:
            for workspace in hub.notice_workspaces():
                with_status.setdefault(workspace, set()).add(_SERVER_TARGET)
        for workspace in sorted(set(self._status_changed) | set(with_status)):
            if not hub.notices_enabled(workspace):
                self._status_changed.pop(workspace, None)
                continue
            changed = set(self._status_changed.get(workspace, set()))
            hosts = changed | with_status.get(workspace, set())
            # A tick with changes scans once; otherwise a rate-limited pass finds new parents.
            last_scan = self._status_scanned_at.get(workspace)
            if (
                not changed
                and last_scan is not None
                and self._clock() - last_scan < STATUS_RESCAN_INTERVAL_S
            ):
                continue
            scan_start = self._clock()
            pre_baseline: dict[str, dict[tuple[str, str], str]] = {}
            for host in hosts:
                if (workspace, host) not in self._status_baselined and host not in changed:
                    entries = self._current_entries(hub, workspace, host, now=scan_start)
                    if entries is not None:
                        pre_baseline[host] = _values(entries)
            try:
                with workspace_scope(workspace):
                    recipient_map = await asyncio.to_thread(self._recipient_map, hosts)
            except Exception:
                _logger.warning("Host-status recipients unavailable", exc_info=True)
                continue
            now = self._clock()
            self._status_scanned_at[workspace] = now
            queued = self._status_changed.get(workspace)
            if queued is not None:
                queued.difference_update(changed)
                if not queued:
                    self._status_changed.pop(workspace, None)
            for host in hosts:
                self._status_baselined.add((workspace, host))
                current = self._current_entries(hub, workspace, host, now=now)
                parents = recipient_map.get(host, set())
                for key in [k for k in self._status_deliveries if k[0] == workspace]:
                    if key[2] == host and key[1] not in parents:
                        # The parent no longer has a child on this host.
                        self._status_deliveries.pop(key)
                for parent in parents:
                    key = (workspace, parent, host)
                    delivery = self._status_deliveries.get(key)
                    if delivery is None:
                        delivery = self._status_deliveries[key] = _StatusDelivery()
                        if host in pre_baseline:
                            # Context from before this server started already holds pre_baseline;
                            # a change or expiry during the scan still notifies.
                            pre = pre_baseline[host]
                            delivery.values = pre
                            if current is None or _values(current) != pre:
                                delivery.pending = True
                            continue
                        # A stale host stays pending; delivery compares once it reports.
                        delivery.pending = current is None or bool(current)
                    elif host in changed:
                        delivery.pending = True
        now = self._clock()
        for key, delivery in list(self._status_deliveries.items()):
            workspace, _parent, host = key
            if not hub.notices_enabled(workspace):
                self._status_deliveries.pop(key)
                continue
            if not delivery.pending or key in self._status_tasks:
                continue
            if host in self._status_changed.get(workspace, ()):
                continue
            if self._current_entries(hub, workspace, host, now=now) is None:
                continue
            self._status_tasks[key] = asyncio.create_task(
                self._run_status_delivery(hub, app, key, delivery), name="host-status-notice"
            )

    async def shutdown(self) -> None:
        tasks = [*self._tasks.values(), *self._status_tasks.values()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _run_delivery(
        self, hub: SystemStatusHub, app: Any, key: tuple[int, str, str], delivery: _Delivery
    ) -> None:
        workspace, parent_id, host = key
        try:
            async with self._slots:
                with workspace_scope(workspace):
                    await self._deliver(hub, app, key, delivery)
        except Exception:
            _logger.exception("Host-load notice failed for parent %s, host %s", parent_id, host)
        finally:
            self._tasks.pop(key, None)

    async def _run_status_delivery(
        self,
        hub: SystemStatusHub,
        app: Any,
        key: tuple[int, str, str],
        delivery: _StatusDelivery,
    ) -> None:
        workspace, parent_id, host = key
        try:
            async with self._slots:
                with workspace_scope(workspace):
                    await self._deliver_status(hub, app, key, delivery)
        except Exception:
            _logger.exception("Host-status notice failed for parent %s, host %s", parent_id, host)
        finally:
            self._status_tasks.pop(key, None)

    async def _ready_parent(
        self,
        hub: SystemStatusHub,
        workspace: int,
        parent_id: str,
        forget: Callable[[], object],
    ) -> tuple[Conversation, str | None] | None:
        """Return the parent and acting owner when it can take a runtime notice now."""
        parent = await asyncio.to_thread(self._store.get_conversation, parent_id)
        if parent is None or parent.archived or is_session_closed(parent.labels, parent.title):
            forget()
            return None
        if not self._owns_parent(parent):
            return None
        state, _online = await self._true_state(parent)
        if state not in {"idle", "steerable"}:
            return None
        fresh = await asyncio.to_thread(self._store.get_conversation, parent_id)
        if (
            fresh is None
            or fresh.archived
            or is_session_closed(fresh.labels, fresh.title)
            or fresh.runner_id != parent.runner_id
            or fresh.archive_revision != parent.archive_revision
            or not self._owns_parent(fresh)
        ):
            return None
        owner = await asyncio.to_thread(self._owner_for, fresh)
        if not hub.notices_enabled(workspace):
            return None
        return fresh, owner

    async def _post(self, app: Any, parent_id: str, owner: str | None, text: str) -> Any:
        return await asyncio.wait_for(
            self._post_event(
                PeerSweeper._synthetic_request(parent_id, app, runtime_notice=True),
                parent_id,
                SessionEventInput(
                    type="message",
                    data={"role": "user", "content": [{"type": "input_text", "text": text}]},
                ),
                acting_user_id=owner,
            ),
            timeout=120,
        )

    async def _deliver(
        self, hub: SystemStatusHub, app: Any, key: tuple[int, str, str], delivery: _Delivery
    ) -> None:
        workspace, parent_id, host = key
        if not hub.notices_enabled(workspace) or self._deliveries.get(key) is not delivery:
            return
        if delivery.at is not None and self._clock() - delivery.at < 300:
            return
        ready = await self._ready_parent(
            hub, workspace, parent_id, lambda: self._deliveries.pop(key, None)
        )
        if ready is None or self._deliveries.get(key) is not delivery:
            return
        _parent, owner = ready
        now = self._clock()
        load = hub.host_load(workspace, host, now=now, include_decision=True)
        level = load["level"]
        if level == delivery.level or (
            level in {"normal", "spare"} and delivery.level not in _HOLDS
        ):
            delivery.pending = False
            return
        text = _notice(hub, workspace, host, load)
        previous = (delivery.level, delivery.at)
        # A lost response may already have woken the parent; spend the budget first.
        delivery.level, delivery.at, delivery.pending = level, now, False
        result = await self._post(app, parent_id, owner, text)
        if isinstance(result, dict) and result.get("forwarded") is False:
            delivery.level, delivery.at = previous
            delivery.pending = True

    async def _deliver_status(
        self,
        hub: SystemStatusHub,
        app: Any,
        key: tuple[int, str, str],
        delivery: _StatusDelivery,
    ) -> None:
        workspace, parent_id, host = key
        if not hub.notices_enabled(workspace) or self._status_deliveries.get(key) is not delivery:
            return
        if host in self._status_changed.get(workspace, ()):
            return
        if delivery.at is not None and self._clock() - delivery.at < STATUS_NOTICE_INTERVAL_S:
            return
        if self._current_entries(hub, workspace, host, now=self._clock()) is None:
            return
        ready = await self._ready_parent(
            hub, workspace, parent_id, lambda: self._status_deliveries.pop(key, None)
        )
        if ready is None or self._status_deliveries.get(key) is not delivery:
            return
        parent, owner = ready
        if host == _SERVER_TARGET and self._is_admin_owner is not None:
            is_admin = await asyncio.to_thread(self._is_admin_owner, owner)
            if not is_admin:
                self._status_deliveries.pop(key, None)
                return
        if host in self._status_changed.get(workspace, ()):
            return
        if not await asyncio.to_thread(self._parent_still_on_host, parent, host):
            self._status_deliveries.pop(key, None)
            return
        now = self._clock()
        current = self._current_entries(hub, workspace, host, now=now)
        if current is None:
            # A stale host is not a change; compare again once it reports.
            return
        values = _values(current)
        if values == delivery.values or (delivery.values is None and not values):
            delivery.pending = False
            return
        text = status_notice(
            self._target_name(hub, workspace, host),
            current,
            delivery.values,
            is_server=(host == _SERVER_TARGET),
        )
        previous = (delivery.values, delivery.at)
        delivery.values, delivery.at, delivery.pending = values, now, False
        result = await self._post(app, parent_id, owner, text)
        if isinstance(result, dict) and result.get("forwarded") is False:
            delivery.values, delivery.at = previous
            delivery.pending = True


def _values(entries: list[StatusHookEntry]) -> dict[tuple[str, str], str]:
    return {(item.writer, item.label): item.value for item in entries}
