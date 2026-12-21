"""Durable route states in the existing owner-scoped usage snapshot store."""

from __future__ import annotations

import hashlib
import logging
import threading
from collections.abc import Callable
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, FiniteFloat, ValidationError

if TYPE_CHECKING:
    from omnigent.stores.usage_snapshot_store import UsageSnapshotStore

_logger = logging.getLogger(__name__)
_PREFIX = "usage.route."
_DAY = 86400
_RETENTION_SWEEP = 3600
ROUTE_PROBE_INTERVAL = 600


class RouteHold(BaseModel):
    model_config = ConfigDict(frozen=True)

    route: str
    state: Literal["limited", "stopped"] | None = None
    until: FiniteFloat | None = None
    probe_after: FiniteFloat | None = None
    code: str | None = None
    observed_at: FiniteFloat
    last_success_at: FiniteFloat | None = None

    def active(self, now: float) -> bool:
        return (
            self.state is not None
            and (self.last_success_at is None or self.last_success_at <= self.observed_at)
            and (self.until is None or self.until > now)
        )

    def status(self, now: float) -> Literal["usable", "limited", "stopped", "unknown"]:
        if self.state is not None and self.active(now):
            return self.state
        if self.last_success_at is not None and (
            self.state is None or self.last_success_at > self.observed_at
        ):
            return "usable"
        return "unknown"

    def blocks(self, now: float) -> bool:
        return self.active(now) and (self.probe_after is None or self.probe_after > now)

    def storage_key(self) -> str:
        return _route_storage_key(self.route)


def _same_expired_hold(payload: dict[str, object], expected: RouteHold) -> bool:
    try:
        return RouteHold.model_validate(payload) == expected
    except ValidationError:
        return False


def _route_storage_key(route: str) -> str:
    return _PREFIX + hashlib.sha256(route.encode()).hexdigest()


class RouteHolds:
    """Hydrate each owner lazily and write only the route an attempt touched."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._holds: dict[str, dict[str, RouteHold]] = {}
        self._expired: dict[str, dict[str, RouteHold]] = {}
        self._next_sweep: dict[str, float] = {}

    def hydrate(
        self,
        owner: str,
        store: UsageSnapshotStore | None,
        now: float,
        *,
        prune: bool = True,
        visible: Callable[[str], bool] | None = None,
    ) -> None:
        if store is None:
            return
        with self._lock:
            self._load(owner, store, now, visible)
            if prune:
                if now >= self._next_sweep.get(owner, 0):
                    self._next_sweep[owner] = now + _RETENTION_SWEEP
                    owner_holds = self._holds.get(owner, {})
                    for route, hold in tuple(owner_holds.items()):
                        if self._expired_at(hold, now, visible):
                            self._expired.setdefault(owner, {})[hold.storage_key()] = hold
                            del owner_holds[route]
                for key, exp_hold in tuple(self._expired.pop(owner, {}).items()):
                    try:
                        store.delete_if(
                            owner,
                            key,
                            lambda row, expected=exp_hold: _same_expired_hold(row, expected),
                        )
                    except Exception:
                        _logger.warning("Could not prune an expired route hold", exc_info=True)
                        self._expired.setdefault(owner, {})[key] = exp_hold

    @staticmethod
    def _expired_at(hold: RouteHold, now: float, visible: Callable[[str], bool] | None) -> bool:
        unseen = now - max(hold.observed_at, hold.last_success_at or 0) > 30 * _DAY
        return (unseen and (visible is None or not visible(hold.route))) or (
            hold.until is not None
            and now - hold.until > 7 * _DAY
            and (hold.last_success_at is None or hold.last_success_at <= hold.until)
        )

    def _load(
        self,
        owner: str,
        store: UsageSnapshotStore,
        now: float,
        visible: Callable[[str], bool] | None,
    ) -> None:
        try:
            rows = store.read(owner, prefix=_PREFIX)
        except Exception:
            _logger.warning("Could not hydrate usage route holds", exc_info=True)
            return
        loaded: dict[str, RouteHold] = {}
        for key, payload in rows.items():
            if not key.startswith(_PREFIX):
                continue
            try:
                hold = RouteHold.model_validate(payload)
            except ValidationError:
                continue
            if key != hold.storage_key() or hold.route in loaded:
                continue
            if self._expired_at(hold, now, visible):
                self._expired.setdefault(owner, {})[key] = hold
                continue
            if owner in self._expired:
                self._expired[owner].pop(key, None)
            loaded[hold.route] = hold
        self._holds[owner] = loaded

    def get(self, owner: str, route: str) -> RouteHold | None:
        with self._lock:
            return self._holds.get(owner, {}).get(route)

    def active_for(self, owner: str, now: float) -> tuple[RouteHold, ...]:
        with self._lock:
            return tuple(hold for hold in self._holds.get(owner, {}).values() if hold.active(now))

    def has_routes(self, owner: str) -> bool:
        with self._lock:
            return bool(self._holds.get(owner))

    def owner_hydrated(self, owner: str) -> bool:
        with self._lock:
            return owner in self._holds

    @staticmethod
    def _merge_hold(
        previous: RouteHold | None,
        incoming: RouteHold,
        *,
        attempt_started_at: float | None = None,
        require_state: Literal["limited", "stopped"] | None = None,
        require_code: str | None = None,
    ) -> RouteHold | None:
        if incoming.state is None and incoming.last_success_at is not None:
            started = (
                attempt_started_at if attempt_started_at is not None else incoming.last_success_at
            )
            if require_state is not None and (previous is None or previous.state != require_state):
                return None
            if require_code is not None and (previous is None or previous.code != require_code):
                return None
            if previous is not None and (
                (previous.state is not None and started <= previous.observed_at)
                or (previous.last_success_at is not None and started <= previous.last_success_at)
            ):
                return None
            return incoming
        if (
            attempt_started_at is not None
            and previous is not None
            and previous.last_success_at is not None
            and attempt_started_at <= previous.last_success_at
        ):
            return None
        if (
            previous is not None
            and previous.active(incoming.observed_at)
            and previous.state == "stopped"
            and incoming.state != "stopped"
        ):
            return None
        until = incoming.until
        if (
            previous is not None
            and previous.active(incoming.observed_at)
            and previous.until is not None
            and incoming.state != "stopped"
        ):
            until = max(previous.until, until or 0)
        last_success_at = previous.last_success_at if previous else incoming.last_success_at
        return incoming.model_copy(
            update={
                "until": until,
                "last_success_at": last_success_at,
            }
        )

    def record(
        self,
        owner: str,
        hold: RouteHold,
        store: UsageSnapshotStore | None,
        *,
        attempt_started_at: float | None = None,
        require_state: Literal["limited", "stopped"] | None = None,
        require_code: str | None = None,
    ) -> bool:
        def merge_payload(existing_payload: dict | None) -> dict | None:
            existing = (
                RouteHold.model_validate(existing_payload)
                if existing_payload is not None
                else None
            )
            merged = self._merge_hold(
                existing,
                hold,
                attempt_started_at=attempt_started_at,
                require_state=require_state,
                require_code=require_code,
            )
            return merged.model_dump() if merged is not None else None

        with self._lock:
            owner_holds = self._holds.setdefault(owner, {})
            if store is not None:
                key = hold.storage_key()
                try:
                    stored_payload, changed = store.upsert(owner, key, merge_payload)
                except Exception:
                    _logger.warning("Could not persist a usage route hold", exc_info=True)
                    return False
                if stored_payload is not None:
                    owner_holds[hold.route] = RouteHold.model_validate(stored_payload)
                if not changed:
                    return False
                if key in (expired := self._expired.get(owner, {})):
                    expired.pop(key, None)
                return True
            merged = self._merge_hold(
                owner_holds.get(hold.route),
                hold,
                attempt_started_at=attempt_started_at,
                require_state=require_state,
                require_code=require_code,
            )
            if merged is None:
                return False
            owner_holds[hold.route] = merged
            return True

    def claim_probe(
        self, owner: str, route: str, store: UsageSnapshotStore | None, now: float
    ) -> bool:
        """Reserve a due probe against the current durable row across server replicas."""

        def extend(payload: dict) -> dict | None:
            hold = RouteHold.model_validate(payload)
            if hold.active(now) and not hold.blocks(now):
                return hold.model_copy(
                    update={"probe_after": now + ROUTE_PROBE_INTERVAL}
                ).model_dump()
            return None

        with self._lock:
            owner_holds = self._holds.setdefault(owner, {})
            try:
                if store is not None:
                    payload, claimed = store.update_existing(
                        owner, _route_storage_key(route), extend
                    )
                    hold = RouteHold.model_validate(payload) if payload is not None else None
                else:
                    hold = owner_holds.get(route)
                    payload = extend(hold.model_dump()) if hold is not None else None
                    claimed = payload is not None
                    if payload is not None:
                        hold = RouteHold.model_validate(payload)
            except Exception:
                _logger.warning("Could not reserve a usage route probe", exc_info=True)
                return False
            if hold is None:
                owner_holds.pop(route, None)
            else:
                owner_holds[route] = hold
            return claimed or hold is None or not hold.active(now)
