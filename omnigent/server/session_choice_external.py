"""Configured external admission and temporary, host-scoped refusal exclusions."""

from __future__ import annotations

import json
import math
import re
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Annotated

from cachetools import TTLCache
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictStr
from pydantic.alias_generators import to_camel

from omnigent.models.model_reference import ProviderGroups
from omnigent.usage.contract import (
    POOL_ADMISSION_CLOCK_SKEW_SECONDS,
    POOL_ADMISSION_MAX_AGE_SECONDS,
    PoolAdmissionObservation,
)

if TYPE_CHECKING:
    from omnigent.server.session_choice import ChoiceRequest, FloorOff, SessionChoice
    from omnigent.usage.contract import UsageAccountView


HeaderToken = Annotated[StrictStr, Field(min_length=1, max_length=128, pattern=r"^[\w.-]+$")]


class PoolAdmissionState:
    """Short-lived observations indexed by authenticated owner and routing host."""

    def __init__(
        self,
        on_record: (
            Callable[[str, tuple[PoolAdmissionObservation, ...], float], None] | None
        ) = None,
    ) -> None:
        self._lock = threading.RLock()
        self._on_record = on_record
        self._observations: TTLCache[tuple[str, str], dict[str, PoolAdmissionObservation]] = (
            TTLCache(
                maxsize=4096,
                ttl=POOL_ADMISSION_MAX_AGE_SECONDS + POOL_ADMISSION_CLOCK_SKEW_SECONDS,
            )
        )

    def record(
        self, owner: str, observations: tuple[PoolAdmissionObservation, ...], now: float
    ) -> None:
        accepted: list[PoolAdmissionObservation] = []
        with self._lock:
            for observation in observations:
                if observation.observed_at.timestamp() + POOL_ADMISSION_MAX_AGE_SECONDS <= now:
                    continue
                key = (owner, observation.host)
                by_pool = self._observations.get(key, {})
                current = by_pool.get(observation.pool)
                if current is None or observation.observed_at > current.observed_at:
                    # Keep the latest ready observation until older unavailable reports age out.
                    self._observations[key] = {**by_pool, observation.pool: observation}
                    accepted.append(observation)
                elif (
                    observation.observed_at == current.observed_at
                    and observation.admission == current.admission == "unavailable"
                    and current.reason is not None
                    and observation.reason != current.reason
                ):
                    # Keep the accepted timing and cache expiry. Only the reason is ambiguous.
                    by_pool[observation.pool] = current.model_copy(update={"reason": None})
        if accepted and self._on_record is not None:
            self._on_record(owner, tuple(accepted), now)

    def active(
        self, owner: str, now: float, *, host: str | None = None
    ) -> list[PoolAdmissionObservation]:
        with self._lock:
            if host is None:
                matches = [
                    observation
                    for (report_owner, _), reports in list(self._observations.items())
                    if report_owner == owner
                    for observation in reports.values()
                ]
            else:
                matches = list(self._observations.get((owner, host), {}).values())
        return [
            observation for observation in matches if observation.valid_until.timestamp() > now
        ]

    def payload(self, owner: str, now: float, *, host: str | None = None) -> list[dict]:
        rows: list[dict] = []
        for observation in sorted(
            self.active(owner, now, host=host), key=lambda item: (item.host, item.pool)
        ):
            # Ready admission supersedes exhaustion; ignore any stale reason.
            sanitized = (
                observation.model_copy(update={"reason": None})
                if observation.admission == "ready" and observation.reason is not None
                else observation
            )
            rows.append(sanitized.model_dump(mode="json", by_alias=True))
        return rows


class ExternalAdmission(BaseModel):
    model_config = ConfigDict(extra="forbid", alias_generator=to_camel, frozen=True)

    host: Annotated[StrictStr, Field(min_length=1)]
    agent: Annotated[StrictStr, Field(min_length=1)]
    admitted_by_router: StrictBool = False
    refusal_prefix: HeaderToken | None = None
    exhaustion_code: HeaderToken | None = None
    default_exclusion_seconds: Annotated[float, Field(strict=True, gt=0, allow_inf_nan=False)] = (
        600
    )
    route_tiles: tuple[Annotated[StrictStr, Field(min_length=1)], ...] = ()


def external_admission_for(
    settings: SessionChoice, host: str | None, agent: str | None
) -> ExternalAdmission | None:
    return next(
        (
            rule
            for rule in settings.external_admission
            if rule.admitted_by_router and rule.host == host and rule.agent == agent
        ),
        None,
    )


_HTTP_FAILURE = re.compile(
    r"^(?:(?:ERROR: )?unexpected status \d{3}(?: [A-Za-z][A-Za-z ]*)?: |"
    r"API Error: \d{3}\s*:?\s*)(.*)$",
    re.DOTALL,
)
_RELAY_MARKER = re.compile(
    r"^\[[\w.-]{1,128}-refused:[\w.-]{1,128} clears_at=([^\s\]]{1,64})\]",
    re.ASCII,
)


def provider_failure_body(message: str) -> str | None:
    """Unwrap a provider error message before matching anchored refusal forms."""
    body = message.removeprefix("stream error: ")
    wrapped = _HTTP_FAILURE.fullmatch(body)
    if wrapped:
        body = wrapped[1]
    if body.startswith("{"):
        if len(body) > 16_384:
            return None
        try:
            payload, end = json.JSONDecoder().raw_decode(body)
        except (ValueError, RecursionError):
            return None
        # Codex's HTTP diagnostic appends its URL after the upstream JSON body.
        if body[end:] and not body[end:].startswith(", url: "):
            return None
        if not isinstance(payload, dict):
            return None
        error = payload.get("error", payload)
        if not isinstance(error, dict) or not isinstance(error.get("message"), str):
            return None
        body = error["message"]
    return body


def relay_reset_at(message: str, now: float) -> float | None:
    body = provider_failure_body(message)
    marker = _RELAY_MARKER.match(body) if body is not None else None
    if marker is None:
        return None
    try:
        parsed = datetime.fromisoformat(marker[1].replace("Z", "+00:00"))
        until = parsed.timestamp() if parsed.tzinfo is not None else now
    except (ValueError, OverflowError):
        return None
    return until if 0 < until - now <= 366 * 86400 else None


def refusal_until(message: str, rule: ExternalAdmission, now: float) -> float | None:
    """Read a header at the failure/body start, never a substring of diagnostic prose."""
    if not rule.refusal_prefix or not rule.exhaustion_code:
        return None
    body = provider_failure_body(message)
    prefix = f"[{rule.refusal_prefix}:{rule.exhaustion_code} clears_at="
    if body is None or not body.startswith(prefix):
        return None
    timestamp, closing, _ = body[len(prefix) :].partition("]")
    if not closing:
        return None
    if timestamp == "-":
        until = now + rule.default_exclusion_seconds
    else:
        try:
            parsed = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                return None
            until = parsed.timestamp()
        except (ValueError, OverflowError):
            return None
    return until if math.isfinite(until) and until > now else None


TileStates = tuple[tuple[str, str], ...]
Scope = tuple[str, str, str]


def route_states(
    rule: ExternalAdmission,
    settings: SessionChoice,
    readings: Mapping[str, UsageAccountView],
    floors: Mapping[str, FloorOff],
    now: float,
    groups: ProviderGroups,
) -> TileStates:
    from omnigent.models.model_reference import canonical_pool, canonical_pool_values
    from omnigent.server.session_choice import TileLimits, tile_line

    readings = canonical_pool_values(readings, groups)
    limits = canonical_pool_values(settings.limits, groups)
    floors = canonical_pool_values(floors, groups)
    return tuple(
        (
            tile,
            tile_line(
                limits.get(tile, TileLimits()), readings.get(tile), floors.get(tile), now
            ).state,
        )
        for tile in sorted({canonical_pool(tile, groups) for tile in rule.route_tiles})
    )


@dataclass(frozen=True)
class ExternalRefusal:
    scope: Scope
    rule: ExternalAdmission
    until: float
    states: TileStates | None


@dataclass
class ExternalAdmissionState:
    exclusions: dict[Scope, ExternalRefusal] = field(default_factory=dict)
    pending: dict[tuple[str, str], ExternalRefusal] = field(default_factory=dict)
    terminal_statuses: TTLCache[tuple[str, str], str] = field(
        default_factory=lambda: TTLCache(maxsize=4096, ttl=600)
    )
    terminal_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def terminal_status(self, key: tuple[str, str], status: str | None = None) -> str | None:
        with self.terminal_lock:
            if status is not None:
                self.terminal_statuses.setdefault(key, status)
            return self.terminal_statuses.get(key)

    def prune(self, now: float) -> None:
        with self.terminal_lock:
            self.terminal_statuses.expire()
        self.exclusions = {key: item for key, item in self.exclusions.items() if item.until > now}
        self.pending = {key: item for key, item in self.pending.items() if item.until > now}

    def active(
        self,
        settings: SessionChoice,
        request: ChoiceRequest,
        readings: Mapping[str, UsageAccountView] | None,
        floors: Mapping[str, FloorOff] | None,
        now: float,
        *,
        saved_settings: SessionChoice | None = None,
        prune: bool = True,
    ) -> dict[str, float]:
        if prune:
            self.prune(now)
        result = {}
        for scope, item in tuple(self.exclusions.items()):
            if item.until <= now:
                continue
            owner, host, agent = scope
            if (owner, host) != (request.owner, request.host):
                continue
            live = saved_settings if request.preview else settings
            if live is None:
                # Without saved settings, a draft cannot prove recovery.
                result[agent] = item.until
                continue
            rule = external_admission_for(live, host, agent)
            if rule is None or rule != item.rule:
                if not request.preview:
                    self.exclusions.pop(scope, None)
                continue
            if readings is not None and floors is not None:
                states = route_states(rule, live, readings, floors, now, request.provider_groups)
                if item.states is not None and states != item.states:
                    if not request.preview:
                        self.exclusions.pop(scope, None)
                    continue
                if item.states is None and not request.preview:
                    # Establish a baseline after a failed read, rather than claiming recovery.
                    self.exclusions[scope] = ExternalRefusal(scope, rule, item.until, states)
            result[agent] = item.until
        return result
