"""Typed personal and project attention settings and their defaults."""

import logging
import math
import time
from datetime import UTC, datetime
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from omnigent.server.scheduled.rrule import (
    RRuleSearchError,
    RRuleValidationError,
    get_next_fire_time,
    validate_rrule,
)
from omnigent.util.uuid import InvalidUuidError, uuid_to_bytes

_logger = logging.getLogger(__name__)

DigestReason = Literal[
    "starred", "watched", "stalled", "overdue", "waiting_on_me", "closed", "stuck"
]

DIGEST_RUNTIME_FIELDS = frozenset(
    {"last_run_at", "next_run_at", "schedule_anchor_at", "partial_cutoffs", "updated_actor"}
)

_MAX_DST_MONOTONIC_STEPS = 64


class _Settings(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


def _timezone(value: str) -> str:
    try:
        ZoneInfo(value)
    except (ValueError, ZoneInfoNotFoundError):
        raise ValueError("Expected an IANA timezone") from None
    return value


def _validate_partial_cutoffs(value: dict[str, float | None]) -> dict[str, float | None]:
    if len(value) > 64:
        raise ValueError("partial_cutoffs supports at most 64 sources")
    cleaned: dict[str, float | None] = {}
    for source_id, cutoff in value.items():
        if not isinstance(source_id, str) or not 1 <= len(source_id) <= 64:
            raise ValueError("partial_cutoffs keys must be 1..64 characters")
        if cutoff is not None:
            if isinstance(cutoff, bool) or not isinstance(cutoff, (int, float)):
                raise ValueError("partial_cutoffs values must be non-negative numbers or null")
            fval = float(cutoff)
            if not math.isfinite(fval) or fval < 0:
                raise ValueError("partial_cutoffs values must be non-negative finite numbers")
            cleaned[source_id] = fval
        else:
            cleaned[source_id] = None
    return cleaned


class AutoWatch(_Settings):
    created: bool = True
    dispatched: bool = True
    replied: bool = True


class QuietHours(_Settings):
    enabled: bool = False
    start: str = Field(default="22:00", pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")
    end: str = Field(default="08:00", pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")


class StoredDigestSchedule(_Settings):
    rrule: str = Field(min_length=1, max_length=1000)
    timezone: str = "UTC"

    @field_validator("timezone")
    @classmethod
    def zone(cls, value: str) -> str:
        return _timezone(value)


class DigestSchedule(StoredDigestSchedule):
    @model_validator(mode="after")
    def valid_rrule(self) -> "DigestSchedule":
        try:
            validate_rrule(
                self.rrule,
                ZoneInfo(self.timezone),
                session_mode="continue",
                allow_single_fire=True,
            )
        except RRuleValidationError as exc:
            raise ValueError(str(exc)) from None
        return self


class DigestScope(_Settings):
    projects: list[str] = Field(default_factory=list, max_length=100)
    sources: list[str] = Field(default_factory=list, max_length=64)


class StoredDigestSettings(_Settings):
    """Lenient stored shape for reading legacy digests without hiding or losing them."""

    id: str = Field(min_length=1, max_length=128)
    name: str = Field(min_length=1, max_length=200)
    schedule: StoredDigestSchedule
    include: list[DigestReason] = Field(default_factory=list, max_length=7)
    scope: DigestScope = Field(default_factory=DigestScope)
    target: str = Field(pattern=r"^(?:user|coordinator:[^/]+|session:[^/]+)$", max_length=160)
    session_kind: Literal["all", "root", "child"] = "all"
    unseen_only: bool = True
    skip_empty: bool = True
    max_items: int = Field(default=30, ge=1, le=200)
    paused: bool = False
    last_run_at: float | None = Field(default=None, ge=0)
    next_run_at: float | None = Field(default=None, ge=0)
    schedule_anchor_at: float | None = Field(default=None, ge=0)
    partial_cutoffs: dict[str, float | None] = Field(default_factory=dict)
    updated_actor: str | None = Field(default=None, max_length=256)

    @field_validator("include")
    @classmethod
    def dedupe_include(cls, values: list[DigestReason]) -> list[DigestReason]:
        return list(dict.fromkeys(values))

    @field_validator("partial_cutoffs")
    @classmethod
    def valid_partial_cutoffs(cls, value: dict[str, float | None]) -> dict[str, float | None]:
        return _validate_partial_cutoffs(value)


class DigestSettings(_Settings):
    id: str = Field(min_length=1, max_length=128)
    name: str = Field(min_length=1, max_length=200)
    schedule: DigestSchedule
    include: list[DigestReason] = Field(min_length=1, max_length=7)
    scope: DigestScope = Field(default_factory=DigestScope)
    target: str = Field(pattern=r"^(?:user|coordinator:[^/]+|session:[^/]+)$", max_length=160)
    session_kind: Literal["all", "root", "child"] = "all"
    unseen_only: bool = True
    skip_empty: bool = True
    max_items: int = Field(default=30, ge=1, le=200)
    paused: bool = False
    last_run_at: float | None = Field(default=None, ge=0)
    next_run_at: float | None = Field(default=None, ge=0)
    schedule_anchor_at: float | None = Field(default=None, ge=0)
    partial_cutoffs: dict[str, float | None] = Field(default_factory=dict)
    updated_actor: str | None = Field(default=None, max_length=256)

    @field_validator("include")
    @classmethod
    def unique_include(cls, values: list[DigestReason]) -> list[DigestReason]:
        if len(set(values)) != len(values):
            raise ValueError("Digest include entries must be unique")
        return values

    @field_validator("target")
    @classmethod
    def valid_target(cls, value: str) -> str:
        if value == "user":
            return value
        prefix, _, raw_id = value.partition(":")
        try:
            normalized = uuid_to_bytes(raw_id).hex()
        except InvalidUuidError:
            raise ValueError(f"Digest {prefix} target must be a valid UUID") from None
        return f"{prefix}:{normalized}"

    @field_validator("partial_cutoffs")
    @classmethod
    def valid_partial_cutoffs(cls, value: dict[str, float | None]) -> dict[str, float | None]:
        return _validate_partial_cutoffs(value)


class StoredPersonalAttentionSettings(_Settings):
    timezone: str = "UTC"
    auto_watch: AutoWatch = Field(default_factory=AutoWatch)
    window_minutes: int = Field(default=30, ge=1, le=60)
    wake_cap_hour: int = Field(default=2, ge=1, le=60)
    wake_cap_day: int = Field(default=20, ge=1, le=1440)
    quiet_hours: QuietHours = Field(default_factory=QuietHours)
    digests: list[StoredDigestSettings] = Field(default_factory=list, max_length=20)

    @field_validator("timezone")
    @classmethod
    def zone(cls, value: str) -> str:
        return _timezone(value)

    @field_validator("digests")
    @classmethod
    def unique_digest_ids(cls, digests: list[StoredDigestSettings]) -> list[StoredDigestSettings]:
        if len({digest.id for digest in digests}) != len(digests):
            raise ValueError("Digest IDs must be unique")
        return digests


class PersonalAttentionSettings(_Settings):
    timezone: str = "UTC"
    auto_watch: AutoWatch = Field(default_factory=AutoWatch)
    window_minutes: int = Field(default=30, ge=1, le=60)
    wake_cap_hour: int = Field(default=2, ge=1, le=60)
    wake_cap_day: int = Field(default=20, ge=1, le=1440)
    quiet_hours: QuietHours = Field(default_factory=QuietHours)
    digests: list[DigestSettings] = Field(default_factory=list, max_length=20)

    @field_validator("timezone")
    @classmethod
    def zone(cls, value: str) -> str:
        return _timezone(value)

    @field_validator("digests")
    @classmethod
    def unique_digest_ids(cls, digests: list[DigestSettings]) -> list[DigestSettings]:
        if len({digest.id for digest in digests}) != len(digests):
            raise ValueError("Digest IDs must be unique")
        return digests


def digest_config_snapshot(digest: DigestSettings | StoredDigestSettings) -> dict[str, Any]:
    """Return user-controlled digest fields for optimistic concurrency checks."""
    return digest.model_dump(exclude=set(DIGEST_RUNTIME_FIELDS))


def personal_delivery_snapshot(
    personal: PersonalAttentionSettings | StoredPersonalAttentionSettings,
) -> dict[str, Any]:
    """Return personal delivery settings used for quiet hours and wake windowing."""
    return {
        "timezone": personal.timezone,
        "quiet_hours": personal.quiet_hours.model_dump(),
        "window_minutes": personal.window_minutes,
    }


def normalize_stored_attention(value: Any) -> Any:
    """Keep the first legacy definition per digest and deduplicate repeated include entries."""
    if not isinstance(value, dict) or not isinstance(value.get("digests"), list):
        return value
    digests = []
    seen: set[str] = set()
    for digest in value["digests"]:
        if not isinstance(digest, dict):
            digests.append(digest)
            continue
        identifier = digest.get("id")
        if isinstance(identifier, str):
            if identifier in seen:
                continue
            seen.add(identifier)
        raw_include = digest.get("include")
        if isinstance(raw_include, list):
            deduped: list[Any] = []
            seen_inc: set[Any] = set()
            for entry in raw_include:
                if isinstance(entry, str):
                    if entry in seen_inc:
                        continue
                    seen_inc.add(entry)
                deduped.append(entry)
            if len(deduped) != len(raw_include):
                digest = {**digest, "include": deduped}
        digests.append(digest)
    return {**value, "digests": digests}


def parse_stored_attention(value: Any) -> StoredPersonalAttentionSettings:
    """Parse stored attention preferences leniently so legacy digests stay readable/repairable."""
    return StoredPersonalAttentionSettings.model_validate(normalize_stored_attention(value or {}))


def parse_runnable_attention(value: Any) -> PersonalAttentionSettings:
    """Parse stored attention preferences, isolating any single unarmable legacy digest."""
    stored = parse_stored_attention(value)
    runnable: list[DigestSettings] = []
    for raw_digest in stored.digests:
        try:
            runnable.append(DigestSettings.model_validate(raw_digest.model_dump()))
        except ValidationError:
            _logger.debug(
                "Skipping unarmable stored digest id=%s during discovery",
                raw_digest.id,
            )
    return PersonalAttentionSettings.model_construct(
        timezone=stored.timezone,
        auto_watch=stored.auto_watch,
        window_minutes=stored.window_minutes,
        wake_cap_hour=stored.wake_cap_hour,
        wake_cap_day=stored.wake_cap_day,
        quiet_hours=stored.quiet_hours,
        digests=runnable,
    )


def compute_next_digest_run(
    schedule: DigestSchedule,
    *,
    after: float,
    anchor: float | None = None,
    raise_on_search_error: bool = False,
) -> float | None:
    """Return the next UTC epoch timestamp strictly after ``after`` for ``schedule``.

    Preserves recurrence phase and ``COUNT`` semantics via ``anchor`` and guarantees
    strict UTC monotonicity across DST fall-back folds.
    """
    try:
        tz = ZoneInfo(schedule.timezone)
        effective_anchor = anchor if (anchor is not None and anchor <= after) else None
        anchor_dt = (
            datetime.fromtimestamp(effective_anchor, UTC) if effective_anchor is not None else None
        )
        cursor = datetime.fromtimestamp(after, UTC)
        for _ in range(_MAX_DST_MONOTONIC_STEPS):
            nxt = get_next_fire_time(schedule.rrule, cursor, tz, anchor=anchor_dt)
            if nxt is None:
                return None
            nxt_ts = nxt.timestamp()
            if nxt_ts > after:
                return nxt_ts
            # During DST fall-back, dateutil compares local wall time (fold=0) against
            # fold=1 and can yield an earlier UTC instant; step past that local wall slot.
            cursor = nxt
    except RRuleSearchError:
        if raise_on_search_error:
            raise
        return None
    except (RRuleValidationError, ValueError, ZoneInfoNotFoundError):
        return None
    if raise_on_search_error:
        raise RRuleSearchError("Could not advance past DST transition within step bound")
    return None


def preserve_one_digest_run_state(
    digest: DigestSettings,
    prior: DigestSettings | StoredDigestSettings | None,
    actor: str,
    *,
    now: float,
) -> None:
    """Stamp server-owned runtime fields on one newly submitted digest."""
    prior_valid = False
    if prior is not None:
        if isinstance(prior, DigestSettings):
            prior_valid = True
        else:
            try:
                DigestSettings.model_validate(prior.model_dump())
                prior_valid = True
            except ValidationError:
                prior_valid = False

    unchanged = (
        prior_valid
        and prior is not None
        and digest_config_snapshot(digest) == digest_config_snapshot(prior)
    )
    digest.last_run_at = prior.last_run_at if prior is not None else None
    if (
        prior is not None
        and digest.unseen_only
        and prior.scope == digest.scope
        and list(prior.include) == list(digest.include)
        and prior.session_kind == digest.session_kind
    ):
        digest.partial_cutoffs = dict(prior.partial_cutoffs)
    else:
        digest.partial_cutoffs = {}

    same_schedule = (
        prior_valid
        and prior is not None
        and prior.schedule.model_dump() == digest.schedule.model_dump()
    )
    resumed = prior is not None and prior.paused and not digest.paused

    if same_schedule and prior is not None and prior.next_run_at is not None and not resumed:
        digest.next_run_at = prior.next_run_at
        digest.schedule_anchor_at = (
            prior.schedule_anchor_at if prior.schedule_anchor_at is not None else now
        )
    elif digest.paused:
        if same_schedule and prior is not None:
            digest.next_run_at = prior.next_run_at
            digest.schedule_anchor_at = (
                prior.schedule_anchor_at if prior.schedule_anchor_at is not None else now
            )
        else:
            digest.next_run_at = None
            digest.schedule_anchor_at = now
    else:
        anchor = (
            prior.schedule_anchor_at
            if (
                same_schedule
                and prior is not None
                and not resumed
                and prior.schedule_anchor_at is not None
            )
            else now
        )
        digest.schedule_anchor_at = anchor
        try:
            next_ts = compute_next_digest_run(
                digest.schedule, after=now, anchor=anchor, raise_on_search_error=True
            )
        except RRuleSearchError:
            # Search limit does not prove exhaustion; leave active for dispatcher retry.
            digest.next_run_at = None
        else:
            digest.next_run_at = next_ts
            if next_ts is None:
                digest.paused = True
    digest.updated_actor = prior.updated_actor if unchanged and prior is not None else actor


def preserve_digest_run_state(
    settings: PersonalAttentionSettings,
    previous: PersonalAttentionSettings | StoredPersonalAttentionSettings,
    actor: str,
    *,
    now: float | None = None,
) -> None:
    prior_by_id = {digest.id: digest for digest in previous.digests}
    ts = time.time() if now is None else float(now)
    for digest in settings.digests:
        preserve_one_digest_run_state(digest, prior_by_id.get(digest.id), actor, now=ts)


class ProjectAttentionSettings(_Settings):
    coordinator_session_id: str | None = Field(default=None, min_length=1, max_length=128)
    expected_default_hours: int = Field(default=24, ge=1, le=8760)
    stall_after_minutes: int = Field(default=120, ge=0, le=525600)
    max_nudges: int = Field(default=2, ge=0, le=100)
    close_gate: Literal["off", "remind", "block"] = "remind"
    done_unticked_nudge: bool = True
