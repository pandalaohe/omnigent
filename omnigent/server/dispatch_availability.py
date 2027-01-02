"""Bounded, prompt-free availability notices for child-cap and quota/route recovery.

This coordinator never stores prompts, never creates sessions, and never replays
failed requests. Every notice is emitted only after live re-verification against
current permissions, host connectivity, child caps, and session-choice routing.
"""

from __future__ import annotations

import asyncio
import logging
import math
import random
import time
from collections import OrderedDict
from collections.abc import Iterable
from dataclasses import dataclass, replace
from typing import Any

from omnigent.db.db_models import workspace_scope
from omnigent.errors import OmnigentError
from omnigent.stores.conversation_store import ConversationStore
from omnigent.util.session_lifecycle import is_session_closed

_logger = logging.getLogger(__name__)

_MAX_ENTRIES = 1024
_WATCH_TTL_S = 24 * 3600.0
_DEBOUNCE_S = 0.25
_DEADLINE_JITTER_RANGE_S = (0.2, 2.0)
_SLOW_RECHECK_S = 60.0
_NOTICE_RETRY_DELAYS_S = (0.5, 2.0, 5.0)


def _finite_future(value: Any, now: float) -> float | None:
    if (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and value > now
    ):
        return float(value)
    return None


@dataclass
class _CapWait:
    owner: str
    created_at: float
    expires_at: float


@dataclass
class _DispatchWatch:
    owner: str
    parent_id: str
    host_id: str
    work_type: str | None
    pools: frozenset[str]
    routes: frozenset[str]
    created_at: float
    expires_at: float
    clears_at: float | None = None
    notice_retry_count: int = 0


def _host_online(registry: Any, host_id: str, workspace_id: int) -> bool:
    if registry is None:
        return False
    try:
        conn = registry.get(host_id, workspace_id=workspace_id)
    except TypeError:
        conn = registry.get(host_id)
    return conn is not None


class DispatchAvailabilityNotices:
    """In-memory coalesced recovery notifications for active parent sessions."""

    def __init__(
        self,
        conversations: ConversationStore,
        *,
        max_entries: int = _MAX_ENTRIES,
        watch_ttl_s: float = _WATCH_TTL_S,
        debounce_s: float = _DEBOUNCE_S,
    ) -> None:
        self._conversations = conversations
        self._max_entries = max(1, int(max_entries))
        self._watch_ttl_s = max(1.0, float(watch_ttl_s))
        self._debounce_s = max(0.0, float(debounce_s))
        self._cap_waits: OrderedDict[tuple[int, str], _CapWait] = OrderedDict()
        self._cap_tasks: dict[tuple[int, str], asyncio.Task[None]] = {}
        self._dispatch_watches: OrderedDict[tuple[int, str, str, str], _DispatchWatch] = (
            OrderedDict()
        )
        self._dispatch_tasks: dict[tuple[int, str, str, str], asyncio.Task[None]] = {}
        self._deadline_tasks: dict[
            tuple[int, str, str, str], tuple[float, asyncio.Task[None]]
        ] = {}
        self._fallback_tasks: dict[
            tuple[int, str, str, str], tuple[float, asyncio.Task[None]]
        ] = {}
        self._notice_retry_tasks: dict[tuple[int, str, str, str], asyncio.Task[None]] = {}
        self._dispatch_locks: dict[tuple[int, str, str, str], asyncio.Lock] = {}

    def _prune_map(self, mapping: OrderedDict[Any, Any], now: float) -> None:
        expired = [key for key, item in mapping.items() if item.expires_at <= now]
        for key in expired:
            mapping.pop(key, None)
        while len(mapping) > self._max_entries:
            key, _ = mapping.popitem(last=False)
            expired.append(key)
        for key in expired:
            if mapping is self._dispatch_watches:
                self._cancel_deadline(key)
                self._cancel_task_map(self._dispatch_tasks, key)
                self._cancel_fallback(key)
                self._cancel_task_map(self._notice_retry_tasks, key)
                self._cleanup_dispatch_lock(key)
            else:
                self._cancel_task_map(self._cap_tasks, key)

    def _cleanup_dispatch_lock(self, key: tuple[int, str, str, str]) -> None:
        lock = self._dispatch_locks.get(key)
        if lock is None or lock.locked() or key in self._dispatch_watches:
            return
        waiters = getattr(lock, "_waiters", None)
        if waiters is not None and any(not waiter.done() for waiter in waiters):
            return
        if self._dispatch_locks.get(key) is lock:
            self._dispatch_locks.pop(key, None)

    def _cancel_task_map(self, mapping: dict[Any, asyncio.Task[None]], key: Any) -> None:
        task = mapping.pop(key, None)
        if task is not None and task is not asyncio.current_task() and not task.done():
            task.cancel()

    def _cancel_deadline(self, key: tuple[int, str, str, str]) -> None:
        entry = self._deadline_tasks.pop(key, None)
        if entry is None:
            return
        task = entry[1]
        if task is not asyncio.current_task() and not task.done():
            task.cancel()

    def _cancel_fallback(self, key: tuple[int, str, str, str]) -> None:
        entry = self._fallback_tasks.pop(key, None)
        if entry is None:
            return
        task = entry[1]
        if task is not asyncio.current_task() and not task.done():
            task.cancel()

    def _arm_fallback(self, app: Any, key: tuple[int, str, str, str]) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        existing = self._fallback_tasks.get(key)
        if existing is not None and not existing[1].done():
            return
        target_at = time.time() + _SLOW_RECHECK_S
        task = loop.create_task(
            self._wait_and_recheck(app, key, target_at),
            name="dispatch-availability-slow-recheck",
        )
        self._fallback_tasks[key] = (target_at, task)

        def _cleanup(done: asyncio.Task[None]) -> None:
            current = self._fallback_tasks.get(key)
            if current is not None and current[1] is done:
                self._fallback_tasks.pop(key, None)

        task.add_done_callback(_cleanup)

    def _schedule_notice_retry(
        self, app: Any, key: tuple[int, str, str, str], delay_s: float
    ) -> None:
        existing = self._notice_retry_tasks.get(key)
        if existing is not None and not existing.done() and existing is not asyncio.current_task():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        async def _retry() -> None:
            try:
                await asyncio.sleep(delay_s)
                await self._recheck_dispatch_watch(app, key, delay_s=0.0)
            except asyncio.CancelledError:
                raise
            except Exception:
                _logger.exception(
                    "Dispatch availability notice retry failed",
                    extra={"session_id": key[2], "host_id": key[3]},
                )

        task = loop.create_task(_retry(), name="dispatch-availability-notice-retry")
        self._notice_retry_tasks[key] = task

        def _cleanup(done: asyncio.Task[None]) -> None:
            if self._notice_retry_tasks.get(key) is done:
                self._notice_retry_tasks.pop(key, None)

        task.add_done_callback(_cleanup)

    def _retry_or_arm_fallback(self, app: Any, key: tuple[int, str, str, str]) -> None:
        """Retry a failed recheck briefly, then leave a slow safety net armed."""
        current = self._dispatch_watches.get(key)
        if current is None:
            return
        retry_count = current.notice_retry_count + 1
        self._dispatch_watches[key] = replace(current, notice_retry_count=retry_count)
        if retry_count <= len(_NOTICE_RETRY_DELAYS_S):
            self._schedule_notice_retry(app, key, _NOTICE_RETRY_DELAYS_S[retry_count - 1])
        else:
            self._arm_fallback(app, key)

    def _parent_active(self, app: Any, parent_id: str, owner: str | None):
        """Re-read and validate that *parent_id* may receive a recovery notice."""
        from omnigent.server.session_collab import collab_owner_for, require_session_action_allowed

        parent = self._conversations.get_conversation(parent_id)
        if (
            parent is None
            or parent.archived
            or parent.archived_at is not None
            or parent.cancel_fenced_generation is not None
            or is_session_closed(parent.labels, parent.title)
        ):
            return None
        permissions = getattr(app.state, "permission_store", None)
        if owner is not None:
            actual_owner = collab_owner_for(parent, self._conversations, permissions)
            if actual_owner != owner:
                return None
        try:
            require_session_action_allowed(
                parent,
                self._conversations,
                permissions,
                getattr(app.state, "user_preferences_store", None),
            )
        except OmnigentError:
            return None
        return parent

    def _has_child_cap_headroom(self, app: Any, parent: Any) -> bool:
        from omnigent.server.child_cap import child_cap_for

        cap, _ = child_cap_for(
            parent,
            self._conversations,
            getattr(app.state, "permission_store", None),
            getattr(app.state, "user_preferences_store", None),
            getattr(app.state, "project_store", None),
        )
        if cap is None:
            return True
        return self._conversations.count_counted_children(parent.id) < cap

    async def _send_notice(self, app: Any, parent_id: str, line: str) -> bool:
        sweeper = getattr(app.state, "peer_sweeper", None)
        if sweeper is None:
            return False
        try:
            result = await sweeper.notify_line(parent_id, line, app=app)
            # Older test doubles and sweeper versions return None after
            # accepting a line. Only an explicit False means it was rejected.
            return result is not False
        except Exception:
            _logger.warning(
                "Availability notice delivery failed",
                exc_info=True,
                extra={"session_id": parent_id},
            )
            return False

    # ── Hard child_cap notices ─────────────────────────────────────────

    def record_child_cap_blocked(self, workspace_id: int, parent_id: str, owner: str) -> None:
        """Remember one parent that hit its hard ``child_cap`` (stores no prompt)."""
        now = time.time()
        key = (workspace_id, parent_id)
        self._prune_map(self._cap_waits, now)
        self._cap_waits[key] = _CapWait(
            owner=owner,
            created_at=now,
            expires_at=now + self._watch_ttl_s,
        )
        self._cap_waits.move_to_end(key)
        self._prune_map(self._cap_waits, now)

    def notify_child_cap_slot_open(self, app: Any, workspace_id: int, parent_id: str) -> None:
        """Schedule one coalesced notice when a counted child leaves or cap rises."""
        now = time.time()
        key = (workspace_id, parent_id)
        wait = self._cap_waits.get(key)
        if wait is None:
            return
        if wait.expires_at <= now:
            self._cap_waits.pop(key, None)
            return
        existing = self._cap_tasks.get(key)
        if existing is not None and not existing.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(
            self._recheck_child_cap(app, key),
            name="dispatch-child-cap-notice",
        )
        self._cap_tasks[key] = task

        def _cleanup(done: asyncio.Task[None]) -> None:
            if self._cap_tasks.get(key) is done:
                self._cap_tasks.pop(key, None)

        task.add_done_callback(_cleanup)

    async def _recheck_child_cap(self, app: Any, key: tuple[int, str]) -> None:
        workspace_id, parent_id = key
        try:
            if self._debounce_s > 0:
                await asyncio.sleep(self._debounce_s)
            wait = self._cap_waits.get(key)
            if wait is None:
                return
            if wait.expires_at <= time.time():
                self._cap_waits.pop(key, None)
                return

            def _check() -> bool:
                with workspace_scope(workspace_id):
                    parent = self._parent_active(app, parent_id, wait.owner)
                    if parent is None:
                        return False
                    return self._has_child_cap_headroom(app, parent)

            with workspace_scope(workspace_id):
                parent_exists = await asyncio.to_thread(
                    self._parent_active, app, parent_id, wait.owner
                )
            if parent_exists is None:
                self._cap_waits.pop(key, None)
                return
            if not await asyncio.to_thread(_check):
                return
            wait_now = self._cap_waits.get(key)
            if wait_now is None:
                return
            with workspace_scope(workspace_id):
                delivered = await self._send_notice(
                    app,
                    parent_id,
                    "[System: child slot available] A child session slot is now open. "
                    "Re-evaluate current eligibility before dispatching a new child session.",
                )
            if delivered and self._cap_waits.get(key) is wait_now:
                self._cap_waits.pop(key, None)
        except asyncio.CancelledError:
            raise
        except Exception:
            _logger.exception(
                "Child-cap availability recheck failed", extra={"session_id": parent_id}
            )

    # ── Quota / route recovery notices ─────────────────────────────────

    def record_dispatch_blocked(
        self,
        app: Any,
        workspace_id: int,
        owner: str,
        parent_id: str,
        host_id: str,
        *,
        work_type: str | None = None,
        pools: Iterable[str] = (),
        routes: Iterable[str] = (),
        clears_at: float | None = None,
    ) -> None:
        """Record a minimal prompt-free watch for a quota- or route-blocked dispatch."""
        now = time.time()
        key = (workspace_id, owner, parent_id, host_id)
        self._prune_map(self._dispatch_watches, now)
        new_pools = frozenset(p for p in pools if isinstance(p, str) and p)
        new_routes = frozenset(r for r in routes if isinstance(r, str) and r)
        future_clears = _finite_future(clears_at, now)
        existing = self._dispatch_watches.get(key)
        if existing is not None and existing.expires_at > now:
            merged_clears = existing.clears_at
            if merged_clears is not None and merged_clears <= now:
                merged_clears = None
            if future_clears is not None and (
                merged_clears is None or future_clears < merged_clears
            ):
                merged_clears = future_clears
            watch = _DispatchWatch(
                owner=owner,
                parent_id=parent_id,
                host_id=host_id,
                work_type=work_type or existing.work_type,
                pools=existing.pools | new_pools,
                routes=existing.routes | new_routes,
                created_at=existing.created_at,
                expires_at=now + self._watch_ttl_s,
                clears_at=merged_clears,
            )
        else:
            watch = _DispatchWatch(
                owner=owner,
                parent_id=parent_id,
                host_id=host_id,
                work_type=work_type,
                pools=new_pools,
                routes=new_routes,
                created_at=now,
                expires_at=now + self._watch_ttl_s,
                clears_at=future_clears,
            )
        self._dispatch_watches[key] = watch
        self._dispatch_watches.move_to_end(key)
        self._prune_map(self._dispatch_watches, now)
        if watch.clears_at is not None:
            self._arm_deadline(app, key, min(watch.clears_at, watch.expires_at))
        else:
            self._arm_fallback(app, key)

    def _arm_deadline(self, app: Any, key: tuple[int, str, str, str], clears_at: float) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        existing = self._deadline_tasks.get(key)
        if (
            existing is not None
            and not existing[1].done()
            and existing[1] is not asyncio.current_task()
        ):
            if existing[0] <= clears_at:
                return
            existing[1].cancel()
        target_at = clears_at + random.uniform(*_DEADLINE_JITTER_RANGE_S)
        task = loop.create_task(
            self._wait_and_recheck(app, key, target_at),
            name="dispatch-availability-deadline",
        )
        self._deadline_tasks[key] = (clears_at, task)

        def _cleanup(done: asyncio.Task[None]) -> None:
            current = self._deadline_tasks.get(key)
            if current is not None and current[1] is done:
                self._deadline_tasks.pop(key, None)

        task.add_done_callback(_cleanup)

    async def _wait_and_recheck(
        self, app: Any, key: tuple[int, str, str, str], target_at: float
    ) -> None:
        try:
            while (remaining := target_at - time.time()) > 0:
                await asyncio.sleep(min(remaining, 3600.0))
            await self._recheck_dispatch_watch(app, key, delay_s=0.0)
            current = self._fallback_tasks.get(key)
            if (
                current is not None
                and current[1] is asyncio.current_task()
                and key in self._dispatch_watches
            ):
                self._fallback_tasks.pop(key, None)
                self._arm_fallback(app, key)
        except asyncio.CancelledError:
            raise
        except Exception:
            _logger.exception(
                "Dispatch availability deadline recheck failed",
                extra={"session_id": key[2]},
            )

    def notify_owner_recovery(
        self,
        app: Any,
        workspace_id: int,
        owner: str,
        *,
        host_id: str | None = None,
        pools: Iterable[str] | None = None,
        reason: str = "recovery",
    ) -> None:
        """Schedule coalesced live rechecks for matching watches of one owner only."""
        now = time.time()
        self._prune_map(self._dispatch_watches, now)
        match_all = reason in {"settings_saved", "floor_changed"}
        affected_pools = frozenset(p for p in (pools or ()) if isinstance(p, str) and p)
        for key, watch in list(self._dispatch_watches.items()):
            ws, watch_owner, _parent_id, watch_host = key
            if ws != workspace_id or watch_owner != owner:
                continue
            if host_id is not None and watch_host != host_id:
                continue
            if not match_all and affected_pools and watch.pools:
                if not (watch.pools & affected_pools):
                    continue
            self._schedule_dispatch_recheck(app, key)

    def _schedule_dispatch_recheck(self, app: Any, key: tuple[int, str, str, str]) -> None:
        existing = self._dispatch_tasks.get(key)
        if existing is not None and not existing.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(
            self._recheck_dispatch_watch(app, key, delay_s=self._debounce_s),
            name="dispatch-availability-recheck",
        )
        self._dispatch_tasks[key] = task

        def _cleanup(done: asyncio.Task[None]) -> None:
            if self._dispatch_tasks.get(key) is done:
                self._dispatch_tasks.pop(key, None)

        task.add_done_callback(_cleanup)

    async def _recheck_dispatch_watch(
        self,
        app: Any,
        key: tuple[int, str, str, str],
        *,
        delay_s: float,
    ) -> None:
        lock = self._dispatch_locks.setdefault(key, asyncio.Lock())
        try:
            async with lock:
                await self._recheck_dispatch_watch_locked(app, key, delay_s=delay_s)
        finally:
            self._cleanup_dispatch_lock(key)

    async def _recheck_dispatch_watch_locked(
        self,
        app: Any,
        key: tuple[int, str, str, str],
        *,
        delay_s: float,
    ) -> None:
        workspace_id, owner, parent_id, host_id = key
        try:
            if delay_s > 0:
                await asyncio.sleep(delay_s)
            watch = self._dispatch_watches.get(key)
            if watch is None:
                return
            now = time.time()
            if watch.expires_at <= now:
                self._dispatch_watches.pop(key, None)
                self._cancel_deadline(key)
                self._cancel_fallback(key)
                return
            with workspace_scope(workspace_id):
                parent = await asyncio.to_thread(self._parent_active, app, parent_id, owner)
                if parent is None:
                    self._dispatch_watches.pop(key, None)
                    self._cancel_deadline(key)
                    self._cancel_fallback(key)
                    return
                if not _host_online(
                    getattr(app.state, "host_registry", None), host_id, workspace_id
                ):
                    self._arm_fallback(app, key)
                    return
                if not await asyncio.to_thread(self._has_child_cap_headroom, app, parent):
                    self._arm_fallback(app, key)
                    return
                ready, picked_pool, next_clears = await self._probe_routing_ready(
                    app, parent, watch, now
                )
            if not ready:
                if next_clears is not None:
                    current_watch = self._dispatch_watches.get(key)
                    if current_watch is not None:
                        self._dispatch_watches[key] = replace(current_watch, clears_at=next_clears)
                        self._arm_deadline(app, key, min(next_clears, current_watch.expires_at))
                        self._cancel_fallback(key)
                else:
                    self._arm_fallback(app, key)
                return
            host_label = host_id
            host_store = getattr(app.state, "host_store", None)
            if host_store is not None:
                with workspace_scope(workspace_id):
                    host_row = await asyncio.to_thread(host_store.get_host, host_id)
                if host_row is not None and getattr(host_row, "name", None):
                    host_label = host_row.name
            work_label = watch.work_type or "default"
            pool_text = f" ({picked_pool})" if picked_pool else ""
            with workspace_scope(workspace_id):
                delivered = await self._send_notice(
                    app,
                    parent_id,
                    f"[System: dispatch available] Host {host_label} routing ({work_label}) "
                    f"is available again{pool_text}. Re-evaluate before dispatching a new "
                    "child session.",
                )
            if not delivered:
                self._retry_or_arm_fallback(app, key)
                return
            if self._dispatch_watches.pop(key, None) is None:
                return
            self._cancel_deadline(key)
            self._cancel_fallback(key)
            self._cancel_task_map(self._notice_retry_tasks, key)
        except asyncio.CancelledError:
            raise
        except Exception:
            _logger.exception(
                "Dispatch availability recheck failed",
                extra={"session_id": parent_id, "host_id": host_id},
            )
            self._retry_or_arm_fallback(app, key)

    async def _probe_routing_ready(
        self,
        app: Any,
        parent: Any,
        watch: _DispatchWatch,
        now: float,
    ) -> tuple[bool, str | None, float | None]:
        """Read-only routing check; never mutates drain locks or claims route probes."""
        from fastapi import HTTPException

        from omnigent.server.session_choice import (
            QUOTA_OR_ROUTE_FAULT_WHYS,
            active_on,
            pool_of,
            state_for,
        )
        from omnigent.server.session_choice_runtime import (
            _route_admission_evidence,
            _route_snapshot_store,
            authorize_agents,
            choice_settings_snapshot,
            context_request,
            inputs,
            provider_route,
            route_release_deadline,
            with_resolved_quotas,
        )

        try:
            settings, snapshot = await asyncio.to_thread(
                choice_settings_snapshot, app, watch.owner
            )
        except HTTPException:
            return False, None, None
        if not active_on(settings, watch.host_id):
            return False, None, None
        projects = getattr(app.state, "project_store", None)
        project = (
            await asyncio.to_thread(projects.get, parent.project_id, user_id=watch.owner)
            if projects is not None and parent.project_id is not None
            else None
        )
        request = await context_request(
            app,
            watch.owner,
            watch.host_id,
            settings,
            parent,
            user_id=watch.owner,
            project_config=project.config if project is not None else None,
            load_controls=True,
            independent=False,
        )
        request = replace(request, preview=True)
        readings, running, floors = await asyncio.to_thread(inputs, app, settings, request, now)
        request = await asyncio.to_thread(
            with_resolved_quotas,
            app,
            settings,
            request,
            floors,
            now,
            work_type=watch.work_type,
            check_recoverable_holds=True,
        )
        request = await authorize_agents(app, request)
        state = state_for(app)
        plan = state.select(
            settings,
            watch.work_type,
            request,
            readings,
            running,
            floors,
            now=now,
            drain_locks=snapshot.locks,
            settings_revision=snapshot.revision,
        )
        choice = plan.choice
        if choice.outcome == "pick" and choice.link is not None:
            product = request.products.get(choice.link.agent_id)
            route = provider_route(
                watch.host_id,
                choice.link.agent_id,
                choice.link.model,
                route_pools=settings.codex_route_pools,
                product=product,
                groups=request.provider_groups,
                host_routes=request.host_routes,
                harness=request.harnesses.get(choice.link.agent_id),
                host_capabilities=request.host_capabilities,
            )
            routes = choice.link._bound_routes or (route,)
            pool = choice.pool or pool_of(settings, choice.link, product, request.provider_groups)
            from omnigent.server.session_choice_runtime import router_group_quota_bypass_plan

            recoverable, clear_recoverable, clear_evidence = _route_admission_evidence(
                settings, request, choice.link, pool, routes, product
            )
            quota_bypass_deadlines, quota_bypass_validator = router_group_quota_bypass_plan(
                settings,
                request,
                choice.link,
                pool,
                routes,
                state,
                watch.owner,
                now,
                readings=readings,
            )
            if not await asyncio.to_thread(
                state.route_holds.can_admit_routes,
                watch.owner,
                routes,
                _route_snapshot_store(app),
                now,
                recoverable=recoverable,
                clear_recoverable=clear_recoverable,
                clear_evidence=clear_evidence,
                quota_bypass_deadlines=quota_bypass_deadlines,
                quota_bypass_validator=quota_bypass_validator,
            ):
                deadline = route_release_deadline(state, watch.owner, routes, now)
                return False, None, deadline
            return True, choice.pool, None
        candidates = [
            ts
            for item in choice.skipped
            if item.why in QUOTA_OR_ROUTE_FAULT_WHYS
            for attr in ("clears_at", "until")
            if (ts := _finite_future(getattr(item, attr, None), now)) is not None
        ]
        return False, None, min(candidates) if candidates else None

    def cancel_parent(self, workspace_id: int, parent_id: str) -> None:
        """Drop all pending cap and availability watches belonging to *parent_id*."""
        cap_key = (workspace_id, parent_id)
        self._cap_waits.pop(cap_key, None)
        self._cancel_task_map(self._cap_tasks, cap_key)
        for key in list(self._dispatch_watches):
            if key[0] == workspace_id and key[2] == parent_id:
                self._dispatch_watches.pop(key, None)
                self._cancel_task_map(self._dispatch_tasks, key)
                self._cancel_deadline(key)
                self._cancel_fallback(key)
                self._cancel_task_map(self._notice_retry_tasks, key)
                self._cleanup_dispatch_lock(key)

    async def shutdown(self) -> None:
        """Cancel and await every pending debounce and deadline task."""
        tasks = list(
            {
                *self._cap_tasks.values(),
                *self._dispatch_tasks.values(),
                *(entry[1] for entry in self._deadline_tasks.values()),
            }
        )
        self._cap_tasks.clear()
        self._dispatch_tasks.clear()
        self._deadline_tasks.clear()
        self._cap_waits.clear()
        self._dispatch_watches.clear()
        fallback_tasks = [entry[1] for entry in self._fallback_tasks.values()]
        retry_tasks = list(self._notice_retry_tasks.values())
        self._fallback_tasks.clear()
        self._notice_retry_tasks.clear()
        self._dispatch_locks.clear()
        for task in [*tasks, *fallback_tasks, *retry_tasks]:
            task.cancel()
        await asyncio.gather(*[*tasks, *fallback_tasks, *retry_tasks], return_exceptions=True)
