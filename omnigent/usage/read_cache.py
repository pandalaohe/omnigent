"""In-process read cache with workspace/owner version invalidation and single-flight dedup."""

from __future__ import annotations

import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass
from typing import Any, TypeVar

from omnigent.db.db_models import current_workspace_id

T = TypeVar("T")

# Only foreground chart reads renew the window for write-triggered prewarming.
_REWARM_WINDOW_S = 60.0


@dataclass
class _CacheEntry:
    version_token: Any
    expires_at: float
    value: Any


@dataclass
class _Inflight:
    version_token: Any
    event: threading.Event
    value: Any = None
    error: BaseException | None = None
    superseded: bool = False


class UsageReadCache:
    """Thread-safe bounded cache for expensive read-only usage projections."""

    def __init__(self, *, max_entries: int = 256, max_owners: int | None = None) -> None:
        self._max_entries = max(16, max_entries)
        self._max_owners = max(32, self._max_entries if max_owners is None else max_owners)
        self._lock = threading.Lock()
        self._global_version: int = 0
        self._versions: OrderedDict[tuple[int, str], int] = OrderedDict()
        self._entries: OrderedDict[Any, _CacheEntry] = OrderedDict()
        self._inflight: dict[Any, _Inflight] = {}
        self._recent_tzs: OrderedDict[tuple[int, str], list[str]] = OrderedDict()
        self._tz_seeded: OrderedDict[tuple[int, str], float | None] = OrderedDict()
        self._on_bump: Callable[[int, str], None] | None = None

    def set_on_bump(self, callback: Callable[[int, str], None] | None) -> None:
        with self._lock:
            self._on_bump = callback

    def _evict_scope_entries_locked(self, scope: tuple[int, str]) -> None:
        for map_obj in (self._recent_tzs, self._tz_seeded):
            map_obj.pop(scope, None)
        stale_keys = [
            key
            for key in self._entries
            if isinstance(key, tuple) and len(key) >= 3 and key[1:3] == scope
        ]
        for key in stale_keys:
            self._entries.pop(key, None)
        stale_inflight = [
            key
            for key in self._inflight
            if isinstance(key, tuple) and len(key) >= 3 and key[1:3] == scope
        ]
        for key in stale_inflight:
            inf = self._inflight.pop(key)
            inf.superseded = True

    def _prune_owner_map_locked(
        self, mapping: OrderedDict[tuple[int, str], Any], scope: tuple[int, str]
    ) -> None:
        if scope in mapping:
            mapping.move_to_end(scope)
        while len(mapping) > self._max_owners:
            evicted_scope, _ = mapping.popitem(last=False)
            if mapping is self._versions:
                self._evict_scope_entries_locked(evicted_scope)

    def version(self, owner: str, workspace_id: int | None = None) -> int:
        ws = current_workspace_id() if workspace_id is None else workspace_id
        scope = (ws, owner)
        with self._lock:
            if scope in self._versions:
                self._versions.move_to_end(scope)
            return self._global_version + self._versions.get(scope, 0)

    def bump(self, owner: str, workspace_id: int | None = None) -> int:
        ws = current_workspace_id() if workspace_id is None else workspace_id
        scope = (ws, owner)
        with self._lock:
            next_ver = self._versions.get(scope, 0) + 1
            self._versions[scope] = next_ver
            self._prune_owner_map_locked(self._versions, scope)
            stale_keys = [
                key
                for key in self._entries
                if isinstance(key, tuple) and len(key) >= 3 and key[1:3] == scope
            ]
            for key in stale_keys:
                self._entries.pop(key, None)
            stale_inflight = [
                key
                for key in self._inflight
                if isinstance(key, tuple) and len(key) >= 3 and key[1:3] == scope
            ]
            for key in stale_inflight:
                inf = self._inflight.pop(key)
                inf.superseded = True
            global_ver = self._global_version
            last_read = self._tz_seeded.get(scope)
            callback = (
                self._on_bump
                if last_read is not None and time.monotonic() - last_read < _REWARM_WINDOW_S
                else None
            )
        if callback is not None:
            callback(ws, owner)
        return global_ver + next_ver

    def bump_all(self) -> None:
        scopes: set[tuple[int, str]] = set()
        with self._lock:
            self._global_version += 1
            scopes.update(self._versions)
            scopes.update(self._recent_tzs)
            scopes.update(self._tz_seeded)
            for key in self._entries:
                if (
                    isinstance(key, tuple)
                    and len(key) >= 3
                    and isinstance(key[1], int)
                    and isinstance(key[2], str)
                ):
                    scopes.add((key[1], key[2]))
            for key in self._inflight:
                if (
                    isinstance(key, tuple)
                    and len(key) >= 3
                    and isinstance(key[1], int)
                    and isinstance(key[2], str)
                ):
                    scopes.add((key[1], key[2]))
            self._entries.clear()
            for inf in self._inflight.values():
                inf.superseded = True
            self._inflight.clear()
            callback = self._on_bump
        if callback is not None:
            for ws, owner in sorted(scopes):
                callback(ws, owner)

    def is_tz_seeded(self, owner: str, workspace_id: int | None = None) -> bool:
        ws = current_workspace_id() if workspace_id is None else workspace_id
        with self._lock:
            return (ws, owner) in self._tz_seeded

    def seed_recent_tzs(
        self,
        owner: str,
        tzs: list[str],
        *,
        max_tzs: int = 3,
        workspace_id: int | None = None,
    ) -> list[str]:
        ws = current_workspace_id() if workspace_id is None else workspace_id
        scope = (ws, owner)
        cap = max(1, max_tzs)
        with self._lock:
            self._tz_seeded.setdefault(scope, None)
            self._prune_owner_map_locked(self._tz_seeded, scope)
            merged: list[str] = []
            for tz in [*self._recent_tzs.get(scope, ()), *tzs]:
                if tz and tz not in merged:
                    merged.append(tz)
                    if len(merged) >= cap:
                        break
            self._recent_tzs[scope] = merged
            self._prune_owner_map_locked(self._recent_tzs, scope)
            return list(merged)

    def record_recent_tz(
        self,
        owner: str,
        tz: str,
        *,
        max_tzs: int = 3,
        workspace_id: int | None = None,
    ) -> tuple[list[str], bool]:
        ws = current_workspace_id() if workspace_id is None else workspace_id
        scope = (ws, owner)
        cap = max(1, max_tzs)
        with self._lock:
            cur = self._recent_tzs.get(scope, [])
            self._tz_seeded[scope] = time.monotonic()
            self._prune_owner_map_locked(self._tz_seeded, scope)
            if cur and cur[0] == tz:
                self._prune_owner_map_locked(self._recent_tzs, scope)
                return list(cur), False
            updated = [tz, *[item for item in cur if item != tz]][:cap]
            self._recent_tzs[scope] = updated
            self._prune_owner_map_locked(self._recent_tzs, scope)
            return list(updated), updated != cur

    def recent_tzs(self, owner: str, workspace_id: int | None = None) -> list[str]:
        ws = current_workspace_id() if workspace_id is None else workspace_id
        scope = (ws, owner)
        with self._lock:
            if scope in self._recent_tzs:
                self._recent_tzs.move_to_end(scope)
            return list(self._recent_tzs.get(scope, ()))

    def get_or_compute(
        self,
        key: Any,
        *,
        version_token: Any,
        ttl_s: float,
        compute: Callable[[], T],
        copy_result: bool = True,
    ) -> T:
        now_mono = time.monotonic()
        leader: _Inflight | None = None
        waiter: _Inflight | None = None

        with self._lock:
            entry = self._entries.get(key)
            if (
                entry is not None
                and entry.version_token == version_token
                and now_mono <= entry.expires_at
            ):
                self._entries.move_to_end(key)
                value = entry.value
                return deepcopy(value) if copy_result else value

            inflight = self._inflight.get(key)
            if inflight is not None and inflight.version_token == version_token:
                waiter = inflight
            else:
                if inflight is not None:
                    inflight.superseded = True
                leader = _Inflight(version_token=version_token, event=threading.Event())
                self._inflight[key] = leader

        if waiter is not None:
            waiter.event.wait()
            if waiter.error is not None:
                raise waiter.error
            return deepcopy(waiter.value) if copy_result else waiter.value

        assert leader is not None
        try:
            computed = compute()
            stored = deepcopy(computed) if copy_result else computed
        except BaseException as exc:
            with self._lock:
                if self._inflight.get(key) is leader:
                    self._inflight.pop(key, None)
                leader.error = exc
                leader.event.set()
            raise

        with self._lock:
            is_current = self._inflight.get(key) is leader
            if is_current:
                self._inflight.pop(key, None)
            if is_current and not leader.superseded:
                self._entries[key] = _CacheEntry(
                    version_token=version_token,
                    expires_at=time.monotonic() + max(0.0, ttl_s),
                    value=stored,
                )
                self._entries.move_to_end(key)
                while len(self._entries) > self._max_entries:
                    self._entries.popitem(last=False)
            leader.value = stored
            leader.event.set()
        return deepcopy(computed) if copy_result else computed
