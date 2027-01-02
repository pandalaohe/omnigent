"""The owner-editable session selection document and its pure rules."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import (
    Callable,
    Collection,
    Iterable,
    Iterator,
    Mapping,
    MutableMapping,
    Sequence,
)
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import TYPE_CHECKING, Annotated, Any, Literal, Self, overload

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    SerializationInfo,
    SerializerFunctionWrapHandler,
    StrictBool,
    StrictStr,
    ValidationError,
    field_validator,
    model_serializer,
    model_validator,
)
from pydantic.alias_generators import to_camel

from omnigent.harness_aliases import canonicalize_harness
from omnigent.host.cxrouter_live_route import LiveRoute
from omnigent.models.model_reference import (
    ModelResolution,
    ProviderGroups,
    canonical_model,
    canonical_pool,
    canonical_pool_values,
)
from omnigent.quota_pace import AgentQuota, QuotaTiers, Window, agent_quota
from omnigent.router_refusal import (
    QUOTA_REFUSAL_REASONS,
    RouterRefusalInfo,
    format_pool_recovery_message,
    format_router_refusal_info,
    parse_ag_third_party_quota,
    parse_router_refusal,
)
from omnigent.runtime.instruction_layers import agent_key_for_harness, quota_product_for_harness
from omnigent.server.session_choice_external import (
    ExternalAdmission,
    ExternalAdmissionState,
    PoolAdmissionState,
)
from omnigent.usage.account_groups import (
    RESERVE_GRACE_SECONDS,
    evaluate_window_reserve,
    floor_off_active_for,
    pool_readings_expired,
    reserve_threshold,
    windows_for_model,
)
from omnigent.usage.contract import PoolScope
from omnigent.usage.route_holds import RouteHolds
from omnigent.util.reasoning_effort import EffortSource

if TYPE_CHECKING:
    from omnigent.entities import Conversation
    from omnigent.host.frames import HarnessAdmission
    from omnigent.usage.contract import (
        PoolAdmissionObservation,
        QuotaResolution,
        UsageAccountView,
        UsageWindowView,
    )
    from omnigent.usage.route_holds import RouteHold
    from omnigent.usage.routes import HarnessRoutes

CHOICE_LABEL = "omnigent.session_choice"
SLOT_LABEL = "omnigent.startup.session_choice"
QUOTA_OR_ROUTE_FAULT_WHYS = frozenset(
    {
        "exhausted",
        "cooldown",
        "pool_unavailable",
        "reserve",
        "stop",
        "launcher_not_ready",
    }
)
PAUSED_REASON = "Paused (maxRunning is 0)"
# A pool a pick skipped or that answered busy is retried after this long; the
# selector prunes expired cooldowns on every pass.
POOL_COOLDOWN_SECONDS = 600
CounterKey = tuple[str, str, str, int, int]

_QUOTA_RESET = re.compile(
    r"^\s*(?:Error:\s*)?(?:Individual\s+)?quota\s+(?:reached|exceeded)\b"
    r".{0,2048}?\bresets\s+in\s+"
    r"(?:(\d{1,3})d)?\s*(?:(\d{1,4})h)?\s*(?:(\d{1,4})m)?\s*(?:(\d{1,4})s)?"
    r"(?!\w)",
    re.IGNORECASE | re.DOTALL,
)
_QUOTA_PROTECTION_RESET = re.compile(
    r"(?:\bquota\s+protection\b|额度保护)"
    r"(?:[^\r\n.;。!?！？;；|｜\"'“”‘’`]|(?<=\d)\.(?=\d)){0,120}?"
    r"(?:\breset[^\S\r\n]*[:：]|重置(?:[^\S\r\n]*/[^\S\r\n]*reset[^\S\r\n]*[:：])?[^\S\r\n]*[:：]?)"
    r"[^\S\r\n]*"
    r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2}))",
    re.IGNORECASE,
)


def quota_reset_at(message: str, now: float, *, _check_router: bool = True) -> float | None:
    """Recognize an explicit provider quota rejection with a bounded reset."""
    if (
        _check_router
        and (refusal := parse_router_refusal(message, now=now)) is not None
        and refusal.is_quota
        and refusal.clears_at is not None
        and 0 < refusal.clears_at - now <= 366 * 86400
    ):
        return refusal.clears_at
    if (
        not _check_router
        and (ag_quota := parse_ag_third_party_quota(message, now=now)) is not None
        and ag_quota.clears_at is not None
        and 0 < ag_quota.clears_at - now <= 366 * 86400
    ):
        return ag_quota.clears_at
    if message.startswith("[antigravity: ") and message.endswith("]"):
        message = message[len("[antigravity: ") : -1]
    message = re.split(r"terminal output:", message, maxsplit=1, flags=re.IGNORECASE)[0]
    match = _QUOTA_RESET.match(message)
    if match is not None:
        seconds = sum(
            int(value or 0) * unit
            for value, unit in zip(match.groups(), (86400, 3600, 60, 1), strict=True)
        )
        return now + seconds if 0 < seconds <= 366 * 86400 else None
    if "cc switch" not in message.casefold():
        return None
    protection = _QUOTA_PROTECTION_RESET.search(message)
    if protection is None:
        return None
    try:
        reset_at = datetime.fromisoformat(protection.group(1).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None
    return reset_at if 0 < reset_at - now <= 366 * 86400 else None


NonNegativeInt = Annotated[int, Field(strict=True, ge=0)]
Identifier = Annotated[StrictStr, Field(min_length=1, max_length=32)]
RoutePrefix = Annotated[StrictStr, Field(pattern=r"^[^/\s]+$")]
PoolName = Annotated[StrictStr, Field(min_length=1)]
LinkPermissionTier = Literal["ask", "plan", "accept-edits", "auto"]
PermissionTierSource = Literal["explicit", "link", "host_default"]


class ChoiceRevisionConflict(ValueError):
    """Another client saved the document since the caller read it."""


class _DocumentModel(BaseModel):
    model_config = ConfigDict(extra="forbid", alias_generator=to_camel, frozen=True)


class Link(_DocumentModel):
    _model_resolution: ModelResolution | None = PrivateAttr(default=None)
    _bound_pool: str | None = PrivateAttr(default=None)
    _bound_raw_pool: str | None = PrivateAttr(default=None)
    _bound_routes: tuple[str, ...] = PrivateAttr(default=())
    agent_id: Annotated[StrictStr, Field(alias="agent", min_length=1)]
    model: StrictStr | None = None
    effort: StrictStr | None = None
    meter: StrictStr | None = None
    max_running: NonNegativeInt | None = None
    fallback_mode: Literal["drain", "return"] | None = None
    permission_tier: LinkPermissionTier | None = None

    @field_validator("effort")
    @classmethod
    def reject_persistent_effort(cls, value: str | None) -> str | None:
        from omnigent.util.reasoning_effort import CODEX_PERSISTENT_EFFORT

        if value is not None and value.strip().lower() == CODEX_PERSISTENT_EFFORT:
            raise ValueError(
                "persistent effort cannot be configured in session choice presets or links"
            )
        return value

    @field_validator("fallback_mode")
    @classmethod
    def canonical_fallback_mode(
        cls, value: Literal["drain", "return"] | None
    ) -> Literal["drain"] | None:
        return None if value == "return" else value

    @model_validator(mode="after")
    def no_meter_limit(self) -> Self:
        if self.meter and self.max_running is not None:
            raise ValueError("maxRunning belongs in limits when a meter is selected")
        return self


class Preset(_DocumentModel):
    id: Identifier
    name: Annotated[StrictStr, Field(min_length=1)]
    links: Annotated[tuple[Link, ...], Field(min_length=1)]


class Row(_DocumentModel):
    preset: Identifier | None = None
    name: Annotated[StrictStr, Field(min_length=1)] | None = None
    links: Annotated[tuple[Link, ...], Field(min_length=1)]
    weight: Annotated[int, Field(strict=True, ge=1, le=9)] | None = None
    adjusted: StrictBool = False


WORK_TYPE_DEFINITION_MAX_CHARS = 500


class WorkType(_DocumentModel):
    id: Identifier
    label: Annotated[StrictStr, Field(min_length=1)]
    definition: Annotated[StrictStr, Field(max_length=WORK_TYPE_DEFINITION_MAX_CHARS)] = ""
    aliases: tuple[Identifier, ...] = ()
    if_full: Literal["queue", "ask"] = "queue"

    @model_validator(mode="after")
    def valid_id(self) -> Self:
        if self.id != self.id.lower() or re.search(r"\s", self.id):
            raise ValueError("id must be lower-case with spaces replaced by '-' (CJK allowed)")
        return self


class Reserve(_DocumentModel):
    mode: Literal["daily", "total"]
    window: Annotated[StrictStr, Field(min_length=1)]
    pct: Annotated[float, Field(strict=True, ge=0, le=100, allow_inf_nan=False)] | None = None
    stop_pct: Annotated[float, Field(strict=True, ge=0, le=100, allow_inf_nan=False)] | None = None

    @model_validator(mode="after")
    def valid_lines(self) -> Self:
        if self.pct is None and self.stop_pct is None:
            raise ValueError("reserve needs pct or stopPct")
        if self.pct is not None and self.stop_pct is not None and self.stop_pct > self.pct:
            raise ValueError("stopPct must not exceed pct")
        return self


class TileLimits(_DocumentModel):
    reserve: Reserve | None = None
    reserve_exempt: tuple[Identifier, ...] = ()
    max_running: NonNegativeInt | None = None
    scope: PoolScope | None = None


class ReservePatch(_DocumentModel):
    mode: Literal["daily", "total"] | None = None
    window: Annotated[StrictStr, Field(min_length=1)] | None = None
    pct: Annotated[float, Field(strict=True, ge=0, le=100, allow_inf_nan=False)] | None = None
    stop_pct: Annotated[float, Field(strict=True, ge=0, le=100, allow_inf_nan=False)] | None = None

    @model_validator(mode="after")
    def nonnullable_metadata(self) -> Self:
        for name in ("mode", "window"):
            if name in self.model_fields_set and getattr(self, name) is None:
                raise ValueError(f"reserve.{name} cannot be null")
        return self


class LimitScope(_DocumentModel):
    agent: Annotated[StrictStr, Field(min_length=1)]
    host: Annotated[StrictStr, Field(min_length=1)] | None = None
    model: Annotated[StrictStr, Field(min_length=1)] | None = None

    @model_validator(mode="after")
    def exact_selectors(self) -> Self:
        if any(value == "*" for value in (self.agent, self.host, self.model)):
            raise ValueError("selectors must be exact identities, not wildcards")
        return self

    @property
    def specificity(self) -> int:
        return 1 + (self.host is not None) + (self.model is not None)

    def matches(self, *, agent: str, host: str | None, model: str | None) -> bool:
        return (
            self.agent == agent
            and (self.host is None or self.host == host)
            and (self.model is None or self.model == model)
        )


def _scope_matches(
    scope: LimitScope,
    *,
    agent: str,
    host: str | None,
    model: str | None,
    groups: ProviderGroups | None = None,
) -> bool:
    matched_model = (
        scope.model
        if scope.model is not None
        and model is not None
        and canonical_model(scope.model, groups or {}) == canonical_model(model, groups or {})
        else model
    )
    return scope.matches(agent=agent, host=host, model=matched_model)


class LimitRule(_DocumentModel):
    id: Identifier
    agent: Annotated[StrictStr, Field(min_length=1)] | None = None
    host: Annotated[StrictStr, Field(min_length=1)] | None = None
    model: Annotated[StrictStr, Field(min_length=1)] | None = None
    members: Annotated[tuple[LimitScope, ...], Field(min_length=1)] | None = None
    max_running: NonNegativeInt | None = None
    reserve: ReservePatch | None = None
    reserve_exempt: tuple[Identifier, ...] = ()

    @model_validator(mode="before")
    @classmethod
    def expand_reserve_cancellation(cls, value: Any) -> Any:
        if isinstance(value, dict) and "reserve" in value and value["reserve"] is None:
            members = value.get("members")
            if isinstance(members, (list, tuple)) and len(members) > 1:
                return value
            return {**value, "reserve": {"pct": None, "stopPct": None}}
        return value

    @model_validator(mode="after")
    def validate_shape(self) -> Self:
        if self.members is not None:
            if (
                any(name in self.model_fields_set for name in ("agent", "host", "model"))
                or self.agent is not None
                or self.host is not None
                or self.model is not None
            ):
                raise ValueError("limit rule must specify either agent or members, not both")
            if len(self.members) > 1 and (
                "reserve" in self.model_fields_set or "reserve_exempt" in self.model_fields_set
            ):
                raise ValueError("reserve and reserveExempt are not allowed on multi-member rules")
            return self
        if self.agent is None:
            raise ValueError("limit rule requires agent or members")
        if any(value == "*" for value in (self.agent, self.host, self.model)):
            raise ValueError("selectors must be exact identities, not wildcards")
        return self

    @property
    def is_multi_member(self) -> bool:
        return self.members is not None and len(self.members) > 1

    @property
    def scopes(self) -> tuple[LimitScope, ...]:
        if self.members is not None:
            return self.members
        assert self.agent is not None
        return (LimitScope(agent=self.agent, host=self.host, model=self.model),)

    @property
    def specificity(self) -> int:
        return self.scopes[0].specificity

    def matches(
        self,
        *,
        agent: str,
        host: str | None,
        model: str | None,
        groups: ProviderGroups | None = None,
    ) -> bool:
        return any(
            _scope_matches(scope, agent=agent, host=host, model=model, groups=groups)
            for scope in self.scopes
        )

    def unresolved_for_missing_model(self, agent: str, host: str | None) -> bool:
        """True when a model-less candidate has unresolved membership in this rule."""
        if self.members is not None and any(
            scope.agent == agent
            and (scope.host is None or scope.host == host)
            and scope.model is None
            for scope in self.members
        ):
            return False
        return any(
            scope.agent == agent
            and (scope.host is None or scope.host == host)
            and scope.model is not None
            for scope in self.scopes
        )


@dataclass(frozen=True)
class BindingCap:
    rule_id: str
    max_running: int
    scopes: tuple[LimitScope, ...]
    specificity: int | None = None
    is_members_rule: bool = False


@dataclass(frozen=True)
class EvaluatedBindingCap:
    cap: BindingCap
    running_ids: tuple[str, ...] | None

    @property
    def remaining(self) -> int | None:
        return None if self.running_ids is None else self.cap.max_running - len(self.running_ids)

    @property
    def paused(self) -> bool:
        return self.cap.max_running == 0

    @property
    def blocked(self) -> bool:
        return self.paused or (
            self.running_ids is not None and len(self.running_ids) >= self.cap.max_running
        )


def _cap_tightness_key(item: EvaluatedBindingCap) -> tuple[int, int, int, str]:
    if item.paused:
        remaining = 0 if item.remaining is None else item.remaining
        return (0, min(0, remaining), item.cap.max_running, item.cap.rule_id)
    if item.blocked:
        assert item.remaining is not None
        return (1, item.remaining, item.cap.max_running, item.cap.rule_id)
    if item.running_ids is None:
        return (2, 0, item.cap.max_running, item.cap.rule_id)
    assert item.remaining is not None
    return (3, item.remaining, item.cap.max_running, item.cap.rule_id)


@dataclass(frozen=True)
class ResolvedLimitField:
    defined: bool = False
    value: int | float | str | tuple[str, ...] | None = None
    source_rule_id: str | None = None
    specificity: int | None = None
    scope: LimitScope | None = None

    def payload(self) -> dict[str, Any]:
        return {
            "defined": self.defined,
            "value": list(self.value) if isinstance(self.value, tuple) else self.value,
            "sourceRuleId": self.source_rule_id,
            "specificity": self.specificity,
            "scope": self.scope.model_dump(exclude_none=True) if self.scope else None,
        }


def resolve_limit_rules(
    rules: Sequence[LimitRule],
    *,
    agent: str,
    host: str | None,
    model: str | None,
    groups: ProviderGroups | None = None,
) -> dict[str, ResolvedLimitField]:
    """Resolve single-scope fields by specificity; stable sorting preserves visible tie order."""
    resolved = {
        name: ResolvedLimitField()
        for name in (
            "maxRunning",
            "reserve.mode",
            "reserve.window",
            "reserve.pct",
            "reserve.stopPct",
            "reserveExempt",
        )
    }
    matching = sorted(
        (
            rule
            for rule in rules
            if not rule.is_multi_member
            and _scope_matches(rule.scopes[0], agent=agent, host=host, model=model, groups=groups)
        ),
        key=lambda rule: -rule.specificity,
    )
    for rule in matching:
        scope = rule.scopes[0]
        names = ("max_running", "reserve_exempt") if rule.members is None else ("reserve_exempt",)
        patches: list[tuple[str, Any]] = [
            (to_camel(name), getattr(rule, name))
            for name in names
            if name in rule.model_fields_set
        ]
        if rule.reserve is not None:
            patches.extend(
                (f"reserve.{to_camel(name)}", getattr(rule.reserve, name))
                for name in ("mode", "window", "pct", "stop_pct")
                if name in rule.reserve.model_fields_set
            )
        elif "reserve" in rule.model_fields_set:
            # model_copy updates are trusted by Pydantic and bypass validators.
            patches.extend((("reserve.pct", None), ("reserve.stopPct", None)))
        for name, value in patches:
            if not resolved[name].defined:
                resolved[name] = ResolvedLimitField(True, value, rule.id, rule.specificity, scope)
    return resolved


def resolve_binding_caps(
    rules: Sequence[LimitRule],
    *,
    agent: str,
    host: str | None,
    model: str | None,
    groups: ProviderGroups | None = None,
) -> tuple[BindingCap, ...]:
    """Return every cap binding this candidate.

    Compatibility boundary: legacy single-scope rules (``members is None``) keep specificity-then-
    order field resolution (including explicit ``maxRunning: null`` overrides). Every matching
    ``members``-form cap is additive and evaluated alongside the resolved single-scope cap so
    tightest wins independent of rule order.
    """
    fields = resolve_limit_rules(rules, agent=agent, host=host, model=model, groups=groups)
    caps: list[BindingCap] = []
    single_cap = fields["maxRunning"]
    if (
        single_cap.defined
        and isinstance(single_cap.value, int)
        and single_cap.source_rule_id is not None
        and single_cap.scope is not None
    ):
        caps.append(
            BindingCap(
                rule_id=single_cap.source_rule_id,
                max_running=single_cap.value,
                scopes=(single_cap.scope,),
                specificity=single_cap.specificity,
                is_members_rule=False,
            )
        )
    for rule in rules:
        if (
            rule.members is not None
            and rule.max_running is not None
            and rule.matches(agent=agent, host=host, model=model, groups=groups)
        ):
            caps.append(
                BindingCap(
                    rule_id=rule.id,
                    max_running=rule.max_running,
                    scopes=rule.members,
                    specificity=None,
                    is_members_rule=True,
                )
            )
    return tuple(caps)


def evaluate_binding_caps(
    caps: Sequence[BindingCap],
    running: Mapping[str, tuple[str, ...]],
    groups: ProviderGroups | None = None,
) -> tuple[EvaluatedBindingCap, ...]:
    """Count running child sessions per cap, ordered tightest-first independent of rule order."""
    evaluated = [
        EvaluatedBindingCap(
            cap=cap,
            running_ids=(
                running.scoped_many(cap.scopes, groups)
                if isinstance(running, RunningSnapshot)
                else None
            ),
        )
        for cap in caps
    ]
    return tuple(sorted(evaluated, key=_cap_tightness_key))


SESSION_CHOICE_MAX_LIMIT_RULES = 256
SESSION_CHOICE_MAX_INTERSECTION_CELLS = 4096


def validate_limit_rule_intersections(rules: Sequence[LimitRule]) -> None:
    """Check every selector equivalence cell, including unlisted host/model identities."""
    single_rules = [rule for rule in rules if not rule.is_multi_member]
    total_cells = 0
    for agent in dict.fromkeys(rule.scopes[0].agent for rule in single_rules):
        agent_rules = [rule for rule in single_rules if rule.scopes[0].agent == agent]
        hosts = list(
            dict.fromkeys(
                rule.scopes[0].host for rule in agent_rules if rule.scopes[0].host is not None
            )
        )
        models = list(
            dict.fromkeys(
                rule.scopes[0].model for rule in agent_rules if rule.scopes[0].model is not None
            )
        )
        total_cells += (len(hosts) + 1) * (len(models) + 1)
        if total_cells > SESSION_CHOICE_MAX_INTERSECTION_CELLS:
            raise ValueError(
                "limitRules exceed the "
                f"{SESSION_CHOICE_MAX_INTERSECTION_CELLS} intersection cell limit"
            )
        for host in [*hosts, None]:
            for model in [*models, None]:
                fields = resolve_limit_rules(agent_rules, agent=agent, host=host, model=model)
                pct, stop = fields["reserve.pct"].value, fields["reserve.stopPct"].value
                invalid = []
                if isinstance(pct, (int, float)) or isinstance(stop, (int, float)):
                    invalid.extend(
                        name
                        for name in ("reserve.mode", "reserve.window")
                        if fields[name].value is None
                    )
                if isinstance(pct, (int, float)) and isinstance(stop, (int, float)) and stop > pct:
                    invalid.append("reserve.stopPct")
                if invalid:
                    raise ValueError(
                        json.dumps(
                            {
                                "combination": {"agent": agent, "host": host, "model": model},
                                "otherDimensions": [
                                    name
                                    for name, value in (("host", host), ("model", model))
                                    if value is None
                                ],
                                "fields": invalid,
                                "sources": {
                                    name: value.source_rule_id for name, value in fields.items()
                                },
                                "reason": (
                                    "numeric thresholds need mode/window; "
                                    "stopPct must not exceed pct"
                                ),
                            }
                        )
                    )


class SessionChoice(_DocumentModel):
    schema_version: Annotated[int, Field(strict=True, ge=1, le=2)] = 1
    limit_rules: Annotated[
        tuple[LimitRule, ...], Field(max_length=SESSION_CHOICE_MAX_LIMIT_RULES)
    ] = ()
    enabled: StrictBool = False
    strategy: Literal["drain", "balance"] = "drain"
    default_work_type: Identifier | None = None
    work_types: Annotated[tuple[WorkType, ...], Field(max_length=24)] = ()
    presets: tuple[Preset, ...] = ()
    limits: dict[str, TileLimits] = Field(default_factory=dict)
    hosts: dict[str, dict[str, tuple[tuple[Row, ...], ...]]] = Field(default_factory=dict)
    # Retain legacy documents for round trips. Candidate order comes from the work tiers.
    ability_order: tuple[tuple[Identifier, ...], ...] = ()
    external_admission: tuple[ExternalAdmission, ...] = ()
    codex_route_pools: dict[RoutePrefix, PoolName] = Field(default_factory=dict)

    @model_serializer(mode="wrap")
    def legacy_shape(
        self, handler: SerializerFunctionWrapHandler, info: SerializationInfo
    ) -> dict[str, Any]:
        result = handler(self)
        if not self.external_admission and "external_admission" not in self.model_fields_set:
            result.pop("externalAdmission" if info.by_alias else "external_admission", None)
        if not self.codex_route_pools and "codex_route_pools" not in self.model_fields_set:
            result.pop("codexRoutePools" if info.by_alias else "codex_route_pools", None)
        if self.schema_version == 1:
            result.pop("limitRules" if info.by_alias else "limit_rules", None)
            if "schema_version" not in self.model_fields_set:
                result.pop("schemaVersion" if info.by_alias else "schema_version", None)
        return result

    @model_validator(mode="after")
    def references(self) -> Self:
        scopes = [(rule.host, rule.agent) for rule in self.external_admission]
        if len(scopes) != len(set(scopes)):
            raise ValueError("externalAdmission host/agent pairs must be unique")
        if any("*" in scope for scope in scopes):
            raise ValueError("externalAdmission requires exact host/agent identities")
        if self.schema_version == 1 and "limit_rules" in self.model_fields_set:
            raise ValueError("limitRules requires schemaVersion 2")
        if self.schema_version == 2 and "limit_rules" not in self.model_fields_set:
            raise ValueError("schemaVersion 2 requires limitRules")
        rule_ids = [rule.id for rule in self.limit_rules]
        if len(set(rule_ids)) != len(rule_ids):
            raise ValueError("limitRules ids must be unique")
        ids = [work.id for work in self.work_types]
        names = [name for work in self.work_types for name in (work.id, *work.aliases)]
        if len(set(names)) != len(names):
            raise ValueError("workTypes ids and aliases must be unique")
        if self.default_work_type is not None and self.default_work_type not in ids:
            raise ValueError("defaultWorkType must name an existing work type")
        presets = [preset.id for preset in self.presets]
        if len(set(presets)) != len(presets):
            raise ValueError("presets ids must be unique")
        for host, types in self.hosts.items():
            if not host or any(work_type not in ids for work_type in types):
                raise ValueError("hosts must name a host and existing workTypes")
        for tile, limits in self.limits.items():
            if not tile or any(work_type not in ids for work_type in limits.reserve_exempt):
                raise ValueError("limits reserveExempt must name existing workTypes")
        for rule in self.limit_rules:
            if any(work_type not in ids for work_type in rule.reserve_exempt):
                raise ValueError("limitRules reserveExempt must name existing workTypes")
        validate_limit_rule_intersections(self.limit_rules)
        abilities = [preset for level in self.ability_order for preset in level]
        if len(set(abilities)) != len(abilities) or any(p not in presets for p in abilities):
            raise ValueError("abilityOrder must contain existing presets only once")
        return self


SESSION_CHOICE_MAX_BYTES = 256 * 1024
# Raw pre-parse ceiling so an oversized document is rejected before Pydantic / intersection work.
_SESSION_CHOICE_RAW_MAX_BYTES = SESSION_CHOICE_MAX_BYTES * 2
_SESSION_CHOICE_UPDATE_KEYS = frozenset({"settings", "expected_revision", "conversion_proof"})


def parse_session_choice(value: object) -> SessionChoice:
    """Validate the same document at the write and runtime boundaries."""
    return SessionChoice.model_validate(value)


def validate_session_choice_size(
    value: object, *, max_bytes: int = SESSION_CHOICE_MAX_BYTES
) -> None:
    """Validate compact UTF-8 JSON size of a session choice document against its own budget."""
    try:
        serialized = json.dumps(
            value,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
    except (TypeError, UnicodeEncodeError) as exc:
        raise ValueError("sessionChoice must be valid UTF-8 JSON") from exc
    if len(serialized) > max_bytes:
        raise ValueError(f"sessionChoice exceeds the {SESSION_CHOICE_MAX_BYTES // 1024} KiB limit")


def session_choice_update_error(args: Any) -> str | None:
    """Return a validation error for sys_session_choice_update arguments, or None when valid."""
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            return "malformed JSON arguments"
    if not isinstance(args, Mapping):
        return "arguments must be an object"
    extra = sorted(set(args) - _SESSION_CHOICE_UPDATE_KEYS)
    if extra:
        return f"Extra inputs are not permitted: {', '.join(extra)}"
    if "settings" not in args:
        return "settings is required (pass a session choice document or null to clear)"
    if "expected_revision" not in args:
        return "expected_revision is required"
    if not isinstance(args["expected_revision"], str):
        return "expected_revision must be a string"
    conversion_proof = args.get("conversion_proof")
    if conversion_proof is not None:
        from omnigent.server.user_preferences_store import ChoiceConversionProof

        try:
            ChoiceConversionProof.model_validate(conversion_proof)
        except ValidationError as exc:
            return str(exc)
    settings = args["settings"]
    if settings is None:
        if conversion_proof is not None:
            return "A conversion cannot clear the choice document."
        return None
    if not isinstance(settings, dict):
        return "settings must be an object or null"
    try:
        validate_session_choice_size(settings, max_bytes=_SESSION_CHOICE_RAW_MAX_BYTES)
        parsed = parse_session_choice(settings)
        validate_session_choice_size(choice_document(parsed))
    except (ValidationError, ValueError) as exc:
        return str(exc)
    return None


def choice_document(settings: SessionChoice) -> dict[str, object]:
    result = settings.model_dump(
        mode="json", by_alias=True, exclude_none=True, exclude={"schema_version", "limit_rules"}
    )
    if "schema_version" in settings.model_fields_set or settings.schema_version == 2:
        result["schemaVersion"] = settings.schema_version
    if settings.schema_version == 2:
        rules = []
        for rule in settings.limit_rules:
            patch = rule.model_dump(mode="json", by_alias=True, exclude_unset=True)
            if rule.members is not None:
                patch["members"] = [
                    scope.model_dump(mode="json", by_alias=True, exclude_none=True)
                    for scope in rule.members
                ]
                for selector in ("agent", "host", "model"):
                    patch.pop(selector, None)
            else:
                for selector in ("host", "model"):
                    if patch.get(selector) is None:
                        patch.pop(selector, None)
                patch.pop("members", None)
            if patch.get("reserve", {}) is None:
                patch["reserve"] = {"pct": None, "stopPct": None}
            rules.append(patch)
        result["limitRules"] = rules
    return result


def choice_revision(value: object) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode()).hexdigest()


DrainLockKey = tuple[str, str, int, int]


def _saved_link_identity(link: Link) -> Link:
    return link.model_copy(update={"fallback_mode": None})


def row_identity(row: Row) -> str:
    return choice_revision(
        sorted(
            choice_revision(
                _saved_link_identity(link).model_dump(
                    mode="json", by_alias=True, exclude_none=True
                )
            )
            for link in row.links
        )
    )


class DrainLock(_DocumentModel):
    model_config = ConfigDict(populate_by_name=True)

    host_id: str
    work_type: str
    tier_index: int
    row_position: int
    saved_link: Link
    row_identity: str
    settings_revision: str
    since: float
    # Keep the admitted candidate's pool and route for asynchronous closure reports.
    pool: str
    route: str

    @property
    def key(self) -> DrainLockKey:
        return self.host_id, self.work_type, self.tier_index, self.row_position

    def payload(self) -> dict[str, Any]:
        return self.model_dump(
            mode="json", by_alias=True, exclude_none=True, exclude={"pool", "route"}
        )


def drain_position(row: Row, saved_link: Link) -> int | None:
    matches = [
        index
        for index, link in enumerate(row.links)
        if _saved_link_identity(link) == _saved_link_identity(saved_link)
    ]
    if len(matches) == 1 and matches[0] > 0 and row.links[matches[0]].fallback_mode == "drain":
        return matches[0]
    return None


def revalidate_drain_locks(
    settings: SessionChoice, locks: Iterable[DrainLock], revision: str, *, project: bool = False
) -> dict[DrainLockKey, DrainLock]:
    result = {}
    for lock in locks:
        tiers = settings.hosts.get(lock.host_id, {}).get(lock.work_type, ())
        matches = [
            (index, position, row)
            for index, tier in enumerate(tiers)
            for position, row in enumerate(tier)
            if row_identity(row) == lock.row_identity
        ]
        if len(matches) != 1:
            continue
        index, position, row = matches[0]
        if not project and (index, position) != (lock.tier_index, lock.row_position):
            continue
        if drain_position(row, lock.saved_link) is not None:
            updated = lock.model_copy(
                update={
                    "settings_revision": revision,
                    "tier_index": index,
                    "row_position": position,
                }
            )
            result[updated.key] = updated
    return result


def normalize_rows(
    incoming: SessionChoice, stored: SessionChoice | None
) -> tuple[SessionChoice, list[str]]:
    """Keep untouched copies unadjusted even when their preset has since changed."""
    presets = {preset.id: preset.links for preset in incoming.presets}
    untouched: dict[str, list[tuple[Link, ...]]] = {}
    if stored is not None:
        for types in stored.hosts.values():
            for tiers in types.values():
                for tier in tiers:
                    for row in tier:
                        if row.preset and not row.adjusted:
                            untouched.setdefault(row.preset, []).append(row.links)
    corrected: list[str] = []
    hosts = {}
    for host, types in incoming.hosts.items():
        hosts[host] = {}
        for work_type, tiers in types.items():
            normalized = []
            for tier_index, tier in enumerate(tiers):
                rows = []
                for position, row in enumerate(tier):
                    if not row.adjusted and (
                        row.preset not in presets
                        or (
                            row.links != presets[row.preset]
                            and row.links not in untouched.get(row.preset, [])
                        )
                    ):
                        row = row.model_copy(update={"adjusted": True})
                        corrected.append(f"hosts.{host}.{work_type}.{tier_index}.{position}")
                    rows.append(row)
                normalized.append(tuple(rows))
            hosts[host][work_type] = tuple(normalized)
    return incoming.model_copy(update={"hosts": hosts}), corrected


def model_family(text: str) -> str:
    text = text.lower()
    for family, words in (
        ("claude", ("claude", "opus", "sonnet", "haiku")),
        ("gpt", ("gpt", "codex")),
        ("kimi", ("kimi",)),
        ("gemini", ("gemini",)),
        ("deepseek", ("deepseek",)),
    ):
        if any(word in text for word in words):
            return family
    return text


def codex_route_pool(
    settings: SessionChoice,
    model: str | None,
    product: str | None,
    groups: ProviderGroups | None = None,
) -> str | None:
    if product != "codex" or not isinstance(model, str):
        return None
    route, separator, name = model.partition("/")
    if not separator or not name:
        return None
    pool = settings.codex_route_pools.get(route)
    return canonical_pool(pool, groups or {}) if pool is not None else None


def is_mapped_codex_pool(
    settings: SessionChoice, pool: str | None, groups: ProviderGroups
) -> bool:
    if pool is None:
        return False
    canonical = canonical_pool(pool, groups)
    return any(
        canonical_pool(value, groups) == canonical for value in settings.codex_route_pools.values()
    )


def pool_of(
    settings: SessionChoice, link: Link, product: str | None, groups: ProviderGroups | None = None
) -> str:
    return (
        (canonical_pool(link._bound_pool, groups or {}) if link._bound_pool else None)
        or codex_route_pool(settings, link.model, product, groups)
        or (canonical_pool(link.meter, groups or {}) if link.meter else None)
        or f"{product or link.agent_id}:{canonical_model(link.model or '', groups or {})}"
    )


def _is_codex_harness_for_link(link: Link, request: ChoiceRequest) -> bool:
    if link.agent_id in request.harnesses:
        harness = request.harnesses[link.agent_id]
        return agent_key_for_harness(canonicalize_harness(harness) or harness) == "codex"
    return request.products.get(link.agent_id, link.agent_id) == "codex"


def cxrouter_pool_candidates(
    settings: SessionChoice,
    link: Link,
    request: ChoiceRequest,
) -> tuple[tuple[str, str | None], ...]:
    """Return ordered (canonical_pool, raw_pool) candidates for a link.

    When a host-local cxrouter Codex link has a fresh, mapped live relay
    route, evaluate that live pool first and fall back to the configured
    pool only when the live pool is at a quota line.
    """
    product = request.products.get(link.agent_id, link.agent_id)
    configured_pool = pool_of(settings, link, product, request.provider_groups)
    if link._bound_pool is not None:
        return ((configured_pool, link._bound_raw_pool or link._bound_pool),)
    saved = link._model_resolution.saved if link._model_resolution else link.model
    configured_raw = link._bound_raw_pool or pool_of(
        settings, link.model_copy(update={"model": saved}), product
    )
    configured = (configured_pool, configured_raw)
    claim_res = request.quota_resolutions.get((link.agent_id, link.model))
    if claim_res is not None and claim_res.matched_claim:
        return (configured,)
    route, separator, name = (link.model or "").partition("/")
    if (
        link._bound_pool is not None
        or not (separator and route == "cxrouter" and name)
        or not _is_codex_harness_for_link(link, request)
        or request.codex_relay_route is None
    ):
        return (configured,)
    raw_live = settings.codex_route_pools.get(request.codex_relay_route.route)
    if raw_live is None:
        return (configured,)
    live_pool = canonical_pool(raw_live, request.provider_groups)
    if live_pool == configured_pool:
        return (configured,)
    return ((live_pool, raw_live), configured)


def _pool_limits_for(
    settings: SessionChoice,
    link: Link,
    product: str | None,
    groups: ProviderGroups,
    *,
    pool: str | None = None,
    raw_pool: str | None = None,
) -> TileLimits:
    if pool is None:
        pool = pool_of(settings, link, product, groups)
        saved = link._model_resolution.saved if link._model_resolution else link.model
        raw_pool = link._bound_raw_pool or pool_of(
            settings, link.model_copy(update={"model": saved}), product
        )
    return canonical_pool_values(settings.limits, groups, preferred=raw_pool).get(
        pool, TileLimits()
    )


def pool_limits(
    settings: SessionChoice, link: Link, product: str | None, groups: ProviderGroups
) -> TileLimits:
    return _pool_limits_for(settings, link, product, groups)


def ordered_links(settings: SessionChoice):
    for preset in settings.presets:
        yield from preset.links
    for host in sorted(settings.hosts):
        for work_type in settings.work_types:
            for tier in settings.hosts[host].get(work_type.id, ()):
                for row in tier:
                    yield from row.links


def choice_quota_product(
    harness: str | None,
    *,
    host_capabilities: Sequence[str] | None = None,
) -> str | None:
    """Resolve the quota product key for session choice without changing other harnesses."""
    if harness is None:
        return None
    canonical = (
        harness if harness.startswith("acp:") else (canonicalize_harness(harness) or harness)
    )
    if (
        canonical in {"ag-acp", "ag_acp"} or canonical.startswith("acp:")
    ) and quota_product_for_harness(
        canonical, host_capabilities=host_capabilities
    ) == "antigravity":
        return "antigravity"
    return agent_key_for_harness(canonicalize_harness(harness) or harness)


def pool_of_session(
    session: Conversation,
    settings: SessionChoice,
    *,
    product: str | None = None,
    model: str | None = None,
    products: Mapping[str, str | None] | None = None,
    groups: ProviderGroups | None = None,
    host_capabilities: Sequence[str] | None = None,
) -> str | None:
    """A Codex route pin wins over meters; unpinned sessions keep their saved pool."""
    from omnigent.server.json_labels import decode_json_labels

    record = decode_json_labels(session.labels, CHOICE_LABEL)
    saved_pool = record.get("pool") if isinstance(record, dict) else None
    saved_model = record.get("model") if isinstance(record, dict) else None
    saved_outcome = record.get("outcome") if isinstance(record, dict) else None
    saved_route = record.get("poolRoute") if isinstance(record, dict) else None
    admitted = (
        session.labels.get(SLOT_LABEL, "").startswith(("queued@", "admitted@", "releasing@"))
        or (isinstance(saved_route, str) and bool(saved_route))
        or saved_outcome == "pick"
    )
    if (
        isinstance(saved_pool, str)
        and admitted
        and (session.model_override is None or session.model_override == saved_model)
    ):
        return canonical_pool(saved_pool, groups or {})
    if product is None:
        from omnigent.server.routes._sessions.helpers import _resolve_harness_impl

        product = choice_quota_product(
            _resolve_harness_impl(session, preserve_acp_namespace=True),
            host_capabilities=host_capabilities,
        )
    for pinned in (
        session.model_override,
        saved_model,
        model,
        session.reported_model,
    ):
        pool = codex_route_pool(settings, pinned, product, groups)
        if pool is not None:
            return pool
    if isinstance(saved_pool, str):
        return canonical_pool(saved_pool, groups or {})
    model = model if model is not None else session.reported_model or session.model_override
    if product is None:
        return None
    matches = []
    for link in ordered_links(settings):
        link_product = (products or {}).get(link.agent_id)
        if link_product is None:
            link_product = choice_quota_product(
                link.agent_id,
                host_capabilities=host_capabilities,
            )
        if link_product == product and (
            canonical_model(link.model or "", groups or {})
            == canonical_model(model or "", groups or {})
        ):
            matches.append(link)
    # Several agents can share one plain model, so the session's own link decides the pool.
    own = next((link for link in matches if link.agent_id == session.agent_id), None)
    if own is not None:
        return pool_of(settings, own, product, groups)
    return pool_of(settings, matches[0], product, groups) if matches else None


def reserve_now(mode: str, pct: float, resets_at: float, now: float) -> float:
    return reserve_threshold(mode, pct, resets_at, now)


@dataclass(frozen=True)
class FloorOff:
    until: Literal["reset", "manual"] = "reset"
    windows: Mapping[str, tuple[float, float]] = field(default_factory=dict)  # reset, used


def floor_off_active(entry: FloorOff, reading: UsageAccountView | None, now: float) -> bool:
    return floor_off_active_for(entry, reading, now)


@dataclass(frozen=True)
class TileLine:
    state: Literal["unknown", "ok", "warn", "stop", "exhausted"]
    mode: str | None = None
    window: str | None = None
    remaining_pct: float | None = None
    warn_line_pct: float | None = None
    stop_line_pct: float | None = None
    resets_at: float | None = None
    read_at: float | None = None
    released: bool = False
    clears_at: float | None = None
    reason: str | None = None
    source: str | None = None


_RESERVE_GRACE_SECONDS = RESERVE_GRACE_SECONDS
_STALE_RESERVE_EXPIRED = "stale_reserve_expired"


def _pool_readings_expired(reading: UsageAccountView, now: float) -> bool:
    return pool_readings_expired(reading, now)


def tile_line(
    limits: TileLimits,
    reading: UsageAccountView | None,
    floor_off: FloorOff | None,
    now: float,
    *,
    candidate_model: str | None = None,
    candidate_period: str | None = None,
    work_type_id: str | None = None,
) -> TileLine:
    """Evaluate the base quota lines unless the entire pool's evidence has aged out."""
    if reading is not None and reading.state == "disabled":
        return TileLine("unknown", reason="silent_account")
    reserve = limits.reserve
    health = (reading.mark or {}).get("provider_refusal") if reading is not None else None
    if reading is not None and reading.state == "stopped" and isinstance(health, dict):
        return TileLine(
            "stop",
            reason=reading.reason,
            source=health.get("source"),
            read_at=health.get("observed_at"),
            clears_at=health.get("resets_at"),
        )
    result = TileLine(
        "unknown",
        mode=reserve.mode if reserve else None,
        window=reserve.window if reserve else None,
        read_at=reading.read_at
        if reading and reading.windows
        else reading.balance_read_at
        if reading
        else None,
    )
    decision = evaluate_window_reserve(
        limits,
        reading,
        now,
        floor_off=floor_off,
        work_type_id=work_type_id,
        candidate_model=candidate_model,
        candidate_period=candidate_period,
    )
    released = decision.released
    if reading is None:
        return replace(result, released=released)
    if decision.expired:
        return replace(
            result,
            reason=_STALE_RESERVE_EXPIRED,
            released=released,
        )
    filtered_windows, source_has_windows = windows_for_model(
        reading.windows, candidate_model, period=candidate_period
    )
    if decision.missing_model_window or (source_has_windows and not filtered_windows):
        return replace(result, reason="no_matching_model_window", released=released)
    if decision.read_at is not None:
        result = replace(result, read_at=decision.read_at)
    window = next((w for w in filtered_windows if reserve and w.id == reserve.window), None)
    window_is_stale = window is not None and window._is_fresh is False
    window_reset = window is not None and (
        window.past_reset or (window.resets_at is not None and window.resets_at <= now)
    )
    is_stale = (
        reading.freshness != "fresh"
        if filtered_windows
        else reading.balance_freshness != "fresh" or not reading.balances
    )
    effective_line: TileLine | None = None
    if decision.remaining_pct is not None or decision.severity is not None:
        line_state: Literal["unknown", "ok", "warn", "stop", "exhausted"] = (
            decision.severity if decision.severity is not None else "unknown"
        )
        effective_line = replace(
            result,
            state=line_state,
            remaining_pct=decision.remaining_pct,
            resets_at=decision.resets_at,
            warn_line_pct=decision.warn_line_pct,
            stop_line_pct=decision.stop_line_pct,
            clears_at=decision.clears_at,
            released=decision.released,
            reason=decision.stale_reason if decision.stale_reason is not None else result.reason,
        )
        usable = True
    else:
        usable = False

    if is_stale and (reading.group is None or reading.state not in {"exhausted", "unknown"}):
        return effective_line if effective_line is not None else result

    if effective_line is not None and effective_line.state == "stop":
        return effective_line

    live_balance = reading.balance_freshness == "fresh" and any(
        b.remaining > 0 and (b.expires_at is None or b.expires_at > now) for b in reading.balances
    )
    full = [
        w
        for w in filtered_windows
        if not w.past_reset
        and w._is_fresh is not False
        and (w.resets_at is None or w.resets_at > now)
        and w.remaining_pct is not None
        and w.remaining_pct <= 0
    ]
    if reading.group is not None:
        if reading.state == "unknown":
            return replace(result, reason=reading.reason)
        if reading.state == "exhausted":
            base = effective_line if usable and effective_line is not None else result
            return replace(
                base,
                state="exhausted",
                clears_at=reading.group.next_available_at,
                read_at=max(
                    (w._read_at for w in full if w._read_at is not None), default=base.read_at
                ),
            )
        if is_stale:
            return effective_line if effective_line is not None else result
    elif not live_balance and (full or not source_has_windows):
        base = effective_line if usable and effective_line is not None else result
        return replace(
            base,
            state="exhausted",
            clears_at=max((w.resets_at for w in full if w.resets_at is not None), default=None),
            read_at=max(
                (w._read_at for w in full if w._read_at is not None), default=base.read_at
            ),
        )
    if window_is_stale:
        return effective_line if effective_line is not None else result
    if not usable:
        if effective_line is not None:
            return effective_line
        if reserve is None:
            return replace(result, state="ok")
        if (
            reserve.mode == "daily"
            and window is not None
            and not window_reset
            and window.remaining_pct is not None
        ):
            return replace(result, state="ok")
        return replace(result, state="unknown")
    assert effective_line is not None
    if effective_line.state == "warn":
        return effective_line
    return replace(effective_line, state="ok", released=released)


@dataclass(frozen=True)
class ChoiceRequest:
    owner: str
    host: str
    products: Mapping[str, str | None] = field(default_factory=dict)
    unavailable: frozenset[str] = frozenset()
    models: Mapping[str, frozenset[str]] = field(default_factory=dict)
    caller_product: str | None = None
    caller_model: str | None = None
    differ_family: str | None = None
    pin: str | None = None
    exclude: tuple[str, ...] = ()
    independent: bool = False
    preview: bool = False
    named_agent: str | None = None
    default_models: Mapping[str, str | None] = field(default_factory=dict)
    effective_models: Mapping[str, str | None] = field(default_factory=dict)
    provider_groups: ProviderGroups = field(default_factory=dict)
    quota_tiers: QuotaTiers = field(default_factory=QuotaTiers)
    # Model identities include route prefixes; None selects all models of an agent.
    quota_periods: Mapping[tuple[str, str | None], str] = field(default_factory=dict)
    link_exclusions: Mapping[str, float] | None = None
    required_model: str | None = None
    blocked: frozenset[str] = frozenset()
    harnesses: Mapping[str, str | None] = field(default_factory=dict)
    controls: Mapping[str, Any] | None = None
    managed_models: Mapping[str, frozenset[str] | None] | None = None
    # A managed catalog can override routing-host readiness for an individual mapping.
    routing_host_unready: frozenset[str] = frozenset()
    # Agent id → (its launcher's admission on the routing host, the agent's launch
    # default model), for agents whose harness has a fresh admission report.
    launcher_admission: Mapping[str, tuple[HarnessAdmission, str | None]] = field(
        default_factory=dict
    )
    host_routes: Mapping[str, HarnessRoutes] = field(default_factory=dict)
    host_capabilities: tuple[str, ...] = ()
    calling_models: Mapping[str, ModelResolution] = field(default_factory=dict)
    pool_admission_blocks: Mapping[str, float] = field(default_factory=dict)
    pool_admission_ready: Mapping[str, float] = field(default_factory=dict)
    pool_admission_retry_at: Mapping[str, float] = field(default_factory=dict)
    pool_admission_reason_valid_until: Mapping[str, Mapping[str | None, float]] = field(
        default_factory=dict
    )
    pool_refusals: Mapping[str, RouterRefusalInfo] = field(default_factory=dict)
    codex_relay_route: LiveRoute | None = None
    effort_catalogs: Mapping[str, Sequence[Mapping[str, Any]]] = field(default_factory=dict)
    quota_resolutions: Mapping[tuple[str, str | None], QuotaResolution] = field(
        default_factory=dict
    )
    member_resolutions: Mapping[tuple[str, str | None, str | None], QuotaResolution] = field(
        default_factory=dict
    )
    recoverable_route_holds: Mapping[tuple[str, str | None, str, str], float] = field(
        default_factory=dict
    )
    recovery_deadlines: Mapping[str, float] = field(default_factory=dict)
    recoverable_endpoint_wide: frozenset[tuple[str, str | None, str, str]] = frozenset()
    recoverable_model_scoped: frozenset[tuple[str, str | None, str, str]] = frozenset()
    check_running: bool = True
    discussion_seat: bool = False
    only_agent: str | None = None
    # Restrict both picks and holds without renumbering saved tier/row/slot positions.
    allowed_links: frozenset[Link] | None = None

    def quota_for_link(self, link: Link) -> QuotaResolution | None:
        key = (link.agent_id, link.model)
        return self.member_resolutions.get(
            (*key, link._bound_raw_pool or link.meter), self.quota_resolutions.get(key)
        )


def pinned_work_links(
    settings: SessionChoice, request: ChoiceRequest, work: str
) -> frozenset[Link]:
    """Intersect the actual host links with the pin, including adjusted preset copies."""
    preset = next((p for p in settings.presets if p.id == request.pin), None)
    if preset is None:
        return frozenset()

    def identity(link: Link):
        resolved = _candidate_link(settings, link, request)
        return (
            resolved.agent_id,
            resolved.model,
            resolved.meter,
            resolved.max_running,
            resolved.permission_tier,
            resolved.effort,
        )

    pinned = {identity(link) for link in preset.links}
    return frozenset(
        link
        for tier in settings.hosts.get(request.host, {}).get(work, ())
        for row in tier
        for link in row.links
        if identity(link) in pinned
    )


@dataclass(frozen=True)
class RunningIdentity:
    session_id: str
    agent: str | None
    host: str | None
    model: str | None
    owner_known: bool = True
    pool: str | None = None
    product: str | None = None


@dataclass(frozen=True)
class RunningSnapshot(Mapping[str, tuple[str, ...]]):
    pools: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    identities: tuple[RunningIdentity, ...] = ()
    available: bool = True

    def __getitem__(self, key: str) -> tuple[str, ...]:
        return self.pools[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self.pools)

    def __len__(self) -> int:
        return len(self.pools)

    def without(self, session_id: str) -> RunningSnapshot:
        return replace(
            self,
            pools={
                key: tuple(sid for sid in ids if sid != session_id) for key, ids in self.items()
            },
            identities=tuple(row for row in self.identities if row.session_id != session_id),
        )

    @staticmethod
    def _match_row(
        scope: LimitScope, row: RunningIdentity, groups: ProviderGroups | None
    ) -> Literal["match", "miss", "unknown"]:
        dimensions = (
            (scope.agent, row.agent),
            (scope.host, row.host),
            (
                canonical_model(scope.model, groups or {}) if scope.model else None,
                canonical_model(row.model, groups or {}) if row.model else None,
            ),
        )
        if any(want is not None and got is not None and want != got for want, got in dimensions):
            return "miss"
        if any(want is not None and got is None for want, got in dimensions):
            return "unknown"
        if not row.owner_known:
            return "unknown"
        return "match"

    def scoped(
        self, scope: LimitScope, groups: ProviderGroups | None = None
    ) -> tuple[str, ...] | None:
        return self.scoped_many((scope,), groups)

    def scoped_many(
        self, scopes: Sequence[LimitScope], groups: ProviderGroups | None = None
    ) -> tuple[str, ...] | None:
        if not self.available:
            return None
        ids: set[str] = set()
        for row in self.identities:
            states = tuple(self._match_row(scope, row, groups) for scope in scopes)
            if "match" in states:
                ids.add(row.session_id)
            elif "unknown" in states:
                return None
        return tuple(sorted(ids))


def rule_limits(
    settings: SessionChoice,
    agent: str,
    host: str | None,
    model: str | None,
    groups: ProviderGroups | None = None,
):
    fields = resolve_limit_rules(
        settings.limit_rules, agent=agent, host=host, model=model, groups=groups
    )
    reserve = {
        name: fields[f"reserve.{name}"].value for name in ("mode", "window", "pct", "stopPct")
    }
    limits = TileLimits.model_validate(
        {
            "reserve": reserve
            if reserve["pct"] is not None or reserve["stopPct"] is not None
            else None,
            "reserveExempt": fields["reserveExempt"].value or (),
            "maxRunning": fields["maxRunning"].value,
        }
    )
    return limits, fields


def _readings_for_candidate(
    settings: SessionChoice,
    link: Link,
    request: ChoiceRequest,
    readings: Mapping[str, UsageAccountView],
    pool: str,
) -> Mapping[str, UsageAccountView]:
    product = request.products.get(link.agent_id, link.agent_id)
    configured_pool = pool_of(settings, link, product, request.provider_groups)
    claimed = request.quota_for_link(link)
    injected_view: UsageAccountView | None = None
    m_prefix, m_sep, _ = (link.model or "").partition("/")
    proxied_link = bool(m_sep and m_prefix and m_prefix != product)
    native_pool_target = (
        pool == product
        or pool in {"codex", "claude", "antigravity", "gemini", "claude-gpt"}
        or pool.startswith("native:")
    )
    clear_native = (
        claimed is not None and claimed.view is None and proxied_link and native_pool_target
    )
    if claimed is not None and claimed.view is not None:
        if (
            (claimed.matched_claim or claimed.claim_source == "native") and pool == configured_pool
        ) or canonical_pool(claimed.view.id, request.provider_groups) == pool:
            injected_view = claimed.view
    if not isinstance(readings, EffectiveQuotaReadings):
        if injected_view is not None or clear_native:
            merged = dict(readings)
            if injected_view is not None:
                merged[pool] = injected_view
            else:
                merged.pop(pool, None)
            return merged
        return readings
    product = request.products.get(link.agent_id, link.agent_id)
    default_route = provider_route(
        request.host,
        link.agent_id,
        link.model,
        route_pools=settings.codex_route_pools,
        product=product,
        groups=request.provider_groups,
        host_routes=request.host_routes,
        harness=request.harnesses.get(link.agent_id),
        host_capabilities=request.host_capabilities,
    )
    routes = link._bound_routes or (default_route,)
    source_readings = (
        EffectiveQuotaReadings(
            {key: value for key, value in readings.raw.items() if key != pool},
            readings.state,
            readings.owner,
            readings.now,
            readings.groups,
        )
        if clear_native
        else readings
    )
    ignore_holds = {
        route
        for route in routes
        if (link.agent_id, link.model, pool, route) in request.recoverable_route_holds
    }
    raw_reading = injected_view or source_readings.raw.get(pool)
    for route in routes:
        if route in ignore_holds:
            continue
        saved = readings.state.route_holds.get(readings.owner, route)
        if (
            saved is not None
            and saved.blocks(readings.now)
            and hold_bypassed_for_router_group(
                saved,
                raw_reading,
                pool=pool,
                route=route,
                pool_admission_ready=request.pool_admission_ready,
                pool_admission_blocks=request.pool_admission_blocks,
                now=readings.now,
                raw_pool=link._bound_raw_pool or link.meter,
            )
        ):
            ignore_holds.add(route)
    scoped = source_readings.for_routes(routes, pool, ignore_holds=ignore_holds)
    if injected_view is not None:
        hold = max(
            (
                saved
                for route in routes
                if route not in ignore_holds
                and (saved := readings.state.route_holds.get(readings.owner, route)) is not None
                and saved.blocks(readings.now)
            ),
            key=lambda item: (item.state == "stopped", item.observed_at),
            default=None,
        )
        if hold is None:
            scoped[pool] = injected_view
    return scoped


def _candidate_admission_keys(
    settings: SessionChoice,
    link: Link,
    request: ChoiceRequest,
    readings: Mapping[str, UsageAccountView] | None,
    pool: str | None,
    raw_pool: str | None = None,
) -> tuple[str, ...]:
    if not pool:
        return ()
    product = request.products.get(link.agent_id, link.agent_id)
    keys: list[str] = [pool]
    if raw_pool:
        keys.append(raw_pool)
    if product and link.model:
        keys.append(f"{product}:{link.model}")
    if readings is not None:
        scoped = _readings_for_candidate(settings, link, request, readings, pool)
        reading = scoped.get(pool)
        if reading is not None:
            keys.append(reading.id)
            if reading.group is not None and reading.group.pick:
                keys.append(reading.group.pick)
    return tuple(dict.fromkeys(keys))


def _matched_admission_block_key(
    request: ChoiceRequest,
    keys: Sequence[str],
    now: float,
) -> str | None:
    for key in keys:
        if request.pool_admission_blocks.get(key, 0) > now:
            return key
    return None


def effective_floor_off(
    reading: UsageAccountView | None,
    floor_off: Mapping[str, FloorOff] | None,
    pool: str | None,
) -> FloorOff | None:
    """Resolve FloorOff consistently with candidate selection (pool or direct group pick)."""
    if not floor_off:
        return None
    effective = floor_off.get(pool) if pool else None
    if reading is not None and reading.group is not None:
        pick_id = reading.group.pick
        if pick_id and floor_off.get(pick_id) is not None:
            effective = floor_off[pick_id]
    return effective


def candidate_lines(
    settings,
    link,
    request,
    readings,
    floor_off,
    now,
    *,
    pool_override: str | None = None,
    raw_pool_override: str | None = None,
):
    """Legacy pool constraints remain independent of resolved rule overrides."""
    link = _candidate_link(settings, link, request)
    product = request.products.get(link.agent_id, link.agent_id)
    pool = (
        canonical_pool(pool_override, request.provider_groups)
        if pool_override is not None
        else pool_of(settings, link, product, request.provider_groups)
    )
    readings = _readings_for_candidate(settings, link, request, readings, pool)
    configured_pool = pool_of(settings, link, product, request.provider_groups)
    effective_raw = raw_pool_override if raw_pool_override is not None else link._bound_raw_pool
    limits = [
        _pool_limits_for(
            settings,
            link,
            product,
            request.provider_groups,
            pool=pool
            if pool_override is not None
            and (
                effective_raw is not None
                or canonical_pool(pool_override, request.provider_groups) != configured_pool
            )
            else None,
            raw_pool=effective_raw,
        )
    ]
    if settings.schema_version == 2:
        limits.append(
            rule_limits(
                settings, link.agent_id, request.host, link.model, request.provider_groups
            )[0]
        )
    reading = readings.get(pool)
    effective_floor = effective_floor_off(reading, floor_off, pool)
    if reading is not None and reading.group is not None:
        pick_id = reading.group.pick
        group_member_ids = {m.id for m in reading.group.members}
        # An explicit AG member narrows selection, never the group's reserve.
        if product == "antigravity" and pool in group_member_ids and reading.id != pool:
            limits.append(
                _pool_limits_for(settings, link, product, request.provider_groups, pool=reading.id)
            )
        if limits[0].reserve is not None and (
            pool in group_member_ids
            or (effective_raw is not None and effective_raw in group_member_ids)
            or (
                pick_id is not None
                and _pool_limits_for(
                    settings, link, product, request.provider_groups, pool=pick_id
                ).reserve
                == limits[0].reserve
            )
        ):
            limits[0] = limits[0].model_copy(update={"reserve": None})
    effective_model = _effective_model(settings, link, request)
    resolved_period = candidate_period(request, link.agent_id, effective_model)
    return tuple(
        (
            cap,
            tile_line(
                cap,
                reading,
                effective_floor,
                now,
                candidate_model=effective_model,
                candidate_period=resolved_period,
            ),
        )
        for cap in limits
    )


def unknown_quota_warning(
    settings, link, request, readings, floor_off, now, pool, *, raw_pool: str | None = None
) -> tuple[str, ...]:
    if any(
        line.reason == _STALE_RESERVE_EXPIRED
        for _, line in candidate_lines(
            settings,
            link,
            request,
            readings,
            floor_off,
            now,
            pool_override=pool,
            raw_pool_override=raw_pool,
        )
    ):
        return (f"{pool}: quota unknown",)
    return ()


def _legacy_max_running(
    settings: SessionChoice,
    link: Link,
    product: str | None,
    groups: ProviderGroups | None = None,
    *,
    pool_override: str | None = None,
    raw_pool_override: str | None = None,
) -> int | None:
    configured_pool = pool_of(settings, link, product, groups)
    overridden_pool = (
        pool_override is not None
        and canonical_pool(pool_override, groups or {}) != configured_pool
    )
    effective_raw = raw_pool_override if raw_pool_override is not None else link._bound_raw_pool
    legacy = _pool_limits_for(
        settings,
        link,
        product,
        groups or {},
        pool=pool_override if (overridden_pool or effective_raw is not None) else None,
        raw_pool=effective_raw,
    )
    cap = legacy.max_running if link.meter else link.max_running
    if (
        link._bound_pool is not None
        or codex_route_pool(settings, link.model, product, groups)
        or overridden_pool
    ) and legacy.max_running is not None:
        cap = legacy.max_running
    return cap


def _model_dependent_cap_override(settings: SessionChoice, agent: str, host: str | None) -> bool:
    return any(
        rule.members is None
        and rule.agent == agent
        and (rule.host is None or rule.host == host)
        and rule.model is not None
        and "max_running" in rule.model_fields_set
        and rule.max_running != 0
        for rule in settings.limit_rules
    )


def _paused_skip_v2(
    settings: SessionChoice,
    link: Link,
    request: ChoiceRequest,
    running: Mapping[str, tuple[str, ...]] | None = None,
) -> Skipped | None:
    if settings.schema_version != 2:
        return None
    if link.model is None:
        for rule in settings.limit_rules:
            if (
                rule.members is not None
                and rule.max_running == 0
                and any(
                    scope.agent == link.agent_id
                    and (scope.host is None or scope.host == request.host)
                    and scope.model is None
                    for scope in rule.members
                )
            ):
                return Skipped(link, "paused", rule_id=rule.id)
        single = resolve_limit_rules(
            settings.limit_rules,
            agent=link.agent_id,
            host=request.host,
            model=None,
            groups=request.provider_groups,
        )["maxRunning"]
        if (
            single.defined
            and single.value == 0
            and not _model_dependent_cap_override(settings, link.agent_id, request.host)
        ):
            return Skipped(link, "paused", rule_id=single.source_rule_id)
        return None
    caps = resolve_binding_caps(
        settings.limit_rules,
        agent=link.agent_id,
        host=request.host,
        model=link.model,
        groups=request.provider_groups,
    )
    if not caps:
        return None
    evaluated = evaluate_binding_caps(caps, running or {}, request.provider_groups)
    if evaluated and evaluated[0].paused:
        return Skipped(link, "paused", rule_id=evaluated[0].cap.rule_id)
    return None


def _paused_skip(
    settings: SessionChoice,
    link: Link,
    request: ChoiceRequest,
    running: Mapping[str, tuple[str, ...]] | None = None,
) -> Skipped | None:
    product = request.products.get(link.agent_id, link.agent_id)
    if _legacy_max_running(settings, link, product, request.provider_groups) == 0:
        return Skipped(link, "paused")
    return _paused_skip_v2(settings, link, request, running)


def paused_summary(
    settings: SessionChoice,
    host: str,
    products: Mapping[str, str | None],
    groups: ProviderGroups | None = None,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """Summarize active maxRunning=0 pauses on ``host`` for discovery callers."""
    if not active_on(settings, host):
        return [], {}
    entries: list[dict[str, Any]] = []
    paused_pools: set[str] = set()
    for pool, limits in sorted(canonical_pool_values(settings.limits, groups or {}).items()):
        if limits.max_running == 0:
            paused_pools.add(pool)
            entries.append({"scope": "pool", "pool": pool})

    seen_link_keys: set[tuple[str, str, str | None]] = set()
    link_paused_models: dict[str, set[str | None]] = {}
    link_open_models: dict[str, set[str | None]] = {}
    candidate_agents: set[str] = set()
    for work_type, tiers in settings.hosts.get(host, {}).items():
        for tier in tiers:
            for row in tier:
                for raw_link in row.links:
                    product = products.get(raw_link.agent_id, raw_link.agent_id)
                    pool = pool_of(settings, raw_link, product, groups)
                    cap_zero = _legacy_max_running(settings, raw_link, product, groups) == 0
                    v2_rule_id: str | None = None
                    if settings.schema_version == 2:
                        caps = resolve_binding_caps(
                            settings.limit_rules,
                            agent=raw_link.agent_id,
                            host=host,
                            model=raw_link.model,
                            groups=groups,
                        )
                        paused_cap = next((cap for cap in caps if cap.max_running == 0), None)
                        if paused_cap is not None:
                            cap_zero = True
                            v2_rule_id = paused_cap.rule_id
                    candidate_agents.add(raw_link.agent_id)
                    if cap_zero:
                        link_paused_models.setdefault(raw_link.agent_id, set()).add(raw_link.model)
                        link_key = (work_type, raw_link.agent_id, raw_link.model)
                        if (
                            raw_link.max_running == 0 or pool in paused_pools
                        ) and link_key not in seen_link_keys:
                            seen_link_keys.add(link_key)
                            link_entry: dict[str, Any] = {
                                "scope": "link",
                                "work_type": work_type,
                                "agent_id": raw_link.agent_id,
                            }
                            if raw_link.model is not None:
                                link_entry["model"] = raw_link.model
                            if pool in paused_pools and raw_link.max_running != 0:
                                link_entry["pool"] = pool
                            if v2_rule_id is not None:
                                link_entry["ruleId"] = v2_rule_id
                            entries.append(link_entry)
                    else:
                        link_open_models.setdefault(raw_link.agent_id, set()).add(raw_link.model)

    unconditional_members: set[str] = set()
    agent_default_paused: set[str] = set()
    rule_paused_models: dict[str, set[str]] = {}
    rule_open_models: dict[str, set[str]] = {}
    if settings.schema_version == 2:
        for rule in settings.limit_rules:
            matching_scopes = [
                scope for scope in rule.scopes if scope.host is None or scope.host == host
            ]
            if not matching_scopes:
                continue
            if rule.max_running == 0:
                entries.append(
                    {
                        "scope": "rule",
                        "ruleId": rule.id,
                        "members": [
                            scope.model_dump(exclude_none=True) for scope in matching_scopes
                        ],
                    }
                )
            for scope in matching_scopes:
                candidate_agents.add(scope.agent)
                if rule.members is not None and rule.max_running == 0:
                    if scope.model is None:
                        unconditional_members.add(scope.agent)
                    else:
                        rule_paused_models.setdefault(scope.agent, set()).add(scope.model)

        for agent in sorted(candidate_agents):
            base_cap = resolve_limit_rules(
                settings.limit_rules, agent=agent, host=host, model=None, groups=groups
            )["maxRunning"]
            if base_cap.defined and base_cap.value == 0:
                agent_default_paused.add(agent)
            link_paused_canonical = {
                canonical_model(m, groups or {})
                for m in link_paused_models.get(agent, set())
                if m is not None
            }
            seen_models = {
                rule.model
                for rule in settings.limit_rules
                if rule.members is None
                and rule.agent == agent
                and (rule.host is None or rule.host == host)
                and rule.model is not None
            }
            for model in sorted(seen_models):
                caps = resolve_binding_caps(
                    settings.limit_rules, agent=agent, host=host, model=model, groups=groups
                )
                model_link_paused = canonical_model(
                    model, groups or {}
                ) in link_paused_canonical or (
                    None in link_paused_models.get(agent, set())
                    and model not in link_open_models.get(agent, set())
                )
                if any(cap.max_running == 0 for cap in caps):
                    rule_paused_models.setdefault(agent, set()).add(model)
                elif not model_link_paused:
                    rule_open_models.setdefault(agent, set()).add(model)

    by_agent: dict[str, dict[str, Any]] = {}
    for agent in sorted(candidate_agents):
        open_link_models = link_open_models.get(agent, set())
        open_models = {m for m in open_link_models if m is not None} | rule_open_models.get(
            agent, set()
        )
        paused_tier_models = link_paused_models.get(agent, set())
        paused_models = (
            {m for m in paused_tier_models if m is not None} | rule_paused_models.get(agent, set())
        ) - open_models
        has_open_link = bool(open_link_models)
        has_open_override = bool(rule_open_models.get(agent))
        all_models_paused = (
            None in paused_tier_models and not has_open_link and not has_open_override
        )
        if (
            agent in unconditional_members
            or (agent in agent_default_paused and not has_open_link and not has_open_override)
            or all_models_paused
        ):
            by_agent[agent] = {"paused": True, "paused_reason": PAUSED_REASON}
        elif agent in agent_default_paused and open_models:
            by_agent[agent] = {
                "paused_except_models": sorted(open_models),
                "paused_reason": PAUSED_REASON,
            }
        elif paused_models:
            by_agent[agent] = {
                "paused_models": sorted(paused_models),
                "paused_reason": PAUSED_REASON,
            }
        elif agent in agent_default_paused:
            by_agent[agent] = {"paused_partially": True, "paused_reason": PAUSED_REASON}
    return entries, by_agent


def _evaluate_pool_candidate(
    settings: SessionChoice,
    work_type: WorkType,
    link: Link,
    request: ChoiceRequest,
    readings: Mapping[str, UsageAccountView],
    running: Mapping[str, tuple[str, ...]],
    floor_off: Mapping[str, FloorOff],
    cooldowns: Mapping[str, float],
    now: float,
    *,
    pool: str,
    raw_pool: str | None,
    user_named: bool = False,
    include_admission_and_cooldown: bool = True,
    include_request_exclude: bool = False,
    check_running: bool = True,
    pool_caps: Mapping[str, int] | None = None,
) -> tuple[Skipped | None, tuple[tuple[TileLimits, TileLine], ...]]:
    product = request.products.get(link.agent_id, link.agent_id)
    admission_keys = _candidate_admission_keys(settings, link, request, readings, pool, raw_pool)
    if include_admission_and_cooldown:
        if _matched_admission_block_key(request, admission_keys, now) is not None:
            return (
                pool_block_skip(
                    link,
                    pool,
                    request,
                    cooldowns,
                    now,
                    raw_pool=raw_pool,
                    admission_keys=admission_keys,
                ),
                (),
            )
    if include_request_exclude and pool in {
        canonical_pool(value, request.provider_groups) for value in request.exclude
    }:
        skipped = Skipped(
            link, "excluded", now + POOL_COOLDOWN_SECONDS, pool=pool, raw_pool=raw_pool
        )
        return skipped, ()
    limit_link = (
        link.model_copy(update={"max_running": pool_caps[pool]})
        if link.max_running is None and not link.meter and pool_caps and pool in pool_caps
        else link
    )
    if (
        _legacy_max_running(
            settings,
            limit_link,
            product,
            request.provider_groups,
            pool_override=pool,
            raw_pool_override=raw_pool,
        )
        == 0
    ):
        return Skipped(link, "paused", pool=pool, raw_pool=raw_pool), ()
    lines = candidate_lines(
        settings,
        link,
        request,
        readings,
        floor_off,
        now,
        pool_override=pool,
        raw_pool_override=raw_pool,
    )
    failure = _quota_failure_from_lines(
        link,
        work_type,
        lines,
        user_named=user_named,
        pool=pool,
        raw_pool=raw_pool,
        request=request,
    )
    if failure is not None:
        return failure, lines
    if include_admission_and_cooldown:
        if (
            router_skip := pool_block_skip(
                link,
                pool,
                request,
                cooldowns,
                now,
                raw_pool=raw_pool,
                lines=lines,
                admission_keys=admission_keys,
            )
        ) is not None:
            return router_skip, lines
        until = _pool_cooldown(pool, request, cooldowns)
        if until > now:
            return (
                Skipped(link, "cooldown", until, pool=pool, raw_pool=raw_pool, lines=lines),
                lines,
            )
    resolution = request.quota_for_link(link)
    if resolution is not None and resolution.view is not None:
        reason = resolution.view.reason
        if reason in {"ag_member_unavailable", "ag_reading_stale", "ag_route_stale"}:
            return Skipped(link, reason, pool=pool, raw_pool=raw_pool, lines=lines), lines
    if check_running and not user_named:
        cap = _legacy_max_running(
            settings,
            limit_link,
            product,
            request.provider_groups,
            pool_override=pool,
            raw_pool_override=raw_pool,
        )
        if cap is not None:
            if isinstance(running, RunningSnapshot) and (
                not running.available
                or any(
                    not row.owner_known
                    and (
                        row.pool is None
                        or canonical_pool(row.pool, request.provider_groups) == pool
                    )
                    for row in running.identities
                )
            ):
                return (
                    Skipped(link, "count_unavailable", pool=pool, raw_pool=raw_pool, lines=lines),
                    lines,
                )
            ids = tuple(
                sorted(
                    {
                        sid
                        for key, values in running.items()
                        if canonical_pool(key, request.provider_groups) == pool
                        for sid in values
                    }
                )
            )
            if len(ids) >= cap:
                return (
                    Skipped(link, "busy", now, ids, pool=pool, raw_pool=raw_pool, lines=lines),
                    lines,
                )
    return None, lines


def _v2_cap_skip(
    settings: SessionChoice,
    link: Link,
    request: ChoiceRequest,
    running: Mapping[str, tuple[str, ...]],
    now: float,
    *,
    pool: str,
    raw_pool: str | None,
    lines: tuple[tuple[TileLimits, TileLine], ...],
) -> Skipped | None:
    if settings.schema_version != 2:
        return None
    caps = resolve_binding_caps(
        settings.limit_rules,
        agent=link.agent_id,
        host=request.host,
        model=link.model,
        groups=request.provider_groups,
    )
    evaluated = evaluate_binding_caps(caps, running, request.provider_groups)
    if not evaluated:
        return None
    tightest = evaluated[0]
    if tightest.blocked:
        return Skipped(
            link,
            "busy",
            now,
            tightest.running_ids or (),
            rule_id=tightest.cap.rule_id,
            pool=pool,
            raw_pool=raw_pool,
            lines=lines,
        )
    if tightest.running_ids is None:
        return Skipped(
            link,
            "count_unavailable",
            rule_id=tightest.cap.rule_id,
            pool=pool,
            raw_pool=raw_pool,
            lines=lines,
        )
    return None


def _has_unresolved_missing_model_rule(
    settings: SessionChoice,
    agent: str,
    host: str | None,
    *,
    user_named: bool = False,
) -> bool:
    return any(
        rule.unresolved_for_missing_model(agent, host)
        and (
            bool(rule.model_fields_set & {"max_running", "reserve_exempt"})
            or (rule.reserve is not None and bool(rule.reserve.model_fields_set))
            or (rule.reserve is None and "reserve" in rule.model_fields_set)
        )
        and (
            not user_named
            or rule.max_running == 0
            or (
                rule.reserve is not None
                and bool(rule.reserve.model_fields_set & {"mode", "window", "stop_pct"})
            )
            or (rule.reserve is None and "reserve" in rule.model_fields_set)
        )
        for rule in settings.limit_rules
    )


def route_hold_clear_blocked_by_policy(
    settings: SessionChoice,
    chosen_view: UsageAccountView,
    now: float,
    *,
    pool: str,
    raw_pool: str | None = None,
    host: str | None = None,
    agent_id: str | None = None,
    product: str | None = None,
    model: str | None = None,
    groups: ProviderGroups | None = None,
    floor_off: Mapping[str, Any] | None = None,
    member_limits: Mapping[str, Any] | None = None,
    work_type_id: str | None = None,
    candidate_period: str | None = None,
    user_named: bool = False,
    link: Link | None = None,
) -> bool:
    """Return whether selection policy (pause, reserve, stop, floor, period) blocks clearing."""
    groups_map = groups or {}
    canon_pool = canonical_pool(pool, groups_map)
    effective_settings = settings
    extra_limits: dict[str, TileLimits] = {}
    if member_limits:
        for limit_key, raw_limit in member_limits.items():
            if raw_limit is None:
                continue
            extra_limits[limit_key] = (
                raw_limit
                if isinstance(raw_limit, TileLimits)
                else TileLimits.model_validate(raw_limit)
            )
        if extra_limits:
            effective_settings = settings.model_copy(
                update={"limits": {**settings.limits, **extra_limits}}
            )
    floors_map: dict[str, FloorOff] = {}
    if floor_off:
        floors_map = {**canonical_pool_values(floor_off, groups_map), **floor_off}
    wt = WorkType(id=work_type_id or "work", label=work_type_id or "work")
    effective_floor = effective_floor_off(chosen_view, floors_map, canon_pool)
    if agent_id:
        if link is not None:
            eval_link = link
        else:
            eval_link = Link(agent=agent_id, model=model)
            object.__setattr__(eval_link, "_bound_pool", pool)
            if raw_pool is not None:
                object.__setattr__(eval_link, "_bound_raw_pool", raw_pool)
        req = ChoiceRequest(
            owner="",
            host=host or "",
            products={agent_id: product or agent_id},
            provider_groups=groups_map,
            quota_periods=(
                {(agent_id, eval_link.model): candidate_period}
                if candidate_period is not None
                else {}
            ),
        )
        if _paused_skip_v2(effective_settings, eval_link, req, running=None) is not None:
            return True
        if (
            _legacy_max_running(
                effective_settings,
                eval_link,
                product or agent_id,
                groups_map,
                pool_override=canon_pool,
                raw_pool_override=raw_pool,
            )
            == 0
        ):
            return True
        if eval_link.model is None and _has_unresolved_missing_model_rule(
            effective_settings, agent_id, host, user_named=user_named
        ):
            return True
        lines = candidate_lines(
            effective_settings,
            eval_link,
            req,
            {canon_pool: chosen_view},
            floors_map,
            now,
            pool_override=canon_pool,
            raw_pool_override=raw_pool,
        )
        if (
            _quota_failure_from_lines(
                eval_link, wt, lines, user_named=user_named, pool=canon_pool, raw_pool=raw_pool
            )
            is not None
        ):
            return True
        if chosen_view.id not in {pool, canon_pool} and chosen_view.id in extra_limits:
            view_limit = extra_limits[chosen_view.id]
            if view_limit.max_running == 0:
                return True
            view_line = tile_line(
                view_limit,
                chosen_view,
                effective_floor,
                now,
                candidate_model=eval_link.model,
                candidate_period=candidate_period,
                work_type_id=wt.id,
            )
            if (
                _quota_failure_from_lines(
                    eval_link,
                    wt,
                    ((view_limit, view_line),),
                    user_named=user_named,
                    pool=canon_pool,
                    raw_pool=raw_pool,
                )
                is not None
            ):
                return True
        return False
    canon_limits = canonical_pool_values(effective_settings.limits, groups_map)
    view_limits: list[TileLimits] = []
    for key in (canon_pool, pool, chosen_view.id):
        found = effective_settings.limits.get(key) or canon_limits.get(key)
        if found is not None:
            view_limits.append(found)
    if any(limit.max_running == 0 for limit in view_limits):
        return True
    fallback_link = Link(agent=product or "unknown", model=model)
    lines = tuple(
        (
            limit,
            tile_line(
                limit,
                chosen_view,
                effective_floor,
                now,
                candidate_model=model,
                candidate_period=candidate_period,
                work_type_id=wt.id,
            ),
        )
        for limit in view_limits
    )
    return (
        _quota_failure_from_lines(
            fallback_link, wt, lines, user_named=user_named, pool=canon_pool, raw_pool=raw_pool
        )
        is not None
    )


def _evaluate_candidate_limits(
    settings: SessionChoice,
    work_type: WorkType,
    link: Link,
    request: ChoiceRequest,
    readings: Mapping[str, UsageAccountView],
    running: Mapping[str, tuple[str, ...]],
    floor_off: Mapping[str, FloorOff],
    cooldowns: Mapping[str, float],
    now: float,
    *,
    user_named: bool = False,
    include_admission_and_cooldown: bool = False,
    include_request_exclude: bool = False,
    check_running: bool = True,
    candidates: tuple[tuple[str, str | None], ...] | None = None,
    pool_caps: Mapping[str, int] | None = None,
) -> tuple[Skipped | None, str, str | None, tuple[tuple[TileLimits, TileLine], ...]]:
    product = request.products.get(link.agent_id, link.agent_id)
    if candidates is None:
        candidates = cxrouter_pool_candidates(settings, link, request)
    primary_pool, primary_raw = candidates[0]
    if (until := (request.link_exclusions or {}).get(link.agent_id, 0)) > now:
        return (
            Skipped(link, "excluded", until, pool=primary_pool, raw_pool=primary_raw),
            primary_pool,
            primary_raw,
            (),
        )
    # Paused caps (0) precede quota/busy/user_named so they neither queue nor bypass.
    paused_v2 = _paused_skip_v2(settings, link, request, running)
    if paused_v2 is not None:
        return (
            replace(paused_v2, pool=primary_pool, raw_pool=primary_raw),
            primary_pool,
            primary_raw,
            (),
        )
    if (
        len(candidates) == 1
        and _legacy_max_running(
            settings,
            link,
            product,
            request.provider_groups,
            pool_override=primary_pool,
            raw_pool_override=primary_raw,
        )
        == 0
    ):
        return (
            Skipped(link, "paused", pool=primary_pool, raw_pool=primary_raw),
            primary_pool,
            primary_raw,
            (),
        )
    if (
        settings.schema_version == 2
        and link.model is None
        and _has_unresolved_missing_model_rule(
            settings, link.agent_id, request.host, user_named=user_named
        )
    ):
        return (
            Skipped(link, "identity_unavailable", pool=primary_pool, raw_pool=primary_raw),
            primary_pool,
            primary_raw,
            (),
        )
    for index, (pool, raw_pool) in enumerate(candidates):
        failure, lines = _evaluate_pool_candidate(
            settings,
            work_type,
            link,
            request,
            readings,
            running,
            floor_off,
            cooldowns,
            now,
            pool=pool,
            raw_pool=raw_pool,
            user_named=user_named,
            include_admission_and_cooldown=include_admission_and_cooldown,
            include_request_exclude=include_request_exclude,
            check_running=check_running,
            pool_caps=pool_caps,
        )
        if failure is None:
            if check_running and not user_named:
                cap_skip = _v2_cap_skip(
                    settings,
                    link,
                    request,
                    running,
                    now,
                    pool=pool,
                    raw_pool=raw_pool,
                    lines=lines,
                )
                if cap_skip is not None:
                    return cap_skip, pool, raw_pool, lines
            return None, pool, raw_pool, lines
        if index + 1 < len(candidates) and failure.why in {"stop", "exhausted", "reserve"}:
            continue
        return failure, pool, raw_pool, lines
    return None, primary_pool, primary_raw, ()


def evaluate_candidate_limits(
    settings,
    work_type,
    link,
    request,
    readings,
    running,
    floor_off,
    now,
    *,
    user_named=False,
    cooldowns: Mapping[str, float] | None = None,
    include_admission_and_cooldown: bool = False,
    check_running: bool = True,
    pool_caps: Mapping[str, int] | None = None,
) -> tuple[Skipped | None, str, str | None, tuple[tuple[TileLimits, TileLine], ...]]:
    link = _candidate_link(settings, link, request)
    return _evaluate_candidate_limits(
        settings,
        work_type,
        link,
        request,
        readings,
        running,
        floor_off,
        cooldowns or {},
        now,
        user_named=user_named,
        include_admission_and_cooldown=include_admission_and_cooldown,
        check_running=check_running,
        pool_caps=pool_caps,
    )


def check_candidate_limits(
    settings, work_type, link, request, readings, running, floor_off, now, *, user_named=False
) -> Skipped | None:
    return evaluate_candidate_limits(
        settings,
        work_type,
        link,
        request,
        readings,
        running,
        floor_off,
        now,
        user_named=user_named,
    )[0]


def _quota_failure_from_lines(
    link: Link,
    work_type: WorkType,
    lines: Sequence[tuple[TileLimits, TileLine]],
    *,
    user_named: bool = False,
    pool: str | None = None,
    raw_pool: str | None = None,
    request: ChoiceRequest | None = None,
) -> Skipped | None:
    line_tuple = tuple(lines)
    if any(line.reason == "silent_account" for _, line in line_tuple):
        return Skipped(link, "paused", pool=pool, raw_pool=raw_pool, lines=line_tuple)
    states = (("stop", "stop"), ("exhausted", "exhausted"), ("warn", "reserve"))
    for state, reason in states[:1] if user_named else states:
        for limits, line in line_tuple:
            if line.state == state and (
                state != "warn" or work_type.id not in limits.reserve_exempt
            ):
                if reason == "exhausted" and request is not None and pool is not None:
                    refusal = request.pool_refusals.get(pool)
                    display_pool = (refusal.pool if refusal and refusal.pool else None) or pool
                    account = refusal.earliest_candidate if refusal is not None else None
                    return _pool_recovery_skip(
                        reason,
                        link,
                        pool,
                        until=line.clears_at,
                        clears_at=line.clears_at,
                        earliest_candidate=account,
                        display_pool=display_pool,
                        raw_pool=raw_pool,
                        lines=line_tuple,
                        refusal=refusal,
                    )
                return Skipped(
                    link, reason, line.clears_at, pool=pool, raw_pool=raw_pool, lines=line_tuple
                )
    return None


def _quota_failure(
    settings: SessionChoice,
    work_type: WorkType,
    link: Link,
    request: ChoiceRequest,
    readings: Mapping[str, UsageAccountView],
    floor_off: Mapping[str, FloorOff],
    now: float,
    *,
    user_named: bool = False,
) -> Skipped | None:
    lines = candidate_lines(settings, link, request, readings, floor_off, now)
    pool = pool_of(
        settings,
        link,
        request.products.get(link.agent_id, link.agent_id),
        request.provider_groups,
    )
    return _quota_failure_from_lines(
        link, work_type, lines, user_named=user_named, pool=pool, request=request
    )


def _candidate_link(settings: SessionChoice, link: Link, request: ChoiceRequest) -> Link:
    """One offered link as the selector scores it: route pins first, then schema-2 defaults."""
    link = resolved_link(settings, link, request)
    if settings.schema_version == 2 and link.model is None:
        link = link.model_copy(update={"model": request.effective_models.get(link.agent_id)})
    return resolved_link(settings, link, request)


def _effective_model(settings: SessionChoice, link: Link, request: ChoiceRequest) -> str | None:
    """A schema-2 candidate's model is the link's pin or its configured default."""
    if settings.schema_version == 2:
        return link.model or request.effective_models.get(link.agent_id)
    return link.model


def candidate_period_for(
    quota_periods: Mapping[tuple[str, str | None], str],
    groups: ProviderGroups,
    agent: str,
    model: str | None,
) -> str | None:
    """Alias-equivalent model exceptions precede the unchanged agent-wide fallback."""
    if model is not None:
        identity = canonical_model(model, groups)
        for (rule_agent, rule_model), period in quota_periods.items():
            if (
                rule_agent == agent
                and rule_model is not None
                and canonical_model(rule_model, groups) == identity
            ):
                return period
    return quota_periods.get((agent, None))


def candidate_period(request: ChoiceRequest, agent: str, model: str | None) -> str | None:
    """Alias-equivalent model exceptions precede the unchanged agent-wide fallback."""
    return candidate_period_for(request.quota_periods, request.provider_groups, agent, model)


def candidate_quota(
    request: ChoiceRequest,
    link: Link,
    reading: UsageAccountView | None,
    now: float,
) -> AgentQuota | None:
    """Project fresh pool windows through an exception without changing the shared view."""
    model = link.model or request.default_models.get(link.agent_id)
    period = candidate_period(request, link.agent_id, model)
    if period is None or reading is None or reading.freshness != "fresh":
        return None
    # An explicit bucket ID wins; semantic periods can cover several buckets.
    selected = [window for window in reading.windows if window.id == period]
    if not selected:
        selected = [
            window
            for window in reading.windows
            if window.id.partition(" (")[0] == period
            or (window.label or "").partition(" (")[0] == period
        ]
    windows = []
    for window in selected:
        if (
            window.percent_used is None
            or window.window_minutes is None
            or window.past_reset
            or window._is_fresh is False
        ):
            continue
        windows.append(
            Window(
                window.id,
                window.percent_used,
                window.window_minutes * 60.0,
                window.resets_at,
                window._read_at or now,
            )
        )
    return agent_quota(windows, request.quota_tiers, now)


def needs_route_model(
    settings: SessionChoice, link: Link, product: str | None, groups: ProviderGroups
) -> bool:
    return (
        link.model is None
        and product == "codex"
        and is_mapped_codex_pool(settings, link.meter, groups)
    )


def _catalog_for_model_lookup(
    agent_id: str,
    harness: str | None,
    saved: str,
    request: ChoiceRequest,
) -> frozenset[str] | None:
    if (
        request.managed_models is not None
        and agent_id in request.managed_models
        and harness
        and request.controls is not None
    ):
        from omnigent.agent_controls import effective_controls

        if (
            effective_controls(
                harness, request.controls, provider_groups=request.provider_groups
            ).map_model(saved)
            != saved
        ):
            return request.managed_models.get(agent_id)
    return request.models.get(agent_id)


def resolved_link(settings: SessionChoice, link: Link, request: ChoiceRequest) -> Link:
    if needs_route_model(
        settings, link, request.products.get(link.agent_id), request.provider_groups
    ):
        link = link.model_copy(update={"model": request.default_models.get(link.agent_id)})
    elif link.model is None and (default := request.calling_models.get(link.agent_id)) is not None:
        link = link.model_copy(update={"model": default.model})
        object.__setattr__(link, "_model_resolution", default)
        return link
    if link.model is not None:
        from omnigent.server.model_resolution import resolve_catalog_model

        harness = request.harnesses.get(link.agent_id) or request.products.get(link.agent_id)
        catalog = _catalog_for_model_lookup(link.agent_id, harness, link.model, request)
        result = resolve_catalog_model(
            link.model,
            catalog,
            request.provider_groups,
            harness,
            allow_substitution=False,
            agent_controls=request.controls,
        )
        if link._model_resolution is None:
            link = link.model_copy(update={"model": result.model})
            object.__setattr__(link, "_model_resolution", result)
    return link


def model_notes(link: Link, request: ChoiceRequest) -> tuple[dict[str, str], ...]:
    result = link._model_resolution
    if result is None or (
        result.model == result.saved
        and result.outcome != "missing"
        and not (result.target is not None and result.outcome == "unverified")
    ):
        return ()
    note = {
        "setting": "session_choice",
        "saved": result.saved,
        "model": result.model,
        "outcome": result.outcome,
        "host": request.host,
    }
    if result.target and result.target != result.model:
        note["target"] = result.target
    return (note,)


def _resolve_required_model(link: Link, required_model: str, request: ChoiceRequest):
    from omnigent.server.model_resolution import resolve_catalog_model

    product = request.products.get(link.agent_id, link.agent_id)
    harness = request.harnesses.get(link.agent_id) or product
    catalog = _catalog_for_model_lookup(link.agent_id, harness, required_model, request)
    return resolve_catalog_model(
        required_model,
        catalog,
        request.provider_groups,
        harness,
        allow_substitution=False,
        agent_controls=request.controls,
    )


def _apply_required_resolution(link: Link, request: ChoiceRequest) -> Link:
    if request.required_model is None:
        return link
    resolved = _resolve_required_model(link, request.required_model, request)
    if (
        resolved.model == link.model
        and (resolved.target is not None or resolved.model != resolved.saved)
        and (link._model_resolution is None or link._model_resolution.target is None)
    ):
        updated = link.model_copy()
        object.__setattr__(updated, "_model_resolution", resolved)
        return updated
    return link


@dataclass(frozen=True)
class Skipped:
    link: Link
    why: str
    until: float | None = None
    running: tuple[str, ...] = ()
    rule_id: str | None = None
    clears_at: float | None = field(default=None, compare=False)
    pool: str | None = field(default=None, compare=False)
    display_pool: str | None = field(default=None, compare=False)
    recovery_account: str | None = field(default=None, compare=False)
    message: str | None = field(default=None, compare=False)
    model_was_omitted: bool = field(default=False, compare=False)
    preset: str | None = field(default=None, compare=False)
    raw_pool: str | None = field(default=None, compare=False)
    lines: tuple[tuple[TileLimits, TileLine], ...] = field(default=(), compare=False)

    def payload(self) -> dict[str, Any]:
        shown_pool = self.display_pool or self.pool
        return {
            "link": self.link.model_dump(mode="json", by_alias=True, exclude_none=True),
            "why": self.why,
            "until": self.until,
            "running": list(self.running),
            **({"ruleId": self.rule_id} if self.rule_id is not None else {}),
            **({"clears_at": self.clears_at} if self.clears_at is not None else {}),
            **({"pool": shown_pool} if shown_pool is not None else {}),
            **(
                {"recoveryAccount": self.recovery_account}
                if self.recovery_account is not None
                else {}
            ),
            **({"message": self.message} if self.message is not None else {}),
        }


def _pool_recovery_skip(
    why: str,
    link: Link,
    pool: str,
    *,
    until: float | None,
    clears_at: float | None,
    earliest_candidate: str | None = None,
    display_pool: str | None = None,
    raw_pool: str | None = None,
    lines: tuple[tuple[TileLimits, TileLine], ...] = (),
    refusal: RouterRefusalInfo | None = None,
) -> Skipped:
    shown_pool = display_pool or pool
    if refusal is not None and not refusal.is_quota:
        message = format_router_refusal_info(
            replace(
                refusal,
                clears_at=clears_at,
                earliest_candidate=earliest_candidate,
            ),
            pool=shown_pool,
        )
    else:
        message = format_pool_recovery_message(
            pool=shown_pool,
            clears_at=clears_at,
            earliest_candidate=earliest_candidate,
        )
    return Skipped(
        link,
        why,
        until,
        clears_at=clears_at,
        pool=pool,
        display_pool=shown_pool,
        recovery_account=earliest_candidate,
        message=message,
        raw_pool=raw_pool,
        lines=lines,
    )


@dataclass(frozen=True)
class Choice:
    outcome: Literal["pick", "hold", "ask"]
    work_type: str
    link: Link | None
    tier: int | None
    pool: str | None
    reason: str
    skipped: tuple[Skipped, ...] = ()
    flags: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    clears_at: float | None = None
    work_types: tuple[str, ...] = ()
    saved_revision: str | None = None
    effective_limits: dict[str, Any] | None = None
    legacy_checks: dict[str, Any] | None = None
    notes: tuple[dict[str, str], ...] = ()
    permission_tier: str | None = None
    permission_tier_source: PermissionTierSource | None = None
    effort_source: EffortSource | None = None
    model_was_omitted: bool = field(default=False, compare=False)
    preset: str | None = field(default=None, compare=False)
    raw_pool: str | None = field(default=None, compare=False)

    def payload(self) -> dict[str, Any]:
        link_payload = (
            self.link.model_dump(mode="json", by_alias=True, exclude_none=True)
            if self.link is not None
            else {}
        )
        if self.permission_tier_source is not None:
            link_payload.pop("permissionTier", None)
        return {
            "outcome": self.outcome,
            "work_type": self.work_type,
            **link_payload,
            **({"effortSource": self.effort_source} if self.effort_source is not None else {}),
            **(
                {"permissionTier": self.permission_tier}
                if self.permission_tier is not None
                else {}
            ),
            **(
                {"permissionTierSource": self.permission_tier_source}
                if self.permission_tier_source is not None
                else {}
            ),
            "tier": self.tier,
            "pool": self.pool,
            "reason": self.reason,
            "skipped": [item.payload() for item in self.skipped],
            "flags": list(self.flags),
            "warnings": list(self.warnings),
            "notes": list(self.notes),
            "clears_at": self.clears_at,
            "work_types": list(self.work_types),
            **(
                {
                    "savedRevision": self.saved_revision,
                    "effectiveLimits": self.effective_limits,
                    "legacyChecks": self.legacy_checks,
                }
                if self.saved_revision is not None
                else {}
            ),
        }


def active_on(settings: SessionChoice, host: str) -> bool:
    return settings.enabled and bool(settings.work_types) and bool(settings.hosts.get(host))


PoolAdmissionStateLiteral = Literal[
    "admitted",
    "reserve",
    "stop",
    "exhausted",
    "unavailable",
    "held",
    "paused",
    "busy",
    "unknown",
]
PoolSourceLiteral = Literal[
    "router_group",
    "user_group",
    "import_group",
    "native",
    "account",
    "live_route",
    "pool_admission",
    "passive_hold",
    "none",
]

_FAILURE_TO_ADMISSION: dict[str, PoolAdmissionStateLiteral] = {
    "reserve": "reserve",
    "stop": "stop",
    "exhausted": "exhausted",
    "paused": "paused",
    "busy": "busy",
    "pool_unavailable": "unavailable",
    "cooldown": "unavailable",
    "excluded": "unavailable",
    "identity_unavailable": "unavailable",
    "model_unavailable": "unavailable",
    "count_unavailable": "unavailable",
    "same_family": "unavailable",
}


@dataclass(frozen=True)
class PoolStateEntry:
    host: str
    pool: str
    admission: PoolAdmissionStateLiteral
    remaining_pct: float | None = None
    window: str | None = None
    warn_line_pct: float | None = None
    stop_line_pct: float | None = None
    resets_at: float | None = None
    clears_at: float | None = None
    source: PoolSourceLiteral = "none"
    pool_scope: Literal["shared", "exclusive"] | None = None
    exclusive_host: str | None = None
    source_host: str | None = None
    read_at: float | None = None
    age_s: float | None = None
    freshness: Literal["fresh", "old", "none"] = "none"
    group: Mapping[str, Any] | None = None
    models: tuple[str, ...] = ()
    pool_admission: Mapping[str, Any] | None = None
    live_route: Mapping[str, Any] | None = None
    reason: str | None = None

    def payload(self) -> dict[str, Any]:
        return {
            "host": self.host,
            "pool": self.pool,
            "admission": self.admission,
            "remaining_pct": self.remaining_pct,
            "window": self.window,
            "warn_line_pct": self.warn_line_pct,
            "stop_line_pct": self.stop_line_pct,
            "resets_at": self.resets_at,
            "clears_at": self.clears_at,
            "source": self.source,
            "pool_scope": self.pool_scope,
            "exclusive_host": self.exclusive_host,
            "source_host": self.source_host,
            "read_at": self.read_at,
            "age_s": self.age_s,
            "freshness": self.freshness,
            "group": dict(self.group) if self.group is not None else None,
            "models": list(self.models),
            "pool_admission": dict(self.pool_admission)
            if self.pool_admission is not None
            else None,
            "live_route": dict(self.live_route) if self.live_route is not None else None,
            **({"reason": self.reason} if self.reason is not None else {}),
        }


def _reading_window_for(
    reading: UsageAccountView | None,
    window_id: str | None,
) -> UsageWindowView | None:
    if reading is None or not reading.windows:
        return None
    if window_id:
        match = next((w for w in reading.windows if w.id == window_id), None)
        if match is not None:
            return match
    if reading.deciding_window:
        match = next((w for w in reading.windows if w.id == reading.deciding_window), None)
        if match is not None:
            return match
    return next((w for w in reading.windows if w.remaining_pct is not None), reading.windows[0])


_GROUP_SOURCE_MAP: dict[str, PoolSourceLiteral] = {
    "router": "router_group",
    "user": "user_group",
    "import": "import_group",
}


def _entry_source(
    reading: UsageAccountView | None,
    *,
    has_admission_block: bool,
    has_live_route: bool,
    has_hold: bool,
) -> PoolSourceLiteral:
    if reading is not None:
        if reading.group is not None:
            return _GROUP_SOURCE_MAP.get(reading.group.declared_by, "router_group")
        return "native" if reading.kind == "native" else "account"
    if has_admission_block:
        return "pool_admission"
    if has_live_route:
        return "live_route"
    if has_hold:
        return "passive_hold"
    return "none"


def _group_summary(reading: UsageAccountView | None) -> dict[str, Any] | None:
    if reading is None or reading.group is None:
        return None
    return {
        "id": reading.id,
        "pick": reading.group.pick,
        "pick_source": reading.group.pick_source,
        "usable": reading.group.usable,
        "total": reading.group.total,
        "next_available_at": reading.group.next_available_at,
    }


def _pool_scope_fields(
    settings: SessionChoice | None,
    pool: str,
    raw_pool: str | None,
    reading: UsageAccountView | None,
    groups: ProviderGroups,
) -> tuple[Literal["shared", "exclusive"] | None, str | None, str | None]:
    scope: PoolScope | None = None
    if settings is not None:
        for candidate_key in (raw_pool, pool):
            if candidate_key and (limits := settings.limits.get(candidate_key)) is not None:
                if limits.scope is not None:
                    scope = limits.scope
                    break
        if scope is None:
            for key, limits in settings.limits.items():
                if limits.scope is not None and canonical_pool(key, groups) == pool:
                    scope = limits.scope
                    break
    source_host = reading.source_host if reading is not None else None
    if scope is None and reading is not None:
        scope = getattr(reading, "_pool_scope", None)
    if scope is not None:
        return scope.mode, scope.host_id, source_host
    return None, None, source_host


def _matching_pool_admission(
    observations: Sequence[PoolAdmissionObservation],
    host: str,
    keys: Sequence[str],
) -> dict[str, Any] | None:
    key_set = set(keys)
    for obs in observations:
        obs_host = getattr(obs, "host", host)
        if obs_host == host and obs.pool in key_set:
            retry_at = getattr(obs, "retry_at", None)
            observed_at = getattr(obs, "observed_at", None)
            valid_until = getattr(obs, "valid_until", None)
            return {
                "state": obs.admission,
                "retry_at": retry_at.timestamp() if retry_at is not None else None,
                "observed_at": observed_at.timestamp() if observed_at is not None else None,
                "valid_until": valid_until.timestamp() if valid_until is not None else None,
            }
    return None


def ready_pool_keys(
    pool_admissions: Sequence[PoolAdmissionObservation],
    host: str,
    groups: ProviderGroups,
    now: float,
    *,
    base_ready: Mapping[str, float] | None = None,
    blocked: Mapping[str, float] | None = None,
) -> dict[str, float]:
    """Return raw and canonical pool keys mapped to their latest fresh ``ready`` deadline."""
    block_map = blocked or {}
    ready: dict[str, float] = {
        key: until
        for key, until in (base_ready or {}).items()
        if key and until > now and block_map.get(key, 0.0) <= now
    }
    for obs in pool_admissions:
        obs_host = getattr(obs, "host", host)
        if obs_host != host or obs.admission != "ready":
            continue
        until = obs.valid_until.timestamp()
        if until <= now:
            continue
        canon = canonical_pool(obs.pool, groups)
        if block_map.get(obs.pool, 0.0) <= now and block_map.get(canon, 0.0) <= now:
            ready[obs.pool] = max(ready.get(obs.pool, 0.0), until)
            ready[canon] = max(ready.get(canon, 0.0), until)
    return ready


def router_group_quota_bypass_deadline(
    reading: UsageAccountView | None,
    *,
    pool: str,
    route: str,
    pool_admission_ready: Mapping[str, float],
    pool_admission_blocks: Mapping[str, float],
    now: float,
    raw_pool: str | None = None,
) -> float | None:
    """Return the ``ready`` expiry while a healthy multi-account router group may bypass quota."""
    from omnigent.server.agent_quota import _ENDPOINT_ID_RE
    from omnigent.usage.ag_router import MEMBER

    _host, _agent, provider = _parse_route_key(route)
    if provider and (_ENDPOINT_ID_RE.fullmatch(provider) or MEMBER.fullmatch(provider)):
        return None
    if reading is None or reading.group is None:
        return None
    if reading.group.declared_by != "router":
        return None
    if reading.group.total <= 1 or reading.group.usable <= 0:
        return None
    if reading.state in {"disabled", "stopped", "exhausted"}:
        return None
    if raw_pool and MEMBER.fullmatch(raw_pool):
        return None
    check_keys = [key for key in (pool, reading.id, reading.group.pick) if key]
    if any(pool_admission_blocks.get(key, 0.0) > now for key in check_keys):
        return None
    deadlines = [
        dl
        for key in (pool, reading.id)
        if key and (dl := pool_admission_ready.get(key, 0.0)) > now
    ]
    return max(deadlines) if deadlines else None


def is_multi_account_router_group_ready(
    reading: UsageAccountView | None,
    *,
    pool: str,
    pool_admission_ready: Mapping[str, float] | Collection[str],
    pool_admission_blocks: Mapping[str, float],
    now: float,
    raw_pool: str | None = None,
) -> bool:
    """Whether a multi-account router group has healthy usable members ready for dispatch."""
    from omnigent.usage.ag_router import MEMBER

    if reading is None or reading.group is None:
        return False
    if reading.group.declared_by != "router":
        return False
    if reading.group.total <= 1 or reading.group.usable <= 0:
        return False
    if reading.state in {"disabled", "stopped", "exhausted"}:
        return False
    if raw_pool and MEMBER.fullmatch(raw_pool):
        return False
    check_keys = [key for key in (pool, reading.id, reading.group.pick) if key]
    if any(pool_admission_blocks.get(key, 0.0) > now for key in check_keys):
        return False
    if isinstance(pool_admission_ready, Mapping):
        return any(pool_admission_ready.get(key, 0.0) > now for key in (pool, reading.id) if key)
    return any(key in pool_admission_ready for key in (pool, reading.id) if key)


def hold_bypassed_for_router_group(
    hold: RouteHold,
    reading: UsageAccountView | None,
    *,
    pool: str,
    route: str,
    pool_admission_ready: Mapping[str, float] | Collection[str],
    pool_admission_blocks: Mapping[str, float],
    now: float,
    raw_pool: str | None = None,
) -> bool:
    """Bypass a launcher-wide quota hold when a multi-account router group stays healthy."""
    from omnigent.server.agent_quota import _ENDPOINT_ID_RE
    from omnigent.usage.ag_router import MEMBER

    if hold.state != "limited" or hold.code != "provider_quota_reached":
        return False
    if isinstance(pool_admission_ready, Mapping):
        return (
            router_group_quota_bypass_deadline(
                reading,
                pool=pool,
                route=route,
                pool_admission_ready=pool_admission_ready,
                pool_admission_blocks=pool_admission_blocks,
                now=now,
                raw_pool=raw_pool,
            )
            is not None
        )
    _host, _agent, provider = _parse_route_key(route)
    if provider and (_ENDPOINT_ID_RE.fullmatch(provider) or MEMBER.fullmatch(provider)):
        return False
    return is_multi_account_router_group_ready(
        reading,
        pool=pool,
        pool_admission_ready=pool_admission_ready,
        pool_admission_blocks=pool_admission_blocks,
        now=now,
        raw_pool=raw_pool,
    )


def _matching_hold_until(
    route: str,
    route_holds: Sequence[RouteHold],
    now: float,
) -> tuple[float | None, str | None]:
    for hold in route_holds:
        if hold.route == route and hold.blocks(now):
            return hold.until or hold.probe_after, hold.code
    return None, None


def _parse_route_key(route: str) -> tuple[str | None, str | None, str | None]:
    try:
        parsed = json.loads(route)
    except ValueError:
        return None, None, None
    if isinstance(parsed, list) and len(parsed) == 3:
        return (
            parsed[0] if isinstance(parsed[0], str) else None,
            parsed[1] if isinstance(parsed[1], str) else None,
            parsed[2] if isinstance(parsed[2], str) else None,
        )
    return None, None, None


def _advisory_pool_entries(
    settings: SessionChoice | None,
    request: ChoiceRequest,
    readings: Mapping[str, UsageAccountView],
    now: float,
    *,
    pool_admissions: Sequence[PoolAdmissionObservation],
    route_holds: Sequence[RouteHold],
) -> tuple[PoolStateEntry, ...]:
    groups = request.provider_groups
    ready_pools = ready_pool_keys(
        pool_admissions,
        request.host,
        groups,
        now,
        base_ready=request.pool_admission_ready,
        blocked=request.pool_admission_blocks,
    )
    entries: list[PoolStateEntry] = []
    seen_pools: set[str] = set()
    bypassed_routes: set[str] = set()
    holds_by_product: dict[str, list[RouteHold]] = {}
    for hold in route_holds:
        if not hold.blocks(now):
            continue
        hold_host, hold_agent, _ = _parse_route_key(hold.route)
        if hold_host not in (None, request.host) or not hold_agent:
            continue
        holds_by_product.setdefault(hold_agent, []).append(hold)
        product = request.products.get(hold_agent, hold_agent)
        if product and product != hold_agent:
            holds_by_product.setdefault(product, []).append(hold)

    for pool_key in sorted(readings):
        reading = readings[pool_key]
        seen_pools.add(pool_key)
        win = _reading_window_for(reading, None)
        candidate_holds = holds_by_product.get(
            reading.product or pool_key, holds_by_product.get(pool_key, [])
        )
        effective_holds: list[RouteHold] = []
        for hold in candidate_holds:
            if hold_bypassed_for_router_group(
                hold,
                reading,
                pool=pool_key,
                route=hold.route,
                pool_admission_ready=ready_pools,
                pool_admission_blocks=request.pool_admission_blocks,
                now=now,
            ):
                bypassed_routes.add(hold.route)
                continue
            effective_holds.append(hold)
        active_hold = max(
            effective_holds,
            key=lambda item: (item.state == "stopped", item.observed_at),
            default=None,
        )
        hold_until = (active_hold.until or active_hold.probe_after) if active_hold else None
        hold_code = active_hold.code if active_hold else None
        admission: PoolAdmissionStateLiteral
        clears_at: float | None = None
        if active_hold is not None or reading.state == "stopped":
            admission = "held"
            clears_at = hold_until or (reading.mark or {}).get("provider_refusal", {}).get(
                "resets_at"
            )
        elif reading.state == "exhausted":
            admission = "exhausted"
            clears_at = (
                reading.group.next_available_at if reading.group is not None else None
            ) or (win.resets_at if win is not None else None)
        elif reading.state == "unknown":
            admission = "unknown"
        else:
            admission = "admitted"
        pool_scope, exclusive_host, source_host = _pool_scope_fields(
            settings, pool_key, None, reading, groups
        )
        read_at = reading.read_at
        age_s = max(0.0, now - read_at) if read_at is not None else reading.age_s
        entries.append(
            PoolStateEntry(
                host=request.host,
                pool=pool_key,
                admission=admission,
                remaining_pct=win.remaining_pct if win is not None else None,
                window=win.id if win is not None else reading.deciding_window,
                resets_at=win.resets_at if win is not None else None,
                clears_at=clears_at,
                source=_entry_source(
                    reading,
                    has_admission_block=False,
                    has_live_route=False,
                    has_hold=hold_until is not None,
                ),
                pool_scope=pool_scope,
                exclusive_host=exclusive_host,
                source_host=source_host,
                read_at=read_at,
                age_s=age_s,
                freshness=reading.freshness,
                group=_group_summary(reading),
                pool_admission=_matching_pool_admission(
                    pool_admissions, request.host, (pool_key,)
                ),
                reason=hold_code or reading.reason,
            )
        )

    for hold in route_holds:
        if not hold.blocks(now) or hold.route in bypassed_routes:
            continue
        hold_host, hold_agent, provider = _parse_route_key(hold.route)
        if hold_host not in (None, request.host) or not hold_agent:
            continue
        product = request.products.get(hold_agent, hold_agent)
        if (product and product in seen_pools) or hold_agent in seen_pools:
            continue
        pool_name = (
            f"{hold_agent}:{provider}" if provider and provider != "default" else hold_agent
        )
        if pool_name in seen_pools:
            continue
        seen_pools.add(pool_name)
        entries.append(
            PoolStateEntry(
                host=request.host,
                pool=pool_name,
                admission="held",
                clears_at=hold.until or hold.probe_after,
                source="passive_hold",
                source_host=request.host,
                read_at=hold.observed_at,
                age_s=max(0.0, now - hold.observed_at),
                freshness="fresh",
                reason=hold.code,
            )
        )
    return tuple(entries)


def build_pool_state_summary(
    settings: SessionChoice | None,
    request: ChoiceRequest,
    readings: Mapping[str, UsageAccountView],
    running: Mapping[str, tuple[str, ...]] | RunningSnapshot,
    floor_off: Mapping[str, FloorOff],
    cooldowns: Mapping[str, float],
    *,
    now: float,
    work_type: str | None = None,
    drain_locks: Mapping[DrainLockKey, DrainLock] | None = None,
    settings_revision: str = "",
    pool_admissions: Sequence[PoolAdmissionObservation] = (),
    route_holds: Sequence[RouteHold] = (),
) -> tuple[PoolStateEntry, ...]:
    """Build one normalized PoolStateEntry summary matching selector evaluations."""
    if settings is None or not active_on(settings, request.host):
        return _advisory_pool_entries(
            settings,
            request,
            readings,
            now,
            pool_admissions=pool_admissions,
            route_holds=route_holds,
        )

    host_tiers = settings.hosts.get(request.host, {})
    if work_type is not None:
        resolved_work, _ = resolve_work_type(settings, work_type)
        works = (resolved_work,) if host_tiers.get(resolved_work.id) else ()
    else:
        works = tuple(wt for wt in settings.work_types if host_tiers.get(wt.id))
    if not works:
        return _advisory_pool_entries(
            settings,
            request,
            readings,
            now,
            pool_admissions=pool_admissions,
            route_holds=route_holds,
        )

    groups = request.provider_groups
    ready_pools = ready_pool_keys(
        pool_admissions,
        request.host,
        groups,
        now,
        base_ready=request.pool_admission_ready,
        blocked=request.pool_admission_blocks,
    )
    eff_request = (
        replace(request, pool_admission_ready=ready_pools)
        if ready_pools != request.pool_admission_ready
        else request
    )
    collected: dict[tuple[Any, ...], PoolStateEntry] = {}
    models_by_key: dict[tuple[Any, ...], list[str]] = {}
    ordered_keys: list[tuple[Any, ...]] = []

    for work in works:
        tiers = host_tiers.get(work.id, ())
        locked_positions: dict[DrainLockKey, int] = {}
        if request.pin is not None:
            preset = next((p for p in settings.presets if p.id == request.pin), None)
            tiers = ((Row(preset=preset.id, links=preset.links),),) if preset else ()
        elif drain_locks:
            scoped_locks = (
                lock
                for lock in drain_locks.values()
                if (lock.host_id, lock.work_type) == (request.host, work.id)
            )
            for lock_key, lock in revalidate_drain_locks(
                settings, scoped_locks, settings_revision
            ).items():
                slot = drain_position(tiers[lock_key[2]][lock_key[3]], lock.saved_link)
                if slot is not None:
                    locked_positions[lock_key] = slot

        for tier_index, tier in enumerate(tiers):
            for position, row in enumerate(tier):
                key = (request.host, work.id, tier_index, position)
                locked = locked_positions.get(key)
                slots = range(len(row.links))
                order = (
                    slots
                    if locked is None
                    else (locked, *(slot for slot in slots if slot != locked))
                )
                for slot in order:
                    if (
                        request.allowed_links is not None
                        and row.links[slot] not in request.allowed_links
                    ):
                        continue
                    link = _candidate_link(settings, row.links[slot], request)
                    product = request.products.get(link.agent_id, link.agent_id)
                    candidates = cxrouter_pool_candidates(settings, link, request)
                    for pool, raw_pool in candidates:
                        route = provider_route(
                            request.host,
                            link.agent_id,
                            link.model,
                            route_pools=settings.codex_route_pools,
                            product=product,
                            groups=groups,
                            host_routes=request.host_routes,
                            harness=request.harnesses.get(link.agent_id),
                            host_capabilities=request.host_capabilities,
                        )
                        scoped = _readings_for_candidate(
                            settings, link, eff_request, readings, pool
                        )
                        reading = scoped.get(pool)
                        admission_keys = _candidate_admission_keys(
                            settings, link, eff_request, readings, pool, raw_pool
                        )
                        admission_dict = _matching_pool_admission(
                            pool_admissions, eff_request.host, admission_keys
                        )
                        effective_route_holds = [
                            hold
                            for hold in route_holds
                            if not hold_bypassed_for_router_group(
                                hold,
                                reading,
                                pool=pool,
                                route=route,
                                pool_admission_ready=ready_pools,
                                pool_admission_blocks=eff_request.pool_admission_blocks,
                                now=now,
                                raw_pool=raw_pool,
                            )
                        ]
                        hold_until, hold_code = _matching_hold_until(
                            route, effective_route_holds, now
                        )

                        failure: Skipped | None = None
                        lines: tuple[tuple[TileLimits, TileLine], ...] = ()
                        from omnigent.project_agent_blocks import normalize_block_id

                        if (
                            link.agent_id in request.blocked
                            or normalize_block_id(link.agent_id) in request.blocked
                        ):
                            failure = Skipped(
                                link, "blocked_for_project", pool=pool, raw_pool=raw_pool
                            )
                        elif link.agent_id in request.unavailable:
                            failure = Skipped(link, "unavailable", pool=pool, raw_pool=raw_pool)
                        else:
                            if link.agent_id in request.routing_host_unready:
                                catalog = (request.managed_models or {}).get(link.agent_id)
                                res_meta = link._model_resolution
                                if not (
                                    catalog
                                    and res_meta is not None
                                    and res_meta.outcome == "mapped"
                                    and res_meta.model in catalog
                                ):
                                    failure = Skipped(
                                        link, "unavailable", pool=pool, raw_pool=raw_pool
                                    )
                            if (
                                failure is None
                                and (
                                    until := (request.link_exclusions or {}).get(link.agent_id, 0)
                                )
                                > now
                            ):
                                failure = Skipped(
                                    link, "excluded", until, pool=pool, raw_pool=raw_pool
                                )
                            elif failure is None:
                                paused_v2 = _paused_skip_v2(settings, link, request, running)
                                if paused_v2 is not None:
                                    failure = replace(paused_v2, pool=pool, raw_pool=raw_pool)
                                elif (
                                    len(candidates) == 1
                                    and _legacy_max_running(
                                        settings,
                                        link,
                                        product,
                                        groups,
                                        pool_override=pool,
                                        raw_pool_override=raw_pool,
                                    )
                                    == 0
                                ):
                                    failure = Skipped(link, "paused", pool=pool, raw_pool=raw_pool)
                                else:
                                    failure, lines = _evaluate_pool_candidate(
                                        settings,
                                        work,
                                        link,
                                        eff_request,
                                        readings,
                                        running,
                                        floor_off,
                                        cooldowns,
                                        now,
                                        pool=pool,
                                        raw_pool=raw_pool,
                                        include_admission_and_cooldown=True,
                                        include_request_exclude=True,
                                        check_running=True,
                                    )
                                    if failure is None:
                                        failure = _v2_cap_skip(
                                            settings,
                                            link,
                                            eff_request,
                                            running,
                                            now,
                                            pool=pool,
                                            raw_pool=raw_pool,
                                            lines=lines,
                                        )
                        if not lines:
                            lines = candidate_lines(
                                settings,
                                link,
                                eff_request,
                                readings,
                                floor_off,
                                now,
                                pool_override=pool,
                                raw_pool_override=raw_pool,
                            )

                        chosen_cap: TileLimits | None = None
                        chosen_line: TileLine | None = None
                        for cap, line in lines:
                            if failure is not None and (
                                (failure.why == "stop" and line.state == "stop")
                                or (failure.why == "exhausted" and line.state == "exhausted")
                                or (failure.why == "reserve" and line.state == "warn")
                            ):
                                chosen_cap, chosen_line = cap, line
                                break
                        if chosen_line is None and lines:
                            chosen_cap, chosen_line = max(
                                lines,
                                key=lambda pair: (
                                    pair[1].stop_line_pct is not None
                                    or pair[1].warn_line_pct is not None,
                                    pair[1].remaining_pct is not None,
                                    pair[0].reserve is not None,
                                ),
                            )

                        if failure is not None:
                            admission: PoolAdmissionStateLiteral = _FAILURE_TO_ADMISSION.get(
                                failure.why, "unavailable"
                            )
                            if (
                                failure.why == "stop"
                                and reading is not None
                                and reading.state == "stopped"
                                and hold_until is not None
                            ):
                                admission = "held"
                            clears_at = failure.clears_at or failure.until
                        elif hold_until is not None:
                            admission = "held"
                            clears_at = hold_until
                        else:
                            admission = "admitted"
                            clears_at = chosen_line.clears_at if chosen_line else None

                        window_name = (
                            chosen_line.window
                            if chosen_line is not None and chosen_line.window
                            else (
                                chosen_cap.reserve.window
                                if chosen_cap is not None and chosen_cap.reserve is not None
                                else (reading.deciding_window if reading is not None else None)
                            )
                        )
                        win = _reading_window_for(reading, window_name)
                        remaining_pct = (
                            chosen_line.remaining_pct
                            if chosen_line is not None and chosen_line.remaining_pct is not None
                            else (win.remaining_pct if win is not None else None)
                        )
                        resets_at = (
                            chosen_line.resets_at
                            if chosen_line is not None and chosen_line.resets_at is not None
                            else (win.resets_at if win is not None else None)
                        )
                        warn_line_pct = (
                            chosen_line.warn_line_pct
                            if chosen_line is not None and chosen_line.warn_line_pct is not None
                            else (
                                chosen_cap.reserve.pct
                                if chosen_cap is not None
                                and chosen_cap.reserve is not None
                                and chosen_cap.reserve.mode == "total"
                                else None
                            )
                        )
                        stop_line_pct = (
                            chosen_line.stop_line_pct
                            if chosen_line is not None and chosen_line.stop_line_pct is not None
                            else (
                                chosen_cap.reserve.stop_pct
                                if chosen_cap is not None
                                and chosen_cap.reserve is not None
                                and chosen_cap.reserve.mode == "total"
                                else None
                            )
                        )
                        read_at = (
                            chosen_line.read_at
                            if chosen_line is not None and chosen_line.read_at is not None
                            else (reading.read_at if reading is not None else None)
                        )
                        age_s = (
                            max(0.0, now - read_at)
                            if read_at is not None
                            else (reading.age_s if reading is not None else None)
                        )
                        freshness: Literal["fresh", "old", "none"] = (
                            reading.freshness if reading is not None else "none"
                        )
                        pool_scope, exclusive_host, source_host = _pool_scope_fields(
                            settings, pool, raw_pool, reading, groups
                        )
                        live_route = (
                            {
                                "route": request.codex_relay_route.route,
                                "at": request.codex_relay_route.at,
                            }
                            if product == "codex" and request.codex_relay_route is not None
                            else None
                        )
                        effective_cap = _legacy_max_running(
                            settings,
                            link,
                            product,
                            groups,
                            pool_override=pool,
                            raw_pool_override=raw_pool,
                        )
                        if settings.schema_version == 2:
                            v2_caps = resolve_binding_caps(
                                settings.limit_rules,
                                agent=link.agent_id,
                                host=request.host,
                                model=link.model,
                                groups=groups,
                            )
                            if v2_caps:
                                effective_cap = min(cap_item.max_running for cap_item in v2_caps)

                        reason = (
                            (chosen_line.reason if chosen_line is not None else None)
                            or hold_code
                            or (reading.reason if reading is not None else None)
                        )
                        coalesce_key = (
                            pool,
                            route,
                            admission,
                            remaining_pct,
                            window_name,
                            warn_line_pct,
                            stop_line_pct,
                            clears_at,
                            effective_cap,
                        )
                        if coalesce_key not in collected:
                            ordered_keys.append(coalesce_key)
                            models_by_key[coalesce_key] = []
                            collected[coalesce_key] = PoolStateEntry(
                                host=request.host,
                                pool=pool,
                                admission=admission,
                                remaining_pct=remaining_pct,
                                window=window_name,
                                warn_line_pct=warn_line_pct,
                                stop_line_pct=stop_line_pct,
                                resets_at=resets_at,
                                clears_at=clears_at,
                                source=_entry_source(
                                    reading,
                                    has_admission_block=admission_dict is not None
                                    and admission_dict.get("state") == "unavailable",
                                    has_live_route=live_route is not None,
                                    has_hold=hold_until is not None,
                                ),
                                pool_scope=pool_scope,
                                exclusive_host=exclusive_host,
                                source_host=source_host,
                                read_at=read_at,
                                age_s=age_s,
                                freshness=freshness,
                                group=_group_summary(reading),
                                pool_admission=admission_dict,
                                live_route=live_route,
                                reason=reason,
                            )
                        model_name = link.model
                        if model_name and model_name not in models_by_key[coalesce_key]:
                            models_by_key[coalesce_key].append(model_name)

    return tuple(replace(collected[key], models=tuple(models_by_key[key])) for key in ordered_keys)


def _format_compact_age(age_s: float) -> str:
    seconds = max(0, int(age_s))
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < 86400:
        return f"{seconds // 3600}h"
    return f"{seconds // 86400}d"


def format_pools_line(
    host_label: str,
    entries: Sequence[PoolStateEntry],
    *,
    stale_children: Sequence[str] = (),
) -> str:
    """Format one compact single-line summary of candidate pool state for mother check-ins."""
    if not entries and not stale_children:
        return ""
    tokens: list[str] = []
    for entry in entries:
        parts = [f"{entry.pool}={entry.admission}"]
        if entry.remaining_pct is not None:
            parts.append(f"{entry.remaining_pct:g}%")
        if entry.window:
            parts.append(entry.window)
        bracket: list[str] = []
        if entry.group is not None:
            pick = entry.group.get("pick") or "-"
            usable = entry.group.get("usable", 0)
            total = entry.group.get("total", 0)
            bracket.append(f"{pick} {usable}/{total}")
        if entry.age_s is not None:
            bracket.append(_format_compact_age(entry.age_s))
        elif entry.freshness == "old":
            bracket.append("old")
        if entry.pool_scope == "exclusive" and entry.exclusive_host:
            bracket.append(f"excl:{entry.exclusive_host}")
        if bracket:
            parts.append(f"[{', '.join(bracket)}]")
        tokens.append(" ".join(parts))
    suffix = f" stale_rev=[{', '.join(stale_children)}]" if stale_children else ""
    body = "; ".join(tokens)
    if suffix and body:
        return f"Pools ({host_label}): {body};{suffix}"
    if suffix:
        return f"Pools ({host_label}):{suffix}"
    return f"Pools ({host_label}): {body}"


_WORK_TYPE_HINT_GROUPS = (
    ("Design", (("design", "new direction"), ("small-design", "one slice"))),
    ("Build", (("implementation", "approved work"), ("mechanical", "specified fix"))),
    (
        "Investigate",
        (("debug", "unknown defect"), ("research", "open investigation/audit")),
    ),
    ("Media", (("multimodal", "video/audio/image analysis"),)),
    ("Review", (("review", "code"),)),
    ("Create", (("writing", "prose"),)),
    ("Security", (("security", "audits/testing"),)),
)


_GENERATED_LINE_MAX_CHARS = 600
_CHOICE_LINE_PREFIX = "Session choice: use sys_session_create(work_type=<"
_CHOICE_LINE_MID = (
    ">); the server picks agent/model/effort. Do not read quota to choose. "
    "Name agent_id only for user_named=true or with choice_reason."
)
_CHOICE_LINE_FULL_TAIL = "Read sys_session_choice_read/sys_agent_list for diagnostics."
_CHOICE_LINE_MORE_TAIL = "Read sys_session_choice_read for remaining types/diagnostics."


def generated_line(settings: SessionChoice) -> str:
    """Render intent-only launch guidance bounded at 600 chars; diagnostics stay on demand."""
    all_ids = [work.id for work in settings.work_types]
    full_header = f"{_CHOICE_LINE_PREFIX}{'|'.join(all_ids)}{_CHOICE_LINE_MID}"
    enabled = set(all_ids)
    group_segments = [
        f"{label}: {', '.join(present)}."
        for label, hints in _WORK_TYPE_HINT_GROUPS
        if (present := [f"{work_id}={hint}" for work_id, hint in hints if work_id in enabled])
    ]
    full = " ".join([full_header, *group_segments, _CHOICE_LINE_FULL_TAIL])
    if len(full) <= _GENERATED_LINE_MAX_CHARS:
        return full

    if len(full_header) + 1 + len(_CHOICE_LINE_MORE_TAIL) <= _GENERATED_LINE_MAX_CHARS:
        parts = [full_header]
        used = len(full_header)
        for segment in group_segments:
            if (
                used + 1 + len(segment) + 1 + len(_CHOICE_LINE_MORE_TAIL)
                <= _GENERATED_LINE_MAX_CHARS
            ):
                parts.append(segment)
                used += 1 + len(segment)
        parts.append(_CHOICE_LINE_MORE_TAIL)
        return " ".join(parts)

    id_budget = (
        _GENERATED_LINE_MAX_CHARS
        - len(_CHOICE_LINE_PREFIX)
        - len(_CHOICE_LINE_MID)
        - 1
        - len(_CHOICE_LINE_MORE_TAIL)
    )
    fitted_ids: list[str] = []
    for work_id in all_ids:
        candidate = "|".join([*fitted_ids, work_id, "..."])
        if len(candidate) <= id_budget:
            fitted_ids.append(work_id)
        else:
            break
    ids_text = "|".join([*fitted_ids, "..."]) if fitted_ids else "..."
    header = f"{_CHOICE_LINE_PREFIX}{ids_text}{_CHOICE_LINE_MID}"
    fitted_set = set(fitted_ids)
    parts = [header]
    used = len(header)
    for label, hints in _WORK_TYPE_HINT_GROUPS:
        present = [f"{work_id}={hint}" for work_id, hint in hints if work_id in fitted_set]
        if not present:
            continue
        segment = f"{label}: {', '.join(present)}."
        if used + 1 + len(segment) + 1 + len(_CHOICE_LINE_MORE_TAIL) <= _GENERATED_LINE_MAX_CHARS:
            parts.append(segment)
            used += 1 + len(segment)
    parts.append(_CHOICE_LINE_MORE_TAIL)
    return " ".join(parts)


def resolve_work_type(
    settings: SessionChoice, name: str | None
) -> tuple[WorkType, tuple[str, ...]]:
    for work_type in settings.work_types:
        if name == work_type.id or name in work_type.aliases:
            return work_type, ()
    default = next(
        (work for work in settings.work_types if work.id == settings.default_work_type),
        settings.work_types[0],
    )
    return default, ("work_type_omitted" if not name else "unknown_work_type",)


def _launcher_refuses(settings: SessionChoice, link: Link, request: ChoiceRequest) -> bool:
    """The routing host's launcher reports it would not admit this link's launch now."""
    entry = request.launcher_admission.get(link.agent_id)
    if entry is None:
        return False
    admission, launch_default = entry
    model = _effective_model(settings, link, request) or launch_default
    return not admission.admits(None if model == "__default__" else model)


def evaluate_candidate_link(
    settings: SessionChoice,
    work_type: WorkType,
    link: Link,
    request: ChoiceRequest,
    readings: Mapping[str, UsageAccountView],
    running: Mapping[str, tuple[str, ...]],
    floor_off: Mapping[str, FloorOff],
    cooldowns: Mapping[str, float],
    now: float,
) -> tuple[Skipped | None, str, str | None, tuple[tuple[TileLimits, TileLine], ...]]:
    link = resolved_link(settings, link, request)
    product = request.products.get(link.agent_id, link.agent_id)
    candidates = cxrouter_pool_candidates(settings, link, request)
    pool, raw_pool = candidates[0]
    from omnigent.project_agent_blocks import normalize_block_id

    if link.agent_id in request.blocked or normalize_block_id(link.agent_id) in request.blocked:
        return (
            Skipped(link, "blocked_for_project", pool=pool, raw_pool=raw_pool),
            pool,
            raw_pool,
            (),
        )
    if link.agent_id in request.unavailable:
        return Skipped(link, "unavailable", pool=pool, raw_pool=raw_pool), pool, raw_pool, ()
    if link.agent_id in request.routing_host_unready:
        catalog = (request.managed_models or {}).get(link.agent_id)
        resolution = link._model_resolution
        if not (
            catalog
            and resolution is not None
            and resolution.outcome == "mapped"
            and resolution.model in catalog
        ):
            return Skipped(link, "unavailable", pool=pool, raw_pool=raw_pool), pool, raw_pool, ()
    required_model = request.required_model
    if required_model is not None:
        resolved = _resolve_required_model(link, required_model, request)
        if resolved.target is not None and resolved.outcome in {"missing", "unverified"}:
            return (
                Skipped(link, "model_unavailable", pool=pool, raw_pool=raw_pool),
                pool,
                raw_pool,
                (),
            )
        required_route = codex_route_pool(
            settings, resolved.target or required_model, product, request.provider_groups
        )
        if resolved.model != link.model or required_route != codex_route_pool(
            settings, link.model, product, request.provider_groups
        ):
            return (
                Skipped(link, "model_mismatch", pool=pool, raw_pool=raw_pool),
                pool,
                raw_pool,
                (),
            )
    if (
        link._model_resolution is not None
        and link._model_resolution.target is not None
        and link._model_resolution.outcome in {"missing", "unverified"}
    ):
        return Skipped(link, "model_unavailable", pool=pool, raw_pool=raw_pool), pool, raw_pool, ()
    if (
        link._model_resolution is not None
        and link._model_resolution is request.calling_models.get(link.agent_id)
        and link._model_resolution.outcome == "missing"
    ):
        return Skipped(link, "model_unavailable", pool=pool, raw_pool=raw_pool), pool, raw_pool, ()
    if _launcher_refuses(settings, link, request):
        return (
            Skipped(link, "launcher_not_ready", pool=pool, raw_pool=raw_pool),
            pool,
            raw_pool,
            (),
        )
    if len(candidates) == 1:
        admission_keys = _candidate_admission_keys(
            settings, _candidate_link(settings, link, request), request, readings, pool, raw_pool
        )
        if _matched_admission_block_key(request, admission_keys, now) is not None:
            return (
                pool_block_skip(
                    link,
                    pool,
                    request,
                    cooldowns,
                    now,
                    raw_pool=raw_pool,
                    admission_keys=admission_keys,
                ),
                pool,
                raw_pool,
                (),
            )
    if (
        request.differ_family
        and model_family(link.model or product or link.agent_id) == request.differ_family
    ):
        return Skipped(link, "same_family", pool=pool, raw_pool=raw_pool), pool, raw_pool, ()
    if len(candidates) == 1 and pool in {
        canonical_pool(value, request.provider_groups) for value in request.exclude
    }:
        return (
            Skipped(link, "excluded", now + POOL_COOLDOWN_SECONDS, pool=pool, raw_pool=raw_pool),
            pool,
            raw_pool,
            (),
        )
    if needs_route_model(settings, link, product, request.provider_groups):
        if (request.link_exclusions or {}).get(link.agent_id, 0) <= now:
            paused = _paused_skip(settings, link, request, running)
            if paused is not None:
                return replace(paused, pool=pool, raw_pool=raw_pool), pool, raw_pool, ()
        return Skipped(link, "model_unavailable", pool=pool, raw_pool=raw_pool), pool, raw_pool, ()
    return _evaluate_candidate_limits(
        settings,
        work_type,
        link,
        request,
        readings,
        running,
        floor_off,
        cooldowns,
        now,
        user_named=False,
        include_admission_and_cooldown=True,
        include_request_exclude=True,
        check_running=request.check_running,
        candidates=candidates,
    )


def _filter_link(
    settings: SessionChoice,
    work_type: WorkType,
    link: Link,
    request: ChoiceRequest,
    readings: Mapping[str, UsageAccountView],
    running: Mapping[str, tuple[str, ...]],
    floor_off: Mapping[str, FloorOff],
    cooldowns: Mapping[str, float],
    now: float,
) -> Skipped | None:
    return evaluate_candidate_link(
        settings, work_type, link, request, readings, running, floor_off, cooldowns, now
    )[0]


def _pool_cooldown(pool: str, request: ChoiceRequest, cooldowns: Mapping[str, float]) -> float:
    return max(
        (
            value
            for key, value in cooldowns.items()
            if canonical_pool(key, request.provider_groups) == pool
        ),
        default=0,
    )


def link_closed(
    settings: SessionChoice,
    work_type: WorkType,
    link: Link,
    request: ChoiceRequest,
    readings: Mapping[str, UsageAccountView],
    floor_off: Mapping[str, FloorOff],
    cooldowns: Mapping[str, float],
    now: float,
) -> bool:
    """Evaluate shared closure independently of this request's skipped reason."""
    link = _candidate_link(settings, link, request)
    if _launcher_refuses(settings, link, request):
        return True
    failure, _, _, _ = _evaluate_candidate_limits(
        settings,
        work_type,
        link,
        request,
        readings,
        {},
        floor_off,
        cooldowns,
        now,
        user_named=False,
        include_admission_and_cooldown=True,
        check_running=False,
    )
    return failure is not None


def pool_block_skip(
    link: Link,
    pool: str | None,
    request: ChoiceRequest,
    cooldowns: Mapping[str, float],
    now: float,
    *,
    raw_pool: str | None = None,
    lines: tuple[tuple[TileLimits, TileLine], ...] = (),
    admission_keys: Sequence[str] | None = None,
) -> Skipped | None:
    """Return a structured skip when pool admission or a router cooldown blocks *pool*."""
    if not pool:
        return None
    keys = admission_keys or ((pool, raw_pool) if raw_pool else (pool,))
    if (matched_key := _matched_admission_block_key(request, keys, now)) is not None:
        valid_until = request.pool_admission_blocks[matched_key]
        refusal = request.pool_refusals.get(matched_key) or request.pool_refusals.get(pool)
        if refusal is None:
            reasons = {
                reason
                for key in keys
                if (block_until := request.pool_admission_blocks.get(key, 0)) > now
                for reason, reason_until in request.pool_admission_reason_valid_until.get(
                    key, {None: block_until}
                ).items()
                if reason_until > now
            }
            # A legacy unavailable marker may cover any cause. Use exact,
            # agreeing evidence before labeling a block as capability or quota.
            reason = next(iter(reasons)) if len(reasons) == 1 else None
            if reason != "capability" and reason not in QUOTA_REFUSAL_REASONS:
                reason = "unavailable"
            refusal = RouterRefusalInfo(pool=matched_key, reason=reason)
        retry_at = request.pool_admission_retry_at.get(matched_key)
        if retry_at is None and matched_key != pool:
            retry_at = request.pool_admission_retry_at.get(pool)
        if retry_at is None:
            retry_at = refusal.clears_at
        return _pool_recovery_skip(
            "pool_unavailable",
            link,
            pool,
            until=valid_until,
            clears_at=retry_at,
            earliest_candidate=refusal.earliest_candidate,
            display_pool=refusal.pool or matched_key,
            raw_pool=raw_pool,
            lines=lines,
            refusal=refusal,
        )
    until = _pool_cooldown(pool, request, cooldowns)
    if until > now and (refusal := request.pool_refusals.get(pool)) is not None:
        display_pool = refusal.pool or pool
        return _pool_recovery_skip(
            "cooldown",
            link,
            pool,
            until=until,
            clears_at=refusal.clears_at,
            earliest_candidate=refusal.earliest_candidate,
            display_pool=display_pool,
            raw_pool=raw_pool,
            lines=lines,
            refusal=refusal,
        )
    return None


@dataclass(frozen=True)
class ChoicePlan:
    choice: Choice
    credits: Mapping[CounterKey, float] = field(default_factory=dict)
    drops: tuple[DrainLock, ...] = ()
    lock: DrainLock | None = None
    replacing_lock: DrainLock | None = None


def plan_choice(
    settings: SessionChoice,
    work_type: str | None,
    request: ChoiceRequest,
    readings: Mapping[str, UsageAccountView],
    running: Mapping[str, tuple[str, ...]],
    floor_off: Mapping[str, FloorOff],
    cooldowns: Mapping[str, float],
    counters: Mapping[CounterKey, float],
    *,
    now: float,
    drain_locks: Mapping[DrainLockKey, DrainLock] | None = None,
    settings_revision: str = "",
) -> ChoicePlan:
    work, flags = resolve_work_type(settings, work_type)
    if request.named_agent:
        flags += (f"named_no_reason:{request.named_agent}",)
    tiers = settings.hosts.get(request.host, {}).get(work.id, ())
    if request.pin is not None:
        preset = next((p for p in settings.presets if p.id == request.pin), None)
        tiers = ((Row(preset=preset.id, links=preset.links),),) if preset else ()
        drain_locks = None

    def closed(link: Link) -> bool:
        return link_closed(settings, work, link, request, readings, floor_off, cooldowns, now)

    drops = []
    locked_positions = {}
    locked_locks: dict[DrainLockKey, DrainLock] = {}
    if drain_locks:
        scoped = (
            lock
            for lock in drain_locks.values()
            if (lock.host_id, lock.work_type) == (request.host, work.id)
        )
        for key, lock in revalidate_drain_locks(settings, scoped, settings_revision).items():
            row = tiers[key[2]][key[3]]
            slot = drain_position(row, lock.saved_link)
            assert slot is not None
            if closed(row.links[slot]):
                drops.append(lock)
            else:
                locked_positions[key] = slot
                locked_locks[key] = lock

    drop_note = "".join(
        f". Drain target {lock.saved_link.model or lock.saved_link.agent_id}"
        " is closed for this pick"
        for lock in drops
    )
    skipped: list[Skipped] = []
    survivors: list[tuple[int, int, Row, Link, int]] = []
    winner_slots: dict[DrainLockKey, int] = {}
    winner_pools: dict[DrainLockKey, tuple[str, str | None]] = {}
    warnings: tuple[str, ...] = ()
    for index, tier in enumerate(tiers):
        for position, row in enumerate(tier):
            key = (request.host, work.id, index, position)
            locked = locked_positions.get(key)
            slots = range(len(row.links))
            order = (
                slots if locked is None else (locked, *(slot for slot in slots if slot != locked))
            )
            for slot in order:
                if (
                    request.only_agent is not None
                    and row.links[slot].agent_id != request.only_agent
                ):
                    continue
                if (
                    request.allowed_links is not None
                    and row.links[slot] not in request.allowed_links
                ):
                    continue
                link = _candidate_link(settings, row.links[slot], request)
                evidence = link._model_resolution
                if evidence and (
                    evidence.outcome in {"substituted", "missing"}
                    or (evidence.target is not None and evidence.outcome == "unverified")
                ):
                    from omnigent.server.model_resolution import ResolutionNote

                    warning = ResolutionNote(
                        "session_choice",
                        evidence.saved,
                        evidence.model,
                        evidence.outcome,
                        request.host,
                        target=evidence.target,
                    ).warning()
                    if warning not in warnings:
                        warnings += (warning,)
                if request.required_model is not None:
                    resolved_req = _resolve_required_model(link, request.required_model, request)
                    if resolved_req.target is not None and resolved_req.outcome in {
                        "missing",
                        "unverified",
                    }:
                        from omnigent.server.model_resolution import ResolutionNote

                        req_warning = ResolutionNote(
                            "session_choice",
                            resolved_req.saved,
                            resolved_req.model,
                            resolved_req.outcome,
                            request.host,
                            target=resolved_req.target,
                        ).warning()
                        if req_warning not in warnings:
                            warnings += (req_warning,)
                failure, judged_pool, judged_raw_pool, _ = evaluate_candidate_link(
                    settings, work, link, request, readings, running, floor_off, cooldowns, now
                )
                if failure is not None:
                    skipped.append(
                        replace(
                            failure,
                            model_was_omitted=row.links[slot].model is None,
                            preset=row.preset,
                        )
                    )
                else:
                    link = _apply_required_resolution(link, request)
                    survivors.append((index, position, row, link, len(tier) - position))
                    winner_slots[key] = slot
                    winner_pools[key] = (judged_pool, judged_raw_pool)
                    break
        if survivors and settings.strategy == "drain":
            break

    def candidate_view(
        link: Link, pool_override: str | None = None
    ) -> tuple[AgentQuota | None, UsageAccountView | None]:
        """The candidate's deciding-period quota and the shared pool reading."""
        reading = readings.get(
            pool_override
            if pool_override is not None
            else pool_of(
                settings,
                link,
                request.products.get(link.agent_id, link.agent_id),
                request.provider_groups,
            )
        )
        return candidate_quota(request, link, reading, now), reading

    if survivors and settings.strategy == "balance":
        # Exhaustion, stop and reserve lines stay on the raw pool windows; here a
        # candidate only contributes the state of its own deciding window.
        ranks = {"ok": 0, "unknown": 0, "tight": 1, "low": 2}

        def rank(item):
            pool = winner_pools[(request.host, work.id, item[0], item[1])][0]
            quota, reading = candidate_view(item[3], pool)
            if quota is not None:
                state = quota.state
            elif reading is not None and reading.freshness == "fresh":
                state = reading.state
            else:
                state = "unknown"
            return ranks.get(state, 0)

        best = min(rank(item) for item in survivors)
        survivors = [item for item in survivors if rank(item) == best]
        if best == 2:

            def pace(item):
                pool = winner_pools[(request.host, work.id, item[0], item[1])][0]
                quota, reading = candidate_view(item[3], pool)
                value = quota.pace_pct if quota is not None else None
                if value is None and reading is not None:
                    value = reading.pace_pct
                return value if value is not None else 0

            highest = max(pace(item) for item in survivors)
            survivors = [item for item in survivors if pace(item) == highest]
    if survivors:
        tier_index = min(item[0] for item in survivors)
        survivors = [item for item in survivors if item[0] == tier_index]
        weighted = []
        for index, position, row, link, default_weight in survivors:
            key = (request.owner, request.host, work.id, index, position)
            weight = row.weight or default_weight
            weighted.append((counters.get(key, 0) + weight, key, weight, link))
        picked = max(weighted, key=lambda item: item[0])
        credits = {}
        if not request.preview:
            credits = {key: credit for credit, key, _, _ in weighted}
            credits[picked[1]] -= sum(item[2] for item in weighted)
        link = picked[3]
        key = picked[1][1:]
        pool, raw_pool = winner_pools[key]
        quota, reading = candidate_view(link, pool)
        if quota is not None:
            state = quota.state
        else:
            state = reading.state if reading is not None else None
        warnings += (f"{pool} may not last until its reset",) if state == "low" else ()
        warnings += unknown_quota_warning(
            settings, link, request, readings, floor_off, now, pool, raw_pool=raw_pool
        )
        slot = winner_slots[key]
        row = tiers[key[2]][key[3]]
        saved_link = row.links[slot]
        new_lock = None
        replacing_lock = None
        reason = "First eligible tier, weighted choice" + drop_note

        def drain_route() -> str:
            product = request.products.get(link.agent_id, link.agent_id)
            if _host_discovered_provider(
                link.model,
                product=product,
                host_routes=request.host_routes,
                harness=request.harnesses.get(link.agent_id),
                host_capabilities=request.host_capabilities,
            ) is None and pool != pool_of(settings, link, product, request.provider_groups):
                return json.dumps([request.host, link.agent_id, pool])
            return provider_route(
                request.host,
                link.agent_id,
                link.model,
                route_pools=settings.codex_route_pools,
                product=product,
                groups=request.provider_groups,
                host_routes=request.host_routes,
                harness=request.harnesses.get(link.agent_id),
                host_capabilities=request.host_capabilities,
            )

        if locked_positions.get(key) == slot:
            reason += f". Continuing to drain {link.model or link.agent_id}"
            existing_lock = locked_locks.get(key)
            if existing_lock is not None:
                lock_route = drain_route()
                if existing_lock.pool != pool or existing_lock.route != lock_route:
                    proposed = existing_lock.model_copy(update={"pool": pool, "route": lock_route})
                    new_lock = revalidate_drain_locks(
                        settings, (proposed,), settings_revision
                    ).get(key)
                    if new_lock is not None:
                        replacing_lock = existing_lock
        elif (
            drain_locks is not None
            and key not in locked_positions
            and slot > 0
            and saved_link.fallback_mode == "drain"
            and all(closed(earlier) for earlier in row.links[:slot])
        ):
            lock_route = drain_route()
            proposed = DrainLock(
                host_id=request.host,
                work_type=work.id,
                tier_index=key[2],
                row_position=key[3],
                saved_link=saved_link,
                row_identity=row_identity(row),
                settings_revision=settings_revision,
                since=now,
                pool=pool,
                route=lock_route,
            )
            new_lock = revalidate_drain_locks(settings, (proposed,), settings_revision).get(key)
        return ChoicePlan(
            Choice(
                "pick",
                work.id,
                link,
                tier_index + 1,
                pool,
                reason,
                tuple(skipped),
                flags,
                warnings,
                notes=model_notes(link, request),
                work_types=tuple(w.id for w in settings.work_types),
                model_was_omitted=saved_link.model is None,
                preset=row.preset,
                raw_pool=raw_pool,
            ),
            credits,
            tuple(drops),
            new_lock,
            replacing_lock,
        )
    # Only temporary concurrency limits may queue child starts; quota or route
    # faults take precedence and refuse without queuing even with clears_at.
    holdable = [item for item in skipped if item.why == "busy"]
    has_quota_or_route_fault = any(item.why in QUOTA_OR_ROUTE_FAULT_WHYS for item in skipped)
    if (
        holdable
        and not has_quota_or_route_fault
        and work.if_full == "queue"
        and not request.independent
        and not request.discussion_seat
    ):
        first = min(holdable, key=lambda item: item.until or now)
        pool = first.pool or pool_of(
            settings,
            first.link,
            request.products.get(first.link.agent_id, first.link.agent_id),
            request.provider_groups,
        )
        tier = next(
            index + 1
            for index, rows in enumerate(tiers)
            for row in rows
            if any(_candidate_link(settings, link, request) == first.link for link in row.links)
        )
        held_link = _apply_required_resolution(first.link, request)
        return ChoicePlan(
            Choice(
                "hold",
                work.id,
                held_link,
                tier,
                pool,
                first.why + drop_note,
                tuple(skipped),
                flags,
                warnings,
                notes=model_notes(held_link, request),
                clears_at=first.until,
                work_types=tuple(w.id for w in settings.work_types),
                model_was_omitted=first.model_was_omitted,
                preset=first.preset,
                raw_pool=first.raw_pool,
            ),
            drops=tuple(drops),
        )
    _PRE_LIMIT_SKIPS = frozenset(
        {
            "blocked_for_project",
            "unavailable",
            "model_mismatch",
            "same_family",
            "excluded",
        }
    )
    post_filter = [item for item in skipped if item.why not in _PRE_LIMIT_SKIPS]
    all_paused = bool(post_filter) and all(item.why == "paused" for item in post_filter)
    quota_skips = [
        item
        for item in post_filter
        if item.why in {"pool_unavailable", "exhausted", "cooldown"} and item.message is not None
    ]
    all_quota_blocked = bool(quota_skips) and all(
        item.why in {"pool_unavailable", "exhausted", "cooldown", "paused"} for item in post_filter
    )
    reason = "No eligible link"
    ask_clears_at: float | None = None
    if all_paused:
        reason = (
            f"{PAUSED_REASON} for requested model {request.required_model!r}"
            if request.required_model is not None
            else PAUSED_REASON
        )
    elif all_quota_blocked:
        dated = [item for item in quota_skips if item.clears_at is not None]
        lead_skip = (
            min(dated, key=lambda item: float(item.clears_at or 0.0)) if dated else quota_skips[0]
        )
        ask_clears_at = lead_skip.clears_at
        assert lead_skip.message is not None
        reason = lead_skip.message
    elif request.required_model is not None:
        reason = f"No eligible link for requested model {request.required_model!r}"
        if warnings:
            reason = f"{reason} ({warnings[0]})"
    elif any(item.why == "model_unavailable" for item in skipped):
        reason = "Choose a model for this Codex route"
    if ask_clears_at is None:
        import math

        fault_dates = [
            float(ts)
            for item in skipped
            if item.why in QUOTA_OR_ROUTE_FAULT_WHYS
            for ts in (item.clears_at, item.until)
            if isinstance(ts, (int, float))
            and not isinstance(ts, bool)
            and math.isfinite(ts)
            and ts > now
        ]
        if fault_dates:
            ask_clears_at = min(fault_dates)
    return ChoicePlan(
        Choice(
            "ask",
            work.id,
            None,
            None,
            None,
            reason + drop_note,
            tuple(skipped),
            flags,
            warnings,
            clears_at=ask_clears_at,
            work_types=tuple(w.id for w in settings.work_types),
        ),
        drops=tuple(drops),
    )


def choose(
    settings: SessionChoice,
    work_type: str | None,
    request: ChoiceRequest,
    readings: Mapping[str, UsageAccountView],
    running: Mapping[str, tuple[str, ...]],
    floor_off: Mapping[str, FloorOff],
    cooldowns: Mapping[str, float],
    counters: MutableMapping[CounterKey, float],
    *,
    now: float,
) -> Choice:
    """Compatibility entry point for callers using the selector without runtime locks."""
    plan = plan_choice(
        settings, work_type, request, readings, running, floor_off, cooldowns, counters, now=now
    )
    counters.update(plan.credits)
    return plan.choice


@dataclass(frozen=True)
class ProviderRefusal:
    reason: str
    observed_at: float
    resets_at: float | None
    session_id: str
    response_id: str


@dataclass(frozen=True)
class ProviderAttempt:
    response_id: str
    generation: int
    started_at: float
    pool: str | None
    route: str
    observed_route: str
    route_pools: Mapping[str, str]
    provider_groups: ProviderGroups
    outer_route: str | None = None


def _host_discovered_provider(
    model: str | None,
    *,
    product: str | None = None,
    host_routes: Mapping[str, HarnessRoutes] | None = None,
    harness: str | None = None,
    host_capabilities: Sequence[str] | None = None,
) -> str | None:
    prefix, separator, _name = (model or "").partition("/")
    route_product = (
        quota_product_for_harness(harness, host_capabilities=host_capabilities) or product
    )
    discovered = host_routes.get(route_product or "") if host_routes else None
    if discovered is None:
        return None
    if route_product == "codex":
        from omnigent.usage.routes import codex_model_endpoint

        if endpoint := codex_model_endpoint(discovered, model, harness):
            return endpoint
    endpoint = discovered.providers.get(prefix if separator else discovered.default_provider)
    if endpoint is None and route_product == "claude":
        endpoint = discovered.providers.get(discovered.default_provider)
    if endpoint is not None:
        return endpoint
    if discovered.launcher:
        return "launcher"
    if route_product == "codex" and discovered.official and prefix in {"", "openai"}:
        return "default"
    return None


def provider_route(
    host: str | None,
    agent: str | None,
    model: str | None,
    *,
    route_pools: Mapping[str, str] | None = None,
    product: str | None = None,
    groups: ProviderGroups | None = None,
    host_routes: Mapping[str, HarnessRoutes] | None = None,
    harness: str | None = None,
    host_capabilities: Sequence[str] | None = None,
) -> str:
    """Use the host's provider binding, shared by models on that provider."""
    prefix, separator, name = (model or "").partition("/")
    pool = route_pools.get(prefix) if route_pools and product == "codex" and name else None
    provider = canonical_pool(pool, groups or {}) if pool else (prefix if separator else "default")
    discovered = _host_discovered_provider(
        model,
        product=product,
        host_routes=host_routes,
        harness=harness,
        host_capabilities=host_capabilities,
    )
    if discovered is not None:
        provider = discovered
    return json.dumps([host, agent, provider])


def canonical_provider_route(route: str, groups: ProviderGroups) -> str:
    if not groups:
        return route
    try:
        binding = json.loads(route)
    except ValueError:
        return route
    if isinstance(binding, list) and len(binding) == 3 and isinstance(binding[2], str):
        return json.dumps([binding[0], binding[1], canonical_pool(binding[2], groups)])
    return route


class EffectiveQuotaReadings(dict):
    def __init__(self, readings, state, owner, now, groups=None):
        super().__init__(readings)
        self.state = state
        self.owner = owner
        self.raw = readings
        self.now = now
        self.groups = groups

    def for_routes(
        self, routes: tuple[str, ...], pool: str, *, ignore_holds: Collection[str] = ()
    ) -> dict:
        from omnigent.usage.contract import UsageAccountView

        result = self.state.quota_readings(
            self.owner, self.raw, self.now, self.groups, routes=routes
        )
        hold = max(
            (
                saved
                for route in routes
                if route not in ignore_holds
                and (saved := self.state.route_holds.get(self.owner, route)) is not None
                and saved.blocks(self.now)
            ),
            key=lambda item: (item.state == "stopped", item.observed_at),
            default=None,
        )
        if hold is None:
            return result
        base = result.get(pool) or UsageAccountView(
            id=pool, kind="account", display_name=pool, state="unknown", freshness="none"
        )
        result[pool] = base.model_copy(
            update={
                "state": "stopped",
                "reason": hold.code,
                "mark": {
                    **(base.mark or {}),
                    "provider_refusal": {
                        "observed_at": hold.observed_at,
                        "resets_at": hold.until or hold.probe_after,
                    },
                },
            }
        )
        return result


@dataclass(frozen=True)
class StoredRouterRefusal:
    info: RouterRefusalInfo
    host: str | None
    pool_key: str
    source: Literal["exhausted", "cooldown"]
    source_until: float
    observed_at: float
    expires_at: float


class ChoiceState:
    """A workspace's owner-scoped counters and exclusions, discarded at restart."""

    def __init__(self) -> None:
        self.counters: dict[CounterKey, float] = {}
        self.cooldowns: dict[tuple[str, str], float] = {}
        self.non_router_cooldowns: dict[tuple[str, str], float] = {}
        self.capacity_rejections: set[tuple[str, str]] = set()
        self.exhausted: dict[tuple[str, str], float] = {}
        self.non_router_exhausted: dict[tuple[str, str], float] = {}
        self.quota_rejections: set[tuple[str, str]] = set()
        self.router_refusals: dict[
            tuple[str, str, str, Literal["exhausted", "cooldown"]], StoredRouterRefusal
        ] = {}
        self.pending_drain_closures: dict[
            str, list[tuple[tuple[str, str] | None, Callable[[DrainLock], bool]]]
        ] = {}
        self.refusals: dict[tuple[str, str, str], ProviderRefusal] = {}
        self.provider_attempts: dict[tuple[str, str], ProviderAttempt] = {}
        self.route_holds = RouteHolds()
        self.provider_recoveries: dict[tuple[str, str, str], float] = {}
        self.tiers: dict[tuple[str, str, str, int], tuple[Row, ...]] = {}
        self.external_admission = ExternalAdmissionState()
        self.pool_admission = PoolAdmissionState(on_record=self.observe_pool_admission)

    def _source_maps(
        self, source: Literal["exhausted", "cooldown"]
    ) -> tuple[dict[tuple[str, str], float], dict[tuple[str, str], float]]:
        if source == "exhausted":
            return self.exhausted, self.non_router_exhausted
        return self.cooldowns, self.non_router_cooldowns

    def _snapshot_non_router_floor(
        self, owner: str, pool: str, source: Literal["exhausted", "cooldown"]
    ) -> None:
        target, non_router = self._source_maps(source)
        state_key = (owner, pool)
        current = target.get(state_key, 0.0)
        if current <= 0:
            return
        prev_router_max = max(
            (
                stored.source_until
                for (u, _h, ref_pool, ref_source), stored in self.router_refusals.items()
                if u == owner and ref_pool == pool and ref_source == source
            ),
            default=0.0,
        )
        if current > prev_router_max and current > non_router.get(state_key, 0.0):
            non_router[state_key] = current

    def _recompute_router_target(
        self, owner: str, pool: str, source: Literal["exhausted", "cooldown"]
    ) -> None:
        target, non_router = self._source_maps(source)
        state_key = (owner, pool)
        best = non_router.get(state_key, 0.0)
        for (u, _h, ref_pool, ref_source), stored in self.router_refusals.items():
            if u == owner and ref_pool == pool and ref_source == source:
                best = max(best, stored.source_until)
        if best > 0:
            if target.get(state_key) != best:
                target[state_key] = best
        else:
            target.pop(state_key, None)

    def record_router_refusal(
        self,
        owner: str,
        pool: str,
        info: RouterRefusalInfo,
        *,
        host: str | None = None,
        source: Literal["exhausted", "cooldown"] = "cooldown",
        source_until: float | None = None,
        observed_at: float,
        expires_at: float,
    ) -> bool:
        for obs in self.pool_admission.active(owner, observed_at, host=host):
            if (
                obs.admission == "ready"
                and (not host or obs.host == host)
                and obs.pool in {pool, info.pool}
                and obs.observed_at.timestamp() >= observed_at
            ):
                return False
        self._snapshot_non_router_floor(owner, pool, source)
        key = (owner, host or "", pool, source)
        existing = self.router_refusals.get(key)
        merged_clears = (
            info.clears_at
            if info.clears_at is not None
            else (existing.info.clears_at if existing is not None else None)
        )
        merged_account = info.earliest_candidate or (
            existing.info.earliest_candidate if existing is not None else None
        )
        merged_pool = info.pool or (existing.info.pool if existing is not None else None) or pool
        use_prior_meta = existing is not None and info.reason is None
        merged = RouterRefusalInfo(
            pool=merged_pool,
            engine=info.engine or (existing.info.engine if existing is not None else None),
            model=info.model or (existing.info.model if existing is not None else None),
            reason=info.reason or (existing.info.reason if existing is not None else None),
            quota_windows=info.quota_windows
            or (existing.info.quota_windows if existing is not None else ()),
            clears_at=merged_clears,
            clears_at_local=info.clears_at_local
            or (existing.info.clears_at_local if existing is not None else None),
            earliest_candidate=merged_account,
            relay_code=(
                info.relay_code
                or (existing.info.relay_code if use_prior_meta and existing is not None else None)
            ),
            blocker_reasons=(
                info.blocker_reasons
                or (
                    existing.info.blocker_reasons
                    if use_prior_meta and existing is not None
                    else ()
                )
            ),
            source=(
                existing.info.source
                if info.source == "router" and use_prior_meta and existing is not None
                else info.source
            ),
        )
        effective_until = source_until if source_until is not None else expires_at
        prior_until = existing.source_until if existing is not None else 0.0
        self.router_refusals[key] = StoredRouterRefusal(
            info=merged,
            host=host,
            pool_key=pool,
            source=source,
            source_until=max(effective_until, prior_until),
            observed_at=max(observed_at, existing.observed_at if existing is not None else 0.0),
            expires_at=max(expires_at, existing.expires_at if existing is not None else 0.0),
        )
        self._recompute_router_target(owner, pool, source)
        return True

    def observe_pool_admission(
        self,
        owner: str,
        observations: tuple[Any, ...],
        now: float,
    ) -> None:
        for observation in observations:
            if observation.admission != "ready" or observation.valid_until.timestamp() <= now:
                continue
            ready_ts = observation.observed_at.timestamp()
            obs_host = observation.host
            obs_pool = observation.pool
            matched: list[
                tuple[tuple[str, str, str, Literal["exhausted", "cooldown"]], StoredRouterRefusal]
            ] = []
            for key, stored in list(self.router_refusals.items()):
                user, ref_host, ref_pool, _ref_source = key
                if user != owner:
                    continue
                if ref_host and ref_host != obs_host:
                    continue
                if obs_pool not in {ref_pool, stored.pool_key, stored.info.pool}:
                    continue
                if ready_ts < stored.observed_at:
                    continue
                matched.append((key, stored))
            if not matched:
                continue
            touched: set[tuple[str, Literal["exhausted", "cooldown"]]] = set()
            for _, stored in matched:
                pair = (stored.pool_key, stored.source)
                if pair not in touched:
                    self._snapshot_non_router_floor(owner, stored.pool_key, stored.source)
                    touched.add(pair)
            for key, _ in matched:
                self.router_refusals.pop(key, None)
            for pool_key, source in touched:
                self._recompute_router_target(owner, pool_key, source)

    def active_router_refusals(
        self,
        owner: str,
        now: float,
        *,
        host: str | None = None,
        groups: ProviderGroups | None = None,
    ) -> dict[str, RouterRefusalInfo]:
        active: dict[str, RouterRefusalInfo] = {}
        for (user, ref_host, pool, _source), stored in sorted(
            self.router_refusals.items(),
            key=lambda item: (item[0][3] != "exhausted", -item[1].observed_at),
        ):
            if user != owner or stored.expires_at <= now:
                continue
            if host is not None and ref_host and ref_host != host:
                continue
            canon = canonical_pool(pool, groups or {})
            if canon not in active or (
                active[canon].clears_at is None and stored.info.clears_at is not None
            ):
                active[canon] = stored.info
        return active

    def cooldowns_for(
        self,
        owner: str,
        now: float,
        *,
        host: str | None = None,
        groups: ProviderGroups | None = None,
    ) -> dict[str, float]:
        del host, groups
        return {
            pool: until
            for (user, pool), until in list(self.cooldowns.items())
            if user == owner and until > now
        }

    def quota_readings(
        self,
        owner: str,
        readings: Mapping[str, UsageAccountView],
        now: float,
        groups: ProviderGroups | None = None,
        *,
        routes: tuple[str, ...] = (),
    ) -> dict[str, UsageAccountView]:
        """Provider rejection wins over a polled balance until its explicit reset."""
        from omnigent.usage.contract import UsageAccountView, UsageWindowView

        if isinstance(readings, EffectiveQuotaReadings):
            readings = readings.raw
        readings = {
            canonical_pool(key, groups or {}): value
            for key, value in sorted(readings.items(), reverse=True)
        }
        result = EffectiveQuotaReadings(readings, self, owner, now, groups)
        exhausted: dict[tuple[str, str], float] = {}
        for (user, key), until in tuple(self.exhausted.items()):
            identity = (user, canonical_pool(key, groups or {}))
            exhausted[identity] = max(exhausted.get(identity, 0), until)
        for (user, pool), until in exhausted.items():
            if user == owner and until > now:
                reported = readings.get(pool)
                if reported is not None and reported.state == "disabled":
                    continue
                result[pool] = UsageAccountView(
                    id=pool,
                    kind="account",
                    display_name=reported.display_name if reported is not None else pool,
                    state="exhausted",
                    reason="provider_quota_reached",
                    freshness="fresh",
                    windows=[
                        UsageWindowView(
                            id="provider-quota",
                            kind="other",
                            remaining_pct=0,
                            resets_at=until,
                            state="exhausted",
                        )
                    ],
                )
        route_keys = {canonical_provider_route(route, groups or {}) for route in routes}
        for (user, pool, route), refusal in tuple(self.refusals.items()):
            pool = canonical_pool(pool, groups or {})
            canon_route = canonical_provider_route(route, groups or {})
            if route_keys and canon_route not in route_keys:
                continue
            if user != owner or (refusal.resets_at is not None and refusal.resets_at <= now):
                continue
            hold = self.route_holds.get(user, route)
            if hold is None and canon_route != route:
                hold = self.route_holds.get(user, canon_route)
            if self.route_holds.owner_hydrated(user) and (
                hold is None or hold.state != "stopped" or not hold.active(now)
            ):
                continue
            if hold is not None and (
                (hold.last_success_at is not None and hold.last_success_at >= refusal.observed_at)
                or (hold.state != "stopped" and hold.observed_at >= refusal.observed_at)
            ):
                continue
            previous = result.get(pool)
            if previous is not None and previous.state == "disabled":
                continue
            previous_health = (previous.mark or {}).get("provider_refusal") if previous else None
            if (
                isinstance(previous_health, dict)
                and previous_health.get("observed_at", 0) > refusal.observed_at
            ):
                continue
            base = previous or UsageAccountView(
                id=pool, kind="account", display_name=pool, state="unknown", freshness="none"
            )
            result[pool] = base.model_copy(
                update={
                    "state": "stopped",
                    "reason": refusal.reason,
                    "mark": {
                        **(base.mark or {}),
                        "provider_refusal": {
                            "source": f"{refusal.session_id}:{refusal.response_id}",
                            "observed_at": refusal.observed_at,
                            "resets_at": refusal.resets_at,
                        },
                    },
                }
            )
        return result

    def saved(self, owner: str, settings: SessionChoice) -> None:
        # A head's mode cannot affect routing, even when editing it detaches the preset copy.
        current = {
            (owner, host, work_type, index): tuple(
                row.model_copy(
                    update={
                        "adjusted": False,
                        "links": (_saved_link_identity(row.links[0]), *row.links[1:]),
                    }
                )
                for row in tier
            )
            for host, types in settings.hosts.items()
            for work_type, tiers in types.items()
            for index, tier in enumerate(tiers)
        }
        changed = {
            key for key in self.tiers if key[0] == owner and self.tiers[key] != current.get(key)
        }
        for key in list(self.counters):
            if key[:4] in changed:
                self.counters.pop(key)
        self.tiers = {key: tier for key, tier in self.tiers.items() if key[0] != owner}
        self.tiers.update(current)

    @overload
    def select(
        self,
        settings: SessionChoice,
        work_type: str | None,
        request: ChoiceRequest,
        readings: Mapping[str, UsageAccountView],
        running: Mapping[str, tuple[str, ...]],
        floor_off: Mapping[str, FloorOff],
        *,
        now: float,
    ) -> Choice: ...

    @overload
    def select(
        self,
        settings: SessionChoice,
        work_type: str | None,
        request: ChoiceRequest,
        readings: Mapping[str, UsageAccountView],
        running: Mapping[str, tuple[str, ...]],
        floor_off: Mapping[str, FloorOff],
        *,
        now: float,
        drain_locks: Mapping[DrainLockKey, DrainLock],
        settings_revision: str,
        defer_excludes: bool = False,
    ) -> ChoicePlan: ...

    def select(
        self,
        settings: SessionChoice,
        work_type: str | None,
        request: ChoiceRequest,
        readings: Mapping[str, UsageAccountView],
        running: Mapping[str, tuple[str, ...]],
        floor_off: Mapping[str, FloorOff],
        *,
        now: float,
        drain_locks: Mapping[DrainLockKey, DrainLock] | None = None,
        settings_revision: str = "",
        defer_excludes: bool = False,
    ) -> Choice | ChoicePlan:
        readings = self.quota_readings(request.owner, readings, now, request.provider_groups)
        if request.link_exclusions is None:
            request = replace(
                request,
                link_exclusions=self.external_admission.active(
                    settings, request, None, None, now, prune=not request.preview
                ),
            )
        counters = self.counters
        if request.preview:
            preview_state = ChoiceState()
            preview_state.counters = dict(self.counters)
            preview_state.tiers = dict(self.tiers)
            preview_state.saved(request.owner, settings)
            counters = preview_state.counters
        if not request.preview:
            self.saved(request.owner, settings)
            self.cooldowns = {key: until for key, until in self.cooldowns.items() if until > now}
            self.non_router_cooldowns = {
                key: until for key, until in self.non_router_cooldowns.items() if until > now
            }
            self.exhausted = {key: until for key, until in self.exhausted.items() if until > now}
            self.non_router_exhausted = {
                key: until for key, until in self.non_router_exhausted.items() if until > now
            }
            self.router_refusals = {
                key: stored
                for key, stored in self.router_refusals.items()
                if stored.expires_at > now
            }
        cooldowns = self.cooldowns_for(
            request.owner, now, host=request.host, groups=request.provider_groups
        )
        new_excludes: dict[str, float] = {}
        if not request.preview and request.exclude:
            active = {canonical_pool(pool, request.provider_groups) for pool in cooldowns}
            for pool in request.exclude:
                canon = canonical_pool(pool, request.provider_groups)
                if canon not in active:
                    new_excludes[canon] = now + POOL_COOLDOWN_SECONDS
        plan_cooldowns = {**cooldowns, **new_excludes} if new_excludes else cooldowns
        plan = plan_choice(
            settings,
            work_type,
            request,
            readings,
            running,
            floor_off,
            plan_cooldowns,
            counters,
            now=now,
            drain_locks=drain_locks,
            settings_revision=settings_revision,
        )
        if plan.choice.outcome in {"ask", "hold"} and new_excludes:
            plan = plan_choice(
                settings,
                work_type,
                request,
                readings,
                running,
                floor_off,
                cooldowns,
                counters,
                now=now,
                drain_locks=drain_locks,
                settings_revision=settings_revision,
            )
            plan = replace(plan, drops=())
        elif plan.choice.outcome in {"ask", "hold"} and request.exclude:
            plan = replace(plan, drops=())
        elif not defer_excludes:
            for pool, until in new_excludes.items():
                self.non_router_cooldowns[request.owner, pool] = until
                self.cooldowns[request.owner, pool] = until
        counters.update(plan.credits)
        return plan.choice if drain_locks is None else plan


def state_for(app: Any) -> ChoiceState:
    from omnigent.db.db_models import current_workspace_id

    states = getattr(app.state, "session_choice_states", None)
    if states is None:
        states = app.state.session_choice_states = {}
    return states.setdefault(current_workspace_id(), ChoiceState())


def peek_state_for(app: Any) -> ChoiceState | None:
    from omnigent.db.db_models import current_workspace_id

    states = getattr(app.state, "session_choice_states", None)
    return states.get(current_workspace_id()) if isinstance(states, dict) else None


def holds_slot(session: Conversation, now: float) -> bool:
    if session.archived or session.parent_conversation_id is None:
        return False
    from omnigent.stores.conversation_store import DISCUSSION_SEAT_LABEL_KEY

    if DISCUSSION_SEAT_LABEL_KEY in session.labels:
        return False
    marker = session.labels.get(SLOT_LABEL, "")
    if marker.startswith("queued@"):
        return False
    if marker.startswith(("admitted@", "releasing@")):
        try:
            if now - float(marker.rsplit("@", 1)[-1]) < 120:
                return True
        except ValueError:
            pass
    return (
        session.live_status == "running"
        and session.runner_last_seen is not None
        and session.runner_last_seen >= now - 300
    )
