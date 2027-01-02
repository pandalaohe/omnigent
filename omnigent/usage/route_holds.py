"""Durable route states in the existing owner-scoped usage snapshot store."""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from collections.abc import Callable, Collection, Mapping, Sequence
from typing import TYPE_CHECKING, Any, Literal, cast

from pydantic import BaseModel, ConfigDict, FiniteFloat, ValidationError

if TYPE_CHECKING:
    from omnigent.stores.usage_snapshot_store import UsageSnapshotStore

_logger = logging.getLogger(__name__)
_PREFIX = "usage.route."
_DAY = 86400
_RETENTION_SWEEP = 3600
ROUTE_PROBE_INTERVAL = 600
RouteAdmission = Literal["blocked", "admitted", "committed"]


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


def _plan_route_admission(
    existing: RouteHold | None,
    route: str,
    now: float,
    recoverable: Mapping[str, float],
    *,
    clear_recoverable: bool = True,
    clear_evidence: Mapping[str, float] | None = None,
    quota_bypasses: Collection[str] = (),
) -> tuple[Literal["ok", "write", "blocked"], RouteHold | None]:
    if existing is None or not existing.active(now):
        return "ok", None
    if (
        existing.state == "limited"
        and existing.code == "provider_quota_reached"
        and route in quota_bypasses
    ):
        return "ok", None
    if existing.blocks(now):
        evidence_at = recoverable.get(route)
        if evidence_at is None:
            return "blocked", None
        merged = RouteHolds._merge_hold(
            existing,
            RouteHold(
                route=route,
                state=None,
                observed_at=evidence_at,
                last_success_at=evidence_at,
            ),
            require_state="limited",
            require_code="relay_limit",
        )
        if merged is None:
            return "blocked", None
        if not clear_recoverable:
            return "ok", None
        clear_at = evidence_at if clear_evidence is None else clear_evidence.get(route)
        if clear_at is None:
            return "ok", None
        if clear_at != evidence_at:
            clear_merged = RouteHolds._merge_hold(
                existing,
                RouteHold(
                    route=route,
                    state=None,
                    observed_at=clear_at,
                    last_success_at=clear_at,
                ),
                require_state="limited",
                require_code="relay_limit",
            )
            if clear_merged is None:
                return "ok", None
            return "write", clear_merged
        return "write", merged
    return "write", existing.model_copy(update={"probe_after": now + ROUTE_PROBE_INTERVAL})


def _decode_route_hold_row(raw: bytes | str) -> RouteHold:
    from omnigent.db.compression import decode

    text = decode(raw, max_decoded_bytes=4 * 1024 * 1024) if isinstance(raw, bytes) else raw
    parsed = json.loads(text or "")
    if not isinstance(parsed, dict):
        raise ValueError("usage route hold snapshot is not an object")
    return RouteHold.model_validate(parsed)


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

    def can_admit_routes(
        self,
        owner: str,
        routes: Sequence[str],
        store: UsageSnapshotStore | None,
        now: float,
        *,
        recoverable: Mapping[str, float] | None = None,
        clear_recoverable: bool = True,
        clear_evidence: Mapping[str, float] | None = None,
        quota_bypass_deadlines: Mapping[str, float] | None = None,
        quota_bypass_validator: Callable[[str, float], bool] | None = None,
    ) -> bool:
        """Read-only check confirming every route is clear, due for probe, or recoverable."""
        unique_routes = list(dict.fromkeys(routes))
        if not unique_routes:
            return True
        recovery_map = recoverable or {}
        active_bypasses = frozenset(
            route
            for route, deadline in (quota_bypass_deadlines or {}).items()
            if now < deadline
            and (quota_bypass_validator is None or quota_bypass_validator(route, now))
        )
        if store is None:
            with self._lock:
                owner_holds = self._holds.get(owner, {})
                return all(
                    _plan_route_admission(
                        owner_holds.get(route),
                        route,
                        now,
                        recovery_map,
                        clear_recoverable=clear_recoverable,
                        clear_evidence=clear_evidence,
                        quota_bypasses=active_bypasses,
                    )[0]
                    != "blocked"
                    for route in unique_routes
                )
        key_by_route = {route: _route_storage_key(route) for route in unique_routes}
        route_by_key = {key: route for route, key in key_by_route.items()}
        existing_by_route: dict[str, RouteHold] = {}
        try:
            read_session = getattr(store, "_read_session", None)
            if callable(read_session):
                from sqlalchemy import LargeBinary, select, type_coerce

                from omnigent.db.db_models import SqlPreference, current_workspace_id

                with cast("Any", read_session)()("check_usage_routes") as session:
                    rows = session.execute(
                        select(
                            SqlPreference.key,
                            type_coerce(SqlPreference.value, LargeBinary),
                        ).where(
                            SqlPreference.workspace_id == current_workspace_id(),
                            SqlPreference.user_id == owner,
                            SqlPreference.key.in_(tuple(key_by_route.values())),
                        )
                    ).all()
                for key, raw in rows:
                    route = route_by_key.get(key)
                    if route is not None:
                        existing_by_route[route] = _decode_route_hold_row(raw)
            else:
                rows_map = store.read(owner, prefix=_PREFIX)
                for route, key in key_by_route.items():
                    payload = rows_map.get(key)
                    if payload is not None:
                        existing_by_route[route] = RouteHold.model_validate(payload)
        except Exception:
            _logger.warning("Could not read usage route holds for admission check", exc_info=True)
            return False
        return all(
            _plan_route_admission(
                existing_by_route.get(route),
                route,
                now,
                recovery_map,
                clear_recoverable=clear_recoverable,
                clear_evidence=clear_evidence,
                quota_bypasses=active_bypasses,
            )[0]
            != "blocked"
            for route in unique_routes
        )

    def admit_routes(
        self,
        owner: str,
        routes: Sequence[str],
        store: UsageSnapshotStore | None,
        now: float,
        *,
        recoverable: Mapping[str, float] | None = None,
        cancel_event: threading.Event | None = None,
        recovery_deadlines: Mapping[str, float] | None = None,
        clear_recoverable: bool = True,
        clear_evidence: Mapping[str, float] | None = None,
        quota_bypass_deadlines: Mapping[str, float] | None = None,
        quota_bypass_validator: Callable[[str, float], bool] | None = None,
    ) -> RouteAdmission:
        """Admit all routes atomically, returning 'committed' when holds changed."""
        unique_routes = list(dict.fromkeys(routes))
        if not unique_routes:
            return "admitted"
        recovery_map = recoverable or {}

        def current_evidence() -> Mapping[str, float]:
            # A transaction may have waited for another replica's row lock.
            if not recovery_map or recovery_deadlines is None:
                return recovery_map
            checked_at = max(now, time.time())
            return {
                route: observed
                for route, observed in recovery_map.items()
                if checked_at <= recovery_deadlines.get(route, 0.0)
            }

        def current_quota_bypasses() -> frozenset[str]:
            # Re-check ready observation expiry and revocation after any lock wait.
            if not quota_bypass_deadlines:
                return frozenset()
            checked_at = max(now, time.time())
            return frozenset(
                route
                for route, deadline in quota_bypass_deadlines.items()
                if checked_at < deadline
                and (quota_bypass_validator is None or quota_bypass_validator(route, checked_at))
            )

        key_by_route = {route: _route_storage_key(route) for route in unique_routes}
        ordered_routes = sorted(unique_routes, key=lambda route: key_by_route[route])
        ordered_keys = tuple(key_by_route[route] for route in ordered_routes)
        route_by_key = {key: route for route, key in key_by_route.items()}

        with self._lock:
            owner_holds = self._holds.setdefault(owner, {})
            if store is None:
                planned: list[tuple[str, RouteHold]] = []
                for route in ordered_routes:
                    action, target = _plan_route_admission(
                        owner_holds.get(route),
                        route,
                        now,
                        current_evidence(),
                        clear_recoverable=clear_recoverable,
                        clear_evidence=clear_evidence,
                        quota_bypasses=current_quota_bypasses(),
                    )
                    if action == "blocked":
                        return "blocked"
                    if action == "write" and target is not None:
                        planned.append((route, target))
                if cancel_event is not None and cancel_event.is_set():
                    return "blocked"
                for route, target in planned:
                    owner_holds[route] = target
                return "committed" if planned else "admitted"

            write_session = getattr(store, "_write_session", None)
            if callable(write_session):
                from sqlalchemy import LargeBinary, select, type_coerce

                from omnigent.db.db_models import SqlPreference, current_workspace_id
                from omnigent.db.utils import run_write_transaction

                def apply(
                    session,
                ) -> tuple[RouteAdmission, dict[str, RouteHold]]:
                    rows = session.execute(
                        select(
                            SqlPreference.key,
                            type_coerce(SqlPreference.value, LargeBinary),
                        )
                        .where(
                            SqlPreference.workspace_id == current_workspace_id(),
                            SqlPreference.user_id == owner,
                            SqlPreference.key.in_(ordered_keys),
                        )
                        .order_by(SqlPreference.key)
                        .with_for_update()
                    ).all()
                    existing_by_route: dict[str, RouteHold] = {}
                    for key, raw in rows:
                        route = route_by_key.get(key)
                        if route is not None:
                            existing_by_route[route] = _decode_route_hold_row(raw)
                    planned_writes: list[tuple[str, RouteHold]] = []
                    for route in ordered_routes:
                        action, target = _plan_route_admission(
                            existing_by_route.get(route),
                            route,
                            now,
                            current_evidence(),
                            clear_recoverable=clear_recoverable,
                            clear_evidence=clear_evidence,
                            quota_bypasses=current_quota_bypasses(),
                        )
                        if action == "blocked":
                            return "blocked", existing_by_route
                        if action == "write" and target is not None:
                            planned_writes.append((route, target))
                    if cancel_event is not None and cancel_event.is_set():
                        return "blocked", existing_by_route
                    final_by_route = dict(existing_by_route)
                    for route, target in planned_writes:
                        store.write_in_session(
                            session, owner, key_by_route[route], target.model_dump()
                        )
                        final_by_route[route] = target
                    return ("committed" if planned_writes else "admitted"), final_by_route

                try:
                    outcome, final_by_route = run_write_transaction(
                        cast("Any", write_session)(), "admit_usage_routes", apply
                    )
                except Exception:
                    _logger.warning("Could not commit atomic usage route admission", exc_info=True)
                    return "blocked"
                expired = self._expired.get(owner, {})
                for route in ordered_routes:
                    updated = final_by_route.get(route)
                    if updated is None:
                        owner_holds.pop(route, None)
                    else:
                        owner_holds[route] = updated
                    if outcome != "blocked":
                        expired.pop(key_by_route[route], None)
                return outcome

            # Fallback for custom mock stores without SQLAlchemy session hooks.
            if not self.can_admit_routes(
                owner,
                ordered_routes,
                store,
                now,
                recoverable=recovery_map,
                clear_recoverable=clear_recoverable,
                clear_evidence=clear_evidence,
                quota_bypass_deadlines=quota_bypass_deadlines,
                quota_bypass_validator=quota_bypass_validator,
            ):
                return "blocked"
            prior_db: dict[str, dict | None] = {}
            prior_mem: dict[str, RouteHold | None] = {}
            written: list[str] = []
            try:
                rows_map = store.read(owner, prefix=_PREFIX)
                planned_fallback: list[tuple[str, RouteHold]] = []
                for route in ordered_routes:
                    key = key_by_route[route]
                    raw_payload = rows_map.get(key)
                    existing = (
                        RouteHold.model_validate(raw_payload) if raw_payload is not None else None
                    )
                    action, target = _plan_route_admission(
                        existing,
                        route,
                        now,
                        current_evidence(),
                        clear_recoverable=clear_recoverable,
                        clear_evidence=clear_evidence,
                        quota_bypasses=current_quota_bypasses(),
                    )
                    if action == "blocked":
                        return "blocked"
                    if action == "write" and target is not None:
                        prior_db[route] = raw_payload
                        prior_mem[route] = owner_holds.get(route)
                        planned_fallback.append((route, target))
                if cancel_event is not None and cancel_event.is_set():
                    return "blocked"
                for route, target in planned_fallback:
                    store.write(owner, key_by_route[route], target.model_dump())
                    written.append(route)
                    owner_holds[route] = target
                return "committed" if written else "admitted"
            except Exception:
                _logger.warning("Could not persist usage route admission", exc_info=True)
                for route in reversed(written):
                    prev_payload = prior_db.get(route)
                    try:
                        if prev_payload is None:
                            store.delete(owner, key_by_route[route])
                        else:
                            store.write(owner, key_by_route[route], prev_payload)
                    except Exception:
                        _logger.warning("Could not restore route hold %s", route, exc_info=True)
                    prev_hold = prior_mem.get(route)
                    if prev_hold is None:
                        owner_holds.pop(route, None)
                    else:
                        owner_holds[route] = prev_hold
                return "blocked"
