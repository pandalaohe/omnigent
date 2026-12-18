"""Versioned usage reports and the read-side view contract."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Annotated, Any, Literal, NotRequired, TypedDict

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    HttpUrl,
    PrivateAttr,
    StrictBool,
    StrictFloat,
    StrictInt,
    computed_field,
    field_validator,
    model_serializer,
    model_validator,
)
from pydantic.alias_generators import to_camel

from omnigent.usage.prices import PriceEstimate
from omnigent.usage.value import Value

_Id = Annotated[
    str,
    Field(min_length=1, max_length=32, pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$"),
]
_MemberId = Annotated[
    str,
    Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$"),
]
_EndpointId = Annotated[str, Field(pattern=r"^ep-[0-9a-f]{12}$")]
_NonEmptyText = Annotated[str, Field(min_length=1, max_length=128)]
_ModelPrefix = Annotated[str, Field(min_length=1, max_length=64)]
_Number = Annotated[StrictFloat | StrictInt, Field(allow_inf_nan=False)]


class UsageWindow(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: _Id
    kind: Literal["session", "weekly", "weekly_model", "monthly", "daily", "term", "other"] = (
        "other"
    )
    label: str | None = Field(default=None, max_length=32)
    group: str | None = Field(default=None, max_length=32)
    percent_used: Annotated[_Number, Field(ge=0, le=100)] | None = None
    window_minutes: Annotated[StrictInt, Field(gt=0, le=2_628_000)] | None = None
    resets_at: Annotated[_Number, Field(gt=0)] | None = None
    used_value: Annotated[_Number, Field(ge=0)] | None = None
    limit_value: Annotated[_Number, Field(ge=0)] | None = None
    unit: str | None = Field(default=None, max_length=24)
    note: str | None = Field(default=None, max_length=64)
    models: Annotated[list[_ModelPrefix], Field(max_length=32)] | None = None

    @model_validator(mode="after")
    def has_measurement(self) -> UsageWindow:
        if self.percent_used is None and self.used_value is None:
            raise ValueError("a window needs percent_used or used_value")
        if self.limit_value is not None and self.used_value is None:
            raise ValueError("limit_value needs used_value")
        return self


class ActivityHour(BaseModel):
    model_config = ConfigDict(extra="ignore")

    hour: Annotated[StrictInt, Field(gt=0)]
    model: str | None = Field(default=None, max_length=128)
    requests: Annotated[StrictInt, Field(ge=0)] | None = None
    failed: Annotated[StrictInt, Field(ge=0)] | None = None
    reasons: dict[str, int] | None = None
    tokens: Annotated[StrictInt, Field(ge=0)] | None = None
    cost_usd: Annotated[_Number, Field(ge=0)] | None = None
    cost_basis: Literal["metered", "estimate"] = "metered"

    @model_validator(mode="after")
    def bounded_reasons(self) -> ActivityHour:
        if self.reasons is not None:
            if len(self.reasons) > 16 or any(len(name) > 64 for name in self.reasons):
                raise ValueError("reasons allows at most 16 names of at most 64 characters")
            if any(type(count) is not int or count < 0 for count in self.reasons.values()):
                raise ValueError("reason counts must be non-negative integers")
        return self


#: Channels a pool relation may name. ``usage`` rows are attributable tokens,
#: requests and cost; ``metered_cost``/``list_cost`` rows contribute money only;
#: ``quota`` names a destination that reports windows rather than hourly usage.
PoolChannel = Literal["usage", "metered_cost", "list_cost", "quota"]
POOL_CHANNELS: frozenset[str] = frozenset({"usage", "metered_cost", "list_cost", "quota"})
USAGE_POOL_CHANNEL = "usage"
MONETARY_POOL_CHANNELS: frozenset[str] = frozenset({"metered_cost", "list_cost"})
QUOTA_POOL_CHANNEL = "quota"

#: A pool identity is the exporter's namespace plus digest, never a label.
_PoolId = Annotated[
    str,
    Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$"),
]


class PoolRelationClaim(BaseModel):
    """Optional report-v2 metadata naming the pool one destination reports.

    The exporter owns ``pool_id`` (a namespace plus digest). Renaming or
    reordering a pool's labels does not change this value, so a stored relation
    stays valid. The claim names no new hourly key: a pool-specific destination
    keeps reporting its attributable rows under the existing activity
    ``account_id``.
    """

    model_config = ConfigDict(extra="ignore")

    parent_account_id: _Id
    pool_id: _PoolId
    channel: PoolChannel
    effective_from_hour: Annotated[StrictInt, Field(ge=0)]

    @model_validator(mode="after")
    def utc_hour_boundary(self) -> PoolRelationClaim:
        if self.effective_from_hour % 3600:
            raise ValueError("effective_from_hour must be a UTC hour boundary")
        return self


class ReportModel(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str
    input_per_million: Annotated[_Number, Field(ge=0)] | None = None
    output_per_million: Annotated[_Number, Field(ge=0)] | None = None
    input_cost_per_token: Annotated[_Number, Field(ge=0)] | None = None
    output_cost_per_token: Annotated[_Number, Field(ge=0)] | None = None
    cache_read_input_token_cost: Annotated[_Number, Field(ge=0)] | None = None
    cache_creation_input_token_cost: Annotated[_Number, Field(ge=0)] | None = None
    output_cost_per_image: Annotated[_Number, Field(ge=0)] | None = None
    input_cost_per_request: Annotated[_Number, Field(ge=0)] | None = None


class UsageBalance(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: _Id
    label: str | None = Field(default=None, max_length=32)
    group: str | None = Field(default=None, max_length=32)
    remaining: _Number
    unit: str = Field(min_length=1, max_length=24)
    usd_per_unit: Annotated[_Number, Field(gt=0)] | None = None
    note: str | None = Field(default=None, max_length=64)
    expires_at: Annotated[_Number, Field(gt=0)] | None = None


class AgentPart(BaseModel):
    """One agent's nullable measures within a whole-key report."""

    model_config = ConfigDict(extra="ignore")
    agent: str = Field(pattern=r"^[a-z0-9][a-z0-9._-]{0,31}$")
    uncached_input_tokens: Annotated[StrictInt, Field(ge=0)] | None = None
    cache_read_input_tokens: Annotated[StrictInt, Field(ge=0)] | None = None
    cache_creation_input_tokens: Annotated[StrictInt, Field(ge=0)] | None = None
    output_tokens: Annotated[StrictInt, Field(ge=0)] | None = None
    reasoning_tokens: Annotated[StrictInt, Field(ge=0)] | None = None
    tokens: Annotated[StrictInt, Field(ge=0)] | None = None
    requests: Annotated[StrictInt, Field(ge=0)] | None = None
    failed: Annotated[StrictInt, Field(ge=0)] | None = None
    cost_usd: Annotated[_Number, Field(ge=0)] | None = None

    def total(self) -> int | None:
        buckets = (
            self.uncached_input_tokens,
            self.cache_read_input_tokens,
            self.cache_creation_input_tokens,
            self.output_tokens,
        )
        return (
            sum(value for value in buckets if value is not None)
            if all(value is not None for value in buckets)
            else self.tokens
        )


class ActivityEntryV2(BaseModel):
    model_config = ConfigDict(extra="ignore")

    hour: Annotated[StrictInt, Field(gt=0)]
    model: str = Field(default="", max_length=128)
    host: str = Field(default="", max_length=64)
    uncached_input_tokens: Annotated[StrictInt, Field(ge=0)] | None = None
    cache_read_input_tokens: Annotated[StrictInt, Field(ge=0)] | None = None
    cache_creation_input_tokens: Annotated[StrictInt, Field(ge=0)] | None = None
    output_tokens: Annotated[StrictInt, Field(ge=0)] | None = None
    reasoning_tokens: Annotated[StrictInt, Field(ge=0)] | None = None
    tokens: Annotated[StrictInt, Field(ge=0)] | None = None
    requests: Annotated[StrictInt, Field(ge=0)] | None = None
    failed: Annotated[StrictInt, Field(ge=0)] | None = None
    reasons: dict[str, int] | None = None
    cost_usd: Annotated[_Number, Field(ge=0)] | None = None
    cost_basis: Literal["billed", "metered", "list", "estimate"] = "metered"
    coverage: Literal["complete", "partial"] = "complete"
    removed: bool = Field(default=False, strict=True)
    correction: bool = Field(default=False, strict=True)
    agents: list[AgentPart] | None = Field(default=None, max_length=32)

    @model_validator(mode="before")
    @classmethod
    def removal_names_only(cls, value: Any) -> Any:
        if isinstance(value, dict) and value.get("removed") is True:
            return {
                key: item
                for key, item in value.items()
                if key in {"hour", "model", "host", "cost_basis", "removed"}
            }
        return value

    @model_validator(mode="after")
    def validate_entry(self) -> ActivityEntryV2:
        ActivityHour(hour=self.hour, reasons=self.reasons)
        if self.agents and len({part.agent for part in self.agents}) != len(self.agents):
            raise ValueError("agent parts must have distinct names")
        if self.cost_basis == "estimate":
            self.cost_basis = "list"
        if not self.removed and self.coverage != "partial" and not self.has_figures():
            raise ValueError("an activity entry without figures requires coverage: partial")
        return self

    def has_figures(self) -> bool:
        figures = (
            self.uncached_input_tokens,
            self.cache_read_input_tokens,
            self.cache_creation_input_tokens,
            self.output_tokens,
            self.reasoning_tokens,
            self.tokens,
            self.requests,
            self.failed,
            self.cost_usd,
        )
        return any(value is not None for value in figures) or bool(self.reasons)

    def total(self) -> int | None:
        buckets = (
            self.uncached_input_tokens,
            self.cache_read_input_tokens,
            self.cache_creation_input_tokens,
            self.output_tokens,
        )
        if all(value is not None for value in buckets):
            return sum(value for value in buckets if value is not None)
        return self.tokens


class EntryOutcome(BaseModel):
    hour: int
    host: str
    model: str
    cost_basis: str
    reason: Literal["lower_reread", "partial_over_complete", "out_of_range", "agents_over_total"]


class WriteOutcome(BaseModel):
    applied: int = Field(default=0, ge=0)
    held: list[EntryOutcome] = Field(default_factory=list)
    skipped: list[EntryOutcome] = Field(default_factory=list)
    warnings: list[EntryOutcome] = Field(default_factory=list)
    older_sections: list[Literal["windows", "balances", "account_group", "route"]] = Field(
        default_factory=list
    )

    @model_serializer(mode="wrap")
    def serialize_outcome(self, handler):
        result = handler(self)
        if not self.warnings:
            result.pop("warnings", None)
        return result


class _ReportFields(BaseModel):
    model_config = ConfigDict(extra="ignore")

    observed_at: Annotated[_Number, Field(gt=0)]
    status: Literal["available", "unavailable", "archived"] = "available"
    fresh_until: Annotated[_Number, Field(gt=0)] | None = None
    polling_seconds: Annotated[StrictInt, Field(gt=0, le=86400)] | None = None
    pinned_window: _Id | None = None
    display_name: str | None = Field(default=None, max_length=64)
    plan: str | None = Field(default=None, max_length=64)
    band: str | None = Field(default=None, max_length=32)
    details_url: HttpUrl | None = None
    renews_at: Annotated[_Number, Field(gt=0)] | None = None
    product: str | None = None
    host_id: str | None = Field(default=None, max_length=128)
    models: Annotated[list[ReportModel] | None, Field(max_length=128)] = None

    def stored(self) -> dict[str, Any]:
        return self.model_dump(mode="json", exclude_none=True)


class UsageReport(_ReportFields):
    schema_version: Literal[1] = 1
    windows: Annotated[list[UsageWindow], Field(max_length=16)]
    activity: Annotated[list[ActivityHour] | None, Field(max_length=500)] = None

    @model_validator(mode="after")
    def window_ids_and_pin(self) -> UsageReport:
        ids = [window.id for window in self.windows]
        if len(set(ids)) != len(ids):
            raise ValueError("window ids must be unique")
        if self.pinned_window is not None and self.pinned_window not in ids:
            raise ValueError("pinned_window must name a reported window")
        return self


class QuotaSourceRejection(BaseModel):
    last_valid_at: Annotated[_Number, Field(gt=0)] | None = None
    reason: str | None = Field(
        default=None, min_length=1, max_length=128, pattern=r"^[^\x00-\x1f\x7f]+$"
    )


class QuotaLockoutRetirement(BaseModel):
    """The publication order of an explicit recovery for one account window."""

    account_id: _Id
    window_id: _Id
    published_at: Annotated[StrictFloat, Field(gt=0, allow_inf_nan=False)]


class GroupMember(BaseModel):
    """One member inside an account group declaration."""

    model_config = ConfigDict(extra="ignore")

    account_id: _Id | None = None
    inline_id: _MemberId | None = None
    label: str | None = Field(default=None, max_length=64)
    available: StrictBool | None = None
    available_at: Annotated[_Number, Field(gt=0)] | None = None
    windows: Annotated[list[UsageWindow], Field(max_length=4)] = Field(default_factory=list)
    advisory: str | None = Field(default=None, max_length=128)

    @property
    def member_id(self) -> str:
        """Return the member's unique identifier within its group."""
        identifier = self.account_id if self.account_id is not None else self.inline_id
        assert identifier is not None
        return identifier

    @model_validator(mode="after")
    def validate_member(self) -> GroupMember:
        if (self.account_id is None) == (self.inline_id is None):
            raise ValueError("a group member must set exactly one of account_id or inline_id")
        window_ids = [window.id for window in self.windows]
        if len(window_ids) != len(set(window_ids)):
            raise ValueError("member window ids must be unique")
        return self


class PoolScope(BaseModel):
    """Pool host-visibility scope: 'shared' across hosts or 'exclusive' to one host_id."""

    model_config = ConfigDict(
        extra="ignore",
        frozen=True,
        alias_generator=to_camel,
        populate_by_name=True,
    )

    mode: Literal["shared", "exclusive"]
    host_id: str | None = Field(default=None, min_length=1, max_length=128)

    @model_validator(mode="after")
    def validate_host_scope(self) -> PoolScope:
        if self.mode == "exclusive" and not self.host_id:
            raise ValueError("exclusive pool scope requires host_id")
        if self.mode == "shared" and self.host_id is not None:
            raise ValueError("shared pool scope must omit host_id")
        return self


class AccountGroupSection(BaseModel):
    """Optional report-v2 section declaring a router-managed account group."""

    model_config = ConfigDict(extra="ignore")

    bucket: _Id | None = None
    members: Annotated[list[GroupMember], Field(min_length=1, max_length=16)]
    pick: _MemberId | None = None
    hosts: Annotated[
        list[Annotated[str, Field(min_length=1, max_length=128)]], Field(max_length=64)
    ] = Field(default_factory=list)
    host_picks: dict[Annotated[str, Field(min_length=1, max_length=128)], _MemberId] = Field(
        default_factory=dict
    )
    scope: PoolScope | None = None

    @model_validator(mode="after")
    def validate_group(self) -> AccountGroupSection:
        member_ids = [member.member_id for member in self.members]
        if len(member_ids) != len(set(member_ids)):
            raise ValueError("duplicate member ids")
        if self.pick is not None and self.pick not in member_ids:
            raise ValueError("pick must name a listed member")
        if len(set(self.hosts)) != len(self.hosts):
            self.hosts = list(dict.fromkeys(self.hosts))
        for host_name, pick_id in self.host_picks.items():
            if pick_id not in member_ids:
                raise ValueError("host_picks must name listed members")
            if self.hosts and host_name not in self.hosts:
                raise ValueError("host_picks keys must be listed in hosts")
        return self


class RouteClaim(BaseModel):
    """Optional report-v2 claim binding launches on a route to an account or group."""

    model_config = ConfigDict(extra="ignore")

    product: str = Field(min_length=1, max_length=64)
    host_id: str | None = Field(default=None, min_length=1, max_length=128)
    host_ids: Annotated[
        list[Annotated[str, Field(min_length=1, max_length=128)]], Field(max_length=64)
    ] = Field(default_factory=list)
    endpoint: _EndpointId | None = None
    model_prefixes: Annotated[list[_NonEmptyText], Field(max_length=32)] = Field(
        default_factory=list
    )
    launcher: StrictBool = False
    models: Annotated[list[_NonEmptyText], Field(max_length=32)] = Field(default_factory=list)
    limit_codes: Annotated[
        list[Annotated[str, Field(min_length=1, max_length=64)]], Field(max_length=32)
    ] = Field(default_factory=list)
    default_hold_s: Annotated[_Number, Field(gt=0, le=31_622_400)] | None = None

    @model_validator(mode="after")
    def validate_claim(self) -> RouteClaim:
        if len(set(self.host_ids)) != len(self.host_ids):
            self.host_ids = list(dict.fromkeys(self.host_ids))
        if self.launcher and self.host_id is None and not self.host_ids:
            raise ValueError("launcher route claim requires host_id or host_ids")
        if len(set(self.model_prefixes)) != len(self.model_prefixes):
            self.model_prefixes = list(dict.fromkeys(self.model_prefixes))
        return self


POOL_ADMISSION_MAX_AGE_SECONDS = 900
POOL_ADMISSION_CLOCK_SKEW_SECONDS = 300

_PoolKey = Annotated[
    str,
    Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$"),
]
_AdmissionReason = Annotated[
    str,
    Field(min_length=1, max_length=64, pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$"),
]


class PoolAdmissionObservation(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, alias_generator=to_camel)

    host: Annotated[str, Field(min_length=1, max_length=128)]
    pool: _PoolKey
    admission: Literal["unavailable", "ready"]
    reason: _AdmissionReason | None = None
    observed_at: AwareDatetime
    valid_until: AwareDatetime
    retry_at: AwareDatetime | None

    @field_validator("observed_at", "valid_until", "retry_at", mode="before")
    @classmethod
    def require_iso_timestamp(cls, value: object) -> object:
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError("expected an ISO 8601 timestamp with a UTC offset")
        return datetime.fromisoformat(value)

    @model_validator(mode="after")
    def validate_observation_window(self) -> PoolAdmissionObservation:
        if (
            not timedelta()
            < self.valid_until - self.observed_at
            <= timedelta(seconds=POOL_ADMISSION_MAX_AGE_SECONDS)
        ):
            raise ValueError("observation must be valid for at most 15 minutes")
        return self


class PoolAdmissionReport(BaseModel):
    model_config = ConfigDict(extra="forbid", alias_generator=to_camel)

    schema_version: Literal[1]
    observations: Annotated[list[PoolAdmissionObservation], Field(min_length=1, max_length=128)]


class UsageReportV2(_ReportFields):
    schema_version: Literal[2]
    windows: Annotated[list[UsageWindow], Field(max_length=16)] = Field(default_factory=list)
    balances: Annotated[list[UsageBalance], Field(max_length=16)] = Field(default_factory=list)
    activity: Annotated[list[ActivityEntryV2] | None, Field(max_length=500)] = None
    source_type: Literal["subscription", "metered", "relay", "manual", "other"] | None = None
    source: str | None = Field(default=None, max_length=64)
    parent_account_id: _Id | None = None
    # Optional: an older reporter omits it, which never erases a stored relation.
    pool_relation: PoolRelationClaim | None = None
    account_group: AccountGroupSection | None = None
    route: RouteClaim | None = None
    quota_source_rejection: QuotaSourceRejection | None = None
    quota_lockout_retirement: QuotaLockoutRetirement | None = None
    pool_admission: PoolAdmissionReport | None = Field(default=None, exclude=True)

    @model_validator(mode="after")
    def validate_sections(self) -> UsageReportV2:
        rejection = self.quota_source_rejection
        if rejection is not None and (
            self.model_fields_set
            & {
                "windows",
                "balances",
                "activity",
                "pinned_window",
                "parent_account_id",
                "pool_relation",
                "account_group",
                "route",
            }
            or self.status != "available"
            or (rejection.last_valid_at is not None and rejection.last_valid_at > self.observed_at)
        ):
            raise ValueError("a quota source rejection must be a status-only report")
        if (
            self.parent_account_id is not None
            and self.pool_relation is not None
            and self.parent_account_id != self.pool_relation.parent_account_id
        ):
            raise ValueError("parent_account_id must match pool_relation.parent_account_id")
        for section in (self.windows, self.balances):
            ids = [item.id for item in section]
            if len(ids) != len(set(ids)):
                raise ValueError("section ids must be unique")
        if "windows" in self.model_fields_set and self.pinned_window is not None:
            if self.pinned_window not in {item.id for item in self.windows}:
                raise ValueError("pinned_window must name a reported window")
        retirement = self.quota_lockout_retirement
        if retirement is not None and (
            self.status != "available"
            or retirement.published_at < self.observed_at
            or not any(
                window.id == retirement.window_id
                and window.percent_used is not None
                and window.percent_used < 100
                for window in self.windows
            )
        ):
            raise ValueError("a quota lockout retirement requires an available measured recovery")
        return self


def parse_usage_report(payload: Any) -> UsageReport | UsageReportV2:
    if isinstance(payload, dict) and payload.get("schema_version") == 2:
        return UsageReportV2.model_validate(payload)
    return UsageReport.model_validate(payload)


class UsageWindowView(BaseModel):
    id: str
    kind: str
    label: str | None = None
    group: str | None = None
    percent_used: float | None = None
    remaining_pct: float | None = None
    window_minutes: int | None = None
    resets_at: float | None = None
    time_left_s: float | None = None
    elapsed_pct: float | None = None
    pace_pct: float | None = None
    state: str
    ahead_pts: float | None = None
    used_value: float | None = None
    limit_value: float | None = None
    unit: str | None = None
    note: str | None = None
    models: list[str] | None = None
    past_reset: bool = False
    _read_at: float | None = PrivateAttr(default=None)
    _is_fresh: bool | None = PrivateAttr(default=None)


class UsageHostView(BaseModel):
    host_id: str
    name: str
    read_at: float | None = None
    observed_at: float | None = None
    freshness: Literal["fresh", "old", "none"] | None = None
    windows: list[UsageWindowView] = Field(default_factory=list)


class UsagePeriodView(BaseModel):
    start: float
    days: float
    moved_from: float | None = None


class GroupMemberView(BaseModel):
    id: str
    kind: Literal["account", "inline"]
    label: str
    status: Literal["available", "exhausted", "held", "unread", "disabled"]
    is_pick: bool = False
    pick_disagrees: bool = False
    available_at: float | None = None
    state: str | None = None
    pace_pct: float | None = None
    deciding_window: str | None = None
    resets_at: float | None = None
    remaining_pct: float | None = None
    advisory: str | None = None
    windows: list[UsageWindowView] = Field(default_factory=list)


class GroupView(BaseModel):
    bucket: str | None = None
    total: int
    usable: int
    pick: str | None = None
    pick_source: Literal["router", "soonest_reset"] | None = None
    pick_disagrees: bool = False
    next_available_at: float | None = None
    declared_by: Literal["router", "user", "import"] = "router"
    source: str | None = None
    members: list[GroupMemberView] = Field(default_factory=list)


class RouteView(BaseModel):
    label: str | None = None
    source: Literal["router", "account", "passive", "none"] = "none"
    state: Literal["usable", "limited", "stopped", "unknown"] = "unknown"
    until: float | None = None


class UsageAccountView(BaseModel):
    id: str
    kind: Literal["native", "account"]
    display_name: str
    plan: str | None = None
    band: str | None = None
    product: str | None = None
    details_url: str | None = None
    renews_at: float | None = None
    state: str
    reason: str | None = None
    quota_source_rejection: QuotaSourceRejection | None = None
    deciding_window: str | None = None
    pace_pct: float | None = None
    read_at: float | None = None
    age_s: float | None = None
    freshness: Literal["fresh", "old", "none"]
    mark: dict[str, Any] | None = None
    period: UsagePeriodView | None = None
    windows: list[UsageWindowView] = Field(default_factory=list)
    hosts: list[UsageHostView] = Field(default_factory=list)
    models: list[ReportModel] = Field(default_factory=list)
    balances: list[UsageBalance] = Field(default_factory=list)
    balance_read_at: float | None = None
    balance_freshness: Literal["fresh", "old", "none"] = "none"
    last_activity_at: float | None = None
    source_type: str | None = None
    source: str | None = None
    source_at: float | None = None
    source_host: str | None = None
    group: GroupView | None = None
    member_of: list[str] = Field(default_factory=list)
    route: RouteView | None = None
    _retained_windows: dict[str, tuple[UsageWindowView, float]] = PrivateAttr(default_factory=dict)
    _pool_observations: tuple[bool, float | None] | None = PrivateAttr(default=None)
    _pool_scope: PoolScope | None = PrivateAttr(default=None)


UsageAttentionReason = Literal["over_90", "over_70", "fast_pace", "stale_report", "rejected"]


class UsageAttention(BaseModel):
    account_id: str
    severity: Literal["critical", "warning"]
    reasons: list[UsageAttentionReason]
    window_id: str | None = None
    used_pct: float | None = None
    reset_at: float | None = None


class UsageOverview(BaseModel):
    schema_version: Literal[1] = 1
    generated_at: float
    tiers: dict[str, float | None]
    accounts: list[UsageAccountView]
    agents: dict[str, dict[str, Any]]
    attention: list[UsageAttention] | None = None


class AnalysisSpan(BaseModel):
    """The bounded window one analysis read covers."""

    requested_from: float
    counted_from: int
    until: float
    approx: bool


class AnalysisTotals(BaseModel):
    """The nullable figures one grouped analysis value reports.

    A figure that a source did not report stays ``None``; a reported zero is a
    known zero and survives as ``0``.
    """

    cost_usd: float | None = None
    counted_cost_usd: float = 0.0
    tokens: int | None = None
    unpriced: int = 0
    partial_rows: int = 0
    per_million: float | None = None
    covered_cost_usd: float = 0.0
    covered_tokens: int = 0
    cost_coverage_pct: float | None = None
    tokens_complete: bool = False
    requests: int | None = None
    failed: int | None = None
    failure_pct: float | None = None
    reasons: dict[str, int] = Field(default_factory=dict)
    last_at: int | None = None
    metered: AnalysisTotals | None = None


BucketUnit = Literal["hour", "day"]


class ChartPoint(TypedDict):
    at: int
    now: int | float | None
    previous: int | float | None
    bucket: int | float | None
    now_incomplete: NotRequired[bool]
    previous_incomplete: NotRequired[bool]
    bucket_incomplete: NotRequired[bool]


class UsageChart(TypedDict):
    bucket_unit: BucketUnit
    tz: str
    mark: str | None
    previous_mark: str | None
    money: list[ChartPoint]
    tokens: list[ChartPoint]


class UsageActivityBucket(AnalysisTotals):
    at: int


class UsageActivityModel(AnalysisTotals):
    model: str
    cost_share_pct: float | None = None


class UsageActivityHost(AnalysisTotals):
    host_id: str
    share_pct: int | None = None


class UsageActivityAmount(BaseModel):
    span: AnalysisSpan
    mark: str | None
    totals: AnalysisTotals
    series: list[UsageActivityBucket]
    fee_per_million: float | None = None


class UsageActivityAccount(UsageActivityAmount):
    account: str
    previous: UsageActivityAmount | None = None
    chart: UsageChart | None = None
    models: list[UsageActivityModel] | None = None
    hosts: list[UsageActivityHost] | None = None
    error_mark: dict[str, Any] | None = None
    chart_fee: float | None = None


class UsageActivityBoard(BaseModel):
    span: AnalysisSpan
    mark: str | None
    totals: AnalysisTotals
    models: list[UsageActivityModel]
    hosts: list[UsageActivityHost]
    chart: UsageChart | None = None


class UsageActivityView(BaseModel):
    generated_at: float
    range: str
    tz: str
    accounts: list[UsageActivityAccount]
    board: UsageActivityBoard | None = None


class UsagePoolSpendAmount(BaseModel):
    state: Literal["exact", "range", "partial", "unknown"]
    currency: str | None
    formatted: dict[str, str | None]


class UsagePoolSpendView(BaseModel):
    d30: UsagePoolSpendAmount
    today: UsagePoolSpendAmount
    h24: UsagePoolSpendAmount
    d7: UsagePoolSpendAmount
    board: dict[str, Any] | None = None


class PoolCatalogEntry(BaseModel):
    """One observed pool, listed even while its usage stays unavailable.

    ``usage_available`` states whether a proven ``usage`` channel exists for the
    pool; a quota-only or monetary-only pool keeps its catalog row with
    ``usage_available`` false while its value/tokens read as unknown.
    """

    parent_account_id: str
    pool_id: str
    display_name: str
    channels: list[str] = Field(default_factory=list)
    usage_available: bool = False
    effective_from_hour: int | None = None


class AnalysisRowView(BaseModel):
    """One model-hour row of an analysis window, with its pool attribution."""

    account_id: str
    #: The parent tile this row rolls into (itself when it has no relation).
    parent_account_id: str
    pool_id: str | None = None
    #: ``None`` when the account has no stored relation, so no channel is proven.
    channel: str | None = None
    hour: int
    model: str = ""
    host_id: str = ""
    agent: str = ""
    agent_split: bool = Field(default=False, exclude=True)
    agent_money_unknown: bool = Field(default=False, exclude=True)
    updated_at: int | None = None
    basis: str
    price_ref: str | None = None
    price_estimate: PriceEstimate | None = None
    priced: bool = False
    coverage: str | None = None
    tokens: int | None = None
    uncached_input_tokens: int | None = None
    cache_read_input_tokens: int | None = None
    cache_creation_input_tokens: int | None = None
    output_tokens: int | None = None
    reasoning_tokens: int | None = None
    requests: int | None = None
    failed: int | None = None
    cost_usd: float | None = None
    attributed: bool = False
    contributes_usage: bool = False
    contributes_money: bool = False
    reason: str | None = None


class AnalysisCountsV2(BaseModel):
    tokens: int | None
    requests: int | None
    failed: int | None
    last_at: int | None
    coverage: Literal["complete", "partial"]
    failure_pct: float | None = None


class AnalysisAmountsV2(AnalysisCountsV2):
    api_value: Value
    paid: Value
    payback: Value


class AnalysisHourV2(AnalysisCountsV2):
    start: int
    label: str
    totals: AnalysisAmountsV2
    top_host: str | None
    top_agent: str | None
    top_model: str | None


class UsageAnalysisHoursView(BaseModel):
    filter: dict[str, Any]
    span: AnalysisSpan
    complete: bool
    incomplete_reason: (
        Literal[
            "hour_over_limit",
            "scan_over_limit",
            "card_models_over_limit",
            "aggregation_over_limit",
        ]
        | None
    )
    approx: bool
    requests_configured: bool = False
    hours: list[AnalysisHourV2]


class AnalysisDisplayMetrics(TypedDict):
    tokens: int | None
    requests: int | None
    failed: int | None
    complete: bool
    tokens_complete: bool
    failure_pct: float | None
    token_share_pct: float | None


class AnalysisModelShare(TypedDict):
    name: str | None
    tokens: float | None
    cost: float | None
    metrics: AnalysisDisplayMetrics


class UsageAnalysisV2View(BaseModel):
    """Complete-window contract selected by the group query parameter."""

    generated_at: float
    filter: dict[str, Any]
    span: AnalysisSpan
    tz: str
    complete: bool
    incomplete_reason: (
        Literal[
            "hour_over_limit",
            "scan_over_limit",
            "card_models_over_limit",
            "aggregation_over_limit",
        ]
        | None
    )
    approx: bool
    requests_configured: bool = False
    totals: AnalysisAmountsV2
    series: list[dict[str, Any]]
    groups: list[dict[str, Any]]
    facets: dict[str, list[dict[str, Any]]]
    heat: list[dict[str, Any]]
    days: list[dict[str, Any]]
    classes: dict[str, Any]
    cache_savings: dict[str, Any]
    comparison: dict[str, float | None] = Field(default_factory=dict)
    cumulative: list[dict[str, Any]] = Field(default_factory=list)
    model_shares: list[AnalysisModelShare] = Field(default_factory=list)
    cache_read_pct: float | None = None
    previous: dict[str, Any] | None = None
    rows: list[AnalysisRowView] = Field(default_factory=list)
    rows_truncated: bool = False


class AnalysisAccountTotal(BaseModel):
    account_id: str
    totals: AnalysisTotals


class AnalysisParentTotal(BaseModel):
    parent_account_id: str
    totals: AnalysisTotals


class PoolTotalView(BaseModel):
    """A pool's own actual rows, kept per destination and channel."""

    parent_account_id: str
    pool_id: str
    account_id: str
    channel: str
    totals: AnalysisTotals


class AnalysisUnmapped(BaseModel):
    """Rows held at the parent with a reason instead of being divided."""

    count: int = 0
    rows: int = 0
    reasons: dict[str, int] = Field(default_factory=dict)


class UsageAnalysisView(BaseModel):
    schema_version: Literal[1] = 1
    generated_at: float
    range: str
    tz: str
    span: AnalysisSpan
    account_spans: dict[str, AnalysisSpan] = Field(default_factory=dict)
    pool_catalog: list[PoolCatalogEntry] = Field(default_factory=list)
    rows: list[AnalysisRowView] = Field(default_factory=list)
    accounts: list[AnalysisAccountTotal] = Field(default_factory=list)
    parents: list[AnalysisParentTotal] = Field(default_factory=list)
    pools: list[PoolTotalView] = Field(default_factory=list)
    unmapped: AnalysisUnmapped = Field(default_factory=AnalysisUnmapped)
    truncated: bool = False
    partial: bool = False
    row_limit: int = 0
    pricing: dict[str, Any] | None = None
    account_cost_classes: dict[
        str, Literal["subscription", "prepaid", "metered", "free"] | None
    ] = Field(default_factory=dict)
    presentation: dict[str, Any] | None = None
    quota_closings: list[dict[str, Any]] = Field(default_factory=list)
    previous: UsageAnalysisView | None = None
    pool_chart: UsageChart | None = None
    pool_activity: UsageActivityAccount | None = None


AnalysisTotals.model_rebuild()


@dataclass(frozen=True)
class UsagePeriod:
    start: float
    days: float
    window_id: str | None
    rolling: bool = False


def window_start(window: UsageWindow, now: float) -> tuple[float, float] | None:
    if window.resets_at is None or window.window_minutes is None:
        return None
    length = window.window_minutes * 60.0
    reset = float(window.resets_at)
    return (reset if reset <= now else reset - length, length)


def period_of(windows: list[UsageWindow], now: float) -> UsagePeriod:
    usable = [window for window in windows if window_start(window, now) is not None]
    weekly = [window for window in usable if window.kind == "weekly"]
    if not weekly:
        weekly = [window for window in usable if window.kind == "weekly_model"]
    if not weekly:
        weekly = [window for window in usable if window.window_minutes == 10_080]
    if weekly:
        window = min(weekly, key=lambda item: float(item.resets_at or 0))
        start, length = window_start(window, now) or (now - 7 * 86400, 7 * 86400.0)
        return UsagePeriod(start, length / 86400, window.id)
    monthly = [
        window
        for window in usable
        if window.kind == "monthly"
        or (window.window_minutes is not None and 40_320 <= window.window_minutes <= 44_640)
    ]
    if monthly:
        window = min(monthly, key=lambda item: float(item.resets_at or 0))
        start, length = window_start(window, now) or (now - 30 * 86400, 30 * 86400.0)
        return UsagePeriod(start, length / 86400, window.id)
    return UsagePeriod(now - 30 * 86400, 30.0, None, rolling=True)


def next_mark(previous: Mapping[str, Any] | None, start: float, length: float) -> dict[str, Any]:
    if previous is None or previous.get("start") is None:
        return {"start": start, "moved_from": None}
    old_start = float(previous["start"])
    if abs(start - old_start) <= 3600:
        return dict(previous)
    if start >= old_start + length - 3600:
        return {"start": start, "moved_from": None}
    return {"start": start, "moved_from": old_start}


# Base64 expansion of a JSON cursor with 192 four-byte key characters,
# the 32-character ASCII account ID and room for the timestamp and scope.
MAX_USAGE_REQUEST_CURSOR_LENGTH = 1280


class UsageRequestsError(Exception):
    """Structured HTTP error returned by per-request usage intake or reads."""

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


class UsageRequestTokens(BaseModel):
    input: int | None = None
    cache_read: int | None = None
    cache_write: int | None = None
    output: int | None = None
    reasoning: int | None = None


class UsageRequestRow(BaseModel):
    """Allowlisted per-request row fields; prompt text is never carried."""

    id: str
    source: str | None = None
    at: str
    host: str | None = None
    agent: str | None = None
    account: str | None = None
    group: str | None = None
    model: str | None = None
    model_requested: str | None = None
    tokens: UsageRequestTokens = Field(default_factory=UsageRequestTokens)
    cost_usd: str | None = None
    cost_basis: str | None = None
    ttft_ms: int | float | None = None
    duration_ms: int | float | None = None
    tps: float | None = None
    status: str = "ok"
    http_status: int | None = None
    error_class: str | None = None
    fallback: bool | None = None

    @computed_field
    @property
    def total_tokens(self) -> int | None:
        """Total across separately attributed input, cache and output tokens."""
        parts = (
            self.tokens.input,
            self.tokens.cache_read,
            self.tokens.cache_write,
            self.tokens.output,
        )
        known = [part for part in parts if part is not None]
        return sum(known) if known else None


class UsageRequestSection(BaseModel):
    state: str
    reason: str | None = None


class UsageRequestsView(BaseModel):
    hour: int
    tz: str = "UTC"
    state: Literal["ok", "expired", "partial"]
    rows: list[UsageRequestRow] = Field(default_factory=list)
    next_cursor: str | None = None
    retained_from: int | None = None
    sections: dict[str, UsageRequestSection] | None = None


class UsageRequestRejectedItem(BaseModel):
    index: int
    code: str


class UsageRequestIngestResult(BaseModel):
    accepted: int = 0
    updated: int = 0
    unchanged: int = 0
    hours: int = 0
    rejected: list[UsageRequestRejectedItem] = Field(default_factory=list)


class QuotaResolution(BaseModel):
    model_config = ConfigDict(frozen=True)

    view: UsageAccountView | None = None
    matched_claim: bool = False
    claim_source: Literal["router", "user", "import", "account", "native"] | None = None
    hold_state: Literal["active", "cleared", "none"] = "none"
